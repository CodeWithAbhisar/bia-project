import os
import re
import zlib
import numpy as np

import models.database as db_mod
from models.database import DocumentChunk, FileRecord

# Legacy module attributes kept for backward compatibility with callers/tests
CHROMA_DB_PATH = "./chroma_db"
_db_client = None


class _LightHashEmbeddingFunction:
    """Zero-download, constant-memory 384-d n-gram feature-hashing embedder."""

    def __init__(self, dim: int = 384):
        self.dim = int(dim)

    def __call__(self, input_docs: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        dim = self.dim
        for doc in input_docs:
            vec = np.zeros(dim, dtype=np.float32)
            text = (doc or "").lower()
            words = re.findall(r"[a-z0-9]+", text)
            features = list(words)
            features.extend(f"{words[i]}_{words[i + 1]}" for i in range(len(words) - 1))
            for w in words:
                if len(w) >= 3:
                    features.extend(w[i : i + 3] for i in range(len(w) - 2))
            if not features:
                vec[0] = 1.0
            else:
                for feat in features:
                    h = zlib.crc32(feat.encode("utf-8"))
                    idx = h % dim
                    sign = 1.0 if ((h >> 16) & 1) else -1.0
                    vec[idx] += sign
                norm = float(np.linalg.norm(vec))
                if norm > 0.0:
                    vec /= norm
                else:
                    vec[0] = 1.0
            vectors.append(vec.tolist())
        return vectors


_EMBEDDING_FN = _LightHashEmbeddingFunction()


def _iter_document_chunks(file_path: str, chunk_size: int = 500):
    """Yields fixed-size text chunks sequentially without loading large files into RAM."""
    lower_path = file_path.lower()
    if lower_path.endswith(".pdf"):
        from PyPDF2 import PdfReader
        reader = PdfReader(file_path)
        buffer = ""
        for page in reader.pages:
            page_text = page.extract_text()
            if page_text:
                buffer += page_text + "\n"
                while len(buffer) >= chunk_size:
                    yield buffer[:chunk_size]
                    buffer = buffer[chunk_size:]
        if buffer.strip():
            yield buffer
    elif lower_path.endswith(".txt"):
        detected_enc = None
        for enc in ("utf-8-sig", "utf-8", "utf-16", "cp1252", "latin1"):
            try:
                with open(file_path, "r", encoding=enc) as f:
                    f.read(4096)
                detected_enc = enc
                break
            except UnicodeError:
                continue
        if detected_enc is None:
            raise ValueError("Could not decode text file encoding.")
        with open(file_path, "r", encoding=detected_enc) as f:
            buffer = ""
            while True:
                block = f.read(65536)
                if not block:
                    break
                buffer += block
                while len(buffer) >= chunk_size:
                    piece = buffer[:chunk_size]
                    if piece.strip():
                        yield piece
                    buffer = buffer[chunk_size:]
            if buffer.strip():
                yield buffer


def process_document(file_path: str, user_id: int, file_id: int = None):
    """Parses a document incrementally and persists vector chunks into SQL database storage."""
    source_name = os.path.basename(file_path)
    batch_size = 250
    batch_chunks: list[str] = []
    chunk_idx = 0

    db = db_mod.SessionLocal()
    try:
        if file_id is not None:
            db.query(DocumentChunk).filter(
                DocumentChunk.user_id == user_id,
                DocumentChunk.file_id == file_id,
            ).delete(synchronize_session=False)

        def _flush_chunk_batch(pieces: list[str], start_idx: int):
            embeddings = _EMBEDDING_FN(pieces)
            rows = [
                {
                    "user_id": user_id,
                    "file_id": file_id,
                    "chunk_index": start_idx + j,
                    "source": source_name,
                    "content": pieces[j],
                    "embedding": embeddings[j],
                }
                for j in range(len(pieces))
            ]
            db.bulk_insert_mappings(DocumentChunk, rows)

        for piece in _iter_document_chunks(file_path, chunk_size=500):
            batch_chunks.append(piece)
            if len(batch_chunks) >= batch_size:
                _flush_chunk_batch(batch_chunks, chunk_idx)
                chunk_idx += len(batch_chunks)
                batch_chunks = []

        if batch_chunks:
            _flush_chunk_batch(batch_chunks, chunk_idx)
            chunk_idx += len(batch_chunks)

        if chunk_idx == 0:
            db.rollback()
            raise ValueError("Document contains no readable text.")

        if file_id is not None:
            db.query(FileRecord).filter(FileRecord.id == file_id).update({"rows_loaded": chunk_idx})

        db.commit()
        return True
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def delete_file_vectors(user_id: int, file_id: int):
    """Removes persisted RAG chunks associated with a deleted document file."""
    db = db_mod.SessionLocal()
    try:
        db.query(DocumentChunk).filter(
            DocumentChunk.user_id == user_id,
            DocumentChunk.file_id == file_id,
        ).delete(synchronize_session=False)
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def delete_user_vectors(user_id: int):
    """Removes all persisted RAG chunks for a user on workspace reset."""
    db = db_mod.SessionLocal()
    try:
        db.query(DocumentChunk).filter(DocumentChunk.user_id == user_id).delete(synchronize_session=False)
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def search_documents(query: str, user_id: int, top_k: int = 3) -> str:
    """Searches persisted user document chunks using vectorized cosine + lexical similarity."""
    db = db_mod.SessionLocal()
    try:
        q = db.query(DocumentChunk.content, DocumentChunk.embedding).filter(DocumentChunk.user_id == user_id)
        incomplete_ids = [
            fid
            for (fid,) in db.query(FileRecord.id)
            .filter(FileRecord.user_id == user_id, FileRecord.status != "completed")
            .all()
        ]
        if incomplete_ids:
            q = q.filter(
                (DocumentChunk.file_id.is_(None)) | (~DocumentChunk.file_id.in_(incomplete_ids))
            )

        rows = q.order_by(DocumentChunk.id.asc()).limit(1500).all()
        if not rows:
            return ""

        contents = [r[0] for r in rows]
        embeddings = [r[1] for r in rows if r[1] is not None]
        if len(embeddings) != len(contents):
            embeddings = _EMBEDDING_FN(contents)

        mat = np.asarray(embeddings, dtype=np.float32)
        q_vec = np.asarray(_EMBEDDING_FN([query])[0], dtype=np.float32)
        scores = mat @ q_vec

        query_terms = {t for t in re.findall(r"[a-z0-9]+", (query or "").lower()) if len(t) >= 3}
        if query_terms:
            lexical_boost = np.array(
                [
                    0.15 * (sum(1 for t in query_terms if t in (c or "").lower()) / len(query_terms))
                    for c in contents
                ],
                dtype=np.float32,
            )
            scores = scores + lexical_boost

        k = min(max(1, top_k), len(contents))
        top_indices = np.argsort(-scores)[:k]
        selected = [contents[int(i)] for i in top_indices if contents[int(i)]]
        if not selected:
            return ""
        return f"[DOCUMENT KNOWLEDGE BASE]\n" + "\n\n".join(selected) + "\n"
    except Exception:
        return ""
    finally:
        db.close()
