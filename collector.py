# -*- coding: utf-8 -*-
"""采集与变更检测：真实接口取数 -> 入库 -> diff 产出事件 -> 通知"""
import json
import re
import threading
import time
from typing import Dict, List, Optional

from db import DB
from notifier import (KIND_META as _KIND_META, NotifyError,
                      batch_html, batch_summary, send)
from uq_client import (PAGE_SIZE_MAX, UQClient, UQError, UQNetworkError,
                       normalize_item)

IMG_BASE = "https://www.uniqlo.cn"

# 官方顶层分类种子（实测存在；其余顶层码从商品 cateSequence 里补）
# 婴幼儿/童装已按需求停止收录，不再作为分类种子。
CATEGORY_SEEDS = ["1111MEN", "1111WOMEN", "UNIQLOTOP", "ALL"]

# 商品库扫描范围：只扫 4 个顶层分类。实测 SALE（超值精选）是 UNIQLOTOP 的
# 子节点，其全部商品已被 UNIQLOTOP feed 覆盖（SALE - 4并集 = 0），故不再单列。
# 顺序影响同码商品的「首见优先」取值，ALL 放最前，顶层分类兜底。
CATALOG_SCOPES = ["ALL", "1111MEN", "1111WOMEN", "UNIQLOTOP"]

# full 商品连续采集失败多少次判定下架（30 分钟一轮 ≈ 4 小时，能滤掉网络抖动）
GONE_FAIL_THRESHOLD = 8

# 不再收录婴幼儿/童装。注意：ALL/UNIQLOTOP 聚合列表同样会带出童装，
# 所以不能只删扫描分类，还必须在入库前按性别与 cateSequence 过滤。
KIDS_GENDERS = ("童装", "婴幼儿", "女童", "男童")


def display_colors(skus: List[dict]) -> Dict[str, str]:
    """SKU -> 展示用颜色名。

    官网一张卡片（一个 productCode）里可能混着多个货号的颜色，例如 478954 的卡
    同时含 485825 的颜色，两边都有「灰色 / 黑色」。此时同名颜色必须能区分，否则
    矩阵会出现两行「黑色」、订阅也会串号。

    区分优先级：
      1. 同名颜色分属不同货号 → 「黑色（485825）」
      2. 同名颜色同货号但不同色号 → 「黑色（色号 97）」
      3. 否则就用颜色名

    矩阵、订阅、通知三处必须用同一套规则，否则「点击矩阵订阅」存下的颜色名
    在通知比对时永远匹配不上。
    """
    info: Dict[str, set] = {}
    for s in skus:
        c = s.get("color") or ""
        if not c:
            continue
        item_no = s.get("sub_code") or ""
        no = re.sub(r"\D", "", str(s.get("color_no") or "")).lstrip("0") or "0"
        info.setdefault(c, set()).add((item_no, no))

    out: Dict[str, str] = {}
    for s in skus:
        c = s.get("color") or ""
        item_no = s.get("sub_code") or ""
        no = re.sub(r"\D", "", str(s.get("color_no") or "")).lstrip("0") or "0"
        variants = info.get(c) or set()
        if c and len(variants) > 1:
            item_nos = {v[0] for v in variants if v[0]}
            if len(item_nos) > 1 and item_no:
                out[s["sku_id"]] = "%s（%s）" % (c, item_no)
            else:
                out[s["sku_id"]] = "%s（色号 %s）" % (c, no)
        else:
            out[s["sku_id"]] = c
    return out


def is_kids_item(it: dict) -> bool:
    """判断列表条目是否属于婴幼儿/童装（性别或官方分类命中）。

    入参可能是**官方原始条目**（gender4zhCN/sex4zhCN）或 **normalize 后的条目**
    （gender/sex_raw），两种都要认，否则某个调用路径会漏过滤童装。
    """
    g = "/".join(str(x) for x in (
        it.get("gender") or "",
        it.get("sex_raw") or "",
        it.get("gender4zhCN") or "",
        it.get("sex4zhCN") or "",
        it.get("sex") or "",
    ) if x)
    if any(k in g for k in KIDS_GENDERS):
        return True
    for c in (it.get("cate_sequence") or it.get("cateSequence") or []):
        cc = str((c or {}).get("cateCode") or "")
        if cc.startswith("1111KIDS") or cc.startswith("1111BABY"):
            return True
    return False


def item_category_codes(it: dict) -> List[str]:
    """列表条目的分类码（含按性别补的顶层分类）。

    官方很多新品的 cateSequence 只有 "ALL"，若只依赖它，分类导航里会漏掉这些商品；
    因此再按性别补 1111MEN / 1111WOMEN（男女同款两个都补）。

    **注意**：gender 现在是归一化展示值（男装/女装/男女同款），不能再靠
    「"男装" in g」判断——「男女同款」里既不含「男装」也不含「女装」，
    会让中性款从男女装分类里整批消失。这里改用 sex_raw（官网原始标注，
    如「女装/男女同款」）来判断该挂哪些分类。
    """
    codes = [c.get("cateCode") for c in (it.get("cate_sequence") or [])]
    g = it.get("sex_raw") or it.get("gender") or ""
    # 「全商品」是聚合根，任何商品都应挂上；否则只在男装/女装/UNIQLOTOP 出现的
    # 商品在「全商品」分类里会看不到。
    if "ALL" not in codes:
        codes.append("ALL")
    # 男女同款：原始标注里同时含男装和女装（如「男装/男女同款」只含男装，
    # 「女装/男女同款」只含女装），中性款要两个分类都挂上。
    unisex = "男女同款" in g
    if (unisex or "男装" in g) and "1111MEN" not in codes:
        codes.append("1111MEN")
    if (unisex or "女装" in g) and "1111WOMEN" not in codes:
        codes.append("1111WOMEN")
    # SALE 是 UNIQLOTOP 的子节点，不再作为独立分类种子；官方条目里仍可能带
    # SALE 码，这里保留原样（不主动删除），仅影响「超值精选」筛选的挂靠口径。
    return [c for c in codes if c]


def filter_kids_categories(nodes: Dict[str, dict]) -> Dict[str, dict]:
    """从官方分类树里剔除童装/婴幼儿节点及其子树（商品已停止收录）。"""
    kids = {c for c, n in nodes.items()
            if str(c).startswith(("1111KIDS", "1111BABY"))
            or "童装" in (n.get("name") or "")
            or "婴幼儿" in (n.get("name") or "")}
    changed = True
    while changed:
        changed = False
        for c, n in nodes.items():
            if c not in kids and n.get("parent") in kids:
                kids.add(c)
                changed = True
    return {c: n for c, n in nodes.items() if c not in kids}


def normalize_scopes(scope) -> List[str]:
    """把 "ALL+1111MEN" / ["ALL","1111MEN"] / None 规范成去重后的分类列表。"""
    if not scope:
        return list(CATALOG_SCOPES)
    parts = scope.replace(",", "+").split("+") if isinstance(scope, str) else list(scope)
    out: List[str] = []
    for p in parts:
        p = str(p).strip()
        if p and p not in out:
            out.append(p)
    return out or list(CATALOG_SCOPES)


class Collector:
    def __init__(self, db: DB, client: UQClient):
        self.db = db
        self.client = client
        # 同一商品可能被「定时采集」「手动刷新」「订阅后立即采集」同时触发：
        # 两次采集会读到同一份基线，产出重复事件和重复快照。按商品串行化。
        self._code_locks: Dict[str, threading.Lock] = {}
        self._code_locks_guard = threading.Lock()
        # 全量采集整体串行，避免两个 collect_all 互相插队做两倍请求。
        self._all_lock = threading.Lock()

    def _code_lock(self, code: str) -> threading.Lock:
        with self._code_locks_guard:
            lk = self._code_locks.get(code)
            if lk is None:
                lk = self._code_locks[code] = threading.Lock()
            return lk

    # ---------- 变更检测 ----------
    def _diff(self, product: dict, prev: Dict[str, dict], snap: dict, ts: int,
              threshold: int) -> List[dict]:
        events = []
        name = product.get("name") or snap.get("name") or product["code"]
        # 事件按「具体入口」记 product_code：订阅是按入口存的，记主入口会匹配不上
        disp = display_colors(snap["skus"])

        for s in snap["skus"]:
            sku_id = s["sku_id"]
            pc = s.get("product_code") or snap["product_code"]
            cur = s.get("express")
            if cur is None:
                continue
            old_row = prev.get(sku_id)
            old = old_row.get("express") if old_row else None
            label = " ".join(filter(None, [name, disp.get(sku_id) or "", s.get("size") or ""]))

            # 首次采集只建基线、不产生事件（否则每个 SKU 都会刷一条「低库存」）。
            if old is None:
                continue

            if old and old > 0 and cur == 0:
                events.append({"product_code": pc, "sku_id": sku_id, "kind": "OUT",
                               "title": "断货：%s" % label,
                               "detail": "库存 %s → 0" % old,
                               "old_val": str(old), "new_val": "0", "ts": ts})
            elif old == 0 and cur and cur > 0:
                events.append({"product_code": pc, "sku_id": sku_id, "kind": "IN",
                               "title": "补货：%s" % label,
                               "detail": "库存 0 → %s 件" % cur,
                               "old_val": "0", "new_val": str(cur), "ts": ts})
            elif cur and 0 < cur <= threshold and old != cur:
                events.append({"product_code": pc, "sku_id": sku_id, "kind": "LOW",
                               "title": "低库存：%s" % label,
                               "detail": "仅剩 %s 件" % cur,
                               "old_val": str(old), "new_val": str(cur), "ts": ts})
        return events

    # ---------- 价格 / 预期价 / 史低 ----------
    def _price_events(self, product: dict, new_price, ts: int):
        """返回 (events, state)。state 含最新 hist_low_price / target_hit / cur_price。

        「期望价格」是价格提醒的唯一开关，**关注本身不产生任何通知**：

        - 期望价为空（None）：价格提醒关闭。降价只记录进变更日志，不推送。
        - 期望价 = 0：任何降价都推（用户说「降了就告诉我」，不设门槛）。
        - 期望价 > 0：只有跌破该价才推（TARGET_HIT），未跌破只记录。
        - 涨价：永远只记录。
        - 史低：首次采集初始化；现价破史低 → 更新并标记「历史新低」附加到文案。
        """
        events = []
        old_price = product.get("cur_price")
        target = product.get("target_price")
        hit = int(product.get("target_hit") or 0)
        hist_low = product.get("hist_low_price")
        origin = product.get("origin_price")
        name = product.get("name") or product["code"]
        new_low = False

        if new_price is not None:
            if hist_low is None:
                hist_low = new_price                     # 初始化，不算新低
            elif new_price < hist_low:
                hist_low = new_price
                new_low = True

        state = {"hist_low_price": hist_low, "target_hit": hit,
                 "cur_price": new_price, "new_low": new_low}

        if old_price is None or new_price is None or new_price == old_price:
            return events, state

        d_last = round(old_price - new_price, 2)                     # 较上次监控
        d_official = (round((origin - new_price), 2)
                      if origin is not None else None)               # 官方较原价
        low_tag = " · 历史新低" if new_low else ""
        off_txt = (" · 官方较原价降 ¥%s" % d_official) if d_official is not None else ""

        if new_price < old_price:                                    # 降价
            if target is None:
                # 期望价为空 = 价格提醒关闭。事件仍写入变更日志，但 notify=False。
                drop_pct = (old_price - new_price) / old_price * 100 if old_price else 0
                events.append({
                    "product_code": product["product_code"], "sku_id": "",
                    "kind": "PRICE_DOWN", "notify": False,
                    "title": "降价（未设期望价）：%s" % name,
                    "detail": "¥%s → ¥%s（较上次监控降 ¥%s，%.1f%%%s）%s%s"
                              % (old_price, new_price, d_last, drop_pct,
                                 "，未设期望价故不推送",
                                 off_txt, low_tag),
                    "old_val": str(old_price), "new_val": str(new_price), "ts": ts})
            elif target == 0:
                # 期望价 0 = 任何降价都推（不设门槛）
                events.append({
                    "product_code": product["product_code"], "sku_id": "",
                    "kind": "PRICE_DOWN", "notify": True,
                    "title": "降价：%s" % name,
                    "detail": "¥%s → ¥%s（较上次监控降 ¥%s，%.1f%%）%s%s"
                              % (old_price, new_price, d_last,
                                 (old_price - new_price) / old_price * 100 if old_price else 0,
                                 off_txt, low_tag),
                    "old_val": str(old_price), "new_val": str(new_price), "ts": ts})
            elif new_price <= target:
                if not hit:
                    hit = 1
                    events.append({
                        "product_code": product["product_code"], "sku_id": "",
                        "kind": "TARGET_HIT", "notify": True,
                        "title": "已达到预期价：%s" % name,
                        "detail": "现价 ¥%s ≤ 预期 ¥%s（较上次监控降 ¥%s%s）%s"
                                  % (new_price, target, d_last, off_txt, low_tag),
                        "old_val": str(old_price), "new_val": str(new_price), "ts": ts})
                # 已推过达标，再次降价不重复推送
            else:
                if hit:
                    hit = 0                                          # 回升超过预期，复位
                events.append({
                    "product_code": product["product_code"], "sku_id": "",
                    "kind": "PRICE_DOWN", "notify": False,
                    "title": "降价（未达预期）：%s" % name,
                    "detail": "¥%s → ¥%s（较上次监控降 ¥%s%s，未达预期 ¥%s）"
                              % (old_price, new_price, d_last, off_txt, target),
                    "old_val": str(old_price), "new_val": str(new_price), "ts": ts})
        else:                                                        # 涨价：仅记录
            if hit and target is not None and new_price > target:
                hit = 0                                              # 涨回预期之上，复位
            events.append({
                "product_code": product["product_code"], "sku_id": "",
                "kind": "PRICE_UP", "notify": False,
                "title": "涨价：%s" % name,
                "detail": "¥%s → ¥%s（仅记录）" % (old_price, new_price),
                "old_val": str(old_price), "new_val": str(new_price), "ts": ts})

        state["target_hit"] = hit
        return events, state

    # ---------- 价格事件 -> 色码级文案 ----------
    def _apply_watch_labels(self, events: List[dict], snap: dict,
                            watches: List[dict]) -> List[dict]:
        """给商品级价格事件补上「用户关注的色码」信息。

        官网价格是商品级的（同一商品所有尺码同价），所以价格事件本身只有一个。
        但用户是按色码关注的，推送里应该说明「你关注的 黑色 M 降到了 ¥149」，
        而不是笼统地说「这个商品降价了」。

        规则：
        - 用户没有具体色码提醒 → 保持商品级文案。
        - 有具体色码提醒 → 把「当前仍在售」的关注色码写进文案；
          若关注的所有色码都已售罄，价格事件丢弃（不为买不到的尺码打扰）。

        **只处理价格事件**：库存事件（IN/OUT/LOW）必须原样保留 ——
        断货时该 SKU 库存正好是 0，若一起按「仍在售」过滤会把断货事件误删。
        """
        if not events:
            return events
        price_kinds = ("PRICE_DOWN", "TARGET_HIT", "PRICE_UP")
        price_events = [e for e in events if e.get("kind") in price_kinds]
        other_events = [e for e in events if e.get("kind") not in price_kinds]
        spec = [w for w in (watches or []) if w.get("size") or w.get("color")]
        if not spec or not price_events:
            return events
        skus = snap.get("skus") or []
        if not skus:
            return events
        disp = display_colors(skus)
        # 当前仍在售（库存 > 0）的 SKU
        alive = [s for s in skus if (s.get("express") or 0) > 0]
        matched: List[str] = []
        for w in spec:
            for s in alive:
                if self._watch_matches_sku(w, s, disp.get(s["sku_id"], s.get("color") or "")):
                    label = " ".join(filter(None, [
                        disp.get(s["sku_id"]) or s.get("color") or "", s.get("size") or ""]))
                    if label and label not in matched:
                        matched.append(label)
                    break
        if not matched:
            # 关注色码全售罄：价格事件不推，但库存事件照常保留
            return other_events
        tag = "、".join(matched[:4]) + (" 等" if len(matched) > 4 else "")
        for ev in price_events:
            ev["detail"] = (ev.get("detail") or "") + "｜关注中：%s" % tag
        return price_events + other_events

    # ---------- 是否通知 ----------
    def _display_color(self, product_code: str, sku: dict) -> str:
        """与前端矩阵一致：同色名多色号时补色号（display_colors 同规则）。"""
        skus = self.db.list_skus(product_code)
        return display_colors(skus).get(sku.get("sku_id"), sku.get("color") or "")

    @staticmethod
    def _watch_matches_sku(w: dict, sku: dict, disp: str) -> bool:
        """提醒规则是否命中这个 SKU。

        优先用官方色号/尺码号比对（权威）；旧订阅没有号时退回展示名比对，
        并兼容「黑色」与「黑色（485825）」两种历史写法。
        """
        if w.get("size_no") and sku.get("size_no"):
            if w["size_no"] != sku["size_no"]:
                return False
        elif w.get("size") and sku.get("size"):
            if w["size"] != sku["size"]:
                return False
        if w.get("color_no") and sku.get("color_no"):
            if w["color_no"] != sku["color_no"]:
                return False
        elif w.get("color"):
            raw = sku.get("color") or ""
            if w["color"] not in (disp, raw):
                return False
        return True

    def _monitored(self, product_code: str) -> bool:
        """该商品是否处于「关注」状态（= 正在持续采集）。

        注意：关注只决定「要不要每 30 分钟去采集」，**不决定是否推送**。
        推送必须由「期望价格」或「色码标记」明确触发。
        """
        p = self.db.get_product(product_code) if product_code else None
        return bool(p and p.get("track_level") == "full" and p.get("enabled")
                    and not p.get("gone_ts"))

    def _has_target(self, product_code: str) -> bool:
        """该商品是否设了期望价格（含 0 = 任何降价都推）。"""
        p = self.db.get_product(product_code) if product_code else None
        return bool(p and p.get("target_price") is not None)

    def _should_notify(self, ev: dict, watches: List[dict],
                       kinds: Optional[List[str]] = None) -> bool:
        """判断一条事件是否应推送。

        推送以「颜色 + 尺码」为单位：
        - 价格事件（PRICE_DOWN / TARGET_HIT）：商品级价格变动。只要用户「关注」了
          这个商品（track_level='full'）就推；若关注色码全部售罄，事件在
          _apply_watch_labels 里已被过滤。
        - 库存事件（IN / LOW）：必须命中具体色码提醒。
        - 断货（OUT）：**永不推送**，只写变更日志（买不到的信息噪音大）。
        - 下架事件（GONE）：商品级，关注了就推。
        """
        kind = ev.get("kind") or ""
        # 断货不推送：即使旧配置里还留着 OUT 也强制拦下
        if kind == "OUT":
            return False
        # 通知分类开关（设置页四组：价格 / 库存 / 在途 / 下架），默认全开
        if kinds is not None and kind not in kinds:
            return False
        pc = ev.get("product_code") or ""
        mine = [w for w in watches if w["product_code"] == pc]

        # 只记录不推送的标记（如未达降幅阈值、涨价）优先
        flag = ev.get("notify")
        if flag is not None and "notify" in ev and not flag:
            return False

        # 具体色码提醒：只用于库存事件
        spec = [w for w in mine if w.get("size") or w.get("color")]

        if kind in ("IN", "LOW"):
            # 库存提醒也必须依附于正在采集的商品：取消关注后提醒保留但休眠，
            # 否则「取消关注」后仍会收到库存推送，与界面语义不符。
            if not self._monitored(pc):
                return False
            if not spec:
                return False                      # 整商品关注不订库存，避免刷屏
            sku = self._find_sku(ev.get("sku_id"))
            if not sku:
                return False
            disp = self._display_color(pc, sku)
            qty = None
            if kind == "LOW":
                try:
                    qty = int(ev.get("new_val"))
                except (TypeError, ValueError):
                    qty = None
            for w in spec:
                if not self._watch_matches_sku(w, sku, disp):
                    continue
                # 每个订阅可以用更严格的低库存阈值
                if qty is not None and w.get("low_threshold") is not None \
                        and qty > int(w["low_threshold"]):
                    continue
                return True
            return False

        # ---------- 价格事件：必须有「期望价格」才推 ----------
        # 关注只负责采集，不产生通知。所以这里必须查 target_price。
        if kind in ("PRICE_DOWN", "TARGET_HIT", "PRICE_UP"):
            if not self._monitored(pc):
                return False                  # 没在采集，谈不上变化
            if not self._has_target(pc):
                return False                  # 期望价为空 = 价格提醒关闭
            # 严格交集：若用户还标了具体色码，要求至少一个标记的色码仍在售。
            # （价格是商品级的，但用户只关心自己能买到的那几个尺码。）
            if spec:
                skus = self.db.list_skus(pc)
                disp = display_colors(skus)
                latest = self.db.latest_stock(pc)
                alive = [s for s in skus
                         if ((latest.get(s["sku_id"]) or {}).get("express") or 0) > 0]
                # 标记的色码一个都没货 → 降价也买不到，不打扰
                if not any(
                        self._watch_matches_sku(w, s, disp.get(s["sku_id"], s.get("color") or ""))
                        for w in spec for s in alive):
                    return False
            return True

        # ---------- 下架：关注了就推（这是「数据状态」通知，不是价格/库存提醒） ----------
        if kind == "GONE":
            return self._monitored(pc)

        return False

    def _find_sku(self, sku_id: str) -> Optional[dict]:
        return self.db.get_sku(sku_id)

    # ---------- 统一推送 ----------
    def _settle(self, events: List[dict], ids: List[int],
                watches: List[dict], kinds: Optional[List[str]]) -> List[tuple]:
        """筛出应推送的事件，并把「本就不推」的直接标记为已处理。

        否则这些事件会永久停留在 notified=0 的补发队列里，
        每轮都要重新匹配一遍，且永远不会被 prune 清掉。

        「本就不推」会写 skip_reason，让界面能区分它和「真的发出去了」。
        """
        todo: List[tuple] = []
        skipped: List[tuple] = []
        for e, i in zip(events, ids):
            if self._should_notify(e, watches, kinds):
                todo.append((e, i))
            else:
                skipped.append((i, self._skip_reason(e, watches, kinds)))
        if skipped:
            for i, why in skipped:
                self.db.mark_notified([i], reason=why)
        return todo

    def _skip_reason(self, ev: dict, watches: List[dict],
                     kinds: Optional[List[str]] = None) -> str:
        """给「不推送」一个可读原因，方便用户在界面上看懂为什么没收到。"""
        kind = ev.get("kind") or ""
        if kind == "OUT":
            return "断货不推送（只在变更日志记录）"
        if kinds is not None and kind not in kinds:
            return "该类型通知已关闭"
        pc = ev.get("product_code") or ""
        mine = [w for w in (watches or []) if w["product_code"] == pc]
        if not self._monitored(pc):
            return "没有在监控这个商品"
        flag = ev.get("notify")
        if flag is not None and "notify" in ev and not flag:
            if kind == "PRICE_UP":
                return "涨价只记录"
            if kind == "PRICE_DOWN":
                # 降价但 notify=False 有两种可能：
                #   1) 根本没设期望价（价格提醒关闭）
                #   2) 设了期望价，但现价还没跌到（未达预期）
                # 以前一律返回「未设期望价」，设了目标价却未达标的商品
                # 会被误标成「价格提醒关闭」，看变更日志完全对不上。
                if not self._has_target(pc):
                    return "未设期望价（价格提醒关闭）"
                return "未达期望价"
            return "未达期望价"
        if kind in ("PRICE_DOWN", "TARGET_HIT"):
            if not self._has_target(pc):
                return "未设期望价（价格提醒关闭）"
            return "标记的色码都没货了"
        if kind in ("IN", "LOW"):
            if not mine:
                return "没有标记这个颜色/尺码"
            return "没命中标记的色码"
        return "不满足推送条件"

    NOTIFY_BATCH = 20        # 单条通知最多列 20 条事件（batch_summary/batch_html 同口径）

    def _deliver(self, cfg: dict, events: List[dict], ids: List[int],
                 html: Optional[str] = None) -> str:
        """把事件推出去，并按结果决定是否标记已推送。

        超过 NOTIFY_BATCH 条时分批发送：消息正文只列前 20 条，若把整批
        （补发最多 500 条）一次性标记已推送，用户永远看不到第 21 条之后的。
        逐批发送、逐批标记，任一批失败就停在那批，剩下的留给下一轮补发。
        """
        if not events:
            return ""
        ch = cfg.get("notify_channel", "ntfy")
        total = len(events)
        results = []
        for start in range(0, total, self.NOTIFY_BATCH):
            evs = events[start:start + self.NOTIFY_BATCH]
            batch_ids = ids[start:start + self.NOTIFY_BATCH]
            title = "优衣库监控 · %d 条更新" % total
            if start:
                title += "（%d/%d）" % (start // self.NOTIFY_BATCH + 1,
                                        (total + self.NOTIFY_BATCH - 1) // self.NOTIFY_BATCH)
            if ch == "pushplus":
                body = html if (html and total <= self.NOTIFY_BATCH) else batch_html(evs)
            else:
                body = batch_summary(evs)
            try:
                r = send(cfg, title, body)
            except NotifyError as e:
                results.append("通知未发送: %s（事件已保留）" % e)
                break
            except Exception as e:                  # noqa: BLE001
                results.append("通知失败: %s（事件已保留，稍后重试）" % e)
                break
            self.db.mark_delivered(batch_ids)   # 渠道返回成功 = 真的发到手机了
            results.append("通知: %s" % r)
        # 同批多发时只汇报最后一条渠道回执，避免日志刷屏
        return " | " + results[-1] if results else ""

    def _flush_backlog(self, cfg: dict, kinds: Optional[List[str]] = None,
                       max_age_hours: int = 48) -> str:
        """补发积压事件（免打扰期间、推送失败、通知曾未启用）。

        只补最近 max_age_hours 内的，避免配置好后一次性轰炸历史事件。
        不满足推送条件的事件直接标记为已处理：否则它们会一直占着
        补发队列的名额（limit 200），把后面真正该补发的事件挤出去。
        """
        since = int(time.time()) - max_age_hours * 3600
        rows = self.db.unnotified_events(since_ts=since, limit=500)
        if not rows:
            return ""
        todo, stale = [], []
        wcache: dict = {}
        for r in rows:
            pc = r.get("product_code") or ""
            if pc not in wcache:
                wcache[pc] = self.db.watches_for(pc)
            (todo if self._should_notify(r, wcache[pc], kinds) else stale).append(r)
        for r in stale:
            self.db.mark_notified([r["id"]],
                                  reason=self._skip_reason(r, wcache[r.get("product_code") or ""],
                                                           kinds))
        if not todo:
            return ""
        return self._deliver(cfg, todo, [r["id"] for r in todo])

    def flush_backlog(self, max_age_hours: int = 48) -> str:
        """供调度器调用：补发积压事件（自动读取当前设置）。"""
        cfg = self.db.all_settings()
        msg = self._flush_backlog(cfg, cfg.get("notify_kinds"), max_age_hours)
        if msg:
            self.db.add_log(1, "补发通知%s" % msg)
        return msg

    # ---------- PushPlus 图文 HTML ----------
    def _rich_html(self, product: dict, events: List[dict], snap: dict) -> str:
        """生成 PushPlus HTML 模板通知：商品图 + 价格 + 事件明细。"""
        snap = snap or {}
        name = snap.get("name") or product.get("name") or product["code"]
        cur = snap.get("min_price") or product.get("cur_price")
        origin = snap.get("origin_price") or product.get("origin_price")
        hist = product.get("hist_low_price")
        pic = product.get("main_pic") or ""
        pic_url = (IMG_BASE + pic) if pic else ""
        # 升级到高清
        pic_url = re.sub(r"/(first|sku)/\d+/", r"/\1/1000/", pic_url)

        rows_html = ""
        for e in events:
            label, color = _KIND_META.get(e["kind"], (e["kind"], "#444"))
            rows_html += '<tr><td style="padding:5px 10px;color:%s;font-weight:600">%s</td>' % (color, label)
            rows_html += '<td style="padding:5px 10px">%s<br><span style="color:#888;font-size:12px">%s</span></td></tr>' % (
                e.get("title", ""), e.get("detail", ""))

        price_html = "¥%s" % cur if cur else "-"
        if origin and cur and origin != cur:
            price_html += ' <span style="text-decoration:line-through;color:#999">¥%s</span>' % origin
            price_html += ' <span style="color:#d0021b;font-weight:600">已降 ¥%s</span>' % round(origin - cur, 2)
        if hist and hist == cur:
            price_html += ' <span style="color:#1a7f37;font-weight:600">历史新低</span>'

        html = '<div style="font-family:sans-serif;max-width:600px">'
        if pic_url:
            html += '<img src="%s" style="width:200px;border-radius:8px;margin-bottom:12px">' % pic_url
        html += '<h3 style="margin:0 0 4px">%s</h3>' % name
        html += '<p style="color:#666;margin:0 0 10px">编号 %s · 现价 <b>%s</b>' % (product["code"], price_html)
        if hist:
            html += ' · 史低 ¥%s' % hist
        html += '</p>'
        html += '<table style="border-collapse:collapse;width:100%%;border:1px solid #eee;border-radius:6px">'
        html += rows_html
        html += '</table>'
        html += '<p style="color:#999;font-size:12px;margin-top:10px">%s · 优衣库尺码库存监控</p>' % \
                time.strftime("%m-%d %H:%M")
        html += '</div>'
        return html

    # ---------- 单个商品 ----------
    def collect_product(self, code: str, force: bool = False) -> dict:
        with self._code_lock(code):
            return self._collect_product(code, force)

    def _collect_product(self, code: str, force: bool = False) -> dict:
        p = self.db.get_product(code)
        if not p:
            return {"ok": False, "message": "商品不存在: %s" % code}
        if p.get("gone_ts") and not force:
            # 已判定下架的商品不再每轮无效请求；重新上架由商品库扫描自动恢复
            return {"ok": False, "message":
                    "%s 已被判定下架（最后在售 %s），已暂停自动采集；"
                    "重新上架后自动恢复（可手动强制刷新一次验证）" % (
                        code, time.strftime("%Y-%m-%d", time.localtime(
                            p.get("last_seen_ts") or p.get("gone_ts"))))}
        cfg = self.db.all_settings()
        threshold = int(cfg.get("low_threshold") or 2)
        kinds = cfg.get("notify_kinds")
        # 事件生成用「本商品订阅里最宽的阈值」：这样每个订阅再按自己的阈值
        # 二次筛选（_should_notify）时，更严格的订阅不会因为事件没生成而漏掉。
        pc0 = p.get("product_code") or code
        for w in self.db.watches_for(pc0):
            if w.get("low_threshold"):
                threshold = max(threshold, int(w["low_threshold"]))

        # 每个入口是独立商品：只采集它自己的 productCode。
        pc = p.get("product_code") or code
        try:
            snap = self.client.snapshot(pc)
        except UQNetworkError as e:
            # 网络层故障（断网/DNS 失败/超时）与商品本身无关：
            # 绝不能累计失败次数，否则断网一段时间就会把所有关注商品
            # 误判成「已下架」并停止采集。只记日志，下轮自然重试。
            msg = "%s 网络异常，跳过本轮（不判定下架）: %s" % (code, e)
            self.db.add_log(0, msg)
            return {"ok": False, "message": msg, "network_error": True,
                    "gone": False}
        except UQError as e:
            # 详情接口对已下架商品会持续报错（PD_PRODUCT_03/无 SKU）。
            # 连续失败达到阈值才判下架，避免偶发网络抖动误杀。
            fails = self.db.bump_collect_fail(code)
            gone_rows = []
            if fails >= GONE_FAIL_THRESHOLD:
                gone_rows = self.db.mark_gone_failed(GONE_FAIL_THRESHOLD, code=code)
            msg = "%s 采集失败(%d/%d): %s" % (code, fails, GONE_FAIL_THRESHOLD, e)
            if gone_rows:
                # 订阅商品的「下架」必须在这里发事件：full 商品不参与扫描式
                # 下架判定，错过这里就永远不会通知用户。
                pairs = self._gone_events(gone_rows, int(time.time()),
                                          GONE_FAIL_THRESHOLD,
                                          reason="连续 %d 次采集失败" % fails)
                pend = self._settle([ev for ev, _ in pairs],
                                    [i for _, i in pairs],
                                    self.db.watches_for(pc0), kinds)
                msg += "；已判定下架"
                if pend:
                    msg += self._deliver(cfg, [e for e, _ in pend],
                                         [i for _, i in pend])
                else:
                    msg += "（通知类型已关闭）"
            self.db.add_log(0, msg)
            return {"ok": False, "message": msg, "gone": bool(gone_rows)}
        self.db.reset_collect_fail(code)

        prev = self.db.latest_stock(pc)
        ts = int(time.time())

        self.db.upsert_skus(pc, [
            {"sku_id": s["sku_id"], "size": s.get("size"), "size_no": s.get("size_no"),
             "color": s.get("color"), "color_no": s.get("color_no"),
             "sub_code": s.get("sub_code"), "price": s.get("price")}
            for s in snap["skus"]
        ])
        self.db.add_snapshots(ts, [
            {"sku_id": s["sku_id"], "express": s.get("express"), "bpl": s.get("bpl"),
             "dc": s.get("dc"), "transit": s.get("transit")}
            for s in snap["skus"]
        ])

        events = self._diff(p, prev, snap, ts, threshold)
        price_events, state = self._price_events(p, snap.get("min_price"), ts)
        events += price_events

        # 价格快照：无记录时补基线，此后仅在价格变化时记录
        new_price = state["cur_price"]
        if new_price is not None:
            if not self.db.price_series(code, 1) or p.get("cur_price") is None \
                    or new_price != p.get("cur_price"):
                self.db.add_price_snapshot(code, ts, new_price)

        # 限时特优时段（走势图标注用；列表价里的 timeLimited* 也在扫描时记录）
        if p.get("limited_begin"):
            self.db.record_promo(code, p["limited_begin"], p.get("limited_end"), ts)

        # 老商品补主图/色图（仅一次）：图片字段只在搜索接口返回。
        # 注意同货号可能对应多个入口，必须按 productCode 精确取，不能只取第一条。
        main_pic = p.get("main_pic")
        color_pics = p.get("color_pics")
        if not main_pic or not color_pics:
            try:
                items = self.client.search(p.get("item_no") or code, page_size=20)
                hit = next((x for x in items
                            if (x.get("productCode") or "") == pc), None)
                if hit:
                    if not main_pic:
                        main_pic = hit.get("mainPic") or None
                    if not color_pics:
                        cp = hit.get("colorPic") or []
                        color_pics = json.dumps(cp, ensure_ascii=False) if cp else None
            except UQError:
                pass

        self.db.upsert_product({
            "code": code, "product_code": p["product_code"],
            "item_no": p.get("item_no"),
            "name": snap.get("name") or p.get("name"),
            "origin_price": snap.get("origin_price")
                if snap.get("origin_price") is not None else p.get("origin_price"),
            "cur_price": state["cur_price"]
                if state["cur_price"] is not None else p.get("cur_price"),
            "limited_begin": p.get("limited_begin"), "limited_end": p.get("limited_end"),
            "target_price": p.get("target_price"),
            "hist_low_price": state["hist_low_price"],
            "target_hit": state["target_hit"],
            "main_pic": main_pic,
            "color_pics": color_pics,
        })
        # 采集成功也算「见到了」：否则只靠 30 分钟采集维持的 full 商品，
        # 若一直没被全站扫描命中，3 天后会被 mark_gone 误判下架并停止采集。
        self.db.touch_last_seen([code], ts)

        # 价格事件补上「用户关注的色码」：价格是商品级的，但推送要按色码说明。
        watches = self.db.watches_for(pc)
        events = self._apply_watch_labels(events, snap, watches)

        # 事件落库后再推送：推送结果决定 notified 标记，失败的留给下一轮补发。
        ids = self.db.add_events(events)
        pending = self._settle(events, ids, watches, kinds)
        notified_msg = ""
        if pending:
            html = None
            if cfg.get("notify_channel") == "pushplus":
                html = self._rich_html(p, [e for e, _ in pending], snap)
            notified_msg = self._deliver(cfg, [e for e, _ in pending],
                                         [i for _, i in pending], html=html)

        msg = "%s 完成：%d SKU，%d 条事件%s" % (
            code, len(snap["skus"]), len(events), notified_msg)
        self.db.add_log(1, msg)
        return {"ok": True, "message": msg, "events": len(events),
                "skus": len(snap["skus"])}

    # ---------- 全部 ----------
    def collect_all(self) -> dict:
        """全量监控商品（订阅/手动添加，track_level='full'）的库存+价格采集。

        已判定下架（gone_ts）的商品跳过：详情接口对不存在/下架商品会返回
        PD_PRODUCT_03，持续请求只会刷失败日志（实测确认）。
        """
        with self._all_lock:
            return self._collect_all()

    def _collect_all(self) -> dict:
        products = [p for p in self.db.list_products(track_level="full")
                    if p.get("enabled") and not p.get("gone_ts")]
        ok = fail = 0
        total_events = 0
        msgs = []
        for p in products:
            r = self.collect_product(p["code"])
            if r.get("ok"):
                ok += 1
                total_events += r.get("events", 0)
            else:
                fail += 1
            msgs.append(r.get("message", ""))
        summary = "采集完成：成功 %d / 失败 %d / 事件 %d" % (ok, fail, total_events)
        self.db.add_log(1 if fail == 0 else 0, summary)
        return {"ok": fail == 0, "summary": summary, "ok_count": ok,
                "fail_count": fail, "events": total_events, "details": msgs}

    # ================= 商品库扫描（商城）=================

    def sweep_catalog(self, scope=None, max_pages: int = 200) -> dict:
        """按官方分类翻页扫描商品库（默认多分类并集）：入库价格/图片/分类 + 变价检测。

        价格事件只由 collect_product（详情接口）产出：扫描路径对订阅商品
        一律不覆盖现价（避免两个来源的价差制造假事件），因此这里不会有价格事件。
        所有商品的变价都只落 price_snapshots，由「变价信息」页派生展示。

        scope 支持 "ALL+1111MEN" 或 ["ALL", "1111MEN"]；多分类共用同一份 seen 集合，
        下架判定只在所有分类都完整扫完时执行，避免把只在某个分类上架的商品误判下架。
        """
        scopes = normalize_scopes(scope)
        scope_label = "+".join(scopes)
        cfg = self.db.all_settings()
        ts = int(time.time())
        rank = 0
        pages = total = new_items = price_changes = dups = excluded_kids = 0
        seen_set = set()
        pending: List[tuple] = []

        # 断点续扫：多分类各记各的页；兼容旧的 {scope, page, ts} 格式
        resume = self.db.get_setting("sweep_resume") or {}
        resume_scopes: dict = {}
        if isinstance(resume, dict):
            if isinstance(resume.get("scopes"), dict):
                resume_scopes = resume["scopes"]
            elif resume.get("scope") and resume.get("page"):
                resume_scopes = {resume["scope"]: {"page": resume["page"],
                                                   "ts": resume.get("ts") or 0}}
        resume_next: dict = {}
        scope_stats: List[dict] = []

        for sc in scopes:
            st = resume_scopes.get(sc) or {}
            age = ts - int(st.get("ts") or 0)
            rp = int(st.get("page") or 0)
            start_page = rp if 1 < rp <= max_pages and 0 <= age <= 12 * 3600 else 1
            page = start_page
            sc_pages = sc_total = sc_dups = 0
            reached_end = False
            err = ""
            try:
                while page <= max_pages:
                    r = self.client.browse(category_code=sc, page=page,
                                           page_size=PAGE_SIZE_MAX, rank="overall")
                    items = r.get("items") or []
                    if not items:
                        reached_end = True
                        break
                    for it in items:
                        norm = normalize_item(it)
                        item_no = norm.get("code")           # 6 位货号（展示用）
                        code = norm.get("product_code") or item_no   # 身份 = 入口
                        if not code:
                            continue
                        if is_kids_item(norm):
                            # 聚合分类（ALL/UNIQLOTOP）里也会带出童装，入口统一丢弃
                            excluded_kids += 1
                            continue
                        cate_codes = item_category_codes(norm)
                        if code in seen_set:
                            # 同一入口会在多个分类重复出现（不同聚合/价格/分类码），
                            # 以本轮首见（官方排序靠前）为准，避免重复写入互相覆盖；
                            # 但分类码取并集，避免首见分类缺 leaf 时分类导航漏商品。
                            dups += 1
                            sc_dups += 1
                            if cate_codes:
                                self.db.add_item_categories(code, cate_codes)
                            continue
                        seen_set.add(code)
                        res = self.db.upsert_catalog_item(norm, rank_overall=rank, ts=ts)
                        rank += 1
                        total += 1
                        sc_total += 1
                        if cate_codes:
                            self.db.set_item_categories(code, cate_codes)
                        if norm.get("limited_begin"):
                            self.db.record_promo(code, norm["limited_begin"],
                                                 norm.get("limited_end"), ts)
                        if res.get("inserted"):
                            new_items += 1
                            if norm.get("min_price") is not None:
                                self.db.add_price_snapshot(code, ts, norm["min_price"])
                        elif res.get("price_changed"):
                            # 变价必须落快照，「变价信息」页靠 price_snapshots 派生。
                            # 之前只在「订阅商品」分支里处理，导致 1712 件里只有
                            # 3 件订阅商品的变价能被记录，全站变价流基本是空的。
                            if res.get("new_price") is not None:
                                self.db.add_price_snapshot(code, ts, res["new_price"])
                            price_changes += 1
                    sc_pages += 1
                    pages += 1
                    ps = r.get("product_sum") or 0
                    # 实测上游偶发忽略 pageSize：某些分类第一页直接返回整类（如 1545 条）。
                    # len(items) >= product_sum 说明本页已覆盖整类，立即结束，避免重复翻页。
                    if ps and (page * PAGE_SIZE_MAX >= ps or len(items) >= ps):
                        reached_end = True
                        break
                    page += 1
            except UQError as e:
                err = str(e)

            if not (reached_end and not err):
                # 中断页可能已超过 max_pages，别记成非法页码
                resume_next[sc] = {"page": min(page, max_pages), "ts": ts}
            scope_stats.append({
                "scope": sc, "pages": sc_pages, "items": sc_total, "dups": sc_dups,
                "start_page": start_page, "reached_end": reached_end, "error": err})

        # 断点记录：只保留本轮没扫完的分类；全部扫完则清空
        self.db.set_setting("sweep_resume",
                            {"scopes": resume_next, "ts": ts} if resume_next else {})

        # ---- 下架判定：只有所有分类都完整扫完才做（半途中断会误杀）----
        complete = bool(scope_stats) and all(
            s["reached_end"] and not s["error"] for s in scope_stats)
        gone_cnt = 0
        if complete:
            gone_cnt, gone_pending = self.handle_gone(int(cfg.get("catalog_hide_days") or 3), ts)
            pending += gone_pending

        notified = ""
        if pending:
            notified = self._deliver(cfg, [e for e, _ in pending],
                                     [i for _, i in pending])

        # ---- 史低自愈：史低不得高于价格历史最低点（只降不升）----
        fixed_low = self.db.align_hist_low() if complete else 0

        errors = [s for s in scope_stats if s["error"]]
        resumed = [s for s in scope_stats if s["start_page"] > 1]
        msg = "商品库扫描(%s)：%d 分类 / %d 页 / %d 件 / 新增 %d / 变价 %d / 下架 %d%s%s%s%s%s%s" % (
            scope_label, len(scopes), pages, total, new_items, price_changes, gone_cnt,
            (" / 排除童装婴幼儿 %d" % excluded_kids) if excluded_kids else "",
            (" / 续扫: %s" % ",".join("%s@%d" % (s["scope"], s["start_page"])
                                      for s in resumed)) if resumed else "",
            (" / 史低修正 %d" % fixed_low) if fixed_low else "",
            (" / 重复条目 %d 已跳过" % dups) if dups else "", notified,
            (" | 中断: " + "; ".join("%s: %s" % (s["scope"], s["error"])
                                     for s in errors)) if errors else "")
        self.db.log_sweep(scope_label, pages, total, new_items, price_changes,
                          0 if errors else 1, msg)
        self.db.add_log(0 if errors else 1, msg)
        return {"ok": not errors, "scope": scope_label, "scopes": scope_stats,
                "pages": pages, "items": total, "new_items": new_items,
                "price_changes": price_changes, "gone": gone_cnt,
                "excluded_kids": excluded_kids, "message": msg,
                "error": "; ".join(s["error"] for s in errors)}

    def _gone_events(self, rows: List[dict], ts: int, hide_days: int,
                     reason: str = "") -> List[tuple]:
        """为下架商品生成 GONE 事件并落库，返回 [(event, id)]。"""
        out: List[tuple] = []
        for g in rows:
            if g.get("track_level") != "full":
                continue
            last = time.strftime("%Y-%m-%d", time.localtime(g.get("last_seen_ts") or ts))
            detail = ("%s（最后在售 %s，现价 ¥%s），已暂停自动采集；重新上架后自动恢复"
                      % (reason or "连续 %d 天未在官网分类列表中出现" % hide_days,
                         last, g.get("cur_price")))
            ev = {
                "product_code": g.get("product_code"), "sku_id": None,
                "kind": "GONE", "notify": True, "ts": ts,
                "title": "已下架：%s" % (g.get("name") or g.get("code")),
                "detail": detail, "old_val": None, "new_val": None}
            out.append((ev, self.db.add_event(ev)))
        return out

    def handle_gone(self, hide_days: int, ts: int):
        """扫描式下架判定（仅 catalog 商品）：连续 N 天未在扫描结果中出现。

        full 商品不在此判定，它们的下架由 collect_product 按采集失败次数决定。
        返回 (下架数量, 待通知条目)。
        """
        rows = list(self.db.mark_gone(hide_days))
        return len(rows), self._gone_events(rows, ts, hide_days)

    def sweep_new_arrivals(self, max_pages: int = 12) -> dict:
        """官方「新作商品」榜单（identity=new_product + rank=newest）-> rank_new 排序位次。"""
        rank = 0
        page = 1
        total = 0
        excluded_kids = 0
        seen = set()
        ranks: Dict[str, int] = {}
        try:
            while page <= max_pages:
                r = self.client.browse(rank="newest", identity=["new_product"],
                                       page=page, page_size=PAGE_SIZE_MAX)
                items = r.get("items") or []
                if not items:
                    break
                for it in items:
                    norm = normalize_item(it)
                    item_no = norm.get("code")
                    code = norm.get("product_code") or item_no
                    if not code or code in seen:
                        continue
                    seen.add(code)
                    if is_kids_item(norm):
                        excluded_kids += 1
                        continue
                    # 旁路榜单：已存在的商品只补排名、不改价格，避免交叉榜单把史低带偏
                    res = self.db.upsert_catalog_item(norm, ts=int(time.time()),
                                                      update_price=False)
                    cate_codes = item_category_codes(norm)
                    if cate_codes:
                        if res.get("inserted"):
                            self.db.set_item_categories(code, cate_codes)
                        else:
                            self.db.add_item_categories(code, cate_codes)
                    if res.get("inserted") and norm.get("min_price") is not None:
                        self.db.add_price_snapshot(code, int(time.time()), norm["min_price"])
                    ranks[code] = rank
                    rank += 1
                    total += 1
                # 本页不足一页 / 已翻完 productSum 就结束（不能拿「累计已处理条数」
                # 跟 productSum 比，那样第一页永远不够，会白翻到 max_pages）
                ps = r.get("product_sum") or 0
                if len(items) < PAGE_SIZE_MAX or (ps and page * PAGE_SIZE_MAX >= ps):
                    break
                page += 1
        except UQError as e:
            # 中途失败不覆盖已有排名：半截榜单会把整批商品的「新品」标记清掉。
            self.db.add_log(0, "新品榜扫描失败: %s" % e)
            return {"ok": False, "items": total, "message": str(e)}
        # 完整抓完后整体替换：掉出榜单的商品必须清掉旧排名，否则会永远挂着
        # 过期名次和「新品」标签，还会出现多个商品共用同一名次。
        self.db.replace_rank_new(ranks)
        msg = "新品榜扫描：%d 件%s" % (
            total, ("（排除童装婴幼儿 %d）" % excluded_kids) if excluded_kids else "")
        self.db.add_log(1, msg)
        return {"ok": True, "items": total, "excluded_kids": excluded_kids, "message": msg}

    def sync_categories(self, budget: int = 80) -> dict:
        """抓官方分类树（withSideBar 的「品类」facet）-> categories 表。

        一次请求某顶层分类即返回其整棵子树（含中文名/层级），故请求量≈顶层分类数。
        """
        seeds = list(dict.fromkeys(CATEGORY_SEEDS + self.db.top_level_codes()))
        nodes: Dict[str, dict] = {}
        used = 0
        errors = 0
        start = int(time.time())
        for code in seeds:
            if used >= budget:
                break
            try:
                tree = self.client.category_tree(code)
                used += 1
            except UQError:
                errors += 1
                continue
            for n in tree:
                cur = nodes.get(n["code"])
                if cur is None or n["level"] < cur["level"]:
                    nodes[n["code"]] = n
        nodes = filter_kids_categories(nodes)
        if nodes:
            self.db.upsert_categories(list(nodes.values()))
        # 二次展开：level<=2 且没有子节点的（可能是没被父树覆盖的顶层）
        have_children = {n["parent"] for n in nodes.values() if n.get("parent")}
        todo = [c for c, n in nodes.items()
                if n["level"] <= 2 and c not in have_children and c not in seeds]
        for code in todo:
            if used >= budget:
                break
            try:
                tree = self.client.category_tree(code)
                used += 1
            except UQError:
                errors += 1
                continue
            for n in tree:
                cur = nodes.get(n["code"])
                if cur is None or n["level"] < cur["level"]:
                    nodes[n["code"]] = n
            nodes = filter_kids_categories(nodes)
            self.db.upsert_categories(list(nodes.values()))
        # 同步完整（未耗尽预算、且本轮没有请求失败）时，清理官方已下线、
        # 且没有任何商品挂靠的分类节点。留 1 天宽限：某轮覆盖不全时下轮还能救回来。
        pruned = 0
        if nodes and used < budget and errors == 0:
            pruned = self.db.prune_categories(touched_before=start - 86400,
                                              keep=CATEGORY_SEEDS)
        msg = "分类同步：%d 个节点（%d 次请求，%d 次失败）%s" % (
            len(nodes), used, errors, ("，清理陈旧 %d 个" % pruned) if pruned else "")
        self.db.add_log(1 if nodes else 0, msg)
        return {"ok": bool(nodes), "nodes": len(nodes), "requests": used,
                "pruned": pruned, "message": msg}

