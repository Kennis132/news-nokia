#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""对全部源各抓 1~2 条最新原文，报告 HTTP / 提取长度 / 是否像正文。

用法:
    python tools/probe_all.py [--n 2] [--only sid1,sid2] [--sleep 0.3]

只读，不写库。
"""
import argparse
import json
import os
import sqlite3
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(BASE, "src"))

import extract      # noqa: E402
import feeds        # noqa: E402


def load_cfg():
    with open(os.path.join(BASE, "data", "config.json"), encoding="utf-8") as f:
        return json.load(f)


def decode(raw):
    for enc in ("utf-8", "gbk", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=2)
    ap.add_argument("--only", default="")
    ap.add_argument("--sleep", type=float, default=0.3)
    a = ap.parse_args()
    cfg = load_cfg()
    only = set(x.strip() for x in a.only.split(",") if x.strip())

    db = os.path.join(BASE, "data", "news.db").replace("\\", "/")
    c = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    c.row_factory = sqlite3.Row

    srcs = [s for s in cfg.get("sources") or [] if s.get("enabled", True)]
    srcs.sort(key=lambda s: s.get("id"))
    print("%-18s %-4s %-6s %-5s %-6s %-6s %s" %
          ("source", "http", "html", "body", "paras", "junk", "head"))
    for s in srcs:
        sid = s["id"]
        if only and sid not in only:
            continue
        hint = s.get("content_selector", "")
        rows = list(c.execute(
            "select url,title from articles where source_id=? and shadow=0 "
            "order by published_at desc limit ?", (sid, a.n)))
        if not rows:
            print("%-18s %s" % (sid, "NO-ARTICLE"))
            continue
        for r in rows:
            url, title = r["url"], r["title"] or ""
            extra = dict(s.get("fetch_headers") or {})
            if s.get("fetch_ua"):
                extra["User-Agent"] = s["fetch_ua"]
            try:
                status, raw, _ = feeds.http_get(
                    url, timeout=15, proxy=cfg.get("proxy", ""),
                    limit=4 * 1024 * 1024, accept=feeds.ACCEPT_HTML,
                    headers=extra)
            except Exception as e:                       # noqa: BLE001
                print("%-18s ERR  %-6s %-6s %-6s %-6s %s" %
                      (sid, "-", "-", "-", "-", "%s %s" % (type(e).__name__, e)))
                continue
            if status != 200 or not raw:
                print("%-18s %-4s %-6s %-6s %-6s %-6s %s" %
                      (sid, status, len(raw), "-", "-", "-", "NO-DATA"))
                continue
            html = decode(raw)
            try:
                body, imgs = extract.extract_article(html, url, hint, title)
            except Exception as e:                       # noqa: BLE001
                print("%-18s 200  %-6d EXC %s" % (sid, len(html), e))
                continue
            paras = len([p for p in body.split("\n") if p.strip()])
            junk = "JUNK" if extract.body_has_junk(body) else ""
            # 正文是否像「这篇文章」：标题关键词命中
            key = [w for w in ext_words(title) if len(w) >= 2][:4]
            hit = sum(1 for w in key if w in body) if key else 0
            print("%-18s %-4s %-6d %-6d %-6d %-6s %s" %
                  (sid, status, len(html), len(body), paras, junk,
                   "title_kw=%d/%d %s" % (hit, len(key), (body or "")[:40].replace("\n", " "))))
            time.sleep(a.sleep)


def ext_words(t):
    import re
    return re.findall(r"[A-Za-z]{3,}|[\u4e00-\u9fa5]{2,}", t or "")


if __name__ == "__main__":
    main()
