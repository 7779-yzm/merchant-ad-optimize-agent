# -*- coding: utf-8 -*-
"""工具层 · MCP 服务客户端。

4 个 MCP 服务把「商品 / 竞品 / 素材 / 计划」四类能力从 Agent 里解耦出去：
Agent 只声明要什么，不关心数据从哪张表、哪个平台来。
这里实现的是进程内 MCP（JSON-RPC 2.0 报文结构一致），
换成真实 MCP Server 时，只需要把 transport 换成 HTTP/stdio，tools 定义不用改。
"""
from __future__ import annotations

import itertools
import time
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.capability import metrics
from app.db.models import AdPlan, Product
from app.tools.vector_store import VectorStore

_rpc_id = itertools.count(1)


class McpError(RuntimeError):
    pass


class McpClient:
    SERVERS = {
        "product_catalog": ["search_product", "get_price_band"],
        "competitor_feed": ["list_peer", "share_of_shelf"],
        "creative_library": ["search_creative", "save_creative"],
        "plan_ops": ["get_plan", "patch_bid", "patch_budget", "stop_plan"],
    }

    def __init__(self, session: Session, vectors: VectorStore, degradation: dict | None = None):
        self.session = session
        self.vectors = vectors
        self.degradation = degradation or {}
        self.traces: list[dict] = []

    # ------------------------------------------------------------- JSON-RPC
    def call(self, server: str, tool: str, params: dict[str, Any]) -> dict:
        if server not in self.SERVERS:
            raise McpError(f"未知 MCP 服务: {server}")
        if tool not in self.SERVERS[server]:
            raise McpError(f"MCP 服务 {server} 不支持工具 {tool}")

        t0 = time.perf_counter()
        handler = getattr(self, f"_{server}__{tool}", None)
        if handler is None:
            raise McpError(f"MCP 工具未实现: {server}.{tool}")
        result = handler(**params)
        latency = int((time.perf_counter() - t0) * 1000) + 6
        self.traces.append(
            {
                "tool": f"mcp:{server}.{tool}",
                "layer": "mcp",
                "latency_ms": latency,
                "status": "ok",
                "degraded": False,
                "detail": {"params": {k: str(v)[:60] for k, v in params.items()}},
            }
        )
        return {"jsonrpc": "2.0", "id": next(_rpc_id), "result": result}

    # ------------------------------------------------------------- 商品库
    def _product_catalog__search_product(self, shop_id: str, keyword: str = "", limit: int = 5) -> dict:
        stmt = select(Product).where(Product.shop_id == shop_id)
        if keyword:
            stmt = stmt.where(Product.description.like(f"%{keyword}%"))
        rows = self.session.execute(stmt.order_by(Product.gmv.desc()).limit(limit)).scalars().all()
        return {
            "products": [
                {
                    "stock_code": r.stock_code,
                    "description": r.description,
                    "category": r.category,
                    "price": round(r.price, 2),
                    "units": r.units,
                    "gmv": round(r.gmv, 2),
                }
                for r in rows
            ]
        }

    def _product_catalog__get_price_band(self, shop_id: str) -> dict:
        rows = self.session.execute(
            select(Product.price, Product.units, Product.gmv).where(Product.shop_id == shop_id)
        ).all()
        bands = {"0-50": 0.0, "50-100": 0.0, "100-200": 0.0, "200-500": 0.0, "500+": 0.0}
        for price, _units, gmv in rows:
            if price < 50:
                bands["0-50"] += gmv
            elif price < 100:
                bands["50-100"] += gmv
            elif price < 200:
                bands["100-200"] += gmv
            elif price < 500:
                bands["200-500"] += gmv
            else:
                bands["500+"] += gmv
        total = sum(bands.values()) or 1.0
        return {"bands": {k: round(v / total, 4) for k, v in bands.items()}, "total_gmv": round(total, 2)}

    # ------------------------------------------------------------- 竞品库
    def _competitor_feed__list_peer(self, shop_id: str, limit: int = 5) -> dict:
        comp = metrics.competitor_compare(self.session, shop_id)
        peers = sorted(comp["peers"], key=lambda x: -x["gmv_cur"])[:limit]
        return {"peers": peers, "market_growth": comp["market_growth"]}

    def _competitor_feed__share_of_shelf(self, shop_id: str) -> dict:
        comp = metrics.competitor_compare(self.session, shop_id)
        return {"self": comp["self"], "market_growth": comp["market_growth"], "peer_count": len(comp["peers"])}

    # ------------------------------------------------------------- 素材库
    def _creative_library__search_creative(self, shop_id: str, query: str, top_k: int = 3) -> dict:
        degraded = bool(self.degradation.get("vector_timeout"))
        results = self.vectors.search(query, top_k=top_k, kind="creative", degraded=degraded)
        return {"creatives": results, "degraded": degraded, "retrieval": "keyword" if degraded else "vector"}

    def _creative_library__save_creative(self, shop_id: str, title: str, content: str, tags: list[str] | None = None,
                                         roi_lift_pct: float = 0.0, category: str = "") -> dict:
        item_id = self.vectors.add(
            shop_id=shop_id,
            category=category,
            kind="creative",
            title=title,
            content=content,
            roi_lift_pct=roi_lift_pct,
            tags=tags or [],
        )
        return {"id": item_id, "saved": True}

    # ------------------------------------------------------------- 计划管理
    def _plan_ops__get_plan(self, plan_id: str) -> dict:
        p = self.session.get(AdPlan, plan_id)
        if not p:
            raise McpError(f"计划不存在: {plan_id}")
        return {
            "plan_id": p.plan_id,
            "shop_id": p.shop_id,
            "name": p.name,
            "bid": p.bid,
            "daily_budget": p.daily_budget,
            "status": p.status,
            "is_protected": bool(p.is_protected),
        }

    def _plan_ops__patch_bid(self, plan_id: str, bid: float) -> dict:
        p = self.session.get(AdPlan, plan_id)
        if not p:
            raise McpError(f"计划不存在: {plan_id}")
        before = p.bid
        p.bid = round(float(bid), 2)
        return {"plan_id": plan_id, "before": round(before, 2), "after": p.bid, "applied": True}

    def _plan_ops__patch_budget(self, plan_id: str, daily_budget: float) -> dict:
        p = self.session.get(AdPlan, plan_id)
        if not p:
            raise McpError(f"计划不存在: {plan_id}")
        before = p.daily_budget
        p.daily_budget = round(float(daily_budget), 2)
        return {"plan_id": plan_id, "before": round(before, 2), "after": p.daily_budget, "applied": True}

    def _plan_ops__stop_plan(self, plan_id: str) -> dict:
        p = self.session.get(AdPlan, plan_id)
        if not p:
            raise McpError(f"计划不存在: {plan_id}")
        p.status = "paused"
        return {"plan_id": plan_id, "status": "paused"}

    def health(self) -> list[dict]:
        return [
            {"server": name, "tools": tools, "status": "up"}
            for name, tools in self.SERVERS.items()
        ]
