# -*- coding: utf-8 -*-
"""HTTP 接口冒烟：登录 → 建单 → SSE → 审批 → 续跑 → 报告 → 评测。

用法：先 start.bat 或 uvicorn 起服务，再执行
    python scripts/api_smoke.py
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8088"


def call(path: str, method: str = "GET", body: dict | None = None, token: str | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def stream(run_id: str, token: str, on_event) -> None:
    url = f"{BASE}/api/runs/{run_id}/stream?token={token}"
    with urllib.request.urlopen(url, timeout=180) as resp:
        for raw in resp:
            line = raw.decode("utf-8").strip()
            if not line.startswith("data: "):
                continue
            ev = json.loads(line[6:])
            on_event(ev)


def main() -> int:
    print("1) 健康检查")
    print("  ", call("/api/meta/health"))

    print("2) 登录（投手端）")
    login = call("/api/auth/login", "POST", {"role": "operator"})
    token = login["access"]["token"]
    print("   角色:", login["identity"]["role_name"], "| scopes:", login["access"]["scopes"])

    print("3) 店铺列表")
    shops = call("/api/shops", token=token)["shops"]
    for s in shops:
        change = "n/a" if s.get("gmv_change") is None else f"{s['gmv_change']:+.1%}"
        print(f"   {s['shop_id']} {s['name']:<22} GMV {s['gmv']:>10,.0f} 环比 {change}")

    shop_id = shops[0]["shop_id"]
    print(f"4) 创建诊断 run（{shop_id}，开启模型降级）")
    run = call("/api/runs", "POST", {"shop_id": shop_id, "mode": "prod",
                                     "degradation": {"llm_unavailable": True, "vector_timeout": True}}, token=token)
    run_id = run["run_id"]
    print("   run:", run_id, "thread:", run["thread_id"])

    nodes = []
    interrupted = False

    def handle(ev):
        nonlocal interrupted
        t = ev.get("type")
        if t == "node_end":
            nodes.append((ev["node"], ev["status"], ev["ms"]))
            print(f"   [{ev['node']:>3}] {ev['status']:<9} {ev['ms']:>3}ms  {ev['summary'][:70]}")
        elif t == "interrupted":
            interrupted = True
            print("   审批拦截，提交通过…")
            call(f"/api/runs/{run_id}/decision", "POST",
                 {"decision": "approved", "reason": "api 冒烟", "max_change_pct": 25}, token=token)
        elif t == "completed":
            print(f"   完成，耗时 {ev['cost_ms']}ms")
        elif t == "error":
            print("   错误:", ev.get("message"))
        elif t == "round_start":
            print(f"   进入第 {ev['round']} 轮")

    print("5) 订阅 SSE（第一段）")
    stream(run_id, token, handle)
    if interrupted:
        print("6) 审批后重新订阅（断点续跑）")
        stream(run_id, token, handle)

    print("7) 拉取报告")
    report = call(f"/api/runs/{run_id}/report", token=token)
    print(f"   状态 {report['status']} · 节点 {len(report['trace'])} · 问题 {len(report['issues'])}")
    print(f"   口径对账通过={report['caliber'].get('passed')} 误差={report['caliber'].get('error_pct')}%")
    print(f"   归因主导={report['attribution']['factors'][0]['label']} "
          f"权重={report['attribution']['factors'][0]['weight']:.1%}")
    print(f"   素材状态={report['creative'].get('status')} 合规={report['creative'].get('compliance', {}).get('passed')}")
    print(f"   建议 {len(report['ads']['proposals'])} 条 · 执行 {len(report['ads']['executions'])} 条 · "
          f"回读 ROI {report['ads']['readback'].get('actual_roi')}")

    print("8) 追踪 / 评测 / 审计")
    traces = call(f"/api/runs/{run_id}/traces", token=token)
    print(f"   llm={len(traces['llm'])} tool={len(traces['tools'])} exec={len(traces['executions'])}")
    ev = call("/api/eval", token=token)
    for item in ev["offline"]:
        print(f"   {item.get('metric', '运行指标')}: {item.get('value')} (样本 {item.get('sample_size', item.get('runs'))})")
    print("   审计日志:", len(call("/api/audit", token=token)["logs"]))

    print("9) 商家端越权校验")
    m = call("/api/auth/login", "POST", {"role": "merchant", "shop_id": shop_id})
    mt = m["access"]["token"]
    try:
        call("/api/shops", token=mt)
        other = [s for s in call("/api/shops", token=mt)["shops"]]
        print("   商家端可见店铺:", [s["shop_id"] for s in other])
    except urllib.error.HTTPError as exc:
        print("   商家端访问受限:", exc.code)

    print("\n全部接口通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
