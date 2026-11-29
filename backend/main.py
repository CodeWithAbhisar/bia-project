from fastapi import FastAPI, UploadFile, File, Form, Depends, HTTPException, BackgroundTasks, Header, Query
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from contextlib import asynccontextmanager
from typing import Optional
import os
import re
import gzip
import shutil
import threading
import time
from dotenv import load_dotenv
import hashlib

load_dotenv()

from models.database import get_db, FileRecord, ArchivedFile, SessionLocal
from services.etl_service import process_and_load_csv
from services.analytics_engine import get_overview_data, get_cashflow_data

TABULAR_EXTENSIONS = (".csv", ".xlsx", ".xlsm", ".xls")
SUPPORTED_UPLOAD_EXTENSIONS = (".csv", ".xlsx", ".xlsm", ".xls", ".pdf", ".txt")

# 1. Import your secure token decoder
from api.auth import router as auth_router, get_current_user_id 
from api.chat import router as chat_router
from api.inventory import router as inventory_router
from api.insights import router as insights_router
from api.bam import router as bam_router


def _batch_delete_transactions(file_id: int | None = None, user_id: int | None = None, unlinked_only: bool = False, batch_size: int = 20000):
    """Deletes large transaction sets in small indexed chunks to avoid DB statement/lock timeouts."""
    from models.database import Transaction
    while True:
        db = SessionLocal()
        try:
            q = db.query(Transaction.id)
            if file_id is not None:
                q = q.filter(Transaction.file_id == file_id)
            elif user_id is not None:
                q = q.filter(Transaction.user_id == user_id)
                if unlinked_only:
                    q = q.filter(Transaction.file_id.is_(None))
            else:
                break
            batch_ids = [row[0] for row in q.limit(batch_size).all()]
            if not batch_ids:
                break
            db.query(Transaction).filter(Transaction.id.in_(batch_ids)).delete(synchronize_session=False)
            db.commit()
        except Exception as exc:
            db.rollback()
            print(f"Batch delete notice: {exc}")
            break
        finally:
            db.close()


def _purge_deleting_file_records(deleting_file_ids: list[int], user_id: int | None = None):
    """Background worker that chunks transaction deletes and removes deleting FileRecord tombstones."""
    for fid in deleting_file_ids:
        _batch_delete_transactions(file_id=fid)
        db = SessionLocal()
        try:
            rec = db.query(FileRecord).filter(FileRecord.id == fid, FileRecord.status == "deleting").first()
            if rec:
                db.delete(rec)
                db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()

    if user_id is not None:
        from models.database import IntegrationSetting
        db = SessionLocal()
        purge_unlinked = False
        try:
            remaining_files = db.query(FileRecord).filter(
                FileRecord.user_id == user_id,
                FileRecord.status != "deleting",
            ).count()
            connected_integrations = db.query(IntegrationSetting).filter(
                IntegrationSetting.user_id == user_id,
                IntegrationSetting.is_connected == 1,
            ).count()
            purge_unlinked = (remaining_files == 0 and connected_integrations == 0)
        except Exception:
            db.rollback()
        finally:
            db.close()
        if purge_unlinked:
            _batch_delete_transactions(user_id=user_id, unlinked_only=True)


def _background_reset_workspace(user_id: int, deleting_file_ids: list[int]):
    """Background worker that finishes chunk-deleting deleted files and unlinked rows safely."""
    from services.vector_service import delete_user_vectors
    _purge_deleting_file_records(deleting_file_ids, user_id=None)
    _batch_delete_transactions(user_id=user_id, unlinked_only=True)
    delete_user_vectors(user_id)


def _recover_interrupted_uploads():
    """Marks orphaned in-flight uploads from prior restarts as failed and resumes incomplete deletions."""
    db = SessionLocal()
    deleting_ids = []
    try:
        from models.database import Transaction
        stale_records = db.query(FileRecord).filter(FileRecord.status == "processing").all()
        for rec in stale_records:
            db.query(Transaction).filter(Transaction.file_id == rec.id).delete()
            rec.status = "failed"
            rec.error_message = "Processing interrupted by server restart. Please re-upload the file."
        if stale_records:
            db.commit()

        deleting_ids = [fid for (fid,) in db.query(FileRecord.id).filter(FileRecord.status == "deleting").all()]
    except Exception as e:
        print(f"Startup upload recovery notice: {e}")
        db.rollback()
    finally:
        db.close()

    if deleting_ids:
        t = threading.Thread(target=_purge_deleting_file_records, args=(deleting_ids,), daemon=True)
        t.start()

    try:
        for entry in os.listdir("."):
            if entry.startswith("temp_upload_") or (entry.startswith("temp_") and not os.path.isdir(entry)):
                if os.path.isdir(entry):
                    shutil.rmtree(entry, ignore_errors=True)
                elif entry.endswith((".csv", ".xlsx", ".xlsm", ".xls", ".gz", ".pdf", ".txt", ".part")):
                    os.remove(entry)
    except Exception:
        pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _recover_interrupted_uploads()
    yield


app = FastAPI(lifespan=lifespan)

# Allow frontend Vercel/custom origins and localhost cleanly
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r".*",
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=True,
)


@app.get("/")
@app.get("/health")
def health_check():
    return {"status": "ok", "service": "bia-backend"}

# 2. Lock the upload route to require a token, and use the real user ID
import uuid

def background_process_file(file_location: str, user_id: int, file_id: int, filename: str):
    from models.database import FileRecord, Transaction
    from services.vector_service import delete_file_vectors
    try:
        lower_name = filename.lower()
        if lower_name.endswith(TABULAR_EXTENSIONS):
            from services.etl_service import process_and_load_tabular
            process_and_load_tabular(file_location, user_id=user_id, file_id=file_id, original_filename=filename)
        elif lower_name.endswith(('.pdf', '.txt')):
            from services.vector_service import process_document
            process_document(file_location, user_id=user_id, file_id=file_id)
        else:
            raise ValueError("Unsupported file type. Please upload .csv, .xlsx, .xls, .pdf, or .txt.")

        db = SessionLocal()
        try:
            record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
            if record:
                record.status = "completed"
                record.error_message = None
                db.commit()
            else:
                # User deleted the file while processing was still underway; remove late rows/vectors
                db.query(Transaction).filter(Transaction.file_id == file_id).delete()
                db.commit()
                delete_file_vectors(user_id, file_id)
        finally:
            db.close()
    except Exception as e:
        import traceback
        traceback.print_exc()
        db = SessionLocal()
        try:
            db.query(Transaction).filter(Transaction.file_id == file_id).delete()
            record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
            if record:
                record.status = "failed"
                record.error_message = str(e)[:500]
            db.commit()
            delete_file_vectors(user_id, file_id)
        except Exception:
            db.rollback()
        finally:
            db.close()
    finally:
        if os.path.exists(file_location):
            try:
                os.remove(file_location)
            except Exception:
                pass


def _cleanup_stale_part_files():
    """Removes abandoned chunked upload staging files/dirs older than 2 hours."""
    now = time.time()
    try:
        for entry in os.listdir("."):
            if entry.startswith("temp_upload_") and now - os.path.getmtime(entry) > 7200:
                if os.path.isdir(entry):
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    os.remove(entry)
    except Exception:
        pass


def _enqueue_uploaded_file(
    file_location: str,
    filename: str,
    user_id: int,
    background_tasks: BackgroundTasks,
    db: Session,
    precomputed_hash: str | None = None,
):
    if not os.path.exists(file_location) or os.path.getsize(file_location) == 0:
        if os.path.exists(file_location):
            os.remove(file_location)
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    if precomputed_hash:
        file_hash = precomputed_hash
    else:
        sha256_hash = hashlib.sha256()
        with open(file_location, "rb") as f:
            for byte_block in iter(lambda: f.read(65536), b""):
                sha256_hash.update(byte_block)
        file_hash = sha256_hash.hexdigest()

    existing_file = db.query(FileRecord).filter(
        FileRecord.user_id == user_id,
        FileRecord.file_hash == file_hash,
        FileRecord.status.notin_(("failed", "deleting")),
    ).first()

    if existing_file:
        os.remove(file_location)
        raise HTTPException(status_code=400, detail="This exact file has already been uploaded.")

    db.query(FileRecord).filter(
        FileRecord.user_id == user_id,
        FileRecord.file_hash == file_hash,
        FileRecord.status == "failed",
    ).delete()

    new_record = FileRecord(user_id=user_id, file_hash=file_hash, filename=filename, status="processing", rows_loaded=0)
    db.add(new_record)
    db.commit()
    db.refresh(new_record)

    background_tasks.add_task(background_process_file, file_location, user_id, new_record.id, filename)
    return {"status": "Processing", "message": "File is successfully queued in the background.", "file_id": new_record.id}


@app.post("/api/upload/init")
def init_chunked_upload(req: dict, user_id: int = Depends(get_current_user_id)):
    _cleanup_stale_part_files()
    filename = str(req.get("filename") or "").strip()
    total_size = int(req.get("total_size") or 0)
    if not filename or not filename.lower().endswith(SUPPORTED_UPLOAD_EXTENSIONS):
        raise HTTPException(status_code=400, detail="Unsupported file format. Please upload a .csv, .xlsx, .xls, .pdf, or .txt file.")
    if total_size <= 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    upload_id = uuid.uuid4().hex
    stage_dir = f"temp_upload_{user_id}_{upload_id}"
    os.makedirs(stage_dir, exist_ok=True)
    return {"upload_id": upload_id}


@app.post("/api/upload/chunk")
def upload_file_chunk(
    upload_id: str = Form(...),
    chunk_index: int = Form(...),
    chunk: UploadFile = File(...),
    user_id: int = Depends(get_current_user_id),
):
    if not re.fullmatch(r"[a-fA-F0-9]{16,64}", upload_id) or chunk_index < 0:
        raise HTTPException(status_code=400, detail="Invalid upload session.")
    stage_dir = f"temp_upload_{user_id}_{upload_id}"
    if not os.path.isdir(stage_dir):
        raise HTTPException(status_code=404, detail="Upload session expired or not found.")

    # Idempotent per-chunk write: retries overwrite the exact chunk slot safely
    chunk_path = os.path.join(stage_dir, f"chunk_{chunk_index:06d}.part")
    tmp_chunk_path = f"{chunk_path}.tmp"
    with open(tmp_chunk_path, "wb") as dest:
        shutil.copyfileobj(chunk.file, dest, length=65536)
    os.replace(tmp_chunk_path, chunk_path)

    return {"status": "received", "chunk_index": chunk_index}


@app.post("/api/upload/complete")
def complete_chunked_upload(
    req: dict,
    background_tasks: BackgroundTasks = BackgroundTasks(),
    user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    upload_id = str(req.get("upload_id") or "")
    filename = str(req.get("filename") or "dataset.csv").strip()
    is_gzip = bool(req.get("is_gzip", False))
    expected_chunks = req.get("total_chunks")

    if not re.fullmatch(r"[a-fA-F0-9]{16,64}", upload_id):
        raise HTTPException(status_code=400, detail="Invalid upload session.")
    if not filename.lower().endswith(SUPPORTED_UPLOAD_EXTENSIONS):
        raise HTTPException(status_code=400, detail="Unsupported file format.")

    stage_dir = f"temp_upload_{user_id}_{upload_id}"
    if not os.path.isdir(stage_dir):
        raise HTTPException(status_code=404, detail="Upload staging directory not found.")

    part_files = sorted(f for f in os.listdir(stage_dir) if f.startswith("chunk_") and f.endswith(".part"))
    if not part_files or (expected_chunks is not None and len(part_files) != int(expected_chunks)):
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail="Upload incomplete: missing one or more file chunks.")

    safe_filename = "".join(c for c in filename if c.isalnum() or c in "._-")
    final_path = f"temp_{uuid.uuid4().hex}_{safe_filename}"
    precomputed_hash = None

    try:
        if is_gzip:
            gz_path = f"{final_path}.gz"
            with open(gz_path, "wb") as gz_out:
                for pf in part_files:
                    with open(os.path.join(stage_dir, pf), "rb") as src:
                        shutil.copyfileobj(src, gz_out, length=65536)
            shutil.rmtree(stage_dir, ignore_errors=True)

            # Single-pass gunzip hash in memory; keep compressed .csv.gz on disk for CSVs (saves disk & avoids proxy timeout)
            sha256_hash = hashlib.sha256()
            if filename.lower().endswith(".csv"):
                with gzip.open(gz_path, "rb") as gz_in:
                    while True:
                        block = gz_in.read(262144)
                        if not block:
                            break
                        sha256_hash.update(block)
                precomputed_hash = sha256_hash.hexdigest()
                final_path = gz_path
            else:
                with gzip.open(gz_path, "rb") as gz_in, open(final_path, "wb") as raw_out:
                    while True:
                        block = gz_in.read(262144)
                        if not block:
                            break
                        sha256_hash.update(block)
                        raw_out.write(block)
                os.remove(gz_path)
                precomputed_hash = sha256_hash.hexdigest()
        else:
            sha256_hash = hashlib.sha256()
            with open(final_path, "wb") as raw_out:
                for pf in part_files:
                    with open(os.path.join(stage_dir, pf), "rb") as src:
                        while True:
                            block = src.read(262144)
                            if not block:
                                break
                            sha256_hash.update(block)
                            raw_out.write(block)
            shutil.rmtree(stage_dir, ignore_errors=True)
            precomputed_hash = sha256_hash.hexdigest()
    except Exception as exc:
        shutil.rmtree(stage_dir, ignore_errors=True)
        for p in (final_path, f"{final_path}.gz"):
            if os.path.exists(p):
                os.remove(p)
        raise HTTPException(status_code=400, detail=f"Failed to assemble uploaded file: {exc}")

    return _enqueue_uploaded_file(final_path, filename, user_id, background_tasks, db, precomputed_hash=precomputed_hash)


@app.post("/api/upload")
def upload_data(file: UploadFile = File(...), background_tasks: BackgroundTasks = BackgroundTasks(), user_id: int = Depends(get_current_user_id), db: Session = Depends(get_db)):
    filename = file.filename or "dataset.csv"
    if not filename.lower().endswith(SUPPORTED_UPLOAD_EXTENSIONS):
        raise HTTPException(status_code=400, detail="Unsupported file format. Please upload a .csv, .xlsx, .xls, .pdf, or .txt file.")

    safe_filename = "".join(c for c in filename if c.isalnum() or c in "._-")
    file_location = f"temp_{uuid.uuid4().hex}_{safe_filename}"
    with open(file_location, "wb+") as file_object:
        shutil.copyfileobj(file.file, file_object, length=65536)

    return _enqueue_uploaded_file(file_location, filename, user_id, background_tasks, db)

@app.get("/api/user/profile")
def get_user_profile(user_id: int = Depends(get_current_user_id), db: Session = Depends(get_db)):
    try:
        from models.database import User, FileRecord
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        
        files = []
        try:
            files = db.query(FileRecord).filter(
                FileRecord.user_id == user_id,
                FileRecord.status != "deleting",
            ).all()
        except Exception:
            db.rollback()

        transaction_count = 0
        try:
            from models.database import Transaction
            completed_csv_files = [f for f in files if f.status == "completed" and f.filename.lower().endswith(TABULAR_EXTENSIONS)]
            needs_legacy_count = any((getattr(f, "rows_loaded", 0) or 0) == 0 for f in completed_csv_files)
            if needs_legacy_count:
                transaction_count = db.query(Transaction).filter(Transaction.user_id == user_id).count()
            else:
                file_rows_sum = sum(int(getattr(f, "rows_loaded", 0) or 0) for f in completed_csv_files)
                direct_rows = db.query(Transaction).filter(
                    Transaction.user_id == user_id,
                    Transaction.file_id.is_(None),
                ).count()
                transaction_count = file_rows_sum + direct_rows
        except Exception:
            db.rollback()

        connected_integrations = 0
        try:
            from models.database import IntegrationSetting
            connected_integrations = db.query(IntegrationSetting).filter(
                IntegrationSetting.user_id == user_id,
                IntegrationSetting.is_connected == 1
            ).count()
        except Exception:
            db.rollback()

        created_at_val = None
        try:
            if hasattr(user, "created_at") and user.created_at:
                created_at_val = user.created_at.isoformat()
        except Exception:
            pass

        return {
            "email": user.email,
            "full_name": getattr(user, "full_name", None),
            "company": getattr(user, "company", None),
            "created_at": created_at_val,
            "transaction_count": transaction_count,
            "connected_integrations": connected_integrations,
            "files": [
                {
                    "id": f.id,
                    "filename": f.filename,
                    "status": f.status,
                    "error_message": getattr(f, "error_message", None),
                    "rows_loaded": getattr(f, "rows_loaded", 0) or 0,
                }
                for f in files
            ]
        }
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Failed to fetch profile: {str(e)}")

@app.patch("/api/user/profile")
def update_user_profile(req: dict, user_id: int = Depends(get_current_user_id), db: Session = Depends(get_db)):
    from models.database import User
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if "full_name" in req:
        user.full_name = (req["full_name"] or "").strip() or None
    if "company" in req:
        user.company = (req["company"] or "").strip() or None
    db.commit()
    return {"status": "updated", "full_name": user.full_name, "company": user.company}

@app.delete("/api/user/files/{file_id}")
def delete_user_file(
    file_id: int,
    background_tasks: BackgroundTasks = BackgroundTasks(),
    user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    from services.archive_service import archive_file_transactions
    from services.vector_service import delete_file_vectors
    file_record = db.query(FileRecord).filter(
        FileRecord.id == file_id,
        FileRecord.user_id == user_id,
        FileRecord.status != "deleting",
    ).first()
    if not file_record:
        raise HTTPException(status_code=404, detail="File not found")

    # 1. Snapshot a bounded sample for the developer archive before clearing
    archive_file_transactions(db, file_record, user_id)

    # 2. Mark tombstone as "deleting" immediately (returns <100ms even for 1M+ rows)
    file_record.status = "deleting"
    db.commit()
    delete_file_vectors(user_id, file_id)

    # 3. Execute chunked transaction purge safely without proxy or Postgres statement timeouts
    background_tasks.add_task(_purge_deleting_file_records, [file_id], user_id)
    return {"status": "Success", "message": "File and its data deleted."}

@app.post("/api/user/reset-workspace")
def reset_user_workspace(
    background_tasks: BackgroundTasks = BackgroundTasks(),
    user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    """Purges all transactions, file records, vectors, and alerts cleanly without timing out on 1M+ rows."""
    from models.database import AlertNotification, IntegrationSetting, Transaction
    from services.archive_service import archive_all_user_transactions

    files = db.query(FileRecord).filter(
        FileRecord.user_id == user_id,
        FileRecord.status != "deleting",
    ).all()
    known_rows = sum(int(getattr(f, "rows_loaded", 0) or 0) for f in files) or None

    # 1. Bounded snapshot in an isolated savepoint so any archive edge case never breaks reset
    archive_all_user_transactions(db, user_id, reason="workspace-reset", known_count=known_rows)

    # 2. Mark all active files "deleting" and clear immediate unlinked/quick-sale rows so UI updates at once
    deleting_ids = [f.id for f in files]
    if deleting_ids:
        db.query(FileRecord).filter(FileRecord.id.in_(deleting_ids)).update(
            {"status": "deleting"}, synchronize_session=False
        )
    unlinked_batch = [
        r[0]
        for r in db.query(Transaction.id)
        .filter(Transaction.user_id == user_id, Transaction.file_id.is_(None))
        .limit(5000)
        .all()
    ]
    if unlinked_batch:
        db.query(Transaction).filter(Transaction.id.in_(unlinked_batch)).delete(synchronize_session=False)
    db.query(AlertNotification).filter(AlertNotification.user_id == user_id).delete(synchronize_session=False)
    db.query(IntegrationSetting).filter(
        IntegrationSetting.user_id == user_id,
        IntegrationSetting.platform == "__read_alerts",
    ).delete(synchronize_session=False)
    db.query(IntegrationSetting).filter(IntegrationSetting.user_id == user_id).update(
        {"is_connected": 0}, synchronize_session=False
    )
    db.commit()

    # 3. Purge remaining transactions in 20k indexed batches + clear Chroma vectors
    background_tasks.add_task(_background_reset_workspace, user_id, deleting_ids)
    return {"status": "Success", "message": "All workspace data and transactions purged."}

# Developer-only: view hidden archive of deleted files / workspace resets.
# Requires header: X-Developer-Key: <your DEVELOPER_KEY from backend/.env>
@app.get("/api/developer/archive")
def developer_view_archive(
    x_developer_key: str = Header(default="", alias="X-Developer-Key"),
    user_id: Optional[int] = Query(None, description="Filter by user id"),
    db: Session = Depends(get_db),
):
    from services.archive_service import is_developer_authorized, archive_to_dict

    if not is_developer_authorized(x_developer_key):
        raise HTTPException(status_code=403, detail="Developer key required")

    query = db.query(ArchivedFile)
    if user_id is not None:
        query = query.filter(ArchivedFile.user_id == user_id)
    records = query.order_by(ArchivedFile.deleted_at.desc()).all()
    return {"count": len(records), "archives": [archive_to_dict(r) for r in records]}

# 3. Lock the data routes
@app.get("/api/analytics/overview")
def overview(db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id)):
    return get_overview_data(db, user_id=user_id)

@app.get("/api/analytics/cashflow")
def cashflow(db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id)):
    return get_cashflow_data(db, user_id=user_id)

app.include_router(chat_router)
app.include_router(inventory_router)
app.include_router(insights_router)
app.include_router(auth_router)
app.include_router(bam_router)