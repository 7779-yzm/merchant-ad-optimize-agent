# -*- coding: utf-8 -*-
"""编排层 · 状态图运行时。

与 LangGraph 的对应关系：
    StateGraph        → PHASES（固定节点序列 + 并行组）
    add_conditional_edges → 审批拦截 / 驳回回退 / 24h 偏离回流 三处分支
    Checkpointer      → graph/checkpointer.py（每个节点落一份 DB 快照）
    interrupt()       → A6 审批拦截，挂起后由 /api/runs/{id}/decision 唤醒

并行：三轨（D3/D4/D5）与素材 Agent 各自在线程里跑，事件通过队列回流给 SSE，
状态合并统一在编排线程内完成，避免并发写状态。
"""
from __future__ import annotations

import queue
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from app.agents.base import NodeContext, NodeResult, get_node
from app.agents import ads as ads_agent  # noqa: F401  注册 25 个节点
from app.agents import creative as creative_agent  # noqa: F401
from app.agents import diagnose as diagnose_agent  # noqa: F401
from app.db.base import session_scope
from app.db.models import Approval, Execution, LlmTrace, Message, Readback, Run, Shop, ToolTrace
from app.graph.checkpointer import Checkpointer
from app.graph.state import merge_patch, new_state, summarize_state
from app.settings import settings
from app.tools.llm_gateway import gateway
from app.tools.mcp_client import McpClient
from app.tools.external_api import ExternalApiClient
from app.tools.vector_store import VectorStore

PHASE_1 = ["D1", "D2", ["D3", "D4", "D5"], "D6", "D7", "D8"]
CREATIVE_CHAIN = ["C1", "C2", "C3", "C4", "C5", "C6", "C7"]
PHASE_ADS = ["A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8", "A9", "A10"]
ALL_NODES = ["D1", "D2", "D3", "D4", "D5", "D6", "D7", "D8"] + CREATIVE_CHAIN + PHASE_ADS


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class GraphRuntime:
    def __init__(self) -> None:
        self._locks: dict[str, threading.Lock] = {}

    def lock(self, run_id: str) -> threading.Lock:
        return self._locks.setdefault(run_id, threading.Lock())

    # ------------------------------------------------------------- 创建
    def create_run(self, shop_id: str, mode: str, degradation: dict, actor: str) -> dict:
        run_id = f"R{uuid.uuid4().hex[:10].upper()}"
        thread_id = f"T{shop_id}-{run_id}"
        with session_scope() as s:
            shop = s.get(Shop, shop_id)
            if not shop:
                raise ValueError(f"店铺不存在: {shop_id}")
            run = Run(
                run_id=run_id, shop_id=shop_id, thread_id=thread_id, round=1,
                status="pending", mode=mode, degradation=degradation, created_by=actor,
            )
            s.add(run)
            Checkpointer(s).bind_thread(thread_id, shop_id, run_id)
            state = new_state(run_id, shop_id, thread_id, 1, mode, degradation)
            state["status"] = "pending"
            Checkpointer(s).save(run_id, thread_id, 0, "INIT", state)
        return {"run_id": run_id, "thread_id": thread_id, "shop_id": shop_id}

    # ------------------------------------------------------------- 读取
    def load_state(self, run_id: str) -> dict | None:
        with session_scope() as s:
            run = s.get(Run, run_id)
            if not run:
                return None
            state, _node, _seq = Checkpointer(s).latest(run.thread_id)
            return state

    # ------------------------------------------------------------- 事件流
    def stream(self, run_id: str):
        q: queue.Queue = queue.Queue()
        worker = threading.Thread(target=self._drive, args=(run_id, q), daemon=True)
        worker.start()
        while True:
            item = q.get()
            if item is None:
                break
            yield item

    # ------------------------------------------------------------- 审批
    def decide(self, run_id: str, decision: str, reason: str, actor: str, role: str, scope: dict | None = None) -> dict:
        with session_scope() as s:
            run = s.get(Run, run_id)
            if not run:
                raise ValueError("run 不存在")
            ckpt = Checkpointer(s)
            state, _node, _seq = ckpt.latest(run.thread_id)
            if not state:
                raise ValueError("没有可用的检查点")
            approval = state.setdefault("approval", {})
            payload = approval.get("payload", {})
            approval["decision"] = decision
            approval["reason"] = reason
            approval["actor"] = actor
            approval["role"] = role
            approval["decided_at"] = _now()
            approval["scope"] = scope or {"max_change_pct": 20.0}
            approval["gate"] = "approved" if decision == "approved" else "rejected"
            run.status = "running" if decision == "approved" else "rejected"
            row = s.execute(
                Approval.__table__.select().where(Approval.run_id == run_id).order_by(Approval.id.desc()).limit(1)
            ).first()
            if row:
                rec = s.get(Approval, row.id)
                rec.decision = decision
                rec.reason = reason
                rec.actor = actor
                rec.actor_role = role
                rec.decided_at = datetime.now(timezone.utc).replace(tzinfo=None)
            ckpt.save(run_id, run.thread_id, state["seq"], "DECISION", state)
        return {"run_id": run_id, "decision": decision}

    # ------------------------------------------------------------- 驱动
    def _drive(self, run_id: str, q: queue.Queue) -> None:
        lock = self.lock(run_id)
        if not lock.acquire(blocking=False):
            q.put({"type": "error", "message": "该会话正在执行中，请勿重复订阅"})
            q.put(None)
            return
        try:
            with session_scope() as s:
                run = s.get(Run, run_id)
                if not run:
                    q.put({"type": "error", "message": "run 不存在"})
                    q.put(None)
                    return
                state, _node, seq = Checkpointer(s).latest(run.thread_id)
                if not state:
                    state = new_state(run_id, run.shop_id, run.thread_id, 1, run.mode, run.degradation or {})
                state.setdefault("completed", [])
                state["status"] = "running"
                run.status = "running"
                shop = s.get(Shop, run.shop_id)
                if not shop:
                    q.put({"type": "error", "message": "店铺不存在"})
                    q.put(None)
                    return
                q.put({"type": "run_started", "run_id": run_id, "thread_id": run.thread_id,
                       "shop": {"shop_id": shop.shop_id, "name": shop.name, "category": shop.category,
                                "site": shop.site_country, "currency": shop.currency},
                       "round": state.get("round", 1), "ts": _now()})

            t_start = time.perf_counter()
            while True:
                status = self._phase_diagnose(run_id, state, q)
                if status in ("interrupt", "rejected", "error"):
                    self._finish(run_id, state, status, q, t_start)
                    return
                status = self._phase_ads(run_id, state, q)
                if status in ("interrupt", "rejected", "error"):
                    self._finish(run_id, state, status, q, t_start)
                    return
                if state.get("ads", {}).get("next_round") and state.get("round", 1) < settings.max_rounds:
                    state["round"] = state.get("round", 1) + 1
                    state["completed"] = []
                    state["ads"]["next_round"] = False
                    state.setdefault("rounds", []).append(
                        {"round": state["round"] - 1, "deviation_pct": state["ads"].get("readback", {}).get("deviation_pct"),
                         "action": "触发二次诊断"}
                    )
                    q.put({"type": "round_start", "round": state["round"], "ts": _now(),
                           "reason": "24h 回读偏离超阈值，触发二次诊断"})
                    continue
                break

            self._finish(run_id, state, "ok", q, t_start)
        except Exception as exc:  # noqa: BLE001 编排异常必须留痕
            q.put({"type": "error", "message": f"{type(exc).__name__}: {exc}", "trace": traceback.format_exc()[-1200:]})
            q.put(None)
        finally:
            lock.release()

    # ------------------------------------------------------------- 阶段一
    def _phase_diagnose(self, run_id: str, state: dict, q: queue.Queue) -> str:
        seq = state.get("seq", 0)
        for step in PHASE_1:
            if isinstance(step, list):
                pending = [n for n in step if n not in state["completed"]]
                if not pending:
                    continue
                results = self._run_parallel(pending, state, q)
                for nid, res in results:
                    if res is None:
                        return "error"
                    merge_patch(state, res.patch)
                    state["completed"].append(nid)
                seq = self._persist(run_id, state, "PARALLEL-" + pending[-1])
                q.put({"type": "state", "seq": seq, "state": summarize_state(state), "ts": _now()})
                continue
            if step in state["completed"]:
                continue
            res = self._exec_node(step, state, q, seq)
            if res is None:
                return "error"
            merge_patch(state, res.patch)
            state["completed"].append(step)
            seq = self._persist(run_id, state, step)
            if state.get("status") == "succeeded":
                return "ok"
        return "ok"

    # ------------------------------------------------------------- 阶段二
    def _phase_ads(self, run_id: str, state: dict, q: queue.Queue) -> str:
        seq = state.get("seq", 0)
        # 素材 Agent 与投放前四步并行
        creative_done = all(n in state["completed"] for n in CREATIVE_CHAIN)
        local: dict | None = None
        creative_thread = None

        if not creative_done:
            local = {"state": None, "results": []}

            def _run_creative():
                local_state = dict(state)
                local_state["creative"] = dict(state.get("creative", {}))
                for nid in CREATIVE_CHAIN:
                    res = self._exec_node(nid, local_state, q, local_state.get("seq", seq))
                    if res is None:
                        local["error"] = True
                        return
                    merge_patch(local_state, res.patch)
                    local_state["completed"].append(nid)
                    local["results"].append((nid, res))
                local["state"] = local_state

            creative_thread = threading.Thread(target=_run_creative, daemon=True)
            creative_thread.start()

        codes = ["A1", "A2", "A3", "A4"]
        for nid in codes:
            if nid in state["completed"]:
                continue
            res = self._exec_node(nid, state, q, seq)
            if res is None:
                return "error"
            merge_patch(state, res.patch)
            state["completed"].append(nid)
            seq = self._persist(run_id, state, nid)

        if creative_thread:
            creative_thread.join()
            if local is None or local.get("state") is None:
                q.put({"type": "error", "message": "素材 Agent 执行失败"})
                return "error"
            state["creative"] = local["state"]["creative"]
            for nid, res in local["results"]:
                state["completed"].append(nid)
                state["trace"].append({"node": nid, "name": get_node(nid)["name"], "agent": "creative",
                                       "status": res.status, "degraded": res.degraded, "summary": res.summary})
            seq = self._persist(run_id, state, "CREATIVE-CHAIN")
            q.put({"type": "state", "seq": seq, "state": summarize_state(state), "ts": _now()})

        # 若素材缺失，投放照常走（并行供给，不阻塞主链）
        for nid in ["A5", "A6", "A7", "A8", "A9", "A10"]:
            if nid in state["completed"]:
                continue
            res = self._exec_node(nid, state, q, seq)
            if res is None:
                return "error"
            merge_patch(state, res.patch)
            if res.status == "interrupt":
                # 挂起时不标记完成：审批后重跑 A6，走「已通过」分支
                seq = self._persist(run_id, state, nid + "-INTERRUPT")
                self._persist_approval(run_id, state, res.view)
                return "interrupt"
            state["completed"].append(nid)
            seq = self._persist(run_id, state, nid)
            if res.status == "rejected":
                q.put({"type": "rejected", "run_id": run_id, "reason": state.get("approval", {}).get("reason"), "ts": _now()})
                return "rejected"
        return "ok"

    # ------------------------------------------------------------- 单节点
    def _exec_node(self, nid: str, state: dict, q: queue.Queue, seq: int) -> NodeResult | None:
        meta = get_node(nid)
        q.put({"type": "node_start", "node": nid, "name": meta["name"], "agent": meta["agent"],
               "kind": meta["kind"], "round": state.get("round", 1), "ts": _now()})
        t0 = time.perf_counter()
        if settings.node_delay_ms:
            time.sleep(settings.node_delay_ms / 1000)
        try:
            with session_scope() as s:
                shop = s.get(Shop, state["shop_id"])
                degradation = state.get("degradation", {})
                vectors = VectorStore(s).load(shop.category)
                ctx = NodeContext(
                    session=s,
                    state=state,
                    shop=shop,
                    gateway=gateway,
                    vectors=vectors,
                    mcp=McpClient(s, vectors, degradation),
                    http=ExternalApiClient(s, degradation),
                    run_id=state["run_id"],
                    node_id=nid,
                    degraded_llm=bool(degradation.get("llm_unavailable")),
                )
                result = meta["fn"](state, ctx)
                for tr in ctx.tool_traces:
                    s.add(ToolTrace(run_id=state["run_id"], node=nid, tool=tr["tool"], layer=tr["layer"],
                                    latency_ms=tr["latency_ms"], status=tr["status"],
                                    degraded=1 if tr.get("degraded") else 0, detail=tr.get("detail", {})))
                for tr in ctx.llm_traces:
                    s.add(LlmTrace(run_id=state["run_id"], node=nid, call_point=tr["call_point"],
                                   model=tr["model"], provider=tr["provider"], latency_ms=tr["latency_ms"],
                                   status=tr["status"], degraded=1 if tr["degraded"] else 0,
                                   prompt_tokens=tr["prompt_tokens"], completion_tokens=tr["completion_tokens"]))
                s.add(Message(thread_id=state["thread_id"], node=nid, agent=meta["agent"], role="agent",
                              content=result.summary, payload={"status": result.status, "degraded": result.degraded}))
                self._persist_side_effects(s, state, nid, result)
        except Exception as exc:  # noqa: BLE001
            q.put({"type": "node_end", "node": nid, "status": "failed", "ms": 0,
                   "summary": f"{type(exc).__name__}: {exc}", "ts": _now()})
            q.put({"type": "error", "message": f"节点 {nid} 执行失败: {exc}",
                   "trace": traceback.format_exc()[-1200:]})
            return None

        ms = int((time.perf_counter() - t0) * 1000)
        state.setdefault("trace", []).append(
            {"node": nid, "name": meta["name"], "agent": meta["agent"], "status": result.status,
             "degraded": result.degraded, "ms": ms, "summary": result.summary}
        )
        q.put({"type": "node_end", "node": nid, "status": result.status, "ms": ms, "summary": result.summary,
               "degraded": result.degraded, "note": result.note, "view": result.view, "ts": _now()})
        q.put({"type": "state", "seq": state["seq"], "state": summarize_state(state), "ts": _now()})
        return result

    # ------------------------------------------------------------- 并行组
    def _run_parallel(self, node_ids: list[str], state: dict, q: queue.Queue) -> list[tuple[str, NodeResult | None]]:
        seq = state.get("seq", 0)
        out: list[tuple[str, NodeResult | None]] = []
        with ThreadPoolExecutor(max_workers=len(node_ids)) as pool:
            futures = [(nid, pool.submit(self._exec_node, nid, dict(state), q, seq)) for nid in node_ids]
            for nid, fut in futures:
                out.append((nid, fut.result()))
        return out

    # ------------------------------------------------------------- 持久化
    def _persist(self, run_id: str, state: dict, node: str) -> int:
        state["seq"] = state.get("seq", 0) + 1
        with session_scope() as s:
            run = s.get(Run, run_id)
            if run:
                run.status = "running" if state.get("status") not in ("succeeded",) else "succeeded"
                run.round = state.get("round", 1)
            Checkpointer(s).save(run_id, state["thread_id"], state["seq"], node, state)
        return state["seq"]

    def _persist_approval(self, run_id: str, state: dict, payload: dict) -> None:
        with session_scope() as s:
            run = s.get(Run, run_id)
            if run:
                run.status = "interrupted"
            s.add(Approval(run_id=run_id, shop_id=state["shop_id"], payload=payload, decision="pending"))
            s.add(Message(thread_id=state["thread_id"], node="A6", agent="ads", role="system",
                          content="审批拦截：等待人工确认", payload=payload))

    def _persist_side_effects(self, session, state: dict, nid: str, result: NodeResult) -> None:
        """执行与回读需要落库，节点只产出结构化结果，落库统一在这里做。"""
        ads = result.patch.get("ads", {})
        if nid == "A7":
            for e in ads.get("executions", []):
                session.add(
                    Execution(run_id=state["run_id"], plan_id=e["plan_id"], action=e["action"],
                              before_value=e["before"], after_value=e["after"], status=e["status"],
                              vendor_resp=e.get("vendor", {}))
                )
        if nid == "A8":
            rb = ads.get("readback", {})
            for item in rb.get("items", []):
                session.add(
                    Readback(run_id=state["run_id"], plan_id=item["plan_id"],
                             window_hours=item["window_hours"], predicted_roi=item["predicted_roi"],
                             actual_roi=item["actual_roi"], actual_spend=item["actual_spend"],
                             actual_revenue=item["actual_revenue"], deviation_pct=item["deviation_pct"])
                )

    def _finish(self, run_id: str, state: dict, status: str, q: queue.Queue, t_start: float) -> None:
        cost_ms = int((time.perf_counter() - t_start) * 1000)
        state["status"] = "succeeded" if status == "ok" else ("interrupted" if status == "interrupt" else status)
        state["seq"] = state.get("seq", 0) + 1
        with session_scope() as s:
            run = s.get(Run, run_id)
            if run:
                run.cost_ms = cost_ms
                run.status = state["status"]
                run.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
            # 先落终态检查点，再对外发事件，避免「审批决策」与「终态快照」互相覆盖
            Checkpointer(s).save(run_id, state["thread_id"], state["seq"], "END", state)
        if status == "ok":
            q.put({"type": "completed", "run_id": run_id, "cost_ms": cost_ms, "state": summarize_state(state), "ts": _now()})
        elif status == "interrupt":
            q.put({"type": "interrupted", "run_id": run_id,
                   "approval": state.get("approval", {}).get("payload", {}), "ts": _now()})
        q.put(None)


runtime = GraphRuntime()
