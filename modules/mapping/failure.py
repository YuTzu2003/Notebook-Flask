"""Why a comparison failed, in words for the people who use the site.

Notebook-RUST has the same rules in ``src/failure.rs``.
"""
import os

import pymupdf as fitz

UNEXPECTED = "程式處理這兩份 PDF 時發生未預期的錯誤，請把下面的錯誤訊息提供給資訊人員。"


def check_pdf(label, path):
    """Find the usual problems before the comparison starts."""
    if not os.path.isfile(path):
        raise ValueError(f"找不到{label} PDF 檔案，請到「文件版本」重新上傳這份文件。")
    try:
        with fitz.open(path, filetype="pdf") as document:
            needs_password, page_count = document.needs_pass, document.page_count
    except Exception as error:
        raise ValueError(f"{label} PDF 無法開啟，檔案可能已損壞，請重新上傳。\n{error}") from error
    if needs_password:
        raise ValueError(f"{label} PDF 有密碼保護，請移除密碼後重新上傳。")
    if page_count == 0:
        raise ValueError(f"{label} PDF 沒有任何頁面，請重新上傳。")


def explain(message):
    """Return the reason to show and the technical message below it.

    A message written for people starts with Chinese; its technical part follows on the next lines.
    """
    message = (message or "").strip()
    if not message or message == "PDF processing did not complete successfully":
        return "沒有留下失敗原因，請重新比對一次。", ""
    if "\u4e00" <= message[0] <= "\u9fff":
        reason, _, detail = message.partition("\n")
        return reason.strip(), detail.strip()
    return UNEXPECTED, message
