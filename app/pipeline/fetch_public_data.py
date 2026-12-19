# -*- coding: utf-8 -*-
"""公开数据获取（可复现）。

线上到 UCI / GitHub 的带宽不稳定，单连接下载经常在 5~7MB 处被掐断，
所以这里实现「多线程分片 + 断点续传」：先探测总大小，再按 Range 并发下载，
最后做完整性校验（zip 容器结构校验 / CSV 行数校验）。

用法：
    python -m app.pipeline.fetch_public_data
"""
from __future__ import annotations

import csv
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from app.settings import RAW_DIR

DATASETS = [
    {
        "name": "online_retail",
        "file": "online_retail.csv",
        "kind": "csv",
        "min_rows": 500_000,
        "sources": [
            "https://ghproxy.net/https://raw.githubusercontent.com/dbdmg/data-science-lab/master/datasets/online_retail.csv",
            "https://raw.githubusercontent.com/dbdmg/data-science-lab/master/datasets/online_retail.csv",
            "https://archive.ics.uci.edu/ml/machine-learning-databases/00352/Online%20Retail.xlsx",
        ],
        "source_note": "UCI Online Retail（通过镜像分发）",
    },
    {
        "name": "online_shoppers",
        "file": "online_shoppers.zip",
        "kind": "zip",
        "sources": [
            "https://archive.ics.uci.edu/static/public/468/online+shoppers+purchasing+intention+dataset.zip",
        ],
        "source_note": "UCI Online Shoppers Purchasing Intention",
    },
]

CHUNK = 2 << 20  # 2MB
WORKERS = 8
MAX_RETRY = 6


def _probe(url: str) -> tuple[int, bool]:
    """探测总大小与是否支持 Range。"""
    req = urllib.request.Request(url, headers={"Range": "bytes=0-0", "User-Agent": "diagnosis-platform/1.0"})
    with urllib.request.urlopen(req, timeout=45) as resp:
        content_range = resp.headers.get("Content-Range", "")
        status = resp.status
        resp.read()
    if "/" in content_range:
        try:
            return int(content_range.split("/")[-1]), status == 206
        except ValueError:
            return 0, False
    return 0, False


def _fetch_chunk(url: str, dest: Path, start: int, end: int, errors: queue.Queue) -> None:
    pos = start
    attempt = 0
    while pos <= end and attempt < MAX_RETRY:
        try:
            req = urllib.request.Request(
                url, headers={"Range": f"bytes={pos}-{end}", "User-Agent": "diagnosis-platform/1.0"}
            )
            with urllib.request.urlopen(req, timeout=90) as resp:
                data = resp.read()
            if not data:
                break
            with dest.open("r+b") as fh:
                fh.seek(pos)
                fh.write(data)
            pos += len(data)
        except Exception as exc:  # noqa: BLE001
            attempt += 1
            time.sleep(1.5)
            if attempt >= MAX_RETRY:
                errors.put(f"{start}-{end}: {type(exc).__name__} {exc}")
                return


def download_parallel(url: str, dest: Path, workers: int = WORKERS) -> bool:
    total, ranged = _probe(url)
    if not total:
        raise RuntimeError("无法探测文件大小")
    if not ranged:
        raise RuntimeError("源站不支持 Range，改用单连接下载")
    print(f"  总大小 {total / 1024 / 1024:.1f} MB，分 {(total + CHUNK - 1) // CHUNK} 片，{workers} 并发")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("wb") as fh:
        fh.truncate(total)

    errors: queue.Queue = queue.Queue()
    ranges = [(i, min(i + CHUNK - 1, total - 1)) for i in range(0, total, CHUNK)]
    q: queue.Queue = queue.Queue()
    for r in ranges:
        q.put(r)
    done = {"n": 0}
    lock = threading.Lock()

    def worker():
        while True:
            try:
                start, end = q.get_nowait()
            except queue.Empty:
                return
            _fetch_chunk(url, dest, start, end, errors)
            with lock:
                done["n"] += 1
                if done["n"] % 5 == 0 or done["n"] == len(ranges):
                    print(f"  进度 {done['n']}/{len(ranges)} 片")

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(workers)]
    t0 = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    size = dest.stat().st_size
    print(f"  完成 {size / 1024 / 1024:.1f} MB，用时 {time.time() - t0:.1f}s")
    if not errors.empty():
        print(f"  [warn] {errors.qsize()} 个分片重试后仍失败")
        return False
    return size == total


def _valid(path: Path, kind: str, min_rows: int) -> tuple[bool, str]:
    if not path.exists() or path.stat().st_size < 1024:
        return False, "文件不存在或过小"
    if kind == "zip":
        return (zipfile.is_zipfile(path), "zip 容器校验")
    if kind == "xlsx":
        return (zipfile.is_zipfile(path), "xlsx 容器校验")
    # CSV：抽头 + 尾部行数校验
    try:
        with path.open(encoding="utf-8-sig", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader)
            count = sum(1 for _ in reader)
        if "InvoiceNo" not in header:
            return False, f"表头异常: {header[:3]}"
        return (count >= min_rows, f"{count:,} 行数据")
    except UnicodeDecodeError:
        return False, "编码异常（文件不完整）"


def main() -> int:
    print(f"数据目录: {RAW_DIR}")
    failed = []
    for ds in DATASETS:
        dest = RAW_DIR / ds["file"]
        print(f"\n=== {ds['name']} · {ds['source_note']} ===")
        ok, detail = _valid(dest, ds["kind"], ds.get("min_rows", 0))
        if ok:
            print(f"[skip] 已存在且校验通过（{detail}）")
            continue
        if dest.exists():
            print(f"[warn] 现有文件未通过校验（{detail}），重新下载")
            dest.unlink()
        last_error = ""
        for url in ds["sources"]:
            try:
                print(f"  尝试源: {url[:80]}")
                if download_parallel(url, dest):
                    ok, detail = _valid(dest, ds["kind"], ds.get("min_rows", 0))
                    if ok:
                        print(f"[ok] {dest.name}（{detail}）")
                        break
                print(f"  校验失败：{detail}")
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
                print(f"  失败：{last_error}")
        else:
            failed.append(ds["name"])
    if failed:
        print(f"\n以下数据集未就绪: {failed}")
        return 1
    print("\n全部公开数据就绪。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
