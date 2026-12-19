# -*- coding: utf-8 -*-
"""工具层 · 外部接口适配。

6 个外部接口统一从这里出，目的是把「限流转批量异步」的降级做在一处：
真实环境里电商平台与广告平台的 OpenAPI 都有 QPS 限制，被限流时如果直接抛错，
整份诊断就废了；这里的策略是转批量异步拉取，并把数据延迟标注到结论上。
"""
from __future__ import annotations

import time
from datetime import date

from sqlalchemy.orm import Session

from app.capability import metrics, plans as plan_cap
from app.db.models import Shop
from app.settings import settings
from app.tools.rule_engine import diagnose_all

API_META = {
    "shop_metrics": {"name": "电商平台·经营数据 API", "qps": 20},
    "ad_plan_report": {"name": "广告平台·计划报表 API", "qps": 10},
    "competitor_watch": {"name": "竞品监测 API", "qps": 5},
    "creative_audit": {"name": "素材合规审核 API", "qps": 20},
    "order_repurchase": {"name": "订单与复购 API", "qps": 15},
    "notify": {"name": "消息通知 API", "qps": 30},
}

BANNED_WORDS = ["最", "第一", "顶级", "国家级", "绝对", "100%", "永久", "治愈", "包治", "秒杀全网", "史上最低"]


class ExternalApiClient:
    def __init__(self, session: Session, degradation: dict | None = None):
        self.session = session
        self.degradation = degradation or {}
        self.traces: list[dict] = []

    # ------------------------------------------------------------- 内部工具
    def _wrap(self, api_id: str, data: dict, degraded: bool, latency: int, note: str = "") -> dict:
        meta = API_META[api_id]
        payload = {
            "api": api_id,
            "api_name": meta["name"],
            "source": "batch_async" if degraded else "live",
            "delay_minutes": 40 if degraded else 0,
            "qps": meta["qps"],
            "latency_ms": latency,
            "note": note,
            "data": data,
        }
        self.traces.append(
            {
                "tool": f"http:{api_id}",
                "layer": "http",
                "latency_ms": latency,
                "status": "degraded" if degraded else "ok",
                "degraded": degraded,
                "detail": {"source": payload["source"], "delay_minutes": payload["delay_minutes"]},
            }
        )
        return payload

    def _degraded(self) -> bool:
        return bool(self.degradation.get("http_rate_limit"))

    # ------------------------------------------------------------- 6 个接口
    def shop_metrics(self, shop_id: str, start: date, end: date, label: str) -> dict:
        t0 = time.perf_counter()
        w = metrics.load_window(self.session, shop_id, start, end, label)
        latency = int((time.perf_counter() - t0) * 1000) + 8
        degraded = self._degraded()
        return self._wrap(
            "shop_metrics",
            w.as_dict(),
            degraded,
            latency,
            "接口限流，已转批量异步拉取，数据延迟约 40 分钟" if degraded else "",
        )

    def ad_plan_report(self, shop_id: str, start: date, end: date) -> dict:
        t0 = time.perf_counter()
        shop = self.session.get(Shop, shop_id)
        rows = plan_cap.load_plan_metrics(self.session, shop_id, start, end)
        diagnose_all(rows, shop.daily_budget_cap if shop else 4500.0)
        latency = int((time.perf_counter() - t0) * 1000) + 10
        degraded = self._degraded()
        return self._wrap(
            "ad_plan_report",
            {"plans": [p.as_dict() for p in rows]},
            degraded,
            latency,
            "广告报表接口限流，计划数据为批量异步快照" if degraded else "",
        )

    def competitor_watch(self, shop_id: str) -> dict:
        t0 = time.perf_counter()
        comp = metrics.competitor_compare(self.session, shop_id)
        latency = int((time.perf_counter() - t0) * 1000) + 12
        degraded = self._degraded()
        return self._wrap("competitor_watch", comp, degraded, latency, "竞品接口限流，使用上一批快照" if degraded else "")

    def creative_audit(self, texts: list[str]) -> dict:
        """素材合规：禁用极限词与医疗功效词。命中即不合规，只标『本次无素材建议』。"""
        t0 = time.perf_counter()
        hits = []
        for t in texts:
            for w in BANNED_WORDS:
                if w in t:
                    hits.append({"word": w, "text": t[:60]})
        latency = int((time.perf_counter() - t0) * 1000) + 5
        return self._wrap(
            "creative_audit",
            {"passed": not hits, "hits": hits, "checked": len(texts)},
            False,
            latency,
        )

    def order_repurchase(self, shop_id: str, start: date, end: date) -> dict:
        t0 = time.perf_counter()
        w = metrics.load_window(self.session, shop_id, start, end, "复购窗口")
        latency = int((time.perf_counter() - t0) * 1000) + 6
        degraded = self._degraded()
        return self._wrap(
            "order_repurchase",
            {
                "paid_orders": w.paid_orders,
                "repeat_orders": w.repeat_orders,
                "repeat_rate": round(w.repeat_rate, 6),
                "aov": round(w.aov, 2),
            },
            degraded,
            latency,
            "复购接口限流，复购率按 T-1 批量数据计算" if degraded else "",
        )

    def notify(self, channel: str, target: str, content: str) -> dict:
        """审批通知。演示环境只落审计，不真的发外部消息。"""
        latency = 4
        return self._wrap(
            "notify",
            {"channel": channel, "target": target, "content": content, "sent": settings.llm_base_url == ""},
            False,
            latency,
            "演示环境不发送真实外部消息，仅记录通知内容",
        )
