"""Developer-only data archive.

When a user deletes a file or resets their workspace, the raw transaction
snapshot is preserved here so the developer can recover/inspect it later.
Users never see this data — it is fully invisible to the product surface
and only reachable through the developer endpoint with a secret key.
"""
import os
import json
from datetime import datetime, timezone
from sqlalchemy.orm import Session

from models.database import ArchivedFile, Transaction

# Set this in backend/.env (never committed) to unlock the developer endpoint.
DEVELOPER_KEY = os.getenv("DEVELOPER_KEY", "")


MAX_ARCHIVE_ROWS = 2000


def _stream_snapshot(query, known_count: int | None = None):
    rows = query.with_entities(
        Transaction.date,
        Transaction.amount,
        Transaction.category,
        Transaction.product_sku,
        Transaction.customer_id,
        Transaction.raw_data,
    ).limit(MAX_ARCHIVE_ROWS).all()
    if not rows:
        return 0, []
    total_count = int(known_count) if (known_count and known_count > 0) else len(rows)
    payload = [
        {
            "date": r[0],
            "amount": r[1],
            "category": r[2],
            "product_sku": r[3],
            "customer_id": r[4],
            "raw_data": r[5],
        }
        for r in rows
    ]
    return total_count, payload


def archive_file_transactions(db: Session, file_record, user_id: int):
    """Snapshot a bounded sample of transactions belonging to a deleted file cleanly in a savepoint."""
    try:
        with db.begin_nested():
            q = db.query(Transaction).filter(
                Transaction.file_id == file_record.id,
                Transaction.user_id == user_id,
            )
            known_count = getattr(file_record, "rows_loaded", None)
            total_count, payload = _stream_snapshot(q, known_count=known_count)
            if total_count == 0:
                return

            db.add(ArchivedFile(
                user_id=user_id,
                original_file_id=file_record.id,
                filename=file_record.filename,
                file_hash=file_record.file_hash,
                transaction_count=total_count,
                transactions_payload=payload,
                deleted_at=datetime.now(timezone.utc),
            ))
    except Exception as exc:
        print(f"Archive file notice: {exc}")


def archive_all_user_transactions(db: Session, user_id: int, reason: str = "workspace-reset", known_count: int | None = None):
    """Snapshot a bounded sample of user transactions on workspace reset cleanly in a savepoint."""
    try:
        with db.begin_nested():
            q = db.query(Transaction).filter(Transaction.user_id == user_id)
            total_count, payload = _stream_snapshot(q, known_count=known_count)
            if total_count == 0:
                return

            db.add(ArchivedFile(
                user_id=user_id,
                original_file_id=None,
                filename=reason,
                file_hash=None,
                transaction_count=total_count,
                transactions_payload=payload,
                deleted_at=datetime.now(timezone.utc),
            ))
    except Exception as exc:
        print(f"Archive workspace notice: {exc}")


def is_developer_authorized(header_key: str) -> bool:
    """True only if the caller supplied the developer secret key."""
    if not DEVELOPER_KEY:
        # No key configured → developer access disabled for safety.
        return False
    return header_key == DEVELOPER_KEY


def archive_to_dict(arch: ArchivedFile):
    return {
        "id": arch.id,
        "user_id": arch.user_id,
        "original_file_id": arch.original_file_id,
        "filename": arch.filename,
        "file_hash": arch.file_hash,
        "transaction_count": arch.transaction_count,
        "deleted_at": arch.deleted_at.isoformat() if arch.deleted_at else None,
        "transactions": arch.transactions_payload or [],
    }
