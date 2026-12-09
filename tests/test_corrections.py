"""Correction requests: a teacher asks, an admin decides, approval applies the change."""

import asyncio
import os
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

pytestmark = pytest.mark.skipif(_app is None, reason="run from venv_win")


def _working_day(offset):
    d = date.today() - timedelta(days=offset)
    while d.weekday() == 6:
        d -= timedelta(days=1)
    return d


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
    yield {
        "sid": two_institutes["students"]["NG001"],
        "teacher": session_for("teacher", 1, user_id=ids["t1"]),
        "other_teacher": session_for("teacher", 2, user_id=ids["t2"]),
        "admin": session_for("admin", 1, user_id=900),
        "other_admin": session_for("admin", 2, user_id=901),
        "super": session_for("superadmin", None, user_id=902),
        "old": _working_day(30).isoformat(),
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


def body(w, **kw):
    return {"course_id": 1, "date": w["old"], "student_ids": [w["sid"]],
            "status": "present", "reason": "Scanner was down", **kw}


def file(w, session=None, **kw):
    return run(w, _app.create_correction_api(body(w, **kw), session or w["teacher"]))


def act(w, cid, session, action="approve", note=None):
    return run(w, _app.correction_action_api(cid, {"action": action, "note": note}, session))


def rows(db, day):
    return db.execute("SELECT COUNT(*) FROM attendance WHERE date = ?", (day,)).fetchone()[0]


def test_teacher_creates_correction_for_locked_day(w, db):
    cid = file(w)["id"]
    assert db.execute("SELECT status, requested_by FROM correction_requests WHERE id=?",
                      (cid,)).fetchone() == ("pending", w["teacher"]["user_info"]["id"])
    assert db.execute("SELECT COUNT(*) FROM audit_log WHERE action='correction_request'"
                      ).fetchone()[0] == 1
    assert rows(db, w["old"]) == 0
    listed = run(w, _app.list_corrections_api("pending", w["teacher"]))["corrections"]
    assert [c["id"] for c in listed] == [cid]


def test_correction_for_open_day_refused(w):
    assert code(w, _app.create_correction_api(
        body(w, date=_working_day(1).isoformat()), w["teacher"])) == 400


def test_empty_reason_refused(w):
    assert code(w, _app.create_correction_api(body(w, reason=" "), w["teacher"])) == 400


def test_admin_approval_applies_marks_and_audits(w, db):
    cid = file(w)["id"]
    act(w, cid, w["admin"], note="ok")
    assert rows(db, w["old"]) == 1
    assert db.execute("SELECT status, reviewed_by FROM correction_requests WHERE id=?",
                      (cid,)).fetchone() == ("approved", 900)
    d = db.execute("SELECT details FROM audit_log WHERE action='correction_action'").fetchone()[0]
    assert f"correction={cid}" in d and f"students=[{w['sid']}]" in d
    assert code(w, _app.correction_action_api(cid, {"action": "approve"}, w["admin"])) == 409


def test_reject_changes_nothing(w, db):
    cid = file(w)["id"]
    act(w, cid, w["admin"], "reject", "no")
    assert rows(db, w["old"]) == 0
    assert db.execute("SELECT status, review_note FROM correction_requests WHERE id=?",
                      (cid,)).fetchone() == ("rejected", "no")


def test_cannot_approve_own_request(w):
    cid = file(w, w["admin"])["id"]
    assert code(w, _app.correction_action_api(cid, {"action": "approve"}, w["admin"])) == 403


def test_teacher_cannot_approve(w):
    # The route's guard is require_admin_access; check it and that the route uses it.
    with pytest.raises(_app.HTTPException) as e:
        _app.require_admin_access(w["teacher"])
    assert e.value.status_code == 403
    src = open(os.path.join(ROOT, "main_with_face_recognition.py"), encoding="utf-8").read()
    i = src.index("async def correction_action_api")
    assert "Depends(require_admin_access)" in src[i:i + 300]


def test_other_institute_admin_gets_403(w):
    cid = file(w)["id"]
    assert code(w, _app.correction_action_api(cid, {"action": "approve"}, w["other_admin"])) == 403


def test_other_batch_teacher_gets_403(w):
    assert code(w, _app.create_correction_api(body(w), w["other_teacher"])) == 403


def test_superadmin_can_approve(w, db):
    cid = file(w)["id"]
    act(w, cid, w["super"])
    assert rows(db, w["old"]) == 1


def _grievance(w, db):
    db.execute("INSERT INTO grievances (student_id, course_id, date, reason, status) "
               "VALUES (?, 1, ?, 'I was there', 'pending')", (w["sid"], w["old"]))
    db.commit()
    return db.execute("SELECT id FROM grievances").fetchone()[0]


@pytest.mark.parametrize("action,status", [("approve", "approved"), ("reject", "rejected")])
def test_approved_grievance_correction_marks_grievance_resolved(w, db, action, status):
    gid = _grievance(w, db)
    for _ in range(2):  # re-approving must not file a second correction
        run(w, _app.act_on_grievances({"ids": [gid], "action": "approve"}, w["teacher"]))
    cid = db.execute("SELECT id FROM correction_requests WHERE grievance_id=?", (gid,)).fetchall()
    assert len(cid) == 1
    act(w, cid[0][0], w["admin"], action, "n")
    assert db.execute("SELECT status, review_note FROM grievances WHERE id=?",
                      (gid,)).fetchone() == (status, "n")
    assert rows(db, w["old"]) == (1 if action == "approve" else 0)


@pytest.mark.parametrize("who", ["admin", "super"])
def test_admin_approving_locked_grievance_marks_directly(w, db, who):
    gid = _grievance(w, db)
    run(w, _app.act_on_grievances({"ids": [gid], "action": "approve"}, w[who]))
    assert db.execute("SELECT COUNT(*) FROM correction_requests").fetchone()[0] == 0
    assert db.execute("SELECT status FROM grievances WHERE id=?", (gid,)).fetchone()[0] == "approved"
    assert db.execute("SELECT manual_reason FROM attendance WHERE date=?",
                      (w["old"],)).fetchone()[0] == "I was there"
    d = db.execute("SELECT details FROM audit_log WHERE action='grievance_action'").fetchone()[0]
    assert f"students=[{w['sid']}]" in d
