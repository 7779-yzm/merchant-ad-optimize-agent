# -*- coding: utf-8 -*-
"""应用配置。

配置来源优先级：环境变量 > 默认值。
之所以不用 pydantic-settings，是为了让演示环境只依赖 fastapi / sqlalchemy / pyjwt
这三个必要包，减少领导在自己电脑上复现时的安装成本。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
RAW_DIR = DATA_DIR / "raw"
PROCESSED_DIR = DATA_DIR / "processed"
WEB_DIR = BASE_DIR / "web"


def _env(key: str, default: str) -> str:
    return os.environ.get(key, default)


def _env_int(key: str, default: int) -> int:
    try:
        return int(os.environ.get(key, default))
    except (TypeError, ValueError):
        return default


def _env_float(key: str, default: float) -> float:
    try:
        return float(os.environ.get(key, default))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class Settings:
    """运行期配置。"""

    app_name: str = "商家经营诊断与广告投放优化平台"
    app_version: str = "1.0.0"
    host: str = field(default_factory=lambda: _env("APP_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _env_int("APP_PORT", 8088))

    # 数据库：默认 SQLite，方便零配置演示；
    # 生产环境通过 APP_DB_URL 切到 PostgreSQL（repository 层未使用方言特有语法）
    db_url: str = field(
        default_factory=lambda: _env("APP_DB_URL", f"sqlite:///{(DATA_DIR / 'platform.db').as_posix()}")
    )

    # 鉴权
    jwt_secret: str = field(default_factory=lambda: _env("APP_JWT_SECRET", "dev-secret-change-me-please-32bytes-minimum"))
    jwt_algorithm: str = "HS256"
    access_ttl_seconds: int = field(default_factory=lambda: _env_int("APP_ACCESS_TTL", 7200))
    refresh_ttl_seconds: int = field(default_factory=lambda: _env_int("APP_REFRESH_TTL", 604800))

    # 演示节奏：生产环境设 0，节点耗时以真实计算为准
    node_delay_ms: int = field(default_factory=lambda: _env_int("APP_NODE_DELAY_MS", 80))
    # 演示模式下回读窗口按秒模拟，生产为 24 小时
    readback_window_hours: int = 24

    # 模型网关：配置了 base_url 才走真实模型，否则走确定性模板（离线可跑）
    llm_base_url: str = field(default_factory=lambda: _env("APP_LLM_BASE_URL", ""))
    llm_api_key: str = field(default_factory=lambda: _env("APP_LLM_API_KEY", ""))
    llm_model: str = field(default_factory=lambda: _env("APP_LLM_MODEL", "qwen2.5-7b-instruct"))
    llm_timeout_seconds: int = field(default_factory=lambda: _env_int("APP_LLM_TIMEOUT", 8))
    llm_circuit_break_seconds: int = field(default_factory=lambda: _env_int("APP_LLM_CIRCUIT", 300))

    # 编排
    max_rounds: int = 2
    deviation_threshold_pct: float = field(default_factory=lambda: _env_float("APP_DEVIATION_PCT", 12.0))
    track_timeout_seconds: int = field(default_factory=lambda: _env_int("APP_TRACK_TIMEOUT", 15))

    # 业务规则阈值（可被规则引擎读取；改动需审计）
    category_benchmark_source: str = "SellerApp《The State of Amazon Advertising 2026》类目基准"
    usd_to_gbp: float = 0.79

    @property
    def data_dir(self) -> Path:
        return DATA_DIR

    @property
    def raw_dir(self) -> Path:
        return RAW_DIR

    @property
    def processed_dir(self) -> Path:
        return PROCESSED_DIR


settings = Settings()

for _p in (DATA_DIR, RAW_DIR, PROCESSED_DIR):
    _p.mkdir(parents=True, exist_ok=True)
