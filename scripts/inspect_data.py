# -*- coding: utf-8 -*-
"""数据体检：打印各店铺环比/同比、计划经济性，用于校验 ETL 口径。"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import func, select  # noqa: E402

from app.capability import metrics  # noqa: E402
from app.db.base import session_scope  # noqa: E402
from app.db.models import AdPlan, AdPlanDaily, Shop  # noqa: E402


def main() -> None:
    with session_scope() as s:
        shops = s.execute(select(Shop).order_by(Shop.shop_id)).scalars().all()
        for sh in shops:
            w = metrics.build_windows(s, sh.shop_id)
            mom = w["cur"].gmv / w["prev"].gmv - 1 if w["prev"].gmv else 0
            yoy = w["cur"].gmv / w["yoy"].gmv - 1 if w["yoy"].gmv else None
            print(f"{sh.shop_id} {sh.site_country:<16} GMV {w['cur'].gmv:>10,.0f}  环比 {mom:+.1%}  "
                  f"同比 {'n/a' if yoy is None else format(yoy, '+.1%')}  日限额 {sh.daily_budget_cap:,.0f}  "
                  f"会话 {w['cur'].sessions:,}  单量 {w['cur'].paid_orders:,}")
            start = date.fromisoformat(sh.shop_id and w["cur"].start.isoformat())
            plans = s.execute(select(AdPlan).where(AdPlan.shop_id == sh.shop_id)).scalars().all()
            for p in plans:
                spend, rev = s.execute(
                    select(func.sum(AdPlanDaily.spend), func.sum(AdPlanDaily.revenue)).where(
                        AdPlanDaily.plan_id == p.plan_id, AdPlanDaily.stat_date >= start)
                ).first()
                roi = (rev or 0) / (spend or 1)
                print(f"    {p.plan_id} {p.name:<12} 出价 {p.bid:.2f}  预算 {p.daily_budget:>7,.0f}  "
                      f"7日消耗 {spend or 0:>9,.0f}  ROI {roi:5.2f}  频次 {p.freq}")
            print()


if __name__ == "__main__":
    main()
