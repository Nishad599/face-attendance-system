"""Register, defaulter list, certificate: figures match reports; tenancy holds."""

import asyncio
import io
import os
import sys
from datetime import timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from conftest import session_for                  # noqa: E402
import records                                    # noqa: E402
import records_export as rx                       # noqa: E402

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
    today = records.today_ist()
    sid, sp = two_institutes["students"]["NG001"], two_institutes["students"]["SP001"]
    # a second student in batch 1 who never attends: the defaulter
    db.execute("INSERT INTO students (student_id, name, email, course_id, status, joining_date) "
               "VALUES ('NG002', 'Student NG002', 'n2@t.local', 1, 'active', ?)",
               (two_institutes["start"],))
    for st in ("morning_2", "afternoon_1", "afternoon_2"):
        db.execute("INSERT INTO session_configs (course_id, session_type, start_time, end_time, "
                   "is_active) VALUES (1, ?, '10:00:00', '11:00:00', 1)", (st,))
    db.execute("UPDATE institutes SET address = '1 Main Road', min_attendance_pct = 60 WHERE id = 1")
    # last month, so every cell below exists whatever today is: 4 non-Sundays + a holiday
    db.execute("UPDATE students SET joining_date = '2020-01-01'")
    last = today.replace(day=1) - timedelta(days=1)
    d, days = last.replace(day=1), []
    while len(days) < 5:
        if d.weekday() != 6:
            days.append(d)
        d += timedelta(days=1)
    full, part, gone, leave, hol = days
    ins = ("INSERT INTO attendance (student_id, date, session_type, status, course_id) "
           "VALUES (?, ?, ?, 'present', 1)")
    db.execute(ins, (sid, full.isoformat(), None))
    db.execute(ins, (sid, part.isoformat(), "morning_1"))
    db.execute("INSERT INTO leave_requests (student_id, start_date, end_date, status, reason) "
               "VALUES (?, ?, ?, 'approved', 'x')", (sid, leave.isoformat(), leave.isoformat()))
    db.execute("INSERT INTO holidays (date, name, type, course_id, institute_id) "
               "VALUES (?, 'H', 'institute', NULL, 1)", (hol.isoformat(),))
    db.commit()
    yield {"db": db, "sid": sid, "sp": sp, "today": today, "full": full, "part": part,
           "gone": gone, "leave": leave, "hol": hol, "last": last,
           "t1": session_for("teacher", 1, user_id=1), "t2": session_for("teacher", 2, user_id=2),
           "admin": session_for("admin", 1, user_id=900), "loop": asyncio.new_event_loop()}
    _app.attendance_system.conn = orig


def run(w, coro):
    return w["loop"].run_until_complete(coro)


def code(w, coro):
    try:
        run(w, coro)
    except _app.HTTPException as e:
        return e.status_code
    return 200


@pytest.fixture(autouse=True)
def _teachers(w):
    # teachers need batch assignments for assert_course_allowed
    for uid, cid in ((1, 1), (2, 2)):
        w["db"].execute("INSERT OR IGNORE INTO users (id, username, name, password_hash, role, "
                        "is_active, institute_id) VALUES (?, ?, 't', 'x', 'teacher', 1, ?)",
                        (uid, f"tt{uid}", cid))
        w["db"].execute("INSERT INTO teacher_batches (user_id, course_id) VALUES (?, ?)", (uid, cid))
    w["db"].commit()


def month(w):
    return w["today"].year, w["today"].month


def test_register_cells(w):
    data = rx.monthly_register(w["db"].cursor(), 1, w["last"].year, w["last"].month)
    row = next(r for r in data["rows"] if r["roll_no"] == "NG001")
    assert data["institute"] == "Northgate Institute" and data["batch"] == "NG-BATCH"
    assert row["cells"][w["full"]] == "P"
    assert row["cells"][w["part"]] == "1/4"
    assert row["cells"][w["gone"]] == "A"
    assert row["cells"][w["leave"]] == "L"
    assert row["cells"][w["hol"]] == "H"
    assert next(r for r in data["rows"] if r["roll_no"] == "NG002")["slots_attended"] == 0


def test_register_fully_attended_leave_day_is_p(w):
    w["db"].execute("INSERT INTO leave_requests (student_id, start_date, end_date, status, reason) "
                    "VALUES (?, ?, ?, 'approved', 'x')", (w["sid"], w["full"].isoformat(),
                                                          w["full"].isoformat()))
    w["db"].commit()
    data = rx.monthly_register(w["db"].cursor(), 1, w["last"].year, w["last"].month)
    assert next(r for r in data["rows"] if r["roll_no"] == "NG001")["cells"][w["full"]] == "P"


def test_calendar_fully_attended_leave_day_is_present(w):
    db, sid, full = w["db"], w["sid"], w["full"]
    db.execute("INSERT INTO leave_requests (student_id, start_date, end_date, status, reason) "
               "VALUES (?, ?, ?, 'approved', 'x')", (sid, full.isoformat(), full.isoformat()))
    db.commit()
    s = session_for("student", 1, user_id=sid)
    days = run(w, _app.student_calendar(full.year, full.month, s))["days"]
    by = {x["date"]: x["status"] for x in days}
    assert by[full.isoformat()] == "present"
    assert by[w["leave"].isoformat()] == "leave"


def test_defaulters_sorted_and_threshold_from_institute(w):
    d = rx.defaulter_list(w["db"].cursor(), 1, records.today_ist() - timedelta(days=20), w["today"])
    assert d["threshold"] == 60.0
    rates = [r["rate"] for r in d["rows"]]
    assert rates == sorted(rates) and rates and all(x < 60 for x in rates)
    assert d["rows"][0]["roll_no"] in ("NG001", "NG002")


def test_certificate_fields(w):
    from datetime import date
    start = date.today() - timedelta(days=20)        # the seeded course start
    c = rx.certificate(w["db"].cursor(), w["sid"], start, w["today"])
    assert c["institute"] == "Northgate Institute" and c["address"] == "1 Main Road"
    assert c["roll_no"] == "NG001" and c["batch"] == "NG-BATCH"
    assert c["issued"] == w["today"] and c["working_days"] > 0
    import reports
    fig = reports.student_figures_to_date(w["db"].cursor(), w["sid"], w["today"])
    assert c["rate"] == fig["rate"] and c["slots_attended"] == fig["slots_attended"]


def test_pdfs_are_pdfs(w):
    cur = w["db"].cursor()
    reg = rx.monthly_register(cur, 1, *month(w))
    dl = rx.defaulter_list(cur, 1, w["today"] - timedelta(days=20), w["today"])
    cert = rx.certificate(cur, w["sid"], w["today"] - timedelta(days=20), w["today"])
    for b in (rx.register_pdf(reg), rx.defaulters_pdf(dl), rx.certificate_pdf(cert)):
        assert b.startswith(b"%PDF")


def test_xlsx_opens(w):
    from openpyxl import load_workbook
    cur = w["db"].cursor()
    reg = rx.monthly_register(cur, 1, *month(w))
    ws = load_workbook(io.BytesIO(rx.register_xlsx(reg))).active
    assert ws.max_row == 1 + len(reg["rows"]) and ws["A1"].value == "Roll"
    dl = rx.defaulter_list(cur, 1, w["today"] - timedelta(days=20), w["today"])
    ws = load_workbook(io.BytesIO(rx.defaulters_xlsx(dl))).active
    assert ws.max_row == 1 + len(dl["rows"])


def test_endpoints_return_attachments(w):
    m = f"{w['today'].year}-{w['today'].month:02d}"
    r = run(w, _app.report_register(1, m, "pdf", w["t1"]))
    assert r.media_type == "application/pdf" and "attachment" in r.headers["content-disposition"]
    assert r.body.startswith(b"%PDF")
    r = run(w, _app.report_defaulters(1, None, None, "xlsx", w["admin"]))
    assert "spreadsheetml" in r.media_type
    r = run(w, _app.report_certificate(w["sid"], None, None, w["admin"]))
    assert r.body.startswith(b"%PDF")


def test_register_other_batch_403(w):
    m = f"{w['today'].year}-{w['today'].month:02d}"
    assert code(w, _app.report_register(1, m, "pdf", w["t2"])) == 403
    assert code(w, _app.report_defaulters(2, None, None, "pdf", w["admin"])) == 403


def test_certificate_other_institute_403(w):
    assert code(w, _app.report_certificate(w["sp"], None, None, w["admin"])) == 403


def test_student_certificate_is_self_only(w):
    r = run(w, _app.student_certificate(None, None, session_for("student", 1, user_id=w["sid"])))
    assert b"NG001" in r.headers["content-disposition"].encode()
    # a student cannot name another: the endpoint takes no id, and uses the session's own
    r2 = run(w, _app.student_certificate(None, None, session_for("student", 2, user_id=w["sp"])))
    assert b"SP001" in r2.headers["content-disposition"].encode()


def test_bad_month_or_format_400(w):
    assert code(w, _app.report_register(1, "2026-13", "pdf", w["t1"])) == 400
    assert code(w, _app.report_register(1, "nope", "pdf", w["t1"])) == 400
    assert code(w, _app.report_register(1, "2026-01", "doc", w["t1"])) == 400
    assert code(w, _app.report_defaulters(1, "bad", None, "pdf", w["t1"])) == 400


def test_pdfs_survive_markup_characters(w):
    w["db"].execute("UPDATE students SET name = 'Tom <b & Co' WHERE id = ?", (w["sid"],))
    w["db"].execute("UPDATE courses SET name = 'A<i>&B' WHERE id = 1")
    w["db"].execute("UPDATE institutes SET name = 'N<g & S', address = '<1> Main & Rd' WHERE id = 1")
    w["db"].commit()
    cur, start = w["db"].cursor(), w["today"] - timedelta(days=20)
    assert rx.certificate_pdf(rx.certificate(cur, w["sid"], start, w["today"])).startswith(b"%PDF")
    assert rx.register_pdf(rx.monthly_register(cur, 1, *month(w))).startswith(b"%PDF")
    assert rx.defaulters_pdf(rx.defaulter_list(cur, 1, start, w["today"])).startswith(b"%PDF")
