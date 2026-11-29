import models.database as db_mod


def _build_minimal_pdf(text: str) -> bytes:
    """Builds a minimal single-page valid PDF containing searchable ASCII text."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("latin1")
    objects = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> /MediaBox [0 0 612 792] /Contents 5 0 R >> endobj\n",
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        f"5 0 obj << /Length {len(stream)} >> stream\n".encode("latin1") + stream + b"\nendstream endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("latin1"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("latin1"))
    out.extend(f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin1"))
    return bytes(out)


def test_persistent_sql_rag_txt_and_pdf_lifecycle(client, make_auth_headers):
    headers = make_auth_headers("rag_user@example.com")

    txt_bytes = (
        "Q4 Strategic Plan: Gross margin target is 42 percent.\n"
        "Primary warehouse buffer stock threshold is 120 units per SKU.\n"
        "Vendor Café Supplies grants a 15 percent bulk discount on orders above 500 units.\n"
    ).encode("latin1")

    up_txt = client.post(
        "/api/upload",
        headers=headers,
        files={"file": ("q4_plan.txt", txt_bytes, "text/plain")},
    )
    assert up_txt.status_code == 200, up_txt.text
    txt_file_id = up_txt.json()["file_id"]

    pdf_bytes = _build_minimal_pdf("Annual compliance audit passed with zero inventory shrinkage.")
    up_pdf = client.post(
        "/api/upload",
        headers=headers,
        files={"file": ("audit_report.pdf", pdf_bytes, "application/pdf")},
    )
    assert up_pdf.status_code == 200, up_pdf.text
    pdf_file_id = up_pdf.json()["file_id"]

    with db_mod.SessionLocal() as sess:
        chunks = sess.query(db_mod.DocumentChunk).filter(
            db_mod.DocumentChunk.file_id.in_([txt_file_id, pdf_file_id])
        ).all()
    assert len(chunks) >= 2

    from services.vector_service import search_documents

    uid = client.get("/api/user/profile", headers=headers).json()
    assert len(uid["files"]) == 2
    with db_mod.SessionLocal() as sess:
        owner_id = sess.query(db_mod.FileRecord.user_id).filter(db_mod.FileRecord.id == txt_file_id).scalar()

    hit_txt = search_documents("What is the warehouse buffer stock threshold?", owner_id)
    assert "120 units" in hit_txt

    hit_pdf = search_documents("Did the compliance audit pass?", owner_id)
    assert "inventory shrinkage" in hit_pdf

    # Chat endpoint runs cleanly even without external LLM key and responds quickly
    chat_res = client.post("/api/chat", headers=headers, json={"message": "What is my margin target?"})
    assert chat_res.status_code == 200
    assert "AI key not configured" in chat_res.text or len(chat_res.text) > 0

    # Deleting a file purges only its persisted RAG chunks
    del_res = client.delete(f"/api/user/files/{txt_file_id}", headers=headers)
    assert del_res.status_code == 200
    with db_mod.SessionLocal() as sess:
        rem_txt = sess.query(db_mod.DocumentChunk).filter(db_mod.DocumentChunk.file_id == txt_file_id).count()
        rem_pdf = sess.query(db_mod.DocumentChunk).filter(db_mod.DocumentChunk.file_id == pdf_file_id).count()
    assert rem_txt == 0
    assert rem_pdf >= 1

    # Workspace reset purges all remaining document chunks
    reset_res = client.post("/api/user/reset-workspace", headers=headers)
    assert reset_res.status_code == 200
    with db_mod.SessionLocal() as sess:
        assert sess.query(db_mod.DocumentChunk).filter(db_mod.DocumentChunk.user_id == owner_id).count() == 0
