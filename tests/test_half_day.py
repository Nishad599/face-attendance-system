"""Half-day attendance (Phase 6).

Morning slots are worth half a day, afternoon slots the other half — so
arriving after lunch scores 0.5 rather than a full day. This is OPT-IN per
batch (`courses.half_day_enabled`) because switching it on changes every
percentage the batch has ever displayed.
"""
from datetime import date

import pytest

import reports


def same_month_pair(work_days):
    """Two working days that share a month.

    The seeded fixture runs backwards from today, so it straddles a month
    boundary for part of every month. A test that marks work_days[0] and
    work_days[1] and then reports on "this month" passes for most of the month
    and fails on the 1st — which is exactly how this was found.
    """
    from collections import defaultdict
    by_month = defaultdict(list)
    for d in work_days:
        by_month[(d.year, d.month)].append(d)
    for days in by_month.values():
        if len(days) >= 2:
            return days[0], days[1]
    raise AssertionError("fixture has no month with two working days")


class TestDayCredit:
    """The pure scoring rule, independent of any database."""

    def test_disabled_always_credits_a_full_day(self):
        assert reports.day_credit(["morning_1"], half_day=False) == 1.0
        assert reports.day_credit(["afternoon_2"], half_day=False) == 1.0

    def test_morning_only_is_half(self):
        assert reports.day_credit(["morning_1"]) == 0.5

    def test_afternoon_only_is_half(self):
        assert reports.day_credit(["afternoon_1"]) == 0.5

    def test_both_halves_make_a_whole(self):
        assert reports.day_credit(["morning_1", "afternoon_2"]) == 1.0

    def test_two_morning_slots_are_still_one_half(self):
        """Both morning slots are the same half of the day — attending both
        must not credit a full day."""
        assert reports.day_credit(["morning_1", "morning_2"]) == 0.5

    def test_all_four_slots_cap_at_one(self):
        assert reports.day_credit(
            ["morning_1", "morning_2", "afternoon_1", "afternoon_2"]) == 1.0

    def test_null_session_type_is_a_whole_day(self):
        """A whole-day manual or bulk mark writes NULL. The student chose
        nothing here — the system did — so it must not cost them half a day."""
        assert reports.day_credit([None]) == 1.0
        assert reports.day_credit([""]) == 1.0

    def test_legacy_plain_morning_value_is_half(self):
        """Old rows default to the bare string 'morning'."""
        assert reports.day_credit(["morning"]) == 0.5

    def test_unrecognised_value_credits_a_full_day(self):
        """Fail open: an unexpected session_type must never penalise."""
        assert reports.day_credit(["evening_1"]) == 1.0
        assert reports.day_credit(["something-odd"]) == 1.0

    def test_case_and_whitespace_tolerant(self):
        assert reports.day_credit(["  MORNING_1 "]) == 0.5
        assert reports.day_credit(["Afternoon_2"]) == 0.5

    def test_empty_list(self):
        assert reports.day_credit([]) == 1.0


class TestSlotRuleReplacesHalfDay:
    """Half-day no longer changes the rate: every report uses slots (4 by default)."""

    def _mark(self, db, sid, day, session_type):
        db.execute(
            "INSERT INTO attendance (student_id, date, time_in, status, session_type, course_id) "
            "VALUES (?, ?, '09:00:00', 'present', ?, 1)",
            (sid, day.strftime("%Y-%m-%d"), session_type),
        )
        db.commit()

    def test_whole_day_student_is_100(self, seeded, db, patched_db):
        today = date.today()
        rep = reports.student_monthly_report(seeded["ids"]["A"], today.year, today.month)
        assert rep["rate"] == 100.0
        assert "half_day" not in rep

    def test_one_slot_is_a_quarter_day(self, seeded, db, patched_db):
        sid = seeded["ids"]["C"]
        day = seeded["work_days"][0]
        self._mark(db, sid, day, "morning_1")
        rep = reports.student_monthly_report(sid, day.year, day.month)
        assert rep["present_days"] == 0.2          # 1 slot / 4, 1 dp
        assert rep["slots_attended"] == 1

    def test_half_day_flag_does_not_change_the_rate(self, seeded, db, patched_db):
        sid = seeded["ids"]["C"]
        day = seeded["work_days"][0]
        self._mark(db, sid, day, "morning_1")
        before = reports.student_monthly_report(sid, day.year, day.month)["rate"]
        db.execute("UPDATE courses SET half_day_enabled = 1 WHERE id = 1")
        db.commit()
        assert reports.student_monthly_report(sid, day.year, day.month)["rate"] == before

    def test_partial_days_are_reported_separately(self, seeded, db, patched_db):
        sid = seeded["ids"]["C"]
        d1, d2 = same_month_pair(seeded["work_days"])
        self._mark(db, sid, d1, "morning_1")
        self._mark(db, sid, d2, "afternoon_2")
        rep = reports.student_monthly_report(sid, d1.year, d1.month)
        assert rep["partial_days"] == 2
        assert d1.strftime("%d %b (%a)") not in rep["absent_dates"]

    def test_cumulative_report_uses_slots(self, seeded, db, patched_db):
        sid = seeded["ids"]["C"]
        self._mark(db, sid, seeded["work_days"][0], "morning_1")
        rep = reports.student_cumulative_report(sid)
        assert rep["slots_attended"] == 1
