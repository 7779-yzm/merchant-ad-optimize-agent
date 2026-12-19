# -*- coding: utf-8 -*-
"""一键初始化：建表 + 公开数据入库。

重复执行是安全的：数据表会被重建，避免演示数据越跑越脏。
"""
from __future__ import annotations

from sqlalchemy import select

from app.db.base import engine, session_scope
from app.db.models import Base, Shop
from app.settings import RAW_DIR


def main() -> None:
    import sys

    force = "--force" in sys.argv
    Base.metadata.create_all(engine)
    print("[bootstrap] 数据表已就绪")
    with session_scope() as s:
        existing = s.execute(select(Shop)).scalars().all()
        if existing and not force:
            print(f"[bootstrap] 已存在 {len(existing)} 家店铺，跳过 ETL（如需重建加 --force）")
            return
    csv_path = RAW_DIR / "online_retail.csv"
    xlsx_path = RAW_DIR / "OnlineRetail.xlsx"
    if not csv_path.exists() and not xlsx_path.exists():
        print("[bootstrap] 未找到公开数据，开始下载...")
        from app.pipeline import fetch_public_data
        fetch_public_data.main()
    from app.pipeline import ingest
    print("[bootstrap] 开始清洗与入库...")
    with session_scope() as s:
        info = ingest.build(s)
    print(f"[bootstrap] 完成: {info}")


if __name__ == "__main__":
    main()
