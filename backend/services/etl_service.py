import csv
import gc
import math
import json
import os
import re
import tempfile
from datetime import date, datetime
import numpy as np
import pandas as pd
import models.database as db_mod
from models.database import FileRecord, Transaction, normalize_category_label
from services.sarvam_client import generate_response

TARGET_FIELDS = ("date", "amount", "category", "product_sku", "customer_id", "quantity", "remaining")
CSV_CHUNK_SIZE = 10000
RAW_DATA_ROW_LIMIT = 5000  # Store per-row JSON only on smaller datasets
COMPACT_ROLLUP_THRESHOLD = 10000  # Files >10k rows stream-aggregate into compact summary rows (<5 MB per 1M rows)
MAX_COMPACT_GROUPS = 8000  # Upper bound on distinct DB rows written per uploaded CSV


def clean_json_response(raw_text: str) -> dict:
    """Extracts the mapped column JSON object while rejecting LLM error payloads."""
    try:
        if not raw_text or raw_response_is_error(raw_text):
            return {}
        cleaned = re.sub(r"```(?:json)?\n?", "", raw_text).strip("` \n")
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        parsed = json.loads(match.group(0)) if match else json.loads(cleaned)
        if not isinstance(parsed, dict) or "error" in parsed:
            return {}
        return parsed
    except Exception:
        return {}


def raw_response_is_error(raw_text: str) -> bool:
    prefixes = ("AI key not configured", "AI request failed", "Error processing AI response")
    return raw_text.strip().startswith(prefixes)


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_")


def _score_column(col: str, exact_names: tuple, strong_tokens: tuple, weak_tokens: tuple = (), exclude_tokens: tuple = ()) -> int:
    norm = _norm(col)
    if not norm:
        return 0
    tokens = set(norm.split("_"))
    if any(ex in tokens or (len(ex) >= 4 and ex in norm) for ex in exclude_tokens):
        return 0
    if norm in exact_names:
        return 100
    if any(st == norm or f"_{st}_" in f"_{norm}_" for st in strong_tokens):
        return 75
    if any(st in norm for st in strong_tokens):
        return 55
    if any(wt in tokens or wt in norm for wt in weak_tokens):
        return 30
    return 0


def _pick_best_column(columns: list, used: set, *score_args, **score_kwargs) -> str | None:
    best_col = None
    best_score = 0
    for col in columns:
        if col in used:
            continue
        score = _score_column(col, *score_args, **score_kwargs)
        if score > best_score:
            best_score = score
            best_col = col
    return best_col


def fallback_heuristic_mapping(columns: list) -> dict:
    """Priority-ranked multilingual column mapper avoiding greedy first-column mistakes."""
    used = set()
    mapping = {field: None for field in TARGET_FIELDS}

    mapping["date"] = _pick_best_column(
        columns, used,
        ("date", "orderdate", "order_date", "transaction_date", "sale_date", "invoice_date", "created_at", "data", "fecha", "datum"),
        ("date", "data", "fecha", "datum", "timestamp"),
        ("time", "day"),
        exclude_tokens=("update", "updated", "candidate", "birth", "expire"),
    )
    if mapping["date"]:
        used.add(mapping["date"])

    amount_scores = [
        (c, _score_column(
            c,
            ("sales", "total_sales", "revenue", "amount", "total_amount", "grand_total", "order_total", "net_sales", "subtotal", "total", "valor", "receita", "ventas", "faturamento"),
            ("sales", "revenue", "amount", "turnover", "receita", "ventas", "faturamento", "valor"),
            ("total", "value", "montant", "umsatz", "price", "preco", "prix", "preis"),
            exclude_tokens=("priceeach", "price_each", "unit_price", "unitprice", "item_price", "itemprice", "selling_price", "sale_price", "msrp", "cost", "cogs", "qty", "quantity", "discount", "tax", "fee", "id", "count", "rate"),
        ))
        for c in columns if c not in used
    ]
    top_amount_score = max((s for _, s in amount_scores), default=0)
    top_amount_cols = [c for c, s in amount_scores if s == top_amount_score and s > 0]
    if top_amount_score == 100 and top_amount_cols:
        mapping["amount"] = top_amount_cols[0]
    elif len(top_amount_cols) == 1:
        mapping["amount"] = top_amount_cols[0]

    if not mapping["amount"]:
        has_qty = any(
            _score_column(c, ("quantityordered", "quantity_ordered", "qty_ordered", "units_sold", "sold", "quantity", "qty", "units"), ("quantity", "qty", "sold", "qtd", "cantidad", "units")) > 0
            for c in columns
        )
        if not has_qty:
            mapping["amount"] = _pick_best_column(
                columns, used,
                ("price", "priceeach", "price_each", "unit_price", "item_price", "selling_price", "sale_price", "preco", "prix", "preis", "rate"),
                ("price", "preco", "prix", "preis", "rate"),
                (),
                exclude_tokens=("msrp", "cost"),
            )
    if mapping["amount"]:
        used.add(mapping["amount"])

    mapping["category"] = _pick_best_column(
        columns, used,
        ("category", "productline", "product_line", "subcategory", "sub_category", "categoria", "categorie", "kategorie", "department", "dept", "segment"),
        ("category", "productline", "product_line", "categoria", "department", "dept", "segment", "division"),
        ("group", "class", "type", "line"),
        exclude_tokens=("product_sku", "productcode", "product_code", "sku", "id", "orderlinenumber", "addressline"),
    )
    if mapping["category"]:
        used.add(mapping["category"])

    mapping["product_sku"] = _pick_best_column(
        columns, used,
        ("product_sku", "sku", "productcode", "product_code", "item_code", "item_id", "product_id", "stockcode", "productname", "product_name", "item_name"),
        ("sku", "productcode", "product_code", "item_code", "stockcode", "product_name", "item"),
        ("product", "produto", "articulo", "descricao", "description"),
        exclude_tokens=("productline", "product_line", "category"),
    )
    if mapping["product_sku"]:
        used.add(mapping["product_sku"])

    mapping["customer_id"] = _pick_best_column(
        columns, used,
        ("customer_id", "customerid", "customername", "customer_name", "client_id", "buyer_id", "user_id", "customer", "cliente"),
        ("customer", "cliente", "client", "buyer"),
        ("account",),
        exclude_tokens=("contact",),
    )
    if mapping["customer_id"]:
        used.add(mapping["customer_id"])

    mapping["quantity"] = _pick_best_column(
        columns, used,
        ("quantityordered", "quantity_ordered", "qty_ordered", "units_sold", "sold", "quantity", "qty", "units"),
        ("quantity", "qty", "sold", "qtd", "cantidad", "units"),
        (),
        exclude_tokens=("id", "price", "cost", "amount"),
    )
    if mapping["quantity"]:
        used.add(mapping["quantity"])

    mapping["remaining"] = _pick_best_column(
        columns, used,
        ("remaining", "stock_remaining", "stock_on_hand", "on_hand", "inventory", "stock", "estoque"),
        ("remaining", "stock", "inventory", "on_hand", "estoque"),
        (),
        exclude_tokens=("stockcode", "out_of_stock"),
    )
    return mapping


def ask_llm_for_multilingual_mapping(columns: list, sample_rows: list) -> dict:
    heuristics = fallback_heuristic_mapping(columns)
    col_lookup = {str(c): c for c in columns}
    col_lower_lookup = {str(c).strip().lower(): c for c in columns}

    prompt = f"""
You are a multilingual Data Engineering AI.
Analyze the CSV headers and sample data rows below, which may be in ANY language.

CSV Columns: {columns}
Sample Rows: {sanitize_json_value(sample_rows)}

Map the CSV column names to these target database schema fields:
- "date": Date or timestamp column
- "amount": Total line/order revenue or sales value (prefer total sales/revenue over unit price)
- "category": Product category, product line, or department
- "product_sku": Product SKU, code, or item identifier
- "customer_id": Customer ID, buyer identifier, or customer name
- "quantity": Units sold/ordered if present
- "remaining": Remaining stock on hand if present

Return ONLY a raw JSON object with these exact keys: "date", "amount", "category", "product_sku", "customer_id", "quantity", "remaining".
Use the exact original CSV column name as the value, or null if no appropriate column exists.
"""
    try:
        raw_response = generate_response(prompt, timeout=12)
        parsed = clean_json_response(raw_response)
        if parsed:
            validated = {}
            for field in TARGET_FIELDS:
                val = parsed.get(field)
                if isinstance(val, str):
                    if val in col_lookup:
                        validated[field] = col_lookup[val]
                    elif val.strip().lower() in col_lower_lookup:
                        validated[field] = col_lower_lookup[val.strip().lower()]
                    else:
                        validated[field] = heuristics.get(field)
                else:
                    validated[field] = heuristics.get(field)
            if any(validated.values()):
                print(f"[ETL AI Mapping Success]: {validated}")
                return validated
    except Exception:
        pass

    return heuristics


def sanitize_json_value(val):
    """Recursively converts pandas/numpy/NaN/Infinity/datetime values to JSON-safe Python primitives."""
    if val is None:
        return None
    if isinstance(val, dict):
        sanitized = {}
        for k, v in val.items():
            clean_v = sanitize_json_value(v)
            if clean_v is not None:
                sanitized[str(k)] = clean_v
        return sanitized
    if isinstance(val, (list, tuple)):
        return [sanitize_json_value(v) for v in val]
    if isinstance(val, (bool, np.bool_)):
        return bool(val)
    if isinstance(val, (int, np.integer)):
        return int(val)
    if isinstance(val, (float, np.floating)):
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else f
    if isinstance(val, (pd.Timestamp, datetime, date)):
        return val.isoformat()
    try:
        if pd.isna(val):
            return None
    except Exception:
        pass
    return str(val).replace("\x00", "") if not isinstance(val, str) else val.replace("\x00", "")


def _normalize_numeric_str(s: str) -> str:
    """Converts US/EU currency formats ('1,234.56', '1.234,56', '12,50') to dot-decimal float strings."""
    cleaned = re.sub(r"[^\d.,\-]", "", s)
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        if re.search(r",\d{1,2}$", cleaned):
            cleaned = cleaned.replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    return cleaned


def parse_numeric(val, default: float = 0.0) -> float:
    if val is None:
        return default
    if isinstance(val, (bool, np.bool_)):
        return default
    if isinstance(val, (int, float, np.integer, np.floating)):
        f = float(val)
        return default if (math.isnan(f) or math.isinf(f)) else f
    s = str(val).strip()
    if not s or s.lower() in {"nan", "none", "null", "n/a", "na", "-"}:
        return default
    is_negative_paren = s.startswith("(") and s.endswith(")")
    clean_val = _normalize_numeric_str(s)
    if not clean_val or clean_val in {"-", ".", "-."}:
        return default
    try:
        num = float(clean_val)
        if math.isnan(num) or math.isinf(num):
            return default
        return -abs(num) if is_negative_paren else num
    except Exception:
        return default


def _series_to_float(series: pd.Series, default: float = 0.0) -> pd.Series:
    """Fast vectorized string/currency to float parser supporting US & EU decimal conventions."""
    if pd.api.types.is_numeric_dtype(series):
        out = pd.to_numeric(series, errors="coerce").replace([np.inf, -np.inf], np.nan)
        return out.fillna(default).astype(float)
    s = series.astype(str).str.strip()
    is_paren = s.str.startswith("(") & s.str.endswith(")")
    stripped = s.str.replace(r"[^\d.,\-]", "", regex=True)

    # Handle European comma decimals when present on non-trivial fraction of rows
    has_comma = stripped.str.contains(",", regex=False, na=False)
    if has_comma.any():
        sample = stripped[has_comma].head(200)
        eu_both = sample.str.contains(r"\d\.\d{3},\d{1,2}$", regex=True, na=False).any()
        eu_only = (
            not sample.str.contains(".", regex=False, na=False).any()
            and sample.str.contains(r",\d{1,2}$", regex=True, na=False).mean() > 0.5
        )
        if eu_both:
            stripped = stripped.str.replace(".", "", regex=False).str.replace(",", ".", regex=False)
        elif eu_only:
            stripped = stripped.str.replace(",", ".", regex=False)
        else:
            stripped = stripped.str.replace(",", "", regex=False)

    nums = pd.to_numeric(stripped, errors="coerce").replace([np.inf, -np.inf], np.nan)
    nums = nums.where(~is_paren, -nums.abs())
    return nums.fillna(default).astype(float)


def detect_dayfirst(series: pd.Series) -> bool:
    """Detects DD/MM vs MM/DD convention once from sample rows for consistent chunk parsing."""
    non_null = series.dropna().astype(str).str.strip()
    if non_null.empty:
        return False
    slash_samples = non_null[non_null.str.contains(r"^\d{1,2}/\d{1,2}/\d{2,4}", regex=True)].head(100)
    if not slash_samples.empty:
        parts = slash_samples.str.extract(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})").dropna()
        if not parts.empty:
            first_vals = pd.to_numeric(parts[0], errors="coerce").dropna()
            second_vals = pd.to_numeric(parts[1], errors="coerce").dropna()
            has_first_gt_12 = bool((first_vals > 12).any())
            has_second_gt_12 = bool((second_vals > 12).any())
            return has_first_gt_12 and not has_second_gt_12
    dot_samples = non_null[non_null.str.contains(r"^\d{1,2}[.\-]\d{1,2}[.\-]\d{4}", regex=True)].head(50)
    return not dot_samples.empty


def normalize_date_series(series: pd.Series, default_date: str, dayfirst: bool | None = None) -> list[str]:
    """Fast vectorized normalization of mixed/US/EU dates to ISO YYYY-MM-DD strings."""
    if dayfirst is None:
        dayfirst = detect_dayfirst(series)
    parsed = pd.to_datetime(series, format="mixed", dayfirst=dayfirst, errors="coerce")
    return parsed.dt.strftime("%Y-%m-%d").fillna(default_date).tolist()


def detect_csv_config(file_path: str) -> tuple[str, str, list[str], pd.DataFrame]:
    """Probes ONLY the first 100 rows to detect encoding, delimiter, and column headers."""
    compression = "gzip" if file_path.lower().endswith(".gz") else "infer"
    encodings = ("utf-8-sig", "utf-8", "utf-16", "cp1252", "latin1")
    last_err = None
    for enc in encodings:
        try:
            sep = ","
            df = pd.read_csv(file_path, encoding=enc, compression=compression, nrows=100, on_bad_lines="skip")
            if df.shape[1] == 1:
                first_col = str(df.columns[0])
                for candidate_sep in (";", "\t", "|"):
                    if candidate_sep in first_col:
                        df_alt = pd.read_csv(
                            file_path,
                            encoding=enc,
                            sep=candidate_sep,
                            compression=compression,
                            nrows=100,
                            on_bad_lines="skip",
                        )
                        if df_alt.shape[1] > 1:
                            df = df_alt
                            sep = candidate_sep
                            break
            df = df.dropna(how="all")
            df = df.loc[:, ~df.columns.astype(str).str.match(r"^Unnamed:\s*\d+$")]
            df.columns = [str(c).strip() for c in df.columns]
            if df.empty or df.shape[1] == 0:
                raise ValueError("CSV file contains no readable data rows.")
            return enc, sep, df.columns.tolist(), df
        except UnicodeError as ue:
            last_err = ue
            continue
        except ValueError:
            raise
        except Exception as exc:
            last_err = exc
            continue
    raise ValueError(f"Could not parse CSV file: {last_err}")


def read_csv_resilient(file_path: str) -> pd.DataFrame:
    compression = "gzip" if file_path.lower().endswith(".gz") else "infer"
    enc, sep, _, _ = detect_csv_config(file_path)
    df = pd.read_csv(file_path, encoding=enc, sep=sep, compression=compression, on_bad_lines="skip")
    df = df.dropna(how="all")
    df = df.loc[:, ~df.columns.astype(str).str.match(r"^Unnamed:\s*\d+$")]
    df.columns = [str(c).strip() for c in df.columns]
    return df


def _find_financial_column(columns: list, keywords: tuple, exclude: tuple = ()) -> str | None:
    for col in columns:
        norm = _norm(col)
        tokens = set(norm.split("_"))
        if any(ex in tokens for ex in exclude):
            continue
        if any(kw in tokens or norm == kw or norm.endswith(f"_{kw}") or norm.startswith(f"{kw}_") for kw in keywords):
            return col
    return None


def _clean_chunk(chunk: pd.DataFrame, valid_cols: list[str]) -> pd.DataFrame:
    chunk = chunk.dropna(how="all")
    chunk.columns = [str(c).strip() for c in chunk.columns]
    keep_cols = [c for c in valid_cols if c in chunk.columns]
    return chunk[keep_cols] if keep_cols else chunk


def _normalize_text_col(series: pd.Series, fallback: str) -> list[str]:
    s = series.where(pd.notna(series), None)
    out = []
    for v in s.tolist():
        if v is None:
            out.append(fallback)
        else:
            sv = str(v).replace("\x00", "").strip()
            out.append(sv if sv and sv.lower() != "nan" else fallback)
    return out


def _seed_category_canon_map(db_sess, raw_conn, is_postgres: bool, user_id: int, sample_values=None) -> dict[str, str]:
    """Builds a case-insensitive canonical display map seeded from DB history and sample rows."""
    canon: dict[str, str] = {}
    existing: list[str] = []
    try:
        if is_postgres and raw_conn is not None:
            with raw_conn.cursor() as cur:
                cur.execute(
                    "SELECT DISTINCT category FROM transactions WHERE user_id = %s AND category IS NOT NULL LIMIT 500",
                    (user_id,),
                )
                existing = [row[0] for row in cur.fetchall() if row and row[0]]
        elif db_sess is not None:
            existing = [
                row[0]
                for row in db_sess.query(Transaction.category)
                .filter(Transaction.user_id == user_id, Transaction.category.isnot(None))
                .distinct()
                .limit(500)
                .all()
                if row and row[0]
            ]
    except Exception:
        pass

    for raw in existing:
        label = normalize_category_label(raw)
        key = label.lower()
        if key not in canon:
            canon[key] = label

    if sample_values is not None:
        for raw in sample_values:
            label = normalize_category_label(raw)
            key = label.lower()
            # Prefer a mixed-case form if we haven't seen one from DB yet
            if key not in canon or (canon[key] == canon[key].lower() and label != label.lower()):
                canon[key] = label
    return canon


def _normalize_category_col(series: pd.Series, canon_map: dict[str, str], fallback: str = "Uncategorized") -> list[str]:
    """Normalizes category casing/spacing quickly using unique values in the chunk."""
    local_map: dict[str, str] = {}
    for uniq in pd.unique(series.dropna()):
        label = normalize_category_label(uniq, fallback=fallback)
        key = label.lower()
        if key in canon_map:
            local_map[uniq] = canon_map[key]
        else:
            canon_map[key] = label
            local_map[uniq] = label

    out = []
    for v in series.tolist():
        if pd.isna(v):
            out.append(fallback)
        else:
            out.append(local_map.get(v) or normalize_category_label(v, fallback=fallback))
    return out


def convert_excel_to_temp_csv(excel_path: str, original_filename: str | None = None) -> str:
    """Streams an uploaded .xlsx/.xlsm/.xls spreadsheet into a temporary UTF-8 CSV file."""
    target_name = (original_filename or excel_path).lower()
    fd, tmp_csv_path = tempfile.mkstemp(prefix="bia_xlsx_", suffix=".csv")
    os.close(fd)

    try:
        if target_name.endswith((".xlsx", ".xlsm")):
            import openpyxl

            wb = openpyxl.load_workbook(excel_path, read_only=True, data_only=True)
            try:
                if not wb.sheetnames:
                    raise ValueError("Excel workbook contains no worksheets.")
                best_sheet = None
                best_score = -1
                for name in wb.sheetnames[:10]:
                    ws_cand = wb[name]
                    non_empty_sample = 0
                    for row in ws_cand.iter_rows(max_row=20, values_only=True):
                        if any(cell is not None and str(cell).strip() != "" for cell in row):
                            non_empty_sample += 1
                    est_rows = ws_cand.max_row or non_empty_sample
                    score = non_empty_sample * 100000 + est_rows
                    if non_empty_sample > 0 and score > best_score:
                        best_score = score
                        best_sheet = ws_cand

                if best_sheet is None:
                    raise ValueError("Excel workbook contains no readable data rows.")

                rows_written = 0
                header_cols = None
                with open(tmp_csv_path, "w", encoding="utf-8", newline="") as out_f:
                    writer = csv.writer(out_f)
                    for row in best_sheet.iter_rows(values_only=True):
                        if not any(cell is not None and str(cell).strip() != "" for cell in row):
                            continue
                        if header_cols is None:
                            # Trim trailing None header cells while keeping alignment
                            last_non_empty = max(
                                i for i, cell in enumerate(row) if cell is not None and str(cell).strip() != ""
                            )
                            header_cols = [
                                str(row[i]).strip() if (row[i] is not None and str(row[i]).strip()) else f"Column_{i + 1}"
                                for i in range(last_non_empty + 1)
                            ]
                            writer.writerow(header_cols)
                            continue
                        formatted = []
                        for i in range(len(header_cols)):
                            val = row[i] if i < len(row) else None
                            if val is None:
                                formatted.append("")
                            elif isinstance(val, (datetime, date)):
                                formatted.append(val.strftime("%Y-%m-%d"))
                            else:
                                formatted.append(str(val).replace("\x00", ""))
                        writer.writerow(formatted)
                        rows_written += 1

                if header_cols is None or rows_written == 0:
                    raise ValueError("Excel spreadsheet contains no data rows.")
            finally:
                wb.close()
        else:
            df = None
            try:
                df = pd.read_excel(excel_path, engine="xlrd", dtype=object)
            except Exception as xl_err:
                # Some ERP exports name plain CSV/TSV files with a .xls suffix
                try:
                    df = read_csv_resilient(excel_path)
                except Exception:
                    raise ValueError(f"Could not parse Excel file: {xl_err}")
            df = df.dropna(how="all")
            df = df.loc[:, ~df.columns.astype(str).str.match(r"^Unnamed:\s*\d+$")]
            if df.empty or df.shape[1] == 0:
                raise ValueError("Excel spreadsheet contains no readable data rows.")
            df.to_csv(tmp_csv_path, index=False, encoding="utf-8")

        return tmp_csv_path
    except Exception:
        if os.path.exists(tmp_csv_path):
            try:
                os.remove(tmp_csv_path)
            except OSError:
                pass
        raise


def process_and_load_tabular(file_path: str, user_id: int, file_id: int = None, original_filename: str | None = None):
    """Unified tabular ingestion entrypoint supporting .csv, .csv.gz, .xlsx, .xlsm, and .xls."""
    target_name = (original_filename or file_path).lower()
    if target_name.endswith((".xlsx", ".xlsm", ".xls")):
        tmp_csv_path = convert_excel_to_temp_csv(file_path, original_filename=original_filename)
        try:
            return process_and_load_csv(tmp_csv_path, user_id=user_id, file_id=file_id)
        finally:
            if os.path.exists(tmp_csv_path):
                try:
                    os.remove(tmp_csv_path)
                except OSError:
                    pass
    return process_and_load_csv(file_path, user_id=user_id, file_id=file_id)


def _flush_batch(
    db,
    raw_conn,
    is_postgres: bool,
    rows_tuples: list,
    file_id: int | None,
    total_rows: int,
    summary_meta: dict | None = None,
):
    """Writes a vectorized batch via native PostgreSQL COPY FROM STDIN (or Core INSERT on SQLite)."""
    if not rows_tuples:
        return

    meta_json = json.dumps(summary_meta, allow_nan=False) if summary_meta is not None else None

    if is_postgres and raw_conn is not None:
        with raw_conn.cursor() as cur:
            with cur.copy(
                "COPY transactions "
                "(user_id, file_id, date, amount, category, product_sku, customer_id, "
                "cost_amount, net_profit_amount, units_sold, stock_remaining, record_count, raw_data) "
                "FROM STDIN"
            ) as copy:
                for t in rows_tuples:
                    copy.write_row(t)
            if file_id is not None:
                if meta_json is not None:
                    cur.execute(
                        "UPDATE file_records SET rows_loaded = %s, summary_meta = %s WHERE id = %s",
                        (total_rows, meta_json, file_id),
                    )
                else:
                    cur.execute(
                        "UPDATE file_records SET rows_loaded = %s WHERE id = %s",
                        (total_rows, file_id),
                    )
        raw_conn.commit()
    else:
        dicts = [
            {
                "user_id": t[0],
                "file_id": t[1],
                "date": t[2],
                "amount": t[3],
                "category": t[4],
                "product_sku": t[5],
                "customer_id": t[6],
                "cost_amount": t[7],
                "net_profit_amount": t[8],
                "units_sold": t[9],
                "stock_remaining": t[10],
                "record_count": t[11],
                "raw_data": json.loads(t[12]) if t[12] is not None else None,
            }
            for t in rows_tuples
        ]
        db.bulk_insert_mappings(Transaction, dicts)
        if file_id is not None:
            upd = {"rows_loaded": total_rows}
            if summary_meta is not None:
                upd["summary_meta"] = summary_meta
            db.query(FileRecord).filter(FileRecord.id == file_id).update(upd)
        db.commit()
        db.expunge_all()


def _update_progress_only(db, raw_conn, is_postgres: bool, file_id: int | None, rows_seen: int):
    """Lightweight progress heartbeat without inserting bulky transaction rows mid-stream."""
    if file_id is None:
        return
    if is_postgres and raw_conn is not None:
        with raw_conn.cursor() as cur:
            cur.execute("UPDATE file_records SET rows_loaded = %s WHERE id = %s", (rows_seen, file_id))
        raw_conn.commit()
    elif db is not None:
        db.query(FileRecord).filter(FileRecord.id == file_id).update({"rows_loaded": rows_seen})
        db.commit()


def _prune_tracker(d: dict, max_keys: int = 20000, keep_keys: int = 5000):
    """Keeps heavy-hitter maps bounded in memory when streaming millions of distinct IDs."""
    if len(d) <= max_keys:
        return
    top_items = sorted(d.items(), key=lambda kv: kv[1][0], reverse=True)[:keep_keys]
    d.clear()
    d.update(top_items)


def process_and_load_csv(file_path: str, user_id: int, file_id: int = None):
    """High-throughput vectorized streaming ETL capable of loading 1,000,000+ rows smoothly."""
    compression = "gzip" if file_path.lower().endswith(".gz") else "infer"
    is_postgres = "sqlite" not in str(db_mod.engine.url)
    raw_conn = db_mod.engine.raw_connection() if is_postgres else None
    db = None if is_postgres else db_mod.SessionLocal()

    try:
        enc, sep, original_cols, sample_df = detect_csv_config(file_path)
        sample_rows = sample_df.head(3).to_dict(orient="records")

        ai_mapping = ask_llm_for_multilingual_mapping(original_cols, sample_rows)

        amount_norm = _norm(ai_mapping.get("amount") or "")
        is_unit_price_amount = amount_norm in {
            "price", "priceeach", "price_each", "unit_price", "unitprice",
            "item_price", "itemprice", "selling_price", "sellingprice", "sale_price", "rate",
            "preco", "prix", "preis",
        }
        unit_price_col = None
        if (not ai_mapping.get("amount") or is_unit_price_amount) and ai_mapping.get("quantity"):
            unit_price_col = ai_mapping.get("amount") if is_unit_price_amount else _pick_best_column(
                original_cols, set(),
                ("priceeach", "price_each", "unit_price", "unitprice", "item_price", "itemprice", "selling_price", "sale_price", "price", "rate", "preco", "prix", "preis"),
                ("price", "rate", "preco", "prix", "preis"),
                exclude_tokens=("msrp", "cost"),
            )
            if unit_price_col:
                ai_mapping["amount"] = "__computed_amount"

        is_wide_melt = False
        value_vars = []
        id_vars = []
        if not ai_mapping.get("amount"):
            numeric_cols = sample_df.select_dtypes(include=["number"]).columns.tolist()
            excluded_wide_tokens = (
                "id", "number", "num", "no", "code", "zip", "postal", "phone",
                "year", "month", "qtr", "quarter", "day", "week", "age",
                "qty", "quantity", "count", "units", "lat", "lon", "lng", "msrp",
                "orderline", "linenumber"
            )
            value_vars = [
                c for c in numeric_cols
                if not any(tok in _norm(c) for tok in excluded_wide_tokens)
            ]
            if len(value_vars) > 1:
                is_wide_melt = True
                id_vars = [c for c in original_cols if c not in value_vars]
                ai_mapping["amount"] = "__melted_amount"
                ai_mapping["category"] = "__melted_category"
                if not ai_mapping.get("date"):
                    ai_mapping["date"] = "__mock_date"

        date_col = ai_mapping.get("date")
        amount_col = ai_mapping.get("amount")
        category_col = ai_mapping.get("category")
        sku_col = ai_mapping.get("product_sku")
        customer_col = ai_mapping.get("customer_id")
        quantity_col = ai_mapping.get("quantity")
        remaining_col = ai_mapping.get("remaining")

        dayfirst = (
            detect_dayfirst(sample_df[date_col])
            if date_col and date_col in sample_df.columns
            else False
        )
        default_date = datetime.today().strftime("%Y-%m-%d")

        cost_col = _find_financial_column(original_cols, ("cost", "cogs", "expense", "expenses", "wholesale"))
        net_col = _find_financial_column(original_cols, ("net_profit", "profit", "net_income", "earnings", "earning", "margin"))
        sample_cat_vals = (
            sample_df[category_col].dropna().tolist()
            if category_col and category_col in sample_df.columns
            else value_vars if is_wide_melt else None
        )
        cat_canon_map = _seed_category_canon_map(db, raw_conn, is_postgres, user_id, sample_values=sample_cat_vals)

        # Preserve string dtypes for IDs/SKUs/dates so leading zeros (004512) and customer IDs never cast as floats (1001.0)
        text_dtypes = {}
        for col_name in (date_col, category_col, sku_col, customer_col):
            if col_name and col_name in original_cols:
                text_dtypes[col_name] = str

        def _extract_chunk_arrays(raw_chunk):
            chunk = _clean_chunk(raw_chunk, original_cols)
            if chunk.empty:
                return None

            if unit_price_col and quantity_col and unit_price_col in chunk.columns and quantity_col in chunk.columns:
                chunk["__computed_amount"] = _series_to_float(chunk[quantity_col], 0.0) * _series_to_float(chunk[unit_price_col], 0.0)

            if is_wide_melt:
                chunk_value_vars = [c for c in value_vars if c in chunk.columns]
                chunk_id_vars = [c for c in id_vars if c in chunk.columns]
                if not chunk_value_vars:
                    return None
                chunk = pd.melt(
                    chunk,
                    id_vars=chunk_id_vars,
                    value_vars=chunk_value_vars,
                    var_name="__melted_category",
                    value_name="__melted_amount",
                )
                if date_col == "__mock_date" and "__mock_date" not in chunk.columns:
                    dates = pd.date_range(end=pd.Timestamp.today(), periods=90)
                    chunk["__mock_date"] = pd.to_datetime(np.random.choice(dates, len(chunk))).strftime("%Y-%m-%d")

            n = len(chunk)
            dates_list = (
                normalize_date_series(chunk[date_col], default_date, dayfirst=dayfirst)
                if date_col and date_col in chunk.columns
                else [default_date] * n
            )
            amounts_s = _series_to_float(chunk[amount_col], 0.0).round(2) if amount_col and amount_col in chunk.columns else pd.Series(0.0, index=chunk.index)
            amounts_list = amounts_s.tolist()

            if cost_col and cost_col in chunk.columns:
                cost_s = _series_to_float(chunk[cost_col], np.nan)
                cost_s = cost_s.where(cost_s.notna(), amounts_s * 0.65).round(2)
            else:
                cost_s = (amounts_s * 0.65).round(2)
            cost_list = cost_s.tolist()

            if net_col and net_col in chunk.columns:
                net_s = _series_to_float(chunk[net_col], np.nan)
                net_s = net_s.where(net_s.notna(), amounts_s * 0.15).round(2)
            else:
                net_s = (amounts_s * 0.15).round(2)
            net_list = net_s.tolist()

            if quantity_col and quantity_col in chunk.columns:
                qty_s = _series_to_float(chunk[quantity_col], 0.0).round().astype(int)
                sold_list = [int(q) if q > 0 else 0 for q in qty_s.tolist()]
                has_qty_data = True
            else:
                sold_list = [None] * n
                has_qty_data = False

            if remaining_col and remaining_col in chunk.columns:
                rem_s = _series_to_float(chunk[remaining_col], -1.0)
                rem_list = [max(0, int(round(r))) if r >= 0 else None for r in rem_s.tolist()]
            else:
                rem_list = [None] * n

            cat_list = _normalize_category_col(chunk[category_col], cat_canon_map, "Uncategorized") if category_col and category_col in chunk.columns else ["Uncategorized"] * n
            sku_list = _normalize_text_col(chunk[sku_col], "UNKNOWN") if sku_col and sku_col in chunk.columns else ["UNKNOWN"] * n
            cust_list = _normalize_text_col(chunk[customer_col], "1") if customer_col and customer_col in chunk.columns else ["1"] * n

            return chunk, n, dates_list, amounts_list, cost_list, net_list, sold_list, has_qty_data, rem_list, cat_list, sku_list, cust_list

        chunk_iter = pd.read_csv(
            file_path,
            encoding=enc,
            sep=sep,
            compression=compression,
            dtype=text_dtypes or None,
            chunksize=CSV_CHUNK_SIZE,
            on_bad_lines="skip",
            low_memory=True,
        )

        # Peek first non-empty chunk to decide full-fidelity vs compact streaming rollup
        first_extracted = None
        second_extracted = None
        for raw_c in chunk_iter:
            ext = _extract_chunk_arrays(raw_c)
            if ext is None:
                continue
            if first_extracted is None:
                first_extracted = ext
            else:
                second_extracted = ext
                break

        if first_extracted is None:
            raise ValueError("CSV file contains no readable data rows.")

        # Path A: Small / medium CSV (<=10,000 rows) -> store full granular transaction rows
        if second_extracted is None:
            chunk, n, dates_list, amounts_list, cost_list, net_list, sold_list, has_qty_data, rem_list, cat_list, sku_list, cust_list = first_extracted
            rows_to_keep = min(n, RAW_DATA_ROW_LIMIT)
            raw_json_strs = [None] * n
            raw_dicts = chunk.iloc[:rows_to_keep].to_dict(orient="records")
            for i in range(rows_to_keep):
                rec = sanitize_json_value(raw_dicts[i])
                rec["cost"] = cost_list[i]
                rec["net_profit"] = net_list[i]
                if sold_list[i] is not None and sold_list[i] > 0:
                    rec["sold"] = sold_list[i]
                if rem_list[i] is not None:
                    rec["remaining"] = rem_list[i]
                raw_json_strs[i] = json.dumps(rec, allow_nan=False)

            batch_tuples = [
                (
                    user_id,
                    file_id,
                    dates_list[i],
                    float(amounts_list[i]),
                    cat_list[i],
                    sku_list[i],
                    cust_list[i],
                    float(cost_list[i]),
                    float(net_list[i]),
                    sold_list[i] if (has_qty_data and sold_list[i] and sold_list[i] > 0) else None,
                    rem_list[i],
                    1,
                    raw_json_strs[i],
                )
                for i in range(n)
            ]
            _flush_batch(db, raw_conn, is_postgres, batch_tuples, file_id, n)
            return {"status": "Success", "rows_loaded": n, "detected_mapping": ai_mapping}

        # Path B: Large CSV (>10,000 rows) -> compact streaming aggregation in bounded memory (<5 MB in DB)
        total_rows_loaded = 0
        chunk_index = 0
        granularity_coarsened = False
        top_cats_seen = {}
        # Group value: [sum_amount, sum_cost, sum_net, sum_sold, has_sold, last_rem, rec_count, rep_sku, rep_cust]
        rollup_groups: dict = {}
        unique_cust_hashes: set[int] = set()
        cust_totals: dict[str, list] = {}
        sku_totals: dict[str, list] = {}
        sample_schema_json = None
        first_chunk_raw = first_extracted[0]
        if not first_chunk_raw.empty:
            first_row_dict = sanitize_json_value(first_chunk_raw.iloc[0].to_dict())
            first_row_dict["source"] = "CSV Pipeline (Compact Summary)"
            sample_schema_json = json.dumps(first_row_dict, allow_nan=False)

        def _coalesce_groups_to_date_cat():
            nonlocal granularity_coarsened, rollup_groups
            granularity_coarsened = True
            merged: dict = {}
            for (d, cat, _sku), g in rollup_groups.items():
                key = (d, cat)
                if key not in merged:
                    merged[key] = list(g)
                else:
                    mg = merged[key]
                    mg[0] += g[0]
                    mg[1] += g[1]
                    mg[2] += g[2]
                    mg[3] += g[3]
                    mg[4] = mg[4] or g[4]
                    if g[5] is not None:
                        mg[5] = g[5]
                    mg[6] += g[6]
            rollup_groups = merged

        def _ingest_extracted_into_rollup(ext):
            nonlocal total_rows_loaded, chunk_index
            chunk, n, dates_list, amounts_list, cost_list, net_list, sold_list, has_qty_data, rem_list, cat_list, sku_list, cust_list = ext
            chunk_index += 1
            total_rows_loaded += n

            # Update bounded customer & SKU stats cleanly
            for i in range(n):
                cid = cust_list[i]
                amt = amounts_list[i]
                sku = sku_list[i]
                cat = cat_list[i]
                if len(unique_cust_hashes) < 500000:
                    unique_cust_hashes.add(hash(cid))
                ct = cust_totals.get(cid)
                if ct is None:
                    cust_totals[cid] = [amt, 1]
                else:
                    ct[0] += amt
                    ct[1] += 1
                st = sku_totals.get(sku)
                if st is None:
                    sku_totals[sku] = [amt, 1]
                else:
                    st[0] += amt
                    st[1] += 1
                top_cats_seen[cat] = top_cats_seen.get(cat, 0) + 1

            _prune_tracker(cust_totals)
            _prune_tracker(sku_totals)

            # Fast vectorized group-by inside the 10k chunk before merging into file accumulator
            df_tmp = pd.DataFrame({
                "d": dates_list,
                "cat": cat_list,
                "sku": sku_list,
                "cust": cust_list,
                "amt": amounts_list,
                "cost": cost_list,
                "net": net_list,
                "sold": [s if (s is not None and s > 0) else 0 for s in sold_list] if has_qty_data else [1] * n,
                "has_sold": [1 if (has_qty_data and sold_list[i] and sold_list[i] > 0) else 0 for i in range(n)],
                "rem": rem_list,
            })

            group_cols = ["d", "cat"] if granularity_coarsened else ["d", "cat", "sku"]
            agg_df = df_tmp.groupby(group_cols, sort=False, as_index=False).agg(
                amt=("amt", "sum"),
                cost=("cost", "sum"),
                net=("net", "sum"),
                sold=("sold", "sum"),
                has_sold=("has_sold", "max"),
                rem=("rem", "last"),
                cnt=("amt", "size"),
                rep_sku=("sku", "first"),
                rep_cust=("cust", "first"),
            )

            for row in agg_df.itertuples(index=False):
                if granularity_coarsened:
                    key = (row.d, row.cat)
                else:
                    key = (row.d, row.cat, row.sku)
                rem_val = None if pd.isna(row.rem) else int(row.rem)
                hs = bool(row.has_sold) or (not has_qty_data)
                sold_val = int(row.sold) if hs else 0
                cur = rollup_groups.get(key)
                if cur is None:
                    rollup_groups[key] = [
                        float(row.amt),
                        float(row.cost),
                        float(row.net),
                        sold_val,
                        hs,
                        rem_val,
                        int(row.cnt),
                        row.rep_sku,
                        row.rep_cust,
                    ]
                else:
                    cur[0] += float(row.amt)
                    cur[1] += float(row.cost)
                    cur[2] += float(row.net)
                    cur[3] += sold_val
                    cur[4] = cur[4] or hs
                    if rem_val is not None:
                        cur[5] = rem_val
                    cur[6] += int(row.cnt)

            if not granularity_coarsened and len(rollup_groups) > MAX_COMPACT_GROUPS:
                _coalesce_groups_to_date_cat()

            if chunk_index % 5 == 0:
                _update_progress_only(db, raw_conn, is_postgres, file_id, total_rows_loaded)
            if chunk_index % 10 == 0:
                gc.collect()

        _ingest_extracted_into_rollup(first_extracted)
        _ingest_extracted_into_rollup(second_extracted)
        for raw_c in chunk_iter:
            ext = _extract_chunk_arrays(raw_c)
            if ext is not None:
                _ingest_extracted_into_rollup(ext)

        # If extreme distinct dates x categories still exceed MAX_COMPACT_GROUPS, fold long-tail categories
        if len(rollup_groups) > MAX_COMPACT_GROUPS:
            top_50_cats = {k for k, _ in sorted(top_cats_seen.items(), key=lambda kv: kv[1], reverse=True)[:50]}
            folded: dict = {}
            for key, g in rollup_groups.items():
                d = key[0]
                cat = key[1] if key[1] in top_50_cats else "Other"
                new_key = (d, cat) if granularity_coarsened else (d, cat, key[2])
                if new_key not in folded:
                    folded[new_key] = list(g)
                else:
                    fg = folded[new_key]
                    fg[0] += g[0]
                    fg[1] += g[1]
                    fg[2] += g[2]
                    fg[3] += g[3]
                    fg[4] = fg[4] or g[4]
                    if g[5] is not None:
                        fg[5] = g[5]
                    fg[6] += g[6]
            rollup_groups = folded

        # Build whole-file metadata summary for accurate CLV, VIP Customer, and Top SKU across 1M+ rows
        top_cust_id, top_cust_rev, top_cust_orders = "1", 0.0, 0
        if cust_totals:
            top_cust_id, (top_cust_rev, top_cust_orders) = max(cust_totals.items(), key=lambda kv: kv[1][0])
        top_sku_id, top_sku_rev, top_sku_orders = "UNKNOWN", 0.0, 0
        if sku_totals:
            top_sku_id, (top_sku_rev, top_sku_orders) = max(sku_totals.items(), key=lambda kv: kv[1][0])

        summary_meta = {
            "rolled_up": True,
            "source_rows": total_rows_loaded,
            "stored_rows": len(rollup_groups),
            "unique_customers": max(1, len(unique_cust_hashes)),
            "top_customer": top_cust_id,
            "top_customer_rev": round(float(top_cust_rev), 2),
            "top_customer_orders": int(top_cust_orders),
            "top_sku": top_sku_id,
            "top_sku_rev": round(float(top_sku_rev), 2),
            "top_sku_orders": int(top_sku_orders),
        }

        summary_tuples = []
        for idx, (key, g) in enumerate(rollup_groups.items()):
            d_val = key[0]
            cat_val = key[1]
            sku_val = key[2] if (not granularity_coarsened and len(key) > 2) else g[7]
            sold_val = int(g[3]) if (g[4] and g[3] > 0) else None
            raw_json = sample_schema_json if idx == 0 else None
            summary_tuples.append((
                user_id,
                file_id,
                d_val,
                round(float(g[0]), 2),
                cat_val,
                sku_val,
                g[8] if (not granularity_coarsened and g[6] == 1) else "BATCH",
                round(float(g[1]), 2),
                round(float(g[2]), 2),
                sold_val,
                g[5],
                int(g[6]),
                raw_json,
            ))

        # Flush compact summary rows cleanly in 10k-row chunks (<1s for typical 2k-8k summary rows)
        for i in range(0, len(summary_tuples), CSV_CHUNK_SIZE):
            is_last = (i + CSV_CHUNK_SIZE) >= len(summary_tuples)
            _flush_batch(
                db,
                raw_conn,
                is_postgres,
                summary_tuples[i : i + CSV_CHUNK_SIZE],
                file_id,
                total_rows_loaded,
                summary_meta=summary_meta if is_last else None,
            )

        return {"status": "Success", "rows_loaded": total_rows_loaded, "detected_mapping": ai_mapping}
    except Exception as e:
        if db is not None:
            db.rollback()
        if raw_conn is not None:
            try:
                raw_conn.rollback()
            except Exception:
                pass
        raise e
    finally:
        if raw_conn is not None:
            try:
                raw_conn.close()
            except Exception:
                pass
        if db is not None:
            db.close()
