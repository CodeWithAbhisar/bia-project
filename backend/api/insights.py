from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from sqlalchemy import func
import pandas as pd
import traceback

from models.database import get_db, Transaction, get_active_transaction_filter, get_completed_rollup_summary
from api.auth import get_current_user_id

router = APIRouter()

@router.get("/api/insights")
def get_insights(db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id)):
    try:
        tx_filter = get_active_transaction_filter(db, user_id)

        daily_sales = db.query(
            Transaction.date,
            func.sum(Transaction.amount).label('daily_revenue')
        ).filter(tx_filter).group_by(Transaction.date).order_by(Transaction.date).all()

        if not daily_sales:
            return {"insights": [{"title": "No Data", "description": "Upload data to see insights.", "type": "info"}]}
        
        cat_sales = db.query(
            Transaction.category,
            func.sum(Transaction.amount).label('cat_revenue')
        ).filter(tx_filter).group_by(Transaction.category).order_by(func.sum(Transaction.amount).desc()).all()
        
        product_sales = db.query(
            Transaction.product_sku,
            func.sum(Transaction.amount).label('prod_revenue'),
            func.sum(func.coalesce(Transaction.record_count, 1)).label('prod_sold')
        ).filter(tx_filter).group_by(Transaction.product_sku).order_by(func.sum(Transaction.amount).desc()).limit(1).all()
        
        customer_sales = db.query(
            Transaction.customer_id,
            func.sum(Transaction.amount).label('cust_revenue'),
            func.sum(func.coalesce(Transaction.record_count, 1)).label('cust_orders')
        ).filter(tx_filter, Transaction.customer_id != "BATCH").group_by(Transaction.customer_id).order_by(func.sum(Transaction.amount).desc()).limit(1).all()

        rollup_info = get_completed_rollup_summary(db, user_id)
        
        df = pd.DataFrame([(row.date, row.daily_revenue) for row in daily_sales], columns=['date', 'revenue'])
        avg_revenue = df['revenue'].mean()
        std_dev = df['revenue'].std() if len(df) > 1 else 0
        
        insights = []
        
        if cat_sales:
            top_category = cat_sales[0]
            insights.append({
                "title": "Top Performing Category",
                "description": f"'{top_category.category}' is driving the most revenue at ${top_category.cat_revenue:,.2f}.",
                "type": "success"
            })
            
            if len(cat_sales) > 1:
                bottom_cat = cat_sales[-1]
                insights.append({
                    "title": "Underperforming Category",
                    "description": f"'{bottom_cat.category}' is your lowest earner (${bottom_cat.cat_revenue:,.2f}). Consider a promotional push or discounting.",
                    "type": "alert"
                })
        
        top_sku_val = None
        top_sku_rev = 0.0
        top_sku_sold = 0
        if product_sales:
            top_product = product_sales[0]
            top_sku_val = top_product.product_sku
            top_sku_rev = float(top_product.prod_revenue or 0.0)
            top_sku_sold = int(top_product.prod_sold or 0)
        if rollup_info and float(rollup_info.get("top_sku_rev") or 0.0) >= top_sku_rev:
            top_sku_val = rollup_info.get("top_sku")
            top_sku_rev = float(rollup_info.get("top_sku_rev") or 0.0)
            top_sku_sold = int(rollup_info.get("top_sku_orders") or 0)
        if top_sku_val and str(top_sku_val).lower() != 'unknown':
            insights.append({
                "title": "Bestselling SKU Identified",
                "description": f"Product '{top_sku_val}' generated ${top_sku_rev:,.2f} across {top_sku_sold:,} orders.",
                "type": "success"
            })
        
        vip_id = None
        vip_rev = 0.0
        vip_orders = 0
        if customer_sales:
            vip = customer_sales[0]
            vip_id = vip.customer_id
            vip_rev = float(vip.cust_revenue or 0.0)
            vip_orders = int(vip.cust_orders or 0)
        if rollup_info and float(rollup_info.get("top_customer_rev") or 0.0) >= vip_rev:
            vip_id = rollup_info.get("top_customer")
            vip_rev = float(rollup_info.get("top_customer_rev") or 0.0)
            vip_orders = int(rollup_info.get("top_customer_orders") or 0)
        if vip_id and str(vip_id) not in ('1', 'BATCH'):
            total_rev = sum(c.cat_revenue for c in cat_sales) if cat_sales else 0.0
            pct = (vip_rev / total_rev) * 100 if total_rev > 0 else 0
            insights.append({
                "title": "VIP Customer Detected",
                "description": f"Customer ID #{vip_id} spent ${vip_rev:,.2f} over {vip_orders:,} orders (representing {pct:.1f}% of total revenue).",
                "type": "info"
            })
            
        anomalies = df[df['revenue'] > (avg_revenue + (std_dev * 1.5))]
        if not anomalies.empty:
            best_day = anomalies.iloc[0]
            insights.append({
                "title": "Unusual Sales Spike",
                "description": f"Extremely high volume on {best_day['date']}: ${best_day['revenue']:,.2f} (Your average is ${avg_revenue:,.2f}). Check marketing channels on this day.",
                "type": "success"
            })
        
        volatility = "highly volatile" if std_dev > (avg_revenue * 0.5) else "stable"
        insights.append({
            "title": "Revenue Stability",
            "description": f"Your business averages ${avg_revenue:,.2f} per active day. Your daily sales are generally {volatility}.",
            "type": "info"
        })
        
        return {"insights": insights}
    except Exception:
        traceback.print_exc()
        return {"insights": []}