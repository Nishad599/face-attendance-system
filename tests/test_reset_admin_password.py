"""reset_admin_password.py: set a new password for an institute admin from the VM."""
import sys

import pytest

import reset_admin_password as rap
from auth_utils import hash_password, verify_password


@pytest.fixture
def accounts(db, monkeypatch):
    db.execute("INSERT INTO institutes (id, name, slug) VALUES (1, 'CDAC Mumbai', 'cdac-mumbai')")
    for username, role, iid, active in (("admin", "admin", 1, 0), ("teach", "teacher", 1, 1),
                                        ("owner", "superadmin", None, 1)):
        db.execute("INSERT INTO users (username, name, password_hash, role, is_active, "
                   "must_change_password, institute_id) VALUES (?, ?, ?, ?, ?, 1, ?)",
                   (username, username.title(), hash_password("old-password-1"), role, active, iid))
    db.execute("INSERT INTO login_attempts (identifier, attempted_at) VALUES ('admin', '2099-01-01T00:00:00')")
    db.commit()
    monkeypatch.setattr(rap, "get_connection", lambda: db)
    return db


def _run(monkeypatch, *args, typed=("new-password-1", "new-password-1")):
    answers = iter(typed)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    monkeypatch.setattr(sys, "argv", ["reset_admin_password.py", *args])
    return rap.main()


def _hash(db, username):
    return db.execute("SELECT password_hash FROM users WHERE username = ?", (username,)).fetchone()[0]


def test_resets_an_admin_and_lifts_the_lockout(accounts, monkeypatch):
    assert _run(monkeypatch, "--username", "Admin") == 0   # usernames are case-insensitive
    row = accounts.execute("SELECT password_hash, is_active, must_change_password FROM users "
                           "WHERE username = 'admin'").fetchone()
    assert verify_password("new-password-1", row[0])
    assert row[1] == 1 and row[2] == 0
    assert accounts.execute("SELECT COUNT(*) FROM login_attempts WHERE identifier = 'admin'").fetchone()[0] == 0


@pytest.mark.parametrize("username", ["teach", "owner", "nobody"])
def test_refuses_anything_but_an_admin(accounts, monkeypatch, username):
    before = _hash(accounts, username) if username != "nobody" else None
    assert _run(monkeypatch, "--username", username) == 1
    if before:
        assert _hash(accounts, username) == before


def test_list_shows_admins_only(accounts, monkeypatch, capsys):
    assert _run(monkeypatch, "--list") == 0
    out = capsys.readouterr().out
    assert "admin" in out and "CDAC Mumbai" in out and "teach" not in out and "owner" not in out


def test_password_is_never_an_argument():
    src = open(rap.__file__, encoding="utf-8").read()
    assert "--password" not in src


def test_exact_name_wins_and_ambiguous_names_are_refused(accounts, monkeypatch):
    accounts.execute("INSERT INTO users (username, name, password_hash, role, is_active, "
                     "must_change_password, institute_id) VALUES ('Admin', 'Other', ?, 'admin', 1, 0, 1)",
                     (hash_password("old-password-1"),))
    accounts.commit()
    other = _hash(accounts, "Admin")
    assert _run(monkeypatch, "--username", "admin") == 0
    assert verify_password("new-password-1", _hash(accounts, "admin"))
    assert _hash(accounts, "Admin") == other            # the other account is untouched
    assert _run(monkeypatch, "--username", "ADMIN") == 1  # matches both: refuse
