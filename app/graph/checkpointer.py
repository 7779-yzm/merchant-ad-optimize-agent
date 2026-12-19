# -*- coding: utf-8 -*-
"""编排层 · 检查点。

对应 LangGraph 的 Checkpointer：每个节点执行完写一份完整状态，
会话中断（SSE 断开、进程重启、人工审批挂起）后从最后一份检查点续跑。

落库而不是放内存，是因为人工审批可能挂几小时，进程不能一直占着。
"""
from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import GraphCheckpoint, Thread


class Checkpointer:
    def __init__(self, session: Session):
        self.session = session

    def save(self, run_id: str, thread_id: str, seq: int, node: str, state: dict) -> int:
        ckpt = GraphCheckpoint(thread_id=thread_id, run_id=run_id, seq=seq, node=node, state=state)
        self.session.add(ckpt)
        self.session.flush()
        return ckpt.id

    def latest(self, thread_id: str) -> tuple[dict | None, str | None, int]:
        row = self.session.execute(
            select(GraphCheckpoint)
            .where(GraphCheckpoint.thread_id == thread_id)
            .order_by(GraphCheckpoint.seq.desc(), GraphCheckpoint.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        if not row:
            return None, None, 0
        state = row.state
        if isinstance(state, str):
            state = json.loads(state)
        return state, row.node, row.seq

    def history(self, thread_id: str, limit: int = 50) -> list[dict]:
        rows = self.session.execute(
            select(GraphCheckpoint)
            .where(GraphCheckpoint.thread_id == thread_id)
            .order_by(GraphCheckpoint.seq)
            .limit(limit)
        ).scalars().all()
        return [
            {
                "seq": r.seq,
                "node": r.node,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "state_size": len(json.dumps(r.state, ensure_ascii=False)) if r.state else 0,
            }
            for r in rows
        ]

    def bind_thread(self, thread_id: str, shop_id: str, run_id: str) -> None:
        t = self.session.get(Thread, thread_id)
        if not t:
            self.session.add(Thread(thread_id=thread_id, shop_id=shop_id, run_id=run_id, status="active"))
        else:
            t.status = "active"
            t.run_id = run_id
        self.session.flush()
