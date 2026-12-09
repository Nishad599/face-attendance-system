"""Attendance older than the institute's lock window is changed by correction only."""

import asyncio
import os
import re
import sys
from datetime import date, timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from conftest import session_for                  # noqa: E402
import records                                    # noqa: E402

_app = None
try:
    cwd = os.getcwd()
    os.chdir(ROOT)
    try:
        import importlib
        _app = importlib.import_module("main_with_face_recognition")
    finally:
        os.chdir(cwd)
except ImportError:
    _app = None

needs_app = pytest.mark.skipif(_app is None, reason="run from venv_win")


def _working_day(offset):
    d = date.today() - timedelta(days=offset)
    while d.weekday() == 6:
        d -= timedelta(days=1)
    return d


class TestRule:
    def test_day_at_lock_days_is_editable(self, db, two_institutes):
        t = date(2026, 6, 20)
        assert not records.is_locked(db.cursor(), 1, t - timedelta(days=7), t)

    def test_day_after_lock_days_is_locked(self, db, two_institutes):
        t = date(2026, 6, 20)
        assert records.is_locked(db.cursor(), 1, t - timedelta(days=8), t)

    def test_lock_days_zero_locks_yesterday(self, db, two_institutes):
        db.execute("UPDATE institutes SET lock_days = 0 WHERE id = 1")
        t = date(2026, 6, 20)
        assert records.is_locked(db.cursor(), 1, t - timedelta(days=1), t)
        assert not records.is_locked(db.cursor(), 1, t, t)


@needs_app
class TestEndpoints:
    @pytest.fixture(autouse=True)
    def _restore(self):
        original = _app.attendance_system.conn
        yield
        _app.attendance_system.conn = original

    @pytest.fixture
    def world(self, db, two_institutes):
        _app.attendance_system.conn = db
        db.execute("INSERT INTO users (username, name, password_hash, role, is_active, "
                   "institute_id) VALUES ('ng_teacher','t','x','teacher',1,1)")
        tid = db.execute("SELECT id FROM users WHERE username='ng_teacher'").fetchone()[0]
        db.execute("INSERT INTO teacher_batches (user_id, course_id) VALUES (?, 1)", (tid,))
        db.commit()
        return {
            "sid": two_institutes["students"]["NG001"],
            "teacher": session_for("teacher", 1, user_id=tid),
            "admin": session_for("admin", 1),
            "old": _working_day(30).isoformat(),
            "loop": asyncio.new_event_loop(),
        }

    def _mark(self, w, session, **kw):
        body = {"course_id": 1, "date": w["old"], "status": "present",
                "student_ids": [w["sid"]], **kw}
        return w["loop"].run_until_complete(_app.bulk_mark_attendance_api(body, session))

    def _code(self, w, session, **kw):
        try:
            self._mark(w, session, **kw)
        except _app.HTTPException as e:
            return e.status_code
        return 200

    def _rows(self, db, day):
        return db.execute("SELECT COUNT(*) FROM attendance WHERE date = ?", (day,)).fetchone()[0]

    def test_teacher_blocked_on_locked_day(self, world, db):
        assert self._code(world, world["teacher"]) == 409
        assert self._rows(db, world["old"]) == 0

    def test_admin_on_locked_day_needs_reason(self, world, db):
        assert self._code(world, world["admin"], reason="") == 400
        assert self._rows(db, world["old"]) == 0
        assert self._code(world, world["admin"], reason="Fingerprint outage") == 200
        assert self._rows(db, world["old"]) == 1

    def test_recent_day_still_open_to_teacher(self, world, db):
        d = _working_day(1).isoformat()
        assert self._code(world, world["teacher"], date=d) == 200

    def test_future_date_refused(self, world):
        d = (date.today() + timedelta(days=3)).isoformat()
        assert self._code(world, world["teacher"], date=d) == 400

    def test_audit_lists_student_ids(self, world, db):
        self._mark(world, world["admin"], reason="Outage")
        details = db.execute(
            "SELECT details FROM audit_log WHERE action = 'bulk_mark'").fetchone()[0]
        assert f"students=[{world['sid']}]" in details

    def test_grievance_on_locked_day_becomes_correction(self, world, db):
        db.execute("INSERT INTO grievances (student_id, course_id, date, reason, status) "
                   "VALUES (?, 1, ?, 'I was there', 'pending')", (world["sid"], world["old"]))
        db.commit()
        gid = db.execute("SELECT id FROM grievances").fetchone()[0]
        r = world["loop"].run_until_complete(_app.act_on_grievances(
            {"ids": [gid], "action": "approve"}, world["teacher"]))
        assert r["success"] and "admin" in r["message"].lower()
        assert self._rows(db, world["old"]) == 0
        cid, status_to = db.execute(
            "SELECT id, status_to FROM correction_requests WHERE grievance_id = ?",
            (gid,)).fetchone()
        assert status_to == "present"
        st, note = db.execute("SELECT status, review_note FROM grievances WHERE id = ?",
                              (gid,)).fetchone()
        assert st == "pending" and note == f"Sent to admin as correction #{cid}"


def test_kiosk_path_unaffected():
    src = open(os.path.join(ROOT, "attendance_manager.py"), encoding="utf-8").read()
    assert "is_locked" not in src
    main = open(os.path.join(ROOT, "main_with_face_recognition.py"), encoding="utf-8").read()
    i = main.find('@app.post("/api/detect_attendance_slots")')
    j = main.find("\n@app.", i + 10)
    assert "is_locked" not in main[i:j]


def test_apply_marks_never_touches_cursor_connection():
    # The Postgres cursor wrapper has no .connection attribute.
    src = open(os.path.join(ROOT, "records.py"), encoding="utf-8").read()
    assert ".connection" not in src


@needs_app
class TestFixRound1:
    @pytest.fixture(autouse=True)
    def _restore(self):
        original = _app.attendance_system.conn
        yield
        _app.attendance_system.conn = original

    def test_manual_session_cannot_skip_admin_reason(self, db, two_institutes):
        _app.attendance_system.conn = db
        sid = two_institutes["students"]["NG001"]
        old = _working_day(30).isoformat()
        loop = asyncio.new_event_loop()
        body = {"student_id": sid, "date": old}
        with pytest.raises(_app.HTTPException) as e:
            loop.run_until_complete(_app.mark_manual_session_attendance_api(dict(body), session_for("admin", 1)))
        assert e.value.status_code == 400
        r = loop.run_until_complete(_app.mark_manual_session_attendance_api(
            {**body, "reason": "Outage"}, session_for("admin", 1)))
        assert r["success"]

    def test_grievance_audit_lists_student_ids_and_corrections(self, db, two_institutes):
        _app.attendance_system.conn = db
        sid = two_institutes["students"]["NG001"]
        loop = asyncio.new_event_loop()
        old, new = _working_day(30).isoformat(), _working_day(1).isoformat()
        for d in (old, new):
            db.execute("INSERT INTO grievances (student_id, course_id, date, reason, status) "
                       "VALUES (?, 1, ?, 'there', 'pending')", (sid, d))
        db.commit()
        ids = [r[0] for r in db.execute("SELECT id FROM grievances ORDER BY id")]
        # a teacher: an admin marks a locked day directly instead of filing a correction
        db.execute("INSERT INTO users (username, name, password_hash, role, is_active, "
                   "institute_id) VALUES ('g_teacher','t','x','teacher',1,1)")
        tid = db.execute("SELECT id FROM users WHERE username='g_teacher'").fetchone()[0]
        db.execute("INSERT INTO teacher_batches (user_id, course_id) VALUES (?, 1)", (tid,))
        loop.run_until_complete(_app.act_on_grievances(
            {"ids": ids, "action": "approve"}, session_for("teacher", 1, user_id=tid)))
        details = db.execute(
            "SELECT details FROM audit_log WHERE action = 'grievance_action'").fetchone()[0]
        cid = db.execute("SELECT id FROM correction_requests").fetchone()[0]
        assert f"students=[{sid}]" in details
        assert f"'correction': {cid}" in details


def test_teacher_page_prompts_admin_for_locked_day_reason():
    """An admin's bulk-mark on a locked day gets 400 'reason required'; the page
    must ask for one and resend, or the admin has no way to edit the day."""
    detail = "A reason is required to change a locked day"
    assert detail in open(os.path.join(ROOT, "main_with_face_recognition.py"), encoding="utf-8").read()
    src = open(os.path.join(ROOT, "templates", "teacher.html"), encoding="utf-8").read()
    fn = src[src.index("async function bulkMark"):src.index("// ---------- Holidays")]
    assert detail in fn
    assert re.search(r"reason:\s*why\.trim\(\)", fn.split(detail, 1)[1].split("/api/corrections")[0])
