# -*- coding: utf-8 -*-
"""Agent 层 · 诊断 Agent（8 个节点，三轨并行）。

三轨的观测对象不同，失败模式也不同：
  漏斗轨——哪一环掉了；结构轨——哪个结构变了；竞品轨——是行业问题还是自己的问题。
某一轨数据缺失时只降这一轨并标注「数据不足」，另外两轨照常出结论。
"""
from __future__ import annotations

from datetime import date

from app.agents.base import NodeContext, NodeResult, node
from app.capability import attribution as attr_cap
from app.capability import metrics
from app.capability.metrics import Window

TRACK_FUNNEL = "funnel"
TRACK_STRUCTURE = "structure"
TRACK_COMPETITOR = "competitor"


def _window_from_dict(raw: dict) -> Window:
    return Window(
        label=raw["label"],
        start=date.fromisoformat(raw["start"]),
        end=date.fromisoformat(raw["end"]),
        days=raw.get("days", 0),
        sessions=raw.get("sessions", 0),
        pv_sessions=raw.get("pv_sessions", 0),
        orders=raw.get("orders", 0),
        paid_orders=raw.get("paid_orders", 0),
        repeat_orders=raw.get("repeat_orders", 0),
        units=raw.get("units", 0),
        gmv=raw.get("gmv", 0.0),
        ad_clicks=raw.get("ad_clicks", 0),
        ad_orders=raw.get("ad_orders", 0),
        ad_spend=raw.get("ad_spend", 0.0),
        ad_gmv=raw.get("ad_gmv", 0.0),
    )


@node("D1")
def ingest(state: dict, ctx: NodeContext) -> NodeResult:
    periods = metrics.resolve_periods(ctx.session, ctx.shop.shop_id)
    windows = {}
    notes = []
    degraded = False
    for key, (start, end) in periods.items():
        label = {"cur": "本期", "prev": "上期", "yoy": "去年同期"}[key]
        payload = ctx.http.shop_metrics(ctx.shop.shop_id, start, end, label)
        data = payload["data"]
        if data["days"] == 0:
            notes.append(f"{label}（{start} ~ {end}）无数据")
            if key == "yoy":
                windows[key] = None
                continue
        windows[key] = data
        if payload["source"] == "batch_async":
            degraded = True
            notes.append(payload["note"])
    ctx.tool_traces.extend(ctx.http.traces)
    ctx.http.traces.clear()

    ctx.vectors.load(ctx.shop.category)
    cur_gmv = windows["cur"]["gmv"]
    prev_gmv = windows["prev"]["gmv"]
    comparable = prev_gmv >= max(500.0, cur_gmv * 0.02)
    patch = {
        "windows": windows,
        "periods": {k: [v[0].isoformat(), v[1].isoformat()] for k, v in periods.items()},
        "diagnosis": {
            "overview": {
                "shop_id": ctx.shop.shop_id,
                "name": ctx.shop.name,
                "category": ctx.shop.category,
                "site": ctx.shop.site_country,
                "currency": ctx.shop.currency,
                "gmv": windows["cur"]["gmv"],
                "gmv_change": round(cur_gmv / prev_gmv - 1, 6) if comparable else None,
                "comparable": comparable,
                "yoy_change": (
                    round(cur_gmv / windows["yoy"]["gmv"] - 1, 6)
                    if windows.get("yoy") and windows["yoy"]["gmv"] >= max(500.0, cur_gmv * 0.02) else None
                ),
                "window": {"start": windows["cur"]["start"], "end": windows["cur"]["end"], "days": windows["cur"]["days"]},
                "periods": {k: [v[0].isoformat(), v[1].isoformat()] for k, v in periods.items()},
            },
            "data_source": {
                "transactions": "UCI Online Retail（541,909 行真实交易）",
                "sessions": "UCI Online Shoppers Purchasing Intention（12,330 条真实会话）",
                "benchmark": "SellerApp《The State of Amazon Advertising 2026》",
            },
        },
        "degradations": list(state.get("degradations", [])),
    }
    if degraded:
        patch["degradations"] = patch["degradations"] + [
            {"level": 1, "type": "http_rate_limit", "tag": "数据延迟", "detail": "；".join(notes)}
        ]
    summary = f"接入 {windows['cur']['days']} 天数据，本期 GMV {windows['cur']['gmv']:,.0f} {ctx.shop.currency}"
    return NodeResult(patch=patch, summary=summary, degraded=degraded,
                      note="；".join(notes), view={"windows": windows})


@node("D2")
def caliber(state: dict, ctx: NodeContext) -> NodeResult:
    cur = _window_from_dict(state["windows"]["cur"])
    prev = _window_from_dict(state["windows"]["prev"])
    recomputed = cur.sessions * cur.ctr * cur.cvr * cur.aov
    error = (recomputed - cur.gmv) / cur.gmv if cur.gmv else 0.0
    funnel_cur = metrics.funnel(cur)
    funnel_prev = metrics.funnel(prev)
    stage_view = []
    for i, stage in enumerate(funnel_cur):
        prev_rate = funnel_prev[i]["rate"]
        stage_view.append(
            {
                **stage,
                "prev_count": funnel_prev[i]["count"],
                "prev_rate": prev_rate,
                "rate_change": (stage["rate"] / prev_rate - 1) if stage["rate"] and prev_rate else None,
            }
        )
    patch = {
        "diagnosis": {
            "caliber": {
                "identity": "GMV ≡ 会话数 × 点击率 × 转化率 × 客单价",
                "recomputed_gmv": round(recomputed, 2),
                "reported_gmv": round(cur.gmv, 2),
                "error_pct": round(error * 100, 6),
                "passed": abs(error) < 0.005,
                "definitions": {
                    "点击率": "有商品页浏览的会话 ÷ 会话数",
                    "转化率": "支付成功订单 ÷ 有商品页浏览的会话",
                    "客单价": "GMV ÷ 支付成功订单",
                    "复购率": "复购订单 ÷ 支付成功订单（不参与乘积，避免重复计算）",
                },
            },
            "funnel": stage_view,
        }
    }
    summary = f"口径对账误差 {error * 100:.4f}%，漏斗 {len(stage_view)} 层"
    return NodeResult(patch=patch, summary=summary, view={"funnel": stage_view})


@node("D3")
def funnel_track(state: dict, ctx: NodeContext) -> NodeResult:
    if ctx.degradation.get("track_missing") == TRACK_FUNNEL:
        return NodeResult(
            patch={"tracks": {"funnel": {"status": "degraded", "note": "数据不足：漏斗轨数据缺失，本次不出漏斗结论"}},
                   "degradations": state.get("degradations", []) + [
                       {"level": 1, "type": "track_missing", "tag": "数据不足", "detail": "漏斗轨缺数据，只降这一轨"}
                   ]},
            summary="漏斗轨数据不足，已降级",
            status="degraded",
            degraded=True,
            note="单轨降级：其余两轨不受影响",
        )
    funnel = state["diagnosis"]["funnel"]
    worst = min(
        (s for s in funnel[1:] if s.get("rate_change") is not None),
        key=lambda s: s["rate_change"],
        default=None,
    )
    patch = {
        "tracks": {
            "funnel": {
                "status": "ok",
                "stages": funnel,
                "worst_stage": worst["stage"] if worst else None,
                "worst_rate_change": worst["rate_change"] if worst else None,
            }
        }
    }
    summary = f"漏斗轨：{worst['stage']} 环节恶化最明显（{worst['rate_change']:.1%}）" if worst else "漏斗轨：各环节持平"
    return NodeResult(patch=patch, summary=summary, view={"funnel": patch["tracks"]["funnel"]})


@node("D4")
def structure_track(state: dict, ctx: NodeContext) -> NodeResult:
    if ctx.degradation.get("track_missing") == TRACK_STRUCTURE:
        return NodeResult(
            patch={"tracks": {"structure": {"status": "degraded", "note": "数据不足：结构轨数据缺失"}}},
            summary="结构轨数据不足，已降级",
            status="degraded",
            degraded=True,
        )
    dims = metrics.structure_dims(ctx.session, ctx.shop.shop_id)
    drops = []
    for d in dims:
        for b in d["buckets"]:
            if b["delta"] < 0:
                drops.append((d["title"], b))
    drops.sort(key=lambda x: x[1]["delta"])
    patch = {
        "tracks": {
            "structure": {
                "status": "ok",
                "dims": dims,
                "biggest_drop": {"dim": drops[0][0], "bucket": drops[0][1]["bucket"], "delta": drops[0][1]["delta"]} if drops else None,
            }
        }
    }
    summary = (
        f"结构轨：{drops[0][0]}·{drops[0][1]['bucket']} 份额下滑 {abs(drops[0][1]['delta']):.1%}"
        if drops else "结构轨：四个结构基本稳定"
    )
    return NodeResult(patch=patch, summary=summary, view={"structures": dims})


@node("D5")
def competitor_track(state: dict, ctx: NodeContext) -> NodeResult:
    if ctx.degradation.get("track_missing") == TRACK_COMPETITOR:
        return NodeResult(
            patch={"tracks": {"competitor": {"status": "degraded", "note": "数据不足：竞品轨数据缺失"}}},
            summary="竞品轨数据不足，已降级",
            status="degraded",
            degraded=True,
        )
    comp = ctx.http.competitor_watch(ctx.shop.shop_id)["data"]
    ctx.tool_traces.extend(ctx.http.traces)
    ctx.http.traces.clear()
    cur = state["windows"]["cur"]
    prev = state["windows"]["prev"]
    self_growth = cur["gmv"] / prev["gmv"] - 1 if prev["gmv"] else 0.0
    industry = attr_cap.strip_industry(self_growth, comp["market_growth"])
    patch = {
        "tracks": {"competitor": {"status": "ok", "compare": comp, "industry": industry}},
        "diagnosis": {"industry": industry},
    }
    summary = f"竞品轨：同类站点 {comp['market_growth']:.1%}，本店超额 {industry['excess_change']:.1%}，{industry['conclusion']}"
    return NodeResult(patch=patch, summary=summary, view={"competitor": comp, "industry": industry})


@node("D6")
def merge_attribution(state: dict, ctx: NodeContext) -> NodeResult:
    cur = _window_from_dict(state["windows"]["cur"])
    prev = _window_from_dict(state["windows"]["prev"])
    log_res = attr_cap.log_decompose(cur.factors(), prev.factors(), cur.gmv, prev.gmv)
    shap_res = attr_cap.shapley_decompose(cur.factors(), prev.factors())
    consistency = attr_cap.method_consistency(log_res, shap_res)
    industry = state.get("diagnosis", {}).get("industry") or attr_cap.strip_industry(
        cur.gmv / prev.gmv - 1, 0.0
    )

    fact = attr_cap.attribution_summary(
        log_res,
        industry,
        {"cur": cur, "prev": prev},
    )
    prompt = (
        "以下是已经算好的归因事实，请把它转述成给商家看的三句话结论，不得修改任何数字：\n"
        f"{fact}\n漏斗最差环节：{state.get('tracks', {}).get('funnel', {}).get('worst_stage')}；"
        f"结构最大跌幅：{state.get('tracks', {}).get('structure', {}).get('biggest_drop')}"
    )
    text, degraded = ctx.llm("attribution_explain", prompt, lambda: fact)

    patch = {
        "diagnosis": {
            "attribution": log_res,
            "shapley": shap_res,
            "consistency": consistency,
            "narrative": text,
        }
    }
    if degraded:
        patch["degradations"] = state.get("degradations", []) + [
            {"level": 3, "type": "llm_unavailable", "tag": "规则结论", "detail": "模型不可用，归因解释走模板"}
        ]
    summary = (
        f"汇合归因：主导因子 {log_res['factors'][0]['label']}，"
        f"贡献 {log_res['factors'][0]['weight']:.0%}，两种方法一致={consistency['dominant_match']}"
    )
    return NodeResult(patch=patch, summary=summary, degraded=degraded, view={"attribution": log_res, "consistency": consistency})


@node("D7")
def issue_list(state: dict, ctx: NodeContext) -> NodeResult:
    windows = {"cur": _window_from_dict(state["windows"]["cur"]), "prev": _window_from_dict(state["windows"]["prev"])}
    label = {"cur": f"{windows['cur'].start} ~ {windows['cur'].end}"}
    structures = state.get("tracks", {}).get("structure", {}).get("dims") or metrics.structure_dims(ctx.session, ctx.shop.shop_id)
    comp = state.get("tracks", {}).get("competitor", {}).get("compare") or metrics.competitor_compare(ctx.session, ctx.shop.shop_id)
    issues = attr_cap.build_issues(
        windows,
        state["diagnosis"]["attribution"],
        structures,
        comp,
        plan_diag=[],
        period_label=label,
    )
    summary = f"问题清单：{len(issues)} 条，其中 P0 {sum(1 for i in issues if i['priority'] == 'P0')} 条"
    return NodeResult(patch={"issues": issues}, summary=summary, view={"issues": issues})


@node("D8")
def evidence_pack(state: dict, ctx: NodeContext) -> NodeResult:
    attribution = state["diagnosis"]["attribution"]
    structure = state.get("tracks", {}).get("structure", {})
    share_errors = []
    for dim in structure.get("dims", []):
        total = sum(b["cur"] for b in dim["buckets"])
        share_errors.append({"dim": dim["title"], "sum_share": round(total, 6), "ok": abs(total - 1) < 0.01})
    factor_sum = sum(f["impact_gmv"] for f in attribution["factors"])
    checks = {
        "structure_share_sum": share_errors,
        "impact_sum": round(factor_sum, 2),
        "gmv_delta": attribution["total_gmv_delta"],
        "impact_reconcile": abs(factor_sum - attribution["total_gmv_delta"]) < max(1.0, abs(attribution["total_gmv_delta"]) * 0.02),
        "log_reconcile": abs(attribution["reconcile_error"]) < 0.01,
    }
    passed = checks["impact_reconcile"] and checks["log_reconcile"] and all(s["ok"] for s in share_errors)
    patch = {"diagnosis": {"evidence": {"checks": checks, "passed": passed, "issue_count": len(state.get("issues", []))}}}
    summary = "证据打包完成，口径校验" + ("通过" if passed else "存在偏差，已标记")
    return NodeResult(patch=patch, summary=summary, status="ok" if passed else "degraded",
                      degraded=not passed, view={"evidence": patch["diagnosis"]["evidence"]})
