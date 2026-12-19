# -*- coding: utf-8 -*-
"""工具层 · 向量检索。

生产环境用 Milvus + BGE-M3 做向量化与召回；演示环境不联网、不装模型，
这里用「确定性哈希向量」实现同样的接口（embed / add / search），
向量维度、余弦相似度算法与 Milvus 一致，切换时只替换 embed() 与后端实现。

降级：Milvus 超时 → 关键词倒排检索（score = 词项重合 + 标题加权），并在结果里打标。
"""
from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import MemoryItem

DIM = 128
_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]")


def tokenize(text: str) -> list[str]:
    text = text.lower()
    tokens = _TOKEN_RE.findall(text)
    # 中文单字再拼二元组，提升「价格带」「复购率」这类词的区分度
    cjk = [t for t in tokens if len(t) == 1 and "\u4e00" <= t <= "\u9fff"]
    bigrams = [cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1)]
    return tokens + bigrams


def embed(text: str) -> list[float]:
    """确定性哈希向量：同一文本永远得到同一向量，便于复算与缓存。"""
    vec = [0.0] * DIM
    for tok in tokenize(text):
        h = int(hashlib.sha256(tok.encode("utf-8")).hexdigest()[:16], 16)
        idx = h % DIM
        sign = 1.0 if (h >> 20) % 2 == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    return [round(v / norm, 6) for v in vec] if norm else vec


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


@dataclass
class VectorItem:
    id: int
    title: str
    content: str
    kind: str
    category: str
    shop_id: str
    roi_lift_pct: float
    tags: list[str] = field(default_factory=list)
    vector: list[float] = field(default_factory=list)

    def to_dict(self, score: float, mode: str) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "content": self.content,
            "kind": self.kind,
            "category": self.category,
            "shop_id": self.shop_id,
            "roi_lift_pct": self.roi_lift_pct,
            "tags": self.tags,
            "score": round(score, 4),
            "mode": mode,
        }


class VectorStore:
    def __init__(self, session: Session | None = None):
        self.session = session
        self.items: list[VectorItem] = []

    def load(self, category: str | None = None) -> "VectorStore":
        if not self.session:
            return self
        stmt = select(MemoryItem)
        if category:
            stmt = stmt.where(MemoryItem.category == category)
        rows = self.session.execute(stmt).scalars().all()
        self.items = [
            VectorItem(
                id=r.id,
                title=r.title,
                content=r.content,
                kind=r.kind,
                category=r.category,
                shop_id=r.shop_id,
                roi_lift_pct=r.roi_lift_pct,
                tags=r.tags or [],
                vector=r.vector or embed(f"{r.title} {r.content}"),
            )
            for r in rows
        ]
        return self

    def add(self, shop_id: str, category: str, kind: str, title: str, content: str,
            roi_lift_pct: float = 0.0, tags: list[str] | None = None, payload: dict | None = None) -> int:
        """写入长期记忆。生产环境同一份内容会同时写 Milvus 与 PostgreSQL。"""
        if not self.session:
            raise RuntimeError("VectorStore 未绑定数据库会话")
        item = MemoryItem(
            shop_id=shop_id,
            category=category,
            kind=kind,
            title=title,
            content=content,
            payload=payload or {},
            vector=embed(f"{title} {content}"),
            roi_lift_pct=roi_lift_pct,
            tags=tags or [],
        )
        self.session.add(item)
        self.session.flush()
        self.items.append(
            VectorItem(
                id=item.id,
                title=title,
                content=content,
                kind=kind,
                category=category,
                shop_id=shop_id,
                roi_lift_pct=roi_lift_pct,
                tags=tags or [],
                vector=item.vector,
            )
        )
        return item.id

    def search(self, query: str, top_k: int = 3, kind: str | None = None, degraded: bool = False) -> list[dict]:
        pool = [i for i in self.items if (kind is None or i.kind == kind)]
        if not pool:
            return []
        if degraded:
            return self._keyword_search(query, pool, top_k)
        qv = embed(query)
        scored = [(cosine(qv, i.vector), i) for i in pool]
        scored.sort(key=lambda x: -x[0])
        return [i.to_dict(s, "vector") for s, i in scored[:top_k] if s > 0]

    @staticmethod
    def _keyword_search(query: str, pool: list[VectorItem], top_k: int) -> list[dict]:
        """降级检索：词项重合度 + 标题命中加权。"""
        q = set(tokenize(query))
        scored = []
        for item in pool:
            tokens = set(tokenize(f"{item.title} {item.content}"))
            if not q:
                continue
            overlap = len(q & tokens) / len(q)
            title_hit = len(q & set(tokenize(item.title))) / len(q)
            score = overlap * 0.7 + title_hit * 0.3
            if score > 0:
                scored.append((score, item))
        scored.sort(key=lambda x: -x[0])
        return [i.to_dict(s, "keyword") for s, i in scored[:top_k]]

    def stats(self) -> dict:
        kinds: dict[str, int] = {}
        for i in self.items:
            kinds[i.kind] = kinds.get(i.kind, 0) + 1
        return {"total": len(self.items), "dim": DIM, "kinds": kinds, "backend": "milvus-compatible-memory"}
