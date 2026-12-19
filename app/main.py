# -*- coding: utf-8 -*-
"""应用装配。

启动顺序：建表 → 挂载路由 → 挂载前端静态资源。
前端是零构建的静态页面，直接由 FastAPI 托管，双击 start.bat 即可完整演示。
"""
from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes import router
from app.db.base import engine
from app.db.models import Base
from app.settings import WEB_DIR, settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("app")

app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description="商家经营诊断与广告投放优化多 Agent 平台 · 演示环境",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router)


@app.on_event("startup")
def _startup() -> None:
    Base.metadata.create_all(engine)
    logger.info("数据库就绪: %s", settings.db_url)
    logger.info("前端目录: %s", WEB_DIR)


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):  # noqa: ANN001
    logger.exception("未处理异常 %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"detail": f"{type(exc).__name__}: {exc}"})


if WEB_DIR.exists():
    app.mount("/assets", StaticFiles(directory=WEB_DIR / "assets"), name="assets")


@app.get("/")
def index():
    index_file = WEB_DIR / "index.html"
    if not index_file.exists():
        return JSONResponse(status_code=503, content={"detail": "前端资源缺失，请确认 web/index.html 存在"})
    return FileResponse(index_file, headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/favicon.ico")
def favicon():
    return JSONResponse(status_code=204, content=None)
