# -*- coding: utf-8 -*-
"""业务策略配置：规则阈值、类目基准、降级策略。

集中放在这里的原因：
1. 规则引擎要能「同一计划复算两次结果一致」，阈值就不能散落在业务代码里；
2. 任何阈值调整都要能在审计日志里对应到版本，方便和商家对账。
"""
from __future__ import annotations

# ---------------------------------------------------------------- 6 类规则约束
RULES = {
    "R1-ROI-THRESHOLD": {
        "name": "ROI 阈值",
        "min_roi": 2.20,
        "severe_roi": 1.60,
        "window_days": 7,
        "desc": "近 7 日 ROI 低于 2.2 进入止损判定（约为类目目标 3.39 的 65%），低于 1.6 直接建议关停",
    },
    "R2-DAILY-CAP": {
        "name": "日限额",
        "shop_daily_cap": 4500.0,
        "plan_daily_cap": 2000.0,
        "desc": "店铺日预算总额与单计划日预算上限",
    },
    "R3-BID-BOUNDS": {
        "name": "出价上下限",
        "floor": 0.80,
        "ceil": 2.40,
        "market_water": 0.92,
        "desc": "出价低于下限拿不到量，高于上限吃穿毛利",
    },
    "R4-FREQUENCY-CAP": {
        "name": "频控",
        "max_impressions_per_user": 6.0,
        "desc": "单用户 24 小时曝光上限，超限需收紧",
    },
    "R5-CAMPAIGN-PROTECT": {
        "name": "活动期保护",
        "campaign": "618 预热",
        "start": "2025-06-01",
        "end": "2025-06-18",
        "max_bid_drop_pct": 10.0,
        "desc": "活动期内受保护计划降价幅度不得超过 10%",
    },
    "R6-APPROVAL-THRESHOLD": {
        "name": "审批阈值",
        "budget_change_pct": 20.0,
        "bid_change_pct": 15.0,
        "any_stoploss": True,
        "desc": "预算变动 >20%、出价变动 >15%，或任一止损动作，必须人工确认",
    },
}

# ---------------------------------------------------------------- 类目基准
# 来源：SellerApp《The State of Amazon Advertising 2026》Sponsored Ads 类目基准（2025 全年）
# 口径：CTR / CPC(USD) / CVR / ACoS / ROAS / TACoS / CPA(USD)
CATEGORY_BENCHMARKS = {
    "Beauty & Personal Care": {"ctr": (0.0040, 0.0047), "cpc": (1.20, 1.50), "cvr": 0.1456, "acos": (0.28, 0.33), "roas": (3.0, 3.6)},
    "Health & Wellness": {"ctr": (0.0040, 0.0045), "cpc": (1.20, 1.80), "cvr": 0.1234, "acos": (0.33, 0.41), "roas": (2.4, 3.0)},
    "Home & Kitchen": {"ctr": (0.0040, 0.0050), "cpc": (0.80, 1.10), "cvr": 0.09, "acos": (0.27, 0.32), "roas": (3.1, 3.7)},
    "Electronics": {"ctr": (0.0055, 0.0062), "cpc": (1.12, 1.45), "cvr": 0.046, "acos": (0.24, 0.29), "roas": (3.4, 4.2)},
    "Fashion & Apparel": {"ctr": (0.0040, 0.0047), "cpc": (0.89, 1.10), "cvr": 0.075, "acos": (0.29, 0.42), "roas": (2.4, 3.4)},
    "Grocery & Gourmet": {"ctr": (0.0035, 0.0045), "cpc": (0.58, 0.90), "cvr": 0.1557, "acos": (0.19, 0.24), "roas": (4.2, 5.3)},
    "Pet Supplies": {"ctr": (0.0040, 0.0047), "cpc": (1.00, 1.35), "cvr": 0.1526, "acos": (0.26, 0.32), "roas": (3.1, 3.8)},
    "Baby Products": {"ctr": (0.0035, 0.0045), "cpc": (0.90, 1.25), "cvr": 0.115, "acos": (0.26, 0.33), "roas": (3.0, 3.8)},
    "Sports & Outdoors": {"ctr": (0.0060, 0.0067), "cpc": (0.85, 1.20), "cvr": 0.115, "acos": (0.25, 0.32), "roas": (3.1, 4.0)},
    "Automotive": {"ctr": (0.0035, 0.0045), "cpc": (1.00, 1.50), "cvr": 0.065, "acos": (0.27, 0.35), "roas": (2.9, 3.7)},
    "Office Products": {"ctr": (0.0035, 0.0045), "cpc": (0.80, 1.10), "cvr": 0.10, "acos": (0.25, 0.32), "roas": (3.1, 4.0)},
    "Toys & Games": {"ctr": (0.0065, 0.0070), "cpc": (0.80, 1.10), "cvr": 0.12, "acos": (0.25, 0.30), "roas": (3.3, 4.0)},
}

# 数据集是礼品/家居零售，映射到最接近的公开基准类目
SHOP_CATEGORY_TO_BENCHMARK = {
    "礼品家居": "Home & Kitchen",
    "家居日用": "Home & Kitchen",
    "礼品零售": "Home & Kitchen",
}


def benchmark_for(category: str) -> dict:
    key = SHOP_CATEGORY_TO_BENCHMARK.get(category, "Home & Kitchen")
    b = dict(CATEGORY_BENCHMARKS[key])
    b["category"] = key
    b["source"] = "SellerApp《The State of Amazon Advertising 2026》"
    return b


# ---------------------------------------------------------------- 三级降级
# 降级原则：保留结论可用。降级后的结论必须打标，不能当正常结论使用。
DEGRADATION_LEVELS = {
    "http_rate_limit": {
        "level": 1,
        "name": "接口限流转批量异步",
        "effect": "拉取改走批量异步，结论标注数据延迟",
        "tag": "数据延迟",
    },
    "vector_timeout": {
        "level": 2,
        "name": "向量检索降级关键词",
        "effect": "Milvus 超时后改关键词倒排检索，召回条数下降",
        "tag": "关键词降级",
    },
    "llm_unavailable": {
        "level": 3,
        "name": "模型不可用切模板",
        "effect": "解释与文案走确定性模板，报告标注「本次为规则结论」",
        "tag": "规则结论",
    },
    "track_missing": {
        "level": 1,
        "name": "单轨数据缺失",
        "effect": "只降该轨并标注「数据不足」，其余两轨照常出结论",
        "tag": "数据不足",
    },
}

DEFAULT_DEGRADATION = {
    "http_rate_limit": False,
    "vector_timeout": False,
    "llm_unavailable": False,
    "track_missing": None,  # funnel / structure / competitor
}

# ---------------------------------------------------------------- 编排常量
ORCH = {
    "max_rounds": 2,
    "deviation_threshold_pct": 12.0,
    "readback_window_hours": 24,
    "track_timeout_seconds": 15,
}

# 节点定义的唯一来源：前端节点图、后端注册表都读这里，避免两处维护
NODE_META = [
    # 诊断 Agent（8）
    ("D1", "数据接入", "diagnose", "ingest", "tool"),
    ("D2", "统一口径", "diagnose", "caliber", "rule"),
    ("D3", "漏斗轨", "diagnose", "funnel", "rule"),
    ("D4", "结构轨", "diagnose", "structure", "rule"),
    ("D5", "竞品轨", "diagnose", "competitor", "rule"),
    ("D6", "汇合归因", "diagnose", "attribution", "rule"),
    ("D7", "问题清单", "diagnose", "issues", "rule"),
    ("D8", "证据打包", "diagnose", "evidence", "rule"),
    # 素材 Agent（7）
    ("C1", "素材 Brief", "creative", "brief", "tool"),
    ("C2", "卖点提炼", "creative", "selling_point", "llm"),
    ("C3", "人群匹配", "creative", "audience_match", "llm"),
    ("C4", "主图文案", "creative", "main_image", "llm"),
    ("C5", "短视频脚本", "creative", "video_script", "llm"),
    ("C6", "A/B 方案", "creative", "ab_plan", "rule"),
    ("C7", "合规校验", "creative", "compliance", "rule"),
    # 投放 Agent（10）
    ("A1", "账户体检", "ads", "account_check", "rule"),
    ("A2", "问题定位", "ads", "issue_mapping", "rule"),
    ("A3", "出价建议", "ads", "bid_suggest", "rule"),
    ("A4", "预算分配", "ads", "budget_alloc", "rule"),
    ("A5", "调整方案", "ads", "compose", "rule"),
    ("A6", "审批拦截", "ads", "approval_gate", "rule"),
    ("A7", "执行下发", "ads", "execute", "tool"),
    ("A8", "效果回读", "ads", "readback", "tool"),
    ("A9", "止损判定", "ads", "stoploss", "rule"),
    ("A10", "结案沉淀", "ads", "settle", "llm"),
]

# 涉及花钱、一律不进自动执行路径的节点（图上的黄色节点）
MONEY_NODES = {"A3", "A4", "A6", "A9"}
