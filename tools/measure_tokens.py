#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""实测「生成一份每日总结到底消耗多少 token」。

**不用估算**：接口在响应的 usage 里直接给了 input_tokens / output_tokens，
        这里把两阶段分别记下来，再按 DeepSeek 官方价目表折算成本。

用法:
    python tools/measure_tokens.py --usage         # 只查库内累计（不花钱）
    python tools/measure_tokens.py                 # 测 军事 / 财经 / all 三个领域
    python tools/measure_tokens.py --cats 军事,科技
    python tools/measure_tokens.py --day 2026-11-27

注意：每个领域 = 2 次真实调用（选材 + 撰写），会花钱。默认测 3 个领域 = 6 次。
结果**写库**（与线上同一条路径），所以测完这几篇的内容会被重写一遍。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import ask            # noqa: E402
import summary as sm  # noqa: E402


def run_one(store, cfg: dict, day: str, cat: str) -> dict:
    """照抄 summary.build 的两阶段，但记下每一步的 usage。"""
    start, end = sm.day_range(day)
    items = sm.load_items(store, cat, start, end)
    out = {"cat": cat, "n_items": len(items), "ok": False, "err": "",
           "a_in": 0, "a_out": 0, "b_in": 0, "b_out": 0,
           "a_cache": 0, "b_cache": 0,
           "a_chars": 0, "b_chars": 0, "body_chars": 0, "picked": 0}
    if len(items) < sm.MIN_ITEMS:
        out["err"] = "只有 %d 条，不够成篇" % len(items)
        return out

    sc = cfg.get("summary") or {}
    pick_user = sm.build_pick_prompt(items, cat, day)
    out["a_chars"] = len(pick_user)

    ua: dict = {}
    t0 = time.time()
    sys_a = sm.SYS_PICK_ALL if cat == sm.ALL_CAT else sm.SYS_PICK
    reply, err = ask.call_model(cfg, sys_a, pick_user, usage=ua,
                                max_tokens=int(sc.get("pick_tokens") or 120),
                                timeout=float(sc.get("pick_timeout") or 45),
                                temperature=float(sc.get("pick_temp") or 0.2))
    # **真实输入必须把缓存算进去**。Anthropic 协议的 input_tokens 只统计
    # 「未命中缓存」的那部分，命中部分单独放在 cache_read_input_tokens。
    # 只看 input_tokens 会把一份 2000 token 的输入误报成 144 —— 差一个数量级。
    out["a_in"] = (ua.get("input_tokens", 0) + ua.get("cache_read", 0)
                   + ua.get("cache_write", 0))
    out["a_cache"] = ua.get("cache_read", 0)
    out["a_out"] = ua.get("output_tokens", 0)
    out["a_sec"] = round(time.time() - t0, 1)
    if err:
        out["err"] = err
        return out
    picks, _ = sm.parse_picks(reply or "", len(items))
    if not picks:
        out["err"] = "选材没有有效编号"
        return out

    picked = [items[k - 1] for k in picks]
    write_user = sm.build_write_prompt(picked, cat, day, len(items))
    out["b_chars"] = len(write_user)
    out["picked"] = len(picked)

    ub: dict = {}
    t1 = time.time()
    text, err = ask.call_model(cfg, sm._sys_write(cat), write_user, usage=ub,
                               max_tokens=int(sc.get("write_tokens") or 4200),
                               timeout=float(sc.get("write_timeout") or 150),
                               temperature=float(sc.get("write_temp") or 0.35))
    out["b_in"] = (ub.get("input_tokens", 0) + ub.get("cache_read", 0)
                   + ub.get("cache_write", 0))
    out["b_cache"] = ub.get("cache_read", 0)
    out["b_out"] = ub.get("output_tokens", 0)
    out["b_sec"] = round(time.time() - t1, 1)
    if err:
        out["err"] = err
        return out

    body = sm.clean_model_text(text)
    bad = sm.check_len(body)
    if bad:
        out["err"] = bad
        return out
    out["body_chars"] = len(re.sub(r"\s", "", body))
    out["ok"] = True
    # 写库（与线上同一路径），顺带把用量记下来
    aid_map = [{"n": i, "id": it["id"], "title": it["title"][:60], "src": it["src"]}
               for i, it in enumerate(picked, 1)]
    store.save_summary(day, cat, body, len(items), sm.count_news(
        dict(sm.parse_sections(body)).get("要闻详述") or []),
        sm.model_name(cfg), 1, "", items=aid_map,
        tokens={"in_tokens": out["a_in"] + out["b_in"],
                "out_tokens": out["a_out"] + out["b_out"],
                "cache_tokens": out["a_cache"] + out["b_cache"]})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cats", default="军事,财经,all")
    ap.add_argument("--day", default="")
    ap.add_argument("--usage", action="store_true",
                    help="只打印库内累计用量与折算成本，不调模型")
    args = ap.parse_args()

    import app           # 复用正规的配置加载（含 summary 段合并与老配置迁移）
    from store import Store
    cfg = app.load_config()
    store = Store(ROOT / "data" / "news.db")
    day = args.day or sm.yesterday()

    if args.usage:
        u = store.token_usage()
        if not u["count"]:
            print("库里还没有带用量的记录（老记录在加列之前生成，值为 0）。")
            return 0
        # 价目：deepseek-flash，USD/1M token（官方 2026-11 价目）
        P_MISS, P_HIT, P_OUT, FX = 0.15, 0.003, 0.60, 7.1
        miss = u["in"] - u["cache"]
        c_off = (miss * P_MISS + u["cache"] * P_HIT + u["out"] * P_OUT) / 1e6 * FX
        c_peak = c_off * 2
        print("库内累计 %d 份总结" % u["count"])
        print("  输入 %d token（其中缓存命中 %d）· 输出 %d token · 合计 %d"
              % (u["in"], u["cache"], u["out"], u["in"] + u["out"]))
        print("  实测成本 ¥%.2f（平峰）~ ¥%.2f（高峰）" % (c_off, c_peak))
        print("  平均每份 %d token" % ((u["in"] + u["out"]) // max(1, u["count"])))
        return 0

    cats = [c.strip() for c in args.cats.split(",") if c.strip()]

    results = []
    for cat in cats:
        print("── 生成 %s（%s）..." % (cat, day), flush=True)
        r = run_one(store, cfg, day, cat)
        results.append(r)
        if r["ok"]:
            print("   %d 条 → %d 条要闻 · %d 字" % (r["n_items"], r["picked"], r["body_chars"]))
            print("   阶段A 输入 %d token（%d 字，其中缓存命中 %d）输出 %d token  %.1fs"
                  % (r["a_in"], r["a_chars"], r["a_cache"], r["a_out"], r["a_sec"]))
            print("   阶段B 输入 %d token（%d 字，其中缓存命中 %d）输出 %d token  %.1fs"
                  % (r["b_in"], r["b_chars"], r["b_cache"], r["b_out"], r["b_sec"]))
            print("   合计   %d token（入 %d + 出 %d）"
                  % (r["a_in"] + r["a_out"] + r["b_in"] + r["b_out"],
                     r["a_in"] + r["b_in"], r["a_out"] + r["b_out"]))
        else:
            print("   失败：%s" % r["err"])

    ok = [r for r in results if r["ok"]]
    print("\n" + "=" * 74)
    print("%-8s %5s %5s %8s %8s %8s %8s %8s" %
          ("领域", "条数", "要闻", "A入", "A出", "B入", "B出", "合计"))
    for r in results:
        tot = r["a_in"] + r["a_out"] + r["b_in"] + r["b_out"]
        print("%-8s %5d %5s %8s %8s %8s %8s %8s" % (
            r["cat"], r["n_items"], r["picked"] if r["ok"] else "-",
            r["a_in"] or "-", r["a_out"] or "-", r["b_in"] or "-",
            r["b_out"] or "-", tot or "-"))
    if ok:
        tin = sum(r["a_in"] + r["b_in"] for r in ok)
        tout = sum(r["a_out"] + r["b_out"] for r in ok)
        print("-" * 74)
        print("平均一份：入 %d token · 出 %d token · 合计 %d token"
              % (tin / len(ok), tout / len(ok), (tin + tout) / len(ok)))
    return 0 if len(ok) == len(results) else 2


if __name__ == "__main__":
    sys.exit(main())
