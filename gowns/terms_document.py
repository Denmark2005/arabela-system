"""The Terms and Conditions as a PDF the customer can download and read.

It is drawn from the SAME templates as the page and the pop-up (templates/partials/terms_summary.html and terms_body.html, with the owner's current
amounts), so there is one place that says what the rules are and the file can never disagree with the screen. Headings, paragraphs, lists and the
small example tables are understood; decoration (the free-days dots) is left out.

The PDF fonts have no peso sign, so it is written "PHP"."""
from html.parser import HTMLParser
from io import BytesIO
from xml.sax.saxutils import escape

from django.template.loader import render_to_string
from reportlab.lib.colors import HexColor
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import CondPageBreak, HRFlowable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from accounts import terms

TITLE = "Terms and Conditions"
SHOP = "Arabela Gown Rental"
MARGIN = 20 * mm
WIDTH = A4[0] - 2 * MARGIN
INK, GREY, SOFT, LINE = HexColor("#1b1c1c"), HexColor("#615e57"), HexColor("#f7f6f3"), HexColor("#dedbd4")

_BODY = ParagraphStyle("body", fontName="Helvetica", fontSize=9.6, leading=14.2, textColor=INK, spaceAfter=6)
_STYLES = {
    "body": _BODY,
    "shop": ParagraphStyle("shop", _BODY, fontName="Helvetica-Bold", fontSize=8.4, textColor=GREY, spaceAfter=2),
    "title": ParagraphStyle("title", _BODY, fontName="Helvetica-Bold", fontSize=18, leading=23, spaceAfter=2),
    "version": ParagraphStyle("version", _BODY, fontSize=8.6, textColor=GREY, spaceAfter=10),
    "h": ParagraphStyle("h", _BODY, fontName="Helvetica-Bold", fontSize=12, leading=16, spaceBefore=6, spaceAfter=6),
    "sub": ParagraphStyle("sub", _BODY, fontName="Helvetica-Bold", fontSize=8.2, textColor=GREY, spaceBefore=4, spaceAfter=3),
    "li": ParagraphStyle("li", _BODY, leftIndent=16, bulletIndent=3, spaceAfter=3.5),
    "cell": ParagraphStyle("cell", _BODY, fontSize=8.8, leading=12.4, spaceAfter=0),
    "amount": ParagraphStyle("amount", _BODY, fontSize=8.8, leading=12.4, spaceAfter=0, alignment=TA_RIGHT),
    "end": ParagraphStyle("end", _BODY, fontSize=8.2, textColor=GREY, spaceBefore=10),
}
_VOID_TAGS = {"br", "hr", "img", "meta", "input", "link"}


class _Node:
    def __init__(self, tag, classes):
        self.tag, self.classes, self.children = tag, classes, []

    def elements(self):
        return [c for c in self.children if isinstance(c, _Node)]


class _Tree(HTMLParser):
    """The rendered templates as a small tree (style sheets left out)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("root", set())
        self.stack = [self.root]
        self.skipping = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self.skipping += 1
            return
        node = _Node(tag, set((dict(attrs).get("class") or "").split()))
        self.stack[-1].children.append(node)
        if tag not in _VOID_TAGS:
            self.stack.append(node)

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self.skipping = max(self.skipping - 1, 0)
            return
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data):
        if not self.skipping:
            self.stack[-1].children.append(data)


def _letters(text):
    """Only what the PDF's font can write: the peso sign as "PHP", the minus sign as a hyphen, anything else unknown as "?"."""
    text = text.replace("₱", "PHP ").replace("−", "-")
    return text.encode("cp1252", "replace").decode("cp1252")


def _inline(node):
    """The words of one block as Paragraph markup: bold kept, line breaks kept, spaces made single."""
    parts = []
    for child in node.children:
        if not isinstance(child, _Node):
            parts.append(escape(_letters(child)))
        elif child.tag == "br":
            parts.append("<br/>")
        elif child.tag in ("strong", "b") or "terms-strong" in child.classes:
            parts.append(f"<b>{_inline(child)}</b>")
        else:
            parts.append(_inline(child))
    return "".join(parts)


def _words(node):
    return " ".join(_inline(node).split())


def _table(node):
    rows = []

    def collect(part):
        for child in part.elements():
            if child.tag == "tr":
                cells = [c for c in child.elements() if c.tag == "td"]
                if cells:
                    rows.append([Paragraph(_words(c), _STYLES["amount" if index else "cell"]) for index, c in enumerate(cells)])
            else:
                collect(child)

    collect(node)
    if not rows:
        return []
    table = Table(rows, colWidths=[WIDTH * .66, WIDTH * .34], hAlign="LEFT")
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), SOFT), ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, -2), .4, LINE),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    return [table, Spacer(1, 7)]


def _flow(node, out):
    """Turn the tree into the PDF's blocks, in reading order."""
    for child in node.elements():
        classes = child.classes
        if "terms-days" in classes or "ara-terms__num" in classes:
            continue
        if child.tag == "h2":
            number = next((c for c in child.elements() if "terms-n" in c.classes), None)
            rest = _Node("h2", set())
            rest.children = [c for c in child.children if c is not number]
            lead = f"{_words(number)}&nbsp;&nbsp; " if number is not None else ""
            out.append(CondPageBreak(28 * mm))                      # a heading never sits alone at the foot of a page
            out.append(Paragraph(lead + _words(rest), _STYLES["h"]))
        elif child.tag == "p":
            if "ara-terms__keys-title" in classes:
                out.append(Paragraph(_words(child), _STYLES["h"]))
            elif classes & {"terms-sub", "terms-example-title"}:
                out.append(CondPageBreak(22 * mm))
                out.append(Paragraph(_words(child).upper().replace("<B>", "<b>").replace("</B>", "</b>").replace("<BR/>", "<br/>"), _STYLES["sub"]))
            else:
                out.append(Paragraph(_words(child), _STYLES["body"]))
        elif child.tag in ("ul", "ol"):
            for number, item in enumerate((c for c in child.elements() if c.tag == "li"), start=1):
                paragraph = next((c for c in item.elements() if c.tag == "p"), item)
                out.append(Paragraph(_words(paragraph), _STYLES["li"], bulletText=f"{number}." if child.tag == "ol" else "•"))
        elif child.tag == "table":
            out.extend(_table(child))
        elif child.tag == "article":
            out.append(HRFlowable(width="100%", thickness=.5, color=LINE, spaceBefore=8, spaceAfter=4))
            _flow(child, out)
        else:
            _flow(child, out)


def _page_number(canvas, document):
    canvas.saveState()
    canvas.setFont("Helvetica", 8)
    canvas.setFillColor(GREY)
    canvas.drawString(MARGIN, 11 * mm, f"{SHOP} - {TITLE}, version of {terms.label()}")
    canvas.drawRightString(A4[0] - MARGIN, 11 * mm, f"Page {document.page}")
    canvas.restoreState()


def build(request):
    """The bytes of the PDF, with the amounts the website shows right now."""
    tree = _Tree()
    tree.feed(render_to_string("partials/terms_document.html", request=request))
    tree.close()
    story = [Paragraph(SHOP.upper(), _STYLES["shop"]), Paragraph(TITLE, _STYLES["title"]),
             Paragraph(f"Version of {terms.label()}", _STYLES["version"])]
    _flow(tree.root, story)
    story.append(Paragraph(f"End of the Terms and Conditions - Version of {terms.label()}", _STYLES["end"]))
    buffer = BytesIO()
    document = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=MARGIN, rightMargin=MARGIN, topMargin=MARGIN - 4 * mm,
                                 bottomMargin=MARGIN, title=f"{SHOP} - {TITLE}", author=SHOP, pageCompression=1)
    document.build(story, onFirstPage=_page_number, onLaterPages=_page_number)
    return buffer.getvalue()


def file_name():
    """"Arabela-Terms-and-Conditions-2026-11-30.pdf"."""
    return f"Arabela-Terms-and-Conditions-{terms.TERMS_UPDATED_ON:%Y-%m-%d}.pdf"
