"""Invoices and Credit notes as PDF files (no Flask, no database).

app.py passes ready-made text; everything is escaped here. Fonts are in fonts/: Montserrat for titles, Open Sans
for text, and DejaVu Sans for any character they don't have (e.g. Armenian names).
"""
import io
import os
from itertools import groupby
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

FONTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
INK, MUTED, LINE = colors.HexColor("#262223"), colors.HexColor("#625c5e"), colors.HexColor("#e6e2df")
WIDTH = letter[0] - 36 * mm - 12         # reportlab keeps 6 points inside each margin


def _fonts():
    if "FW" not in pdfmetrics.getRegisteredFontNames():
        for name, file in (("FW", "OpenSans-Regular"), ("FW-Bold", "OpenSans-Bold"), ("FW-Title", "Montserrat-Bold"),
                           ("FB", "DejaVuSans"), ("FB-Bold", "DejaVuSans-Bold")):
            pdfmetrics.registerFont(TTFont(name, os.path.join(FONTS, file + ".ttf")))
        pdfmetrics.registerFontFamily("FW", normal="FW", bold="FW-Bold", italic="FW", boldItalic="FW-Bold")


def _text(s, font="FW"):
    """Escaped, with runs the font can't draw set in the fallback font."""
    has = pdfmetrics.getFont(font).face.charToGlyph
    spare = "FB" if font == "FW" else "FB-Bold"
    out = []
    for missing, run in groupby(str(s or ""), key=lambda c: ord(c) not in has and not c.isspace()):
        run = escape("".join(run)).replace("\n", "<br/>")
        out.append(f'<font name="{spare}">{run}</font>' if missing else run)
    return "".join(out)


def _logo(path):
    """The logo at most 55 x 20 mm, or None if it can't be read."""
    try:
        img = Image(path)
        k = min(55 * mm / img.imageWidth, 20 * mm / img.imageHeight)
        img.drawWidth, img.drawHeight, img.hAlign = img.imageWidth * k, img.imageHeight * k, "LEFT"
        return img
    except Exception:  # noqa: BLE001 - a bad logo must not stop an invoice
        return None


def make(d):
    """d: title, state, business, logo, accent, meta, bill_to, other_title, other, lines, totals, sections, footer.

    lines: (description, note, qty, price, amount); totals: (label, value, "grand" | "save" | ""); sections: (title, text).
    """
    _fonts()
    accent = colors.HexColor(d["accent"])
    base = ParagraphStyle("b", fontName="FW", fontSize=9, leading=12.5, textColor=INK, splitLongWords=1)
    right = ParagraphStyle("r", parent=base, alignment=TA_RIGHT)
    muted = ParagraphStyle("m", parent=base, textColor=MUTED)
    label = ParagraphStyle("l", parent=muted, fontName="FW-Bold", fontSize=7.5, leading=11)
    title = ParagraphStyle("t", parent=right, fontName="FW-Title", fontSize=19, leading=25, textColor=accent)
    state = ParagraphStyle("s", parent=right, fontName="FW-Bold", fontSize=11, leading=16,
                           textColor=colors.HexColor("#1f7a34" if d["state"] == "Paid" else "#b42323"))
    P = lambda s, st=base: Paragraph(_text(s, st.fontName), st)  # noqa: E731
    B = lambda s, st=base: Paragraph(f"<b>{_text(s, 'FW-Bold')}</b>", st)  # noqa: E731
    name = ParagraphStyle("n", parent=base, fontName="FW-Title", fontSize=10.5, leading=14)

    left = [_logo(d["logo"])] if d.get("logo") else []
    left = [x for x in left if x] + [P(d["business"][0], name)] + [P(x) for x in d["business"][1:] if x]
    meta = Table([[P(k, muted), P(v, right)] for k, v in d["meta"]], colWidths=[36 * mm, 42 * mm],
                 style=[("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                        ("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 1)])
    rhs = [P(d["title"].upper(), title)] + ([P(d["state"].upper(), state)] if d["state"] else []) + [meta]
    plain = [("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]
    story = [Table([[left, rhs]], colWidths=[WIDTH - 78 * mm, 78 * mm], style=plain + [("LINEABOVE", (0, 0), (-1, 0), 4, accent),
                                                                                     ("TOPPADDING", (0, 0), (-1, 0), 12)]),
             Spacer(1, 8 * mm)]
    bill = [P("BILL TO", label), B(d["bill_to"][0])] + [P(x) for x in d["bill_to"][1:] if x]
    other = ([P(d["other_title"].upper(), label)] + [P(x) for x in d["other"] if x]) if d.get("other") else []
    story += [Table([[bill, other]], colWidths=[WIDTH / 2, WIDTH / 2], style=plain), Spacer(1, 6 * mm)]

    rows = [[P("DESCRIPTION", label), P("QTY", ParagraphStyle("lr", parent=label, alignment=TA_RIGHT)),
             P("PRICE", ParagraphStyle("lr2", parent=label, alignment=TA_RIGHT)),
             P("AMOUNT", ParagraphStyle("lr3", parent=label, alignment=TA_RIGHT))]]
    for desc, note, qty, price, amount in d["lines"]:
        cell = _text(desc) + (f'<br/><font color="#625c5e" size="8">{_text(note)}</font>' if note else "")
        rows.append([Paragraph(cell, base), P(qty, right), P(price, right), P(amount, right)])
    story.append(Table(rows, colWidths=[WIDTH - 78 * mm, 18 * mm, 30 * mm, 30 * mm], repeatRows=1, style=TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, 0), 1.2, INK), ("LINEBELOW", (0, 1), (-1, -1), .5, LINE),
        ("LEFTPADDING", (0, 0), (0, -1), 0), ("RIGHTPADDING", (-1, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4)])))
    story.append(Spacer(1, 3 * mm))
    green = ParagraphStyle("g", parent=base, textColor=colors.HexColor("#1f7a34"))
    green_r = ParagraphStyle("gr", parent=green, alignment=TA_RIGHT)
    trows, tstyle = [], [("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                         ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]
    for n, (k, v, kind) in enumerate(d["totals"]):
        if kind == "grand":
            trows.append([B(k), B(v, right)])
            tstyle.append(("LINEABOVE", (0, n), (-1, n), 1.2, INK))
        else:
            trows.append([P(k, green), P(v, green_r)] if kind == "save" else [P(k), P(v, right)])
    story.append(KeepTogether(Table(trows, colWidths=[52 * mm, 32 * mm], hAlign="RIGHT", style=tstyle)))
    for head, body in d["sections"]:
        if body:
            part = ([P(head.upper(), label)] if head else []) + [P(body)]
            story += [Spacer(1, 5 * mm)] + part

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("FW", 7.5)
        canvas.setFillColor(MUTED)
        canvas.drawString(18 * mm, 11 * mm, d["footer"][:110])
        canvas.drawRightString(letter[0] - 18 * mm, 11 * mm, f"Page {doc.page}")
        canvas.restoreState()

    out = io.BytesIO()
    SimpleDocTemplate(out, pagesize=letter, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm, bottomMargin=20 * mm,
                      title=d["footer"], author=d["business"][0], lang="en-CA").build(story, onFirstPage=footer, onLaterPages=footer)
    return out.getvalue()
