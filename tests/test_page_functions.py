"""Pages must define every function their markup and boot code call.

The v5 revamp deleted the teacher page's init() and onBatchChange(), and
insights.js read chart variables it never declared: both pages loaded with a
ReferenceError and showed nothing, and no test noticed.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _called_from_markup(html):
    names = set(re.findall(r'on(?:click|change|input|submit)="\s*(?:return\s+)?([A-Za-z_]\w*)\(', html))
    names |= set(re.findall(r'^\s*([A-Za-z_]\w*)\(\);\s*$', html, re.M))  # boot calls like init();
    return names


def _defined(src):
    return set(re.findall(r'function\s+([A-Za-z_]\w*)\s*\(', src))


def test_teacher_page_defines_what_it_calls():
    html = (ROOT / "templates/teacher.html").read_text(encoding="utf-8")
    missing = _called_from_markup(html) - _defined(html)
    assert not missing, f"teacher.html calls undefined functions: {sorted(missing)}"


def test_insights_declares_its_chart_variables():
    js = (ROOT / "static/js/insights.js").read_text(encoding="utf-8")
    used = set(re.findall(r'if \((\w+Chart)\)', js))
    declared = set(re.findall(r'\b(\w+Chart)\s*=\s*null', js))
    assert used and used <= declared, f"undeclared: {sorted(used - declared)}"
    assert re.search(r"^let allStudentsData\b", js, re.M), "allStudentsData is read before anything declares it"


def test_inline_handlers_do_not_splice_names_into_js_strings():
    """A name like D'Souza ended the JS string inside onclick='f(1, "…")' and the
    button did nothing. Names must go in as esc(JSON.stringify(...)) instead."""
    bad = []
    for page in ("teacher.html", "batches.html"):
        html = (ROOT / "templates" / page).read_text(encoding="utf-8")
        for m in re.finditer(r"on(?:click|change)='[^']*\"\$\{esc\(", html):
            bad.append(f"{page}: {m.group(0)[:60]}")
    assert not bad, bad


def test_teacher_page_can_cancel_medical_leave():
    html = (ROOT / "templates/teacher.html").read_text(encoding="utf-8")
    assert "/api/teacher/leaves?status=approved" in html, "modal must list recorded medical leave"
    assert "'/api/teacher/medical-leave/' + id + '/cancel'" in html, "and offer to cancel it"


def test_rate_colours_follow_the_institute_minimum():
    """Colours and the dashboard's floor line read the institute minimum, not a fixed 75."""
    for page in ("dashboard.html", "people.html", "student.html", "teacher.html"):
        html = (ROOT / "templates" / page).read_text(encoding="utf-8")
        hits = re.findall(r"(?:rate|pct|\br)\s*<\s*(?:75|85)\b|y\(75\)|75% floor", html)
        assert not hits, f"{page} still hard-codes the cut-off: {hits}"


def test_pages_build_dates_in_india_time():
    """toISOString() is UTC: between 00:00 and 05:30 IST it gives yesterday's date
    (and the previous month on the 1st)."""
    for f in ("templates/teacher.html", "templates/insights.html", "templates/dashboard.html"):
        src = (ROOT / f).read_text(encoding="utf-8")
        assert "toISOString().slice(0, 7)" not in src and "toISOString().slice(0, 10)" not in src, f


def test_waiting_on_you_rows_open_the_right_place():
    """The queues moved to /approvals; no-face students are a People filter."""
    html = (ROOT / "templates/dashboard.html").read_text(encoding="utf-8")
    block = html[html.index("function renderQueues"):html.index("/* ---------- 3. Today")]
    for anchor in ("#q-leave", "#q-grievances", "#q-corrections", "#q-face", "#q-profile"):
        assert "/approvals" + anchor in block, anchor
    assert "'/teacher'" not in block and "'/register'" not in block
    assert "/people?face=no" in block
    people = (ROOT / "templates/people.html").read_text(encoding="utf-8")
    assert "get('face')" in people, "People must honour ?face=no"
