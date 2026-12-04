#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""按源审计并清洗库内正文（一次性维护工具）。

做三件事，默认全部只预览：
  1. tails  : 用 extract.clean_body 清掉正文里的模板尾巴
              （「本文来自华尔街见闻，欢迎下载APP查看更多」「… appeared first on …」等）
  2. paywall: 把只剩订阅文案的正文退回 feed 摘要，并记 state=3（不再重抓）
  3. reset  : 把 config 里 feed_body=summary 的源里 state=1 的条目改回 state=0，
              让后台重新抓原文（这些源的 feed 只是摘要，旧判据误判成了全文）

用法:
    python tools/clean_bodies.py                # 预览（不改库）
    python tools/clean_bodies.py --yes          # 执行
    python tools/clean_bodies.py --only tails   # 只做其中一项
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import extract                    # noqa: E402
from store import Store            # noqa: E402

CONFIG = ROOT / "data" / "config.json"


def load_cfg():
    with open(CONFIG, encoding="utf-8") as f:
        return json.load(f)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--only", default="", help="tails / paywall / reset / dedupe / imgs，逗号分隔")
    ap.add_argument("--show", type=int, default=5)
    args = ap.parse_args()
    todo = set(x for x in args.only.split(",") if x) or {"tails", "paywall", "reset", "dedupe"}
    cfg = load_cfg()
    store = Store(ROOT / "data" / "news.db")
    conn = store.conn

    # ---- 1. 清模板尾巴 -------------------------------------------------
    if "tails" in todo:
        rows = conn.execute(
            "SELECT id, source_id, body FROM articles"
            " WHERE COALESCE(LENGTH(body),0)>0").fetchall()
        changed = []
        for r in rows:
            old = r["body"]
            new = extract.clean_body(old)
            if new != old:
                changed.append((r["id"], r["source_id"], len(old), len(new), old, new))
        print("[tails] 需要清洗 %d / %d 条" % (len(changed), len(rows)))
        for cid, sid, lo, ln, old, new in changed[:args.show]:
            print("  %-16s %d->%d  %s" % (sid, lo, ln, new[-50:].replace("\n", " / ")))
        if args.yes and changed:
            for cid, sid, lo, ln, old, new in changed:
                conn.execute("UPDATE articles SET body=? WHERE id=?", (new, cid))
            conn.commit()
            print("  已更新 %d 条" % len(changed))

    # ---- 2. 付费墙正文退回摘要 -----------------------------------------
    if "paywall" in todo:
        rows = conn.execute(
            "SELECT id, source_id, title, summary, body FROM articles"
            " WHERE COALESCE(LENGTH(body),0)>0").fetchall()
        bad = [r for r in rows
               if extract.is_paywall(r["body"])
               or extract.is_paywall(extract.clean_body(r["body"]))]
        print("[paywall] 命中 %d 条" % len(bad))
        for r in bad[:args.show]:
            print("  %-16s %s" % (r["source_id"], (r["body"] or "")[:60].replace("\n", " / ")))
        if args.yes and bad:
            for r in bad:
                conn.execute(
                    "UPDATE articles SET body=?, body_state=3 WHERE id=?",
                    (extract.clean_body(r["summary"] or ""), r["id"]))
            conn.commit()
            print("  已退回摘要 %d 条" % len(bad))

    # ---- 3. 误判为全文的摘要源改回待抓 ----------------------------------
    if "reset" in todo:
        sids = [s["id"] for s in cfg.get("sources") or []
                if s.get("feed_body") == "summary"]
        print("[reset] 强制抓原文的源: %s" % ", ".join(sids))
        total = 0
        for sid in sids:
            n = conn.execute(
                "SELECT COUNT(*) FROM articles WHERE source_id=? AND shadow=0"
                " AND body_state=1", (sid,)).fetchone()[0]
            if n:
                print("  %-16s state=1 %d 条" % (sid, n))
            total += n
        print("  合计 %d 条将重置为 state=0" % total)
        if args.yes and total:
            for sid in sids:
                conn.execute(
                    "UPDATE articles SET body_state=0 WHERE source_id=? AND shadow=0"
                    " AND body_state=1", (sid,))
            conn.commit()
            print("  已重置")

    # ---- 4. 同源同正文去重（Al-Monitor 的 5 个 slug 指向同一篇）-------------
    if "dedupe" in todo:
        rows = conn.execute(
            "SELECT id, source_id, body FROM articles"
            " WHERE shadow=0 AND COALESCE(LENGTH(body),0)>=150").fetchall()
        seen: dict = {}
        hidden = []
        for r in rows:
            key = (r["source_id"], r["body"])
            if key in seen:
                hidden.append((r["id"], r["source_id"]))
            else:
                seen[key] = r["id"]
        print("[dedupe] 同源同正文的重复条目 %d 条" % len(hidden))
        for hid, sid in hidden[:args.show]:
            print("  %s %s" % (sid, hid))
        if args.yes and hidden:
            for hid, sid in hidden:
                conn.execute("UPDATE articles SET shadow=1 WHERE id=?", (hid,))
            conn.commit()
            print("  已隐藏 %d 条" % len(hidden))

    # ---- 5. 清掉存量里已入库的无关图片 ------------------------------------
    # 2026-12-04 扩充了 BAD_IMAGE（qr-code / wechat / license）与尺寸变体去重，
    # 但那只影响**新抓**的文章；旧文章里已经存着的二维码、分享图、同一张图的
    # 缩略副本还在，用户点开照样白占图位。这里按新规则就地过滤 img_json，
    # 不需要联网重抓。
    if "imgs" in todo:
        rows = conn.execute(
            "SELECT id, source_id, url, img_json FROM articles"
            " WHERE shadow=0 AND COALESCE(img_json,'') NOT IN ('', '[]')").fetchall()
        changed = []
        for r in rows:
            try:
                imgs = json.loads(r["img_json"] or "[]")
            except (ValueError, TypeError):
                continue
            if not isinstance(imgs, list):
                continue
            kept, seen = [], {}
            for it in imgs:
                u = (it or {}).get("u") or ""
                if not u or extract._norm_image_url(u, r["url"] or "") == "":
                    continue          # 命中黑名单：二维码/分享图/装饰图/缩略副本
                key = extract._img_key(u)
                if key in seen:
                    # 同一张图的尺寸变体只留一张，优先保留不带尺寸后缀的原图
                    old_i = seen[key]
                    if (extract._is_sized(kept[old_i]["u"])
                            and not extract._is_sized(u)):
                        kept[old_i] = it
                    continue
                seen[key] = len(kept)
                kept.append(it)
            if len(kept) != len(imgs):
                changed.append((r["id"], r["source_id"], len(imgs), len(kept), kept,
                                [i.get("u", "") for i in imgs if i not in kept]))
        print("[imgs] 需要清图 %d / %d 条" % (len(changed), len(rows)))
        for cid, sid, lo, ln, _k, dropped in changed[:args.show]:
            print("  %-16s %d->%d  去掉 %s" % (
                sid, lo, ln, (dropped[0].rsplit("/", 1)[-1][:34] if dropped else "")))
        if args.yes and changed:
            for cid, sid, lo, ln, kept, _d in changed:
                conn.execute("UPDATE articles SET img_json=? WHERE id=?",
                             (json.dumps(kept, ensure_ascii=False), cid))
            conn.commit()
            print("  已清理 %d 条" % len(changed))

    if not args.yes:
        print("\n以上是预览。加 --yes 执行。提醒：先停/重启服务，避免旧进程写回脏数据。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
