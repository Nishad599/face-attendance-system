# Records: locked attendance, medical leave, PDF and Excel reports

Date: 2026-12-09. Status: builder-checked; awaiting final approval.

## Why

The system is being prepared as an A-grade attendance system for C-DAC
(PGCP batches, now multi-institute). Attendance has to stand up as an
official record: past days must not change quietly, a sick student must not
be pushed under 75%, and institutes need the paperwork (register, defaulter
list, certificate) as real files.

## Goals

1. **Locked records.** A day's attendance can be edited freely for a set
   number of days, then only through an approved correction.
2. **Medical / condonation leave.** Teachers record medical leave after the
   fact; it does not count against the 75%.
3. **PDF and Excel reports.** Monthly register, defaulter list, attendance
   certificate.
4. **One percentage.** Every page, export, report and alert computes
   attendance the same way.

## Non-goals

- No certificate or document uploads. Teachers see the paper certificate
  (decided: option B).
- No new email sending of PDFs (files exist so it can come later).
- No SMS, parent alerts, 2FA: separate projects.

## Anti-goals (a failure even if it works)

- A teacher can change a locked day without anyone approving it.
- Any medical document or health detail beyond a short reason and optional
  certificate number is stored.
- Two screens show the same student different percentages.
- A teacher sees or edits another batch's, or another institute's, records.

## How it works today (relevant facts)

All in `main_with_face_recognition.py` unless named.

- `attendance` rows exist only for presence (`status` is always `present`);
  absence = no row. Unique on `(student_id, date, COALESCE(session_type,''))`.
  `slot_attendance` mirrors kiosk marks per slot.
- `POST /api/attendance/bulk-mark` (~5825) is the single manual write path;
  `/api/attendance/manual/session` (~5706) calls it. Absent = delete rows
  from both tables. No date limit (past or future). Audit logs counts only.
- Grievance approve `POST /api/teacher/grievances/action` (~6066) inserts
  present rows. Students may raise grievances for the last 30 days.
- `leave_requests` (student_id, course_id, start_date, end_date, reason,
  status, reviewed_by, reviewed_at, review_note). Students apply in advance
  only; approval writes no attendance.
- Approved leave is removed from working days via
  `reports._approved_leave_dates` (reports.py ~149) in `reports._student_figures`,
  `analytics_manager.py`, and the student calendar; it is **ignored** in
  `get_student_slot_attendance_data` (~1529), `get_student_attendance_data`
  (~1756), the teacher batch export (~7351), and bulk-export student_summary.
- `audit(session, action, target, details, course_id, institute_id)` (~2075).
- Per-institute settings: `institutes` table, `GET/PUT /api/admin/institute`,
  `/settings` page. Per-batch flags on `courses` (e.g. `half_day_enabled`).
- Exports are all CSV. No PDF/Excel library installed.
- Schema changes ship as idempotent `migrate_phaseN.py` scripts that call
  `backup_db` first; the deploy runs every phase in order.

## Approaches considered (PDF)

| Option | Trade-off |
|---|---|
| **A. ReportLab** (chosen) | Pure pip install, works with current deploy on VM and Windows; real files. Layout lives in Python. |
| B. WeasyPrint | Reuses HTML builders, CSS styling; needs Pango/Cairo system libs, would break the pip-only deploy. |
| C. Browser print pages | No dependency; no real file, browser-dependent, weak for a certificate. |

User picked **A**. Excel via **openpyxl** (standard, pip only).

## Design

### 1. Locked records

- New setting `lock_days` on `institutes`, integer, default **7**
  (my call: a week to fix mistakes). Editable by the institute admin on the
  Settings page; validated as an integer in a sensible range (builder picks,
  e.g. 0–90; 0 = lock immediately after the day ends).
- A date is **locked** when `today (IST) - date > lock_days`.
- Teachers: `bulk-mark` (and so manual mark) and grievance approval refuse a
  locked date with a clear message pointing to a correction request.
- **Correction requests** (new table): course_id, date, session_type,
  student_ids, requested status (present/absent), reason, requested_by,
  status (pending/approved/rejected), reviewed_by, reviewed_at, review_note.
  - Teacher creates one for a locked date in their own batch.
  - The institute admin or the super admin approves or rejects. **Nobody
    approves their own request** (covers an admin who also teaches).
    Approval applies the change through the same code path as bulk-mark,
    bypassing the lock. *(My call.)*
  - **Grievances on locked dates:** students keep the 30-day grievance
    window. When a teacher approves a grievance whose date is locked, it
    becomes a correction request for the admin instead of marking present.
    *(My call.)*
  - Shows in the existing approvals area for admins (builder fits it to
    the existing `/approvals` page pattern).
- **Admins** may edit locked dates directly through bulk-mark, but a
  non-empty `reason` is required when the date is locked.
- Future dates: manual marking of a date after today is refused (today it
  is allowed, which is a hole).
- **Audit**: every manual change (bulk-mark, correction applied, grievance
  approve) records the affected student IDs, not just a count. Absent still
  deletes rows; the audit entry is the record of what was removed.
- Kiosk face marking is unaffected (it only writes today).

### 2. Medical / condonation leave

- `leave_requests` gains `leave_type` (`personal` default, `medical`) and
  `certificate_no` (optional, short text).
- Teachers (own batches) and admins record medical leave for a student:
  dates (past allowed, not future beyond today), reason, optional
  certificate number. It is created already `approved`, `reviewed_by` = the
  recorder. Audited.
- Students cannot create `medical` leave; their flow is unchanged.
- Medical leave may cover locked dates (it changes no attendance rows, only
  the denominator), so the lock does not apply to it. Teachers can cancel a
  medical leave they recorded; audited.
- Both types count the same: approved leave days are removed from working
  days everywhere (see 3).
- Overlap with days the student was actually present: builder's call, but
  the percentage must never exceed 100% and a present day stays present.

### 3. One percentage — slot-based (user's decision)

Today two methods disagree: `reports._student_figures` is day-based (any
mark = a full day, or 0.5 with `half_day_enabled`) and drives reports,
75% emails and at-risk; `get_student_slot_attendance_data` is slot-based
(slots attended / working days × 4) and drives the student page. A student
at 1 of 4 slots daily shows 25% on one and 100% on the other.

**Decision: slot-based everywhere.**

- Rate = slots attended / (working days × slots per day), where working
  days exclude holidays, non-working days and approved leave days.
- Slots per day comes from the batch's configured slots, not a hard-coded 4
  (slot timings are already per batch).
- A whole-day mark (`session_type` NULL — manual, bulk or grievance) counts
  as every slot that day. Never penalise a student for a marking style the
  system chose.
- Read from `attendance` (which holds manual and kiosk marks); builder
  verifies kiosk marks carry `session_type` there and reconciles with
  `slot_attendance` if not.
- `half_day_enabled` no longer affects the percentage (slot counting already
  credits partial days); builder keeps the flag for display only or notes
  it as unused.
- **Expected effect:** reports, 75% warning emails and the at-risk list will
  show lower figures for students who miss slots, and flag more of them.
  The release note must say so.
- One shared function computes a student's figures (slots attended, slots
  expected, working days, leave days, rate) for a date range — rewrite
  `reports._student_figures` to this rule rather than add a new one.
- Switch the four places that ignore leave (`get_student_slot_attendance_data`,
  `get_student_attendance_data`, teacher batch export, bulk-export
  student_summary) to it.
- Fix: `/api/attendance/export/{id}` reads `slot_attendance` only, so manual
  and grievance marks are missing. It must read `attendance` and label
  face vs manual from `is_manual`.
- Fix: bulk-export's holiday query is unscoped (all institutes' holidays);
  scope it to the course/institute.

### 4. Reports

All generated on request (no storage), scoped like existing endpoints:
teachers their own batches, institute admin their institute, super admin
per existing rules.

- **Monthly register** (one batch, one month), PDF and `.xlsx`:
  rows = students (roll no, name), columns = days; cells P / A / L (leave) /
  H (holiday) / blank for non-working days; a partial day shows slots
  attended, e.g. "2/4" (builder's call on format); totals: slots attended,
  slots expected, %.
  PDF landscape A4.
- **Minimum attendance setting:** no stored threshold exists today (75 is a
  code default). Add `min_attendance_pct` on `institutes`, default 75,
  editable on Settings next to `lock_days`; the defaulter list, warning
  emails and at-risk list use it. *(My call.)*
- **Defaulter list** (one batch, date range defaulting to course start →
  today), PDF and `.xlsx`: students below `min_attendance_pct`, with slots
  attended, slots expected, %, sorted lowest first.
- **Attendance certificate** (one student, date range), PDF one page:
  institute name and address (from `institutes`), student name and roll no,
  batch, period, present / working days / %, issue date, signature line.
  Downloadable by teachers/admins and by the student for themselves.
- UI: buttons where the related data already is (teacher batch view,
  admin people/insights, student portal). Builder fits them to existing pages.

## Constraints

- Python/FastAPI, Jinja templates, vanilla JS; follow existing patterns.
- New deps only `reportlab` and `openpyxl`, pinned in requirements.txt.
- Schema changes in a new `migrate_phase14.py`, idempotent, `backup_db` first,
  following earlier phases; update `tests/conftest.py` schema to match.
- Tenancy: reuse `tenancy.py` and the existing `assert_course_allowed` /
  role helpers; tests for cross-batch and cross-institute denial.
- IST dates throughout.

## Left to the builder

Exact endpoint paths, UI placement and wording, `lock_days` range, slot format,
PDF styling, how leave overlapping a present day is displayed, test
layout (follow existing `tests/` style).
