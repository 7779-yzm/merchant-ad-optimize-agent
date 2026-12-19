# -*- coding: utf-8 -*-
"""编排层 · 共享状态。

三个 Agent 共享同一份状态，但必须按 shop_id + thread_id 双维度隔离：
只按 shop_id 隔离时，同一家店的「诊断会话」和「投放会话」会互相串味，
建议会拿到另一个会话的上下文——这是项目里踩过的坑，这里用双主键约束住。
"""
from __future__ import annotations

import copy
from typing import Any


def new_state(run_id: str, shop_id: str, thread_id: str, round_no: int, mode: str, degradation: dict) -> dict:
    """初始化一份可 JSON 序列化的状态。"""
    return {
        "run_id": run_id,
        "shop_id": shop_id,
        "thread_id": thread_id,
        "round": round_no,
        "mode": mode,
        "degradation": degradation or {},
        "seq": 0,
        "periods": {},
        "windows": {},
        "diagnosis": {},
        "tracks": {},
        "issues": [],
        "creative": {},
        "ads": {},
        "approval": {},
        "trace": [],
        "rounds": [],
        "degradations": [],
        "errors": [],
        "status": "running",
    }


def isolation_key(shop_id: str, thread_id: str) -> str:
    """双维度隔离键：任何跨会话读取都必须带上它。"""
    return f"{shop_id}::{thread_id}"


def snapshot(state: dict) -> dict:
    """给节点执行用的只读副本，避免并行节点互相污染。"""
    return copy.deepcopy(state)


def merge_patch(state: dict, patch: dict) -> None:
    """浅合并 + 关键字段追加语义。"""
    for key, value in patch.items():
        if key in ("trace", "issues", "degradations", "errors") and isinstance(value, list):
            if key == "trace":
                state["trace"].extend(value)
            else:
                state[key] = value
        elif isinstance(value, dict) and isinstance(state.get(key), dict):
            state[key].update(value)
        else:
            state[key] = value


def summarize_state(state: dict) -> dict:
    """给前端/接口的摘要视图。"""
    diag = state.get("diagnosis", {})
    ads = state.get("ads", {})
    return {
        "run_id": state.get("run_id"),
        "shop_id": state.get("shop_id"),
        "thread_id": state.get("thread_id"),
        "round": state.get("round"),
        "status": state.get("status"),
        "gmv_change": diag.get("overview", {}).get("gmv_change"),
        "issue_count": len(state.get("issues", [])),
        "p0_count": sum(1 for i in state.get("issues", []) if i.get("priority") == "P0"),
        "approval_required": bool(state.get("approval", {}).get("required")),
        "proposal_count": len(ads.get("proposals", [])),
        "budget_after": ads.get("summary", {}).get("budget_after"),
        "roi_after": ads.get("readback", {}).get("actual_roi"),
        "degraded": bool(state.get("degradations")),
    }
