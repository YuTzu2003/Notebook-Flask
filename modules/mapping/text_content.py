"""Comparable PDF text with character positions retained for highlighting."""
import re
import unicodedata

import pymupdf as fitz

# Symbol fonts store pictures at ordinary character codes, and exports disagree
# on both the font name (Wingdings, Wingdings-Regular, ABCDEF+Wingdings) and
# whether the code is raw or moved to the private-use area (U+F0xx). Glyphs are
# therefore looked up by font family and code. Only normalize inside a symbol
# font: a real pound sign in a text font must stay a pound sign. Glyphs not
# listed here are kept as they are, so an unknown symbol is never hidden.
SYMBOL_GLYPHS = {
    "wingdings": {0x20: "", 0x6C: "•", 0x6E: "■", 0x75: "◆", 0x76: "❖",
                  0x9E: "•", 0x9F: "•", 0xA7: "■", 0xD8: "➢",
                  0xE0: "→", 0xE8: "➔", 0xFE: "þ"},
    "wingdings2": {0x20: "", 0xA3: "£"},
    "symbol": {0x20: "", 0x28: "(", 0x29: ")", 0xA3: "≤", 0xB3: "≥", 0xB7: "•"},
}
# Bullets that PyMuPDF has already decoded to a different-sized circle.
_DECODED_BULLETS = {"⚫": "•"}


def _symbol_family(font):
    """Return the symbol font family regardless of how the export spells it."""
    name = re.sub(r"[^a-z0-9]", "", font.split("+")[-1].lower())
    match = re.fullmatch(r"(wingdings[23]?|symbol)(?:mt|ps|regular|normal|bold|italic)*", name)
    return match.group(1) if match else None


def normalize_symbol(font, char):
    """Map a symbol-font character to one shared character ("" for a space)."""
    family = _symbol_family(font)
    if family is None:
        return char
    code = ord(char)
    if 0xF000 <= code <= 0xF0FF:
        code -= 0xF000
    elif family == "symbol" or code > 0xFF:
        # Text already decoded from Symbol is ordinary text (Greek, brackets).
        return _DECODED_BULLETS.get(char, char)
    return SYMBOL_GLYPHS.get(family, {}).get(code, char)


def page_characters(page):
    """Ignore margin page numbers and duplicate glyphs, not meaningful numbers.

    Preserve PDF reading order: sorting individual glyphs by y would interleave
    neighboring table cells and superscripts. Deduplicate only spatially
    overlapping copies of the same normalized character.
    """
    result = []
    seen = {}
    blocks = page.get_text("rawdict")["blocks"]
    rows = [(line["bbox"][1], line["bbox"][3]) for block in blocks for line in block.get("lines", [])
            if any(c["c"].strip() for s in line["spans"] for c in s["chars"])]
    for block in blocks:
        for line in block.get("lines", []):
            chars = [(c, s.get("font", "")) for s in line["spans"] for c in s["chars"]]
            text = "".join(c["c"] for c, _ in chars).strip()
            y0, y1 = line["bbox"][1], line["bbox"][3]
            if ((y1 < page.rect.height * .08 or y0 > page.rect.height * .9)
                    and re.fullmatch(r"(?:\d+|[ivxlcdmIVXLCDM]+)", text)
                    # A page number stands alone. A number with text beside it
                    # can be a code in the first or last row of a table.
                    and sum(top < y1 - 1 and bottom > y0 + 1 for top, bottom in rows) == 1):
                continue
            for char, font in chars:
                rect = fitz.Rect(char["bbox"])
                # Some Calibri exports encode a space as a private-use glyph.
                # Other private-use characters may carry meaningful symbols.
                if char["c"] == "\uf020" and font.split('+')[-1] in ("Calibri", "Calibri-Bold", "Calibri-Italic", "Calibri-BoldItalic"):
                    continue
                for value in unicodedata.normalize("NFKC", char["c"]):
                    if value.isspace():
                        continue
                    value = normalize_symbol(font, value)
                    if not value:
                        continue
                    bucket = (value, int(rect.x0 // 3), int(rect.y0 // 3))
                    duplicate = rect.width > .01 and any(
                        abs(rect.x0 - x) < 1.5 and abs(rect.y0 - y) < 1.5
                        for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                        for x, y in seen.get((value, bucket[1] + dx, bucket[2] + dy), [])
                    )
                    if not duplicate:
                        result.append((value, rect))
                        seen.setdefault(bucket, []).append((rect.x0, rect.y0))
    # ActualText replacement tails can be emitted as zero-width characters,
    # followed by the same visible text. Remove only the provably repeated
    # suffix; keep the unmatched prefix (it can contain a real character).
    cleaned = []
    i = 0
    while i < len(result):
        if result[i][1].width > .01:
            cleaned.append(result[i])
            i += 1
            continue
        end = i
        while end < len(result) and result[end][1].width <= .01:
            end += 1
        tail = "".join(c for c, _ in result[i:end])
        following = "".join(c for c, _ in result[end:end + len(tail)])
        overlap = next((n for n in range(len(tail), 1, -1)
                        if tail[-n:] == following[:n]), 0)
        # A tagged export can emit a single zero-width ActualText glyph just
        # before the visible copy. Treat it as a duplicate only when both are
        # on the same line and their positions are within one glyph height.
        if (not overlap and tail and end < len(result)
                and tail[-1] == result[end][0]):
            hidden_rect, visible_rect = result[end - 1][1], result[end][1]
            if (visible_rect.width > .01
                    and abs(hidden_rect.y0 - visible_rect.y0) <= 1.5
                    and abs(hidden_rect.x0 - visible_rect.x0) <= max(hidden_rect.height, visible_rect.height) * 1.5):
                overlap = 1
        cleaned.extend(result[i:end-overlap] if overlap else result[i:end])
        i = end
    return cleaned


def is_page_visually_identical(chars1, chars2, tolerance=1.5):
    """Compare extracted characters by position, independent of stream order.

    This checks text positions only; it cannot establish image or style equality.
    Empty text layers are not evidence that pages are identical.
    """
    if tolerance <= 0:
        raise ValueError('tolerance must be positive')
    if not chars1 or len(chars1) != len(chars2):
        return False
    buckets = {}
    size = tolerance
    for index, (char, rect) in enumerate(chars2):
        key = (char, int(rect.x0 // size), int(rect.y0 // size))
        buckets.setdefault(key, []).append((index, rect.x0, rect.y0))
    used = set()
    for char, rect in chars1:
        x, y = int(rect.x0 // size), int(rect.y0 // size)
        candidates = ((index, abs(rect.x0 - px) + abs(rect.y0 - py))
                      for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                      for index, px, py in buckets.get((char, x + dx, y + dy), ())
                      if index not in used and abs(rect.x0 - px) <= tolerance
                      and abs(rect.y0 - py) <= tolerance)
        match = min(candidates, key=lambda item: item[1], default=None)
        if match is None:
            return False
        used.add(match[0])
    return True


class CharacterPositionIndex:
    def __init__(self, chars, tolerance=1.5):
        if tolerance <= 0:
            raise ValueError('tolerance must be positive')
        self.tolerance = tolerance
        self.buckets = {}
        for char, rect in chars:
            key = (char, int(rect.x0 // tolerance), int(rect.y0 // tolerance))
            self.buckets.setdefault(key, []).append((rect.x0, rect.y0))

    def contains_all(self, subset):
        if not subset:
            return False
        tolerance = self.tolerance
        for char, rect in subset:
            x, y = int(rect.x0 // tolerance), int(rect.y0 // tolerance)
            if not any(abs(rect.x0 - px) <= tolerance and abs(rect.y0 - py) <= tolerance
                       for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                       for px, py in self.buckets.get((char, x + dx, y + dy), ())):
                return False
        return True


def chars_found_at_positions(subset, full_page_chars, tolerance=1.5):
    """Check whether every extracted character exists near its position."""
    return CharacterPositionIndex(full_page_chars, tolerance).contains_all(subset)


def page_text(page):
    return "".join(c for c, _ in page_characters(page))
