"""Sessions are checked from FastAPI's worker threads at the same time.

The Insights page fires four requests at once; sharing one sqlite connection
across those threads raised "bad parameter or other API misuse" and 500'd.
"""
import os
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="module")
def app_module():
    cwd = os.getcwd()
    os.chdir(ROOT)
    sys.path.insert(0, ROOT)
    try:
        import main_with_face_recognition as m
        yield m
    finally:
        os.chdir(cwd)


def test_parallel_session_checks_do_not_crash(app_module):
    sm = app_module.SessionManager
    token = sm.create_session("admin", {"username": "thread-test", "role": "admin"})
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: sm.validate_session(token), range(400)))
        assert all(r and r["user_info"]["username"] == "thread-test" for r in results)
    finally:
        sm.destroy_session(token) if hasattr(sm, "destroy_session") else None
