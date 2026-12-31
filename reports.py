"""PDF pass reports built with ReportLab: a summary followed by the list of passes."""
import io
from collections import Counter, defaultdict
from datetime import datetime

from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import (KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table,
                                TableStyle)

INK = colors.HexColor("#1b1f24")
MUTED = colors.HexColor("#66707a")
LINE = colors.HexColor("#d5dae0")
HEAD_BG = colors.HexColor("#eef1f5")
WARN = colors.HexColor("#9a6700")
WARN_BG = colors.HexColor("#fff6dd")

_ss = getSampleStyleSheet()
S = {
    "org": ParagraphStyle("org", parent=_ss["Normal"], fontName="Helvetica", fontSize=9, textColor=MUTED),
    "title": ParagraphStyle("title", parent=_ss["Title"], fontName="Helvetica-Bold", fontSize=18,
                            alignment=0, spaceAfter=2, textColor=INK, leading=22),
    "h2": ParagraphStyle("h2", parent=_ss["Normal"], fontName="Helvetica-Bold", fontSize=11,
                         textColor=INK, leading=14, spaceBefore=10, spaceAfter=4),
    "label": ParagraphStyle("label", parent=_ss["Normal"], fontName="Helvetica", fontSize=8,
                            textColor=MUTED, leading=10),
    "value": ParagraphStyle("value", parent=_ss["Normal"], fontName="Helvetica-Bold", fontSize=13,
                            textColor=INK, leading=16),
    "cell": ParagraphStyle("cell", parent=_ss["Normal"], fontName="Helvetica", fontSize=8, leading=10),
    "note": ParagraphStyle("note", parent=_ss["Normal"], fontName="Helvetica", fontSize=8,
                           textColor=MUTED, leading=10),
}

# More rows than this and the PDF stops listing passes (the summary still counts them all).
MAX_DETAIL = 3000


def _esc(s):
    return str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _dt(ts):
    return datetime.fromtimestamp(ts).strftime("%a %b %-d, %-I:%M %p") if ts else ""


def _minutes(p):
    if p["ended_at"] and p["started_at"]:
        return (p["ended_at"] - p["started_at"]) / 60
    return None


def _by(p):
    who = p["created_by"] or ""
    who = "kiosk" if who.startswith("kiosk:") else who.split("@")[0]
    if p["approved_by"] and p["approved_by"] != p["created_by"]:
        who += f" · OK {p['approved_by'].split('@')[0]}"
    return who


def _grid(data, widths, align_right=(), zebra=True):
    t = Table(data, colWidths=widths, repeatRows=1)
    style = [("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), 8),
             ("TEXTCOLOR", (0, 0), (-1, 0), MUTED), ("BACKGROUND", (0, 0), (-1, 0), HEAD_BG),
             ("LINEBELOW", (0, 0), (-1, -1), 0.4, LINE), ("VALIGN", (0, 0), (-1, -1), "TOP"),
             ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]
    for c in align_right:
        style.append(("ALIGN", (c, 0), (c, -1), "RIGHT"))
    if zebra:
        for i in range(2, len(data), 2):
            style.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor("#fafbfc")))
    t.setStyle(TableStyle(style))
    return t


def _avg(vals):
    vals = [v for v in vals if v is not None]
    return f"{sum(vals) / len(vals):.1f}" if vals else "—"


def passes_pdf(org_name, title, filters, rows, room_label, generated_by="", student=False):
    """rows: pass dicts (PASS_COLS); filters: [(label, value)]; room_label(row) -> 'Room 104 (LLHS)'.
    student=True leaves out the per-student summary. Returns PDF bytes."""
    buf = io.BytesIO()
    generated = datetime.now().strftime("%b %-d, %Y %-I:%M %p")

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(MUTED)
        canvas.drawString(0.5 * inch, 0.35 * inch,
                          f"{org_name} · {title} · generated {generated}"
                          + (f" by {generated_by}" if generated_by else ""))
        canvas.drawRightString(10.5 * inch, 0.35 * inch, f"Page {doc.page}")
        canvas.restoreState()

    doc = SimpleDocTemplate(buf, pagesize=landscape(letter), leftMargin=0.5 * inch, rightMargin=0.5 * inch,
                            topMargin=0.5 * inch, bottomMargin=0.6 * inch, title=title, author=org_name)
    out = [Paragraph(_esc(org_name), S["org"]), Paragraph(_esc(title), S["title"]),
           Paragraph(" · ".join(f"<b>{_esc(k)}:</b> {_esc(v)}" for k, v in filters), S["note"]),
           Spacer(1, 10)]

    used = [p for p in rows if p["status"] in ("active", "ended")]
    mins = [_minutes(p) for p in used]
    overdue = [p for p in used if _minutes(p) is not None and p["max_minutes"]
               and _minutes(p) > p["max_minutes"]]
    stats = [("PASSES", len(used)), ("STUDENTS", len({p["sid"] for p in used})),
             ("AVG MINUTES OUT", _avg(mins)), ("OVER TIME LIMIT", len(overdue)),
             ("DENIED / CANCELLED", sum(1 for p in rows if p["status"] in ("denied", "cancelled"))),
             ("AUTO-ENDED", sum(1 for p in rows if p["ended_by"] == "auto"))]
    tiles = Table([[Paragraph(k, S["label"]) for k, _ in stats],
                   [Paragraph(str(v), S["value"]) for _, v in stats]], colWidths=[1.65 * inch] * 6)
    tiles.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.6, LINE), ("BACKGROUND", (0, 0), (-1, -1), HEAD_BG),
                               ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    out.append(tiles)

    if used:
        # Summary tables side by side: destinations, rooms, and (unless one student) students.
        dest = defaultdict(list)
        for p in used:
            dest[p["dest"]].append(_minutes(p))
        t_dest = [["Destination", "Passes", "Avg min"]] + [
            [_esc(k), len(v), _avg(v)] for k, v in sorted(dest.items(), key=lambda kv: -len(kv[1]))]
        rooms = Counter(room_label(p) or "(staff pass, no room)" for p in used)
        t_room = [["From room", "Passes"]] + [[Paragraph(_esc(k), S["cell"]), n] for k, n in rooms.most_common(12)]
        blocks = [[Paragraph("By destination", S["h2"]), _grid(t_dest, [1.6 * inch, 0.6 * inch, 0.6 * inch], (1, 2))],
                  [Paragraph("Top rooms", S["h2"]), _grid(t_room, [2.3 * inch, 0.6 * inch], (1,))]]
        if not student:
            stu = Counter((p["last_name"], p["first_name"], p["stu_id"], p["grade"]) for p in used)
            t_stu = [["Student", "ID", "Gr", "Passes"]] + [
                [Paragraph(_esc(f"{ln}, {fn}"), S["cell"]), _esc(sid), _esc(gr), n]
                for (ln, fn, sid, gr), n in stu.most_common(12)]
            blocks.append([Paragraph("Most passes", S["h2"]),
                           _grid(t_stu, [1.6 * inch, 0.75 * inch, 0.3 * inch, 0.55 * inch], (3,))])
        # Each block is [heading, table], stacked inside its cell.
        side = Table([[[b[0], b[1]] for b in blocks]],
                     colWidths=[3.2 * inch, 3.3 * inch, 3.5 * inch][:len(blocks)], hAlign="LEFT")
        side.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
        out.append(side)

    # The passes themselves.
    out.append(Paragraph("Passes", S["h2"]))
    if not rows:
        out.append(Paragraph("No passes match.", S["note"]))
    else:
        shown = rows[:MAX_DETAIL]
        data = [["When", "Student", "ID", "Gr", "From", "Pd", "To", "Min", "Status", "By"]]
        flags = []
        for i, p in enumerate(shown, start=1):
            m = _minutes(p)
            status = p["status"] + (" (auto)" if p["ended_by"] == "auto" else "")
            data.append([_dt(p["requested_at"]), Paragraph(_esc(f"{p['last_name']}, {p['first_name']}"), S["cell"]),
                         _esc(p["stu_id"]), _esc(p["grade"]), Paragraph(_esc(room_label(p)), S["cell"]),
                         _esc(p["period_code"]), Paragraph(_esc(p["dest"]), S["cell"]),
                         f"{m:.0f}" if m is not None else "", status,
                         Paragraph(_esc(_by(p)), S["cell"])])
            if m is not None and p["max_minutes"] and m > p["max_minutes"]:
                flags.append(i)
        t = _grid(data, [1.45 * inch, 1.55 * inch, 0.7 * inch, 0.3 * inch, 1.5 * inch, 0.35 * inch,
                         1.0 * inch, 0.4 * inch, 0.9 * inch, 1.85 * inch], (7,))
        for i in flags:   # over the destination's time limit
            t.setStyle(TableStyle([("BACKGROUND", (7, i), (7, i), WARN_BG), ("TEXTCOLOR", (7, i), (7, i), WARN)]))
        out.append(t)
        if len(rows) > MAX_DETAIL:
            out.append(Spacer(1, 6))
            out.append(Paragraph(f"Showing the first {MAX_DETAIL:,} of {len(rows):,} passes. "
                                 "Narrow the dates or download the CSV for the full list.", S["note"]))
        out.append(Spacer(1, 6))
        out.append(KeepTogether(Paragraph("Minutes shaded = over that destination's time limit. "
                                          "“auto” = left open and closed automatically at the end of the day.",
                                          S["note"])))
    doc.build(out, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()
