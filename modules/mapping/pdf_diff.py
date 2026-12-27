import pymupdf as fitz
import re
from bisect import bisect_left
import unicodedata
from rapidfuzz.distance import Levenshtein
from typing import List, Dict, Tuple

# Bullet symbols that PDF extractors may reorder or duplicate between versions
# without any visible content change.
_PUNCT_BULLET = frozenset("•●○■□◆◇▲△▽▼☆★※►◎\u3000")
# Punctuation is not reported as a difference: reviewers care about words and
# numbers. Comparison and math signs (< > = + ≥ ≤ ± %) are deliberately absent.
_PUNCTUATION = frozenset("，。、；：？！「」『』（）《》〈〉【】〔〕…‧·・,.;:?!()[]{}\"'“”‘’")
_DASHES = frozenset("-‐‑‒–—―−")
# Variants of one mark compare as equal where the mark itself is meaningful.
_SAME_MARK = {**{dash: "-" for dash in _DASHES},
              "、": ",", "‧": ".", "·": ".", "・": ".",
              "“": '"', "”": '"', "‘": "'", "’": "'"}


def _is_ignorable(text: str, index: int) -> bool:
    """Whether text[index] is punctuation or a bullet with no value of its own.

    Marks belonging to a number or code stay comparable, so 1.5 / 15,
    C50.1 / C501 and ER- / ER are still reported.
    """
    char = text[index]
    if char in _PUNCT_BULLET:
        return True
    before = text[index - 1] if index else ""
    after = text[index + 1] if index + 1 < len(text) else ""
    if char in _DASHES:
        # Only a word hyphen, a dash between CJK words or a dash rule is
        # decoration. Elsewhere it can be a minus, a range or "negative".
        def plain(value):
            return (value in _DASHES or value in _PUNCTUATION and value not in "()"
                    or "\u4e00" <= value <= "\u9fff"
                    or value.isascii() and value.islower())
        return bool(before and after) and plain(before) and plain(after)
    if char not in _PUNCTUATION:
        return False
    left_digit = before.isascii() and before.isdigit()
    right_digit = after.isascii() and after.isdigit()
    if left_digit and right_digit:
        return False
    if char in ".,:":
        left_code = before.isascii() and before.isalnum()
        right_code = after.isascii() and after.isalnum()
        if (left_digit and right_code) or (right_digit and left_code):
            return False
        # A leading decimal point such as p<.05
        if char == "." and right_digit and before and before in "<>=≤≥":
            return False
    return True


def _comparable_text(text: str) -> Tuple[str, List[int]]:
    """Return text without ignorable marks, and each character's position."""
    positions = [index for index in range(len(text)) if not _is_ignorable(text, index)]
    return "".join(_SAME_MARK.get(text[index], text[index]) for index in positions), positions


def extract_words(page: fitz.Page) -> List[Dict]:
    words = []
    word_list = page.get_text("words")
    for word in word_list:
        words.append({"text": word[4],"rect": fitz.Rect(word[:4])})
    return words

def is_page_content_identical(page1: fitz.Page, page2: fitz.Page) -> bool:
    from modules.mapping.text_content import page_text
    return page_text(page1) == page_text(page2)


def _coordinate_verifier(old_chars, new_chars, mapping):
    """Build a reusable verifier for old/new page-indexed diff fragments."""
    from modules.mapping.text_content import CharacterPositionIndex
    forward = {int(a): int(b) for a, b in mapping.items()
               if 0 <= int(a) < len(old_chars) and 0 <= int(b) < len(new_chars)}
    # Ambiguous mappings cannot provide evidence that a difference is false.
    counts = {}
    for target in forward.values():
        counts[target] = counts.get(target, 0) + 1
    forward = {a: b for a, b in forward.items() if counts[b] == 1}
    reverse = {b: a for a, b in forward.items()}
    old_indexes, new_indexes = {}, {}

    def matches(old_entries, new_entries):
        if not old_entries and not new_entries:
            return False
        old_groups, new_groups = {}, {}
        for char, page, rect in old_entries:
            old_groups.setdefault(page, []).append((char, rect))
        for char, page, rect in new_entries:
            new_groups.setdefault(page, []).append((char, rect))
        if (any(page not in forward for page in old_groups)
                or any(page not in reverse for page in new_groups)):
            return False
        def text_found(subset, pages, target, source_pages):
            text = ''.join(char for char, _ in subset)
            return len(text) >= 4 and any(
                text in ''.join(char for char, _ in pages[candidate])
                for candidate in (target, target - 1, target + 1)
                if 0 <= candidate < len(pages)) and (
                sum(''.join(c for c, _ in chars).count(text) for chars in pages)
                >= sum(''.join(c for c, _ in chars).count(text) for chars in source_pages))

        if not new_entries:
            return all(text_found(subset, new_chars, forward[page], old_chars)
                       for page, subset in old_groups.items())
        if not old_entries:
            return all(text_found(subset, old_chars, reverse[page], new_chars)
                       for page, subset in new_groups.items())
        for page, subset in old_groups.items():
            target = forward[page]
            found = False
            for candidate in (target, target - 1, target + 1):
                if 0 <= candidate < len(new_chars):
                    if candidate not in new_indexes:
                        new_indexes[candidate] = CharacterPositionIndex(new_chars[candidate])
                    if new_indexes[candidate].contains_all(subset):
                        found = True
                        break
            if not found and not text_found(subset, new_chars, target, old_chars):
                return False
        for page, subset in new_groups.items():
            target = reverse[page]
            found = False
            for candidate in (target, target - 1, target + 1):
                if 0 <= candidate < len(old_chars):
                    if candidate not in old_indexes:
                        old_indexes[candidate] = CharacterPositionIndex(old_chars[candidate])
                    if old_indexes[candidate].contains_all(subset):
                        found = True
                        break
            if not found and not text_found(subset, old_chars, target, new_chars):
                return False
        return True
    return matches


def pages_needing_review(old_texts: List[str], new_texts: List[str],
                         mapping: Dict[int, int]) -> List[int]:
    """Return one-based new PDF pages whose text alignment needs review."""
    from rapidfuzz.fuzz import ratio

    paired = {int(new_page): int(old_page)
              for old_page, new_page in mapping.items()
              if 0 <= int(old_page) < len(old_texts)
              and 0 <= int(new_page) < len(new_texts)}
    review_pages = set()
    for new_page, old_page in paired.items():
        similarity = ratio(old_texts[old_page], new_texts[new_page]) / 100
        operations = [op for op in Levenshtein.opcodes(
            old_texts[old_page], new_texts[new_page]) if op[0] != "equal"]
        tiny_deletions = sum(tag == "delete" and i2 - i <= 2
                             for tag, i, i2, j, j2 in operations)
        long_insertions = any(tag == "insert" and j2 - j >= 15
                              for tag, i, i2, j, j2 in operations)
        if (similarity < .7 or (similarity > .9 and len(operations) >= 15)
                or (tiny_deletions >= 2 and long_insertions)):
            review_pages.add(new_page)
    flagged_pairs = review_pages.copy()
    for new_page in range(len(new_texts)):
        if new_page not in paired and any(
                adjacent in flagged_pairs for adjacent in (new_page - 1, new_page + 1)):
            review_pages.add(new_page)
    return [page + 1 for page in sorted(review_pages)]


def remove_legacy_review_borders(pdf_bytes: bytes) -> bytes:
    """Hide only the full-page review frames from earlier diff downloads."""
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        removed = False
        for page in doc:
            for annot in list(page.annots() or []):
                info = annot.info
                if ((annot.type[1] == "Square" and
                     (info.get("content") or "").startswith("此頁跨頁重排或 PDF 文字順序較複雜")) or
                    (annot.type[1] == "Text" and info.get("title") == "版本比對" and
                     (info.get("content") or "").startswith("舊版刪除或替換內容"))):
                    page.delete_annot(annot)
                    removed = True
        return doc.tobytes() if removed else pdf_bytes


def _moved_line_indexes(old_chars, new_chars, mapping):
    """Pair unique lines moved between pages or identically placed in a page."""
    from modules.mapping.text_content import is_page_visually_identical
    def lines(pages):
        found = {}
        for page, chars in enumerate(pages):
            current = []
            for index, (char, rect) in enumerate(chars):
                if current and abs(rect.y0 - chars[current[0]][1].y0) > 3:
                    text = ''.join(chars[i][0] for i in current)
                    if len(text) >= 4:
                        found.setdefault(text, []).append((page, current))
                    current = []
                current.append(index)
            if current:
                text = ''.join(chars[i][0] for i in current)
                if len(text) >= 4:
                    found.setdefault(text, []).append((page, current))
        return found
    def short_tail(chars, last):
        # The line after a moved line, if it is too short to pair by itself.
        tail = []
        for index in range(last + 1, len(chars)):
            if tail and abs(chars[index][1].y0 - chars[tail[0]][1].y0) > 3:
                break
            tail.append(index)
        return tail if len(tail) < 4 else []

    left, right = lines(old_chars), lines(new_chars)
    old_skip, new_skip = set(), set()
    for text, old_occurrences in left.items():
        new_occurrences = right.get(text, [])
        if len(old_occurrences) != 1 or len(new_occurrences) != 1:
            continue
        old_page, old_indexes = old_occurrences[0]
        new_page, new_indexes = new_occurrences[0]
        mapped = mapping.get(old_page)
        if mapped is None or abs(new_page - mapped) > 1:
            continue
        if new_page == mapped:
            # Only remove a matching line when both extraction streams emit
            # it late despite its physical position being above earlier text.
            # Removing normal unchanged lines can merge unrelated edits.
            old_line = [old_chars[old_page][i] for i in old_indexes]
            new_line = [new_chars[new_page][i] for i in new_indexes]
            old_prior = old_chars[old_page][:old_indexes[0]]
            new_prior = new_chars[new_page][:new_indexes[0]]
            if (old_indexes[0] < len(old_chars[old_page]) * .75
                    or new_indexes[0] < len(new_chars[new_page]) * .75
                    or not any(r.y0 > old_line[0][1].y0 + 50 for _, r in old_prior)
                    or not any(r.y0 > new_line[0][1].y0 + 50 for _, r in new_prior)
                    or not is_page_visually_identical(old_line, new_line)):
                continue
        # A sentence can end in a line of one or two characters. It moved with
        # the line above when both versions continue with the same characters.
        old_tail = short_tail(old_chars[old_page], old_indexes[-1])
        new_tail = short_tail(new_chars[new_page], new_indexes[-1])
        if ([old_chars[old_page][i][0] for i in old_tail]
                == [new_chars[new_page][i][0] for i in new_tail]):
            old_indexes, new_indexes = old_indexes + old_tail, new_indexes + new_tail
        old_skip.update((old_page, i) for i in old_indexes)
        new_skip.update((new_page, i) for i in new_indexes)
    return old_skip, new_skip


def _changed_spans(left: str, right: str) -> List[Tuple[int, int, int, int]]:
    """Return changed spans, without gaps where unrelated text happens to match.

    Two different passages often share a few characters, such as a code that
    occurs in both. When all matches between two changes are together much
    shorter than either change, they are such coincidences, so they belong to
    the change and must be marked too.
    """
    spans = []
    size = lambda span: max(span[1] - span[0], span[3] - span[2])
    for tag, i, j, k, end in Levenshtein.opcodes(left, right):
        if tag == 'equal':
            continue
        current, matched, index = (i, j, k, end), 0, len(spans) - 1
        while index >= 0:
            following = spans[index + 1][0] if index + 1 < len(spans) else current[0]
            matched += following - spans[index][1]
            if matched * 4 > size(current):
                break
            if matched * 4 <= size(spans[index]):
                # The longer change may reach further back, so start again.
                current = (spans[index][0], current[1], spans[index][2], current[3])
                del spans[index:]
                matched = 0
            index -= 1
        spans.append(current)
    return spans


def build_diff_report(base_pdf_path: str, target_pdf_path: str,
                      mapping: Dict[int, int]) -> Dict:
    """Build a web-readable, cross-page text diff.

    ``mapping`` uses zero-based PDF page indexes. Text is compared between
    reliable page anchors, but every character keeps its source page number.
    This lets the web view describe a change such as old pages 47-48 to new
    pages 48-49 instead of assuming that page numbers stay aligned.
    """
    from modules.mapping.page_layout import comparable_pages, table_header_skips
    from modules.mapping.text_content import page_characters, is_page_visually_identical
    from rapidfuzz.fuzz import ratio

    def flatten(page_chars, start, end, skip):
        entries = []
        for page_index in range(start, end):
            entries.extend((char, page_index, rect)
                           for index, (char, rect) in enumerate(page_chars[page_index])
                           if (page_index, index) not in skip)
        return ("".join(char for char, _, _ in entries),
                [page + 1 for _, page, _ in entries], entries)

    def original_span(index_map, start, end, text_length):
        # Empty spans use a boundary; nonempty spans include only the mapped
        # characters and any original punctuation between them.
        boundary = index_map[start] if start < len(index_map) else text_length
        if start == end:
            return boundary, boundary
        return boundary, index_map[end - 1] + 1

    def comparable_slice(text, index_map, start, end):
        # Slice the segment-level result so marks at the edge of a change are
        # still judged by their real neighbours.
        first, last = bisect_left(index_map, start), bisect_left(index_map, end)
        return text[first:last], index_map[first:last]

    def change_marks(left, left_map, right, right_map, old_entries, new_entries):
        old_marks, new_marks = [], []
        for i, j, k, end in _changed_spans(left, right):
            for target, entries, indexes, start, stop in (
                    (old_marks, old_entries, left_map, i, j),
                    (new_marks, new_entries, right_map, k, end)):
                for pos in indexes[start:stop]:
                    _, page, rect = entries[pos]
                    if not rect.is_empty:
                        target.append([page, *list(rect)])
        return old_marks, new_marks

    def page_label(pages):
        pages = sorted(set(pages))
        if not pages:
            return "—"
        if len(pages) == 1:
            return str(pages[0])
        return f"{pages[0]}–{pages[-1]}"

    with fitz.open(base_pdf_path) as old, fitz.open(target_pdf_path) as new:
        old_chars = [page_characters(page) for page in old]
        new_chars = [page_characters(page) for page in new]
        old_chars, new_chars = comparable_pages(old, new, old_chars, new_chars, mapping)
        old_texts = ["".join(char for char, _ in chars) for chars in old_chars]
        new_texts = ["".join(char for char, _ in chars) for chars in new_chars]
        full_old_text, full_new_text = ''.join(old_texts), ''.join(new_texts)
        old_skip, new_skip = _moved_line_indexes(old_chars, new_chars, mapping)
        matches_coordinates = _coordinate_verifier(old_chars, new_chars, mapping)

        paired = {
            int(new_page): int(old_page)
            for old_page, new_page in mapping.items()
            if 0 <= int(old_page) < len(old) and 0 <= int(new_page) < len(new)
        }
        visual_identity_cache = {
            (old_page, new_page): is_page_visually_identical(
                old_chars[old_page], new_chars[new_page])
            for new_page, old_page in paired.items()
        }
        anchors = [(0, 0)]
        for new_page, old_page in sorted(paired.items()):
            if old_page <= anchors[-1][0] or new_page <= anchors[-1][1]:
                continue
            if ratio(old_texts[old_page], new_texts[new_page]) >= 85:
                anchors.append((old_page, new_page))
        anchors.append((len(old), len(new)))
        for skip, header_skip in zip((old_skip, new_skip), table_header_skips(
                old, new, old_chars, new_chars,
                [(old_start, old_end, new_start, new_end)
                 for (old_start, new_start), (old_end, new_end) in zip(anchors, anchors[1:])])):
            skip.update(header_skip)

        changes = []
        for (old_start, new_start), (old_end, new_end) in zip(anchors, anchors[1:]):
            if (old_end == old_start + 1 and new_end == new_start + 1
                    and paired.get(new_start) == old_start
                    and visual_identity_cache.get((old_start, new_start), False)):
                continue
            old_segment, old_page_for_char, old_entries = flatten(old_chars, old_start, old_end, old_skip)
            new_segment, new_page_for_char, new_entries = flatten(new_chars, new_start, new_end, new_skip)
            norm_old, old_index = _comparable_text(old_segment)
            norm_new, new_index = _comparable_text(new_segment)
            raw_opcodes = [opcode for opcode in Levenshtein.opcodes(
                norm_old, norm_new) if opcode[0] != "equal"]
            grouped_opcodes = []
            for opcode in raw_opcodes:
                tag, old_i, old_j, new_i, new_j = opcode
                if grouped_opcodes:
                    _, previous_old_i, previous_old_j, previous_new_i, previous_new_j = grouped_opcodes[-1]
                    # Measure in the original text so skipped marks (such as
                    # contents-page dot leaders) still separate their lines.
                    old_gap = (original_span(old_index, old_i, old_i, len(old_segment))[0]
                               - original_span(old_index, previous_old_j, previous_old_j, len(old_segment))[0])
                    new_gap = (original_span(new_index, new_i, new_i, len(new_segment))[0]
                               - original_span(new_index, previous_new_j, previous_new_j, len(new_segment))[0])
                    # PDF text extraction can split one visible edit into
                    # several tiny operations. Keep nearby operations as one
                    # reviewable block, while leaving distant edits separate.
                    if old_gap <= 30 and new_gap <= 30:
                        grouped_opcodes[-1] = (
                            "replace",
                            previous_old_i,
                            old_j,
                            previous_new_i,
                            new_j,
                        )
                        continue
                grouped_opcodes.append(opcode)

            for tag, old_i, old_j, new_i, new_j in grouped_opcodes:
                if tag == "equal":
                    continue
                old_i, old_j = original_span(old_index, old_i, old_j, len(old_segment))
                new_i, new_j = original_span(new_index, new_i, new_j, len(new_segment))
                old_value = old_segment[old_i:old_j]
                new_value = new_segment[new_i:new_j]
                if re.sub(r"\s+", "", old_value) == re.sub(r"\s+", "", new_value):
                    continue

                # ── False-positive suppression (mirrors highlight function) ──

                # 1) Moved-phrase detection: a phrase already present on the
                #    opposite side may have moved within the page due to PDF
                #    text extraction order. Do not present that as added/deleted.
                if (tag == "insert" and new_j - new_i >= 4
                        and old_segment.count(new_value) >= new_segment.count(new_value)):
                    continue
                if (tag == "delete" and old_j - old_i >= 4
                        and new_segment.count(old_value) >= old_segment.count(old_value)):
                    continue

                # 3) Page-initial label repetition: a table row continued on
                #    the next page may repeat its short label at the top.
                if tag == "insert" and 0 < new_i < len(new_segment):
                    fragment = new_value
                    preceding = new_segment[max(0, new_i - 200):new_i]
                    # Compare without ignorable marks: a bracket beside the
                    # page break must not shift the two sides by one.
                    after_new = bisect_left(new_index, new_j)
                    after_old = bisect_left(old_index, old_i)
                    following = norm_new[after_new:after_new + 8]
                    at_page_start = new_page_for_char[new_i - 1] != new_page_for_char[new_i]
                    same_page = new_j > new_i and new_page_for_char[new_i] == new_page_for_char[new_j - 1]
                    if (at_page_start and same_page and 1 < len(fragment) <= 12
                            and fragment in preceding
                            and len(following) >= 6
                            and norm_old[after_old:after_old + len(following)] == following):
                        continue

                # 4) Punctuation / bullet noise: only words, numbers and
                #    meaningful symbols count as content changes.
                left, left_map = comparable_slice(norm_old, old_index, old_i, old_j)
                right, right_map = comparable_slice(norm_new, new_index, new_i, new_j)
                if left == right:
                    continue

                # Table labels can be emitted twice before a cell in one PDF,
                # but on opposite sides of a page break in the other. Require
                # a substantial identical continuation and matching document
                # counts, so a genuinely added or removed condition survives.
                if tag == 'delete' and 2 <= len(old_value) <= 12:
                    continuation = old_segment[old_j:old_j + 20]
                    contextual = old_value + continuation
                    nearby = new_segment[max(0, new_i - len(old_value) - 4):new_i + 20]
                    if (len(continuation) >= 15 and contextual in nearby
                            and full_old_text.count(contextual) == full_new_text.count(contextual)
                            and full_new_text.count(old_value) >= full_old_text.count(old_value)
                            and full_old_text.count(contextual) > 0):
                        continue

                if matches_coordinates(old_entries[old_i:old_j], new_entries[new_i:new_j]):
                    continue
                old_pages = old_page_for_char[old_i:old_j]
                new_pages = new_page_for_char[new_i:new_j]
                if not old_pages and old_page_for_char:
                    old_pages = [old_page_for_char[min(old_i, len(old_page_for_char)-1)]]
                if not new_pages and new_page_for_char:
                    new_pages = [new_page_for_char[min(new_i, len(new_page_for_char)-1)]]

                # Do not suppress a cross-page change unless every page on
                # both sides belongs to an identical mapped pair.
                old_set, new_set = set(old_pages), set(new_pages)
                if (old_set and new_set
                        and all(page - 1 in paired for page in new_set)
                        and {paired[page - 1] + 1 for page in new_set} == old_set
                        and all(visual_identity_cache.get((paired[page - 1], page - 1), False)
                                for page in new_set)):
                    continue

                kind = {
                    "insert": "新增",
                    "delete": "刪除",
                    "replace": "修改",
                }.get(tag, "修改")
                matched_ratios = [
                    ratio(old_texts[paired[page - 1]], new_texts[page - 1]) / 100
                    for page in new_pages
                    if page - 1 in paired and paired[page - 1] < len(old_texts)
                ]
                confidence_value = min(matched_ratios) if matched_ratios else .6
                confidence = ("High" if confidence_value >= .9 else
                              "Medium" if confidence_value >= .75 else "Low")
                old_marks, new_marks = change_marks(
                    left, left_map, right, right_map, old_entries, new_entries)
                changes.append({
                    "kind": kind,
                    "old_pages": sorted(set(old_pages)),
                    "new_pages": sorted(set(new_pages)),
                    "old_page_label": page_label(old_pages),
                    "new_page_label": page_label(new_pages),
                    "old_text": old_value,
                    "new_text": new_value,
                    "old_before": old_segment[max(0, old_i - 50):old_i],
                    "old_after": old_segment[old_j:old_j + 50],
                    "new_before": new_segment[max(0, new_i - 50):new_i],
                    "new_after": new_segment[new_j:new_j + 50],
                    "confidence": confidence,
                    "cross_page": len(set(old_pages)) > 1 or len(set(new_pages)) > 1,
                    "old_marks": old_marks,
                    "new_marks": new_marks,
                })
        changed_pages = sorted({page for change in changes
                                for page in change["new_pages"]})
        review_pages = pages_needing_review(old_texts, new_texts, mapping)
        review_page_set = set(review_pages)
        for change in changes:
            change["review"] = bool(review_page_set.intersection(change["new_pages"]))
        return {
            "status": "SUCCESS",
            "schema_version": 15,
            "old_page_count": len(old),
            "new_page_count": len(new),
            "change_count": len(changes),
            "changed_pages": changed_pages,
            "review_pages": review_pages,
            "cross_page_count": sum(1 for change in changes if change["cross_page"]),
            "changes": changes,
        }

def group_and_merge_rects(rects: List[fitz.Rect], line_height_threshold: float = 5.0, horizontal_gap_threshold: float = 20.0) -> List[fitz.Rect]:
    if not rects:
        return []

    sorted_rects = sorted(rects, key=lambda r: r.y0)  
    lines = []
    current_line = [sorted_rects[0]]
    
    for r in sorted_rects[1:]:
        if abs(r.y0 - current_line[0].y0) <= line_height_threshold:
            current_line.append(r)
        else:
            lines.append(current_line)
            current_line = [r]
    lines.append(current_line)
    
    merged_rects = []
    for line in lines:
        line = sorted(line, key=lambda r: r.x0)
        curr_rect = line[0]
        for r in line[1:]:
            if r.x0 <= curr_rect.x1 + horizontal_gap_threshold:
                curr_rect = curr_rect | r
            else:
                merged_rects.append(curr_rect)
                curr_rect = r
        merged_rects.append(curr_rect)
        
    return merged_rects


def render_shared_diff_pdf(source_path, report, side, output_path):
    """Render either side from the same persisted difference records."""
    if side not in ('old', 'new'):
        raise ValueError('side must be old or new')
    color = (1, .65, 0) if side == 'old' else (0, .7, 1)
    regions = {}
    for change in report['changes']:
        for page, x0, y0, x1, y1 in change.get(side + '_marks', []):
            regions.setdefault(page, []).append(fitz.Rect(x0, y0, x1, y1))
    with fitz.open(source_path) as doc:
        for page_number, rects in regions.items():
            if not 0 <= page_number < len(doc):
                continue
            page = doc[page_number]
            for rect in group_and_merge_rects(rects, horizontal_gap_threshold=3):
                if rect.is_empty or rect.is_infinite:
                    continue
                annot = page.add_highlight_annot(rect)
                annot.set_colors(stroke=color)
                annot.set_opacity(.25)
                annot.update()
        toc = doc.get_toc()
        for page_number in sorted(regions):
            if 0 <= page_number < len(doc):
                toc.append([1, f'內容差異（PDF p.{page_number + 1}）', page_number + 1])
        if regions:
            doc.set_toc(toc)
        doc.save(output_path)
    return sorted(page + 1 for page in regions)

def highlight_and_bookmark_diffs(base_pdf_path: str, target_pdf_path: str,
                                 mapping: Dict[int, int], output_path: str,
                                 highlight_color=(0, .7, 1)):
    """Compare continuous text between reliable page anchors, across page breaks.

    All new text is included, even pages absent from the migration mapping.
    Stable page anchors bound alignment cost and prevent unrelated chapters
    from being compared. Deleted text remains visible in PDF comment notes.
    """
    from modules.mapping.page_layout import comparable_pages
    from modules.mapping.text_content import page_characters
    from rapidfuzz.fuzz import ratio
    with fitz.open(base_pdf_path) as old, fitz.open(target_pdf_path) as new:
        old_chars = [page_characters(p) for p in old]
        new_chars = [page_characters(p) for p in new]
        old_chars, new_chars = comparable_pages(old, new, old_chars, new_chars, mapping)
        old_text = ["".join(c for c, _ in chars) for chars in old_chars]
        new_text = ["".join(c for c, _ in chars) for chars in new_chars]
        matches_coordinates = _coordinate_verifier(old_chars, new_chars, mapping)
        review_pages = {page - 1 for page in pages_needing_review(
            old_text, new_text, mapping)}
        anchors = [(0, 0)]
        for a, b in sorted(mapping.items()):
            if not (0 <= a < len(old) and 0 <= b < len(new)):
                continue
            if a > anchors[-1][0] and b > anchors[-1][1] and ratio(old_text[a], new_text[b]) >= 85:
                anchors.append((a, b))
        anchors.append((len(old), len(new)))
        rects = {}
        old_phrases = {}
        changed = set()
        toc = new.get_toc()
        for (oa, na), (ob, nb) in zip(anchors, anchors[1:]):
            old_entries = [(c, p, r) for p in range(oa, ob) for c, r in old_chars[p]]
            left = "".join(c for c, _, _ in old_entries)
            entries = [(c, p, r) for p in range(na, nb) for c, r in new_chars[p]]
            right = "".join(c for c, _, _ in entries)
            norm_left, left_map = _comparable_text(left)
            norm_right, right_map = _comparable_text(right)
            comparable_right = set(right_map)
            changes = []
            for tag, i, i2, j, j2 in Levenshtein.opcodes(left, right):
                if tag == "equal":
                    continue
                if changes and changes[-1][2] == i and changes[-1][4] == j:
                    previous = changes[-1]
                    changes[-1] = ("replace", previous[1], i2, previous[3], j2)
                else:
                    changes.append((tag, i, i2, j, j2))
            for tag, i, i2, j, j2 in changes:
                if (norm_left[bisect_left(left_map, i):bisect_left(left_map, i2)]
                        == norm_right[bisect_left(right_map, j):bisect_left(right_map, j2)]):
                    continue
                # A table row can continue on the next page with its short
                # label repeated before the remaining text. Suppress only a
                # page-initial insertion when the same label appears near the
                # end of the preceding page and the following text aligns.
                if tag == "insert" and 0 < j < len(entries) and j2 <= len(entries):
                    fragment = right[j:j2]
                    page = entries[j][1]
                    at_page_start = entries[j - 1][1] == page - 1
                    same_page = j2 == len(entries) or entries[j2 - 1][1] == page
                    following = right[j2:j2 + 8]
                    previous_start = j - 1
                    while previous_start > 0 and entries[previous_start - 1][1] == page - 1:
                        previous_start -= 1
                    previous_tail = right[max(previous_start, j - 200):j]
                    if (at_page_start and same_page and 1 < len(fragment) <= 12
                            and fragment in previous_tail and len(following) >= 6
                            and left[i:i + len(following)] == following):
                        continue
                # A phrase that is already present on the opposite side may
                # have moved within the page. Do not present that as a new or
                # deleted definition based on extraction order alone.
                if (tag == "insert" and j2-j >= 4 and
                        left.count(right[j:j2]) >= right.count(right[j:j2])):
                    continue
                if (tag == "delete" and i2-i >= 4 and
                        right.count(left[i:i2]) >= left.count(left[i:i2])):
                    continue
                # Some tagged PDFs expose a visible glyph twice in the text
                # layer. A one-character insertion beside the same character
                # is not a visible document edit.
                if (tag == "insert" and j2 == j + 1 and
                    (right[j:j2] == right[j-1:j] or right[j:j2] == right[j2:j2+1])):
                    continue
                if matches_coordinates(old_entries[i:i2], entries[j:j2]):
                    continue
                for position in range(j, j2):
                    if position in comparable_right:
                        _, p, rect = entries[position]
                        rects.setdefault(p, []).append(rect)
                        changed.add(p)
                if tag == "replace":
                    for _, p, region in entries[j:j2]:
                        old_phrases.setdefault(p, []).append((region, left[i:i2]))
                if tag == "delete":
                    # Deleted text has no location to highlight in the new PDF.
                    # It remains available in the web comparison report.
                    if entries:
                        changed.add(entries[min(j, len(entries)-1)][1])
        for p, regions in rects.items():
            page = new[p]
            for rect in group_and_merge_rects(regions, horizontal_gap_threshold=3):
                if rect.is_empty or rect.is_infinite:
                    continue
                annot = page.add_highlight_annot(rect)
                annot.set_colors(stroke=highlight_color)
                annot.set_opacity(.25)
                phrases = list(dict.fromkeys(
                    phrase for region, phrase in old_phrases.get(p, [])
                    if region.intersects(rect)))
                detail = "；舊版替換文字：" + "、".join(phrases[:10]) if phrases else ""
                annot.set_info(content=("候選新增或修改文字，請核對原文" if p in review_pages else "新版新增或修改文字") + detail)
                annot.update()
        for p in sorted(changed):
            toc.append([1, f"內容差異（新 PDF p.{p+1}）", p+1])
        if changed:
            new.set_toc(toc)
        new.save(output_path)
    return [p+1 for p in sorted(changed)], output_path
