# -*- coding: utf-8 -*-
"""能力层 · 内容生成。

原则：结构与事实由本模块（确定性）产出，模型只负责把事实润色成人话。
这样即使模型不可用，素材仍然可用，只是措辞朴素——
对应「模型不可用切模板，报告标注规则结论」。
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Product, Shop

CURRENCY = {"GBP": "£", "USD": "$", "CNY": "¥"}


def pick_products(session: Session, shop_id: str, limit: int = 3) -> list[dict]:
    rows = session.execute(
        select(Product).where(Product.shop_id == shop_id).order_by(Product.gmv.desc()).limit(limit)
    ).scalars().all()
    return [
        {
            "stock_code": r.stock_code,
            "description": r.description,
            "category": r.category,
            "price": round(r.price, 2),
            "units": r.units,
            "gmv": round(r.gmv, 2),
        }
        for r in rows
    ]


def build_brief(shop: Shop, issues: list[dict], products: list[dict], structures: list[dict]) -> dict:
    top_issues = [i for i in issues if i["priority"] in ("P0", "P1")][:3]
    audience = next((s for s in structures if s["dim"] == "audience"), None)
    price_band = next((s for s in structures if s["dim"] == "price_band"), None)
    return {
        "objective": "围绕问题清单里可干预的钩子，产出能直接投放的素材",
        "issues": [{"id": i["id"], "title": i["title"], "priority": i["priority"], "hint": i["action_hint"]} for i in top_issues],
        "hero_products": products,
        "audience_structure": audience["buckets"] if audience else [],
        "price_structure": price_band["buckets"] if price_band else [],
        "constraints": ["不得使用极限词", "必须出现真实价格与品类", "一条素材只打一个卖点"],
    }


def build_selling_points(products: list[dict], issues: list[dict]) -> list[dict]:
    """卖点来自真实商品属性 + 问题清单指向的短板，不凭空发挥。"""
    points: list[dict] = []
    if products:
        p0 = products[0]
        points.append(
            {
                "angle": "礼赠场景",
                "text": f"{p0['description']} 属于{p0['category']}，单价 {p0['price']:.2f}，适合做组合礼盒",
                "evidence": f"该商品本期贡献 GMV {p0['gmv']:,.0f}，是店铺第一主推",
            }
        )
    if len(products) > 1:
        p1 = products[1]
        points.append(
            {
                "angle": "价格带承接",
                "text": f"{p1['description']} 单价 {p1['price']:.2f}，可承接价格带下滑带来的流量",
                "evidence": "价格带结构里中价带份额变化最明显，需要补位商品",
            }
        )
    flow = next((i for i in issues if i["track"] in ("funnel", "structure")), None)
    if flow:
        points.append(
            {
                "angle": "转化修复",
                "text": f"主图突出「到手价 + 场景」，直接回应「{flow['title']}」",
                "evidence": flow["detail"][:80],
            }
        )
    return points[:3]


def build_audience_match(structures: list[dict], issues: list[dict]) -> list[dict]:
    audience = next((s for s in structures if s["dim"] == "audience"), None)
    out = []
    if not audience:
        return out
    for b in audience["buckets"][:3]:
        hook = {
            "新客": "首单门槛与赠品，降低试错成本",
            "老客": "复购券 + 熟悉款搭配，缩短决策",
            "批发批量客户": "阶梯价与起订量，突出供货稳定",
        }.get(b["bucket"], "对应人群的专属权益")
        out.append(
            {
                "audience": b["bucket"],
                "share": b["cur"],
                "share_delta": b["delta"],
                "hook": hook,
                "priority": "高" if b["delta"] < -0.02 else "中",
            }
        )
    return out


def build_main_image_copy(shop: Shop, products: list[dict], points: list[dict]) -> list[dict]:
    sym = CURRENCY.get(shop.currency, "£")
    hero = products[0] if products else {"description": "主推款", "price": 0}
    return [
        {
            "version": "A",
            "headline": f"{hero['description']} {sym}{hero['price']:.0f} 起",
            "subline": "礼盒装 · 现货直发",
            "cta": "看同款礼盒",
            "rationale": "价格前置，直接接住比价流量",
        },
        {
            "version": "B",
            "headline": "送礼不踩雷，一套搞定",
            "subline": f"{hero['description']} 组合装",
            "cta": "选场景套装",
            "rationale": "场景前置，提升点击后停留",
        },
        {
            "version": "C",
            "headline": points[0]["angle"] if points else "本期主推",
            "subline": points[0]["text"][:24] if points else "主推款现货",
            "cta": "立即选购",
            "rationale": "卖点前置，配合人群包投放",
        },
    ]


def build_video_script(shop: Shop, products: list[dict], points: list[dict]) -> dict:
    sym = CURRENCY.get(shop.currency, "£")
    hero = products[0] if products else {"description": "主推款", "price": 0}
    return {
        "duration_seconds": 21,
        "shots": [
            {"t": "0-3s", "visual": "开箱特写，礼盒展开", "voiceover": f"{hero['description']}，{sym}{hero['price']:.0f} 起的礼盒装"},
            {"t": "3-12s", "visual": "使用场景三个镜头切换", "voiceover": "送同事、送家人、自己用，一套覆盖"},
            {"t": "12-18s", "visual": "价格与库存字幕叠加", "voiceover": "现货直发，活动期内下单当日出库"},
            {"t": "18-21s", "visual": "店铺合集页", "voiceover": "点下方看同场景套装"},
        ],
        "hook": points[0]["angle"] if points else "场景开箱",
    }


def build_ab_plan(issues: list[dict], creatives: dict) -> dict:
    """A/B 只测一个变量，指标与判定口径提前写死，避免「测完再解释」。"""
    return {
        "variable": "主图首屏文案",
        "arms": [
            {"arm": "A", "copy": creatives["main_image"][0]["headline"], "hypothesis": "价格前置提升点击率"},
            {"arm": "B", "copy": creatives["main_image"][1]["headline"], "hypothesis": "场景前置提升转化率"},
        ],
        "primary_metric": "点击率（有商品页浏览的会话 ÷ 会话）",
        "guardrail_metric": "ROI 不低于 1.8",
        "min_sample": 4000,
        "duration_days": 3,
        "decision_rule": "点击率相对提升 ≥ 8% 且 ROI 不破阈值，则全量 B；否则保留 A",
        "related_issue": issues[0]["id"] if issues else None,
    }
