from fastapi import APIRouter, Depends, HTTPException, Query, Header
from sqlalchemy.orm import Session
from sqlalchemy import func, desc
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field
from cryptography.fernet import Fernet, InvalidToken
import base64
import hashlib
import ipaddress
import random
import os
import requests
import re

from models.database import (
    get_db,
    Transaction,
    AlertNotification,
    FileRecord,
    IntegrationSetting,
    get_active_transaction_filter,
    get_completed_rollup_summary,
    normalize_category_label,
    aggregate_category_totals,
)
from api.auth import get_current_user_id, SECRET_KEY

router = APIRouter(prefix="/api/bam", tags=["bam"])

# Pydantic Schemas
class IntegrationConfigRequest(BaseModel):
    platform: str
    config: Dict[str, Any] = {}

class IntegrationDisconnectRequest(BaseModel):
    platform: str

class QuickSaleRequest(BaseModel):
    amount: float = Field(..., gt=0, description="Sale amount must be greater than zero")
    category: str = "General"
    channel: str = "In-Store POS"
    customer_name: Optional[str] = "Walk-in"
    note: Optional[str] = None

class GoogleSheetSyncRequest(BaseModel):
    sheet_url: str

class IngestTransactionItem(BaseModel):
    date: Optional[str] = None
    amount: float = Field(..., description="Transaction amount")
    category: Optional[str] = "Uncategorized"
    product_sku: Optional[str] = "UNKNOWN"
    customer_id: Optional[str] = "1"
    source: Optional[str] = "Direct API"
    raw_data: Optional[Dict[str, Any]] = None

class IngestBatchRequest(BaseModel):
    source_system: Optional[str] = "ERP Gateway"
    transactions: List[IngestTransactionItem]

class AlertCreateRequest(BaseModel):
    title: str
    message: str
    severity: str = "warning"
    metric_type: Optional[str] = "custom"

# -------------------------------------------------------------
# 1. REAL-TIME DASHBOARD / PULSE MONITOR (Feature 1)
# -------------------------------------------------------------
@router.get("/live")
def get_bam_live_status(
    db: Session = Depends(get_db), 
    user_id: int = Depends(get_current_user_id)
):
    """Provides high-frequency live operational pulse for Real-Time Activity Monitoring."""
    tx_filter = get_active_transaction_filter(db, user_id)

    agg = db.query(
        func.sum(func.coalesce(Transaction.record_count, 1)),
        func.sum(Transaction.amount),
    ).filter(tx_filter).first()
    total_tx_count = int(agg[0] or 0) if agg else 0
    total_revenue = float(agg[1] or 0.0) if agg else 0.0

    if total_tx_count == 0:
        return {
            "status": "online",
            "sync_timestamp": datetime.now(timezone.utc).isoformat(),
            "total_transactions": 0,
            "total_revenue": 0.0,
            "recent_velocity_per_day": 0,
            "live_stream": []
        }

    # Fetch recent transactions (uses composite (user_id, id) index)
    recent_txs = db.query(Transaction).filter(
        tx_filter
    ).order_by(desc(Transaction.id)).limit(10).all()

    # Format live event stream
    events = []
    for tx in recent_txs:
        events.append({
            "id": tx.id,
            "date": tx.date,
            "amount": round(float(tx.amount), 2),
            "category": tx.category or "General",
            "product_sku": tx.product_sku or "Standard",
            "customer_id": tx.customer_id or "Anonymous",
            "source": (tx.raw_data or {}).get("source", "Standard Stream")
        })

    return {
        "status": "online",
        "sync_timestamp": datetime.now(timezone.utc).isoformat(),
        "total_transactions": total_tx_count,
        "total_revenue": round(total_revenue, 2),
        "recent_velocity_per_day": round(total_tx_count / 30.0, 1) if total_tx_count > 0 else 0,
        "live_stream": events
    }

# -------------------------------------------------------------
# 2. ALERTS & NOTIFICATIONS ENGINE (Feature 2)
# -------------------------------------------------------------
READ_ALERTS_PLATFORM = "__read_alerts"


def _get_read_dynamic_ids(db: Session, user_id: int) -> set[str]:
    setting = db.query(IntegrationSetting).filter(
        IntegrationSetting.user_id == user_id,
        IntegrationSetting.platform == READ_ALERTS_PLATFORM,
    ).first()
    if setting and isinstance(setting.config, dict):
        return {str(x) for x in (setting.config.get("ids") or [])}
    return set()


def _mark_dynamic_ids_read(db: Session, user_id: int, new_ids: list[str]) -> None:
    if not new_ids:
        return
    setting = db.query(IntegrationSetting).filter(
        IntegrationSetting.user_id == user_id,
        IntegrationSetting.platform == READ_ALERTS_PLATFORM,
    ).first()
    existing = list(setting.config.get("ids") or []) if (setting and isinstance(setting.config, dict)) else []
    merged = existing + [i for i in new_ids if i not in set(existing)]
    merged = merged[-200:]  # keep bounded
    if setting:
        setting.config = {"ids": merged}
        setting.updated_at = datetime.now(timezone.utc)
    else:
        db.add(IntegrationSetting(
            user_id=user_id,
            platform=READ_ALERTS_PLATFORM,
            is_connected=0,
            config={"ids": merged},
        ))


def _compute_dynamic_alerts(db: Session, user_id: int) -> list[dict]:
    alerts = []
    tx_filter = get_active_transaction_filter(db, user_id)

    # Check 1: Low / Out of stock inventory categories (reuse shared inventory service)
    from api.inventory import get_inventory
    inv_items = get_inventory(db=db, user_id=user_id).get("inventory", [])

    for item in inv_items:
        cat_name = item.get("category", "Uncategorized")
        remaining = int(item.get("remaining", 0))
        if remaining <= 0:
            alerts.append({
                "id": f"stockout-{cat_name}",
                "title": f"Critical Stockout: {cat_name}",
                "message": f"Inventory for '{cat_name}' is completely exhausted (0 units left). Immediately restock supplier orders.",
                "severity": "critical",
                "metric_type": "inventory",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "is_read": 0,
            })
        elif remaining < 50:
            alerts.append({
                "id": f"lowstock-{cat_name}",
                "title": f"Low Stock Warning: {cat_name}",
                "message": f"Only {remaining} units remaining in '{cat_name}'. Buffer stock limit breached.",
                "severity": "warning",
                "metric_type": "inventory",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "is_read": 0,
            })

    # Check 2: Revenue anomaly detection
    daily_sales = db.query(
        Transaction.date,
        func.sum(Transaction.amount).label('rev')
    ).filter(tx_filter).group_by(Transaction.date).order_by(Transaction.date).all()

    if len(daily_sales) >= 3:
        revs = [float(row.rev) for row in daily_sales]
        avg_rev = sum(revs) / len(revs)
        latest_rev = revs[-1]
        latest_date = daily_sales[-1].date

        if latest_rev < avg_rev * 0.65:
            alerts.append({
                "id": f"rev-drop-{latest_date}",
                "title": "Daily Revenue Drop Detected",
                "message": f"Revenue on {latest_date} was ${latest_rev:,.2f}, which is 35%+ below your daily moving average (${avg_rev:,.2f}).",
                "severity": "warning",
                "metric_type": "revenue",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "is_read": 0,
            })
        elif latest_rev > avg_rev * 1.5:
            alerts.append({
                "id": f"rev-spike-{latest_date}",
                "title": "Exceptional Sales Spike",
                "message": f"Revenue on {latest_date} reached ${latest_rev:,.2f} (+50% above normal velocity). Excellent performance!",
                "severity": "success",
                "metric_type": "revenue",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "is_read": 0,
            })

    return alerts


@router.get("/alerts")
def get_bam_alerts(
    db: Session = Depends(get_db), 
    user_id: int = Depends(get_current_user_id)
):
    """Calculates live operational alerts and retrieves user notifications with persistent read state."""
    read_dynamic_ids = _get_read_dynamic_ids(db, user_id)
    alerts = _compute_dynamic_alerts(db, user_id)
    for alert in alerts:
        if alert["id"] in read_dynamic_ids:
            alert["is_read"] = 1

    # Retrieve stored database notifications
    db_notifications = db.query(AlertNotification).filter(
        AlertNotification.user_id == user_id
    ).order_by(desc(AlertNotification.id)).limit(20).all()
    
    for n in db_notifications:
        alerts.append({
            "id": str(n.id),
            "title": n.title,
            "message": n.message,
            "severity": n.severity or "info",
            "metric_type": n.metric_type or "system",
            "created_at": n.created_at.isoformat() if n.created_at else datetime.now(timezone.utc).isoformat(),
            "is_read": n.is_read
        })

    # If no active alerts exist, show a nominal status card already marked read (no false unread badge)
    if not alerts:
        alerts.append({
            "id": "all-systems-healthy",
            "title": "All Systems Nominal",
            "message": "All KPIs, inventory levels, and transaction flows are operating within standard tolerance thresholds.",
            "severity": "success",
            "metric_type": "target",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "is_read": 1
        })

    return {"alerts": alerts, "unread_count": sum(1 for a in alerts if a.get("is_read") == 0)}

@router.post("/alerts/{alert_id}/read")
def mark_alert_read(
    alert_id: str, 
    db: Session = Depends(get_db), 
    user_id: int = Depends(get_current_user_id)
):
    try:
        if alert_id.isdigit():
            n = db.query(AlertNotification).filter(
                AlertNotification.id == int(alert_id),
                AlertNotification.user_id == user_id
            ).first()
            if n:
                n.is_read = 1
                db.commit()
        else:
            _mark_dynamic_ids_read(db, user_id, [alert_id])
            db.commit()
    except Exception:
        db.rollback()
    return {"status": "success", "alert_id": alert_id}

@router.post("/alerts/read-all")
def mark_all_alerts_read(
    db: Session = Depends(get_db), 
    user_id: int = Depends(get_current_user_id)
):
    db.query(AlertNotification).filter(AlertNotification.user_id == user_id).update({"is_read": 1})
    dynamic_ids = [a["id"] for a in _compute_dynamic_alerts(db, user_id)]
    _mark_dynamic_ids_read(db, user_id, dynamic_ids)
    db.commit()
    return {"status": "success", "message": "All alerts marked as read."}

# -------------------------------------------------------------
# 3. DATA INTEGRATION HUB & INGESTION WEBHOOK (Feature 3)
# -------------------------------------------------------------
def _build_transaction(
    user_id: int,
    date_str: str,
    amount: float,
    category: str,
    product_sku: str,
    customer_id: str,
    raw_data: dict,
) -> Transaction:
    amt = round(float(amount), 2)
    cost = round(amt * 0.65, 2)
    net = round(amt * 0.15, 2)
    raw = dict(raw_data)
    raw.setdefault("cost", cost)
    raw.setdefault("net_profit", net)
    raw.setdefault("sold", 1)
    return Transaction(
        user_id=user_id,
        date=date_str,
        amount=amt,
        category=category,
        product_sku=product_sku,
        customer_id=customer_id,
        cost_amount=cost,
        net_profit_amount=net,
        units_sold=1,
        raw_data=raw,
    )


@router.post("/ingest")
def ingest_data_stream(
    payload: IngestBatchRequest, 
    db: Session = Depends(get_db), 
    user_id: int = Depends(get_current_user_id)
):
    """Real-Time Ingestion Gateway for external ERP, CRM, POS, and IoT data feeds."""
    if not payload.transactions:
        raise HTTPException(status_code=400, detail="No transactions provided in payload")
        
    inserted_count = 0
    today_str = datetime.now().strftime("%Y-%m-%d")
    alerts_triggered = []
    
    for item in payload.transactions:
        tx_date = item.date or today_str
        raw = dict(item.raw_data or {})
        raw["source"] = payload.source_system or item.source or "API Ingest"
        
        tx = _build_transaction(
            user_id=user_id,
            date_str=tx_date,
            amount=float(item.amount),
            category=item.category or "Uncategorized",
            product_sku=item.product_sku or "UNKNOWN",
            customer_id=item.customer_id or "1",
            raw_data=raw,
        )
        db.add(tx)
        inserted_count += 1
        
        # Real-time alert triggers on high-value or unusual transactions
        if item.amount >= 3000.0:
            alerts_triggered.append(f"High-value event: ${item.amount:,.2f} in {item.category}")
            notif = AlertNotification(
                user_id=user_id,
                title="BAM Trigger: High Value Order Ingested",
                message=f"Received ${item.amount:,.2f} order from {raw['source']} ({item.category} / SKU: {item.product_sku}).",
                severity="success",
                metric_type="integration",
                is_read=0
            )
            db.add(notif)
            
    db.commit()
    
    return {
        "status": "success",
        "message": f"Successfully integrated {inserted_count} transactions from {payload.source_system}.",
        "inserted_count": inserted_count,
        "alerts_triggered": alerts_triggered
    }

@router.post("/simulate-stream")
def simulate_live_erp_event(
    db: Session = Depends(get_db), 
    user_id: int = Depends(get_current_user_id)
):
    """Simulates a live inbound ERP / POS transaction to test the BAM monitoring pipeline."""
    categories = ["Tech Box", "Coffee Box", "Snack Box", "Book Box"]
    skus = ["TB-PRO-9", "CB-ARABICA", "SB-CRUNCH", "BB-CLASSIC"]
    sources = ["Shopify POS", "Salesforce CRM", "SAP ERP", "Stripe Webhook"]
    
    idx = random.randint(0, len(categories) - 1)
    chosen_cat = categories[idx]
    chosen_sku = skus[idx]
    chosen_source = random.choice(sources)
    amount = round(random.uniform(250.0, 3200.0), 2)
    today_str = datetime.now().strftime("%Y-%m-%d")
    
    new_tx = _build_transaction(
        user_id=user_id,
        date_str=today_str,
        amount=amount,
        category=chosen_cat,
        product_sku=chosen_sku,
        customer_id=f"CUST-{random.randint(100, 999)}",
        raw_data={"source": chosen_source, "timestamp": datetime.now().isoformat()},
    )
    db.add(new_tx)
    
    notif = AlertNotification(
        user_id=user_id,
        title=f"Live Feed: {chosen_source}",
        message=f"Processed live order of ${amount:,.2f} for {chosen_cat} (SKU: {chosen_sku}).",
        severity="info" if amount < 2000 else "success",
        metric_type="integration",
        is_read=0
    )
    db.add(notif)
    db.commit()
    
    return {
        "status": "success",
        "message": f"Live event ingested from {chosen_source}!",
        "transaction": {
            "date": today_str,
            "amount": amount,
            "category": chosen_cat,
            "sku": chosen_sku,
            "source": chosen_source
        }
    }

@router.post("/seed-demo-data")
def seed_sample_store_data(
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    """Populates realistic 30-day demo transactions for new workspaces so charts aren't blank."""
    demo_products = [
        {"cat": "Tech Box", "sku": "TB-PRO-9", "price_min": 150.0, "price_max": 450.0},
        {"cat": "Coffee Box", "sku": "CB-ARABICA", "price_min": 25.0, "price_max": 85.0},
        {"cat": "Snack Box", "sku": "SB-CRUNCH", "price_min": 18.0, "price_max": 55.0},
        {"cat": "Book Box", "sku": "BB-CLASSIC", "price_min": 30.0, "price_max": 95.0},
    ]
    sources = ["Shopify Store", "In-Store Register", "Stripe Checkout", "Square Terminal"]
    
    now = datetime.now()
    created_txs = []
    
    for i in range(25):
        days_ago = random.randint(0, 28)
        tx_date = (now - timedelta(days=days_ago)).strftime("%Y-%m-%d")
        prod = random.choice(demo_products)
        amount = round(random.uniform(prod["price_min"], prod["price_max"]), 2)
        source = random.choice(sources)
        
        tx = _build_transaction(
            user_id=user_id,
            date_str=tx_date,
            amount=amount,
            category=prod["cat"],
            product_sku=prod["sku"],
            customer_id=f"CUST-{random.randint(101, 899)}",
            raw_data={"source": source, "timestamp": (now - timedelta(days=days_ago, hours=random.randint(1, 10))).isoformat()},
        )
        created_txs.append(tx)
        db.add(tx)

    # Add welcome notifications
    notif1 = AlertNotification(
        user_id=user_id,
        title="Store Operations Workspace Initialized",
        message="Real-time sales transactions recorded across product categories. Live monitoring and AI executive advisory active.",
        severity="success",
        metric_type="system",
        is_read=0
    )
    notif2 = AlertNotification(
        user_id=user_id,
        title="High Velocity Product: Tech Box",
        message="Tech Box is currently generating the highest revenue share. Inventory threshold monitoring active.",
        severity="info",
        metric_type="sales",
        is_read=0
    )
    db.add(notif1)
    db.add(notif2)
    db.commit()

    return {
        "status": "success",
        "message": "Successfully initialized workspace operations!",
        "count": len(created_txs)
    }

@router.post("/quick-sale")
def record_quick_sale(
    req: QuickSaleRequest,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    """Easy Point-of-Sale / Walk-in entry form for small business owners."""
    today_str = datetime.now().strftime("%Y-%m-%d")
    new_tx = _build_transaction(
        user_id=user_id,
        date_str=today_str,
        amount=float(req.amount),
        category=req.category or "General",
        product_sku=req.note or "Counter Sale",
        customer_id=req.customer_name or "Walk-in",
        raw_data={"source": req.channel or "In-Store POS", "timestamp": datetime.now().isoformat()},
    )
    db.add(new_tx)
    
    # Add real-time notification
    notif = AlertNotification(
        user_id=user_id,
        title=f"New Sale: {req.channel}",
        message=f"Added ${req.amount:,.2f} order in {req.category} ({req.customer_name or 'Walk-in'}).",
        severity="success",
        metric_type="integration",
        is_read=0
    )
    db.add(notif)
    db.commit()
    return {"status": "success", "message": f"Sale of ${req.amount:,.2f} recorded and added to live dashboard!"}

@router.post("/sync-google-sheet")
def sync_google_sheet(
    req: GoogleSheetSyncRequest,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    """Zero-code 1-click Google Sheets synchronization for small businesses."""
    from services.etl_service import process_and_load_csv
    
    url = req.sheet_url.strip()
    match = re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", url)
    if match:
        sheet_id = match.group(1)
        gid_match = re.search(r"[?#&]gid=(\d+)", url)
        gid_suffix = f"&gid={gid_match.group(1)}" if gid_match else ""
        csv_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv{gid_suffix}"
    elif url.startswith(("http://", "https://")):
        csv_url = url
    else:
        raise HTTPException(status_code=400, detail="Invalid Google Sheet link. Please paste a standard Google Sheets sharing link.")
        
    try:
        res = requests.get(csv_url, timeout=15)
        if res.status_code != 200:
            raise HTTPException(status_code=400, detail="Could not access Google Sheet. Please check that sharing is set to 'Anyone with the link can view'.")

        ctype = (res.headers.get("content-type") or "").lower()
        preview = res.text[:256].lstrip().lower()
        if "text/html" in ctype or preview.startswith(("<!doctype html", "<html")):
            raise HTTPException(status_code=400, detail="Google Sheet is private or requires sign-in. Set sharing to 'Anyone with the link can view'.")
        
        temp_path = f"temp_gsheet_{user_id}_{int(datetime.now().timestamp())}.csv"
        rec = None
        try:
            with open(temp_path, "wb") as f:
                f.write(res.content)

            sheet_name = f"Google Sheet ({sheet_id[:8] if match else 'Live Sync'})"
            import hashlib
            file_hash = hashlib.sha256(res.content).hexdigest()
            existing = db.query(FileRecord).filter(
                FileRecord.user_id == user_id,
                FileRecord.file_hash == file_hash,
                FileRecord.status == "completed"
            ).first()
            if existing:
                raise HTTPException(status_code=400, detail="This exact Google Sheet snapshot has already been synced.")

            rec = FileRecord(user_id=user_id, file_hash=file_hash, filename=f"{sheet_name}.csv", status="processing", rows_loaded=0)
            db.add(rec)
            db.commit()
            db.refresh(rec)

            process_and_load_csv(temp_path, user_id=user_id, file_id=rec.id)
            rec.status = "completed"
            db.commit()
        except HTTPException:
            raise
        except Exception as sync_err:
            db.rollback()
            if rec is not None:
                db.query(Transaction).filter(Transaction.file_id == rec.id).delete()
                rec.status = "failed"
                rec.error_message = str(sync_err)[:500]
                db.commit()
            raise
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            
        notif = AlertNotification(
            user_id=user_id,
            title="Google Sheet Synchronized",
            message="Successfully pulled latest data from your Google Sheet into the dashboard.",
            severity="success",
            metric_type="integration",
            is_read=0
        )
        db.add(notif)
        db.commit()
            
        return {"status": "success", "message": "Google Sheet successfully synced with your dashboard!"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Google Sheet sync error: {str(e)}")

# -------------------------------------------------------------
# 4. DRILL-DOWN ANALYSIS & ROOT CAUSE INVESTIGATION (Feature 4)
# -------------------------------------------------------------
@router.get("/drilldown")
def get_drilldown_analysis(
    category: Optional[str] = Query(None, description="Category filter"),
    date: Optional[str] = Query(None, description="Date filter"),
    db: Session = Depends(get_db), 
    user_id: int = Depends(get_current_user_id)
):
    """Provides SQL-aggregated investigative drill-down even across 1M+ row datasets."""
    tx_filter = get_active_transaction_filter(db, user_id)
    query = db.query(Transaction).filter(tx_filter)

    if category and category.lower() != "all":
        query = query.filter(func.lower(Transaction.category) == category.strip().lower())
    if date:
        query = query.filter(Transaction.date == date)

    agg = query.with_entities(
        func.sum(func.coalesce(Transaction.record_count, 1)),
        func.sum(Transaction.amount),
    ).first()
    total_records = int(agg[0] or 0) if agg else 0
    total_rev = float(agg[1] or 0.0) if agg else 0.0

    if total_records == 0:
        return {
            "category": category,
            "date": date,
            "total_records": 0,
            "total_revenue": 0.0,
            "transactions": [],
            "root_cause_summary": "No transactions found matching this drill-down filter."
        }

    avg_order = total_rev / total_records

    top_sku_row = query.with_entities(
        Transaction.product_sku,
        func.sum(func.coalesce(Transaction.record_count, 1)).label("cnt"),
    ).group_by(Transaction.product_sku).order_by(desc(func.sum(func.coalesce(Transaction.record_count, 1)))).first()
    top_sku = (top_sku_row[0] or "UNKNOWN") if top_sku_row else "N/A"
    top_sku_count = int(top_sku_row[1] or 0) if top_sku_row else 0

    top_cust_row = query.with_entities(
        Transaction.customer_id,
        func.sum(Transaction.amount).label("cust_rev"),
    ).filter(Transaction.customer_id != "BATCH").group_by(Transaction.customer_id).order_by(desc(func.sum(Transaction.amount))).first()
    top_cust = (top_cust_row[0] or "1") if top_cust_row else "N/A"
    top_cust_rev = float(top_cust_row[1] or 0.0) if top_cust_row else 0.0

    if (not category or category.lower() == "all") and not date:
        rollup_info = get_completed_rollup_summary(db, user_id)
        if rollup_info:
            if float(rollup_info.get("top_sku_rev") or 0.0) > 0:
                top_sku = rollup_info.get("top_sku") or top_sku
                top_sku_count = max(top_sku_count, int(rollup_info.get("top_sku_orders") or 0))
            if float(rollup_info.get("top_customer_rev") or 0.0) >= top_cust_rev:
                top_cust = rollup_info.get("top_customer") or top_cust
                top_cust_rev = float(rollup_info.get("top_customer_rev") or 0.0)

    top_cust_share = round((top_cust_rev / total_rev) * 100, 1) if total_rev > 0 else 0

    root_cause_points = [
        f"Analyzed {total_records:,} transaction records totaling ${total_rev:,.2f} (Avg order size: ${avg_order:,.2f}).",
        f"Primary product driver: SKU '{top_sku}' accounts for {top_sku_count:,} orders.",
        f"Customer concentration: Customer ID #{top_cust} contributed ${top_cust_rev:,.2f} ({top_cust_share}% of total segment volume)."
    ]

    if top_cust_share > 45:
        root_cause_points.append(f"⚠️ High customer dependency: Customer #{top_cust} dominates this segment. Diversification recommended.")
    else:
        root_cause_points.append("✅ Healthy customer distribution: No single buyer dominates segment performance.")

    top_records = query.order_by(desc(Transaction.amount)).limit(50).all()

    return {
        "category": category,
        "date": date,
        "total_records": total_records,
        "total_revenue": round(total_rev, 2),
        "average_order": round(avg_order, 2),
        "top_sku": top_sku,
        "top_customer": top_cust,
        "root_cause_summary": " ".join(root_cause_points),
        "transactions": [
            {
                "id": r.id,
                "date": r.date,
                "amount": round(float(r.amount), 2),
                "category": r.category,
                "product_sku": r.product_sku,
                "customer_id": r.customer_id,
                "source": (r.raw_data or {}).get("source", "Standard")
            }
            for r in top_records
        ]
    }

# -------------------------------------------------------------
# 5. VISUALIZATION TOOLS & SCORECARDS (Feature 5)
# -------------------------------------------------------------
@router.get("/scorecards")
def get_bam_scorecards(
    db: Session = Depends(get_db), 
    user_id: int = Depends(get_current_user_id)
):
    """Calculates BAM health scorecards, Target vs Actual gauges, and Donut breakdown data."""
    tx_filter = get_active_transaction_filter(db, user_id)

    agg = db.query(
        func.sum(func.coalesce(Transaction.record_count, 1)),
        func.sum(Transaction.amount),
    ).filter(tx_filter).first()
    total_tx_count = int(agg[0] or 0) if agg else 0
    total_rev = float(agg[1] or 0.0) if agg else 0.0

    if total_tx_count == 0:
        return {
            "target_scorecard": {
                "target": 50000.0,
                "actual": 0.0,
                "percentage": 0.0,
                "status": "empty",
                "color": "slate"
            },
            "inventory_scorecard": {
                "score": 0,
                "label": "No Data",
                "status": "empty",
                "color": "slate",
                "low_stock_count": 0,
                "out_of_stock_count": 0
            },
            "category_distribution": []
        }

    # 1. Target scorecard
    if total_rev == 0:
        monthly_target = 50000.0
        target_pct = 0.0
        target_status = "pending"
        target_color = "slate"
    else:
        monthly_target = max(50000.0, (int(total_rev / 10000) + 1) * 10000.0)
        target_pct = min(100.0, round((total_rev / monthly_target) * 100, 1)) if monthly_target > 0 else 0.0
        
        if target_pct >= 85:
            target_status = "on_track"
            target_color = "emerald"
        elif target_pct >= 50:
            target_status = "moderate"
            target_color = "amber"
        else:
            target_status = "behind"
            target_color = "rose"

    # 2. Inventory Health Index (dynamic 0-100 score across stockouts, low buffer, runway DIO & sell-through)
    from api.inventory import get_inventory
    inv_result = get_inventory(db=db, user_id=user_id)
    inv_items = inv_result.get("inventory", [])

    if not inv_items:
        inv_status = "empty"
        inv_score = 0
        inv_color = "slate"
        inv_label = "No Data"
        low_stock_count = 0
        out_of_stock_count = 0
    else:
        low_stock_count = sum(1 for item in inv_items if item.get("status") == "Low Stock")
        out_of_stock_count = sum(1 for item in inv_items if item.get("status") == "Out of Stock")

        weighted_sum = 0.0
        total_weight = 0.0
        total_dio = 0.0
        for item in inv_items:
            sold = max(0, int(item.get("sold") or 0))
            rem = max(0, int(item.get("remaining") or 0))
            st_rate = float(item.get("sell_through_rate") or 0.0)
            dio = float(item.get("dio") or 0.0)
            item_status = item.get("status") or "In Stock"

            if item_status == "Out of Stock" or rem <= 0:
                cat_score = 10.0
            elif item_status == "Low Stock":
                rem_ratio = min(1.0, rem / 50.0)
                dio_ratio = min(1.0, dio / 10.0) if dio > 0 else rem_ratio
                cat_score = 35.0 + 37.0 * min(rem_ratio, dio_ratio)
            else:
                if dio <= 0:
                    dio_score = 72.0
                elif dio < 15.0:
                    dio_score = 72.0 + (dio / 15.0) * 23.0
                elif dio <= 60.0:
                    dio_score = 98.0
                elif dio <= 180.0:
                    dio_score = 98.0 - ((dio - 60.0) / 120.0) * 22.0
                else:
                    dio_score = max(64.0, 76.0 - min(12.0, (dio - 180.0) / 300.0))

                st_score = max(55.0, 100.0 - abs(st_rate - 55.0) * 0.75)
                cat_score = 0.65 * dio_score + 0.35 * st_score

            weight = max(1.0, float(sold + rem))
            weighted_sum += cat_score * weight
            total_weight += weight
            total_dio += dio

        raw_score = int(round(weighted_sum / total_weight)) if total_weight > 0 else 0
        avg_dio = total_dio / len(inv_items)

        if out_of_stock_count > 0:
            inv_status = "critical"
            inv_score = max(15, min(64, raw_score))
            inv_color = "rose"
            noun = "Category" if out_of_stock_count == 1 else "Categories"
            inv_label = f"{out_of_stock_count} {noun} Out of Stock"
        elif low_stock_count > 0:
            inv_status = "warning"
            inv_score = max(40, min(82, raw_score))
            inv_color = "amber"
            noun = "Category" if low_stock_count == 1 else "Categories"
            inv_label = f"{low_stock_count} {noun} Low Stock"
        else:
            inv_score = max(30, min(100, raw_score))
            if inv_score >= 88:
                inv_status = "optimal"
                inv_color = "emerald"
                inv_label = "Optimal Levels"
            elif inv_score >= 74:
                inv_status = "healthy"
                inv_color = "emerald"
                inv_label = "Monitor Buffer" if avg_dio < 15.0 else "Balanced Stock"
            else:
                inv_status = "overstocked"
                inv_color = "amber"
                inv_label = "Excess Stock"

    # 3. Category Distribution for Donut Chart
    cat_sales = aggregate_category_totals(db, tx_filter)

    palette = ["#3B82F6", "#10B981", "#8B5CF6", "#F59E0B", "#EC4899", "#6366F1", "#14B8A6"]
    category_distribution = []

    for idx, (cat_name, rev) in enumerate(cat_sales):
        pct = round((rev / total_rev) * 100, 1) if total_rev > 0 else 0.0
        category_distribution.append({
            "name": cat_name,
            "value": round(rev, 2),
            "percentage": pct,
            "color": palette[idx % len(palette)]
        })

    return {
        "target_scorecard": {
            "target": monthly_target,
            "actual": round(total_rev, 2),
            "percentage": target_pct,
            "status": target_status,
            "color": target_color
        },
        "inventory_scorecard": {
            "score": inv_score,
            "label": inv_label,
            "status": inv_status,
            "color": inv_color,
            "low_stock_count": low_stock_count,
            "out_of_stock_count": out_of_stock_count
        },
        "category_distribution": category_distribution
    }

# -------------------------------------------------------------
# 6. BUSINESS STORE & PAYMENT INTEGRATIONS
# -------------------------------------------------------------
_SENSITIVE_CONFIG_KEYS = ("api_key", "secret_key", "access_token", "webhook_secret", "application_id")


def _get_integration_fernet() -> Fernet:
    key_source = os.getenv("INTEGRATION_ENCRYPTION_KEY") or SECRET_KEY
    derived = base64.urlsafe_b64encode(hashlib.sha256(key_source.encode("utf-8")).digest())
    return Fernet(derived)


def _mask_secret(raw_val: str) -> str:
    s = str(raw_val or "").strip()
    if len(s) <= 8:
        return "••••"
    return f"{s[:4]}••••{s[-4:]}"


def _encrypt_integration_config(raw_config: Dict[str, Any]) -> Dict[str, Any]:
    """Encrypts sensitive API keys with Fernet at rest and stores masked display variants."""
    fernet = _get_integration_fernet()
    stored: Dict[str, Any] = {}
    for k, v in (raw_config or {}).items():
        if k.endswith("_enc") or k.endswith("_masked"):
            continue
        if k in _SENSITIVE_CONFIG_KEYS:
            sv = str(v or "").strip()
            if sv:
                stored[f"{k}_enc"] = fernet.encrypt(sv.encode("utf-8")).decode("utf-8")
                stored[f"{k}_masked"] = _mask_secret(sv)
        else:
            stored[k] = v
    return stored


def _decrypt_integration_config(stored_config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Decrypts stored credentials for server-side API sync, with legacy plaintext fallback."""
    if not isinstance(stored_config, dict):
        return {}
    fernet = _get_integration_fernet()
    resolved: Dict[str, Any] = {}
    for k, v in stored_config.items():
        if k.endswith("_enc") and isinstance(v, str):
            base_k = k[:-4]
            try:
                resolved[base_k] = fernet.decrypt(v.encode("utf-8")).decode("utf-8")
            except InvalidToken:
                pass
        elif not k.endswith("_masked"):
            resolved.setdefault(k, v)
    return resolved


def _sanitize_public_config(stored_config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Removes encrypted blobs and any legacy raw secrets from API responses."""
    if not isinstance(stored_config, dict):
        return {}
    public: Dict[str, Any] = {}
    for k, v in stored_config.items():
        if k.endswith("_enc"):
            continue
        if k in _SENSITIVE_CONFIG_KEYS:
            if f"{k}_masked" not in stored_config and v:
                public[f"{k}_masked"] = _mask_secret(str(v))
            continue
        public[k] = v
    return public


def _validate_shopify_domain(raw_domain: str) -> str:
    domain = re.sub(r"^https?://", "", str(raw_domain or "").strip(), flags=re.IGNORECASE)
    domain = domain.split("/")[0].split("?")[0].strip().lower()
    if not domain or "@" in domain or ":" in domain or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", domain):
        raise HTTPException(status_code=400, detail="Invalid Shopify store domain. Use e.g. my-store.myshopify.com.")
    if domain in {"localhost", "localhost.localdomain"} or domain.endswith((".local", ".internal", ".localhost")):
        raise HTTPException(status_code=400, detail="Local or internal hosts are not allowed for store domains.")
    try:
        ip_obj = ipaddress.ip_address(domain)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
            raise HTTPException(status_code=400, detail="Private or loopback IP addresses are not allowed.")
    except ValueError:
        pass
    return domain


def _iso_date_prefix(raw_ts: Optional[str]) -> str:
    if raw_ts:
        s = str(raw_ts).strip()
        if len(s) >= 10 and s[4] == "-" and s[7] == "-":
            return s[:10]
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _fetch_shopify_orders(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    domain = _validate_shopify_domain(cfg.get("store_domain", ""))
    token = str(cfg.get("api_key") or cfg.get("access_token") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="Shopify Admin API access token is missing.")
    url = f"https://{domain}/admin/api/2024-10/orders.json"
    try:
        resp = requests.get(
            url,
            headers={"X-Shopify-Access-Token": token, "Accept": "application/json"},
            params={"status": "any", "limit": 50},
            timeout=12,
        )
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach Shopify store '{domain}': {exc}")

    if resp.status_code in (401, 403):
        raise HTTPException(status_code=400, detail="Shopify rejected the API access token (401/403).")
    if resp.status_code == 404:
        raise HTTPException(status_code=400, detail=f"Shopify store endpoint not found for '{domain}'.")
    if not resp.ok:
        raise HTTPException(status_code=502, detail=f"Shopify API returned HTTP {resp.status_code}.")

    orders = resp.json().get("orders", []) if resp.content else []
    normalized: List[Dict[str, Any]] = []
    for order in orders:
        if order.get("cancelled_at") or str(order.get("financial_status", "")).lower() == "voided":
            continue
        amt = float(order.get("total_price") or order.get("subtotal_price") or 0.0)
        if amt <= 0:
            continue
        line_items = order.get("line_items") or []
        first_item = line_items[0] if line_items else {}
        qty_sum = sum(int(li.get("quantity") or 1) for li in line_items) or 1
        cust_obj = order.get("customer") or {}
        cust_name = (
            str(cust_obj.get("id") or "")
            or f"{cust_obj.get('first_name', '')} {cust_obj.get('last_name', '')}".strip()
            or "Shopify Customer"
        )
        normalized.append({
            "external_id": f"shopify:{order.get('id')}",
            "date": _iso_date_prefix(order.get("created_at")),
            "amount": round(amt, 2),
            "category": normalize_category_label(first_item.get("product_type") or "E-Commerce Orders"),
            "product_sku": str(first_item.get("sku") or first_item.get("title") or "SHOPIFY-ORDER")[:64],
            "customer_id": cust_name[:64],
            "units_sold": qty_sum,
            "source": "Shopify Store",
        })
    return normalized


def _fetch_stripe_charges(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    secret_key = str(cfg.get("secret_key") or cfg.get("api_key") or "").strip()
    if not secret_key:
        raise HTTPException(status_code=400, detail="Stripe Secret Key is missing.")
    try:
        resp = requests.get(
            "https://api.stripe.com/v1/charges",
            headers={"Authorization": f"Bearer {secret_key}"},
            params={"limit": 50},
            timeout=12,
        )
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach Stripe API: {exc}")

    if resp.status_code in (401, 403):
        raise HTTPException(status_code=400, detail="Stripe rejected the Secret Key (401/403).")
    if not resp.ok:
        raise HTTPException(status_code=502, detail=f"Stripe API returned HTTP {resp.status_code}.")

    charges = resp.json().get("data", []) if resp.content else []
    normalized: List[Dict[str, Any]] = []
    for ch in charges:
        if not ch.get("paid") or ch.get("status") != "succeeded":
            continue
        net_cents = int(ch.get("amount") or 0) - int(ch.get("amount_refunded") or 0)
        if net_cents <= 0:
            continue
        created_ts = ch.get("created")
        dt_str = (
            datetime.fromtimestamp(int(created_ts), tz=timezone.utc).strftime("%Y-%m-%d")
            if created_ts
            else datetime.now(timezone.utc).strftime("%Y-%m-%d")
        )
        meta = ch.get("metadata") or {}
        normalized.append({
            "external_id": f"stripe:{ch.get('id')}",
            "date": dt_str,
            "amount": round(net_cents / 100.0, 2),
            "category": normalize_category_label(meta.get("category") or "Card Payments"),
            "product_sku": str(meta.get("sku") or ch.get("description") or "STRIPE-CHARGE")[:64],
            "customer_id": str(ch.get("customer") or ch.get("billing_details", {}).get("email") or "Stripe Customer")[:64],
            "units_sold": 1,
            "source": "Stripe Payments",
        })
    return normalized


def _fetch_square_payments(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    token = str(cfg.get("api_key") or cfg.get("application_id") or cfg.get("access_token") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="Square Access Token is missing.")
    params: Dict[str, Any] = {"limit": 50}
    loc_id = str(cfg.get("location_id") or "").strip()
    if loc_id and " " not in loc_id:
        params["location_id"] = loc_id
    try:
        resp = requests.get(
            "https://connect.squareup.com/v2/payments",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            params=params,
            timeout=12,
        )
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach Square API: {exc}")

    if resp.status_code in (401, 403):
        raise HTTPException(status_code=400, detail="Square rejected the Access Token (401/403).")
    if not resp.ok:
        raise HTTPException(status_code=502, detail=f"Square API returned HTTP {resp.status_code}.")

    payments = resp.json().get("payments", []) if resp.content else []
    normalized: List[Dict[str, Any]] = []
    for pay in payments:
        if pay.get("status") != "COMPLETED":
            continue
        amt_cents = int((pay.get("amount_money") or {}).get("amount") or 0)
        if amt_cents <= 0:
            continue
        normalized.append({
            "external_id": f"square:{pay.get('id')}",
            "date": _iso_date_prefix(pay.get("created_at")),
            "amount": round(amt_cents / 100.0, 2),
            "category": normalize_category_label("In-Store POS"),
            "product_sku": str(pay.get("order_id") or "SQUARE-POS")[:64],
            "customer_id": str(pay.get("customer_id") or "POS Walk-in")[:64],
            "units_sold": 1,
            "source": "Square POS",
        })
    return normalized


def _import_external_orders(db: Session, user_id: int, orders: List[Dict[str, Any]]) -> tuple[int, int]:
    """Inserts external platform transactions idempotently using external_id deduplication."""
    if not orders:
        return 0, 0
    existing_raws = (
        db.query(Transaction.raw_data)
        .filter(
            Transaction.user_id == user_id,
            Transaction.file_id.is_(None),
            Transaction.raw_data.isnot(None),
        )
        .all()
    )
    seen_ids = {
        str(r[0].get("external_id"))
        for r in existing_raws
        if isinstance(r[0], dict) and r[0].get("external_id")
    }

    imported = 0
    skipped = 0
    for item in orders:
        ext_id = item["external_id"]
        if ext_id in seen_ids:
            skipped += 1
            continue
        seen_ids.add(ext_id)
        amt = float(item["amount"])
        cost_amt = round(amt * 0.65, 2)
        net_amt = round(amt * 0.15, 2)
        db.add(Transaction(
            user_id=user_id,
            file_id=None,
            date=item["date"],
            amount=amt,
            category=item["category"],
            product_sku=item["product_sku"],
            customer_id=item["customer_id"],
            cost_amount=cost_amt,
            net_profit_amount=net_amt,
            units_sold=item.get("units_sold", 1),
            record_count=1,
            raw_data={
                "source": item["source"],
                "external_id": ext_id,
                "cost": cost_amt,
                "net_profit": net_amt,
            },
        ))
        imported += 1
    return imported, skipped


@router.get("/integrations")
def get_integrations(db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id)):
    settings = db.query(IntegrationSetting).filter(IntegrationSetting.user_id == user_id).all()
    result = {
        "shopify": {"connected": False, "config": {}},
        "stripe": {"connected": False, "config": {}},
        "square": {"connected": False, "config": {}},
    }
    for s in settings:
        if s.platform in result:
            result[s.platform] = {
                "connected": bool(s.is_connected == 1),
                "config": _sanitize_public_config(s.config),
            }
    return result


@router.post("/integrations/connect")
def connect_integration(
    req: IntegrationConfigRequest,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    platform = (req.platform or "").strip().lower()
    if platform not in ("shopify", "stripe", "square"):
        raise HTTPException(status_code=400, detail="Unsupported integration platform.")

    raw_cfg = dict(req.config or {})
    if platform == "shopify":
        raw_cfg["store_domain"] = _validate_shopify_domain(raw_cfg.get("store_domain", ""))

    stored_config = _encrypt_integration_config(raw_cfg)
    setting = db.query(IntegrationSetting).filter(
        IntegrationSetting.user_id == user_id,
        IntegrationSetting.platform == platform,
    ).first()

    if setting:
        setting.is_connected = 1
        setting.config = stored_config
        setting.updated_at = datetime.now(timezone.utc)
    else:
        setting = IntegrationSetting(
            user_id=user_id,
            platform=platform,
            is_connected=1,
            config=stored_config,
        )
        db.add(setting)

    platform_name = platform.capitalize()
    notif = AlertNotification(
        user_id=user_id,
        title=f"{platform_name} Integration Active",
        message=f"{platform_name} credentials encrypted at rest. Channel is ready for live transaction syncing.",
        severity="success",
        metric_type="integration",
        is_read=0,
    )
    db.add(notif)
    db.commit()

    return {
        "status": "success",
        "message": f"{platform_name} channel connected securely!",
        "platform": platform,
        "config": _sanitize_public_config(stored_config),
    }


@router.post("/integrations/disconnect")
def disconnect_integration(
    req: IntegrationDisconnectRequest,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    platform = (req.platform or "").strip().lower()
    setting = db.query(IntegrationSetting).filter(
        IntegrationSetting.user_id == user_id,
        IntegrationSetting.platform == platform,
    ).first()
    if setting:
        setting.is_connected = 0
        db.commit()
    return {"status": "success", "message": f"{platform.capitalize()} disconnected."}


@router.post("/integrations/sync")
def sync_integration(
    req: IntegrationDisconnectRequest,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    platform = (req.platform or "").strip().lower()
    setting = db.query(IntegrationSetting).filter(
        IntegrationSetting.user_id == user_id,
        IntegrationSetting.platform == platform,
        IntegrationSetting.is_connected == 1,
    ).first()
    if not setting:
        raise HTTPException(status_code=400, detail=f"{platform.capitalize()} is not connected. Configure credentials first.")

    decrypted_cfg = _decrypt_integration_config(setting.config)
    if platform == "shopify":
        orders = _fetch_shopify_orders(decrypted_cfg)
    elif platform == "stripe":
        orders = _fetch_stripe_charges(decrypted_cfg)
    elif platform == "square":
        orders = _fetch_square_payments(decrypted_cfg)
    else:
        raise HTTPException(status_code=400, detail="Unsupported integration platform.")

    imported, skipped = _import_external_orders(db, user_id, orders)
    if imported > 0:
        db.add(AlertNotification(
            user_id=user_id,
            title=f"{platform.capitalize()} Sync Completed",
            message=f"Imported {imported} new transaction(s) from {platform.capitalize()} ({skipped} existing skipped).",
            severity="success",
            metric_type="integration",
            is_read=0,
        ))
    db.commit()

    return {
        "status": "success",
        "imported": imported,
        "skipped_duplicates": skipped,
        "message": (
            f"Synced {imported} new transaction(s) from {platform.capitalize()} ({skipped} duplicates skipped)."
            if orders
            else f"Connected to {platform.capitalize()} successfully. No new completed transactions found."
        ),
    }
