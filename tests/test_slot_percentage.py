"""One official percentage: slots attended / slots expected."""
from datetime import date, datetime, timedelta

import reports

SLOTS = ("morning_1", "morning_2", "afternoon_1", "afternoon_2")


def _configure(db, course_id=1, types=SLOTS):
    for t in types:
        db.execute("INSERT INTO session_configs (course_id, session_type, start_time, "
                   "end_time, is_active) VALUES (?, ?, '09:00:00', '10:00:00', 1)",
                   (course_id, t))
    db.commit()


def _mark(db, sid, day, session_type):
    db.execute("INSERT INTO attendance (student_id, date, time_in, status, session_type, "
               "course_id) VALUES (?, ?, '09:00:00', 'present', ?, 1)",
               (sid, day.strftime("%Y-%m-%d"), session_type))
    db.commit()


def _figs(db, sid, seeded, joining=None, start=None, end=None):
    cur = db.cursor()
    return reports._student_figures(
        cur, sid, start or seeded["start"], end or date.today(),
        reports._holiday_dates(cur, 1), joining or seeded["start"], 4)


def test_one_slot_a_day_is_25_percent(seeded, db, patched_db):
    _configure(db)
    sid = seeded["ids"]["B"]
    db.execute("DELETE FROM attendance WHERE student_id = ?", (sid,))
    for d in seeded["work_days"]:
        _mark(db, sid, d, "morning_1")
    fig = _figs(db, sid, seeded)
    assert fig["rate"] == 25.0
    assert fig["slots_attended"] == len(fig["working"])
    assert fig["slots_expected"] == len(fig["working"]) * 4


def test_whole_day_mark_counts_every_slot(seeded, db, patched_db):
    day = seeded["work_days"][0]
    fig = _figs(db, seeded["ids"]["B"], seeded)    # B: one NULL row on work[0]
    assert fig["per_day"][day] == 4


def test_whole_day_plus_slots_never_exceeds_slots_per_day(seeded, db, patched_db):
    sid, day = seeded["ids"]["B"], seeded["work_days"][0]
    _mark(db, sid, day, "morning_1")
    assert _figs(db, sid, seeded)["per_day"][day] == 4


def test_leave_day_present_stays_present_and_rate_capped(seeded, db, patched_db):
    sid, day = seeded["ids"]["A"], seeded["work_days"][1]
    db.execute("INSERT INTO leave_requests (student_id, start_date, end_date, reason, status) "
               "VALUES (?, ?, ?, 'x', 'approved')", (sid, day.isoformat(), day.isoformat()))
    db.commit()
    fig = _figs(db, sid, seeded)
    assert fig["rate"] <= 100.0
    assert day in fig["working"] and fig["per_day"][day] == 4   # a present day stays present
    assert day not in fig["leave_dates"]


def _leave(db, sid, day):
    db.execute("INSERT INTO leave_requests (student_id, start_date, end_date, reason, status) "
               "VALUES (?, ?, ?, 'x', 'approved')", (sid, day.isoformat(), day.isoformat()))
    db.commit()


def test_leave_over_attended_day_never_lowers_rate(seeded, db, patched_db):
    sid, day = seeded["ids"]["B"], seeded["work_days"][0]    # B: present on work[0] only
    before = _figs(db, sid, seeded)
    assert 0 < before["rate"] < 100
    _leave(db, sid, day)
    after = _figs(db, sid, seeded)
    assert after["rate"] == before["rate"]
    assert after["slots_attended"] == before["slots_attended"]


def test_partial_leave_day_is_excused(seeded, db, patched_db):
    _configure(db)
    sid, day = seeded["ids"]["C"], seeded["work_days"][0]
    _mark(db, sid, day, "morning_1")
    _leave(db, sid, day)
    fig = _figs(db, sid, seeded)
    assert day not in fig["working"] and day in fig["leave_dates"]
    assert fig["leave_days"] == 1


def test_zero_working_days_rate_is_zero(seeded, db, patched_db):
    future = date.today() + timedelta(days=30)
    fig = _figs(db, seeded["ids"]["A"], seeded, joining=future.isoformat())
    assert fig["rate"] == 0.0 and fig["working"] == []


def test_slots_per_day_falls_back_to_four(seeded, db, patched_db):
    cur = db.cursor()
    assert reports.slots_per_day(cur, 1) == 4
    _configure(db, 1, SLOTS[:3])
    assert reports.slots_per_day(cur, 1) == 3


def test_duplicate_session_config_rows_count_once(seeded, db, patched_db):
    _configure(db)
    _configure(db, 1, SLOTS[:1])                  # a duplicate active morning_1 row
    assert reports.slots_per_day(db.cursor(), 1) == 4
    sid = seeded["ids"]["A"]                      # whole-day marks every working day
    cur = db.cursor()
    fig = reports._student_figures(cur, sid, seeded["start"], date.today(),
                                   reports._holiday_dates(cur, 1), seeded["start"],
                                   reports.slots_per_day(cur, 1))
    assert fig["rate"] == 100.0


def test_min_attendance_pct_reads_institute(seeded, db, patched_db):
    cur = db.cursor()
    assert reports.min_attendance_pct(cur, 1) == 75.0
    db.execute("INSERT INTO institutes (id, name, slug, is_active, created_at, "
               "min_attendance_pct) VALUES (9, 'X', 'x', 1, ?, 80)",
               (datetime.now().isoformat(),))
    db.execute("UPDATE courses SET institute_id = 9 WHERE id = 1")
    db.commit()
    assert reports.min_attendance_pct(cur, 1) == 80.0


def test_legacy_and_unknown_session_types_are_whole_day(seeded, db, patched_db):
    sid, d = seeded["ids"]["C"], seeded["work_days"][0]
    _mark(db, sid, d, "morning")          # old-schema default
    _mark(db, sid, d, "morning_1")
    assert _figs(db, sid, seeded)["per_day"][d] == 4
