"""Attendance record rules: the lock window and the shared write path.

After `lock_days` a day's attendance can't be changed directly; teachers file a
correction request and an admin decides. Kiosk marking never calls is_locked.
"""

import json
from datetime import date, datetime
from typing import List, Optional

import pytz

import timetable

_IST = pytz.timezone("Asia/Kolkata")
DEFAULT_LOCK_DAYS = 7


def today_ist() -> date:
    return datetime.now(_IST).date()


def lock_days(cur, course_id: int) -> int:
    row = cur.execute(
        "SELECT i.lock_days FROM courses c JOIN institutes i ON i.id = c.institute_id "
        "WHERE c.id = ?", (course_id,)).fetchone()
    return int(row[0]) if row and row[0] is not None else DEFAULT_LOCK_DAYS


def is_locked(cur, course_id: int, day: date, today: date) -> bool:
    return (today - day).days > lock_days(cur, course_id)


def apply_marks(cur, course_id: int, day: str, session_type: Optional[str],
                student_ids: List[int], status: str, reason: str) -> List[int]:
    """Insert present rows / delete rows for already-validated students.

    Returns the ids actually changed. Does not commit.
    """
    now_time = datetime.now(_IST).strftime("%H:%M:%S")
    changed = []
    for sid in student_ids:
        if status == "present":
            if session_type:
                exists = cur.execute(
                    "SELECT 1 FROM attendance WHERE student_id = ? AND date = ? AND session_type = ?",
                    (sid, day, session_type)).fetchone()
            else:
                exists = cur.execute(
                    "SELECT 1 FROM attendance WHERE student_id = ? AND date = ?",
                    (sid, day)).fetchone()
            if exists:
                continue
            subject_id = timetable.subject_for_slot(cur, course_id, day, session_type)
            cur.execute(
                "INSERT INTO attendance (student_id, date, time_in, status, is_manual, "
                "manual_reason, session_type, course_id, subject_id) "
                "VALUES (?, ?, ?, 'present', 1, ?, ?, ?, ?)",
                (sid, day, now_time, reason, session_type, course_id, subject_id))
            changed.append(sid)
        else:  # absent -> remove present records
            if session_type:
                cur.execute(
                    "DELETE FROM attendance WHERE student_id = ? AND date = ? AND session_type = ?",
                    (sid, day, session_type))
                n = cur.rowcount
                # The kiosk's "already marked" check reads slot_attendance;
                # leaving its row would block the student from scanning again.
                cur.execute(
                    "DELETE FROM slot_attendance WHERE student_id = ? AND date = ? AND slot_id = ?",
                    (sid, day, session_type))
            else:
                cur.execute(
                    "DELETE FROM attendance WHERE student_id = ? AND date = ?", (sid, day))
                n = cur.rowcount
                cur.execute(
                    "DELETE FROM slot_attendance WHERE student_id = ? AND date = ?", (sid, day))
            if n:
                changed.append(sid)
    return changed


def create_correction(cur, course_id, day, session_type, student_ids, status_to,
                      reason, requested_by, grievance_id=None) -> int:
    if grievance_id is not None:  # re-approving a grievance must not queue a twin
        row = cur.execute("SELECT id FROM correction_requests WHERE grievance_id = ? "
                          "AND status = 'pending'", (grievance_id,)).fetchone()
        if row:
            return row[0]
    cur.execute(
        "INSERT INTO correction_requests (course_id, date, session_type, student_ids, "
        "status_to, reason, requested_by, grievance_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
        (course_id, day, session_type, json.dumps(list(student_ids)), status_to,
         reason, requested_by, grievance_id))
    return cur.lastrowid
