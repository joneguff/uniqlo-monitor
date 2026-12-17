# -*- coding: utf-8 -*-
"""SQLite 数据层：商品主档 / SKU 字典 / 库存快照 / 变更事件 / 尺码订阅 / 设置"""
import base64
import json

import taxonomy
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional


def _encode_cursor(vals: list) -> str:
    """把排序键值序列编码为不透明游标（base64url JSON）。"""
    raw = json.dumps(vals, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(cursor: str) -> Optional[list]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        vals = json.loads(raw.decode("utf-8"))
        return vals if isinstance(vals, list) else None
    except Exception:
        return None

# ---------- 修订号触发器 ----------
# 单独放在常量里，由 _init() 在「补列迁移之后」显式 DROP + 重建：
# CREATE TRIGGER IF NOT EXISTS 不会覆盖已有定义，老库里的触发器会继续
# 写已废弃的列，导致版本号永远不动。
_TRIGGERS = """
-- 商品插入/删除：属于「数据」变化（扫描新增商品）。商城列表本身有分页，
-- 新商品会在下次加载时出现，不必打断用户当前视图。
CREATE TRIGGER trg_products_ins AFTER INSERT ON products
BEGIN
  UPDATE revision SET data_rev = data_rev + 1,
                      ts = CAST(strftime('%s','now') AS INTEGER) WHERE id = 1;
END;

-- 用户操作字段（关注/暂停/期望价/下架标记/达标标记）：user 计数器
CREATE TRIGGER trg_products_upd AFTER UPDATE OF
  track_level, enabled, target_price, gone_ts, target_hit, starred ON products
WHEN OLD.track_level IS NOT NEW.track_level
  OR OLD.enabled IS NOT NEW.enabled
  OR OLD.target_price IS NOT NEW.target_price
  OR OLD.gone_ts IS NOT NEW.gone_ts
  OR OLD.target_hit IS NOT NEW.target_hit
  OR OLD.starred IS NOT NEW.starred
BEGIN
  UPDATE revision SET user_rev = user_rev + 1,
                      ts = CAST(strftime('%s','now') AS INTEGER) WHERE id = 1;
END;

-- 价格字段：data 计数器（后台采集/扫描产生，只需刷新可见数字）
CREATE TRIGGER trg_products_price AFTER UPDATE OF
  cur_price, origin_price, hist_low_price ON products
WHEN OLD.cur_price IS NOT NEW.cur_price
  OR OLD.origin_price IS NOT NEW.origin_price
  OR OLD.hist_low_price IS NOT NEW.hist_low_price
BEGIN
  UPDATE revision SET data_rev = data_rev + 1,
                      ts = CAST(strftime('%s','now') AS INTEGER) WHERE id = 1;
END;

CREATE TRIGGER trg_products_del AFTER DELETE ON products
BEGIN
  UPDATE revision SET data_rev = data_rev + 1,
                      ts = CAST(strftime('%s','now') AS INTEGER) WHERE id = 1;
END;

-- 色码标记：增/删/改（enabled、阈值）都会影响矩阵红框与提醒汇总 → user
CREATE TRIGGER trg_watches_ins AFTER INSERT ON watches
BEGIN
  UPDATE revision SET user_rev = user_rev + 1,
                      ts = CAST(strftime('%s','now') AS INTEGER) WHERE id = 1;
END;
CREATE TRIGGER trg_watches_upd AFTER UPDATE ON watches
BEGIN
  UPDATE revision SET user_rev = user_rev + 1,
                      ts = CAST(strftime('%s','now') AS INTEGER) WHERE id = 1;
END;
CREATE TRIGGER trg_watches_del AFTER DELETE ON watches
BEGIN
  UPDATE revision SET user_rev = user_rev + 1,
                      ts = CAST(strftime('%s','now') AS INTEGER) WHERE id = 1;
END;
"""


SCHEMA = """
-- 商品身份 = productCode（官网入口）。同一 6 位货号可能对应多个 productCode，
-- 每个入口是独立商品（独立卡片/独立价格/独立库存），item_no 只作展示编号。
CREATE TABLE IF NOT EXISTS products (
  code          TEXT PRIMARY KEY,   -- = productCode（u 开头）
  product_code  TEXT NOT NULL,      -- 与 code 同值，保留兼容
  item_no       TEXT,               -- 6 位货号，仅展示/搜索
  name          TEXT,
  origin_price  REAL,
  cur_price     REAL,
  store_count   INTEGER,
  limited_begin INTEGER,
  limited_end   INTEGER,
  target_price  REAL,
  hist_low_price REAL,
  target_hit    INTEGER DEFAULT 0,
  starred       INTEGER DEFAULT 0,   -- 用户手动点亮星标（纯标记，不影响推送/采集）
  cat           TEXT,                -- 自定义分类叶子 code（见 taxonomy.py）
  main_pic      TEXT,
  color_pics    TEXT,
  enabled       INTEGER DEFAULT 1,
  created_at    INTEGER,
  updated_at    INTEGER
);
CREATE TABLE IF NOT EXISTS skus (
  sku_id       TEXT PRIMARY KEY,
  product_code TEXT NOT NULL,
  size         TEXT,
  size_no      TEXT,
  color        TEXT,
  color_no     TEXT,
  sub_code     TEXT,
  price        REAL,
  updated_at   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_skus_pc ON skus(product_code);
CREATE TABLE IF NOT EXISTS stock_snapshots (
  sku_id  TEXT NOT NULL,
  ts      INTEGER NOT NULL,
  express INTEGER, bpl INTEGER, dc INTEGER, transit INTEGER,
  PRIMARY KEY(sku_id, ts)
);
CREATE INDEX IF NOT EXISTS idx_snap_ts ON stock_snapshots(ts);
CREATE TABLE IF NOT EXISTS price_snapshots (
  code  TEXT NOT NULL,
  ts    INTEGER NOT NULL,
  price REAL,
  PRIMARY KEY(code, ts)
);
CREATE INDEX IF NOT EXISTS idx_price_ts ON price_snapshots(ts);
CREATE TABLE IF NOT EXISTS events (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  product_code TEXT,
  sku_id       TEXT,
  kind         TEXT,
  title        TEXT,
  detail       TEXT,
  old_val      TEXT,
  new_val      TEXT,
  ts           INTEGER,
  notified     INTEGER DEFAULT 0,  -- 已处理（=1 不代表已送达）
  notify       INTEGER,            -- NULL=由订阅匹配决定；1=必推；0=只记录
  delivered    INTEGER DEFAULT 0,  -- 1=确实发出去了（渠道返回成功）
  skip_reason  TEXT                -- 没发出去的原因：不该推/免打扰/渠道未配置/失败
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS watches (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  product_code TEXT NOT NULL,
  size         TEXT,              -- 展示用尺码名（如 160/64A）
  color        TEXT,              -- 展示用颜色名（如 黑色（485825））
  size_no      TEXT,              -- 官方尺码号（权威，展示名可能随官网改）
  color_no     TEXT,              -- 官方色号（权威，如 COL09）
  low_threshold INTEGER DEFAULT 2,
  enabled      INTEGER DEFAULT 1,
  created_at   INTEGER,
  UNIQUE(product_code, size, color)
);
CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT
);
-- 全局修订号：任何会影响界面显示的写操作都会让它 +1（由下面的触发器维护）。
-- 前端轮询这个值，变了才去重新拉数据，避免多设备/多标签页之间状态不同步
-- （表现为「另一台设备改了，这台要手动刷新才看到」）。
--
-- 分成两个计数器，因为两类变化需要的刷新范围完全不同：
--   user：用户操作（关注/暂停/期望价/色码标记/隐藏）。必须整体对齐，
--         否则会看到「另一台设备取消了关注，这台还显示监控中」。
--   data：后台采集/扫描带来的数据变化（价格、库存、下架）。只需刷新
--         可见卡片的数字，不必重载列表，更不该重绘关注页。
-- 混成一个计数器的话，商品库扫描期间每件商品变价都会让关注页每 20 秒
-- 重绘一次，纯属噪音。
CREATE TABLE IF NOT EXISTS revision (
  id       INTEGER PRIMARY KEY CHECK(id=1),
  user_rev INTEGER NOT NULL DEFAULT 0,
  data_rev INTEGER NOT NULL DEFAULT 0,
  ts       INTEGER
);
CREATE TABLE IF NOT EXISTS collect_logs (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  ts      INTEGER,
  ok      INTEGER,
  message TEXT
);
CREATE TABLE IF NOT EXISTS categories (
  code        TEXT PRIMARY KEY,
  name        TEXT,
  parent_code TEXT,
  level       INTEGER DEFAULT 1,
  sort        INTEGER DEFAULT 0,
  product_sum INTEGER,
  updated_at  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_cat_parent ON categories(parent_code);
CREATE TABLE IF NOT EXISTS catalog_categories (
  code          TEXT NOT NULL,
  category_code TEXT NOT NULL,
  PRIMARY KEY(code, category_code)
);
-- 同一 6 位货号在官网可能拆成多个入口（不同 productCode）。每个入口是独立商品
-- （products 一行），按 item_no 可以找出「同货号的其它入口」供页面互相跳转。
-- 索引在老库补列之后再建（见 _init）。
CREATE INDEX IF NOT EXISTS idx_catcat_cat ON catalog_categories(category_code);
CREATE TABLE IF NOT EXISTS catalog_sweeps (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  ts            INTEGER,
  scope         TEXT,
  pages         INTEGER,
  items         INTEGER,
  new_items     INTEGER,
  price_changes INTEGER,
  ok            INTEGER,
  message       TEXT
);

-- ---------- 修订号触发器 ----------
-- 只在这些「会影响界面显示」的字段真的变化时 +1。
-- 用 WHEN OLD.x IS NOT NEW.x 精确判断：IS 能正确处理 NULL，
-- 避免扫描期间每件商品都无条件写一次 UPDATE 就把版本号刷爆
-- （那会让前端每 20 秒重载一次关注页，纯属噪音）。
-- revision 表的初始行在 _init() 里补列之后插入（老库没有 user_rev 列，
-- 写在这里会在迁移前就报 "no column named user_rev"）。

CREATE TABLE IF NOT EXISTS promo_windows (
  code       TEXT NOT NULL,
  begin_ts   INTEGER NOT NULL,
  end_ts     INTEGER,
  first_seen INTEGER,
  PRIMARY KEY(code, begin_ts)
);
CREATE INDEX IF NOT EXISTS idx_promo_code ON promo_windows(code);
"""

DEFAULT_SETTINGS = {
    "stock_interval_min": 30,     # 库存采集间隔（分钟）
    "catalog_sweep_min": 360,     # 商品库全站扫描间隔（分钟）
    "catalog_keep_days": 90,      # 快照/价格历史保留天数
    "event_keep_days": 90,        # 事件保留天数
    "log_keep_days": 30,          # 采集日志保留天数
    "catalog_hide_days": 3,       # 超过 N 天未在扫描中出现的商品视为已下架（列表隐藏）
    "low_threshold": 2,           # 低库存阈值（件）
    # 打开详情卡片时自动拉取尺码库存的「数据保鲜期」（分钟）。
    # 0 = 关闭自动拉取（仍可手动点「拉取尺码库存」）。
    # 每次自动拉取 = 官网 2 次请求（详情+库存），所以要按新鲜度节流，
    # 不能每次打开都拉，否则翻卡片会很快触发官网风控。
    "auto_pull_min": 30,
    "notify_enabled": 0,
    "notify_channel": "ntfy",     # ntfy / wecom / pushplus
    # 通知分类开关（默认全开）：PRICE_DOWN/TARGET_HIT 价格类，IN/LOW 库存类，GONE 下架
    # 注意：不含 OUT（断货）。断货仍然记录到变更日志，但不推送 ——
    # 断货属于「买不到」的负面信息，且常与补货成对出现，推送价值低、噪音大。
    # 也不含 TRANSIT（在途）：实测官网「在途」只出现在已有现货的 SKU 上，
    # 「快递=0 且有在途」的样本为 0 条，这个事件从来不会触发（整条链路已删）。
    "notify_kinds": ["PRICE_DOWN", "TARGET_HIT", "GONE", "IN", "LOW"],
    "ntfy_topic": "",
    "ntfy_server": "https://ntfy.sh",
    "wecom_webhook": "",
    "pp_token": "",
}


def _item_nos_of(item_no, style_text) -> list:
    """卡片**实际包含**的货号列表（来自 styleText 的 `货号/色号名` 前缀）。

    注意：官网有些卡片的标题货号并不在自己的 SKU 里（如 478330 的卡里全是
    485303 的颜色）。所以这里**只返回 styleText 里真实出现的货号**，不能把标题
    货号硬塞进去，否则单货号卡会被误报成「含 2 个货号」。

    只有当 styleText 完全没有货号前缀时，才退回用标题货号（此时无法进一步区分）。
    """
    nos: list = []
    try:
        styles = json.loads(style_text) if isinstance(style_text, str) else (style_text or [])
    except Exception:
        styles = []
    for st in styles:
        m = re.match(r"^(\d{6})/", (st or "").strip())
        if m and m.group(1) not in nos:
            nos.append(m.group(1))
    if nos:
        return nos
    return [item_no] if item_no else []


def actual_item_nos(product: dict, skus: list = None) -> list:
    """卡片内**实际商品**的货号（展示与「同货号入口」查找共用）。

    官网卡片标题货号（summary.code / 列表 code）经常与卡内 SKU 的真实货号不符：
    例如 482970 的卡里，11 个颜色全是 488223 / 491588 的，没有一个属于 482970。
    直接用标题货号会导致：卡片上显示一套货号，点进去按标题货号找兄弟入口又对不上。

    取值优先级：
      1. SKU 的 sub_code（来自详情接口 styleText，最权威）
      2. style_text 里的 `货号/色号名` 前缀
      3. 标题货号（无法区分时的兜底）
    """
    nos: list = []
    for s in skus or []:
        no = (s.get("sub_code") or "").strip()
        if no and no not in nos:
            nos.append(no)
    if not nos:
        nos = _item_nos_of(product.get("item_no"), product.get("style_text"))
    if not nos and product.get("item_no"):
        nos = [product["item_no"]]
    return nos


class DB:
    def __init__(self, path: str):
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = sqlite3.Row  # placeholder
        import threading
        self._mutex = threading.Lock()
        self._init()

    def _init(self):
        with self._mutex:
            self.conn.executescript(SCHEMA)
            # 老库迁移：补列
            for tbl, col, ddl in [
                ("skus", "sub_code", "TEXT"),
                ("products", "target_price", "REAL"),
                ("products", "hist_low_price", "REAL"),
                ("products", "target_hit", "INTEGER DEFAULT 0"),
                ("products", "starred", "INTEGER DEFAULT 0"),
                ("products", "cat", "TEXT"),
                ("products", "main_pic", "TEXT"),
                ("products", "color_pics", "TEXT"),
                # 商城化（2026-09-21）：products 从「监控清单」升级为「商品库」
                ("products", "track_level", "TEXT DEFAULT 'full'"),
                ("products", "first_seen_ts", "INTEGER"),
                ("products", "last_seen_ts", "INTEGER"),
                ("products", "gender", "TEXT"),
                ("products", "sizes", "TEXT"),
                ("products", "min_size", "TEXT"),
                ("products", "max_size", "TEXT"),
                ("products", "season", "TEXT"),
                ("products", "material", "TEXT"),
                ("products", "identity", "TEXT"),
                ("products", "sales", "INTEGER"),
                ("products", "evaluation_count", "INTEGER"),
                ("products", "upstream_new_ts", "INTEGER"),
                ("products", "rank_overall", "INTEGER"),
                ("products", "rank_new", "INTEGER"),
                ("products", "stock_flag", "TEXT"),
                ("products", "chip_pics", "TEXT"),
                ("products", "color_nos", "TEXT"),
                ("products", "style_text", "TEXT"),
                # 下架判定（2026-09-21）：唯一「在售/下架」事实，由扫描结果写入
                ("products", "gone_ts", "INTEGER"),
                # 商品身份改为 productCode（2026-12-14）：code 主键 = productCode，
                # item_no 存 6 位货号用于展示/搜索。
                ("products", "item_no", "TEXT"),
                # 事件推送意图（2026-12-14）：价格/下架事件自带 notify 标记，
                # 库存事件为 NULL（是否推送取决于订阅匹配）。落库后补发也需据此判断。
                ("events", "notify", "INTEGER"),
                # full 商品的连续采集失败次数：达到阈值判定下架（详情接口持续报错）
                ("products", "collect_fail", "INTEGER DEFAULT 0"),
                # 订阅的权威定位：色名/尺码名会随官网调整，色号/尺码号才稳定
                ("watches", "size_no", "TEXT"),
                ("watches", "color_no", "TEXT"),
                # 送达状态（2026-12-15）：notified=1 只代表「已处理」，无法区分
                # 「真的发到手机了」和「判定不该推」。补两列让两者可区分。
                ("events", "delivered", "INTEGER DEFAULT 0"),
                ("events", "skip_reason", "TEXT"),
            ]:
                cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(%s)" % tbl)}
                if col not in cols:
                    self.conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (tbl, col, ddl))
            self._migrate_to_product_code()
            # revision 表从「单一 v」改成 user_rev/data_rev 两列（2026-12-16）。
            # CREATE TABLE IF NOT EXISTS 不会改已存在的表，这里显式补列。
            rev_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(revision)")}
            if "user_rev" not in rev_cols:
                self.conn.execute(
                    "ALTER TABLE revision ADD COLUMN user_rev INTEGER NOT NULL DEFAULT 0")
            if "data_rev" not in rev_cols:
                self.conn.execute(
                    "ALTER TABLE revision ADD COLUMN data_rev INTEGER NOT NULL DEFAULT 0")
            # 补列之后才能保证这两列都存在，现在插入初始行
            self.conn.execute(
                "INSERT OR IGNORE INTO revision(id, user_rev, data_rev, ts) VALUES(1, 0, 0, NULL)")
            # 触发器同理：CREATE TRIGGER IF NOT EXISTS 不会覆盖旧定义，
            # 老库里的触发器还在写已废弃的 v 列，必须显式删掉重建。
            for name in ("trg_products_ins", "trg_products_upd", "trg_products_price",
                         "trg_products_del", "trg_watches_ins", "trg_watches_upd",
                         "trg_watches_del"):
                self.conn.execute("DROP TRIGGER IF EXISTS %s" % name)
            self.conn.executescript(_TRIGGERS)
            # 迁移只需成功一次；已完成的库写标记，避免每次启动重跑。
            # 注意这里不能用 set_setting（会重入 _mutex 死锁），直接写 settings。
            if not self.conn.execute(
                    "SELECT 1 FROM settings WHERE key='migrated_to_product_code'").fetchone() \
                    and not self.conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='product_variants'").fetchone():
                self.conn.execute(
                    "INSERT INTO settings(key,value) VALUES('migrated_to_product_code','1')")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_products_item_no ON products(item_no)")
            # 自定义分类：老库/名称变更时补齐（按商品名关键词，幂等且很快）
            self._reclassify_locked()
            # 存量商品（老监控清单）保持 full 级；新入库商品默认 catalog 级
            self.conn.execute("UPDATE products SET track_level='full' WHERE track_level IS NULL")
            self.conn.execute("UPDATE products SET first_seen_ts=COALESCE(first_seen_ts, created_at)")
            # 清理历史遗留的死设置（曾在早期版本里存在但从未被读取）
            self.conn.execute(
                "DELETE FROM settings WHERE key IN ('price_interval_min','sku_refresh_hour')")
            # 清理历史遗留的「空提醒」：size/color 都为空的 watch 行对推送没有任何
            # 作用（价格通知只看 track_level，库存通知必须有具体色码），
            # 它们只会让「关注数」虚高、在界面上显示成「任意色 · 任意码」。
            self.conn.execute(
                "DELETE FROM watches WHERE COALESCE(size,'')='' AND COALESCE(color,'')=''")
            # 存量订阅补齐权威色号/尺码号（能匹配上 SKU 的才补）
            for w in [dict(r) for r in self.conn.execute(
                    "SELECT id, product_code, size, color FROM watches "
                    "WHERE (size_no IS NULL OR color_no IS NULL)")]:
                row = self.conn.execute(
                    "SELECT size_no, color_no FROM skus WHERE product_code=? "
                    "AND size=? AND color=? LIMIT 1",
                    (w["product_code"], w["size"], w["color"])).fetchone()
                if row:
                    self.conn.execute(
                        "UPDATE watches SET size_no=?, color_no=? WHERE id=?",
                        (row["size_no"], row["color_no"], w["id"]))
            # 历史事件补送达状态：旧库只有 notified，无法区分「发了」和「不该推」。
            # 已知永不推送的类型直接写明原因；其余标「未记录」，不谎称已发送。
            self.conn.execute(
                "UPDATE events SET skip_reason='断货不推送（只在变更日志记录）' "
                "WHERE delivered=0 AND skip_reason IS NULL AND notified=1 AND kind='OUT'")
            self.conn.execute(
                "UPDATE events SET skip_reason='历史记录（旧版本未记录送达状态）' "
                "WHERE delivered=0 AND skip_reason IS NULL AND notified=1")
            # 断货（OUT）与在途（TRANSIT）不再作为推送类型：从存量配置里摘掉。
            # OUT  = 买不到的负面信息，噪音大；
            # TRANSIT = 实测不会触发（在途只出现在已有现货的 SKU 上）。
            row = self.conn.execute(
                "SELECT value FROM settings WHERE key='notify_kinds'").fetchone()
            if row:
                try:
                    kinds = json.loads(row["value"])
                    if isinstance(kinds, list):
                        keep = [k for k in kinds if k not in ("OUT", "TRANSIT")]
                        if keep != kinds:
                            self.conn.execute(
                                "UPDATE settings SET value=? WHERE key='notify_kinds'",
                                (json.dumps(keep),))
                except Exception:
                    pass
            self.conn.commit()
        for k, v in DEFAULT_SETTINGS.items():
            if self.get_setting(k) is None:
                self.set_setting(k, v)

    # ---------- 迁移：商品主键 6 位货号 -> productCode ----------
    def _mark_migrated(self):
        """写迁移完成标记（不重入 _mutex，供 _init 内部调用）。"""
        self.conn.execute(
            "INSERT OR REPLACE INTO settings(key,value) "
            "VALUES('migrated_to_product_code','1')")
        self.conn.commit()

    def _migrate_to_product_code(self):
        """把 products 主键从 6 位货号迁移为 productCode。

        旧库一个货号只有一行（product_code 是当时首见的入口），新模型要求
        「一个入口 = 一行」。迁移步骤：

        1. 若旧库有 product_variants 表（上一版合并方案留下的），用它把每个
           入口补成独立商品行，并恢复各入口自己的真实价格（旧主行价格曾被
           「最低价回写」混算过，不能直接沿用）；
        2. 没有 variants 表的旧库：把旧行 code 改成自己的 product_code，
           原货号存进 item_no；
        3. 以 code 关联的表（价格快照 / 分类挂靠 / 促销）一并改写。
        """
        has_variants = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='product_variants'"
        ).fetchone()
        # 已迁移过的库会留一个标记，避免每次启动都重跑一遍。
        # 注意：_init 持有 _mutex，这里不能用 get_setting（会重入死锁），直接查表。
        done = self.conn.execute(
            "SELECT 1 FROM settings WHERE key='migrated_to_product_code'").fetchone()
        if done:
            has_variants = None

        if has_variants:
            rows = [dict(r) for r in self.conn.execute(
                "SELECT * FROM product_variants").fetchall()]
            for v in rows:
                pc = v["product_code"]
                item_no = v["code"]
                if not pc:
                    continue
                cur = [dict(r) for r in self.conn.execute(
                    "SELECT code, created_at, track_level, target_price, hist_low_price "
                    "FROM products WHERE code=? OR code=?", (pc, item_no)).fetchall()]
                base = next((r for r in cur if r["code"] == item_no), None) \
                    or next((r for r in cur if r["code"] == pc), None)
                if self.conn.execute("SELECT 1 FROM products WHERE code=?", (pc,)).fetchone():
                    # 该入口已存在：只校正价格，避免覆盖用户设置
                    self.conn.execute(
                        "UPDATE products SET item_no=COALESCE(item_no, ?), "
                        "cur_price=COALESCE(?, cur_price), "
                        "origin_price=COALESCE(?, origin_price) WHERE code=?",
                        (item_no, v["cur_price"], v["origin_price"], pc))
                    continue
                now = int(time.time())
                self.conn.execute(
                    """INSERT INTO products(code,product_code,item_no,name,origin_price,
                         cur_price,hist_low_price,main_pic,color_pics,chip_pics,color_nos,
                         style_text,sizes,gender,track_level,first_seen_ts,last_seen_ts,
                         enabled,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)""",
                    (pc, pc, item_no, v.get("name") or "",
                     v.get("origin_price"), v.get("cur_price"),
                     (base or {}).get("hist_low_price") if base else v.get("cur_price"),
                     v.get("main_pic") or "", v.get("color_pics") or "[]",
                     v.get("chip_pics") or "[]", v.get("color_nos") or "[]",
                     v.get("style_text") or "[]", v.get("sizes") or "[]",
                     v.get("gender") or "",
                     (base or {}).get("track_level") or "catalog",
                     (base or {}).get("created_at") or now, now, now, now))
                if base and base["code"] == item_no:
                    # 旧货号行：订阅/预期价/分类/价格历史转到这个入口
                    self.conn.execute("DELETE FROM products WHERE code=?", (item_no,))
                    self.conn.execute("UPDATE price_snapshots SET code=? WHERE code=?",
                                      (pc, item_no))
                    self.conn.execute("UPDATE promo_windows SET code=? WHERE code=?",
                                      (pc, item_no))
                    self.conn.execute(
                        "UPDATE OR IGNORE catalog_categories SET code=? WHERE code=?",
                        (pc, item_no))
                    self.conn.execute("DELETE FROM catalog_categories WHERE code=?", (item_no,))
            self.conn.commit()
            # 旧价格快照里可能混入了「最低价回写」造成的假点：史低按快照重算会失真，
            # 直接以各入口当前列表价重建基线，避免走势图带错。
            self.conn.execute("DELETE FROM price_snapshots WHERE code IN "
                              "(SELECT code FROM products WHERE item_no IS NOT NULL)")
            self.conn.execute(
                "INSERT INTO price_snapshots(code,ts,price) "
                "SELECT code, ?, cur_price FROM products "
                "WHERE cur_price IS NOT NULL AND item_no IS NOT NULL",
                (int(time.time()),))
            self.conn.commit()
            self._mark_migrated()
            return

        # 没有 variants 表：简单把主键换成 productCode
        rows = self.conn.execute(
            "SELECT code, product_code, item_no FROM products").fetchall()
        need = [r for r in rows if r["product_code"] and r["code"] != r["product_code"]]
        for r in need:
            old, new = r["code"], r["product_code"]
            item_no = r["item_no"] or old
            if self.conn.execute("SELECT 1 FROM products WHERE code=?", (new,)).fetchone():
                self.conn.execute("DELETE FROM products WHERE code=?", (old,))
            else:
                self.conn.execute(
                    "UPDATE products SET code=?, item_no=? WHERE code=?", (new, item_no, old))
            self.conn.execute("UPDATE products SET item_no=COALESCE(item_no, ?) "
                              "WHERE code=?", (item_no, new))
            self.conn.execute("UPDATE price_snapshots SET code=? WHERE code=?", (new, old))
            self.conn.execute("UPDATE promo_windows SET code=? WHERE code=?", (new, old))
            self.conn.execute(
                "UPDATE OR IGNORE catalog_categories SET code=? WHERE code=?", (new, old))
            self.conn.execute("DELETE FROM catalog_categories WHERE code=?", (old,))
        # 订阅表本来存 productCode，无需改写
        self.conn.commit()
        self._mark_migrated()

    # ---------- settings ----------
    def get_setting(self, key: str, default=None):
        with self._mutex:
            cur = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,))
            row = cur.fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except Exception:
            return row["value"]

    def set_setting(self, key: str, value: Any):
        with self._mutex:
            self.conn.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value, ensure_ascii=False)))
            self.conn.commit()

    def all_settings(self) -> dict:
        with self._mutex:
            rows = [dict(r) for r in self.conn.execute("SELECT key,value FROM settings")]
        out = dict(DEFAULT_SETTINGS)
        for row in rows:
            try:
                out[row["key"]] = json.loads(row["value"])
            except Exception:
                out[row["key"]] = row["value"]
        return out

    # ---------- products ----------
    def upsert_product(self, p: dict):
        """采集后回写商品字段（价格 / 图片等）。

        注意：INSERT 分支的 track_level 默认 'catalog'，避免手动添加以外的路径
        把新商品误标成 full。UPDATE 分支不碰 track_level / item_no，
        这两个字段只由扫描与添加流程维护。
        """
        now = int(time.time())
        vals = dict(p)
        vals.setdefault("target_price", None)
        vals.setdefault("hist_low_price", None)
        vals.setdefault("target_hit", 0)
        vals.setdefault("main_pic", None)
        vals.setdefault("color_pics", None)
        vals.setdefault("item_no", None)
        vals["cat"] = taxonomy.classify(vals.get("name") or "")
        vals["now"] = now
        with self._mutex:
            self.conn.execute(
                """INSERT INTO products(code,product_code,item_no,name,origin_price,cur_price,
                     limited_begin,limited_end,target_price,hist_low_price,target_hit,
                     main_pic,color_pics,enabled,track_level,created_at,updated_at)
                   VALUES(:code,:product_code,:item_no,:name,:origin_price,:cur_price,
                     :limited_begin,:limited_end,:target_price,:hist_low_price,
                     COALESCE(:target_hit,0),:main_pic,:color_pics,1,'catalog',:cat,:now,:now)
                   ON CONFLICT(code) DO UPDATE SET
                     product_code=excluded.product_code,
                     item_no=COALESCE(products.item_no, excluded.item_no),
                     name=excluded.name,
                     cat=excluded.cat,
                     origin_price=excluded.origin_price, cur_price=excluded.cur_price,
                     limited_begin=excluded.limited_begin, limited_end=excluded.limited_end,
                     target_price=excluded.target_price,
                     hist_low_price=excluded.hist_low_price,
                     target_hit=excluded.target_hit,
                     main_pic=excluded.main_pic,
                     color_pics=excluded.color_pics,
                     updated_at=excluded.updated_at""",
                vals)
            self.conn.commit()

    def _reclassify_locked(self):
        """按 taxonomy.classify 重算全部商品的 cat（调用方持有 _mutex）。"""
        rows = self.conn.execute("SELECT code, name, cat FROM products").fetchall()
        updates = []
        for r in rows:
            cat = taxonomy.classify(r["name"] or "")
            if cat != (r["cat"] or ""):
                updates.append((cat, r["code"]))
        if updates:
            self.conn.executemany("UPDATE products SET cat=? WHERE code=?", updates)
        return len(updates)

    def reclassify_all(self) -> int:
        with self._mutex:
            n = self._reclassify_locked()
            self.conn.commit()
        return n

    def set_target_price(self, code: str, target_price):
        """设置/清除预期价。设置时若现价已达标则直接标记 hit，不再推送。"""
        p = self.get_product(code)
        if not p:
            return False
        hit = 0
        if target_price is not None and p.get("cur_price") is not None \
                and p["cur_price"] <= target_price:
            hit = 1
        with self._mutex:
            self.conn.execute("UPDATE products SET target_price=?, target_hit=? WHERE code=?",
                              (target_price, hit, code))
            self.conn.commit()
        return True

    def set_starred(self, code: str, starred: int):
        """点亮/取消星标（纯标记，不影响采集或推送）。"""
        with self._mutex:
            self.conn.execute("UPDATE products SET starred=? WHERE code=?",
                              (1 if starred else 0, code))
            self.conn.commit()

    def set_target_hit(self, code: str, hit: int):
        """记录预期价达标状态（达标推送过 = 1，价格回升后复位 = 0）。"""
        with self._mutex:
            self.conn.execute("UPDATE products SET target_hit=? WHERE code=?", (hit, code))
            self.conn.commit()

    def list_products(self, track_level: Optional[str] = "full") -> List[dict]:
        """监控清单。track_level='full' 只返回订阅/全量监控商品；None = 全部商品库。"""
        sql = "SELECT * FROM products"
        params: tuple = ()
        if track_level:
            sql += " WHERE track_level=?"
            params = (track_level,)
        sql += " ORDER BY created_at DESC"
        with self._mutex:
            return [dict(r) for r in self.conn.execute(sql, params)]

    def get_product(self, code: str) -> Optional[dict]:
        with self._mutex:
            r = self.conn.execute("SELECT * FROM products WHERE code=?", (code,)).fetchone()
        return dict(r) if r else None

    def delete_product(self, code: str):
        """删除商品主档、SKU 字典、库存与价格历史。

        订阅记录保留——重新添加同商品时自动恢复；
        价格历史一并清除——避免跨监控周期的旧价格污染走势图（史低会随新周期重置）。
        """
        p = self.get_product(code)
        if not p:
            return
        with self._mutex:
            # 先按 sku_id 删库存快照：只删 skus 会留下永久孤儿快照
            # （stock_snapshots 没有外键，孤儿只会越攒越多且再也清不掉）。
            self.conn.execute(
                "DELETE FROM stock_snapshots WHERE sku_id IN "
                "(SELECT sku_id FROM skus WHERE product_code=?)", (p["product_code"],))
            self.conn.execute("DELETE FROM products WHERE code=?", (code,))
            self.conn.execute("DELETE FROM skus WHERE product_code=?", (p["product_code"],))
            self.conn.execute("DELETE FROM price_snapshots WHERE code=?", (code,))
            self.conn.execute("DELETE FROM catalog_categories WHERE code=?", (code,))
            self.conn.commit()

    def clear_price_history(self, code: str):
        """清除某商品的价格历史（重新添加时保证走势图从新周期开始）。"""
        with self._mutex:
            self.conn.execute("DELETE FROM price_snapshots WHERE code=?", (code,))
            self.conn.commit()

    def set_product_enabled(self, code: str, enabled: int):
        with self._mutex:
            self.conn.execute("UPDATE products SET enabled=? WHERE code=?", (enabled, code))
            self.conn.commit()

    def list_hidden(self, limit: int = 500) -> List[dict]:
        """已隐藏（从商城移除）的商品列表，供「已隐藏」标签页管理恢复。

        只取 enabled=0 的行。展示字段与商城卡片保持一致，前端可直接复用
        tileHtml 的样式思路；额外带上 hidden 原因无关的时间信息便于排序。
        """
        limit = max(1, min(int(limit or 0), 2000))
        with self._mutex:
            rows = [dict(r) for r in self.conn.execute(
                """SELECT code, product_code, item_no, name, cur_price, origin_price,
                          hist_low_price, main_pic, gender, gone_ts, last_seen_ts,
                          style_text, updated_at
                   FROM products WHERE enabled=0
                   ORDER BY COALESCE(last_seen_ts, updated_at, 0) DESC, code DESC
                   LIMIT ?""", (limit,))]
        for r in rows:
            r["item_nos"] = _item_nos_of(r.get("item_no"), r.pop("style_text", None))
        return rows

    # ---------- skus ----------
    def upsert_skus(self, product_code: str, skus: List[dict]):
        """写入该入口的 SKU 字典（全量快照语义）。

        传入的是详情接口返回的**完整** SKU 列表，因此本轮没出现的 SKU
        说明上游已不再提供（停产尺码/换季下架）。必须一并删除：
        否则本地会永久保留它，latest_stock 又总能取到最后一次的值，
        矩阵里会一直显示「有货 N 件」这种过期库存。

        skus 为空时不做删除（接口异常返回空列表时不能清空字典）。
        """
        now = int(time.time())
        skus = [s for s in (skus or []) if s.get("sku_id")]
        removed: List[str] = []
        cols = ("size", "size_no", "color", "color_no", "sub_code", "price")
        with self._mutex:
            for s in skus:
                # 缺字段时补 None：sqlite3 的命名参数要求键齐全，
                # 上游某行缺 sizeNo/price 会直接抛 ProgrammingError 让整轮采集失败。
                row = {c: s.get(c) for c in cols}
                row.update(sku_id=s["sku_id"], product_code=product_code, now=now)
                self.conn.execute(
                    """INSERT INTO skus(sku_id,product_code,size,size_no,color,color_no,sub_code,price,updated_at)
                       VALUES(:sku_id,:product_code,:size,:size_no,:color,:color_no,:sub_code,:price,:now)
                       ON CONFLICT(sku_id) DO UPDATE SET
                         size=excluded.size, size_no=excluded.size_no, color=excluded.color,
                         color_no=excluded.color_no, sub_code=excluded.sub_code,
                         price=excluded.price, updated_at=excluded.updated_at""",
                    row)
            if skus:
                keep = {s["sku_id"] for s in skus}
                removed = [r["sku_id"] for r in self.conn.execute(
                    "SELECT sku_id FROM skus WHERE product_code=?", (product_code,))
                    if r["sku_id"] not in keep]
                if removed:
                    marks = ",".join("?" * len(removed))
                    self.conn.execute(
                        "DELETE FROM stock_snapshots WHERE sku_id IN (%s)" % marks, removed)
                    self.conn.execute(
                        "DELETE FROM skus WHERE sku_id IN (%s)" % marks, removed)
            self.conn.commit()
        return removed

    def list_skus(self, product_code: str) -> List[dict]:
        with self._mutex:
            return [dict(r) for r in self.conn.execute(
                "SELECT * FROM skus WHERE product_code=? ORDER BY color_no, size_no",
                (product_code,))]

    def get_sku(self, sku_id: str) -> Optional[dict]:
        with self._mutex:
            r = self.conn.execute("SELECT * FROM skus WHERE sku_id=?", (sku_id,)).fetchone()
        return dict(r) if r else None

    # ---------- snapshots ----------
    def add_snapshots(self, ts: int, rows: List[dict]):
        with self._mutex:
            self.conn.executemany(
                """INSERT OR REPLACE INTO stock_snapshots(sku_id,ts,express,bpl,dc,transit)
                   VALUES(:sku_id,:ts,:express,:bpl,:dc,:transit)""",
                [{**r, "ts": ts} for r in rows])
            self.conn.commit()

    def latest_stock(self, product_code: str, product_codes: Optional[List[str]] = None) -> Dict[str, dict]:
        """该商品每个 SKU 最近一次的库存。

        product_codes 可传同货号的多个入口，一次性取回全部 SKU 的最新库存。
        """
        codes = [c for c in (product_codes or [product_code]) if c]
        marks = ",".join("?" * len(codes))
        sql = """
          SELECT s.sku_id, sn.express, sn.bpl, sn.dc, sn.transit, sn.ts
          FROM skus s
          JOIN stock_snapshots sn ON sn.sku_id = s.sku_id
          JOIN (SELECT sku_id, MAX(ts) AS mts FROM stock_snapshots
                WHERE sku_id IN (SELECT sku_id FROM skus WHERE product_code IN (%s))
                GROUP BY sku_id) m ON m.sku_id = sn.sku_id AND m.mts = sn.ts
          WHERE s.product_code IN (%s)
        """ % (marks, marks)
        with self._mutex:
            rows = self.conn.execute(sql, codes + codes).fetchall()
        return {r["sku_id"]: dict(r) for r in rows}

    def prev_stock(self, product_code: str) -> Dict[str, dict]:
        """上一次的库存（用于 diff）。"""
        sql = """
          SELECT sku_id, express FROM stock_snapshots
          WHERE sku_id IN (SELECT sku_id FROM skus WHERE product_code=?)
          ORDER BY ts DESC
        """
        with self._mutex:
            rows = [dict(r) for r in self.conn.execute(sql, (product_code,))]
        out: Dict[str, dict] = {}
        seen: Dict[str, int] = {}
        for r in rows:
            seen[r["sku_id"]] = seen.get(r["sku_id"], 0) + 1
            if seen[r["sku_id"]] == 2:      # 第二条即上一次
                out[r["sku_id"]] = r
        return out

    def stock_series(self, sku_id: str, limit: int = 200) -> List[dict]:
        with self._mutex:
            rows = [dict(r) for r in self.conn.execute(
                "SELECT ts, express, transit FROM stock_snapshots WHERE sku_id=? "
                "ORDER BY ts DESC LIMIT ?", (sku_id, limit))]
        return rows[::-1]

    def prune_snapshots(self, keep_days: int = 30):
        cutoff = int(time.time()) - keep_days * 86400
        with self._mutex:
            self.conn.execute("DELETE FROM stock_snapshots WHERE ts < ?", (cutoff,))
            self.conn.execute("DELETE FROM price_snapshots WHERE ts < ?", (cutoff,))
            self.conn.commit()

    # ---------- 价格时序 ----------
    def add_price_snapshot(self, code: str, ts: int, price: float):
        """写入一个价格变化点（只在价格确实变化时落点）。

        主键是 (code, ts)。同一秒内若出现两次不同价格（扫描与单品采集撞在
        同一秒、或连续两轮），后一条会 REPLACE 掉前一条，变价流就丢点。
        这里遇到「同秒不同价」时把新点顺延 1 秒，保证两次变价都留得下。
        """
        with self._mutex:
            last = self.conn.execute(
                "SELECT ts, price FROM price_snapshots WHERE code=? "
                "ORDER BY ts DESC LIMIT 1", (code,)).fetchone()
            if last is not None and last["price"] is not None and price is not None \
                    and float(last["price"]) == float(price):
                return                      # 价格没变，不重复落点
            if last is not None and int(last["ts"]) >= int(ts):
                ts = int(last["ts"]) + 1    # 时间戳必须递增，否则会被 REPLACE 掉
            self.conn.execute(
                "INSERT OR REPLACE INTO price_snapshots(code,ts,price) VALUES(?,?,?)",
                (code, ts, price))
            self.conn.commit()

    # ---------- 限时特优时段（走势图标注用） ----------
    def record_promo(self, code: str, begin_ts, end_ts, ts: int):
        """记录一个限时特优时段（同一 start 只写一次；结束时间可能后补）。"""
        if not code or not begin_ts:
            return
        with self._mutex:
            self.conn.execute(
                """INSERT INTO promo_windows(code,begin_ts,end_ts,first_seen) VALUES(?,?,?,?)
                   ON CONFLICT(code,begin_ts) DO UPDATE SET
                     end_ts=COALESCE(excluded.end_ts, promo_windows.end_ts)""",
                (code, int(begin_ts), int(end_ts) if end_ts else None, ts))
            self.conn.commit()

    def list_promo_windows(self, code: str) -> List[dict]:
        with self._mutex:
            return [dict(r) for r in self.conn.execute(
                "SELECT begin_ts,end_ts FROM promo_windows WHERE code=? ORDER BY begin_ts",
                (code,))]

    def price_series(self, code: str, limit: int = 400) -> List[dict]:
        with self._mutex:
            rows = [dict(r) for r in self.conn.execute(
                "SELECT ts, price FROM price_snapshots WHERE code=? "
                "ORDER BY ts DESC LIMIT ?", (code, limit))]
        return rows[::-1]

    # ---------- events ----------
    def add_event(self, ev: dict) -> int:
        return self.add_events([ev])[0]

    def add_events(self, evs: List[dict]) -> List[int]:
        """批量写入事件，返回自增 id（用于随后标记是否已推送）。

        - `notify` 键单独落库：价格/下架事件自带推送意图（False=只记录不推送），
          库存事件没有该键（NULL），是否推送由订阅匹配决定。
        - notify=0 的事件一开始就记 notified=1：它永远不会被推送，
          否则会永久堆在待补发队列里。
        """
        rows = []
        for ev in (evs or []):
            if not ev:
                continue
            flag = (1 if ev.get("notify") else 0) if "notify" in ev else None
            rows.append({
                "product_code": ev.get("product_code"), "sku_id": ev.get("sku_id"),
                "kind": ev.get("kind"), "title": ev.get("title"),
                "detail": ev.get("detail"), "old_val": ev.get("old_val"),
                "new_val": ev.get("new_val"), "ts": ev.get("ts"),
                "notify": flag,
                # notify=0 表示「只记录不推送」，直接视为已处理，
                # 否则会一直堆在待补发队列里（补发永远筛不掉它）。
                "notified": 1 if flag == 0 else 0,
            })
        if not rows:
            return []
        ids: List[int] = []
        with self._mutex:
            for row in rows:
                cur = self.conn.execute(
                    """INSERT INTO events(product_code,sku_id,kind,title,detail,
                                          old_val,new_val,ts,notified,notify)
                       VALUES(:product_code,:sku_id,:kind,:title,:detail,
                              :old_val,:new_val,:ts,:notified,:notify)""", row)
                ids.append(cur.lastrowid)
            self.conn.commit()
        return ids

    def list_events(self, limit: int = 100) -> List[dict]:
        limit = max(1, min(int(limit or 0), 1000))
        with self._mutex:
            return [dict(r) for r in self.conn.execute(
                "SELECT * FROM events ORDER BY ts DESC, id DESC LIMIT ?", (limit,))]

    def unnotified_events(self, since_ts: int = 0, limit: int = 200) -> List[dict]:
        """尚未推送的事件（免打扰/推送失败而积压的），按时间正序，便于补发。"""
        limit = max(1, min(int(limit or 0), 1000))
        with self._mutex:
            return [dict(r) for r in self.conn.execute(
                """SELECT * FROM events
                   WHERE notified=0 AND ts >= ?
                   ORDER BY ts ASC, id ASC LIMIT ?""", (since_ts, limit))]

    def mark_notified(self, ids: List[int], reason: str = ""):
        """标记为「已处理」——注意这不等于已送达。

        reason 记录为什么没发出去（不该推/免打扰/渠道未配置/失败），
        便于在界面上区分「真的发到手机了」和「判定不需要推」。
        """
        ids = [i for i in (ids or []) if i]
        if not ids:
            return
        with self._mutex:
            self.conn.executemany(
                "UPDATE events SET notified=1, skip_reason=COALESCE(?, skip_reason) "
                "WHERE id=?", [(reason or None, i) for i in ids])
            self.conn.commit()

    def mark_delivered(self, ids: List[int]):
        """标记为「确实发出去了」：渠道返回成功，用户手机上应该收到了。"""
        ids = [i for i in (ids or []) if i]
        if not ids:
            return
        with self._mutex:
            self.conn.executemany(
                "UPDATE events SET notified=1, delivered=1, skip_reason=NULL WHERE id=?",
                [(i,) for i in ids])
            self.conn.commit()

    # ---------- watches（提醒规则）----------
    # 语义：size/color 都为空 = 整商品价格提醒；否则 = 具体色码提醒（价格+库存）。
    def add_watch(self, product_code: str, size: str, color: str, threshold: int = 2,
                  size_no: str = "", color_no: str = ""):
        """新增/更新一条色码提醒，并自动把商品升级为「关注」（持续采集）。

        否则会出现：提醒建了，但商品是 catalog 级不被定时采集，
        库存永不更新 → 提醒永远不会触发（旧版本就有这个坑）。
        """
        with self._mutex:
            self.conn.execute(
                """INSERT INTO watches(product_code,size,color,size_no,color_no,
                                       low_threshold,enabled,created_at)
                   VALUES(?,?,?,?,?,?,1,?)
                   ON CONFLICT(product_code,size,color) DO UPDATE SET
                     size_no=excluded.size_no, color_no=excluded.color_no,
                     low_threshold=excluded.low_threshold, enabled=1""",
                (product_code, size, color, size_no or None, color_no or None,
                 threshold, int(time.time())))
            # 提醒必须依附于「正在采集」的商品，否则永远不触发
            self.conn.execute(
                "UPDATE products SET track_level='full' WHERE code=? "
                "AND track_level<>'full'", (product_code,))
            self.conn.commit()

    def watches_for(self, product_code: str) -> List[dict]:
        """某商品的启用中提醒规则（采集/推送判定用，不含商品字段）。"""
        with self._mutex:
            return [dict(r) for r in self.conn.execute(
                "SELECT * FROM watches WHERE product_code=? AND enabled=1",
                (product_code,))]

    def clear_product_alerts(self, product_code: str) -> dict:
        """清空某商品的全部提醒设置：期望价格 + 所有色码标记。

        取消关注时调用 —— 关注只代表「正在采集」，本身不产生通知，
        所以取消关注后不该留下任何还会触发推送的东西。
        返回清掉的条数，便于前端提示。
        """
        with self._mutex:
            cur = self.conn.execute(
                "DELETE FROM watches WHERE product_code=?", (product_code,))
            n = cur.rowcount or 0
            self.conn.execute(
                "UPDATE products SET target_price=NULL, target_hit=0 WHERE code=?",
                (product_code,))
            self.conn.commit()
        return {"watches": n}

    def remove_watch(self, watch_id: int):
        with self._mutex:
            self.conn.execute("DELETE FROM watches WHERE id=?", (watch_id,))
            self.conn.commit()

    def list_watches(self) -> List[dict]:
        with self._mutex:
            return [dict(r) for r in self.conn.execute(
                "SELECT w.*, p.name, p.code, p.item_no, p.main_pic, p.cur_price, "
                "p.hist_low_price "
                "FROM watches w "
                "LEFT JOIN products p ON p.code=w.product_code "
                "WHERE w.enabled=1 ORDER BY w.id DESC")]

    # ---------- logs ----------
    def add_log(self, ok: int, message: str):
        with self._mutex:
            self.conn.execute("INSERT INTO collect_logs(ts,ok,message) VALUES(?,?,?)",
                              (int(time.time()), ok, message))
            self.conn.commit()

    def list_logs(self, limit: int = 20) -> List[dict]:
        limit = max(1, min(int(limit or 0), 1000))
        with self._mutex:
            return [dict(r) for r in self.conn.execute(
                "SELECT * FROM collect_logs ORDER BY id DESC LIMIT ?", (limit,))]

    # ================= 商品库（商城）=================
    _JSON_COLS = ("color_pics", "chip_pics", "color_nos", "sizes", "identity", "style_text")

    def upsert_catalog_item(self, it: dict, rank_overall: Optional[int] = None,
                            ts: Optional[int] = None, update_price: bool = True) -> dict:
        """分类扫描入库（catalog 级）。返回 {inserted, price_changed, old_price, new_price}。

        **商品身份 = productCode**：同一 6 位货号的不同入口是不同商品，
        各存一行、各自独立价格，互不覆盖。

        只写商品库字段；绝不覆盖 track_level / target_price / target_hit，
        hist_low_price 只降不升，enabled / watches 由用户操作决定。

        update_price=False 用于「旁路榜单」（如新品榜）：已存在的商品一律不改价格字段，
        避免同一商品码在不同榜单里价格不同（款式聚合/不同颜色组）把史低带偏。
        """
        ts = ts or int(time.time())
        item_no = (it.get("code") or "").strip()
        pc = (it.get("product_code") or "").strip()
        code = pc or item_no          # 身份优先用 productCode
        if not code:
            return {}
        vals = {
            "code": code,
            "product_code": pc or item_no,
            "item_no": item_no or None,
            "name": it.get("name") or "",
            "origin_price": it.get("origin_price"),
            "cur_price": it.get("min_price"),
            "limited_begin": it.get("limited_begin"),
            "limited_end": it.get("limited_end"),
            "main_pic": it.get("main_pic") or "",
            "gender": it.get("gender") or "",
            "season": it.get("season") or "",
            "material": it.get("material") or "",
            "upstream_new_ts": it.get("upstream_new_ts"),
            "rank_overall": rank_overall,
            "cat": taxonomy.classify(it.get("name") or ""),
            "ts": ts,
        }
        for c in self._JSON_COLS:
            vals[c] = json.dumps(it.get(c) or [], ensure_ascii=False)

        with self._mutex:
            row = self.conn.execute(
                "SELECT cur_price, hist_low_price, origin_price, track_level FROM products WHERE code=?",
                (code,)).fetchone()
            inserted = row is None
            old_price = row["cur_price"] if row else None
            new_price = vals["cur_price"]
            hist_low = row["hist_low_price"] if row else None
            # 1) 订阅中（full）商品的现价由详情接口采集维护，扫描不得覆盖；
            # 2) update_price=False 的旁路榜单不改已存在商品的价格。
            # 否则下一轮 collect_product 会因两个来源的价差产生假的价格事件，
            # 或把史低带到另一个聚合条目的价格上。
            keep_price = row is not None and (
                (row["track_level"] or "full") == "full" or not update_price)
            if keep_price:
                vals["cur_price"] = row["cur_price"]
                vals["hist_low_price"] = row["hist_low_price"]
                if row["origin_price"] is not None:
                    vals["origin_price"] = row["origin_price"]
                price_changed = False
            else:
                if hist_low is None or (new_price is not None and new_price < hist_low):
                    hist_low = new_price
                vals["hist_low_price"] = hist_low
                price_changed = (not inserted) and old_price is not None \
                    and new_price is not None and old_price != new_price

            if inserted:
                self.conn.execute(
                    """INSERT INTO products(code,product_code,item_no,name,origin_price,cur_price,
                         hist_low_price,limited_begin,limited_end,main_pic,
                         color_pics,chip_pics,color_nos,gender,sizes,season,
                         material,identity,style_text,upstream_new_ts,
                         rank_overall,track_level,cat,first_seen_ts,last_seen_ts,enabled,
                         created_at,updated_at)
                       VALUES(:code,:product_code,:item_no,:name,:origin_price,:cur_price,
                         :hist_low_price,:limited_begin,:limited_end,:main_pic,
                         :color_pics,:chip_pics,:color_nos,:gender,:sizes,
                         :season,:material,:identity,:style_text,
                         :upstream_new_ts,:rank_overall,'catalog',:cat,:ts,:ts,1,:ts,:ts)""",
                    vals)
            else:
                self.conn.execute(
                    """UPDATE products SET
                         product_code=:product_code,
                         item_no=COALESCE(:item_no, products.item_no),
                         name=:name,
                         origin_price=:origin_price,cur_price=:cur_price,
                         hist_low_price=:hist_low_price,
                         limited_begin=:limited_begin,limited_end=:limited_end,
                         main_pic=:main_pic,color_pics=:color_pics,chip_pics=:chip_pics,
                         color_nos=:color_nos,gender=:gender,sizes=:sizes,
                         season=:season,material=:material,
                         identity=:identity,style_text=:style_text,
                         cat=:cat,
                         upstream_new_ts=:upstream_new_ts,
                         rank_overall=:rank_overall,
                         gone_ts=NULL,last_seen_ts=:ts,updated_at=:ts,
                         collect_fail=0
                       WHERE code=:code""", vals)
            self.conn.commit()
        return {"inserted": inserted, "price_changed": price_changed,
                "old_price": old_price, "new_price": new_price}

    def align_hist_low(self) -> int:
        """自愈：修正「史低高于价格历史最低点」的不一致，返回修正行数。

        史低是**永久事实**，价格快照只是有限保留期的窗口：
        一旦旧的低价点被 prune 掉，窗口最小值会变大，绝不能因此把史低抬高
        （那等于篡改历史最低价）。所以这里只允许**下调**史低。

        史低平时由 _price_events 增量维护（现价破史低即更新），
        这里只是兜底修正「史低被人为/旁路写高」的脏数据。
        """
        with self._mutex:
            cur = self.conn.execute(
                """UPDATE products SET hist_low_price = (
                       SELECT MIN(price) FROM price_snapshots s WHERE s.code = products.code)
                   WHERE EXISTS (SELECT 1 FROM price_snapshots s WHERE s.code = products.code)
                     AND (hist_low_price IS NULL
                          OR hist_low_price > (
                              SELECT MIN(price) FROM price_snapshots s
                              WHERE s.code = products.code))""")
            n = cur.rowcount or 0
            self.conn.commit()
        return n

    def replace_rank_new(self, mapping: Dict[str, int]):
        """用本轮新品榜结果**整体替换** rank_new。

        只写不清会让掉出榜单的商品永远带着旧排名和「新品」标签，
        还会出现多个商品共用同一名次。整批替换在一个事务里完成，
        扫描中途失败时不会留下半截数据。
        """
        with self._mutex:
            self.conn.execute("UPDATE products SET rank_new=NULL WHERE rank_new IS NOT NULL")
            if mapping:
                self.conn.executemany(
                    "UPDATE products SET rank_new=? WHERE code=?",
                    [(r, c) for c, r in mapping.items()])
            self.conn.commit()

    def touch_last_seen(self, codes: List[str], ts: int):
        """批量刷新「最近一次确认在售」的时间戳。

        全站扫描与单品采集都要调用：后者保证只靠采集维持的 full 商品
        不会因为没被扫描命中而被误判下架。
        """
        codes = [c for c in (codes or []) if c]
        if not codes:
            return
        with self._mutex:
            self.conn.executemany(
                "UPDATE products SET last_seen_ts=? WHERE code=?",
                [(ts, c) for c in codes])
            self.conn.commit()

    def bump_collect_fail(self, code: str) -> int:
        """记录一次采集失败，返回累计连续失败次数。"""
        with self._mutex:
            self.conn.execute(
                "UPDATE products SET collect_fail=COALESCE(collect_fail,0)+1 WHERE code=?",
                (code,))
            self.conn.commit()
            row = self.conn.execute(
                "SELECT COALESCE(collect_fail,0) FROM products WHERE code=?", (code,)).fetchone()
        return int(row[0]) if row else 0

    def reset_collect_fail(self, code: str):
        with self._mutex:
            self.conn.execute(
                "UPDATE products SET collect_fail=0 WHERE code=? AND COALESCE(collect_fail,0)<>0",
                (code,))
            self.conn.commit()

    def mark_gone_failed(self, threshold: int = 8, code: Optional[str] = None) -> List[dict]:
        """把「连续 N 次详情接口失败」的 full 商品判为下架。

        full 商品不参与按 last_seen_ts 的扫描式下架判定（它们靠采集维持，
        扫描漏掉某分类并不代表下架）；真正的下架信号是详情接口持续报
        PD_PRODUCT_03 / 无 SKU —— 采集失败计数达到阈值即认定下架，
        避免无限期地对已下架商品刷无效请求。

        code 非空时只判定该商品（采集失败时用，避免顺手把别的商品也标掉
        却不为它们发事件）。
        """
        now = int(time.time())
        sql = """SELECT code, product_code, name, track_level, cur_price, last_seen_ts
                 FROM products
                 WHERE gone_ts IS NULL
                   AND COALESCE(track_level,'catalog') = 'full'
                   AND COALESCE(collect_fail,0) >= ?"""
        args: list = [max(1, int(threshold))]
        if code:
            sql += " AND code = ?"
            args.append(code)
        with self._mutex:
            rows = [dict(r) for r in self.conn.execute(sql, args)]
            if rows:
                self.conn.executemany("UPDATE products SET gone_ts=? WHERE code=?",
                                      [(now, r["code"]) for r in rows])
                self.conn.commit()
        return rows

    def mark_gone(self, hide_days: int = 3) -> List[dict]:
        """把连续 N 天未在官网出现的商品标记为已下架（gone_ts）。

        只应在「扫描完整成功」后调用；重新出现在扫描结果里的商品由
        upsert_catalog_item 自动清空 gone_ts（即自动恢复在售）。

        **排除 full 级商品**：它们靠 collect_product 维持，采集成功会刷新
        last_seen_ts；即便某轮扫描没命中（例如只在子分类上架），也不该判下架，
        否则会停掉正在关注的商品。full 商品的存亡由采集失败（详情接口报错）决定。
        """
        now = int(time.time())
        cutoff = now - max(1, int(hide_days)) * 86400
        with self._mutex:
            rows = [dict(r) for r in self.conn.execute(
                """SELECT code, product_code, name, track_level, cur_price, last_seen_ts
                   FROM products
                   WHERE gone_ts IS NULL
                     AND COALESCE(track_level,'catalog') <> 'full'
                     AND COALESCE(last_seen_ts, created_at) < ?""", (cutoff,))]
            if rows:
                self.conn.executemany("UPDATE products SET gone_ts=? WHERE code=?",
                                      [(now, r["code"]) for r in rows])
                self.conn.commit()
        return rows

    def set_track_level(self, code: str, level: str):
        """设置关注级别。升级为关注时顺带取消隐藏（enabled=1）：
        被「从商城移除」的商品如果按货号重新添加关注，不该还留在隐藏状态
        （否则商城看不到、定时采集也会跳过它）。"""
        with self._mutex:
            if level == "full":
                self.conn.execute(
                    "UPDATE products SET track_level=?, enabled=1 WHERE code=?",
                    (level, code))
            else:
                self.conn.execute(
                    "UPDATE products SET track_level=? WHERE code=?", (level, code))
            self.conn.commit()

    def set_product_code(self, code: str, product_code: str):
        """写入权威内部 ID（搜索接口解析结果）。

        官方列表接口返回的 productCode 可能是「款式聚合变体」，与详情接口的
        SKU 集合并不一致（实测 482432：列表 u0000000073746 只有 16 SKU，
        搜索/详情权威 ID u0000000069773 有 24 SKU）。

        skus 是按 product_code 关联的，必须一起迁移：否则商品与 SKU 断开，
        详情矩阵、订阅匹配、采集基线全部失效。
        """
        with self._mutex:
            old = self.conn.execute(
                "SELECT product_code FROM products WHERE code=?", (code,)).fetchone()
            self.conn.execute("UPDATE products SET product_code=? WHERE code=?",
                              (product_code, code))
            if old and old["product_code"] and old["product_code"] != product_code:
                self.conn.execute(
                    "UPDATE skus SET product_code=? WHERE product_code=?",
                    (product_code, old["product_code"]))
            self.conn.commit()

    # ---------- 同货号的其它入口（item_no 分组）----------
    def siblings(self, code: str) -> List[dict]:
        """与本卡片**共享实际货号**的其它入口（每个入口是独立商品）。

        官网把一个货号拆成多个 productCode，各自只挂一部分颜色；本地每个入口
        各存一行，详情页用这个列表互相跳转。

        **必须按「卡内实际货号」求交集，不能按标题货号相等**：
        例如 488223 的颜色同时出现在「标题 488223 的卡」和「标题 482970、
        实际含 488223/491588 的卡」里。若按标题 item_no 查找，后者查不到，
        用户从 488223 那张卡就跳不过去。

        style_text 是扫描时就落库的（不需要拉过 SKU），所以这里优先用它做交集；
        有 SKU 明细的商品再用 sub_code 补全，避免列表数据缺货号时漏掉。
        """
        p = self.get_product(code)
        if not p:
            return []
        mine = set(actual_item_nos(p, self.list_skus(p.get("product_code") or code)))
        if not mine:
            return []
        # SQL 粗筛：style_text / item_no / sku.sub_code 任一命中共有货号即可。
        # 必须粗筛——全表 1700+ 行逐个解析 style_text 约 13ms/次，详情页每次打开
        # 都扫一遍太浪费。粗筛只用于减少候选，最终仍用集合交集精确判定。
        likes = " OR ".join(["style_text LIKE ?"] * len(mine))
        params = ["%" + no + "%" for no in mine]
        item_marks = ",".join("?" * len(mine))
        sql = ("""SELECT code, product_code, item_no, name, cur_price, origin_price,
                         main_pic, color_nos, gone_ts, last_seen_ts, style_text
                  FROM products WHERE code<>?
                    AND (item_no IN (%s) OR (%s)
                         OR EXISTS(SELECT 1 FROM skus s
                                   WHERE s.product_code=products.product_code
                                     AND s.sub_code IN (%s)))""" % (item_marks, likes, item_marks))
        with self._mutex:
            rows = [dict(r) for r in self.conn.execute(
                sql, [code] + sorted(mine) + params + sorted(mine))]
        out = []
        for r in rows:
            others = set(_item_nos_of(r.get("item_no"), r.pop("style_text", None)))
            if not (others & mine):
                skus = self.list_skus(r.get("product_code") or r["code"])
                if skus:
                    others |= set(actual_item_nos(r, skus))
            if others & mine:
                try:
                    r["color_nos"] = json.loads(r.get("color_nos") or "[]")
                except Exception:
                    r["color_nos"] = []
                r["item_nos"] = sorted(others & mine) or sorted(others)
                out.append(r)
        out.sort(key=lambda x: (x["cur_price"] is None, x["cur_price"] or 0, x["code"]))
        return out

    def find_codes_by_item_no(self, item_no: str) -> List[str]:
        """按 6 位货号找本地商品 code（标题货号 / style_text / SKU sub_code 任一命中）。

        官网同一款会把部分颜色拆成独立货号（如主货号 486175 的卡里
        含 478277 的颜色），只按 item_no 列查会漏。
        """
        item_no = (item_no or "").strip()
        if not item_no:
            return []
        with self._mutex:
            rows = self.conn.execute(
                """SELECT code FROM products
                   WHERE item_no=? OR style_text LIKE ? OR code=?
                      OR EXISTS(SELECT 1 FROM skus s WHERE s.product_code=products.code
                                AND s.sub_code=?)
                   ORDER BY code""",
                (item_no, "%" + item_no + "/%", item_no, item_no)).fetchall()
        return [r["code"] for r in rows]

    def siblings_of_item_no(self, item_no: str, exclude: str = "") -> List[str]:
        if not item_no:
            return []
        with self._mutex:
            rows = self.conn.execute(
                "SELECT code FROM products WHERE item_no=? AND code<>?",
                (item_no, exclude)).fetchall()
        return [r["code"] for r in rows]

    def catalog_stats(self) -> dict:
        now = int(time.time())
        with self._mutex:
            total = self.conn.execute("SELECT COUNT(*) c FROM products").fetchone()["c"]
            full = self.conn.execute(
                "SELECT COUNT(*) c FROM products WHERE track_level='full'").fetchone()["c"]
            fresh = self.conn.execute(
                "SELECT COUNT(*) c FROM products WHERE last_seen_ts >= ?",
                (now - 86400,)).fetchone()["c"]
            points = self.conn.execute("SELECT COUNT(*) c FROM price_snapshots").fetchone()["c"]
            # 分类数 = 自定义分类树节点数（官方分类已弃用，不再用于导航）
            cats = len(taxonomy.NODES)
            last = self.conn.execute(
                "SELECT ts FROM catalog_sweeps WHERE ok=1 ORDER BY id DESC LIMIT 1").fetchone()
            # 角标用「正在监控的商品数」，不是提醒规则条数（后者会一个商品多条）
            monitoring = self.conn.execute(
                "SELECT COUNT(*) c FROM products WHERE track_level='full' "
                "AND enabled=1 AND gone_ts IS NULL").fetchone()["c"]
        return {"total": total, "full": full, "fresh_24h": fresh, "price_points": points,
                "categories": cats, "last_sweep_ts": last["ts"] if last else None,
                "monitoring": monitoring}

    def state_version(self) -> dict:
        """界面状态版本号：分成「用户操作」和「数据变化」两个计数器。

        值来自 revision 表（由数据库触发器维护，见 SCHEMA），所以
        关注/暂停/设期望价/改色码标记/隐藏商品 这些「不碰 updated_at」
        的操作也能被前端感知到。

        分成两个是因为刷新范围不同：
          user_rev 变了 → 必须整体对齐（关注状态可能被别的设备改了）
          data_rev 变了 → 只需刷新可见卡片的数字，不必重绘列表
        """
        with self._mutex:
            r = self.conn.execute(
                """SELECT
                     (SELECT COALESCE(user_rev,0) FROM revision WHERE id=1) AS ur,
                     (SELECT COALESCE(data_rev,0) FROM revision WHERE id=1) AS dr,
                     (SELECT COALESCE(MAX(id),0) FROM events) AS ei,
                     (SELECT COALESCE(MAX(id),0) FROM collect_logs) AS li
                """).fetchone()
        return {"user": "%s.%s" % (r["ur"] or 0, r["ei"] or 0),
                "data": "%s.%s" % (r["dr"] or 0, r["li"] or 0)}

    def list_catalog(self, category: Optional[str] = None, q: Optional[str] = None,
                     sort: str = "overall", page: int = 1, page_size: int = 40,
                     hide_days: Optional[int] = None, with_current: bool = True,
                     only_new: bool = False, only_discount: bool = False,
                     only_doptimal: bool = False,
                     min_discount: int = 0, cursor: Optional[str] = None) -> dict:
        """商城商品列表（本地库）。sort: overall/newest/priceAsc/priceDesc/discount/new。

        可选筛选（互相可叠加，都是本地条件，不产生上游请求）：
          only_new      官方「新作商品」榜内（rank_new 非空）
          only_discount 现价 < 原价（有折扣）
          only_doptimal 官方「限时特优」标识
          min_discount  折扣力度 ≥ N%（0=不限）
        """
        where, params = [], []
        # 用户手动删除（隐藏）的卡片不再出现在商城：用 enabled=0 标记，
        # 而不是物理删除——否则下一轮全站扫描会把它重新插回来。
        where.append("enabled=1")
        if with_current and hide_days:
            where.append("gone_ts IS NULL AND (last_seen_ts IS NULL OR last_seen_ts >= ?)")
            params.append(int(time.time()) - hide_days * 86400)
        if q:
            # 除了标题货号/商品码，还要能搜到「卡片内含的其它货号」：
            # 例如 487976 只存在于 488694 那张卡的 SKU 里，标题里搜不到。
            # style_text 里存着 `货号/色号名`，即使没拉过 SKU 也能命中。
            where.append(
                "(name LIKE ? OR item_no LIKE ? OR code LIKE ? "
                " OR style_text LIKE ? "
                " OR EXISTS(SELECT 1 FROM skus s WHERE s.product_code=products.product_code "
                "            AND s.sub_code LIKE ?))")
            params += ["%" + q + "%"] * 5
        if category and category != "ALL":
            if taxonomy.is_custom(category):
                # 自定义分类：前缀匹配（父节点包含其全部子节点）
                where.append("(cat = ? OR cat LIKE ?)")
                params += [category, category + "/%"]
            else:
                # 兼容旧官方分类码
                where.append("code IN (SELECT code FROM catalog_categories WHERE category_code=?)")
                params.append(category)
        if only_new:
            where.append("rank_new IS NOT NULL")
        if only_discount:
            where.append("origin_price > 0 AND cur_price IS NOT NULL AND cur_price < origin_price")
        if only_doptimal:
            where.append("identity LIKE '%time_doptimal%'")
        if min_discount and int(min_discount) > 0:
            where.append("origin_price > 0 AND cur_price IS NOT NULL "
                         "AND (origin_price-cur_price)*100/origin_price >= ?")
            params.append(int(min_discount))
        # 排序定义：归一化为 (SQL 表达式, 方向)。NULL 用哨兵折叠成普通值，
        # 末尾统一以 code DESC 兜底，保证排序全序（keyset 分页的前提）。
        # 默认排序（overall）= 价格梯度：原价 ≥699（高档）→ 199~698（中档）→ <199（低档），
        # 同一梯度内按折扣从高到低（折扣力度大的在前）。
        # 分档边界：原价 < 199 为低档；199 ≤ 原价 < 699 为中档；≥ 699 为高档。
        # NULL 原价归入低档（与 <199 同组），保证排序全序。
        _disc_expr = ("CASE WHEN origin_price>0 AND cur_price IS NOT NULL "
                      "THEN (origin_price-cur_price)*1.0/origin_price ELSE -1 END")
        _tier_expr = ("CASE WHEN origin_price IS NULL OR origin_price < 199 THEN 0 "
                      "WHEN origin_price < 699 THEN 1 ELSE 2 END")
        keys = {
            "overall": [(_tier_expr, "DESC"), (_disc_expr, "DESC"), ("code", "DESC")],
            "newest": [("COALESCE(upstream_new_ts, -1)", "DESC"), ("code", "DESC")],
            "new": [("COALESCE(rank_new, 9223372036854775807)", "ASC"),
                    ("COALESCE(first_seen_ts, -1)", "DESC"), ("code", "DESC")],
            "priceAsc": [("COALESCE(cur_price, 1e18)", "ASC"), ("code", "DESC")],
            "priceDesc": [("COALESCE(cur_price, -1)", "DESC"), ("code", "DESC")],
            "discount": [(_disc_expr, "DESC"), ("code", "DESC")],
        }.get(sort, [(_tier_expr, "DESC"), (_disc_expr, "DESC"), ("code", "DESC")])
        order_sql = ", ".join("%s %s" % (expr, direction) for expr, direction in keys)
        key_select = ", ".join("%s AS __k%d" % (expr, i) for i, (expr, _) in enumerate(keys))

        page = max(1, int(page))
        page_size = min(max(1, int(page_size)), 100)

        # 先保存「仅筛选」条件快照：总数不受游标影响
        filter_where, filter_params = list(where), list(params)

        # keyset（游标）分页：以「上一页末位的排序键值」为起点，
        # 数据集在扫描期间新增/更新也不会导致重复或漏项（offset 分页做不到这一点）。
        cursor_vals = _decode_cursor(cursor) if cursor else None
        use_cursor = bool(cursor_vals) and len(cursor_vals) == len(keys)
        if use_cursor:
            terms, tparams = [], []
            for i, (expr, direction) in enumerate(keys):
                eqs = ["%s = ?" % keys[j][0] for j in range(i)]
                cmp_op = ">" if direction == "ASC" else "<"
                terms.append("(" + " AND ".join(eqs + ["%s %s ?" % (expr, cmp_op)]) + ")")
                tparams += list(cursor_vals[:i]) + [cursor_vals[i]]
            where.append("(" + " OR ".join(terms) + ")")
            params += tparams

        wsql = (" WHERE " + " AND ".join(where)) if where else ""
        twsql = (" WHERE " + " AND ".join(filter_where)) if filter_where else ""
        with self._mutex:
            total = self.conn.execute("SELECT COUNT(*) c FROM products" + twsql,
                                      filter_params).fetchone()["c"]
            base_select = """SELECT code, product_code, item_no, name, origin_price, cur_price,
                          hist_low_price, style_text,
                          main_pic, gender, season, sizes,
                          identity, limited_end, track_level,
                          rank_new, first_seen_ts, last_seen_ts, target_price, starred,
                          CASE WHEN origin_price>0 AND cur_price IS NOT NULL
                               THEN CAST(ROUND((origin_price-cur_price)/origin_price*100) AS INT)
                               END AS discount_pct,
                          -- 「已关注」= 正在持续监控（track_level='full'）。
                          -- 不能只查 watches：新关注逻辑下，不指定具体色码时不会写
                          -- watches 行（那种空行对推送没作用），只把 track_level 置 full。
                          -- 只查 watches 会导致「已加入监控但卡片不显示已关注」。
                          -- 反过来，只有色码提醒、商品本身没监控的情况也算关注（watches 有行）。
                          (CASE WHEN COALESCE(track_level,'catalog')='full' THEN 1 ELSE 0 END
                           OR EXISTS(SELECT 1 FROM watches w WHERE w.product_code=products.code
                                     AND w.enabled=1)) AS subscribed,
                          """ + key_select + """
                   FROM products"""
            if use_cursor:
                rows = self.conn.execute(
                    base_select + wsql + " ORDER BY " + order_sql + " LIMIT ?",
                    params + [page_size]).fetchall()
            else:
                rows = self.conn.execute(
                    base_select + wsql + " ORDER BY " + order_sql + " LIMIT ? OFFSET ?",
                    params + [page_size, (page - 1) * page_size]).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            for k in [x for x in list(d) if x.startswith("__k")]:
                d.pop(k)          # 排序键仅用于生成游标，不返回给前端
            for c in ("sizes", "identity"):
                try:
                    d[c] = json.loads(d.get(c) or "[]")
                except Exception:
                    d[c] = []
            d["is_new"] = d.get("rank_new") is not None
            # 卡片内包含的货号（官网一张卡可混多个货号）；>1 时前端提示
            d["item_nos"] = _item_nos_of(d.get("item_no"), d.get("style_text"))
            d.pop("style_text", None)      # 仅用于推导 item_nos，不返回给前端
            items.append(d)

        next_cursor = None
        if rows and len(rows) == page_size:
            last = rows[-1]
            next_cursor = _encode_cursor([last["__k%d" % i] for i in range(len(keys))])
        return {"items": items, "total": total, "page": page, "page_size": page_size,
                "next_cursor": next_cursor}

    def tiles_by_codes(self, codes: List[str]) -> List[dict]:
        """按 code 批量取商城卡片需要的字段（局部刷新用）。

        前端轮询发现数据变了，只对**当前屏幕上可见的**卡片调这个接口，
        避免整页 loadShop 导致图片重新请求和滚动跳位。
        """
        codes = [c for c in (codes or []) if c][:200]
        if not codes:
            return []
        marks = ",".join("?" * len(codes))
        with self._mutex:
            rows = self.conn.execute(
                """SELECT code, product_code, item_no, name, origin_price, cur_price,
                          hist_low_price, style_text, main_pic, gender, season, sizes,
                          identity, rank_new, last_seen_ts, target_price, gone_ts,
                          track_level, starred,
                          CASE WHEN origin_price>0 AND cur_price IS NOT NULL
                               THEN CAST(ROUND((origin_price-cur_price)/origin_price*100) AS INT)
                               END AS discount_pct,
                          (CASE WHEN COALESCE(track_level,'catalog')='full' THEN 1 ELSE 0 END
                           OR EXISTS(SELECT 1 FROM watches w WHERE w.product_code=products.code
                                     AND w.enabled=1)) AS subscribed
                   FROM products WHERE code IN (%s)""" % marks, codes).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            for c in ("sizes", "identity"):
                try:
                    d[c] = json.loads(d.get(c) or "[]")
                except Exception:
                    d[c] = []
            d["is_new"] = d.get("rank_new") is not None
            d["item_nos"] = _item_nos_of(d.get("item_no"), d.get("style_text"))
            d.pop("style_text", None)
            out.append(d)
        return out

    def price_changes_since(self, since_ts: int, limit: int = 120,
                            direction: Optional[str] = None,
                            hide_days: Optional[int] = None,
                            promo: Optional[str] = None) -> List[dict]:
        """变价信息：price_snapshots 只在价格变化时落点，用窗口函数取每个点的前价。

        注意：必须在 SQL 里过滤出「确有变化」的点再 LIMIT —— 扫描入库时每件商品
        都会写基线点，先 LIMIT 再过滤会被基线点挤满，真实变价永远取不到。
        已下架商品（gone_ts 有值 / 超过 hide_days 未出现）不出现在变价流里。

        promo 可按营销标签过滤：'sale'=超值精选，'hot'=限时特优（同样必须在
        SQL 里过滤，否则 LIMIT 会被其它商品占满）。
        """
        limit = max(1, min(int(limit or 0), 1000))
        dir_sql = ""
        if direction == "down":
            dir_sql = " AND new_price < old_price"
        elif direction == "up":
            dir_sql = " AND new_price > old_price"
        promo_sql = ""
        if promo == "sale":
            promo_sql = " AND identity LIKE '%concessional_rate%'"
        elif promo == "hot":
            promo_sql = " AND identity LIKE '%time_doptimal%'"
        # 下架过滤必须进 SQL：如果在 Python 侧事后过滤，LIMIT 会先被下架商品
        # 占满，真实变价被挤掉，信息流出现缺条。
        sale_sql = ""
        params: List = [since_ts]
        if hide_days:
            sale_sql = (" AND gone_ts IS NULL AND (last_seen_ts IS NULL "
                        "OR last_seen_ts >= ?)")
            params.append(int(time.time()) - hide_days * 86400)
        params.append(limit)
        sql = """
          SELECT * FROM (
            SELECT ps.code, ps.ts, ps.price AS new_price,
                   LAG(ps.price) OVER (PARTITION BY ps.code ORDER BY ps.ts) AS old_price,
                   p.name, p.item_no, p.main_pic, p.origin_price, p.cur_price, p.hist_low_price,
                   p.track_level, p.gender, p.gone_ts, p.last_seen_ts, p.style_text,
                   p.identity, p.limited_begin, p.limited_end
            FROM price_snapshots ps JOIN products p ON p.code = ps.code
            WHERE p.name IS NOT NULL AND p.name <> ''
          )
          WHERE ts >= ? AND old_price IS NOT NULL AND old_price <> new_price""" \
            + dir_sql + sale_sql + promo_sql + """
          ORDER BY ts DESC LIMIT ?"""
        with self._mutex:
            rows = [dict(r) for r in self.conn.execute(sql, params)]
        for r in rows:
            r["direction"] = "down" if r["new_price"] < r["old_price"] else "up"
            # 展示用实际货号（标题货号常与卡内 SKU 不符）
            r["item_nos"] = _item_nos_of(r.get("item_no"), r.pop("style_text", None))
            # 营销标签（超值精选 / 限时特优）：identity 是 JSON 数组字符串
            try:
                r["identity"] = json.loads(r.get("identity") or "[]")
            except Exception:
                r["identity"] = []
        return rows

    def new_arrivals(self, limit: int = 60, days: int = 30,
                     hide_days: Optional[int] = None) -> List[dict]:
        # SQLite 里 LIMIT 为负等于「不限」，会把整库返回；这里统一收敛到合法区间。
        limit = max(1, min(int(limit or 0), 500))
        days = max(1, int(days or 0))
        since = int(time.time()) - days * 86400
        where = ""
        params: List = [since]
        if hide_days:
            where = " AND gone_ts IS NULL AND (last_seen_ts IS NULL OR last_seen_ts >= ?)"
            params.append(int(time.time()) - hide_days * 86400)
        params.append(limit)
        with self._mutex:
            rows = [dict(r) for r in self.conn.execute(
                """SELECT code, product_code, item_no, name, origin_price, cur_price, hist_low_price,
                          main_pic, gender, season, rank_new, first_seen_ts,
                          upstream_new_ts, track_level, gone_ts
                   FROM products
                   WHERE (rank_new IS NOT NULL OR first_seen_ts >= ?)""" + where + """
                   ORDER BY rank_new IS NULL, rank_new ASC, first_seen_ts DESC, code DESC
                   LIMIT ?""", params)]
        for r in rows:
            r["is_new"] = True
        return rows

    # ---------- 分类 ----------
    def upsert_categories(self, nodes: List[dict]):
        now = int(time.time())
        with self._mutex:
            for n in nodes:
                self.conn.execute(
                    """INSERT INTO categories(code,name,parent_code,level,sort,updated_at)
                       VALUES(?,?,?,?,?,?)
                       ON CONFLICT(code) DO UPDATE SET name=excluded.name,
                         parent_code=excluded.parent_code, level=excluded.level,
                         sort=excluded.sort, updated_at=excluded.updated_at""",
                    (n.get("code"), n.get("name") or "", n.get("parent"),
                     n.get("level") or 1, n.get("sort") or 0, now))
            self.conn.commit()

    def list_categories(self) -> List[dict]:
        with self._mutex:
            return [dict(r) for r in self.conn.execute(
                "SELECT * FROM categories ORDER BY level, sort, code")]

    def prune_categories(self, touched_before: int, keep: List[str]) -> int:
        """删除「本轮同步未出现、且没有任何商品挂靠」的分类节点（官方已下线）。

        只应在分类同步**完整跑完**（未耗尽请求预算）时调用；keep 里的种子码永不删除。

        还要保护「仍有子节点挂在它下面」的父节点：否则父节点被删后，子节点
        的 parent_code 指向不存在的记录，前端按 parent 建树时整棵子树都不可见。
        """
        keep = list(keep or [])
        marks = ",".join("?" * len(keep)) if keep else "''"
        with self._mutex:
            cur = self.conn.execute(
                """DELETE FROM categories
                   WHERE updated_at < ?
                     AND code NOT IN (""" + marks + """)
                     AND NOT EXISTS (SELECT 1 FROM catalog_categories cc
                                     WHERE cc.category_code = categories.code)
                     AND NOT EXISTS (SELECT 1 FROM categories child
                                     WHERE child.parent_code = categories.code)""",
                [touched_before] + keep)
            n = cur.rowcount or 0
            self.conn.commit()
        return n

    def prune_events(self, keep_days: int = 90) -> int:
        """事件保留策略（默认 90 天）。

        按时间清理即可：补发窗口只有 48 小时（见 Collector._flush_backlog），
        远超窗口的未推送事件已经不可能再补发，留着只会占库。
        """
        cutoff = int(time.time()) - max(1, int(keep_days)) * 86400
        with self._mutex:
            cur = self.conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
            n = cur.rowcount or 0
            self.conn.commit()
        return n

    def prune_logs(self, keep_days: int = 30) -> int:
        """采集日志保留策略（默认 30 天）。"""
        cutoff = int(time.time()) - max(1, int(keep_days)) * 86400
        with self._mutex:
            cur = self.conn.execute("DELETE FROM collect_logs WHERE ts < ?", (cutoff,))
            n = cur.rowcount or 0
            self.conn.commit()
        return n

    def custom_category_counts(self) -> Dict[str, int]:
        """自定义分类每个节点的商品数（与商城列表一致：只统计 enabled=1）。"""
        with self._mutex:
            rows = self.conn.execute(
                "SELECT cat, COUNT(*) c FROM products "
                "WHERE enabled=1 AND cat IS NOT NULL AND cat<>'' GROUP BY cat").fetchall()
        leaf = {r["cat"]: r["c"] for r in rows}
        out: Dict[str, int] = {}
        for code, n in leaf.items():
            parts = code.split("/")
            for i in range(1, len(parts) + 1):
                p = "/".join(parts[:i])
                out[p] = out.get(p, 0) + n
        return out

    def category_counts(self) -> Dict[str, int]:
        with self._mutex:
            rows = self.conn.execute(
                "SELECT category_code, COUNT(*) c FROM catalog_categories GROUP BY category_code")
            return {r["category_code"]: r["c"] for r in rows}

    def set_item_categories(self, code: str, cat_codes: List[str]):
        with self._mutex:
            self.conn.execute("DELETE FROM catalog_categories WHERE code=?", (code,))
            self.conn.executemany(
                "INSERT OR IGNORE INTO catalog_categories(code,category_code) VALUES(?,?)",
                [(code, c) for c in cat_codes if c])
            self.conn.commit()

    def add_item_categories(self, code: str, cat_codes: List[str]):
        """给商品补分类码（跨分类扫描取并集，不删除已有挂靠）。"""
        with self._mutex:
            self.conn.executemany(
                "INSERT OR IGNORE INTO catalog_categories(code,category_code) VALUES(?,?)",
                [(code, c) for c in cat_codes if c])
            self.conn.commit()

    def top_level_codes(self) -> List[str]:
        """商品实际归属到的顶层分类（level=1）之外的候选：短码（非数字叶子码）。"""
        with self._mutex:
            rows = self.conn.execute(
                "SELECT DISTINCT category_code FROM catalog_categories").fetchall()
        return [r["category_code"] for r in rows if not r["category_code"].isdigit()]

    # ---------- 扫描日志 ----------
    def log_sweep(self, scope: str, pages: int, items: int, new_items: int,
                  price_changes: int, ok: int, message: str):
        with self._mutex:
            self.conn.execute(
                """INSERT INTO catalog_sweeps(ts,scope,pages,items,new_items,price_changes,ok,message)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (int(time.time()), scope, pages, items, new_items, price_changes, ok, message))
            self.conn.commit()

    def list_sweeps(self, limit: int = 10) -> List[dict]:
        with self._mutex:
            return [dict(r) for r in self.conn.execute(
                "SELECT * FROM catalog_sweeps ORDER BY id DESC LIMIT ?", (limit,))]

