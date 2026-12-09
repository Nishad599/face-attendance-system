import re
import shutil
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

NEW_COLS = {
    "institutes": {"lock_days", "min_attendance_pct"},
    "leave_requests": {"leave_type", "certificate_no", "recorded_by"},
    "correction_requests": {
        "id", "course_id", "date", "session_type", "student_ids", "status_to",
        "reason", "requested_by", "grievance_id", "status", "reviewed_by",
        "reviewed_at", "review_note", "created_at",
    },
}


def _cols(path, table):
    c = sqlite3.connect(path)
    names = [r[1] for r in c.execute(f"PRAGMA table_info({table})")]
    c.close()
    return names


def test_conftest_schema_has_records_columns(db_path):
    for table, cols in NEW_COLS.items():
        assert cols <= set(_cols(db_path, table)), table


def test_phase14_is_idempotent(db_path, tmp_path, monkeypatch):
    import migrate_phase14
    # Bare pre-phase14 shape: drop the new columns/table by rebuilding from a copy.
    copy = str(tmp_path / "copy.db")
    shutil.copy(db_path, copy)
    c = sqlite3.connect(copy)
    for t, col in (("institutes", "lock_days"), ("institutes", "min_attendance_pct"),
                   ("leave_requests", "leave_type"), ("leave_requests", "certificate_no"),
                   ("leave_requests", "recorded_by")):
        c.execute(f"ALTER TABLE {t} DROP COLUMN {col}")
    c.execute("DROP TABLE correction_requests")
    c.commit()
    c.close()
    monkeypatch.setattr(migrate_phase14, "DB_PATH", copy)
    monkeypatch.chdir(tmp_path)  # backups/ lands in tmp, not the repo
    migrate_phase14.main()
    migrate_phase14.main()
    for table, cols in NEW_COLS.items():
        names = _cols(copy, table)
        assert cols <= set(names)
        assert len(names) == len(set(names))


def test_requirements_pin_reportlab_and_openpyxl():
    text = (ROOT / "requirements.txt").read_text()
    for pkg in ("reportlab", "openpyxl"):
        assert re.search(rf"^{pkg}==", text, re.M), pkg
