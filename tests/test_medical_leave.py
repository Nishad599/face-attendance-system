"""Medical leave: a teacher records it after seeing a certificate; it is excused, not counted."""

import asyncio
import os
import sys
from datetime import timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from conftest import session_for                  # noqa: E402
import records                                    # noqa: E402
import reports                                    # noqa: E402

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

pytestmark = pytest.mark.skipif(_app is None, reason="run from venv_win")


@pytest.fixture
def w(db, two_institutes):
    orig = _app.attendance_system.conn
    _app.attendance_system.conn = db
    for name, cid in (("t1", 1), ("t2", 2)):
        db.execute("INSERT INTO users (username, name, password_hash, role, is_active, "
                   "institute_id) VALUES (?, 't', 'x', 'teacher', 1, ?)", (name, cid))
    ids = {n: db.execute("SELECT id FROM users WHERE username=?", (n,)).fetchone()[0]
           for n in ("t1", "t2")}
    db.execute("INSERT INTO teacher_batches (user_id, course_id) VALUES (?, 1)", (ids["t1"],))
    db.execute("INSERT INTO teacher_batches (user_id, course_id) VALUES (?, 2)", (ids["t2"],))
    db.commit()
    today = records.today_ist()
    yield {
        "db": db,
        "sid": two_institutes["students"]["NG001"],
        "teacher": session_for("teacher", 1, user_id=ids["t1"]),
        "other_teacher": session_for("teacher", 2, user_id=ids["t2"]),
        "admin": session_for("admin", 1, user_id=900),
        "other_admin": session_for("admin", 2, user_id=901),
        "today": today,
        "loop": asyncio.new_event_loop(),
    }
    _app.attendance_system.conn = orig


def run(w, coro):
    return w["loop"].run_until_complete(coro)


def code(w, coro):
    try:
        run(w, coro)
    except _app.HTTPException as e:
        return e.status_code
    return 200


def body(w, back=3, span=2, **kw):
    end = w["today"] - timedelta(days=back)
    start = end - timedelta(days=span - 1)
    return {"student_id": w["sid"], "start_date": start.isoformat(),
            "end_date": end.isoformat(), "reason": "Fever", "certificate_no": "MC-77", **kw}


def record(w, session=None, **kw):
    return run(w, _app.record_medical_leave(body(w, **kw), session or w["teacher"]))


def test_teacher_records_past_medical_leave_and_rate_rises(w):
    db, sid = w["db"], w["sid"]
    cur = db.cursor()
    start, end = w["today"] - timedelta(days=14), w["today"] - timedelta(days=1)
    slots = reports.slots_per_day(cur, 1)
    hol = reports._holiday_dates(cur, 1)
    join = db.execute("SELECT joining_date FROM students WHERE id=?", (sid,)).fetchone()[0]
    before = reports._student_figures(cur, sid, start, end, hol, join, slots)
    r = run(w, _app.record_medical_leave(
        {"student_id": sid, "start_date": start.isoformat(), "end_date": end.isoformat(),
         "reason": "Dengue", "certificate_no": "C1"}, w["teacher"]))
    assert r["success"] is True
    row = db.execute("SELECT status, leave_type, reviewed_by, recorded_by, reviewed_at "
                     "FROM leave_requests WHERE id=?", (r["id"],)).fetchone()
    assert row[0] == "approved" and row[1] == "medical"
    assert row[2] == row[3] == w["teacher"]["user_info"]["id"] and row[4]
    after = reports._student_figures(cur, sid, start, end, hol, join, slots)
    assert after["slots_expected"] < before["slots_expected"]
    assert after["leave_days"] > before["leave_days"]


def test_future_end_date_refused(w):
    r = record(w, back=-1)
    assert r["success"] is False
    assert w["db"].execute("SELECT COUNT(*) FROM leave_requests").fetchone()[0] == 0


def test_student_cannot_create_medical_leave(w):
    s = session_for("student", 1, user_id=w["sid"])
    s["user_info"]["course_id"] = 1
    d = (w["today"] + timedelta(days=2)).isoformat()
    r = run(w, _app.request_leave({"start_date": d, "end_date": d, "reason": "x",
                                   "leave_type": "medical"}, s))
    assert r["success"] is True
    assert w["db"].execute("SELECT leave_type FROM leave_requests").fetchone()[0] == "personal"


def test_medical_leave_allowed_on_locked_days(w):
    r = record(w, back=60, span=1)
    assert r["success"] is True
    assert records.is_locked(w["db"].cursor(), 1, w["today"] - timedelta(days=60), w["today"])


def test_other_batch_teacher_gets_403(w):
    assert code(w, _app.record_medical_leave(body(w), w["other_teacher"])) == 403
    assert code(w, _app.record_medical_leave(body(w), w["other_admin"])) == 403
    assert code(w, _app.record_medical_leave(body(w), w["admin"])) == 200


def test_only_recorder_or_admin_can_cancel(w):
    lid = record(w)["id"]
    assert code(w, _app.cancel_medical_leave(lid, w["other_teacher"])) == 403
    assert code(w, _app.cancel_medical_leave(lid, w["other_admin"])) == 403
    assert w["db"].execute("SELECT status FROM leave_requests WHERE id=?", (lid,)).fetchone()[0] == "approved"
    assert code(w, _app.cancel_medical_leave(lid, w["admin"])) == 200
    assert w["db"].execute("SELECT status FROM leave_requests WHERE id=?", (lid,)).fetchone()[0] == "cancelled"
    lid2 = record(w, back=20)["id"]
    assert code(w, _app.cancel_medical_leave(lid2, w["teacher"])) == 200


def test_no_document_fields_stored(w):
    lid = record(w, document="data:image/png;base64,AAAA", diagnosis="flu")["id"]
    cols = {c[1] for c in w["db"].execute("PRAGMA table_info(leave_requests)")}
    assert not {"document", "file", "diagnosis", "attachment"} & cols
    row = w["db"].execute("SELECT reason, certificate_no FROM leave_requests WHERE id=?", (lid,)).fetchone()
    assert tuple(row) == ("Fever", "MC-77")
