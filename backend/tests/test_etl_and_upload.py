import gzip
import io
import os
from pathlib import Path

import openpyxl

import models.database as db_mod
from services.etl_service import fallback_heuristic_mapping


def test_heuristic_mapping_avoids_id_substring_false_negatives():
    spanish = fallback_heuristic_mapping(
        ["Fecha", "Categoria", "Codigo_Producto", "Cliente", "Cantidad", "Total_Ventas", "Order_ID"]
    )
    assert spanish["quantity"] == "Cantidad"
    assert spanish["amount"] == "Total_Ventas"
    assert spanish["date"] == "Fecha"
    assert spanish["category"] == "Categoria"

    compound = fallback_heuristic_mapping(
        ["order_id", "tx_date", "paid_amount", "qty_ordered", "department"]
    )
    assert compound["amount"] == "paid_amount"
    assert compound["quantity"] == "qty_ordered"
    assert compound["category"] == "department"


def test_latin1_csv_and_category_canonicalization(client, make_auth_headers):
    headers = make_auth_headers("etl_latin1@example.com")
    # Include latin1 non-ASCII characters (é, £) + mixed casing + messy whitespace categories
    csv_text = (
        "Order_Date,Category,SKU,Customer,Sales,Qty\n"
        "2026-01-10,Classic Cars,SKU-1,Café Co,100.00,1\n"
        "2026-01-11,classic cars,SKU-2,Café Co,150.00,2\n"
        "2026-01-12,  trucks   and buses ,SKU-3,£Buyer,250.00,1\n"
        "2026-01-13,Trucks and Buses,SKU-4,£Buyer,50.00,1\n"
    )
    up = client.post(
        "/api/upload",
        headers=headers,
        files={"file": ("latin1_cats.csv", csv_text.encode("latin1"), "text/csv")},
    )
    assert up.status_code == 200, up.text

    prof = client.get("/api/user/profile", headers=headers).json()
    assert prof["transaction_count"] == 4
    assert prof["files"][0]["status"] == "completed"

    ov = client.get("/api/analytics/overview", headers=headers).json()
    assert abs(ov["kpis"]["total_revenue"] - 550.00) < 0.01

    scorecards = client.get("/api/bam/scorecards", headers=headers).json()
    cat_names = [c["name"] for c in scorecards["category_distribution"]]
    assert len(cat_names) == 2
    assert "Classic Cars" in cat_names
    assert "Trucks and Buses" in cat_names

    inv = client.get("/api/inventory", headers=headers).json()
    assert len(inv["inventory"]) == 2

    drill = client.get("/api/bam/drilldown?category=classic%20cars", headers=headers).json()
    assert drill["total_records"] == 2
    assert abs(drill["total_revenue"] - 250.00) < 0.01


def test_messy_corrupted_csv_self_healing(client, make_auth_headers):
    headers = make_auth_headers("etl_messy@example.com")
    messy = (
        "Order_Date;Segment;SKU_Code;Buyer;Sales_Amt;Cost;Profit;Stock\n"
        "31/01/2026;Electronics;00123;C1;$1,200.50;700;300;40\n"
        "BAD_DATE;Electronics;00124;C2;(200.50);;10;35\n"
        "2026-02-01;;00125;C3;N/A;;;\n"
        ";;;;;;;\n"
        "05/02/2026;Coffee;00999;C4;500.00;300;100;80\n"
    ).encode("utf-8")

    up = client.post(
        "/api/upload",
        headers=headers,
        files={"file": ("messy.csv", messy, "text/csv")},
    )
    assert up.status_code == 200, up.text
    prof = client.get("/api/user/profile", headers=headers).json()
    assert prof["transaction_count"] == 4
    ov = client.get("/api/analytics/overview", headers=headers).json()
    assert abs(ov["kpis"]["total_revenue"] - 1500.00) < 0.01


def test_xlsx_workbook_upload_end_to_end(client, make_auth_headers):
    headers = make_auth_headers("etl_xlsx@example.com")

    wb = openpyxl.Workbook()
    ws_empty = wb.active
    ws_empty.title = "Notes"
    ws_data = wb.create_sheet("SalesData")
    ws_data.append([])  # Leading blank row to test resilient header discovery
    ws_data.append(["Date", "Category", "Product_SKU", "Customer_ID", "Sales", "Quantity", "Remaining"])
    ws_data.append(["2026-03-01", "specialty coffee", "COF-01", "CUST-1", 120.50, 4, 40])
    ws_data.append(["2026-03-02", "Specialty Coffee", "COF-02", "CUST-2", 79.50, 2, 38])
    ws_data.append(["2026-03-03", "Tea", "TEA-01", "CUST-3", 50.00, 5, 25])

    buf = io.BytesIO()
    wb.save(buf)
    xlsx_bytes = buf.getvalue()

    up = client.post(
        "/api/upload",
        headers=headers,
        files={
            "file": (
                "quarterly_sales.xlsx",
                xlsx_bytes,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert up.status_code == 200, up.text

    prof = client.get("/api/user/profile", headers=headers).json()
    assert prof["files"][0]["status"] == "completed"
    assert prof["transaction_count"] == 3

    ov = client.get("/api/analytics/overview", headers=headers).json()
    assert abs(ov["kpis"]["total_revenue"] - 250.00) < 0.01


def test_compact_rollup_chunked_gzip_and_reset(client, make_auth_headers):
    headers = make_auth_headers("etl_rollup@example.com")
    rows_count = 12005
    csv_buf = io.StringIO()
    csv_buf.write("Date,Category,Product_SKU,Customer_ID,Amount,Quantity,Remaining,Cost,Net_Profit\n")
    for i in range(rows_count):
        csv_buf.write(
            f"2026-{(i % 6) + 1:02d}-{(i % 20) + 1:02d},Cat{i % 4},SKU{i % 20:03d},CUST-{i % 300},10.00,1,50,6.00,2.00\n"
        )
    gz_buf = io.BytesIO()
    with gzip.GzipFile(fileobj=gz_buf, mode="wb") as gz:
        gz.write(csv_buf.getvalue().encode("utf-8"))
    gz_bytes = gz_buf.getvalue()

    ir = client.post(
        "/api/upload/init",
        headers=headers,
        json={"filename": "rollup_12k.csv", "total_size": len(gz_bytes), "is_gzip": True},
    )
    assert ir.status_code == 200, ir.text
    upload_id = ir.json()["upload_id"]

    cr = client.post(
        "/api/upload/chunk",
        headers=headers,
        data={"upload_id": upload_id, "chunk_index": "0"},
        files={"chunk": ("part0", gz_bytes, "application/octet-stream")},
    )
    assert cr.status_code == 200, cr.text

    comp = client.post(
        "/api/upload/complete",
        headers=headers,
        json={"upload_id": upload_id, "filename": "rollup_12k.csv", "is_gzip": True, "total_chunks": 1},
    )
    assert comp.status_code == 200, comp.text
    file_id = comp.json()["file_id"]

    with db_mod.SessionLocal() as sess:
        stored = sess.query(db_mod.Transaction).filter(db_mod.Transaction.file_id == file_id).count()
    assert 1 <= stored <= 8000

    prof = client.get("/api/user/profile", headers=headers).json()
    assert prof["transaction_count"] == rows_count

    ov = client.get("/api/analytics/overview", headers=headers).json()
    assert abs(ov["kpis"]["total_revenue"] - (rows_count * 10.0)) < 0.01

    rr = client.post("/api/user/reset-workspace", headers=headers)
    assert rr.status_code == 200
    assert client.get("/api/user/profile", headers=headers).json()["transaction_count"] == 0


def test_real_sample_dataset_if_present(client, make_auth_headers):
    sample_path = Path(__file__).resolve().parents[1] / "temp_75acb1f9367541dc9226d0651a881320_sales_data_sample.csv"
    if not sample_path.exists():
        return
    headers = make_auth_headers("etl_real_sample@example.com")
    up = client.post(
        "/api/upload",
        headers=headers,
        files={"file": ("sales_data_sample.csv", sample_path.read_bytes(), "text/csv")},
    )
    assert up.status_code == 200, up.text
    prof = client.get("/api/user/profile", headers=headers).json()
    assert prof["files"][0]["status"] == "completed"
    assert prof["transaction_count"] == 2823
