import io
import zipfile
from flask import Blueprint, render_template, request, jsonify, send_file, session, send_from_directory, current_app
import os
import uuid
import shutil
import re
import unicodedata
from modules.auth import login_required
from modules.db import execute_query
from modules.task_queue import enqueue_task
from modules.move_annotation.pdf_annotation_migrate import migrate_all_to_pdf
import threading
import time
import json
from modules.move_annotation.create_template import generate_dynamic_template

migrate_semaphore = threading.Semaphore(max(1, int(os.getenv("PDF_TASK_CONCURRENCY", "1"))))
bp_notes = Blueprint('bp_notes', __name__)
VERSION_Folder = 'tasks/docVersion'
Mapping_Folder = "tasks/docMapResult"
Note_Folder = 'tasks/note'


def safe_upload_filename(filename):
    """Keep readable Unicode filenames while excluding unsafe Windows path characters."""
    filename = unicodedata.normalize("NFKC", str(filename or ""))
    filename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    filename = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "", filename).strip().rstrip(". ")

    if filename in {"", ".", ".."}:
        return ""

    stem, extension = os.path.splitext(filename)
    reserved_names = {
        "CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5",
        "COM6", "COM7", "COM8", "COM9", "LPT1", "LPT2", "LPT3", "LPT4", "LPT5",
        "LPT6", "LPT7", "LPT8", "LPT9",
    }
    if stem.upper() in reserved_names:
        stem = f"_{stem}"

    # Leave room for the "Move_" prefix and stay within common Windows filename limits.
    return f"{stem[:235 - len(extension)]}{extension}"

def run_migrate_background(app, transfer_id, old_pdf_path, new_pdf_path, csv_mapping, output_pdf, diff_pages_str, output_filename, json_path, old_version_path=None):
    with app.app_context():
        migrate_semaphore.acquire()
        try:
            execute_query("UPDATE dbo.NoteTransferHistory SET ResultName = 'PROCESSING' WHERE TransferID = ?", (transfer_id,))
            base_dir = os.path.dirname(output_pdf)
            dynamic_template_path = os.path.join(base_dir, "Template.pdf")
            dynamic_csv_path = os.path.join(base_dir, "Mapping.csv")
            
            has_inserted_blanks = False
            try:
                has_inserted_blanks = generate_dynamic_template( old_pdf_path,json_path, csv_mapping,new_pdf_path, dynamic_template_path,dynamic_csv_path,old_version_path)
            except Exception as e:
                print("Dynamic Template Generation Error:", e)
                
            if has_inserted_blanks:
                actual_new_pdf = dynamic_template_path
                actual_csv = dynamic_csv_path
            else:
                actual_new_pdf = new_pdf_path
                actual_csv = csv_mapping

            unsure = migrate_all_to_pdf(old_pdf_path, actual_new_pdf, actual_csv, output_pdf, diff_pages_str)
            with open(os.path.join(base_dir, "unsure.json"), "w", encoding="utf-8") as file:
                json.dump(unsure, file, ensure_ascii=False)
            time.sleep(1.5)
            sql = "UPDATE dbo.NoteTransferHistory SET ResultName = ? WHERE TransferID = ?"
            execute_query(sql, (output_filename, transfer_id))
            return True          
        except Exception as e:
            print("Background Migrate Error:", e)
            sql = "UPDATE dbo.NoteTransferHistory SET ResultName = 'ERROR' WHERE TransferID = ?"
            execute_query(sql, (transfer_id,))
            return False
        finally:
            migrate_semaphore.release()

NOTE_KINDS = {
    "Highlight": "螢光標記", "Underline": "底線", "Squiggly": "波浪底線", "StrikeOut": "刪除線",
    "FreeText": "文字方塊", "Text": "便利貼", "Square": "方框", "Circle": "圓框", "Line": "線條",
    "PolyLine": "折線", "Polygon": "多邊形", "Ink": "手寫", "Stamp": "圖章", "FileAttachment": "附加檔案",
}

def unsure_notes(transfer_id):
    """找不到原文、只能先放在推算位置的筆記；較早的紀錄沒有這項資料。"""
    path = os.path.join(current_app.root_path, Note_Folder, transfer_id if transfer_id.startswith("note") else f"note{transfer_id}", "unsure.json")
    try:
        with open(path, encoding="utf-8") as file:
            return [{**note, "kind": NOTE_KINDS.get(note["kind"], "筆記")} for note in json.load(file)]
    except (OSError, ValueError):
        return []

@bp_notes.route("/notes", methods=["GET"])
@login_required
def notes_page():
    user_id = session.get("ID")
    sort_by = request.args.get('sort_by', 'CreateTime')   
    sort_map = {
        'SourceFileName': {'col': 'H.SourceFileName', 'dir': 'ASC'},
        'Version':        {'col': 'V_Old.Version',    'dir': 'ASC'},
        'CreateTime':     {'col': 'H.CreateTime',     'dir': 'DESC'}
    }
    
    config = sort_map.get(sort_by, sort_map['CreateTime'])
    order_col = config['col']
    order_dir = config['dir']

    sql_mapping = """SELECT M.RecordID, V1.Version AS OldVersion, V2.Version AS NewVersion FROM MappingRecord M
                    JOIN DocVersion V1 ON M.OldDocID = V1.ID
                    JOIN DocVersion V2 ON M.NewDocID = V2.ID
                    WHERE M.IsPublish = 1"""
    
    mapping_history = execute_query(sql_mapping)    
    sql_history = f"""SELECT H.TransferID, H.SourceFileName,H.ResultName,H.CreateTime,V_Old.Version AS OldV, V_New.Version AS NewV,
                    BackgroundTasks.Status AS TaskStatus, BackgroundTasks.StartedAt, BackgroundTasks.FinishedAt
                    FROM dbo.NoteTransferHistory H
                    LEFT JOIN MappingRecord M ON H.MappingID = M.RecordID
                    LEFT JOIN DocVersion V_Old ON M.OldDocID = V_Old.ID
                    LEFT JOIN DocVersion V_New ON M.NewDocID = V_New.ID
                    LEFT JOIN BackgroundTasks ON BackgroundTasks.TaskID = H.TransferID
                    WHERE H.UserID = ?
                    ORDER BY {order_col} {order_dir}"""
    history = execute_query(sql_history, (user_id,))
    for row in history:
        row["Unsure"] = unsure_notes(row["TransferID"])
    return render_template("notes.html", mapping_history=mapping_history, history=history,current_sort=sort_by)


@bp_notes.route("/annotation/migrate_pdf", methods=["POST"])
@login_required
def migrate_pdf_api():
    try:
        pdf_with_notes = request.files["old_pdf"]
        mapping_id = request.form.get("mapping_id")
        user_id = session.get("ID")

        if not mapping_id:
            return jsonify({"status": "error", "message": "未選擇版本比對紀錄"})

        sql = """SELECT MappingRecord.OldDocID, MappingRecord.NewDocID FROM MappingRecord WHERE MappingRecord.RecordID = ?"""
        TransferID = "note" + uuid.uuid4().hex[:8]
        row = execute_query(sql, (mapping_id,))[0]
        target_new_pdf_path = os.path.join(Mapping_Folder, mapping_id, f"{mapping_id}_template.pdf")
        if not os.path.exists(target_new_pdf_path):
            target_new_pdf_path = os.path.join(Mapping_Folder, mapping_id, f"{mapping_id}.pdf")
            if not os.path.exists(target_new_pdf_path):
                target_new_pdf_path = os.path.join(VERSION_Folder, f"{row['NewDocID']}.pdf")
        
        mapping_csv_path = os.path.join(Mapping_Folder, mapping_id, f"{mapping_id}.csv")
        json_path = os.path.join(Mapping_Folder, mapping_id, f"{mapping_id}.json")
        diff_pages_str = ""
        if os.path.exists(json_path):
            try:
                with open(json_path, 'r', encoding='utf-8') as jf:
                    json_data = json.load(jf)
                    diff_pages = json_data.get("diff_pages", [])
                    diff_pages_str = ",".join(map(str, diff_pages))
            except Exception as e:
                print("Error reading json mapping info:", e)
        else:
            diff_pages_str = ""

        note_dir = os.path.join("tasks/note", TransferID if TransferID.startswith("note") else f"note{TransferID}")
        os.makedirs(note_dir, exist_ok=True)
        
        original_filename = safe_upload_filename(pdf_with_notes.filename)
        if not original_filename:
            return jsonify({"status": "error", "message": "檔名無效"}), 400
        user_pdf_path = os.path.join(note_dir, original_filename)
        pdf_with_notes.save(user_pdf_path)

        output_filename = f"Move_{original_filename}"
        output_path = os.path.join(note_dir, output_filename)

        sql_insert = """INSERT INTO dbo.NoteTransferHistory (TransferID, UserID, MappingID, SourceFileName, ResultName) VALUES (?, ?, ?, ?, ?)"""
        execute_query(sql_insert, (TransferID, user_id, mapping_id, pdf_with_notes.filename, 'QUEUED'))
        task_payload = {
            "transfer_id": TransferID,
            "old_pdf_path": user_pdf_path,
            "new_pdf_path": target_new_pdf_path,
            "csv_mapping": mapping_csv_path,
            "output_pdf": output_path,
            "diff_pages_str": diff_pages_str,
            "output_filename": output_filename,
            "json_path": json_path,
            "old_version_path": os.path.join(VERSION_Folder, f"{row['OldDocID']}.pdf"),
        }
        if enqueue_task(TransferID, "migration", user_id, task_payload):
            return jsonify({"status": "success", "message": "筆記轉移已加入排隊。"})
        execute_query("UPDATE dbo.NoteTransferHistory SET ResultName = 'ERROR' WHERE TransferID = ?", (TransferID,))
        return jsonify({"status": "error", "message": "無法建立排隊工作"}), 500
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)})
  
@bp_notes.route("/notes/action", methods=["GET", "POST"])
@login_required
def notes_action():
    if request.method == "GET":
        user_id = session.get("ID")
        action = request.args.get("action")
        if action == "download_pdf":
            filename = request.args.get("filename")
            sql = """SELECT SourceFileName, TransferID FROM dbo.NoteTransferHistory WHERE ResultName = ? AND UserID = ?"""
            result = execute_query(sql, (filename, user_id))

            if result:
                source_file_name = result[0]['SourceFileName']
                transfer_id = result[0]['TransferID']
                base_name = os.path.splitext(source_file_name)[0]
                note_dir = os.path.join(current_app.root_path, "tasks/note", transfer_id if transfer_id.startswith("note") else f"note{transfer_id}")
                download_name = f"{base_name}_Move.pdf"               
                return send_from_directory(note_dir, filename, as_attachment=True, download_name=download_name)
            return "File not found", 404
        return "Bad Request", 400

    elif request.method == "POST":
        user_id = session.get("ID")
        if request.is_json:
            data = request.json
            action = data.get("action")
            transfer_id = data.get("transfer_id")
            
            if action == "delete":
                sql = "SELECT TransferID,ResultName FROM NoteTransferHistory WHERE TransferID = ? AND UserID = ?"
                res = execute_query(sql, (transfer_id, user_id))
                
                if res:
                    if execute_query("DELETE FROM NoteTransferHistory WHERE TransferID = ? AND UserID = ?", (transfer_id, user_id)):
                        note_dir = os.path.join(current_app.root_path, "tasks/note", transfer_id if transfer_id.startswith("note") else f"note{transfer_id}")
                        if os.path.exists(note_dir):
                            shutil.rmtree(note_dir)
                        return jsonify({"success": True, "message": "刪除成功"})
                return jsonify({"success": False, "message": "刪除失敗"}), 500
            
        else:
            action = request.form.get("action")
            transfer_ids = request.form.getlist("doc_ids")
            
            if action == "batch_delete":
                success_count = 0
                for tid in transfer_ids:
                    sql = "SELECT TransferID,ResultName FROM NoteTransferHistory WHERE TransferID = ? AND UserID = ?"
                    res = execute_query(sql, (tid, user_id))
                    if res:
                        if execute_query("DELETE FROM NoteTransferHistory WHERE TransferID = ? AND UserID = ?", (tid, user_id)):
                            note_dir = os.path.join(current_app.root_path, "tasks/note", tid if tid.startswith("note") else f"note{tid}")
                            if os.path.exists(note_dir):
                                shutil.rmtree(note_dir)
                            success_count += 1
                from flask import flash, redirect, url_for
                flash(f'成功刪除 {success_count} 筆紀錄', 'success')
                return redirect(url_for('bp_notes.notes_page'))

            elif action == "batch_download":
                memory_file = io.BytesIO()
                with zipfile.ZipFile(memory_file, 'w', zipfile.ZIP_DEFLATED) as zf:
                    for tid in transfer_ids:
                        sql = "SELECT SourceFileName, ResultName FROM NoteTransferHistory WHERE TransferID = ? AND UserID = ?"
                        res = execute_query(sql, (tid, user_id))
                        if res:
                            source_file_name = res[0]['SourceFileName']
                            result_name = res[0]['ResultName']
                            if result_name and result_name not in ['PROCESSING', 'ERROR']:
                                base_name = os.path.splitext(source_file_name)[0]
                                download_name = f"{base_name}_Move.pdf"
                                note_dir = os.path.join(current_app.root_path, "tasks/note", tid if tid.startswith("note") else f"note{tid}")
                                file_path = os.path.join(note_dir, result_name)
                                if os.path.exists(file_path):
                                    zf.write(file_path, download_name)
                memory_file.seek(0)
                return send_file(memory_file,mimetype='application/zip',as_attachment=True,download_name='batch_notes_download.zip')         
            return redirect(url_for('bp_notes.notes_page'))

@bp_notes.route("/notes/status/<transfer_id>", methods=["GET"])
@login_required
def notes_status(transfer_id):
    sql = """SELECT H.ResultName, T.StartedAt, T.FinishedAt
             FROM dbo.NoteTransferHistory H
             LEFT JOIN dbo.BackgroundTasks T ON T.TaskID = H.TransferID
             WHERE H.TransferID = ? AND H.UserID = ?"""
    result = execute_query(sql, (transfer_id, session.get("ID")))
    if result:
        row = result[0]
        return jsonify({
            "success": True,
            "ResultName": row["ResultName"],
            "StartedAt": row["StartedAt"].isoformat() if row["StartedAt"] else None,
            "FinishedAt": row["FinishedAt"].isoformat() if row["FinishedAt"] else None,
        })
    return jsonify({"success": False}), 404
