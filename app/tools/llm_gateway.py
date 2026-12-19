# -*- coding: utf-8 -*-
"""工具层 · 模型网关。

全平台只有一个模型入口，且必须走这里，原因：
1. 统一超时、重试、401/429 熔断（熔断 300 秒）；
2. 统一 trace（Langfuse 的落库替身：llm_traces 表）；
3. 模型不可用时统一切模板化结论，并在报告里打标，不让「规则结论」冒充模型结论。

调用点固定 5 个：归因解释 / 策略建议 / 卖点提炼 / 文案 / 复盘总结。
模型只产出自然语言，**不产出任何数值**。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable

from app.settings import settings

CALL_POINTS = {
    "attribution_explain": "归因解释",
    "strategy_suggest": "策略建议",
    "selling_point": "卖点提炼",
    "copywriting": "主图文案与脚本",
    "settle_summary": "复盘总结",
}


@dataclass
class LlmResult:
    text: str
    call_point: str
    provider: str            # remote / template
    model: str
    latency_ms: int
    degraded: bool
    status: str = "ok"       # ok / circuit_open / timeout / http_error / not_configured
    prompt_tokens: int = 0
    completion_tokens: int = 0
    extra: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "call_point": self.call_point,
            "provider": self.provider,
            "model": self.model,
            "latency_ms": self.latency_ms,
            "degraded": self.degraded,
            "status": self.status,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
        }


class CircuitBreaker:
    """401/429 触发熔断，熔断期内直接走模板，避免把整条链路拖死。"""

    def __init__(self, cooldown_seconds: int):
        self.cooldown = cooldown_seconds
        self.opened_at: float = 0.0
        self.reason: str = ""
        self._lock = threading.Lock()

    @property
    def is_open(self) -> bool:
        with self._lock:
            if not self.opened_at:
                return False
            return (time.time() - self.opened_at) < self.cooldown

    def trip(self, reason: str) -> None:
        with self._lock:
            self.opened_at = time.time()
            self.reason = reason

    def reset(self) -> None:
        with self._lock:
            self.opened_at = 0.0
            self.reason = ""

    def snapshot(self) -> dict:
        opened = self.is_open
        return {
            "open": opened,
            "cooldown_seconds": self.cooldown,
            "reason": self.reason,
            "remaining_seconds": max(0, int(self.cooldown - (time.time() - self.opened_at))) if opened else 0,
        }


class LlmGateway:
    def __init__(self) -> None:
        self.breaker = CircuitBreaker(settings.llm_circuit_break_seconds)
        self.model = settings.llm_model

    @property
    def configured(self) -> bool:
        return bool(settings.llm_base_url)

    def call(
        self,
        call_point: str,
        prompt: str,
        fallback: Callable[[], str],
        force_degrade: bool = False,
        temperature: float = 0.3,
    ) -> LlmResult:
        """统一调用入口。fallback 必须是确定性模板，保证降级后结论仍然可用。"""
        started = time.perf_counter()

        def _fallback(status: str, provider: str = "template") -> LlmResult:
            text = fallback()
            latency = int((time.perf_counter() - started) * 1000)
            return LlmResult(
                text=text,
                call_point=call_point,
                provider=provider,
                model="rule-template",
                latency_ms=latency,
                degraded=True,
                status=status,
            )

        if call_point not in CALL_POINTS:
            # 未注册的调用点直接拒绝，防止有人绕过网关偷偷加调用
            raise ValueError(f"未注册的模型调用点: {call_point}")

        if force_degrade:
            return _fallback("degraded_by_switch")
        if not self.configured:
            return _fallback("not_configured")
        if self.breaker.is_open:
            return _fallback("circuit_open")

        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": "你是电商经营诊断助手，只做解释与建议，不得编造未给出的数字。"},
                {"role": "user", "content": prompt},
            ],
            "temperature": temperature,
            "max_tokens": 600,
        }
        req = urllib.request.Request(
            url=f"{settings.llm_base_url.rstrip('/')}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {settings.llm_api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=settings.llm_timeout_seconds) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            text = body["choices"][0]["message"]["content"].strip()
            usage = body.get("usage", {})
            latency = int((time.perf_counter() - started) * 1000)
            return LlmResult(
                text=text,
                call_point=call_point,
                provider="remote",
                model=self.model,
                latency_ms=latency,
                degraded=False,
                prompt_tokens=usage.get("prompt_tokens", 0),
                completion_tokens=usage.get("completion_tokens", 0),
            )
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403, 429):
                self.breaker.trip(f"HTTP {exc.code}")
                return _fallback("circuit_open")
            return _fallback(f"http_{exc.code}")
        except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError):
            return _fallback("timeout")


gateway = LlmGateway()
