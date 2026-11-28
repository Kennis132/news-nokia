#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""检查「被判成全文的 feed 内容」是否真的等于原文。

对每个源取 N 条 body_state=1 的条目，抓原文页提取，比较长度：
    ratio = 原文长度 / 库内长度
ratio 明显 > 1 说明 feed 只是摘要，判据错了，原文其实有更多内容。

用法: python tools/probe_full.py [--n 3] [--only sid,...]
"""
import argparse
import json
import os
import sqlite3
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(BASE, "src"))

import extract      # noqa: E402
import feeds        # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=2)
    ap.add_argument("--only", default="")
    args = ap.parse_args()
    only = set(x for x in args.only.split(",") if x)
    cfg = json.load(open(os.path.join(BASE, "data", "config.json"), encoding="utf-8"))
    srcmap = {s["id"]: s for s in cfg.get("sources") or []}
    db = os.path.join(BASE, "data", "news.db").replace("\\", "/")
    c = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    c.row_factory = sqlite3.Row

    sids = [r[0] for r in c.execute(
        "select distinct source_id from articles where body_state=1 order by source_id")]
    for sid in sids:
        if only and sid not in only:
            continue
        if (srcmap.get(sid) or {}).get("feed_full"):
            continue
        rows = list(c.execute(
            "select url,title,length(body) n,body from articles "
            "where source_id=? and body_state=1 order by published_at desc limit ?",
            (sid, args.n)))
        out = []
        for r in rows:
            hint = (srcmap.get(sid) or {}).get("content_selector", "")
            try:
                st, raw, _ = feeds.http_get(r["url"], timeout=20,
                                            limit=5 * 1024 * 1024,
                                            accept=feeds.ACCEPT_HTML)
                if st != 200 or not raw:
                    out.append("http%s" % st)
                    continue
                html = raw.decode("utf-8", "replace")
                b, _ = extract.extract_article(html, r["url"], hint, r["title"] or "")
                out.append("%d->%d" % (r["n"], len(b)))
            except Exception as e:                    # noqa: BLE001
                out.append("ERR:%s" % type(e).__name__)
        print("%-18s %s" % (sid, "  ".join(out)))


if __name__ == "__main__":
    main()
