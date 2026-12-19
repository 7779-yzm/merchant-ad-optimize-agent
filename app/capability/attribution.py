# -*- coding: utf-8 -*-
"""能力层 · 归因分析。

核心约束（对应「口径要能对上账」）：
1. 只用可复算的分解，不让模型直接给结论；
2. GMV 用四因子对数分解，四项贡献之和必须等于总变化（误差写进 reconcile_error 供审计）；
3. 同时提供 Shapley 分解，两种方法互相校验，主导因子不一致时标记「方法分歧」。

量的定义：会话数 × 点击率 × 转化率 = 支付订单数
价 的定义：客单价
"""
from __future__ import annotations

import math
from itertools import combinations

FACTOR_LABELS = {
    "sessions": "流量（会话数）",
    "ctr": "点击率",
    "cvr": "转化率",
    "aov": "客单价",
}
FACTOR_KIND = {
    "sessions": "量",
    "ctr": "效率",
    "cvr": "效率",
    "aov": "价",
}


def _safe_ln(x: float) -> float:
    return math.log(x) if x and x > 0 else 0.0


def log_decompose(cur: dict[str, float], prev: dict[str, float], cur_gmv: float, prev_gmv: float) -> dict:
    """对数分解：ΔlnGMV = Σ Δln因子。

    对数分解的好处是可加、可对账；缺点是因子变化极大时贡献会被放大，
    所以再叠加一层 Shapley 做交叉校验。
    """
    total_dlog = _safe_ln(cur_gmv) - _safe_ln(prev_gmv)
    total_delta = cur_gmv - prev_gmv
    factors = []
    sum_dlog = 0.0
    for key, label in FACTOR_LABELS.items():
        c, p = cur.get(key, 0.0), prev.get(key, 0.0)
        dlog = _safe_ln(c) - _safe_ln(p)
        sum_dlog += dlog
        factors.append(
            {
                "key": key,
                "label": label,
                "kind": FACTOR_KIND[key],
                "cur": round(c, 6),
                "prev": round(p, 6),
                "change": round((c / p - 1) if p else 0.0, 6),
                "dlog": round(dlog, 6),
            }
        )
    for f in factors:
        f["weight"] = round((f["dlog"] / total_dlog) if total_dlog else 0.0, 6)
        f["impact_gmv"] = round(f["weight"] * total_delta, 2)
    return {
        "method": "log_decomposition",
        "total_dlog": round(total_dlog, 6),
        "sum_factor_dlog": round(sum_dlog, 6),
        "reconcile_error": round(sum_dlog - total_dlog, 6),
        "total_gmv_delta": round(total_delta, 2),
        "factors": factors,
        "volume_price": _volume_price(cur, prev, total_delta),
    }


def _volume_price(cur: dict[str, float], prev: dict[str, float], total_delta: float) -> dict:
    """量价拆解：量 = 订单数，价 = 客单价。"""
    cur_vol = cur.get("sessions", 0) * cur.get("ctr", 0) * cur.get("cvr", 0)
    prev_vol = prev.get("sessions", 0) * prev.get("ctr", 0) * prev.get("cvr", 0)
    vol_dlog = _safe_ln(cur_vol) - _safe_ln(prev_vol)
    price_dlog = _safe_ln(cur.get("aov", 0)) - _safe_ln(prev.get("aov", 0))
    total = vol_dlog + price_dlog
    return {
        "volume": round(cur_vol, 2),
        "volume_prev": round(prev_vol, 2),
        "volume_change": round((cur_vol / prev_vol - 1) if prev_vol else 0.0, 6),
        "price_change": round((cur.get("aov", 0) / prev.get("aov", 0) - 1) if prev.get("aov") else 0.0, 6),
        "volume_weight": round(vol_dlog / total, 6) if total else 0.0,
        "price_weight": round(price_dlog / total, 6) if total else 0.0,
        "volume_impact_gmv": round((vol_dlog / total) * total_delta, 2) if total else 0.0,
        "price_impact_gmv": round((price_dlog / total) * total_delta, 2) if total else 0.0,
    }


def shapley_decompose(cur: dict[str, float], prev: dict[str, float]) -> dict:
    """乘法模型的精确 Shapley 分解，用于校验对数分解的主导因子是否一致。

    v(S) = 集合 S 内取本期因子、其余取上期因子的 GMV。
    Shapley 值之和严格等于 GMV 变化量。
    """
    keys = list(FACTOR_LABELS)
    n = len(keys)

    def value(subset: set[str]) -> float:
        v = 1.0
        for k in keys:
            v *= cur.get(k, 0.0) if k in subset else prev.get(k, 0.0)
        return v

    total = value(set(keys)) - value(set())
    out = {}
    for k in keys:
        others = [x for x in keys if x != k]
        s = 0.0
        for r in range(len(others) + 1):
            weight = math.factorial(r) * math.factorial(n - r - 1) / math.factorial(n)
            for combo in combinations(others, r):
                subset = set(combo)
                s += weight * (value(subset | {k}) - value(subset))
        out[k] = s
    return {
        "method": "shapley",
        "total_gmv_delta": round(total, 2),
        "factors": {
            k: {"impact_gmv": round(v, 2), "weight": round(v / total, 6) if total else 0.0}
            for k, v in out.items()
        },
    }


def method_consistency(log_res: dict, shap_res: dict) -> dict:
    """两种分解方法的一致性：主导因子是否一致、排序是否一致。"""
    log_rank = sorted(log_res["factors"], key=lambda x: -abs(x["impact_gmv"]))
    shap_items = sorted(shap_res["factors"].items(), key=lambda x: -abs(x[1]["impact_gmv"]))
    log_order = [f["key"] for f in log_rank]
    shap_order = [k for k, _ in shap_items]
    dominant_match = log_order[0] == shap_order[0]
    # 逐因子比对正负号：这里必须按因子 key 对应，不能按下标对应（下标是排序后的顺序，两边不同）
    same_sign = all(
        (f["impact_gmv"] >= 0) == (shap_res["factors"][f["key"]]["impact_gmv"] >= 0)
        for f in log_res["factors"] if f["key"] in shap_res["factors"]
    )
    return {
        "dominant_factor_log": log_order[0],
        "dominant_factor_shapley": shap_order[0],
        "dominant_match": dominant_match,
        "sign_match": same_sign,
        "order_log": log_order,
        "order_shapley": shap_order,
    }


def strip_industry(self_change: float, market_growth: float) -> dict:
    """剥离行业因素：自身超额增长 = (1+自身) / (1+大盘) - 1。"""
    excess = (1 + self_change) / (1 + market_growth) - 1 if market_growth != -1 else 0.0
    return {
        "self_change": round(self_change, 6),
        "market_growth": round(market_growth, 6),
        "excess_change": round(excess, 6),
        "conclusion": "行业性下滑" if abs(excess) < 0.02 else ("自身问题为主" if excess < 0 else "跑赢大盘"),
    }


# ------------------------------------------------------------------ 问题清单
def _p_level(score: float, top: float) -> str:
    if top <= 0:
        return "P2"
    ratio = score / top
    if ratio >= 0.75:
        return "P0"
    if ratio >= 0.3:
        return "P1"
    return "P2"


def build_issues(
    windows: dict,
    attribution: dict,
    structures: list[dict],
    competitor: dict,
    plan_diag: list[dict],
    period_label: dict,
) -> list[dict]:
    """把三轨结论汇成一张带优先级、带证据、带影响金额的问题清单。

    这张清单是诊断 Agent 的出口，也是投放 Agent 的入口——下游不重新理解业务。
    """
    cur, prev = windows["cur"], windows["prev"]
    issues: list[dict] = []
    factor_by_key = {f["key"]: f for f in attribution["factors"]}

    # 漏斗轨：流量 / 转化 / 客单价
    for key, title_tpl, hint in (
        ("sessions", "{shop} 流量下滑，会话数 {chg}", "检查付费流量计划出价是否低于市场水位，以及自然流量是否被活动分流"),
        ("ctr", "点击率下滑，素材与人群匹配度下降", "更换主图/卖点，重跑人群包"),
        ("cvr", "转化率下滑，详情页与价格竞争力不足", "检查落地页与价格带，补齐缺失价格带商品"),
        ("aov", "客单价下滑，高价值商品占比下降", "上调主推款价格带或做组合装"),
    ):
        f = factor_by_key.get(key)
        if not f or f["weight"] >= -0.15:
            continue
        issues.append(
            {
                "track": "funnel",
                "dimension": "漏斗",
                "title": title_tpl.format(shop="", chg=f"{f['change']:.1%}") if key == "sessions" else title_tpl,
                "detail": f"{f['label']}本期 {f['cur']:.4g} / 上期 {f['prev']:.4g}，变化 {f['change']:.1%}，"
                          f"对 GMV 的贡献 {f['weight']:.1%}（{f['impact_gmv']:,.0f} 元）。",
                "impact_gmv": abs(f["impact_gmv"]),
                "intervenability": 0.9 if key == "sessions" else 0.7,
                "evidence": [
                    {"metric": f["label"], "window": period_label["cur"], "value": round(f["cur"], 4), "baseline": round(f["prev"], 4)},
                    {"metric": "贡献占比", "window": period_label["cur"], "value": round(f["weight"], 4), "baseline": 0},
                ],
                "action_hint": hint,
            }
        )

    # 结构轨：找出份额跌幅最大的两个桶
    dropped = []
    for dim in structures:
        for b in dim["buckets"]:
            if b["delta"] <= -0.03:
                dropped.append((dim, b))
    dropped.sort(key=lambda x: x[1]["delta"])
    for dim, b in dropped[:2]:
        issues.append(
            {
                "track": "structure",
                "dimension": dim["title"],
                "title": f"{dim['title']}：{b['bucket']} 份额下滑 {abs(b['delta']):.1%}",
                "detail": f"{b['bucket']} 占比由 {b['prev']:.1%} 降至 {b['cur']:.1%}，GMV 减少 {abs(b['gmv_delta']):,.0f} 元。",
                "impact_gmv": abs(b["gmv_delta"]),
                "intervenability": 0.65,
                "evidence": [
                    {"metric": f"{dim['title']}·{b['bucket']}", "window": period_label["cur"], "value": round(b["cur"], 4), "baseline": round(b["prev"], 4)}
                ],
                "action_hint": "补齐该结构缺口：调整商品/价格带/人群包，或在投放侧换人群定向",
            }
        )

    # 竞品轨：份额被抢或跑输大盘
    self_item = competitor.get("self")
    if self_item and self_item["share_delta"] < -0.002:
        issues.append(
            {
                "track": "competitor",
                "dimension": "竞品/大盘",
                "title": f"类目份额由 {self_item['share_prev']:.2%} 降至 {self_item['share_cur']:.2%}",
                "detail": f"同期同类站点整体增长 {competitor['market_growth']:.1%}，本店 {self_item['growth']:.1%}，"
                          f"可判定为自身问题而非行业问题。",
                "impact_gmv": round(abs(self_item["share_delta"]) * sum(p["gmv_cur"] for p in competitor["peers"]), 2),
                "intervenability": 0.55,
                "evidence": [
                    {"metric": "类目份额", "window": period_label["cur"], "value": round(self_item["share_cur"], 4), "baseline": round(self_item["share_prev"], 4)},
                    {"metric": "同类站点增速", "window": period_label["cur"], "value": round(competitor["market_growth"], 4), "baseline": 0},
                ],
                "action_hint": "对标份额上升的同站点，检查其价格动作与投放节奏",
            }
        )

    # 投放轨：规则命中的计划级问题
    for d in plan_diag:
        if not d["violations"]:
            continue
        impacts = sum(d.get("loss_estimate", 0.0) for _ in [0])
        issues.append(
            {
                "track": "ads",
                "dimension": "投放",
                "title": f"计划 {d['plan_id']}（{d['name']}）命中 {len(d['violations'])} 条规则",
                "detail": "；".join(v["message"] for v in d["violations"]),
                "impact_gmv": round(abs(impacts), 2),
                "intervenability": 0.95,
                "evidence": [
                    {"metric": v["rule"], "window": period_label["cur"], "value": v.get("value"), "baseline": v.get("threshold")}
                    for v in d["violations"]
                ],
                "action_hint": "按规则建议调整出价/预算/频控，超阈值走人工确认",
                "plan_id": d["plan_id"],
            }
        )

    # 排序 & 定级
    for i in issues:
        i["score"] = round(i["impact_gmv"] * i["intervenability"], 2)
    issues.sort(key=lambda x: -x["score"])
    top = issues[0]["score"] if issues else 0
    for idx, i in enumerate(issues, 1):
        i["id"] = f"ISS-{idx:02d}"
        i["priority"] = _p_level(i["score"], top)
        i["impact_gmv"] = round(i["impact_gmv"], 2)
    return issues


def attribution_summary(attribution: dict, industry: dict, windows: dict) -> str:
    """归因结论的可复算摘要（不带任何模型措辞），模型只负责转述成话术。"""
    f = {x["key"]: x for x in attribution["factors"]}
    cur, prev = windows["cur"], windows["prev"]
    change = cur.gmv / prev.gmv - 1 if prev.gmv else 0.0
    return (
        f"本期 GMV {cur.gmv:,.0f}，环比 {change:.1%}；"
        f"流量贡献 {f['sessions']['weight']:.0%}，点击率 {f['ctr']['weight']:.0%}，"
        f"转化率 {f['cvr']['weight']:.0%}，客单价 {f['aov']['weight']:.0%}；"
        f"同类站点整体 {industry['market_growth']:.1%}，本店超额 {industry['excess_change']:.1%}。"
    )
