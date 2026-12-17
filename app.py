# -*- coding: utf-8 -*-
"""优衣库（中国区）尺码与价格监控 · 本地服务

启动：python app.py  （默认 http://127.0.0.1:8811）
"""
import json
import os
import re
import socket
import subprocess
import threading
import time
from typing import List, Optional
import uvicorn
import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from collector import Collector, display_colors, is_kids_item, normalize_scopes
from db import DB, actual_item_nos
import taxonomy
from notifier import NotifyError, send
from uq_client import UQClient, UQError, normalize_gender, normalize_item

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
STATIC_DIR = os.path.join(BASE_DIR, "static")
os.makedirs(DATA_DIR, exist_ok=True)

db = DB(os.environ.get("UQ_DB") or os.path.join(DATA_DIR, "monitor.db"))
client = UQClient(min_interval=1.0)
collector = Collector(db, client)

# 手动刷新冷却（防高频请求触发风控）：单商品 30 秒
_collect_lock = threading.Lock()
_last_collect: dict = {}
_pull_once: dict = {}
COLLECT_COOLDOWN = 30

# 商品库扫描状态（同一时刻只允许一个扫描在跑）
_sweep_lock = threading.Lock()
_sweep_state: dict = {"running": False, "started_ts": 0, "last": None}


def _claim_sweep() -> bool:
    """原子地抢占「扫描中」标记；抢到才允许真正开始扫描。"""
    with _sweep_lock:
        if _sweep_state.get("running"):
            return False
        _sweep_state.update(running=True, started_ts=int(time.time()))
        return True


def _run_sweep(scope=None, with_new: bool = True, with_categories: bool = True) -> dict:
    """全站扫描 + 新品榜 + 分类树（串行，受 _sweep_lock 保护）。"""
    if not _claim_sweep():
        return {"ok": False, "message": "扫描进行中"}
    try:
        r = collector.sweep_catalog(scope=scope)
        if with_new:
            collector.sweep_new_arrivals()
        if with_categories:
            collector.sync_categories()
        _sweep_state["last"] = r
        return r
    finally:
        _sweep_state["running"] = False

app = FastAPI(title="优衣库商城 · 商品库与价格监控")


# ---------------- 数据模型 ----------------
class AddProductIn(BaseModel):
    code: str              # 6 位货号
    product_code: str = "" # 可选：指定入口（留空 = 全部入口都添加）


class WatchIn(BaseModel):
    product_code: str
    size: str = ""
    color: str = ""
    size_no: str = ""          # 官方尺码号（权威定位，可选）
    color_no: str = ""         # 官方色号（权威定位，可选）
    # 留空 = 用全局 low_threshold（前端订阅时不传阈值）
    low_threshold: Optional[int] = None


class SettingsIn(BaseModel):
    stock_interval_min: Optional[int] = None
    catalog_sweep_min: Optional[int] = None
    catalog_keep_days: Optional[int] = None
    event_keep_days: Optional[int] = None
    log_keep_days: Optional[int] = None
    catalog_hide_days: Optional[int] = None
    auto_pull_min: Optional[int] = None
    notify_kinds: Optional[List[str]] = None
    low_threshold: Optional[int] = None
    notify_enabled: Optional[int] = None
    notify_channel: Optional[str] = None
    ntfy_topic: Optional[str] = None
    ntfy_server: Optional[str] = None
    wecom_webhook: Optional[str] = None
    pp_token: Optional[str] = None


class TargetIn(BaseModel):
    target_price: Optional[float] = None


class SubscribeIn(BaseModel):
    code: str
    target_price: Optional[float] = None
    size: str = ""            # 空 = 整商品订阅（仅价格）
    color: str = ""


class CatalogSweepIn(BaseModel):
    # 留空 = 默认多分类并集（ALL+三个顶层分类）；也可传 "ALL" 只扫单个分类
    scope: str = ""


class HideIn(BaseModel):
    """隐藏/恢复开关。用独立模型而不是裸 int 参数——裸 int 会被 FastAPI 当成
    query 参数，前端发 JSON body 时永远取默认值，导致「恢复」失效。"""
    hidden: int = 1


# ---------------- 商品 ----------------
@app.get("/api/products")
def api_products():
    out = []
    for p in db.list_products():
        latest = db.latest_stock(p["product_code"])
        skus = db.list_skus(p["product_code"])
        in_stock = sum(1 for s in skus
                       if ((latest.get(s["sku_id"]) or {}).get("express") or 0) > 0)
        out.append({**p, "sku_count": len(skus), "in_stock_count": in_stock,
                    "item_nos": _actual_item_nos(p, skus),
                    "last_ts": max([v.get("ts", 0) for v in latest.values()] or [0])})
    return out


@app.get("/api/search")
def api_search(q: str):
    """按商品编号或关键词搜索（真实接口）。"""
    if not q.strip():
        return []
    try:
        items = client.search(q.strip(), page_size=20)
    except UQError as e:
        raise HTTPException(502, str(e))
    return [{"code": i.get("code"), "name": i.get("name"),
             "product_code": i.get("productCode"),
             "price": i.get("minPrice"), "origin_price": i.get("originPrice"),
             "gender": normalize_gender(i)}
            for i in items if i.get("code")]


@app.post("/api/products")
def api_add_product(body: AddProductIn):
    """按 6 位货号添加关注。

    同一货号在官网可能是多个入口（不同 productCode，各管一批颜色）：
    不传 product_code 时全部入口一起添加；传了则只加那一个入口。

    货号既可能是卡片标题货号（如 486175），也可能是某几个颜色自己的货号
    （如 478277，写在 styleText 的 `货号/色号名` 前缀里）。两种都要认，
    否则按颜色货号添加会直接「未找到」。
    """
    item_no = body.code.strip()
    if not item_no:
        raise HTTPException(400, "商品编号为空")
    want = (body.product_code or "").strip()

    # 用搜索接口拿到该货号的全部入口（列表接口只给其中一个）
    try:
        items = client.search_by_item_no(item_no)
    except UQError as e:
        raise HTTPException(502, str(e))
    if want:
        items = [i for i in items if (i.get("productCode") or "") == want]
        if not items:
            raise HTTPException(404, "该货号下没有入口 %s" % want)

    if not items:
        # 官网搜索没返回时兜底查本地商品库（可能只是搜索接口不再收录，
        # 商品本身还在库/有 SKU）。找到就直接按本地记录升级关注。
        local = [c for c in db.find_codes_by_item_no(item_no)
                 if not want or c == want]
        if not local:
            raise HTTPException(404, "未找到商品编号 %s（可能已下架）" % item_no)
        upgraded, skipped = [], []
        for pc in local:
            p = db.get_product(pc)
            if not p:
                continue
            if p.get("track_level") == "full":
                skipped.append(pc)
                continue
            db.set_track_level(pc, "full")
            r = collector.collect_product(pc)
            upgraded.append({"code": pc, "item_no": item_no,
                             "name": p.get("name"),
                             "cur_price": p.get("cur_price"),
                             "ok": bool(r.get("ok")), "skus": r.get("skus", 0)})
        if not upgraded:
            raise HTTPException(409, "该货号的入口都已在监控列表中")
        return {"ok": True, "item_no": item_no, "added": [],
                "upgraded": upgraded, "skipped": skipped, "kids": [],
                "product": db.get_product(upgraded[0]["code"])}

    # 童装过滤：直接传官方原始条目（含 gender4zhCN / sex4zhCN / cateSequence），
    # 让 is_kids_item 能同时看性别与分类码，避免只查一个字段漏过滤。
    if all(is_kids_item(i) for i in items):
        raise HTTPException(400, "已按设置停止收录童装/婴幼儿商品")

    added, skipped, upgraded, kids = [], [], [], []
    for item in items:
        pc = item.get("productCode")
        if not pc:
            continue
        if is_kids_item(item):
            kids.append(pc)
            continue
        existed = db.get_product(pc)
        if existed:
            # 已在商品库 ≠ 已在关注列表。商品库有上千件商品，按货号添加时
            # 绝大多数入口早已入库（track_level='catalog'），旧逻辑把它们
            # 全当成「已存在」跳过，于是用户点了添加却什么都没发生。
            if existed.get("track_level") == "full":
                skipped.append(pc)              # 真的已经在关注
                continue
            # 未关注：升级为关注，并补一次采集建立基线
            db.set_track_level(pc, "full")
            r = collector.collect_product(pc)
            upgraded.append({"code": pc, "item_no": item_no,
                             "name": existed.get("name"),
                             "cur_price": existed.get("cur_price"),
                             "ok": bool(r.get("ok")), "skus": r.get("skus", 0)})
            continue
        db.clear_price_history(pc)
        db.upsert_catalog_item(normalize_item(item), ts=int(time.time()))
        db.set_track_level(pc, "full")
        r = collector.collect_product(pc)      # 首次采集建立基线
        added.append({"code": pc, "item_no": item_no,
                      "name": item.get("name4zhCN") or item.get("name"),
                      "cur_price": item.get("minPrice"),
                      "ok": bool(r.get("ok")), "skus": r.get("skus", 0)})
    if not added and not upgraded:
        if kids and not skipped:
            raise HTTPException(400, "已按设置停止收录童装/婴幼儿商品")
        raise HTTPException(409, "该货号的入口都已在监控列表中")
    return {"ok": True, "item_no": item_no,
            "added": added, "upgraded": upgraded, "skipped": skipped,
            "kids": kids,
            "product": db.get_product((added or upgraded)[0]["code"])}


@app.get("/api/catalog/{code}/variants")
def api_catalog_variants(code: str):
    """同货号的其它入口（每个入口是独立商品，可单独打开）。

    code 可传 productCode 或 6 位货号。传货号时返回该货号下**本地已有**的全部入口；
    本地没有则实时问一次官网，让用户知道这个货号有几个入口。
    """
    p = db.get_product(code)
    if not p and code.isdigit():
        local = [db.get_product(c) for c in db.find_codes_by_item_no(code)]
        local = [x for x in local if x]
        if local:
            p = local[0]
        else:
            try:
                items = client.search_by_item_no(code)
            except UQError as e:
                raise HTTPException(502, str(e))
            return {"item_no": code, "local": False,
                    "entries": [{"product_code": i.get("productCode"),
                                 "name": i.get("name4zhCN") or i.get("name"),
                                 "cur_price": i.get("minPrice"),
                                 "origin_price": i.get("originPrice"),
                                 "color_count": len(i.get("colorNums") or [])}
                                for i in items]}
    if not p:
        raise HTTPException(404, "商品不存在")
    entries = [{"code": p["code"], "product_code": p["product_code"],
                "name": p.get("name"), "cur_price": p.get("cur_price"),
                "origin_price": p.get("origin_price"),
                "item_nos": _actual_item_nos(p, db.list_skus(p["product_code"])),
                "color_count": _json_len(p.get("color_nos")),
                "current": True}]
    entries += [{"code": s["code"], "product_code": s["product_code"],
                 "name": s.get("name"), "cur_price": s.get("cur_price"),
                 "origin_price": s.get("origin_price"),
                 "item_nos": s.get("item_nos") or [],
                 "color_count": _json_len(s.get("color_nos")),
                 "current": False, "gone": bool(s.get("gone_ts"))}
                for s in db.siblings(p["code"])]
    return {"item_no": p.get("item_no"), "local": True, "code": p["code"],
            "entries": entries}


@app.delete("/api/products/{code}")
def api_delete_product(code: str):
    db.delete_product(code)
    return {"ok": True}


@app.post("/api/catalog/{code}/hide")
def api_hide_catalog_item(code: str, body: HideIn = None, hidden: int = None):
    """从商城卡片隐藏/恢复一个商品（不删数据）。

    **不能物理删除**：商品库每 6 小时全站扫描一次，删掉的商品下一轮会被重新
    插回来，用户会觉得「删了又出现」。所以用 enabled=0 标记隐藏：
      - list_catalog 已过滤 enabled=1，隐藏后不会再出现在列表/搜索里
      - 扫描入库的 UPDATE 不碰 enabled，隐藏状态能一直保持
      - 数据（价格历史/库存）保留，恢复时立刻完整

    hidden 同时支持 JSON body（前端）和 query（?hidden=0，便于 curl 调试）。
    """
    p = db.get_product(code)
    if not p:
        raise HTTPException(404, "商品不存在")
    # body 优先，其次 query，最后默认「隐藏」
    val_in = body.hidden if body is not None else (hidden if hidden is not None else 1)
    val = 0 if val_in else 1
    db.set_product_enabled(code, val)
    return {"ok": True, "code": code, "hidden": val == 0,
            "name": p.get("name") or code}


@app.get("/api/catalog/hidden")
def api_catalog_hidden(limit: int = 500):
    """已隐藏商品列表（从商城移除的卡片），供「已隐藏」标签页管理恢复。"""
    items = db.list_hidden(limit=limit)
    return {"items": items, "total": len(items)}


class StarIn(BaseModel):
    starred: int = 1


@app.post("/api/products/{code}/star")
def api_set_star(code: str, body: StarIn):
    """点亮/取消星标（纯标记，不影响采集或推送）。"""
    p = db.get_product(code)
    if not p:
        raise HTTPException(404, "商品不存在")
    db.set_starred(code, body.starred)
    return {"ok": True, "code": code, "starred": 1 if body.starred else 0}


@app.post("/api/products/{code}/toggle")
def api_toggle(code: str):
    p = db.get_product(code)
    if not p:
        raise HTTPException(404, "商品不存在")
    db.set_product_enabled(code, 0 if p.get("enabled") else 1)
    return {"ok": True, "enabled": db.get_product(code)["enabled"]}


@app.post("/api/products/{code}/target")
def api_set_target(code: str, t: TargetIn):
    """设置/清除期望价格。传 null = 清空（关闭价格提醒）。

    期望价格是**价格提醒的唯一开关**：
      - null  → 不推任何降价（只记录到变更日志）
      - 0     → 任何降价都推
      - > 0   → 跌到该价才推

    设了就自动关注（开始采集），否则 catalog 商品不采集、永远触发不了。
    """
    p = db.get_product(code)
    if not p:
        raise HTTPException(404, "商品不存在")
    if t.target_price is not None and t.target_price < 0:
        raise HTTPException(400, "期望价格不能为负数（0 = 任何降价都推）")
    if not db.set_target_price(code, t.target_price):
        raise HTTPException(404, "商品不存在")
    monitored = False
    # 只有「设了期望价」才自动关注；清空不改变关注状态
    if t.target_price is not None and p.get("track_level") != "full":
        db.set_track_level(code, "full")
        monitored = True
        collector.collect_product(code)      # 立即建基线，否则第一轮没有对比
    return {"ok": True, "monitored": monitored,
            "product": db.get_product(code)}


@app.get("/api/products/{code}/matrix")
def api_matrix(code: str):
    """颜色 × 尺码 库存矩阵（单个入口）。"""
    p = db.get_product(code)
    if not p:
        raise HTTPException(404, "商品不存在")
    skus = db.list_skus(p["product_code"])
    latest = db.latest_stock(p["product_code"]) if skus else {}

    disp_map = display_colors(skus)

    rows = []
    for s in skus:
        st = latest.get(s["sku_id"]) or {}
        rows.append({**s, "display_color": disp_map.get(s["sku_id"]) or (s.get("color") or ""),
                     "express": st.get("express"), "bpl": st.get("bpl"),
                     "dc": st.get("dc"), "transit": st.get("transit"), "ts": st.get("ts")})
    sizes, colors = [], []
    for r in rows:
        if r["size"] and r["size"] not in sizes:
            sizes.append(r["size"])
        if r["display_color"] and r["display_color"] not in colors:
            colors.append(r["display_color"])

    # 色号 -> 色卡图（colorPic 文件名含 COLxx）
    pic_map = {}
    try:
        pics = json.loads(p.get("color_pics") or "[]") or []
    except Exception:
        pics = []
    for pic in pics:
        m = re.search(r"COL(\d+)", pic or "")
        if m:
            pic_map.setdefault("COL" + m.group(1), pic)
    # 按货号分组（一张卡可含多个货号），前端据此分区显示矩阵
    groups, order = {}, []
    for r in rows:
        no = r.get("sub_code") or p.get("item_no") or ""
        if no not in groups:
            groups[no] = []
            order.append(no)
    for no in order:
        groups[no] = [c for c in colors
                      if any(r["display_color"] == c and
                             (r.get("sub_code") or p.get("item_no") or "") == no
                             for r in rows)]
    order.sort(key=lambda x: (x != (p.get("item_no") or ""), x))
    color_groups = [{"item_no": no, "is_card": no == (p.get("item_no") or ""),
                     "colors": groups[no]} for no in order if groups[no]]
    return {"product": p, "rows": rows, "sizes": sizes, "colors": colors,
            "color_groups": color_groups, "color_pic_map": pic_map}


@app.get("/api/sku/{sku_id}/series")
def api_series(sku_id: str, limit: int = 200):
    return db.stock_series(sku_id, limit)


@app.get("/api/products/{code}/price-series")
def api_price_series(code: str):
    """价格时序（仅价格变化时落点）。"""
    p = db.get_product(code)
    if not p:
        raise HTTPException(404, "商品不存在")
    return {"code": code, "origin_price": p.get("origin_price"),
            "cur_price": p.get("cur_price"), "hist_low_price": p.get("hist_low_price"),
            "target_price": p.get("target_price"),
            "points": db.price_series(code)}


import re as _re

IMG_SIZES = {"225": "225", "561": "561", "1000": "1000"}

# 官网图片一律返回 application/octet-stream（不是 image/jpeg）。浏览器靠内容嗅探
# 通常能显示，但在 X-Content-Type-Options: nosniff 或某些代理下会被拒绝渲染。
# 按扩展名给出正确的图片 MIME，避免这类兼容性问题。
_IMG_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
             ".webp": "image/webp", ".gif": "image/gif", ".avif": "image/avif",
             ".svg": "image/svg+xml"}


def _img_mime(path: str, fallback: str = "image/jpeg") -> str:
    ext = os.path.splitext(path.lower().split("?")[0])[1]
    return _IMG_MIME.get(ext, fallback)


@app.get("/img/{path:path}")
def api_img(path: str, w: str = "1000"):
    """商品图片代理：本地转发官网图片，可选分辨率档位。

    官网图片 URL 中 /first/{size}/ 和 /sku/{size}/ 的数字是分辨率档位：
      225 = 480×640（缩略）、561 = 1200×1600（中）、1000 = 2100×2800（高清原图）
    w 传 225/561/1000 指定档位；不传默认 1000（原图，供详情大图）。
    """
    path = path.lstrip("/")
    if not path.startswith(("hmall/", "public/", "cms/")):
        raise HTTPException(403, "非法图片路径")
    size = IMG_SIZES.get(str(w).strip(), "1000")
    path = _re.sub(r"/(first|sku)/\d+/", lambda m: "/%s/%s/" % (m.group(1), size), path)
    try:
        r = httpx.get("https://www.uniqlo.cn/" + path, timeout=20,
                      headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                             "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
                               "Referer": "https://www.uniqlo.cn/",
                               "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"})
    except Exception:                       # noqa: BLE001
        raise HTTPException(502, "图片获取失败")
    if r.status_code != 200:
        raise HTTPException(404, "图片不存在")
    return Response(content=r.content,
                    media_type=_img_mime(path),
                    headers={"Cache-Control": "public, max-age=86400"})


# ---------------- 商城：分类 / 商品库 ----------------
def _decode_json_cols(p: dict, cols=("color_pics", "chip_pics", "color_nos", "sizes",
                                     "identity", "style_text")) -> dict:
    for c in cols:
        try:
            p[c] = json.loads(p.get(c) or "[]")
        except Exception:
            p[c] = []
    return p


def _color_options(p: dict, color_map: dict = None) -> list:
    """色号 -> {no, name, pic, chip, item_no}。

    **关键事实（实测）**：列表接口的 `colorNums` 与 `styleText` 里的色号是**两套
    完全不同的编号**（如 colorNums=COL93，而 styleText 写的是 `485303/15珊瑚红色`），
    所以不能按色号互相查找，只能按**数组位置**对齐。长度不一致时（实测 37 张卡）
    说明列表数据本身残缺，此时优先用 SKU 权威映射。

    优先级：
      1. color_map（来自详情接口的 SKU：color_no + sub_code + color，最可靠）
      2. 按位置对齐 color_nos 与 styleText
      3. 仅靠图片文件名（拿不到颜色名）
    """
    pics, chips = {}, {}
    for pic in p.get("color_pics") or []:
        m = re.search(r"COL(\d+)", pic or "")
        if m:
            pics.setdefault("COL" + m.group(1), pic)
    for pic in p.get("chip_pics") or []:
        m = re.search(r"COL(\d+)", pic or "")
        if m:
            chips.setdefault("COL" + m.group(1), pic)

    nos = [str(n) if str(n).startswith("COL") else "COL" + str(n).zfill(2)
           for n in (p.get("color_nos") or [])]
    styles = p.get("style_text") or []
    card_item_no = p.get("item_no") or ""

    def _parse(st):
        """styleText -> (货号, 颜色名)。两种格式都支持。"""
        st = (st or "").strip()
        m = re.match(r"^(\d{6})/(\d{2,3})(.+)$", st)
        if m:
            return m.group(1), m.group(3).strip()
        m = re.match(r"^\d{2,3}\s+(.+)$", st)     # "09 黑色"
        return "", (m.group(1).strip() if m else "")

    # 1) SKU 权威映射
    meta: dict = {}
    for no, (item_no, name) in (color_map or {}).items():
        if name:
            meta[no] = (item_no, name)

    # 2) 按位置对齐（styleText 的色号与 colorNums 不同源，只能按位置）
    if not meta and nos and len(styles) == len(nos):
        for no, st in zip(nos, styles):
            meta[no] = _parse(st)

    out = []
    for no in nos:
        item_no, name = meta.get(no, ("", ""))
        out.append({"no": no, "name": name,
                    "item_no": item_no or card_item_no,
                    "pic": pics.get(no, ""), "chip": chips.get(no, "")})
    if not out:                                  # 无 colorNums 时回退到图片文件名
        for key, pic in pics.items():
            item_no, name = meta.get(key, ("", ""))
            out.append({"no": key, "name": name, "item_no": item_no or card_item_no,
                        "pic": pic, "chip": chips.get(key, "")})

    # 列表接口的 colorNums 会漏色（实测 77139 只给 1 个色号但有 2 个颜色）。
    # 已拿到 SKU 权威映射时，用它补齐漏掉的色号；没有权威映射则不猜（避免错配）。
    if color_map:
        have = {c["no"] for c in out}
        for no, (item_no, name) in color_map.items():
            if no in have or not name:
                continue
            out.append({"no": no, "name": name, "item_no": item_no or card_item_no,
                        "pic": pics.get(no, ""), "chip": chips.get(no, "")})
    return out


def _actual_item_nos(p: dict, skus: list = None) -> list:
    """卡片内**实际商品**的货号列表（展示用）。

    实现已统一到 db.actual_item_nos：展示与「同货号入口」查找必须用同一套
    判定，否则会出现「卡片显示 488223，但按 488223 跳不到那张卡」。
    """
    return actual_item_nos(p, skus)


def _color_map_from_skus(skus: list) -> dict:
    """从已入库的 SKU 构造权威映射 {色号: (货号, 颜色名)}。

    SKU 表来自详情接口（每行同时带 colorNo 与 styleText），所以这个映射是可靠的，
    比列表接口的 colorNums/styleText 按位置对齐准确。未拉过尺码的商品返回空 dict，
    此时 _color_options 会退回按色号解析 styleText。
    """
    out: dict = {}
    for s in skus or []:
        no = (s.get("color_no") or "").strip()
        if not no or no in out:
            continue
        color = (s.get("color") or "").strip()
        item_no = (s.get("sub_code") or "").strip()
        if color:
            out[no] = (item_no, color)
    return out


def _group_colors_by_item_no(colors: list, card_item_no: str = "") -> list:
    """把色卡按所属货号分组，供详情页「卡内按货号」展示。

    返回 [{item_no, is_card, colors:[...]}]。卡片标题货号排在最前（若它确实出现在
    色卡里），其余按货号排序。

    is_card 表示「该组货号 == 卡片标题货号」。官网有些卡片的 SKU 全部属于另一个
    货号（如 484939 卡里的颜色实际都是 491115），此时没有任何组是 is_card，页面
    不会误标「本卡」。
    """
    groups: dict = {}
    order: list = []
    for c in colors or []:
        no = c.get("item_no") or card_item_no or ""
        if no not in groups:
            groups[no] = []
            order.append(no)
        groups[no].append(c)
    order.sort(key=lambda x: (x != card_item_no, x))
    return [{"item_no": no, "is_card": (no == card_item_no), "colors": groups[no]}
            for no in order]


def _json_len(v) -> int:
    """products 表里的 JSON 数组字段是字符串，统计元素个数需先解析。"""
    if isinstance(v, list):
        return len(v)
    if not v:
        return 0
    try:
        x = json.loads(v)
        return len(x) if isinstance(x, list) else 0
    except Exception:
        return 0


@app.get("/api/categories")
def api_categories():
    """自定义分类树（含商品数）。

    分类逻辑见 taxonomy.py：上衣（外套→羽绒服/摇粒绒/其他外套，内搭→短袖/长袖）、
    下装（裤装→外裤/里裤，裙子，裙裤）、其他。
    不再使用优衣库官方分类（官方把性别/系列/营销/专题混在一起，无法按品类筛选）。
    """
    counts = db.custom_category_counts()
    nodes = [{"code": c, "name": name, "parent_code": parent,
              "level": level, "sort": sort, "count": counts.get(c, 0)}
             for c, name, parent, level, sort in taxonomy.NODES]
    by_parent: dict = {}
    for n in nodes:
        by_parent.setdefault(n.get("parent_code") or "", []).append(n)
    return {"nodes": nodes, "counts": counts,
            "roots": by_parent.get("", []), "children": by_parent}


def _hide_days(all_days: bool = False):
    """下架判定/隐藏天数（0 或 all_days=True 时不过滤）。"""
    if all_days:
        return None
    return int(db.get_setting("catalog_hide_days", 3) or 3)


@app.get("/api/catalog")
def api_catalog(q: str = "", category: str = "", sort: str = "overall",
                page: int = 1, page_size: int = 40, all_days: int = 0,
                only_new: int = 0, only_discount: int = 0,
                only_doptimal: int = 0, min_discount: int = 0, cursor: str = ""):
    """商城商品列表（本地商品库）。sort: overall/newest/new/priceAsc/priceDesc/discount

    默认隐藏已下架商品（gone_ts 有值 / 超过 catalog_hide_days 天未在官网出现）。
    筛选条件（可叠加，本地计算）：only_new 官方新品榜 / only_discount 有折扣 /
    only_doptimal 限时特优 / min_discount 折扣 ≥ N%。

    分页：优先使用 cursor（keyset 游标，扫描期间数据变动也不会重复/漏项）；
    未传 cursor 时按 page 走 offset 分页（兼容旧调用）。
    """
    r = db.list_catalog(category=category or None, q=q.strip() or None, sort=sort,
                        page=page, page_size=page_size, hide_days=_hide_days(bool(all_days)),
                        only_new=bool(only_new), only_discount=bool(only_discount),
                        only_doptimal=bool(only_doptimal),
                        min_discount=int(min_discount or 0), cursor=cursor or None)
    r["category"] = category or "ALL"
    r["sort"] = sort
    r["filters"] = {"new": bool(only_new), "discount": bool(only_discount),
                    "doptimal": bool(only_doptimal),
                    "min_discount": int(min_discount or 0)}
    return r


@app.get("/api/tiles")
def api_tiles(codes: str = ""):
    """批量取商城卡片状态（局部刷新用）。

    前端轮询发现数据变了，只对屏幕上可见的卡片调这里，拿到最新的
    价格/关注状态后就地更新，不重载整个列表（避免图片重新请求、
    滚动位置跳动）。
    """
    want = [c.strip() for c in (codes or "").split(",") if c.strip()]
    return {"items": db.tiles_by_codes(want)}


@app.get("/api/net")
def api_net():
    """当前可用的访问地址。

    IP 会随网络切换（DHCP）变化，前端可据此提示用户
    「用哪个地址访问」。每次实时探测，不做缓存。
    """
    port = int(os.environ.get("UQ_PORT", "8811"))
    return {"port": port,
            "ips": _lan_ips(),
            "urls": ["http://%s:%d" % (ip, port) for ip in _lan_ips()]}


@app.get("/api/state")
def api_state():
    """界面状态版本号（前端轮询用）。

    只返回两个短字符串，变了前端才去重新拉数据。这样多设备/多标签页
    同时开着时，任何一边的操作都能在 20 秒内同步到其他界面，
    不需要用户手动刷新。

    分 user / data 两类：前者是用户操作（必须整体对齐），后者是后台
    采集带来的数据变化（只需刷新可见卡片的数字，不必重绘列表）。
    """
    v = db.state_version()
    # 扫描状态也放进轮询：扫描开始/结束不会改变数据库修订号（只有扫描结果
    # 写库时才变），必须单独告诉前端，否则「更新商品库」按钮在别的标签页
    # 或别的设备上会一直显示可点，和设置页的「正在扫描…」不同步。
    v["sweep"] = {"running": bool(_sweep_state.get("running")),
                  "started_ts": _sweep_state.get("started_ts") or 0}
    v["ts"] = int(time.time())
    return v


@app.get("/api/catalog/stats")
def api_catalog_stats():
    st = db.catalog_stats()
    st["sweep"] = {"running": _sweep_state.get("running", False),
                   "started_ts": _sweep_state.get("started_ts", 0)}
    st["sweeps"] = db.list_sweeps(3)
    st["last_sweep_detail"] = _sweep_state.get("last")
    return st


@app.get("/api/catalog/{code}")
def api_catalog_item(code: str):
    """商品详情：单个入口的字段 + 色卡 + 价格历史 + 同货号其它入口。

    同一 6 位货号在官网可能拆成多个入口（不同 productCode）。每个入口是独立商品，
    详情页只展示当前入口的颜色/价格/库存，并列出其它入口供跳转。
    """
    p = db.get_product(code)
    if not p:
        raise HTTPException(404, "商品不存在")
    p = _decode_json_cols(dict(p))
    skus = db.list_skus(p["product_code"])
    latest = db.latest_stock(p["product_code"]) if skus else {}
    # 「已关注」= 正在持续监控（track_level='full'），不是看有没有提醒规则。
    # 按货号添加的商品只设 track_level，旧写法会误判成「未关注」。
    subscribed = (p.get("track_level") == "full")
    colors = _color_options(p, _color_map_from_skus(skus))
    return {
        "product": p,
        # 卡内**实际商品**的货号（标题货号常与卡内 SKU 不符，如 482970 卡里全是
        # 488223/491588 的颜色）。前端展示货号一律用这个，不再用标题 item_no。
        "item_nos": _actual_item_nos(p, skus),
        "colors": colors,
        # 一张卡片里可能混着多个货号的颜色：按货号分组，供页面分区展示
        "color_groups": _group_colors_by_item_no(colors, p.get("item_no") or ""),
        "siblings": [{"code": s["code"], "product_code": s["product_code"],
                      "name": s.get("name"), "cur_price": s.get("cur_price"),
                      "origin_price": s.get("origin_price"),
                      "main_pic": s.get("main_pic"),
                      # 与当前卡片共有的实际货号（前端据此展示「货号 X」，
                      # 多入口货号不唯一时用户才知道这张卡为什么也算「同货号」）
                      "item_nos": s.get("item_nos") or [],
                      "item_no": s.get("item_no"),
                      "color_count": _json_len(s.get("color_nos")),
                      "gone": bool(s.get("gone_ts"))}
                     for s in db.siblings(code)],
        "skus": [dict(s, **{"express": (latest.get(s["sku_id"]) or {}).get("express")})
                 for s in skus],
        "subscribed": subscribed,
        "price_series": db.price_series(code),
        "promo_windows": db.list_promo_windows(code),
        "has_stock_detail": bool(skus),
        # 材质：官方商品说明是图片（/hmall/test/{pc}/material/1.jpg），
        # 用本地 /img 代理展示；同一入口的材质图路径是固定的，前端拼即可。
        "material_pic": "/hmall/test/%s/material/1.jpg" % p["product_code"],
    }


@app.post("/api/catalog/sweep")
def api_catalog_sweep(body: CatalogSweepIn):
    """手动触发商品库扫描（后台线程，多分类并集约 3–5 分钟）。"""
    # 先原子抢占，避免两次点击各自起一个线程、后到的那个把 running 清掉。
    if not _claim_sweep():
        return {"ok": False, "message": "扫描正在进行中"}
    scopes = normalize_scopes(body.scope)

    def _worker():
        try:
            r = collector.sweep_catalog(scope=scopes)
            collector.sweep_new_arrivals()
            collector.sync_categories()
            _sweep_state["last"] = r
        except Exception as e:                        # noqa: BLE001
            db.add_log(0, "手动扫描异常: %s" % e)
        finally:
            _sweep_state["running"] = False

    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True, "message": "已开始扫描 %s（进度见日志/统计）" % "+".join(scopes)}


@app.get("/api/price-changes")
def api_price_changes(days: int = 3, limit: int = 120, direction: str = "",
                      all_days: int = 0, promo: str = ""):
    """变价信息流：窗口内所有商品的价格变动（降价/涨价），默认不含已下架商品。

    promo 可按营销标签过滤：sale=超值精选，hot=限时特优。
    """
    since = int(time.time()) - max(1, days) * 86400
    rows = db.price_changes_since(since, limit=limit, direction=direction or None,
                                  hide_days=_hide_days(bool(all_days)),
                                  promo=promo or None)
    return {"since": since, "days": days, "items": rows, "total": len(rows)}


@app.get("/api/new-arrivals")
def api_new_arrivals(days: int = 30, limit: int = 60, all_days: int = 0):
    """新品区：官方「新作商品」榜（rank_new）+ 本地首次发现兜底，默认不含已下架商品。"""
    return {"items": db.new_arrivals(limit=limit, days=days,
                                     hide_days=_hide_days(bool(all_days)))}


def _require_on_sale(p: dict, action: str):
    if p.get("gone_ts"):
        raise HTTPException(409, "该商品已被判定下架（最后在售 %s），无法%s"
                                 % (time.strftime("%Y-%m-%d", time.localtime(
                                     p.get("last_seen_ts") or p.get("gone_ts"))), action))


@app.post("/api/subscribe")
def api_subscribe(body: SubscribeIn):
    """关注商品 = 开始持续监控（价格 + 库存）。

    只有传了具体 size/color 时才额外建一条色码提醒；不传就只是「监控」，
    不再写 size='' color='' 的空提醒（那种行对推送没有任何作用）。
    """
    code = body.code.strip()
    p = db.get_product(code)
    if not p:
        raise HTTPException(404, "商品不存在（请先扫描商品库或添加监控）")
    _require_on_sale(p, "订阅")
    pc = p["product_code"]
    if body.target_price is not None:
        db.set_target_price(code, body.target_price)
    db.set_track_level(code, "full")
    if (body.size or "").strip() or (body.color or "").strip():
        db.add_watch(pc, body.size or "", body.color or "",
                     int(db.get_setting("low_threshold", 2) or 2),
                     size_no=body.size_no or "", color_no=body.color_no or "")
    r = collector.collect_product(code)          # 立即建库存基线
    return {"ok": True, "subscribed": True, "collect": r}


@app.delete("/api/subscribe/{code}")
def api_unsubscribe(code: str):
    """取消关注 = 停止采集，并**清空该商品的全部提醒设置**。

    关注现在只代表「正在采集」，本身不产生通知。取消关注时把
    期望价格和色码标记一起清掉，避免「已取消关注，却还留着提醒」
    这种看不出所以然的状态。重新关注需要重新设置。
    """
    p = db.get_product(code)
    if not p:
        raise HTTPException(404, "商品不存在")
    pc = p["product_code"]
    removed = db.clear_product_alerts(pc)
    db.set_track_level(code, "catalog")
    return {"ok": True, "subscribed": False, "cleared": removed}


def _pull_sizes_impl(code: str, p: dict) -> dict:
    """真正执行一次「详情 + 库存」拉取并入库（供手动/自动两个接口共用）。"""
    pc = p["product_code"]
    try:
        snap = client.snapshot(pc)
    except UQError as e:
        raise HTTPException(502, str(e))
    ts = int(time.time())
    db.upsert_skus(pc, [
        {"sku_id": s["sku_id"], "size": s.get("size"), "size_no": s.get("size_no"),
         "color": s.get("color"), "color_no": s.get("color_no"),
         "sub_code": s.get("sub_code"), "price": s.get("price")} for s in snap["skus"]])
    db.add_snapshots(ts, [
        {"sku_id": s["sku_id"], "express": s.get("express"), "bpl": s.get("bpl"),
         "dc": s.get("dc"), "transit": s.get("transit")} for s in snap["skus"]])
    return {"ok": True, "skus": len(snap["skus"]), "ts": ts}


@app.post("/api/catalog/{code}/pull-sizes")
def api_pull_sizes(code: str):
    """按需拉取一次尺码库存（不进入监控；用于未订阅商品看颜色×尺码）。

    每个入口是独立商品，只拉当前入口：详情 1 次 + 库存 1 次。
    """
    p = db.get_product(code)
    if not p:
        raise HTTPException(404, "商品不存在")
    _require_on_sale(p, "拉取尺码库存")
    with _collect_lock:
        now = time.time()
        last = _pull_once.get(code, 0)
        if now - last < COLLECT_COOLDOWN:
            raise HTTPException(429, "拉取过于频繁，请 %d 秒后再试"
                                      % (int(COLLECT_COOLDOWN - (now - last)) + 1))
        _pull_once[code] = now
    return _pull_sizes_impl(code, p)


@app.post("/api/catalog/{code}/auto-sizes")
def api_auto_sizes(code: str):
    """打开详情时自动拉取尺码库存（受 auto_pull_min 新鲜期与冷却双重约束）。

    与手动接口的区别：**数据还新鲜时不请求官网**，直接告诉前端「用本地数据即可」，
    避免用户连续翻卡片时把官网请求打爆（每次拉取 = 2 次请求）。
    """
    p = db.get_product(code)
    if not p:
        raise HTTPException(404, "商品不存在")
    if p.get("gone_ts"):
        return {"ok": False, "skipped": True, "reason": "已下架，不自动拉取"}

    fresh_min = int(db.get_setting("auto_pull_min", 30) or 0)
    if fresh_min <= 0:
        return {"ok": False, "skipped": True, "reason": "自动拉取已关闭"}

    # 数据新鲜度：取该入口所有 SKU 最近一次库存快照的时间
    latest = db.latest_stock(p["product_code"])
    newest = max([v.get("ts") or 0 for v in latest.values()] or [0])
    if newest and time.time() - newest < fresh_min * 60:
        return {"ok": True, "skipped": True, "reason": "本地数据仍新鲜",
                "ts": newest, "age_min": int((time.time() - newest) / 60)}

    # 冷却：与手动拉取共用 _pull_once，防止「自动 + 手动」叠加打爆
    with _collect_lock:
        now = time.time()
        last = _pull_once.get(code, 0)
        if now - last < COLLECT_COOLDOWN:
            return {"ok": True, "skipped": True, "reason": "冷却中",
                    "ts": newest, "retry_after": int(COLLECT_COOLDOWN - (now - last)) + 1}
        _pull_once[code] = now
    try:
        return _pull_sizes_impl(code, p)
    except HTTPException as e:
        # 自动拉取失败不该让详情页报错：返回可读原因，前端退回本地数据
        return {"ok": False, "skipped": True, "reason": str(e.detail)}




# ---------------- 订阅 ----------------
@app.get("/api/watches")
def api_watches():
    return db.list_watches()


@app.post("/api/watches")
def api_add_watch(w: WatchIn):
    """新增一条色码提醒（价格 + 该色码的库存）。

    同时确保该商品处于监控状态：否则订阅了却永远不会采集，
    提醒永远不会触发（旧版本就有这个问题）。
    """
    # 不传阈值时沿用全局设置，而不是写死 2 —— 否则改全局阈值对已有订阅不生效。
    th = w.low_threshold
    if th is None:
        th = int(db.get_setting("low_threshold", 2) or 2)
    if not (1 <= int(th) <= 999):
        raise HTTPException(400, "low_threshold 需在 1–999 之间")
    p = db.get_product(w.product_code)
    if not p:
        raise HTTPException(404, "商品不存在")
    db.add_watch(w.product_code, w.size, w.color, int(th),
                 size_no=w.size_no, color_no=w.color_no)
    # 订阅即开始监控（否则 catalog 商品不会被定时采集）
    if p.get("track_level") != "full":
        db.set_track_level(w.product_code, "full")
    return {"ok": True, "monitoring": True}


@app.delete("/api/watches/{wid}")
def api_del_watch(wid: int):
    db.remove_watch(wid)
    return {"ok": True}


# ---------------- 事件 / 日志 ----------------
@app.get("/api/events")
def api_events(limit: int = 100):
    """变更日志。delivered=1 表示确实发到了手机；skip_reason 说明为何没发。"""
    return db.list_events(limit)


@app.get("/api/logs")
def api_logs(limit: int = 20):
    return db.list_logs(limit)


# ---------------- 采集 ----------------
@app.post("/api/collect")
def api_collect_all():
    return collector.collect_all()


@app.post("/api/collect/{code}")
def api_collect_one(code: str):
    with _collect_lock:
        now = time.time()
        last = _last_collect.get(code, 0)
        if now - last < COLLECT_COOLDOWN:
            raise HTTPException(429, "刷新过于频繁，请 %d 秒后再试"
                                      % (int(COLLECT_COOLDOWN - (now - last)) + 1))
        _last_collect[code] = now
    return collector.collect_product(code, force=True)   # 手动刷新允许强制验证一次


# ---------------- 设置 ----------------
@app.get("/api/settings")
def api_get_settings():
    return db.all_settings()


_SETTING_LIMITS = {
    "stock_interval_min": (5, 24 * 60),
    "catalog_sweep_min": (30, 7 * 24 * 60),
    "catalog_keep_days": (1, 3650),
    "event_keep_days": (1, 3650),
    "log_keep_days": (1, 3650),
    "catalog_hide_days": (1, 365),
    "low_threshold": (1, 999),
    "notify_enabled": (0, 1),
    "auto_pull_min": (0, 24 * 60),
}
# OUT（断货）仍会写入变更日志，但不作为可选推送类型。
# TRANSIT（在途）同理：实测不会触发（在途只出现在已有现货的 SKU 上）。
_VALID_KINDS = {"PRICE_DOWN", "TARGET_HIT", "GONE", "IN", "LOW"}


@app.post("/api/settings")
def api_set_settings(s: SettingsIn):
    """保存设置。数值做范围校验、通知类型做白名单过滤，避免写进非法值
    （例如 low_threshold=0 会让低库存永不触发，notify_kinds 写错会让通知全失效）。"""
    body = s.model_dump(exclude_none=True)
    for k, (lo, hi) in _SETTING_LIMITS.items():
        if k in body:
            try:
                v = int(body[k])
            except (TypeError, ValueError):
                raise HTTPException(400, "%s 必须是整数" % k)
            if not (lo <= v <= hi):
                raise HTTPException(400, "%s 需在 %d–%d 之间" % (k, lo, hi))
            body[k] = v
    if "notify_kinds" in body:
        kinds = list(body["notify_kinds"] or [])
        bad = [x for x in kinds if x not in _VALID_KINDS]
        if bad:
            raise HTTPException(400, "未知通知类型: %s" % ", ".join(map(str, bad)))
        body["notify_kinds"] = kinds
    if "notify_channel" in body and body["notify_channel"] not in ("ntfy", "wecom", "pushplus"):
        raise HTTPException(400, "未知通知渠道")
    for k, v in body.items():
        db.set_setting(k, v)
    return db.all_settings()


@app.post("/api/notify/test")
def api_notify_test(s: SettingsIn):
    """发送一条测试通知。

    **用请求里的值发，不要求先保存**：用户在设置页填完 token/topic 后直接点测试，
    当场就能知道配得对不对（省掉「保存→等真实事件→才发现写错」的弯路）。

    免打扰时段强制忽略——测试是用户主动触发的，不应该被静默掉。
    返回 {ok, channel, message}，失败也返回 200，让前端展示具体原因而不是弹异常。
    """
    # 以已保存设置为底，用请求里带的字段覆盖（未填的字段沿用旧值）
    cfg = dict(db.all_settings())
    for k, v in s.model_dump(exclude_none=True).items():
        cfg[k] = v

    ch = cfg.get("notify_channel", "ntfy")
    # 测试不依赖 notify_enabled（很多人先测通再开启），但渠道参数必须齐
    cfg["notify_enabled"] = 1

    title = "优衣库监控 · 测试通知"
    body = ("这是一条测试消息，收到即表示通知配置正确。\n"
            "渠道：%s\n时间：%s" % (ch, time.strftime("%Y-%m-%d %H:%M:%S")))
    try:
        r = send(cfg, title, body)
        return {"ok": True, "channel": ch, "message": r or "已发送"}
    except NotifyError as e:
        return {"ok": False, "channel": ch, "message": str(e)}
    except Exception as e:                        # noqa: BLE001
        return {"ok": False, "channel": ch, "message": "发送失败：%s" % e}


# ---------------- 前端 ----------------
# 静态资源走 ETag 校验而非本地缓存；index.html 里的 __V__ 会替换成 static/ 的最新
# 修改时间，前端文件一改 URL 就变，普通刷新即可拿到新版本（无需 Ctrl+F5）。
@app.middleware("http")
async def _static_revalidate(request, call_next):
    resp = await call_next(request)
    if request.url.path.startswith("/static/") or request.url.path == "/":
        resp.headers["Cache-Control"] = "no-store" if request.url.path == "/" else "no-cache"
    return resp


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    """浏览器总会自动请求 favicon；返回 204 避免控制台刷 404。"""
    return Response(status_code=204)


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

_static_v_cache = {"ts": 0.0, "v": "0"}


def _static_version() -> str:
    now = time.time()
    if now - _static_v_cache["ts"] < 3:
        return _static_v_cache["v"]
    newest = 0.0
    for root, _dirs, files in os.walk(STATIC_DIR):
        for fn in files:
            try:
                newest = max(newest, os.path.getmtime(os.path.join(root, fn)))
            except OSError:
                pass
    _static_v_cache.update(ts=now, v=str(int(newest)))
    return _static_v_cache["v"]


@app.get("/")
def index():
    path = os.path.join(STATIC_DIR, "index.html")
    with open(path, encoding="utf-8") as f:
        html = f.read().replace("__V__", _static_version())
    return HTMLResponse(html)


# ---------------- 后台调度 ----------------
SCHED_TICK_SEC = 60          # 调度心跳：每分钟检查一次各任务是否到期


def _scheduler():
    """单一心跳循环：每 60 秒检查一次，按各自间隔触发采集/扫描/清理。

    之前是「sleep(库存间隔) 后再判断扫描」——库存间隔设成 180 分钟时，
    扫描的到期判断最粗也只有 3 小时粒度，改小 catalog_sweep_min 也不生效。
    现在各任务独立计时，改任何间隔下一分钟内就能生效。
    """
    last_collect = 0.0
    last_sweep = time.time()          # 启动扫描由 _startup_sweep 负责，这里从当前起算
    last_prune = 0.0
    while True:
        time.sleep(SCHED_TICK_SEC)
        now = time.time()
        try:
            cfg = db.all_settings()
        except Exception as e:                        # noqa: BLE001
            db.add_log(0, "读取设置失败: %s" % e)
            continue

        # 1) 库存采集
        try:
            interval = max(5, int(cfg.get("stock_interval_min") or 30)) * 60
            if now - last_collect >= interval:
                last_collect = now
                if [p for p in db.list_products(track_level="full")
                        if p.get("enabled") and not p.get("gone_ts")]:
                    collector.collect_all()
                # 采集后统一补发积压事件：免打扰结束、推送失败、刚配好通知都能补上
                collector.flush_backlog()
        except Exception as e:                        # noqa: BLE001
            db.add_log(0, "定时采集异常: %s" % e)

        # 2) 商品库扫描
        try:
            sweep_min = max(30, int(cfg.get("catalog_sweep_min") or 360)) * 60
            if now - last_sweep >= sweep_min and not _sweep_state.get("running"):
                last_sweep = now
                threading.Thread(target=_run_sweep, daemon=True).start()
        except Exception as e:                        # noqa: BLE001
            db.add_log(0, "商品库扫描异常: %s" % e)

        # 3) 每日清理
        try:
            if now - last_prune >= 86400:
                last_prune = now
                db.prune_snapshots(int(cfg.get("catalog_keep_days") or 90))
                db.prune_events(int(cfg.get("event_keep_days") or 90))
                db.prune_logs(int(cfg.get("log_keep_days") or 30))
        except Exception as e:                        # noqa: BLE001
            db.add_log(0, "快照清理异常: %s" % e)


def _startup_sweep():
    """首次启动（或商品库过期）时后台建库，避免空商城。UQ_NO_STARTUP_SWEEP=1 可关闭。"""
    if os.environ.get("UQ_NO_STARTUP_SWEEP"):
        return
    time.sleep(3)
    try:
        st = db.catalog_stats()
        cfg = db.all_settings()
        # 与调度器用同一个间隔配置：之前硬编码 6 小时，改设置不生效。
        sweep_sec = max(30, int(cfg.get("catalog_sweep_min") or 360)) * 60
        last = st.get("last_sweep_ts") or 0
        stale = not last or time.time() - last > sweep_sec
        if st.get("total", 0) < 10 or stale:
            _run_sweep()
    except Exception as e:                            # noqa: BLE001
        db.add_log(0, "启动建库异常: %s" % e)


def main():
    host = os.environ.get("UQ_HOST", "127.0.0.1")   # 局域网访问设为 0.0.0.0
    port = int(os.environ.get("UQ_PORT", "8811"))
    threading.Thread(target=_scheduler, daemon=True).start()
    threading.Thread(target=_startup_sweep, daemon=True).start()
    print("优衣库商城/监控已启动（监听 %s:%d）" % (host, port))
    if host in ("0.0.0.0", "::"):
        # 监听所有网卡时，把本机局域网地址也打出来，省得用户自己 ip addr 找
        print("  本机:   http://127.0.0.1:%d" % port)
        for ip in _lan_ips():
            print("  局域网: http://%s:%d" % (ip, port))
    else:
        print("  访问:   http://%s:%d" % (host, port))
    uvicorn.run(app, host=host, port=port, log_level="warning")


def _lan_ips():
    """本机可用的局域网 IPv4 地址（不含回环），用于提示访问地址。

    换网络后 IP 会变（DHCP），所以这里每次调用都重新探测，
    不能缓存。hostname -I 在精简系统上可能不存在，用 ip 命令兜底。
    """
    ips = []
    # 方法 1：UDP connect 让内核选出口网卡（不真正发包）
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                ips.append(ip)
        finally:
            s.close()
    except OSError:
        pass
    # 方法 2：解析 ip addr（hostname -I 不保证存在）
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show"],
                             capture_output=True, text=True, timeout=3).stdout
        for m in re.finditer(r"inet (\d+\.\d+\.\d+\.\d+)", out):
            ip = m.group(1)
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except Exception:                                 # noqa: BLE001
        pass
    return ips


if __name__ == "__main__":
    main()
