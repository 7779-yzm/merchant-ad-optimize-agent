# -*- coding: utf-8 -*-
"""ORM 模型。

表的划分对应架构里的「数据层」：
- 业务数据：shops / shop_daily_metrics / structure_snapshots / ad_plans / ad_plan_daily
- 会话与编排：threads / messages / runs / graph_checkpoints / approvals
- 执行与回读：executions / readbacks
- 沉淀与审计：memory_items / audit_logs / llm_traces / tool_traces / eval_results
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


# ------------------------------------------------------------------ 业务数据
class Shop(Base):
    __tablename__ = "shops"

    shop_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    category: Mapped[str] = mapped_column(String(64))
    site_country: Mapped[str] = mapped_column(String(64))
    currency: Mapped[str] = mapped_column(String(8), default="GBP")
    scale: Mapped[str] = mapped_column(String(16), default="中型")
    operator_id: Mapped[str] = mapped_column(String(32), default="OP001")
    daily_budget_cap: Mapped[float] = mapped_column(Float, default=4500.0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ShopDailyMetric(Base):
    """店铺日经营指标。所有字段来自公开数据集的聚合，口径见 metrics.py。"""

    __tablename__ = "shop_daily_metrics"
    __table_args__ = (UniqueConstraint("shop_id", "stat_date", name="uq_shop_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    shop_id: Mapped[str] = mapped_column(String(32), ForeignKey("shops.shop_id"), index=True)
    stat_date: Mapped[datetime] = mapped_column(Date, index=True)
    sessions: Mapped[int] = mapped_column(Integer, default=0)        # 会话数（曝光代理指标）
    product_views: Mapped[int] = mapped_column(Integer, default=0)   # 商品详情页浏览
    orders: Mapped[int] = mapped_column(Integer, default=0)          # 下单数
    paid_orders: Mapped[int] = mapped_column(Integer, default=0)     # 支付成功订单
    repeat_orders: Mapped[int] = mapped_column(Integer, default=0)   # 复购订单
    units: Mapped[int] = mapped_column(Integer, default=0)           # 件数
    gmv: Mapped[float] = mapped_column(Float, default=0.0)
    ad_clicks: Mapped[int] = mapped_column(Integer, default=0)
    ad_orders: Mapped[int] = mapped_column(Integer, default=0)
    ad_spend: Mapped[float] = mapped_column(Float, default=0.0)
    ad_gmv: Mapped[float] = mapped_column(Float, default=0.0)


class StructureSnapshot(Base):
    """四结构快照：商品 / 价格带 / 客群 / 订单规模。来自真实交易聚合。"""

    __tablename__ = "structure_snapshots"
    __table_args__ = (
        UniqueConstraint("shop_id", "period", "dim", "bucket", name="uq_struct"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    shop_id: Mapped[str] = mapped_column(String(32), index=True)
    period: Mapped[str] = mapped_column(String(8))     # cur / prev
    dim: Mapped[str] = mapped_column(String(16))       # product / price_band / audience / order_size
    bucket: Mapped[str] = mapped_column(String(32))
    gmv: Mapped[float] = mapped_column(Float, default=0.0)
    share: Mapped[float] = mapped_column(Float, default=0.0)
    orders: Mapped[int] = mapped_column(Integer, default=0)


class Product(Base):
    """商品维表：来自公开交易数据集的真实商品，供素材生成与商品结构使用。"""

    __tablename__ = "products"
    __table_args__ = (UniqueConstraint("shop_id", "stock_code", name="uq_shop_product"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    shop_id: Mapped[str] = mapped_column(String(32), index=True)
    stock_code: Mapped[str] = mapped_column(String(32))
    description: Mapped[str] = mapped_column(String(256))
    category: Mapped[str] = mapped_column(String(64))
    price: Mapped[float] = mapped_column(Float, default=0.0)
    units: Mapped[int] = mapped_column(Integer, default=0)
    gmv: Mapped[float] = mapped_column(Float, default=0.0)


class CompetitorSnapshot(Base):
    """同类站点对标：同源数据集的站点份额变化，用于抢占份额归因。"""

    __tablename__ = "competitor_snapshots"
    __table_args__ = (UniqueConstraint("shop_id", "period", "peer", name="uq_peer"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    shop_id: Mapped[str] = mapped_column(String(32), index=True)
    period: Mapped[str] = mapped_column(String(8))
    peer: Mapped[str] = mapped_column(String(64))
    gmv: Mapped[float] = mapped_column(Float, default=0.0)
    share: Mapped[float] = mapped_column(Float, default=0.0)
    is_self: Mapped[int] = mapped_column(Integer, default=0)


class AdPlan(Base):
    __tablename__ = "ad_plans"

    plan_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    shop_id: Mapped[str] = mapped_column(String(32), ForeignKey("shops.shop_id"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    channel: Mapped[str] = mapped_column(String(32))        # 渠道档位
    channel_code: Mapped[str] = mapped_column(String(16))   # 数据集的匿名流量类型
    status: Mapped[str] = mapped_column(String(16), default="enabled")
    daily_budget: Mapped[float] = mapped_column(Float, default=0.0)
    bid: Mapped[float] = mapped_column(Float, default=0.0)
    target_roi: Mapped[float] = mapped_column(Float, default=2.4)
    freq: Mapped[float] = mapped_column(Float, default=0.0)
    is_protected: Mapped[int] = mapped_column(Integer, default=0)
    creative_age_days: Mapped[int] = mapped_column(Integer, default=30)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AdPlanDaily(Base):
    __tablename__ = "ad_plan_daily"
    __table_args__ = (
        UniqueConstraint("plan_id", "stat_date", name="uq_plan_date"),
        Index("ix_plan_date", "plan_id", "stat_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plan_id: Mapped[str] = mapped_column(String(32), ForeignKey("ad_plans.plan_id"))
    stat_date: Mapped[datetime] = mapped_column(Date)
    impressions: Mapped[int] = mapped_column(Integer, default=0)
    clicks: Mapped[int] = mapped_column(Integer, default=0)
    orders: Mapped[int] = mapped_column(Integer, default=0)
    spend: Mapped[float] = mapped_column(Float, default=0.0)
    revenue: Mapped[float] = mapped_column(Float, default=0.0)
    freq: Mapped[float] = mapped_column(Float, default=0.0)


# ------------------------------------------------------------------ 会话与编排
class Thread(Base):
    __tablename__ = "threads"

    thread_id: Mapped[str] = mapped_column(String(48), primary_key=True)
    shop_id: Mapped[str] = mapped_column(String(32), index=True)
    run_id: Mapped[str] = mapped_column(String(48), index=True)
    status: Mapped[str] = mapped_column(String(16), default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Run(Base):
    __tablename__ = "runs"

    run_id: Mapped[str] = mapped_column(String(48), primary_key=True)
    shop_id: Mapped[str] = mapped_column(String(32), index=True)
    thread_id: Mapped[str] = mapped_column(String(48), index=True)
    round: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    mode: Mapped[str] = mapped_column(String(16), default="prod")
    degradation: Mapped[dict] = mapped_column(JSON, default=dict)
    cost_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_by: Mapped[str] = mapped_column(String(32), default="system")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    thread_id: Mapped[str] = mapped_column(String(48), index=True)
    node: Mapped[str] = mapped_column(String(48))
    agent: Mapped[str] = mapped_column(String(24))
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class GraphCheckpoint(Base):
    """LangGraph Checkpointer 的落库实现：每个节点执行后写一份完整状态。"""

    __tablename__ = "graph_checkpoints"
    __table_args__ = (Index("ix_ckpt_thread_seq", "thread_id", "seq"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    thread_id: Mapped[str] = mapped_column(String(48))
    run_id: Mapped[str] = mapped_column(String(48), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=0)
    node: Mapped[str] = mapped_column(String(48))
    state: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Approval(Base):
    __tablename__ = "approvals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(48), index=True)
    shop_id: Mapped[str] = mapped_column(String(32), index=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    decision: Mapped[str] = mapped_column(String(16), default="pending")
    reason: Mapped[str] = mapped_column(Text, default="")
    actor: Mapped[str] = mapped_column(String(32), default="")
    actor_role: Mapped[str] = mapped_column(String(16), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Execution(Base):
    __tablename__ = "executions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(48), index=True)
    plan_id: Mapped[str] = mapped_column(String(32))
    action: Mapped[str] = mapped_column(String(24))
    before_value: Mapped[float] = mapped_column(Float, default=0.0)
    after_value: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(16), default="applied")
    vendor_resp: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Readback(Base):
    __tablename__ = "readbacks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(48), index=True)
    plan_id: Mapped[str] = mapped_column(String(32))
    window_hours: Mapped[int] = mapped_column(Integer, default=24)
    predicted_roi: Mapped[float] = mapped_column(Float, default=0.0)
    actual_roi: Mapped[float] = mapped_column(Float, default=0.0)
    actual_spend: Mapped[float] = mapped_column(Float, default=0.0)
    actual_revenue: Mapped[float] = mapped_column(Float, default=0.0)
    deviation_pct: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ------------------------------------------------------------------ 沉淀与审计
class MemoryItem(Base):
    __tablename__ = "memory_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    shop_id: Mapped[str] = mapped_column(String(32), index=True)
    category: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(16))     # playbook / creative
    title: Mapped[str] = mapped_column(String(160))
    content: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    vector: Mapped[list] = mapped_column(JSON, default=list)
    roi_lift_pct: Mapped[float] = mapped_column(Float, default=0.0)
    tags: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(32), default="system")
    actor_role: Mapped[str] = mapped_column(String(16), default="system")
    action: Mapped[str] = mapped_column(String(64))
    resource: Mapped[str] = mapped_column(String(96), default="")
    detail: Mapped[dict] = mapped_column(JSON, default=dict)


class LlmTrace(Base):
    __tablename__ = "llm_traces"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(48), index=True)
    node: Mapped[str] = mapped_column(String(48))
    call_point: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(24), default="template")
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="ok")
    degraded: Mapped[int] = mapped_column(Integer, default=0)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ToolTrace(Base):
    __tablename__ = "tool_traces"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(48), index=True)
    node: Mapped[str] = mapped_column(String(48))
    tool: Mapped[str] = mapped_column(String(48))
    layer: Mapped[str] = mapped_column(String(16))     # rule / llm / mcp / vector / http
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="ok")
    degraded: Mapped[int] = mapped_column(Integer, default=0)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class EvalResult(Base):
    __tablename__ = "eval_results"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64))
    scope: Mapped[str] = mapped_column(String(24))       # offline / online / method
    metric: Mapped[str] = mapped_column(String(48))
    value: Mapped[float] = mapped_column(Float, default=0.0)
    unit: Mapped[str] = mapped_column(String(16), default="")
    sample_size: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
