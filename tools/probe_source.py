#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""诊断单个源：抓 N 条原文，报告 HTTP 状态 / HTML 大小 / 提取结果。

用法:
    python tools/probe_source.py <source_id> [--n 3] [--raw]
    python tools/probe_source.py --url <url> [--hint left_zw]
"""
import argparse
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(BASE, "src"))

import feeds        # noqa: E402
import extract      # noqa: E402
import sqlite3      # noqa: E402


def load_cfg():
    with open(os.path.join(BASE, "data", "config.json"), encoding="utf-8") as f:
        return json.load(f)


def get_html(url, cfg, src=None):
    status, raw, headers = 0, b"", {}
    extra = dict((src or {}).get("fetch_headers") or {})
    if (src or {}).get("fetch_ua"):
        extra["User-Agent"] = src["fetch_ua"]
    try:
        status, raw, headers = feeds.http_get(
            url, timeout=15, proxy=cfg.get("proxy", ""),
            limit=4 * 1024 * 1024, accept=feeds.ACCEPT_HTML, headers=extra)
    except Exception as e:  # noqa: BLE001
        print("  !! exc:", type(e).__name__, e)
        return 0, b"", {}
    return status, raw, headers


def decode(raw):
    for enc in ("utf-8", "gbk", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("source")
    ap.add_argument("--url")
    ap.add_argument("--hint", default="")
    ap.add_argument("--n", type=int, default=3)
    ap.add_argument("--raw", action="store_true")
    ap.add_argument("--title", default="")
    a = ap.parse_args()
    cfg = load_cfg()
    src = None
    for s in cfg.get("sources") or []:
        if s.get("id") == a.source:
            src = s
            break
    hint = a.hint or (src or {}).get("content_selector", "")

    urls = []
    if a.url:
        urls = [(a.url, a.title)]
    else:
        c = sqlite3.connect("file:%s?mode=ro" % os.path.join(BASE, "data", "news.db").replace("\\", "/"), uri=True)
        for r in c.execute("select url,title from articles where source_id=? order by published_at desc limit ?",
                           (a.source, a.n)):
            urls.append((r[0], r[1]))

    for url, title in urls:
        print("=" * 70)
        print("URL:", url)
        status, raw, headers = get_html(url, cfg, src)
        print("HTTP %s  bytes=%d  ctype=%s" % (status, len(raw), headers.get("Content-Type", "") if headers else ""))
        if not raw:
            continue
        html = decode(raw)
        print("HTML chars:", len(html))
        body, imgs = extract.extract_article(html, url, hint, title or "")
        paywall = extract.is_paywall(body)
        body = extract.clean_body(body)
        if paywall:
            print("  [PAYWALL -> body discarded]")
            body = ""
        print("hint=%r -> body %d chars, %d paras, %d imgs" %
              (hint, len(body), len([p for p in body.split("\n") if p.strip()]), len(imgs)))
        print("--- body[:500] ---")
        print(body[:500] if not a.raw else html[:3000])


if __name__ == "__main__":
    main()
