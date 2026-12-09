"""reset_admin_password.py — set a new password for an institute admin.

For when an admin has forgotten their password and nobody can sign in to
reset it from the web pages. Run it on the server, from the app folder:

    python reset_admin_password.py --list              # which admins exist
    python reset_admin_password.py --username admin    # prompts for the new password

The password is read from a prompt, never from an argument — a command line
ends up in your shell history and in the process list. It also re-activates
the account and lifts any lockout from failed sign-ins.

Only institute admins: the platform owner uses create_superadmin.py, and a
teacher's password can be reset by their admin from the Batches page.
"""

import argparse
import sys

import login_throttle
from auth_utils import hash_password, verify_password
from create_superadmin import read_password
from db import get_connection


def list_admins(conn):
    rows = conn.execute(
        "SELECT u.id, u.username, u.name, i.name, u.is_active FROM users u "
        "LEFT JOIN institutes i ON i.id = u.institute_id "
        "WHERE u.role = 'admin' ORDER BY i.name, u.username").fetchall()
    if not rows:
        print("No institute admins exist.")
        return 0
    print(f"{len(rows)} admin(s):")
    for r in rows:
        print(f"   [{r[0]}] {r[1]}  {r[2] or ''}  - {r[3] or 'no institute'}  "
              f"{'active' if r[4] else 'INACTIVE'}")
    return 0


def main():
    ap = argparse.ArgumentParser(description="Set a new password for an institute admin.")
    ap.add_argument("--username", help="the admin's sign-in name")
    ap.add_argument("--list", action="store_true", help="show the admins and exit")
    args = ap.parse_args()

    conn = get_connection()
    if args.list:
        return list_admins(conn)
    if not args.username:
        ap.error("give --username, or --list to see the admins")

    want = args.username.strip()
    rows = conn.execute(
        "SELECT id, username, role FROM users WHERE LOWER(username) = LOWER(?)", (want,)).fetchall()
    # An exact match wins; otherwise the name must be unambiguous ('Admin' vs 'admin').
    exact = [r for r in rows if r[1] == want]
    if exact:
        rows = exact
    if not rows:
        print(f"[ERROR] No account called '{want}'. Try --list.")
        return 1
    if len(rows) > 1:
        print(f"[ERROR] '{want}' matches {', '.join(r[1] for r in rows)} — type it exactly.")
        return 1
    uid, username, role = rows[0]
    if role != "admin":
        hint = ("use create_superadmin.py" if role == "superadmin"
                else "their admin can reset it from the Batches page")
        print(f"[ERROR] '{username}' is a {role}, not an admin — {hint}.")
        return 1

    print(f"Setting a new password for admin '{username}'.")
    password = read_password()
    try:
        conn.execute(
            "UPDATE users SET password_hash = ?, is_active = 1, must_change_password = 0 "
            "WHERE id = ?", (hash_password(password), uid))
        conn.commit()
        login_throttle.clear(conn, username)
        conn.commit()
    except Exception as e:
        print(f"[ERROR] {e}")
        return 1

    # Prove it, rather than assume the write landed as intended.
    saved = conn.execute("SELECT password_hash FROM users WHERE id = ?", (uid,)).fetchone()
    if not saved or not verify_password(password, saved[0]):
        print("[ERROR] the new password did not save correctly.")
        return 1
    print()
    print(f"[OK] '{username}' can sign in at /login (Staff) with the new password.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
