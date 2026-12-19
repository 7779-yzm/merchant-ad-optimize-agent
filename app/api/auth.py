# -*- coding: utf-8 -*-
"""接入层 · 鉴权。

JWT 双 token：
    access_token  —— 2 小时，带角色与 scope，接口校验用
    refresh_token —— 7 天，只能换新 access

两类身份：
    merchant 商家端：只能看自己店铺，可审批自己店铺的预算变动
    operator 投手端：可看全部店铺、可跑批量
数据隔离靠 shop_id，权限隔离靠 scope，两个都要校验。
"""
from __future__ import annotations

import time
from dataclasses import dataclass

import jwt
from fastapi import Depends, HTTPException, Query, Request

from app.settings import settings

ROLE_SCOPES = {
    "merchant": ["diagnosis:read", "approval:write"],
    "operator": ["diagnosis:read", "approval:write", "shop:all", "batch:run"],
}
ROLE_NAMES = {"merchant": "商家端", "operator": "投手端（服务商）"}


@dataclass
class Principal:
    user_id: str
    role: str
    shop_id: str | None
    scopes: list[str]

    def can_access_shop(self, shop_id: str) -> bool:
        return "shop:all" in self.scopes or self.shop_id == shop_id


def create_token(user_id: str, role: str, shop_id: str | None, token_type: str) -> dict:
    ttl = settings.access_ttl_seconds if token_type == "access" else settings.refresh_ttl_seconds
    now = int(time.time())
    payload = {
        "sub": user_id,
        "role": role,
        "shop_id": shop_id,
        "scopes": ROLE_SCOPES[role],
        "typ": token_type,
        "iat": now,
        "exp": now + ttl,
    }
    token = jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    return {
        "token": token,
        "token_type": "Bearer",
        "expires_in": ttl,
        "role": role,
        "role_name": ROLE_NAMES[role],
        "scopes": ROLE_SCOPES[role],
        "shop_id": shop_id,
    }


def decode_token(token: str, expect: str = "access") -> dict:
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="token 已过期")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="token 无效")
    if payload.get("typ") != expect:
        raise HTTPException(status_code=401, detail=f"需要 {expect} 类型 token")
    return payload


def _extract(request: Request) -> str | None:
    auth = request.headers.get("Authorization")
    if auth and auth.startswith("Bearer "):
        return auth[7:]
    return request.query_params.get("token")


def current_principal(request: Request, token: str | None = Query(default=None)) -> Principal:
    raw = token or _extract(request)
    if not raw:
        raise HTTPException(status_code=401, detail="缺少 token")
    payload = decode_token(raw)
    return Principal(
        user_id=payload["sub"],
        role=payload["role"],
        shop_id=payload.get("shop_id"),
        scopes=payload.get("scopes", []),
    )


def require_scope(scope: str):
    def _dep(principal: Principal = Depends(current_principal)) -> Principal:
        if scope not in principal.scopes:
            raise HTTPException(status_code=403, detail=f"缺少权限: {scope}")
        return principal

    return _dep


def check_shop(principal: Principal, shop_id: str) -> None:
    if not principal.can_access_shop(shop_id):
        raise HTTPException(status_code=403, detail="该 token 无权访问此店铺")
