"""The kiosk posts each frame as a raw image/jpeg body. It must reach the handler.

The handler still declared `image_data: Optional[DetectionImage]`, a JSON body.
FastAPI validated the JPEG bytes against it, failed, and then crashed building
the 422 (UnicodeDecodeError on byte 0xff) -- a plain-text 500 on every frame,
which the kiosk shows as "Can't reach the server". Calling the handler directly
skips FastAPI's body parsing, so only a request through the ASGI app catches it.
"""

import asyncio
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from conftest import session_for                  # noqa: E402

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

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9"


def _post(path, body, ctype):
    """One POST through the whole ASGI stack. Returns (status, headers, body)."""
    scope = {
        "type": "http", "http_version": "1.1", "method": "POST",
        "path": path, "raw_path": path.encode(), "query_string": b"",
        "root_path": "", "scheme": "https",
        "server": ("test", 443), "client": ("127.0.0.1", 1),
        "headers": [(b"content-type", ctype.encode()),
                    (b"content-length", str(len(body)).encode())],
    }
    inbox = [{"type": "http.request", "body": body, "more_body": False}]
    sent = []

    async def receive():
        if inbox:
            return inbox.pop(0)
        # A real client stays connected; reporting a disconnect here makes
        # starlette's middleware abandon the response body.
        await asyncio.sleep(3600)

    async def send(message):
        sent.append(message)

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_app.app(scope, receive, send))
    except Exception:
        pass        # ServerErrorMiddleware re-raises after sending its 500
    finally:
        loop.close()
    start = next(m for m in sent if m["type"] == "http.response.start")
    headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    content = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], headers, content


@needs_app
class TestFrameUpload:
    @pytest.fixture(autouse=True)
    def _staff(self):
        _app.app.dependency_overrides[_app.require_staff_or_terminal] = \
            lambda: session_for("admin", 1)
        yield
        _app.app.dependency_overrides.clear()

    def test_raw_jpeg_frame_gets_a_json_reply(self):
        status, headers, content = _post(
            "/api/detect_attendance_slots", JPEG, "image/jpeg")
        assert status == 200, f"kiosk frame got HTTP {status}: {content[:200]!r}"
        assert headers.get("content-type", "").startswith("application/json")
        json.loads(content)

    def test_json_frame_still_accepted(self):
        """The staff page still posts base64 inside JSON."""
        import base64
        body = json.dumps({"image_data": "data:image/jpeg;base64,"
                           + base64.b64encode(JPEG).decode()}).encode()
        status, headers, content = _post(
            "/api/detect_attendance_slots", body, "application/json")
        assert status == 200, f"JSON frame got HTTP {status}: {content[:200]!r}"
        json.loads(content)
