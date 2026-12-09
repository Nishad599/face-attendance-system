"""Monthly register, defaulter list and attendance certificate (PDF / Excel).

Every figure comes from reports._student_figures, so it equals what the student page shows.
"""
from calendar import monthrange
from datetime import date, datetime
from io import BytesIO
from xml.sax.saxutils import escape

import reports
import records


def _d(v, default=None):
    try:
        return datetime.strptime(str(v)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return default


def _batch(cur, course_id):
    cur.execute("SELECT c.name, c.start_date, i.name, i.address FROM courses c "
                "LEFT JOIN institutes i ON i.id = c.institute_id WHERE c.id = ?", (course_id,))
    r = cur.fetchone()
    return (r[0], _d(r[1], date(2025, 1, 1)), r[2] or "", r[3] or "") if r else ("", date(2025, 1, 1), "", "")


def _students(cur, course_id):
    cur.execute("SELECT id, student_id, name, joining_date FROM students "
                "WHERE course_id = ? AND status IN ('active','pending_registration') ORDER BY name",
                (course_id,))
    return cur.fetchall()


def _fmt(n):
    return str(int(n)) if float(n) == int(n) else str(n)


def monthly_register(cur, course_id, year, month):
    batch, _, institute, _ = _batch(cur, course_id)
    first = date(year, month, 1)
    last = date(year, month, monthrange(year, month)[1])
    upto = min(last, records.today_ist())
    holidays = reports._holiday_dates(cur, course_id)
    slots = reports.slots_per_day(cur, course_id)
    days = [date(year, month, n) for n in range(1, last.day + 1) if date(year, month, n).weekday() != 6]
    rows = []
    for sid, roll, name, joining in _students(cur, course_id):
        fig = reports._student_figures(cur, sid, first, upto, holidays, joining, slots)
        leave = reports._approved_leave_dates(cur, sid, fig["start"], upto)
        cells = {}
        for d in days:
            if d > upto or d < fig["start"]:
                c = ""
            elif d in holidays:
                c = "H"
            elif d in leave:
                c = "L"
            elif d in fig["per_day"]:
                n = fig["per_day"][d]
                c = "A" if n == 0 else "P" if n >= slots else f"{n}/{slots}"
            else:
                c = ""
            cells[d] = c
        rows.append({"roll_no": roll, "name": name, "cells": cells,
                     "slots_attended": fig["slots_attended"],
                     "slots_expected": fig["slots_expected"], "rate": fig["rate"]})
    return {"institute": institute, "batch": batch, "month_label": first.strftime("%B %Y"),
            "days": days, "rows": rows}


def defaulter_list(cur, course_id, start, end):
    batch, _, institute, _ = _batch(cur, course_id)
    threshold = reports.min_attendance_pct(cur, course_id)
    holidays = reports._holiday_dates(cur, course_id)
    slots = reports.slots_per_day(cur, course_id)
    rows = []
    for sid, roll, name, joining in _students(cur, course_id):
        fig = reports._student_figures(cur, sid, start, end, holidays, joining, slots)
        if fig["slots_expected"] and fig["rate"] < threshold:
            rows.append({"roll_no": roll, "name": name, "slots_attended": fig["slots_attended"],
                         "slots_expected": fig["slots_expected"], "rate": fig["rate"]})
    rows.sort(key=lambda r: r["rate"])
    return {"institute": institute, "batch": batch, "start": start, "end": end,
            "threshold": threshold, "rows": rows}


def certificate(cur, student_db_id, start, end):
    cur.execute("SELECT student_id, name, course_id, joining_date FROM students WHERE id = ?",
                (student_db_id,))
    roll, name, course_id, joining = cur.fetchone()
    batch, _, institute, address = _batch(cur, course_id)
    fig = reports._student_figures(cur, student_db_id, start, end,
                                   reports._holiday_dates(cur, course_id), joining,
                                   reports.slots_per_day(cur, course_id))
    return {"institute": institute, "address": address, "name": name, "roll_no": roll,
            "batch": batch, "start": start, "end": end,
            "slots_attended": fig["slots_attended"], "slots_expected": fig["slots_expected"],
            "working_days": len(fig["working"]), "rate": fig["rate"],
            "issued": records.today_ist()}


# --- renderers -------------------------------------------------------------

def _pdf(story, landscape_page=False):
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.platypus import SimpleDocTemplate
    buf = BytesIO()
    SimpleDocTemplate(buf, pagesize=landscape(A4) if landscape_page else A4,
                      leftMargin=24, rightMargin=24, topMargin=24, bottomMargin=24).build(story)
    return buf.getvalue()


def _table(data, font=8):
    from reportlab.lib import colors
    from reportlab.platypus import Table, TableStyle
    t = Table(data, repeatRows=1)
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
                           ("FONTSIZE", (0, 0), (-1, -1), font),
                           ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey)]))
    return t


def _head(*lines):
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, Spacer
    ss = getSampleStyleSheet()
    out = [Paragraph(escape(str(lines[0])), ss["Title"])]
    out += [Paragraph(escape(str(x)), ss["Normal"]) for x in lines[1:]]
    return out + [Spacer(1, 10)]


def _xlsx(title, header, body):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = title[:31]
    ws.append(header)
    for r in body:
        ws.append(r)
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _register_table(data):
    head = ["Roll", "Name"] + [str(d.day) for d in data["days"]] + ["Slots", "%"]
    body = [[r["roll_no"], r["name"]] + [r["cells"][d] for d in data["days"]]
            + [f"{_fmt(r['slots_attended'])}/{r['slots_expected']}", r["rate"]] for r in data["rows"]]
    return head, body


def register_pdf(data):
    head, body = _register_table(data)
    return _pdf(_head(data["institute"], f"Attendance register: {data['batch']}, {data['month_label']}")
                + [_table([head] + body, 6)], landscape_page=True)


def register_xlsx(data):
    head, body = _register_table(data)
    return _xlsx("Register", head, body)


def _defaulter_table(data):
    head = ["Roll", "Name", "Slots attended", "Slots expected", "Rate %"]
    return head, [[r["roll_no"], r["name"], _fmt(r["slots_attended"]), r["slots_expected"], r["rate"]]
                  for r in data["rows"]]


def defaulters_pdf(data):
    head, body = _defaulter_table(data)
    return _pdf(_head(data["institute"], f"Defaulters: {data['batch']}, {data['start']} to {data['end']}",
                      f"Below {_fmt(data['threshold'])}% attendance")
                + [_table([head] + body, 9)])


def defaulters_xlsx(data):
    head, body = _defaulter_table(data)
    return _xlsx("Defaulters", head, body)


def certificate_pdf(d):
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, Spacer
    n = getSampleStyleSheet()["Normal"]
    n.fontSize, n.leading = 12, 18
    text = (f"This is to certify that <b>{escape(str(d['name']))}</b> (Roll No. {escape(str(d['roll_no']))}) of batch "
            f"<b>{escape(str(d['batch']))}</b> attended {_fmt(d['slots_attended'])} of {d['slots_expected']} "
            f"sessions over {d['working_days']} working days between {d['start']} and {d['end']}, "
            f"an attendance of <b>{d['rate']}%</b>.")
    return _pdf(_head(d["institute"], d["address"], "Attendance Certificate")
                + [Paragraph(text, n), Spacer(1, 30), Paragraph(f"Issued on {d['issued']}", n)])
