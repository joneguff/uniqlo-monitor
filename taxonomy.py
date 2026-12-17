# -*- coding: utf-8 -*-
"""自定义商品分类（取代优衣库官方分类导航）。

分类树：
  上衣
    ├─ 外套
    │    ├─ 羽绒服
    │    ├─ 摇粒绒
    │    └─ 其他外套
    └─ 内搭
         ├─ 短袖
         └─ 长袖
  下装
    ├─ 裤装
    │    ├─ 外裤
    │    └─ 里裤
    ├─ 裙子
    └─ 裙裤
  其他（配饰 / 家居 / 袜 / 文胸 / 睡衣等）

分类依据是官方商品名里的关键词（商品名稳定），结果写入 products.cat
（路径字符串，如 "top/outer/down"）。节点用路径做 code，父子关系天然成立。
"""
from typing import List, Tuple

# (code, name, parent_code, level, sort)
NODES: List[Tuple[str, str, str, int, int]] = [
    ("top", "上衣", "", 1, 0),
    ("top/outer", "外套", "top", 2, 0),
    ("top/outer/down", "羽绒服", "top/outer", 3, 0),
    ("top/outer/fleece", "摇粒绒", "top/outer", 3, 1),
    ("top/outer/other", "其他外套", "top/outer", 3, 2),
    ("top/inner", "内搭", "top", 2, 1),
    ("top/inner/short", "短袖", "top/inner", 3, 0),
    ("top/inner/long", "长袖", "top/inner", 3, 1),
    ("bottom", "下装", "", 1, 1),
    ("bottom/pants", "裤装", "bottom", 2, 0),
    ("bottom/pants/out", "外裤", "bottom/pants", 3, 0),
    ("bottom/pants/in", "里裤", "bottom/pants", 3, 1),
    ("bottom/skirt", "裙子", "bottom", 2, 1),
    ("bottom/skort", "裙裤", "bottom", 2, 2),
    ("other", "其他", "", 1, 2),
]

CODES = {n[0] for n in NODES}

# 配饰 / 家居类关键词（先判，避免名字里的「长裤 / 针织」误伤）
_OTHER_KEYS = ("袜", "帽子", "围巾", "手套", "挎包", "背包", "拎包", "购物袋",
               "单肩包", "双肩包", "鞋", "伞", "太阳镜", "皮带", "袖套", "挂件",
               "文胸", "Bra", "无钢圈")
# 外套关键词
_OUTER_KEYS = ("外套", "茄克", "夹克", "大衣", "风衣", "西装", "棉服")
# 内搭关键词
_INNER_KEYS = ("T恤", "衬衫", "针织", "开衫", "卫衣", "POLO", "polo",
               "背心", "套头衫", "毛衣", "吊带", "polo衫", "UT/")


def is_custom(code: str) -> bool:
    """是否是自定义分类节点 code（用于与旧官方分类码区分）。"""
    return bool(code) and (code in CODES or "/" in code)


def classify(name: str) -> str:
    """根据商品名判断叶子分类 code。"""
    n = name or ""

    # ---- 其他：配饰 / 袜 / 文胸 / 睡衣套装（先判，避免被「连帽」「长裤」误伤） ----
    if "腰带" in n and "系腰带" not in n:
        return "other"
    if any(k in n for k in _OTHER_KEYS):
        return "other"
    if "套装" in n or "睡衣" in n or "起居服" in n:
        return "other"

    # ---- 下装 ----
    if "裙裤" in n:
        return "bottom/skort"
    if "裙" in n:
        return "bottom/skirt"
    if "裤" in n:
        inner = ("内裤" in n or "秋裤" in n or "打底裤" in n
                 or ("紧身裤" in n and any(k in n for k in
                                          ("HEATTECH", "孕妇", "打底", "保暖")))
                 or "保暖衣秋裤" in n)
        return "bottom/pants/in" if inner else "bottom/pants/out"

    # ---- 上衣 · 外套 ----
    if "羽绒" in n or "空气棉" in n or "PUFFTECH" in n:
        return "top/outer/down"
    if ("摇粒绒" in n or "羊羔绒" in n) and "内里" not in n \
            and any(k in n for k in _OUTER_KEYS + ("开衫", "背心", "马甲", "短茄克")):
        return "top/outer/fleece"
    if any(k in n for k in _OUTER_KEYS):
        return "top/outer/other"

    # ---- 上衣 · 内搭 ----
    if any(k in n for k in ("短袖", "短T恤", "半袖", "无袖", "吊带", "背心")) \
            and "长袖" not in n:
        return "top/inner/short"
    if any(k in n for k in _INNER_KEYS):
        return "top/inner/long"

    return "other"


def leaf_codes() -> List[str]:
    """所有叶子节点 code（没有子节点的节点）。"""
    parents = {n[2] for n in NODES if n[2]}
    return [n[0] for n in NODES if n[0] not in parents]
