# -*- coding: utf-8 -*-
"""全局配置：规则阈值、模型网关、演示参数。

设计原则（与项目资料一致）：
1. 所有「能枚举、能复算」的约束都在 RULES 里，由规则引擎执行，模型不参与；
2. 模型只做解释与文案，调用点固定为 LLM_CALL_POINTS 这 5 个；
3. 任何阈值改动都能被审计追溯，所以全部集中在此文件。
"""
from __future__ import annotations

import os

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(BASE_DIR, "data", "platform.db")
WEB_DIR = os.path.join(BASE_DIR, "web")

# ---------------------------------------------------------------- 规则引擎阈值
# 6 类约束：ROI 阈值 / 日限额 / 出价上下限 / 频控 / 活动期保护 / 审批阈值
RULES = {
    "roi_threshold": {
        "code": "R1-ROI-THRESHOLD",
        "name": "ROI 阈值",
        "min_roi": 1.80,          # 低于此值进入止损判定
        "severe_roi": 1.30,       # 低于此值强制处置
        "window_days": 7,
    },
    "daily_cap": {
        "code": "R2-DAILY-CAP",
        "name": "日限额",
        "shop_daily_cap": 4500.0,  # 店铺级日预算上限
        "plan_daily_cap": 2000.0,  # 单计划日预算上限
    },
    "bid_bounds": {
        "code": "R3-BID-BOUNDS",
        "name": "出价上下限",
        "floor": 0.80,            # 低于市场水位下限，拿不到量
        "ceil": 2.40,             # 高于上限，毛利被吃穿
        "market_water": 0.92,     # 类目市场水位
    },
    "frequency_cap": {
        "code": "R4-FREQUENCY-CAP",
        "name": "频控",
        "max_impressions_per_user": 6.0,
        "cooldown_hours": 24,
    },
    "campaign_protection": {
        "code": "R5-CAMPAIGN-PROTECT",
        "name": "活动期保护",
        "campaign": "618 预热",
        "start": "2025-06-01",
        "end": "2025-06-18",
        "max_bid_drop_pct": 10.0,  # 保护期内允许的最大降价幅度
    },
    "approval_threshold": {
        "code": "R6-APPROVAL",
        "name": "审批阈值",
        "budget_change_pct": 20.0,   # 预算变动超过 20% 必须人工确认
        "bid_change_pct": 15.0,      # 出价变动超过 15% 必须人工确认
        "any_stoploss": True,        # 关停/止损一律人工确认
    },
}

# ---------------------------------------------------------------- 编排参数
ORCH = {
    "max_rounds": 2,               # 二次诊断最多两轮，避免无限循环烧钱
    "deviation_threshold_pct": 12.0,  # 回读 ROI 偏离阈值
    "readback_hours": 24,
    "track_timeout_seconds": 15,   # 三轨各自超时，互不阻塞
    "checkpoint_table": "graph_checkpoints",
}

# ---------------------------------------------------------------- 模型网关
# 5 个调用点：只产出解释、建议、文案，不产出任何数值
LLM_CALL_POINTS = [
    "attribution_explain",   # 归因解释
    "strategy_suggest",      # 策略建议
    "selling_point",         # 卖点提炼
    "copywriting",           # 主图 / 脚本 文案
    "settle_summary",        # 复盘总结
]
LLM = {
    "model": "qwen2.5-7b-instruct",
    "embedding": "bge-m3",
    "reranker": "bge-reranker-base",
    "mode": "offline_stub",    # 演示环境不联网，网关走确定性桩
    "circuit_break_seconds": 300,  # 401/429 熔断 300 秒
    "timeout_seconds": 8,
}

# ---------------------------------------------------------------- 外部接口
EXTERNAL_APIS = [
    {"id": "shop_metrics", "name": "电商平台·经营数据 API", "qps": 20},
    {"id": "ad_plan_report", "name": "广告平台·计划报表 API", "qps": 10},
    {"id": "competitor_watch", "name": "竞品监测 API", "qps": 5},
    {"id": "creative_audit", "name": "素材合规审核 API", "qps": 20},
    {"id": "order_repurchase", "name": "订单与复购 API", "qps": 15},
    {"id": "notify", "name": "消息通知 API", "qps": 30},
]

MCP_SERVERS = [
    {"id": "product_catalog", "name": "商品库 MCP", "tools": ["search_product", "get_price_band"]},
    {"id": "competitor_feed", "name": "竞品库 MCP", "tools": ["list_peer", "share_of_shelf"]},
    {"id": "creative_library", "name": "素材库 MCP", "tools": ["search_creative", "save_creative"]},
    {"id": "plan_ops", "name": "计划管理 MCP", "tools": ["get_plan", "patch_bid", "patch_budget"]},
]

# ---------------------------------------------------------------- 演示节奏
DEMO = {
    "node_delay_ms": 90,       # 每个节点的演示停顿，让 25 个节点可见
    "track_delay_ms": 40,
    "speed_label": "演示加速 ×80（生产端到端 P50 8.2 分钟）",
}

# ---------------------------------------------------------------- 访问控制
JWT = {
    "secret": "demo-secret-do-not-use-in-prod",
    "algorithm": "HS256",
    "access_ttl": 2 * 3600,
    "refresh_ttl": 7 * 24 * 3600,
}
ROLES = {
    "merchant": {"name": "商家端", "scopes": ["diagnosis:read", "approval:write"], "shop_scope": "own"},
    "operator": {"name": "投手端（服务商）", "scopes": ["diagnosis:read", "approval:write", "shop:all", "batch:run"], "shop_scope": "all"},
}
