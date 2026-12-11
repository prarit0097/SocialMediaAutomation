"""One-page branded PDF for a free Instagram audit."""

from datetime import datetime
from io import BytesIO

from reportlab.lib.colors import HexColor, white
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import simpleSplit
from reportlab.pdfgen import canvas

NAVY = HexColor("#173548")
AMBER = HexColor("#bf7441")
SAGE = HexColor("#6d8e7e")
INK = HexColor("#152230")
MUTED = HexColor("#647687")
TRACK = HexColor("#ece4d8")
SOFT = HexColor("#fcf8f3")


def _latin(text) -> str:
    # shortcut: built-in Helvetica only covers Latin-1, so emoji/Indic text is dropped; embed a TTF font if needed.
    return str(text or "").encode("latin-1", "ignore").decode("latin-1").strip()


def _wrap(c, text, x, y, width, font="Helvetica", size=10, leading=14, color=INK, max_lines=6):
    c.setFont(font, size)
    c.setFillColor(color)
    for line in simpleSplit(_latin(text), font, size, width)[:max_lines]:
        c.drawString(x, y, line)
        y -= leading
    return y


def build_audit_pdf(report: dict, report_url: str) -> bytes:
    buf = BytesIO()
    w, h = A4
    c = canvas.Canvas(buf, pagesize=A4)
    c.setTitle(f"Instagram audit @{_latin(report.get('username'))} - Made with Postzyo")
    c.setAuthor("Postzyo")
    m = 40

    # Header band
    c.setFillColor(NAVY)
    c.rect(0, h - 120, w, 120, stroke=0, fill=1)
    c.setFillColor(white)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(m, h - 36, "POSTZYO  |  FREE INSTAGRAM AUDIT")
    c.setFont("Helvetica-Bold", 24)
    c.drawString(m, h - 70, f"@{_latin(report.get('username'))}")
    c.setFont("Helvetica", 11)
    try:
        audited = datetime.fromisoformat(report.get("audited_at", "")).strftime("%d %b %Y")
    except ValueError:
        audited = ""
    c.drawString(m, h - 92, _latin(f"{report.get('name') or ''}   Audited {audited}"))

    # Score circle
    cx, cy, r = w - m - 48, h - 60, 42
    c.setFillColor(AMBER)
    c.circle(cx, cy, r, stroke=0, fill=1)
    c.setFillColor(white)
    c.setFont("Helvetica-Bold", 28)
    c.drawCentredString(cx, cy - 4, str(report.get("score", 0)))
    c.setFont("Helvetica", 9)
    c.drawCentredString(cx, cy - 20, f"/100  {_latin(report.get('grade'))}")

    # Key stats
    y = h - 160
    stats = [
        ("Followers", f"{report.get('followers', 0):,}"),
        ("Engagement rate", f"{report.get('engagement_rate', 0)}%"),
        ("Posts / week", str(report.get("posts_per_week", 0))),
        ("Avg likes", f"{report.get('avg_likes', 0):,}"),
    ]
    box_w = (w - 2 * m - 30) / 4
    for i, (label, value) in enumerate(stats):
        x = m + i * (box_w + 10)
        c.setFillColor(SOFT)
        c.roundRect(x, y - 22, box_w, 52, 8, stroke=0, fill=1)
        c.setFillColor(INK)
        c.setFont("Helvetica-Bold", 16)
        c.drawString(x + 10, y + 8, value)
        c.setFillColor(MUTED)
        c.setFont("Helvetica", 9)
        c.drawString(x + 10, y - 10, label)

    # Score breakdown bars
    y -= 60
    c.setFillColor(INK)
    c.setFont("Helvetica-Bold", 13)
    c.drawString(m, y, "Score breakdown")
    y -= 22
    bar_x, bar_w = m + 150, w - 2 * m - 200
    for row in report.get("breakdown", []):
        c.setFillColor(INK)
        c.setFont("Helvetica", 10)
        c.drawString(m, y, _latin(row["label"]))
        c.setFillColor(TRACK)
        c.roundRect(bar_x, y - 2, bar_w, 9, 4, stroke=0, fill=1)
        share = row["points"] / row["max"] if row["max"] else 0
        if share > 0:
            c.setFillColor(SAGE if share >= 0.6 else AMBER)
            c.roundRect(bar_x, y - 2, max(9, bar_w * share), 9, 4, stroke=0, fill=1)
        c.setFillColor(MUTED)
        c.drawRightString(w - m, y, f"{row['points']}/{row['max']}")
        y -= 20

    # Best times
    y -= 10
    c.setFillColor(INK)
    c.setFont("Helvetica-Bold", 13)
    c.drawString(m, y, "Best time to post (IST)")
    y -= 18
    if report.get("best_days"):
        text = f"Best days: {', '.join(report['best_days'])}.   Best hours: {', '.join(report.get('best_slots') or [])}."
    else:
        text = "Not enough recent posts to find a reliable pattern yet. Post consistently for a few weeks and run the audit again."
    y = _wrap(c, text, m, y, w - 2 * m)

    # Tips
    y -= 10
    c.setFillColor(INK)
    c.setFont("Helvetica-Bold", 13)
    c.drawString(m, y, "What to improve")
    y -= 18
    for i, tip in enumerate(report.get("tips", []), start=1):
        c.setFillColor(AMBER)
        c.setFont("Helvetica-Bold", 10)
        c.drawString(m, y, f"{i}.")
        y = _wrap(c, tip, m + 16, y, w - 2 * m - 16, max_lines=3) - 4

    # Top posts
    if report.get("top_posts") and y > 190:
        y -= 8
        c.setFillColor(INK)
        c.setFont("Helvetica-Bold", 13)
        c.drawString(m, y, "Top recent posts")
        y -= 18
        for post in report["top_posts"]:
            likes = "hidden" if post.get("likes") is None else f"{post['likes']:,}"
            line = f"{likes} likes, {post.get('comments', 0)} comments  -  {post.get('caption') or '(no caption)'}"
            y = _wrap(c, line, m, y, w - 2 * m, size=9, leading=12, color=MUTED, max_lines=2) - 4

    # Footer branding
    c.setFillColor(NAVY)
    c.rect(0, 0, w, 56, stroke=0, fill=1)
    c.setFillColor(white)
    c.setFont("Helvetica-Bold", 12)
    c.drawString(m, 32, "Made with Postzyo")
    c.setFont("Helvetica", 9)
    c.drawString(m, 16, "Schedule, plan and grow your Facebook and Instagram at postzyo.com")
    c.drawRightString(w - m, 24, _latin(report_url)[:90])
    c.linkURL(report_url, (w - m - 260, 10, w - m, 40))

    c.showPage()
    c.save()
    return buf.getvalue()
