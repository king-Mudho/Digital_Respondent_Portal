"""The Reports screen as a PDF (PI, 5 Dec 2026).

Built from the same payload as the screen (apps.dashboards.reports.build_report), so the two never disagree. Counts
and rates only: no respondent, organisation or RA is named, so the file can be circulated to supervisors as it is.
Never includes an ABI score, band or financing language (AGENTS.md ground rules 2 and 3).
"""

import io
from datetime import date, datetime
from xml.sax.saxutils import escape

from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

HEADER = colors.HexColor("#1B365D")
MUTED = colors.HexColor("#5B6573")
RULE = colors.HexColor("#D5DAE1")
SHADE = colors.HexColor("#F2F4F7")

# The same plain names the Reports screen gives the automated QA rules (frontend/app/admin/reports/page.tsx).
RULE_LABELS = {
    "min_plausible_duration_seconds": "Completed implausibly fast",
    "max_plausible_duration_seconds": "Took implausibly long",
    "hard_stop_missing_required_fields": "Required answers missing",
    "max_missing_optional_fields_percent": "Too many optional answers missing",
    "duplicate_master_id_window_hours": "Possible duplicate for the organisation",
    "repeat_for_organisation": "Second questionnaire for this organisation",
}

RANGE_LABELS = {"7": "the last 7 days", "30": "the last 30 days", "90": "the last 90 days", "all": "all time"}


def _styles():
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle("t", parent=base["Title"], fontSize=16, textColor=HEADER, alignment=0, spaceAfter=2),
        "sub": ParagraphStyle("s", parent=base["Normal"], fontSize=8.5, textColor=MUTED, leading=11),
        "h": ParagraphStyle("h", parent=base["Heading2"], fontSize=11, textColor=HEADER, spaceBefore=8, spaceAfter=4),
        "cell": ParagraphStyle("c", parent=base["Normal"], fontSize=8.5, leading=10.5),
        "kpi_label": ParagraphStyle("kl", parent=base["Normal"], fontSize=7.5, textColor=MUTED, leading=9),
        "kpi_value": ParagraphStyle("kv", parent=base["Normal"], fontSize=15, leading=18, textColor=HEADER),
        "kpi_note": ParagraphStyle("kn", parent=base["Normal"], fontSize=7, textColor=MUTED, leading=8.5),
    }


def _num(v) -> str:
    return "—" if v is None else f"{v:,}" if isinstance(v, int) else str(v)


def _pct(v) -> str:
    return "—" if v is None else f"{round(float(v) * 100)}%"


def _money(v) -> str:
    return "—" if v in (None, "") else f"US${float(v):,.2f}"


def _short(iso: str | None) -> str:
    return date.fromisoformat(iso[:10]).strftime("%d %b %Y") if iso else ""


def _table(rows, widths, st, *, numeric_from=1):
    right = ParagraphStyle("r", parent=st["cell"], alignment=2)
    cell = lambda i, c, bold=False: Paragraph(f"<b>{escape(str(c))}</b>" if bold else escape(str(c)),  # noqa: E731
                                              right if i >= numeric_from else st["cell"])
    data = [[cell(i, c, True) for i, c in enumerate(rows[0])]] + [[cell(i, c) for i, c in enumerate(r)] for r in rows[1:]]
    t = Table(data, colWidths=widths, repeatRows=1)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), SHADE),
        ("LINEBELOW", (0, 0), (-1, -1), 0.4, RULE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 2.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
    ]))
    return t


def _section(title, flowable, st):
    return KeepTogether([Paragraph(escape(title), st["h"]), flowable])


def build_report_pdf(report: dict) -> bytes:
    st = _styles()
    k = report["kpis"]
    rng = report["range"]
    range_label = RANGE_LABELS.get(str(rng["key"]), f"the last {rng['days']} days")
    generated = timezone.localtime(datetime.fromisoformat(report["generated_at"]))
    width = A4[0] - 30 * mm

    story = [
        Paragraph("ABF-FST Digital Respondent Portal — Fieldwork report", st["title"]),
        Paragraph(escape(
            f"Fieldwork progress, reach and data quality. Counts and rates only. Case progress is cumulative; time-based "
            f"figures cover {range_label}" + (f" (since {_short(rng['since'])})" if rng.get("since") else "")
            + f". Generated {generated:%d %b %Y, %H:%M}."), st["sub"]),
        Spacer(1, 6),
    ]

    pilot = lambda key: f" · plus {k[key]} ZAS 2026 pilot" if k.get(key) else ""  # noqa: E731
    kpis = [
        ("Questionnaires submitted", _num(k["cases_submitted"]), f"of {_num(k['sample_target'])} Main cases"),
        ("Passed QA", _num(k["cases_qa_passed"]), f"{_pct(k['completion_rate'])} of the target{pilot('quan_pilot')}"),
        ("Response rate", _pct(k["response_rate"]), f"{_num(k['cases_submitted'])} of {_num(k['cases_invited'])} invited cases"),
        ("Median completion time", "—" if k["median_completion_minutes"] is None else f"{round(k['median_completion_minutes'])} min",
         f"{_num(k['submissions_in_range'])} submissions, {range_label}"),
        ("Follow-ups sent", _num(k["follow_ups_sent_in_range"]), range_label),
        ("Withdrawals", _num(k["withdrawals"]), "all time"),
        ("Reserves activated", _num(k["reserves_activated"]), "all time"),
        ("Fieldwork cost", _money(k["cost_total"]), f"{_money(k['cost_per_qa_passed'])} per questionnaire passed QA"),
        ("KIIs completed", _num(k["kii_completed"]), f"Target {_num(k['kii_target'])}{pilot('kii_pilot')}"),
        ("Documents included", _num(k["documents_included"]), f"Target {_num(k['documents_target'])}{pilot('documents_pilot')}"),
    ]
    cells = [[Paragraph(escape(a), st["kpi_label"]), Paragraph(escape(b), st["kpi_value"]), Paragraph(escape(c), st["kpi_note"])]
             for a, b, c in kpis]
    grid = [cells[i:i + 4] + [""] * (4 - len(cells[i:i + 4])) for i in range(0, len(cells), 4)]
    kt = Table(grid, colWidths=[width / 4] * 4)
    kt.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.4, RULE), ("INNERGRID", (0, 0), (-1, -1), 0.4, RULE),
                            ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 4),
                            ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    story.append(kt)

    top = report["funnel"][0]["cases"] or 0
    story.append(_section("From sample to passed QA (Main cases)", _table(
        [["Stage", "Cases", "Share of sample"]] + [[f["label"], _num(f["cases"]), _pct(f["cases"] / top if top else None)]
                                                     for f in report["funnel"]], [width * .5, width * .25, width * .25], st), st))

    wf = [w for w in report["workflow"] if w["cases"]]
    story.append(_section("Where Main cases stand now", _table(
        [["Workflow status", "Cases"]] + [[w["label"], _num(w["cases"])] for w in wf], [width * .75, width * .25], st), st))

    for key, title in (("province", "By province"), ("actor_family", "By actor family"), ("size_class", "By size")):
        rows = report["breakdowns"].get(key) or []
        story.append(_section(title, _table(
            [["", "Cases", "Invited", "Submitted", "Passed QA", "Response rate"]]
            + [[r["label"], _num(r["cases"]), _num(r["invited"]), _num(r["submitted"]), _num(r["qa_passed"]),
                _pct(r["response_rate"])] for r in rows],
            [width * .35] + [width * .13] * 5, st), st))

    modes = report.get("administration_modes") or []
    if modes:
        story.append(_section(f"How questionnaires were completed ({range_label})", _table(
            [["Mode", "Submissions"]] + [[m["label"], _num(m["submissions"])] for m in modes], [width * .75, width * .25], st), st))

    hist = report.get("duration_histogram") or []
    if hist:
        th = report.get("duration_thresholds_minutes") or {}
        note = ""
        if th.get("min") or th.get("max"):
            note = f" — QA plausible range {round(th['min'] or 0)}–{round(th['max'] or 0)} min"
        story.append(_section(f"Completion time ({range_label}){note}", _table(
            [["Minutes", "Submissions"]] + [[h["bucket"], _num(h["submissions"])] for h in hist], [width * .75, width * .25], st), st))

    qa = report.get("qa") or {}
    story.append(_section(f"QA outcomes — questionnaires received in {range_label}, by current QA state", _table(
        [["Outcome", "Questionnaires"]] + [[o["label"], _num(o["count"])] for o in qa.get("outcomes", [])]
        + [[f"Automated flag: {RULE_LABELS.get(f['rule'], f['rule'].replace('_', ' '))}", _num(f["count"])]
           for f in qa.get("flags", [])],
        [width * .75, width * .25], st), st))

    contact = (report.get("contact") or {}).get("outcomes") or []
    if contact:
        story.append(_section(f"Contact attempts ({range_label})", _table(
            [["Outcome", "Attempts"]] + [[c["label"], _num(c["count"])] for c in contact], [width * .75, width * .25], st), st))

    story.append(_section("Key informant interviews", _table(
        [["Status", "KIIs"]] + [[r["label"], _num(r["count"])] for r in report.get("kii", [])], [width * .75, width * .25], st), st))
    story.append(_section("Documentary evidence", _table(
        [["Status", "Documents"]] + [[r["label"], _num(r["count"])] for r in report.get("documents", [])],
        [width * .75, width * .25], st), st))

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(MUTED)
        canvas.drawString(15 * mm, 10 * mm, "ABF-FST research data collection — counts and rates only, no respondent is named.")
        canvas.drawRightString(A4[0] - 15 * mm, 10 * mm, f"Page {doc.page}")
        canvas.restoreState()

    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=14 * mm, bottomMargin=16 * mm,
                      title="ABF-FST fieldwork report", author="ABF-FST Digital Respondent Portal").build(
        story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()
