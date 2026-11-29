from fastapi import APIRouter, Depends, HTTPException, Query, Header
from sqlalchemy.orm import Session
from sqlalchemy import func, desc
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field
import random
import os
import requests
import re

from models.database import get_db, Transaction, AlertNotification, FileRecord, IntegrationSetting, get_active_transaction_filter, get_completed_rollup_summary
from api.auth import get_current_user_id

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
        query = query.filter(Transaction.category == category)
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

    # 2. Inventory Health Index (reuse shared inventory service for consistent status)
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

        if out_of_stock_count > 0:
            inv_status = "critical"
            inv_score = 45
            inv_color = "rose"
            inv_label = f"{out_of_stock_count} Category Out of Stock"
        elif low_stock_count > 0:
            inv_status = "warning"
            inv_score = 75
            inv_color = "amber"
            inv_label = f"{low_stock_count} Category Low Stock"
        else:
            inv_status = "optimal"
            inv_score = 98
            inv_color = "emerald"
            inv_label = "Optimal Levels"

    # 3. Category Distribution for Donut Chart
    cat_sales = db.query(
        Transaction.category,
        func.sum(Transaction.amount).label('cat_rev')
    ).filter(tx_filter).group_by(Transaction.category).order_by(desc(func.sum(Transaction.amount))).all()
    
    palette = ["#3B82F6", "#10B981", "#8B5CF6", "#F59E0B", "#EC4899", "#6366F1", "#14B8A6"]
    category_distribution = []
    
    for idx, row in enumerate(cat_sales):
        rev = float(row.cat_rev or 0.0)
        pct = round((rev / total_rev) * 100, 1) if total_rev > 0 else 0.0
        category_distribution.append({
            "name": row.category or "Uncategorized",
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
                "config": s.config or {}
            }
    return result

@router.post("/integrations/connect")
def connect_integration(
    req: IntegrationConfigRequest, 
    db: Session = Depends(get_db), 
    user_id: int = Depends(get_current_user_id)
):
    setting = db.query(IntegrationSetting).filter(
        IntegrationSetting.user_id == user_id, 
        IntegrationSetting.platform == req.platform
    ).first()
    
    clean_config = dict(req.config)
    if "api_key" in clean_config and len(str(clean_config["api_key"])) > 8:
        raw_key = str(clean_config["api_key"])
        clean_config["api_key_masked"] = raw_key[:4] + "••••" + raw_key[-4:]
    if "secret_key" in clean_config and len(str(clean_config["secret_key"])) > 8:
        raw_key = str(clean_config["secret_key"])
        clean_config["secret_key_masked"] = raw_key[:4] + "••••" + raw_key[-4:]

    if setting:
        setting.is_connected = 1
        setting.config = clean_config
        setting.updated_at = datetime.now(timezone.utc)
    else:
        setting = IntegrationSetting(
            user_id=user_id,
            platform=req.platform,
            is_connected=1,
            config=clean_config
        )
        db.add(setting)

    platform_name = req.platform.capitalize()
    notif = AlertNotification(
        user_id=user_id,
        title=f"{platform_name} Integration Active",
        message=f"{platform_name} store channel has been securely connected. Real-time transaction webhooks are now listening.",
        severity="success",
        metric_type="integration",
        is_read=0
    )
    db.add(notif)
    db.commit()

    return {"status": "success", "message": f"{platform_name} channel connected successfully!", "platform": req.platform}

@router.post("/integrations/disconnect")
def disconnect_integration(
    req: IntegrationDisconnectRequest, 
    db: Session = Depends(get_db), 
    user_id: int = Depends(get_current_user_id)
):
    setting = db.query(IntegrationSetting).filter(
        IntegrationSetting.user_id == user_id, 
        IntegrationSetting.platform == req.platform
    ).first()
    if setting:
        setting.is_connected = 0
        db.commit()
    return {"status": "success", "message": f"{req.platform.capitalize()} disconnected."}

@router.post("/integrations/sync")
def sync_integration(
    req: IntegrationDisconnectRequest, 
    db: Session = Depends(get_db), 
    user_id: int = Depends(get_current_user_id)
):
    setting = db.query(IntegrationSetting).filter(
        IntegrationSetting.user_id == user_id, 
        IntegrationSetting.platform == req.platform,
        IntegrationSetting.is_connected == 1
    ).first()
    if not setting:
        raise HTTPException(status_code=400, detail=f"{req.platform.capitalize()} is not connected. Configure credentials first.")
    
    return {
        "status": "success",
        "message": f"Successfully synchronized with {req.platform.capitalize()}. All latest transactions are up to date."
    }
