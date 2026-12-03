"""Generic report PDF (landscape A4): logo header, filters line, summary boxes, tables with totals, page numbers."""
import os
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import (CondPageBreak, Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table,
                                TableStyle)

from .pdf import BLUE, BLUE_LIGHT, GREY, LOGO, ORANGE, _fonts, _rs

ROW_ALT = colors.HexColor("#f1f5f9")
LINE = colors.HexColor("#cbd5e1")
RED = colors.HexColor("#dc2626")


def money(v):
    """₹ amount without paise when whole (₹1,200), with paise otherwise (₹1,200.50)."""
    s = _rs(v)
    return s[:-3] if s.endswith(".00") else s


class _NumberedCanvas(rl_canvas.Canvas):
    """Adds 'Page x of y' + generated line on every page."""

    def __init__(self, *a, footer_left="", **kw):
        super().__init__(*a, **kw)
        self._saved = []
        self._footer_left = footer_left

    def showPage(self):
        self._saved.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total = len(self._saved)
        for state in self._saved:
            self.__dict__.update(state)
            w, _ = self._pagesize
            self.setFont("DejaVu", 7.5)
            self.setFillColor(GREY)
            self.drawString(12 * mm, 7 * mm, self._footer_left)
            self.drawRightString(w - 12 * mm, 7 * mm, f"Page {self._pageNumber} of {total}")
            super().showPage()
        super().save()


def build_report_pdf(*, settings, title, period, filters=None, tiles=None, sections=None, notes=None,
                     generated_by="", generated_at=""):
    """
    tiles:    [(label, value_text, sub_text_or_None, highlight_bool)]
    sections: [{"heading": str, "headers": [...], "rows": [[...], ...], "widths": [relative widths],
                "right": {col indexes right-aligned}, "total": [...] or None,
                "red_rows": {row indexes to tint red}, "empty": "text when no rows"}]
    """
    _fonts()
    buf = BytesIO()
    pagesize = landscape(A4)
    doc = SimpleDocTemplate(buf, pagesize=pagesize, leftMargin=12 * mm, rightMargin=12 * mm,
                            topMargin=10 * mm, bottomMargin=14 * mm,
                            title=f"{title} — {period}", author=settings.get("company_name", ""))
    W = doc.width
    base = ParagraphStyle("b", fontName="DejaVu", fontSize=8.5, leading=11)
    small = ParagraphStyle("s", parent=base, fontSize=7.5, leading=9.5, textColor=GREY)
    hdr = ParagraphStyle("h", parent=base, fontName="DejaVu-Bold", fontSize=8, leading=10, textColor=colors.white)
    hdr_r = ParagraphStyle("hr", parent=hdr, alignment=TA_RIGHT)
    cell_r = ParagraphStyle("cr", parent=base, alignment=TA_RIGHT)
    bold = ParagraphStyle("bo", parent=base, fontName="DejaVu-Bold")
    bold_r = ParagraphStyle("bor", parent=bold, alignment=TA_RIGHT)
    white_big = ParagraphStyle("wb", parent=base, fontName="DejaVu-Bold", fontSize=15, leading=19, textColor=colors.white)
    white = ParagraphStyle("w", parent=base, fontSize=8, leading=10.5, textColor=colors.HexColor("#dbeafe"))
    white_r = ParagraphStyle("wr", parent=white, alignment=TA_RIGHT)
    white_title = ParagraphStyle("wt", parent=white_big, fontSize=13, leading=16, alignment=TA_RIGHT)

    story = []
    # ---- header band
    comp = [Paragraph(settings.get("company_name") or "", white_big)]
    if settings.get("company_address"):
        comp.append(Paragraph(settings["company_address"].replace("\n", ", "), white))
    if settings.get("company_phone"):
        comp.append(Paragraph(f"Ph: {settings['company_phone']}", white))
    logo = Image(LOGO, width=18 * mm, height=18 * mm) if os.path.exists(LOGO) else ""
    right = [Paragraph(title, white_title), Paragraph(period, white_r)]
    head = Table([[logo, comp, right]], colWidths=[22 * mm, W - 22 * mm - 95 * mm, 95 * mm])
    head.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), BLUE), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (0, 0), 3 * mm), ("RIGHTPADDING", (-1, 0), (-1, 0), 4 * mm),
        ("TOPPADDING", (0, 0), (-1, -1), 2.5 * mm), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5 * mm),
        ("LINEBELOW", (0, 0), (-1, 0), 2.5, ORANGE),
    ]))
    story += [head, Spacer(1, 3 * mm)]

    if filters:
        story.append(Paragraph("<b>Filters:</b> " + " · ".join(filters), small))
        story.append(Spacer(1, 2.5 * mm))

    # ---- summary boxes
    if tiles:
        n = len(tiles)
        cells = []
        for label, value, sub, hi in tiles:
            lab = ParagraphStyle("tl", parent=small, textColor=colors.HexColor("#bfdbfe") if hi else GREY, fontSize=7)
            val = ParagraphStyle("tv", parent=bold, fontSize=12.5, leading=15,
                                 textColor=colors.white if hi else colors.HexColor("#0f172a"))
            sb = ParagraphStyle("ts", parent=small, fontSize=6.8, leading=8.5,
                                textColor=colors.HexColor("#bfdbfe") if hi else GREY)
            cells.append([Paragraph(label.upper(), lab), Paragraph(value, val)] + ([Paragraph(sub, sb)] if sub else []))
        t = Table([cells], colWidths=[W / n] * n)
        st = [("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 5),
              ("BOTTOMPADDING", (0, 0), (-1, -1), 5), ("LEFTPADDING", (0, 0), (-1, -1), 6)]
        for i, (_, _, _, hi) in enumerate(tiles):
            st += [("BOX", (i, 0), (i, 0), 0.6, LINE), ("BACKGROUND", (i, 0), (i, 0), BLUE if hi else colors.white)]
        t.setStyle(TableStyle(st))
        story += [t, Spacer(1, 4 * mm)]

    for note in notes or []:
        story += [Paragraph(note, small), Spacer(1, 1.5 * mm)]

    # ---- tables
    for sec in sections or []:
        heading = Paragraph(f"<b>{sec['heading']}</b>", ParagraphStyle("sh", parent=base, fontSize=10, textColor=BLUE))
        rows = sec.get("rows") or []
        if not rows:
            story += [KeepTogether([heading, Spacer(1, 1.5 * mm), Paragraph(sec.get("empty", "Nothing to show."), small)]),
                      Spacer(1, 4 * mm)]
            continue
        right = set(sec.get("right", ()))
        widths = sec["widths"]
        tw = sum(widths)
        col_w = [W * w / tw for w in widths]
        data = [[Paragraph(h, hdr_r if i in right else hdr) for i, h in enumerate(sec["headers"])]]
        for r in rows:
            data.append([Paragraph("" if v is None else str(v), cell_r if i in right else base) for i, v in enumerate(r)])
        if sec.get("total"):
            data.append([Paragraph("" if v is None else str(v), bold_r if i in right else bold)
                         for i, v in enumerate(sec["total"])])
        t = Table(data, colWidths=col_w, repeatRows=1)
        st = [("BACKGROUND", (0, 0), (-1, 0), BLUE), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
              ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
              ("LINEBELOW", (0, 1), (-1, -1), 0.25, LINE), ("BOX", (0, 0), (-1, -1), 0.5, LINE)]
        for i in range(1, len(rows) + 1):
            if i % 2 == 0:
                st.append(("BACKGROUND", (0, i), (-1, i), ROW_ALT))
        for i in sec.get("red_rows", ()):
            st.append(("BACKGROUND", (0, i + 1), (-1, i + 1), colors.HexColor("#fecaca")))
            st.append(("LINEBEFORE", (0, i + 1), (0, i + 1), 3, RED))
        if sec.get("total"):
            st += [("BACKGROUND", (0, -1), (-1, -1), BLUE_LIGHT), ("LINEABOVE", (0, -1), (-1, -1), 0.8, BLUE)]
        t.setStyle(TableStyle(st))
        story += [CondPageBreak(30 * mm), heading, Spacer(1, 1.5 * mm), t, Spacer(1, 5 * mm)]

    footer = f"{settings.get('company_name', '')} · {title} · {period}"
    if generated_at:
        footer += f" · generated {generated_at}" + (f" by {generated_by}" if generated_by else "")
    doc.build(story, canvasmaker=lambda *a, **kw: _NumberedCanvas(*a, footer_left=footer, **kw))
    return buf.getvalue()


def pdf_response(data, filename):
    from flask import send_file
    from flask import request as _rq
    return send_file(BytesIO(data), mimetype="application/pdf", download_name=filename,
                     as_attachment=_rq.args.get("view") != "1")


def report_meta():
    """settings, generated time (IST) and username for report footers."""
    from flask_login import current_user
    from .models import Setting
    from .utils import now_local
    return {"settings": Setting.get_all(),
            "generated_at": now_local().strftime("%d %b %Y, %I:%M %p"),
            "generated_by": current_user.username if current_user.is_authenticated else ""}
