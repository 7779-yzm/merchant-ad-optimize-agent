# -*- coding: utf-8 -*-
"""能力层 · 预算与出价。

这里的建议全部由确定性规则 + 透明公式推出，模型不参与：
    出价上调  →  花费与曝光同向放大，收入按弹性系数放大
    预算下调  →  花费线性下降，收入按边际效率打折
弹性系数写在 ELASTICITY 里，任何一条建议都能被复算、被质疑、被替换。
"""
from __future__ import annotations

from app.capability.plans import PlanMetric
from app.policy import RULES
from app.tools import rule_engine

# 收入对出价的弹性：出价 +10% 大约带来收入 +3.5%（边际递减）
ELASTICITY = {"revenue_to_bid": 0.35, "revenue_to_budget": 0.55}
MIN_BUDGET = 100.0


def _pct(before: float, after: float) -> float:
    return round((after / before - 1) * 100, 2) if before else 0.0


def build_proposals(plans: list[PlanMetric], shop_cap: float, benchmark: dict) -> dict:
    """产出出价 / 预算 / 止损建议，并逐条过规则校验。"""
    proposals: list[dict] = []
    r3 = RULES["R3-BID-BOUNDS"]

    for p in plans:
        if p.status != "enabled":
            continue
        if p.spend <= 0:
            continue

        # 1) 止损：ROI 低于强处置线
        if p.roi < RULES["R1-ROI-THRESHOLD"]["severe_roi"]:
            hits = rule_engine.validate_change(p, "stop", p.daily_budget, 0.0)
            proposals.append(
                _proposal(p, "stop", p.daily_budget, 0.0, "ROI 低于强处置线，建议关停并回收预算", ["R1-ROI-THRESHOLD"], hits)
            )
            continue

        # 2) 低效计划：预算减半（不清零，保留观察）
        if p.roi < RULES["R1-ROI-THRESHOLD"]["min_roi"]:
            after = max(MIN_BUDGET, round(p.daily_budget * 0.5, 0))
            hits = rule_engine.validate_change(p, "budget", p.daily_budget, after)
            proposals.append(
                _proposal(p, "budget", p.daily_budget, after, f"ROI {p.roi:.2f} 低于阈值，预算减半保留观察", ["R1-ROI-THRESHOLD"], hits)
            )
            continue

        # 3) 出价越界：修回区间内
        if p.bid < r3["floor"]:
            after = round(min(r3["ceil"], max(r3["floor"], r3["market_water"] * 1.05)), 2)
            hits = rule_engine.validate_change(p, "bid", p.bid, after)
            proposals.append(
                _proposal(p, "bid", p.bid, after, f"出价低于下限 {r3['floor']:.2f}，上调至市场水位附近找回曝光", ["R3-BID-BOUNDS"], hits)
            )
            continue
        if p.bid > r3["ceil"]:
            after = round(r3["ceil"] * 0.95, 2)
            hits = rule_engine.validate_change(p, "bid", p.bid, after)
            proposals.append(
                _proposal(p, "bid", p.bid, after, f"出价高于上限 {r3['ceil']:.2f}，回调保护毛利", ["R3-BID-BOUNDS"], hits)
            )
            continue

        # 4) 频控超限
        if p.freq > RULES["R4-FREQUENCY-CAP"]["max_impressions_per_user"]:
            cap = RULES["R4-FREQUENCY-CAP"]["max_impressions_per_user"]
            proposals.append(
                _proposal(p, "freq", p.freq, cap, f"频次 {p.freq:.1f} 超上限，收紧至 {cap:.0f} 次/人", ["R4-FREQUENCY-CAP"], [])
            )
            continue

        # 5) 高效计划：加预算（不超过单计划上限）
        if p.roi >= p.target_roi * 1.15:
            after = min(RULES["R2-DAILY-CAP"]["plan_daily_cap"], round(p.daily_budget * 1.3, 0))
            if after > p.daily_budget:
                hits = rule_engine.validate_change(p, "budget", p.daily_budget, after)
                proposals.append(
                    _proposal(p, "budget", p.daily_budget, after, f"ROI {p.roi:.2f} 高于目标 {p.target_roi:.2f}，加预算放量", ["R2-DAILY-CAP"], hits)
                )

    # 6) 预算再平衡：总量不超过店铺日限额，优先给高 ROI 计划
    summary = _rebalance(plans, proposals, shop_cap, benchmark)
    return {"proposals": proposals, "summary": summary}


def _proposal(plan: PlanMetric, action: str, before: float, after: float, reason: str,
              rule_refs: list[str], hits: list[dict]) -> dict:
    delta_bid = _pct(plan.bid, after) / 100 if action == "bid" else 0.0
    delta_budget = _pct(plan.daily_budget, after) / 100 if action == "budget" else 0.0
    day_spend_before = plan.spend / plan.days if plan.days else 0.0
    day_rev_before = plan.revenue / plan.days if plan.days else 0.0
    if action == "stop":
        spend_after, rev_after = 0.0, 0.0
    else:
        spend_after = (after if action == "budget" else day_spend_before) * (1 + delta_bid)
        rev_after = day_rev_before * (1 + ELASTICITY["revenue_to_bid"] * delta_bid) * (
            1 + ELASTICITY["revenue_to_budget"] * delta_budget
        )
    roi_after = rev_after / spend_after if spend_after else 0.0
    return {
        "plan_id": plan.plan_id,
        "name": plan.name,
        "channel": plan.channel,
        "action": action,
        "field": {"bid": "bid", "budget": "daily_budget", "stop": "status", "freq": "freq"}[action],
        "before": round(before, 2),
        "after": round(after, 2),
        "change_pct": _pct(before, after),
        "reason": reason,
        "rule_refs": rule_refs,
        "violations": hits,
        "needs_approval": rule_engine.requires_approval(hits),
        "blocked": rule_engine.has_blocking(hits),
        "roi_before": round(plan.roi, 4),
        "roi_after_estimate": round(roi_after, 4),
        "spend_after_estimate": round(spend_after, 2),
    }


def _rebalance(plans: list[PlanMetric], proposals: list[dict], shop_cap: float, benchmark: dict) -> dict:
    """预算再平衡：把低效计划释放的预算分给高效计划，保证总额不超日限额。"""
    budget_after: dict[str, float] = {p.plan_id: p.daily_budget for p in plans if p.status == "enabled"}
    for pr in proposals:
        if pr["action"] == "budget":
            budget_after[pr["plan_id"]] = pr["after"]
        if pr["action"] == "stop":
            budget_after[pr["plan_id"]] = 0.0

    total = sum(budget_after.values())
    if total > shop_cap:
        # 超限额：按 ROI 从低到高削减
        roi_map = {p.plan_id: p.roi for p in plans}
        for pid in sorted(budget_after, key=lambda x: roi_map.get(x, 0)):
            if total <= shop_cap:
                break
            cut = min(budget_after[pid] - MIN_BUDGET, total - shop_cap)
            if cut > 0:
                budget_after[pid] -= cut
                total -= cut
                proposals.append(
                    {
                        "plan_id": pid,
                        "name": next((p.name for p in plans if p.plan_id == pid), pid),
                        "channel": next((p.channel for p in plans if p.plan_id == pid), ""),
                        "action": "budget",
                        "field": "daily_budget",
                        "before": round(next(p.daily_budget for p in plans if p.plan_id == pid), 2),
                        "after": round(budget_after[pid], 2),
                        "change_pct": 0.0,
                        "reason": "店铺日预算超限，按 ROI 从低到高回收额度",
                        "rule_refs": ["R2-DAILY-CAP"],
                        "violations": [],
                        "needs_approval": True,
                        "blocked": False,
                        "roi_before": roi_map.get(pid, 0.0),
                        "roi_after_estimate": roi_map.get(pid, 0.0),
                        "spend_after_estimate": budget_after[pid],
                    }
                )

    spend_before = sum(p.spend / p.days for p in plans if p.days and p.status == "enabled")
    rev_before = sum(p.revenue / p.days for p in plans if p.days and p.status == "enabled")
    est_roi = None
    if spend_before:
        est_roi = rev_before / spend_before
    return {
        "budget_before": round(sum(p.daily_budget for p in plans if p.status == "enabled"), 2),
        "budget_after": round(sum(budget_after.values()), 2),
        "shop_cap": shop_cap,
        "headroom": round(shop_cap - sum(budget_after.values()), 2),
        "roi_before": round(est_roi, 4) if est_roi else 0.0,
        "target_roi": round(plans[0].target_roi, 2) if plans else 2.4,
        "benchmark": benchmark,
        "approval_required": any(p["needs_approval"] for p in proposals),
        "stoploss_count": sum(1 for p in proposals if p["action"] == "stop"),
    }


def summarize_for_llm(proposals: list[dict], summary: dict) -> str:
    """给模型的事实清单：只有已经算好的结论，模型不能改数。"""
    lines = [
        f"店铺日预算 {summary['budget_before']} → {summary['budget_after']}，限额 {summary['shop_cap']}；"
        f"当前加权 ROI {summary['roi_before']:.2f}，目标 {summary['target_roi']:.2f}。"
    ]
    for p in proposals[:6]:
        lines.append(
            f"- {p['plan_id']}({p['name']}) {p['action']} {p['before']}→{p['after']}，原因：{p['reason']}"
        )
    return "\n".join(lines)
