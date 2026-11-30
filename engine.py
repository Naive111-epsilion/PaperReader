"""Local PDF layout, translation and reading history."""
import hashlib
import os
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from pathlib import Path

import pymupdf


@dataclass
class TextLine:
    text: str
    rect: pymupdf.Rect
    baseline: float
    size: float
    flags: int
    color: int
    alpha: int

    def same_style(self, other):
        return (self.flags == other.flags and self.color == other.color
                and self.alpha == other.alpha and abs(self.size - other.size) < 0.35)


@dataclass
class Paragraph:
    text: str
    rect: pymupdf.Rect
    key: str
    lines: list[TextLine]
    alignment: str


def prose_runs(line):
    """Yield uniform runs; boundaries keep math, superscripts and table gaps in place."""
    if abs(line["dir"][0] - 1) > .001:
        return []
    spans = line["spans"]
    if "@" in "".join(s["text"] for s in spans):
        return []
    pieces = []
    for span in spans:
        text = span["text"]
        font = span["font"].lower()
        math_font = any(name in font for name in ("cmmi", "cmsy", "cmex", "symbol", "math"))
        formula = re.search(r"[=∑∏√∫≈≠≤≥]", text) and not re.search(r"[a-z]{3,}\s+[a-z]{3,}", text, re.I)
        superscript = span["flags"] & 1 and not re.search(r"[A-Za-z]{2,}\s+[A-Za-z]{2,}", text)
        small_caps = (len(spans) > 1 and re.fullmatch(r"[A-Z]{2,8}", text.strip()) and
                      any(other["size"] > span["size"] * 1.1 for other in spans))
        if (math_font or formula or superscript or small_caps or
                span.get("alpha", 255) == 0 or not span.get("char_flags", 16) & 24 or
                re.search(r"@|https?://|arXiv:|doi:", text, re.I) or
                not re.search(r"[A-Za-z]{2}", text) or
                (len(spans) > 1 and re.fullmatch(r"[\s(+,]*[A-Za-z]+\(\s*", text))):
            pieces.append(None)
            continue
        rect = pymupdf.Rect(span["bbox"])
        if rect.is_empty:
            continue
        run = TextLine(text, rect, span["origin"][1], span["size"],
                       span["flags"] & 30, span["color"], span.get("alpha", 255))
        prev = pieces[-1] if pieces else None
        if (prev and prev.same_style(run) and abs(prev.baseline-run.baseline) < 1
                and -1 <= rect.x0-prev.rect.x1 <= run.size * .55):
            prev.text += text
            prev.rect |= rect
        else:
            pieces.append(run)
    return pieces


def extract_page(page):
    paragraphs = []
    middle = page.cropbox.width / 2
    flags = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES
    for block in page.get_text("dict", flags=flags)["blocks"]:
        group = []
        block_lines = block.get("lines", [])
        contact_block = any("@" in s["text"] for line in block_lines for s in line["spans"])
        centers = [(l["bbox"][0] + l["bbox"][2]) / 2 for l in block_lines]
        centered_block = len(centers) > 1 and max(centers) - min(centers) < 2

        def finish():
            if not group:
                return
            bounds = pymupdf.Rect(group[0].rect)
            for line in group[1:]:
                bounds |= line.rect
            text = " ".join(line.text.strip() for line in group)
            text = re.sub(r"(?<=[a-z])[-\u00ad] (?=[a-z])", "", text).strip()
            text = unicodedata.normalize("NFKC", text)
            key = hashlib.sha256(text.encode()).hexdigest()
            center = (bounds.x0 + bounds.x1) / 2
            centered = (centered_block or
                        any(abs(center - middle * fraction) < 3 for fraction in (.5, 1, 1.5)))
            alignment = "center" if centered else "left"
            if len(group) > 1:
                alignment = "left"
                varying_start = max(line.rect.x0 for line in group) - bounds.x0 > 4
                if varying_start and all(abs((l.rect.x0 + l.rect.x1) / 2 - center) < 2 for l in group):
                    alignment = "center"
                elif varying_start and all(bounds.x1 - l.rect.x1 < 2 for l in group):
                    alignment = "right"
                elif len(group) >= 3 and all(bounds.x1 - l.rect.x1 < 3 for l in group[:-1]):
                    alignment = "justify"
            paragraphs.append(Paragraph(text, bounds, key, group.copy(), alignment))
            group.clear()

        for number, line in enumerate(block_lines):
            if number == 0 and contact_block:
                continue
            runs = prose_runs(line)
            if not runs:
                finish()
            for run in runs:
                if run is None:
                    finish()
                    continue
                if group:
                    prev = group[-1]
                    gap = run.baseline - prev.baseline
                    if (not prev.same_style(run) or not .45 * run.size < gap < 1.85 * run.size
                            or min(prev.rect.x1, run.rect.x1) <= max(prev.rect.x0, run.rect.x0)):
                        finish()
                group.append(run)
        finish()

    # A full-width heading or figure caption separates column regions.
    result, band = [], []
    def flush():
        result.extend(sorted(band, key=lambda p: (p.rect.x0 >= middle, p.rect.y0, p.rect.x0)))
        band.clear()

    for item in sorted(paragraphs, key=lambda p: (p.rect.y0, p.rect.x0)):
        if item.rect.x0 < middle - 12 and item.rect.x1 > middle + 12:
            flush()
            result.append(item)
        else:
            band.append(item)
    flush()
    for item in result:
        item.rect = item.rect * page.rotation_matrix
    return result


class Translator:
    HEADINGS = {
        "abstract": "摘要", "introduction": "引言", "background": "背景",
        "methods": "方法", "materials and methods": "材料与方法",
        "results": "结果", "discussion": "讨论", "conclusion": "结论",
        "conclusions": "结论", "references": "参考文献", "appendix": "附录",
        "acknowledgments": "致谢", "acknowledgements": "致谢",
    }

    def __init__(self, directory):
        from ctranslate2 import Translator as LocalModel
        from opencc import OpenCC
        from sentencepiece import SentencePieceProcessor

        self.source = SentencePieceProcessor(model_file=str(directory / "source.spm"))
        self.target = SentencePieceProcessor(model_file=str(directory / "target.spm"))
        self.model = LocalModel(str(directory), device="cpu", compute_type="int8",
                                intra_threads=min(4, os.cpu_count() or 1))
        self.simplified = OpenCC("t2s")

    def translate(self, text):
        heading = self.HEADINGS.get(text.strip().rstrip(":").lower())
        if heading:
            return heading
        # Bibliographic identifiers and short author/contact blocks are best
        # kept verbatim. The model can otherwise invent contact information.
        if text.startswith(("arXiv:", "https://", "http://", "doi:")):
            return text
        if len(text) < 240 and re.search(r"\S+@\S+\.\w+", text):
            return text
        if not re.search(r"[a-zA-Z]{2}", text):
            return text
        # Keep complete sentences together where possible. Hard-split a single
        # oversized sentence on token boundaries so the model never truncates it.
        batches, current = [], []
        for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9(\"'])", text):
            pieces = self.source.encode(sentence, out_type=str)
            if len(current) + len(pieces) > 160 and current:
                batches.append(current)
                current = []
            while len(pieces) > 160:
                batches.append(pieces[:160])
                pieces = pieces[160:]
            current.extend(pieces)
        if current:
            batches.append(current)
        outputs = self.model.translate_batch([tokens + ["</s>"] for tokens in batches],
                                             beam_size=3, max_decoding_length=480)
        parts = [self.target.decode(result.hypotheses[0]).strip() for result in outputs]
        if not parts or any(not part for part in parts):
            raise ValueError("模型返回了空译文，请重试。")
        return self.simplified.convert("".join(parts))


class History:
    def __init__(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / "reader.sqlite3", timeout=10)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS translations_v1
                (key TEXT PRIMARY KEY, chinese TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS positions
                (document TEXT PRIMARY KEY, page INTEGER NOT NULL);
        """)

    def lookup(self, key):
        row = self.db.execute("SELECT chinese FROM translations_v1 WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def save(self, key, chinese):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO translations_v1 VALUES (?, ?)", (key, chinese))

    def position(self, document):
        row = self.db.execute("SELECT page FROM positions WHERE document=?", (document,)).fetchone()
        return row[0] if row else 0

    def bookmark(self, document, page):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO positions VALUES (?, ?)", (document, page))


def fingerprint(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()
