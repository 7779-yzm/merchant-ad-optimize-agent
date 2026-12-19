# -*- coding: utf-8 -*-
"""Agent 层 · 素材 Agent（7 个节点）。

它不串在诊断链上，是并行供给：最后并进投放的「调整方案」。
生成失败或不合规时只标「本次无素材建议」，投放照常走。
"""
from __future__ import annotations

from app.agents.base import NodeContext, NodeResult, node
from app.capability import creative as creative_cap


@node("C1")
def brief(state: dict, ctx: NodeContext) -> NodeResult:
    products = ctx.mcp.call("product_catalog", "search_product", {"shop_id": ctx.shop.shop_id, "limit": 3})["result"]["products"]
    creatives = ctx.mcp.call("creative_library", "search_creative",
                             {"shop_id": ctx.shop.shop_id, "query": "节日礼盒 主图 卖点", "top_k": 3})["result"]
    ctx.tool_traces.extend(ctx.mcp.traces)
    ctx.mcp.traces.clear()
    structures = state.get("tracks", {}).get("structure", {}).get("dims", [])
    data = creative_cap.build_brief(ctx.shop, state.get("issues", []), products, structures)
    data["retrieved"] = creatives
    patch = {"creative": {"brief": data, "retrieved": creatives["creatives"], "status": "running"}}
    summary = f"素材 Brief：围绕 {len(data['issues'])} 个问题、{len(products)} 个主推商品，复用 {len(creatives['creatives'])} 条历史素材"
    return NodeResult(patch=patch, summary=summary, view={"brief": data})


@node("C2")
def selling_point(state: dict, ctx: NodeContext) -> NodeResult:
    brief = state["creative"]["brief"]
    points = creative_cap.build_selling_points(brief["hero_products"], state.get("issues", []))
    base = "；".join(f"{p['angle']}：{p['text']}" for p in points)
    text, degraded = ctx.llm(
        "selling_point",
        f"基于这些事实写 3 条卖点，每条不超过 24 字，不得使用极限词：\n{base}",
        lambda: base,
    )
    patch = {"creative": {"selling_points": points, "selling_point_text": text}}
    summary = f"卖点提炼：{len(points)} 条，{'模板' if degraded else '模型'}生成"
    return NodeResult(patch=patch, summary=summary, degraded=degraded,
                      note="模型不可用，走模板" if degraded else "")


@node("C3")
def audience_match(state: dict, ctx: NodeContext) -> NodeResult:
    structures = state.get("tracks", {}).get("structure", {}).get("dims", [])
    match = creative_cap.build_audience_match(structures, state.get("issues", []))
    base = "；".join(f"{m['audience']}（占比 {m['share']:.1%}）：{m['hook']}" for m in match)
    text, degraded = ctx.llm(
        "selling_point",
        f"把下面的人群与卖点匹配整理成投放定向建议，保留原始占比数字：\n{base}",
        lambda: base,
    )
    patch = {"creative": {"audience_match": match, "audience_text": text}}
    summary = f"人群匹配：{len(match)} 类人群给出钩子"
    return NodeResult(patch=patch, summary=summary, degraded=degraded)


@node("C4")
def main_image(state: dict, ctx: NodeContext) -> NodeResult:
    brief = state["creative"]["brief"]
    copies = creative_cap.build_main_image_copy(ctx.shop, brief["hero_products"], state["creative"].get("selling_points", []))
    base = " / ".join(f"{c['version']}:{c['headline']}|{c['subline']}|{c['cta']}" for c in copies)
    text, degraded = ctx.llm(
        "copywriting",
        f"把下面三版主图文案润色，保持价格与品类事实不变，不得使用极限词：\n{base}",
        lambda: base,
    )
    patch = {"creative": {"main_image": copies, "main_image_text": text}}
    summary = f"主图文案：3 版（A/B/C），{'模板' if degraded else '模型'}生成"
    return NodeResult(patch=patch, summary=summary, degraded=degraded)


@node("C5")
def video_script(state: dict, ctx: NodeContext) -> NodeResult:
    brief = state["creative"]["brief"]
    script = creative_cap.build_video_script(ctx.shop, brief["hero_products"], state["creative"].get("selling_points", []))
    base = " / ".join(f"{s['t']}:{s['visual']}-{s['voiceover']}" for s in script["shots"])
    text, degraded = ctx.llm(
        "copywriting",
        f"把下面的分镜脚本整理成可直接拍摄的脚本，保留时间轴：\n{base}",
        lambda: base,
    )
    patch = {"creative": {"video_script": script, "video_text": text}}
    summary = f"短视频脚本：{len(script['shots'])} 个分镜，{script['duration_seconds']} 秒"
    return NodeResult(patch=patch, summary=summary, degraded=degraded)


@node("C6")
def ab_plan(state: dict, ctx: NodeContext) -> NodeResult:
    cr = state["creative"]
    plan = creative_cap.build_ab_plan(state.get("issues", []), {"main_image": cr.get("main_image", [])})
    patch = {"creative": {"ab_plan": plan}}
    summary = f"A/B 方案：测试变量「{plan['variable']}」，{plan['duration_days']} 天，样本下限 {plan['min_sample']}"
    return NodeResult(patch=patch, summary=summary)


@node("C7")
def compliance(state: dict, ctx: NodeContext) -> NodeResult:
    cr = state["creative"]
    texts = [cr.get("selling_point_text", ""), cr.get("main_image_text", ""), cr.get("video_text", "")]
    texts += [c["headline"] for c in cr.get("main_image", [])]
    audit = ctx.http.creative_audit(texts)["data"]
    ctx.tool_traces.extend(ctx.http.traces)
    ctx.http.traces.clear()
    patch = {"creative": {"compliance": audit, "status": "ready" if audit["passed"] else "rejected"}}
    if not audit["passed"]:
        patch["creative"]["note"] = "本次无素材建议：命中禁用词，投放照常走"
        return NodeResult(patch=patch, summary=f"合规校验未通过（命中 {len(audit['hits'])} 处），本次无素材建议",
                          status="degraded", degraded=True, note="素材被拦截，不影响投放主链")
    summary = f"合规校验通过，共检查 {audit['checked']} 段文案"
    return NodeResult(patch=patch, summary=summary, view={"compliance": audit})
