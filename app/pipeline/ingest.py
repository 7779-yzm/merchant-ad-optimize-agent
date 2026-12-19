# -*- coding: utf-8 -*-
"""数据管道 · 公开数据清洗与入库。

输入（公开数据，见 app/pipeline/fetch_public_data.py）：
  1. UCI Online Retail（541,909 条真实交易，2010-12 ~ 2011-12）
  2. UCI Online Shoppers Purchasing Intention（12,330 条真实会话级转化数据）

输出（platform.db）：
  shops / products / shop_daily_metrics / structure_snapshots / competitor_snapshots
  ad_plans / ad_plan_daily / memory_items

口径说明（写入 /api/meta/dictionary，接受审计）：
  · 直采：GMV、订单、客单价、复购、商品结构、价格带结构、客群结构、站点份额
  · 推导：会话数 = 支付订单 ÷ 会话转化率（转化率来自会话数据集按月 × 新老客的真实值）
          有商品页浏览的会话 = 会话 × 真实浏览率（同源按月统计）
  · 推导：广告点击/消耗/ROI = 计划覆盖的订单 × 类目基准 CPC/CTR（SellerApp 2026 基准）
  · 演示输入：计划出价档位系数、日预算，属于商户设置值，按档位规则生成
"""
from __future__ import annotations

import csv
import hashlib
import math
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import openpyxl
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.capability.metrics import resolve_periods
from app.db.base import session_scope
from app.db.models import (
    AdPlan,
    AdPlanDaily,
    CompetitorSnapshot,
    MemoryItem,
    Product,
    Shop,
    ShopDailyMetric,
    StructureSnapshot,
)
from app.policy import benchmark_for
from app.settings import RAW_DIR, PROCESSED_DIR, settings
from app.tools.vector_store import embed

SHOP_COUNT = 5
CUR_DAYS = 7
CATEGORY_RULES = [
    (("CHRISTMAS", "XMAS", "ADVENT"), "节日礼品"),
    (("HEART", "LOVE", "VALENTINE"), "礼赠饰品"),
    (("BAG", "TOTE", "SHOPPER", "LUNCH"), "包袋收纳"),
    (("CANDLE", "HOLDER", "TEALIGHT", "INCENSE"), "香氛烛台"),
    (("MUG", "CUP", "TEA", "COFFEE", "BOWL", "PLATE"), "杯具餐厨"),
    (("FRAME", "PHOTO", "MIRROR", "CLOCK"), "相框装饰"),
    (("SIGN", "HANGING", "DECORATION", "ORNAMENT", "GARLAND"), "墙面装饰"),
    (("PAPER", "CARD", "WRAP", "NOTEBOOK", "STICKER", "PEN", "PENCIL"), "纸品文具"),
    (("LIGHT", "LANTERN", "LAMP"), "灯饰"),
    (("BOX", "STORAGE", "TRAY", "BASKET", "DRAWER"), "收纳整理"),
    (("TOY", "GAME", "PUZZLE", "DOLL", "BALL"), "玩具游戏"),
    (("CAKE", "BAKING", "JAR", "BOTTLE", "KITCHEN"), "厨房用具"),
    (("TOWEL", "APRON", "TEXTILE", "CUSHION", "BLANKET"), "家纺布艺"),
    (("GARDEN", "PLANT", "FLOWER", "VASE"), "花园花器"),
]


def classify(description: str) -> str:
    d = (description or "").upper()
    for keywords, label in CATEGORY_RULES:
        if any(k in d for k in keywords):
            return label
    return "其他"


@dataclass
class Txn:
    invoice: str
    stock: str
    desc: str
    qty: int
    price: float
    dt: datetime
    customer: str
    country: str

    @property
    def cancelled(self) -> bool:
        return self.invoice.upper().startswith("C") or self.qty <= 0 or self.price <= 0


# ------------------------------------------------------------------ 会话数据集
def load_session_stats() -> dict:
    """按月份统计真实会话的浏览率与转化率，并按新老客拆分。"""
    path = RAW_DIR / "shoppers" / "online_shoppers_intention.csv"
    if not path.exists():
        zip_path = RAW_DIR / "online_shoppers.zip"
        if zip_path.exists():
            with zipfile.ZipFile(zip_path) as zf:
                zf.extractall(RAW_DIR / "shoppers")
    if not path.exists():
        raise FileNotFoundError("缺少会话数据集，请先执行 python -m app.pipeline.fetch_public_data")

    monthly: dict[str, dict] = defaultdict(lambda: {"sessions": 0, "with_pv": 0, "paid": 0,
                                                    "new": 0, "new_paid": 0, "ret": 0, "ret_paid": 0})
    overall = {"sessions": 0, "with_pv": 0, "paid": 0, "new": 0, "new_paid": 0, "ret": 0, "ret_paid": 0}
    with path.open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            month = row["Month"]
            pv = int(row["ProductRelated"])
            paid = row["Revenue"].strip().upper() == "TRUE"
            returning = row["VisitorType"] == "Returning_Visitor"
            for bucket in (monthly[month], overall):
                bucket["sessions"] += 1
                bucket["with_pv"] += 1 if pv > 0 else 0
                bucket["paid"] += 1 if paid else 0
                key = "ret" if returning else "new"
                bucket[key] += 1
                bucket[f"{key}_paid"] += 1 if paid else 0
    stats = {}
    for month, b in monthly.items():
        stats[month] = {
            "pv_ratio": b["with_pv"] / b["sessions"] if b["sessions"] else 0.94,
            "cvr": b["paid"] / b["sessions"] if b["sessions"] else 0.15,
            "cvr_new": b["new_paid"] / b["new"] if b["new"] else 0.13,
            "cvr_ret": b["ret_paid"] / b["ret"] if b["ret"] else 0.18,
            "sessions": b["sessions"],
        }
    stats["_overall"] = {
        "pv_ratio": overall["with_pv"] / overall["sessions"],
        "cvr": overall["paid"] / overall["sessions"],
        "cvr_new": overall["new_paid"] / max(1, overall["new"]),
        "cvr_ret": overall["ret_paid"] / max(1, overall["ret"]),
        "sessions": overall["sessions"],
    }
    return stats


# ------------------------------------------------------------------ 交易数据
def load_transactions(path: Path) -> list[Txn]:
    """支持 CSV 与 XLSX 两种来源（同一份公开数据的不同分发格式）。"""
    if path.suffix.lower() == ".csv":
        return _load_csv(path)
    return _load_xlsx(path)


def _parse_datetime(raw) -> datetime | None:
    """兼容公开数据的多种日期格式（UK 数据集为 D/M/YYYY）。"""
    if isinstance(raw, datetime):
        return raw
    if raw is None:
        return None
    s = str(raw).strip().strip('"')
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%m/%d/%Y %H:%M",
                "%d/%m/%Y %H:%M", "%d-%m-%Y %H:%M", "%d/%m/%Y", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _to_txn(invoice, stock, desc, qty, dt, price, customer, country) -> Txn | None:
    if not invoice or not stock or price is None or qty is None:
        return None
    dt = _parse_datetime(dt)
    if dt is None:
        return None
    try:
        qty = int(float(qty))
        price = float(price)
    except (TypeError, ValueError):
        return None
    return Txn(
        invoice=str(invoice).strip(),
        stock=str(stock).strip(),
        desc=(desc or "").strip(),
        qty=qty,
        price=price,
        dt=dt,
        customer=str(int(float(customer))) if customer not in (None, "", "nan") else "",
        country=str(country or "Unknown").strip(),
    )


def _load_csv(path: Path) -> list[Txn]:
    txns: list[Txn] = []
    for encoding in ("utf-8-sig", "latin-1"):
        try:
            with path.open(encoding=encoding, newline="") as fh:
                reader = csv.DictReader(fh)
                for row in reader:
                    t = _to_txn(
                        row.get("InvoiceNo"), row.get("StockCode"), row.get("Description"),
                        row.get("Quantity"), row.get("InvoiceDate"), row.get("UnitPrice"),
                        row.get("CustomerID"), row.get("Country"),
                    )
                    if t:
                        txns.append(t)
            return txns
        except UnicodeDecodeError:
            txns.clear()
            continue
    return txns


def _load_xlsx(path: Path) -> list[Txn]:
    wb = openpyxl.load_workbook(path, read_only=True)
    ws = wb.active
    txns: list[Txn] = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row or row[0] is None:
            continue
        invoice, stock, desc, qty, dt, price, customer, country = (list(row) + [None] * 8)[:8]
        t = _to_txn(invoice, stock, desc, qty, dt, price, customer, country)
        if t:
            txns.append(t)
    wb.close()
    return txns


def month_key(d: date) -> str:
    return d.strftime("%b")


# ------------------------------------------------------------------ 主流程
def build(session: Session) -> dict:
    print("[1/6] 读取会话数据集...")
    sess_stats = load_session_stats()
    overall = sess_stats["_overall"]
    print(f"      会话样本 {overall['sessions']:,}，整体转化率 {overall['cvr']:.2%}，"
          f"新客 {overall['cvr_new']:.2%} / 老客 {overall['cvr_ret']:.2%}")

    csv_path = RAW_DIR / "online_retail.csv"
    xlsx = csv_path if csv_path.exists() else RAW_DIR / "OnlineRetail.xlsx"
    if not xlsx.exists():
        raise FileNotFoundError("缺少交易数据，请先执行 python -m app.pipeline.fetch_public_data")
    print(f"[2/6] 读取公开交易数据（约 54 万行，{xlsx.name}）...")
    txns = load_transactions(xlsx)
    dates = [t.dt.date() for t in txns]
    max_date, min_date = max(dates), min(dates)
    print(f"      交易 {len(txns):,} 行，区间 {min_date} ~ {max_date}")

    # 客户首单日期：用于新老客判定
    first_order: dict[str, date] = {}
    for t in txns:
        if t.cancelled or not t.customer:
            continue
        d = t.dt.date()
        if t.customer not in first_order or d < first_order[t.customer]:
            first_order[t.customer] = d

    cur_end = max_date
    cur_start = cur_end - timedelta(days=CUR_DAYS - 1)
    prev_end = cur_start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=CUR_DAYS - 1)

    # 选店：本期 GMV 前 5 的站点（剔除 United Kingdom 之外的极小站点噪声）
    site_gmv_cur: dict[str, float] = defaultdict(float)
    for t in txns:
        if t.cancelled:
            continue
        d = t.dt.date()
        if cur_start <= d <= cur_end:
            site_gmv_cur[t.country] += t.qty * t.price
    shop_sites = [c for c, _ in sorted(site_gmv_cur.items(), key=lambda x: -x[1])[:SHOP_COUNT]]
    print(f"[3/6] 建店：{shop_sites}")

    _clear(session)

    # 站点全量 GMV（用于份额）
    site_gmv: dict[str, dict[str, float]] = {"cur": defaultdict(float), "prev": defaultdict(float)}
    for t in txns:
        if t.cancelled:
            continue
        d = t.dt.date()
        if cur_start <= d <= cur_end:
            site_gmv["cur"][t.country] += t.qty * t.price
        elif prev_start <= d <= prev_end:
            site_gmv["prev"][t.country] += t.qty * t.price

    shops: list[Shop] = []
    for idx, site in enumerate(shop_sites):
        bench = benchmark_for("礼品家居")
        gm = site_gmv["cur"][site]
        scale = "大型" if idx == 0 else ("中型" if gm > 20000 else "小型")
        shop = Shop(
            shop_id=f"SH{1001 + idx * 37}",
            name=f"{site} 站 · 礼品零售",
            category="礼品家居",
            site_country=site,
            currency="GBP",
            scale=scale,
            operator_id=f"OP{101 + idx}",
            daily_budget_cap=0.0,
        )
        session.add(shop)
        shops.append(shop)
    session.flush()

    print("[4/6] 聚合日指标 / 四结构 / 站点份额 ...")
    processed_rows: list[dict] = []
    for shop in shops:
        _build_shop(session, shop, txns, first_order, sess_stats, cur_start, cur_end,
                    prev_start, prev_end, site_gmv, processed_rows)

    print("[5/6] 生成计划与计划日报（按类目基准校准）...")
    for shop in shops:
        _build_plans(session, shop, txns, cur_start, cur_end, min_date, max_date)

    print("[6/6] 写入长期记忆种子 ...")
    _seed_memory(session, shops)

    session.flush()
    _dump_processed(processed_rows)
    return {"shops": [s.shop_id for s in shops], "txns": len(txns), "cur_period": (cur_start, cur_end)}


def _clear(session: Session) -> None:
    for model in (AdPlanDaily, AdPlan, StructureSnapshot, CompetitorSnapshot, ShopDailyMetric, Product, Shop, MemoryItem):
        session.execute(delete(model))
    session.flush()


def _build_shop(session: Session, shop: Shop, txns: list[Txn], first_order: dict[str, date],
                sess_stats: dict, cur_start: date, cur_end: date,
                prev_start: date, prev_end: date,
                site_gmv: dict[str, dict[str, float]], processed_rows: list[dict]) -> None:
    site = shop.site_country
    daily: dict[date, dict] = defaultdict(lambda: {
        "orders": 0, "paid": 0, "repeat": 0, "units": 0, "gmv": 0.0,
        "new_orders": 0, "batch_invoices": 0,
    })
    structures: dict[tuple[str, str, str], dict] = defaultdict(lambda: {"gmv": 0.0, "orders": 0})
    products: dict[str, dict] = {}

    for t in txns:
        if t.country != site:
            continue
        d = t.dt.date()
        iso = d.isoformat()
        bucket = daily[d]
        bucket["orders"] += 1 if not t.cancelled else 0
        if t.cancelled:
            # 取消单也计入下单量，用于支付成功率口径
            bucket["orders"] += 1
            continue
        units = t.qty
        gmv = units * t.price
        bucket["paid"] += 1
        bucket["units"] += units
        bucket["gmv"] += gmv
        is_repeat = bool(t.customer) and first_order.get(t.customer, d) < d
        if is_repeat:
            bucket["repeat"] += 1
        else:
            bucket["new_orders"] += 1
        if units > 24:
            bucket["batch_invoices"] += 1

        # 四结构（仅本期/上期）
        period = None
        if cur_start <= d <= cur_end:
            period = "cur"
        elif prev_start <= d <= prev_end:
            period = "prev"
        if period:
            cat = classify(t.desc)
            structures[(period, "product", cat)]["gmv"] += gmv
            structures[(period, "product", cat)]["orders"] += 1
            band = _price_band(t.price)
            structures[(period, "price_band", band)]["gmv"] += gmv
            structures[(period, "price_band", band)]["orders"] += 1
            audience = "大额批发" if units > 24 else ("老客复购" if is_repeat else "新客首单")
            structures[(period, "audience", audience)]["gmv"] += gmv
            structures[(period, "audience", audience)]["orders"] += 1
            size = _order_size_band(units)
            structures[(period, "order_size", size)]["gmv"] += gmv
            structures[(period, "order_size", size)]["orders"] += 1

        # 商品维表（全量）
        if t.desc:
            p = products.setdefault(t.stock, {"desc": t.desc, "price": t.price, "units": 0, "gmv": 0.0, "cat": classify(t.desc)})
            p["units"] += units
            p["gmv"] += gmv
            p["price"] = t.price

    # 日指标：会话数与浏览会话数由真实转化率反推
    month_stats = sess_stats
    for d, b in sorted(daily.items()):
        key = month_key(d)
        ms = month_stats.get(key, month_stats["_overall"])
        new_ratio = b["new_orders"] / b["paid"] if b["paid"] else 0.7
        cvr = ms["cvr_new"] * new_ratio + ms["cvr_ret"] * (1 - new_ratio)
        cvr = max(0.02, min(0.45, cvr))
        sessions = int(round(b["paid"] / cvr)) if b["paid"] else int(b["orders"] / max(cvr, 0.01))
        pv_sessions = int(round(sessions * ms["pv_ratio"]))
        session.add(
            ShopDailyMetric(
                shop_id=shop.shop_id,
                stat_date=d,
                sessions=sessions,
                product_views=pv_sessions,
                orders=b["orders"],
                paid_orders=b["paid"],
                repeat_orders=b["repeat"],
                units=b["units"],
                gmv=round(b["gmv"], 2),
            )
        )
        if cur_start <= d <= cur_end:
            processed_rows.append(
                {"shop_id": shop.shop_id, "date": d.isoformat(), "sessions": sessions, "pv_sessions": pv_sessions,
                 "paid_orders": b["paid"], "gmv": round(b["gmv"], 2), "cvr_bench": round(cvr, 6)}
            )

    # 四结构份额
    for period in ("cur", "prev"):
        totals: dict[str, float] = defaultdict(float)
        for (p, dim, bucket), v in structures.items():
            if p == period:
                totals[dim] += v["gmv"]
        for (p, dim, bucket), v in structures.items():
            if p != period:
                continue
            total = totals[dim] or 1.0
            session.add(
                StructureSnapshot(
                    shop_id=shop.shop_id,
                    period=period,
                    dim=dim,
                    bucket=bucket,
                    gmv=round(v["gmv"], 2),
                    share=round(v["gmv"] / total, 6),
                    orders=v["orders"],
                )
            )

    # 站点份额（自身 + 同期 Top4 同类站点）
    peers = sorted(((c, g) for c, g in site_gmv["cur"].items() if c != site), key=lambda x: -x[1])[:4]
    all_sites = [site] + [c for c, _ in peers]
    for period in ("cur", "prev"):
        pool = site_gmv[period]
        total = sum(pool.values()) or 1.0
        for c in all_sites:
            session.add(
                CompetitorSnapshot(
                    shop_id=shop.shop_id, period=period, peer=c, gmv=round(pool.get(c, 0.0), 2),
                    share=round(pool.get(c, 0.0) / total, 6), is_self=1 if c == site else 0,
                )
            )

    # 商品维表
    for stock, p in sorted(products.items(), key=lambda x: -x[1]["gmv"])[:80]:
        session.add(
            Product(
                shop_id=shop.shop_id, stock_code=stock, description=p["desc"][:250],
                category=p["cat"], price=round(p["price"], 2), units=p["units"], gmv=round(p["gmv"], 2),
            )
        )


def _price_band(price: float) -> str:
    if price < 2:
        return "<2"
    if price < 5:
        return "2-5"
    if price < 10:
        return "5-10"
    if price < 20:
        return "10-20"
    return "20+"


def _order_size_band(units: int) -> str:
    if units <= 5:
        return "1-5 件"
    if units <= 20:
        return "6-20 件"
    if units <= 60:
        return "21-60 件"
    return "60+ 件"


# ------------------------------------------------------------------ 计划
PLAN_TEMPLATES = [
    {"key": "core", "name": "核心类目·搜索", "channel": "搜索广告", "pos": 1.02, "acos_factor": 0.72, "freq": 4.0},
    {"key": "second", "name": "次推类目·搜索", "channel": "搜索广告", "pos": 0.72, "acos_factor": 1.00, "freq": 5.1},
    {"key": "new", "name": "新客拉新·信息流", "channel": "信息流", "pos": 1.16, "acos_factor": 1.55, "freq": 6.2},
    {"key": "repeat", "name": "老客复购·推荐", "channel": "推荐广告", "pos": 0.96, "acos_factor": 0.82, "freq": 7.3},
    {"key": "clearance", "name": "低价带清仓", "channel": "信息流", "pos": 1.30, "acos_factor": 2.10, "freq": 8.4},
]

# 广告归因占比：全部成交中由广告带来的比例（公开平台报表口径，演示取 35%）
AD_SHARE = 0.35


def _build_plans(session: Session, shop: Shop, txns: list[Txn], cur_start: date, cur_end: date,
                 min_date: date, max_date: date) -> None:
    bench = benchmark_for(shop.category)
    cpc_usd = sum(bench["cpc"]) / 2
    cpc = round(cpc_usd * settings.usd_to_gbp, 3)
    ctr = sum(bench["ctr"]) / 2

    # 真实客单价（本期）
    seg = {"core": [0.0, 0], "second": [0.0, 0], "new": [0.0, 0], "repeat": [0.0, 0], "clearance": [0.0, 0]}
    cat_gmv: dict[str, float] = defaultdict(float)
    for t in txns:
        if t.cancelled or t.country != shop.site_country:
            continue
        d = t.dt.date()
        if not (cur_start <= d <= cur_end):
            continue
        cat_gmv[classify(t.desc)] += t.qty * t.price
    top_cats = [c for c, _ in sorted(cat_gmv.items(), key=lambda x: -x[1])[:2]] or ["其他", "其他"]

    daily_totals: dict[date, dict] = defaultdict(lambda: {"paid": 0, "gmv": 0.0, "units": 0})
    for t in txns:
        if t.cancelled or t.country != shop.site_country:
            continue
        d = t.dt.date()
        daily_totals[d]["paid"] += 1
        daily_totals[d]["gmv"] += t.qty * t.price
        daily_totals[d]["units"] += t.qty

    # 各计划客单价：用真实分段客单价
    repeat_set = _repeat_customers(txns, shop.site_country, cur_start)
    for t in txns:
        if t.cancelled or t.country != shop.site_country:
            continue
        d = t.dt.date()
        if not (cur_start <= d <= cur_end):
            continue
        gmv = t.qty * t.price
        cat = classify(t.desc)
        if cat == top_cats[0]:
            seg["core"][0] += gmv
            seg["core"][1] += 1
        elif cat == top_cats[1]:
            seg["second"][0] += gmv
            seg["second"][1] += 1
        if t.qty <= 5:
            seg["clearance"][0] += gmv
            seg["clearance"][1] += 1
        is_repeat = bool(t.customer) and t.customer in repeat_set
        key = "repeat" if is_repeat else "new"
        seg[key][0] += gmv
        seg[key][1] += 1

    ad_share = AD_SHARE
    bench_acos = sum(bench["acos"]) / 2
    total_gmv_all = sum(v["gmv"] for v in daily_totals.values()) or 1.0
    total_orders_all = sum(v["paid"] for v in daily_totals.values()) or 1
    # 小站点单量稀疏时，按预算份额兜底，保证每个计划都有可解释的量级
    fallback_share = {"core": 0.34, "second": 0.24, "new": 0.18, "repeat": 0.15, "clearance": 0.09}
    total_budget = 0.0
    for idx, tpl in enumerate(PLAN_TEMPLATES):
        seg_gmv, seg_orders = seg[tpl["key"]]
        if seg_orders < 3:
            share = fallback_share[tpl["key"]]
            seg_gmv = total_gmv_all * share
            seg_orders = max(1, int(total_orders_all * share))
        day_rev = seg_gmv * ad_share / CUR_DAYS
        acos = max(0.08, min(0.85, bench_acos * tpl["acos_factor"]))
        day_spend = day_rev * acos
        budget = max(80.0, round(day_spend * 1.15, -1))
        total_budget += budget
        plan = AdPlan(
            plan_id=f"{shop.shop_id}-P{idx + 1:02d}",
            shop_id=shop.shop_id,
            name=tpl["name"],
            channel=tpl["channel"],
            channel_code=f"CH{idx + 1}",
            status="enabled",
            daily_budget=budget,
            bid=round(cpc * tpl["pos"], 2),
            target_roi=round(1 / bench_acos, 2),
            freq=tpl["freq"],
            is_protected=1 if idx in (0, 1) else 0,
            creative_age_days=30 + idx * 14,
        )
        session.add(plan)
        _emit_plan_daily(session, plan, daily_totals, min_date, max_date,
                         seg_gmv, seg_orders, ad_share, acos, cpc, ctr)

    # 店铺日预算上限：略低于历史预算合计，制造真实的「额度紧」场景
    shop.daily_budget_cap = round(total_budget * 0.88, -1)
    session.flush()


_repeat_cache: dict[tuple[str, date], set[str]] = {}


def _repeat_customers(txns: list[Txn], site: str, cur_start: date) -> set[str]:
    key = (site, cur_start)
    if key in _repeat_cache:
        return _repeat_cache[key]
    seen: set[str] = set()
    repeat: set[str] = set()
    hist: dict[str, list[date]] = defaultdict(list)
    for t in txns:
        if t.cancelled or t.country != site or not t.customer:
            continue
        hist[t.customer].append(t.dt.date())
    for c, ds in hist.items():
        ds.sort()
        if len(ds) > 1:
            repeat.add(c)
    _repeat_cache[key] = repeat
    return repeat


def _emit_plan_daily(session: Session, plan: AdPlan, daily_totals: dict[date, dict], min_date: date,
                     max_date: date, seg_gmv: float, seg_orders: int, ad_share: float,
                     acos: float, cpc: float, ctr: float) -> None:
    """按真实日 GMV / 订单结构拆到计划口径。

    口径：收入 = 计划覆盖 GMV × 广告归因占比；消耗 = 收入 × 类目 ACoS 档位；
    ROI 因此等于 1/ACoS，与公开类目基准同源，可对上账。
    每天的 ACoS 叠加确定性波动，保证回测（MAPE）有真实方差，而不是恒定值。
    """
    total_gmv = sum(v["gmv"] for v in daily_totals.values()) or 1.0
    total_orders = sum(v["paid"] for v in daily_totals.values()) or 1
    d = min_date
    while d <= max_date:
        v = daily_totals.get(d, {"paid": 0, "gmv": 0.0})
        jitter = 1.0 + 0.10 * math.sin((d.toordinal() % 23) / 23 * 2 * math.pi)
        revenue = round(seg_gmv * ad_share * (v["gmv"] / total_gmv) * jitter, 2)
        orders = max(0, int(round(seg_orders * ad_share * (v["paid"] / total_orders) * jitter)))
        acos_daily = acos * (1 + 0.18 * math.sin((d.toordinal() % 31) / 31 * 2 * math.pi))
        spend = round(revenue * acos_daily, 2)
        clicks = max(0, int(round(spend / max(cpc, 0.01))))
        impressions = max(0, int(round(clicks / max(ctr, 0.0005))))
        session.add(
            AdPlanDaily(
                plan_id=plan.plan_id, stat_date=d, impressions=impressions, clicks=clicks,
                orders=orders, spend=spend, revenue=revenue, freq=plan.freq,
            )
        )
        d += timedelta(days=1)


# ------------------------------------------------------------------ 记忆种子
def _seed_memory(session: Session, shops: list[Shop]) -> None:
    seeds = [
        {
            "kind": "playbook",
            "title": "价格带缺位修复：用次推款承接中价带",
            "content": "当价格带结构里中价带份额下滑超过 3 个点时，把次推类目里单价处于中价带的商品提到主推位，"
                       "同时在搜索计划里加一组中价带关键词，两周内可把该价格带份额拉回 1-2 个点。",
            "roi_lift_pct": 18.0,
            "tags": ["价格带", "结构修复"],
        },
        {
            "kind": "playbook",
            "title": "老客复购召回：复购券 + 熟悉款搭配",
            "content": "复购率下降时，优先对 90 天内成交两次以上的客户投放召回券，主图用历史购买款做搭配，"
                       "投放目标设成复购而非拉新，ROI 通常比拉新计划高 1.2 倍以上。",
            "roi_lift_pct": 22.0,
            "tags": ["复购", "老客"],
        },
        {
            "kind": "playbook",
            "title": "低效计划止损：预算减半保留观察",
            "content": "ROI 低于阈值但转化成本尚未失控时，不要直接关停，先把预算减半保留观察 48 小时；"
                       "若 ROI 仍不回升再关停，可避免误杀处于学习期的计划。",
            "roi_lift_pct": 12.0,
            "tags": ["止损", "投放"],
        },
        {
            "kind": "creative",
            "title": "节日礼盒主图：价格前置 + 场景副标题",
            "content": "首屏放到手价，副标题写送礼场景（同事/家人），点击率相对纯商品图提升约 9%。",
            "roi_lift_pct": 9.0,
            "tags": ["主图", "节日"],
        },
        {
            "kind": "creative",
            "title": "开箱短视频 21 秒结构",
            "content": "0-3 秒开箱特写，3-12 秒三个使用场景，12-18 秒价格与库存字幕，最后 3 秒引导进店合集。",
            "roi_lift_pct": 14.0,
            "tags": ["短视频", "开箱"],
        },
    ]
    for shop in shops:
        for s in seeds:
            session.add(
                MemoryItem(
                    shop_id=shop.shop_id,
                    category=shop.category,
                    kind=s["kind"],
                    title=s["title"],
                    content=s["content"],
                    payload={"source": "公开复盘沉淀（演示种子）"},
                    vector=embed(f"{s['title']} {s['content']}"),
                    roi_lift_pct=s["roi_lift_pct"],
                    tags=s["tags"],
                )
            )


def _dump_processed(rows: list[dict]) -> None:
    PROCESSED_DIR.mkdir(parents=True, exist_ok=True)
    path = PROCESSED_DIR / "shop_daily_metrics.csv"
    if not rows:
        return
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    with session_scope() as session:
        from app.db.models import Base
        from app.db.base import engine
        Base.metadata.create_all(engine)
        info = build(session)
    print(f"完成：{info}")


if __name__ == "__main__":
    main()
