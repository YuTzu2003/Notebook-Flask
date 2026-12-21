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
from modules.mapping.text_content import page_text, is_page_visually_identical, chars_found_at_positions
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
