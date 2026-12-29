import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf as fitz

from modules.mapping.mapping import UseMapping
from modules.mapping.pdf_diff import (highlight_and_bookmark_diffs,
                                      build_diff_report, pages_needing_review,
                                      remove_legacy_review_borders, _coordinate_verifier,
                                      render_shared_diff_pdf, _moved_line_indexes)
from modules.mapping.text_content import normalize_symbol, page_text, is_page_visually_identical, chars_found_at_positions
from modules.mapping.blank_pages import get_blanks


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def pdf(self, name, pages):
        path = self.root / name
        with fitz.open() as doc:
            for index, text in enumerate(pages):
                page = doc.new_page()
                page.insert_text((50, 100), text)
                page.insert_text((280, 810), str(index + 1))
            doc.save(path)
        return str(path)

    def compare(self, old, new):
        template = str(self.root / 'template.pdf')
        table = UseMapping(old, new, str(self.root / 'mapping.csv'), template)
        mapping = {int(r.Old_Page)-1: int(r.New_Page)-1
                   for _, r in table.iterrows() if r.Mode == 'Global'}
        output = str(self.root / 'diff.pdf')
        pages, _ = highlight_and_bookmark_diffs(old, template, mapping, output)
        return table, pages, output

    def test_added_page_and_unique_mapping(self):
        old = self.pdf('old.pdf', ['Alpha definition ' * 8, 'Beta population ' * 8])
        new = self.pdf('new.pdf', ['Alpha definition ' * 8, 'New requirement', 'Beta population ' * 8])
        table, pages, _ = self.compare(old, new)
        self.assertEqual(table.New_Page.tolist(), [1, 3])
        self.assertEqual(pages, [2])

    def test_web_diff_uses_translucent_blue_highlight(self):
        old = self.pdf('old.pdf', ['Eligible patients'])
        new = self.pdf('new.pdf', ['Eligible patients now'])
        _, pages, output = self.compare(old, new)
        self.assertEqual(pages, [1])
        with fitz.open(output) as doc:
            page = doc[0]
            marks = list(page.annots() or [])
            self.assertTrue(any(a.type[1] == 'Highlight' for a in marks))
            self.assertFalse(any(a.type[1] == 'Underline' for a in marks))
            for annot in marks:
                if annot.type[1] == 'Highlight':
                    for actual, expected in zip(annot.colors['stroke'], (0.0, .7, 1.0)):
                        self.assertAlmostEqual(actual, expected)
                    self.assertAlmostEqual(annot.opacity, .25)

    def test_repeated_phrase_added_again_is_highlighted(self):
        old = self.pdf('old.pdf', ['FIGO stage applies. Code 3.19 and other information.'])
        new = self.pdf('new.pdf', ['FIGO stage applies. Code 3.19 FIGO stage and other information.'])
        output = str(self.root / 'repeated.pdf')
        highlight_and_bookmark_diffs(old, new, {0: 0}, output)
        with fitz.open(output) as doc:
            page = doc[0]
            locations = page.search_for('FIGO stage')
            marks = [a.rect for a in (page.annots() or []) if a.type[1] == 'Highlight']
            self.assertEqual(len(locations), 2)
            self.assertTrue(any(mark.intersects(locations[1]) for mark in marks))
            self.assertFalse(any(mark.intersects(locations[0]) for mark in marks))

    def test_web_diff_report_keeps_cross_page_change_page_numbers(self):
        old = self.pdf('old.pdf', ['Alpha ' * 12, 'Beta ' * 12])
        new = self.pdf('new.pdf', ['Alpha ' * 12, 'Inserted boundary rule. ' + 'Beta ' * 12])
        report = build_diff_report(old, new, {0: 0})
        self.assertEqual(report['status'], 'SUCCESS')
        self.assertGreaterEqual(report['change_count'], 1)
        self.assertFalse(any(change['cross_page'] for change in report['changes']))
        self.assertTrue(any(2 in change['new_pages'] for change in report['changes']))

    def test_web_diff_reports_edit_spanning_new_page_boundary(self):
        old = self.pdf('old.pdf', ['Alpha old phrase Beta'])
        new = self.pdf('new.pdf', ['Alpha revised', 'changed phrase Beta'])
        report = build_diff_report(old, new, {})
        self.assertEqual(report['cross_page_count'], 1)
        self.assertEqual(report['changes'][0]['new_pages'], [1, 2])

    def test_web_diff_includes_context_for_a_number_change(self):
        old = self.pdf('old.pdf', ['Patients aged 3 years are eligible'])
        new = self.pdf('new.pdf', ['Patients aged 4 years are eligible'])
        change = build_diff_report(old, new, {0: 0})['changes'][0]
        self.assertEqual((change['old_text'], change['new_text']), ('3', '4'))
        self.assertIn('aged', change['old_before'])
        self.assertIn('years', change['new_after'])

    def report_for_text(self, old_text, new_text):
        old = self.pdf('text-old.pdf', ['placeholder'])
        new = self.pdf('text-new.pdf', ['placeholder'])
        def chars(text):
            return [(c, fitz.Rect(10 + i * 10, 100, 20 + i * 10, 110))
                    for i, c in enumerate(text)]
        with patch('modules.mapping.text_content.page_characters',
                   side_effect=[chars(old_text), chars(new_text)]):
            return build_diff_report(old, new, {0: 0})

    def test_punctuation_only_changes_are_ignored(self):
        for old_text, new_text in [
                ('陰性的人數', '陰性的人數。'), ('稱"甲"者', '稱“甲”者'),
                ('甲，乙，丙', '甲、乙；丙'), ('手術(切除)者', '手術切除者'),
                ('neop-lastic', 'neoplastic'), ('診療........29', '診療......29'),
                ('年齡1,2歲', '年齡1、2歲'), ('共1–5項', '共1-5項')]:
            with self.subTest(old=old_text, new=new_text):
                self.assertEqual(self.report_for_text(old_text, new_text)['changes'], [])

    def test_marks_inside_numbers_and_codes_are_reported(self):
        for old_text, new_text in [
                ('劑量1.5克', '劑量15克'), ('代碼C50.1者', '代碼C501者'),
                ('條件≥5項', '條件>5項'), ('數值-5度', '數值5度'),
                ('ER-者', 'ER者'), ('ER(-)者', 'ER(+)者'), ('p<.05者', 'p<05者'),
                ('比例1:2者', '比例12者'), ('共1-5項', '共15項')]:
            with self.subTest(old=old_text, new=new_text):
                self.assertGreater(self.report_for_text(old_text, new_text)['change_count'], 0)

    def test_page_numbers_are_reported_without_dot_leaders(self):
        for old_text, new_text in [('膀胱癌診療........29', '膀胱癌診療......30'),
                                   ('-29-內文', '-30-內文')]:
            with self.subTest(old=old_text, new=new_text):
                changes = self.report_for_text(old_text, new_text)['changes']
                self.assertEqual([(c['old_text'], c['new_text']) for c in changes],
                                 [('29', '30')])
                self.assertEqual(len(changes[0]['new_marks']), 2)

    def test_punctuation_is_not_highlighted_inside_a_real_change(self):
        report = self.report_for_text('收案甲組病人', '收案乙，丙組病人')
        self.assertEqual(report['change_count'], 1)
        self.assertEqual(len(report['changes'][0]['new_marks']), 2)

    def test_table_label_split_by_page_break_is_not_marked(self):
        # The bracket beside the break is ignorable and must not hide the match.
        def cells(*parts):
            return [(c, fitz.Rect(x + i * 12, y, x + 12 + i * 12, y + 12))
                    for text, x, y in parts for i, c in enumerate(text)]
        body, rest = '排除息肉或廣泛切除之病人以及病歷資料不完整或於他院接受治療者(申報醫院原發部位手術方式', '(4.1.4)<30)參考文獻登記資料庫'
        whole = [cells(('分母排除', 100, 700), (body, 160, 700), (rest, 160, 715)), []]
        for label, expected in [('排除', []), ('新增', ['新增'])]:
            with self.subTest(label=label):
                split = [cells(('分母', 100, 700), (body, 160, 700)),
                         cells((label, 100, 60), (rest, 160, 60))]
                old = self.pdf('split-old.pdf', ['a', 'b'])
                new = self.pdf('split-new.pdf', ['a', 'b'])
                with patch('modules.mapping.text_content.page_characters',
                           side_effect=whole + split):
                    report = build_diff_report(old, new, {})
                self.assertEqual([c['new_text'] for c in report['changes'] if c['new_text']],
                                 expected)

    def layout_pdf(self, name, pages):
        """Write pages given as lists of (x, y, text) or ('table', y, rows)."""
        path = self.root / name
        with fitz.open() as doc:
            for items in pages:
                page = doc.new_page(width=595, height=842)
                for x, y, text in items:
                    if x == 'table':
                        for number, row in enumerate(text):
                            for column, value in enumerate(row):
                                cell = fitz.Rect(60 + 150 * column, y + 20 * number,
                                                 210 + 150 * column, y + 20 * number + 20)
                                page.draw_rect(cell)
                                page.insert_text((cell.x0 + 4, cell.y0 + 14), value, fontname='china-t')
                    else:
                        page.insert_text((x, y), text, fontname='china-t')
            doc.save(path)
        return str(path)

    def layout_changes(self, old, new):
        old, new = self.layout_pdf('old.pdf', old), self.layout_pdf('new.pdf', new)
        report = build_diff_report(old, new, {i: i for i in range(len(fitz.open(old)))})
        return [(c['old_text'], c['new_text']) for c in report['changes']]

    @staticmethod
    def running_pages(count, header, moved=0, edit=None, first=11):
        """Pages of numbered lines below a header with a page number."""
        lines = [f'內文第{chr(0x4e00 + 37 * n)}{chr(0x5e00 + 53 * n)}段說明文字' for n in range(count * 20)]
        if edit is not None:
            lines[edit] = '修改後的句子'
        # Moving the page breaks puts every header beside different body text.
        breaks = [0] + [20 * n - moved for n in range(1, count)] + [len(lines)]
        pages = []
        for n in range(count):
            number = str(n + first)
            # One text line, as in real manuals; odd and even pages are mirrored.
            page = [(60, 50, (' ' * 30).join((header, number) if n % 2 else (number, header)))]
            page += [(60, 100 + 30 * i, line) for i, line in enumerate(lines[breaks[n]:breaks[n + 1]])]
            pages.append(page)
        return pages

    def test_running_header_beside_moved_page_break_is_not_marked(self):
        old = self.running_pages(6, '第一部分編碼原則總論')
        self.assertEqual(self.layout_changes(old, self.running_pages(6, '第一部分編碼原則總論', 2, first=14)), [])
        # An edit beside the page break must be reported without the header.
        for edit in (50, 57, 58, 59, 60):
            changes = self.layout_changes(old, self.running_pages(6, '第一部分編碼原則總論', 2, edit, first=14))
            self.assertIn('修改後的句子', ''.join(new for _, new in changes))
            self.assertNotIn('編碼原則', str(changes))

    def test_running_footer_with_text_is_not_marked(self):
        def footers(pages):
            return [[(x, 815 if y == 50 else y - 40, text) for x, y, text in page] for page in pages]
        old, new, edited = (footers(self.running_pages(6, '國民健康署編印', moved, edit, first))
                            for moved, edit, first in ((0, None, 11), (2, None, 14), (2, 58, 14)))
        self.assertEqual(self.layout_changes(old, new), [])
        changes = self.layout_changes(old, edited)
        self.assertIn('修改後的句子', ''.join(new for _, new in changes))
        self.assertNotIn('健康署', str(changes))

    def test_changed_running_header_is_still_reported(self):
        old = self.running_pages(6, '2018年版編碼手冊')
        changes = self.layout_changes(old, self.running_pages(6, '2025年版編碼手冊', 2))
        self.assertTrue(changes)
        self.assertTrue(any('25' in new for _, new in changes), changes)

    def test_section_number_in_page_margin_is_not_a_page_number(self):
        def pages(numbers):
            return [[(60, 50, f'指標{n}'), (60, 120, f'相同的內容{chr(0x4e00 + 91 * i)}'), (60, 150, '定義與說明文字')]
                    for i, n in enumerate(numbers)]
        self.assertTrue(self.layout_changes(pages([1, 2, 3, 4, 5]), pages([1, 2, 3, 4, 6])))

    def table_pages(self, first, second, title=('編碼', '定義')):
        return [[(60, 100, '分期編碼原則'), ('table', 730 - 20 * len(first), [title] + first)],
                [('table', 60, [title] + second), (60, 700, '後續說明文字')]]

    def test_reprinted_table_title_is_not_marked(self):
        rows = [(f'{n}0', f'{chr(0x4e00 + 41 * n)}{chr(0x5e00 + 67 * n)}類病理組織') for n in range(1, 21)]
        old = self.table_pages(rows[:10], rows[10:])
        self.assertEqual(self.layout_changes(old, self.table_pages(rows[:8], rows[8:])), [])
        # An edited row beside the page break must not include the title.
        for edit in (8, 9, 14):
            edited = rows[:edit] + [(rows[edit][0], '全新的說明')] + rows[edit + 1:]
            changes = self.layout_changes(old, self.table_pages(edited[:8], edited[8:]))
            self.assertIn('全新的說明', ''.join(new for _, new in changes))
            self.assertNotIn('編碼', str(changes))

    def test_table_code_beside_the_page_number_is_kept(self):
        from modules.mapping.text_content import page_text
        with fitz.open() as doc:
            page = doc.new_page(width=600, height=800)
            page.insert_text((50, 740), '998')
            page.insert_text((150, 740), 'percentage unknown')
            page.insert_text((290, 770), '142')
            self.assertEqual(page_text(page), '998percentageunknown')

    def test_scroll_pairs_only_move_forward(self):
        from modules.mapping.page_layout import ascending_pairs
        self.assertEqual(ascending_pairs([]), [])
        self.assertEqual(ascending_pairs([(1, 1), (2, 9), (3, 2), (4, 4), (5, 4)]), [(1, 1), (3, 2), (4, 4)])

    def test_code_shared_by_unrelated_passages_is_still_marked(self):
        from modules.mapping.pdf_diff import _changed_spans
        # The passages share 0 and 988, with only a tiny edit between them.
        old = 'SSF5欄位長度3編碼範圍000-089,988,996,999癌登欄位序號8'
        new = ('000乳癌病患接受手術因術中SLNmappingfailure醫師於同次手術執行ALND0/5)'
               '988乳癌病患經前導性治療後接受手術因術中SLNmappingfailure醫師於同次手術執行ALND0/')
        self.assertEqual(_changed_spans(old, new), [(0, len(old), 0, len(new))])

    def test_unchanged_words_between_changed_numbers_are_not_marked(self):
        from modules.mapping.pdf_diff import _changed_spans
        self.assertEqual(_changed_spans('12637單位占1034', '98521單位占7785'),
                         [(0, 5, 0, 5), (8, 12, 8, 12)])

    def test_changed_table_title_is_marked_once_not_on_every_page(self):
        rows = [(f'{n}0', f'{chr(0x4e00 + 41 * n)}{chr(0x5e00 + 67 * n)}類病理組織') for n in range(1, 21)]
        old = self.table_pages(rows[:10], rows[10:])
        new = self.table_pages(rows[:8], rows[8:], ('編碼', '定義', '備註'))
        changes = self.layout_changes(old, new)
        self.assertEqual(sum(text.count('備註') for _, text in changes), 1, changes)

    def test_repeated_data_row_below_reprinted_title_is_reported(self):
        rows = [(f'{n}0', f'{chr(0x4e00 + 41 * n)}{chr(0x5e00 + 67 * n)}類病理組織') for n in range(1, 21)]
        old = self.table_pages(rows[:10], rows[10:])
        # The last row is printed again under the reprinted title.
        changes = self.layout_changes(old, self.table_pages(rows[:10], [rows[9]] + rows[10:]))
        self.assertTrue(changes)

    def name_list(self, right, left=None):
        left = left or [(f'{chr(0x738b + 31 * n)}文{chr(0x5e00 + 61 * n)}', f'{chr(0x4e00 + 83 * n)}山醫院') for n in range(12)]
        page = [(60, 60, '修訂小組名單')]
        for x, half in ((78, left), (318, right)):
            for n, (name, place) in enumerate(half):
                page += [(x, 100 + 22 * n, name), (x + 50, 100 + 22 * n, place)]
        # Emit row by row, as word processors do.
        return [sorted(page, key=lambda item: (item[1], item[0]))]

    def test_name_added_to_folded_list_marks_only_that_name(self):
        right = [(f'{chr(0x9673 + 17 * n)}小{chr(0x6100 + 59 * n)}', f'{chr(0x5317 + 71 * n)}區醫院') for n in range(11)]
        old = self.name_list(right)
        changes = self.layout_changes(old, self.name_list(right[:3] + [('林新增', '花蓮醫院')] + right[3:]))
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0][0], '')
        self.assertLessEqual(len(changes[0][1]), 8)
        # Two people exchanging hospitals is a real change.
        swapped = right.copy()
        swapped[2], swapped[7] = (right[2][0], right[7][1]), (right[7][0], right[2][1])
        self.assertTrue(self.layout_changes(old, self.name_list(swapped)))

    def test_short_last_line_moves_with_its_sentence(self):
        def pages(moved, end='報。'):
            sentence = [(60, 0, '例外若個案之病理檢查報告非惡性則此個案須申'), (60, 20, end)]
            first = [(60, 100 + 30 * n, f'前段{chr(0x4e00 + 77 * n)}{chr(0x5e00 + 43 * n)}說明文字內容') for n in range(20)]
            second = [(60, 200 + 30 * n, f'後段{chr(0x4f00 + 77 * n)}{chr(0x5f00 + 43 * n)}說明文字內容') for n in range(18)]
            top = 720 if moved else 100
            placed = [(x, y + top, text) for x, y, text in sentence]
            header = [(60, 50, '附錄甲')], [(60, 50, '附錄乙')]
            return [header[0] + first + (placed if moved else []), header[1] + ([] if moved else placed) + second]
        old = pages(False)
        self.assertFalse(any('報' in a + b for a, b in self.layout_changes(old, pages(True))))
        self.assertTrue(any('告' in b for _, b in self.layout_changes(old, pages(True, '告。'))))

    def test_repeated_number_and_stage_are_not_discarded(self):
        for old_text, new_text in [('Dose 3 cases', 'Dose 33 cases'),
                                   ('Stage II', 'Stage III')]:
            with self.subTest(old=old_text, new=new_text):
                old = self.pdf('number-old.pdf', [old_text])
                new = self.pdf('number-new.pdf', [new_text])
                report = build_diff_report(old, new, {0: 0})
                self.assertGreater(report['change_count'], 0)
                self.assertTrue(any(c['new_marks'] for c in report['changes']))

    def test_arrow_direction_change_is_detected(self):
        old = self.pdf('arrow-old.pdf', ['placeholder'])
        new = self.pdf('arrow-new.pdf', ['placeholder'])
        rect = fitz.Rect(10, 100, 20, 110)
        old_text, new_text = 'AB\u2192CD', 'AB\u2190CD'
        with patch('modules.mapping.text_content.page_characters', side_effect=[
                [(char, rect) for char in old_text],
                [(char, rect) for char in new_text]]):
            report = build_diff_report(old, new, {0: 0})
        self.assertTrue(any(c['old_text'] == '\u2192' and c['new_text'] == '\u2190'
                            for c in report['changes']))

    def test_cross_page_label_reordering_does_not_hide_real_deletion(self):
        old = self.pdf('label-old.pdf', ['placeholder'])
        new = self.pdf('label-new.pdf', ['placeholder'])
        rect = fitz.Rect(10, 100, 20, 110)
        before = 'HeaderEXEXPolypwideexcisionpersonsurgeryEND'
        for after, expected in [
                ('HeaderEXPolypwideexcisionpersonsurgeryEXEND', False),
                ('HeaderEXPolypwideexcisionpersonsurgeryEND', True)]:
            with self.subTest(after=after):
                with patch('modules.mapping.text_content.page_characters', side_effect=[
                        [(char, rect) for char in before],
                        [(char, rect) for char in after]]):
                    report = build_diff_report(old, new, {0: 0})
                self.assertEqual(any(c['old_text'] == 'EX' and not c['new_text']
                                     for c in report['changes']), expected)

    def test_calibri_private_space_does_not_erase_other_fonts(self):
        class TaggedPage:
            rect = fitz.Rect(0, 0, 500, 800)
            def get_text(self, mode):
                return {'blocks': [{'lines': [{'bbox': (10, 100, 100, 112), 'spans': [
                    {'font': 'Calibri', 'chars': [{'c': '\uf020', 'bbox': (10, 100, 20, 112)}]},
                    {'font': 'OtherFont', 'chars': [{'c': '\uf020', 'bbox': (30, 100, 40, 112)}]},
                ]}]}]}
        self.assertEqual(page_text(TaggedPage()), '\uf020')

    def test_wingdings_bullet_is_font_scoped(self):
        class TaggedPage:
            rect = fitz.Rect(0, 0, 500, 800)
            def get_text(self, mode):
                return {'blocks': [{'lines': [{'bbox': (10, 100, 80, 112), 'spans': [
                    {'font': 'Wingdings-Regular', 'chars': [{'c': '\uf09f', 'bbox': (10, 100, 20, 112)}]},
                    {'font': 'OtherFont', 'chars': [{'c': '\uf09f', 'bbox': (30, 100, 40, 112)}]},
                ]}]}]}
        self.assertEqual(page_text(TaggedPage()), '•\uf09f')

    def test_symbol_fonts_match_however_the_export_names_them(self):
        bullets = [('Wingdings-Regular', '\uf09f'), ('Wingdings', '\uf09f'),
                   ('ABCDEF+Wingdings', '\uf09f'), ('Wingdings-Regular', '\u26ab'),
                   ('Wingdings', '\uf06c'), ('Symbol', '\uf0b7'), ('SymbolMT', '\uf0b7')]
        for font, char in bullets:
            with self.subTest(font=font, char=ascii(char)):
                self.assertEqual(normalize_symbol(font, char), '•')
        for fonts, code, expected in [
                (('Wingdings2', 'Wingdings 2'), '\uf0a3', '£'),
                (('Wingdings', 'Wingdings-Regular'), '\uf0fe', 'þ'),
                (('Symbol', 'SymbolMT'), '\uf0a3', '≤'),
                (('Symbol', 'SymbolMT'), '\uf0b3', '≥')]:
            for font in fonts:
                with self.subTest(font=font, expected=expected):
                    self.assertEqual(normalize_symbol(font, code), expected)

    def test_unknown_symbols_are_kept(self):
        for font, char in [('OtherFont', '\uf09f'), ('Wingdings', '\uf0a8'),
                           ('Wingdings 3', '\uf06e'), ('SymbolMT', 'α'),
                           ('Arial', 'l'), ('SymbolSetText', '\uf0b7')]:
            with self.subTest(font=font, char=ascii(char)):
                self.assertEqual(normalize_symbol(font, char), char)

    def test_checkbox_change_is_reported_but_bullet_font_change_is_not(self):
        def report(old_chars, new_chars):
            def page(values):
                spans = [{'font': font, 'chars': [
                    {'c': char, 'bbox': (10 + i * 12, 100, 21 + i * 12, 112)}]}
                    for i, (font, char) in enumerate(values)]
                raw = {'blocks': [{'lines': [{'bbox': (10, 100, 400, 112), 'spans': spans}]}]}
                class Page:
                    rect = fitz.Rect(0, 0, 500, 800)
                    def get_text(self, mode):
                        return raw
                from modules.mapping.text_content import page_characters
                return page_characters(Page())
            old = self.pdf('symbol-old.pdf', ['a'])
            new = self.pdf('symbol-new.pdf', ['a'])
            sides = [page(old_chars), page(new_chars)]
            with patch('modules.mapping.text_content.page_characters', side_effect=sides):
                return build_diff_report(old, new, {0: 0})
        text = [('Arial', c) for c in '品質監測指標項目']
        self.assertEqual(report([('Wingdings-Regular', '\uf09f')] + text,
                                [('Symbol', '\uf0b7')] + text)['changes'], [])
        self.assertEqual(report([('Wingdings-Regular', '\uf0fe')] + text,
                                [('Wingdings 2', '\uf0a3')] + text)['change_count'], 1)

    def test_out_of_order_identical_header_is_recognized_by_position(self):
        def make_page(value, header_y=80):
            body = [(c, fitz.Rect(i * 5, 400, i * 5 + 4, 410))
                    for i, c in enumerate('body text ' * 12 + value)]
            header = [(c, fitz.Rect(20 + i * 5, header_y, 24 + i * 5, header_y + 10))
                      for i, c in enumerate('HEADER')]
            return body + header
        old, new = [make_page('3')], [make_page('4')]
        old_skip, new_skip = _moved_line_indexes(old, new, {0: 0})
        self.assertEqual(len(old_skip), 6)
        self.assertEqual(len(new_skip), 6)
        self.assertTrue(all(page == 0 and old[page][i][0] in 'HEADER' for page, i in old_skip))
        self.assertEqual(_moved_line_indexes(old, [make_page('4', 120)], {0: 0}), (set(), set()))

    def test_single_hidden_duplicate_is_removed_but_visible_repetition_remains(self):
        class TaggedPage:
            rect = fitz.Rect(0, 0, 500, 800)
            def get_text(self, mode):
                chars = [
                    {'c': 'A', 'bbox': (10, 100, 20, 112)},
                    {'c': '3', 'bbox': (20, 100, 20, 112)},
                    {'c': '3', 'bbox': (30, 100, 40, 112)},
                    {'c': '3', 'bbox': (40, 100, 50, 112)},
                ]
                return {'blocks': [{'lines': [{'bbox': (10, 100, 50, 112),
                                                'spans': [{'chars': chars}]}]}]}
        self.assertEqual(page_text(TaggedPage()), 'A33')

    def test_shared_old_pdf_marks_deleted_text(self):
        old = self.pdf('delete-old.pdf', ['Eligible patients include obsolete cases'])
        new = self.pdf('delete-new.pdf', ['Eligible patients include cases'])
        report = build_diff_report(old, new, {0: 0})
        output = str(self.root / 'old-deletions.pdf')
        render_shared_diff_pdf(old, report, 'old', output)
        with fitz.open(output) as doc:
            page = doc[0]
            deleted = page.search_for('obsolete')[0]
            self.assertTrue(any(a.rect.intersects(deleted) for a in page.annots() or []
                                if a.type[1] == 'Highlight'))

    def test_coordinate_matching_is_order_independent_and_checks_multiplicity(self):
        r = fitz.Rect
        original = [('A', r(10, 10, 15, 20)), ('B', r(30, 10, 35, 20))]
        reordered = [('B', r(30.9, 10, 35, 20)), ('A', r(10, 10.9, 15, 20))]
        self.assertTrue(is_page_visually_identical(original, reordered))
        self.assertFalse(is_page_visually_identical(original, reordered[:1]))
        self.assertFalse(is_page_visually_identical(original, [('B', reordered[1][1]), reordered[0]]))
        self.assertFalse(is_page_visually_identical([], []))

    def test_diff_coordinate_verification_uses_both_mapped_pages(self):
        r = fitz.Rect
        a = ('A', r(10, 20, 15, 30))
        b = ('B', r(30, 20, 35, 30))
        self.assertTrue(chars_found_at_positions([a], [b, a]))
        self.assertFalse(chars_found_at_positions([], [a]))
        verify = _coordinate_verifier([[a, b]], [[], [a, b]], {0: 1})
        self.assertTrue(verify([('A', 0, a[1])], [('B', 1, b[1])]))
        self.assertFalse(verify([('A', 0, a[1])], [('B', 0, b[1])]))
        self.assertFalse(verify([('A', 0, a[1])], []))
        self.assertFalse(verify([('A', 0, a[1])], [('C', 1, b[1])]))
        ambiguous = _coordinate_verifier([[a], [a]], [[a]], {0: 0, 1: 0})
        self.assertFalse(ambiguous([('A', 0, a[1])], [('A', 0, a[1])]))

    def test_reordered_characters_filtered_while_real_change_remains(self):
        paths = [self.root / 'position-old.pdf', self.root / 'position-new.pdf']
        for version, path in enumerate(paths):
            with fitz.open() as doc:
                page = doc.new_page()
                glyphs = [('A', (50, 100)), ('B', (60, 100)), ('C', (70, 100))]
                for char, point in (glyphs[::-1] if version else glyphs):
                    page.insert_text(point, char)
                page.insert_text((50, 150), 'unchanged background ' * 4)
                page.insert_text((50, 200), '3' if version == 0 else '4')
                doc.save(path)
        old, new = map(str, paths)
        report = build_diff_report(old, new, {0: 0})
        self.assertEqual([(c['old_text'], c['new_text']) for c in report['changes']], [('3', '4')])
        out = str(self.root / 'position-diff.pdf')
        highlight_and_bookmark_diffs(old, new, {0: 0}, out)
        with fitz.open(out) as doc:
            page = doc[0]
            marks = [a.rect for a in page.annots() or [] if a.type[1] == 'Highlight']
            self.assertTrue(any(rect.intersects(page.search_for('4')[0]) for rect in marks))
            self.assertFalse(any(rect.intersects(page.search_for('A')[0]) for rect in marks))

    def test_shared_diff_handles_moved_heading_and_number_change(self):
        paths = [self.root / 'shared-old.pdf', self.root / 'shared-new.pdf']
        heading = 'Industry safety analysis'
        for version, path in enumerate(paths):
            with fitz.open() as doc:
                first = doc.new_page()
                first.insert_text((50, 100), 'Previous section has stable content.')
                if not version:
                    first.insert_text((50, 700), heading)
                second = doc.new_page()
                if version:
                    second.insert_text((50, 100), heading)
                second.insert_text((50, 150), 'Rate is 20.87 percent' if not version else 'Rate is 23.69 percent')
                doc.save(path)
        report = build_diff_report(str(paths[0]), str(paths[1]), {0: 0, 1: 1})
        self.assertTrue(any(c['old_text'] and c['new_text'] for c in report['changes']))
        for side, source, page_number in [('old', paths[0], 0), ('new', paths[1], 1)]:
            output = str(self.root / (side + '-shared.pdf'))
            render_shared_diff_pdf(str(source), report, side, output)
            with fitz.open(output) as doc:
                page = doc[page_number]
                heading_rect = page.search_for(heading)[0]
                self.assertFalse(any(a.rect.intersects(heading_rect) for a in page.annots() or [] if a.type[1] == 'Highlight'))
                number_page = doc[1]
                number = number_page.search_for('20.87' if side == 'old' else '23.69')[0]
                self.assertTrue(any(a.rect.intersects(number) for a in number_page.annots() or [] if a.type[1] == 'Highlight'))

    def test_reordered_pdf_text_is_ignored_but_real_change_is_kept(self):
        paths = [self.root / 'coordinate-old.pdf', self.root / 'coordinate-new.pdf']
        for version, path in enumerate(paths):
            with fitz.open() as doc:
                for index in range(10):
                    page = doc.new_page()
                    words = [((50, 100), 'left value'), ((250, 100), 'right value')]
                    if version and index == 4:
                        words.reverse()
                    for point, text in words:
                        page.insert_text(point, text)
                    if index == 9:
                        page.insert_text((50, 150), '3' if version == 0 else '4')
                doc.save(path)
        report = build_diff_report(str(paths[0]), str(paths[1]), {i: i for i in range(10)})
        self.assertFalse(any(5 in c['new_pages'] for c in report['changes']))
        self.assertTrue(any(10 in c['new_pages'] and c['old_text'] == '3'
                            and c['new_text'] == '4' for c in report['changes']))

    def test_web_diff_does_not_silently_limit_change_count(self):
        old = self.pdf('old.pdf', [''])
        new = self.pdf('new.pdf', [''])
        old_text = ('A' + 'x' * 31) * 1001
        new_text = ('B' + 'x' * 31) * 1001
        rect = fitz.Rect(10, 10, 20, 20)
        with patch('modules.mapping.text_content.page_characters', side_effect=[
                [(char, rect) for char in old_text],
                [(char, rect) for char in new_text]]):
            report = build_diff_report(old, new, {})
        self.assertEqual(report['change_count'], 1001)
        self.assertEqual(len(report['changes']), 1001)

    def test_review_notice_does_not_spread_across_unmatched_page_run(self):
        old = ['An old definition']
        new = ['A completely different definition', 'continuation', 'appendix']
        self.assertEqual(pages_needing_review(old, new, {0: 0}), [1, 2])

    def test_uncertain_page_has_web_review_notice_without_pdf_border(self):
        old = self.pdf('old.pdf', ['Exclude none'])
        new = self.pdf('new.pdf', ['Exclude radical surgery patients'])
        output = str(self.root / 'review.pdf')
        highlight_and_bookmark_diffs(old, new, {0: 0}, output)
        report = build_diff_report(old, new, {0: 0})
        self.assertEqual(report['review_pages'], [1])
        with fitz.open(output) as doc:
            page = doc[0]
            kinds = [annot.type[1] for annot in page.annots() or []]
            self.assertNotIn('Square', kinds)
            self.assertIn('Highlight', kinds)

    def test_existing_diff_download_removes_only_generated_review_border(self):
        path = self.root / 'legacy.pdf'
        with fitz.open() as doc:
            page = doc.new_page()
            generated = page.add_rect_annot(fitz.Rect(8, 8, 580, 830))
            generated.set_info(content='此頁跨頁重排或 PDF 文字順序較複雜；請核對。')
            generated.update()
            user_square = page.add_rect_annot(fitz.Rect(20, 20, 40, 40))
            user_square.set_info(content='使用者原有註記')
            user_square.update()
            doc.save(path)
        cleaned = remove_legacy_review_borders(path.read_bytes())
        with fitz.open(stream=cleaned, filetype='pdf') as doc:
            squares = [a for a in doc[0].annots() or [] if a.type[1] == 'Square']
            self.assertEqual(len(squares), 1)
            self.assertEqual(squares[0].info['content'], '使用者原有註記')

    def test_repagination_does_not_mark_unchanged_text(self):
        old = self.pdf('old.pdf', ['First definition and second definition'])
        new = self.pdf('new.pdf', ['First definition', 'and second definition'])
        _, pages, _ = self.compare(old, new)
        self.assertEqual(pages, [])

    def test_repeated_label_on_next_page_is_not_marked(self):
        old = self.pdf('old.pdf', ['Exclusion: excluded patients with surgery (4.1.4)<30'])
        new = self.pdf('new.pdf', ['Exclusion: excluded patients with surgery', 'Exclusion: (4.1.4)<30'])
        output = str(self.root / 'continuation.pdf')
        highlight_and_bookmark_diffs(old, new, {}, output)
        with fitz.open(output) as doc:
            page = doc[1]
            label = page.search_for('Exclusion:')[0]
            self.assertFalse(any(a.rect.intersects(label) for a in (page.annots() or [])
                                 if a.type[1] == 'Highlight'))

    def test_new_condition_on_next_page_is_marked(self):
        old = self.pdf('old.pdf', ['Exclusion: excluded patients with surgery (4.1.4)<30'])
        new = self.pdf('new.pdf', ['Exclusion: excluded patients with surgery', 'Exclusion: severe cases (4.1.4)<30'])
        output = str(self.root / 'new-condition.pdf')
        highlight_and_bookmark_diffs(old, new, {}, output)
        with fitz.open(output) as doc:
            page = doc[1]
            condition = page.search_for('severe cases')[0]
            self.assertTrue(any(a.rect.intersects(condition) for a in (page.annots() or [])
                                if a.type[1] == 'Highlight'))

    def test_deletion_is_in_web_report_without_pdf_note_icon(self):
        old = self.pdf('old.pdf', ['Eligible patients include obsolete cases'])
        new = self.pdf('new.pdf', ['Eligible patients include cases'])
        _, pages, output = self.compare(old, new)
        self.assertEqual(pages, [1])
        with fitz.open(output) as doc:
            page = doc[0]
            self.assertFalse(any(a.type[1] == 'Text' for a in page.annots() or []))
        report = build_diff_report(old, new, {0: 0})
        self.assertTrue(any('obsolete' in c['old_text'] for c in report['changes']))

    def test_inserted_note_page_keeps_migration_offsets(self):
        old = self.pdf('old.pdf', ['First long definition', '', 'Last long definition'])
        new = self.pdf('new.pdf', ['First long definition', 'Last long definition'])
        table, pages, output = self.compare(old, new)
        self.assertEqual(table.New_Page.tolist(), [1, 2, 3])
        self.assertEqual(table.Mode.tolist(), ['Global', 'Blank Page Inserted', 'Global'])
        self.assertEqual(pages, [])
        with fitz.open(output) as doc:
            self.assertEqual(len(doc), 3)
            self.assertEqual(page_text(doc[1]), '')

    def test_overlaid_text_deduplicated(self):
        path = self.root / 'overlay.pdf'
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_text((50, 100), 'Example')
            page.insert_text((50, 100), 'Example')
            doc.save(path)
        with fitz.open(path) as doc:
            self.assertEqual(page_text(doc[0]), 'Example')

    def test_zero_width_replacement_keeps_repeated_characters(self):
        class TaggedPage:
            rect = fitz.Rect(0, 0, 500, 800)

            def get_text(self, mode):
                hidden = '切除手術的病患於術後'
                visible = '除手術的病患於術後'
                chars = ([{'c': '食', 'bbox': (10, 100, 20, 112)}] +
                         [{'c': c, 'bbox': (20, 100, 20, 112)} for c in hidden] +
                         [{'c': c, 'bbox': (20+i*10, 100, 30+i*10, 112)}
                          for i, c in enumerate(visible)])
                return {'blocks': [{'lines': [{'bbox': (10, 100, 150, 112),
                                                'spans': [{'chars': chars}]}]}]}

        self.assertEqual(page_text(TaggedPage()), '食切除手術的病患於術後')

    def test_symbol_normalization_does_not_change_text_font_currency(self):
        class SymbolPage:
            rect = fitz.Rect(0, 0, 500, 800)

            def get_text(self, mode):
                spans = [
                    {'font': 'Wingdings2', 'chars': [{'c': '\uf0a3', 'bbox': (10, 100, 20, 112)}]},
                    {'font': 'Arial', 'chars': [{'c': '£', 'bbox': (30, 100, 40, 112)}]},
                    {'font': 'Arial', 'chars': [{'c': '\uf0a3', 'bbox': (50, 100, 60, 112)}]},
                    {'font': 'Wingdings-Regular', 'chars': [{'c': '\uf0e0', 'bbox': (70, 100, 80, 112)}]},
                    {'font': 'Arial', 'chars': [{'c': '\uf0e0', 'bbox': (90, 100, 100, 112)}]},
                ]
                return {'blocks': [{'lines': [{'bbox': (10, 100, 40, 112), 'spans': spans}]}]}

        self.assertEqual(page_text(SymbolPage()), '££\uf0a3→\uf0e0')

    def test_annotation_migration_reads_new_mapping(self):
        from modules.move_annotation.pdf_annotation_migrate import migrate_all_to_pdf
        old = self.pdf('old.pdf', ['Alpha definition ' * 5, 'Beta population ' * 5])
        new = self.pdf('new.pdf', ['Alpha definition ' * 5, 'Added section', 'Beta population ' * 5])
        self.compare(old, new)
        annotated = str(self.root / 'notes.pdf')
        with fitz.open(old) as doc:
            page = doc[1]
            page.add_highlight_annot(page.search_for('Beta')[0])
            doc.save(annotated)
        result = str(self.root / 'moved.pdf')
        migrate_all_to_pdf(annotated, str(self.root / 'template.pdf'),
                           str(self.root / 'mapping.csv'), result)
        with fitz.open(result) as doc:
            page = doc[2]
            self.assertTrue(any(a.type[1] == 'Highlight' for a in page.annots() or []))

    def test_notes_of_unmatched_pages_are_kept(self):
        from modules.move_annotation.pdf_annotation_migrate import migrate_all_to_pdf
        lines = ['Alpha definition of the registry', 'Removed paragraph about screening', 'Gamma follow up interval']
        old = self.pdf('old.pdf', [lines[0], f'{lines[1]}\n{lines[2]}', 'Delta closing section'])
        new = self.pdf('new.pdf', [lines[0], lines[2], 'Delta closing section'])
        with fitz.open(old) as doc:
            for text in lines[1:]:
                doc[1].add_highlight_annot(doc[1].search_for(text)[0])
            doc.save(self.root / 'notes.pdf')
        csv_path = self.root / 'pages.csv'
        csv_path.write_text('Old_Page,New_Page\n1,1\n2,\n3,3\n', encoding='utf-8-sig')
        result = self.root / 'moved.pdf'
        unsure = migrate_all_to_pdf(str(self.root / 'notes.pdf'), new, str(csv_path), str(result))
        # 原文還在的跟著原文走；原文已刪除的保留在推算的頁面並列出來
        self.assertEqual([(n['page'], n['new_page'], n['kind']) for n in unsure], [(2, 2, 'Highlight')])
        self.assertEqual(unsure[0]['text'], lines[1].replace(' ', ''))
        with fitz.open(result) as doc:
            page = doc[1]
            notes = list(page.annots())
            self.assertEqual(len(notes), 2)
            target = page.search_for(lines[2])[0]
            self.assertTrue(any(abs(note.rect.y0 - target.y0) < 6 for note in notes))

    def test_expected_page_stays_between_matched_pages(self):
        from modules.move_annotation.pdf_annotation_migrate import expected_page
        self.assertEqual(expected_page(22, (16, 16), (23, 23), 204), 22)
        self.assertEqual(expected_page(99, (96, 96), (101, 97), 204), 96)
        self.assertEqual(expected_page(0, None, (2, 4), 10), 2)
        self.assertEqual(expected_page(12, (9, 8), None, 10), 9)

    def test_picture_page_is_not_taken_for_an_added_blank_page(self):
        import json
        from modules.move_annotation.create_template import generate_dynamic_template
        old = self.pdf('old.pdf', ['First page text', '', 'Third page text'])
        with fitz.open(old) as doc:
            pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 2, 2), 0)
            doc[1].insert_image(fitz.Rect(20, 100, 100, 200), pixmap=pixmap)
            doc.save(self.root / 'picture.pdf')
        picture = str(self.root / 'picture.pdf')
        json_path = self.root / 'record.json'
        json_path.write_text(json.dumps({'blank_pages': {'old_blanks': get_blanks(picture)}}))
        csv_path = self.root / 'pages.csv'
        csv_path.write_text('Old_Page,New_Page\n1,1\n2,2\n3,3\n', encoding='utf-8-sig')
        args = (picture, str(json_path), str(csv_path), picture, str(self.root / 'T.pdf'), str(self.root / 'M.csv'))
        self.assertFalse(generate_dynamic_template(*args, picture))

    def test_notes_stay_on_their_text_when_pages_are_cropped_differently(self):
        from modules.move_annotation.pdf_annotation_migrate import migrate_all_to_pdf
        text = 'Population density of the reporting area'
        plain = self.pdf('plain.pdf', [text])
        crops = {'none': None, 'left': fitz.Rect(30, 20, 560, 800), 'other': fitz.Rect(10, 40, 590, 830)}
        csv_path = self.root / 'pages.csv'
        csv_path.write_text('Old_Page,New_Page\n1,1\n', encoding='utf-8-sig')
        for name, crop in crops.items():
            with fitz.open(plain) as doc:
                if crop:
                    doc[0].set_cropbox(crop)
                doc.save(self.root / f'new_{name}.pdf')
                page = doc[0]
                page.add_highlight_annot(page.search_for('density')[0])
                page.add_rect_annot(page.search_for('Population')[0])
                doc.save(self.root / f'old_{name}.pdf')
        for old in crops:
            for new in crops:
                with self.subTest(old=old, new=new):
                    source, target = self.root / f'old_{old}.pdf', self.root / f'new_{new}.pdf'
                    before = source.read_bytes(), target.read_bytes()
                    result = self.root / f'{old}_{new}.pdf'
                    migrate_all_to_pdf(str(source), str(target), str(csv_path), str(result))
                    self.assertEqual((source.read_bytes(), target.read_bytes()), before)
                    with fitz.open(result) as doc, fitz.open(target) as expected:
                        page = doc[0]
                        self.assertEqual(page.cropbox, expected[0].cropbox)
                        notes = {annot.type[1]: annot.rect for annot in page.annots()}
                        for kind, word in (('Highlight', 'density'), ('Square', 'Population')):
                            self.assertLess(abs(notes[kind].x0 - page.search_for(word)[0].x0), 5)
                            self.assertLess(abs(notes[kind].y0 - page.search_for(word)[0].y0), 5)

    def test_scanned_page_is_not_treated_as_blank_note_page(self):
        path = self.root / 'scan.pdf'
        with fitz.open() as doc:
            page = doc.new_page()
            pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 2, 2), 0)
            page.insert_image(fitz.Rect(20, 20, 100, 100), pixmap=pixmap)
            doc.save(path)
        self.assertEqual(get_blanks(str(path)), [])
        with self.assertRaisesRegex(ValueError, 'OCR'):
            UseMapping(str(path), str(path), str(self.root / 'scan.csv'),
                       str(self.root / 'scan_template.pdf'))


if __name__ == '__main__':
    unittest.main()
