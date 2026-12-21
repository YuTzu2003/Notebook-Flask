import pymupdf as fitz
import pdfplumber
import pandas as pd
import numpy as np
import re
from rapidfuzz import process, fuzz
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity
from modules.mapping.blank_pages import handle_blank_pages, get_blanks
# 目錄比對 (TOC 抽取 + 匹配)
def toc_mapping(old_pdf, new_pdf, toc_pages="auto", offset_input="auto", max_search_pages=15):

    def _extract_toc(pdf_path):
        with pdfplumber.open(pdf_path) as pdf:
            total_pages = len(pdf.pages)
            if str(toc_pages).lower() == "auto":
                toc_pages_detected = [
                    i + 1 for i in range(min(max_search_pages, total_pages))
                    if len(re.findall(r'^(.*?)\s+(\d+)$', pdf.pages[i].extract_text() or "", re.MULTILINE)) > 3
                ]
            else:
                toc_pages_detected = [int(p) for p in str(toc_pages).split(",")]

            raw_toc = []
            for p in [p for p in toc_pages_detected if p <= total_pages]:
                text = pdf.pages[p - 1].extract_text() or ""
                for title, page_ref in re.findall(r'^(.*?)\s+(\d+)$', text, re.MULTILINE):
                    title = re.sub(r'[.．。\s]+$', '', title).strip()
                    if len(title) > 1:
                        raw_toc.append({"title": title, "page_ref": int(page_ref)})

            offset = 0 if str(offset_input).lower() == "auto" else int(offset_input or 0)
            if str(offset_input).lower() == "auto" and raw_toc:
                offsets = []
                for e in raw_toc[:5]:
                    for i in range(toc_pages_detected[-1] if toc_pages_detected else 0, total_pages):
                        if e["title"] in (pdf.pages[i].extract_text() or ""):
                            offsets.append((i + 1) - e["page_ref"])
                            break
                offset = max(set(offsets), key=offsets.count) if offsets else 0

            for e in raw_toc:
                e["page_ref"] += offset

        return raw_toc, total_pages

    def _clean(text):
        return re.sub(r"^\d+(\.\d+)*\s*", "", text).strip()

    old_raw, old_total = _extract_toc(old_pdf)
    new_raw, new_total = _extract_toc(new_pdf)

    old_titles = [_clean(e["title"]) for e in old_raw]
    new_titles = [_clean(e["title"]) for e in new_raw]

    data, matched_new = [], set()

    for i, item in enumerate(old_titles):
        result = process.extractOne(item, new_titles, scorer=fuzz.ratio)
        old_start = old_raw[i]["page_ref"]
        old_end = old_raw[i + 1]["page_ref"] - 1 if i + 1 < len(old_raw) else old_total

        if result:
            match, score, _ = result
            if score == 100:
                status = "Matched"; matched_new.add(match)
            elif score > 70:
                status = "Modified"; matched_new.add(match)
            else:
                match, score, status = None, 0, "Deleted"
        else:
            match, score, status = None, 0, "Deleted"

        ns, ne = (None, None)
        if match:
            idx = new_titles.index(match)
            ns = new_raw[idx]["page_ref"]
            ne = new_raw[idx + 1]["page_ref"] - 1 if idx + 1 < len(new_raw) else new_total

        data.append({
            "Old_TOC": item, "New_TOC": match, "Similarity": score, "Status": status,
            "Old_Start_Page": old_start, "Old_End_Page": old_end,
            "New_Start_Page": ns, "New_End_Page": ne
        })

    for i, item in enumerate(new_titles):
        if item not in matched_new:
            ns = new_raw[i]["page_ref"]
            ne = new_raw[i + 1]["page_ref"] - 1 if i + 1 < len(new_raw) else new_total
            data.append({
                "Old_TOC": None, "New_TOC": item, "Similarity": None, "Status": "Added",
                "Old_Start_Page": None, "Old_End_Page": None,
                "New_Start_Page": ns, "New_End_Page": ne
            })

    df_toc = pd.DataFrame(data, columns=[
        "Old_TOC", "New_TOC", "Similarity", "Status",
        "Old_Start_Page", "Old_End_Page", "New_Start_Page", "New_End_Page"
    ])

    # 修正已匹配章節的 New_End_Page
    matched_df = df_toc[df_toc['Status'].isin(["Matched", "Modified"])].copy()
    if not matched_df.empty:
        matched_df = matched_df.sort_values(by='New_Start_Page')
        indices = matched_df.index.tolist()
        for k in range(len(indices)):
            if k + 1 < len(indices):
                df_toc.at[indices[k], 'New_End_Page'] = df_toc.at[indices[k + 1], 'New_Start_Page'] - 1
            else:
                df_toc.at[indices[k], 'New_End_Page'] = new_total

    return df_toc, old_total, new_total


# 頁面內容抽取
def extract_text(pdf_path, header_ratio=0.1, footer_ratio=0.1):
    from modules.mapping.text_content import page_text
    with fitz.open(pdf_path) as doc:
        rows = [{"page_num": i + 1, "content": page_text(page)}
                for i, page in enumerate(doc)]
    return pd.DataFrame([r for r in rows if r["content"]],
                        columns=["page_num", "content"])


def dp_align(df_old, df_new, df_toc):
    """Ordered one-to-one alignment with explicit gaps for additions/deletions.

    Character similarity works for Chinese without word segmentation. TOC is
    deliberately not a hard constraint: tables can look like TOC entries and
    previously forced entire chapters onto one page.
    """
    from rapidfuzz.fuzz import ratio
    columns = ["Old_Page", "New_Page", "Similarity", "Mode"]
    n, m = len(df_old), len(df_new)
    scores = np.array([[ratio(a, b) / 100 for b in df_new.content]
                       for a in df_old.content]).reshape(n, m)
    dp = np.full((n + 1, m + 1), -np.inf)
    parent = np.zeros((n + 1, m + 1), dtype=np.uint8)
    dp[0, :] = -0.3 * np.arange(m + 1)
    dp[:, 0] = -0.3 * np.arange(n + 1)
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            # Scores below .35 are less useful than leaving both unmatched.
            choices = (dp[i-1, j-1] + 2 * scores[i-1, j-1] - 1.3,
                       dp[i-1, j] - .3, dp[i, j-1] - .3)
            move = int(np.argmax(choices))
            dp[i, j], parent[i, j] = choices[move], move
    rows, i, j = [], n, m
    while i or j:
        move = int(parent[i, j]) if i and j else (1 if i else 2)
        if move == 0:
            sim = float(scores[i-1, j-1])
            rows.append({"Old_Page": int(df_old.iloc[i-1].page_num),
                         "New_Page": int(df_new.iloc[j-1].page_num),
                         "Similarity": round(sim, 4), "Mode": "Global"})
            i -= 1
            j -= 1
        elif move == 1:
            i -= 1
        else:
            j -= 1
    return pd.DataFrame([r for r in rows[::-1] if r["Similarity"] >= .5], columns=columns)


# 整合流程
def UseMapping(old_pdf_path, new_pdf_path, output_csv, output_pdf):
    # Content alignment must not depend on heuristic TOC extraction.
    df_toc = pd.DataFrame()
    with fitz.open(old_pdf_path) as doc:
        old_total = len(doc)
    with fitz.open(new_pdf_path) as doc:
        new_total_orig = len(doc)
    df_old = extract_text(old_pdf_path)
    df_new = extract_text(new_pdf_path)
    if df_old.empty or df_new.empty:
        raise ValueError("文件沒有可擷取的文字，請先對掃描 PDF 執行 OCR，再進行版本比對。")
    old_content = set(df_old['page_num'].tolist())
    new_content = set(df_new['page_num'].tolist())
    old_blanks = set(get_blanks(old_pdf_path))
    new_blanks = set(get_blanks(new_pdf_path))

    content_df = dp_align(df_old, df_new, df_toc)
    matched_blanks, inserted_blanks, shift_map, new_total = handle_blank_pages(old_blanks, new_blanks, content_df, new_pdf_path, output_pdf)

    content_map = {int(r['Old_Page']): r for _, r in content_df.iterrows()}
    blank_match = {m['old_page']: m['new_page'] for m in matched_blanks}
    blank_insert = {ins['old_page']: ins['insert_after'] for ins in inserted_blanks}
    insert_positions = sorted(ins['insert_after'] for ins in inserted_blanks)

    rows = []
    for old_page in range(1, old_total + 1):
        if old_page in content_map:
            r = content_map[old_page]
            orig = int(r['New_Page'])
            adj = shift_map.get(orig, orig) if shift_map else orig
            sim = r['Similarity']
            conf = "High" if sim >= 0.8 else ("Medium" if sim >= 0.5 else "Low")
            rows.append({
                "Old_Page": old_page, "New_Page": adj,
                "Similarity": sim, "Mode": r['Mode'],
                "Confidence": conf, "Note": "請核對跨頁內容" if conf != "High" else ""
            })

        elif old_page in blank_match:
            orig = blank_match[old_page]
            adj = shift_map.get(orig, orig) if shift_map else orig
            rows.append({
                "Old_Page": old_page, "New_Page": adj,
                "Similarity": 1.0, "Mode": "Blank Page Match",
                "Confidence": "High", "Note": "Blank Page"
            })

        elif old_page in blank_insert:
            after = blank_insert[old_page]
            shift = sum(1 for p in insert_positions if p < after)
            same = [op for op in sorted(blank_insert) if blank_insert[op] == after]
            rank = same.index(old_page) if old_page in same else 0
            adj = after + shift + rank + 1
            rows.append({
                "Old_Page": old_page, "New_Page": adj,
                "Similarity": 1.0, "Mode": "Blank Page Inserted",
                "Confidence": "High", "Note": "Blank Page Added"
            })

        else:
            rows.append({
                "Old_Page": old_page, "New_Page": None,
                "Similarity": 0, "Mode": "Unmatched",
                "Confidence": "Low", "Note": "未可靠配對，請人工確認"
            })

    result_df = pd.DataFrame(rows).sort_values("Old_Page").reset_index(drop=True)
    result_df.to_csv(output_csv, index=False, encoding="utf-8-sig")
    # for mode, cnt in result_df['Mode'].value_counts().items():
    #     print(f"{mode}: {cnt}")
    return result_df
