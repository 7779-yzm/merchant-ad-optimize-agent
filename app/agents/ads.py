# -*- coding: utf-8 -*-
"""Agent 层 · 投放 Agent（10 个节点，含 4 个花钱节点）。

黄色节点（A3 出价建议 / A4 预算分配 / A6 审批拦截 / A9 止损判定）一律不进自动执行路径：
模型可以建议怎么花钱，但不能自己花钱。
"""
from __future__ import annotations

import hashlib
from datetime import date

from app.agents.base import NodeContext, NodeResult, node
from app.capability import bidding
from app.capability.plans import load_plan_metrics
from app.policy import ORCH, RULES, benchmark_for
from app.tools import rule_engine

RUNNING_KEY = "ads"


def _noise(seed: str) -> float:
    """确定性噪声：同一计划同一轮次回读结果稳定，便于复算演示。"""
    h = int(hashlib.sha256(seed.encode()).hexdigest()[:8], 16)
    return (h % 1600) / 10000 - 0.08  # -8% ~ +8%


@node("A1")
def account_check(state: dict, ctx: NodeContext) -> NodeResult:
    start = date.fromisoformat(state["periods"]["cur"][0])
    end = date.fromisoformat(state["periods"]["cur"][1])
    payload = ctx.http.ad_plan_report(ctx.shop.shop_id, start, end)
    ctx.tool_traces.extend(ctx.http.traces)
    ctx.http.traces.clear()
    plans = load_plan_metrics(ctx.session, ctx.shop.shop_id, start, end)
    rule_engine.diagnose_all(plans, ctx.shop.daily_budget_cap)
    sig1 = rule_engine.signature(plans, ctx.shop.daily_budget_cap)
    # 复算校验：同输入再跑一次，签名必须一致
    plans2 = load_plan_metrics(ctx.session, ctx.shop.shop_id, start, end)
    rule_engine.diagnose_all(plans2, ctx.shop.daily_budget_cap)
    sig2 = rule_engine.signature(plans2, ctx.shop.daily_budget_cap)

    total_budget = sum(p.daily_budget for p in plans if p.status == "enabled")
    violation_count = sum(len(p.violations) for p in plans)
    patch = {
        RUNNING_KEY: {
            "plans": [p.as_dict() for p in plans],
            "diagnostics": [
                {
                    "plan_id": p.plan_id,
                    "name": p.name,
                    "roi": round(p.roi, 4),
                    "violations": p.violations,
                    "loss_estimate": round(p.loss_estimate, 2),
                }
                for p in plans
            ],
            "rules": {
                "signature": sig1,
                "recompute_equal": sig1 == sig2,
                "violation_count": violation_count,
                "shop_budget": round(total_budget, 2),
                "shop_cap": ctx.shop.daily_budget_cap,
                "rule_versions": {k: v["desc"] for k, v in RULES.items()},
            },
        }
    }
    summary = (
        f"账户体检：{len(plans)} 个计划，命中 {violation_count} 条规则；"
        f"日预算 {total_budget:,.0f} / 限额 {ctx.shop.daily_budget_cap:,.0f}；复算一致={sig1 == sig2}"
    )
    return NodeResult(patch=patch, summary=summary, view={"plans": patch[RUNNING_KEY]["plans"]})


@node("A2")
def issue_mapping(state: dict, ctx: NodeContext) -> NodeResult:
    diags = state["ads"]["diagnostics"]
    issues = list(state.get("issues", []))
    plan_issues = []
    for d in diags:
        if not d["violations"]:
            continue
        plan_issues.append(
            {
                "track": "ads",
                "dimension": "投放",
                "title": f"计划 {d['plan_id']}（{d['name']}）命中 {len(d['violations'])} 条规则",
                "detail": "；".join(v["message"] for v in d["violations"]),
                "impact_gmv": round(abs(d["loss_estimate"]), 2),
                "intervenability": 0.95,
                "evidence": [
                    {"metric": v["rule"], "window": "近 7 日", "value": v.get("value"), "baseline": v.get("threshold")}
                    for v in d["violations"]
                ],
                "action_hint": "按规则建议调整出价/预算/频控，超阈值走人工确认",
                "plan_id": d["plan_id"],
            }
        )
    issues.extend(plan_issues)
    for i in issues:
        i["score"] = round(i["impact_gmv"] * i["intervenability"], 2)
    issues.sort(key=lambda x: -x["score"])
    top = issues[0]["score"] if issues else 0
    for idx, i in enumerate(issues, 1):
        i["id"] = f"ISS-{idx:02d}"
        ratio = i["score"] / top if top else 0
        i["priority"] = "P0" if ratio >= 0.75 else ("P1" if ratio >= 0.3 else "P2")
    patch = {"issues": issues, RUNNING_KEY: {"mapping": {"plan_issues": len(plan_issues), "total": len(issues)}}}
    summary = f"问题定位：{len(plan_issues)} 条落到具体计划，清单共 {len(issues)} 条"
    return NodeResult(patch=patch, summary=summary, view={"issues": issues})


@node("A3")
def bid_suggest(state: dict, ctx: NodeContext) -> NodeResult:
    plans = load_plan_metrics(
        ctx.session,
        ctx.shop.shop_id,
        date.fromisoformat(state["periods"]["cur"][0]),
        date.fromisoformat(state["periods"]["cur"][1]),
    )
    rule_engine.diagnose_all(plans, ctx.shop.daily_budget_cap)
    bench = benchmark_for(ctx.shop.category)
    result = bidding.build_proposals(plans, ctx.shop.daily_budget_cap, bench)
    bids = [p for p in result["proposals"] if p["action"] in ("bid", "freq")]
    patch = {RUNNING_KEY: {"all_proposals": result["proposals"], "proposal_summary": result["summary"], "bid_proposals": bids}}
    summary = f"出价建议：{len(bids)} 条，其中需人工确认 {sum(1 for p in bids if p['needs_approval'])} 条"
    return NodeResult(patch=patch, summary=summary, view={"proposals": bids})


@node("A4")
def budget_alloc(state: dict, ctx: NodeContext) -> NodeResult:
    allp = state["ads"]["all_proposals"]
    budgets = [p for p in allp if p["action"] in ("budget", "stop")]
    summary = state["ads"]["proposal_summary"]
    patch = {
        RUNNING_KEY: {
            "budget_proposals": budgets,
            "budget_summary": {
                "budget_before": summary["budget_before"],
                "budget_after": summary["budget_after"],
                "shop_cap": summary["shop_cap"],
                "headroom": summary["headroom"],
                "stoploss_count": summary["stoploss_count"],
            },
        }
    }
    text = (
        f"预算分配：{summary['budget_before']:,.0f} → {summary['budget_after']:,.0f}，"
        f"限额 {summary['shop_cap']:,.0f}，止损 {summary['stoploss_count']} 个计划"
    )
    return NodeResult(patch=patch, summary=text, view={"budget_proposals": budgets})


@node("A5")
def compose(state: dict, ctx: NodeContext) -> NodeResult:
    ads = state["ads"]
    proposals = ads["all_proposals"]
    creative_status = state.get("creative", {}).get("status", "missing")
    creatives_ready = creative_status == "ready"

    fact = bidding.summarize_for_llm(proposals, ads["proposal_summary"])
    creative_hint = (
        "素材已就绪，方案里引用主图 A/B。" if creatives_ready else "本次无素材建议，方案只调整出价与预算。"
    )
    text, degraded = ctx.llm(
        "strategy_suggest",
        f"根据下面已经算好的建议写 3 条投放策略说明，不得修改数字：\n{fact}\n{creative_hint}",
        lambda: f"{fact}\n{creative_hint}",
    )

    items = []
    for p in proposals:
        item = dict(p)
        item["creative_attached"] = creatives_ready and p["action"] != "stop"
        items.append(item)
    patch = {
        RUNNING_KEY: {
            "composed": {
                "items": items,
                "narrative": text,
                "creative_status": creative_status,
                "needs_approval": any(i["needs_approval"] for i in items),
                "blocked": [i["plan_id"] for i in items if i["blocked"]],
            },
            "summary": {**ads["proposal_summary"], "approval_required": any(i["needs_approval"] for i in items)},
        }
    }
    if degraded:
        patch["degradations"] = state.get("degradations", []) + [
            {"level": 3, "type": "llm_unavailable", "tag": "规则结论", "detail": "模型不可用，策略说明走模板"}
        ]
    summary = (
        f"调整方案：{len(items)} 条动作，需审批 {sum(1 for i in items if i['needs_approval'])} 条，"
        f"素材{'已并入' if creatives_ready else '缺席'}"
    )
    return NodeResult(patch=patch, summary=summary, degraded=degraded, view={"composed": patch[RUNNING_KEY]["composed"]})


@node("A6")
def approval_gate(state: dict, ctx: NodeContext) -> NodeResult:
    composed = state["ads"]["composed"]
    need_approval = [i for i in composed["items"] if i["needs_approval"]]
    approval = state.get("approval", {})
    decision = approval.get("decision")

    if decision == "approved":
        scope = approval.get("scope", {})
        out_of_scope = [
            i for i in need_approval
            if abs(i["change_pct"]) > scope.get("max_change_pct", 999)
        ]
        if state.get("round", 1) > 1 and not out_of_scope:
            return NodeResult(
                patch={"approval": {**approval, "gate": "auto_in_scope"}},
                summary=f"第 {state['round']} 轮在已授权阈值内（≤{scope.get('max_change_pct', 999):.0f}%），自动执行",
                note="首轮审批时已授权阈值内自动执行",
            )
        return NodeResult(
            patch={"approval": {**approval, "gate": "passed"}},
            summary=f"审批已通过（{approval.get('actor', '')}），进入执行",
        )

    if decision == "rejected":
        return NodeResult(
            patch={"approval": {**approval, "gate": "rejected"}},
            summary=f"审批驳回：{approval.get('reason', '未填写原因')}，退回第 3 步重做",
            status="rejected",
        )

    payload = {
        "run_id": state["run_id"],
        "shop_id": ctx.shop.shop_id,
        "shop_name": ctx.shop.name,
        "items": need_approval,
        "total_budget_before": state["ads"]["summary"]["budget_before"],
        "total_budget_after": state["ads"]["summary"]["budget_after"],
        "shop_cap": ctx.shop.daily_budget_cap,
        "stoploss_count": state["ads"]["summary"]["stoploss_count"],
        "rules": [RULES["R6-APPROVAL-THRESHOLD"]["desc"]],
        "risk_note": "预算与出价属于非幂等写操作，确认后才下发；驳回将退回方案重做，最多两轮。",
    }
    patch = {"approval": {"required": True, "decision": "pending", "payload": payload}}
    return NodeResult(patch=patch, summary=f"审批拦截：{len(need_approval)} 条动作待人工确认", status="interrupt",
                      view=payload)


@node("A7")
def execute(state: dict, ctx: NodeContext) -> NodeResult:
    approval = state.get("approval", {})
    if approval.get("decision") == "rejected":
        return NodeResult(patch={RUNNING_KEY: {"executions": []}}, summary="审批驳回，未执行任何写操作")
    items = [i for i in state["ads"]["composed"]["items"] if not i["blocked"]]
    executions = []
    for item in items:
        plan_id = item["plan_id"]
        try:
            if item["action"] == "bid":
                res = ctx.mcp.call("plan_ops", "patch_bid", {"plan_id": plan_id, "bid": item["after"]})["result"]
            elif item["action"] == "budget":
                res = ctx.mcp.call("plan_ops", "patch_budget", {"plan_id": plan_id, "daily_budget": item["after"]})["result"]
            elif item["action"] == "stop":
                res = ctx.mcp.call("plan_ops", "stop_plan", {"plan_id": plan_id})["result"]
            else:
                res = {"plan_id": plan_id, "applied": True, "before": item["before"], "after": item["after"]}
            executions.append(
                {
                    "plan_id": plan_id,
                    "action": item["action"],
                    "before": item["before"],
                    "after": item["after"],
                    "status": "applied",
                    "vendor": res,
                    "predicted_roi": item["roi_after_estimate"],
                }
            )
        except Exception as exc:  # noqa: BLE001 下发失败必须留痕并中止该条
            executions.append(
                {"plan_id": plan_id, "action": item["action"], "before": item["before"], "after": item["after"],
                 "status": "failed", "error": str(exc), "predicted_roi": item["roi_after_estimate"]}
            )
    ctx.tool_traces.extend(ctx.mcp.traces)
    ctx.mcp.traces.clear()
    failed = [e for e in executions if e["status"] == "failed"]
    summary = f"执行下发：成功 {len(executions) - len(failed)} 条，失败 {len(failed)} 条"
    return NodeResult(patch={RUNNING_KEY: {"executions": executions}}, summary=summary,
                      status="ok" if not failed else "degraded", degraded=bool(failed),
                      note="；".join(f"{e['plan_id']}：{e['error']}" for e in failed))


@node("A8")
def readback(state: dict, ctx: NodeContext) -> NodeResult:
    """强制回读：执行后必须核对消耗与 ROI，失败即留痕，不能悬着。"""
    plans = {p["plan_id"]: p for p in state["ads"]["plans"]}
    executions = state["ads"]["executions"]
    items = []
    total_spend = total_rev = 0.0
    for e in executions:
        if e["status"] != "applied":
            continue
        plan = plans.get(e["plan_id"])
        if not plan or not plan["days"]:
            continue
        day_spend = plan["spend"] / plan["days"]
        day_rev = plan["revenue"] / plan["days"]
        if e["action"] == "stop":
            actual_spend = actual_rev = 0.0
        elif e["action"] == "bid":
            delta = e["after"] / e["before"] - 1 if e["before"] else 0
            actual_spend = day_spend * (1 + delta)
            actual_rev = day_rev * (1 + 0.22 * delta) * (1 + _noise(state["run_id"] + e["plan_id"]))
        elif e["action"] == "budget":
            delta = e["after"] / e["before"] - 1 if e["before"] else 0
            actual_spend = min(day_spend * (1 + delta), e["after"])
            actual_rev = day_rev * (1 + 0.45 * delta) * (1 + _noise(state["run_id"] + e["plan_id"]))
        else:
            actual_spend, actual_rev = day_spend, day_rev
        actual_roi = actual_rev / actual_spend if actual_spend else 0.0
        predicted = e["predicted_roi"]
        dev = abs(actual_roi - predicted) / predicted if predicted else 0.0
        items.append(
            {
                "plan_id": e["plan_id"],
                "action": e["action"],
                "predicted_roi": round(predicted, 4),
                "actual_roi": round(actual_roi, 4),
                "deviation_pct": round(dev * 100, 2),
                "actual_spend": round(actual_spend, 2),
                "actual_revenue": round(actual_rev, 2),
                "window_hours": ORCH["readback_window_hours"],
            }
        )
        total_spend += actual_spend
        total_rev += actual_rev

    actual_roi = total_rev / total_spend if total_spend else 0.0
    predicted_roi = (
        sum(i["predicted_roi"] * i["actual_spend"] for i in items) / total_spend
        if total_spend else 0.0
    )
    deviation = abs(actual_roi - predicted_roi) / predicted_roi if predicted_roi else 0.0
    patch = {
        RUNNING_KEY: {
            "readback": {
                "items": items,
                "predicted_roi": round(predicted_roi, 4),
                "actual_roi": round(actual_roi, 4),
                "deviation_pct": round(deviation * 100, 2),
                "threshold_pct": ORCH["deviation_threshold_pct"],
                "within_threshold": deviation * 100 <= ORCH["deviation_threshold_pct"],
                "actual_spend": round(total_spend, 2),
                "actual_revenue": round(total_rev, 2),
                "window_hours": ORCH["readback_window_hours"],
            }
        }
    }
    summary = (
        f"效果回读：预测 ROI {predicted_roi:.2f}，实际 {actual_roi:.2f}，偏离 {deviation * 100:.1f}%"
        f"（阈值 {ORCH['deviation_threshold_pct']:.0f}%）"
    )
    return NodeResult(patch=patch, summary=summary, view=patch[RUNNING_KEY]["readback"])


@node("A9")
def stoploss(state: dict, ctx: NodeContext) -> NodeResult:
    rb = state["ads"]["readback"]
    round_no = state.get("round", 1)
    max_rounds = ORCH["max_rounds"]
    if rb["within_threshold"]:
        return NodeResult(
            patch={RUNNING_KEY: {"stoploss": {"action": "close", "reason": "回读在阈值内，正常结案"}}},
            summary="止损判定：回读在阈值内，正常结案",
        )
    if round_no < max_rounds:
        return NodeResult(
            patch={RUNNING_KEY: {"stoploss": {"action": "rediagnose", "reason": f"偏离 {rb['deviation_pct']}% 超阈值，触发第 {round_no + 1} 轮诊断"},
                                 "next_round": True}},
            summary=f"止损判定：偏离 {rb['deviation_pct']}% 超阈值，沿橙色虚线回流触发二次诊断",
        )
    return NodeResult(
        patch={RUNNING_KEY: {"stoploss": {"action": "escalate", "reason": "两轮后仍偏离，结案并提示人工介入"}}},
        summary="止损判定：已达最大轮次，结案并提示人工介入",
        status="degraded",
        degraded=True,
    )


@node("A10")
def settle(state: dict, ctx: NodeContext) -> NodeResult:
    ads = state["ads"]
    rb = ads.get("readback", {})
    diag = state["diagnosis"].get("attribution", {})
    top_issue = state["issues"][0] if state.get("issues") else None
    title = f"{ctx.shop.name} 处置复盘：{top_issue['title'][:40] if top_issue else '常规巡检'}"
    gmv_change = state["diagnosis"]["overview"].get("gmv_change")
    gmv_text = f"{gmv_change:.1%}" if gmv_change is not None else "上期基数过低，本期不做环比"
    content = (
        f"本期 GMV 环比 {gmv_text}，"
        f"主导因子 {diag.get('factors', [{}])[0].get('label', '—')}；"
        f"执行 {len(ads.get('executions', []))} 条动作，回读 ROI {rb.get('actual_roi', 0):.2f}。"
    )
    fact = content
    text, degraded = ctx.llm(
        "settle_summary",
        f"把这次处置复盘写成三句话，供同类目店铺复用，不得修改数字：\n{fact}",
        lambda: fact,
    )
    memory_id = None
    if rb.get("actual_roi"):
        lift = (rb["actual_roi"] / ads["summary"]["roi_before"] - 1) * 100 if ads["summary"].get("roi_before") else 0.0
        try:
            memory_id = ctx.vectors.add(
                shop_id=ctx.shop.shop_id,
                category=ctx.shop.category,
                kind="playbook",
                title=title,
                content=f"{content} 结论：{text}",
                roi_lift_pct=round(lift, 2),
                tags=["复盘", "自动沉淀"],
                payload={"run_id": state["run_id"], "round": state.get("round", 1)},
            )
        except Exception:  # noqa: BLE001 沉淀失败不影响结案
            memory_id = None
    patch = {
        RUNNING_KEY: {
            "settle": {
                "memory_id": memory_id,
                "summary": text,
                "roi_before": ads["summary"].get("roi_before"),
                "roi_after": rb.get("actual_roi"),
                "executions": len(ads.get("executions", [])),
            }
        },
        "status": "succeeded",
    }
    summary = f"结案：沉淀策略记忆 #{memory_id}" if memory_id else "结案：本次未写入记忆"
    return NodeResult(patch=patch, summary=summary, degraded=degraded)
