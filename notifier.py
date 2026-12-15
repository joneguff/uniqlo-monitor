# -*- coding: utf-8 -*-
"""变更通知：ntfy / 企业微信机器人 / PushPlus。"""
import time
from typing import List

import httpx

TIMEOUT = 15.0


class NotifyError(Exception):
    """渠道未配置/未启用：重试无意义，但事件应保留到配置修好后再补发。"""


def _post(url: str, **kw) -> str:
    r = httpx.post(url, timeout=TIMEOUT, **kw)
    if r.status_code >= 400:
        raise RuntimeError("HTTP %s: %s" % (r.status_code, r.text[:200]))
    return r.text[:200]


def send(cfg: dict, title: str, body: str) -> str:
    """发送通知，返回渠道回执文本。

    失败语义用异常区分，调用方据此决定事件是否保留待补发：
    - NotifyError : 未启用/渠道未配置，事件保留
    - RuntimeError: 网络或上游失败，事件保留
    只有正常返回才代表已送达，可标记 delivered=1。
    """
    if not cfg.get("notify_enabled"):
        raise NotifyError("通知未启用")

    ch = cfg.get("notify_channel", "ntfy")
    if ch == "ntfy":
        topic = (cfg.get("ntfy_topic") or "").strip()
        if not topic:
            raise NotifyError("ntfy topic 未配置")
        server = (cfg.get("ntfy_server") or "https://ntfy.sh").rstrip("/")
        # Title/Tags 是 HTTP header，协议要求 ASCII；中文标题必须编码成 UTF-8
        # 字节再交给 httpx（它原样发送，ntfy 按 UTF-8 解码）。
        # 不这样处理会直接抛 UnicodeEncodeError，导致所有中文通知发送失败。
        return _post("%s/%s" % (server, topic), content=body.encode("utf-8"),
                     headers={"Title": title.encode("utf-8"), "Tags": "tshirt",
                              "Content-Type": "text/plain; charset=utf-8"})
    if ch == "wecom":
        hook = (cfg.get("wecom_webhook") or "").strip()
        if not hook:
            raise NotifyError("企业微信 webhook 未配置")
        return _post(hook, json={"msgtype": "text",
                                 "text": {"content": "%s\n%s" % (title, body)}})
    if ch == "pushplus":
        token = (cfg.get("pp_token") or "").strip()
        if not token:
            raise NotifyError("PushPlus token 未配置")
        return _post("http://www.pushplus.plus/send", json={
            "token": token, "title": title, "content": body, "template": "html"})
    raise NotifyError("未知渠道 %s" % ch)


def batch_summary(events: List[dict]) -> str:
    """把多条事件压成一条消息（同 SKU 多次抖动时避免刷屏）。"""
    lines = []
    for e in events[:20]:
        lines.append("· %s" % (e.get("title") or ""))
        if e.get("detail"):
            lines.append("  %s" % e["detail"])
    if len(events) > 20:
        lines.append("… 另有 %d 条" % (len(events) - 20))
    return "\n".join(lines)


KIND_META = {
    "OUT": ("断货", "#999"),
    "IN": ("补货", "#1a7f37"),
    "LOW": ("低库存", "#b25e00"),
    "TRANSIT": ("即将补货", "#2563a8"),
    "PRICE_DOWN": ("降价", "#d0021b"),
    "TARGET_HIT": ("达标", "#1a7f37"),
    "PRICE_UP": ("涨价", "#6b6b6b"),
    "GONE": ("已下架", "#6b6b6b"),
}


def batch_html(events: List[dict]) -> str:
    """PushPlus 用：把（可能跨商品的）多条事件渲染成一段简单 HTML。"""
    rows = []
    for e in events[:40]:
        label, color = KIND_META.get(e.get("kind"), (e.get("kind") or "", "#444"))
        rows.append(
            '<tr><td style="padding:5px 10px;color:%s;font-weight:600;'
            'white-space:nowrap">%s</td><td style="padding:5px 10px">%s'
            '<br><span style="color:#888;font-size:12px">%s</span></td></tr>'
            % (color, label, e.get("title") or "", e.get("detail") or ""))
    if len(events) > 40:
        rows.append('<tr><td colspan="2" style="padding:5px 10px;color:#999">'
                    '… 另有 %d 条</td></tr>' % (len(events) - 40))
    return ('<div style="font-family:sans-serif;max-width:600px">'
            '<table style="border-collapse:collapse;width:100%;border:1px solid #eee">'
            + "".join(rows) + '</table>'
            '<p style="color:#999;font-size:12px;margin-top:10px">%s · 优衣库尺码库存监控</p>'
            '</div>' % time.strftime("%m-%d %H:%M"))
