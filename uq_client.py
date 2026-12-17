# -*- coding: utf-8 -*-
"""
优衣库（中国区）接口客户端

三跳取数：
  1) 搜索        POST /p/hmall-sc-service/search/searchWithDescriptionAndConditions/zh_CN
  2) H5 详情     GET  /h/product/i/product/spu/h5/query/{productCode}/zh_CN
  3) 尺码库存    POST /h/stock/stock/query/zh_CN

商城浏览（4）：
  4) 分类列表    POST /p/hmall-sc-service/search/searchWithCategoryCodeAndConditions/zh_CN
     - categoryCode 与官网 /c/<slug>.html 的 slug 一致（2026-09-21 实测：3msweat/utyinhua_m/4310011315 均可）
     - pageSize 服务端硬顶 25 条/页；withSideBar="Y" 时 resp[0] 为筛选面（含「品类」树）
     - rank: overall / newest / new / priceAsc / priceDesc / sales
     - identity: new_product(新作商品) / time_doptimal(限时特优) / concessional_rate(超值精选)
                 / revision(修改裤长) / pickUp(支持门店自提)

约束：只走真实接口。任何一步失败即抛 UQError，绝不返回构造/兜底数据。
"""
import re
import time
import threading

import httpx

# styleText 形如 "486980/32深米色"：商品页会把同款的不同商品码聚合展示，
# 此时 style 字段会退化成 "任意色"，只有 styleText 保留了真实颜色。
STYLE_RE = re.compile(r"^(\d{6})/(\d{2,3})(.*)$")

GW_PC = "https://d.uniqlo.cn/p"
GW_H5 = "https://d.uniqlo.cn/h"

LIST_PATH = "/hmall-sc-service/search/searchWithCategoryCodeAndConditions/zh_CN"
SEARCH_PATH = "/hmall-sc-service/search/searchWithDescriptionAndConditions/zh_CN"

PAGE_SIZE_MAX = 25          # 服务端硬顶（实测请求 30/50/100 均只返回 25）

UA_PC = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
         "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
UA_H5 = ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 "
         "(KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1")

HDR_PC = {"User-Agent": UA_PC, "Content-Type": "application/json",
          "Referer": "https://www.uniqlo.cn/", "authorization": ""}
HDR_H5 = {"User-Agent": UA_H5, "Content-Type": "application/json",
          "Referer": "https://h.uniqlo.cn/", "authorization": ""}


class UQError(Exception):
    """接口调用失败或返回结构异常。"""


class UQNetworkError(UQError):
    """网络层故障（DNS 解析失败、连接超时、断网）。

    与「商品不存在」必须区分开：网络问题不代表商品下架，
    否则断网时会把所有关注商品误判成已下架并停止采集。
    """


def _list_body(category_code: str = "ALL", page: int = 1, page_size: int = PAGE_SIZE_MAX,
               rank: str = "overall", with_side_bar: str = "N", sex=None, identity=None,
               price_low: float = 0, price_high: float = 0,
               keyword: str = "", search_flag: bool = False) -> dict:
    """分类列表 / 关键词搜索共用请求体。categoryCode 用官网 slug（如 3msweat）。"""
    return {
        "url": "/search" if search_flag else "/c/%s.html" % category_code,
        "pageInfo": {"page": page, "pageSize": page_size, "withSideBar": with_side_bar},
        "belongTo": "pc", "rank": rank,
        "priceRange": {"low": price_low, "high": price_high},
        "color": [], "size": [], "season": [], "material": [], "sex": sex or [],
        "categoryFilter": {}, "identity": identity or [],
        "insiteDescription": str(keyword),
        "exist": [], "categoryCode": category_code, "searchFlag": search_flag,
    }


def _search_body(keyword: str, page: int, page_size: int) -> dict:
    return _list_body(keyword=keyword, page=page, page_size=page_size, search_flag=True)


def _parse_list(d: dict) -> dict:
    """解析列表响应：resp[0]=facets, resp[1]=商品数组, resp[2]=分页元信息。"""
    resp = d.get("resp") or []
    items = resp[1] if len(resp) > 1 and isinstance(resp[1], list) else []
    meta = resp[2] if len(resp) > 2 and isinstance(resp[2], dict) else {}
    facets = resp[0] if resp and isinstance(resp[0], list) else []
    return {
        "items": items,
        "product_sum": meta.get("productSum") or 0,
        "page_size": meta.get("pageSize") or 0,
        "facets": facets,
    }


def normalize_gender(it: dict) -> str:
    """列表条目 -> 统一性别标注（**保留男女同款的基准性别**）。

    官网有两个字段：
      gender4zhCN = 主性别（只有「男装」或「女装」，丢掉了同款信息）
      sex4zhCN    = 完整标注（「男装」「女装」「男装/男女同款」「女装/男女同款」）

    只用 gender4zhCN 会把「男女同款」压成单性别，用户看不出这件是中性款。

    **必须保留基准性别**：官网的「男装/男女同款」和「女装/男女同款」是两种版型，
    虽然都算中性款，但尺码基准不同（男装 XS 和女装 XS 的实际围度差很多）。
    只写「男女同款」会让用户按错版型选码，所以输出：
      男装 / 女装 / 男女同款（男装）/ 男女同款（女装）/ 男女同款
    最后一个「男女同款」只用于真正无性别基准的情况（如购物袋「男装/女装」）。

    官网偶尔会在 sex4zhCN 里塞营销文案（实测「【仅限在指定门店定制购买】」，
    对应 UTme 可定制商品），那不是性别——这类非法值一律返回空，宁可不显示，
    也不能把文案当性别标签贴到卡片上。
    """
    raw = (it.get("sex4zhCN") or it.get("sex") or it.get("gender4zhCN") or "").strip()
    if not raw:
        return ""
    # 「女装男装」这类缺斜杠的旧格式
    if raw in ("女装男装", "男装女装"):
        return "男女同款"
    parts = [p.strip() for p in raw.split("/") if p.strip()]
    uniq = list(dict.fromkeys(parts))
    # 官网在 sex4zhCN 里还会加后缀说明（实测「男装/男女同款情侣」「男装/男女同款亲子」），
    # 归一化时只认「男装 / 女装 / 男女同款」三种词根，其余后缀一律忽略。
    def _root(p: str) -> str:
        if p in ("男装", "男款", "男"):
            return "男装"
        if p in ("女装", "女款", "女"):
            return "女装"
        if "男女同款" in p:
            return "男女同款"
        return ""

    roots = [r for r in (_root(p) for p in uniq) if r]
    roots = list(dict.fromkeys(roots))
    if not roots:
        return ""
    if "男女同款" in roots:
        bases = [r for r in roots if r in ("男装", "女装")]
        # 「男装/男女同款」-> 男女同款（男装）：保留基准版型
        if len(bases) == 1:
            return "男女同款（%s）" % bases[0]
        return "男女同款"
    if set(roots) == {"男装", "女装"}:
        return "男女同款"
    return roots[0]


def item_matches_no(it: dict, item_no: str) -> bool:
    """搜索条目是否属于该 6 位货号。

    官网把同一款的多个颜色拆成不同「货号」：卡片标题 code 是主货号（如 486175），
    但部分颜色有自己的货号（如 478277），体现在 styleText 的 `货号/色号名` 前缀里。
    只比 code 会把这类颜色货号全部判成「未找到」。
    """
    item_no = str(item_no or "").strip()
    if not item_no:
        return False
    if str(it.get("code") or "").strip() == item_no:
        return True
    for st in (it.get("styleText") or []):
        m = re.match(r"^\s*(\d{6})\s*[/／]", str(st or ""))
        if m and m.group(1) == item_no:
            return True
    return False


def normalize_item(it: dict) -> dict:
    """列表条目 -> 入库结构（字段名对齐 products 表）。只做字段搬运，不构造数据。"""
    return {
        "code": str(it.get("code") or "").strip(),
        "product_code": it.get("productCode") or "",
        "name": it.get("name4zhCN") or it.get("name") or "",
        "min_price": it.get("minPrice"),
        "origin_price": it.get("originPrice"),
        "main_pic": it.get("mainPic") or "",
        "color_pics": it.get("colorPic") or [],
        "chip_pics": it.get("chipPic") or [],
        "color_nos": it.get("colorNums") or [],
        "gender": normalize_gender(it),
        # 官网原始性别标注（如「女装/男女同款」）。分类挂靠与童装过滤要用它，
        # 因为归一化后的 gender 已经丢掉「男女同款」以外的细分。
        "sex_raw": (it.get("sex4zhCN") or it.get("sex")
                    or it.get("gender4zhCN") or "").strip(),
        "sizes": it.get("size") or [],
        "identity": it.get("identity") or [],
        "style_text": it.get("styleText") or [],
        "season": it.get("season4zhCN") or "",
        "material": it.get("material4zhCN") or "",
        "limited_begin": it.get("timeLimitedBegin"),
        "limited_end": it.get("timeLimitedEnd"),
        "upstream_new_ts": it.get("new"),
        "score": it.get("score"),
        "is_presale": it.get("isPresale"),
        "cate_sequence": it.get("cateSequence") or [],
    }


def parse_category_tree(facets: list) -> list:
    """从筛选面里提取「品类」树，返回扁平列表 [{code,name,parent,level,sort}]。

    实测：请求任一分类页 + withSideBar="Y"，返回的「品类」facet 含该分类的
    祖先链与整棵子树（categoryCode 与官网 slug 一致）。
    """
    out = []

    def walk(nodes, parent, level):
        for n in nodes or []:
            code = (n or {}).get("categoryCode")
            if not code:
                continue
            out.append({
                "code": code,
                "name": (n.get("categoryName") or "").strip(),
                "parent": parent,
                "level": level,
                "sort": n.get("categorySequence") or 0,
            })
            walk(n.get("childs"), code, level + 1)

    for f in facets or []:
        if (f or {}).get("name") == "品类":
            walk(f.get("item"), None, 1)
    return out



class UQClient:
    def __init__(self, min_interval: float = 1.0, timeout: float = 20.0, retries: int = 2):
        self.min_interval = min_interval
        self.retries = retries
        self._lock = threading.Lock()
        self._last = 0.0
        self._cli = httpx.Client(timeout=timeout, follow_redirects=True)

    # ---------- 基础 ----------
    def _throttle(self):
        with self._lock:
            wait = self.min_interval - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()

    def _request(self, method: str, url: str, headers: dict, body: dict = None) -> dict:
        last_err = None
        net_err = False
        for attempt in range(self.retries + 1):
            self._throttle()
            try:
                r = self._cli.request(method, url, headers=headers,
                                      json=body if body is not None else None)
                if r.status_code != 200:
                    last_err = "HTTP %s" % r.status_code
                    net_err = r.status_code >= 500 or r.status_code == 429
                    time.sleep(0.8)
                    continue
                data = r.json()
                if data.get("success") is False:
                    raise UQError("接口返回失败: %s" % (data.get("msgCode") or data.get("msg") or ""))
                return data
            except UQError:
                raise
            except Exception as e:          # noqa: BLE001
                # httpx 的连接/超时/DNS 异常都属于网络层，不是商品本身的问题
                last_err = str(e)
                net_err = True
                time.sleep(0.8)
        msg = "请求失败 %s (%s)" % (url, last_err)
        # 网络故障用专门类型抛出，调用方据此避免误判「商品下架」
        if net_err:
            raise UQNetworkError(msg)
        raise UQError(msg)

    # ---------- 1. 搜索 ----------
    def search(self, keyword: str, page: int = 1, page_size: int = 20) -> list:
        """关键词/商品编号搜索，返回商品条目列表。"""
        d = self._request("POST",
                          GW_PC + "/hmall-sc-service/search/searchWithDescriptionAndConditions/zh_CN",
                          HDR_PC, _search_body(keyword, page, page_size))
        resp = d.get("resp") or []
        if len(resp) < 3:
            return []
        return resp[1] or []

    # ---------- 1b. 分类列表 / 筛选面 ----------
    def browse(self, category_code: str = "ALL", page: int = 1,
               page_size: int = PAGE_SIZE_MAX, rank: str = "overall",
               with_side_bar: str = "N", sex=None, identity=None,
               price_low: float = 0, price_high: float = 0) -> dict:
        """分类浏览。返回 {items, product_sum, page_size, facets}。"""
        d = self._request("POST", GW_PC + LIST_PATH, HDR_PC,
                          _list_body(category_code=category_code, page=page,
                                     page_size=page_size, rank=rank,
                                     with_side_bar=with_side_bar, sex=sex,
                                     identity=identity, price_low=price_low,
                                     price_high=price_high))
        return _parse_list(d)

    def browse_keyword(self, keyword: str, page: int = 1,
                       page_size: int = PAGE_SIZE_MAX, rank: str = "overall") -> dict:
        """关键词搜索（分类接口版，支持 rank/分页）。"""
        d = self._request("POST", GW_PC + LIST_PATH, HDR_PC,
                          _list_body(keyword=keyword, page=page, page_size=page_size,
                                     rank=rank, search_flag=True))
        return _parse_list(d)

    def category_tree(self, seed_code: str = "ALL") -> list:
        """请求一个分类页的筛选面，返回其「品类」树的扁平节点列表。"""
        r = self.browse(category_code=seed_code, page=1, page_size=5, with_side_bar="Y")
        return parse_category_tree(r["facets"])

    def search_by_item_no(self, item_no: str) -> list:
        """按 6 位货号查全部入口（标题货号或色号子货号都算）。"""
        item_no = str(item_no or "").strip()
        if not item_no:
            return []
        return [it for it in self.search(item_no, page_size=20)
                if item_matches_no(it, item_no)]

    def resolve(self, code: str) -> dict:
        """6 位商品编号 -> 商品条目（含内部 productCode）。精确匹配，不做模糊回退。"""
        code = str(code).strip()
        for it in self.search_by_item_no(code):
            return it
        raise UQError("未找到商品编号 %s（可能已下架）" % code)

    # ---------- 2. H5 详情 ----------
    def detail(self, product_code: str) -> dict:
        """返回 resp[0]，含 summary / rows(SKU 字典) / sizeList。"""
        d = self._request("GET",
                          "%s/product/i/product/spu/h5/query/%s/zh_CN" % (GW_H5, product_code),
                          HDR_H5)
        resp = d.get("resp") or []
        if not resp:
            raise UQError("详情接口无数据: %s" % product_code)
        top = resp[0]
        if not (top.get("rows") or []):
            raise UQError("详情接口无 SKU: %s" % product_code)
        return top

    def detail_color_map(self, product_code: str) -> dict:
        """从详情接口取权威的「色号 -> (货号, 颜色名)」映射。

        列表接口的 colorNums / styleText 是两个独立数组，长度可能不一致（实测 37 张卡），
        按位置对齐会错位；详情接口的每一行同时带 colorNo 与 styleText，
        这才是唯一可靠的对应关系。
        """
        top = self.detail(product_code)
        out: dict = {}
        for r in top.get("rows") or []:
            cn = (r.get("colorNo") or "").strip()
            if not cn or cn in out:
                continue
            m = STYLE_RE.match((r.get("styleText") or "").strip())
            if m:
                out[cn] = (m.group(1), m.group(3).strip())
            else:
                st = (r.get("style") or "").strip()
                out[cn] = ("", st)
        return out

    # ---------- 3. 尺码库存 ----------
    def stock(self, product_code: str) -> dict:
        """返回 resp[0]，skuStocks 等以 SKU productId 为 key。"""
        d = self._request("POST", GW_H5 + "/stock/stock/query/zh_CN", HDR_H5,
                          {"type": "DETAIL", "distribution": "EXPRESS",
                           "productCode": product_code})
        resp = d.get("resp") or []
        if not resp:
            raise UQError("库存接口无数据: %s" % product_code)
        return resp[0]

    # ---------- 组合：一次拿全 ----------
    def snapshot(self, product_code: str) -> dict:
        """详情 + 库存，拼成结构化快照。"""
        top = self.detail(product_code)
        st = self.stock(product_code)
        summary = top.get("summary") or {}
        rows = top.get("rows") or []

        express = st.get("skuStocks") or {}
        bpl = st.get("bplStocks") or {}
        dc = st.get("dcSkuStocks") or {}
        transit = st.get("transitSkuStocks") or {}

        skus = []
        for r in rows:
            sku_id = r.get("productId")
            if not sku_id:
                continue
            # 优先从 styleText 解析真实颜色（style 字段在同款聚合时会变成 "任意色"）
            sub_code, color = "", (r.get("style") or "").strip()
            m = STYLE_RE.match((r.get("styleText") or "").strip())
            if m:
                sub_code, cname = m.group(1), m.group(3).strip()
                if cname:
                    color = cname
            skus.append({
                "sku_id": sku_id,
                "size": r.get("size") or r.get("sizeText") or "",
                "size_no": r.get("sizeNo") or "",
                "color": color,
                "color_no": r.get("colorNo") or "",
                "sub_code": sub_code,
                "price": r.get("price"),
                "express": express.get(sku_id),
                "bpl": bpl.get(sku_id),
                "dc": dc.get(sku_id),
                "transit": transit.get(sku_id),
            })

        return {
            "product_code": product_code,
            "name": summary.get("name") or "",
            "origin_price": summary.get("originPrice"),
            "min_price": summary.get("minPrice"),
            "max_price": summary.get("maxPrice"),
            "has_stock": st.get("hasStock"),
            "total_stock": st.get("totalStock"),
            "skus": skus,
        }

    def close(self):
        try:
            self._cli.close()
        except Exception:
            pass
