"""Paint translated type into the original PDF's line boxes."""
import pymupdf
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (QColor, QFont, QImage, QPainter, QTextLayout,
                           QTextOption, QTransform)


def raster(page, scale):
    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB)
    return QImage(pix.samples, pix.width, pix.height, pix.stride,
                  QImage.Format.Format_RGB888).copy()


def background(page, paragraphs, scale):
    # Work on one private page. Transparent text-only redactions reveal the
    # original paper, image or vector fill behind the English glyphs.
    with pymupdf.open() as working:
        working.insert_pdf(page.parent, from_page=page.number, to_page=page.number, links=False)
        copy = working[0]
        rotation = copy.rotation
        copy.set_rotation(0)
        for para in paragraphs:
            for line in para.lines:
                r = line.rect
                y = min(r.y1 - r.height * .15, max(r.y0 + r.height * .15, line.baseline - line.size * .25))
                inset = min(.2, r.width / 10)
                copy.add_redact_annot((r.x0 + inset, y - .1, r.x1 - inset, y + .1),
                                      fill=False, cross_out=False)
        copy.apply_redactions(images=0, graphics=0, text=0)
        copy.set_rotation(rotation)
        return raster(copy, scale)


def shape(text, para, font, size):
    layout = QTextLayout(text, font)
    option = QTextOption()
    option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    if para.alignment == "justify":
        option.setAlignment(Qt.AlignmentFlag.AlignJustify)
    layout.setTextOption(option)
    layout.beginLayout()
    lines = []
    fits = True
    for slot in para.lines:
        row = layout.createLine()
        if not row.isValid():
            break
        width = slot.rect.width * 100 / size
        row.setLineWidth(width)
        fits &= row.naturalTextWidth() <= width + .1
        lines.append(row)
    fits &= not layout.createLine().isValid()
    layout.endLayout()
    return layout, lines, fits


def draw_chinese(painter, para, text):
    style = para.lines[0]
    font = QFont("SimSun" if style.flags & 4 else "Microsoft YaHei")
    font.setBold(bool(style.flags & 16))
    font.setItalic(bool(style.flags & 2))
    # Shape at a large design size, then scale to fractional PDF points.
    font.setPixelSize(100)
    size = min(style.size, min(s.rect.height for s in para.lines))
    layout, lines, fits = shape(text, para, font, size)
    if not fits:
        lo, hi = 0.0, size
        for _ in range(12):
            mid = (lo + hi) / 2
            if shape(text, para, font, mid)[2]:
                lo = mid
            else:
                hi = mid
        size = max(lo, .001)
        layout, lines, _ = shape(text, para, font, size)
    color = QColor.fromRgb(style.color)
    color.setAlpha(style.alpha)
    painter.setPen(color)
    glyph_rows = []
    utf16 = text.encode("utf-16-le")
    for slot, row in zip(para.lines, lines):
        r = slot.rect
        scale = size / 100
        extra = max(0, r.width - row.naturalTextWidth() * scale)
        x = r.x0 + {"center": extra / 2, "right": extra}.get(para.alignment, 0)
        # Align Chinese ink around the original baseline and keep descenders
        # inside the original line. No content can extend into a nearby cell.
        ink_height = (row.ascent() + row.descent()) * scale
        y = (r.y0 + r.y1 - ink_height) / 2
        start = row.textStart()
        part = utf16[2*start:2*(start+row.textLength())].decode("utf-16-le")
        glyphs = []
        for char in part:
            end = start + len(char.encode("utf-16-le")) // 2
            left, right = sorted((row.cursorToX(start)[0], row.cursorToX(end)[0]))
            glyphs.append((char, pymupdf.Rect(x+left*scale, r.y0, x+right*scale, r.y1)))
            start = end
        glyph_rows.append(glyphs)
        painter.save()
        painter.setClipRect(QRectF(r.x0, r.y0, r.width, r.height), Qt.ClipOperation.IntersectClip)
        painter.translate(x, y)
        painter.scale(scale, scale)
        row.draw(painter, QPointF(0, 0))
        painter.restore()
    return glyph_rows


class PageLayout:
    def __init__(self, page, paragraphs):
        self.scale = min(2.5, 3200 / max(page.rect.width, page.rect.height, 1))
        self.matrix = page.rotation_matrix * pymupdf.Matrix(self.scale, self.scale)
        self.original = raster(page, self.scale)
        self.image = self.original.copy()
        self.clean = background(page, paragraphs, self.scale) if paragraphs else None
        self.done = set()
        self.translated_rows = {}
        self.rotation = page.rotation_matrix
        self.source_rows = []
        slots = [(i, j, line.rect) for i, para in enumerate(paragraphs) for j, line in enumerate(para.lines)]
        flags = pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES
        for block in page.get_text("rawdict", flags=flags)["blocks"]:
            for line in block["lines"]:
                candidates = [(i, j, box) for i, j, box in slots if box.intersects(pymupdf.Rect(line["bbox"]))]
                row = []
                for span in line["spans"]:
                    for char in span["chars"]:
                        box = pymupdf.Rect(char["bbox"])
                        center = (box.tl + box.br) * .5
                        tag = next(((i,j) for i,j,r in candidates if r.contains(center)), None)
                        row.append((char["c"], box, tag))
                self.source_rows.append(row)

    def glyphs(self, chinese):
        output = []
        seen = set()
        for n, row in enumerate(self.source_rows):
            for char, box, tag in row:
                if chinese and tag in self.translated_rows:
                    if tag not in seen:
                        seen.add(tag)
                        output.extend((c, r * self.rotation, n) for c,r in self.translated_rows[tag])
                else:
                    output.append((char, box * self.rotation, n))
        return output

    def update(self, paragraphs, values):
        ready = [(i, p, values.get(p.key)) for i, p in enumerate(paragraphs)
                 if i not in self.done and values.get(p.key)]
        if not ready:
            return False
        painter = QPainter(self.image)
        try:
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            for index, para, text in ready:
                if text != para.text:
                    painter.resetTransform()
                    # Copy only this run's original line footprints. Pending
                    # translations and neighboring math retain their own pixels.
                    for line in para.lines:
                        r = (line.rect * self.matrix).irect
                        target = QRectF(r.x0, r.y0, r.width, r.height)
                        painter.drawImage(target, self.clean, target)
                    painter.setTransform(QTransform(*self.matrix))
                    rows = draw_chinese(painter, para, text)
                    for j in range(len(para.lines)):
                        self.translated_rows[index,j] = rows[j] if j < len(rows) else []
                self.done.add(index)
        finally:
            painter.end()
        return True
