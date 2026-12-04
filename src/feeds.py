"""RSS / Atom 抓取与解析。

只做三件事：带条件的 HTTP 请求、把两种 feed 结构统一成同一种条目、算出判重指纹。
正文提取（需要抓原文页时才用）在 extract.py。
"""

from __future__ import annotations

import gzip
import hashlib
import re
import socket
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from compat import build_opener, clean_text, clip, fold, html_to_text, parse_date
from extract import clean_body, dedupe_lines, images_from_fragment

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# 抓文章页时用的 Accept。抓 feed 用的是另一个（RSS 那串），
# 拿 RSS 的 Accept 去请求 HTML 页面，部分站点会返回 403 或非 HTML。
ACCEPT_FEED = ("application/rss+xml, application/atom+xml, "
               "application/xml, text/xml, */*")
ACCEPT_HTML = ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/avif,image/webp,*/*;q=0.8")

NS = {
    "content": "http://purl.org/rss/1.0/modules/content/",
    "atom": "http://www.w3.org/2005/Atom",
    "dc": "http://purl.org/dc/elements/1.1/",
    "media": "http://search.yahoo.com/mrss/",
}

MAX_BYTES = 2 * 1024 * 1024       # 单 feed 上限 2MB（人民网那种 390KB 属正常）

# 判「feed 自带的是全文还是摘要」。
#
# **不能用字数判。** 实测 France 24 的摘要是 444 字，IT之家的全文是 500 字，
# 两者几乎一样长，但一个只有第一段、一个是完整文章。原判据「≥200 字符就算全文」
# 于是把 France 24 / SOFREP / Al-Monitor 的摘要全当成了全文（body_state=1），
# 而这些条目**永远不会再抓原文**，用户始终只能看到第一段。
#
# **段数才是有效判据**（实测 12 个源）：
#   真全文源：IT之家 6 段 / CGTN 7 / 华尔街见闻 22 / 爱范儿 50 / 极客公园 51
#   摘要源  ：界面 1 / 卫星社 1 / France24 1 / SOFREP 1 / Al-Monitor 2
# 摘要源的「段数 < 5 占比」是 100%，真全文源中位 6~51 段，区分度非常干净。
#
# 字数门槛只是**兜底**，防止「很多个一句话小段」被当成全文。取 250 是因为
# 5 段真实新闻段落大约就是 250 字；定 300 会把「6 段 266 字的短讯」误判成摘要，
# 白跑一次原文抓取，而且抓回来的若是别的页面反而更差。
FULL_MIN_PARAS = 5                # 段数达到这个数才可能是全文
FULL_MIN_CHARS = 250              # 配套的最低字数（兜底，不是主判据）
FULL_ENOUGH_CHARS = 1500          # 单段长文（无换行的通讯社稿）按长度兜底

# feed 自带内容被站点**截断**的标记。
#
# 开源中国的 RSS 每条都在 190 字左右切一刀、以 ASCII 省略号收尾（实测 50/50 条），
# 而它的原文页是纯 SPA（`<div id="app"></div>`），常规抓取拿不到正文。
# 旧逻辑里 oschina 配了 `feed_full: true`，于是这些截断内容被当成全文永久锁死，
# 用户点开永远只有半句话 —— 这就是「仅摘抄到省略部分」的来源。
#
# 只认 ASCII 的三点 `...`：中文正文用「……」收尾是正常修辞
# （实测量子位有一篇就是这么结尾的），把它也判成截断会白白多抓一次。
TRUNC_TAIL = re.compile(r"\.\.\.\s*$")


def count_paras(text: str) -> int:
    return len([p for p in (text or "").split("\n") if p.strip()])


def is_truncated(text: str) -> bool:
    return bool(TRUNC_TAIL.search(text or ""))


def is_full_text(text: str) -> bool:
    """feed 自带的内容够不够当全文用。不够就留 state=0，等后台去抓原文。"""
    if is_truncated(text):
        return False
    n = len(text or "")
    if n >= FULL_ENOUGH_CHARS:
        return True
    return count_paras(text) >= FULL_MIN_PARAS and n >= FULL_MIN_CHARS


class FeedError(Exception):
    def __init__(self, status: str) -> None:
        super().__init__(status)
        self.status = status


def http_get(url: str, *, etag: str | None = None, modified: str | None = None,
             timeout: float = 8.0, proxy: str = "", limit: int = MAX_BYTES,
             accept: str = ACCEPT_FEED,
             headers: dict | None = None) -> tuple[int, bytes, dict]:
    """带条件请求的 GET。返回 (状态码, 响应体, 头)。抛 FeedError 表示不可用。

    accept 默认是 RSS 的，抓 HTML 页面时要传 ACCEPT_HTML。
    headers 用于**按源覆盖**：个别站点有非标准反爬规则，详见 CONFIG 里的
    france24 / moscowtimes。
    """
    h = {
        "User-Agent": UA,
        "Accept": accept,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        "Accept-Encoding": "gzip",
    }
    if headers:
        h.update({k: v for k, v in headers.items() if v})
    if etag:
        h["If-None-Match"] = etag
    if modified:
        h["If-Modified-Since"] = modified
    req = urllib.request.Request(url, headers=h)
    try:
        with build_opener(proxy).open(req, timeout=timeout) as resp:
            raw = resp.read(limit)
            if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
                try:
                    raw = gzip.decompress(raw)
                except OSError:
                    pass
            return resp.status, raw, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            # 条件请求命中缓存是**正常**结果，不是错误。
            # 早先这里直接抛 FeedError，导致「8 次没有更新」被记成 8 次失败，
            # 随后被 mark_fetch 自动停用（fail_streak>=8 → enabled=0）——
            # 表现就是「站点跑了几小时后，中新网各频道一个个不更新了」。
            return 304, b"", dict(exc.headers or {})
        raise FeedError("http_%d" % exc.code) from exc
    except (socket.timeout, TimeoutError) as exc:
        raise FeedError("timeout") from exc
    except urllib.error.URLError as exc:
        reason = str(getattr(exc, "reason", exc))
        if "timed out" in reason.lower():
            raise FeedError("timeout") from exc
        raise FeedError("unreachable") from exc
    except Exception as exc:                       # noqa: BLE001
        raise FeedError("error_%s" % type(exc).__name__) from exc


def _text(node, path: str) -> str:
    el = node.find(path, NS)
    if el is None or el.text is None:
        return ""
    return clean_text(el.text)


def parse_feed(raw: bytes, source_id: str, base_url: str,
               feed_full: bool = False, feed_body: str = "") -> list[dict]:
    """解析 feed 为统一条目列表。

    `feed_full=True` 表示这个源的 feed 内容**就是全部**，不必再抓原文
    （源配置里的 `feed_full`）。适用于两类站：

    - 原文页根本没有正文（Solidot 的页面只有版权与 ICP 备案，
      正文只在 feed 里）；
    - 原文页反爬（联合国新闻 406、开源中国返回 4KB 空壳页）。

    这两类源如果按通用判据处理，会被判成「摘要」→ 后台反复去抓 → 全部失败 →
    标记 state=3，用户永远只看到短摘要。而它们的 feed 本来就是完整的。

    `feed_body` 是按源强制覆盖判据：
      - "summary"：这个源的 feed **永远只是摘要**，不管它看起来多长（SOFREP
        的 feed 是 425 字 6 段、Al-Monitor 446 字，都会被「段数≥5」误判成全文，
        原文实际 6000 / 3900 字）；
      - "full"：这个源的 feed 永远就是全文（即使某条只有 2 段）。
    """
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise FeedError("parse_error") from exc

    items: list[dict] = []
    # RSS 2.0 / RDF
    rss_items = root.findall(".//item")
    if rss_items:
        for it in rss_items:
            items.append(_from_rss(it, source_id, base_url, feed_full, feed_body))
        return [x for x in items if x]

    # Atom
    atom_items = root.findall("atom:entry", NS) or root.findall(".//atom:entry", NS)
    for it in atom_items:
        items.append(_from_atom(it, source_id, base_url, feed_full, feed_body))
    return [x for x in items if x]


def _pick_content(*candidates: str, mode: str = "") -> tuple[str, int]:
    """从若干 HTML 片段里挑正文。返回 (纯文本, 状态码 0=不足 / 1=feed自带全文)。

    状态码决定**要不要再去抓原文页**：1 就永远不抓。所以宁可判「不足」多抓一次，
    也不要把摘要判成全文 —— 判错的代价是用户永远只看到第一段。

    mode 是源级强制覆盖（见 parse_feed 的 feed_body）。
    """
    best = ""
    for raw in candidates:
        text = html_to_text(raw)
        if len(text) > len(best):
            best = text
    # 有的源把同一条图注在 feed 里重复 3~6 遍（实测中新网图集），
    # 功能机上一屏全是重复行。入库前统一去重。
    # clean_body 还要清掉模板尾巴（「本文来自…下载APP」「appeared first on …」）。
    best = clean_body(dedupe_lines(best))
    if mode == "summary":
        # 强制视为摘要：留 state=0，让后台去抓原文。
        return best, 0
    if mode == "full":
        # 强制视为全文：只要有点内容就不再去抓。
        # **但截断的内容不算全文** —— 否则站点在 feed 里切一刀，用户就永远只看半句。
        return best, (1 if best and not is_truncated(best) else 0)
    return (best, 1) if is_full_text(best) else (best, 0)


def _from_rss(it, source_id: str, base_url: str,
              feed_full: bool = False, feed_body: str = "") -> dict | None:
    title = _text(it, "title")
    link = _text(it, "link") or _text(it, "guid")
    if not title or not link.startswith("http"):
        return None
    guid = _text(it, "guid") or link
    raw_desc = ""
    el = it.find("description", NS)
    if el is not None and el.text:
        raw_desc = el.text
    enc = ""
    el = it.find("content:encoded", NS)
    if el is not None and el.text:
        enc = el.text

    body, state = _pick_content(enc, raw_desc, mode=feed_body)
    if feed_full and body and not is_truncated(body):
        state = 1        # 该源的 feed 即全文，不再抓原文（被截断的不算全文）
    summary = clip(html_to_text(raw_desc) or body, 400)
    published = parse_date(_text(it, "pubDate") or _text(it, "dc:date"))
    author = _text(it, "author") or _text(it, "dc:creator")
    imgs = images_from_fragment(enc or raw_desc, link) if state == 1 else []
    return _make(source_id, guid, link, title, author, published, summary, body, state, imgs)


def _from_atom(it, source_id: str, base_url: str,
               feed_full: bool = False, feed_body: str = "") -> dict | None:
    title = _text(it, "atom:title")
    link = ""
    for el in it.findall("atom:link", NS):
        rel = el.get("rel") or "alternate"
        if rel == "alternate" and el.get("href"):
            link = el.get("href")
            break
    if not link:
        for el in it.findall("atom:link", NS):
            if el.get("href"):
                link = el.get("href")
                break
    if not title or not link.startswith("http"):
        return None
    guid = _text(it, "atom:id") or link
    raw = ""
    el = it.find("atom:summary", NS)
    if el is not None and el.text:
        raw = el.text
    enc = ""
    el = it.find("atom:content", NS)
    if el is not None and el.text:
        enc = el.text
    body, state = _pick_content(enc, raw, mode=feed_body)
    if feed_full and body and not is_truncated(body):
        state = 1        # 该源的 feed 即全文，不再抓原文（被截断的不算全文）
    summary = clip(html_to_text(raw) or body, 400)
    published = parse_date(_text(it, "atom:published") or _text(it, "atom:updated"))
    author = ""
    el = it.find("atom:author/atom:name", NS)
    if el is not None and el.text:
        author = clean_text(el.text)
    imgs = images_from_fragment(enc or raw, link) if state == 1 else []
    return _make(source_id, guid, link, title, author, published, summary, body, state, imgs)


def _make(source_id, guid, link, title, author, published, summary, body, state, imgs) -> dict:
    title = clean_text(re.sub(r"<[^>]+>", "", title))
    aid = hashlib.sha1(("%s|%s" % (source_id, guid)).encode("utf-8")).hexdigest()[:12]
    fp = hashlib.sha1(fold(title).encode("utf-8")).hexdigest()[:16]
    return {
        "id": aid,
        "source_id": source_id,
        "guid": guid[:400],
        "url": link,
        "title": title,
        "author": author,
        "published_at": published,
        "summary": summary,
        "body": body,
        "body_state": state,
        "imgs": imgs,
        "fp": fp,
    }


def refresh_source(store, src, cfg: dict, limit_items: int = 0) -> str:
    """抓一个源并入库。返回状态字符串（ok / http_404 / timeout / ... ）。

    limit_items 为 0 时用源自己的配置（src["limit_items"]），再没有就 60。
    """
    limit = limit_items or int(src.get("limit_items") or 60)
    sid = src["id"]
    status = ""
    raw = b""
    headers: dict = {}
    # 网络抖动（尤其 TLS 被重置）很常见，瞬时错误重试一次即可，不值得让源"变异步失败"
    for attempt in range(2):
        try:
            status, raw, headers = http_get(
                src["url"], etag=src["etag"], modified=src["last_modified"],
                timeout=float(cfg.get("fetch_timeout", 8)),
                proxy=cfg.get("proxy", ""))
            break
        except FeedError as exc:
            if exc.status in ("unreachable", "timeout") and attempt == 0:
                time.sleep(0.8)
                continue
            store.mark_fetch(sid, exc.status, ok=False)
            return exc.status
        except Exception as exc:                   # noqa: BLE001
            store.mark_fetch(sid, "error_%s" % type(exc).__name__, ok=False)
            return "error"

    if status == 304:
        store.mark_fetch(sid, "ok_304", ok=True)
        return "ok_304"

    store.save_etag(sid, headers.get("ETag"), headers.get("Last-Modified"))
    try:
        items = parse_feed(raw, sid, src["url"],
                           feed_full=bool(src.get("feed_full")),
                           feed_body=str(src.get("feed_body") or ""))
    except FeedError as exc:
        store.mark_fetch(sid, exc.status, ok=False)
        return exc.status

    added = 0
    for art in items[:limit]:
        if store.insert_article(art):
            added += 1
    store.mark_fetch(sid, "ok" if added else "ok_nochange", ok=True)
    return "ok" if added else "ok_nochange"
