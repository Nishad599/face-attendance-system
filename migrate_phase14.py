"""Phase 14 migration: locked records, medical leave, corrections.

    institutes.lock_days          days after which attendance is locked (7)
    institutes.min_attendance_pct minimum attendance percentage (75)
    leave_requests.leave_type     'personal' | 'medical'
    leave_requests.certificate_no medical certificate number
    leave_requests.recorded_by    user who recorded a leave on a student's behalf
    correction_requests           requests to change locked attendance

Idempotent — safe to run multiple times. Backs up SQLite first.
"""

import os
from datetime import datetime

from db import get_connection, is_postgres, column_exists, table_exists

DB_PATH = "attendance.db"

COLUMNS = [
    ("institutes", "lock_days", "INTEGER DEFAULT 7"),
    ("institutes", "min_attendance_pct", "REAL DEFAULT 75"),
    ("leave_requests", "leave_type", "TEXT DEFAULT 'personal'"),
    ("leave_requests", "certificate_no", "TEXT"),
    ("leave_requests", "recorded_by", "INTEGER"),
]

CORRECTIONS_DDL = """
CREATE TABLE IF NOT EXISTS correction_requests (
    id {pk},
    course_id INTEGER NOT NULL,
    date DATE NOT NULL,
    session_type TEXT,
    student_ids TEXT NOT NULL,
    status_to TEXT NOT NULL,
    reason TEXT NOT NULL,
    requested_by INTEGER NOT NULL,
    grievance_id INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    reviewed_by INTEGER,
    reviewed_at TIMESTAMP,
    review_note TEXT,
    created_at TIMESTAMP
)"""


def backup_db():
    if is_postgres():
        return
    if not os.path.exists(DB_PATH):
        print(f"[WARN] {DB_PATH} not found; nothing to migrate yet.")
        return
    os.makedirs("backups", exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = os.path.join("backups", f"attendance.db.migrate14-{stamp}")
    # Online backup, not a file copy: the -wal file holds recent commits.
    import sqlite3
    src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(dest)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()
    print(f"[OK] Backed up SQLite DB -> {dest}")


def main():
    conn = get_connection(DB_PATH)
    for t in ("institutes", "leave_requests"):
        if not table_exists(conn, t):
            print(f"[WARN] {t} does not exist; run earlier migrations first.")
            conn.close()
            return

    todo = [c for c in COLUMNS if not column_exists(conn, c[0], c[1])]
    if todo or not table_exists(conn, "correction_requests"):
        backup_db()
    for table, col, coltype in COLUMNS:
        if column_exists(conn, table, col):
            print(f"[skip] {table}.{col} already exists")
            continue
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {coltype}")
        print(f"[OK] {table}: added column {col}")

    pk = "SERIAL PRIMARY KEY" if is_postgres() else "INTEGER PRIMARY KEY AUTOINCREMENT"
    conn.execute(CORRECTIONS_DDL.format(pk=pk))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_correction_requests_course_status "
                 "ON correction_requests (course_id, status)")
    conn.commit()
    conn.close()
    print("\n[DONE] Phase 14 migration complete.")


if __name__ == "__main__":
    main()
