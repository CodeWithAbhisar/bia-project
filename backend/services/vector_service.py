import os
import re
import zlib
import numpy as np
import chromadb
from chromadb.api.types import Documents, EmbeddingFunction, Embeddings
from chromadb.utils.embedding_functions import register_embedding_function
from PyPDF2 import PdfReader

CHROMA_DB_PATH = "./chroma_db"
_db_client = None


@register_embedding_function
class _LightHashEmbeddingFunction(EmbeddingFunction[Documents]):
    """Zero-download, constant-memory 384-d n-gram feature-hashing embedder for constrained containers."""

    def __init__(self, dim: int = 384):
        self.dim = int(dim)

    def __call__(self, input: Documents) -> Embeddings:
        vectors = []
        dim = self.dim
        for doc in input:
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

    @staticmethod
    def name() -> str:
        return "bia_light_hash_v1"

    def default_space(self) -> str:
        return "cosine"

    def supported_spaces(self) -> list[str]:
        return ["cosine", "l2", "ip"]

    @staticmethod
    def build_from_config(config: dict) -> "_LightHashEmbeddingFunction":
        return _LightHashEmbeddingFunction(dim=int(config.get("dim", 384)))

    def get_config(self) -> dict:
        return {"dim": self.dim}


_EMBEDDING_FN = _LightHashEmbeddingFunction()


def _get_client():
    """Lazily initializes ChromaDB so startup never pays extra memory unless documents are used."""
    global _db_client
    if _db_client is None:
        _db_client = chromadb.PersistentClient(path=CHROMA_DB_PATH)
    return _db_client


def _iter_document_chunks(file_path: str, chunk_size: int = 500):
    """Yields fixed-size text chunks sequentially without loading large files into RAM."""
    lower_path = file_path.lower()
    if lower_path.endswith(".pdf"):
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
            except UnicodeDecodeError:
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
    """Parses a document incrementally and upserts chunks to ChromaDB in safe batches."""
    collection_name = f"user_{user_id}_docs"
    client = _get_client()
    try:
        collection = client.get_or_create_collection(name=collection_name, embedding_function=_EMBEDDING_FN)
    except ValueError:
        collection = client.get_or_create_collection(name=collection_name)

    doc_key = f"file_{file_id}" if file_id is not None else os.path.basename(file_path)
    source_name = os.path.basename(file_path)
    batch_size = 500
    batch_chunks = []
    chunk_idx = 0

    for piece in _iter_document_chunks(file_path, chunk_size=500):
        batch_chunks.append(piece)
        if len(batch_chunks) >= batch_size:
            batch_ids = [f"{doc_key}_chunk_{chunk_idx + j}" for j in range(len(batch_chunks))]
            batch_meta = [{"source": source_name, "file_id": str(file_id or "")} for _ in batch_chunks]
            collection.upsert(documents=batch_chunks, metadatas=batch_meta, ids=batch_ids)
            chunk_idx += len(batch_chunks)
            batch_chunks = []

    if batch_chunks:
        batch_ids = [f"{doc_key}_chunk_{chunk_idx + j}" for j in range(len(batch_chunks))]
        batch_meta = [{"source": source_name, "file_id": str(file_id or "")} for _ in batch_chunks]
        collection.upsert(documents=batch_chunks, metadatas=batch_meta, ids=batch_ids)
        chunk_idx += len(batch_chunks)

    if chunk_idx == 0:
        raise ValueError("Document contains no readable text.")

    return True


def delete_file_vectors(user_id: int, file_id: int):
    """Removes ChromaDB embeddings associated with a deleted document file."""
    if not os.path.isdir(CHROMA_DB_PATH) and _db_client is None:
        return
    try:
        collection = _get_client().get_collection(name=f"user_{user_id}_docs")
        collection.delete(where={"file_id": str(file_id)})
    except Exception:
        pass


def delete_user_vectors(user_id: int):
    """Removes the entire ChromaDB collection for a user on workspace reset."""
    if not os.path.isdir(CHROMA_DB_PATH) and _db_client is None:
        return
    try:
        _get_client().delete_collection(name=f"user_{user_id}_docs")
    except Exception:
        pass


def search_documents(query: str, user_id: int) -> str:
    """Searches the user's vector database for relevant document chunks."""
    if not os.path.isdir(CHROMA_DB_PATH) and _db_client is None:
        return ""
    collection_name = f"user_{user_id}_docs"

    try:
        collection = _get_client().get_collection(name=collection_name, embedding_function=_EMBEDDING_FN)
        if collection.count() == 0:
            return ""
    except ValueError:
        try:
            collection = _get_client().get_collection(name=collection_name)
        except Exception:
            return ""
    except Exception:
        return ""

    results = collection.query(query_texts=[query], n_results=3)

    if not results["documents"] or not results["documents"][0]:
        return ""

    retrieved_text = "\n\n".join(results["documents"][0])
    return f"[DOCUMENT KNOWLEDGE BASE]\n{retrieved_text}\n"
