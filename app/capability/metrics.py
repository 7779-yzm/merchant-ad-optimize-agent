# -*- coding: utf-8 -*-
"""能力层 · 指标口径。

这一层是纯算法，不调用模型。所有下游（归因、投放、评测）都只消费这里的口径，
保证「同一个数在不同模块里是同一个数」。

口径定义（可在 /api/meta/dictionary 查看）：
    GMV      = 支付成功订单数 × 客单价
    客单价   = GMV ÷ 支付成功订单数
    点击率   = 有商品页浏览的会话数 ÷ 会话数
    转化率   = 支付成功订单数 ÷ 有商品页浏览的会话数
    复购率   = 复购订单数 ÷ 支付成功订单数
恒等式：GMV ≡ 会话数 × 点击率 × 转化率 × 客单价
四项相乘严格等于 GMV，因此归因可以对账；复购率不参与乘法，避免重复计算。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import AdPlan, AdPlanDaily, CompetitorSnapshot, Shop, ShopDailyMetric, StructureSnapshot

CUR_DAYS = 7


def shift_year(d: date, years: int = -1) -> date:
    """安全的跨年偏移（处理 2 月 29 日）。"""
    try:
        return d.replace(year=d.year + years)
    except ValueError:
        return d.replace(year=d.year + years, day=28)


@dataclass
class Window:
    """一个统计窗口内的汇总指标。"""

    label: str
    start: date
    end: date
    days: int = 0
    sessions: int = 0
    pv_sessions: int = 0
    orders: int = 0
    paid_orders: int = 0
    repeat_orders: int = 0
    units: int = 0
    gmv: float = 0.0
    ad_clicks: int = 0
    ad_orders: int = 0
    ad_spend: float = 0.0
    ad_gmv: float = 0.0

    @property
    def ctr(self) -> float:
        return self.pv_sessions / self.sessions if self.sessions else 0.0

    @property
    def cvr(self) -> float:
        return self.paid_orders / self.pv_sessions if self.pv_sessions else 0.0

    @property
    def aov(self) -> float:
        return self.gmv / self.paid_orders if self.paid_orders else 0.0

    @property
    def repeat_rate(self) -> float:
        return self.repeat_orders / self.paid_orders if self.paid_orders else 0.0

    @property
    def pay_rate(self) -> float:
        return self.paid_orders / self.orders if self.orders else 0.0

    @property
    def ad_roi(self) -> float:
        return self.ad_gmv / self.ad_spend if self.ad_spend else 0.0

    def factors(self) -> dict[str, float]:
        return {
            "sessions": float(self.sessions),
            "ctr": self.ctr,
            "cvr": self.cvr,
            "aov": self.aov,
        }

    def as_dict(self) -> dict:
        return {
            "label": self.label,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "days": self.days,
            "sessions": self.sessions,
            "pv_sessions": self.pv_sessions,
            "orders": self.orders,
            "paid_orders": self.paid_orders,
            "repeat_orders": self.repeat_orders,
            "units": self.units,
            "gmv": round(self.gmv, 2),
            "ctr": round(self.ctr, 6),
            "cvr": round(self.cvr, 6),
            "aov": round(self.aov, 2),
            "repeat_rate": round(self.repeat_rate, 6),
            "pay_rate": round(self.pay_rate, 6),
            "ad_clicks": self.ad_clicks,
            "ad_orders": self.ad_orders,
            "ad_spend": round(self.ad_spend, 2),
            "ad_gmv": round(self.ad_gmv, 2),
            "ad_roi": round(self.ad_roi, 4),
        }


def resolve_periods(session: Session, shop_id: str | None = None) -> dict[str, tuple[date, date]]:
    """根据库中最新数据日期，推出本期 / 上期 / 去年同期三个窗口。

    不写死日期，换一份数据集也能直接跑。
    上期数据缺失时返回的长度为 0，调用方按「数据不足」降级。
    """
    stmt = select(func.max(ShopDailyMetric.stat_date))
    if shop_id:
        stmt = stmt.where(ShopDailyMetric.shop_id == shop_id)
    latest = session.execute(stmt).scalar_one_or_none()
    if latest is None:
        raise ValueError("经营数据为空，请先执行 python -m app.pipeline.bootstrap")
    if isinstance(latest, str):
        latest = date.fromisoformat(latest)
    cur_end = latest
    cur_start = cur_end - timedelta(days=CUR_DAYS - 1)
    prev_end = cur_start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=CUR_DAYS - 1)
    yoy_end = shift_year(cur_end)
    yoy_start = shift_year(cur_start)
    return {"cur": (cur_start, cur_end), "prev": (prev_start, prev_end), "yoy": (yoy_start, yoy_end)}


def load_window(session: Session, shop_id: str, start: date, end: date, label: str) -> Window:
    rows = session.execute(
        select(ShopDailyMetric).where(
            ShopDailyMetric.shop_id == shop_id,
            ShopDailyMetric.stat_date >= start,
            ShopDailyMetric.stat_date <= end,
        )
    ).scalars().all()
    w = Window(label=label, start=start, end=end, days=len(rows))
    for r in rows:
        w.sessions += r.sessions
        w.pv_sessions += r.product_views
        w.orders += r.orders
        w.paid_orders += r.paid_orders
        w.repeat_orders += r.repeat_orders
        w.units += r.units
        w.gmv += r.gmv
        w.ad_clicks += r.ad_clicks
        w.ad_orders += r.ad_orders
        w.ad_spend += r.ad_spend
        w.ad_gmv += r.ad_gmv
    # 广告消耗与广告成交以计划日报为准（店铺日报里的广告字段只在部分站点回填），
    # 避免两处口径打架导致「有消耗但 ROI 显示 0」。
    ad = session.execute(
        select(
            func.coalesce(func.sum(AdPlanDaily.spend), 0.0),
            func.coalesce(func.sum(AdPlanDaily.revenue), 0.0),
            func.coalesce(func.sum(AdPlanDaily.clicks), 0),
            func.coalesce(func.sum(AdPlanDaily.orders), 0),
        )
        .join(AdPlan, AdPlan.plan_id == AdPlanDaily.plan_id)
        .where(AdPlan.shop_id == shop_id, AdPlanDaily.stat_date.between(start, end))
    ).first()
    if ad and ad[0]:
        w.ad_spend, w.ad_gmv, w.ad_clicks, w.ad_orders = float(ad[0]), float(ad[1]), int(ad[2]), int(ad[3])
    return w


def build_windows(session: Session, shop_id: str) -> dict[str, Window]:
    periods = resolve_periods(session, shop_id)
    labels = {"cur": "本期", "prev": "上期", "yoy": "去年同期"}
    out = {}
    for key, (s, e) in periods.items():
        out[key] = load_window(session, shop_id, s, e, labels[key])
    return out


def funnel(w: Window) -> list[dict]:
    """会话级漏斗，每一层都来自可复算的数据。"""
    stages = [
        ("曝光会话", w.sessions, "会话数（曝光代理指标）"),
        ("商品页浏览", w.pv_sessions, "有商品详情页浏览行为的会话"),
        ("下单", w.orders, "提交订单的发票数"),
        ("支付成功", w.paid_orders, "剔除取消单后的有效订单"),
        ("复购订单", w.repeat_orders, "同一客户历史有成交的订单"),
    ]
    out = []
    prev_count = None
    for name, count, note in stages:
        rate = (count / prev_count) if prev_count else None
        out.append(
            {
                "stage": name,
                "count": count,
                "note": note,
                "rate": round(rate, 6) if rate is not None else None,
                "drop": round((prev_count - count) / prev_count, 6) if prev_count else None,
            }
        )
        prev_count = count
    return out


def structure_dims(session: Session, shop_id: str) -> list[dict]:
    """四结构对比：商品 / 价格带 / 客群 / 订单规模。全部来自真实交易聚合。"""
    rows = session.execute(
        select(StructureSnapshot).where(StructureSnapshot.shop_id == shop_id)
    ).scalars().all()
    dims: dict[str, dict] = {}
    dim_titles = {
        "product": "商品结构",
        "price_band": "价格带结构",
        "audience": "客群结构",
        "order_size": "订单规模结构",
    }
    for r in rows:
        d = dims.setdefault(
            r.dim,
            {"dim": r.dim, "title": dim_titles.get(r.dim, r.dim), "buckets": {}},
        )
        b = d["buckets"].setdefault(r.bucket, {"bucket": r.bucket, "cur": 0.0, "prev": 0.0, "cur_gmv": 0.0, "prev_gmv": 0.0})
        b[r.period] = round(r.share, 6)
        b[f"{r.period}_gmv"] = round(r.gmv, 2)
    out = []
    for d in dims.values():
        buckets = []
        for b in d["buckets"].values():
            delta = b["cur"] - b["prev"]
            buckets.append(
                {
                    "bucket": b["bucket"],
                    "cur": b["cur"],
                    "prev": b["prev"],
                    "delta": round(delta, 6),
                    "cur_gmv": b["cur_gmv"],
                    "prev_gmv": b["prev_gmv"],
                    "gmv_delta": round(b["cur_gmv"] - b["prev_gmv"], 2),
                }
            )
        buckets.sort(key=lambda x: -x["cur"])
        out.append({"dim": d["dim"], "title": d["title"], "buckets": buckets})
    out.sort(key=lambda x: ["product", "price_band", "audience", "order_size"].index(x["dim"]))
    return out


def competitor_compare(session: Session, shop_id: str) -> dict:
    """同类站点份额对比（同源数据集的站点切片，用于剥离行业因素）。"""
    rows = session.execute(
        select(CompetitorSnapshot).where(CompetitorSnapshot.shop_id == shop_id)
    ).scalars().all()
    peers: dict[str, dict] = {}
    for r in rows:
        p = peers.setdefault(r.peer, {"peer": r.peer, "is_self": bool(r.is_self), "cur": 0.0, "prev": 0.0, "cur_gmv": 0.0, "prev_gmv": 0.0})
        p[f"{r.period}_gmv"] = round(r.gmv, 2)
        p[r.period] = round(r.share, 6)
    items = []
    for p in peers.values():
        growth = (p["cur_gmv"] / p["prev_gmv"] - 1) if p["prev_gmv"] else 0.0
        items.append(
            {
                "peer": p["peer"],
                "is_self": p["is_self"],
                "share_cur": p["cur"],
                "share_prev": p["prev"],
                "share_delta": round(p["cur"] - p["prev"], 6),
                "gmv_cur": p["cur_gmv"],
                "gmv_prev": p["prev_gmv"],
                "growth": round(growth, 6),
            }
        )
    items.sort(key=lambda x: -x["share_cur"])
    self_item = next((i for i in items if i["is_self"]), None)
    peer_items = [i for i in items if not i["is_self"]]
    market_growth = 0.0
    if peer_items:
        prev_total = sum(i["gmv_prev"] for i in peer_items)
        cur_total = sum(i["gmv_cur"] for i in peer_items)
        market_growth = (cur_total / prev_total - 1) if prev_total else 0.0
    return {
        "self": self_item,
        "peers": peer_items,
        "market_growth": round(market_growth, 6),
        "source": "同类站点切片（同一公开交易数据集的不同站点）",
    }


def shop_overview(session: Session, shop: Shop, windows: dict[str, Window]) -> dict:
    cur, prev = windows["cur"], windows["prev"]
    # 上期基数过低（小站点偶发大单）时不给环比，避免出现 +9755% 这种噪声
    comparable = prev.gmv >= max(500.0, cur.gmv * 0.02)
    gmv_change = (cur.gmv / prev.gmv - 1) if (comparable and prev.gmv) else None
    yoy = windows.get("yoy")
    yoy_change = None
    if yoy and yoy.gmv >= max(500.0, cur.gmv * 0.02):
        yoy_change = cur.gmv / yoy.gmv - 1
    return {
        "shop_id": shop.shop_id,
        "name": shop.name,
        "category": shop.category,
        "site": shop.site_country,
        "currency": shop.currency,
        "gmv": round(cur.gmv, 2),
        "gmv_change": None if gmv_change is None else round(gmv_change, 6),
        "yoy_change": None if yoy_change is None else round(yoy_change, 6),
        "comparable": comparable,
        "ad_roi": round(cur.ad_roi, 4),
        "ad_spend": round(cur.ad_spend, 2),
        "window": {"start": cur.start.isoformat(), "end": cur.end.isoformat(), "days": cur.days},
    }


def daily_series(session: Session, shop_id: str, days: int = 21) -> list[dict]:
    """最近 N 天的日粒度序列，供前端走势图使用（不参与任何业务判定）。"""
    end = session.execute(
        select(func.max(ShopDailyMetric.stat_date)).where(ShopDailyMetric.shop_id == shop_id)
    ).scalar()
    if not end:
        return []
    start = end - timedelta(days=max(1, days) - 1)
    rows = session.execute(
        select(ShopDailyMetric)
        .where(ShopDailyMetric.shop_id == shop_id,
               ShopDailyMetric.stat_date >= start,
               ShopDailyMetric.stat_date <= end)
        .order_by(ShopDailyMetric.stat_date)
    ).scalars().all()
    spend = dict(
        session.execute(
            select(AdPlanDaily.stat_date, func.sum(AdPlanDaily.spend))
            .join(AdPlan, AdPlan.plan_id == AdPlanDaily.plan_id)
            .where(AdPlan.shop_id == shop_id, AdPlanDaily.stat_date.between(start, end))
            .group_by(AdPlanDaily.stat_date)
        ).all()
    )
    return [
        {
            "date": r.stat_date.isoformat(),
            "gmv": round(r.gmv, 2),
            "orders": r.paid_orders,
            "ad_spend": round(float(spend.get(r.stat_date) or 0.0), 2),
        }
        for r in rows
    ]


def multi_shop_overview(session: Session, shops: Iterable[Shop]) -> list[dict]:
    out = []
    for shop in shops:
        try:
            windows = build_windows(session, shop.shop_id)
            out.append(shop_overview(session, shop, windows))
        except ValueError:
            out.append(
                {
                    "shop_id": shop.shop_id,
                    "name": shop.name,
                    "category": shop.category,
                    "site": shop.site_country,
                    "gmv": 0,
                    "gmv_change": 0,
                    "ad_roi": 0,
                    "ad_spend": 0,
                    "window": None,
                }
            )
    return out
