"""The live attendance page is for the kiosk terminal (and the operator role),
not for admins or teachers: they get no tab and are sent to their own home."""
import asyncio
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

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


class _Req:
    url = type("U", (), {"path": "/attendance"})()
    headers = {}


def _open(user_type, info=None):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(_app.attendance_page(
            _Req(), session={"user_type": user_type, "user_info": info or {}}))
    finally:
        loop.close()


@needs_app
@pytest.mark.parametrize("role,home", [("admin", "/dashboard"), ("teacher", "/teacher")])
def test_staff_are_sent_home(role, home):
    resp = _open(role)
    assert resp.status_code in (302, 303, 307) and resp.headers["location"] == home


def test_navbar_offers_the_tab_to_terminal_and_operator_only():
    html = open(os.path.join(ROOT, "templates", "_navbar.html"), encoding="utf-8").read()
    roles = re.search(r'id="nav-attendance" data-roles="([^"]*)"', html).group(1).split(",")
    assert "admin" not in roles and "teacher" not in roles
    assert "terminal" in roles


def test_registration_does_not_point_staff_at_live_attendance():
    html = open(os.path.join(ROOT, "templates", "register.html"), encoding="utf-8").read()
    assert "goToAttendance" not in html
