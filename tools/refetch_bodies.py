"""把「抓取失败」的文章重置为待补全，让后台重新走一遍。

什么时候需要
------------
`body_state=3` 表示「试过了、别再试」。这个标记一旦打上，后台预抓就不会再碰它。
但有两种情况值得重来：

1. **提取器修好了**。实测 2026-11-27 修了「段落内含 `<a>` 导致整段丢失」的 bug
   之后，卫星社 34 条里 32 条其实能提取，但库里的 3 标记拦住了重试。
2. **站点临时故障**（超时、502）。当时失败不代表现在也失败。

为什么不直接重置全部
--------------------
有 107 条是**站点侧反爬**（France 24 / Moscow Times / 联合国 / 开源中国
对非浏览器请求返回 403/406/空壳页）。重置它们只会让后台反复去打这些站，
既浪费时间也不礼貌。所以默认按源精确重置。

用法
----
    python tools/refetch_bodies.py                      # 看各源 state=3 的分布
    python tools/refetch_bodies.py --source sputnik-cn  # 预览该源会重置哪些
    python tools/refetch_bodies.py --source sputnik-cn --yes   # 真的重置
    python tools/refetch_bodies.py --blank-only --yes   # 只重置「点开是空白页」的

重置只是把 `body_state` 改回 0，**不动 body 内容** —— 后台重抓成功才替换，
失败则保留原样并重新记 3，所以反复跑也不会丢数据。
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import app              # noqa: E402
from store import Store  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="重置抓取失败的文章，让后台重试")
    ap.add_argument("--source", default="", help="只处理这个源 id（留空=全部）")
    ap.add_argument("--limit", type=int, default=0, help="最多重置多少条（0=不限）")
    ap.add_argument("--blank-only", action="store_true",
                    help="只重置 body 为空（点开是空白页）的条目")
    ap.add_argument("--yes", action="store_true", help="真的写库（默认只预览）")
    args = ap.parse_args()

    store = Store(app.DB_FILE)

    where = "shadow=0 AND body_state=3"
    params: list = []
    if args.source:
        where += " AND source_id=?"
        params.append(args.source)
    if args.blank_only:
        where += " AND COALESCE(LENGTH(body),0)=0"

    rows = store.conn.execute(
        "SELECT id, source_id, title, url, LENGTH(body) bl FROM articles"
        " WHERE " + where + " ORDER BY published_at DESC", params).fetchall()

    if not rows:
        print("没有符合条件的条目（state=3）。")
        return 0

    if args.limit:
        rows = rows[:args.limit]

    cnt = Counter(r["source_id"] for r in rows)
    print("待重置 %d 条，按源分布：" % len(rows))
    for sid, n in cnt.most_common():
        print("  %-20s %4d" % (sid, n))

    print("\n明细（前 20 条）：")
    for r in rows[:20]:
        blank = "空白" if not r["bl"] else "%d字" % r["bl"]
        print("  [%-16s %s] %s" % (r["source_id"][:16], blank, r["title"][:44]))
    if len(rows) > 20:
        print("  …… 另有 %d 条" % (len(rows) - 20))

    if not args.yes:
        print("\n以上是预览。确认无误后加 --yes 执行。")
        print("提示：站点反爬的源（france24 / moscowtimes / un-news / oschina）"
              "重抓也没用，建议不重置。")
        return 0

    for r in rows:
        store.conn.execute(
            "UPDATE articles SET body_state=0 WHERE id=?", (r["id"],))
    store.conn.commit()
    print("\n已重置 %d 条为待补全（state=0）。后台预抓会在后续几轮里陆续处理。" % len(rows))
    print("进度可看服务日志里的 [body] 行，或直接用 tools/selftest.py 无关。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
