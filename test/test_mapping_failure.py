import os
import tempfile
import unittest

import pymupdf as fitz

from modules.mapping.failure import UNEXPECTED, check_pdf, explain


class MappingFailureTest(unittest.TestCase):
    def test_usual_problems_are_named(self):
        with tempfile.TemporaryDirectory() as folder:
            good, broken, locked = (os.path.join(folder, name) for name in ("good.pdf", "broken.pdf", "locked.pdf"))
            with fitz.open() as document:
                document.new_page()
                document.save(good)
                document.save(locked, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="test", owner_pw="test")
            with open(broken, "wb") as file:
                file.write(b"not a pdf")

            check_pdf("舊版", good)
            for path, expected in ((os.path.join(folder, "gone.pdf"), "找不到舊版 PDF"),
                                   (broken, "舊版 PDF 無法開啟"), (locked, "舊版 PDF 有密碼保護")):
                with self.assertRaises(ValueError) as caught:
                    check_pdf("舊版", path)
                self.assertTrue(str(caught.exception).startswith(expected), str(caught.exception))

    def test_messages_are_split_into_reason_and_detail(self):
        self.assertEqual(explain("舊版 PDF 無法開啟。\nbad xref"), ("舊版 PDF 無法開啟。", "bad xref"))
        self.assertEqual(explain("list index out of range"), (UNEXPECTED, "list index out of range"))
        self.assertIn("重新比對", explain(None)[0])


if __name__ == "__main__":
    unittest.main()
