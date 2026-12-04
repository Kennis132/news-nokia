#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""立刻重抓指定源的正文（不等后台预抓）。

后台预抓只处理最近 48 小时，所以要修复「一周前抓废的正文」只能手工跑一遍。
本工具直接用 app.ensure_body 的**同一套逻辑**抓取、判定、落库，
不会引入第二套行为。

用法:
    python tools/refetch_now.py --source france24,moscowtimes            # 预览
    python tools/refetch_now.py --source france24 --states 3 --yes       # 执行
    python tools/refetch_now.py --source sofrep --states 1 --yes

--states 指定哪些 state 的条目需要重来（默认 0 和 3；1 表示「被判成全文的摘要」）。
每条抓完立即打印结果，最后给汇总。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import app                                   # noqa: E402
import extract                                # noqa: E402
from store import Store                       # noqa: E402


def _force_body(store, cfg: dict, row) -> object:
    """强制用新抓的正文替换旧的，只保留最低限度的安全闸门。

    为什么需要：`app._body_worth_keeping` 的主判据是「新正文不比旧的短」。
    这条规则保护的是「抓错了页面」（登录墙、跳转页、另一篇文章），
    但在**提取器修好之后重刷存量**时，它反过来挡住了修复 ——
    实测 5 条卫星社文章，旧正文把「背景段落」错放在开头、新版换成了正确的电头，
    结果因为少了 13~88 字被判「不值得保留」，脏内容一直留着。

    所以这里换一组「只防明显错误、不比较长短」的闸门：
      1. 新正文至少 60 字（挡住登录墙/跳转页）
      2. 不是导航菜单（挡住把站点导航当正文）
      3. 不含脏行（推荐位/版权/分享条）
      4. 不短于旧文的 50%（挡住只抓到标题或图注的极端情况）
    任何一条不过就保留旧正文并记 3，不会把内容改坏。
    """
    body, imgs, _flag = app._fetch_article_body(cfg, row)
    old = (row["body"] or "").strip()
    new = (body or "").strip()
    ok = (len(new) >= 60
          and not extract._looks_like_menu(new)
          and not extract.body_has_junk(new)
          and len(new) >= len(old) * 0.5)
    if ok:
        store.set_body(row["id"], new, imgs, 2)
    else:
        store.set_body(row["id"], old or row["summary"] or "", [], 3)
    return store.get(row["id"])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True, help="源 id，逗号分隔")
    ap.add_argument("--states", default="0,3", help="要重抓的 body_state（逗号分隔）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--force", action="store_true",
                    help="跳过「不比现有的短」保护（提取器修复后重刷存量用）。"
                         "仍要求新正文 ≥60 字、非导航、不含脏行、且不短于旧文的 50%%")
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args()

    cfg = json.load(open(ROOT / "data" / "config.json", encoding="utf-8"))
    store = Store(ROOT / "data" / "news.db")
    sids = [x.strip() for x in args.source.split(",") if x.strip()]
    states = [int(x) for x in args.states.split(",") if x.strip()]

    q = ("SELECT id,source_id,title,url,body,body_state,summary FROM articles"
         " WHERE shadow=0 AND source_id IN (%s) AND body_state IN (%s)"
         " ORDER BY published_at DESC" % (
             ",".join("?" * len(sids)), ",".join("?" * len(states))))
    rows = store.conn.execute(q, sids + states).fetchall()
    if args.limit:
        rows = rows[:args.limit]
    print("待重抓 %d 条：%s" % (len(rows), ", ".join(sids)))
    if not args.yes:
        for r in rows[:10]:
            print("  [%-14s st%s %4d字] %s" % (r["source_id"], r["body_state"],
                                             len(r["body"] or ""), r["title"][:46]))
        print("预览结束。加 --yes 执行。")
        return 0

    ok = fail = 0
    t0 = time.time()
    for i, r in enumerate(rows, 1):
        old = len((r["body"] or "").strip())
        store.conn.execute("UPDATE articles SET body_state=0 WHERE id=?", (r["id"],))
        store.conn.commit()
        row = store.get(r["id"])
        try:
            row = (_force_body(store, cfg, row) if args.force
                   else app.ensure_body(store, cfg, row))
        except Exception as exc:                        # noqa: BLE001
            print("  !! %s %s" % (r["id"], exc))
            fail += 1
            continue
        new = len((row["body"] or "").strip())
        st = row["body_state"]
        mark = "OK " if st == 2 else "KEEP"
        if st == 2:
            ok += 1
        else:
            fail += 1
        print("  %2d/%d %s %-14s %4d -> %4d  st%s  %s" %
              (i, len(rows), mark, r["source_id"], old, new, st, r["title"][:34]))
    print("\n完成：更新 %d 条，未改善 %d 条，用时 %.0f 秒" % (ok, fail, time.time() - t0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
