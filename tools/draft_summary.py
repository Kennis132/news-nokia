#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""每日总结的**离线调参工具**（正式实现在 src/summary.py）。

提示词、截断长度、条数门槛全部从 `src.summary` 读取，这里**不复制一份** ——
两份提示词必然漂移：改一处忘一处，最后「调参调好的版本」和线上跑的不是同一份。

用途：
  1. 看某个领域送进模型的输入长什么样（--dry，不花钱）；
  2. 单独把某个领域重跑一遍并打印全文（不写库，不动线上缓存）；
  3. 改完 `src/summary.py` 的提示词后，先用它对比几篇再上线。

用法：
    python tools/draft_summary.py --cat 军事 --dry            # 只打印阶段A输入
    python tools/draft_summary.py --cat 财经 --day 2026-11-27
    python tools/draft_summary.py --cat all --out /tmp/a.txt
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import ask            # noqa: E402
import summary as sm  # noqa: E402


class _Conn:
    """把裸 sqlite3 连接包成 summary.load_items 期望的 `.conn` 形状。"""

    def __init__(self, conn):
        self.conn = conn


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cat", default="军事")
    ap.add_argument("--day", default="")
    ap.add_argument("--dry", action="store_true", help="只打印输入，不调模型")
    ap.add_argument("--out", default="", help="把结果写到文件")
    args = ap.parse_args()

    cfg = json.load(open(ROOT / "data" / "config.json", encoding="utf-8"))
    cfg["summary"] = dict(cfg.get("summary") or {})
    conn = sqlite3.connect("file:%s?mode=ro" %
                           str(ROOT / "data" / "news.db").replace("\\", "/"), uri=True)
    conn.row_factory = sqlite3.Row

    start, end = sm.day_range(args.day)
    day = time.strftime("%Y-%m-%d", time.localtime(start))
    items = sm.load_items(_Conn(conn), args.cat, start, end)
    print("领域 %s · %s · %d 条" % (args.cat, day, len(items)))
    if not items:
        print("该领域当天没有新闻。")
        return 1
    if len(items) < sm.MIN_ITEMS:
        print("条数不足 %d，线上会直接提示「不够成篇」，不调模型。" % sm.MIN_ITEMS)
        return 1

    pick_user = sm.build_pick_prompt(items, args.cat, day)
    print("阶段A 输入 %d 字" % len(pick_user))
    if args.dry:
        print(pick_user[:1500])
        return 0

    sc = cfg["summary"]
    t0 = time.time()
    sys_a = sm.SYS_PICK_ALL if args.cat == sm.ALL_CAT else sm.SYS_PICK
    reply, err = ask.call_model(cfg, sys_a, pick_user,
                                max_tokens=int(sc.get("pick_tokens") or 120),
                                timeout=float(sc.get("pick_timeout") or 45),
                                temperature=float(sc.get("pick_temp") or 0.2))
    if err:
        print("阶段A 失败：", err)
        return 2
    picks, lacking = sm.parse_picks(reply, len(items))
    print("阶段A 耗时 %.1fs → %s（缺正文 %s）" %
          (time.time() - t0, picks, lacking or "无"))
    if not picks:
        print("阶段A 未给出有效编号，回复原文：", repr(reply[:200]))
        return 2

    picked = [items[k - 1] for k in picks]
    write_user = sm.build_write_prompt(picked, args.cat, day, len(items))
    print("阶段B 输入 %d 字（%d 条要闻）" % (len(write_user), len(picked)))

    t1 = time.time()
    text, err = ask.call_model(cfg, sm._sys_write(args.cat), write_user,
                               max_tokens=int(sc.get("write_tokens") or 4200),
                               timeout=float(sc.get("write_timeout") or 150),
                               temperature=float(sc.get("write_temp") or 0.35))
    if err:
        print("阶段B 失败：", err)
        return 2
    body = sm.clean_model_text(text)
    print("阶段B 耗时 %.1fs，输出 %d 字（线上门槛 %d~%d）" %
          (time.time() - t1, len(body), sm.MIN_OK_CHARS, sm.MAX_OK_CHARS))
    bad = sm.check_len(body)
    if bad:
        print("!! 会被判为失败：" + bad)
    print("=" * 70)
    print(body)
    if args.out:
        Path(args.out).write_text(body, encoding="utf-8")
        print("\n[已写入 %s]" % args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
