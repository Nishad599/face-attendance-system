from fastapi import FastAPI, HTTPException, Request, Body, Depends, Cookie, Response, UploadFile, File, BackgroundTasks
from typing import Optional, Dict, Any, List
from fastapi.responses import (HTMLResponse, Response, RedirectResponse,
                               JSONResponse)
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from fastapi.middleware.gzip import GZipMiddleware
from urllib.parse import quote
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, EmailStr
import sys
from fastapi.responses import HTMLResponse
from photo_utils import create_student_photo_directory, get_student_photo_path
import os
from db import get_connection, is_postgres
import base64
import json
import uuid
from datetime import datetime, timedelta, date
from datetime import time
from typing import Optional, List
from enum import Enum
import numpy as np
from PIL import Image
import io
from camera_manager import camera_manager
from asian_face_model import asian_face_recognizer
import secrets
import threading
import hashlib
import re
from attendance_manager import create_slot_manager_instance
import pytz
import csv
from io import StringIO
from analytics_manager import AnalyticsManager
from anti_spoofing import anti_spoof_checker
import timetable
import working_days
import records
import tenancy


def sweep_stale_registration_files(max_age_hours: int = 6) -> int:
    """Delete abandoned temp_encodings_*.npy scratch files.

    Face registration writes one per session and removes it on completion —
    but a student who starts and walks away leaves it behind forever. The
    registration session itself expires after 30 minutes, so anything older
    than a few hours is certainly dead. Best-effort; never raises.
    """
    import glob
    # NB: `from datetime import time` at the top of this module shadows the
    # stdlib `time` module, so use datetime for the clock here.
    cutoff = datetime.now().timestamp() - max_age_hours * 3600
    removed = 0
    for path in glob.glob("temp_encodings_*.npy"):
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
                removed += 1
        except OSError:
            continue        # in use, or already gone
    if removed:
        print(f"[OK] Cleaned up {removed} abandoned registration file(s)")
    return removed

# Initialize managers.
# NOTE: the slot manager reads base tables (courses, session_configs) that are
# created by AttendanceSystem() below, so it is initialized AFTER that (see the
# `attendance_manager = create_slot_manager_instance()` line following
# `attendance_system = AttendanceSystem()`). A placeholder is set here so any
# import-time references resolve; it is replaced before any request is served.
attendance_manager = None
analytics_manager = AnalyticsManager()

# Convert to a specific timezone (e.g., Asia/Kolkata)
timezone = pytz.timezone('Asia/Kolkata')
localized_time = timezone.localize(datetime(2025, 8, 1))


# Add system path for OpenCV
sys.path.insert(0, '/usr/lib/python3/dist-packages')

# Import libraries with fallbacks
try:
    import cv2
    OPENCV_AVAILABLE = True
    print("[OK] OpenCV available")
except ImportError:
    OPENCV_AVAILABLE = False
    print("[ERROR] OpenCV not available")

from asian_face_model import INSIGHTFACE_AVAILABLE as FACE_RECOGNITION_AVAILABLE
import numpy as np

if FACE_RECOGNITION_AVAILABLE:
    print("[OK] Face recognition available (InsightFace)")
else:
    print("[ERROR] Face recognition not available - using basic mode")

class ManualAttendance(BaseModel):
    student_id: int
    date: str
    reason: Optional[str] = None

class Holiday(BaseModel):
    date: str
    name: str
    type: str
    course_id: Optional[int] = None  # None = applies to all batches

class SessionType(str, Enum):
    MORNING = "morning"
    AFTERNOON = "afternoon"

class CourseCreate(BaseModel):
    name: str
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    description: Optional[str] = None
    teacher_ids: Optional[List[int]] = None
    terminal_pin: Optional[str] = None
    half_day_enabled: Optional[int] = None

class SessionConfig(BaseModel):
    session_type: str
    start_time: str
    end_time: str

class SessionAttendance(BaseModel):
    student_id: int
    session_type: str
    arrival_time: Optional[str] = None

# Distinguishes "caller said institute_id=None, meaning platform level" from
# "caller said nothing, infer it". None is a meaningful value here, so it
# cannot double as the default.
_UNSET = object()

app = FastAPI(title="Face Recognition Attendance System", version="2.0.0")

# Nothing was compressed. The roster JSON, the CSV exports and every page are
# highly compressible text, and the deployment serves them over a campus LAN
# to terminals and phones. One line, and the roster drops by roughly three
# quarters.
#
# minimum_size keeps it off the small JSON replies the terminal polls, where
# the gzip header and the CPU cost exceed anything saved. Images, JPEG frames
# and the ONNX models are already compressed, and Starlette skips a response
# that declares its own Content-Encoding, so they are unaffected.
app.add_middleware(GZipMiddleware, minimum_size=1024)

# Nothing capped a request body: one huge POST to the frame or bulk-upload
# endpoints was read whole into memory. Registration posts several photos at
# once, hence the generous default.
MAX_REQUEST_BYTES = int(float(os.getenv("MAX_REQUEST_MB", "20") or 20) * 1024 * 1024)


@app.middleware("http")
async def _limit_body_size(request: Request, call_next):
    # shortcut: trusts Content-Length; a chunked body without it is not capped.
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_REQUEST_BYTES:
        return JSONResponse(status_code=413, content={"detail": "Request too large"})
    return await call_next(request)

# When this process started, for the dashboard's uptime reading. Module scope,
# so it survives for the life of the worker and resets on every restart —
# which is exactly what "uptime" should mean here.
APP_STARTED_AT = datetime.now()

# Security Headers Middleware
@app.middleware("http")
async def add_security_headers(request, call_next):
    """Add security headers to all responses"""
    response = await call_next(request)
    
    # Security headers
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    
    # Don't let a signed-out browser's Back button show the last person's
    # roster. This was a hardcoded list — "/dashboard", "/admin", "/students",
    # "/attendance" — which drifted twice: /admin and /students became
    # redirects, and /people, /settings, /insights, /approvals and /superadmin
    # were added without it, so the pages carrying the most student data were
    # the cacheable ones. Everything is no-store except what is genuinely
    # public, which is the safe direction for a list to drift in.
    if not _is_public_path(request.url.path):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"

    return response


# Served the same to anyone, so cacheable: static assets, the login screen,
# the privacy notice (it has to be readable before signing in), the
# institute's own /about page, and the PWA plumbing.
#
# Deliberately not here: "/" and "/logout", which redirect based on the
# session, so a cached response sends the next person to the wrong place;
# "/change-password" and "/register", which are for someone already signed in.
_PUBLIC_PATHS = {"/login", "/privacy", "/about", "/contact",
                 "/forgot-password", "/favicon.ico",
                 "/manifest.webmanifest", "/sw.js"}


def _is_public_path(path: str) -> bool:
    return path in _PUBLIC_PATHS or path.startswith("/static/")


@app.exception_handler(HTTPException)
async def _auth_redirect(request: Request, exc: HTTPException):
    """Send an unauthenticated page request to the login screen.

    Every protected page answered a signed-out browser with the raw JSON body
    {"detail": "Authentication required"}. An admin whose session had expired
    clicked a bookmark and got that, with no way forward but to type the URL
    of the login page — and it is the first thing a prospective customer sees.

    Only for page navigations: an /api/ call keeps its JSON 401, because the
    pages' own fetch handlers check the status and would otherwise receive the
    login HTML and try to parse it as JSON.
    """
    if (exc.status_code in (401, 403)
            and not request.url.path.startswith("/api/")
            and "text/html" in request.headers.get("accept", "")):
        if exc.detail == "Password change required":
            return RedirectResponse(url="/change-password", status_code=303)
        nxt = request.url.path
        if request.url.query:
            nxt += "?" + request.url.query
        return RedirectResponse(
            url="/login?next=" + quote(nxt, safe=""), status_code=303)
    return JSONResponse(status_code=exc.status_code,
                        content={"detail": exc.detail},
                        headers=getattr(exc, "headers", None))
app.mount("/static", StaticFiles(directory="static"), name="static")

# Session Management Configuration
SESSION_SECRET_KEY = secrets.token_urlsafe(32)
SESSION_TIMEOUT_HOURS = 24

# How close a face has to be to count as the same person: cosine similarity
# between 512-D buffalo_l embeddings, so 1.0 is identical and 0.0 unrelated.
#
# This was written out as a local `RECOGNITION_THRESHOLD = 0.60` inside each
# handler that matches a face, and once more as a class attribute, which is
# the kind of duplication that gets tuned in one place and silently disagrees
# in the others. Raising it in the terminal but not in the staff camera would
# mean the same student is recognised at one and not the other.
#
# Tunable without a code change, because the right value depends on the
# cameras and the lighting: too low and two students get confused for one
# another, too high and a legitimate student is told to try again. Validate a
# change against real captures (test_antispoof.py --camera) rather than by
# feel, and remember it is the floor for marking somebody present.
FACE_MATCH_THRESHOLD = float(os.getenv("FACE_MATCH_THRESHOLD", "0.60") or 0.60)

# Session storage (persistent across restarts). One connection per thread:
# FastAPI checks sessions from several worker threads at once, and a single
# shared sqlite connection fails under that ("bad parameter or other API misuse").
class _PerThreadConnection:
    def __init__(self):
        self._local = threading.local()

    def __getattr__(self, name):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._local.conn = get_connection(dict_rows=True)
        return getattr(conn, name)


_session_conn = _PerThreadConnection()
_session_conn.execute(
    """CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            user_type TEXT NOT NULL,
            user_info TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expires_at TIMESTAMP NOT NULL,
            last_activity TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )"""
)
# Login throttling lives in the same store. Created here as well as in
# migrate_phase5.py so a fresh database is never briefly un-throttled.
_session_conn.execute(
    """CREATE TABLE IF NOT EXISTS login_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            identifier TEXT NOT NULL,
            attempted_at TIMESTAMP NOT NULL
    )""" if not is_postgres() else
    """CREATE TABLE IF NOT EXISTS login_attempts (
            id SERIAL PRIMARY KEY,
            identifier TEXT NOT NULL,
            attempted_at TIMESTAMP NOT NULL
    )"""
)
_session_conn.execute(
    "CREATE INDEX IF NOT EXISTS idx_login_attempts_identifier "
    "ON login_attempts (identifier, attempted_at)"
)
_session_conn.commit()


class SessionManager:
    """DB-backed sessions so a server restart no longer logs everyone out."""

    @staticmethod
    def create_session(user_type: str, user_info: dict) -> str:
        """Create a new session and return session token"""
        session_token = secrets.token_urlsafe(32)
        now = datetime.now()
        expires_at = now + timedelta(hours=SESSION_TIMEOUT_HOURS)

        _session_conn.execute(
            """INSERT INTO sessions (token, user_type, user_info, created_at, expires_at, last_activity)
                   VALUES (?, ?, ?, ?, ?, ?)""",
            (session_token, user_type, json.dumps(user_info),
             now.isoformat(), expires_at.isoformat(), now.isoformat()),
        )
        _session_conn.commit()

        print(f"[AUTH] Session created for {user_type}: {user_info.get('name', user_info.get('username', 'Unknown'))}")
        return session_token

    @staticmethod
    def validate_session(session_token: str) -> Optional[Dict[str, Any]]:
        """Validate session token and return session data if valid"""
        if not session_token:
            return None

        row = _session_conn.execute(
            "SELECT * FROM sessions WHERE token = ?", (session_token,)
        ).fetchone()
        if not row:
            return None

        expires_at = datetime.fromisoformat(row["expires_at"])
        if datetime.now() > expires_at:
            _session_conn.execute("DELETE FROM sessions WHERE token = ?", (session_token,))
            _session_conn.commit()
            return None

        # Update last activity
        now = datetime.now()
        _session_conn.execute(
            "UPDATE sessions SET last_activity = ? WHERE token = ?",
            (now.isoformat(), session_token),
        )
        _session_conn.commit()

        return {
            "user_type": row["user_type"],
            "user_info": json.loads(row["user_info"]),
            "created_at": row["created_at"],
            "expires_at": expires_at,       # datetime
            "last_activity": now,           # datetime (consumers call .isoformat())
        }

    @staticmethod
    def destroy_session(session_token: str) -> bool:
        """Destroy a session"""
        cur = _session_conn.execute(
            "DELETE FROM sessions WHERE token = ?", (session_token,)
        )
        _session_conn.commit()
        if cur.rowcount:
            print("[AUTH] Session destroyed")
            return True
        return False

    @staticmethod
    def revoke(*, student_id=None, user_id=None, institute_id=None, keep_token=None) -> int:
        """End every session of one principal, or of one whole institute.

        A password change, a reset, a deletion or a suspension has to log the
        old sessions out — otherwise a stolen cookie outlives the very thing
        meant to stop it. user_info is JSON, so the match happens here rather
        than in SQL; the table holds one row per signed-in device.
        """
        doomed = []
        for row in _session_conn.execute(
                "SELECT token, user_type, user_info FROM sessions").fetchall():
            if row["token"] == keep_token:
                continue
            try:
                info = json.loads(row["user_info"]) or {}
            except (TypeError, ValueError):
                continue
            ut = row["user_type"]
            if ((student_id is not None and ut == "student" and info.get("id") == student_id)
                    or (user_id is not None and ut != "student" and ut != "terminal"
                        and info.get("id") == user_id)
                    or (institute_id is not None and info.get("institute_id") == institute_id)):
                doomed.append((row["token"],))
        if doomed:
            _session_conn.executemany("DELETE FROM sessions WHERE token = ?", doomed)
            _session_conn.commit()
        return len(doomed)

    @staticmethod
    def update_user_info(session_token: str, **changes):
        """Patch the stored user_info of one session (e.g. clear must_change_password)."""
        row = _session_conn.execute(
            "SELECT user_info FROM sessions WHERE token = ?", (session_token,)).fetchone()
        if not row:
            return
        info = json.loads(row["user_info"]) or {}
        info.update(changes)
        _session_conn.execute("UPDATE sessions SET user_info = ? WHERE token = ?",
                              (json.dumps(info), session_token))
        _session_conn.commit()

    @staticmethod
    def get_active_sessions_count() -> int:
        """Get count of active (non-expired) sessions"""
        SessionManager.cleanup_expired_sessions()
        row = _session_conn.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()
        return row["n"] if row else 0

    @staticmethod
    def cleanup_expired_sessions():
        """Remove expired sessions"""
        cur = _session_conn.execute(
            "DELETE FROM sessions WHERE expires_at < ?", (datetime.now().isoformat(),)
        )
        _session_conn.commit()
        if cur.rowcount:
            print(f"[AUTH] Cleaned up {cur.rowcount} expired session(s)")

def _refuse_until_password_changed(session: Dict[str, Any]):
    """403 while a default/reset password is still in place.

    must_change_password used to steer only the login page's redirect, so a
    student on their date-of-birth password could skip it and use everything.
    /api/change-password and /api/logout take the session without this gate.
    """
    if (session.get("user_info") or {}).get("must_change_password"):
        raise HTTPException(status_code=403, detail="Password change required")


# Session validation dependency
def get_current_session(session_token: str = Cookie(None, alias="session_token")) -> Optional[Dict[str, Any]]:
    """Dependency to get current session from cookie"""
    if not session_token:
        return None
    
    return SessionManager.validate_session(session_token)

def require_authentication(session: Optional[Dict[str, Any]] = Cookie(None, alias="session_token")):
    """Dependency that requires authentication"""
    if not session or not SessionManager.validate_session(session):
        raise HTTPException(status_code=401, detail="Authentication required")
    return session

templates = Jinja2Templates(directory="templates")
# Security middleware functions
def require_admin_access(session: Optional[Dict[str, Any]] = Depends(get_current_session)):
    """Require admin access.

    A superadmin passes: they own the platform and can already read every
    institute through the console, so 403-ing them out of /dashboard would be
    surprising rather than safer. Note this is full access, not read-only
    support access — every privileged action still goes through audit().

    The converse is what must never hold: an admin is NOT a superadmin, which
    is why require_superadmin is a separate guard rather than a flag here.
    """
    if not session:
        raise HTTPException(status_code=401, detail="Authentication required")
    if session.get("user_type") not in ("admin", "superadmin"):
        raise HTTPException(status_code=403, detail="Admin access required")
    _refuse_until_password_changed(session)
    return session

def require_user_or_admin_access(session: Optional[Dict[str, Any]] = Depends(get_current_session)):
    """Allow both user and admin access (legacy 'user' role + admin + teacher)."""
    if not session:
        raise HTTPException(status_code=401, detail="Authentication required")
    user_type = session.get("user_type")
    if user_type not in ["admin", "user", "teacher"]:
        raise HTTPException(status_code=403, detail="Access denied")
    _refuse_until_password_changed(session)
    return session


def require_teacher_or_admin(session: Optional[Dict[str, Any]] = Depends(get_current_session)):
    """Allow teachers and admins (attendance/analytics/holiday/bulk-mark actions)."""
    if not session:
        raise HTTPException(status_code=401, detail="Authentication required")
    if session.get("user_type") not in ["admin", "teacher", "superadmin"]:
        raise HTTPException(status_code=403, detail="Teacher or admin access required")
    _refuse_until_password_changed(session)
    return session


def require_student(session: Optional[Dict[str, Any]] = Depends(get_current_session)):
    """Require a logged-in student (own-stats portal)."""
    if not session:
        raise HTTPException(status_code=401, detail="Authentication required")
    if session.get("user_type") != "student":
        raise HTTPException(status_code=403, detail="Student access required")
    _refuse_until_password_changed(session)
    return session


def require_staff_or_terminal(session: Optional[Dict[str, Any]] = Depends(get_current_session)):
    """Allow staff AND batch terminals.

    Used by the live-attendance surface, which the kiosk reuses: a terminal
    session must still be able to detect faces and read the live count.
    """
    if not session:
        raise HTTPException(status_code=401, detail="Authentication required")
    if session.get("user_type") not in ["admin", "user", "teacher", "terminal"]:
        raise HTTPException(status_code=403, detail="Access denied")
    _refuse_until_password_changed(session)
    return session


def require_any_authenticated(session: Optional[Dict[str, Any]] = Depends(get_current_session)):
    """Any signed-in principal (staff, student or terminal).

    For endpoints students legitimately use during their own self-registration.
    """
    if not session:
        raise HTTPException(status_code=401, detail="Authentication required")
    _refuse_until_password_changed(session)
    return session


def require_terminal(session: Optional[Dict[str, Any]] = Depends(get_current_session)):
    """Require an attendance-terminal session (kiosk for one batch)."""
    if not session:
        raise HTTPException(status_code=401, detail="Terminal not signed in")
    if session.get("user_type") != "terminal":
        raise HTTPException(status_code=403, detail="Terminal access required")
    return session


def terminal_course_ids(session: Dict[str, Any]) -> List[int]:
    """Batches a terminal session may act on.

    Sessions created before combined terminals existed only carry `course_id`,
    so fall back to it rather than returning an empty scope - an empty scope
    means "no batches" everywhere it is used, which would silently break a
    kiosk that is still logged in across the upgrade.
    """
    info = session.get("user_info", {}) or {}
    ids = info.get("course_ids")
    if isinstance(ids, (list, tuple)) and ids:
        return [int(c) for c in ids]
    single = info.get("course_id")
    return [int(single)] if single is not None else []


def teacher_allowed_course_ids(session: Dict[str, Any]) -> Optional[List[int]]:
    """Course ids a session may act on.

    For an admin: every batch of their own institute (None — "no limit" — on a
    single-institute deployment or for a superadmin). It used to be None for
    every admin, which with two institutes meant "every tenant's batches".
    For a teacher: the assigned course ids (possibly empty).
    """
    if session.get("user_type") in ("admin", "superadmin"):
        return tenancy.visible_course_ids(attendance_system.conn, session)
    user_id = session.get("user_info", {}).get("id")
    if not user_id:
        return []
    rows = attendance_system.conn.execute(
        "SELECT course_id FROM teacher_batches WHERE user_id = ?", (user_id,)
    ).fetchall()
    return [r[0] for r in rows]


def best_match(probe, institute_id, gallery=None):
    """(db_id, name, similarity) for the closest known face, or (None, None, 0.0).

    `gallery` is an already-resolved (matrix, names, ids) from
    match_gallery(). Pass it when looping over the faces in one frame:
    resolving it per face re-ran tenancy.is_single_tenant(), which is a
    COUNT(*) on institutes, so a six-face frame issued eight of them.

    One place, because there were two copies of this loop — the staff camera
    and the terminal — and a third in a now-deleted face-login endpoint. They
    had already drifted once over the threshold constant. A difference here
    means the same student is recognised at one camera and not another, which
    is the kind of bug people explain as "the system doesn't like me".

    Takes the fast path when the pre-normalised matrix is available and falls
    back to the per-row loop when it is not (mixed embedding dimensions on a
    part-migrated database), so behaviour is identical either way.
    """
    if probe is None:
        return None, None, 0.0
    matrix, names, ids = (gallery if gallery is not None
                          else attendance_system.match_gallery(institute_id))

    if matrix is not None and len(ids):
        p = np.asarray(probe, dtype=attendance_system.MATCH_DTYPE)
        n = np.linalg.norm(p)
        if n == 0:
            return None, None, 0.0
        if p.shape[0] != matrix.shape[1]:
            return None, None, 0.0
        sims = matrix @ (p / n)
        i = int(np.argmax(sims))
        return ids[i], names[i], float(sims[i])

    encodings, names, ids = attendance_system.gallery_for(institute_id)
    if not len(encodings):
        return None, None, 0.0
    p = np.asarray(probe, dtype=np.float64)
    pn = np.linalg.norm(p)
    if pn == 0:
        return None, None, 0.0
    p = p / pn
    best_i, best_sim = -1, -1.0
    for i, known in enumerate(encodings):
        k = np.asarray(known, dtype=np.float64)
        if k.shape != p.shape:
            continue
        kn = np.linalg.norm(k)
        if kn == 0:
            continue
        sim = float(np.dot(p, k / kn))
        if sim > best_sim:
            best_sim, best_i = sim, i
    if best_i < 0:
        return None, None, 0.0
    return ids[best_i], names[best_i], best_sim


def visible_student_filter(session: Dict[str, Any], column: str = "course_id"):
    """(sql, params) limiting a student query to what this session may see.

    Two separate restrictions, and a list endpoint needs both:

      the institute  — one customer never sees another's students
      the batch      — a teacher sees only the batches assigned to them

    tenancy.student_filter() does the first. teacher_allowed_course_ids() does
    the second and returns None for an admin, meaning "every batch" — which is
    why applying it on its own silently checks nothing for an admin. That is
    exactly how /api/students/list, /api/attendance/today/slots and
    /api/attendance/bulk-export came to return every institute's roster to any
    admin who asked: three endpoints that take no id, so an id-based sweep
    never looked at them.

    It lives here rather than in tenancy.py because the batch half needs the
    app's own connection and session shape.
    """
    where, params = tenancy.student_filter(attendance_system.conn, session, column)
    allowed = teacher_allowed_course_ids(session)
    if allowed is None:
        return where, params
    if not allowed:
        # A teacher with no batches assigned sees nobody, not everybody.
        return where + f" AND {column} IN (SELECT NULL)", params
    marks = ",".join("?" for _ in allowed)
    return (where + f" AND {column} IN ({marks})",
            list(params) + [int(c) for c in allowed])


def assert_student_allowed(session: Dict[str, Any], student_id: int):
    """403 unless this session may act on that student.

    Every endpoint that takes a student id from the URL needs this. Without
    it an admin at one institute could read or edit another institute's
    student simply by guessing the number — the session check passes, because
    they ARE an admin, just not of that student's institute.
    """
    conn = attendance_system.conn
    row = conn.execute("SELECT course_id FROM students WHERE id = ?",
                       (student_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Student not found")
    course_id = row[0]
    if course_id is None:
        return          # not in a batch yet; nothing to scope by
    if not tenancy.session_may_touch_course(conn, session, course_id):
        raise HTTPException(status_code=403, detail="Not your institute")
    assert_course_allowed(session, course_id)


def assert_staff_allowed(session: Dict[str, Any], user_id: int):
    """403 unless this session may act on that staff account.

    Same reasoning as assert_student_allowed: an admin editing, deleting or
    resetting the password of another institute's teacher is a cross-tenant
    write that the role check alone does not catch.
    """
    conn = attendance_system.conn
    row = conn.execute("SELECT institute_id FROM users WHERE id = ?",
                       (user_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Account not found")
    if tenancy.is_superadmin(session) or tenancy.is_single_tenant(conn):
        return
    mine = tenancy.institute_for_session(session)
    if row[0] is None or mine is None or int(row[0]) != int(mine):
        raise HTTPException(status_code=403, detail="Not your institute")


def assert_course_allowed(session: Dict[str, Any], course_id: int):
    """403 unless this session may act on that batch.

    Two separate rules, and both matter:
      * a teacher may only touch batches they are assigned to;
      * anyone may only touch batches in their own institute.

    The second was missing. teacher_allowed_course_ids() returns None for an
    admin meaning "all batches", which was true with one institute and became
    "every tenant's batches" with two.
    """
    if not tenancy.session_may_touch_course(attendance_system.conn, session, course_id):
        raise HTTPException(status_code=403, detail="Not your institute")

    allowed = teacher_allowed_course_ids(session)
    if allowed is None:
        return
    if int(course_id) not in allowed:
        raise HTTPException(status_code=403, detail="Not assigned to this batch")



class BulkExportRequest(BaseModel):
    start_date: str
    end_date: str
    format: str
    include_weekends: bool = False
    include_holidays: bool = False

# Pydantic models
class StudentInfo(BaseModel):
    name: str
    email: EmailStr
    student_id: str

class FacePhotoData(BaseModel):
    session_id: str
    image_data: str

class RegistrationComplete(BaseModel):
    session_id: str
    
class DetectionImage(BaseModel):
    image_data: str


async def frame_bytes_from(request: Request, model: "DetectionImage" = None) -> bytes:
    """The JPEG a detection request carries, however it was sent.

    The kiosk used to post the frame as a base64 data URL inside JSON, which
    costs 33% on the wire -- a 300KB JPEG becomes a 400KB request body -- and
    makes the server base64-decode every frame. At one frame every three
    seconds per terminal that is bandwidth and CPU spent on nothing.

    So a raw image/jpeg body is accepted too. The JSON form stays, because the
    staff page still posts it and an old tab should not break mid-session.
    """
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ctype in ("image/jpeg", "image/jpg", "image/png", "application/octet-stream"):
        return await request.body()

    if model is not None and model.image_data:
        raw = model.image_data
        if raw.startswith("data:image"):
            raw = raw.split(",", 1)[1]
        return base64.b64decode(raw)

    # A JSON body that did not come through the model, e.g. a client sending
    # application/json by hand.
    try:
        payload = await request.json()
    except Exception:
        return b""
    raw = (payload or {}).get("image_data") or ""
    if raw.startswith("data:image"):
        raw = raw.split(",", 1)[1]
    return base64.b64decode(raw) if raw else b""

def _student_figures_to_date(cursor, student_id, end_date):
    import reports as _r
    return _r.student_figures_to_date(cursor, student_id, end_date)


class AttendanceSystem:
    def __init__(self):
        self.known_face_encodings = []
        self.known_face_names = []
        self.known_face_ids = []
        self.embedding_method = None  # Track which method was used for stored embeddings
        self.conn = get_connection()
        self.load_student_faces()
        self.init_extended_tables()
        self.init_advanced_tables()
    
    def load_student_faces(self):
        """Load student face encodings, and index them by institute.

        THE CROSS-TENANT HAZARD THIS FIXES: this used to build one flat list of
        every active student's embedding, and the detection endpoints matched
        an incoming face against all of it. With a second institute on the same
        deployment, a student enrolled at institute A walking up to institute
        B's terminal would be recognised — and marked present in a batch that
        is not theirs, in a customer's data that is not theirs.

        The flat lists are still populated, because a single-institute
        deployment uses them unchanged and plenty of code reads them. Alongside
        them `self.face_index` maps institute_id -> (encodings, names, ids), and
        `gallery_for()` is what the detection paths actually call.
        """
        if not hasattr(asian_face_recognizer, 'use_insightface') or not asian_face_recognizer.use_insightface:
            print("[WARN]  buffalo_l model not available")
            return

        cursor = self.conn.cursor()
        try:
            cursor.execute(
                'SELECT s.id, s.name, s.face_encoding, c.institute_id '
                'FROM students s LEFT JOIN courses c ON c.id = s.course_id '
                'WHERE s.status = "active" AND s.face_encoding IS NOT NULL')
            rows = cursor.fetchall()
        except Exception:
            # Pre-migrate_phase10: courses has no institute_id yet.
            cursor.execute('SELECT id, name, face_encoding, NULL FROM students '
                           'WHERE status = "active" AND face_encoding IS NOT NULL')
            rows = cursor.fetchall()

        self.known_face_encodings = []
        self.known_face_names = []
        self.known_face_ids = []
        self.face_index = {}

        embedding_dimensions = []

        for row in rows:
            student_id, name, face_encoding_blob, institute_id = row
            if face_encoding_blob:
                face_encoding = np.frombuffer(face_encoding_blob, dtype=np.float64)
                embedding_dimensions.append(len(face_encoding))
                self.known_face_encodings.append(face_encoding)
                self.known_face_names.append(name)
                self.known_face_ids.append(student_id)

                bucket = self.face_index.setdefault(institute_id,
                                                    {"encodings": [], "names": [], "ids": []})
                bucket["encodings"].append(face_encoding)
                bucket["names"].append(name)
                bucket["ids"].append(student_id)

        self._build_match_matrices()

        # Detect embedding method based on dimensions
        if embedding_dimensions:
            most_common_dim = max(set(embedding_dimensions), key=embedding_dimensions.count)
            if most_common_dim == 512:
                self.embedding_method = "insightface"
                print(f"[STATS] Loaded {len(self.known_face_encodings)} student faces (InsightFace 512D)")
            elif most_common_dim == 128:
                self.embedding_method = "face_recognition"
                print(f"[STATS] Loaded {len(self.known_face_encodings)} student faces (face_recognition 128D)")
            else:
                print(f"[WARN]  Unknown embedding dimension: {most_common_dim}")
                self.embedding_method = "unknown"
        else:
            print("[STATS] No student faces loaded")

        if len(self.face_index) > 1:
            print("[STATS] Face galleries per institute: " + ", ".join(
                f"{k}={len(v['ids'])}" for k, v in sorted(
                    self.face_index.items(), key=lambda kv: (kv[0] is None, kv[0]))))

    # Embeddings are stored float64 (4 KB each) because that is what was
    # written to the blobs, but a cosine similarity does not need it: float32
    # halves the memory traffic and lets BLAS use the wider SIMD path.
    MATCH_DTYPE = np.float32

    def _build_match_matrices(self):
        """Pre-normalise each gallery into one (N, 512) matrix, once.

        Matching used to be a Python loop doing, per known face, two
        np.linalg.norm divisions and a 512-element dot product — and it
        re-normalised the *probe* inside that loop, so once per student
        instead of once per face. Measured on the dev machine, per face:

            gallery      loop      matmul
              100      0.78 ms    0.22 ms
              500      3.53 ms    0.17 ms      21x
             2000     12.42 ms    0.12 ms     108x

        Pre-normalised rows turn the whole thing into `M @ probe`, one BLAS
        call whose cost barely moves with N. It is per *face*, so a group shot
        of eight multiplied the waste by eight.

        Built here rather than lazily because load_student_faces() already
        knows when the gallery changed, and a lazy build would have to decide
        that all over again.
        """
        self.match_index = {}
        for key, bucket in self.face_index.items():
            self.match_index[key] = self._matrix_from(bucket["encodings"])
        self.match_all = self._matrix_from(self.known_face_encodings)

    def _matrix_from(self, encodings):
        """(N, D) float32 with unit-length rows, or None when there is nothing.

        Mixed dimensions can occur on a database that has both InsightFace
        512-D and legacy face_recognition 128-D embeddings; np.stack would
        raise on those, so the majority dimension wins and the rest are left
        to the slow path rather than taking the whole gallery down.
        """
        if not encodings:
            return None
        dims = [len(e) for e in encodings]
        want = max(set(dims), key=dims.count)
        rows = [e for e in encodings if len(e) == want]
        if len(rows) != len(encodings):
            print(f"[WARN] {len(encodings) - len(rows)} face(s) have a "
                  f"non-standard embedding size and are excluded from the "
                  f"fast match path")
            return None
        M = np.stack(rows).astype(self.MATCH_DTYPE, copy=False)
        norms = np.linalg.norm(M, axis=1, keepdims=True)
        norms[norms == 0] = 1.0          # a zero vector matches nothing
        return M / norms

    def gallery_for(self, institute_id=None):
        """(encodings, names, ids) a request is allowed to match against.

        `institute_id=None` means unscoped, which is correct for a superadmin
        and for a single-institute deployment. Anything else gets that
        institute's students only — plus any student whose batch has no
        institute yet, which can only happen on a half-migrated database and
        would otherwise make those students unrecognisable.
        """
        if not hasattr(self, "face_index"):
            self.face_index = {}
        if institute_id is None or tenancy.is_single_tenant(self.conn):
            return (self.known_face_encodings, self.known_face_names, self.known_face_ids)

        encodings, names, ids = [], [], []
        for key in (int(institute_id), None):
            bucket = self.face_index.get(key)
            if not bucket:
                continue
            encodings.extend(bucket["encodings"])
            names.extend(bucket["names"])
            ids.extend(bucket["ids"])
        return encodings, names, ids

    def match_gallery(self, institute_id=None):
        """(matrix, names, ids) for the fast path: `matrix @ probe` gives the
        cosine similarity against every row at once.

        The matrix is None when it could not be built — an empty gallery, or
        mixed embedding dimensions — and callers fall back to gallery_for().
        Returning the names and ids alongside keeps row order and label order
        provably the same, which is the one thing that must not drift: an
        off-by-one here marks the wrong student present.
        """
        if not hasattr(self, "match_index"):
            self._build_match_matrices()
        if institute_id is None or tenancy.is_single_tenant(self.conn):
            return (getattr(self, "match_all", None),
                    self.known_face_names, self.known_face_ids)

        key = int(institute_id)
        buckets = [k for k in (key, None) if self.face_index.get(k)]
        if len(buckets) == 1:
            # The common multi-tenant case: one institute, no concatenation,
            # so the matrix built at load time is used as it is.
            only = buckets[0]
            b = self.face_index[only]
            return self.match_index.get(only), b["names"], b["ids"]

        # A half-migrated database, where some batches have no institute yet.
        encodings, names, ids = self.gallery_for(institute_id)
        return self._matrix_from(encodings), names, ids

    def start_registration_session(self, name: str, email: str, student_id: str):
        """Start a new registration session"""
        session_id = str(uuid.uuid4())
        
        # Check if student already exists. A pre-loaded (CSV) student with no
        # face yet is allowed to register — we UPDATE that row on completion.
        cursor = self.conn.cursor()
        cursor.execute(
            'SELECT id, face_encoding, name, email FROM students WHERE student_id = ? OR email = ?',
            (student_id, email),
        )
        existing = cursor.fetchone()
        if existing and existing[1] is not None:
            return None, "Student already registered with this ID or email"

        # If a pending student exists, reuse their stored name/email
        if existing:
            name = name or existing[2]
            email = email or existing[3]

        # Create session
        student_data = {
            'name': name,
            'email': email,
            'student_id': student_id
        }
        
        expires_at = datetime.now() + timedelta(minutes=30)
        
        cursor.execute('''
            INSERT INTO registration_sessions 
            (session_id, student_data, expires_at)
            VALUES (?, ?, ?)
        ''', (session_id, json.dumps(student_data), expires_at.isoformat()))
        
        self.conn.commit()
        return session_id, "Registration session started"
    
    # Same threshold as recognition, and deliberately so: "these two
    # embeddings are the same person" is one question, asked here to
    # block a second registration and at the camera to mark attendance.
    DUPLICATE_FACE_THRESHOLD = FACE_MATCH_THRESHOLD

    def find_matching_student(self, encoding, exclude_student_code=None, exclude_db_id=None):
        """Return (student_name, similarity) if `encoding` already belongs to a
        registered student, else (None, 0.0).

        Used to stop the same person registering under two roll numbers.
        """
        try:
            if encoding is None or not len(self.known_face_encodings):
                return None, 0.0

            exclude_ids = set()
            cur = self.conn.cursor()
            if exclude_student_code is not None:
                row = cur.execute(
                    "SELECT id FROM students WHERE student_id = ?", (exclude_student_code,)
                ).fetchone()
                if row:
                    exclude_ids.add(row[0])
            if exclude_db_id is not None:
                exclude_ids.add(exclude_db_id)

            best_name, best_sim = None, 0.0
            matrix = getattr(self, "match_all", None)

            if matrix is not None and len(self.known_face_ids):
                enc = np.asarray(encoding, dtype=self.MATCH_DTYPE)
                n = np.linalg.norm(enc)
                if n == 0 or enc.shape[0] != matrix.shape[1]:
                    return None, 0.0
                sims = matrix @ (enc / n)
                if exclude_ids:
                    # Mask rather than filter, so row order still lines up
                    # with known_face_names. -inf can never win an argmax.
                    for i, db_id in enumerate(self.known_face_ids):
                        if db_id in exclude_ids:
                            sims[i] = -np.inf
                i = int(np.argmax(sims))
                if np.isfinite(sims[i]):
                    best_sim = float(sims[i])
                    best_name = self.known_face_names[i]
            else:
                enc = np.asarray(encoding, dtype=np.float64)
                enc_norm = enc / np.linalg.norm(enc)
                for known, db_id, name in zip(self.known_face_encodings,
                                              self.known_face_ids,
                                              self.known_face_names):
                    if db_id in exclude_ids:
                        continue
                    k = np.asarray(known, dtype=np.float64)
                    if k.shape != enc_norm.shape:
                        continue
                    sim = float(np.dot(enc_norm, k / np.linalg.norm(k)))
                    if sim > best_sim:
                        best_sim, best_name = sim, name

            if best_sim >= self.DUPLICATE_FACE_THRESHOLD:
                return best_name, best_sim
            return None, best_sim
        except Exception as e:
            print(f"[WARN] duplicate-face check skipped: {e}")
            return None, 0.0

    def build_session_encoding(self, session_id: str):
        """Average the captured photos of a registration session.

        Returns (average_encoding, photos_uploaded, verification_score) or
        (None, 0, 0.0) when the session has no usable photos.
        """
        try:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT photos_uploaded FROM registration_sessions WHERE session_id = ?",
                (session_id,),
            )
            row = cursor.fetchone()
            photos_uploaded = row[0] if row else 0

            temp_file = f"temp_encodings_{session_id}.npy"
            if not os.path.exists(temp_file):
                return None, photos_uploaded, 0.0

            encodings_data = np.load(temp_file, allow_pickle=True).tolist()
            encodings = [np.array(item['encoding']) for item in encodings_data]
            if not encodings:
                return None, photos_uploaded, 0.0

            average_encoding = np.mean(encodings, axis=0)
            avg_norm = average_encoding / np.linalg.norm(average_encoding)
            sims = [float(np.dot(e / np.linalg.norm(e), avg_norm)) for e in encodings]
            verification_score = float(np.mean(sims)) if sims else 0.8
            return average_encoding, len(encodings), verification_score
        except Exception as e:
            print(f"[ERROR] build_session_encoding: {e}")
            return None, 0, 0.0

    def process_face_photo(self, image_data: str, session_id: str):
        """Process a face photo and extract encoding"""
        if not FACE_RECOGNITION_AVAILABLE:
            return None, "Face recognition not available - using basic mode"
        
        try:
            # Convert base64 to image
            if image_data.startswith('data:image'):
                image_data = image_data.split(',')[1]
            
            image_bytes = base64.b64decode(image_data)
            image = Image.open(io.BytesIO(image_bytes))
            
            # Convert to RGB
            if image.mode != 'RGB':
                image = image.convert('RGB')
            
            image_array = np.array(image)
            
            # Use buffalo_l for registration (same as detection)
            detected_faces = asian_face_recognizer.detect_faces_optimized(image_array)

            if len(detected_faces) == 0:
                return None, "No face detected in image"

            if len(detected_faces) > 1:
                return None, "Multiple faces detected. Please ensure only one face is visible"

            # Get buffalo_l face encoding (512D)
            face_data = detected_faces[0]
            
            # --- ANTI-SPOOFING GATE (Registration) ---
            # Registration is done in person by staff, and the liveness model is
            # erratic on real faces, so liveness is SKIPPED here by default.
            # (Attendance detection still enforces liveness.) To enforce it during
            # registration too, set ANTISPOOF_ON_REGISTRATION=1.
            if os.getenv("ANTISPOOF_ON_REGISTRATION", "").strip() in ("1", "true", "True", "yes"):
                liveness = anti_spoof_checker.check(image_array, face_data['location'])
                if not liveness['is_real']:
                    return None, f"Liveness check failed — live face required (score: {liveness['score']:.2f}). Photos and screens are not accepted."
            # --- END ANTI-SPOOFING GATE ---
            
            face_encoding = face_data['embedding']
            face_locations = [face_data['location']]  # For compatibility

            print(f"[DEBUG] 🎯 REGISTRATION: Generated {len(face_encoding)}D embedding")
            print(f"[DEBUG] Registration face encoding: {face_encoding[:10]} ... (truncated)")
            
            # Calculate quality score
            face_location = face_locations[0]
            face_height = face_location[2] - face_location[0]
            face_width = face_location[1] - face_location[3]
            face_area = face_height * face_width
            
            image_area = image_array.shape[0] * image_array.shape[1]
            quality_score = min(face_area / image_area * 100, 10.0)
            
            # Get student info for organized storage
            cursor = self.conn.cursor()
            cursor.execute('SELECT student_data FROM registration_sessions WHERE session_id = ?', (session_id,))
            session_data = cursor.fetchone()
            
            if session_data:
                student_info = json.loads(session_data[0])
                student_id = student_info['student_id']
                student_name = student_info['name']
                
                # Save image in organized directory structure
                timestamp = str(int(datetime.now().timestamp()))
                photo_path = get_student_photo_path(student_id, student_name, session_id, timestamp)
                image.save(photo_path, 'JPEG', quality=90)
            else:
                # Fallback to old method
                photo_filename = f"{session_id}_{datetime.now().timestamp()}.jpg"
                photo_path = os.path.join('student_photos', photo_filename)
                image.save(photo_path, 'JPEG', quality=90)
            
            return {
                'encoding': face_encoding,
                'quality_score': quality_score,
                'photo_path': photo_path
            }, "Face processed successfully"
            
        except Exception as e:
            return None, f"Error processing image: {str(e)}"
    
    def add_face_encoding(self, session_id: str, encoding_data):
        """Add face encoding to session"""
        cursor = self.conn.cursor()
        cursor.execute('''
            SELECT student_data, photos_uploaded FROM registration_sessions 
            WHERE session_id = ? AND status = 'in_progress'
        ''', (session_id,))
        
        session = cursor.fetchone()
        if not session:
            return False, "Invalid or expired session"
        
        # Store encoding temporarily
        temp_file = f"temp_encodings_{session_id}.npy"
        
        if os.path.exists(temp_file):
            existing = np.load(temp_file, allow_pickle=True).tolist()
        else:
            existing = []
        
        existing.append({
            'encoding': encoding_data['encoding'].tolist(),
            'quality_score': encoding_data['quality_score'],
            'photo_path': encoding_data['photo_path']
        })
        
        np.save(temp_file, existing)
        
        photos_uploaded = session[1] + 1
        cursor.execute('''
            UPDATE registration_sessions 
            SET photos_uploaded = ?
            WHERE session_id = ?
        ''', (photos_uploaded, session_id))
        
        self.conn.commit()
        return True, f"Photo {photos_uploaded} processed successfully"
    
    def complete_registration(self, session_id: str):
        """Complete student registration"""
        cursor = self.conn.cursor()
        cursor.execute('''
            SELECT student_data, photos_uploaded FROM registration_sessions 
            WHERE session_id = ? AND status = 'in_progress'
        ''', (session_id,))
        
        session = cursor.fetchone()
        if not session:
            return False, "Invalid or expired session"
        
        student_data = json.loads(session[0])
        photos_uploaded = session[1]
        
        if photos_uploaded < 3:  # Minimum 3 photos
            return False, f"Need at least 3 photos, got {photos_uploaded}"
        
        try:
            # Load encodings
            temp_file = f"temp_encodings_{session_id}.npy"
            if not os.path.exists(temp_file):
                return False, "No face encodings found"
            
            encodings_data = np.load(temp_file, allow_pickle=True).tolist()
            
            # Calculate average encoding
            encodings = [np.array(item['encoding']) for item in encodings_data]
            average_encoding = np.mean(encodings, axis=0)
            
            # Calculate verification score
            if FACE_RECOGNITION_AVAILABLE:
                # Use cosine distance for InsightFace
                distances = []
                for encoding in encodings:
                    face_norm = encoding / np.linalg.norm(encoding)
                    avg_norm = average_encoding / np.linalg.norm(average_encoding)
                    similarity = np.dot(face_norm, avg_norm)
                    distances.append(1.0 - similarity)
                verification_score = 1.0 - np.mean(distances)
            else:
                verification_score = 0.8  # Default score
            
            # --- DUPLICATE FACE CHECK -------------------------------------
            # Reject if this face is already registered to a DIFFERENT student,
            # which would otherwise allow one person to hold two roll numbers
            # (or a student to register a friend's face on their own account).
            dup_name, dup_sim = self.find_matching_student(
                average_encoding, exclude_student_code=student_data['student_id']
            )
            if dup_name:
                return False, (f"This face is already registered to {dup_name} "
                               f"(match {dup_sim:.0%}). A person can only be registered once. "
                               f"If this is wrong, ask an admin to remove the other record.")
            # --- END DUPLICATE FACE CHECK ---------------------------------

            # If the student was pre-loaded (CSV onboarding), UPDATE that row so
            # we don't create a duplicate; otherwise INSERT a new student.
            cursor.execute(
                'SELECT id FROM students WHERE student_id = ?',
                (student_data['student_id'],),
            )
            existing = cursor.fetchone()

            if existing:
                new_student_id = existing[0]
                cursor.execute('''
                    UPDATE students
                    SET face_encoding = ?, photo_count = ?, verification_score = ?,
                        status = 'active', registration_date = CURRENT_TIMESTAMP
                    WHERE id = ?
                ''', (
                    average_encoding.tobytes(),
                    photos_uploaded,
                    verification_score,
                    new_student_id,
                ))
                # Clear any stale per-photo encodings for this student
                cursor.execute('DELETE FROM face_encodings WHERE student_id = ?', (new_student_id,))
            else:
                cursor.execute('''
                    INSERT INTO students
                    (student_id, name, email, face_encoding, photo_count, verification_score, status)
                    VALUES (?, ?, ?, ?, ?, ?, 'active')
                ''', (
                    student_data['student_id'],
                    student_data['name'],
                    student_data['email'],
                    average_encoding.tobytes(),
                    photos_uploaded,
                    verification_score
                ))
                new_student_id = cursor.lastrowid

            # Insert individual encodings
            for encoding_item in encodings_data:
                cursor.execute('''
                    INSERT INTO face_encodings 
                    (student_id, encoding_data, photo_path, quality_score)
                    VALUES (?, ?, ?, ?)
                ''', (
                    new_student_id,
                    np.array(encoding_item['encoding']).tobytes(),
                    encoding_item['photo_path'],
                    encoding_item['quality_score']
                ))
            
            # Mark session completed
            cursor.execute('''
                UPDATE registration_sessions 
                SET status = 'completed'
                WHERE session_id = ?
            ''', (session_id,))
            
            self.conn.commit()
            
            # Reload student faces
            self.load_student_faces()
            
            # Clean up
            if os.path.exists(temp_file):
                os.remove(temp_file)
            
            return True, f"Registration completed for {student_data['name']}"
            
        except Exception as e:
            return False, f"Registration failed: {str(e)}"
        
    def init_extended_tables(self):
        """Initialize additional tables for enhanced attendance management"""
        cursor = self.conn.cursor()
        SERIAL = "SERIAL PRIMARY KEY" if is_postgres() else "INTEGER PRIMARY KEY AUTOINCREMENT"
        
        # Create holidays table
        cursor.execute(f'''
            CREATE TABLE IF NOT EXISTS holidays (
                id {SERIAL},
                date DATE NOT NULL UNIQUE,
                name TEXT NOT NULL,
                type TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        # course_settings was created here. It was never written to and never
        # read -- a CREATE TABLE and nothing else, anywhere in the codebase.
        # migrate_phase13 drops it; not re-creating it is what makes that
        # stick. Academic years and semesters live on `courses`.

        # Add new columns to attendance table if they don't exist
        from db import column_exists
        if not column_exists(self.conn, 'attendance', 'manual_reason'):
            cursor.execute('ALTER TABLE attendance ADD COLUMN manual_reason TEXT')
        if not column_exists(self.conn, 'attendance', 'is_manual'):
            cursor.execute('ALTER TABLE attendance ADD COLUMN is_manual BOOLEAN DEFAULT FALSE')
        self.conn.commit()
    
    def init_advanced_tables(self):
        """Initialize advanced tables for course and session management"""
        cursor = self.conn.cursor()
        SERIAL = "SERIAL PRIMARY KEY" if is_postgres() else "INTEGER PRIMARY KEY AUTOINCREMENT"
        
        # Courses table
        cursor.execute(f'''
            CREATE TABLE IF NOT EXISTS courses (
                id {SERIAL},
                name TEXT NOT NULL,
                start_date DATE NOT NULL,
                end_date DATE NOT NULL,
                description TEXT,
                is_active BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        
        # Session configurations table
        cursor.execute(f'''
            CREATE TABLE IF NOT EXISTS session_configs (
                id {SERIAL},
                course_id INTEGER,
                session_type TEXT NOT NULL,
                start_time TIME NOT NULL,
                end_time TIME NOT NULL,
                is_active BOOLEAN DEFAULT TRUE,
                FOREIGN KEY (course_id) REFERENCES courses (id)
            )
        ''')
        
        # NOTE: `session_attendance` used to be created here. It was a third
        # attendance store alongside `attendance` (what every report and
        # analytic reads) and `slot_attendance` (which enforces one mark per
        # slot). Nothing ever wrote it — its only writer was a method in the
        # retired phase1_integration module that was never attached to this
        # class — so it is no longer created on fresh installs. An existing
        # deployment keeps its empty table; dropping it is safe but left to a
        # deliberate manual step rather than an automatic migration.

        # Add columns to existing attendance table if they don't exist
        from db import column_exists
        if not column_exists(self.conn, 'attendance', 'session_type'):
            cursor.execute("ALTER TABLE attendance ADD COLUMN session_type TEXT DEFAULT 'morning'")
        if not column_exists(self.conn, 'attendance', 'is_late'):
            cursor.execute('ALTER TABLE attendance ADD COLUMN is_late BOOLEAN DEFAULT FALSE')
        
        # Create default course if none exists
        cursor.execute('SELECT COUNT(*) FROM courses WHERE is_active = TRUE')
        if cursor.fetchone()[0] == 0:
            from datetime import date
            today = date.today()
            start_date = date(today.year, 1, 1)
            end_date = date(today.year, 12, 31)
            
            cursor.execute('''
                INSERT INTO courses (name, start_date, end_date, description)
                VALUES (?, ?, ?, ?)
            ''', (
                f"Default Course - {today.year}",
                start_date.strftime('%Y-%m-%d'),
                end_date.strftime('%Y-%m-%d'),
                "Default course created automatically"
            ))
            
            course_id = cursor.lastrowid
            
            cursor.execute('''
                INSERT INTO session_configs (course_id, session_type, start_time, end_time)
                VALUES (?, ?, ?, ?), (?, ?, ?, ?), (?, ?, ?, ?), (?, ?, ?, ?)
            ''', (
                    course_id, 'morning_1', '08:30:00', '09:30:00',
                    course_id, 'morning_2', '11:00:00', '11:15:00',
                    course_id, 'afternoon_1', '13:45:00', '14:00:00',
                    course_id, 'afternoon_2', '16:15:00', '16:45:00'
            ))
        
        self.conn.commit()

    def get_active_course(self):
        """Get the currently active course"""
        cursor = self.conn.cursor()
        cursor.execute('''
            SELECT id, name, start_date, end_date, description
            FROM courses 
            WHERE is_active = TRUE 
            ORDER BY created_at DESC LIMIT 1
        ''')
        return cursor.fetchone()

    def is_session_active(self, session_type: str, current_time=None):
        """Check if a session is currently active"""
        if current_time is None:
            current_time = datetime.now().time()
        elif isinstance(current_time, str):
            current_time = datetime.strptime(current_time, '%H:%M:%S').time()
        
        course = self.get_active_course()
        if not course:
            return False
        
        cursor = self.conn.cursor()
        cursor.execute('''
            SELECT start_time, end_time
            FROM session_configs
            WHERE course_id = ? AND session_type = ? AND is_active = TRUE
        ''', (course[0], session_type))
        
        session_config = cursor.fetchone()
        if not session_config:
            return False
        
        start_time = datetime.strptime(session_config[0], '%H:%M:%S').time()
        end_time = datetime.strptime(session_config[1], '%H:%M:%S').time()
        
        return start_time <= current_time <= end_time

    def create_course(self, name: str, start_date: str, end_date: str, description: str = None):
        """Create a new course"""
        cursor = self.conn.cursor()
        
        try:
            cursor.execute('UPDATE courses SET is_active = FALSE')
            
            cursor.execute('''
                INSERT INTO courses (name, start_date, end_date, description)
                VALUES (?, ?, ?, ?)
            ''', (name, start_date, end_date, description))
            
            course_id = cursor.lastrowid
            
            cursor.execute('''
                INSERT INTO session_configs (course_id, session_type, start_time, end_time)
                VALUES (?, ?, ?, ?), (?, ?, ?, ?), (?, ?, ?, ?), (?, ?, ?, ?)
            ''', (
                course_id, 'morning_1', '08:30:00', '09:30:00',
                course_id, 'morning_2', '11:00:00', '11:15:00',
                course_id, 'afternoon_1', '13:45:00', '14:00:00',
                course_id, 'afternoon_2', '16:15:00', '16:45:00'
            ))
            
        except Exception as e:
            return False, f"Failed to create course: {str(e)}"

    def get_student_slot_attendance_data(self, student_id: int):
        """Per-day slot detail for one student; the percentage is the shared
        slot-based figure (reports._student_figures)."""
        cursor = self.conn.cursor()
        timezone = pytz.timezone('Asia/Kolkata')
        fig = _student_figures_to_date(cursor, student_id, datetime.now(timezone).date())
        slots = fig["slots_per_day"]

        slot_summary = {}
        for date_str, slot_id, time_marked in cursor.execute(
                "SELECT date, slot_id, time_marked FROM slot_attendance "
                "WHERE student_id = ? ORDER BY date, slot_id", (student_id,)).fetchall():
            slot_summary.setdefault(date_str, {})[slot_id] = time_marked

        attendance_with_sessions = {}
        for d, n in fig["per_day"].items():
            ds = d.strftime('%Y-%m-%d')
            sess = slot_summary.get(ds, {})
            attendance_with_sessions[ds] = {
                'status': 'present' if n >= slots else ('partial' if n else 'absent'),
                'count': n,
                'm1': sess.get('morning_1'),
                'm2': sess.get('morning_2'),
                'a1': sess.get('afternoon_1'),
                'a2': sess.get('afternoon_2')
            }

        return {
            'success': True,
            'attendance': attendance_with_sessions,
            'stats': {
                'full_days': sum(1 for n in fig["per_day"].values() if n >= slots),
                'half_days': len(fig["partial_days"]),  # name kept for the frontend
                'absent_days': len(fig["absent_days"]),
                'holidays': fig["holidays"],
                'percentage': fig["rate"],
                'total_working_days': len(fig["working"])
            }
        }



    def get_today_attendance(self, session=None):
        """Today's attendance, one row per active student.

        Reads the primary `attendance` table. It previously joined
        `session_attendance` on session_type 'morning'/'afternoon' — a table
        nothing has ever written (its only writer lived in the retired
        phase1_integration module, and the slot keys are 'morning_1' etc.
        anyway), so both time columns came back NULL for everyone and the
        admin page's "Present Today" was meaningless.

        Returns tuples of
            (name, roll_no, email, morning_time, afternoon_time, first_time)
        where `first_time` is the earliest mark of the day regardless of slot.
        A whole-day manual or bulk mark carries no session_type, so it shows up
        in `first_time` only — which is why presence must be judged on that
        column and not on the two slot columns.
        """
        timezone = pytz.timezone('Asia/Kolkata')
        today = datetime.now(timezone).date().strftime('%Y-%m-%d')
        cursor = self.conn.cursor()

        # Every active student's name and email, so it has to respect the
        # caller's institute.
        where, params = (tenancy.student_filter(self.conn, session, "s.course_id")
                         if session else ("", []))

        sql = """
            SELECT s.name, s.student_id, s.email,
                   MIN(CASE WHEN a.session_type LIKE 'morning%' THEN a.time_in END)
                       AS morning_time,
                   MIN(CASE WHEN a.session_type LIKE 'afternoon%' THEN a.time_in END)
                       AS afternoon_time,
                   MIN(a.time_in) AS first_time
            FROM students s
            LEFT JOIN attendance a
                   ON a.student_id = s.id AND a.date = ?
            WHERE s.status = 'active'
        """ + where + """
            GROUP BY s.id, s.name, s.student_id, s.email
            ORDER BY s.name
        """
        cursor.execute(sql, tuple([today] + params))

        return cursor.fetchall()

    # mark_manual_session_attendance() was removed here. It wrote only to
    # `slot_attendance`, never to `attendance` — the table every report,
    # analytic and export reads — so a teacher's manual mark left the student
    # absent in every figure that mattered. /api/attendance/manual/session now
    # delegates to the bulk-mark path, which writes the right table and also
    # refuses Sundays, holidays and batches the caller does not own.

    def get_student_count(self, session=None):
        """Active students the caller is allowed to see.

        Unscoped this reported every institute's students on a shared
        deployment — both a leak and simply the wrong number on screen.
        """
        where, params = (tenancy.student_filter(self.conn, session)
                         if session else ("", []))
        cursor = self.conn.cursor()
        cursor.execute(
            'SELECT COUNT(*) FROM students WHERE status = "active"' + where,
            tuple(params))
        return cursor.fetchone()[0]
           


    def add_holiday(self, date_str: str, name: str, holiday_type: str, course_id: int = None):
        """Add a holiday (course_id None = applies to all batches)."""
        cursor = self.conn.cursor()
        try:
            cursor.execute('INSERT INTO holidays (date, name, type, course_id) VALUES (?, ?, ?, ?)',
                          (date_str, name, holiday_type, course_id))
            self.conn.commit()
            return True, "Holiday added successfully"
        except Exception as e:
            return False, f"Holiday already exists: {str(e)}"

    def get_holidays(self, course_ids=None):
        """Get holidays. If course_ids is a list, return global holidays plus those batches'."""
        cursor = self.conn.cursor()
        cursor.execute('''SELECT h.id, h.date, h.name, h.type, h.course_id, c.name
                          FROM holidays h LEFT JOIN courses c ON c.id = h.course_id
                          ORDER BY h.date DESC''')
        rows = cursor.fetchall()
        holidays = []
        for h in rows:
            if course_ids is not None and h[4] is not None and h[4] not in course_ids:
                continue
            holidays.append({
                'id': h[0], 'date': h[1], 'name': h[2], 'type': h[3],
                'course_id': h[4], 'batch': h[5] or 'All batches',
            })
        return {'success': True, 'holidays': holidays}
        
    def get_student_attendance_data(self, student_id: int):
        """Per-day attendance for one student; the percentage is the shared
        slot-based figure (reports._student_figures)."""
        cursor = self.conn.cursor()
        fig = _student_figures_to_date(cursor, student_id, date.today())
        slots = fig["slots_per_day"]

        # first mark time per date, for the calendar tooltip
        times = {}
        for d_, t_ in cursor.execute(
                "SELECT date, time_in FROM attendance WHERE student_id = ? "
                "ORDER BY time_in", (student_id,)).fetchall():
            times.setdefault(str(d_)[:10], t_)

        attendance_with_sessions = {}
        for d, n in fig["per_day"].items():
            ds = d.strftime('%Y-%m-%d')
            attendance_with_sessions[ds] = {
                'status': 'present' if n >= slots else ('partial' if n else 'absent'),
                'morning': times.get(ds) if n else None,
                'afternoon': times.get(ds) if n else None,
            }

        full_days = sum(1 for n in fig["per_day"].values() if n >= slots)
        return {
            'success': True,
            'attendance': attendance_with_sessions,
            'stats': {
                'full_days': full_days,
                'half_days': len(fig["partial_days"]),
                'absent_days': len(fig["absent_days"]),
                'holidays': fig["holidays"],
                'percentage': fig["rate"],
                'total_working_days': len(fig["working"])
            }
        }

    def delete_holiday(self, holiday_id: int):
        """Delete a holiday"""
        cursor = self.conn.cursor()
        cursor.execute('DELETE FROM holidays WHERE id = ?', (holiday_id,))
        
        if cursor.rowcount > 0:
            self.conn.commit()
            return True, "Holiday deleted successfully"
        else:
            return False, "Holiday not found"

# Initialize attendance system
attendance_system = AttendanceSystem()

# Clear scratch files left by registrations that were started and abandoned.
sweep_stale_registration_files()

# Now that base tables (courses, session_configs, students, …) exist, build the
# slot manager (it reads those tables at construction time).
attendance_manager = create_slot_manager_instance()


def get_slot_manager():
    """The one AttendanceSlotManager, instead of a fresh one per request.

    Six handlers called create_slot_manager_instance() on every request, two
    of them the hottest paths in the app: /api/attendance/live-count, which
    every terminal and every open attendance page polls every 10 seconds, and
    /api/detect_attendance_slots, which each terminal posts to every 3
    seconds. Its constructor is not cheap and, worse, not read-only:

        a new DB connection
        5x CREATE TABLE IF NOT EXISTS  + commit     <- a write lock
        load_session_configs()         4 SELECTs
        ensure_default_configs()       + commit     <- another write lock

    So each terminal took roughly 80 write locks a minute on a database that
    takes one writer at a time, purely to re-create tables that already
    existed. Four terminals at a slot boundary -- exactly when marking is
    heaviest -- is over 300 a minute. That is what SQLITE_BUSY_TIMEOUT_MS was
    quietly absorbing.

    Nothing needed the fresh instance: config changes already call
    reload_config() on this shared one (see PUT /api/admin/session-config),
    which is the only state it caches.
    """
    global attendance_manager
    if attendance_manager is None:
        attendance_manager = create_slot_manager_instance()
    return attendance_manager

# Session management helpers
def get_user_from_session(request: Request) -> Optional[dict]:
    """Simple session check - you can enhance this later"""
    # For now, we'll use a simple referer-based check
    referer = request.headers.get("referer", "")
    
    if any(path in referer for path in ["/dashboard", "/admin", "/students", "/attendance"]):
        return {"authenticated": True, "type": "admin"}
    
    return None

def is_authenticated_request(request: Request) -> bool:
    """Check if request comes from authenticated session"""
    return get_user_from_session(request) is not None

# Simple models for login
class SimpleAdminLogin(BaseModel):
    username: str
    password: str

# There was a SimpleFaceLogin model here, for POST /api/face-login, which
# took a base64 image and returned a signed-in student session. It is gone:
# see the note above the student login handler for why a face is an
# attendance signal here and never a credential.

from auth_utils import verify_password, hash_password, default_student_password

class StudentLogin(BaseModel):
    student_id: str
    password: str


# --- Login rate limiting --------------------------------------------------
# The implementation lives in login_throttle.py (DB-backed, so lockouts now
# survive a restart). These thin wrappers keep the existing call sites and
# bind the module to the session connection.
import login_throttle

LOGIN_MAX_ATTEMPTS = login_throttle.MAX_ATTEMPTS
LOGIN_LOCKOUT_MINUTES = login_throttle.LOCKOUT_MINUTES


def login_blocked(identifier: str):
    """(blocked, seconds_remaining) for this identifier."""
    return login_throttle.is_blocked(_session_conn, identifier)


def record_login_failure(identifier: str):
    login_throttle.record_failure(_session_conn, identifier)


def clear_login_failures(identifier: str):
    login_throttle.clear(_session_conn, identifier)


def institute_suspended(institute_id) -> bool:
    """True when this institute has been suspended from the platform console."""
    if institute_id is None:
        return False
    try:
        row = attendance_system.conn.execute(
            "SELECT is_active FROM institutes WHERE id = ?", (institute_id,)).fetchone()
    except Exception:
        return False      # pre-migrate_phase10: no institutes table
    return bool(row) and not row[0]


def authenticate_user(username: str, password: str, roles: List[str]) -> Optional[dict]:
    """Authenticate an admin/teacher against the users table.

    Returns a user_info dict on success, else None.
    """
    try:
        row = attendance_system.conn.execute(
            "SELECT id, username, name, password_hash, role, is_active, "
            "must_change_password, institute_id FROM users WHERE username = ?",
            (username,),
        ).fetchone()
    except Exception:
        # Pre-migrate_phase10 database: no institute_id column yet.
        row = attendance_system.conn.execute(
            "SELECT id, username, name, password_hash, role, is_active, "
            "must_change_password, NULL FROM users WHERE username = ?",
            (username,),
        ).fetchone()
    if not row:
        return None
    uid, uname, name, pw_hash, role, is_active, must_change, institute_id = row
    if not is_active or role not in roles:
        return None
    if not verify_password(password, pw_hash):
        return None
    if institute_suspended(institute_id):
        return None
    return {
        "id": uid,
        "username": uname,
        "name": name or uname,
        "role": role,
        "must_change_password": bool(must_change),
        # Carried on the session so every later request knows which institute
        # this principal belongs to without another lookup. NULL for a
        # superadmin, which tenancy.institute_for_session reads as "all".
        "institute_id": institute_id,
    }

# API Routes
@app.get("/")
async def root(request: Request, session: Optional[Dict[str, Any]] = Depends(get_current_session)):
    """Smart root route with session checking"""
    from fastapi.responses import RedirectResponse
    
    # Clean up expired sessions
    SessionManager.cleanup_expired_sessions()
    
    # If user has valid session, redirect based on type
    if session:
        user_type = session.get("user_type", "")
        if user_type == "admin":
            return RedirectResponse(url="/dashboard")
        elif user_type == "teacher":
            return RedirectResponse(url="/teacher")
        elif user_type == "student":
            return RedirectResponse(url="/student")
        elif user_type == "terminal":
            return RedirectResponse(url="/attendance")
        elif user_type == "user":
            return RedirectResponse(url="/attendance")
        else:
            return RedirectResponse(url="/dashboard")

    # No session, go to login
    return RedirectResponse(url="/login")

@app.get("/login", response_class=HTMLResponse)
async def simple_login_page(request: Request):
    """Simple dual login page"""
    return templates.TemplateResponse("simple_login.html", {"request": request})

def audit(session, action, target=None, details=None, course_id=None,
          institute_id=_UNSET):
    """Record a sensitive action (who did what). Best-effort: never raises.

    `institute_id` decides who may later read the entry:

        a number  the institute it belongs to; its admins see it
        None      platform level; only a superadmin sees it

    Left unset it is inferred — the batch's institute if there is one, else
    the actor's. A superadmin acting with no batch in play therefore records
    a platform-level entry, which is what stopped one customer's dashboard
    showing that another customer had just been created.
    """
    try:
        info = (session or {}).get("user_info", {}) or {}
        conn = attendance_system.conn

        if institute_id is _UNSET:
            institute_id = None
            if course_id is not None:
                institute_id = tenancy.institute_of_course(conn, course_id)
            if institute_id is None:
                institute_id = tenancy.institute_for_session(session)

        try:
            conn.execute(
                "INSERT INTO audit_log (actor_type, actor_id, actor_name, action, "
                "target, details, course_id, institute_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ((session or {}).get("user_type"), info.get("id"),
                 info.get("name") or info.get("username"),
                 action, str(target) if target is not None else None,
                 str(details) if details is not None else None, course_id,
                 institute_id),
            )
        except Exception:
            # Pre-migrate_phase11 database: no institute_id column yet.
            conn.execute(
                "INSERT INTO audit_log (actor_type, actor_id, actor_name, action, "
                "target, details, course_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ((session or {}).get("user_type"), info.get("id"),
                 info.get("name") or info.get("username"),
                 action, str(target) if target is not None else None,
                 str(details) if details is not None else None, course_id),
            )
        conn.commit()
    except Exception as e:
        print(f"[WARN] audit log skipped ({action}): {e}")


LATE_GRACE_MINUTES = int(os.getenv("LATE_GRACE_MINUTES", "10") or 10)


def compute_is_late(slot_key: str = None, when: datetime = None,
                    course_id: int = None) -> bool:
    """True when the arrival is more than LATE_GRACE_MINUTES after the slot start.

    course_id matters: slot timings are configured per batch, so lateness has to
    be judged against the student's own batch. Without it a student could be
    flagged late against another batch's earlier start time.

    Falls back to False when no slot is active or slot timings can't be read,
    so a failure here can never wrongly flag a student.
    """
    try:
        if attendance_manager is None:
            return False
        now = when or datetime.now(timezone)
        slots = attendance_manager.slots_for_course(course_id) or {}

        if slot_key and slot_key in slots:
            slot = slots[slot_key]
        else:
            current = attendance_manager.get_current_slot(now, course_id)
            if not current:
                return False
            slot = current.get("slot_info") or {}

        start = slot.get("start_time")
        if start is None:
            return False

        now_t = now.time()
        start_minutes = start.hour * 60 + start.minute
        now_minutes = now_t.hour * 60 + now_t.minute
        return (now_minutes - start_minutes) > LATE_GRACE_MINUTES
    except Exception as e:
        print(f"[WARN] late check skipped: {e}")
        return False


# Session cookies are marked Secure by default because this app serves HTTPS
# (both the VM and the local dev server). Set COOKIE_SECURE=0 in .env only if you
# deliberately run it over plain HTTP — without Secure, the session cookie can be
# sent over an unencrypted request and stolen.
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "1").strip().lower() not in ("0", "false", "no")


def _set_session_cookie(response: Response, session_token: str):
    response.set_cookie(
        key="session_token",
        value=session_token,
        max_age=SESSION_TIMEOUT_HOURS * 3600,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
    )


@app.post("/api/admin-login")
async def simple_admin_login(login_data: SimpleAdminLogin, response: Response):
    """Staff login (admin or teacher), authenticated against the users table."""
    try:
        username = (login_data.username or "").strip()
        password = login_data.password or ""

        blocked, wait = login_blocked(username)
        if blocked:
            return {"success": False,
                    "message": f"Too many failed attempts. Try again in {max(1, wait // 60)} minute(s)."}

        # 'superadmin' belongs here: migrate_phase10 added the role and
        # require_superadmin guards the platform console, but this list did
        # not include it — so the role existed and nobody could ever log in
        # as one.
        user_info = authenticate_user(username, password,
                                      roles=["superadmin", "admin", "teacher"])
        if not user_info:
            record_login_failure(username)
            return {"success": False, "message": "Invalid username or password"}
        clear_login_failures(username)

        role = user_info["role"]
        session_token = SessionManager.create_session(role, user_info)
        _set_session_cookie(response, session_token)

        redirect = {"superadmin": "/superadmin",
                    "admin": "/dashboard"}.get(role, "/teacher")
        if user_info.get("must_change_password"):
            redirect = "/change-password"

        return {
            "success": True,
            "message": f"{role.title()} login successful",
            "user_type": role,
            "username": username,
            "must_change_password": user_info.get("must_change_password", False),
            "redirect_url": redirect,
        }
    except Exception as e:
        print(f"[ERROR] login: {e}")
        return {"success": False, "message": "Login failed. Please try again."}


@app.post("/api/user-login")
async def user_login(login_data: SimpleAdminLogin, response: Response):
    """Student login: roll number (student_id) + password, against students table.

    This is the only way a student signs in. There used to be a second one,
    POST /api/face-login, which took a base64 image and handed back a student
    session cookie — no password. It was reachable, unauthenticated, and
    documented in the README, but no page in the app ever called it.

    It is deleted rather than hardened, because an HTTP endpoint cannot tell a
    live face from a photograph of one. Nothing attests that the bytes came
    from a camera at all: a student's photo lifted off social media, posted to
    the endpoint, returned their account. It was also the one login path with
    no throttle, so the gallery could be brute-forced at will.

    The attendance terminal matches faces too, and that is fine, because the
    difference is what a match buys you. There a face is an attendance signal,
    on a staff-provisioned kiosk, behind a per-batch PIN, in the room, with a
    liveness check and a correctable outcome. Here it would have been a
    credential, and an account takeover is not correctable.
    """
    try:
        student_id = (login_data.username or "").strip()
        password = login_data.password or ""

        if not student_id or not password:
            return {"success": False, "message": "Roll number and password are required"}

        blocked, wait = login_blocked(student_id)
        if blocked:
            return {"success": False,
                    "message": f"Too many failed attempts. Try again in {max(1, wait // 60)} minute(s)."}

        row = attendance_system.conn.execute(
            "SELECT id, student_id, name, password_hash, status, course_id, "
            "must_change_password, face_encoding IS NOT NULL AS has_face "
            "FROM students WHERE student_id = ?",
            (student_id,),
        ).fetchone()

        if not row or not row[3] or not verify_password(password, row[3]):
            record_login_failure(student_id)
            print(f"[ERROR] Failed student login attempt: {student_id}")
            return {"success": False, "message": "Invalid roll number or password"}
        clear_login_failures(student_id)

        if row[4] not in ("active", "pending_registration"):
            return {"success": False, "message": "Account is inactive. Contact admin."}

        user_info = {
            "id": row[0],
            "student_id": row[1],
            "name": row[2],
            "role": "student",
            "course_id": row[5],
            "must_change_password": bool(row[6]),
            "has_face": bool(row[7]),
            # A student's institute follows their batch.
            "institute_id": tenancy.institute_of_course(attendance_system.conn, row[5]),
        }
        if institute_suspended(user_info["institute_id"]):
            return {"success": False, "message": "Account is inactive. Contact admin."}
        session_token = SessionManager.create_session("student", user_info)
        _set_session_cookie(response, session_token)

        redirect = "/change-password" if user_info["must_change_password"] else "/student"
        print(f"[AUTH] Student session created for: {student_id}")

        return {
            "success": True,
            "message": "Student login successful",
            "user_type": "student",
            "username": student_id,
            "must_change_password": user_info["must_change_password"],
            "redirect_url": redirect,
        }
    except Exception as e:
        print(f"[ERROR] Student login error: {str(e)}")
        print(f"[ERROR] login: {e}")
        return {"success": False, "message": "Login failed. Please try again."}

# ==================================================================
# Attendance Terminal (kiosk) — per-batch PIN (Phase 8)
# ==================================================================

class TerminalBatchPin(BaseModel):
    course_id: int
    pin: str


class TerminalLogin(BaseModel):
    """Either a single batch (course_id + pin) or a combined terminal.

    A combined terminal covers several batches at once - one camera in a shared
    lab or lobby. It requires the PIN of *every* batch it covers, so holding one
    batch's PIN never grants visibility into another's students.
    """
    course_id: Optional[int] = None
    pin: Optional[str] = None
    batches: Optional[List[TerminalBatchPin]] = None


@app.get("/api/terminal/batches")
async def terminal_batches(institute: Optional[str] = None):
    """Public: active batches with a terminal PIN set, for the login picker.

    THE CROSS-TENANT HAZARD THIS FIXES: this is unauthenticated by design — the
    kiosk has to show the picker before anyone signs in — and it used to return
    every active batch on the deployment. With several institutes that hands
    anyone who opens the login page a list of every customer's batch names.

    So: one institute, behave as before. Several, and the caller must name one
    (`?institute=<slug>`); without it the batch list comes back empty and the
    institute list is returned instead, for the picker to choose from. Institute
    names are already public at the login screen; which batches a customer runs
    is not.
    """
    try:
        conn = attendance_system.conn
        sql = ("SELECT id, name FROM courses "
               "WHERE is_active = 1 AND terminal_pin_hash IS NOT NULL")
        params = []

        if not tenancy.is_single_tenant(conn):
            institute_id = tenancy.institute_by_slug(conn, institute)
            if institute_id is None:
                return {
                    "success": True,
                    "batches": [],
                    "institute_required": True,
                    "institutes": [
                        {"slug": i["slug"], "name": i["name"]}
                        for i in tenancy.list_institutes(conn)
                    ],
                }
            sql += " AND institute_id = ?"
            params.append(institute_id)

        rows = conn.execute(sql + " ORDER BY name", params).fetchall()
        return {"success": True, "batches": [{"id": r[0], "name": r[1]} for r in rows]}
    except Exception as e:
        return {"success": False, "message": str(e), "batches": []}


@app.post("/api/terminal-login")
async def terminal_login(data: TerminalLogin, response: Response):
    """Open the attendance terminal for one batch, or several combined.

    Every batch in the request must be unlocked with its own PIN. That is what
    keeps a combined terminal safe: it is not a privilege escalation, it is the
    operator proving they hold each batch's PIN.
    """
    try:
        # Normalise both request shapes into one list of (course_id, pin).
        if data.batches:
            wanted = [(b.course_id, b.pin) for b in data.batches]
        elif data.course_id is not None:
            wanted = [(data.course_id, data.pin)]
        else:
            return {"success": False, "message": "Select a batch"}

        # De-duplicate while keeping the operator's order.
        seen, pairs = set(), []
        for cid, pin in wanted:
            if cid is None or cid in seen:
                continue
            seen.add(cid)
            pairs.append((int(cid), pin))
        if not pairs:
            return {"success": False, "message": "Select a batch"}

        # A 4-6 digit PIN is brute-forceable in seconds without a throttle.
        # Keyed per batch so one kiosk being attacked cannot lock out another.
        for cid, _ in pairs:
            blocked, wait = login_blocked(login_throttle.terminal_key(cid))
            if blocked:
                return {"success": False,
                        "message": f"Too many incorrect PINs. Try again in {wait} seconds."}

        course_ids, batch_names = [], []
        for cid, pin in pairs:
            throttle_key = login_throttle.terminal_key(cid)
            row = attendance_system.conn.execute(
                "SELECT name, terminal_pin_hash FROM courses WHERE id = ? AND is_active = 1",
                (cid,),
            ).fetchone()
            if not row or not row[1]:
                return {"success": False, "message": "No terminal is set up for that batch"}
            if not verify_password((pin or "").strip(), row[1]):
                record_login_failure(throttle_key)
                # Name the batch: with several PINs on screen the operator
                # otherwise cannot tell which one they mistyped.
                label = f" for {row[0]}" if len(pairs) > 1 else ""
                return {"success": False, "message": f"Incorrect PIN{label}"}
            clear_login_failures(throttle_key)
            course_ids.append(cid)
            batch_names.append(row[0])

        # A combined terminal must not straddle two institutes. Holding both
        # PINs is not the point: one kiosk showing two customers' students a
        # shared "just marked" list is a data leak whoever typed the PINs.
        institutes = {tenancy.institute_of_course(attendance_system.conn, cid)
                      for cid in course_ids}
        if len(institutes) > 1:
            return {"success": False,
                    "message": "Those batches belong to different institutes and "
                               "cannot share one terminal."}

        if len(course_ids) == 1:
            display = f"Terminal · {batch_names[0]}"
        else:
            display = f"Combined Terminal · {len(course_ids)} batches"

        user_info = {
            "role": "terminal",
            # course_id stays the first batch so anything still reading the
            # single-batch field keeps working.
            "course_id": course_ids[0],
            "course_ids": course_ids,
            "name": display,
            "batch_name": " + ".join(batch_names),
            "batch_names": batch_names,
            # Every batch on a combined terminal is already verified to belong
            # to the same institute above, so the first one names it.
            "institute_id": tenancy.institute_of_course(
                attendance_system.conn, course_ids[0]),
        }
        token = SessionManager.create_session("terminal", user_info)
        _set_session_cookie(response, token)
        return {"success": True, "message": "Terminal ready", "redirect_url": "/attendance"}
    except Exception as e:
        return {"success": False, "message": str(e)}


# Note: the batch terminal reuses the existing Live Attendance page (/attendance),
# scoped to the terminal session's batch — there is no separate terminal page.




# Dashboard routes
@app.get("/dashboard", response_class=HTMLResponse)
async def admin_dashboard(request: Request, session: Dict[str, Any] = Depends(require_admin_access)):
    """Full admin dashboard - your existing dashboard"""
    # Redirect to login if no session
    if not session:
        return RedirectResponse(url="/login")
    
    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "face_recognition_available": FACE_RECOGNITION_AVAILABLE,
        "opencv_available": OPENCV_AVAILABLE
    })


# Add these routes to your Flask app file

# Add these routes to your FastAPI app (replace the incomplete Flask ones)

def _sw_asset_version() -> str:
    """Short digest of the assets the service worker precaches.

    Changes whenever any of them changes, so the worker installs a fresh cache
    and drops the old one (its activate handler deletes non-matching caches).
    """
    h = hashlib.sha256()
    for rel in ("static/css/app.css", "static/js/theme.js",
                "static/js/pwa.js", "static/js/sw.js"):
        try:
            with open(rel, "rb") as fh:
                h.update(fh.read())
        except OSError:
            h.update(rel.encode())          # missing file still affects the hash
    return "v" + h.hexdigest()[:12]


@app.get("/sw.js")
async def service_worker():
    """Serve the service worker from the root.

    A worker's scope cannot be broader than the path it is served from, so
    /static/js/sw.js would only control /static/js/ — useless. Public by
    necessity: the browser fetches it outside any page session.
    """
    path = os.path.join("static", "js", "sw.js")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Not found")
    with open(path, "r", encoding="utf-8") as f:
        body = f.read()

    # Stamp the cache version from the actual asset contents. The file ships a
    # hand-written `const VERSION = 'v2'`, which only changes if someone
    # remembers to bump it — so after a deploy that touched app.css or
    # theme.js, browsers kept serving the previously cached copies and users
    # saw a stale UI. Deriving it from the files means every real change
    # invalidates the cache on its own.
    body = re.sub(r"const VERSION = '[^']*';",
                  f"const VERSION = '{_sw_asset_version()}';", body, count=1)
    return Response(
        content=body,
        media_type="application/javascript",
        # Never let a stale worker pin itself: browsers honour this for sw.js.
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@app.get("/manifest.webmanifest")
async def web_manifest():
    """PWA manifest, served from the root so its scope covers the whole app."""
    path = os.path.join("static", "manifest.webmanifest")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Not found")
    with open(path, "r", encoding="utf-8") as f:
        body = f.read()
    return Response(content=body, media_type="application/manifest+json",
                    headers={"Cache-Control": "public, max-age=3600"})


@app.get("/about", response_class=HTMLResponse)
async def about_page(request: Request, institute: Optional[str] = None,
                     session: Optional[Dict[str, Any]] = Depends(get_current_session)):
    """Who this deployment belongs to, from the institute's own record.

    This page and /contact used to be hardcoded marketing for one institute —
    its campus, its programmes, its achievements, and on the contact page a
    named individual with direct phone numbers. They were also read straight
    off disk rather than rendered, so they COULD not show anything else. Every
    institute onboarded would have seen them.

    Which institute: the signed-in one, else ?institute=<slug>, else the only
    one. With several and no way to tell, it names them rather than guessing —
    institute names are already public at the login screen.
    """
    conn = attendance_system.conn
    iid = tenancy.institute_for_session(session)
    if iid is None and institute:
        iid = tenancy.institute_by_slug(conn, institute)
    if iid is None and tenancy.is_single_tenant(conn):
        iid = tenancy.default_institute_id(conn)

    record, others = None, []
    if iid:
        try:
            r = conn.execute(
                "SELECT name, slug, tagline, about, address, phone, website, "
                "contact_email FROM institutes WHERE id = ? AND is_active = 1",
                (iid,)).fetchone()
            if r:
                record = {"name": r[0], "slug": r[1], "tagline": r[2], "about": r[3],
                          "address": r[4], "phone": r[5], "website": r[6],
                          "contact_email": r[7]}
        except Exception:
            record = None
    if record is None:
        others = tenancy.list_institutes(conn)

    return templates.TemplateResponse("about.html", {
        "request": request, "institute": record, "others": others,
    })


@app.get("/contact", response_class=HTMLResponse)
async def contact_page():
    """Merged into /about, which now carries the contact details too.

    It was linked from nowhere in the entire app, and held a personal profile
    with direct phone numbers that would have shipped to every customer.
    """
    return RedirectResponse(url="/about", status_code=307)



@app.get("/register", response_class=HTMLResponse)
async def registration_page(request: Request, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Student registration page"""
    return templates.TemplateResponse("register.html", {
        "request": request,
        "face_recognition_available": FACE_RECOGNITION_AVAILABLE
    })

@app.get("/attendance", response_class=HTMLResponse)
async def attendance_page(request: Request, session: Optional[Dict[str, Any]] = Depends(get_current_session)):
    """Live attendance page, for batch terminals and operators.

    Admins and teachers mark from the kiosk or their own pages, so they are
    sent home rather than shown a camera page they should not be running.
    """
    if not session:
        return RedirectResponse(url="/login")
    home = {"admin": "/dashboard", "teacher": "/teacher"}.get(session.get("user_type"))
    if home:
        return RedirectResponse(url=home)
    if session.get("user_type") not in ("admin", "user", "teacher", "terminal"):
        raise HTTPException(status_code=403, detail="Access denied")
    info = session.get("user_info", {})
    return templates.TemplateResponse("attendance.html", {
        "request": request,
        "is_terminal": session.get("user_type") == "terminal",
        "terminal_batch": info.get("batch_name", ""),
        "terminal_batch_count": len(info.get("course_ids") or ([info["course_id"]] if info.get("course_id") else [])),
    })

@app.get("/students", response_class=HTMLResponse)
async def students_page(request: Request, session: Dict[str, Any] = Depends(require_admin_access)):
    """Kept as a permanent redirect target: /people replaced it.

    Students were listed on four surfaces and none was complete. Rather than
    leave a stale one reachable from bookmarks and old links, this now serves
    the merged page.
    """
    return RedirectResponse(url="/people", status_code=307)


@app.get("/people", response_class=HTMLResponse)
async def people_page(request: Request,
                      session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Students, teachers and the not-yet-enrolled, in one place.

    Also the first place in the app where you can look up ONE student: their
    data previously lived in a sparkline modal, a slots endpoint and the
    subject breakdown, with no page that joined them.
    """
    return templates.TemplateResponse("people.html", {
        "request": request,
        "face_recognition_available": FACE_RECOGNITION_AVAILABLE,
        "is_admin": session.get("user_type") == "admin",
    })

@app.get("/teacher", response_class=HTMLResponse)
async def teacher_page(request: Request, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Teacher portal (full build in Phase 5)."""
    return templates.TemplateResponse("teacher.html", {
        "request": request,
        "user_name": session.get("user_info", {}).get("name", "Teacher"),
    })

@app.get("/student", response_class=HTMLResponse)
async def student_page(request: Request, session: Dict[str, Any] = Depends(require_student)):
    """Student portal (full build in Phase 4)."""
    return templates.TemplateResponse("student.html", {
        "request": request,
        "user_name": session.get("user_info", {}).get("name", "Student"),
    })

@app.get("/change-password", response_class=HTMLResponse)
async def change_password_page(request: Request, session: Optional[Dict[str, Any]] = Depends(get_current_session)):
    if not session:
        return RedirectResponse(url="/login")
    return templates.TemplateResponse("change_password.html", {
        "request": request,
        "user_name": session.get("user_info", {}).get("name", ""),
    })

@app.post("/api/change-password")
async def change_password_api(
    data: dict = Body(...),
    session: Optional[Dict[str, Any]] = Depends(get_current_session),
    session_token: Optional[str] = Cookie(None, alias="session_token"),
):
    """Change the current principal's password (student or staff)."""
    if not session:
        raise HTTPException(status_code=401, detail="Authentication required")

    current = (data.get("current_password") or "").strip()
    new = (data.get("new_password") or "").strip()
    if len(new) < 6:
        return {"success": False, "message": "New password must be at least 6 characters"}

    user_type = session.get("user_type")
    info = session.get("user_info", {})
    cur = attendance_system.conn.cursor()

    if user_type == "student":
        row = cur.execute("SELECT password_hash FROM students WHERE id = ?", (info.get("id"),)).fetchone()
        if not row or not verify_password(current, row[0]):
            return {"success": False, "message": "Current password is incorrect"}
        cur.execute(
            "UPDATE students SET password_hash = ?, must_change_password = 0 WHERE id = ?",
            (hash_password(new), info.get("id")),
        )
    elif user_type in ("admin", "teacher", "superadmin"):
        row = cur.execute("SELECT password_hash FROM users WHERE id = ?", (info.get("id"),)).fetchone()
        if not row or not verify_password(current, row[0]):
            return {"success": False, "message": "Current password is incorrect"}
        cur.execute(
            "UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ?",
            (hash_password(new), info.get("id")),
        )
    else:
        return {"success": False, "message": "Password change not supported for this account"}

    attendance_system.conn.commit()

    # Sign out every other device, and let this one past the forced-change gate.
    if user_type == "student":
        SessionManager.revoke(student_id=info.get("id"), keep_token=session_token)
    else:
        SessionManager.revoke(user_id=info.get("id"), keep_token=session_token)
    SessionManager.update_user_info(session_token, must_change_password=False)

    redirect = {"admin": "/dashboard", "teacher": "/teacher", "student": "/student",
                "superadmin": "/superadmin"}.get(user_type, "/")
    return {"success": True, "message": "Password updated", "redirect_url": redirect}


# ==================================================================
# Forgot password — emailed one-time code (OTP)
# ==================================================================

OTP_TTL_MINUTES = 15
OTP_MAX_ATTEMPTS = 5
# Deliberately identical for found/not-found so the endpoint can't be used to
# discover which roll numbers or usernames exist.
_OTP_GENERIC = ("If that account exists and has an email address on file, "
                "a reset code has been sent to it.")


def _find_principal(identifier: str):
    """Look up a student (by roll no or email) or staff (by username or email).

    Returns (kind, id, name, email) or None.
    """
    ident = (identifier or "").strip()
    if not ident:
        return None
    cur = attendance_system.conn.cursor()

    row = cur.execute(
        "SELECT id, name, email FROM students WHERE student_id = ? OR LOWER(email) = LOWER(?)",
        (ident, ident),
    ).fetchone()
    if row:
        return ("student", row[0], row[1], row[2])

    row = cur.execute(
        "SELECT id, name, COALESCE(NULLIF(email,''), username) FROM users "
        "WHERE (username = ? OR LOWER(email) = LOWER(?)) AND is_active = 1",
        (ident, ident),
    ).fetchone()
    if row:
        return ("staff", row[0], row[1], row[2])
    return None


@app.post("/api/forgot-password")
async def forgot_password(background_tasks: BackgroundTasks, data: dict = Body(...)):
    """Email a one-time reset code. Always returns the same generic message."""
    try:
        identifier = (data.get("identifier") or "").strip()
        # Each request issues a fresh code with a fresh attempt budget, so
        # unthrottled requests made the 5-guess limit meaningless (and flood
        # the inbox). Same generic answer when blocked: no account oracle.
        throttle_key = f"forgot:{identifier.lower()}"
        if login_blocked(throttle_key)[0]:
            return {"success": True, "message": _OTP_GENERIC}
        record_login_failure(throttle_key)
        found = _find_principal(identifier)

        if found:
            kind, pid, name, email = found
            if email and "@" in str(email):
                otp = f"{secrets.randbelow(1000000):06d}"
                expires = datetime.now() + timedelta(minutes=OTP_TTL_MINUTES)
                cur = attendance_system.conn.cursor()
                # Invalidate any earlier unused codes for this principal
                cur.execute(
                    "UPDATE password_resets SET used = 1 WHERE principal_type = ? "
                    "AND principal_id = ? AND used = 0",
                    (kind, pid),
                )
                cur.execute(
                    "INSERT INTO password_resets (principal_type, principal_id, otp_hash, expires_at) "
                    "VALUES (?, ?, ?, ?)",
                    (kind, pid, hash_password(otp), expires.isoformat()),
                )
                attendance_system.conn.commit()

                def _send(to_email=email, who=name, code=otp):
                    try:
                        import mailer as _m, reports as _r
                        ok, msg = _m.send_email(to_email, "Your password reset code",
                                                _r.otp_email(who, code, OTP_TTL_MINUTES), kind="otp")
                        if not ok:
                            print(f"[MAIL] OTP -> {to_email} failed: {msg}")
                    except Exception as e:
                        print(f"[MAIL] OTP task error: {e}")

                background_tasks.add_task(_send)

        return {"success": True, "message": _OTP_GENERIC}
    except Exception as e:
        print(f"[ERROR] forgot-password: {e}")
        return {"success": True, "message": _OTP_GENERIC}


@app.post("/api/reset-password-otp")
async def reset_password_with_otp(data: dict = Body(...)):
    """Verify the emailed code and set a new password."""
    try:
        identifier = (data.get("identifier") or "").strip()
        otp = (data.get("otp") or "").strip()
        new_password = (data.get("new_password") or "").strip()

        if not identifier or not otp or not new_password:
            return {"success": False, "message": "Account, code and new password are required"}
        if len(new_password) < 6:
            return {"success": False, "message": "New password must be at least 6 characters"}

        found = _find_principal(identifier)
        if not found:
            return {"success": False, "message": "Invalid or expired code"}
        kind, pid, _name, _email = found

        # Wrong guesses count across codes, not per code: requesting a new
        # code no longer resets the budget.
        guess_key = f"otp:{kind}:{pid}"
        if login_blocked(guess_key)[0]:
            return {"success": False, "message": "Invalid or expired code"}

        cur = attendance_system.conn.cursor()
        row = cur.execute(
            "SELECT id, otp_hash, expires_at, attempts FROM password_resets "
            "WHERE principal_type = ? AND principal_id = ? AND used = 0 "
            "ORDER BY id DESC LIMIT 1",
            (kind, pid),
        ).fetchone()
        if not row:
            return {"success": False, "message": "Invalid or expired code"}

        reset_id, otp_hash, expires_at, attempts = row[0], row[1], row[2], row[3] or 0

        if attempts >= OTP_MAX_ATTEMPTS:
            cur.execute("UPDATE password_resets SET used = 1 WHERE id = ?", (reset_id,))
            attendance_system.conn.commit()
            return {"success": False, "message": "Invalid or expired code"}

        try:
            expired = datetime.now() > datetime.fromisoformat(str(expires_at))
        except (ValueError, TypeError):
            expired = True
        if expired:
            cur.execute("UPDATE password_resets SET used = 1 WHERE id = ?", (reset_id,))
            attendance_system.conn.commit()
            return {"success": False, "message": "Invalid or expired code"}

        if not verify_password(otp, otp_hash):
            cur.execute("UPDATE password_resets SET attempts = attempts + 1 WHERE id = ?", (reset_id,))
            attendance_system.conn.commit()
            record_login_failure(guess_key)
            return {"success": False, "message": "Invalid or expired code"}
        clear_login_failures(guess_key)

        # Code is good — set the new password and burn the code
        if kind == "student":
            cur.execute(
                "UPDATE students SET password_hash = ?, must_change_password = 0 WHERE id = ?",
                (hash_password(new_password), pid),
            )
        else:
            cur.execute(
                "UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ?",
                (hash_password(new_password), pid),
            )
        cur.execute("UPDATE password_resets SET used = 1 WHERE id = ?", (reset_id,))
        attendance_system.conn.commit()
        if kind == "student":
            SessionManager.revoke(student_id=pid)
        else:
            SessionManager.revoke(user_id=pid)
        return {"success": True, "message": "Password updated. You can now log in.",
                "redirect_url": "/login"}
    except Exception as e:
        print(f"[ERROR] reset-password-otp: {e}")
        return {"success": False, "message": "Could not reset the password. Try again."}


@app.get("/forgot-password", response_class=HTMLResponse)
async def forgot_password_page(request: Request):
    return templates.TemplateResponse("forgot_password.html", {"request": request})


# ==================================================================
# Email status / test (admin)
# ==================================================================

@app.get("/api/admin/email-status")
async def email_status(session: Dict[str, Any] = Depends(require_admin_access)):
    """Whether SMTP is configured, plus the most recent send attempts."""
    try:
        import mailer as _m
        recent = []
        try:
            rows = attendance_system.conn.execute(
                "SELECT to_email, subject, kind, status, error, sent_at "
                "FROM email_log ORDER BY id DESC LIMIT 20"
            ).fetchall()
            recent = [{"to": r[0], "subject": r[1], "kind": r[2], "status": r[3],
                       "error": r[4], "sent_at": str(r[5])[:19]} for r in rows]
        except Exception:
            pass  # table may not exist until migrate_phase3 runs

        counts = {"sent": 0, "failed": 0, "skipped": 0}
        for r in recent:
            if r["status"] in counts:
                counts[r["status"]] += 1

        # The log is platform-wide (no institute column). With several
        # institutes only the platform owner may read other tenants' addresses.
        platform_view = teacher_allowed_course_ids(session) is None
        if not platform_view:
            recent = []
        return {
            "success": True,
            "configured": _m.is_configured(),
            "from_name": os.getenv("SMTP_FROM_NAME", "CDAC Attendance"),
            "smtp_user": os.getenv("SMTP_USER", "") if platform_view else "",
            "base_url": _m.base_url(),
            "recent": recent,
            "recent_counts": counts,
        }
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/admin/overview")
async def admin_overview(session: Dict[str, Any] = Depends(require_admin_access)):
    """Everything the dashboard needs to answer three questions at a glance:
    is anything broken, what is waiting on me, and what is happening today.

    Assembled server-side on purpose. The old dashboard made the browser call
    five endpoints and still showed none of this; doing it here keeps the page
    to one request for the parts that must agree with each other.

    Scoped to the caller's institute. On a single-institute deployment
    tenancy.visible_course_ids() returns None and every query stays unscoped,
    exactly as before.
    """
    conn = attendance_system.conn
    allowed = tenancy.visible_course_ids(conn, session)

    def scope(column="course_id"):
        """(sql_fragment, params) limiting a query to the visible batches."""
        if allowed is None:
            return "", []
        if not allowed:
            return f" AND {column} IN (SELECT NULL)", []   # matches nothing
        marks = ",".join("?" for _ in allowed)
        return f" AND {column} IN ({marks})", list(allowed)

    def count(sql, params=()):
        try:
            row = conn.execute(sql, tuple(params)).fetchone()
            return int(row[0]) if row else 0
        except Exception:
            return 0

    today = datetime.now(pytz.timezone("Asia/Kolkata")).date().strftime("%Y-%m-%d")

    # ---- health -----------------------------------------------------------
    liveness_active = bool(getattr(anti_spoof_checker, "ready", False)
                           and not getattr(anti_spoof_checker, "disabled", False))
    db_ok, db_bytes = True, None
    try:
        conn.execute("SELECT 1 FROM students LIMIT 1").fetchone()
        if not is_postgres() and os.path.exists("attendance.db"):
            db_bytes = os.path.getsize("attendance.db")
    # A bare `except Exception` swallows HTTPException too, turning a
    # 403 or 404 into a 200 with success:false. The caller cannot tell
    # 'forbidden' from 'something broke'.
    except HTTPException:
        raise
    except Exception:
        db_ok = False

    last_backup = None
    try:
        entries = [os.path.join("backups", f) for f in os.listdir("backups")]
        stamps = [os.path.getmtime(p) for p in entries if os.path.isfile(p)]
        if stamps:
            last_backup = datetime.fromtimestamp(max(stamps)).isoformat(timespec="seconds")
    except Exception:
        last_backup = None

    import mailer as _mailer
    email_sent = count("SELECT COUNT(*) FROM email_log WHERE status = 'sent'")
    email_failed = count("SELECT COUNT(*) FROM email_log WHERE status = 'failed'")
    # 'skipped' means SMTP is not configured, so the send was never attempted.
    # Without this the card shows 0 sent / 0 failed and reads like a fault
    # rather than a setting nobody has filled in.
    email_skipped = count("SELECT COUNT(*) FROM email_log WHERE status = 'skipped'")

    health = {
        "service": {"ok": True,
                    "uptime_seconds": int((datetime.now() - APP_STARTED_AT).total_seconds())},
        "database": {"ok": db_ok, "bytes": db_bytes,
                     "backend": "postgresql" if is_postgres() else "sqlite"},
        "face_model": {"ok": FACE_RECOGNITION_AVAILABLE,
                       "faces_loaded": len(attendance_system.known_face_encodings)},
        "liveness": {"ok": liveness_active,
                     "threshold": getattr(anti_spoof_checker, "threshold", None)
                     if liveness_active else None,
                     "warning": None if liveness_active else
                     "Anti-spoofing is not enforcing — a printed photo or a phone "
                     "screen can mark attendance."},
        "email": {"ok": _mailer.is_configured() and email_failed == 0,
                  "configured": _mailer.is_configured(),
                  "sent": email_sent, "failed": email_failed,
                  "skipped": email_skipped},
        "backup": {"ok": last_backup is not None, "last": last_backup},
    }
    health["attention"] = [k for k, v in health.items()
                           if isinstance(v, dict) and v.get("ok") is False]

    # ---- waiting on you ---------------------------------------------------
    cs, cp = scope()
    queues = {
        "leave": count("SELECT COUNT(*) FROM leave_requests WHERE status = 'pending'" + cs, cp),
        "grievances": count("SELECT COUNT(*) FROM grievances WHERE status = 'pending'" + cs, cp),
        "corrections": count(
            "SELECT COUNT(*) FROM correction_requests WHERE status = 'pending'" + cs, cp),
        "face_requests": count(
            "SELECT COUNT(*) FROM face_registration_requests WHERE status = 'pending'" + cs, cp),
        "profile_requests": count(
            "SELECT COUNT(*) FROM profile_change_requests WHERE status = 'pending'" + cs, cp),
        # Not a request queue, but the same kind of blockage: a student with no
        # face enrolled cannot be marked by the camera at all, and nothing else
        # in the app says so.
        "no_face": count(
            "SELECT COUNT(*) FROM students WHERE face_encoding IS NULL "
            "AND status IN ('active','pending_registration')" + cs, cp),
    }
    # Decisions only: a student without a face is a to-do, not something to approve.
    queues["total"] = sum(v for k, v in queues.items() if k != "no_face")

    # Leave that starts within two days is the part that cannot wait.
    soon = (date.today() + timedelta(days=2)).strftime("%Y-%m-%d")
    queues["leave_starting_soon"] = count(
        "SELECT COUNT(*) FROM leave_requests WHERE status = 'pending' "
        "AND start_date <= ?" + cs, [soon] + cp)

    # ---- today, per batch -------------------------------------------------
    batch_sql = "SELECT id, name, terminal_pin_hash IS NOT NULL FROM courses WHERE is_active = 1"
    bs, bp = scope("id")
    try:
        batch_rows = conn.execute(batch_sql + bs + " ORDER BY name", tuple(bp)).fetchall()
    except Exception:
        batch_rows = []

    today_rows = []
    for cid, cname, has_pin in batch_rows:
        total = count("SELECT COUNT(*) FROM students WHERE course_id = ? "
                      "AND status IN ('active','pending_registration')", (cid,))
        present = count("SELECT COUNT(DISTINCT student_id) FROM attendance "
                        "WHERE date = ? AND course_id = ?", (today, cid))
        slot = None
        try:
            cur_slot = attendance_manager.get_current_slot(course_id=cid) if attendance_manager else None
            if cur_slot:
                info = cur_slot.get("slot_info", {})
                slot = {"name": info.get("name"),
                        "ends": info.get("end_time").strftime("%H:%M")
                        if info.get("end_time") else None,
                        "minutes_left": cur_slot.get("time_remaining")}
        except Exception:
            slot = None
        today_rows.append({
            "course_id": cid, "batch": cname,
            "total": total, "present": present,
            "pct": round(present / total * 100) if total else 0,
            "has_terminal": bool(has_pin), "slot": slot,
        })

    ok_day, why_not = working_days.check(conn, None, date.today())

    # ---- consent ----------------------------------------------------------
    consent = {"total": 0, "consented": 0}
    try:
        consent["total"] = count(
            "SELECT COUNT(*) FROM students WHERE status IN "
            "('active','pending_registration')" + cs, cp)
        consent["consented"] = count(
            "SELECT COUNT(DISTINCT s.id) FROM students s "
            "JOIN consent_records r ON r.student_id = s.id "
            "WHERE r.granted = 1 AND r.policy_version = ? "
            "AND s.status IN ('active','pending_registration')"
            + cs.replace("course_id", "s.course_id"),
            [CONSENT_POLICY_VERSION] + cp)
    except Exception:
        pass
    consent["pending"] = max(0, consent["total"] - consent["consented"])
    # The card prints "policy v<x>" and was falling back to a hardcoded
    # "1.0" because this was never sent, so bumping CONSENT_POLICY_VERSION
    # (which re-asks every student for consent) left the dashboard still
    # claiming the old one.
    consent["policy_version"] = CONSENT_POLICY_VERSION
    consent["policy_version"] = CONSENT_POLICY_VERSION

    institute = None
    try:
        iid = tenancy.institute_for_session(session) or tenancy.default_institute_id(conn)
        if iid:
            row = conn.execute("SELECT id, name FROM institutes WHERE id = ?", (iid,)).fetchone()
            if row:
                institute = {"id": row[0], "name": row[1]}
    except Exception:
        institute = None

    return {
        "success": True,
        "institute": institute,
        "today": {"date": today, "is_working_day": ok_day, "reason": why_not,
                  "batches": today_rows},
        "health": health,
        "queues": queues,
        "consent": consent,
    }


def require_superadmin(session: Optional[Dict[str, Any]] = Depends(get_current_session)):
    """Platform level: sees across institutes, belongs to none.

    Deliberately not folded into require_admin_access. An institute admin
    having platform powers is the whole thing tenancy exists to prevent.
    """
    if not session:
        raise HTTPException(status_code=401, detail="Authentication required")
    if (session.get("user_info") or {}).get("role") != "superadmin":
        raise HTTPException(status_code=403, detail="Platform owner access required")
    _refuse_until_password_changed(session)
    return session


@app.get("/api/platform/institutes")
async def platform_institutes(session: Dict[str, Any] = Depends(require_superadmin)):
    """Every institute, with the numbers that say whether it is healthy."""
    conn = attendance_system.conn
    out = []
    try:
        rows = conn.execute(
            "SELECT id, name, slug, contact_email, is_active, created_at "
            "FROM institutes ORDER BY name").fetchall()
    except Exception as e:
        return {"success": False, "message": str(e), "institutes": []}

    today = datetime.now(pytz.timezone("Asia/Kolkata")).date().strftime("%Y-%m-%d")

    def one(sql, params=()):
        try:
            r = conn.execute(sql, tuple(params)).fetchone()
            return int(r[0]) if r and r[0] is not None else 0
        except Exception:
            return 0

    for r in rows:
        iid = r[0]
        batches = one("SELECT COUNT(*) FROM courses WHERE institute_id = ? "
                      "AND is_active = 1", (iid,))
        students = one(
            "SELECT COUNT(*) FROM students s JOIN courses c ON c.id = s.course_id "
            "WHERE c.institute_id = ? AND s.status IN ('active','pending_registration')",
            (iid,))
        enrolled = one(
            "SELECT COUNT(*) FROM students s JOIN courses c ON c.id = s.course_id "
            "WHERE c.institute_id = ? AND s.face_encoding IS NOT NULL", (iid,))
        marks_today = one(
            "SELECT COUNT(DISTINCT a.student_id) FROM attendance a "
            "JOIN courses c ON c.id = a.course_id "
            "WHERE c.institute_id = ? AND a.date = ?", (iid, today))
        terminals = one("SELECT COUNT(*) FROM courses WHERE institute_id = ? "
                        "AND is_active = 1 AND terminal_pin_hash IS NOT NULL", (iid,))
        staff = one("SELECT COUNT(*) FROM users WHERE institute_id = ? AND is_active = 1",
                    (iid,))
        admins = one("SELECT COUNT(*) FROM users WHERE institute_id = ? "
                     "AND role = 'admin' AND is_active = 1", (iid,))
        pending = sum(one(
            f"SELECT COUNT(*) FROM {t} q JOIN courses c ON c.id = q.course_id "
            f"WHERE c.institute_id = ? AND q.status = 'pending'", (iid,))
            for t in ("leave_requests", "grievances",
                      "face_registration_requests", "profile_change_requests"))

        # What a platform owner needs to spot without opening the tenant.
        warnings = []
        # First, because it is the one that makes the institute unusable:
        # provisioning creates the tenant, not its way in.
        if not admins:
            warnings.append("no administrator — nobody can run this institute")
        if batches and not terminals:
            warnings.append("no terminal PIN on any batch")
        if students and not enrolled:
            warnings.append("nobody has enrolled a face")
        if not staff:
            warnings.append("no active staff account")

        out.append({
            "id": iid, "name": r[1], "slug": r[2], "contact_email": r[3],
            "is_active": bool(r[4]), "created_at": str(r[5])[:19] if r[5] else None,
            "batches": batches, "students": students, "face_enrolled": enrolled,
            "marks_today": marks_today, "terminals": terminals, "staff": staff,
            "admins": admins, "pending_approvals": pending, "warnings": warnings,
        })

    return {
        "success": True,
        "institutes": out,
        "totals": {
            "institutes": len(out),
            "active": sum(1 for i in out if i["is_active"]),
            "students": sum(i["students"] for i in out),
            "marks_today": sum(i["marks_today"] for i in out),
            "needs_attention": sum(1 for i in out if i["warnings"]),
        },
    }


class InstituteCreate(BaseModel):
    name: str
    contact_email: Optional[str] = None


@app.post("/api/platform/institutes")
async def platform_create_institute(data: InstituteCreate,
                                    session: Dict[str, Any] = Depends(require_superadmin)):
    """Provision a new institute. Does NOT create its admin account.

    Creating a login is a separate, deliberate act — a provisioned institute
    with no way in is recoverable; one with a password someone has to guess
    the origin of is not.
    """
    conn = attendance_system.conn
    name = (data.name or "").strip()
    if not name:
        return {"success": False, "message": "Name is required"}

    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "institute"
    try:
        if conn.execute("SELECT 1 FROM institutes WHERE slug = ?", (slug,)).fetchone():
            return {"success": False,
                    "message": f"An institute with the identifier '{slug}' already exists"}
        # Names are not unique in the schema, only slugs — but two rows reading
        # "Northgate Institute" in this console cannot be told apart, and the
        # name is what appears on every page and report inside the tenant.
        if conn.execute("SELECT 1 FROM institutes WHERE LOWER(name) = ?",
                        (name.lower(),)).fetchone():
            return {"success": False,
                    "message": f"An institute named '{name}' already exists"}
        conn.execute(
            "INSERT INTO institutes (name, slug, contact_email, is_active) "
            "VALUES (?, ?, ?, 1)",
            (name, slug, (data.contact_email or "").strip() or None))
        conn.commit()
    except Exception as e:
        return {"success": False, "message": str(e)}

    # Platform level: that a new customer exists is nobody else's business.
    audit(session, "create_institute", target=name, details=f"slug={slug}",
          institute_id=None)
    return {"success": True, "message": f"Created {name}", "slug": slug}


class InstituteAdminCreate(BaseModel):
    username: str
    password: str
    name: Optional[str] = None
    email: Optional[str] = None


@app.get("/api/platform/institutes/{institute_id}/admins")
async def platform_list_admins(institute_id: int,
                               session: Dict[str, Any] = Depends(require_superadmin)):
    """Who can administer this institute."""
    conn = attendance_system.conn
    try:
        rows = conn.execute(
            "SELECT id, username, name, email, is_active, must_change_password "
            "FROM users WHERE role = 'admin' AND institute_id = ? ORDER BY username",
            (institute_id,)).fetchall()
    except Exception as e:
        return {"success": False, "message": str(e), "admins": []}
    return {"success": True, "admins": [
        {"id": r[0], "username": r[1], "name": r[2], "email": r[3],
         "is_active": bool(r[4]), "must_change_password": bool(r[5])} for r in rows]}


@app.post("/api/platform/institutes/{institute_id}/admins")
async def platform_create_admin(institute_id: int, data: InstituteAdminCreate,
                                session: Dict[str, Any] = Depends(require_superadmin)):
    """Give a newly provisioned institute its own administrator.

    Without this a new institute is unusable: provisioning creates the tenant,
    but the only admin account on the deployment belongs to the first
    institute, and tenancy quite correctly confines it there. Every institute
    needs its own.

    The password is supplied by the caller rather than generated, matching how
    teacher accounts are created, and must_change_password is set so the new
    administrator replaces it at first login.
    """
    conn = attendance_system.conn
    username = (data.username or "").strip()
    if not username or not data.password:
        return {"success": False, "message": "Username and password are required"}
    if len(data.password) < 8:
        return {"success": False, "message": "Password must be at least 8 characters"}

    try:
        inst = conn.execute("SELECT name FROM institutes WHERE id = ?",
                            (institute_id,)).fetchone()
        if not inst:
            raise HTTPException(status_code=404, detail="No such institute")

        # Usernames are unique across the deployment, not per institute: the
        # login form has no institute field, so two tenants cannot both own
        # "admin" and still be told apart at sign-in.
        if conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
            return {"success": False,
                    "message": f"Username '{username}' is already taken. Usernames are "
                               f"shared across institutes, so try '{username}.{inst[0].split()[0].lower()}'"}

        conn.execute(
            "INSERT INTO users (username, name, email, password_hash, role, is_active, "
            "must_change_password, institute_id) VALUES (?, ?, ?, ?, 'admin', 1, 1, ?)",
            (username, (data.name or username).strip(),
             (data.email or "").strip() or None,
             hash_password(data.password), institute_id))
        conn.commit()
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        return {"success": False, "message": str(e)}

    # Attributed to the institute, not the platform: that institute's own
    # admins should be able to see how their account came to exist. It reveals
    # nothing about any other customer.
    audit(session, "create_institute_admin", target=username,
          details=f"institute={inst[0]}", institute_id=institute_id)
    return {"success": True,
            "message": f"'{username}' can now administer {inst[0]}. "
                       f"They will be asked to change the password at first login."}


@app.post("/api/platform/institutes/{institute_id}/active")
async def platform_set_active(institute_id: int, data: dict = Body(...),
                              session: Dict[str, Any] = Depends(require_superadmin)):
    """Suspend or restore an institute. Nothing is deleted."""
    conn = attendance_system.conn
    active = 1 if data.get("is_active") else 0
    try:
        row = conn.execute("SELECT name FROM institutes WHERE id = ?",
                           (institute_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="No such institute")
        conn.execute("UPDATE institutes SET is_active = ? WHERE id = ?",
                     (active, institute_id))
        conn.commit()
        if not active:
            SessionManager.revoke(institute_id=institute_id)
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}

    audit(session, "suspend_institute" if not active else "restore_institute",
          target=row[0], institute_id=None)
    return {"success": True,
            "message": f"{row[0]} {'restored' if active else 'suspended'}"}


@app.get("/superadmin", response_class=HTMLResponse)
async def superadmin_page(request: Request,
                          session: Dict[str, Any] = Depends(require_superadmin)):
    """The platform owner's console: every institute at once."""
    return templates.TemplateResponse("superadmin.html", {
        "request": request,
        "user_name": (session.get("user_info") or {}).get("name", ""),
    })


@app.get("/api/admin/institute")
async def get_institute(session: Dict[str, Any] = Depends(require_admin_access)):
    """This institute's own profile, plus the policy values it runs under.

    The policy numbers come from environment variables and are read-only here
    on purpose: changing them needs a restart, and silently editing a field
    that does not take effect is worse than showing it as fixed.
    """
    conn = attendance_system.conn
    iid = tenancy.institute_for_session(session) or tenancy.default_institute_id(conn)
    institute = None
    if iid:
        try:
            r = conn.execute(
                "SELECT id, name, slug, contact_email, is_active, created_at, "
                "tagline, about, address, phone, website, "
                "lock_days, min_attendance_pct "
                "FROM institutes WHERE id = ?", (iid,)).fetchone()
            if r:
                institute = {"id": r[0], "name": r[1], "slug": r[2],
                             "contact_email": r[3], "is_active": bool(r[4]),
                             "created_at": str(r[5])[:19] if r[5] else None,
                             "tagline": r[6], "about": r[7], "address": r[8],
                             "phone": r[9], "website": r[10],
                             "lock_days": r[11], "min_attendance_pct": r[12]}
        except Exception:
            institute = None

    def count(sql):
        try:
            return int(conn.execute(sql).fetchone()[0])
        except Exception:
            return 0

    return {
        "success": True,
        "institute": institute,
        "is_multi_tenant": not tenancy.is_single_tenant(conn),
        "totals": {
            "batches": count("SELECT COUNT(*) FROM courses WHERE is_active = 1"),
            "students": count("SELECT COUNT(*) FROM students "
                              "WHERE status IN ('active','pending_registration')"),
            "staff": count("SELECT COUNT(*) FROM users WHERE is_active = 1"),
        },
        "policy": {
            "late_grace_minutes": LATE_GRACE_MINUTES,
            "leave_max_days": int(os.getenv("LEAVE_MAX_DAYS", "30") or 30),
            "login_max_attempts": login_throttle.MAX_ATTEMPTS,
            "login_lockout_minutes": login_throttle.LOCKOUT_MINUTES,
            "consent_policy_version": CONSENT_POLICY_VERSION,
            # The floor for marking somebody present off a camera.
            # Visible because an operator tuning FACE_MATCH_THRESHOLD
            # otherwise has no way to confirm the value took effect.
            "face_match_threshold": FACE_MATCH_THRESHOLD,
            "biometric_retention_days": int(
                os.getenv("BIOMETRIC_RETENTION_DAYS", "90") or 90),
            "cookie_secure": os.getenv("COOKIE_SECURE", "1") != "0",
            "database": "postgresql" if is_postgres() else "sqlite",
        },
    }


@app.put("/api/admin/institute")
async def update_institute(data: dict = Body(...),
                           session: Dict[str, Any] = Depends(require_admin_access)):
    """Rename this institute, or set its contact address.

    The name is what students and staff see at the top of every page and in
    every report heading, so a deployment sold to another institute is renamed
    here rather than by editing templates.
    """
    conn = attendance_system.conn
    iid = tenancy.institute_for_session(session) or tenancy.default_institute_id(conn)
    if not iid:
        return {"success": False, "message": "No institute exists yet — run migrate_phase10.py"}

    name = (data.get("name") or "").strip()
    if not name:
        return {"success": False, "message": "Name is required"}
    if len(name) > 120:
        return {"success": False, "message": "Name is too long"}

    # Everything except the name is per-field: a key that is absent is left
    # alone, a key that is present and empty is cleared. contact_email used to
    # be written unconditionally alongside the name, so any caller sending
    # {name, tagline} silently wiped the institute's email address.
    # The rest of these render on the public /about page, so an institute
    # controls what its own students and staff see rather than inheriting
    # someone else's.
    sets, values = [], []
    for field, limit in (("contact_email", 160), ("tagline", 160),
                         ("about", 4000), ("address", 400),
                         ("phone", 60), ("website", 200)):
        if field not in data:
            continue
        val = (data.get(field) or "").strip()
        if len(val) > limit:
            return {"success": False,
                    "message": f"{field.replace('_', ' ').capitalize()} "
                               f"is too long (max {limit})"}
        if field == "contact_email" and val and "@" not in val:
            return {"success": False,
                    "message": "That does not look like an email address"}
        sets.append(f"{field} = ?")
        values.append(val or None)

    # Numbers are validated whole before anything is written. bool is an int
    # subclass, so it is refused explicitly.
    for field, lo, hi, whole in (("lock_days", 0, 90, True),
                                 ("min_attendance_pct", 1, 100, False)):
        if field not in data:
            continue
        v = data[field]
        ok = (isinstance(v, int) if whole else isinstance(v, (int, float)))             and not isinstance(v, bool) and lo <= v <= hi
        if not ok:
            raise HTTPException(status_code=400, detail=(
                f"{field} must be {'a whole number' if whole else 'a number'} "
                f"from {lo} to {hi}"))
        sets.append(f"{field} = ?")
        values.append(v)

    try:
        conn.execute(
            "UPDATE institutes SET name = ?"
            + ("".join(", " + s for s in sets)) + " WHERE id = ?",
            tuple([name] + values + [iid]))
        conn.commit()
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}

    # Name the fields rather than their values: `about` is 4000 characters and
    # the log is read as a list.
    touched = [s.split(" =")[0] for s in sets]
    audit(session, "update_institute", target=name,
          details="fields=" + (", ".join(["name"] + touched)))
    return {"success": True, "message": "Saved"}


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request,
                        session: Dict[str, Any] = Depends(require_admin_access)):
    """Institute profile, system health, email and the destructive actions.

    Replaces /admin, which was a grab-bag named after a role rather than a
    task, carried a button calling an endpoint that did not exist, and had no
    way to change the one thing a new customer must change first: their name.
    """
    return templates.TemplateResponse("settings.html", {"request": request})


@app.get("/api/admin/audit-log")
async def get_audit_log(limit: int = 100, action: Optional[str] = None,
                        session: Dict[str, Any] = Depends(require_admin_access)):
    """Recent sensitive actions: who marked/deleted/approved what.

    Scoped to the caller's institute. Unscoped, an institute admin saw every
    platform-level action a superadmin had taken — including that another
    institute had just been created, and the username of its administrator.
    Platform-level rows (institute_id NULL) are for the superadmin alone.
    """
    try:
        limit = max(1, min(int(limit or 100), 500))
        conn = attendance_system.conn
        cur = conn.cursor()

        where, params = [], []
        if action:
            where.append("action = ?")
            params.append(action)

        if not tenancy.is_superadmin(session):
            iid = tenancy.institute_for_session(session)
            if iid is None and not tenancy.is_single_tenant(conn):
                # Multi-tenant but the session predates tenancy: show nothing
                # rather than guess, the same rule the rest of the app follows.
                return {"success": True, "entries": []}
            if iid is not None:
                where.append("institute_id = ?")
                params.append(iid)
            else:
                # Single institute: everything except platform-level rows,
                # which are the superadmin's own business.
                where.append("institute_id IS NOT NULL OR actor_type <> 'superadmin'")

        clause = (" WHERE " + " AND ".join(f"({w})" for w in where)) if where else ""
        try:
            rows = cur.execute(
                "SELECT actor_type, actor_name, action, target, details, created_at "
                "FROM audit_log" + clause + " ORDER BY id DESC LIMIT ?",
                tuple(params + [limit])).fetchall()
        except Exception:
            # Pre-migrate_phase11: no institute_id column. Fall back to the
            # unscoped read rather than failing the page, but keep platform
            # rows out of it.
            rows = cur.execute(
                "SELECT actor_type, actor_name, action, target, details, created_at "
                "FROM audit_log WHERE actor_type <> 'superadmin' "
                "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return {"success": True, "entries": [{
            "actor_type": r[0], "actor_name": r[1], "action": r[2],
            "target": r[3], "details": r[4], "at": str(r[5])[:19],
        } for r in rows]}
    except Exception as e:
        return {"success": False, "message": str(e), "entries": []}


@app.post("/api/admin/email-test")
async def email_test(data: dict = Body(...), session: Dict[str, Any] = Depends(require_admin_access)):
    """Send a test email to verify SMTP settings."""
    try:
        import mailer as _m
        to = (data.get("to") or "").strip()
        if not to or "@" not in to:
            return {"success": False, "message": "Enter a valid email address"}
        if not _m.is_configured():
            return {"success": False,
                    "message": "SMTP not configured. Set SMTP_USER and SMTP_PASSWORD in .env, then restart."}
        html = _m.render_email(
            "SMTP test successful",
            "If you can read this, the attendance system can send email.",
            _m.stat_table([("Sent at", datetime.now().strftime("%d %b %Y, %H:%M")),
                           ("From", os.getenv("SMTP_USER", ""))]),
        )
        ok, msg = _m.send_email(to, "CDAC Attendance — SMTP test", html, kind="test")
        return {"success": ok, "message": "Test email sent." if ok else msg}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/attendance/student/{student_id}/slots")
async def get_student_slot_attendance(student_id: int, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Get detailed slot-based attendance data for a specific student"""
    try:
        assert_student_allowed(session, student_id)
        data = attendance_system.get_student_slot_attendance_data(student_id)
        return data
    # A bare `except Exception` swallows HTTPException too, turning a
    # 403 or 404 into a 200 with success:false. The caller cannot tell
    # 'forbidden' from 'something broke'.
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}
    


@app.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request, session: Dict[str, Any] = Depends(require_admin_access)):
    """Kept as a redirect: /settings replaced this page.

    It was named after a role rather than a task and mixed a bulk-upload form
    in with a database wipe. Bookmarks and old links land on the new page
    rather than a 404.
    """
    return RedirectResponse(url="/settings", status_code=307)

@app.get("/insights", response_class=HTMLResponse)
async def insights_page(request: Request,
                        session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """The one home for analytics.

    Trends, heatmaps, weekday patterns and at-risk students were rendered three
    separate ways: the reports page's Overview tab, the teacher portal's
    Analytics tab and the dashboard. The charts here are the reports page's,
    moved rather than rewritten, so the figures cannot disagree with what
    people were reading before.
    """
    return templates.TemplateResponse("insights.html", {"request": request})


@app.get("/attendance-management", response_class=HTMLResponse)
async def attendance_management_page(request: Request, session: Dict[str, Any] = Depends(require_admin_access)):
    """Enhanced attendance management page"""
    return templates.TemplateResponse("attendance_management.html", {"request": request})

# API endpoints
@app.post("/api/detect_attendance")
async def detect_attendance(image_data: DetectionImage, session: Dict[str, Any] = Depends(require_staff_or_terminal)):
    """Detect faces in image and mark attendance"""
    if not FACE_RECOGNITION_AVAILABLE:
        return {"success": False, "message": "Face recognition not available"}

    # Only this institute's students may be matched. On a single-institute
    # deployment this is the whole gallery, exactly as before.
    match_institute_id = tenancy.institute_for_session(session)
    gallery_encodings, gallery_names, gallery_ids = attendance_system.gallery_for(
        match_institute_id)
    # Resolved once for the whole frame, not once per face.
    frame_gallery = attendance_system.match_gallery(match_institute_id)

    try:
        # Convert base64 to image
        if image_data.image_data.startswith('data:image'):
            image_data_clean = image_data.image_data.split(',')[1]
        else:
            image_data_clean = image_data.image_data
        
        image_bytes = base64.b64decode(image_data_clean)
        image = Image.open(io.BytesIO(image_bytes))
        
        # Convert to RGB
        if image.mode != 'RGB':
            image = image.convert('RGB')
        
        image_array = np.array(image)
        
        # Use buffalo_l for detection (same as registration)
        detected_faces = await run_in_threadpool(asian_face_recognizer.detect_faces_optimized, image_array)
        
        if len(detected_faces) == 0:
            return {
                "success": False, 
                "message": "No faces detected",
                "faces_detected": 0
            }
        
        recognized_students = []
        unknown_faces = 0
        spoofed_faces = 0
        # Per-batch lookups, memoised for the life of this frame; see below.
        frame_cache = {}
        wrote_in_frame = False
        
        for face_data in detected_faces:
            # --- ANTI-SPOOFING GATE ---
            liveness = await run_in_threadpool(anti_spoof_checker.check, image_array, face_data['location'])
            if not liveness['is_real']:
                spoofed_faces += 1
                face_location = face_data['location']
                recognized_students.append({
                    "student_id": None,
                    "name": "SPOOF DETECTED",
                    "confidence": 0.0,
                    "status": "spoof_detected",
                    "message": f"Liveness check failed (score: {liveness['score']:.2f})",
                    "liveness_score": liveness['score'],
                    "location": {
                        "top": int(face_location[0]),
                        "right": int(face_location[1]),
                        "bottom": int(face_location[2]),
                        "left": int(face_location[3])
                    }
                })
                continue
            # --- END ANTI-SPOOFING GATE ---
            
            face_encoding = face_data['embedding']

            # Find best match, against THIS session's institute only.
            # One pre-normalised matmul in best_match(), not a Python loop per
            # known face; see AttendanceSystem._build_match_matrices.
            if len(gallery_ids) > 0:
                student_id, student_name, best_similarity = best_match(
                    face_encoding, match_institute_id, frame_gallery)

                if student_id is not None and best_similarity > FACE_MATCH_THRESHOLD:

                    # Check if already marked today
                    timezone = pytz.timezone('Asia/Kolkata')
                    today = datetime.now(timezone).date()
                    current_time = datetime.now(timezone).strftime('%H:%M:%S')
                    cursor = attendance_system.conn.cursor()
                    cursor.execute('SELECT id FROM attendance WHERE student_id = ? AND date = ?', 
                                 (student_id, today))
                    
                    if cursor.fetchone():
                        status = "already_marked"
                        message = f"{student_name} already marked present today"
                    else:
                        # Mark attendance (carry the student's batch + late flag).
                        # Resolve the batch first: slot timings are per batch, so
                        # the late check needs it to compare against the right
                        # start time.
                        s_course = cursor.execute(
                            "SELECT course_id FROM students WHERE id = ?", (student_id,)
                        ).fetchone()
                        s_course_id = s_course[0] if s_course else None

                        # Everything below depends on the BATCH, not the
                        # student, and one frame is usually one batch in front
                        # of one camera. Computed once per batch per frame
                        # rather than once per face: the late check, the
                        # working-day check (which reads holidays), the current
                        # slot, and that slot's subject.
                        if s_course_id not in frame_cache:
                            _ok, _why = working_days.check(
                                attendance_system.conn, s_course_id, today)
                            _slot = (attendance_manager.get_current_slot(
                                course_id=s_course_id) if attendance_manager else None)
                            _key = (_slot or {}).get("slot_key")
                            frame_cache[s_course_id] = {
                                "late": compute_is_late(course_id=s_course_id),
                                "ok_day": _ok, "why": _why, "slot_key": _key,
                                # Recorded at mark time, so a later timetable
                                # change cannot rewrite history.
                                "subject_id": timetable.subject_for_slot(
                                    attendance_system.conn, s_course_id, today, _key),
                            }
                        cached = frame_cache[s_course_id]
                        late = cached["late"]
                        ok_day, why = cached["ok_day"], cached["why"]
                        if not ok_day:
                            recognized_students.append({
                                "student_id": student_id,
                                "student_name": student_name,
                                "status": "non_working_day",
                                "message": why,
                                "location": face_data['location'],
                            })
                            continue

                        slot_key = cached["slot_key"]
                        subject_id = cached["subject_id"]
                        if not slot_key:
                            # Outside every slot. A row with no session_type
                            # gets a full day's credit in reports, so an
                            # evening scan must not write one.
                            recognized_students.append({
                                "student_id": student_id,
                                "student_name": student_name,
                                "status": "outside_slot",
                                "message": "Attendance can only be marked during slot hours.",
                                "location": face_data['location'],
                            })
                            continue
                        cursor.execute('''
                            INSERT INTO attendance (student_id, date, time_in, is_manual, is_late,
                                                    course_id, session_type, subject_id)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ''', (student_id, today, datetime.now(timezone).strftime('%H:%M:%S'),
                              False, late, s_course_id, slot_key, subject_id))

                        wrote_in_frame = True
                        status = "marked"
                        message = f"Attendance marked for {student_name}"
                        if late:
                            message += " (late)"
                    
                    # Define face_location from face_data['location'] before using it
                    face_location = face_data['location']
                    recognized_students.append({
                        "student_id": student_id,
                        "name": student_name,
                        "confidence": float(best_similarity),
                        "status": status,
                        "message": message,
                        "location": {
                            "top": int(face_location[0]),
                            "right": int(face_location[1]),
                            "bottom": int(face_location[2]),
                            "left": int(face_location[3])
                        }
                    })
                else:
                    unknown_faces += 1
            else:
                unknown_faces += 1
        
        # One commit for the frame rather than one per student. A group
        # shot is one event: either those students were seen together or they
        # were not. On the VM's WAL-mode SQLite each commit is an fsync taken
        # while other terminals wait for the single writer slot.
        if wrote_in_frame:
            try:
                attendance_system.conn.commit()
            except Exception as e:
                attendance_system.conn.rollback()
                print(f"[ERROR] could not commit the frame's marks: {e}")
                return {"success": False,
                        "faces_detected": len(detected_faces),
                        "recognized_students": [],
                        "unknown_faces": unknown_faces,
                        "message": "Attendance could not be saved. Please try again."}

        return {
            "success": True,
            "faces_detected": len(detected_faces),
            "recognized_students": recognized_students,
            "unknown_faces": unknown_faces,
            "message": f"Processed {len(detected_faces)} faces, recognized {len(recognized_students)} students"
        }
        
    except Exception as e:
        # The frame's marks are only committed at the end, so an error
        # part-way through must not leave a half-written group in an open
        # transaction for the next request to commit by accident.
        try:
            attendance_system.conn.rollback()
        except Exception:
            pass
        print(f"[ERROR] Detection failed: {str(e)}")
        return {
            "success": False,
            "message": f"Detection failed: {str(e)}",
            "faces_detected": 0
        }

@app.post("/api/start_registration")
async def start_registration(student_info: StudentInfo, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Start registration session"""
    session_id, message = attendance_system.start_registration_session(
        student_info.name, student_info.email, student_info.student_id
    )
    
    if session_id:
        return {"success": True, "session_id": session_id, "message": message}
    else:
        raise HTTPException(status_code=400, detail=message)

@app.post("/api/upload_face_photo")
async def upload_face_photo(photo_data: FacePhotoData, session: Dict[str, Any] = Depends(require_any_authenticated)):
    """Upload and process face photo"""
    result, message = attendance_system.process_face_photo(
        photo_data.image_data, photo_data.session_id
    )
    
    if result:
        success, add_message = attendance_system.add_face_encoding(
            photo_data.session_id, result
        )
        
        if success:
            return {"success": True, "message": add_message, "quality_score": result['quality_score']}
        else:
            raise HTTPException(status_code=400, detail=add_message)
    else:
        raise HTTPException(status_code=400, detail=message)

@app.post("/api/complete_registration")
async def complete_registration(reg_data: RegistrationComplete, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Complete registration"""
    success, message = attendance_system.complete_registration(reg_data.session_id)
    
    if success:
        return {"success": True, "message": message}
    else:
        raise HTTPException(status_code=400, detail=message)

@app.get("/api/attendance/today")
async def get_today_attendance(session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Get today's attendance.

    Staff only: the payload is every active student's name and email across
    every batch, and it is not batch-scoped. Only the admin page consumes it,
    so a kiosk has no reason to reach it.
    """
    return attendance_system.get_today_attendance(session)

@app.get("/api/students/count")
async def get_student_count(session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Get total number of students"""
    count = attendance_system.get_student_count(session)
    return {"total_students": count}

@app.get("/api/system/status")
async def get_system_status(response: Response):
    """Public health probe. Used by healthcheck.sh from cron, so it must
    actually exercise the database rather than assert it is fine."""
    db_ok = True
    db_error = None
    try:
        attendance_system.conn.execute("SELECT 1 FROM students LIMIT 1").fetchone()
    except Exception as e:
        db_ok = False
        # Public endpoint: the exception text (paths, schema) goes to the log only.
        print(f"[HEALTH] database check failed: {e}")
        db_error = "database check failed"

    healthy = db_ok
    # A non-200 is what makes this usable as a cron/monitoring target.
    if not healthy:
        response.status_code = 503

    # Whether liveness is actually enforcing. With it off, a printed photo or a
    # phone screen will mark attendance, and nothing on any screen said so —
    # the only way to find out was to read .env on the server. Surfaced here so
    # the admin dashboard and healthcheck.sh can both see it.
    liveness_active = bool(
        getattr(anti_spoof_checker, "ready", False)
        and not getattr(anti_spoof_checker, "disabled", False)
    )

    payload = {
        "status": "ok" if healthy else "degraded",
        "face_recognition_available": FACE_RECOGNITION_AVAILABLE,
        "opencv_available": OPENCV_AVAILABLE,
        "database_connected": db_ok,
        "students_loaded": len(attendance_system.known_face_encodings),
        "liveness_active": liveness_active,
        "liveness_threshold": (
            getattr(anti_spoof_checker, "threshold", None) if liveness_active else None
        ),
        "liveness_on_registration": bool(
            os.getenv("ANTISPOOF_ON_REGISTRATION", "").strip()
            in ("1", "true", "True", "yes")
        ),
    }
    if not liveness_active:
        payload["liveness_warning"] = (
            "Anti-spoofing is NOT enforcing — a printed photo or a phone screen "
            "can mark attendance. Validate a threshold with "
            "`python test_antispoof.py --camera` then `--suggest`, set "
            "ANTISPOOF_THRESHOLD in .env and remove ANTISPOOF_DISABLED."
        )
    if db_error:
        payload["error"] = db_error
    return payload

@app.get("/api/students/list")
async def list_students(q: Optional[str] = None,
                        course_id: Optional[int] = None,
                        limit: int = 500,
                        offset: int = 0,
                        session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """The roster behind /people.

    It was entirely unscoped: no institute filter and no batch filter, so
    every teacher and every admin got every institute's students with names
    and email addresses. It is the first entry in this file's own
    "endpoints whose exposure mattered most" test list, guarded for
    authentication and never scoped for tenancy — being authenticated is not
    the same as being entitled.

    It also returned every student, always. One institute of 60 is nothing;
    a deployment with a few thousand across ten institutes is a response
    nobody reads the end of, built by a GROUP BY over the whole of
    `attendance`. It now takes `limit`/`offset` and reports `total` and
    `has_more`, so there is a ceiling on what one request can ever produce.

    `q` and `course_id` filter server-side. They exist because pagination
    without them is worse than neither: /people searched the full array it
    had been given, so a paginated roster would have searched only the page
    you happened to be on. The page uses the client-side path while
    everything fits in one response — instant, no round trip per keystroke —
    and switches to these once it does not.
    """
    try:
        scope, scope_params = visible_student_filter(session, "s.course_id")
        where = scope
        params = list(scope_params)

        if course_id is not None:
            assert_course_allowed(session, course_id)
            where += " AND s.course_id = ?"
            params.append(int(course_id))

        term = (q or "").strip()
        if term:
            # Name or roll number, which is what the page's own box matched.
            #
            # LIKE treats % and _ as patterns, so the term has to be escaped
            # or a search for "%" returns the entire roster as though the box
            # were empty, and "_" matches any single character. Harmless to a
            # typist, confusing to anyone searching a name with an underscore,
            # and the sort of thing that turns into a complaint about search
            # being "wrong".
            escaped = (term.lower().replace("\\", "\\\\")
                                   .replace("%", "\\%")
                                   .replace("_", "\\_"))
            where += (" AND (LOWER(s.name) LIKE ? ESCAPE '\\'"
                      " OR LOWER(s.student_id) LIKE ? ESCAPE '\\')")
            like = f"%{escaped}%"
            params.extend([like, like])

        # A caller asking for a million rows gets 1000. The default is high
        # enough that the ordinary institute never sees a second page.
        limit = max(1, min(int(limit), 1000))
        offset = max(0, int(offset))

        cursor = attendance_system.conn.cursor()
        total = cursor.execute(
            "SELECT COUNT(*) FROM students s WHERE s.status IN "
            "('active', 'pending_registration')" + where, tuple(params)
        ).fetchone()[0]

        cursor.execute('''
            SELECT s.id, s.student_id, s.name, s.email,
                   -- photos without a face model cannot be marked; count them as none
                   CASE WHEN s.face_encoding IS NULL THEN 0 ELSE s.photo_count END,
                   s.verification_score,
                   COUNT(a.id) as attendance_count,
                   MAX(a.date) as last_attendance,
                   s.joining_date, s.status, s.course_id, c.name
            FROM students s
            LEFT JOIN attendance a ON s.id = a.student_id
            LEFT JOIN courses c ON c.id = s.course_id
            WHERE s.status IN ('active', 'pending_registration')''' + where + '''
            GROUP BY s.id, s.student_id, s.name, s.email, s.photo_count, s.verification_score,
                     s.joining_date, s.status, s.course_id, c.name, (s.face_encoding IS NULL)
            ORDER BY s.name
            LIMIT ? OFFSET ?
        ''', tuple(params + [limit, offset]))

        students = []
        for row in cursor.fetchall():
            students.append({
                "id": row[0],
                "student_id": row[1],
                "name": row[2],
                "email": row[3],
                "photo_count": row[4] or 0,
                "verification_score": round(row[5] or 0, 3),
                "attendance_count": row[6] or 0,
                "last_attendance": row[7] or "Never",
                "joining_date": row[8] or "Not set",
                "status": row[9] or "active",
                "course_id": row[10],
                "batch": row[11] or "—",
                "model": "buffalo_l_w600k_512D"
            })
        
        return {
            "success": True,
            "students": students,
            # `total` is the count that matches the filter, not the page, so
            # the page can say "12 of 340" honestly and know whether its own
            # client-side search would be lying.
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(students) < total,
        }

    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}

@app.get("/api/attendance/student/{student_id}")
async def get_student_attendance(student_id: int, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Get detailed attendance data for a specific student"""
    try:
        assert_student_allowed(session, student_id)
        data = attendance_system.get_student_attendance_data(student_id)
        return data
    # A bare `except Exception` swallows HTTPException too, turning a
    # 403 or 404 into a 200 with success:false. The caller cannot tell
    # 'forbidden' from 'something broke'.
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


# ==================================================================
# Student profile-change requests (teacher-approved)
# ==================================================================

# Fields a student may propose changing. Roll number is included because it is
# their login username and does sometimes need correcting, but it is re-checked
# for uniqueness on approval. Anything not listed here is silently ignored.
EDITABLE_PROFILE_FIELDS = {
    "name": "Full name",
    "email": "Email address",
    "dob": "Date of birth",
    "student_id": "Roll number",
}


@app.get("/api/student/profile")
async def student_profile(session: Dict[str, Any] = Depends(require_student)):
    """The logged-in student's current editable details + any pending request."""
    try:
        sid = session.get("user_info", {}).get("id")
        cur = attendance_system.conn.cursor()
        row = cur.execute(
            "SELECT s.student_id, s.name, s.email, s.dob, c.name "
            "FROM students s LEFT JOIN courses c ON c.id = s.course_id WHERE s.id = ?",
            (sid,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Student not found")

        pending = cur.execute(
            "SELECT id, changes, created_at FROM profile_change_requests "
            "WHERE student_id = ? AND status = 'pending' ORDER BY id DESC LIMIT 1",
            (sid,),
        ).fetchone()

        return {
            "success": True,
            "profile": {"student_id": row[0], "name": row[1], "email": row[2],
                        "dob": row[3], "batch": row[4] or "-"},
            "editable_fields": EDITABLE_PROFILE_FIELDS,
            "pending_request": ({
                "id": pending[0],
                "changes": json.loads(pending[1]) if pending[1] else {},
                "created_at": str(pending[2])[:19],
            } if pending else None),
        }
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.post("/api/student/profile-request")
async def request_profile_change(data: dict = Body(...),
                                 session: Dict[str, Any] = Depends(require_student)):
    """Propose changes to your own details. Applied only once a teacher approves."""
    try:
        sid = session.get("user_info", {}).get("id")
        cur = attendance_system.conn.cursor()

        row = cur.execute(
            "SELECT student_id, name, email, dob, course_id FROM students WHERE id = ?", (sid,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Student not found")
        current = {"student_id": row[0], "name": row[1], "email": row[2], "dob": row[3]}
        course_id = row[4]

        if cur.execute(
            "SELECT 1 FROM profile_change_requests WHERE student_id = ? AND status = 'pending'",
            (sid,),
        ).fetchone():
            return {"success": False,
                    "message": "You already have a change request awaiting approval."}

        # Keep only fields that are editable AND actually different
        incoming = data.get("changes") or {}
        proposed = {}
        for field in EDITABLE_PROFILE_FIELDS:
            if field not in incoming:
                continue
            new_val = str(incoming[field] or "").strip()
            if not new_val or new_val == (current.get(field) or ""):
                continue
            proposed[field] = new_val

        if not proposed:
            return {"success": False, "message": "Nothing changed."}

        # Validate up front so the student gets immediate feedback
        if "email" in proposed and "@" not in proposed["email"]:
            return {"success": False, "message": "That email address does not look valid."}
        for field in ("email", "student_id"):
            if field in proposed and cur.execute(
                "SELECT 1 FROM students WHERE " + field + " = ? AND id != ?",
                (proposed[field], sid),
            ).fetchone():
                label = EDITABLE_PROFILE_FIELDS[field].lower()
                return {"success": False, "message": "That " + label + " is already in use."}

        cur.execute(
            "INSERT INTO profile_change_requests "
            "(student_id, course_id, changes, old_values, reason, status) "
            "VALUES (?, ?, ?, ?, ?, 'pending')",
            (sid, course_id, json.dumps(proposed),
             json.dumps({k: current.get(k) for k in proposed}),
             (data.get("reason") or "").strip() or None),
        )
        attendance_system.conn.commit()
        return {"success": True,
                "message": "Submitted. Your teacher will review the change.",
                "changes": proposed}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/student/profile-requests")
async def my_profile_requests(session: Dict[str, Any] = Depends(require_student)):
    """The student's own change-request history."""
    try:
        sid = session.get("user_info", {}).get("id")
        rows = attendance_system.conn.execute(
            "SELECT id, changes, status, created_at, review_note "
            "FROM profile_change_requests WHERE student_id = ? ORDER BY id DESC LIMIT 20",
            (sid,),
        ).fetchall()
        return {"success": True, "requests": [{
            "id": r[0],
            "changes": json.loads(r[1]) if r[1] else {},
            "status": r[2], "created_at": str(r[3])[:19], "review_note": r[4],
        } for r in rows]}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/teacher/profile-requests")
async def teacher_profile_requests(status: str = "pending",
                                   session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Profile-change requests for the teacher's assigned batches."""
    try:
        allowed = teacher_allowed_course_ids(session)
        rows = attendance_system.conn.execute(
            "SELECT r.id, s.student_id, s.name, r.course_id, c.name, "
            "r.changes, r.old_values, r.reason, r.status, r.created_at "
            "FROM profile_change_requests r "
            "JOIN students s ON s.id = r.student_id "
            "LEFT JOIN courses c ON c.id = r.course_id "
            "WHERE r.status = ? ORDER BY r.created_at DESC",
            (status,),
        ).fetchall()
        out = []
        for r in rows:
            if allowed is not None and r[3] not in allowed:
                continue
            changes = json.loads(r[5]) if r[5] else {}
            old = json.loads(r[6]) if r[6] else {}
            out.append({
                "id": r[0], "roll_no": r[1], "student_name": r[2],
                "batch": r[4] or "-", "status": r[8], "created_at": str(r[9])[:19],
                "reason": r[7],
                "diff": [{"field": f, "label": EDITABLE_PROFILE_FIELDS.get(f, f),
                          "from": old.get(f) or "(blank)", "to": v}
                         for f, v in changes.items()],
            })
        return {"success": True, "requests": out, "count": len(out)}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.post("/api/teacher/profile-requests/action")
async def act_on_profile_requests(data: dict = Body(...),
                                  session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Approve (applies the change) or reject profile-change requests."""
    try:
        ids = data.get("ids") or []
        action = (data.get("action") or "").strip().lower()
        note = (data.get("note") or "").strip() or None
        if not ids or action not in ("approve", "reject"):
            return {"success": False, "message": "Provide ids and action ('approve' or 'reject')"}

        allowed = teacher_allowed_course_ids(session)
        reviewer = session.get("user_info", {}).get("id")
        cur = attendance_system.conn.cursor()
        processed, skipped = 0, []

        for rid in ids:
            row = cur.execute(
                "SELECT student_id, course_id, changes, status "
                "FROM profile_change_requests WHERE id = ?", (rid,),
            ).fetchone()
            if not row or row[3] != "pending":
                continue
            student_db_id, course_id, changes_json, _ = row
            if allowed is not None and course_id not in allowed:
                continue

            if action == "approve":
                changes = json.loads(changes_json) if changes_json else {}
                changes = {k: v for k, v in changes.items() if k in EDITABLE_PROFILE_FIELDS}
                if not changes:
                    continue
                # Re-check uniqueness at approval time — the data may have moved
                # since the student submitted the request.
                clash = None
                for field in ("email", "student_id"):
                    if field in changes and cur.execute(
                        "SELECT 1 FROM students WHERE " + field + " = ? AND id != ?",
                        (changes[field], student_db_id),
                    ).fetchone():
                        clash = EDITABLE_PROFILE_FIELDS[field]
                        break
                if clash:
                    skipped.append(clash + " already taken")
                    continue
                assignments = ", ".join(k + " = ?" for k in changes)
                cur.execute(
                    "UPDATE students SET " + assignments + " WHERE id = ?",
                    [*changes.values(), student_db_id],
                )

            cur.execute(
                "UPDATE profile_change_requests SET status = ?, reviewed_by = ?, "
                "reviewed_at = CURRENT_TIMESTAMP, review_note = ? WHERE id = ?",
                ("approved" if action == "approve" else "rejected", reviewer, note, rid),
            )
            processed += 1

        attendance_system.conn.commit()
        audit(session, "profile_request_action", target=str(processed) + " request(s)",
              details="action=" + action)
        msg = ("Approved " if action == "approve" else "Rejected ") + str(processed) + " request(s)"
        if skipped:
            msg += " - " + str(len(skipped)) + " skipped (" + "; ".join(skipped[:3]) + ")"
        return {"success": True, "message": msg, "processed": processed}
    except Exception as e:
        attendance_system.conn.rollback()
        return {"success": False, "message": str(e)}


@app.get("/api/student/calendar")
async def student_calendar(year: Optional[int] = None, month: Optional[int] = None,
                           session: Dict[str, Any] = Depends(require_student)):
    """Per-day attendance for one month, for the logged-in student only.

    Each day is one of: present | absent | holiday | sunday | future |
    before_joining (days before the student enrolled are not counted absent).
    """
    from datetime import date as _date
    from calendar import monthrange
    try:
        sid = session.get("user_info", {}).get("id")
        cur = attendance_system.conn.cursor()
        row = cur.execute(
            "SELECT course_id, joining_date FROM students WHERE id = ?", (sid,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Student not found")
        course_id, joining = row[0], row[1]

        today = _date.today()
        year = int(year or today.year)
        month = int(month or today.month)
        if not 1 <= month <= 12:
            return {"success": False, "message": "Invalid month"}

        first = _date(year, month, 1)
        last = _date(year, month, monthrange(year, month)[1])

        # holidays that apply to this student's batch
        holidays = {}
        for r in cur.execute(
            "SELECT date, name FROM holidays WHERE course_id IS NULL OR course_id = ?",
            (course_id,),
        ).fetchall():
            try:
                holidays[datetime.strptime(str(r[0])[:10], "%Y-%m-%d").date()] = r[1]
            except (ValueError, TypeError):
                continue

        # attendance rows for this month
        marks = {}
        for r in cur.execute(
            "SELECT date, time_in, session_type, is_manual, is_late FROM attendance "
            "WHERE student_id = ? AND date >= ? AND date <= ? ORDER BY time_in",
            (sid, first.strftime("%Y-%m-%d"), last.strftime("%Y-%m-%d")),
        ).fetchall():
            try:
                d = datetime.strptime(str(r[0])[:10], "%Y-%m-%d").date()
            except (ValueError, TypeError):
                continue
            entry = marks.setdefault(d, {"time_in": r[1], "sessions": [],
                                         "is_manual": bool(r[3]), "is_late": bool(r[4])})
            if r[2]:
                entry["sessions"].append(r[2])

        join_date = None
        if joining:
            try:
                join_date = datetime.strptime(str(joining)[:10], "%Y-%m-%d").date()
            except (ValueError, TypeError):
                join_date = None

        half_day = False
        try:
            hd = cur.execute(
                "SELECT half_day_enabled FROM courses WHERE id = ?", (course_id,)
            ).fetchone()
            half_day = bool(hd and hd[0])
        except Exception:
            half_day = False

        import reports as _reports
        slots = _reports.slots_per_day(cur, course_id)
        fig = _reports._student_figures(
            cur, sid, first, min(last, today), set(holidays), joining, slots)
        # Same excused-leave set as the percentage above the calendar: a fully
        # attended leave day shows Present, not leave.
        per_day, leave_dates = fig["per_day"], fig["leave_dates"]

        days, present_count, absent_count = [], 0.0, 0
        leave_count = 0
        d = first
        while d <= last:
            info = {"date": d.strftime("%Y-%m-%d"), "day": d.day,
                    "weekday": d.weekday(), "status": "absent",
                    "time_in": None, "sessions": [], "note": None}
            if d > today:
                info["status"] = "future"
            elif join_date and d < join_date:
                info["status"] = "before_joining"
            elif d.weekday() == 6:
                info["status"] = "sunday"
            elif d in holidays:
                info["status"] = "holiday"
                info["note"] = holidays[d]
            elif d in leave_dates:
                info["status"] = "leave"
                info["note"] = "Approved leave"
                leave_count += 1
            elif d in marks:
                credit = per_day.get(d, slots) / slots
                info["status"] = "half_day" if credit < 1 else "present"
                info["credit"] = credit
                info["time_in"] = marks[d]["time_in"]
                info["sessions"] = marks[d]["sessions"]
                if credit < 1:
                    info["note"] = "Partial day"
                elif marks[d]["is_late"]:
                    info["note"] = "Late"
                elif marks[d]["is_manual"]:
                    info["note"] = "Marked manually"
                present_count += credit
            else:
                absent_count += 1
            days.append(info)
            d += timedelta(days=1)

        working = present_count + absent_count
        return {
            "success": True,
            "year": year, "month": month,
            "month_label": first.strftime("%B %Y"),
            "first_weekday": first.weekday(),          # 0=Mon .. 6=Sun
            "days": days,
            "half_day": half_day,
            "summary": {
                "present": round(present_count, 1), "absent": absent_count,
                "leave": leave_count,
                "working_days": round(working, 1),
                "rate": round(present_count / working * 100, 1) if working else 0.0,
                "minimum": _reports.min_attendance_pct(cur, course_id),
            },
            "can_go_next": (year, month) < (today.year, today.month),
            "can_go_prev": True,
        }
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/student/me")
async def student_me(session: Dict[str, Any] = Depends(require_student)):
    """Self-scoped stats for the logged-in student (own data only)."""
    from datetime import date, timedelta
    try:
        sid = session.get("user_info", {}).get("id")
        cur = attendance_system.conn.cursor()

        srow = cur.execute(
            "SELECT s.id, s.student_id, s.name, s.email, s.status, s.joining_date, "
            "s.course_id, c.name, (s.face_encoding IS NOT NULL) "
            "FROM students s LEFT JOIN courses c ON c.id = s.course_id WHERE s.id = ?",
            (sid,),
        ).fetchone()
        if not srow:
            raise HTTPException(status_code=404, detail="Student not found")

        profile = {
            "id": srow[0], "student_id": srow[1], "name": srow[2], "email": srow[3],
            "status": srow[4], "batch": srow[7] or "—", "has_face": bool(srow[8]),
        }

        # Distinct present dates from the primary attendance table
        present_rows = cur.execute(
            "SELECT DISTINCT date FROM attendance WHERE student_id = ? ORDER BY date", (sid,)
        ).fetchall()
        present_dates = set()
        for r in present_rows:
            try:
                present_dates.add(datetime.strptime(str(r[0])[:10], "%Y-%m-%d").date())
            except (ValueError, TypeError):
                continue

        # Holidays (global + this student's batch)
        holiday_dates = set()
        for r in cur.execute(
            "SELECT date FROM holidays WHERE course_id IS NULL OR course_id = ?", (srow[6],)
        ).fetchall():
            try:
                holiday_dates.add(datetime.strptime(str(r[0])[:10], "%Y-%m-%d").date())
            except (ValueError, TypeError):
                continue

        # Determine the attendance window
        today = date.today()
        start_date = None
        if srow[5]:
            try:
                start_date = datetime.strptime(str(srow[5])[:10], "%Y-%m-%d").date()
            except (ValueError, TypeError):
                start_date = None
        if not start_date:
            start_date = min(present_dates) if present_dates else today - timedelta(days=29)

        # Count working days (Mon–Sat, excluding holidays) in [start_date, today]
        working_days = 0
        d = start_date
        while d <= today:
            if d.weekday() != 6 and d not in holiday_dates:  # 6 = Sunday
                working_days += 1
            d += timedelta(days=1)

        present_count = len([d for d in present_dates if start_date <= d <= today])
        rate = round(present_count / working_days * 100, 1) if working_days else 0.0
        absent_count = max(working_days - present_count, 0)

        # Recent history (latest 15 records)
        recent = []
        for r in cur.execute(
            "SELECT date, time_in, status, session_type, is_late, is_manual "
            "FROM attendance WHERE student_id = ? ORDER BY date DESC, time_in DESC LIMIT 15",
            (sid,),
        ).fetchall():
            recent.append({
                "date": str(r[0])[:10], "time_in": r[1], "status": r[2] or "present",
                "session_type": r[3], "is_late": bool(r[4]), "is_manual": bool(r[5]),
            })

        # 14-day sparkline: present(1)/holiday(-1)/absent(0) per day, oldest first
        sparkline = []
        for i in range(13, -1, -1):
            d = today - timedelta(days=i)
            if d.weekday() == 6 or d in holiday_dates:
                val = -1
            else:
                val = 1 if d in present_dates else 0
            sparkline.append({"date": d.strftime("%Y-%m-%d"), "value": val})

        return {
            "success": True,
            "profile": profile,
            "summary": {
                "attendance_rate": rate,
                "present_days": present_count,
                "absent_days": absent_count,
                "working_days": working_days,
                "since": start_date.strftime("%Y-%m-%d"),
            },
            "recent": recent,
            "sparkline": sparkline,
        }
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}



@app.get("/api/holidays")
async def get_holidays_api(session: Optional[Dict[str, Any]] = Depends(get_current_session)):
    """Get holidays (teachers see global + their assigned batches)."""
    try:
        course_ids = None
        if session and session.get("user_type") in ("teacher", "admin"):
            course_ids = teacher_allowed_course_ids(session)
        return attendance_system.get_holidays(course_ids)
    except Exception as e:
        return {"success": False, "message": str(e)}
    
@app.get("/api/admin/session-config")
async def get_session_configuration(course_id: Optional[int] = None,
                                    session: Dict[str, Any] = Depends(require_admin_access)):
    """Get session configuration for a batch (defaults to the first active batch)."""
    try:
        manager = get_slot_manager()
        if course_id is None:
            row = attendance_system.conn.execute(
                "SELECT id FROM courses WHERE is_active = 1 ORDER BY id LIMIT 1"
            ).fetchone()
            course_id = row[0] if row else 1
        config = manager.get_session_configs(course_id)
        return {"success": True, "config": config, "course_id": course_id}
    except Exception as e:
        return {"success": False, "message": str(e)}

@app.put("/api/admin/session-config/{session_type}")
async def update_session_configuration(
    session_type: str,
    data: dict = Body(...),
    session: Dict[str, Any] = Depends(require_admin_access)
):
    """Update session timing configuration (scoped to a batch when course_id given)."""
    try:
        # The batch comes from the body, not the URL, which is why the sweep
        # for id-taking endpoints missed it. Slot timings decide whether a
        # student can mark at all, so editing another institute's is a real
        # write across the boundary.
        if data.get('course_id') is not None:
            assert_course_allowed(session, data['course_id'])
        elif teacher_allowed_course_ids(session) is not None:
            # No batch means "every batch on the platform" in the manager —
            # only a single-institute deployment or a superadmin may do that.
            raise HTTPException(status_code=400, detail="course_id is required")

        manager = get_slot_manager()
        success, message = manager.update_session_timing(
            session_type=session_type,
            start_time=data['start_time'],
            end_time=data['end_time'],
            course_id=data.get('course_id')
        )
        if success:
            # The manager is built once at import and caches the timings, so
            # without this the app keeps the old ones until the next restart.
            # It is also the only cached state it has, which is why sharing
            # one instance across requests is safe.
            manager.reload_config()
        return {"success": success, "message": message}
    # A bare `except Exception` swallows HTTPException too, turning a
    # 403 or 404 into a 200 with success:false. The caller cannot tell
    # 'forbidden' from 'something broke'.
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}

@app.get("/api/admin/current-slots")
async def get_current_slot_info(course_id: Optional[int] = None,
                                session: Dict[str, Any] = Depends(require_admin_access)):
    """Get current active slot and next slot information for a batch.

    Without course_id this reports the merged view across every batch, which
    belongs to no batch in particular - pass the batch you are looking at.
    """
    try:
        manager = get_slot_manager()
        current_slot = manager.get_current_slot(course_id=course_id)
        next_slot = manager.get_next_slot(course_id=course_id)

        return {
            "success": True,
            "course_id": course_id,
            "current_slot": current_slot,
            "next_slot": next_slot,
            "all_slots": manager.slots_for_course(course_id)
        }
    except Exception as e:
        return {"success": False, "message": str(e)}

@app.post("/api/admin/reload-slot-config")
async def reload_slot_configuration(session: Dict[str, Any] = Depends(require_admin_access)):
    """Reload slot configuration from database"""
    try:
        # One manager now, so one reload. This used to build a throwaway
        # instance, reload that, and then reload the app-wide one as well.
        get_slot_manager().reload_config()
        return {"success": True, "message": "Slot configuration reloaded successfully"}
    except Exception as e:
        return {"success": False, "message": str(e)}

@app.post("/api/admin/clear_all_data")
async def clear_all_data(session: Dict[str, Any] = Depends(require_admin_access)):
    """Clear all student data, attendance records, and face encodings"""
    try:
        conn = attendance_system.conn
        cursor = conn.cursor()

        # Scope the wipe to the caller's own institute. Unscoped, an admin at
        # one institute clicking "delete all student data" would take every
        # other institute's students, attendance and face encodings with it —
        # the most destructive action in the app, and it did not know tenancy
        # existed. On a single-institute deployment the filter is empty and
        # this behaves exactly as before.
        where, params = tenancy.student_filter(conn, session)
        ids = [r[0] for r in cursor.execute(
            "SELECT id FROM students WHERE 1=1" + where, tuple(params)).fetchall()]

        if ids:
            marks = ",".join("?" for _ in ids)
            for table in ("slot_attendance", "attendance", "face_encodings"):
                cursor.execute(
                    f"DELETE FROM {table} WHERE student_id IN ({marks})", tuple(ids))
            cursor.execute(f"DELETE FROM students WHERE id IN ({marks})", tuple(ids))

        # A registration session has no student yet, so it is not
        # student-scoped and is only cleared when the wipe covers the whole
        # deployment. (daily_attendance_summary used to be cleared here too;
        # migrate_phase13 dropped that table, so the DELETE would now throw
        # and take the whole wipe down with it.)
        if not where:
            cursor.execute('DELETE FROM registration_sessions')

        conn.commit()
        
        # Reload face encodings (will be empty)
        attendance_system.load_student_faces()
        
        audit(session, "clear_all_data", target="ALL student data",
              details="students, attendance, face encodings wiped")
        return {"success": True, "message": "All student data cleared successfully"}
    except Exception as e:
        attendance_system.conn.rollback()
        return {"success": False, "message": f"Failed to clear data: {str(e)}"}

# ==================================================================
# Batch / Course management (Phase 2)
# ==================================================================

DEFAULT_COURSE_SLOTS = [
    ("morning_1", "08:30:00", "09:30:00"),
    ("morning_2", "11:00:00", "11:15:00"),
    ("afternoon_1", "13:45:00", "14:00:00"),
    ("afternoon_2", "16:15:00", "16:45:00"),
]


class CourseUpdate(BaseModel):
    name: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    description: Optional[str] = None
    is_active: Optional[bool] = None
    teacher_ids: Optional[List[int]] = None
    terminal_pin: Optional[str] = None  # "" clears the PIN; None leaves unchanged
    half_day_enabled: Optional[int] = None


class TeacherCreate(BaseModel):
    username: str
    name: Optional[str] = None
    email: Optional[str] = None
    password: str
    batch_ids: Optional[List[int]] = None


class TeacherUpdate(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    is_active: Optional[bool] = None
    password: Optional[str] = None
    batch_ids: Optional[List[int]] = None


@app.get("/api/courses")
async def list_courses(session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """List batches. Admin sees all; teachers see only their assigned batches."""
    try:
        allowed = teacher_allowed_course_ids(session)  # None = all (admin)
        cur = attendance_system.conn.cursor()
        rows = cur.execute(
            "SELECT id, name, start_date, end_date, description, is_active, terminal_pin_hash, "
            "COALESCE(half_day_enabled, 0) FROM courses ORDER BY is_active DESC, id"
        ).fetchall()
        courses = []
        for r in rows:
            if allowed is not None and r[0] not in allowed:
                continue
            count = cur.execute(
                "SELECT COUNT(*) FROM students WHERE course_id = ?", (r[0],)
            ).fetchone()[0]
            teachers = cur.execute(
                "SELECT u.id, u.name, u.username FROM teacher_batches tb "
                "JOIN users u ON u.id = tb.user_id WHERE tb.course_id = ?",
                (r[0],),
            ).fetchall()
            courses.append({
                "id": r[0], "name": r[1], "start_date": r[2], "end_date": r[3],
                "description": r[4], "is_active": bool(r[5]), "student_count": count,
                "has_pin": bool(r[6]),
                "half_day_enabled": bool(r[7]),
                "teachers": [{"id": t[0], "name": t[1] or t[2], "username": t[2]} for t in teachers],
            })
        return {"success": True, "courses": courses}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.post("/api/courses")
async def create_course(data: CourseCreate, session: Dict[str, Any] = Depends(require_admin_access)):
    """Create a new batch and seed its default session slots."""
    try:
        name = (data.name or "").strip()
        if not name:
            return {"success": False, "message": "Batch name is required"}
        cur = attendance_system.conn.cursor()
        cur.execute(
            "SELECT id FROM courses WHERE LOWER(name) = LOWER(?)", (name,)
        )
        if cur.fetchone():
            return {"success": False, "message": f"A batch named '{name}' already exists"}

        # courses.start_date / end_date are NOT NULL — default when not supplied
        start_date = data.start_date or date.today().strftime("%Y-%m-%d")
        end_date = data.end_date or (date.today() + timedelta(days=365)).strftime("%Y-%m-%d")

        cur.execute(
            "INSERT INTO courses (name, start_date, end_date, description, is_active, created_at, "
            "half_day_enabled) VALUES (?, ?, ?, ?, 1, ?, ?)",
            (name, start_date, end_date, data.description, datetime.now().isoformat(),
             1 if data.half_day_enabled else 0),
        )
        course_id = cur.lastrowid
        cur.executemany(
            "INSERT INTO session_configs (course_id, session_type, start_time, end_time, is_active) "
            "VALUES (?, ?, ?, ?, 1)",
            [(course_id, st, s, e) for st, s, e in DEFAULT_COURSE_SLOTS],
        )
        # Assign teachers to the new batch
        for tid in (data.teacher_ids or []):
            if is_postgres():
                cur.execute(
                    "INSERT INTO teacher_batches (user_id, course_id) VALUES (?, ?) ON CONFLICT (user_id, course_id) DO NOTHING",
                    (tid, course_id),
                )
            else:
                cur.execute(
                    "INSERT OR IGNORE INTO teacher_batches (user_id, course_id) VALUES (?, ?)",
                    (tid, course_id),
                )
        # Set the terminal PIN if provided
        if data.terminal_pin:
            cur.execute(
                "UPDATE courses SET terminal_pin_hash = ? WHERE id = ?",
                (hash_password(data.terminal_pin.strip()), course_id),
            )
        attendance_system.conn.commit()
        return {"success": True, "message": f"Batch '{name}' created", "course_id": course_id}
    except Exception as e:
        attendance_system.conn.rollback()
        return {"success": False, "message": str(e)}


@app.put("/api/courses/{course_id}")
async def update_course(course_id: int, data: CourseUpdate, session: Dict[str, Any] = Depends(require_admin_access)):
    """Update a batch's details or active status."""
    try:
        assert_course_allowed(session, course_id)
        cur = attendance_system.conn.cursor()
        if not cur.execute("SELECT id FROM courses WHERE id = ?", (course_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Batch not found")
        fields, values = [], []
        for key in ["name", "start_date", "end_date", "description"]:
            val = getattr(data, key)
            if val is not None:
                fields.append(f"{key} = ?")
                values.append(val)
        if data.is_active is not None:
            fields.append("is_active = ?")
            values.append(1 if data.is_active else 0)
        if data.half_day_enabled is not None:
            fields.append("half_day_enabled = ?")
            values.append(1 if data.half_day_enabled else 0)
        if data.terminal_pin is not None:
            # empty string clears the PIN; otherwise store a hash
            fields.append("terminal_pin_hash = ?")
            values.append(hash_password(data.terminal_pin.strip()) if data.terminal_pin.strip() else None)
        if fields:
            vals = values + [course_id]
            cur.execute(f"UPDATE courses SET {', '.join(fields)} WHERE id = ?", vals)

        # Replace teacher assignments if provided
        if data.teacher_ids is not None:
            cur.execute("DELETE FROM teacher_batches WHERE course_id = ?", (course_id,))
            for tid in data.teacher_ids:
                if is_postgres():
                    cur.execute(
                        "INSERT INTO teacher_batches (user_id, course_id) VALUES (?, ?) ON CONFLICT (user_id, course_id) DO NOTHING",
                        (tid, course_id),
                    )
                else:
                    cur.execute(
                        "INSERT OR IGNORE INTO teacher_batches (user_id, course_id) VALUES (?, ?)",
                        (tid, course_id),
                    )
        if not fields and data.teacher_ids is None:
            return {"success": False, "message": "No fields to update"}
        attendance_system.conn.commit()
        return {"success": True, "message": "Batch updated"}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.delete("/api/courses/{course_id}")
async def delete_course(course_id: int, session: Dict[str, Any] = Depends(require_admin_access)):
    """Delete a batch (only if it has no students; otherwise deactivate instead)."""
    try:
        assert_course_allowed(session, course_id)
        cur = attendance_system.conn.cursor()
        if not cur.execute("SELECT id FROM courses WHERE id = ?", (course_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Batch not found")
        count = cur.execute(
            "SELECT COUNT(*) FROM students WHERE course_id = ?", (course_id,)
        ).fetchone()[0]
        if count > 0:
            return {
                "success": False,
                "message": f"Batch has {count} student(s). Move or remove them first, or deactivate the batch instead.",
            }
        cur.execute("DELETE FROM session_configs WHERE course_id = ?", (course_id,))
        cur.execute("DELETE FROM teacher_batches WHERE course_id = ?", (course_id,))
        cur.execute("DELETE FROM courses WHERE id = ?", (course_id,))
        attendance_system.conn.commit()
        return {"success": True, "message": "Batch deleted"}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


# ==================================================================
# Teacher account management (admin only)
# ==================================================================

@app.get("/api/teachers")
async def list_teachers(session: Dict[str, Any] = Depends(require_admin_access)):
    """List teacher accounts with their assigned batches."""
    try:
        conn = attendance_system.conn
        cur = conn.cursor()
        teachers = []

        # Staff belong to an institute. Unscoped this listed every tenant's
        # teachers — names and email addresses — to any admin.
        scope, sparams = "", []
        iid = tenancy.institute_for_session(session)
        if iid is not None and not tenancy.is_single_tenant(conn):
            scope = " AND institute_id = ?"
            sparams = [iid]

        for r in cur.execute(
            "SELECT id, username, name, is_active, email FROM users "
            "WHERE role = 'teacher'" + scope + " ORDER BY username",
            tuple(sparams),
        ).fetchall():
            batches = cur.execute(
                "SELECT c.id, c.name FROM teacher_batches tb "
                "JOIN courses c ON c.id = tb.course_id WHERE tb.user_id = ?",
                (r[0],),
            ).fetchall()
            teachers.append({
                "id": r[0], "username": r[1], "name": r[2], "is_active": bool(r[3]),
                "email": r[4] or "",
                "batches": [{"id": b[0], "name": b[1]} for b in batches],
            })
        return {"success": True, "teachers": teachers}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.post("/api/teachers")
async def create_teacher(data: TeacherCreate, session: Dict[str, Any] = Depends(require_admin_access)):
    """Create a teacher account and assign batches."""
    try:
        username = (data.username or "").strip()
        if not username or not data.password:
            return {"success": False, "message": "Username and password are required"}
        conn = attendance_system.conn
        cur = conn.cursor()
        if cur.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone():
            return {"success": False, "message": f"Username '{username}' already exists"}

        # Inherit the creating admin's institute. Without this every teacher
        # was created with institute_id NULL, which tenancy reads as "not
        # confined" — a teacher who could see across institutes.
        institute_id = (tenancy.institute_for_session(session)
                        or tenancy.default_institute_id(conn))

        cur.execute(
            "INSERT INTO users (username, name, email, password_hash, role, is_active, "
            "must_change_password, institute_id) "
            "VALUES (?, ?, ?, ?, 'teacher', 1, 1, ?)",
            (username, (data.name or username).strip(), (data.email or "").strip() or None,
             hash_password(data.password), institute_id),
        )
        user_id = cur.lastrowid

        # A batch from another institute would hand this teacher cross-tenant
        # access by the back door.
        for cid in (data.batch_ids or []):
            if not tenancy.session_may_touch_course(conn, session, cid):
                conn.rollback()
                return {"success": False,
                        "message": "That batch belongs to a different institute"}
            if is_postgres():
                cur.execute(
                    "INSERT INTO teacher_batches (user_id, course_id) VALUES (?, ?) ON CONFLICT (user_id, course_id) DO NOTHING",
                    (user_id, cid),
                )
            else:
                cur.execute(
                    "INSERT OR IGNORE INTO teacher_batches (user_id, course_id) VALUES (?, ?)",
                    (user_id, cid),
                )
        attendance_system.conn.commit()
        return {"success": True, "message": f"Teacher '{username}' created", "user_id": user_id}
    except Exception as e:
        attendance_system.conn.rollback()
        return {"success": False, "message": str(e)}


@app.put("/api/teachers/{user_id}")
async def update_teacher(user_id: int, data: TeacherUpdate, session: Dict[str, Any] = Depends(require_admin_access)):
    """Update a teacher: name, active status, password reset, and batch assignments."""
    try:
        assert_staff_allowed(session, user_id)
        cur = attendance_system.conn.cursor()
        row = cur.execute("SELECT id FROM users WHERE id = ? AND role = 'teacher'", (user_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Teacher not found")

        fields, values = [], []
        if data.name is not None:
            fields.append("name = ?"); values.append(data.name.strip())
        if data.email is not None:
            fields.append("email = ?"); values.append(data.email.strip() or None)
        if data.is_active is not None:
            fields.append("is_active = ?"); values.append(1 if data.is_active else 0)
        if data.password:
            fields.append("password_hash = ?"); values.append(hash_password(data.password))
            fields.append("must_change_password = ?"); values.append(1)
        if fields:
            values.append(user_id)
            cur.execute(f"UPDATE users SET {', '.join(fields)} WHERE id = ?", values)

        if data.batch_ids is not None:
            cur.execute("DELETE FROM teacher_batches WHERE user_id = ?", (user_id,))
            for cid in data.batch_ids:
                if is_postgres():
                    cur.execute(
                        "INSERT INTO teacher_batches (user_id, course_id) VALUES (?, ?) ON CONFLICT (user_id, course_id) DO NOTHING",
                        (user_id, cid),
                    )
                else:
                    cur.execute(
                        "INSERT OR IGNORE INTO teacher_batches (user_id, course_id) VALUES (?, ?)",
                        (user_id, cid),
                    )
        attendance_system.conn.commit()
        if data.password or data.is_active is False:
            SessionManager.revoke(user_id=user_id)
        return {"success": True, "message": "Teacher updated"}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.delete("/api/teachers/{user_id}")
async def delete_teacher(user_id: int, session: Dict[str, Any] = Depends(require_admin_access)):
    """Delete a teacher account and its batch assignments."""
    try:
        assert_staff_allowed(session, user_id)
        cur = attendance_system.conn.cursor()
        if not cur.execute("SELECT id FROM users WHERE id = ? AND role = 'teacher'", (user_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Teacher not found")
        cur.execute("DELETE FROM teacher_batches WHERE user_id = ?", (user_id,))
        cur.execute("DELETE FROM users WHERE id = ?", (user_id,))
        attendance_system.conn.commit()
        SessionManager.revoke(user_id=user_id)
        return {"success": True, "message": "Teacher deleted"}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/admin/batches", response_class=HTMLResponse)
async def batches_page(request: Request, session: Dict[str, Any] = Depends(require_admin_access)):
    """Admin page for managing batches and teacher accounts."""
    return templates.TemplateResponse("batches.html", {"request": request})


@app.post("/api/holidays")
async def add_holiday_api(holiday_data: Holiday, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Add a new holiday (optionally scoped to a batch)."""
    try:
        # Teachers may only add holidays for their assigned batches (or global if allowed).
        if holiday_data.course_id is not None:
            assert_course_allowed(session, holiday_data.course_id)
        success, message = attendance_system.add_holiday(
            holiday_data.date,
            holiday_data.name,
            holiday_data.type,
            holiday_data.course_id,
        )
        return {"success": success, "message": message}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}

@app.delete("/api/holidays/{holiday_id}")
async def delete_holiday_api(holiday_id: int, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Delete a holiday (teachers only for their batches or global)."""
    try:
        allowed = teacher_allowed_course_ids(session)
        if allowed is not None:
            row = attendance_system.conn.execute(
                "SELECT course_id FROM holidays WHERE id = ?", (holiday_id,)
            ).fetchone()
            if row and row[0] is not None and row[0] not in allowed:
                raise HTTPException(status_code=403, detail="Not assigned to this batch")
        success, message = attendance_system.delete_holiday(holiday_id)
        return {"success": success, "message": message}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}

@app.put("/api/students/{student_id}")
async def update_student(student_id: int, data: dict = Body(...), session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Update student details including joining date"""
    try:
        cursor = attendance_system.conn.cursor()

        # Institute AND batch scope. The teacher check below runs only when
        # teacher_allowed_course_ids() returns a list, and it returns None for
        # an admin meaning "all batches" — so for an admin this whole block
        # used to be skipped and nothing was checked at all. An admin at one
        # institute could rename or move another institute's student.
        assert_student_allowed(session, student_id)

        # Moving a student into a batch is a write to that batch, so the
        # destination needs the same check as the source.
        if data.get("course_id") is not None:
            assert_course_allowed(session, data["course_id"])

        allowed = teacher_allowed_course_ids(session)
        if allowed is not None:
            row = cursor.execute("SELECT course_id FROM students WHERE id = ?", (student_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Student not found")
            if row[0] not in allowed:
                raise HTTPException(status_code=403, detail="Not assigned to this student's batch")
            # A teacher can't move a student into a batch they don't own
            if "course_id" in data and data["course_id"] not in allowed:
                raise HTTPException(status_code=403, detail="Cannot move student to a batch you aren't assigned to")
        # Only update fields that are present
        fields = []
        values = []
        for key in ["name", "email", "student_id", "joining_date", "course_id", "dob"]:
            if key in data:
                fields.append(f"{key} = ?")
                values.append(data[key])
        if not fields:
            return {"success": False, "message": "No fields to update"}
        values.append(student_id)   
        sql = f"UPDATE students SET {', '.join(fields)} WHERE id = ?"
        cursor.execute(sql, values)
        attendance_system.conn.commit()
        return {"success": True, "message": "Student updated successfully"}
    # A bare `except Exception` swallows HTTPException too, turning a
    # 403 or 404 into a 200 with success:false. The caller cannot tell
    # 'forbidden' from 'something broke'.
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}

@app.delete("/api/students/{student_id}")
async def delete_student(student_id: int, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Delete a student and all related data (teachers limited to their batches)."""
    try:
        cursor = attendance_system.conn.cursor()

        # Check if student exists (+ batch scope for teachers)
        cursor.execute('SELECT name, course_id FROM students WHERE id = ?', (student_id,))
        student = cursor.fetchone()

        if not student:
            raise HTTPException(status_code=404, detail="Student not found")

        # Institute scope. The teacher check below is skipped entirely for an
        # admin (teacher_allowed_course_ids returns None for them), so without
        # this an admin at one institute could delete another institute's
        # student outright.
        assert_student_allowed(session, student_id)

        allowed = teacher_allowed_course_ids(session)
        if allowed is not None and student[1] not in allowed:
            raise HTTPException(status_code=403, detail="Not assigned to this student's batch")
        
        # Delete student's attendance records
        cursor.execute('DELETE FROM attendance WHERE student_id = ?', (student_id,))
        cursor.execute('DELETE FROM slot_attendance WHERE student_id = ?', (student_id,))
        
        # Delete student's face encodings  
        cursor.execute('DELETE FROM face_encodings WHERE student_id = ?', (student_id,))
        
        # Delete the student
        cursor.execute('DELETE FROM students WHERE id = ?', (student_id,))
        
        attendance_system.conn.commit()
        SessionManager.revoke(student_id=student_id)
        
        # Reload face encodings after deletion
        attendance_system.load_student_faces()
        
        audit(session, "delete_student", target=student[0],
              details=f"student_db_id={student_id}", course_id=student[1])
        return {"success": True, "message": f"Student {student[0]} deleted successfully"}
        
    # A bare `except Exception` swallows HTTPException too, turning a
    # 403 or 404 into a 200 with success:false. The caller cannot tell
    # 'forbidden' from 'something broke'.
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": f"Failed to delete student: {str(e)}"}


@app.post("/api/students/{student_id}/reset-password")
async def reset_student_password(student_id: int, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Reset a student's password to their DOB default; they must change it next login."""
    try:
        cur = attendance_system.conn.cursor()
        row = cur.execute("SELECT course_id, dob FROM students WHERE id = ?", (student_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Student not found")
        allowed = teacher_allowed_course_ids(session)
        if allowed is not None and row[0] not in allowed:
            raise HTTPException(status_code=403, detail="Not assigned to this student's batch")
        new_pw = default_student_password(row[1])
        cur.execute(
            "UPDATE students SET password_hash = ?, must_change_password = 1 WHERE id = ?",
            (hash_password(new_pw), student_id),
        )
        attendance_system.conn.commit()
        SessionManager.revoke(student_id=student_id)
        return {"success": True, "message": f"Password reset to: {new_pw}", "password": new_pw}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.post("/api/teachers/{user_id}/reset-password")
async def reset_teacher_password(user_id: int, data: dict = Body(default={}),
                                 session: Dict[str, Any] = Depends(require_admin_access)):
    """Admin resets a teacher's password (to a provided value or 'teacher@123')."""
    try:
        assert_staff_allowed(session, user_id)
        cur = attendance_system.conn.cursor()
        if not cur.execute("SELECT id FROM users WHERE id = ? AND role = 'teacher'", (user_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Teacher not found")
        new_pw = (data.get("password") or "").strip() or "teacher@123"
        cur.execute(
            "UPDATE users SET password_hash = ?, must_change_password = 1 WHERE id = ?",
            (hash_password(new_pw), user_id),
        )
        attendance_system.conn.commit()
        SessionManager.revoke(user_id=user_id)
        return {"success": True, "message": f"Password reset to: {new_pw}", "password": new_pw}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


def send_welcome_emails(recipients):
    """Background task: email new students their login details.

    recipients: list of (email, name, roll_no, plain_password, batch_name)
    Failures are logged to email_log by mailer; they never break onboarding.
    """
    try:
        import mailer as _mailer
        import reports as _reports
        if not _mailer.is_configured():
            print("[MAIL] Welcome emails skipped: SMTP not configured")
            return
        sent = 0
        for email, name, roll, pw, batch in recipients:
            if not email or "@" not in email:
                continue
            ok, msg = _mailer.send_email(
                email,
                "Your attendance portal account",
                _reports.welcome_email(name, roll, pw, batch),
                kind="welcome",
            )
            if ok:
                sent += 1
            else:
                print(f"[MAIL] welcome -> {email} failed: {msg}")
        print(f"[MAIL] Welcome emails sent: {sent}/{len(recipients)}")
    except Exception as e:
        print(f"[MAIL] Welcome email task error: {e}")


def _batch_name_for(course_id):
    try:
        row = attendance_system.conn.execute(
            "SELECT name FROM courses WHERE id = ?", (course_id,)
        ).fetchone()
        return row[0] if row else None
    except Exception:
        return None


@app.post("/api/students/{student_id}/send-welcome")
async def send_welcome_to_student(student_id: int, background_tasks: BackgroundTasks,
                                  session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Email a student their login details.

    Passwords are stored hashed and cannot be read back, so this RESETS the
    password to their DOB default and emails that. The student is then asked to
    change it at next login.
    """
    try:
        import mailer as _m
        cur = attendance_system.conn.cursor()
        row = cur.execute(
            "SELECT s.student_id, s.name, s.email, s.dob, s.course_id, c.name "
            "FROM students s LEFT JOIN courses c ON c.id = s.course_id WHERE s.id = ?",
            (student_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Student not found")

        allowed = teacher_allowed_course_ids(session)
        if allowed is not None and row[4] not in allowed:
            raise HTTPException(status_code=403, detail="Not assigned to this student's batch")

        roll, name, email, dob, _cid, batch = row
        if not email or "@" not in str(email):
            return {"success": False, "message": f"{name} has no email address on file"}
        if not _m.is_configured():
            return {"success": False,
                    "message": "Email is not configured. Set SMTP_USER / SMTP_PASSWORD in .env."}

        new_pw = default_student_password(dob)
        cur.execute(
            "UPDATE students SET password_hash = ?, must_change_password = 1 WHERE id = ?",
            (hash_password(new_pw), student_id),
        )
        attendance_system.conn.commit()

        background_tasks.add_task(send_welcome_emails, [(email, name, roll, new_pw, batch)])
        audit(session, "send_welcome", target=roll, details="password reset + login details emailed")
        return {"success": True,
                "message": f"Login details sent to {email} (password reset to their DOB)."}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.post("/api/students/add")
async def add_single_student(background_tasks: BackgroundTasks, data: dict = Body(...),
                             session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Add one student (pending face registration). Teachers limited to their batches."""
    try:
        student_id = (data.get("student_id") or "").strip()
        name = (data.get("name") or "").strip()
        email = (data.get("email") or "").strip()
        dob = (data.get("dob") or "").strip()
        course_id = data.get("course_id")

        if not student_id or not name or not email:
            return {"success": False, "message": "Roll number, name and email are required"}
        if not course_id:
            return {"success": False, "message": "Batch is required"}

        assert_course_allowed(session, course_id)

        cur = attendance_system.conn.cursor()
        if cur.execute("SELECT id FROM students WHERE student_id = ? OR email = ?",
                       (student_id, email)).fetchone():
            return {"success": False, "message": "A student with this roll number or email already exists"}

        plain_pw = default_student_password(dob)
        cur.execute('''
            INSERT INTO students
            (student_id, name, email, dob, course_id, password_hash, must_change_password, status)
            VALUES (?, ?, ?, ?, ?, ?, 1, 'pending_registration')
        ''', (student_id, name, email, dob or None, course_id, hash_password(plain_pw)))
        attendance_system.conn.commit()

        # Email their login details (background; no-op if SMTP unconfigured)
        if data.get("send_welcome", True):
            background_tasks.add_task(
                send_welcome_emails,
                [(email, name, student_id, plain_pw, _batch_name_for(course_id))],
            )
        return {"success": True, "message": f"Added {name} (pending face registration)"}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.post("/api/students/bulk-upload")
async def bulk_upload_students(background_tasks: BackgroundTasks, file: UploadFile = File(...),
                               session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Bulk upload student details from CSV (faces are registered later).

    CSV columns (header row required):
        student_id, name, email        -> required
        dob                            -> optional, becomes the default password (digits of DOB)
        batch                          -> optional, matched to a course/batch name (defaults to the default batch)
        joining_date                   -> optional
    Students are created with status 'pending_registration' and no face.
    """
    try:
        content = await file.read(MAX_REQUEST_BYTES + 1)
        if len(content) > MAX_REQUEST_BYTES:
            return {"success": False, "message": "File too large"}
        text = content.decode('utf-8-sig')  # tolerate a BOM from Excel
        reader = csv.DictReader(StringIO(text))

        if not reader.fieldnames:
            return {"success": False, "message": "CSV file is empty"}

        required_fields = {'student_id', 'name', 'email'}
        csv_fields = {f.strip().lower() for f in reader.fieldnames}
        if not required_fields.issubset(csv_fields):
            missing = required_fields - csv_fields
            return {"success": False, "message": f"Missing required columns: {', '.join(missing)}"}

        cursor = attendance_system.conn.cursor()

        # Build a name -> id map of batches for resolving the 'batch' column.
        allowed = teacher_allowed_course_ids(session)  # None = no limit
        # Only batches this caller may use: two institutes can both have a
        # "Batch A", and the other one's must never win the name lookup.
        batch_by_name = {
            r[1].strip().lower(): r[0]
            for r in cursor.execute("SELECT id, name FROM courses ORDER BY id").fetchall()
            if allowed is None or r[0] in allowed
        }
        # A row with no batch goes to the caller's first batch, not to
        # course 1, which may belong to another institute.
        default_course_id = 1 if allowed is None else (min(allowed) if allowed else None)

        def get(row, key):
            # case-insensitive column access
            for k, v in row.items():
                if k and k.strip().lower() == key:
                    return (v or '').strip()
            return ''

        added_count = 0
        skipped_count = 0
        errors = []
        welcome_queue = []   # (email, name, roll, plain_pw, batch) for welcome emails

        for row_num, row in enumerate(reader, start=2):
            try:
                student_id = get(row, 'student_id')
                name = get(row, 'name')
                email = get(row, 'email')
                dob = get(row, 'dob')
                joining_date = get(row, 'joining_date') or None
                batch_name = get(row, 'batch')

                if not student_id or not name or not email:
                    errors.append(f"Row {row_num}: Missing required fields (student_id, name, or email)")
                    skipped_count += 1
                    continue

                # Resolve batch
                if batch_name:
                    course_id = batch_by_name.get(batch_name.lower())
                    if not course_id:
                        errors.append(f"Row {row_num}: Unknown batch '{batch_name}'")
                        skipped_count += 1
                        continue
                else:
                    course_id = default_course_id

                # Teachers may only onboard into their assigned batches
                if allowed is not None and course_id not in allowed:
                    errors.append(f"Row {row_num}: Not assigned to batch '{batch_name or 'default'}'")
                    skipped_count += 1
                    continue

                # Duplicate check (student_id or email must be unique)
                cursor.execute(
                    'SELECT id FROM students WHERE student_id = ? OR email = ?',
                    (student_id, email),
                )
                if cursor.fetchone():
                    errors.append(f"Row {row_num}: Student ID '{student_id}' or email already exists")
                    skipped_count += 1
                    continue

                plain_pw = default_student_password(dob)
                cursor.execute('''
                    INSERT INTO students
                    (student_id, name, email, joining_date, dob, course_id,
                     password_hash, must_change_password, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'pending_registration')
                ''', (
                    student_id, name, email, joining_date, dob or None, course_id,
                    hash_password(plain_pw),
                ))
                added_count += 1
                welcome_queue.append((email, name, student_id, plain_pw,
                                      batch_name or _batch_name_for(course_id)))

            except Exception as e:
                errors.append(f"Row {row_num}: {str(e)}")
                skipped_count += 1

        attendance_system.conn.commit()

        # Email login details to the new students (background task)
        if welcome_queue:
            background_tasks.add_task(send_welcome_emails, welcome_queue)

        message = f"[OK] Added {added_count} student(s) (pending face registration)"
        if skipped_count > 0:
            message += f", [WARN] Skipped {skipped_count}"

        return {
            "success": True,
            "message": message,
            "added": added_count,
            "skipped": skipped_count,
            "errors": errors[:10],
        }

    except Exception as e:
        return {"success": False, "message": f"Failed to upload students: {str(e)}", "added": 0, "skipped": 0, "errors": []}

@app.get("/api/students/bulk-upload/template")
async def get_bulk_upload_template(session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Download CSV template for bulk student upload"""
    try:
        csv_content = (
            "student_id,name,email,dob,batch,joining_date\n"
            "250840325001,John Doe,john.doe@email.com,2001-05-14,PGCP-BDA,2026-08-01\n"
            "250840325002,Jane Smith,jane.smith@email.com,2002-11-02,PGCP-AI,2026-08-01\n"
            "250840325003,Alex Johnson,alex.johnson@email.com,2000-03-28,PGCP-BDA,2026-08-01"
        )
        return Response(
            content=csv_content,
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=student_template.csv"}
        )
    except Exception as e:
        return {"success": False, "message": f"Failed to generate template: {str(e)}"}


@app.get("/api/students/pending")
async def list_pending_students(session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Students onboarded via CSV who still need their face registered."""
    try:
        allowed = teacher_allowed_course_ids(session)  # None = admin (all)
        cur = attendance_system.conn.cursor()
        rows = cur.execute('''
            SELECT s.id, s.student_id, s.name, s.email, s.dob, s.course_id, c.name
            FROM students s LEFT JOIN courses c ON c.id = s.course_id
            WHERE s.status = 'pending_registration' AND s.face_encoding IS NULL
            ORDER BY c.name, s.name
        ''').fetchall()
        pending = []
        for r in rows:
            if allowed is not None and r[5] not in allowed:
                continue
            pending.append({
                "id": r[0], "student_id": r[1], "name": r[2], "email": r[3],
                "dob": r[4], "course_id": r[5], "batch": r[6] or "—",
            })
        return {"success": True, "pending": pending, "count": len(pending)}
    except Exception as e:
        return {"success": False, "message": str(e)}

@app.post("/api/logout")
async def logout(response: Response, session_token: str = Cookie(None, alias="session_token")):
    """Secure logout — destroys the server-side session and clears the cookie."""
    try:
        if session_token:
            SessionManager.destroy_session(session_token)
        SessionManager.cleanup_expired_sessions()

        # Clear the session cookie
        response.delete_cookie(
            key="session_token",
            httponly=True,
            secure=COOKIE_SECURE,
            samesite="lax"
        )
        
        return {
            "success": True,
            "message": "Logged out successfully",
            "redirect_url": "/login"
        }
        
    except Exception as e:
        # Even if there's an error, clear the cookie
        response.delete_cookie(key="session_token")
        return {
            "success": True,
            "message": "Logged out successfully", 
            "redirect_url": "/login"
        }


@app.get("/logout")
async def logout_redirect(session_token: str = Cookie(None, alias="session_token")):
    """GET logout route for direct access — destroys the session and redirects."""
    if session_token:
        SessionManager.destroy_session(session_token)
    resp = RedirectResponse(url="/login")
    resp.delete_cookie(key="session_token")
    return resp

@app.get("/api/session/status")
async def session_status(session: Optional[Dict[str, Any]] = Depends(get_current_session)):
    """Check session status with comprehensive user information"""
    if session:
        user_info = session["user_info"]
        return {
            "authenticated": True,
            "user_type": session["user_type"],
            "username": user_info.get("username", ""),
            "name": user_info.get("name", ""),
            "role": user_info.get("role", ""),
            "permissions": user_info.get("permissions", []),
            "login_time": user_info.get("login_time", ""),
            "expires_at": session["expires_at"].isoformat(),
            "last_activity": session["last_activity"].isoformat(),
            "active_sessions": SessionManager.get_active_sessions_count(),
            "session_valid": True
        }
    else:
        return {
            "authenticated": False,
            "session_valid": False,
            "message": "No active session",
            "redirect_required": True,
            "redirect_url": "/login"
        }



@app.post("/api/attendance/manual/session")
async def mark_manual_session_attendance_api(data: dict = Body(...), session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Mark one student present manually. Delegates to the bulk-mark path.

    There were two endpoints writing attendance by different routes, and they
    did not agree. This one called AttendanceSystem.mark_manual_session_
    attendance(), which writes ONLY to `slot_attendance` — so a teacher's
    manual mark never reached `attendance`, the table every report, analytic
    and export reads. The student stayed absent in every figure that matters.

    bulk-mark is the correct path: it checks the batch belongs to the caller,
    refuses Sundays and holidays, and writes `attendance`. Rather than keep two
    implementations in step, this is now a thin adapter onto that one.
    """
    try:
        student_id = data.get("student_id")
        the_date = (data.get("date") or "").strip()
        if not student_id or not the_date:
            return {"success": False, "message": "student_id and date are required"}

        row = attendance_system.conn.execute(
            "SELECT course_id FROM students WHERE id = ?", (student_id,)
        ).fetchone()
        if not row or row[0] is None:
            return {"success": False, "message": "Student not found, or not in a batch"}

        # The old API used 'full_day' for a whole-day mark and expanded it into
        # four slot rows. A whole-day mark is one row with no session_type —
        # which is also what reports._slot_credits() treats as a full day.
        slot = data.get("session_type") or None
        if slot in ("full_day", "whole_day", "all"):
            slot = None

        return await bulk_mark_attendance_api({
            "course_id": row[0],
            "date": the_date,
            "status": "present",
            "session_type": slot,
            "student_ids": [student_id],
            "reason": data.get("reason") or "",
            "default_reason": "Manual mark",
        }, session)
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


# ==================================================================
# Teacher portal + bulk attendance actions (Phase 5)
# ==================================================================

SESSION_SLOT_TYPES = ["morning_1", "morning_2", "afternoon_1", "afternoon_2"]


@app.get("/api/teacher/batch/{course_id}/students")
async def teacher_batch_students(course_id: int, date: Optional[str] = None,
                                 session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Students in a batch with their present-status for a given date (default today)."""
    try:
        assert_course_allowed(session, course_id)
        the_date = date or datetime.now(timezone).date().strftime("%Y-%m-%d")
        cur = attendance_system.conn.cursor()

        # Two queries, not one per student. This ran a SELECT against
        # `attendance` for every row in the batch, so a 60-student roster cost
        # 61 round trips and the teacher portal's main page paid it on every
        # visit.
        rows = cur.execute(
            "SELECT id, student_id, name, (face_encoding IS NOT NULL), email, dob "
            "FROM students WHERE course_id = ? "
            "AND status IN ('active','pending_registration') ORDER BY name",
            (course_id,),
        ).fetchall()

        marks_by_student = {}
        if rows:
            # Keyed on the student ids, not on course_id. The per-student query
            # this replaces matched on student_id and date alone, and an
            # attendance row can carry a NULL or stale course_id -- written
            # before that column was populated, or left behind by a batch
            # move. Narrowing by course_id here would have quietly turned
            # those students absent.
            ids = [r[0] for r in rows]
            marks = cur.execute(
                "SELECT student_id, session_type FROM attendance "
                "WHERE date = ? AND student_id IN (%s)"
                % ",".join("?" for _ in ids),
                tuple([the_date] + ids)
            ).fetchall()
            for sid, session_type in marks:
                marks_by_student.setdefault(sid, []).append(session_type)

        students = []
        for r in rows:
            # A student with a row but a NULL session_type is present without a
            # named slot -- a whole-day manual mark. Still present, so the
            # emptiness of the list must not stand in for absence.
            slots = marks_by_student.get(r[0])
            students.append({
                "id": r[0], "student_id": r[1], "name": r[2], "has_face": bool(r[3]),
                "email": r[4], "dob": r[5],
                "present": slots is not None,
                "sessions": [s for s in (slots or []) if s],
            })
        present_count = sum(1 for s in students if s["present"])
        return {
            "success": True, "date": the_date, "students": students,
            "summary": {
                "total": len(students), "present": present_count,
                "absent": len(students) - present_count,
                "rate": round(present_count / len(students) * 100, 1) if students else 0.0,
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.post("/api/attendance/bulk-mark")
async def bulk_mark_attendance_api(data: dict = Body(...),
                                   session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Bulk mark attendance for a batch.

    Body:
        course_id     (required) batch to act on
        date          (required) YYYY-MM-DD
        status        'present' | 'absent'   (default 'present')
        session_type  optional; a slot name, or null/omitted for the whole day
        student_ids   optional list; omitted/empty = all active students in the batch
        reason        optional note
    'present' inserts a manual attendance record (idempotent); 'absent' clears any
    existing records for that date (and session, if given).
    """
    try:
        course_id = data.get("course_id")
        the_date = (data.get("date") or "").strip()
        status = (data.get("status") or "present").strip().lower()
        session_type = data.get("session_type") or None
        student_ids = data.get("student_ids") or None
        given_reason = (data.get("reason") or "").strip()   # what the caller actually said
        reason = given_reason or data.get("default_reason") or "Bulk marked"

        if not course_id or not the_date:
            return {"success": False, "message": "course_id and date are required"}
        if status not in ("present", "absent"):
            return {"success": False, "message": "status must be 'present' or 'absent'"}
        if session_type and session_type not in SESSION_SLOT_TYPES:
            return {"success": False, "message": f"Unknown session '{session_type}'"}

        assert_course_allowed(session, course_id)

        try:
            day = date.fromisoformat(the_date)
        except ValueError:
            return {"success": False, "message": "date must be YYYY-MM-DD"}
        today = records.today_ist()
        if day > today:
            raise HTTPException(status_code=400, detail="Cannot mark attendance for a future date")
        if records.is_locked(attendance_system.conn.cursor(), course_id, day, today):
            if session.get("user_type") == "teacher":
                raise HTTPException(status_code=409,
                                    detail="This day is locked. Send a correction request.")
            if not given_reason:
                raise HTTPException(status_code=400,
                                    detail="A reason is required to change a locked day")

        # A teacher must not be able to mark a Sunday or a holiday present.
        # Clearing records ('absent') stays allowed — that is how you undo a
        # mistake, including one made before this rule existed.
        if status == "present":
            ok_day, why = working_days.check(attendance_system.conn, course_id, the_date)
            if not ok_day:
                return {"success": False, "message": why}

        cur = attendance_system.conn.cursor()

        # Resolve target students (validate they belong to this batch)
        if student_ids:
            placeholders = ",".join("?" * len(student_ids))
            rows = cur.execute(
                f"SELECT id FROM students WHERE course_id = ? AND id IN ({placeholders}) "
                f"AND status IN ('active','pending_registration')",
                [course_id, *student_ids],
            ).fetchall()
        else:
            rows = cur.execute(
                "SELECT id FROM students WHERE course_id = ? AND status IN ('active','pending_registration')",
                (course_id,),
            ).fetchall()
        target_ids = [r[0] for r in rows]
        if not target_ids:
            return {"success": False, "message": "No matching students in this batch"}

        changed = records.apply_marks(
            cur, course_id, the_date, session_type, target_ids, status, reason)
        affected = len(changed)

        attendance_system.conn.commit()
        scope = f"session '{session_type}'" if session_type else "the whole day"
        verb = "marked present" if status == "present" else "cleared"
        audit(session, "bulk_mark", target=f"{len(target_ids)} student(s)",
              details=(f"date={the_date} status={status} session={session_type or 'whole day'} "
                       f"affected={affected} students={target_ids}"),
              course_id=course_id)
        return {
            "success": True,
            "message": f"{verb.title()} for {len(target_ids)} student(s) on {the_date} ({scope}).",
            "affected": affected,
            "students": len(target_ids),
        }
    except HTTPException:
        raise
    except Exception as e:
        attendance_system.conn.rollback()
        return {"success": False, "message": str(e)}


# ==================================================================
# Grievances (attendance disputes) — Phase 9
# ==================================================================

GRIEVANCE_WINDOW_DAYS = 30


@app.post("/api/student/grievance")
async def raise_grievance(data: dict = Body(...), session: Dict[str, Any] = Depends(require_student)):
    """A student disputes being marked absent for a date/session (last 30 days)."""
    try:
        info = session.get("user_info", {})
        sid = info.get("id")
        the_date = (data.get("date") or "").strip()
        session_type = data.get("session_type") or None
        reason = (data.get("reason") or "").strip()

        if not the_date or not reason:
            return {"success": False, "message": "Date and reason are required"}
        if session_type and session_type not in SESSION_SLOT_TYPES:
            return {"success": False, "message": "Invalid session"}

        try:
            d = datetime.strptime(the_date, "%Y-%m-%d").date()
        except ValueError:
            return {"success": False, "message": "Invalid date"}
        today = date.today()
        if d > today:
            return {"success": False, "message": "Cannot dispute a future date"}
        if (today - d).days > GRIEVANCE_WINDOW_DAYS:
            return {"success": False, "message": f"You can only dispute the last {GRIEVANCE_WINDOW_DAYS} days"}

        # Nothing to dispute on a day nobody could have attended.
        ok_day, why = working_days.check(
            attendance_system.conn, info.get("course_id"), d)
        if not ok_day:
            return {"success": False,
                    "message": f"{why.split('—')[0].strip()}, so there is no attendance to dispute."}

        cur = attendance_system.conn.cursor()
        # Block a duplicate pending grievance for the same date/session
        dup = cur.execute(
            "SELECT 1 FROM grievances WHERE student_id = ? AND date = ? AND "
            "IFNULL(session_type,'') = IFNULL(?, '') AND status = 'pending'",
            (sid, the_date, session_type),
        ).fetchone()
        if dup:
            return {"success": False, "message": "You already have a pending request for this date/session"}

        cur.execute(
            "INSERT INTO grievances (student_id, course_id, date, session_type, reason, status) "
            "VALUES (?, ?, ?, ?, ?, 'pending')",
            (sid, info.get("course_id"), the_date, session_type, reason),
        )
        attendance_system.conn.commit()
        return {"success": True, "message": "Your request has been submitted for review"}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/student/grievances")
async def my_grievances(session: Dict[str, Any] = Depends(require_student)):
    """A student's own grievance history."""
    try:
        sid = session.get("user_info", {}).get("id")
        rows = attendance_system.conn.execute(
            "SELECT id, date, session_type, reason, status, created_at, review_note "
            "FROM grievances WHERE student_id = ? ORDER BY created_at DESC",
            (sid,),
        ).fetchall()
        return {"success": True, "grievances": [{
            "id": r[0], "date": r[1], "day_name": working_days.day_name(r[1]),
            "session_type": r[2] or "Whole day", "reason": r[3],
            "status": r[4], "created_at": r[5], "review_note": r[6],
        } for r in rows]}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/teacher/grievances")
async def teacher_grievances(status: str = "pending",
                             session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Grievances for the teacher's assigned batches (default: pending)."""
    try:
        allowed = teacher_allowed_course_ids(session)  # None = admin (all)
        rows = attendance_system.conn.execute(
            "SELECT g.id, g.student_id, s.student_id, s.name, g.course_id, c.name, "
            "g.date, g.session_type, g.reason, g.status, g.created_at "
            "FROM grievances g JOIN students s ON s.id = g.student_id "
            "LEFT JOIN courses c ON c.id = g.course_id "
            "WHERE g.status = ? ORDER BY g.created_at DESC",
            (status,),
        ).fetchall()
        out = []
        for r in rows:
            if allowed is not None and r[4] not in allowed:
                continue
            # Day name is computed here rather than in the browser so the
            # teacher sees the same weekday the server will act on.
            _ok, _why = working_days.check(attendance_system.conn, r[4], r[6])
            out.append({
                "id": r[0], "student_db_id": r[1], "roll_no": r[2], "student_name": r[3],
                "course_id": r[4], "batch": r[5] or "—", "date": r[6],
                "day_name": working_days.day_name(r[6]),
                "is_working_day": _ok, "non_working_reason": _why,
                "session_type": r[7] or "Whole day", "reason": r[8], "status": r[9], "created_at": r[10],
            })
        return {"success": True, "grievances": out, "count": len(out)}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.post("/api/teacher/grievances/action")
async def act_on_grievances(data: dict = Body(...),
                            session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Approve (marks present) or reject grievances — single or in bulk."""
    try:
        ids = data.get("ids") or []
        action = (data.get("action") or "").strip().lower()
        note = (data.get("note") or "").strip() or None
        if not ids or action not in ("approve", "reject"):
            return {"success": False, "message": "Provide ids and action ('approve' or 'reject')"}

        allowed = teacher_allowed_course_ids(session)
        reviewer = session.get("user_info", {}).get("id")
        new_status = "approved" if action == "approve" else "rejected"
        cur = attendance_system.conn.cursor()
        processed = 0
        marked = 0
        blocked = []        # requests naming a Sunday/holiday, left pending
        marked_ids = []
        corrections = []    # (grievance id, correction id, student id)
        sent = 0            # locked days, forwarded to the admin as corrections

        for gid in ids:
            row = cur.execute(
                "SELECT student_id, course_id, date, session_type, status, reason FROM grievances WHERE id = ?",
                (gid,),
            ).fetchone()
            if not row or row[4] != "pending":
                continue
            student_db_id, course_id, the_date, session_type, _, greason = row
            if allowed is not None and course_id not in allowed:
                continue  # not this teacher's batch

            # On approve, mark the student present (idempotent) for that date/session
            if action == "approve":
                # Approving is a marking action, so the same rule applies. A
                # grievance raised before this rule existed could still name a
                # Sunday; approving it would create attendance nothing counts.
                ok_day, why = working_days.check(
                    attendance_system.conn, course_id, the_date)
                if not ok_day:
                    blocked.append({"id": gid, "reason": why})
                    continue
                locked = records.is_locked(cur, course_id, date.fromisoformat(str(the_date)[:10]),
                                           records.today_ist())
                # Admins may edit a locked day directly (audited below); only a
                # teacher needs an admin's decision, via a correction.
                if locked and session.get("user_type") == "teacher":
                    # Locked day: the admin decides. The grievance stays pending
                    # until that correction is resolved.
                    cid = records.create_correction(
                        cur, course_id, the_date, session_type, [student_db_id],
                        "present", greason or "Grievance approved", reviewer, gid)
                    cur.execute("UPDATE grievances SET review_note = ? WHERE id = ?",
                                (f"Sent to admin as correction #{cid}", gid))
                    sent += 1
                    corrections.append((gid, cid, student_db_id))
                    continue
                if session_type:
                    exists = cur.execute(
                        "SELECT 1 FROM attendance WHERE student_id = ? AND date = ? AND session_type = ?",
                        (student_db_id, the_date, session_type),
                    ).fetchone()
                else:
                    exists = cur.execute(
                        "SELECT 1 FROM attendance WHERE student_id = ? AND date = ?",
                        (student_db_id, the_date),
                    ).fetchone()
                if not exists:
                    subject_id = timetable.subject_for_slot(
                        attendance_system.conn, course_id, the_date, session_type)
                    cur.execute(
                        "INSERT INTO attendance (student_id, date, time_in, status, is_manual, "
                        "manual_reason, session_type, course_id, subject_id) "
                        "VALUES (?, ?, ?, 'present', 1, ?, ?, ?, ?)",
                        (student_db_id, the_date,
                         datetime.now(timezone).strftime("%H:%M:%S"),
                         (greason or "Grievance approved") if locked else "Grievance approved",
                         session_type, course_id, subject_id),
                    )
                    marked += 1
                    marked_ids.append(student_db_id)

            cur.execute(
                "UPDATE grievances SET status = ?, reviewed_by = ?, reviewed_at = CURRENT_TIMESTAMP, "
                "review_note = ? WHERE id = ?",
                (new_status, reviewer, note, gid),
            )
            processed += 1

        attendance_system.conn.commit()
        audit(session, "grievance_action", target=f"{processed} request(s)",
              details=(f"action={action} marked_present={marked} students={marked_ids} "
                      f"corrections={[{'correction': c, 'grievance': g, 'student': st} for g, c, st in corrections]}"))
        msg = f"{new_status.title()} {processed} request(s)"
        if action == "approve":
            msg += f" — {marked} student(s) marked present"
        if sent:
            msg += f". {sent} on a locked day went to the admin as a correction request"
        if blocked:
            msg += (f". {len(blocked)} skipped: "
                    + "; ".join(b["reason"] for b in blocked[:3])
                    + ("…" if len(blocked) > 3 else ""))
        return {"success": True, "message": msg, "processed": processed,
                "marked": marked, "blocked": blocked}
    except Exception as e:
        attendance_system.conn.rollback()
        return {"success": False, "message": str(e)}


@app.post("/api/corrections")
async def create_correction_api(data: dict = Body(...),
                                session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Ask an admin to change attendance on a locked day."""
    course_id = data.get("course_id")
    reason = (data.get("reason") or "").strip()
    status = (data.get("status") or "").strip().lower()
    session_type = data.get("session_type") or None
    if not course_id:
        raise HTTPException(status_code=400, detail="course_id is required")
    assert_course_allowed(session, course_id)
    try:
        day = date.fromisoformat((data.get("date") or "").strip())
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    if status not in ("present", "absent"):
        raise HTTPException(status_code=400, detail="status must be 'present' or 'absent'")
    if session_type and session_type not in SESSION_SLOT_TYPES:
        raise HTTPException(status_code=400, detail=f"Unknown session '{session_type}'")
    if not reason:
        raise HTTPException(status_code=400, detail="A reason is required")
    cur = attendance_system.conn.cursor()
    if not records.is_locked(cur, course_id, day, records.today_ist()):
        raise HTTPException(status_code=400,
                            detail="This day is not locked; mark attendance directly")
    wanted = [int(x) for x in (data.get("student_ids") or [])]
    ok = []
    if wanted:
        marks = ",".join("?" * len(wanted))
        ok = [r[0] for r in cur.execute(
            f"SELECT id FROM students WHERE course_id = ? AND id IN ({marks})",
            [course_id, *wanted]).fetchall()]
    if not ok:
        raise HTTPException(status_code=400, detail="No matching students in this batch")
    cid = records.create_correction(cur, course_id, day.isoformat(), session_type, ok,
                                    status, reason, session.get("user_info", {}).get("id"))
    attendance_system.conn.commit()
    audit(session, "correction_request", target=f"correction #{cid}", course_id=course_id,
          details=f"date={day} status={status} session={session_type or 'whole day'} students={ok}")
    return {"id": cid}


@app.get("/api/corrections")
async def list_corrections_api(status: str = "pending",
                               session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Teacher: own requests. Admin: their institute's. Superadmin: all."""
    conn = attendance_system.conn
    allowed = teacher_allowed_course_ids(session)
    is_teacher = session.get("user_type") == "teacher"
    me = session.get("user_info", {}).get("id")
    out = []
    for r in conn.execute(
            "SELECT r.id, r.course_id, c.name, r.date, r.session_type, r.student_ids, "
            "r.status_to, r.reason, r.requested_by, r.grievance_id, r.created_at "
            "FROM correction_requests r LEFT JOIN courses c ON c.id = r.course_id "
            "WHERE r.status = ? ORDER BY r.created_at DESC", (status,)).fetchall():
        if (allowed is not None and r[1] not in allowed) or (is_teacher and r[8] != me):
            continue
        ids = json.loads(r[5] or "[]")
        marks = ",".join("?" * len(ids))
        students = [x[0] for x in conn.execute(
            f"SELECT name FROM students WHERE id IN ({marks})", ids).fetchall()] if ids else []
        out.append({"id": r[0], "course_id": r[1], "batch": r[2] or "—", "date": r[3],
                    "session_type": r[4], "students": students, "status_to": r[6],
                    "reason": r[7], "requested_by": r[8], "grievance_id": r[9],
                    "created_at": r[10]})
    return {"success": True, "corrections": out, "count": len(out),
            "can_act": not is_teacher}


@app.post("/api/corrections/{correction_id}/action")
async def correction_action_api(correction_id: int, data: dict = Body(...),
                                session: Dict[str, Any] = Depends(require_admin_access)):
    """Approve (applies the marks) or reject a correction request."""
    action = (data.get("action") or "").strip().lower()
    note = (data.get("note") or "").strip() or None
    if action not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="action must be 'approve' or 'reject'")
    conn = attendance_system.conn
    cur = conn.cursor()
    row = cur.execute(
        "SELECT course_id, date, session_type, student_ids, status_to, reason, requested_by, "
        "grievance_id, status FROM correction_requests WHERE id = ?", (correction_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Correction not found")
    course_id, day, session_type, ids, status_to, reason, requested_by, gid, status = row
    assert_course_allowed(session, course_id)
    me = session.get("user_info", {}).get("id")
    if requested_by == me:
        raise HTTPException(status_code=403, detail="You cannot decide your own request")
    if status != "pending":
        raise HTTPException(status_code=409, detail="Already decided")
    new_status = "approved" if action == "approve" else "rejected"
    student_ids = json.loads(ids)
    try:
        changed = []
        if action == "approve":
            changed = records.apply_marks(cur, course_id, day, session_type, student_ids,
                                          status_to, reason)
        cur.execute("UPDATE correction_requests SET status = ?, reviewed_by = ?, "
                    "reviewed_at = CURRENT_TIMESTAMP, review_note = ? WHERE id = ?",
                    (new_status, me, note, correction_id))
        if gid:
            cur.execute("UPDATE grievances SET status = ?, reviewed_by = ?, "
                        "reviewed_at = CURRENT_TIMESTAMP, review_note = ? WHERE id = ?",
                        (new_status, me, note, gid))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    audit(session, "correction_action", target=f"correction #{correction_id}",
          course_id=course_id,
          details=f"correction={correction_id} action={action} students={student_ids} "
                  f"changed={changed}")
    return {"success": True, "status": new_status, "changed": len(changed)}


@app.post("/api/terminal/manual-request")
async def terminal_manual_request(data: dict = Body(...),
                                  session: Dict[str, Any] = Depends(require_terminal)):
    """Fallback for a student the terminal camera cannot recognise.

    Deliberately does NOT mark anyone present: it files a pending grievance
    that a teacher must approve. Anyone standing at the kiosk can type any
    roll number, so a human has to be in the loop — but the student is no
    longer stuck when the camera fails.
    """
    try:
        roll = (data.get("roll_no") or "").strip()
        reason = (data.get("reason") or "").strip() or "Camera could not recognise me at the terminal"
        if not roll:
            return {"success": False, "message": "Enter your roll number"}

        # A combined terminal serves several batches, so resolve the roll
        # against all of them - and read the batch back off the student rather
        # than assuming the terminal's first one.
        tcids = terminal_course_ids(session)
        if not tcids:
            return {"success": False, "message": "This terminal has no batch assigned"}
        marks = ",".join("?" for _ in tcids)

        cur = attendance_system.conn.cursor()
        row = cur.execute(
            f"SELECT id, name, course_id FROM students WHERE student_id = ? "
            f"AND course_id IN ({marks}) AND status IN ('active','pending_registration')",
            (roll, *tcids),
        ).fetchone()
        if not row:
            # Same message either way — the kiosk is a public surface, so it
            # must not confirm which roll numbers exist.
            return {"success": False,
                    "message": "No student with that roll number in this batch"}
        student_db_id, student_name, course_id = row[0], row[1], row[2]

        today = date.today().strftime("%Y-%m-%d")
        ok_day, why = working_days.check(attendance_system.conn, course_id, today)
        if not ok_day:
            return {"success": False, "message": why}

        already = cur.execute(
            "SELECT 1 FROM attendance WHERE student_id = ? AND date = ?",
            (student_db_id, today),
        ).fetchone()
        if already:
            return {"success": True, "already": True,
                    "message": f"{student_name}, you are already marked present today."}

        dup = cur.execute(
            "SELECT 1 FROM grievances WHERE student_id = ? AND date = ? AND status = 'pending'",
            (student_db_id, today),
        ).fetchone()
        if dup:
            return {"success": True, "already": True,
                    "message": f"{student_name}, your request for today is already awaiting approval."}

        cur.execute(
            "INSERT INTO grievances (student_id, course_id, date, session_type, reason, status) "
            "VALUES (?, ?, ?, NULL, ?, 'pending')",
            (student_db_id, course_id, today, reason),
        )
        attendance_system.conn.commit()
        audit(session, "terminal_manual_request", target=f"student:{roll}",
              details=f"course_id={course_id}")
        return {"success": True,
                "message": f"Thanks {student_name.split()[0]} — sent to your teacher for approval."}
    except Exception as e:
        return {"success": False, "message": str(e)}


# ---------------------------------------------------------------------------
# Biometric consent (India DPDP Act 2023)
#
# Face encodings are biometric personal data. The Act requires consent that is
# free, informed and specific, a record of it, and a way to withdraw. Bump
# CONSENT_POLICY_VERSION whenever the privacy notice changes materially —
# students are then asked again rather than silently carried over.
# ---------------------------------------------------------------------------
CONSENT_POLICY_VERSION = os.getenv("CONSENT_POLICY_VERSION", "1.0")
CONSENT_PURPOSE = "biometric_attendance"


def consent_state(student_db_id: int):
    """(has_valid_consent, latest_record_or_None) for the current policy version."""
    try:
        row = attendance_system.conn.execute(
            "SELECT id, policy_version, granted, granted_at, withdrawn_at "
            "FROM consent_records WHERE student_id = ? AND purpose = ? "
            "ORDER BY id DESC LIMIT 1",
            (student_db_id, CONSENT_PURPOSE),
        ).fetchone()
    except Exception:
        return True, None       # pre-migration database: don't lock anyone out
    if not row:
        return False, None
    record = {"id": row[0], "policy_version": row[1], "granted": bool(row[2]),
              "granted_at": row[3], "withdrawn_at": row[4]}
    valid = record["granted"] and record["policy_version"] == CONSENT_POLICY_VERSION
    return valid, record


@app.get("/api/student/consent")
async def get_consent(session: Dict[str, Any] = Depends(require_student)):
    """Whether this student has consented to biometric processing."""
    try:
        sid = session.get("user_info", {}).get("id")
        valid, record = consent_state(sid)
        return {"success": True, "consented": valid,
                "policy_version": CONSENT_POLICY_VERSION, "record": record}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.post("/api/student/consent")
async def set_consent(request: Request, data: dict = Body(...),
                      session: Dict[str, Any] = Depends(require_student)):
    """Grant or withdraw consent for face-based attendance.

    Withdrawal is not merely a flag: it deletes the stored face encoding, which
    is what actually stops the processing. Attendance history is retained — it
    is an academic record, not biometric data.
    """
    try:
        info = session.get("user_info", {})
        sid = info.get("id")
        granted = bool(data.get("granted"))

        cur = attendance_system.conn.cursor()
        cur.execute(
            "INSERT INTO consent_records (student_id, purpose, policy_version, granted, "
            "granted_at, withdrawn_at, ip_address, user_agent) "
            "VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, ?, ?, ?)",
            (sid, CONSENT_PURPOSE, CONSENT_POLICY_VERSION, 1 if granted else 0,
             None if granted else datetime.now().isoformat(),
             (request.client.host if request.client else None),
             request.headers.get("user-agent", "")[:300]),
        )

        message = "Consent recorded. Thank you."
        if not granted:
            cur.execute(
                "UPDATE students SET face_encoding = NULL, photo_count = 0 WHERE id = ?", (sid,))
            try:
                cur.execute("DELETE FROM face_encodings WHERE student_id = ?", (sid,))
            except Exception:
                pass
            message = ("Consent withdrawn. Your face data has been deleted and you will "
                       "no longer be recognised by the camera — your teacher will mark you "
                       "manually. Your attendance history is unchanged.")
        attendance_system.conn.commit()

        if not granted:
            # Drop the encoding from the in-memory match set too, otherwise the
            # camera keeps recognising them until the next restart.
            try:
                attendance_system.load_student_faces()
            except Exception:
                pass    # the encoding is already gone from the database

        audit(session, "consent_change", target=f"student:{sid}",
              details=f"granted={granted} version={CONSENT_POLICY_VERSION}")
        return {"success": True, "consented": granted, "message": message}
    except Exception as e:
        attendance_system.conn.rollback()
        return {"success": False, "message": str(e)}


@app.get("/api/admin/consent-status")
async def consent_status_report(course_id: Optional[int] = None,
                                session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Who has and has not consented — the record you need if anyone asks.

    The dashboard's consent card reads the totals from /api/admin/overview;
    this is its drill-down, because "4 have not responded" is only actionable
    once you know which four.

    Scoped by institute as well as by batch. It filtered on
    teacher_allowed_course_ids() alone, which returns None for an admin
    meaning "every batch" — so the whole filter was skipped and one customer's
    admin got a roll-by-roll consent register for every other customer. The
    same shape of bug as update_student, and for the same reason.
    """
    try:
        allowed = teacher_allowed_course_ids(session)
        sql = ("SELECT s.id, s.student_id, s.name, s.course_id, c.name, "
               "       (SELECT granted FROM consent_records r WHERE r.student_id = s.id "
               "        AND r.purpose = ? AND r.policy_version = ? ORDER BY r.id DESC LIMIT 1), "
               "       (SELECT granted_at FROM consent_records r WHERE r.student_id = s.id "
               "        AND r.purpose = ? AND r.policy_version = ? ORDER BY r.id DESC LIMIT 1), "
               "       (s.face_encoding IS NOT NULL) "
               "FROM students s LEFT JOIN courses c ON c.id = s.course_id "
               "WHERE s.status IN ('active','pending_registration')")
        params = [CONSENT_PURPOSE, CONSENT_POLICY_VERSION,
                  CONSENT_PURPOSE, CONSENT_POLICY_VERSION]
        scope_sql, scope_params = tenancy.student_filter(
            attendance_system.conn, session, "s.course_id")
        sql += scope_sql
        params.extend(scope_params)
        if course_id:
            assert_course_allowed(session, course_id)
            sql += " AND s.course_id = ?"
            params.append(course_id)
        sql += " ORDER BY s.name"

        rows = attendance_system.conn.execute(sql, params).fetchall()
        out, granted_n = [], 0
        for r in rows:
            if allowed is not None and r[3] not in allowed:
                continue
            ok = bool(r[5])
            granted_n += 1 if ok else 0
            out.append({"student_db_id": r[0], "roll_no": r[1], "name": r[2],
                        "batch": r[4] or "—", "consented": ok,
                        "granted_at": r[6], "has_face_data": bool(r[7])})
        return {"success": True, "policy_version": CONSENT_POLICY_VERSION,
                "students": out, "total": len(out), "consented": granted_n,
                "pending": len(out) - granted_n}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/privacy", response_class=HTMLResponse)
async def privacy_notice(request: Request):
    """The privacy notice students consent to. Public by necessity — it has to
    be readable before signing in."""
    return templates.TemplateResponse("privacy.html", {
        "request": request, "policy_version": CONSENT_POLICY_VERSION,
        "retention_days": int(os.getenv("BIOMETRIC_RETENTION_DAYS", "90") or 90),
    })


# ---------------------------------------------------------------------------
# Subjects / modules and the weekly timetable
# ---------------------------------------------------------------------------

@app.get("/api/courses/{course_id}/subjects")
async def list_subjects_api(course_id: int,
                            session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Modules within a batch."""
    try:
        assert_course_allowed(session, course_id)
        return {"success": True,
                "subjects": timetable.list_subjects(attendance_system.conn, course_id,
                                                    active_only=False)}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.post("/api/courses/{course_id}/subjects")
async def create_subject(course_id: int, data: dict = Body(...),
                         session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Add a module to a batch."""
    try:
        assert_course_allowed(session, course_id)
        name = (data.get("name") or "").strip()
        if not name:
            return {"success": False, "message": "Subject name is required"}
        try:
            min_att = float(data.get("min_attendance") or 75)
        except (TypeError, ValueError):
            min_att = 75.0
        cur = attendance_system.conn.cursor()
        cur.execute(
            "INSERT INTO subjects (course_id, name, code, min_attendance, start_date, end_date) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (course_id, name, (data.get("code") or "").strip() or None, min_att,
             (data.get("start_date") or None), (data.get("end_date") or None)),
        )
        attendance_system.conn.commit()
        audit(session, "subject_create", target=name, course_id=course_id)
        return {"success": True, "message": f"Subject '{name}' added", "id": cur.lastrowid}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.put("/api/subjects/{subject_id}")
async def update_subject(subject_id: int, data: dict = Body(...),
                         session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Rename a module, change its code, minimum, dates or active flag."""
    try:
        row = attendance_system.conn.execute(
            "SELECT course_id FROM subjects WHERE id = ?", (subject_id,)
        ).fetchone()
        if not row:
            return {"success": False, "message": "Subject not found"}
        assert_course_allowed(session, row[0])

        fields, params = [], []
        for key, col in (("name", "name"), ("code", "code"),
                         ("start_date", "start_date"), ("end_date", "end_date")):
            if key in data:
                fields.append(f"{col} = ?")
                params.append((data.get(key) or None))
        if "min_attendance" in data:
            try:
                fields.append("min_attendance = ?")
                params.append(float(data.get("min_attendance") or 75))
            except (TypeError, ValueError):
                fields.pop()
        if "is_active" in data:
            fields.append("is_active = ?")
            params.append(1 if data.get("is_active") else 0)
        if not fields:
            return {"success": False, "message": "Nothing to update"}

        params.append(subject_id)
        attendance_system.conn.execute(
            f"UPDATE subjects SET {', '.join(fields)} WHERE id = ?", params)
        attendance_system.conn.commit()
        audit(session, "subject_update", target=f"subject:{subject_id}", course_id=row[0])
        return {"success": True, "message": "Subject updated"}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.delete("/api/subjects/{subject_id}")
async def delete_subject(subject_id: int,
                         session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Deactivate a module.

    Never a hard delete: attendance rows point at subject_id, and removing the
    row would orphan that history.
    """
    try:
        row = attendance_system.conn.execute(
            "SELECT course_id, name FROM subjects WHERE id = ?", (subject_id,)
        ).fetchone()
        if not row:
            return {"success": False, "message": "Subject not found"}
        assert_course_allowed(session, row[0])
        attendance_system.conn.execute(
            "UPDATE subjects SET is_active = 0 WHERE id = ?", (subject_id,))
        attendance_system.conn.execute(
            "UPDATE timetable SET subject_id = NULL WHERE subject_id = ?", (subject_id,))
        attendance_system.conn.commit()
        audit(session, "subject_delete", target=row[1], course_id=row[0])
        return {"success": True, "message": f"'{row[1]}' deactivated and removed from the timetable"}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/courses/{course_id}/timetable")
async def get_timetable_api(course_id: int,
                            session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """The weekly grid for a batch."""
    try:
        assert_course_allowed(session, course_id)
        return {"success": True,
                "grid": timetable.get_grid(attendance_system.conn, course_id),
                "slots": [{"session_type": s, "label": timetable.SLOT_LABELS[s]}
                          for s in timetable.SLOTS],
                "subjects": timetable.list_subjects(attendance_system.conn, course_id)}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.put("/api/courses/{course_id}/timetable")
async def set_timetable_api(course_id: int, data: dict = Body(...),
                            session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Replace the weekly grid for a batch."""
    try:
        assert_course_allowed(session, course_id)
        n = timetable.set_grid(attendance_system.conn, course_id, data.get("entries") or [])
        audit(session, "timetable_update", target=f"course:{course_id}",
              details=f"{n} slot(s) set", course_id=course_id)
        return {"success": True, "message": f"Timetable saved ({n} slots assigned)"}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/student/timetable")
async def student_timetable(session: Dict[str, Any] = Depends(require_student)):
    """A student's own weekly schedule — they previously had no way to see
    their slot times at all."""
    try:
        info = session.get("user_info", {})
        course_id = info.get("course_id")
        if not course_id:
            return {"success": True, "grid": [], "slot_times": {},
                    "message": "You are not assigned to a batch yet"}

        # slot start/end times come from the batch's session_configs
        slot_times = {}
        try:
            for cfg in attendance_manager.get_session_configs(course_id) or []:
                slot_times[cfg.get("session_type")] = {
                    "start": str(cfg.get("start_time"))[:5],
                    "end": str(cfg.get("end_time"))[:5],
                    "is_active": bool(cfg.get("is_active", True)),
                }
        except Exception:
            slot_times = {}

        return {"success": True,
                "grid": timetable.get_grid(attendance_system.conn, course_id),
                "slot_times": slot_times,
                "subjects": timetable.list_subjects(attendance_system.conn, course_id)}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/student/schedule")
async def student_schedule(session: Dict[str, Any] = Depends(require_student)):
    """The published academic calendar for the student's batch."""
    try:
        info = session.get("user_info", {})
        course_id = info.get("course_id")
        if not course_id:
            return {"success": True, "items": [], "holidays": []}

        holidays = attendance_system.conn.execute(
            "SELECT date, name FROM holidays WHERE course_id IS NULL OR course_id = ? "
            "ORDER BY date", (course_id,)
        ).fetchall()
        return {
            "success": True,
            "batch": info.get("batch"),
            "items": timetable.course_calendar(attendance_system.conn, course_id),
            "holidays": [{"date": str(h[0])[:10], "name": h[1],
                          "day_name": working_days.day_name(h[0])} for h in holidays],
        }
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/courses/{course_id}/schedule")
async def course_schedule(course_id: int,
                          session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """The published academic calendar for a batch (staff view)."""
    try:
        assert_course_allowed(session, course_id)
        holidays = attendance_system.conn.execute(
            "SELECT date, name FROM holidays WHERE course_id IS NULL OR course_id = ? "
            "ORDER BY date", (course_id,)
        ).fetchall()
        return {
            "success": True,
            "items": timetable.course_calendar(attendance_system.conn, course_id),
            "holidays": [{"date": str(h[0])[:10], "name": h[1],
                          "day_name": working_days.day_name(h[0])} for h in holidays],
        }
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


EVENT_KINDS = ["event", "exam", "revision", "interview", "placement",
               "induction", "activity", "holiday"]


@app.post("/api/courses/{course_id}/events")
async def create_event(course_id: int, data: dict = Body(...),
                       session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Add a calendar entry for a batch.

    Visible only to that batch's students — every calendar read is scoped by
    course_id. A 'holiday' kind writes to the holidays table instead, because
    that is what excludes the day from attendance.
    """
    try:
        assert_course_allowed(session, course_id)
        title = (data.get("title") or "").strip()
        kind = (data.get("kind") or "event").strip().lower()
        start = working_days.as_date(data.get("start_date"))
        end = working_days.as_date(data.get("end_date")) or start

        if not title:
            return {"success": False, "message": "Title is required"}
        if not start:
            return {"success": False, "message": "A valid start date is required"}
        if end < start:
            return {"success": False, "message": "End date cannot be before the start date"}
        if kind not in EVENT_KINDS:
            return {"success": False, "message": f"Unknown kind '{kind}'"}

        cur = attendance_system.conn.cursor()

        if kind == "holiday":
            # Holidays are a different thing: they stop attendance being marked.
            n, d = 0, start
            while d <= end:
                ds = d.strftime("%Y-%m-%d")
                exists = cur.execute(
                    "SELECT id FROM holidays WHERE date = ? AND "
                    "(course_id = ? OR course_id IS NULL)", (ds, course_id)).fetchone()
                if exists:
                    cur.execute("UPDATE holidays SET name = ? WHERE id = ?", (title, exists[0]))
                else:
                    cur.execute(
                        "INSERT INTO holidays (date, name, type, course_id) "
                        "VALUES (?, ?, 'holiday', ?)", (ds, title, course_id))
                n += 1
                d += timedelta(days=1)
            attendance_system.conn.commit()
            audit(session, "holiday_add", target=title, course_id=course_id)
            return {"success": True,
                    "message": f"'{title}' added as a holiday ({n} day(s)). "
                               f"Attendance cannot be marked on those days."}

        dup = cur.execute(
            "SELECT id FROM academic_events WHERE course_id = ? AND title = ? AND start_date = ?",
            (course_id, title, start.strftime("%Y-%m-%d"))).fetchone()
        if dup:
            return {"success": False,
                    "message": "That entry already exists on that date"}

        cur.execute(
            "INSERT INTO academic_events (course_id, title, kind, start_date, end_date, "
            "notes, coordinator) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (course_id, title, kind, start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"),
             (data.get("notes") or "").strip() or None,
             (data.get("coordinator") or "").strip() or None))
        attendance_system.conn.commit()
        audit(session, "event_add", target=title, course_id=course_id)

        # Sunday events are normal here (mock interviews, picnics), so this is
        # information rather than a warning.
        note = ""
        if start.weekday() == 6:
            note = " (note: that is a Sunday)"
        return {"success": True, "message": f"'{title}' added to the calendar{note}",
                "id": cur.lastrowid}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.delete("/api/events/{event_id}")
async def delete_event(event_id: int,
                       session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Remove a calendar entry."""
    try:
        row = attendance_system.conn.execute(
            "SELECT course_id, title FROM academic_events WHERE id = ?", (event_id,)
        ).fetchone()
        if not row:
            return {"success": False, "message": "Entry not found"}
        assert_course_allowed(session, row[0])
        attendance_system.conn.execute(
            "DELETE FROM academic_events WHERE id = ?", (event_id,))
        attendance_system.conn.commit()
        audit(session, "event_delete", target=row[1], course_id=row[0])
        return {"success": True, "message": f"'{row[1]}' removed"}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/student/subjects")
async def student_subject_attendance(session: Dict[str, Any] = Depends(require_student)):
    """Per-module attendance for the logged-in student."""
    try:
        info = session.get("user_info", {})
        return {"success": True,
                "subjects": timetable.subject_attendance(
                    attendance_system.conn, info.get("course_id"), info.get("id"))}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/teacher/batch/{course_id}/subject-analytics")
async def batch_subject_analytics(course_id: int,
                                  session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Batch-wide per-module attendance."""
    try:
        assert_course_allowed(session, course_id)
        return {"success": True,
                "subjects": timetable.subject_attendance(attendance_system.conn, course_id)}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


# ---------------------------------------------------------------------------
# Planned absences (leave requests)
#
# Grievances dispute days already past. These cover days not yet reached, so
# an approved absence is excused rather than counted against the student —
# see reports._approved_leave_dates, which drops approved days from the
# denominator instead of marking anyone present.
# ---------------------------------------------------------------------------
LEAVE_MAX_DAYS = int(os.getenv("LEAVE_MAX_DAYS", "30") or 30)


def _parse_date(value):
    try:
        return datetime.strptime((value or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


@app.post("/api/student/leave")
async def request_leave(data: dict = Body(...), session: Dict[str, Any] = Depends(require_student)):
    """A student applies for a planned absence over a date range."""
    try:
        info = session.get("user_info", {})
        sid = info.get("id")
        start = _parse_date(data.get("start_date"))
        end = _parse_date(data.get("end_date")) or start
        reason = (data.get("reason") or "").strip()

        if not start or not end:
            return {"success": False, "message": "Valid start and end dates are required"}
        if not reason:
            return {"success": False, "message": "Please give a reason for the leave"}
        if end < start:
            return {"success": False, "message": "End date cannot be before the start date"}

        today = date.today()
        if start < today:
            return {"success": False,
                    "message": "Leave must be applied for in advance. To correct a past "
                               "date, raise a dispute instead."}
        span = (end - start).days + 1
        if span > LEAVE_MAX_DAYS:
            return {"success": False, "message": f"Leave cannot exceed {LEAVE_MAX_DAYS} days"}

        cur = attendance_system.conn.cursor()
        # Block overlapping requests so one absence cannot be counted twice.
        dup = cur.execute(
            "SELECT 1 FROM leave_requests WHERE student_id = ? "
            "AND status IN ('pending','approved') AND start_date <= ? AND end_date >= ?",
            (sid, end.strftime("%Y-%m-%d"), start.strftime("%Y-%m-%d")),
        ).fetchone()
        if dup:
            return {"success": False,
                    "message": "You already have a leave request covering some of those dates"}

        cur.execute(
            "INSERT INTO leave_requests (student_id, course_id, start_date, end_date, reason, status, "
            "leave_type) VALUES (?, ?, ?, ?, ?, 'pending', 'personal')",
            (sid, info.get("course_id"), start.strftime("%Y-%m-%d"),
             end.strftime("%Y-%m-%d"), reason),
        )
        attendance_system.conn.commit()
        return {"success": True,
                "message": f"Leave request for {span} day(s) submitted for approval"}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/student/leaves")
async def my_leaves(session: Dict[str, Any] = Depends(require_student)):
    """A student's own leave history."""
    try:
        sid = session.get("user_info", {}).get("id")
        rows = attendance_system.conn.execute(
            "SELECT id, start_date, end_date, reason, status, created_at, review_note "
            "FROM leave_requests WHERE student_id = ? ORDER BY start_date DESC",
            (sid,),
        ).fetchall()
        out = []
        for r in rows:
            s, e = _parse_date(str(r[1])[:10]), _parse_date(str(r[2])[:10])
            out.append({
                "id": r[0], "start_date": str(r[1])[:10], "end_date": str(r[2])[:10],
                "start_day": working_days.day_name(r[1]),
                "end_day": working_days.day_name(r[2]),
                "days": ((e - s).days + 1) if (s and e) else 1,
                "reason": r[3], "status": r[4], "created_at": r[5], "review_note": r[6],
                "cancellable": r[4] == "pending",
            })
        return {"success": True, "leaves": out}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.post("/api/student/leave/{leave_id}/cancel")
async def cancel_leave(leave_id: int, session: Dict[str, Any] = Depends(require_student)):
    """Withdraw one's own leave request while it is still pending."""
    try:
        sid = session.get("user_info", {}).get("id")
        cur = attendance_system.conn.cursor()
        # Scoped by student_id so one student cannot cancel another's request.
        row = cur.execute(
            "SELECT status FROM leave_requests WHERE id = ? AND student_id = ?",
            (leave_id, sid),
        ).fetchone()
        if not row:
            return {"success": False, "message": "Request not found"}
        if row[0] != "pending":
            return {"success": False, "message": f"This request has already been {row[0]}"}
        cur.execute("UPDATE leave_requests SET status = 'cancelled' WHERE id = ?", (leave_id,))
        attendance_system.conn.commit()
        return {"success": True, "message": "Leave request withdrawn"}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/teacher/leaves")
async def teacher_leaves(status: str = "pending",
                         session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Leave requests for the teacher's assigned batches (default: pending)."""
    try:
        allowed = teacher_allowed_course_ids(session)  # None = admin (all)
        rows = attendance_system.conn.execute(
            "SELECT l.id, l.student_id, s.student_id, s.name, l.course_id, c.name, "
            "l.start_date, l.end_date, l.reason, l.status, l.created_at, "
            "l.leave_type, l.certificate_no "
            "FROM leave_requests l JOIN students s ON s.id = l.student_id "
            "LEFT JOIN courses c ON c.id = l.course_id "
            "WHERE l.status = ? ORDER BY l.start_date ASC",
            (status,),
        ).fetchall()
        out = []
        for r in rows:
            if allowed is not None and r[4] not in allowed:
                continue
            s, e = _parse_date(str(r[6])[:10]), _parse_date(str(r[7])[:10])
            # Working days in the range, so a teacher can see that a
            # Sat-Sun request is really only one day off.
            working = 0
            if s and e:
                d = s
                while d <= e:
                    if working_days.is_working_day(attendance_system.conn, r[4], d):
                        working += 1
                    d += timedelta(days=1)
            out.append({
                "id": r[0], "student_db_id": r[1], "roll_no": r[2], "student_name": r[3],
                "course_id": r[4], "batch": r[5] or "—",
                "start_date": str(r[6])[:10], "end_date": str(r[7])[:10],
                "start_day": working_days.day_name(r[6]),
                "end_day": working_days.day_name(r[7]),
                "days": ((e - s).days + 1) if (s and e) else 1,
                "working_days": working,
                "reason": r[8], "status": r[9], "created_at": r[10],
                "upcoming": bool(s and s >= date.today()),
                "leave_type": r[11] or "personal", "certificate_no": r[12],
            })
        return {"success": True, "leaves": out, "count": len(out)}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.post("/api/teacher/medical-leave")
async def record_medical_leave(data: dict = Body(...),
                               session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Record leave for days already past, after seeing a certificate.

    Only the reason and an optional certificate number are kept: no files, no
    health details. Approved at once; it changes no attendance rows, so locked
    days are fine.
    """
    try:
        sid = int(data.get("student_id"))
    except (TypeError, ValueError):
        return {"success": False, "message": "student_id is required"}
    assert_student_allowed(session, sid)   # 403/404 must reach the client
    start, end = _parse_date(data.get("start_date")), _parse_date(data.get("end_date"))
    reason = (data.get("reason") or "").strip()[:200]
    cert = (data.get("certificate_no") or "").strip()[:50] or None
    if not start or not end:
        return {"success": False, "message": "Valid start and end dates are required"}
    if not reason:
        return {"success": False, "message": "Please give a reason"}
    if end < start:
        return {"success": False, "message": "End date cannot be before the start date"}
    if end > records.today_ist():
        return {"success": False, "message": "Medical leave can only be recorded for days already past"}
    if (end - start).days + 1 > LEAVE_MAX_DAYS:
        return {"success": False, "message": f"Leave cannot exceed {LEAVE_MAX_DAYS} days"}
    me = session.get("user_info", {}).get("id")
    conn = attendance_system.conn
    course_id = conn.execute("SELECT course_id FROM students WHERE id = ?", (sid,)).fetchone()[0]
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO leave_requests (student_id, course_id, start_date, end_date, reason, status, "
        "leave_type, certificate_no, recorded_by, reviewed_by, reviewed_at) "
        "VALUES (?, ?, ?, ?, ?, 'approved', 'medical', ?, ?, ?, CURRENT_TIMESTAMP)",
        (sid, course_id, start.isoformat(), end.isoformat(), reason, cert, me, me))
    lid = cur.lastrowid
    conn.commit()
    audit(session, "medical_leave", target=f"student {sid}", course_id=course_id,
          details=f"leave={lid} {start.isoformat()}..{end.isoformat()}")
    return {"success": True, "id": lid, "message": "Medical leave recorded"}


@app.post("/api/teacher/medical-leave/{leave_id}/cancel")
async def cancel_medical_leave(leave_id: int,
                               session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Cancel a recorded medical leave: the person who recorded it, or an admin of that institute."""
    conn = attendance_system.conn
    row = conn.execute(
        "SELECT student_id, course_id, start_date, end_date, recorded_by, status "
        "FROM leave_requests WHERE id = ? AND leave_type = 'medical'", (leave_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Medical leave not found")
    if row[1] is not None and not tenancy.session_may_touch_course(conn, session, row[1]):
        raise HTTPException(status_code=403, detail="Not your institute")
    me = session.get("user_info", {}).get("id")
    if session.get("user_type") == "teacher" and row[4] != me:
        raise HTTPException(status_code=403, detail="Only who recorded it, or an admin, can cancel")
    if row[5] != "approved":
        return {"success": False, "message": "Already " + str(row[5])}
    conn.execute("UPDATE leave_requests SET status = 'cancelled' WHERE id = ?", (leave_id,))
    conn.commit()
    audit(session, "medical_leave_cancel", target=f"student {row[0]}", course_id=row[1],
          details=f"leave={leave_id} {str(row[2])[:10]}..{str(row[3])[:10]}")
    return {"success": True, "message": "Medical leave cancelled"}


@app.post("/api/teacher/leaves/action")
async def act_on_leaves(data: dict = Body(...),
                        session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Approve or reject leave requests — single or in bulk."""
    try:
        ids = data.get("ids") or []
        action = (data.get("action") or "").strip().lower()
        note = (data.get("note") or "").strip() or None
        if not ids or action not in ("approve", "reject"):
            return {"success": False, "message": "Provide ids and action ('approve' or 'reject')"}

        allowed = teacher_allowed_course_ids(session)
        reviewer = session.get("user_info", {}).get("id")
        new_status = "approved" if action == "approve" else "rejected"
        cur = attendance_system.conn.cursor()
        processed = 0

        for lid in ids:
            row = cur.execute(
                "SELECT course_id, status FROM leave_requests WHERE id = ?", (lid,)
            ).fetchone()
            if not row or row[1] != "pending":
                continue
            if allowed is not None and row[0] not in allowed:
                continue  # not this teacher's batch
            cur.execute(
                "UPDATE leave_requests SET status = ?, reviewed_by = ?, "
                "reviewed_at = CURRENT_TIMESTAMP, review_note = ? WHERE id = ?",
                (new_status, reviewer, note, lid),
            )
            processed += 1

        attendance_system.conn.commit()
        audit(session, "leave_action", target=f"{processed} request(s)",
              details=f"action={action}")
        return {"success": True, "message": f"{new_status.title()} {processed} request(s)",
                "processed": processed}
    except Exception as e:
        attendance_system.conn.rollback()
        return {"success": False, "message": str(e)}


@app.get("/api/teacher/batch/{course_id}/analytics")
async def teacher_batch_analytics(course_id: int, at_risk_threshold: Optional[float] = None,
                                  session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Batch analytics: per-student %, at-risk, attendance trend, day-of-week."""
    from datetime import date as _date, timedelta as _td
    try:
        assert_course_allowed(session, course_id)
        import reports as _reports
        cur = attendance_system.conn.cursor()
        if at_risk_threshold is None:
            at_risk_threshold = _reports.min_attendance_pct(cur, course_id)

        crow = cur.execute("SELECT start_date FROM courses WHERE id = ?", (course_id,)).fetchone()
        students = cur.execute(
            "SELECT id, student_id, name, joining_date FROM students "
            "WHERE course_id = ? AND status IN ('active','pending_registration') ORDER BY name",
            (course_id,),
        ).fetchall()

        holiday_dates = _reports._holiday_dates(cur, course_id)
        slots = _reports.slots_per_day(cur, course_id)

        today = _date.today()
        # window start = batch start date, capped to 120 days back to keep it light
        start = today - _td(days=120)
        if crow and crow[0]:
            try:
                cs = datetime.strptime(str(crow[0])[:10], "%Y-%m-%d").date()
                start = max(cs, start)
            except (ValueError, TypeError):
                pass
        if start > today:
            start = today

        # Working days in window (Mon–Sat, excl holidays), and per-weekday counts
        working_days = 0
        weekday_working = [0] * 7
        d = start
        while d <= today:
            if d.weekday() != 6 and d not in holiday_dates:
                working_days += 1
                weekday_working[d.weekday()] += 1
            d += _td(days=1)

        # Present marks in window for this batch's students
        sid_list = [s[0] for s in students]
        present_by_student = {sid: set() for sid in sid_list}
        weekday_present = [0] * 7
        trend = {}  # date -> present count (last 14 days)
        if sid_list:
            placeholders = ",".join("?" * len(sid_list))
            rows = cur.execute(
                f"SELECT student_id, date FROM attendance WHERE student_id IN ({placeholders}) AND date >= ?",
                [*sid_list, start.strftime("%Y-%m-%d")],
            ).fetchall()
            for stu_id, dt in rows:
                try:
                    dd = datetime.strptime(str(dt)[:10], "%Y-%m-%d").date()
                except (ValueError, TypeError):
                    continue
                if dd > today:
                    continue
                if dd not in present_by_student.get(stu_id, set()):
                    present_by_student.setdefault(stu_id, set()).add(dd)

        # Per-student rates
        per_student, at_risk = [], []
        rate_sum = 0.0
        for s in students:
            fig = _reports.student_figures_to_date(cur, s[0], today)   # same period as the student page
            rate = fig["rate"]
            rate_sum += rate
            entry = {"student_id": s[1], "name": s[2], "present_days": fig["present_days"],
                     "working_days": len(fig["working"]), "rate": rate}
            per_student.append(entry)
            if rate < at_risk_threshold:
                at_risk.append(entry)

        # Weekday present counts (from distinct present dates)
        for sid, dates in present_by_student.items():
            for dd in dates:
                if dd.weekday() != 6:
                    weekday_present[dd.weekday()] += 1

        # Trend: last 14 calendar days, present count across the batch
        trend_list = []
        for i in range(13, -1, -1):
            dd = today - _td(days=i)
            cnt = sum(1 for dates in present_by_student.values() if dd in dates)
            trend_list.append({"date": dd.strftime("%Y-%m-%d"), "present": cnt,
                               "is_off": dd.weekday() == 6 or dd in holiday_dates})

        # Day-of-week average attendance rate (Mon–Sat)
        names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
        dow = []
        total_students = len(students)
        for wd in range(6):
            denom = weekday_working[wd] * total_students
            pct = round(weekday_present[wd] / denom * 100, 1) if denom else 0.0
            dow.append({"day": names[wd], "rate": pct})

        per_student.sort(key=lambda x: x["rate"])
        return {
            "success": True,
            "summary": {
                "total_students": total_students,
                "working_days": working_days,
                "avg_rate": round(rate_sum / total_students, 1) if total_students else 0.0,
                "at_risk_count": len(at_risk),
                "since": start.strftime("%Y-%m-%d"),
                "minimum": _reports.min_attendance_pct(cur, course_id),
            },
            "per_student": per_student,
            "at_risk": at_risk,
            "trend": trend_list,
            "day_of_week": dow,
        }
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


# ==================================================================
# Student self-registration of their own face (teacher-approved)
# ==================================================================

@app.post("/api/student/register-face/start")
async def student_register_face_start(session: Dict[str, Any] = Depends(require_student)):
    """Start a capture session for the logged-in student's own face."""
    try:
        info = session.get("user_info", {})
        sid = info.get("id")
        cur = attendance_system.conn.cursor()
        row = cur.execute(
            "SELECT student_id, name, email, face_encoding IS NOT NULL FROM students WHERE id = ?",
            (sid,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Student not found")
        if row[3]:
            return {"success": False, "message": "Your face is already registered. "
                                                 "Ask your teacher if it needs changing."}

        pending = cur.execute(
            "SELECT id FROM face_registration_requests WHERE student_id = ? AND status = 'pending'",
            (sid,),
        ).fetchone()
        if pending:
            return {"success": False,
                    "message": "You already have a registration awaiting teacher approval."}

        session_id = str(uuid.uuid4())
        expires_at = datetime.now() + timedelta(minutes=30)
        cur.execute(
            "INSERT INTO registration_sessions (session_id, student_data, expires_at) VALUES (?, ?, ?)",
            (session_id, json.dumps({"name": row[1], "email": row[2], "student_id": row[0]}),
             expires_at.isoformat()),
        )
        attendance_system.conn.commit()
        return {"success": True, "session_id": session_id, "name": row[1], "student_id": row[0]}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.post("/api/student/register-face/complete")
async def student_register_face_complete(data: dict = Body(...),
                                         session: Dict[str, Any] = Depends(require_student)):
    """Submit the captured face for teacher approval (does NOT activate it)."""
    try:
        info = session.get("user_info", {})
        sid = info.get("id")
        session_id = (data.get("session_id") or "").strip()
        if not session_id:
            return {"success": False, "message": "Missing session"}

        encoding, photos, score = attendance_system.build_session_encoding(session_id)
        if encoding is None:
            return {"success": False, "message": "No usable photos were captured. Please try again."}
        if photos < 3:
            return {"success": False, "message": f"Please capture at least 3 photos (got {photos})."}

        # Block the same face being registered to someone else
        dup_name, dup_sim = attendance_system.find_matching_student(encoding, exclude_db_id=sid)
        if dup_name:
            return {"success": False,
                    "message": f"This face is already registered to another student ({dup_name}). "
                               f"Please contact your teacher."}

        cur = attendance_system.conn.cursor()
        crow = cur.execute("SELECT course_id FROM students WHERE id = ?", (sid,)).fetchone()
        cur.execute(
            "INSERT INTO face_registration_requests "
            "(student_id, course_id, session_id, photo_count, encoding_blob, status) "
            "VALUES (?, ?, ?, ?, ?, 'pending')",
            (sid, crow[0] if crow else None, session_id, photos, encoding.tobytes()),
        )
        cur.execute("UPDATE registration_sessions SET status = 'completed' WHERE session_id = ?",
                    (session_id,))
        attendance_system.conn.commit()

        temp_file = f"temp_encodings_{session_id}.npy"
        if os.path.exists(temp_file):
            try:
                os.remove(temp_file)
            except OSError:
                pass

        return {"success": True,
                "message": "Submitted. Your teacher will review and approve your face registration."}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/student/register-face/status")
async def student_register_face_status(session: Dict[str, Any] = Depends(require_student)):
    """Whether the student has a face / a pending or rejected request."""
    try:
        sid = session.get("user_info", {}).get("id")
        cur = attendance_system.conn.cursor()
        row = cur.execute(
            "SELECT face_encoding IS NOT NULL FROM students WHERE id = ?", (sid,)
        ).fetchone()
        has_face = bool(row[0]) if row else False
        req = cur.execute(
            "SELECT status, review_note, created_at FROM face_registration_requests "
            "WHERE student_id = ? ORDER BY id DESC LIMIT 1",
            (sid,),
        ).fetchone()
        return {
            "success": True,
            "has_face": has_face,
            "request_status": req[0] if req else None,
            "review_note": req[1] if req else None,
            "requested_at": str(req[2])[:19] if req else None,
        }
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/approvals/summary")
async def approvals_summary(session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """How many of each kind are waiting, for the nav badge and the inbox.

    Deliberately available to teachers AND admins. The four queues used to live
    only inside the teacher portal, and navbar.js renders that link for
    teachers only — so an admin had no route to them at all and no idea
    anything was waiting.

    Scoped the same way the queue endpoints themselves are: admins see every
    batch in their institute, teachers only the batches they are assigned.
    """
    try:
        conn = attendance_system.conn
        allowed = teacher_allowed_course_ids(session)
        if allowed is None:
            allowed = tenancy.visible_course_ids(conn, session)

        if allowed is None:
            clause, params = "", []
        elif not allowed:
            clause, params = " AND course_id IN (SELECT NULL)", []
        else:
            marks = ",".join("?" for _ in allowed)
            clause, params = f" AND course_id IN ({marks})", list(allowed)

        def pending(table):
            try:
                row = conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE status = 'pending'" + clause,
                    tuple(params)).fetchone()
                return int(row[0]) if row else 0
            except Exception:
                return 0

        counts = {
            "leave": pending("leave_requests"),
            "grievances": pending("grievances"),
            "face_requests": pending("face_registration_requests"),
            "profile_requests": pending("profile_change_requests"),
            # Only admins decide corrections; a teacher's own requests aren't theirs to action.
            "corrections": (0 if session.get("user_type") == "teacher"
                            else pending("correction_requests")),
        }

        # Leave that starts within two days cannot wait for the next login.
        soon = (date.today() + timedelta(days=2)).strftime("%Y-%m-%d")
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM leave_requests WHERE status = 'pending' "
                "AND start_date <= ?" + clause, tuple([soon] + params)).fetchone()
            counts["leave_urgent"] = int(row[0]) if row else 0
        except Exception:
            counts["leave_urgent"] = 0

        counts["total"] = (counts["leave"] + counts["grievances"]
                           + counts["face_requests"] + counts["profile_requests"]
                           + counts["corrections"])
        return {"success": True, "counts": counts}
    except Exception as e:
        return {"success": False, "message": str(e), "counts": {"total": 0}}


@app.get("/approvals", response_class=HTMLResponse)
async def approvals_page(request: Request,
                         session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """One inbox for everything waiting on a decision.

    These four queues were four tabs inside the teacher portal, which is both
    the wrong altitude — they are the work, not a sub-view of a profile page —
    and unreachable for admins.
    """
    return templates.TemplateResponse("approvals.html", {
        "request": request,
        "user_name": session.get("user_info", {}).get("name", ""),
        "is_admin": session.get("user_type") == "admin",
    })


@app.get("/api/teacher/face-requests")
async def teacher_face_requests(status: str = "pending",
                                session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Face-registration requests for the teacher's assigned batches."""
    try:
        allowed = teacher_allowed_course_ids(session)
        rows = attendance_system.conn.execute(
            "SELECT r.id, r.student_id, s.student_id, s.name, r.course_id, c.name, "
            "r.photo_count, r.status, r.created_at "
            "FROM face_registration_requests r "
            "JOIN students s ON s.id = r.student_id "
            "LEFT JOIN courses c ON c.id = r.course_id "
            "WHERE r.status = ? ORDER BY r.created_at DESC",
            (status,),
        ).fetchall()
        out = []
        for r in rows:
            if allowed is not None and r[4] not in allowed:
                continue
            out.append({
                "id": r[0], "student_db_id": r[1], "roll_no": r[2], "student_name": r[3],
                "course_id": r[4], "batch": r[5] or "-", "photo_count": r[6],
                "status": r[7], "created_at": str(r[8])[:19],
            })
        return {"success": True, "requests": out, "count": len(out)}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.post("/api/teacher/face-requests/action")
async def act_on_face_requests(data: dict = Body(...),
                               session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Approve (activates the face) or reject self-registration requests."""
    try:
        ids = data.get("ids") or []
        action = (data.get("action") or "").strip().lower()
        note = (data.get("note") or "").strip() or None
        if not ids or action not in ("approve", "reject"):
            return {"success": False, "message": "Provide ids and action ('approve' or 'reject')"}

        allowed = teacher_allowed_course_ids(session)
        reviewer = session.get("user_info", {}).get("id")
        cur = attendance_system.conn.cursor()
        processed = 0

        for rid in ids:
            row = cur.execute(
                "SELECT student_id, course_id, photo_count, encoding_blob, status "
                "FROM face_registration_requests WHERE id = ?", (rid,),
            ).fetchone()
            if not row or row[4] != "pending":
                continue
            student_db_id, course_id, photos, blob, _ = row
            if allowed is not None and course_id not in allowed:
                continue

            if action == "approve" and blob:
                cur.execute(
                    "UPDATE students SET face_encoding = ?, photo_count = ?, status = 'active', "
                    "registration_date = CURRENT_TIMESTAMP WHERE id = ?",
                    (blob, photos, student_db_id),
                )

            cur.execute(
                "UPDATE face_registration_requests SET status = ?, reviewed_by = ?, "
                "reviewed_at = CURRENT_TIMESTAMP, review_note = ? WHERE id = ?",
                ("approved" if action == "approve" else "rejected", reviewer, note, rid),
            )
            processed += 1

        attendance_system.conn.commit()
        if action == "approve" and processed:
            attendance_system.load_student_faces()   # make the new faces recognisable now
        audit(session, "face_request_action", target=f"{processed} request(s)",
              details=f"action={action}")
        return {"success": True,
                "message": f"{'Approved' if action == 'approve' else 'Rejected'} {processed} request(s)",
                "processed": processed}
    except Exception as e:
        attendance_system.conn.rollback()
        return {"success": False, "message": str(e)}


@app.get("/api/teacher/batch/{course_id}/export")
async def export_batch_attendance(course_id: int, start: Optional[str] = None, end: Optional[str] = None,
                                  session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """CSV: daily present/absent register for a batch over a date range + per-student %."""
    from datetime import date as _date, timedelta as _td
    try:
        assert_course_allowed(session, course_id)
        cur = attendance_system.conn.cursor()

        today = _date.today()
        try:
            end_d = datetime.strptime(end, "%Y-%m-%d").date() if end else today
        except (ValueError, TypeError):
            end_d = today
        try:
            start_d = datetime.strptime(start, "%Y-%m-%d").date() if start else end_d.replace(day=1)
        except (ValueError, TypeError):
            start_d = end_d.replace(day=1)
        if start_d > end_d:
            start_d, end_d = end_d, start_d
        # cap the grid to ~100 days to keep the file sane
        if (end_d - start_d).days > 100:
            start_d = end_d - _td(days=100)

        batch = cur.execute("SELECT name FROM courses WHERE id = ?", (course_id,)).fetchone()
        batch_name = batch[0] if batch else f"batch-{course_id}"

        students = cur.execute(
            "SELECT id, student_id, name FROM students "
            "WHERE course_id = ? AND status IN ('active','pending_registration') ORDER BY name",
            (course_id,),
        ).fetchall()

        import reports as _reports
        holidays = _reports._holiday_dates(cur, course_id)
        slots = _reports.slots_per_day(cur, course_id)

        # working dates (Mon–Sat, excl holidays)
        work_dates = []
        d = start_d
        while d <= end_d:
            if d.weekday() != 6 and d not in holidays:
                work_dates.append(d)
            d += _td(days=1)

        # present map
        present = {s[0]: set() for s in students}
        if students:
            ph = ",".join("?" * len(students))
            for sid, dt in cur.execute(
                f"SELECT student_id, date FROM attendance WHERE student_id IN ({ph}) AND date >= ? AND date <= ?",
                [*[s[0] for s in students], start_d.strftime("%Y-%m-%d"), end_d.strftime("%Y-%m-%d")],
            ).fetchall():
                try:
                    present[sid].add(datetime.strptime(str(dt)[:10], "%Y-%m-%d").date())
                except (ValueError, TypeError):
                    continue

        out = StringIO()
        w = csv.writer(out)
        w.writerow(["Roll No", "Name"] + [d.strftime("%d-%b") for d in work_dates]
                   + ["Present", "Working Days", "Rate %"])
        for sid, roll, name in students:
            pres = present.get(sid, set())
            joining = cur.execute("SELECT joining_date FROM students WHERE id = ?", (sid,)).fetchone()[0]
            fig = _reports._student_figures(cur, sid, start_d, end_d, holidays, joining, slots)
            row = [roll, name] + ["P" if d in pres else "A" for d in work_dates]
            row += [fig["present_days"], len(fig["working"]), fig["rate"]]
            w.writerow(row)

        filename = f"attendance_{batch_name.replace(' ', '_')}_{start_d}_{end_d}.csv"
        return Response(content=out.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


def _export_response(content, media, filename):
    return Response(content=content, media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def _fmt_or_400(fmt):
    if fmt not in ("pdf", "xlsx"):
        raise HTTPException(status_code=400, detail="format must be pdf or xlsx")
    return fmt


def _date_or_400(v, default):
    if not v:
        return default
    try:
        return datetime.strptime(v, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Dates must be YYYY-MM-DD")


_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@app.get("/api/reports/register/{course_id}")
async def report_register(course_id: int, month: str, format: str = "pdf",
                          session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    import records_export as rx
    assert_course_allowed(session, course_id)
    _fmt_or_400(format)
    try:
        y, m = month.split("-")
        data_month = (int(y), int(m))
        date(data_month[0], data_month[1], 1)
    except ValueError:
        raise HTTPException(status_code=400, detail="month must be YYYY-MM")
    data = rx.monthly_register(attendance_system.conn.cursor(), course_id, *data_month)
    name = f"register_{course_id}_{month}.{format}"
    if format == "pdf":
        return _export_response(rx.register_pdf(data), "application/pdf", name)
    return _export_response(rx.register_xlsx(data), _XLSX, name)


@app.get("/api/reports/defaulters/{course_id}")
async def report_defaulters(course_id: int, start: Optional[str] = None, end: Optional[str] = None,
                            format: str = "pdf",
                            session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    import records_export as rx
    assert_course_allowed(session, course_id)
    _fmt_or_400(format)
    cur = attendance_system.conn.cursor()
    row = cur.execute("SELECT start_date FROM courses WHERE id = ?", (course_id,)).fetchone()
    start_d = _date_or_400(start, rx._d(row[0], date(2025, 1, 1)) if row else date(2025, 1, 1))
    end_d = _date_or_400(end, records.today_ist())
    data = rx.defaulter_list(cur, course_id, start_d, end_d)
    name = f"defaulters_{course_id}_{start_d}_{end_d}.{format}"
    if format == "pdf":
        return _export_response(rx.defaulters_pdf(data), "application/pdf", name)
    return _export_response(rx.defaulters_xlsx(data), _XLSX, name)


def _certificate_response(student_id, start, end):
    import records_export as rx
    cur = attendance_system.conn.cursor()
    row = cur.execute("SELECT course_id, joining_date FROM students WHERE id = ?",
                      (student_id,)).fetchone()
    if not row or row[0] is None:
        raise HTTPException(status_code=404, detail="Student not found")
    c = cur.execute("SELECT start_date FROM courses WHERE id = ?", (row[0],)).fetchone()
    start_d = _date_or_400(start, rx._d(c[0], date(2025, 1, 1)))
    end_d = _date_or_400(end, records.today_ist())
    data = rx.certificate(cur, student_id, start_d, end_d)
    return _export_response(rx.certificate_pdf(data), "application/pdf",
                            f"certificate_{data['roll_no']}.pdf")


@app.get("/api/reports/certificate/{student_id}")
async def report_certificate(student_id: int, start: Optional[str] = None, end: Optional[str] = None,
                             session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    assert_student_allowed(session, student_id)
    return _certificate_response(student_id, start, end)


@app.get("/api/student/certificate")
async def student_certificate(start: Optional[str] = None, end: Optional[str] = None,
                              session: Dict[str, Any] = Depends(require_student)):
    return _certificate_response(session["user_info"]["id"], start, end)


@app.get("/api/admin/institute-report")
async def institute_report_api(month: Optional[str] = None,
                               threshold: Optional[float] = None,
                               session: Dict[str, Any] = Depends(require_admin_access)):
    """Every active batch in one view. Teachers get per-batch exports; this is
    the institute-wide roll-up that had no equivalent."""
    try:
        import reports as _reports
        today = date.today()
        year, mon = today.year, today.month
        if month:
            try:
                y, m = str(month).split("-")
                year, mon = int(y), int(m)
                if not 1 <= mon <= 12:
                    raise ValueError
            except (ValueError, AttributeError):
                return {"success": False, "message": "month must look like 2026-08"}

        rep = _reports.institute_report(year, mon, threshold,
                                        course_ids=teacher_allowed_course_ids(session))
        return {"success": True, "report": rep}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/admin/institute-export")
async def institute_export(month: Optional[str] = None,
                           threshold: Optional[float] = None,
                           session: Dict[str, Any] = Depends(require_admin_access)):
    """CSV of the institute-wide summary: one row per batch, plus every
    at-risk student underneath."""
    try:
        import reports as _reports
        today = date.today()
        year, mon = today.year, today.month
        if month:
            try:
                y, m = str(month).split("-")
                year, mon = int(y), int(m)
                if not 1 <= mon <= 12:
                    raise ValueError
            except (ValueError, AttributeError):
                return {"success": False, "message": "month must look like 2026-08"}

        rep = _reports.institute_report(year, mon, threshold,
                                        course_ids=teacher_allowed_course_ids(session))

        out = StringIO()
        w = csv.writer(out)
        w.writerow([f"Institute attendance - {rep['month_label']}"])
        w.writerow([f"Period: {rep['period']}"])
        w.writerow([])
        # no threshold = each batch's institute minimum
        below = "Below minimum" if threshold is None else f"Below {threshold:g}%"
        w.writerow(["Batch", "Students", "Working Days", "Average %", below])
        for b in rep["batches"]:
            w.writerow([b["batch"], b["students"], b["working_days"],
                        b["avg_rate"], b["at_risk_count"]])
        w.writerow([])
        w.writerow(["TOTAL", rep["total_students"], "", rep["avg_rate"], rep["at_risk_total"]])

        w.writerow([])
        w.writerow([f"Students {below.lower()}"])
        w.writerow(["Batch", "Roll No", "Name", "Present", "Working Days", "Rate %"])
        for b in rep["batches"]:
            for s in b["at_risk"]:
                w.writerow([b["batch"], s["roll_no"], s["name"], s["present"],
                            s["working_days"], s["rate"]])

        filename = f"institute_attendance_{year}-{mon:02d}.csv"
        return Response(content=out.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/attendance/bulk-export")
async def bulk_export_attendance(
    start_date: str,
    end_date: str,
    format: str,
    include_weekends: bool = False,
    include_holidays: bool = False,
    session: Dict[str, Any] = Depends(require_teacher_or_admin)
):
    """Export slot-based attendance as CSV, for the caller's own students.

    This was the worst of the three unscoped list endpoints, because it hands
    back a file: the student_summary format wrote every institute's students
    into one CSV with name, roll number and email, and daily_summary counted
    them all into one headcount. An admin at one customer could download
    another customer's roster.

    Both formats are now driven by the same scoped id set, so there is one
    place to get it wrong rather than two.
    """
    try:
        from fastapi.responses import StreamingResponse
        import csv

        start_date_obj = datetime.strptime(start_date, '%Y-%m-%d').date()
        end_date_obj = datetime.strptime(end_date, '%Y-%m-%d').date()

        cursor = attendance_system.conn.cursor()

        scope, scope_params = visible_student_filter(session, "course_id")
        cursor.execute(
            'SELECT id, name, student_id, email, course_id, joining_date FROM students '
            'WHERE status = "active"' + scope + ' ORDER BY name',
            tuple(scope_params))
        students = cursor.fetchall()

        # The per-day counts below aggregate attendance directly rather
        # than walking `students`, so they need the same restriction. An empty
        # roster must produce an empty IN (), not an unfiltered count.
        student_ids = [r[0] for r in students]
        id_marks = ",".join("?" for _ in student_ids) if student_ids else "NULL"
        day_scope = f" AND student_id IN ({id_marks})"
        day_params = list(student_ids)

        # Get holidays if not including them
        # Scoped per batch (and so per institute): the unscoped query let another
        # institute's holidays reduce this one's working days.
        import reports as _reports
        batch_holidays = {} if include_holidays else {
            c: _reports._holiday_dates(cursor, c) for c in {s_[4] for s_ in students}}
        # shortcut: daily/session rows use the union of the visible batches' holidays,
        # a batch-only holiday shows as a day off for the whole export; per-student
        # figures below stay exact.
        holiday_dates = set().union(*batch_holidays.values())
        
        output = io.StringIO()
        writer = csv.writer(output)
        
        if format == 'daily_summary':  # FIXED: was 'daily'
            writer.writerow(['Date', 'Day', 'Total Students', 'Full Day Present', 'Half Day Present', 'Absent', 'Morning Sessions', 'Afternoon Sessions'])

            # One query for the whole range, not four per day. This loop used
            # to run four COUNT(DISTINCT) queries for every date in the range,
            # so a six-month export was about 1,200 round trips; it is now one.
            # Grouping by date in SQL also means an empty range costs nothing.
            per_day = {}
            for row in cursor.execute(
                "SELECT date,"
                " COUNT(DISTINCT CASE WHEN (session_type LIKE 'morning%' OR session_type IS NULL) THEN student_id END),"
                " COUNT(DISTINCT CASE WHEN (session_type LIKE 'afternoon%' OR session_type IS NULL) THEN student_id END),"
                " COUNT(DISTINCT student_id) FROM attendance"
                " WHERE date BETWEEN ? AND ?" + day_scope +
                " GROUP BY date",
                tuple([start_date, end_date] + day_params)
            ).fetchall():
                per_day[str(row[0])] = [row[1] or 0, row[2] or 0, 0, row[3] or 0]

            # Full days need a per-student HAVING, so they come as a second
            # grouped query rather than folding into the one above.
            for row in cursor.execute(
                "SELECT date, COUNT(*) FROM ("
                "  SELECT date, student_id FROM attendance"
                "  WHERE date BETWEEN ? AND ?" + day_scope +
                "  GROUP BY date, student_id"
                "  HAVING SUM(CASE WHEN (session_type LIKE 'morning%' OR session_type IS NULL) THEN 1 ELSE 0 END) > 0"
                "     AND SUM(CASE WHEN (session_type LIKE 'afternoon%' OR session_type IS NULL) THEN 1 ELSE 0 END) > 0"
                ") GROUP BY date",
                tuple([start_date, end_date] + day_params)
            ).fetchall():
                bucket = per_day.setdefault(str(row[0]), [0, 0, 0, 0])
                bucket[2] = row[1] or 0

            current_date = start_date_obj  # FIXED: use _obj version
            while current_date <= end_date_obj:  # FIXED: use _obj version
                if not include_weekends and current_date.weekday() == 6:
                    current_date += timedelta(days=1)
                    continue
                
                if current_date in holiday_dates:
                    current_date += timedelta(days=1)
                    continue
                
                date_str = current_date.strftime('%Y-%m-%d')
                day_name = current_date.strftime('%A')

                counts = per_day.get(date_str, (0, 0, 0, 0))
                morning_count, afternoon_count, full_day_count, total_present_students = counts
                half_day_count = total_present_students - full_day_count

                absent_count = len(students) - total_present_students
                
                writer.writerow([
                    date_str, day_name, len(students),
                    full_day_count, half_day_count, absent_count,
                    morning_count, afternoon_count
                ])
                
                current_date += timedelta(days=1)
                
        elif format == 'student_summary':  # FIXED: was 'student'
            writer.writerow(['Student Name', 'Student ID', 'Email', 'Full Days', 'Half Days', 'Absent Days', 'Total Sessions', 'Attendance %'])
            
            # Same figures as every report: slots attended / slots expected.
            sessions = {}
            if student_ids:
                for sid, n in cursor.execute(
                    "SELECT student_id, COUNT(*) FROM attendance WHERE date BETWEEN ? AND ?"
                    + day_scope + " GROUP BY student_id",
                    tuple([start_date, end_date] + day_params)
                ).fetchall():
                    sessions[sid] = n

            slots_cache = {}
            for student_id, name, student_id_str, email, course_id, joining in students:
                if course_id not in slots_cache:
                    slots_cache[course_id] = _reports.slots_per_day(cursor, course_id)
                slots = slots_cache[course_id]
                fig = _reports._student_figures(
                    cursor, student_id, start_date_obj, end_date_obj,
                    batch_holidays.get(course_id, set()) if not include_holidays else set(),
                    joining, slots)
                full_days = sum(1 for n in fig["per_day"].values() if n >= slots)
                writer.writerow([
                    name, student_id_str, email,
                    full_days, len(fig["partial_days"]), len(fig["absent_days"]),
                    sessions.get(student_id, 0), f"{fig['rate']:.1f}%"
                ])

        else:  # 'session_detailed' format
            writer.writerow(['Slot-Based Attendance Summary Report'])
            writer.writerow(['Date Range', f"{start_date} to {end_date}"])
            writer.writerow(['Total Students', len(students)])
            writer.writerow([])
            writer.writerow(['Date', 'Day', 'Full Day', 'Half Day', 'Absent', 'Morning', 'Afternoon', 'Attendance %'])
            
            current_date = start_date_obj  # FIXED: use _obj version
            while current_date <= end_date_obj:  # FIXED: use _obj version
                if not include_weekends and current_date.weekday() == 6:
                    current_date += timedelta(days=1)
                    continue
                if current_date in holiday_dates:
                    current_date += timedelta(days=1)
                    continue
                
                date_str = current_date.strftime('%Y-%m-%d')
                day_name = current_date.strftime('%A')
                
                # Same calculations, from attendance (what reports read)
                cursor.execute("SELECT COUNT(DISTINCT student_id) FROM attendance WHERE date = ? AND (session_type LIKE 'morning%' OR session_type IS NULL)" + day_scope, tuple([date_str] + day_params))
                morning_count = cursor.fetchone()[0]
                
                cursor.execute("SELECT COUNT(DISTINCT student_id) FROM attendance WHERE date = ? AND (session_type LIKE 'afternoon%' OR session_type IS NULL)" + day_scope, tuple([date_str] + day_params))
                afternoon_count = cursor.fetchone()[0]
                
                cursor.execute('''SELECT student_id FROM attendance WHERE date = ?''' + day_scope + ''' GROUP BY student_id HAVING SUM(CASE WHEN (session_type LIKE 'morning%' OR session_type IS NULL) THEN 1 ELSE 0 END) > 0 AND SUM(CASE WHEN (session_type LIKE 'afternoon%' OR session_type IS NULL) THEN 1 ELSE 0 END) > 0''', tuple([date_str] + day_params))
                full_day_count = len(cursor.fetchall())
                
                cursor.execute('SELECT COUNT(DISTINCT student_id) FROM attendance WHERE date = ?' + day_scope, tuple([date_str] + day_params))
                total_present_students = cursor.fetchone()[0]
                half_day_count = total_present_students - full_day_count
                
                absent_count = len(students) - total_present_students
                effective_present = full_day_count + (half_day_count * 0.5)
                percentage = (effective_present / len(students) * 100) if len(students) > 0 else 0
                
                writer.writerow([
                    date_str, day_name, full_day_count, half_day_count, absent_count,
                    morning_count, afternoon_count, f"{percentage:.1f}%"
                ])
                
                current_date += timedelta(days=1)
        
        output.seek(0)
        filename = f"slot_attendance_bulk_{format}_{start_date}_{end_date}.csv"
        
        return StreamingResponse(
            io.BytesIO(output.getvalue().encode()),
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )
        
    # A bare `except Exception` swallows HTTPException too, turning a
    # 403 or 404 into a 200 with success:false. The caller cannot tell
    # 'forbidden' from 'something broke'.
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Export failed: {str(e)}")
    
    
@app.get("/api/students/{student_id}")
async def get_student_details(student_id: int, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Get individual student details including joining date"""
    try:
        assert_student_allowed(session, student_id)
        cursor = attendance_system.conn.cursor()
        cursor.execute('''
            SELECT id, student_id, name, email, photo_count, verification_score, 
                   joining_date, created_at, status
            FROM students 
            WHERE id = ? AND status = "active"
        ''', (student_id,))
        
        student = cursor.fetchone()
        if not student:
            raise HTTPException(status_code=404, detail="Student not found")
        
        return {
            "success": True,
            "student": {
                "id": student[0],
                "student_id": student[1],
                "name": student[2],
                "email": student[3],
                "photo_count": student[4] or 0,
                "verification_score": round(student[5] or 0, 3),
                "joining_date": student[6],
                "created_at": student[7],
                "status": student[8]
            }
        }
    # A bare `except Exception` swallows HTTPException too, turning a
    # 403 or 404 into a 200 with success:false. The caller cannot tell
    # 'forbidden' from 'something broke'.
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/students/{student_id}/profile")
async def student_profile_detail(student_id: int,
                                 session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Everything about one student, in one request.

    There was no single place to look a student up. Their data was spread over
    a sparkline modal, a slots endpoint, the subject breakdown and three
    partial list pages, so answering "how is this student doing" meant visiting
    several screens and joining them by eye.
    """
    try:
        conn = attendance_system.conn
        row = conn.execute(
            "SELECT s.id, s.student_id, s.name, s.email, s.course_id, c.name, "
            "       s.status, s.joining_date, s.dob, s.photo_count, "
            "       s.face_encoding IS NOT NULL, s.must_change_password "
            "FROM students s LEFT JOIN courses c ON c.id = s.course_id "
            "WHERE s.id = ?", (student_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Student not found")

        course_id = row[4]
        if course_id is not None:
            assert_course_allowed(session, course_id)
            if not tenancy.session_may_touch_course(conn, session, course_id):
                raise HTTPException(status_code=403, detail="Not your institute")

        student = {
            "id": row[0], "roll_no": row[1], "name": row[2], "email": row[3],
            "course_id": course_id, "batch": row[5] or "—", "status": row[6],
            "joining_date": str(row[7])[:10] if row[7] else None,
            "dob": row[8], "photo_count": row[9] or 0,
            # The single most actionable fact: without a face the camera can
            # never mark them, and nothing else in the app surfaces it.
            "has_face": bool(row[10]),
            "must_change_password": bool(row[11]),
        }

        attendance_summary = None
        try:
            import reports as _reports
            attendance_summary = _reports.student_cumulative_report(student_id)
        except Exception as e:
            attendance_summary = {"error": str(e)}

        subjects = []
        try:
            subjects = timetable.subject_attendance(conn, course_id, student_db_id=student_id)
        except Exception:
            subjects = []

        def pending(table):
            try:
                r = conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE student_id = ? AND status = 'pending'",
                    (student_id,)).fetchone()
                return int(r[0]) if r else 0
            except Exception:
                return 0

        consented, consent_record = consent_state(student_id)

        return {
            "success": True,
            "student": student,
            "attendance": attendance_summary,
            "subjects": subjects,
            "requests": {
                "leave": pending("leave_requests"),
                "grievances": pending("grievances"),
                "face": pending("face_registration_requests"),
                "profile": pending("profile_change_requests"),
            },
            "consent": {"granted": consented,
                        "policy_version": CONSENT_POLICY_VERSION,
                        "record": consent_record},
        }
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/api/attendance/export/{student_id}")
async def export_student_attendance(student_id: int, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Export individual student slot attendance as CSV"""
    try:
        assert_student_allowed(session, student_id)
        from fastapi.responses import StreamingResponse
        import csv
        import io
        
        cursor = attendance_system.conn.cursor()
        
        # Get student info
        cursor.execute('SELECT name, student_id, email FROM students WHERE id = ?', (student_id,))
        student = cursor.fetchone()
        
        if not student:
            raise HTTPException(status_code=404, detail="Student not found")
        
        student_name, student_id_str, email = student
        print(f"[DEBUG] Exporting for student: {student_name} (ID: {student_id})")
        
        # `attendance` is what every report reads; slot_attendance misses
        # manual and bulk marks.
        cursor.execute('''
            SELECT date, session_type, time_in, is_manual, manual_reason
            FROM attendance
            WHERE student_id = ?
            ORDER BY date DESC, time_in
        ''', (student_id,))
        slot_records = cursor.fetchall()

        # Create CSV content
        output = io.StringIO()
        writer = csv.writer(output)
        
        # Headers
        writer.writerow([
            'Student Name', 'Student ID', 'Email', 'Date', 'Day', 
            'Session Type', 'Arrival Time', 'Status', 'Type', 'Reason'
        ])
        
        # Add slot records
        if slot_records:
            for date_str, slot_id, arrival, is_manual, reason in slot_records:
                date_str = str(date_str)[:10]
                try:
                    day_name = datetime.strptime(date_str, '%Y-%m-%d').strftime('%A')
                except ValueError:
                    day_name = 'Unknown'

                writer.writerow([
                    student_name, student_id_str, email, date_str, day_name,
                    slot_id.replace('_', ' ').title() if slot_id else 'Whole day',
                    arrival or '-',
                    'Present',
                    'Manual' if is_manual else 'Face Recognition',
                    reason or '-'
                ])
        else:
            # Add a row indicating no data found
            writer.writerow([
                student_name, student_id_str, email, 
                'No Data', 'No attendance records found', 
                '-', '-', '-', '-', '-'
            ])
        
        output.seek(0)
        filename = f"slot_attendance_{student_name.replace(' ', '_')}_{datetime.now().strftime('%Y%m%d')}.csv"
        
        return StreamingResponse(
            io.BytesIO(output.getvalue().encode()),
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )
        
    # A bare `except Exception` swallows HTTPException too, turning a
    # 403 or 404 into a 200 with success:false. The caller cannot tell
    # 'forbidden' from 'something broke'.
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] Export failed: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Export failed: {str(e)}")
    





@app.get("/api/attendance/student/{student_id}/sessions")
async def get_student_session_attendance(student_id: int, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Get detailed session-based attendance data for a specific student"""
    try:
        assert_student_allowed(session, student_id)
        data = attendance_system.get_student_attendance_data(student_id)
        return data
    # A bare `except Exception` swallows HTTPException too, turning a
    # 403 or 404 into a 200 with success:false. The caller cannot tell
    # 'forbidden' from 'something broke'.
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}
    


@app.get("/api/attendance/today/slots")
async def get_today_slot_attendance(session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Today's slot-by-slot attendance, scoped to the caller's own students.

    Unscoped until now, so it listed every institute's students by name,
    roll number and email alongside the four slot times.
    """
    try:
        timezone = pytz.timezone('Asia/Kolkata')
        # As a string, not a date: sqlite3's implicit date adapter is
        # deprecated in 3.12, and every other query here already binds the
        # ISO text that slot_attendance.date actually stores.
        today = datetime.now(timezone).date().strftime('%Y-%m-%d')
        scope, scope_params = visible_student_filter(session, "s.course_id")
        cursor = attendance_system.conn.cursor()

        cursor.execute('''
            SELECT s.name, s.student_id, s.email, 
                   sa_m1.created_at as morning_1_time,
                   sa_m2.created_at as morning_2_time,
                   sa_a1.created_at as afternoon_1_time,
                   sa_a2.created_at as afternoon_2_time,
                   s.id
            FROM students s
            LEFT JOIN slot_attendance sa_m1 ON s.id = sa_m1.student_id 
                AND sa_m1.date = ? AND sa_m1.slot_id = 'morning_1'
            LEFT JOIN slot_attendance sa_m2 ON s.id = sa_m2.student_id 
                AND sa_m2.date = ? AND sa_m2.slot_id = 'morning_2'
            LEFT JOIN slot_attendance sa_a1 ON s.id = sa_a1.student_id 
                AND sa_a1.date = ? AND sa_a1.slot_id = 'afternoon_1'
            LEFT JOIN slot_attendance sa_a2 ON s.id = sa_a2.student_id 
                AND sa_a2.date = ? AND sa_a2.slot_id = 'afternoon_2'
            WHERE s.status = 'active' ''' + scope + '''
            ORDER BY s.name
        ''', (today, today, today, today, *scope_params))

        return cursor.fetchall()

    except HTTPException:
        raise
    except Exception as e:
        print(f"Error loading slot attendance: {e}")
        return []

def _analytics_scope(session, course_id):
    """Batches an analytics request may cover; 403 for a batch not the caller's."""
    if course_id is not None:
        assert_course_allowed(session, course_id)
    return teacher_allowed_course_ids(session)


@app.get("/api/attendance/analytics/class")
async def get_class_analytics_data(days: int = 14, course_id: Optional[int] = None, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Endpoint for comprehensive class analytics (optionally scoped to a batch)."""
    scope = _analytics_scope(session, course_id)
    try:
        return analytics_manager.get_class_analytics(days=days, course_id=course_id, scope=scope)
    except Exception as e:
        print(f"Error in class analytics API: {e}")
        return {"success": False, "message": str(e)}

@app.get("/api/analytics/heatmap")
async def get_heatmap_data(days: int = 90, course_id: Optional[int] = None, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Per-day attendance % for calendar heatmap"""
    scope = _analytics_scope(session, course_id)
    try:
        return analytics_manager.get_heatmap_data(days=days, course_id=course_id, scope=scope)
    except Exception as e:
        return {"success": False, "message": str(e)}

@app.get("/api/analytics/day-of-week")
async def get_day_of_week_data(days: int = 60, course_id: Optional[int] = None, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """Average attendance % per weekday"""
    scope = _analytics_scope(session, course_id)
    try:
        return analytics_manager.get_day_of_week_stats(days=days, course_id=course_id, scope=scope)
    except Exception as e:
        return {"success": False, "message": str(e)}

@app.get("/api/analytics/at-risk")
async def get_at_risk_data(threshold: Optional[float] = None, course_id: Optional[int] = None, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """All students below attendance threshold with streak info"""
    scope = _analytics_scope(session, course_id)
    try:
        return analytics_manager.get_at_risk_students(threshold=threshold, course_id=course_id, scope=scope)
    except Exception as e:
        return {"success": False, "message": str(e)}

@app.get("/api/analytics/student/{student_id}/sparkline")
async def get_student_sparkline(student_id: int, days: int = 14, session: Dict[str, Any] = Depends(require_teacher_or_admin)):
    """14-day per-day attendance sparkline for a single student"""
    try:
        assert_student_allowed(session, student_id)
        return analytics_manager.get_student_sparkline(student_id=student_id, days=days)
    # A bare `except Exception` swallows HTTPException too, turning a
    # 403 or 404 into a 200 with success:false. The caller cannot tell
    # 'forbidden' from 'something broke'.
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": str(e)}

@app.get("/api/attendance/live-count")
async def get_live_attendance_count(course_id: Optional[int] = None,
                                    session: Dict[str, Any] = Depends(require_staff_or_terminal)):
    """Get live student count with slot information.

    Scoped to one batch wherever the caller belongs to one: a terminal is
    pinned to the batch it signed in as, and a teacher with a single assigned
    batch defaults to it. Without this, every terminal showed the site-wide
    student total regardless of which batch it was running.
    """
    try:
        scope_course_id = course_id
        if session.get("user_type") == "terminal":
            # A terminal may never widen its scope, whatever it asks for.
            # A combined terminal legitimately covers several batches.
            scope_course_id = terminal_course_ids(session)
        elif scope_course_id is not None:
            assert_course_allowed(session, scope_course_id)
        else:
            allowed = teacher_allowed_course_ids(session)
            if allowed is not None and len(allowed) == 1:
                scope_course_id = allowed[0]

        manager = get_slot_manager()
        count_data = manager.get_live_student_count(course_id=scope_course_id)
        return count_data
    # A bare `except Exception` swallows HTTPException too, turning a
    # 403 or 404 into a 200 with success:false. The caller cannot tell
    # 'forbidden' from 'something broke'.
    except HTTPException:
        raise
    except Exception as e:
        print(f"Error in live count: {e}")
        return {
            "success": False,
            "message": str(e),
            "total_students": 0,
            "total_present": 0,
            "total_absent": 0,
            "current_slot": None,
            "next_slot": None,
            "last_updated": datetime.now().strftime('%H:%M:%S')
        }

@app.post("/api/detect_attendance_slots")
async def detect_attendance_with_slots(request: Request,
                                       session: Dict[str, Any] = Depends(require_staff_or_terminal)):
    # No body parameter: FastAPI would validate a raw JPEG against it and 500.
    # frame_bytes_from() reads either form straight off the request.
    """Enhanced detection with slot-based attendance marking.

    When opened as a batch terminal (terminal session), only students of that
    batch are marked; others are reported as not-in-batch.

    Takes the frame either as a raw image/jpeg body (what the kiosk sends) or
    as base64 inside JSON (what the staff page sends, and what every client
    sent before). See frame_bytes_from().
    """
    if not FACE_RECOGNITION_AVAILABLE:
        return {"success": False, "message": "Face recognition not available"}

    # Only this institute's students may be matched. The per-batch filter below
    # is a separate, narrower rule: a terminal is scoped to its batches, and the
    # institute scope is what stops another customer's student matching at all.
    match_institute_id = tenancy.institute_for_session(session)
    gallery_encodings, gallery_names, gallery_ids = attendance_system.gallery_for(
        match_institute_id)
    # Resolved once for the whole frame, not once per face.
    frame_gallery = attendance_system.match_gallery(match_institute_id)

    # Terminal sessions restrict marking to their batch
    terminal_batch_ids = None
    if session and session.get("user_type") == "terminal":
        tcids = terminal_course_ids(session)
        if tcids:
            marks = ",".join("?" for _ in tcids)
            terminal_batch_ids = {
                r[0] for r in attendance_system.conn.execute(
                    f"SELECT id FROM students WHERE course_id IN ({marks})",
                    tuple(tcids),
                ).fetchall()
            }
        else:
            terminal_batch_ids = set()

    try:
        image_bytes = await frame_bytes_from(request)
        if not image_bytes:
            return {"success": False, "message": "No image data",
                    "faces_detected": 0}
        image = Image.open(io.BytesIO(image_bytes))

        if image.mode != 'RGB':
            image = image.convert('RGB')

        image_array = np.array(image)
        
        # Use existing face detection
        detected_faces = await run_in_threadpool(asian_face_recognizer.detect_faces_optimized, image_array)
        
        if len(detected_faces) == 0:
            return {
                "success": False, 
                "message": "No faces detected",
                "faces_detected": 0
            }
        
        # Initialize slot manager
        manager = get_slot_manager()
        recognized_students = []
        unknown_faces = 0
        spoofed_faces = 0
        # Batch-level lookups, memoised for the life of this frame: the
        # working-day check and the slot's subject are the same for everyone
        # standing in front of the camera.
        frame_cache = {}
        
        for face_data in detected_faces:
            # --- ANTI-SPOOFING GATE ---
            liveness = await run_in_threadpool(anti_spoof_checker.check, image_array, face_data['location'])
            if not liveness['is_real']:
                spoofed_faces += 1
                face_location = face_data['location']
                recognized_students.append({
                    "student_id": None,
                    "name": "SPOOF DETECTED",
                    "confidence": 0.0,
                    "status": "spoof_detected",
                    "message": f"Liveness check failed (score: {liveness['score']:.2f})",
                    "liveness_score": liveness['score'],
                    "location": {
                        "top": int(face_location[0]),
                        "right": int(face_location[1]),
                        "bottom": int(face_location[2]),
                        "left": int(face_location[3])
                    }
                })
                continue
            # --- END ANTI-SPOOFING GATE ---

            face_encoding = face_data['embedding']

            # Find best match, against THIS session's institute only.
            # One pre-normalised matmul in best_match(), not a Python loop per
            # known face; see AttendanceSystem._build_match_matrices.
            if len(gallery_ids) > 0:
                student_id, student_name, best_similarity = best_match(
                    face_encoding, match_institute_id, frame_gallery)

                if student_id is not None and best_similarity > FACE_MATCH_THRESHOLD:

                    # Terminal: skip students who aren't in this batch
                    if terminal_batch_ids is not None and student_id not in terminal_batch_ids:
                        face_location = face_data['location']
                        recognized_students.append({
                            "student_id": student_id,
                            "name": student_name,
                            "confidence": float(best_similarity),
                            "status": "wrong_batch",
                            "message": f"{student_name} is not in this batch",
                            "location": {
                                "top": int(face_location[0]),
                                "right": int(face_location[1]),
                                "bottom": int(face_location[2]),
                                "left": int(face_location[3])
                            }
                        })
                        continue

                    # One transaction for the whole frame, committed after the
                    # loop. A terminal can recognise a row of students in a
                    # single shot, and this used to commit per student.
                    attendance_result = manager.mark_attendance_with_slot(
                        student_id=student_id,
                        detection_confidence=best_similarity,
                        defer_commit=True,
                        frame_cache=frame_cache,
                    )
                    
                    face_location = face_data['location']
                    
                    if attendance_result['success']:
                        # Successfully marked
                        recognized_students.append({
                            "student_id": student_id,
                            # The roll number, for the terminal's confirmation
                            # card — a student checks that before walking off.
                            "roll_no": attendance_result.get('student_id'),
                            "name": student_name,
                            "confidence": float(best_similarity),
                            "status": "marked",
                            "message": attendance_result['message'],
                            "liveness_score": liveness['score'],
                            "slot_name": attendance_result.get('slot_name', ''),
                            "time_marked": attendance_result.get('time_marked'),
                            "location": {
                                "top": int(face_location[0]),
                                "right": int(face_location[1]),
                                "bottom": int(face_location[2]),
                                "left": int(face_location[3])
                            }
                        })
                    elif attendance_result.get('already_marked'):
                        # Already marked
                        recognized_students.append({
                            "student_id": student_id,
                            "name": student_name,
                            "confidence": float(best_similarity),
                            "status": "already_marked",
                            "message": attendance_result['message'],
                            "liveness_score": liveness['score'],
                            "slot_name": attendance_result.get('slot_name', ''),
                            "location": {
                                "top": int(face_location[0]),
                                "right": int(face_location[1]),
                                "bottom": int(face_location[2]),
                                "left": int(face_location[3])
                            }
                        })
                    elif attendance_result.get('non_working_day') or \
                            attendance_result.get('outside_slot'):
                        # Both of these used to `return` from inside this loop,
                        # which threw away every student already marked in this
                        # frame and never looked at the remaining faces. A group
                        # standing together would get nobody marked because one
                        # of them hit the condition first.
                        #
                        # They are also not necessarily whole-frame conditions:
                        # slot timings are per batch, so on a combined terminal
                        # one batch can be mid-session while another is closed.
                        # Recorded per student, and the loop carries on.
                        blocked = ("non_working_day"
                                   if attendance_result.get('non_working_day')
                                   else "outside_slot")
                        recognized_students.append({
                            "student_id": student_id,
                            "name": student_name,
                            "confidence": float(best_similarity),
                            "status": blocked,
                            "message": attendance_result['message'],
                            "next_slot": attendance_result.get('next_slot'),
                            "location": {
                                "top": int(face_location[0]),
                                "right": int(face_location[1]),
                                "bottom": int(face_location[2]),
                                "left": int(face_location[3])
                            }
                        })
                    else:
                        # Any other failure ("Student not found or inactive",
                        # an exception inside the manager) used to vanish: the
                        # face was neither counted nor reported.
                        recognized_students.append({
                            "student_id": student_id,
                            "name": student_name,
                            "confidence": float(best_similarity),
                            "status": "error",
                            "message": attendance_result.get('message', 'Could not mark attendance'),
                        })
                else:
                    unknown_faces += 1
            else:
                unknown_faces += 1

        # One commit for the frame. The manager holds its own connection --
        # separate from attendance_system.conn -- so this is the one that
        # matters. Each mark_attendance_with_slot() above deferred it, so
        # without this the whole group sits in an open transaction.
        try:
            manager.conn.commit()
        except Exception as e:
            manager.conn.rollback()
            print(f"[ERROR] could not commit the frame's marks: {e}")
            return {"success": False, "faces_detected": len(detected_faces),
                    "recognized_students": [], "unknown_faces": unknown_faces,
                    "message": "Attendance could not be saved. Please try again."}

        marked_now = [s for s in recognized_students
                      if s.get("status") in ("marked", "already_marked")]
        success = len(marked_now) > 0

        if success:
            message = (f"Marked {sum(1 for s in recognized_students if s.get('status') == 'marked')}"
                       f" of {len(detected_faces)} face(s)")
        else:
            message = (f"Processed {len(detected_faces)} faces, "
                       f"recognized {len(recognized_students)} students")

        out = {
            "success": success,
            "faces_detected": len(detected_faces),
            "recognized_students": recognized_students,
            "unknown_faces": unknown_faces,
            "message": message,
        }

        # The old top-level flags are what the staff page and the kiosk read for
        # the whole-screen "closed" / "no class today" states. Only raise them
        # when NOBODY was marked and everyone recognised hit the same wall —
        # otherwise a group where four were marked and one was out of slot would
        # show the whole terminal as closed.
        for flag in ("non_working_day", "outside_slot"):
            blocked_rows = [s for s in recognized_students if s.get("status") == flag]
            if blocked_rows and not marked_now and len(blocked_rows) == len(recognized_students):
                out[flag] = True
                out["face_detected"] = True
                out["student_name"] = blocked_rows[0]["name"]
                out["message"] = blocked_rows[0]["message"]
                if blocked_rows[0].get("next_slot"):
                    out["next_slot"] = blocked_rows[0]["next_slot"]
        return out
        
    except Exception as e:
        # The frame's marks are deferred, so an error part-way through must
        # not leave a half-written group in an open transaction.
        try:
            get_slot_manager().conn.rollback()
        except Exception:
            pass
        print(f"[ERROR] Slot detection failed: {str(e)}")
        return {
            "success": False,
            "message": f"Detection failed: {str(e)}",
            "faces_detected": 0
        }



if __name__ == "__main__":
    import uvicorn
    import os
    import subprocess
    import socket
    
    def get_display_host():
        """Get the host to display in URLs"""
        try:
            # Get local IP for display
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            local_ip = s.getsockname()[0]
            s.close()
            return local_ip
        except:
            return "localhost"

    # Host settings
    host = "0.0.0.0"  # Listen on ALL interfaces
    display_host = get_display_host()  # For display in URLs
    port = int(os.getenv("PORT", 8000))
    
    # SSL certificate files
    cert_file = "cert.pem"
    key_file = "key.pem"
    
    # Generate self-signed certificate if it doesn't exist
    if not os.path.exists(cert_file) or not os.path.exists(key_file):
        print("[SETUP] Generating SSL certificates...")
        try:
            # Create self-signed certificate with dynamic host
            subprocess.run([
                "openssl", "req", "-x509", "-newkey", "rsa:4096", 
                # 10 years: a self-signed cert that lapses after one silently
                # breaks every kiosk. healthcheck.sh warns 30 days before expiry.
                "-keyout", key_file, "-out", cert_file, "-days", "3650", "-nodes",
                "-subj", f"/C=IN/ST=Maharashtra/L=Mumbai/O=CDAC/CN={display_host}"
            ], check=True)
            print("[OK] SSL certificates generated!")
        except (subprocess.CalledProcessError, FileNotFoundError):
            # No HTTP fallback: the session cookie is Secure and kiosk cameras
            # need HTTPS, so an HTTP server only looks up. Fail loudly instead.
            print("[ERROR] Failed to generate SSL certificates. Install OpenSSL first.")
            raise SystemExit(1)
    
    # Run with HTTPS
    print(f"[INFO] HTTPS Dashboard: https://{display_host}:{port}/")
    print("[WARN]  You may see a security warning - click 'Advanced' -> 'Proceed to site (unsafe)'")
    print("[TIP] Tip: Bookmark the HTTPS URL to avoid the warning next time")
    
    # `app` itself, not the "main_with_face_recognition:app" string: this file
    # runs as __main__, so the string made uvicorn import it a second time and
    # load every face model twice. No HTTP fallback on error (see above): an
    # unreadable key.pem should stop here, visibly, in the journal.
    uvicorn.run(
        app,
        host=host,
        port=port,
        ssl_keyfile=key_file,
        ssl_certfile=cert_file
    )
