# -*- coding: utf-8 -*-
"""能力层 · 计划指标。

把 ad_plan_daily 聚合成计划级诊断指标。这里只做聚合，不做判断，
判断在 tools/rule_engine.py，建议在 capability/bidding.py。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import AdPlan, AdPlanDaily


@dataclass
class PlanMetric:
    plan_id: str
    name: str
    channel: str
    channel_code: str
    status: str
    daily_budget: float
    bid: float
    target_roi: float
    freq: float
    is_protected: bool
    creative_age_days: int
    impressions: int = 0
    clicks: int = 0
    orders: int = 0
    spend: float = 0.0
    revenue: float = 0.0
    days: int = 0
    violations: list[dict] = field(default_factory=list)
    loss_estimate: float = 0.0

    @property
    def roi(self) -> float:
        return self.revenue / self.spend if self.spend else 0.0

    @property
    def cpc(self) -> float:
        return self.spend / self.clicks if self.clicks else 0.0

    @property
    def ctr(self) -> float:
        return self.clicks / self.impressions if self.impressions else 0.0

    @property
    def cvr(self) -> float:
        return self.orders / self.clicks if self.clicks else 0.0

    def as_dict(self) -> dict:
        return {
            "plan_id": self.plan_id,
            "name": self.name,
            "channel": self.channel,
            "channel_code": self.channel_code,
            "status": self.status,
            "daily_budget": round(self.daily_budget, 2),
            "bid": round(self.bid, 4),
            "target_roi": self.target_roi,
            "freq": round(self.freq, 2),
            "is_protected": self.is_protected,
            "creative_age_days": self.creative_age_days,
            "impressions": self.impressions,
            "clicks": self.clicks,
            "orders": self.orders,
            "spend": round(self.spend, 2),
            "revenue": round(self.revenue, 2),
            "roi": round(self.roi, 4),
            "cpc": round(self.cpc, 4),
            "ctr": round(self.ctr, 6),
            "cvr": round(self.cvr, 6),
            "days": self.days,
        }


def load_plan_metrics(
    session: Session,
    shop_id: str,
    start: date,
    end: date,
    freq_override: float | None = None,
) -> list[PlanMetric]:
    plans = session.execute(select(AdPlan).where(AdPlan.shop_id == shop_id)).scalars().all()
    rows = session.execute(
        select(AdPlanDaily).where(AdPlanDaily.stat_date >= start, AdPlanDaily.stat_date <= end)
    ).scalars().all()
    by_plan: dict[str, list[AdPlanDaily]] = {}
    for r in rows:
        by_plan.setdefault(r.plan_id, []).append(r)

    out: list[PlanMetric] = []
    for p in plans:
        m = PlanMetric(
            plan_id=p.plan_id,
            name=p.name,
            channel=p.channel,
            channel_code=p.channel_code,
            status=p.status,
            daily_budget=p.daily_budget,
            bid=p.bid,
            target_roi=p.target_roi,
            freq=p.freq,
            is_protected=bool(p.is_protected),
            creative_age_days=p.creative_age_days,
        )
        daily = by_plan.get(p.plan_id, [])
        m.days = len(daily)
        for d in daily:
            m.impressions += d.impressions
            m.clicks += d.clicks
            m.orders += d.orders
            m.spend += d.spend
            m.revenue += d.revenue
        if freq_override is not None:
            m.freq = freq_override
        out.append(m)
    out.sort(key=lambda x: -x.spend)
    return out
