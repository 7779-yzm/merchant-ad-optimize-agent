# -*- coding: utf-8 -*-
"""接入层 · HTTP 接口。

约定：
- 所有接口都按 shop_id 做数据隔离，按 scope 做权限隔离；
- 诊断过程走 SSE 流式返回，节点事件与状态快照分离，前端可以只渲染节点流；
- 报告、审计、评测都是读接口，不改状态。
"""
from __future__ import annotations

import json
import time
from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import desc, select

from app.api.auth import Principal, ROLE_NAMES, check_shop, create_token, current_principal, decode_token, \
    require_scope
from app.capability import evaluation, metrics
from app.capability.plans import load_plan_metrics
from app.db.base import get_db
from app.db.models import Approval, AuditLog, Execution, LlmTrace, MemoryItem, Readback, Run, Shop, Thread, \
    ToolTrace
from app.graph.runtime import runtime
from app.policy import CATEGORY_BENCHMARKS, DEGRADATION_LEVELS, MONEY_NODES, NODE_META, ORCH, RULES
from app.settings import settings

router = APIRouter(prefix="/api")

_eval_cache: dict[str, tuple[float, dict]] = {}


# ------------------------------------------------------------------ 请求体
class LoginReq(BaseModel):
    role: str = Field(default="merchant", pattern="^(merchant|operator)$")
    shop_id: str | None = None


class RefreshReq(BaseModel):
    refresh_token: str


class DegradationReq(BaseModel):
    http_rate_limit: bool = False
    vector_timeout: bool = False
    llm_unavailable: bool = False
    track_missing: str | None = None


class RunReq(BaseModel):
    shop_id: str
    mode: str = Field(default="prod", pattern="^(prod|demo)$")
    degradation: DegradationReq = Field(default_factory=DegradationReq)


class DecisionReq(BaseModel):
    decision: str = Field(pattern="^(approved|rejected)$")
    reason: str = ""
    max_change_pct: float = 20.0


class BatchReq(BaseModel):
    shop_ids: list[str]
    mode: str = "prod"


# ------------------------------------------------------------------ 鉴权
@router.post("/auth/login")
def login(req: LoginReq, db=Depends(get_db)):
    shops = db.execute(select(Shop).order_by(Shop.shop_id)).scalars().all()
    if not shops:
        raise HTTPException(status_code=503, detail="数据未初始化，请先执行 python -m app.pipeline.bootstrap")
    if req.role == "merchant":
        shop_id = req.shop_id or shops[0].shop_id
        if not any(s.shop_id == shop_id for s in shops):
            raise HTTPException(status_code=404, detail="店铺不存在")
        user_id = f"M-{shop_id}"
    else:
        shop_id = None
        user_id = "OP-DEMO-001"
    access = create_token(user_id, req.role, shop_id, "access")
    refresh = create_token(user_id, req.role, shop_id, "refresh")
    db.add(AuditLog(actor=user_id, actor_role=req.role, action="auth.login",
                    resource=shop_id or "all", detail={"role_name": ROLE_NAMES[req.role]}))
    return {
        "access": access,
        "refresh": refresh,
        "identity": {"user_id": user_id, "role": req.role, "role_name": ROLE_NAMES[req.role], "shop_id": shop_id},
    }


@router.post("/auth/refresh")
def refresh(req: RefreshReq):
    payload = decode_token(req.refresh_token, expect="refresh")
    access = create_token(payload["sub"], payload["role"], payload.get("shop_id"), "access")
    return {"access": access}


@router.get("/auth/me")
def me(principal: Principal = Depends(current_principal)):
    return {"user_id": principal.user_id, "role": principal.role, "role_name": ROLE_NAMES[principal.role],
            "shop_id": principal.shop_id, "scopes": principal.scopes}


# ------------------------------------------------------------------ 店铺
@router.get("/shops")
def list_shops(principal: Principal = Depends(require_scope("diagnosis:read")), db=Depends(get_db)):
    shops = db.execute(select(Shop).order_by(Shop.shop_id)).scalars().all()
    visible = [s for s in shops if principal.can_access_shop(s.shop_id)]
    overview = {o["shop_id"]: o for o in metrics.multi_shop_overview(db, visible)}
    last_runs = {}
    for s in visible:
        row = db.execute(select(Run).where(Run.shop_id == s.shop_id).order_by(desc(Run.created_at)).limit(1)).scalar_one_or_none()
        last_runs[s.shop_id] = {"run_id": row.run_id, "status": row.status,
                                "created_at": row.created_at.isoformat()} if row else None
    out = []
    for s in visible:
        o = overview.get(s.shop_id, {})
        out.append({
            **o,
            "scale": s.scale,
            "operator_id": s.operator_id,
            "daily_budget_cap": s.daily_budget_cap,
            "last_run": last_runs.get(s.shop_id),
        })
    return {"shops": out, "count": len(out)}


@router.get("/shops/{shop_id}/overview")
def shop_overview(shop_id: str, principal: Principal = Depends(require_scope("diagnosis:read")), db=Depends(get_db)):
    check_shop(principal, shop_id)
    shop = db.get(Shop, shop_id)
    if not shop:
        raise HTTPException(status_code=404, detail="店铺不存在")
    windows = metrics.build_windows(db, shop_id)
    return {
        "shop": {"shop_id": shop.shop_id, "name": shop.name, "category": shop.category,
                 "site": shop.site_country, "currency": shop.currency, "cap": shop.daily_budget_cap},
        "windows": {k: v.as_dict() for k, v in windows.items()},
        "funnel": metrics.funnel(windows["cur"]),
        "structures": metrics.structure_dims(db, shop_id),
    }


@router.get("/shops/{shop_id}/trend")
def shop_trend(shop_id: str, days: int = 21, principal: Principal = Depends(require_scope("diagnosis:read")),
               db=Depends(get_db)):
    check_shop(principal, shop_id)
    shop = db.get(Shop, shop_id)
    if not shop:
        raise HTTPException(status_code=404, detail="店铺不存在")
    return {"shop_id": shop_id, "currency": shop.currency, "days": days,
            "points": metrics.daily_series(db, shop_id, days)}


@router.get("/shops/{shop_id}/plans")
def shop_plans(shop_id: str, principal: Principal = Depends(require_scope("diagnosis:read")), db=Depends(get_db)):
    check_shop(principal, shop_id)
    periods = metrics.resolve_periods(db, shop_id)
    start, end = periods["cur"]
    plans = load_plan_metrics(db, shop_id, start, end)
    from app.tools import rule_engine
    shop = db.get(Shop, shop_id)
    rule_engine.diagnose_all(plans, shop.daily_budget_cap)
    return {"plans": [p.as_dict() | {"violations": p.violations} for p in plans],
            "window": [start.isoformat(), end.isoformat()]}


# ------------------------------------------------------------------ 运行
@router.post("/runs")
def create_run(req: RunReq, principal: Principal = Depends(require_scope("diagnosis:read")), db=Depends(get_db)):
    check_shop(principal, req.shop_id)
    degradation = req.degradation.model_dump()
    if degradation.get("track_missing") not in (None, "funnel", "structure", "competitor"):
        raise HTTPException(status_code=400, detail="track_missing 只能是 funnel / structure / competitor")
    info = runtime.create_run(req.shop_id, req.mode, degradation, principal.user_id)
    db.add(AuditLog(actor=principal.user_id, actor_role=principal.role, action="run.create",
                    resource=info["run_id"], detail={"shop_id": req.shop_id, "mode": req.mode, "degradation": degradation}))
    return {**info, "degradation": degradation}


@router.get("/runs/{run_id}/stream")
def stream_run(run_id: str, principal: Principal = Depends(current_principal)):
    state = runtime.load_state(run_id)
    if not state:
        raise HTTPException(status_code=404, detail="run 不存在")
    check_shop(principal, state["shop_id"])

    def gen():
        yield f"data: {json.dumps({'type': 'connected', 'run_id': run_id}, ensure_ascii=False)}\n\n"
        for event in runtime.stream(run_id):
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"})


@router.get("/runs/{run_id}/state")
def run_state(run_id: str, principal: Principal = Depends(current_principal)):
    state = runtime.load_state(run_id)
    if not state:
        raise HTTPException(status_code=404, detail="run 不存在")
    check_shop(principal, state["shop_id"])
    return state


@router.get("/runs/{run_id}/report")
def run_report(run_id: str, principal: Principal = Depends(current_principal)):
    state = runtime.load_state(run_id)
    if not state:
        raise HTTPException(status_code=404, detail="run 不存在")
    check_shop(principal, state["shop_id"])
    diag = state.get("diagnosis", {})
    ads = state.get("ads", {})
    return {
        "run_id": run_id,
        "shop_id": state["shop_id"],
        "thread_id": state["thread_id"],
        "round": state.get("round"),
        "status": state.get("status"),
        "overview": diag.get("overview", {}),
        "data_source": diag.get("data_source", {}),
        "caliber": diag.get("caliber", {}),
        "funnel": diag.get("funnel", []),
        "structures": state.get("tracks", {}).get("structure", {}).get("dims", []),
        "competitor": state.get("tracks", {}).get("competitor", {}).get("compare", {}),
        "industry": diag.get("industry", {}),
        "attribution": diag.get("attribution", {}),
        "consistency": diag.get("consistency", {}),
        "narrative": diag.get("narrative", ""),
        "issues": state.get("issues", []),
        "evidence": diag.get("evidence", {}),
        "creative": state.get("creative", {}),
        "ads": {
            "plans": ads.get("plans", []),
            "diagnostics": ads.get("diagnostics", []),
            "proposals": ads.get("all_proposals", []),
            "budget_summary": ads.get("budget_summary", {}),
            "composed": ads.get("composed", {}),
            "executions": ads.get("executions", []),
            "readback": ads.get("readback", {}),
            "stoploss": ads.get("stoploss", {}),
            "settle": ads.get("settle", {}),
        },
        "approval": state.get("approval", {}),
        "degradations": state.get("degradations", []),
        "trace": state.get("trace", []),
        "rounds": state.get("rounds", []),
    }


@router.post("/runs/{run_id}/decision")
def decide(run_id: str, req: DecisionReq,
           principal: Principal = Depends(require_scope("approval:write")), db=Depends(get_db)):
    state = runtime.load_state(run_id)
    if not state:
        raise HTTPException(status_code=404, detail="run 不存在")
    check_shop(principal, state["shop_id"])
    if req.decision == "rejected" and not req.reason.strip():
        raise HTTPException(status_code=400, detail="驳回必须填写原因")
    info = runtime.decide(run_id, req.decision, req.reason, principal.user_id, principal.role,
                          {"max_change_pct": req.max_change_pct})
    db.add(AuditLog(actor=principal.user_id, actor_role=principal.role, action=f"approval.{req.decision}",
                    resource=run_id, detail={"shop_id": state["shop_id"], "reason": req.reason,
                                             "max_change_pct": req.max_change_pct}))
    return info


@router.get("/runs")
def list_runs(shop_id: str | None = None, limit: int = 20,
              principal: Principal = Depends(require_scope("diagnosis:read")), db=Depends(get_db)):
    stmt = select(Run).order_by(desc(Run.created_at)).limit(limit)
    if shop_id:
        check_shop(principal, shop_id)
        stmt = stmt.where(Run.shop_id == shop_id)
    runs = db.execute(stmt).scalars().all()
    runs = [r for r in runs if principal.can_access_shop(r.shop_id)]
    return {"runs": [
        {"run_id": r.run_id, "shop_id": r.shop_id, "thread_id": r.thread_id, "round": r.round,
         "status": r.status, "mode": r.mode, "cost_ms": r.cost_ms,
         "created_at": r.created_at.isoformat() if r.created_at else None,
         "degradation": r.degradation}
        for r in runs
    ]}


@router.get("/threads/{thread_id}/checkpoints")
def thread_checkpoints(thread_id: str, principal: Principal = Depends(require_scope("diagnosis:read")), db=Depends(get_db)):
    thread = db.get(Thread, thread_id)
    if not thread:
        raise HTTPException(status_code=404, detail="会话不存在")
    check_shop(principal, thread.shop_id)
    from app.graph.checkpointer import Checkpointer
    return {"thread_id": thread_id, "shop_id": thread.shop_id,
            "isolation_key": f"{thread.shop_id}::{thread_id}",
            "checkpoints": Checkpointer(db).history(thread_id)}


# ------------------------------------------------------------------ 批量
@router.post("/batch/runs")
def batch_runs(req: BatchReq, principal: Principal = Depends(require_scope("batch:run")), db=Depends(get_db)):
    infos = []
    for sid in req.shop_ids:
        check_shop(principal, sid)
        info = runtime.create_run(sid, req.mode, {}, principal.user_id)
        infos.append(info)
    db.add(AuditLog(actor=principal.user_id, actor_role=principal.role, action="batch.create",
                    resource=",".join(req.shop_ids), detail={"count": len(infos)}))
    return {"runs": infos, "note": "批量任务已创建，按 SSE 逐个订阅即可（同一家店并发跑批，人工只做结论审核）"}


# ------------------------------------------------------------------ 审计 / 追踪
@router.get("/runs/{run_id}/traces")
def run_traces(run_id: str, principal: Principal = Depends(current_principal), db=Depends(get_db)):
    state = runtime.load_state(run_id)
    if not state:
        raise HTTPException(status_code=404, detail="run 不存在")
    check_shop(principal, state["shop_id"])
    llm = db.execute(select(LlmTrace).where(LlmTrace.run_id == run_id).order_by(LlmTrace.id)).scalars().all()
    tools = db.execute(select(ToolTrace).where(ToolTrace.run_id == run_id).order_by(ToolTrace.id)).scalars().all()
    execs = db.execute(select(Execution).where(Execution.run_id == run_id).order_by(Execution.id)).scalars().all()
    reads = db.execute(select(Readback).where(Readback.run_id == run_id).order_by(Readback.id)).scalars().all()
    return {
        "llm": [{"node": t.node, "call_point": t.call_point, "model": t.model, "provider": t.provider,
                 "latency_ms": t.latency_ms, "status": t.status, "degraded": bool(t.degraded),
                 "tokens": t.prompt_tokens + t.completion_tokens} for t in llm],
        "tools": [{"node": t.node, "tool": t.tool, "layer": t.layer, "latency_ms": t.latency_ms,
                   "status": t.status, "degraded": bool(t.degraded), "detail": t.detail} for t in tools],
        "executions": [{"plan_id": e.plan_id, "action": e.action, "before": e.before_value, "after": e.after_value,
                        "status": e.status} for e in execs],
        "readbacks": [{"plan_id": r.plan_id, "predicted_roi": r.predicted_roi, "actual_roi": r.actual_roi,
                       "deviation_pct": r.deviation_pct, "spend": r.actual_spend} for r in reads],
    }


@router.get("/audit")
def audit(limit: int = 50, principal: Principal = Depends(require_scope("diagnosis:read")), db=Depends(get_db)):
    rows = db.execute(select(AuditLog).order_by(desc(AuditLog.id)).limit(limit)).scalars().all()
    return {"logs": [
        {"id": r.id, "ts": r.ts.isoformat(), "actor": r.actor, "role": r.actor_role, "role_name": ROLE_NAMES.get(r.actor_role, r.actor_role),
         "action": r.action, "resource": r.resource, "detail": r.detail}
        for r in rows
    ]}


@router.get("/approvals")
def approvals(limit: int = 20, principal: Principal = Depends(require_scope("diagnosis:read")), db=Depends(get_db)):
    rows = db.execute(select(Approval).order_by(desc(Approval.id)).limit(limit)).scalars().all()
    out = []
    for r in rows:
        if not principal.can_access_shop(r.shop_id):
            continue
        out.append({"id": r.id, "run_id": r.run_id, "shop_id": r.shop_id, "decision": r.decision,
                    "reason": r.reason, "actor": r.actor, "actor_role": r.actor_role,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                    "decided_at": r.decided_at.isoformat() if r.decided_at else None})
    return {"approvals": out}


# ------------------------------------------------------------------ 评测 / 记忆
@router.get("/eval")
def eval_overview(principal: Principal = Depends(require_scope("diagnosis:read")), db=Depends(get_db)):
    key = "eval"
    cached = _eval_cache.get(key)
    if cached and time.time() - cached[0] < 300:
        return cached[1]
    data = evaluation.overview(db)
    _eval_cache[key] = (time.time(), data)
    return data


@router.get("/memory")
def memory(shop_id: str | None = None, kind: str | None = None, limit: int = 30,
           principal: Principal = Depends(require_scope("diagnosis:read")), db=Depends(get_db)):
    stmt = select(MemoryItem).order_by(desc(MemoryItem.id)).limit(limit)
    if shop_id:
        check_shop(principal, shop_id)
        stmt = stmt.where(MemoryItem.shop_id == shop_id)
    if kind:
        stmt = stmt.where(MemoryItem.kind == kind)
    rows = db.execute(stmt).scalars().all()
    return {"items": [
        {"id": r.id, "shop_id": r.shop_id, "category": r.category, "kind": r.kind, "title": r.title,
         "content": r.content, "roi_lift_pct": r.roi_lift_pct, "tags": r.tags,
         "created_at": r.created_at.isoformat() if r.created_at else None}
        for r in rows
    ]}


# ------------------------------------------------------------------ 元信息
@router.get("/meta/architecture")
def architecture():
    agents = {"diagnose": "诊断 Agent", "creative": "素材 Agent", "ads": "投放 Agent"}
    nodes = [
        {"id": n[0], "name": n[1], "agent": n[2], "agent_name": agents[n[2]], "key": n[3], "kind": n[4],
         "money": n[0] in MONEY_NODES}
        for n in NODE_META
    ]
    return {
        "layers": [
            {"name": "接入层", "items": ["FastAPI", "SSE 流式", "JWT 双 token", "shop_id 隔离"]},
            {"name": "编排层", "items": ["StateGraph 状态机", "条件路由", "Checkpointer 断点续跑", "并行三轨"]},
            {"name": "Agent 层", "items": ["诊断 Agent 8 节点", "素材 Agent 7 节点", "投放 Agent 10 节点"]},
            {"name": "工具层", "items": ["规则引擎 6 类约束", "LLM 网关 5 调用点", "MCP 4 服务", "向量检索", "外部接口 6 个"]},
            {"name": "能力层", "items": ["指标口径", "归因分析", "预算与出价", "内容生成", "效果评测"]},
            {"name": "数据层", "items": ["shops / metrics", "graph_checkpoints", "threads / messages", "memory_items"]},
        ],
        "nodes": nodes,
        "node_count": len(nodes),
        "agent_counts": {a: sum(1 for n in nodes if n["agent"] == a) for a in agents},
        "money_nodes": sorted(MONEY_NODES),
        "rules": [{"code": k, **v} for k, v in RULES.items()],
        "orchestration": ORCH,
        "degradation": DEGRADATION_LEVELS,
        "benchmarks": CATEGORY_BENCHMARKS,
        "llm": {"model": settings.llm_model, "mode": "remote" if settings.llm_base_url else "offline_stub",
                "call_points": ["归因解释", "策略建议", "卖点提炼", "文案", "复盘总结"]},
    }


@router.get("/meta/dictionary")
def dictionary():
    return {
        "data_sources": [
            {"name": "UCI Online Retail", "rows": "541,909", "url": "https://archive.ics.uci.edu/dataset/352/online+retail",
             "usage": "GMV、订单、客单价、复购、商品/价格带/客群/订单规模结构、站点份额"},
            {"name": "UCI Online Shoppers Purchasing Intention", "rows": "12,330",
             "url": "https://archive.ics.uci.edu/dataset/468/online+shoppers+purchasing+intention+dataset",
             "usage": "会话级浏览率与转化率（按月 × 新老客），用于反推会话数"},
            {"name": "SellerApp《The State of Amazon Advertising 2026》", "rows": "12 类目基准",
             "url": "https://www.sellerapp.com/assets/new/advertising/sellerapp-benchmark-report-2026.pdf",
             "usage": "类目 CTR / CPC / CVR / ROAS 水位，用于校准出价上下限与目标 ROI"},
        ],
        "derived": [
            {"field": "会话数 sessions", "formula": "支付订单 ÷ 会话转化率（真实按月 × 新老客）",
             "note": "平台只提供订单，不提供曝光；这是行业里常见的逆漏斗建模"},
            {"field": "有商品页浏览的会话 product_views", "formula": "会话数 × 真实浏览率（ProductRelated>0 占比）"},
            {"field": "计划点击/消耗", "formula": "覆盖订单 ÷ 计划转化率 × 基准 CPC（USD→GBP 0.79）"},
            {"field": "计划出价", "formula": "基准 CPC × 档位系数，属于商户设置值"},
        ],
        "metrics": {
            "GMV": "支付成功订单数 × 客单价",
            "客单价": "GMV ÷ 支付成功订单数",
            "点击率": "有商品页浏览的会话 ÷ 会话数",
            "转化率": "支付成功订单 ÷ 有商品页浏览的会话",
            "复购率": "复购订单 ÷ 支付成功订单（不参与乘积，避免重复计算）",
            "恒等式": "GMV ≡ 会话 × 点击率 × 转化率 × 客单价",
        },
        "periods": {"cur": "最新 7 天", "prev": "前 7 天", "yoy": "去年同期 7 天"},
        "disclaimer": "演示环境连接的是公开脱敏数据集，用于验证整条链路；生产环境同一套代码接平台 OpenAPI。",
    }


@router.get("/meta/health")
def health(db=Depends(get_db)):
    shops = db.execute(select(Shop)).scalars().all()
    return {"status": "ok", "app": settings.app_name, "version": settings.app_version,
            "shops": len(shops), "llm_mode": "remote" if settings.llm_base_url else "offline_stub",
            "db": settings.db_url.split("///")[-1], "time": date.today().isoformat()}
