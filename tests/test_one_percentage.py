"""One percentage everywhere: every page, export, alert and analytic reads the
same slot-based figure as reports.student_cumulative_report."""
import asyncio
import csv
import io
import math
import os
import sys
from datetime import date

import pytest

import reports

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
from conftest import session_for                  # noqa: E402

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


@pytest.fixture
def app_db(db):
    original = _app.attendance_system.conn
    _app.attendance_system.conn = db
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()
    _app.attendance_system.conn = original


def _one_slot_a_day(db, seeded):
    """Student B: morning_1 on every working day (25%)."""
    sid = seeded["ids"]["B"]
    db.execute("DELETE FROM attendance WHERE student_id = ?", (sid,))
    for d in seeded["work_days"]:
        db.execute("INSERT INTO attendance (student_id, date, time_in, status, "
                   "session_type, course_id) VALUES (?, ?, '09:00:00', 'present', "
                   "'morning_1', 1)", (sid, d.isoformat()))
    db.commit()
    return sid


def _rate(sid):
    return reports.student_cumulative_report(sid)["rate"]


def _middling_student(db, seeded, minimum=80):
    """Student C on whole-day marks at 75-80% in an institute whose minimum is 80."""
    db.execute("INSERT INTO institutes (id, name, slug, min_attendance_pct) "
               "VALUES (1, 'I', 'i', ?)", (minimum,))
    db.execute("UPDATE courses SET institute_id = 1 WHERE id = 1")
    sid, days = seeded["ids"]["C"], seeded["work_days"]
    k = next(k for k in range(len(days) + 1) if 75 <= k / len(days) * 100 < minimum)
    for d in days[:k]:
        db.execute("INSERT INTO attendance (student_id, date, time_in, status, course_id) "
                   "VALUES (?, ?, '09:00:00', 'present', 1)", (sid, d.isoformat()))
    db.commit()
    assert 75 <= _rate(sid) < minimum
    return sid


@needs_app
def test_student_page_matches_report(seeded, db, patched_db, app_db):
    sid = _one_slot_a_day(db, seeded)
    want = _rate(sid)
    assert want == 25.0
    sysm = _app.attendance_system
    assert sysm.get_student_attendance_data(sid)["stats"]["percentage"] == want
    assert sysm.get_student_slot_attendance_data(sid)["stats"]["percentage"] == want


@needs_app
def test_batch_export_rate_matches_report(seeded, db, patched_db, app_db):
    sid = _one_slot_a_day(db, seeded)
    resp = app_db.run_until_complete(_app.export_batch_attendance(
        1, start=seeded["start"].isoformat(), end=date.today().isoformat(),
        session=session_for("superadmin")))
    rows = list(csv.reader(io.StringIO(resp.body.decode())))
    row = next(r for r in rows if r[0] == "T002")
    assert float(row[-1]) == _rate(sid)


def test_at_risk_uses_slot_rate_and_institute_minimum(seeded, db, patched_db, monkeypatch):
    import analytics_manager
    monkeypatch.setattr(analytics_manager, "get_connection", reports.get_connection)
    sid = _middling_student(db, seeded)
    names = lambda r: {s["student_id"] for s in r["at_risk"]}
    got = analytics_manager.AnalyticsManager().get_at_risk_students(threshold=None, course_id=1)
    assert "T003" in names(got)
    assert next(s for s in got["at_risk"] if s["student_id"] == "T003")["pct"] == _rate(sid)
    # an explicit threshold still wins
    assert "T003" not in names(
        analytics_manager.AnalyticsManager().get_at_risk_students(threshold=75, course_id=1))


@needs_app
def test_student_export_includes_manual_marks(seeded, db, patched_db, app_db):
    sid, (d1, d2) = seeded["ids"]["C"], seeded["work_days"][:2]
    db.execute("INSERT INTO attendance (student_id, date, time_in, status, is_manual, "
               "manual_reason, course_id) VALUES (?, ?, '10:00:00', 'present', 1, "
               "'teacher marked', 1)", (sid, d1.isoformat()))
    db.execute("INSERT INTO attendance (student_id, date, time_in, status, session_type, "
               "course_id) VALUES (?, ?, '09:00:00', 'present', 'morning_1', 1)",
               (sid, d2.isoformat()))
    db.commit()

    async def body():
        r = await _app.export_student_attendance(sid, session_for("superadmin"))
        return b"".join([c async for c in r.body_iterator]).decode()
    rows = list(csv.reader(io.StringIO(app_db.run_until_complete(body()))))
    by_date = {r[3]: r for r in rows[1:]}
    assert by_date[d1.isoformat()][8] == "Manual"
    assert by_date[d1.isoformat()][9] == "teacher marked"
    assert by_date[d2.isoformat()][8] == "Face Recognition"


@needs_app
def test_bulk_export_ignores_other_institutes_holidays(db, two_institutes, app_db):
    db.execute("DELETE FROM holidays WHERE institute_id = 1")   # only institute 2 has the clash day
    db.commit()
    start, end = date.fromisoformat(two_institutes["start"]), date.today()
    days = [date.fromordinal(o) for o in range(start.toordinal(), end.toordinal() + 1)]
    expected = sum(1 for d in days if d.weekday() != 6)          # nothing excused
    resp = app_db.run_until_complete(_app.bulk_export_attendance(
        start.isoformat(), end.isoformat(), "student_summary",
        session=session_for("admin", 1)))

    async def body():
        return b"".join([c async for c in resp.body_iterator]).decode()
    rows = list(csv.reader(io.StringIO(app_db.run_until_complete(body()))))
    row = next(r for r in rows if r[1] == "NG001")
    assert int(row[5]) == expected                               # Absent Days


def test_send_alerts_uses_institute_minimum(seeded, db, patched_db, monkeypatch, capsys):
    import send_alerts
    monkeypatch.setattr(send_alerts, "get_connection", reports.get_connection)
    monkeypatch.setattr(sys, "argv", ["send_alerts.py", "--dry-run", "--batch", "1"])
    _middling_student(db, seeded)
    send_alerts.main()
    assert "t003@test.local" in capsys.readouterr().out


def test_admin_digest_uses_institute_minimum(seeded, db, patched_db, monkeypatch):
    import send_alerts
    monkeypatch.setattr(send_alerts, "get_connection", reports.get_connection)
    monkeypatch.setattr(sys, "argv", ["send_alerts.py", "--dry-run", "--admin-digest"])
    _middling_student(db, seeded, minimum=80)
    db.execute("INSERT INTO users (username, name, email, password_hash, role, is_active, "
               "institute_id) VALUES ('adm', 'adm', 'adm@test.local', 'x', 'admin', 1, 1)")
    db.commit()
    seen = []
    real = reports.institute_report
    monkeypatch.setattr(reports, "institute_report",
                        lambda y, m, thr, course_ids=None: seen.append(thr) or real(y, m, thr, course_ids))
    send_alerts.main()
    assert seen == [80.0]


@pytest.fixture
def old_batch(seeded, db):
    """A batch 200 days old; student C attended only in the last two weeks."""
    from datetime import timedelta
    start = date.today() - timedelta(days=200)
    db.execute("UPDATE courses SET start_date = ? WHERE id = 1", (start.isoformat(),))
    db.execute("UPDATE students SET joining_date = ?", (start.isoformat(),))
    db.execute("DELETE FROM attendance")
    for d in seeded["work_days"]:
        db.execute("INSERT INTO attendance (student_id, date, time_in, status, course_id) "
                   "VALUES (?, ?, '09:00:00', 'present', 1)", (seeded["ids"]["C"], d.isoformat()))
    db.commit()
    sid = seeded["ids"]["C"]
    assert _rate(sid) < 20          # the recent window alone would read ~100
    return sid


@needs_app
def test_long_batch_rates_equal_student_page(seeded, db, patched_db, app_db, old_batch, monkeypatch):
    import analytics_manager
    monkeypatch.setattr(analytics_manager, "get_connection", reports.get_connection)
    sid = old_batch
    page = _app.attendance_system.get_student_attendance_data(sid)["stats"]["percentage"]
    assert page == _rate(sid)

    risk = analytics_manager.AnalyticsManager().get_at_risk_students(threshold=101, course_id=1)
    assert next(s for s in risk["at_risk"] if s["student_id"] == "T003")["pct"] == page

    res = app_db.run_until_complete(_app.teacher_batch_analytics(
        1, session=session_for("superadmin")))
    assert next(s for s in res["per_student"] if s["student_id"] == "T003")["rate"] == page


@pytest.fixture
def strict_institute(seeded, db):
    """Institute minimum above anyone's reach: every counted student is below it."""
    db.execute("INSERT INTO institutes (id, name, slug, min_attendance_pct) VALUES (1, 'I', 'i', 101)")
    db.execute("UPDATE courses SET institute_id = 1 WHERE id = 1")
    db.commit()


def test_reports_default_to_institute_minimum(seeded, db, patched_db, strict_institute):
    t = date.today()
    trep = reports.teacher_monthly_report(1, t.year, t.month)
    assert trep["threshold"] == 101.0
    assert "T001" in {r["roll_no"] for r in trep["at_risk"]}          # A is at 100%
    assert "Below 101%" in reports.teacher_report_email(trep)
    assert reports.student_cumulative_report(seeded["ids"]["A"])["threshold"] == 101.0
    srep = reports.student_monthly_report(seeded["ids"]["A"], t.year, t.month)
    assert "below 101%" in reports.student_report_email(srep)
    irep = reports.institute_report(t.year, t.month)
    assert irep["at_risk_total"] >= 1
    assert "Below minimum" in reports.institute_report_email(irep)
    # an explicit threshold still wins
    assert reports.teacher_monthly_report(1, t.year, t.month, 50)["threshold"] == 50


@needs_app
def test_institute_report_api_defaults_to_institute_minimum(seeded, db, patched_db, app_db,
                                                            strict_institute):
    rep = app_db.run_until_complete(_app.institute_report_api(
        session=session_for("superadmin")))["report"]
    assert "T001" in {s["roll_no"] for b in rep["batches"] for s in b["at_risk"]}   # A is at 100%
    resp = app_db.run_until_complete(_app.institute_export(session=session_for("superadmin")))
    assert "Below minimum" in resp.body.decode()


def test_dashboard_at_risk_uses_server_default():
    src = open(os.path.join(ROOT, "templates", "dashboard.html"), encoding="utf-8").read()
    assert "at-risk?threshold=" not in src
    js = open(os.path.join(ROOT, "static", "js", "insights.js"), encoding="utf-8").read()
    assert "threshold=75" not in js
    people = open(os.path.join(ROOT, "templates", "people.html"), encoding="utf-8").read()
    assert "days to reach 75%" not in people


def test_leaderboard_keeps_attended_days_inside_leave(seeded, db, patched_db, monkeypatch):
    """Leave over a day the student attended must not lower the Insights
    leaderboard figure: a present day stays present."""
    import analytics_manager
    from datetime import timedelta
    monkeypatch.setattr(analytics_manager, "get_connection", reports.get_connection)
    sid = seeded["ids"]["C"]
    name = db.execute("SELECT name FROM students WHERE id = ?", (sid,)).fetchone()[0]
    db.execute("DELETE FROM attendance WHERE student_id = ?", (sid,))
    recent = [date.today() - timedelta(days=k) for k in range(1, 12)]
    recent = [d for d in recent if d.weekday() != 6][:4]
    for d in recent[:2]:   # attends 2 of the last 4 working days
        db.execute("INSERT INTO attendance (student_id, date, time_in, status, course_id) "
                   "VALUES (?, ?, '09:00:00', 'present', 1)", (sid, d.isoformat()))
    db.commit()

    def pct():
        board = analytics_manager.AnalyticsManager().get_class_analytics(days=14, course_id=1)
        rows = board["top_performers"] + board["low_attendance"]
        return next(r["pct"] for r in rows if r["name"] == name)

    before = pct()
    db.execute("INSERT INTO leave_requests (student_id, course_id, start_date, end_date, reason, "
               "status, created_at) VALUES (?, 1, ?, ?, 'x', 'approved', CURRENT_TIMESTAMP)",
               (sid, recent[0].isoformat(), recent[0].isoformat()))
    db.commit()
    assert pct() == before


@needs_app
def test_calendar_and_teacher_analytics_report_the_minimum(seeded, db, patched_db, app_db):
    db.execute("INSERT INTO institutes (id, name, slug, min_attendance_pct) VALUES (1, 'I', 'i', 80)")
    db.execute("UPDATE courses SET institute_id = 1 WHERE id = 1")
    db.commit()
    sid = seeded["ids"]["B"]
    cal = app_db.run_until_complete(_app.student_calendar(
        session={"user_type": "student", "user_info": {"id": sid}}))
    assert cal["summary"]["minimum"] == 80
    an = app_db.run_until_complete(_app.teacher_batch_analytics(1, session=session_for("admin", 1)))
    assert an["summary"]["minimum"] == 80
