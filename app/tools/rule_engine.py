# -*- coding: utf-8 -*-
"""工具层 · 规则引擎。

边界：**模型不参与这里的任何计算**。
同一份计划、同一份阈值，跑两次必须得到完全相同的结论——
所以本模块只使用确定性的比较、求和与四舍五入，并且提供 signature() 供复算校验。
"""
from __future__ import annotations

import hashlib
import json

from app.capability.plans import PlanMetric
from app.policy import RULES

Level = str  # block / warn / info


def _hit(rule: str, level: Level, message: str, value: float | None = None, threshold: float | None = None) -> dict:
    return {
        "rule": rule,
        "rule_name": RULES[rule]["name"],
        "level": level,
        "message": message,
        "value": None if value is None else round(float(value), 4),
        "threshold": None if threshold is None else round(float(threshold), 4),
    }


# ------------------------------------------------------------------ 存量体检
def diagnose(plan: PlanMetric, shop_total_budget: float, shop_cap: float) -> PlanMetric:
    """对单个计划执行 6 类约束，结果写回 plan.violations。"""
    v: list[dict] = []

    # R1 ROI 阈值
    r1 = RULES["R1-ROI-THRESHOLD"]
    if plan.spend > 0 and plan.roi < r1["severe_roi"]:
        v.append(_hit("R1-ROI-THRESHOLD", "block", f"ROI {plan.roi:.2f} 低于强处置线 {r1['severe_roi']:.2f}，建议关停", plan.roi, r1["severe_roi"]))
    elif plan.spend > 0 and plan.roi < r1["min_roi"]:
        v.append(_hit("R1-ROI-THRESHOLD", "warn", f"ROI {plan.roi:.2f} 低于阈值 {r1['min_roi']:.2f}，进入止损判定", plan.roi, r1["min_roi"]))

    # R2 日限额
    r2 = RULES["R2-DAILY-CAP"]
    if plan.daily_budget > r2["plan_daily_cap"]:
        v.append(_hit("R2-DAILY-CAP", "block", f"日预算 {plan.daily_budget:.0f} 超单计划上限 {r2['plan_daily_cap']:.0f}", plan.daily_budget, r2["plan_daily_cap"]))
    if shop_total_budget > shop_cap:
        v.append(_hit("R2-DAILY-CAP", "warn", f"店铺日预算合计 {shop_total_budget:.0f} 超限额 {shop_cap:.0f}", shop_total_budget, shop_cap))

    # R3 出价上下限
    r3 = RULES["R3-BID-BOUNDS"]
    if plan.bid < r3["floor"]:
        v.append(_hit("R3-BID-BOUNDS", "warn", f"出价 {plan.bid:.2f} 低于下限 {r3['floor']:.2f}，曝光被压", plan.bid, r3["floor"]))
    elif plan.bid > r3["ceil"]:
        v.append(_hit("R3-BID-BOUNDS", "warn", f"出价 {plan.bid:.2f} 高于上限 {r3['ceil']:.2f}，毛利被吃穿", plan.bid, r3["ceil"]))

    # R4 频控
    r4 = RULES["R4-FREQUENCY-CAP"]
    if plan.freq > r4["max_impressions_per_user"]:
        v.append(_hit("R4-FREQUENCY-CAP", "warn", f"频次 {plan.freq:.1f} 超上限 {r4['max_impressions_per_user']:.0f}", plan.freq, r4["max_impressions_per_user"]))

    # R5 活动期保护（仅提示，真正的拦截在变更校验里）
    r5 = RULES["R5-CAMPAIGN-PROTECT"]
    if plan.is_protected:
        v.append(_hit("R5-CAMPAIGN-PROTECT", "info", f"处于 {r5['campaign']} 保护期，降价幅度不得超过 {r5['max_bid_drop_pct']:.0f}%", 0, r5["max_bid_drop_pct"]))

    # R6 审批阈值（存量提示：本计划历史 ROI 与目标差距大，后续调整必须人工确认）
    r6 = RULES["R6-APPROVAL-THRESHOLD"]
    if plan.spend > 0 and plan.roi < plan.target_roi * 0.8:
        v.append(_hit("R6-APPROVAL-THRESHOLD", "info", f"ROI 距目标 {plan.target_roi:.2f} 差距超过 20%，调整方案必过人工", plan.roi, plan.target_roi))

    plan.violations = v
    plan.loss_estimate = max(0.0, plan.spend * (1 - plan.roi / plan.target_roi)) if plan.target_roi else 0.0
    return plan


def diagnose_all(plans: list[PlanMetric], shop_cap: float) -> list[PlanMetric]:
    total = sum(p.daily_budget for p in plans if p.status == "enabled")
    for p in plans:
        diagnose(p, total, shop_cap)
    return plans


# ------------------------------------------------------------------ 变更校验
def validate_change(plan: PlanMetric, kind: str, before: float, after: float) -> list[dict]:
    """校验一条变更是否越界。

    kind: bid / budget / stop
    返回的 hits 里 level=block 表示规则拒绝执行，level=warn 表示允许但需人工确认。
    """
    hits: list[dict] = []
    r3 = RULES["R3-BID-BOUNDS"]
    r5 = RULES["R5-CAMPAIGN-PROTECT"]
    r6 = RULES["R6-APPROVAL-THRESHOLD"]

    if kind == "bid":
        if after < r3["floor"]:
            hits.append(_hit("R3-BID-BOUNDS", "block", f"出价 {after:.2f} 低于下限 {r3['floor']:.2f}", after, r3["floor"]))
        if after > r3["ceil"]:
            hits.append(_hit("R3-BID-BOUNDS", "block", f"出价 {after:.2f} 高于上限 {r3['ceil']:.2f}", after, r3["ceil"]))
        change_pct = (after / before - 1) * 100 if before else 0.0
        if change_pct < -r5["max_bid_drop_pct"] and plan.is_protected:
            hits.append(_hit("R5-CAMPAIGN-PROTECT", "block", f"保护期内降价 {abs(change_pct):.1f}% 超过 {r5['max_bid_drop_pct']:.0f}%", change_pct, -r5["max_bid_drop_pct"]))
        if abs(change_pct) > r6["bid_change_pct"]:
            hits.append(_hit("R6-APPROVAL-THRESHOLD", "warn", f"出价变动 {change_pct:+.1f}% 超审批阈值 {r6['bid_change_pct']:.0f}%", change_pct, r6["bid_change_pct"]))

    if kind == "budget":
        change_pct = (after / before - 1) * 100 if before else 0.0
        if after > RULES["R2-DAILY-CAP"]["plan_daily_cap"]:
            hits.append(_hit("R2-DAILY-CAP", "block", f"日预算 {after:.0f} 超单计划上限", after, RULES["R2-DAILY-CAP"]["plan_daily_cap"]))
        if abs(change_pct) > r6["budget_change_pct"]:
            hits.append(_hit("R6-APPROVAL-THRESHOLD", "warn", f"预算变动 {change_pct:+.1f}% 超审批阈值 {r6['budget_change_pct']:.0f}%", change_pct, r6["budget_change_pct"]))

    if kind == "stop":
        if r6["any_stoploss"]:
            hits.append(_hit("R6-APPROVAL-THRESHOLD", "warn", "止损/关停属非幂等写操作，必须人工确认", after, before))

    return hits


def requires_approval(hits: list[dict]) -> bool:
    return any(h["level"] == "warn" for h in hits)


def has_blocking(hits: list[dict]) -> bool:
    return any(h["level"] == "block" for h in hits)


# ------------------------------------------------------------------ 复算校验
def signature(plans: list[PlanMetric], shop_cap: float) -> str:
    """对规则结论做规范化签名。

    同一份计划跑两次，签名必须一致——这是「可复算、可审计、可对账」的落地方式。
    """
    payload = []
    for p in sorted(plans, key=lambda x: x.plan_id):
        payload.append(
            {
                "plan": p.plan_id,
                "roi": round(p.roi, 4),
                "bid": round(p.bid, 4),
                "budget": round(p.daily_budget, 2),
                "hits": sorted(f"{h['rule']}:{h['level']}:{h['value']}:{h['threshold']}" for h in p.violations),
            }
        )
    raw = json.dumps({"cap": shop_cap, "rules": RULES, "plans": payload}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
