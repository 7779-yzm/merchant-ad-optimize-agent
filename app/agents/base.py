# -*- coding: utf-8 -*-
"""Agent 层 · 节点基座。

25 个节点统一在这里声明与注册：
- 节点元信息（名称 / 归属 Agent / 工具类型）只在 policy.NODE_META 维护一份；
- 节点函数签名统一为 fn(state, ctx) -> NodeResult，便于编排层并行调度与回退；
- 模型调用只能通过 ctx.llm()，工具调用只能通过 ctx.mcp() / ctx.http()，方便统一 trace。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Callable

from sqlalchemy.orm import Session

from app.capability.metrics import Window, load_window
from app.db.models import Shop
from app.policy import NODE_META
from app.tools.external_api import ExternalApiClient
from app.tools.llm_gateway import LlmGateway
from app.tools.mcp_client import McpClient
from app.tools.vector_store import VectorStore

_META = {m[0]: {"id": m[0], "name": m[1], "agent": m[2], "key": m[3], "kind": m[4]} for m in NODE_META}


@dataclass
class NodeResult:
    patch: dict = field(default_factory=dict)
    summary: str = ""
    view: dict = field(default_factory=dict)
    status: str = "ok"
    degraded: bool = False
    note: str = ""
    tool_traces: list[dict] = field(default_factory=list)
    llm_traces: list[dict] = field(default_factory=list)


@dataclass
class NodeContext:
    session: Session
    state: dict
    shop: Shop
    gateway: LlmGateway
    vectors: VectorStore
    mcp: McpClient
    http: ExternalApiClient
    run_id: str
    node_id: str = ""
    degraded_llm: bool = False
    creative_future: object | None = None
    extras: dict = field(default_factory=dict)
    tool_traces: list[dict] = field(default_factory=list)
    llm_traces: list[dict] = field(default_factory=list)

    # ----------------------------------------------------------- 模型调用
    def llm(self, call_point: str, prompt: str, fallback: Callable[[], str]) -> tuple[str, bool]:
        res = self.gateway.call(call_point, prompt, fallback, force_degrade=self.degraded_llm)
        self.llm_traces.append({"node": self.node_id, "run_id": self.run_id, **res.as_dict()})
        return res.text, res.degraded

    # ----------------------------------------------------------- 数据访问
    def window(self, key: str) -> Window:
        raw = self.state["windows"][key]
        return Window(label=raw["label"], start=date.fromisoformat(raw["start"]), end=date.fromisoformat(raw["end"]), days=raw["days"])

    def load_window(self, start: date, end: date, label: str) -> Window:
        return load_window(self.session, self.shop.shop_id, start, end, label)

    @property
    def degradation(self) -> dict:
        return self.state.get("degradation", {})


NODE_REGISTRY: dict[str, dict] = {}


def node(nid: str) -> Callable:
    """节点注册装饰器。"""
    meta = _META.get(nid)
    if not meta:
        raise ValueError(f"policy.NODE_META 中不存在节点 {nid}")

    def deco(fn: Callable[[dict, NodeContext], NodeResult]):
        NODE_REGISTRY[nid] = {**meta, "fn": fn}
        return fn

    return deco


def get_node(nid: str) -> dict:
    if nid not in NODE_REGISTRY:
        raise KeyError(f"节点未注册: {nid}（检查 agents 模块是否被导入）")
    return NODE_REGISTRY[nid]


def ordered_nodes(ids: list[str]) -> list[dict]:
    return [get_node(i) for i in ids]
