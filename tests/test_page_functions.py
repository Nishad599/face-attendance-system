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
