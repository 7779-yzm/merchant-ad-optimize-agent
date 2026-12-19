# -*- coding: utf-8 -*-
"""端到端冒烟测试（不依赖 HTTP）。

跑完整条链路：诊断 → 素材 → 投放 → 审批挂起 → 自动通过 → 执行 → 回读 → 二次诊断 → 结案。
用法： python scripts/smoke_test.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from app.db.base import session_scope  # noqa: E402
from app.db.models import Execution, LlmTrace, Readback, Shop, ToolTrace  # noqa: E402
from app.graph.runtime import runtime  # noqa: E402


def run_once(shop_id: str, degradation: dict | None = None, auto_approve: bool = True) -> dict:
    info = runtime.create_run(shop_id, "prod", degradation or {}, "smoke")
    run_id = info["run_id"]
    nodes = []
    interrupted = False
    rounds = []
    for ev in runtime.stream(run_id):
        t = ev.get("type")
        if t == "node_end":
            nodes.append((ev["node"], ev["status"], ev["ms"]))
        elif t == "round_start":
            rounds.append(ev["round"])
        elif t == "interrupted":
            interrupted = True
            if auto_approve:
                runtime.decide(run_id, "approved", "冒烟测试自动通过", "smoke", "operator", {"max_change_pct": 25})
                for ev2 in runtime.stream(run_id):
                    if ev2.get("type") == "node_end":
                        nodes.append((ev2["node"], ev2["status"], ev2["ms"]))
                    elif ev2.get("type") == "round_start":
                        rounds.append(ev2["round"])
                    elif ev2.get("type") == "error":
                        raise RuntimeError(ev2["message"])
        elif t == "error":
            raise RuntimeError(ev["message"])
    state = runtime.load_state(run_id)
    return {"run_id": run_id, "nodes": nodes, "state": state, "interrupted": interrupted, "rounds": rounds}


def main() -> int:
    with session_scope() as s:
        shops = s.execute(select(Shop).order_by(Shop.shop_id)).scalars().all()
    if not shops:
        print("数据库为空，请先执行 python -m app.pipeline.bootstrap")
        return 1

    shop = shops[0]
    print(f"=== 冒烟测试：{shop.shop_id} {shop.name} ===")
    result = run_once(shop.shop_id)
    state = result["state"]
    nodes = result["nodes"]

    unique = {n for n, _s, _m in nodes}
    print(f"节点执行：{len(nodes)} 次，覆盖 {len(unique)} 个唯一节点")
    print(f"审批挂起：{result['interrupted']}，二次诊断轮次：{result['rounds']}")
    print(f"GMV 环比：{state['diagnosis']['overview']['gmv_change']:.2%}")
    print(f"问题清单：{len(state['issues'])} 条，P0 {sum(1 for i in state['issues'] if i['priority'] == 'P0')} 条")
    print(f"归因：{state['diagnosis']['attribution']['factors'][0]['label']} 贡献 "
          f"{state['diagnosis']['attribution']['factors'][0]['weight']:.1%}，"
          f"对账误差 {state['diagnosis']['attribution']['reconcile_error']:.2e}")
    print(f"素材：卖点 {len(state['creative'].get('selling_points', []))} 条，"
          f"主图 {len(state['creative'].get('main_image', []))} 版，合规={state['creative'].get('compliance', {}).get('passed')}")
    ads = state["ads"]
    print(f"投放：建议 {len(ads.get('all_proposals', []))} 条，执行 {len(ads.get('executions', []))} 条，"
          f"回读 ROI {ads.get('readback', {}).get('actual_roi')}")
    print(f"结案：{ads.get('settle', {}).get('summary', '')[:60]}")
    print(f"状态：{state['status']}，trace {len(state.get('trace', []))} 条")

    with session_scope() as s:
        llm = s.execute(select(LlmTrace).where(LlmTrace.run_id == result["run_id"])).scalars().all()
        tools = s.execute(select(ToolTrace).where(ToolTrace.run_id == result["run_id"])).scalars().all()
        execs = s.execute(select(Execution).where(Execution.run_id == result["run_id"])).scalars().all()
        reads = s.execute(select(Readback).where(Readback.run_id == result["run_id"])).scalars().all()
    print(f"落库：llm_traces={len(llm)} tool_traces={len(tools)} executions={len(execs)} readbacks={len(reads)}")

    missing = {n for n in state.get("completed", []) if n.startswith(("D", "C", "A"))}
    expected = 25
    ok = len(unique) >= 20 and state["status"] == "succeeded"
    print(f"\n结果：{'通过' if ok else '未通过'}（唯一节点 {len(unique)}/{expected}，状态 {state['status']}）")
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
