"""Remove layout effects from page text before two versions are compared.

A new page break moves running headers, footers and reprinted table headers to
another place in the text stream, and one extra name shifts a side-by-side
list. None of these is a content change. Everything here is recognised by
repetition and position, never by specific words.
"""
import re
from bisect import bisect_left
from collections import Counter

from rapidfuzz.distance import Levenshtein

_MARGIN = .1            # share of the page height that may hold a header/footer
_NEARBY = 4             # pages searched for the neighbouring page numbers
_REPEATS = 3            # an unnumbered header must appear on this many pages
_PAGE_WORDS = re.compile(r"[\W_]*(?:第頁|page|p)?[\W_]*", re.IGNORECASE)


def _lines(chars):
    """Split a page's reading order into lines of character indexes."""
    result = []
    for index in range(len(chars)):
        if result and abs(chars[index][1].y0 - chars[result[-1][-1]][1].y0) <= 4:
            result[-1].append(index)
        else:
            result.append([index])
    return result


def _text(chars, indexes):
    return "".join(chars[index][0] for index in indexes)


def _margin_row(chars, height, top):
    """Return the outermost row of a page margin, left to right."""
    zone = [index for index, (_, rect) in enumerate(chars)
            if (rect.y0 < height * _MARGIN if top else rect.y0 > height * (1 - _MARGIN))]
    if not zone:
        return []
    edge = (min if top else max)(chars[index][1].y0 for index in zone)
    row = sorted((index for index in zone if abs(chars[index][1].y0 - edge) <= 5),
                 key=lambda index: chars[index][1].x0)
    # Text overlapping this row belongs to the body, such as a wrapped cell.
    first = min(chars[index][1].y0 for index in row)
    last = max(chars[index][1].y1 for index in row)
    inside = set(row)
    if any(rect.y0 < last - 1 and rect.y1 > first + 1
           for index, (_, rect) in enumerate(chars) if index not in inside):
        return []
    return row


def _page_numbers(chars, row):
    """Yield (number, remaining text) for numbers set apart like a page number."""
    text = _text(chars, row)
    for match in {found.span(): found for found in (
            re.match(r"\d{1,4}", text), re.search(r"\d{1,4}$", text)) if found}.values():
        rest = text[:match.start()] + text[match.end():]
        if match.start() == 0 and match.end() < len(row):
            left, right = chars[row[match.end() - 1]][1], chars[row[match.end()]][1]
        elif match.start():
            left, right = chars[row[match.start() - 1]][1], chars[row[match.start()]][1]
        else:
            left = right = None
        if left is None or right.x0 - left.x1 > left.height * 3 or _PAGE_WORDS.fullmatch(rest):
            yield int(match.group()), rest
    for match in re.finditer(r"\d{1,4}", text):
        rest = text[:match.start()] + text[match.end():]
        if 0 < match.start() and match.end() < len(text) and _PAGE_WORDS.fullmatch(rest):
            yield int(match.group()), rest


def _margin_keys(pages, heights, top):
    """Return {page: (row, header text, has a page number)}.

    Only a number that counts up with the pages is left out of the text, so a
    year or chapter number in a header is still compared.
    """
    rows = [_margin_row(chars, height, top) for chars, height in zip(pages, heights)]
    numbers = [list(_page_numbers(chars, row)) for chars, row in zip(pages, rows)]
    keys = {}
    for page, row in enumerate(rows):
        if not row:
            continue
        nearby = [near for near in range(max(0, page - _NEARBY),
                                         min(len(rows), page + _NEARBY + 1)) if near != page]
        rest = next((rest for number, rest in numbers[page]
                     if sum(any(other - number == near - page for other, _ in numbers[near])
                            for near in nearby) >= 2), None)
        keys[page] = (row, _text(pages[page], row) if rest is None else rest, rest is not None)
    return keys


def _known_header(chars, known):
    """Find a known header, at its usual height, below or above other text."""
    text = "".join(char for char, _ in chars)
    for key, heights in known.items():
        start = text.find(key) if len(key) >= 4 else -1
        while start >= 0:
            rects = [rect for _, rect in chars[start:start + len(key)]]
            if any(all(abs(rect.y0 - y) <= 5 for rect in rects) for y in heights):
                return list(range(start, start + len(key)))
            start = text.find(key, start + 1)
    return []


def _margin_skips(old_pages, old_heights, new_pages, new_heights):
    """Skip headers both versions have; keep one copy of any other header.

    Both versions follow the same decision. Dropping a line from only one of
    them would itself look like a difference.
    """
    skips = ({}, {})
    for top in (True, False):
        sides = (_margin_keys(old_pages, old_heights, top),
                 _margin_keys(new_pages, new_heights, top))
        headers = []
        for keys, pages in zip(sides, (old_pages, new_pages)):
            numbered = {key for _, key, has_number in keys.values() if has_number}
            # Without a page number, only a fixed height tells a header from
            # a table row that happens to be the last one on several pages.
            places = Counter((key, round(pages[page][row[0]][1].y0 / 3))
                             for page, (row, key, _) in keys.items())
            headers.append(numbered | {key for (key, _), count in places.items()
                                       if count >= _REPEATS})
        shared = headers[0] & headers[1]
        for keys, own, result, pages in zip(sides, headers, skips, (old_pages, new_pages)):
            seen, usual = set(), {}
            for page, (row, key, _) in keys.items():
                if key in shared:
                    usual.setdefault(key, set()).add(round(pages[page][row[0]][1].y0))
            for page, chars in enumerate(pages):
                row, key, _ = keys.get(page, ([], None, False))
                if row and (key in shared or not key or (key in own and key in seen)):
                    result.setdefault(page, set()).update(row)
                else:
                    result.setdefault(page, set()).update(_known_header(chars, usual))
                seen.add(key)
    return skips


def _same_place(chars, line, other_chars, other_line):
    return (_text(chars, line) == _text(other_chars, other_line)
            and all(abs(chars[a][1].x0 - other_chars[b][1].x0) <= 2
                    for a, b in zip(line, other_line)))


def _has_cells(chars, indexes):
    """Whether text sits side by side, including cells that wrap downwards."""
    return any(chars[b][1].x0 - chars[a][1].x1 > chars[a][1].height * 1.2
               or (chars[b][1].x0 > chars[a][1].x1 and chars[a][1].y0 - chars[b][1].y0 > 5)
               for a, b in zip(indexes, indexes[1:]))


def _reprinted_table_headers(doc, pages):
    """Return {page: n}: the first n characters reprint a continued table header."""
    bodies = [_lines(chars) for chars in pages]
    tables = {}

    def boxes(page):
        if page not in tables:
            # A title cell merged over two rows also reaches the second row,
            # so the tallest cell of the first row gives the title's height.
            tables[page] = [(table.bbox, max(cell[3] for cell in table.rows[0].cells if cell))
                            for table in doc[page].find_tables().tables]
        return tables[page]

    headers = {}
    for page in range(1, len(pages)):
        current, previous = bodies[page], bodies[page - 1]
        if not current or not previous:
            continue
        # The last copy on the previous page belongs to the table that can
        # continue here; an earlier table may share the same column titles.
        for start in range(len(previous) - 1, -1, -1):
            if not _same_place(pages[page], current[0], pages[page - 1], previous[start]):
                continue
            new_top = min(pages[page][index][1].y0 for index in current[0])
            title_end = next((end for (_, y0, _, _), end in boxes(page)
                              if y0 - 3 <= new_top < end), None)
            if title_end is None:
                break
            # Text cannot cross a real row border. Where it does, wrapped title
            # cells of different heights were detected as separate rows.
            for rect in sorted((rect for _, rect in pages[page]), key=lambda rect: rect.y0):
                if rect.y0 + 1 < title_end < rect.y1 - 1:
                    title_end = rect.y1
            # Only the title row can be a reprint. A data row that appears
            # again on the new page is content.
            title = 0
            while title < len(current) and all(
                    pages[page][index][1].y1 <= title_end + 3 for index in current[title]):
                title += 1
            matches = start + title <= len(previous) and all(
                _same_place(pages[page], current[i], pages[page - 1], previous[start + i])
                for i in range(title))
            length = sum(len(line) for line in current[:title])
            if not matches or length < 4 or not _has_cells(pages[page], range(length)):
                break
            old_top = min(pages[page - 1][index][1].y0
                          for line in previous[start:start + title] for index in line)
            last = max(rect.y1 for _, rect in pages[page - 1])
            if any(y0 - 3 <= old_top < end and y1 >= last - 5
                   for (_, y0, _, y1), end in boxes(page - 1)):
                headers[page] = length
            break
    return headers


def _folded_list_gutters(chars):
    """Find where a borderless list continues in a second set of columns.

    Both halves must repeat the same column spacing (name, hospital | name,
    hospital). In an ordinary table a row belongs together and is left alone.
    """
    rows = {}
    for index, (_, rect) in enumerate(chars):
        rows.setdefault(round(rect.y0 / 4), []).append(index)
    starts = []
    for row in rows.values():
        row.sort(key=lambda index: chars[index][1].x0)
        cells = [row[0]]
        for a, b in zip(row, row[1:]):
            if chars[b][1].x0 - chars[a][1].x1 > chars[a][1].height * .6:
                cells.append(b)
        if len(cells) >= 4 and len(cells) % 2 == 0:
            half = len(cells) // 2
            xs = [chars[index][1].x0 for index in cells]
            words = sum(not chars[index][0].isdigit() for index in cells)
            pitch = [xs[half + i] - xs[i] for i in range(half)]
            if words == len(cells) and max(pitch) - min(pitch) <= 12:
                starts.append((xs[half], chars[row[0]][1].y0))
    result = []
    for x, _ in starts:
        same = sorted(y for other, y in starts if abs(other - x) <= 3)
        if len(same) < 5 or any(abs(x - known[0]) <= 3 for known in result):
            continue
        # The first half can be longer: keep its last rows with the list.
        bottom, spacing = same[-1], (same[-1] - same[0]) / (len(same) - 1)
        for row in sorted(rows.values(), key=lambda row: chars[row[0]][1].y0):
            y = chars[row[0]][1].y0
            if bottom + 3 < y <= bottom + spacing * 1.5 and all(
                    chars[index][1].x1 < x for index in row):
                bottom = y
        result.append((x, same[0], bottom))
    return result


def _column_order(chars, gutter):
    x, top, bottom = gutter
    before, left, right, after = [], [], [], []
    for index, (_, rect) in enumerate(chars):
        if rect.y0 < top - 3:
            before.append(index)
        elif rect.y0 > bottom + 3:
            after.append(index)
        else:
            (left if rect.x0 < x - 3 else right).append(index)
    return [chars[index] for index in before + left + right + after]


def _has_vertical_rules(page, chars, gutter):
    """Whether lines are drawn between the columns, as in a real table."""
    _, top, bottom = gutter
    inside = [rect for _, rect in chars if top <= rect.y0 <= bottom]
    left, right = min(rect.x0 for rect in inside), max(rect.x1 for rect in inside)
    covered = {}
    for drawing in page.get_drawings():
        for item in drawing["items"]:
            if item[0] == "l":
                start, end = item[1:3]
                if abs(start.x - end.x) > 1:
                    continue
                edges, y0, y1 = (start.x,), min(start.y, end.y), max(start.y, end.y)
            elif item[0] == "re":
                edges, y0, y1 = (item[1].x0, item[1].x1), item[1].y0, item[1].y1
            else:
                continue
            # A page background has edges outside the text, and shading behind
            # one entry covers a row or two. A table rule runs down the list.
            for x in edges:
                if left + 5 < x < right - 5:
                    covered[round(x)] = (covered.get(round(x), 0)
                                         + max(0, min(y1, bottom) - max(y0, top)))
    return any(length > (bottom - top) / 2 for length in covered.values())


def _read_folded_lists_by_column(old, new, old_pages, new_pages, mapping):
    for old_page, new_page in mapping.items():
        old_page, new_page = int(old_page), int(new_page)
        if not (0 <= old_page < len(old_pages) and 0 <= new_page < len(new_pages)):
            continue
        left, right = old_pages[old_page], new_pages[new_page]
        before = Levenshtein.distance([c for c, _ in left], [c for c, _ in right])
        if not before:
            continue
        for old_gutter in _folded_list_gutters(left):
            match = next((gutter for gutter in _folded_list_gutters(right)
                          if abs(gutter[0] - old_gutter[0]) <= 10), None)
            if (match is None or _has_vertical_rules(old[old_page], left, old_gutter)
                    or _has_vertical_rules(new[new_page], right, match)):
                continue
            old_order, new_order = _column_order(left, old_gutter), _column_order(right, match)
            after = Levenshtein.distance([c for c, _ in old_order], [c for c, _ in new_order])
            if after <= before / 2:
                old_pages[old_page], new_pages[new_page] = old_order, new_order
                break


def comparable_pages(old, new, old_chars, new_chars, mapping):
    """Return both versions' page characters without headers and list folding."""
    def drop(pages, skips):
        return [[char for index, char in enumerate(chars) if index not in skips.get(page, ())]
                for page, chars in enumerate(pages)]

    old_skips, new_skips = _margin_skips(
        old_chars, [page.rect.height for page in old],
        new_chars, [page.rect.height for page in new])
    old_pages, new_pages = drop(old_chars, old_skips), drop(new_chars, new_skips)
    _read_folded_lists_by_column(old, new, old_pages, new_pages, mapping)
    return old_pages, new_pages


def table_header_skips(old, new, old_pages, new_pages, segments):
    """Choose the reprinted table headers to leave out, segment by segment.

    A header is left out only when that makes the two versions more alike.
    Separate tables with the same titles are thus compared as they are.
    """
    headers = (_reprinted_table_headers(old, old_pages), _reprinted_table_headers(new, new_pages))
    skips = (set(), set())
    if not any(headers):
        return skips
    for old_start, old_end, new_start, new_end in segments:
        ranges = (range(old_start, old_end), range(new_start, new_end))
        found = [(side, page) for side in (0, 1) for page in ranges[side] if page in headers[side]]
        if not found:
            continue
        texts = [{page: "".join(char for char, _ in pages[page]) for page in span}
                 for pages, span in zip((old_pages, new_pages), ranges)]

        def distance(left_out):
            return Levenshtein.distance(*(
                "".join(texts[side][page][headers[side][page] if (side, page) in left_out else 0:]
                        for page in ranges[side]) for side in (0, 1)))

        chosen, best = set(), distance(())
        everything = set(found)
        score = distance(everything)
        if score < best:
            chosen, best = everything, score
        size = sum(map(len, texts[0].values())) * sum(map(len, texts[1].values()))
        if size * len(found) < 5e9:
            for item in found:
                trial = chosen ^ {item}
                score = distance(trial)
                if score < best - 3:    # ignore gains from chance matches
                    chosen, best = trial, score
        for side, page in chosen:
            skips[side].update((page, index) for index in range(headers[side][page]))
    return skips


def ascending_pairs(pairs):
    """Keep the longest run of (old page, new page) that moves forward on both sides."""
    ends, tails, previous = [], [], {}
    pairs = sorted(set(pairs), key=lambda pair: (pair[0], -pair[1]))
    for index, (_, new_page) in enumerate(pairs):
        place = bisect_left(ends, new_page)
        if place < len(ends) and ends[place] == new_page:
            continue
        previous[index] = tails[place - 1] if place else None
        ends[place:place + 1] = [new_page]
        tails[place:place + 1] = [index]
    result, index = [], tails[-1] if tails else None
    while index is not None:
        result.append(pairs[index])
        index = previous[index]
    return result[::-1]
