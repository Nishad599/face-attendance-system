"""The kiosk capture loop: what it posts, how often, and how big.

It was `setInterval(captureFrame, 3000)` sending a base64 data URL inside
JSON. Three separate problems, all of them in the path that runs continuously
on every terminal all day:

  * a fixed timer with no regard for whether the last frame had returned, so a
    slow response meant requests piling up against a process that handles one
    at a time
  * a ~400KB post every three seconds at an empty corridor -- roughly 8MB a
    minute and a full InsightFace inference, per terminal, to look at nothing
  * base64, which costs 33% on the wire and a decode on the server

Driven in a browser against a synthetic camera (a canvas-backed MediaStream,
so the scene can be made static or moving on demand):

    8s, static scene      0 posts   (was ~3)
    8s, movement          6 posts   (was ~3 -- and more responsive)
    13s at 4s latency     3 posts, gaps 5.2s and 6.2s, no overlap
    34s static            2 posts   (the 30s safety net fired)

The Python side of this file checks the handler's half of the contract. The
JavaScript is asserted structurally, because a browser is not available in
the suite -- the behaviour above was measured by hand and the numbers are
recorded here so the next person does not have to guess what it should do.
"""

import asyncio
import base64
import json
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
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

KIOSK = os.path.join(ROOT, "templates", "attendance.html")


def strip_js_comments(src):
    """Code only.

    Two tests in here first failed on the comments that explain the very
    change they were checking — "This was setInterval(captureFrame, 3000)"
    and "toDataURL costs 33%". A "this must no longer appear" assertion has to
    be made against code, or the clearest comment in the file breaks the
    build.
    """
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return re.sub(r"(^|[^:'\"])//[^\n]*", r"\1", src)


def kiosk_js():
    """The terminal branch's script, with the staff branch excluded.

    attendance.html renders two entirely separate bodies behind
    {% if is_terminal %}, so reading the raw file would mix them.
    """
    import jinja2
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(os.path.join(ROOT, "templates")))
    return env.get_template("attendance.html").render(
        request=None, is_terminal=True, terminal_batch="B",
        terminal_batch_count=1, session=None)


class FakeRequest:
    """Only what frame_bytes_from touches."""

    def __init__(self, content_type, body):
        self.headers = {"content-type": content_type}
        self._body = body

    async def body(self):
        return self._body

    async def json(self):
        return json.loads(self._body)


@pytest.fixture(scope="module")
def js():
    """The kiosk script, rendered once for the whole module."""
    return kiosk_js()


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@needs_app
class TestTheHandlerTakesEitherShape:
    """A raw JPEG body for the kiosk, base64-in-JSON for the staff page and
    for anything that was already running when this shipped."""

    JPEG = b"\xff\xd8\xff\xe0" + b"fake jpeg bytes" * 40

    def test_a_raw_jpeg_body_is_read_as_is(self):
        got = run(_app.frame_bytes_from(FakeRequest("image/jpeg", self.JPEG)))
        assert got == self.JPEG

    @pytest.mark.parametrize("ctype", [
        "image/jpeg", "image/jpg", "image/png", "application/octet-stream",
        "image/jpeg; charset=binary", "IMAGE/JPEG",
    ])
    def test_the_binary_content_types(self, ctype):
        assert run(_app.frame_bytes_from(FakeRequest(ctype, self.JPEG))) == self.JPEG

    def test_a_data_url_in_json_still_works(self):
        model = _app.DetectionImage(
            image_data="data:image/jpeg;base64," + base64.b64encode(self.JPEG).decode())
        got = run(_app.frame_bytes_from(
            FakeRequest("application/json", b"{}"), model))
        assert got == self.JPEG

    def test_bare_base64_without_the_data_url_prefix(self):
        model = _app.DetectionImage(image_data=base64.b64encode(self.JPEG).decode())
        got = run(_app.frame_bytes_from(
            FakeRequest("application/json", b"{}"), model))
        assert got == self.JPEG

    def test_json_parsed_from_the_body_when_there_is_no_model(self):
        """A client posting application/json by hand, which FastAPI would not
        have bound to the optional model."""
        payload = json.dumps({
            "image_data": "data:image/jpeg;base64," +
                          base64.b64encode(self.JPEG).decode()}).encode()
        got = run(_app.frame_bytes_from(FakeRequest("application/json", payload)))
        assert got == self.JPEG

    def test_an_empty_body_returns_nothing_rather_than_raising(self):
        """An empty POST must read as "no image", not as a 500. The handler
        turns this into a message the kiosk can show."""
        assert run(_app.frame_bytes_from(FakeRequest("image/jpeg", b""))) == b""
        assert run(_app.frame_bytes_from(FakeRequest("application/json", b"{}"))) == b""

    def test_malformed_json_returns_nothing_rather_than_raising(self):
        assert run(_app.frame_bytes_from(
            FakeRequest("application/json", b"not json at all"))) == b""

    def test_the_handler_reports_a_missing_frame_as_a_message(self):
        src = open(os.path.join(ROOT, "main_with_face_recognition.py"),
                   encoding="utf-8").read()
        start = src.index('@app.post("/api/detect_attendance_slots")')
        body = src[start:]
        assert "No image data" in body

    def test_the_json_path_is_not_quietly_dropped(self):
        """The staff page still posts JSON, and an old tab open across a
        deploy must not start failing mid-session."""
        src = open(os.path.join(ROOT, "main_with_face_recognition.py"),
                   encoding="utf-8").read()
        assert "class DetectionImage" in src
        # Not as a body parameter on the slots handler: FastAPI validated raw
        # JPEGs against it and 500'd. frame_bytes_from() parses the JSON form
        # itself; tests/test_frame_upload.py posts both shapes end to end.
        assert "image_data: Optional[DetectionImage] = None" not in src
        assert "await request.json()" in src


class TestTheLoopIsChainedNotTimed:
    """Measured: 13s against a 4s-latency server produced 3 posts with gaps of
    5.2s and 6.2s -- never overlapping. The old fixed interval would have
    fired 4 times regardless of whether anything had come back."""

    def test_the_fixed_interval_is_gone(self, js):
        assert "setInterval(captureFrame" not in strip_js_comments(js), \
            "a fixed timer cannot know whether the last frame returned"

    def test_it_schedules_the_next_frame_after_finishing_one(self, js):
        assert "function scheduleNextCapture(" in js
        assert "setTimeout(captureTick" in js

    def test_there_is_an_in_flight_guard(self, js):
        assert "if (inFlight)" in js

    def test_the_guard_is_released_even_when_the_post_throws(self, js):
        """Without the finally, one network error stops the terminal dead and
        a student stands in front of a camera that has quietly given up."""
        start = js.index("async function captureTick()")
        end = js.index("function frameChanged()")
        body = js[start:end]
        assert "finally" in body
        assert "inFlight = false" in body
        assert "scheduleNextCapture" in body

    def test_stopping_the_camera_stops_the_loop(self, js):
        assert "function stopDetectionLoop()" in js
        assert "detectLoopOn = false" in js
        start = js.index("function stopCamera()")
        assert "stopDetectionLoop()" in js[start:start + 400]


class TestThePresenceGate:
    """Measured: 8 seconds at a static scene produced 0 posts, where the old
    loop would have sent about three 400KB frames and run three full
    inferences to look at an empty corridor."""

    def test_it_measures_the_frame_locally(self, js):
        assert "function frameChanged()" in js
        assert "getImageData" in js

    def test_it_works_on_a_small_copy(self, js):
        """A few thousand pixels, well under a millisecond. Measuring the full
        1600px frame every 600ms would cost more than it saves."""
        m = re.search(r"const GATE_W = (\d+), GATE_H = (\d+);", js)
        assert m, "the gate has no fixed small size"
        assert int(m.group(1)) * int(m.group(2)) <= 8000

    def test_it_compares_against_the_last_posted_frame(self, js):
        """Not the last sampled one. A student who walks up and then stands
        still has to be marked: their arrival is a large change against the
        empty corridor, and comparing against the previous sample would make
        that difference vanish before anything was posted."""
        start = js.index("function frameChanged()")
        end = js.index("async function captureFrame()")
        body = js[start:end]
        code = strip_js_comments(body)
        assert "if (mean >= GATE_THRESHOLD)" in code
        # The baseline is assigned exactly twice: once for the very first
        # frame, once inside the branch that reports a change. A third
        # assignment, or one before that branch, means it advances on frames
        # that were never posted — and then a student who walks up and stands
        # still is never marked at all.
        assigns = [m.start() for m in re.finditer(r"gatePrev = grey", code)]
        assert len(assigns) == 2, f"{len(assigns)} assignments to the baseline"
        branch = code.index("if (mean >= GATE_THRESHOLD)")
        assert assigns[1] > branch, "the baseline advances even when nothing posted"

    def test_the_first_frame_always_posts(self, js):
        code = strip_js_comments(js)
        assert "if (!gatePrev) { gatePrev = grey; return true; }" in code
        # And the baseline is cleared when the loop starts, so restarting the
        # camera does not inherit the scene from before it stopped.
        start = code.index("function startDetectionLoop()")
        assert "gatePrev = null" in code[start:start + 300]

    def test_it_cannot_blind_the_terminal_forever(self, js):
        """The safety net. If the gate ever misjudges -- a camera with no
        noise, a threshold set too high -- a terminal that never posts again
        is far worse than one that posts too often. Measured: 2 posts in 34
        seconds of a completely static scene."""
        m = re.search(r"const FORCE_POST_MS = (\d+);", js)
        assert m, "no forced post interval"
        assert 5000 <= int(m.group(1)) <= 60000, m.group(1)
        assert "Date.now() - lastPostedAt < FORCE_POST_MS" in js

    def test_a_canvas_it_cannot_read_does_not_gate_anything_out(self, js):
        """getImageData throws on a tainted canvas. Failing closed there would
        stop the terminal marking anyone."""
        start = js.index("function frameChanged()")
        end = js.index("async function captureFrame()")
        body = js[start:end]
        # The catch returns true, not false: unreadable means "post it anyway",
        # not "skip it".
        catch = body.index("catch (e)")
        assert "return true" in body[catch:catch + 140], \
            "an unreadable canvas stops the terminal marking anyone"


class TestTheFrameGoesUpAsBinary:
    """Measured on a real 170.9KB JPEG: 227.9KB as JSON+base64, a 33%
    overhead, and the handler returns an identical result either way."""

    def test_it_sends_a_blob_not_a_data_url(self, js):
        start = js.index("async function captureFrame()")
        end = js.index("function reportCameraResolution()")
        body = js[start:end]
        assert "canvas.toBlob(" in body
        assert "toDataURL" not in strip_js_comments(body), \
            "still building a base64 data URL"

    def test_it_declares_the_right_content_type(self, js):
        start = js.index("async function captureFrame()")
        end = js.index("function reportCameraResolution()")
        body = js[start:end]
        assert "'Content-Type': 'image/jpeg'" in body
        assert "body: blob" in body

    def test_a_blob_that_fails_to_encode_is_reported(self, js):
        """toBlob yields null on failure, and posting null would read as an
        empty frame rather than a camera problem."""
        assert "if (!blob)" in js


class TestTheJustMarkedQueue:
    """Already existed; two things were wrong for the group path, which is the
    one the throughput work depends on."""

    def test_it_shows_enough_rows_for_a_group(self, js):
        """One frame can mark a whole row of students. Showing three of six
        leaves the other three unsure whether they were missed, which sends
        them back to the camera and undoes the saving."""
        m = re.search(r"recentMarks\.slice\(0, (\d+)\)", js)
        assert m, "the queue does not render from recentMarks"
        assert int(m.group(1)) >= 6, f"only {m.group(1)} rows shown"

    def test_it_shows_the_roll_number(self, js):
        """What a student actually checks before walking off; two of them can
        share a name."""
        start = js.index("function kioskRecent()")
        end = js.index("function addRecentMark(")
        assert "m.roll" in js[start:end]

    def test_duplicates_are_matched_on_the_roll_not_the_name(self, js):
        """Merging two students who share a name would tell one of them they
        are done when they are not."""
        start = js.index("function addRecentMark(")
        end = js.index("/* One function paints every state")
        body = js[start:end]
        assert "roll ? top.roll === roll : top.name === name" in body

    def test_both_paths_use_the_servers_mark_time(self, js):
        """The single-student path read s.time_marked while the group path
        stamped the browser's clock, so on a kiosk whose clock had drifted one
        of the two was simply wrong."""
        assert js.count("(s.time_marked || '').slice(11, 16)") >= 2

    def test_the_queue_holds_more_than_it_shows(self, js):
        """So the list does not empty out between groups."""
        m = re.search(r"recentMarks\.length > (\d+)", js)
        assert m and int(m.group(1)) >= 6
