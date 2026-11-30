"""The customer's receipt as a PDF file they can download.

It is drawn from the SAME template as the paper on screen (templates/partials/receipt_paper.html): the rendered paper is read
line by line and each line is written onto a narrow PDF page. So there is one place that decides what a receipt says, and the
file can never disagree with the screen. Only the small set of classes that template uses is understood ("rc-..."); anything
else is still written, as an ordinary line, so nothing is ever left out.

The PDF fonts have no peso sign, so it is written "PHP" (as on the customer's own pages)."""
from html.parser import HTMLParser
from io import BytesIO

from django.template.loader import render_to_string
from reportlab.lib.colors import HexColor
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas as pdf_canvas

PAGE_WIDTH = 100 * mm
MARGIN = 7 * mm
CONTENT = PAGE_WIDTH - 2 * MARGIN
FONT, BOLD = "Courier", "Courier-Bold"
INK, RED = HexColor("#111111"), HexColor("#b42318")
SIZE, SMALL, NOTE, BIG, TITLE, SHOP = 8.8, 8.0, 7.8, 9.6, 10.2, 11.0
INDENT = 9

_BLOCKS = {"div", "p", "hr"}
_VOID_TAGS = {"hr", "br", "img", "meta", "input", "link"}


class _Node:
    def __init__(self, tag, classes):
        self.tag, self.classes, self.children = tag, classes, []

    def elements(self):
        return [c for c in self.children if isinstance(c, _Node)]

    def text(self):
        parts = []
        for child in self.children:
            parts.append(child.text() if isinstance(child, _Node) else child)
        return "".join(parts)


class _Tree(HTMLParser):
    """The rendered paper as a small tree (style sheets left out)."""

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


def _clean(text):
    """One line of text as the PDF can write it: runs of spaces made one (a deliberate &nbsp; stays), the peso sign as "PHP",
    and anything the font has no letter for as "?"."""
    text = " ".join(text.replace("\xa0", "\x00").split()).replace("\x00", " ").strip()
    text = text.replace("₱", "PHP ")
    return text.encode("cp1252", "replace").decode("cp1252")


def _style(classes, inherited):
    style = dict(inherited)
    if "rc-c" in classes:
        style["center"] = True
    if "rc-small" in classes:
        style["size"] = SMALL
    if "rc-bold" in classes:
        style["bold"] = True
    if "rc-big" in classes:
        style["size"] = BIG
    if "rc-sub" in classes:
        style.update(size=SMALL, indent=INDENT)
    if "rc-shop" in classes:
        style.update(size=SHOP, bold=True, upper=True)
    if "rc-title" in classes:
        style.update(size=TITLE, bold=True, center=True, space=2)
    if "rc-tag" in classes:
        style.update(bold=True, center=True, space=1)
    if "rc-note" in classes:
        style.update(size=NOTE, center=True, space=4)
    return style


def _read(node, style, out):
    classes = node.classes
    if "rc-void" in classes:
        out.append(("stamp",))
        return
    if node.tag == "hr":
        out.append(("rule",))
        return
    style = _style(classes, style)
    if "rc-voidinfo" in classes:
        out.append(("voidbox", _clean(node.text())))
        return
    spans = node.elements()
    if ("rc-row" in classes or "rc-kv" in classes) and len(spans) >= 2:
        kind = "row" if "rc-row" in classes else "kv"
        out.append((kind, _clean(spans[0].text()), _clean(spans[-1].text()), style, "rc-bold" in spans[-1].classes))
        return
    if not any(child.tag in _BLOCKS for child in node.elements()):
        text = _clean(node.text())
        if text:
            out.append(("text", text, style))
        return
    loose = []

    def flush():
        text = _clean("".join(loose))
        loose.clear()
        if text:
            out.append(("text", text, style))

    for child in node.children:
        if isinstance(child, _Node) and (child.tag in _BLOCKS or "rc-void" in child.classes):
            flush()
            _read(child, style, out)
        else:
            loose.append(child.text() if isinstance(child, _Node) else child)
    flush()


def blocks(html):
    """The paper as a list of lines to draw: ("text"|"row"|"kv"|"rule"|"voidbox"|"stamp", ...)."""
    tree = _Tree()
    tree.feed(html)
    out = []
    for node in tree.root.elements():
        _read(node, {}, out)
    return out


def _wrap(text, font, size, width):
    """The text as lines no wider than `width`; a word longer than a whole line is cut."""
    lines, line = [], ""
    for word in text.split(" "):
        trial = f"{line} {word}" if line else word
        if stringWidth(trial, font, size) <= width:
            line = trial
            continue
        if line:
            lines.append(line)
        while stringWidth(word, font, size) > width:
            cut = max(int(width / stringWidth("0", font, size)), 1)
            lines.append(word[:cut])
            word = word[cut:]
        line = word
    lines.append(line)
    return lines


def _layout(items):
    """(drawing steps, total height). A step is (distance below the top of the content, function that draws it there)."""
    steps, y, stamp = [], 0.0, False

    def text_line(top, text, font, size, x, color=INK, center=False):
        def draw(pdf, page_top):
            pdf.setFillColor(color)
            pdf.setFont(font, size)
            if center:
                pdf.drawCentredString(PAGE_WIDTH / 2, page_top - top - size, text)
            else:
                pdf.drawString(x, page_top - top - size, text)
        steps.append(draw)

    for item in items:
        kind = item[0]
        if kind == "stamp":
            stamp = True
        elif kind == "rule":
            y += 6

            def draw(pdf, page_top, top=y):
                pdf.setStrokeColor(INK)
                pdf.setLineWidth(.6)
                pdf.setDash(2.4, 2)
                pdf.line(MARGIN, page_top - top, PAGE_WIDTH - MARGIN, page_top - top)
                pdf.setDash()
            steps.append(draw)
            y += 6
        elif kind == "text":
            _, text, style = item
            font = BOLD if style.get("bold") else FONT
            size = style.get("size", SIZE)
            indent = style.get("indent", 0)
            y += style.get("space", 0)
            if style.get("upper"):
                text = text.upper()
            for line in _wrap(text, font, size, CONTENT - indent):
                text_line(y, line, font, size, MARGIN + indent, center=style.get("center", False))
                y += size * 1.34
        elif kind == "row":
            _, left, right, style, _right_bold = item
            font = BOLD if style.get("bold") else FONT
            size = style.get("size", SIZE)
            right_width = stringWidth(right, font, size)
            room = CONTENT - right_width - 8
            lines = _wrap(left, font, size, room if room > CONTENT * .35 else CONTENT)
            for index, line in enumerate(lines):
                text_line(y, line, font, size, MARGIN)
                if index == 0 and room > CONTENT * .35:
                    text_line(y, right, font, size, PAGE_WIDTH - MARGIN - right_width)
                y += size * 1.34
            if room <= CONTENT * .35:                  # a long value goes on its own line, still at the right edge
                for line in _wrap(right, font, size, CONTENT):
                    text_line(y, line, font, size, PAGE_WIDTH - MARGIN - stringWidth(line, font, size))
                    y += size * 1.34
        elif kind == "kv":
            _, key, value, style, value_bold = item
            size = style.get("size", SIZE)
            font = BOLD if style.get("bold") else FONT
            column = stringWidth("0" * 13, FONT, size)
            value_font = BOLD if value_bold or style.get("bold") else FONT
            keys = _wrap(key, font, size, column - 4)
            values = _wrap(value, value_font, size, CONTENT - column)
            for index in range(max(len(keys), len(values))):
                if index < len(keys):
                    text_line(y, keys[index], font, size, MARGIN)
                if index < len(values):
                    text_line(y, values[index], value_font, size, MARGIN + column)
                y += size * 1.34
        elif kind == "voidbox":
            lines = _wrap(item[1], FONT, NOTE, CONTENT - 10)
            height = len(lines) * NOTE * 1.34 + 8
            y += 6

            def draw(pdf, page_top, top=y, height=height):
                pdf.setStrokeColor(RED)
                pdf.setLineWidth(.8)
                pdf.rect(MARGIN, page_top - top - height, CONTENT, height)
            steps.append(draw)
            inner = y + 4
            for line in lines:
                text_line(inner, line, FONT, NOTE, MARGIN + 5, color=RED)
                inner += NOTE * 1.34
            y += height

    if stamp:
        def draw(pdf, page_top, height=y):
            pdf.saveState()
            pdf.translate(PAGE_WIDTH / 2, page_top - height * .4)
            pdf.rotate(18)
            pdf.setFillColor(RED)
            pdf.setStrokeColor(RED)
            pdf.setFillAlpha(.45)
            pdf.setStrokeAlpha(.45)
            pdf.setLineWidth(2.5)
            pdf.setFont(BOLD, 42)
            width = stringWidth("VOID", BOLD, 42)
            pdf.drawCentredString(0, -14, "VOID")
            pdf.rect(-width / 2 - 12, -24, width + 24, 52)
            pdf.restoreState()
        steps.append(draw)
    return steps, y


def build(payment):
    """The bytes of one receipt as a PDF, from the snapshot saved when it was issued -- always the customer's copy."""
    return _pdf(payment, payment.snapshot or {}, payment.receipt_number)


def build_slip(change):
    """The same for a Gown Change Slip (reservations.models.GownChange)."""
    return _pdf(None, change.snapshot or {}, change.slip_number)


def _pdf(payment, snapshot, number):
    html = render_to_string("partials/receipt_paper.html", {"payment": payment, "r": snapshot, "reprint": 0, "copy_label": "CUSTOMER COPY"})
    steps, height = _layout(blocks(html))
    page_height = height + 2 * MARGIN
    buffer = BytesIO()
    pdf = pdf_canvas.Canvas(buffer, pagesize=(PAGE_WIDTH, page_height), pageCompression=1)
    pdf.setTitle(_clean(f"{snapshot.get('title') or 'Payment Receipt'} {snapshot.get('number') or number}"))
    pdf.setAuthor(_clean((snapshot.get("shop") or {}).get("name") or "Arabela"))
    for step in steps:
        step(pdf, page_height - MARGIN)
    pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def file_name(payment):
    """"Arabela-receipt-PR-2026-0007.pdf"."""
    number = "".join(ch for ch in str(payment.receipt_number or payment.pk) if ch.isalnum() or ch == "-")
    return f"Arabela-receipt-{number}.pdf"


def slip_file_name(change):
    """"Arabela-gown-change-GC-2026-0001.pdf"."""
    number = "".join(ch for ch in str(change.slip_number) if ch.isalnum() or ch == "-")
    return f"Arabela-gown-change-{number}.pdf"
