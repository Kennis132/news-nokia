#!/usr/bin/env python3
"""新闻源健康巡检。

遍历 data/config.json 里的所有源，输出一行一源的体检结果：
状态码 / 响应体积 / 条目数 / 最新条目时间 / feed 是否自带全文 / 含图比例 / 判级。

    python tools/feed_probe.py                 # 只测启用中的源
    python tools/feed_probe.py --all           # 连停用的也测
    python tools/feed_probe.py --id ithome     # 只测一个
    python tools/feed_probe.py --json          # 输出 JSON（便于脚本消费）
    python tools/feed_probe.py --url https://example.com/rss.xml   # 测配置外的候选源
    python tools/feed_probe.py --url-file cands.txt                # 批量测，一行一个
                                                                   # 支持 "名称 = URL" 写法

判级
    OK    最新条目在 24 小时内
    STALE 最新条目超过 24 小时（源可能停更）
    DEAD  请求失败 / 解析失败 / 无条目

用途：中文新闻源的 RSS 生命周期普遍只有一两年（本项目实测人民网停更在 2025-06，
新华网返回的是 2022 年的陈旧页），定期跑一次比事后发现"怎么没新闻了"划算得多。
退出码：有 DEAD 源时为 1。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import compat        # noqa: E402
import feeds         # noqa: E402

CONFIG_FILE = ROOT / "data" / "config.json"


def probe(src: dict, timeout: float, proxy: str) -> dict:
    out = {"id": src["id"], "name": src.get("name", src["id"]),
           "url": src["url"], "level": "DEAD", "status": "", "kb": 0,
           "items": 0, "latest": 0, "fulltext": False, "img_ratio": 0.0,
           "note": "", "samples": []}
    t0 = time.time()
    try:
        status, raw, headers = feeds.http_get(src["url"], timeout=timeout, proxy=proxy)
    except feeds.FeedError as exc:
        out["status"] = exc.status
        out["note"] = "请求失败"
        return out
    except Exception as exc:                     # noqa: BLE001
        out["status"] = type(exc).__name__
        out["note"] = str(exc)[:40]
        return out

    out["status"] = str(status)
    out["kb"] = len(raw) // 1024
    out["elapsed"] = round(time.time() - t0, 1)
    try:
        items = feeds.parse_feed(raw, src["id"], src["url"])
    except feeds.FeedError as exc:
        out["status"] = exc.status
        out["note"] = "解析失败"
        return out

    out["items"] = len(items)
    if not items:
        out["note"] = "无条目"
        return out

    newest = max(i["published_at"] for i in items)
    out["latest"] = newest
    out["fulltext"] = any(i.get("body_state") == 1 for i in items)
    out["img_ratio"] = round(
        sum(1 for i in items if i.get("imgs")) / len(items), 2)
    out["samples"] = [i["title"][:40] for i in items[:3]]
    age_h = (time.time() - newest) / 3600
    out["age_h"] = round(age_h, 1)
    if age_h <= 24:
        out["level"] = "OK"
    elif age_h <= 24 * 7:
        out["level"] = "STALE"
        out["note"] = "最新条目已 %.0f 小时前" % age_h
    else:
        out["level"] = "STALE"
        out["note"] = "疑似停更，最新条目 %.0f 天前" % (age_h / 24)
    return out


def _parse_candidates(args) -> list[dict]:
    """把 --url / --url-file 的候选整理成 probe() 认识的源字典。"""
    lines: list[str] = list(args.url or [])
    for path in (args.url_file or []):
        try:
            text = Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            print("读取候选列表失败：%s" % exc)
            continue
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                lines.append(line)

    out: list[dict] = []
    for raw in lines:
        name, url = "", raw.strip()
        for sep in ("=", "|", "\t"):
            if sep in raw:
                head, tail = raw.split(sep, 1)
                if tail.strip().startswith("http"):
                    name, url = head.strip(), tail.strip()
                break
        if not url.startswith("http"):
            continue
        out.append({"id": name or url, "name": name or url, "url": url})
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="新闻源健康巡检")
    ap.add_argument("--all", action="store_true", help="包含已停用的源")
    ap.add_argument("--id", default="", help="只测指定源 id")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--timeout", type=float, default=10.0)
    ap.add_argument("--url", action="append", help="测配置外的候选源，可重复")
    ap.add_argument("--url-file", action="append", help="候选源清单文件，一行一个")
    ap.add_argument("--samples", action="store_true", help="额外打印前 3 条标题")
    args = ap.parse_args()

    cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    candidates = _parse_candidates(args)
    if candidates:
        sources = candidates
    else:
        sources = cfg.get("sources") or []
        if args.id:
            sources = [s for s in sources if s["id"] == args.id]
        elif not args.all:
            sources = [s for s in sources if s.get("enabled", True)]
    if not sources:
        print("没有可测的源")
        return 1

    with ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(lambda s: probe(s, args.timeout, cfg.get("proxy", "")), sources))

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        print("=" * 78)
        print("  新闻源巡检  %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
        print("=" * 78)
        print("  %-14s %-6s %-8s %6s %5s %-14s %-5s %s"
              % ("源", "判级", "状态", "体积", "条目", "最新条目", "全文", "备注"))
        print("-" * 78)
        for r in results:
            latest = time.strftime("%m-%d %H:%M", time.localtime(r["latest"])) if r["latest"] else "-"
            print("  %-14s %-6s %-8s %5dK %5d %-14s %-5s %s"
                  % (r["name"][:12], r["level"], r["status"], r["kb"], r["items"],
                     latest, "是" if r["fulltext"] else "否",
                     r["note"] or ("含图 %.0f%%" % (r["img_ratio"] * 100))))
            if args.samples:
                for t in r.get("samples") or []:
                    print("        · %s" % t)
        print("-" * 78)
        ok = sum(1 for r in results if r["level"] == "OK")
        stale = sum(1 for r in results if r["level"] == "STALE")
        dead = sum(1 for r in results if r["level"] == "DEAD")
        print("  合计 %d 源：正常 %d / 停更 %d / 失效 %d" % (len(results), ok, stale, dead))
        print("=" * 78)

    return 1 if any(r["level"] == "DEAD" for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
