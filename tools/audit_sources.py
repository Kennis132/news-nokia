#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""按源审计正文抓取质量。

用法:
    python tools/audit_sources.py                 # 汇总表
    python tools/audit_sources.py --detail <sid>  # 看某源逐条明细
    python tools/audit_sources.py --samples <sid> # 打印某源正文样本各 2 条

只读，不改数据。
"""

import argparse
import os
import sqlite3
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(BASE, "data", "news.db")

# body_state: 0 未抓, 3 抓取失败/被拒, 其他视为已抓


def conn():
    c = sqlite3.connect("file:%s?mode=ro" % DB.replace("\\", "/"), uri=True)
    c.row_factory = sqlite3.Row
    return c


def stat(c, sid):
    rows = list(c.execute(
        "select body, body_state, feed_full from articles a "
        "join sources s on s.id=a.source_id where a.source_id=? and a.shadow=0", (sid,)))
    total = len(rows)
    if not total:
        return None
    blank = sum(1 for r in rows if not (r["body"] or "").strip())
    fail = sum(1 for r in rows if r["body_state"] == 3)
    lens = sorted(len((r["body"] or "").strip()) for r in rows if (r["body"] or "").strip())
    med = lens[len(lens) // 2] if lens else 0
    short = sum(1 for n in lens if n < 120)
    return {
        "total": total, "blank": blank, "fail": fail,
        "median": med, "short": short,
        "min": lens[0] if lens else 0, "max": lens[-1] if lens else 0,
        "full": rows[0]["feed_full"] if rows else 0,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--detail")
    ap.add_argument("--samples")
    ap.add_argument("--last", type=int, default=30)
    a = ap.parse_args()
    c = conn()

    if a.samples:
        rs = list(c.execute(
            "select id,title,body,body_state from articles where source_id=? "
            "order by published_at desc limit ?", (a.samples, a.last)))
        for r in rs:
            b = (r["body"] or "").strip()
            print("=" * 60)
            print(r["id"], "|", r["title"])
            print("state=%s len=%d" % (r["body_state"], len(b)))
            print(b[:600])
        return

    if a.detail:
        rs = list(c.execute(
            "select id,title,length(body) n,body_state from articles "
            "where source_id=? order by published_at desc limit ?",
            (a.detail, a.last)))
        for r in rs:
            print("%-14s st=%s len=%-6s %s" % (r["id"], r["body_state"], r["n"], (r["title"] or "")[:60]))
        return

    srcs = list(c.execute("select id,name,category,enabled,feed_full from sources order by category,name"))
    print("%-14s %-22s %-8s %5s %5s %5s %5s %7s %7s %s" %
          ("id", "name", "cat", "total", "blank", "fail", "short", "median", "max", "flag"))
    bad = []
    for s in srcs:
        st = stat(c, s["id"])
        if not st:
            print("%-14s %-22s %-8s %5s %s" % (s["id"], s["name"][:22], s["category"] or "", 0, "NO-DATA"))
            continue
        flag = ""
        if s["feed_full"]:
            flag = "feed_full"
        rate_blank = st["blank"] / st["total"]
        if not s["feed_full"]:
            if rate_blank > 0.2 or st["median"] < 150 or st["fail"] > st["total"] * 0.2:
                flag = "!!CHECK"
                bad.append((s["id"], s["name"], st))
        print("%-14s %-22s %-8s %5d %5d %5d %5d %7d %7d %s" %
              (s["id"], s["name"][:22], s["category"] or "", st["total"],
               st["blank"], st["fail"], st["short"], st["median"], st["max"], flag))
    print("\n需要关注: %d" % len(bad))
    for sid, name, st in bad:
        print("  %-14s %-20s blank=%d/%d med=%d" % (sid, name, st["blank"], st["total"], st["median"]))


if __name__ == "__main__":
    main()
