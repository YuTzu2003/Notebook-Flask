from flask import Blueprint, render_template, request, jsonify,session, flash, redirect, url_for, send_from_directory, send_file, current_app
import os
import io
import tempfile
import uuid
import csv
from modules.auth import login_required
from modules.db import execute_query
from modules.task_queue import enqueue_task
from modules.mapping.mapping import UseMapping as process_and_match_pdfs
from modules.mapping.failure import check_pdf, explain
from modules.mapping.page_layout import ascending_pairs
from modules.mapping.pdf_diff import (highlight_and_bookmark_diffs, build_diff_report, render_shared_diff_pdf,
                                      remove_legacy_review_borders)
import threading
import json
import shutil

bp_mapping = Blueprint('bp_mapping', __name__)
VERSION_Folder = 'tasks/docVersion'
Mapping_Folder = "tasks/docMapResult"
Note_Folder = 'tasks/note'


@bp_mapping.route('/mapping/diff/<record_id>/pdf/<side>')
@login_required
def mapping_diff_pdf(record_id, side):
    if side not in ('old', 'new'):
        return '找不到文件', 404
    rows = execute_query('SELECT OldDocID, NewDocID FROM MappingRecord WHERE RecordID = ?', (record_id,))
    if not rows:
        return '找不到版本比對紀錄', 404
    folder = os.path.join(current_app.root_path, Mapping_Folder, record_id)
    new_diff = os.path.join(folder, f'{record_id}_diff.pdf')
    if side == 'new':
        if not os.path.isfile(new_diff):
            return '差異 PDF 尚未產生', 404
        with open(new_diff, 'rb') as file:
            data = remove_legacy_review_borders(file.read())
        return send_file(io.BytesIO(data), mimetype='application/pdf',
                         as_attachment=request.args.get('download') == '1',
                         download_name='新版差異比對.pdf')
    old_path = os.path.join(current_app.root_path, VERSION_Folder, f"{rows[0]['OldDocID']}.pdf")
    target = os.path.join(folder, f'{record_id}_template.pdf')
    csv_path = os.path.join(folder, f'{record_id}.csv')
    if not all(os.path.isfile(p) for p in (old_path, target, csv_path)):
        return '缺少比對所需文件', 404
    report_path = os.path.join(folder, f'{record_id}_diff_report.json')
    if os.path.isfile(report_path):
        with open(report_path, encoding='utf-8') as file:
            report = json.load(file)
        if report.get('schema_version', 0) >= 4 and report.get('status') == 'SUCCESS':
            # Drawing the marks takes many seconds, so keep the result until
            # the report is rebuilt.
            old_diff = os.path.join(folder, f'{record_id}_old_diff.pdf')
            if not (os.path.isfile(old_diff) and os.path.getmtime(old_diff) >= os.path.getmtime(report_path)):
                with tempfile.TemporaryDirectory(dir=folder) as temporary:
                    output = os.path.join(temporary, 'old.pdf')
                    render_shared_diff_pdf(old_path, report, 'old', output)
                    os.replace(output, old_diff)
            with open(old_diff, 'rb') as file:
                data = file.read()
            return send_file(io.BytesIO(data), mimetype='application/pdf',
                             as_attachment=request.args.get('download') == '1',
                             download_name='舊版差異比對.pdf')
    mapping = {}
    with open(csv_path, encoding='utf-8-sig', newline='') as file:
        for row in csv.DictReader(file):
            if row.get('Mode') in ('Global', 'Local') and row.get('New_Page') not in (None, '', 'nan'):
                mapping[int(float(row['New_Page'])) - 1] = int(float(row['Old_Page'])) - 1
    with tempfile.TemporaryDirectory() as temporary:
        output = os.path.join(temporary, 'old.pdf')
        highlight_and_bookmark_diffs(target, old_path, mapping, output, highlight_color=(1, .65, 0))
        with open(output, 'rb') as file:
            data = file.read()
    return send_file(io.BytesIO(data), mimetype='application/pdf',
                     as_attachment=request.args.get('download') == '1',
                     download_name='舊版差異比對.pdf')


def matching_pages(record_id):
    """Return [old page, new page] pairs used to scroll both PDFs together."""
    csv_path = os.path.join(current_app.root_path, Mapping_Folder, record_id, f"{record_id}.csv")
    if not os.path.isfile(csv_path):
        return []
    with open(csv_path, encoding="utf-8-sig", newline="") as csv_file:
        return ascending_pairs(
            (int(float(row["Old_Page"])), int(float(row["New_Page"])))
            for row in csv.DictReader(csv_file)
            if row.get("Mode") in ("Global", "Local") and row.get("New_Page") not in (None, "", "nan"))


def delete_mapping_artifacts(record_id):
    """Remove a mapping's queued work and every file stored beneath its task folders."""
    transfer_rows = execute_query(
        "SELECT TransferID FROM NoteTransferHistory WHERE MappingID = ?", (record_id,)
    )

    # Remove queued/finished task records first so a deleted mapping cannot be claimed later.
    execute_query("DELETE FROM BackgroundTasks WHERE TaskID = ?", (record_id,))
    for row in transfer_rows:
        transfer_id = row["TransferID"]
        execute_query("DELETE FROM BackgroundTasks WHERE TaskID = ?", (transfer_id,))
        shutil.rmtree(os.path.join(Note_Folder, transfer_id), ignore_errors=True)

    execute_query("DELETE FROM NoteTransferHistory WHERE MappingID = ?", (record_id,))
    shutil.rmtree(os.path.join(Mapping_Folder, record_id), ignore_errors=True)

@bp_mapping.route("/mapping", methods=["GET"])
@login_required
def mapping_page():
    sql = "SELECT ID,FileName,Version FROM DocVersion ORDER BY UploadTime DESC"
    docVersion = execute_query(sql)
    sql_history = """
                    SELECT  MappingRecord.RecordID, Users.Name, DocVersion_Old.FileName AS OldFileName, DocVersion_Old.Version AS OldVersion, 
                            DocVersion_New.FileName AS NewFileName, DocVersion_New.Version AS NewVersion, MappingRecord.Status, dbo.MappingRecord.CreateTime, 
                            MappingRecord.IsPublish, BackgroundTasks.Status AS TaskStatus, BackgroundTasks.StartedAt, BackgroundTasks.FinishedAt, BackgroundTasks.ErrorMessage
                    FROM MappingRecord INNER JOIN Users ON MappingRecord.Creator = Users.ID 
                    LEFT OUTER JOIN DocVersion AS DocVersion_Old ON MappingRecord.OldDocID = DocVersion_Old.ID 
                    LEFT OUTER JOIN DocVersion AS DocVersion_New ON MappingRecord.NewDocID = DocVersion_New.ID
                    LEFT OUTER JOIN BackgroundTasks ON BackgroundTasks.TaskID = MappingRecord.RecordID
                    ORDER BY dbo.MappingRecord.CreateTime DESC
                """
    history = execute_query(sql_history)
    for row in history:
        rid = row['RecordID']
        json_path = os.path.join(current_app.root_path, Mapping_Folder, rid, f"{rid}.json")
        row['DiffPages'] = 'ERROR' 
        error = None
        if os.path.exists(json_path):
            try:
                with open(json_path, 'r', encoding='utf-8') as jf:
                    data = json.load(jf)
                    row['DiffPages'] = data.get("status", "ERROR")
                    error = data.get("error")
            except Exception:
                pass
        else:
            if row['Status'] == 1:
                row['DiffPages'] = 'SUCCESS'
            else:
                row['DiffPages'] = 'PROCESSING'
        if row['DiffPages'] == 'ERROR' and not row['Status']:
            row['Error'], row['ErrorDetail'] = explain(error or row.get('ErrorMessage'))
    return render_template('mapping.html',files=docVersion,history=history)


mapping_semaphore = threading.Semaphore(max(1, int(os.getenv("PDF_TASK_CONCURRENCY", "1"))))

from modules.mapping.blank_pages import get_blanks

def run_mapping_background(app, record_id, old_pdf_path, new_pdf_path, csv_result, template_pdf_path):
    with app.app_context():
        mapping_semaphore.acquire()
        try:
            json_path = os.path.join(os.path.dirname(csv_result), f"{record_id}.json")
            if os.path.exists(json_path):
                with open(json_path, 'r', encoding='utf-8') as jf:
                    meta_data = json.load(jf)
                meta_data["status"] = "PROCESSING"
                with open(json_path, 'w', encoding='utf-8') as jf:
                    json.dump(meta_data, jf, ensure_ascii=False, indent=4)

            check_pdf("舊版", old_pdf_path)
            check_pdf("新版", new_pdf_path)

            # 取得舊版與新版空白頁碼
            old_blanks = get_blanks(old_pdf_path)
            new_blanks = get_blanks(new_pdf_path)

            # 執行比對及空白頁插入
            project_folder = os.path.dirname(csv_result)
            result_df = process_and_match_pdfs(old_pdf_path, new_pdf_path, csv_result, template_pdf_path)
            content_rows = result_df[result_df['Mode'].str.contains("Local|Global", na=False)]
            mapping_dict = {
                int(row["Old_Page"]) - 1: int(row["New_Page"]) - 1
                for _, row in content_rows.iterrows()
                if row["New_Page"] is not None}

            # 差異比對
            diff_pdf_path = os.path.join(project_folder, f"{record_id}_diff.pdf")
            report_path = os.path.join(project_folder, f"{record_id}_diff_report.json")
            try:
                diff_report = build_diff_report(old_pdf_path, template_pdf_path, mapping_dict)
                render_shared_diff_pdf(template_pdf_path, diff_report, 'new', diff_pdf_path)
                diff_pages = diff_report['changed_pages']
                with open(report_path, 'w', encoding='utf-8') as report_file:
                    json.dump(diff_report, report_file, ensure_ascii=False, indent=2)
            except Exception as report_error:
                # A web report must not make an otherwise valid PDF mapping fail.
                print("Web diff report error:", report_error)
                diff_pages, _ = highlight_and_bookmark_diffs(old_pdf_path, template_pdf_path, mapping_dict, diff_pdf_path)
                diff_report = {
                    "status": "ERROR",
                    "error": "無法建立網頁差異報告",
                    "change_count": 0,
                    "changes": [],
                }
                with open(report_path, 'w', encoding='utf-8') as report_file:
                    json.dump(diff_report, report_file, ensure_ascii=False, indent=2)
            is_success = 1 if not result_df.empty else 0

            # 儲存JSON比對(空白頁碼、差異比對頁碼)
            old_id = os.path.splitext(os.path.basename(old_pdf_path))[0]
            new_id = os.path.splitext(os.path.basename(new_pdf_path))[0]
            db_files = execute_query("SELECT ID, FileName, Version FROM DocVersion WHERE ID IN (?, ?)", (old_id, new_id))
            file_info = {str(row['ID']): f"{row['FileName']} (v{row['Version']})" for row in db_files}
            old_name = file_info.get(str(old_id), f"{old_id}.pdf")
            new_name = file_info.get(str(new_id), f"{new_id}.pdf")

            meta_data = {
                "status": "SUCCESS" if is_success == 1 else "ERROR",
                "diff_pages": diff_pages,
                "files_compared": {
                    "old_pdf": old_name,
                    "new_pdf": new_name
                },
                "blank_pages": {
                    "old_blanks": old_blanks,
                    "new_blanks": new_blanks
                },
                "web_diff": {
                    "status": diff_report.get("status", "ERROR"),
                    "change_count": diff_report.get("change_count", 0),
                    "cross_page_count": diff_report.get("cross_page_count", 0)
                }
            }

            json_path = os.path.join(project_folder, f"{record_id}.json")
            with open(json_path, 'w', encoding='utf-8') as jf:
                json.dump(meta_data, jf, ensure_ascii=False, indent=4)
            
            if is_success == 1:
                sql = "UPDATE MappingRecord SET Status = ?, IsPublish = 1 WHERE RecordID = ?"
            else:
                sql = "UPDATE MappingRecord SET Status = ? WHERE RecordID = ?"
            execute_query(sql, (is_success, record_id))
            return is_success == 1
        except Exception as e:
            print("Background Mapping Error:", e)
            try:
                project_folder = os.path.dirname(csv_result)
                json_path = os.path.join(project_folder, f"{record_id}.json")
                meta_data = {"status": "ERROR"}
                if os.path.exists(json_path):
                    with open(json_path, 'r', encoding='utf-8') as jf:
                        try:
                            meta_data = json.load(jf)
                        except Exception:
                            pass
                meta_data["status"] = "ERROR"
                meta_data["error"] = str(e) or type(e).__name__
                with open(json_path, 'w', encoding='utf-8') as jf:
                    json.dump(meta_data, jf, ensure_ascii=False, indent=4)
            except Exception as je:
                print("Error updating JSON on error state:", je)
            
            sql = "UPDATE MappingRecord SET Status = 0 WHERE RecordID = ?"
            execute_query(sql, (record_id,))
            return False
        finally:
            mapping_semaphore.release()

@bp_mapping.route("/mapping/doc_mapping", methods=["POST"])
@login_required
def doc_mapping():
    old_id = request.form.get("old_pdf_id")
    new_id = request.form.get("new_pdf_id")
    creator = session.get("ID")

    doc_files_sql = "SELECT ID, FileName, Version FROM DocVersion WHERE ID IN (?, ?)"
    files = execute_query(doc_files_sql, (old_id, new_id))
    file_map = {str(row['ID']): row['FileName'] for row in files}
    file_info = {str(row['ID']): f"{row['FileName']} (v{row['Version']})" for row in files}

    if str(old_id) not in file_map or str(new_id) not in file_map:
        flash("找不到指定的PDF", "error")
        return redirect(url_for('bp_mapping.mapping_page'))

    old_pdf_path = f"{VERSION_Folder}/{old_id}.pdf"
    new_pdf_path = f"{VERSION_Folder}/{new_id}.pdf"

    record_id = "map" + uuid.uuid4().hex[:8]
    project_folder = f"{current_app.root_path}/{Mapping_Folder}/{record_id}"
    os.makedirs(project_folder, exist_ok=True)
    
    csv_result = f"{project_folder}/{record_id}.csv"
    template_pdf_path = f"{project_folder}/{record_id}_template.pdf"

    # 先寫入資料庫，狀態為 0
    sql = """INSERT INTO MappingRecord (RecordID, OldDocID, NewDocID, Creator, Status, IsPublish) VALUES (?, ?, ?, ?, ?, ?)"""
    params = (record_id, old_id, new_id, creator, 0, 0)
    
    if execute_query(sql, params):
        # 寫入初始 JSON 檔，標記狀態為 PROCESSING
        json_path = os.path.join(project_folder, f"{record_id}.json")
        old_name = file_info.get(str(old_id), f"{old_id}.pdf")
        new_name = file_info.get(str(new_id), f"{new_id}.pdf")
        meta_data = {
            "status": "QUEUED",
            "diff_pages": [],
            "files_compared": {
                "old_pdf": old_name,
                "new_pdf": new_name
            },
            "blank_pages": {
                "old_blanks": [],
                "new_blanks": []
            }
        }
        with open(json_path, 'w', encoding='utf-8') as jf:
            json.dump(meta_data, jf, ensure_ascii=False, indent=4)

        task_payload = {
            "record_id": record_id,
            "old_pdf_path": old_pdf_path,
            "new_pdf_path": new_pdf_path,
            "csv_result": csv_result,
            "template_pdf_path": template_pdf_path,
        }
        if enqueue_task(record_id, "mapping", creator, task_payload):
            return jsonify({"status": "success", "message": "版本比對已加入排隊。"})
        meta_data["status"] = "ERROR"
        with open(json_path, 'w', encoding='utf-8') as jf:
            json.dump(meta_data, jf, ensure_ascii=False, indent=4)
        return jsonify({"status": "error", "message": "無法建立排隊工作"}), 500
    else:
        return jsonify({"status": "error", "message": "比對過程發生錯誤"})

@bp_mapping.route("/mapping_tool", methods=["POST"])
@login_required
def mapping_tool():
    data = request.json
    action = data.get("action")
    record_id = data.get("record_id")

    if action == "delete":
        delete_mapping_artifacts(record_id)

        if execute_query("DELETE FROM MappingRecord WHERE RecordID = ?", (record_id,)):
            return jsonify({"success": True, "message": "比對紀錄及其相關轉移紀錄已全數刪除"})
        
        return jsonify({"success": False, "message": "資料庫刪除失敗"}), 500

    elif action == "toggle_publish":
        publish_status = data.get("publish") 
        sql = "UPDATE MappingRecord SET IsPublish = ? WHERE RecordID = ?"
        if execute_query(sql, (publish_status, record_id)):
            return jsonify({"success": True, "message": "發布狀態已更新"})
        return jsonify({"success": False, "message": "更新失敗"}), 500


@bp_mapping.route("/mapping/action", methods=["POST"])
@login_required
def mapping_action():
    action = request.form.get("action")
    record_id = request.form.get("record_id")

    if action == "preview":
        pdf_type = request.form.get("type") 
        sql = """SELECT MappingRecord.OldDocID, MappingRecord.NewDocID FROM MappingRecord WHERE MappingRecord.RecordID = ?"""
        result = execute_query(sql, (record_id,))[0]
        pdf_id = result["OldDocID"] if pdf_type == "old" else result["NewDocID"]
        return send_from_directory(os.path.join(current_app.root_path, VERSION_Folder), f"{pdf_id}.pdf", as_attachment=False)

    elif action == "download":
        filename = f"{record_id}.csv"
        folder_path = os.path.join(current_app.root_path, Mapping_Folder, record_id)
        if os.path.exists(os.path.join(folder_path, filename)):
            return send_from_directory(folder_path, filename, as_attachment=True, download_name=filename)
        return send_from_directory(os.path.join(current_app.root_path, Mapping_Folder), filename, as_attachment=True, download_name=filename)

    elif action == "download_diff":
        filename = f"{record_id}_diff.pdf"
        folder_path = os.path.join(current_app.root_path, Mapping_Folder, record_id)
        diff_path = os.path.join(folder_path, filename)
        if os.path.exists(diff_path):
            with open(diff_path, "rb") as diff_file:
                original = diff_file.read()
            cleaned = remove_legacy_review_borders(original)
            if cleaned is not original:
                return send_file(io.BytesIO(cleaned), mimetype="application/pdf",
                                 as_attachment=True, download_name="差異比對結果.pdf")
            return send_from_directory(folder_path, filename, as_attachment=True, download_name="差異比對結果.pdf")
        old_filename = f"{record_id}.pdf"
        if os.path.exists(os.path.join(folder_path, old_filename)):
            old_path = os.path.join(folder_path, old_filename)
            with open(old_path, "rb") as diff_file:
                original = diff_file.read()
            cleaned = remove_legacy_review_borders(original)
            if cleaned is not original:
                return send_file(io.BytesIO(cleaned), mimetype="application/pdf",
                                 as_attachment=True, download_name="差異比對結果.pdf")
            return send_from_directory(folder_path, old_filename, as_attachment=True, download_name="差異比對結果.pdf")
        return send_from_directory(os.path.join(current_app.root_path, Mapping_Folder), filename, as_attachment=True, download_name="差異比對結果.pdf")

    elif action == "batch_delete":
        record_ids = request.form.getlist("doc_ids")
        success_count = 0
        for rid in record_ids:
            delete_mapping_artifacts(rid)
            if execute_query("DELETE FROM MappingRecord WHERE RecordID = ?", (rid,)):
                success_count += 1
        flash(f'成功刪除 {success_count} 筆紀錄', 'success')
        return redirect(url_for('bp_mapping.mapping_page'))
     
    elif action == "load_csv":
        csv_name = request.form.get("csv_name")
        record_id = os.path.splitext(csv_name)[0]
        folder_path = os.path.join(current_app.root_path, Mapping_Folder, record_id)
        file_path = os.path.join(folder_path, csv_name)
        if not os.path.exists(file_path):
            file_path = os.path.join(current_app.root_path, Mapping_Folder, csv_name)
            
        if os.path.exists(file_path):
            with open(file_path, "r", encoding="utf-8") as f:
                return f.read()
        return "找不到CSV", 404

@bp_mapping.route("/mapping/status/<record_id>", methods=["GET"])
@login_required
def mapping_status(record_id):
    sql = """SELECT M.Status, T.Status AS TaskStatus, T.StartedAt, T.FinishedAt
             FROM MappingRecord M
             LEFT JOIN BackgroundTasks T ON T.TaskID = M.RecordID
             WHERE M.RecordID = ?"""
    result = execute_query(sql, (record_id,))
    if result:
        status_str = 'ERROR'
        rid = record_id
        json_path = os.path.join(current_app.root_path, Mapping_Folder, rid, f"{rid}.json")
        if os.path.exists(json_path):
            try:
                with open(json_path, 'r', encoding='utf-8') as jf:
                    data = json.load(jf)
                    status_str = data.get("status", "ERROR")
            except Exception:
                pass
        else:
            task_status = result[0]["TaskStatus"]
            if task_status in {"QUEUED", "PROCESSING", "ERROR"}:
                status_str = task_status
            elif result[0]["Status"] == 1:
                status_str = 'SUCCESS'
            else:
                status_str = 'ERROR'
        row = result[0]
        return jsonify({
            "success": True,
            "Status": row["Status"],
            "DiffPages": status_str,
            "StartedAt": row["StartedAt"].isoformat() if row["StartedAt"] else None,
            "FinishedAt": row["FinishedAt"].isoformat() if row["FinishedAt"] else None,
        })
    return jsonify({"success": False}), 404


@bp_mapping.route("/mapping/diff/<record_id>", methods=["GET"])
@login_required
def mapping_diff(record_id):
    """Show the text-level web diff for a completed mapping record."""
    sql = """SELECT MappingRecord.RecordID,
                     MappingRecord.OldDocID,
                     MappingRecord.NewDocID,
                     DocVersion_Old.FileName AS OldFileName,
                     DocVersion_New.FileName AS NewFileName,
                     MappingRecord.Status
              FROM MappingRecord
              LEFT JOIN DocVersion AS DocVersion_Old
                ON MappingRecord.OldDocID = DocVersion_Old.ID
              LEFT JOIN DocVersion AS DocVersion_New
                ON MappingRecord.NewDocID = DocVersion_New.ID
              WHERE MappingRecord.RecordID = ?"""
    rows = execute_query(sql, (record_id,))
    if not rows:
        return "找不到版本比對紀錄", 404

    folder_path = os.path.join(current_app.root_path, Mapping_Folder, record_id)
    report_path = os.path.join(folder_path, f"{record_id}_diff_report.json")
    report = None
    if os.path.exists(report_path):
        try:
            with open(report_path, 'r', encoding='utf-8') as report_file:
                report = json.load(report_file)
            if report.get("status") == "SUCCESS" and report.get("schema_version", 0) < 15:
                report = None
        except (OSError, ValueError):
            report = {"status": "ERROR", "changes": [], "change_count": 0}

    # Reports created before the web view was added do not have JSON yet.
    # Build one lazily when the user opens the detail page, so old records do
    # not need to be deleted and compared again.
    if report is None and rows[0]["Status"]:
        csv_path = os.path.join(folder_path, f"{record_id}.csv")
        template_path = os.path.join(folder_path, f"{record_id}_template.pdf")
        old_path = os.path.join(current_app.root_path, VERSION_Folder,
                                f"{rows[0]['OldDocID']}.pdf")
        new_path = os.path.join(current_app.root_path, VERSION_Folder,
                                f"{rows[0]['NewDocID']}.pdf")
        target_path = template_path if os.path.exists(template_path) else new_path
        if os.path.exists(csv_path) and os.path.exists(old_path) and os.path.exists(target_path):
            try:
                mapping = {}
                with open(csv_path, 'r', encoding='utf-8-sig', newline='') as csv_file:
                    for row in csv.DictReader(csv_file):
                        if row.get("Mode") not in {"Global", "Local"}:
                            continue
                        if not row.get("New_Page") or row["New_Page"] == "nan":
                            continue
                        mapping[int(row["Old_Page"]) - 1] = int(float(row["New_Page"])) - 1
                report = build_diff_report(old_path, target_path, mapping)
                diff_path = os.path.join(folder_path, f'{record_id}_diff.pdf')
                with tempfile.TemporaryDirectory(dir=folder_path) as temporary:
                    generated_path = os.path.join(temporary, 'diff.pdf')
                    render_shared_diff_pdf(target_path, report, 'new', generated_path)
                    os.replace(generated_path, diff_path)
                with open(report_path, 'w', encoding='utf-8') as report_file:
                    json.dump(report, report_file, ensure_ascii=False, indent=2)
            except Exception as report_error:
                print("Lazy web diff report error:", report_error)
                report = {"status": "ERROR", "changes": [], "change_count": 0}

    return render_template(
        "mapping_diff.html",
        record=rows[0],
        report=report,
        page_pairs=matching_pages(record_id),
        is_processing=report is None and not rows[0]["Status"],
    )
