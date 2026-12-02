from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from sqlalchemy import func
import traceback

from models.database import get_db, Transaction, get_active_transaction_filter, normalize_category_label
from api.auth import get_current_user_id

router = APIRouter()


@router.get("/api/inventory")
def get_inventory(db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id)):
    try:
        tx_filter = get_active_transaction_filter(db, user_id)

        # Aggregate everything in 1 SQL GROUP BY query (<50ms on compact rollups)
        sales_by_category = db.query(
            Transaction.category,
            func.sum(func.coalesce(Transaction.record_count, 1)).label('sold_count'),
            func.sum(Transaction.amount).label('total_rev'),
            func.sum(Transaction.units_sold).label('real_sold'),
            func.count(Transaction.units_sold).label('has_sold_count'),
            func.count(Transaction.stock_remaining).label('has_rem_count'),
        ).filter(tx_filter).group_by(Transaction.category).all()

        if not sales_by_category:
            return {
                "inventory": [],
                "metrics": {
                    "total_stock_value": 0.0,
                    "stock_turnover_ratio": 0.0,
                    "stockout_rate": 0.0,
                    "carrying_cost": 0.0
                }
            }

        inventory_list = []
        total_stock_value = 0.0
        total_units_sold = 0
        total_inventory_items = 0

        category_stats = {}
        needs_legacy_raw_scan = True
        any_scalar_inventory = False
        has_any_remaining_col = False

        for row in sales_by_category:
            has_scalar_sold = (row.has_sold_count or 0) > 0
            has_scalar_rem = (row.has_rem_count or 0) > 0
            if has_scalar_sold or has_scalar_rem:
                any_scalar_inventory = True
            if has_scalar_rem:
                has_any_remaining_col = True

            category_stats[row.category] = {
                'sold_count': int(row.sold_count or 0),
                'total_rev': float(row.total_rev or 0.0),
                'real_sold': int(row.real_sold or 0) if has_scalar_sold else 0,
                'real_remaining': 0,
                'has_real_sold': has_scalar_sold,
                'has_real_remaining': has_scalar_rem,
                'latest_date': None,
            }

        # Fetch latest stock_remaining per category via Top-N heapsort (LIMIT 1 per category) to avoid 1M-row disk sorts
        if has_any_remaining_col:
            for cat_key in list(category_stats.keys())[:100]:
                latest_row = (
                    db.query(Transaction.stock_remaining, Transaction.date)
                    .filter(
                        tx_filter,
                        Transaction.category == cat_key,
                        Transaction.stock_remaining.isnot(None),
                    )
                    .order_by(Transaction.date.desc(), Transaction.id.desc())
                    .limit(1)
                    .first()
                )
                if latest_row is not None and latest_row[0] is not None:
                    category_stats[cat_key]['real_remaining'] = max(0, int(latest_row[0]))
                    category_stats[cat_key]['latest_date'] = latest_row[1]

        if any_scalar_inventory:
            needs_legacy_raw_scan = False
        else:
            first_tx = db.query(Transaction.raw_data).filter(
                tx_filter,
                Transaction.raw_data.isnot(None),
            ).first()
            first_raw = first_tx[0] if first_tx and isinstance(first_tx[0], dict) else {}
            needs_legacy_raw_scan = ("sold" in first_raw) or ("remaining" in first_raw)

        if needs_legacy_raw_scan:
            raw_txs = (
                db.query(Transaction.category, Transaction.date, Transaction.raw_data)
                .filter(tx_filter, Transaction.raw_data.isnot(None))
                .execution_options(stream_results=True)
                .yield_per(2000)
            )
            for cat, tx_date, raw_json in raw_txs:
                if isinstance(raw_json, dict) and cat in category_stats:
                    if raw_json.get('sold') is not None:
                        try:
                            sold_qty = int(float(raw_json['sold']))
                            category_stats[cat]['has_real_sold'] = True
                            category_stats[cat]['real_sold'] += max(0, sold_qty)
                        except (ValueError, TypeError):
                            pass
                    if raw_json.get('remaining') is not None:
                        try:
                            rem_qty = int(float(raw_json['remaining']))
                            category_stats[cat]['has_real_remaining'] = True
                            if category_stats[cat]['latest_date'] is None or str(tx_date) >= str(category_stats[cat]['latest_date']):
                                category_stats[cat]['real_remaining'] = max(0, rem_qty)
                                category_stats[cat]['latest_date'] = tx_date
                        except (ValueError, TypeError):
                            pass

        # Merge legacy case/whitespace duplicate categories cleanly after SQL lookups
        merged_stats = {}
        for raw_cat, stats in category_stats.items():
            label = normalize_category_label(raw_cat, fallback="Uncategorized")
            key = label.lower()
            if key not in merged_stats:
                merged_stats[key] = dict(stats, display_name=label)
            else:
                tgt = merged_stats[key]
                tgt['sold_count'] += stats['sold_count']
                tgt['total_rev'] += stats['total_rev']
                tgt['real_sold'] += stats['real_sold']
                tgt['has_real_sold'] = tgt['has_real_sold'] or stats['has_real_sold']
                if stats['has_real_remaining']:
                    if not tgt['has_real_remaining'] or (
                        stats['latest_date'] is not None
                        and (tgt['latest_date'] is None or str(stats['latest_date']) >= str(tgt['latest_date']))
                    ):
                        tgt['real_remaining'] = stats['real_remaining']
                        tgt['latest_date'] = stats['latest_date']
                    tgt['has_real_remaining'] = True
                if tgt['display_name'] == tgt['display_name'].lower() and label != label.lower():
                    tgt['display_name'] = label

        for stats in merged_stats.values():
            cat = stats['display_name']

            sold = stats['real_sold'] if stats['has_real_sold'] else stats['sold_count']
            if stats['has_real_remaining']:
                stock_remaining = stats['real_remaining']
                starting_stock = sold + stock_remaining
            else:
                starting_stock = max(500, int(sold * 1.25)) if sold > 0 else 500
                stock_remaining = max(0, starting_stock - sold)

            total_units_sold += sold
            total_inventory_items += stock_remaining

            avg_price = (stats['total_rev'] / sold) if sold > 0 else 0.0
            category_stock_val = stock_remaining * avg_price
            total_stock_value += category_stock_val

            sell_through_rate = round((sold / starting_stock) * 100, 1) if starting_stock > 0 else 0.0
            dio = round((stock_remaining / (sold / 30)), 1) if sold > 0 else 0

            if stock_remaining <= 0:
                status = "Out of Stock"
            elif stock_remaining < 50 or (stats['has_real_remaining'] and sold > 0 and 0 < dio < 7):
                status = "Low Stock"
            else:
                status = "In Stock"

            inventory_list.append({
                "category": cat or "Uncategorized",
                "sold": sold,
                "remaining": stock_remaining,
                "stock_value": round(category_stock_val, 2),
                "sell_through_rate": sell_through_rate,
                "dio": dio,
                "status": status
            })

        stockout_rate = round(sum(1 for item in inventory_list if item['status'] == 'Out of Stock') / len(inventory_list) * 100, 1) if inventory_list else 0.0
        stock_turnover_ratio = round(total_units_sold / total_inventory_items, 2) if total_inventory_items > 0 else 0.0
        carrying_cost = round(total_stock_value * 0.12, 2)

        return {
            "inventory": inventory_list,
            "metrics": {
                "total_stock_value": round(total_stock_value, 2),
                "stock_turnover_ratio": stock_turnover_ratio,
                "stockout_rate": stockout_rate,
                "carrying_cost": carrying_cost
            }
        }
    except Exception:
        traceback.print_exc()
        return {
            "inventory": [],
            "metrics": {
                "total_stock_value": 0.0,
                "stock_turnover_ratio": 0.0,
                "stockout_rate": 0.0,
                "carrying_cost": 0.0
            }
        }
