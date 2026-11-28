"""news-nokia · 多源新闻浏览页（Nokia 220 4G / Opera Mini 兼容）

零 JS、服务端渲染、纯表单 POST + 302（PRG）。
页面只读 SQLite 缓存，抓取在后台线程完成，绝不把功能机卡在联网上。

用法：
    python src/app.py --host 127.0.0.1 --port 8300
    python src/app.py --refresh        # 启动后立刻同步抓一轮再服务
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

# 版本闸门必须放在「导入本项目其它模块之前」：classify.py 用了模块级的
# `list[tuple[str, ...]]` 注解且没有 future 导入，在 3.8 上 import 时就抛
# TypeError。那种报错完全看不出是版本问题，所以先在这拦住并说清楚。
if sys.version_info < (3, 10):
    sys.stderr.write(
        "[错误] 需要 Python 3.10 或更高版本，当前是 %d.%d.%d。\n"
        "       装好新版本后用 `py -3.12 -m src.app` 或双击 start.bat 启动。\n"
        % (sys.version_info[0], sys.version_info[1], sys.version_info[2]))
    raise SystemExit(2)

import ai_classify                 # noqa: E402
import ask                         # noqa: E402
import summary                     # noqa: E402
import extract                     # noqa: E402
import feeds                       # noqa: E402
import imgproc                     # noqa: E402
import render                      # noqa: E402
import translate                   # noqa: E402
from compat import (               # noqa: E402
    build_cookie, build_opener, esc, host_allowed, is_private_host, parse_cookies,
    url_host, window_start,
)
from store import Store, spread_sources   # noqa: E402

# ---------------------------------------------------------------- 路径与常量

BASE_DIR = Path(__file__).resolve().parent
ROOT_DIR = BASE_DIR.parent
# 允许自测把数据目录指到临时目录，避免污染真实库（生产环境不设此变量即可）
DATA_DIR = Path(os.environ.get("NEWS_DATA_DIR") or (ROOT_DIR / "data"))
CONFIG_FILE = DATA_DIR / "config.json"
DB_FILE = DATA_DIR / "news.db"
IMG_DIR = DATA_DIR / "img"

UID_RE = re.compile(r"^[a-f0-9]{32}$")
IMG_RE = re.compile(r"^[a-f0-9]{12}\.(jpg|jpeg|png|webp|gif|bmp)$")
BACK_RE = re.compile(r"^/[^/\s][^\s]*$")

# 单实例锁的句柄必须挂在模块级：一旦被 GC 回收，锁就跟着释放了。
_INSTANCE_LOCK = None


def _pos_int(qs: dict, key: str) -> int:
    """从 query 里取正整数。地址栏被手改成 abc 时不该整页 500。"""
    try:
        return max(1, int((qs.get(key) or ["1"])[0] or 1))
    except (TypeError, ValueError):
        return 1

UID_COOKIE = "nwsid"
AUTH_COOKIE = "nwauth"
COOKIE_MAX_AGE = 60 * 60 * 24 * 365
# 单张插图的体积上限。原来是 300KB，实测 ithome 的原图常 800KB+、infoq/360buyimg
# 400KB，全部被丢成「取不到」—— 页面上就是一串破图。功能机屏幕只有 220px 宽，
# 图再大也会被 Opera 转码器重压，服务端这段只是中转，本地取 400KB 只要 0.06 秒，
# 放到 2.5MB 覆盖现有全部实测图片（最大 2.33MB），代价仅是转发流量。
MAX_IMG_BYTES = 2560 * 1024
IMG_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

DEFAULT_CONFIG = {
    "port": 8300,
    "access_code": "",
    "proxy": "",
    "fetch_timeout": 8,
    "ttl": {"综合": 600, "科技": 1200, "财经": 600, "国际": 900, "社会": 900},
    "page_size": 20,
    "fetch_article": True,
    "img_allow_hosts": [],
    # 图片缓存上限（MB）。文章只留 7 天，过期的图会变成孤儿被清掉；
    # 这个上限兜住「7 天内全是 2.5MB 大图」的极端情况。
    "img_cache_mb": 300,
    # 服务端缩图：把原图压到手机宽度再下发。
    # **这是让图在 Opera Mini 上真正显示出来的关键**：转码器拿到几百 KB 的原图时
    # 会转不完，只保留占位块（尺寸+平均色）不下发数据，手机上就是「同尺寸单色块」。
    # 缩到 220px 后单张约 12KB，转码器轻松处理完。
    "img_max_width": 220,       # 与 <img width="220"> 一致
    "img_quality": 80,          # JPEG 质量
    "img_shrink_over": 61440,   # 超过 60KB 才缩（小图不动，避免无谓lossy重压）
    "sources": [],
    # AI 每日总结。api_key 留空时复用顶层 api_key（两处任一有值即可）。
    "summary": {
        "enabled": True,
        "api_key": "",
        "api_url": "https://api.deepseek.com/anthropic/v1/messages",
        "model": "deepseek-flash",
        # 阶段 A 只需吐一行编号，120 token 足够；温度压低求稳定。
        "pick_tokens": 120,
        "pick_timeout": 45,
        "pick_temp": 0.2,
        # 阶段 B 要写 2000~3500 字，按中文约 1.5 字/token 估 4200 足够；
        # 150 秒上限与实测 14 秒留了 10 倍余量（外网抖动时真的会慢）。
        "write_tokens": 4200,
        "write_timeout": 150,
        "write_temp": 0.35,
        # 后台是否预生成「昨日」各领域：开着一开就有人能秒开，
        # 关掉则全部按需生成（省调用，但第一次点要等 15 秒）。
        "prefetch": True,
        # 预生成白名单：只对这些领域自动生成，「all」代表全部要闻。
        # 名单外的领域不自动做，但**点开仍可现生成**（能力不砍，只是不预花钱）。
        # 实测 12 领域+全部要闻 147,124 token/天，只留这四项 55,594（省 62%）。
        # 留空表示不限（升级前的行为），见 summary.whitelist()。
        "cats": ["国际", "数码", "军事", "all"],
        # 后台每次循环最多补生成几个领域：一次 15 秒，12 个领域十几分钟备齐。
        "batch": 2,
        # 每天每个领域最多允许点几次「重新生成」，防止把模型当免费算力用。
        "regen_per_day": 2,
    },
    # 外文翻译。api_key 与问答共用 ask.api_key，不单独配。
    "translate": {
        "enabled": True,
        "max_chars": 3500,
        "max_tokens": 3000,
        "timeout": 22,
        "daily_quota": 0,
    },
    # AI 分类：只发标题，不发正文。只处理「关键词判不出、靠源分类兜底」的条目。
    "ai_classify": {
        "enabled": True,
        "batch": 20,            # 一次送多少条标题
        "max_tokens": 320,
        "timeout": 20,
        "daily_quota": 0,       # 0 = 不限次数
    },
    # 后台预抓正文：把「只有 feed 摘要」的条目补成全文，用户点开时秒开。
    # 不预抓的话，功能机上每次点开都要等 3~10 秒抓原文页。
    "prefetch": {
        "enabled": True,
        "batch": 6,             # 每 30 秒抓几条（6 条 ≈ 十几秒，不会压满带宽）
        "hours": 48,            # 只补最近 48 小时的，旧闻没人读
    },
}

_ARTICLES: dict[str, object] = {"store": None, "cfg": None}


def home_only(f: str, q: str, only_star: bool, only_unread: bool,
              source_id: str) -> bool:
    """当前列表是否只取「进首页」的源。

    外文源（英文军事/国际）默认 home=false：它们更新快、条数多，混进首页会把
    中文内容挤下去，而 240px 屏上英文长标题要折四五行，读起来很累。
    但用户主动找东西时（搜索 / 收藏 / 未读 / 单看某个源）必须能碰到它们，
    否则等于「存在但找不到」。
    """
    return (f == "all" and not q and not only_star
            and not only_unread and not source_id)


# ---------------------------------------------------------------- 配置

def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    # 新机首次运行：发布包里只有 config.example.json，没有 data/config.json。
    # 不在这里补一份的话 `sources` 为空 —— 服务能起来、页面能打开，但一条新闻
    # 都没有，看起来就像坏了。补一份后 37 个源立刻可用（api_key 为空，
    # 问答/翻译会提示去配置，不会报错）。
    if not CONFIG_FILE.exists():
        example = ROOT_DIR / "config.example.json"
        if example.exists():
            try:
                DATA_DIR.mkdir(parents=True, exist_ok=True)
                CONFIG_FILE.write_bytes(example.read_bytes())
                sys.stderr.write("[init] 首次运行，已从 config.example.json 生成配置文件\n")
            except Exception as exc:              # noqa: BLE001
                sys.stderr.write("[warn] 生成默认配置失败：%s\n" % exc)
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
            cfg.update(json.load(fh))
    except FileNotFoundError:
        pass
    except Exception as exc:                     # noqa: BLE001
        sys.stderr.write("[warn] 配置读取失败：%s\n" % exc)
    cfg["ttl"] = dict(DEFAULT_CONFIG["ttl"], **(cfg.get("ttl") or {}))
    # 嵌套段也要合并：用户只写了 api_key 时，timeout/model 不能丢。
    # 老配置只有 `ask` 段（问AI 时代）：把 key/model/api_url 迁到 summary，
    # 否则升上来的机器「每日总结」会因为没 key 而静默不可用。
    _old_ask = cfg.get("ask") or {}
    _sm = dict(DEFAULT_CONFIG["summary"], **(cfg.get("summary") or {}))
    for _k in ("api_key", "api_url", "model"):
        if not _sm.get(_k) and _old_ask.get(_k):
            _sm[_k] = _old_ask[_k]
    cfg["summary"] = _sm
    cfg.pop("ask", None)     # 问AI 已下线，不再有这一段
    cfg["translate"] = dict(DEFAULT_CONFIG["translate"],
                            **(cfg.get("translate") or {}))
    cfg["ai_classify"] = dict(DEFAULT_CONFIG["ai_classify"],
                              **(cfg.get("ai_classify") or {}))
    cfg["prefetch"] = dict(DEFAULT_CONFIG["prefetch"],
                           **(cfg.get("prefetch") or {}))
    return cfg


def sync_sources(store: Store, cfg: dict) -> None:
    for src in cfg.get("sources") or []:
        if src.get("id") and src.get("url"):
            store.upsert_source(src)


# ---------------------------------------------------------------- 抓取

def _fetch_article_body(cfg: dict, row) -> tuple[str, list[dict], str]:
    """抓原文页并提正文。返回 (正文, 插图, 标记)，标记为 "paywall" 表示遇到付费墙。

    抓两次：网络抖动（TLS 重置、临时超时）在抓第三方站点时很常见，
    实测同一条界面新闻第一次失败、第二次就 200。重试一次的代价是 0.1 秒，
    而不重试的代价是这条文章永远记成 state=3（放弃），正文再也补不上。
    """
    status, raw = 0, b""
    hint = ""
    extra: dict = {}
    ua = ""
    for src in cfg.get("sources") or []:
        if src.get("id") == row["source_id"]:
            hint = src.get("content_selector", "")
            extra = src.get("fetch_headers") or {}
            ua = src.get("fetch_ua") or ""
            break
    if ua:
        extra = dict(extra, **{"User-Agent": ua})
    for attempt in range(2):
        try:
            # 用浏览器的 Accept：`http_get` 默认发的是 RSS 的
            # `application/rss+xml, application/xml`，拿它去请求**文章页**会让
            # 部分站点（按 UA/Accept 做分流的）返回非 HTML 或直接 403。
            status, raw, _ = feeds.http_get(
                row["url"], timeout=10, proxy=cfg.get("proxy", ""),
                limit=3 * 1024 * 1024, accept=feeds.ACCEPT_HTML, headers=extra)
        except Exception:                        # noqa: BLE001
            status, raw = 0, b""
        if status == 200 and raw:
            break
        if attempt == 0:
            time.sleep(0.4)
    if status != 200 or not raw:
        return "", [], ""
    html = None
    for enc in ("utf-8", "gbk", "gb18030"):
        try:
            html = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if html is None:
        html = raw.decode("utf-8", "replace")
    try:
        title = row["title"]
    except (KeyError, IndexError):
        title = ""
    body, imgs = extract.extract_article(html, row["url"], hint, title=title)
    # 付费墙：Al-Monitor 的付费文章整页只剩「This one's on us… $2/week」，
    # 抓下来当正文等于把订阅广告展示给用户。判空后由调用方退回 feed 摘要。
    # **必须在 clean_body 之前判**：clean_body 会把「$2/week」那行当模板剪掉，
    # 剩下 45 字的「This one's on us. / The story doesn't end here.」就不再命中。
    if extract.is_paywall(body):
        return "", [], "paywall"
    return extract.clean_body(body), imgs, ""


def _has_selector(cfg: dict, row) -> bool:
    """这个源是否配了 content_selector（正文位置已知，抓取结果更可信）。"""
    for src in cfg.get("sources") or []:
        if src.get("id") == row["source_id"]:
            return bool((src.get("content_selector") or "").strip())
    return False


def _body_worth_keeping(new: str, old: str, trusted: bool = False) -> bool:
    """抓回来的正文是否值得替换掉现有的。

    主判据是「**不比现有的短**」，不是「更长」：界面新闻的大量短讯，
    feed 摘要与原文正文长度基本相同（都只有一两句话），
    要求严格更长会把它们全判成失败，每轮重复去抓同一个站。

    但**质量优先于长度**：旧的虽然更长，如果明显掺了推荐位
    （「… 3小时前」）或版权声明，就该用短而干净的新版替换。
    实测 3 条界面快讯就是「正文 + 两条推荐位」共 110 字，
    修好提取器后新抓的只有 50 字纯正文，却被长度规则挡住、脏内容一直留着。

    真正的防护仍在：抓回来的明显更短且旧的也干净（登录墙、跳转页、另一篇文章）
    就保留原有正文。

    `trusted=True` 表示这个源配了 content_selector（站点已经明确告诉我们正文在哪）。
    这时旧正文是通用打分抓的、通常掺着页脚/广告，新版即使短一半也算改进 ——
    前提是仍有一半以上的长度，防止 selector 配错抓到别的区块。
    """
    n, o = len((new or "").strip()), len((old or "").strip())
    if n >= o:
        return True
    if trusted and n >= max(200, o * 0.2):
        # 配了 selector 的源：旧正文是通用打分抓的，常把评论区/广告算进去
        # （SOFREP 一篇 5200 字的文章，通用抓取给 11200 字，多出来的是洗车袋广告
        # 和读者评论）。这时新版短得多也是对的。
        # 只保留一个下限：少于 200 字说明 selector 配错、抓到了标题或图注。
        return True
    return extract.body_has_junk(old)


def ensure_body(store: Store, cfg: dict, row) -> object:
    """正文不足时抓一次原文；成功与否都落库，避免重复抓。"""
    if row["body_state"] in (1, 2):
        return row
    if not cfg.get("fetch_article", True):
        return row
    body, imgs, flag = _fetch_article_body(cfg, row)
    if flag == "paywall" and not (row["body"] or row["summary"]):
        # 付费墙 + feed 连摘要都没给：改什么都不显示，不如不进列表
        store.hide(row["id"])
        return store.get(row["id"])
    if body and _body_worth_keeping(body, row["body"], _has_selector(cfg, row)):
        store.set_body(row["id"], body, imgs, 2)
    elif body:
        # 抓到的比现有的还短/差不多 —— 说明抓错了页面（登录墙、跳转页）。
        # 保留现有正文，直接记 3 不再重试，免得每次点开都白等几秒。
        store.set_body(row["id"], (row["body"] or row["summary"] or ""), [], 3)
    else:
        # 抓不到也**保留 feed 原来的正文**，不要用 summary 覆盖。
        # 原来这里无条件写 summary，结果是：本来 feed 给了 400 字摘要的源
        # （France 24 / Al-Monitor），抓原文失败后正文反而变短了 —— 越修越差。
        # 保留旧内容时顺手按整行去重：有的源把同一条图注写了 5 遍
        store.set_body(row["id"], extract.dedupe_lines(
            row["body"] or row["summary"] or ""), [], 3)
    return store.get(row["id"])


def run_body_prefetch(store: Store, cfg: dict, limit: int = 0) -> dict:
    """后台预抓正文：把 state=0（只有 feed 摘要）的条目补成全文。

    为什么要预抓而不是等点开（方案 B）：功能机上一篇文章从点击到显示要
    3~10 秒（抓原文页 + 提取），这是纯粹的等待。放到后台每轮吃一小批，
    用户点开时正文已经在库里，秒开。

    限量是关键：库里可能积压上千条 state=0，一次全跑要几十分钟、也把源站
    当靶子打。每 30 秒一批，十几分钟自然追上。

    只处理最近 N 小时内的：一周前的旧闻没人会读，抓了也是白费流量。
    """
    pcfg = cfg.get("prefetch") or {}
    stat = {"called": 0, "updated": 0, "failed": 0, "skipped": ""}
    if not pcfg.get("enabled", True):
        stat["skipped"] = "disabled"
        return stat
    batch = int(limit or pcfg.get("batch") or 6)
    hours = int(pcfg.get("hours") or 48)
    rows = store.body_candidates(batch, hours)
    if not rows:
        stat["skipped"] = "no-candidate"
        return stat
    for row in rows:
        try:
            body, imgs, flag = _fetch_article_body(cfg, row)
        except Exception:                        # noqa: BLE001
            body, imgs, flag = "", [], ""
        if body and _body_worth_keeping(body, row["body"], _has_selector(cfg, row)):
            store.set_body(row["id"], body, imgs, 2)
            stat["updated"] += 1
        else:
            # 抓不到（或抓回来的比现有的还短）就保留现有内容并记 3，
            # 否则每轮都会重新排队打同一个站。保留时按整行去重。
            store.set_body(row["id"], extract.dedupe_lines(
                row["body"] or row["summary"] or ""), [], 3)
            stat["failed"] += 1
    stat["called"] = len(rows)
    return stat


def refresh_one(store: Store, cfg: dict, row) -> tuple[str, str]:
    try:
        src = {"id": row["id"], "url": row["url"], "name": row["name"],
               "etag": row["etag"], "last_modified": row["last_modified"]}
        # 单源入库条数上限：卫星社一次吐 100 条、英文源更新又快，
        # 不设上限会让一个源把整天的列表铺满
        if "limit_items" in row.keys():
            src["limit_items"] = row["limit_items"]
        # 「feed 内容即全文」的源（Solidot / 联合国新闻 / 开源中国）
        if "feed_full" in row.keys():
            src["feed_full"] = row["feed_full"]
        # feed_body 只在 config.json 里（不进 DB）：summary/full 的按源强制判据
        for s in cfg.get("sources") or []:
            if s.get("id") == row["id"]:
                if s.get("feed_body"):
                    src["feed_body"] = s["feed_body"]
                break
        status = feeds.refresh_source(store, src, cfg)
        return row["id"], status
    except Exception as exc:                     # noqa: BLE001
        store.mark_fetch(row["id"], "error_%s" % type(exc).__name__, ok=False)
        return row["id"], "error"


# 抓取并发数。原来是写死的 4：慢源拖住整轮，一轮跑不完 30 个源。
# 取核数的一半（至少 4、至多 8）——抓取是网络 I/O 等待为主，不需要占满核，
# 但写库是串行的（Store 一把锁），开太多只是在锁上排队。
REFRESH_WORKERS = max(4, min(8, (os.cpu_count() or 4)))


def refresh_round(store: Store, cfg: dict, *, force: bool = False,
                  max_priority: int = 99, budget: float = 12.0) -> dict:
    """抓一轮。并发数按 CPU 核数自适应，整体预算 budget 秒，超时就返回已完成的。

    收尾时做一次去重：入库时的判重挡不住「同一条新闻被两个源在不同线程里
    同时插入」的情况（彼此都还没提交，谁也看不到谁），只能在写入结束后统一合并。

    两条必须守住的规矩：
    ① **没有源到期就直接返回**，不跑去重 —— 去重要扫库，空转跑一遍纯属浪费；
    ② **本轮没有任何 ok 入库也不去重** —— 没新数据进来就不可能有新的竞态重复。
    """
    due = store.due_sources(cfg["ttl"], force=force, max_priority=max_priority)
    result = {"tried": len(due), "ok": 0, "fail": 0, "merged": 0}
    if not due:
        return result

    # 不能再用 `with ThreadPoolExecutor(...)`：上下文退出时 shutdown(wait=True)
    # 会把 as_completed 已经超时的 future 全部等完。单源 8s × 2 次重试、并发跑
    # 28~34 个源时，一轮实际要 100 秒以上，而循环间隔只有 30 秒 —— 后面的正文
    # 预抓 / AI 分类 / 总结预生成全被饿死。
    ex = ThreadPoolExecutor(max_workers=REFRESH_WORKERS)
    try:
        futures = [ex.submit(refresh_one, store, cfg, r) for r in due]
        try:
            for fut in as_completed(futures, timeout=budget + 4):
                try:
                    _, status = fut.result(timeout=1)
                except Exception:                # noqa: BLE001
                    result["fail"] += 1
                    continue
                if status.startswith("ok"):
                    result["ok"] += 1
                else:
                    result["fail"] += 1
        except FuturesTimeout:
            # 慢源本来就慢，超时不是错误。未完成的 future 仍在后台跑，
            # 抓到的条目照样入库 —— 只是这一轮不等它们。
            result["timeout"] = True
    finally:
        ex.shutdown(wait=False, cancel_futures=True)

    if result["ok"]:
        result["merged"] = store.dedupe_all()
    return result


def run_summary_prefetch(store: Store, cfg: dict) -> dict:
    """把「昨日还没有总结」的领域排进生成队列。

    只负责**排队**，真正生成在 SummaryWorker 里做 —— 这样预生成和
    「用户点开没生成的领域」走同一条路，行为只有一份。

    每次最多排 batch 个：一次 15 秒，一次排满 12 个会把队列占住三分钟，
    期间用户点开任何领域都排在后面等。
    """
    stat = {"queued": 0, "skipped": ""}
    if _WORKER is None:
        stat["skipped"] = "no-worker"
        return stat
    scfg = cfg.get("summary") or {}
    if not scfg.get("enabled", True) or not scfg.get("prefetch", True):
        stat["skipped"] = "disabled"
        return stat
    if not ((scfg.get("api_key") or cfg.get("api_key") or "").strip()):
        stat["skipped"] = "no-key"
        return stat
    if _WORKER.queue_len() > 0:
        stat["skipped"] = "busy"
        return stat
    day = summary.yesterday()
    batch = max(1, int(scfg.get("batch") or 2))
    # 条数多的领域优先：看的人多，命中率最高。「全部要闻」放最后，
    # 它输入最大、也最慢，但有了单领域内容后偶尔慢一点没人在意。
    # cats_for_day 内部是一次全表 GROUP BY。原实现为了排序和下面的零交集
    # 检测各调一遍，一共三次；这里取一次复用，结果完全相同。
    counted = summary.cats_for_day(store, day)
    n_by_cat = dict(counted)
    cats = [c for c, n in counted if n >= summary.MIN_ITEMS]
    cats.sort(key=lambda c: -n_by_cat.get(c, 0))
    # 白名单过滤放在排序之后、排队之前：只省「预生成」这一笔固定开销，
    # 名单外的领域点开照样能现生成（那条路走 _summary 的 ensure）。
    wl = summary.whitelist(cfg)
    # 白名单按中文领域名硬匹配，而领域名来自 sources 的 category。
    # 哪天某个源把「数码」改成「数字产品」，这四个名字就一个都匹配不上，
    # 表现为「每天早上所有领域都显示未生成」，日志里却什么都没有。
    # 所以这里主动区分「配置错位」和「今天确实没新闻」：
    #   前者一个都不存在于当日领域 → 打日志 + 标记 no-match（可事后查）
    #   后者名字对得上、只是条数不够 → 属于正常，静默跳过
    if wl is not None:
        named = [c for c in wl if c != summary.ALL_CAT]
        avail = {c for c, _ in counted}
        if named and not (avail & set(named)):
            stat["skipped"] = "no-match"
            sys.stderr.write(
                "[summary] 白名单与当日领域零交集，本轮不预生成。\n"
                "          名单：%s\n"
                "          当日：%s\n"
                "          多半是 summary.cats 里的名字和源配置的 category 对不上，"
                "改一处即可。\n"
                % ("、".join(wl), "、".join(sorted(avail)) or "（空）"))
            return stat
    for cat in cats + [summary.ALL_CAT]:
        if stat["queued"] >= batch:
            break
        if wl is not None and cat not in wl:
            continue
        row = store.get_summary(day, cat)
        if row is not None and row["state"] == 1:
            continue
        if row is not None and row["state"] == 2:
            continue          # 当天已判失败，不再反复打模型
        if _WORKER.request(day, cat):
            stat["queued"] += 1
    return stat


def run_ai_classify(store: Store, cfg: dict, limit: int = 0) -> dict:
    """给一批「规则判不出」的文章补分类。返回统计。

    为什么放在后台线程、并且每轮限量：分类要调模型，1~2 秒一批，绝不能挡住
    页面请求。限量是关键 —— 库里可能积压上千条历史盲区，一次全跑完要几十分钟、
    也烧掉大量额度；每 30 秒吃一小批，十几分钟自然追上，且随时能停。

    只发标题（见 `ai_classify` 模块头）：正文对分类没有增益，只会让成本高一个数量级。
    """
    ccfg = cfg.get("ai_classify") or {}
    stat = {"called": 0, "updated": 0, "skipped": ""}
    if not ccfg.get("enabled", True):
        stat["skipped"] = "disabled"
        return stat
    # 每日上限：0 = 不限。这是花钱的功能，必须能封顶。
    quota = int(ccfg.get("daily_quota") or 0)
    batch = int(limit or ccfg.get("batch") or ai_classify.BATCH)
    if quota:
        used = store.ai_cat_log()["n"]
        if used >= quota:
            stat["skipped"] = "quota"
            return stat
        batch = min(batch, quota - used)

    rows = store.ai_cat_candidates(batch)
    if not rows:
        stat["skipped"] = "no-candidate"
        return stat

    got, err, calls = ai_classify.classify_batch(cfg, rows)
    stat["called"] = calls
    if calls:
        store.bump_ai_cat_log(calls)
    if err and not got:
        stat["skipped"] = err
        return stat
    for aid, cat in got.items():
        store.set_cat_ai(aid, cat)
        stat["updated"] += 1
    # 模型没给结果的条目也打标记，否则它们会永远排在候选集最前面，
    # 每轮都被重复送进去 —— 既烧钱又让新文章排不上队。
    for r in rows:
        if r["id"] not in got:
            store.mark_cat_checked(r["id"])
    return stat


def prune_images(store: Store, cfg: dict) -> tuple[int, int]:
    """清理图片缓存：孤儿图 + 容量封顶。返回 (删除张数, 释放字节)。

    为什么必须做：图片是**按需**取回并永久缓存的，而文章只保留 7 天。
    文章被 prune 掉之后它的图再也没人引用，但 DB 记录和磁盘文件都还留着。
    单张上限刚放到 2.5MB，不清理的话跑几天就是几百 MB 的死图。

    删文件失败（沙箱/权限）时**保留 DB 记录**，下次还会再试 —— 反过来「先删记录
    后删文件」会出现「记录没了、文件还在，且再也没人知道它该被删」的永久泄漏。
    """
    freed = removed = 0
    keep = store.referenced_images()
    done: list[str] = []
    for name in store.image_orphans(keep):
        path = IMG_DIR / name
        try:
            if path.is_file():
                freed += path.stat().st_size
                path.unlink()
        except OSError:
            continue
        done.append(name)
    if done:
        removed += store.drop_images(done)

    # 容量封顶：极端情况（7 天内全是 2.5MB 大图）仍可能涨到几百 MB。
    # 注意 0 是合法值（= 不缓存任何图），不能用 `or 300` —— 那样 0 会变成 300。
    limit_mb = cfg.get("img_cache_mb")
    limit = (300 if limit_mb is None else int(limit_mb)) * 1024 * 1024
    _count, total = store.image_cache_size()
    if total <= limit:
        return removed, freed
    drop: list[str] = []
    for name, size in store.oldest_cached_images(4000):
        if total <= limit:
            break
        try:
            (IMG_DIR / name).unlink(missing_ok=True)
        except OSError:
            continue
        drop.append(name)
        total -= size
        freed += size
        removed += 1
    if drop:
        store.drop_images(drop)
    return removed, freed


class SummaryWorker(threading.Thread):
    """每日总结的生成队列。**单线程顺序做，一次一个领域。**

    为什么要有独立线程而不是在请求里同步生成：一次 10~20 秒。
    功能机上「点一下 → 白屏 12 秒」是最糟的体验，而且 Opera 转码器
    取源站约 25 秒硬超时，慢一点就整页白掉。改成「立即返回生成中页面 +
    3 秒自动刷新」后，请求永远在 100ms 内返回，用户能看到进度。

    为什么单线程：模型接口对并发很敏感，两个领域同时生成会互相拖慢，
    而且这台机器同时还在抓 37 个源。排队做，一次 15 秒，12 个领域也就三分钟。
    """

    def __init__(self, store: Store, cfg: dict) -> None:
        super().__init__(daemon=True, name="summary")
        self.store, self.cfg = store, cfg
        self._q: list[tuple[str, str]] = []
        self._busy: set[tuple[str, str]] = set()
        self._lock = threading.Lock()
        # 正在生成/排队中的，页面据此显示「生成中」而不是缓存内容
        self.done_counter = 0

    def request(self, day: str, cat: str) -> bool:
        """入队。返回 True 表示「现在需要等」，False 表示已经在队列里。"""
        key = (day, cat)
        with self._lock:
            if key in self._busy:
                return True
            self._busy.add(key)
            self._q.append(key)
            return True

    def pending(self, day: str, cat: str) -> bool:
        with self._lock:
            return (day, cat) in self._busy

    def queue_len(self) -> int:
        with self._lock:
            return len(self._q)

    def run(self) -> None:
        while True:
            with self._lock:
                key = self._q.pop(0) if self._q else None
            if key is None:
                time.sleep(1.0)
                continue
            day, cat = key
            t0 = time.time()
            try:
                res = summary.build(self.store, self.cfg, day, cat)
            except Exception as exc:                 # noqa: BLE001
                res = {"ok": False, "err": "生成异常：%s" % exc,
                       "n_items": 0, "n_picked": 0, "body": ""}
            if not res["ok"]:
                self.store.save_summary(day, cat, "", res.get("n_items", 0), 0,
                                        summary.model_name(self.cfg), 2,
                                        res.get("err") or "生成失败")
            tk = res.get("tokens") or {}
            sys.stderr.write("[sum] %s %s %s %d条→%d条 %d字 %.1fs 入%d出%d%s\n" % (
                day, cat, "ok" if res["ok"] else "FAIL", res.get("n_items", 0),
                res.get("n_picked", 0), len(res.get("body") or ""),
                time.time() - t0, tk.get("in_tokens", 0), tk.get("out_tokens", 0),
                (" " + res["err"]) if res.get("err") else ""))
            with self._lock:
                self._busy.discard(key)
                self.done_counter += 1


_WORKER = None            # SummaryWorker 实例，main() 里创建


class Refresher(threading.Thread):
    """后台刷新线程：每 30 秒检查一次哪些源过期。"""

    def __init__(self, store: Store, cfg: dict) -> None:
        super().__init__(daemon=True, name="refresher")
        self.store, self.cfg = store, cfg
        self.last_prune = 0.0

    def run(self) -> None:
        while True:
            try:
                refresh_round(self.store, self.cfg, budget=12.0)
                # 预抓正文放在分类之前：正文补全能让分类有更多信息，
                # 而且用户点开时最直接的感受是「有没有正文」。
                try:
                    st = run_body_prefetch(self.store, self.cfg)
                    if st["updated"] or st["failed"]:
                        sys.stderr.write("[body] 补全 %d 条，失败 %d 条\n"
                                         % (st["updated"], st["failed"]))
                except Exception as exc:         # noqa: BLE001
                    sys.stderr.write("[body] %s\n" % exc)
                # 每轮补一小批分类。放在抓取之后：先保证「有内容」，
                # 再慢慢把分类判准 —— 反过来会让首批用户看到一堆「综合」。
                try:
                    st = run_ai_classify(self.store, self.cfg)
                    if st["updated"]:
                        sys.stderr.write("[ai-cat] 纠正 %d 条分类（%d 次调用）\n"
                                         % (st["updated"], st["called"]))
                except Exception as exc:         # noqa: BLE001
                    sys.stderr.write("[ai-cat] %s\n" % exc)
                # 每日总结的预生成放最后：它是唯一「一次要算 15 秒」的任务，
                # 前面几件事做完再做，不会拖慢抓取。每次只做一个领域，
                # 12 个领域十几分钟自然补齐；期间用户点开没生成的会现场生成。
                try:
                    run_summary_prefetch(self.store, self.cfg)
                except Exception as exc:         # noqa: BLE001
                    sys.stderr.write("[sum] prefetch %s\n" % exc)
                now = time.time()
                if now - self.last_prune > 6 * 3600:
                    removed = self.store.prune()
                    if removed:
                        sys.stderr.write("[prune] 清理 %d 条过期文章\n" % removed)
                    n_img, freed = prune_images(self.store, self.cfg)
                    if n_img:
                        sys.stderr.write("[prune] 清理 %d 张过期图片，释放 %.1f MB\n"
                                         % (n_img, freed / 1024.0 / 1024.0))
                    self.last_prune = now
            except Exception as exc:             # noqa: BLE001
                sys.stderr.write("[refresh] %s\n" % exc)
            time.sleep(30)


# ---------------------------------------------------------------- 鉴权

_AUTH_TOKEN = ""


def auth_token(code: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", code.encode("utf-8"), b"news-nokia", 100000).hex()[:32]


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "NewsNokia"
    sys_version = ""
    protocol_version = "HTTP/1.0"      # 老代理链路上更稳

    # 进程内「重新生成」计数，键是 (日期, 领域)。放类属性而不是实例属性：
    # BaseHTTPRequestHandler 每个请求都新建一个实例，放实例上等于每次都是 0，
    # 限次就完全失效了。进程重启会清零，这是可接受的（重启本身很罕见）。
    _regen_count: dict = {}

    # ---- 底层输出

    def _emit_cookies(self) -> None:
        for item in getattr(self, "_cookies", []):
            self.send_header("Set-Cookie", item)

    def _send(self, code: int, body: str, ctype: str = "text/html; charset=utf-8") -> None:
        raw = body.encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self._emit_cookies()
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _send_bytes(self, code: int, raw: bytes, ctype: str, cache: bool = True) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control",
                             "public, max-age=86400" if cache else "no-store")
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _redirect(self, location: str) -> None:
        try:
            self.send_response(302)
            # HTTP 头按 latin-1 编码：位置里出现非 ASCII 会抛 UnicodeEncodeError，
            # 客户端只会看到 500。统一在这里做百分号编码。
            safe = urllib.parse.quote(location, safe="/?=&#:+,%~")
            self.send_header("Location", safe)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self._emit_cookies()
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def log_message(self, fmt, *args):        # noqa: D102
        # 绝不能抛：进程变孤儿后 stderr 管道断裂，这里一炸就会"接受连接却不回数据"
        try:
            sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))
            sys.stderr.flush()
        except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
            pass

    # ---- 工具

    def _set_cookie(self, name: str, value: str) -> None:
        if not hasattr(self, "_cookies"):
            self._cookies = []
        self._cookies.append(build_cookie(name, value, COOKIE_MAX_AGE))

    def _trace(self, msg: str) -> None:
        """AI 链路一行日志（data/ask.log，含总结生成）。失败静默，绝不影响请求。

        为什么值得单独记：排查「AI 不认上下文」时，光看页面分不清三种情况 ——
        会话标识换了、历史为空、历史发了但模型没用上。有了这行，
        `src=cookie/s/new` 一眼看出是不是 Cookie 丢了。
        """
        path = DATA_DIR / "ask.log"
        try:
            # 2MB 就换名留档。公网暴露时日志会一直长，无上限迟早把磁盘吃掉；
            # 用同卷改名（不是删除），沙箱与权限都不会拦。
            if path.exists() and path.stat().st_size > 2 * 1024 * 1024:
                path.replace(DATA_DIR / ("ask-%s.log" % time.strftime("%Y%m%d%H%M%S")))
            with open(path, "a", encoding="utf-8") as fh:
                fh.write("%s %s\n" % (time.strftime("%m-%d %H:%M:%S"), msg))
        except (OSError, ValueError):
            pass

    def _form(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 32 * 1024))
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("gbk", "replace")
        return {k: v[0] for k, v in urllib.parse.parse_qs(text, keep_blank_values=True).items()}

    def _back(self, raw: str, uid: str) -> str:
        """只允许站内相对路径，防开放重定向。"""
        if raw and BACK_RE.match(raw) and not raw.startswith("//"):
            return raw
        return "/?s=" + uid

    def _uid(self) -> str:
        """会话标识：Cookie 优先，URL/表单里的 s= 兜底。

        **为什么必须兜底**：Opera Mini 经转码服务器中转，Cookie 并不保证在
        「退出浏览器 → 重开」或跨页面跳转时都带回来。原来只认 Cookie，
        一旦 Cookie 丢了，`_uid()` 就发一个新 id —— 对话历史、收藏、
        阅读记录全部凭空消失，而页面看起来一切正常，只是「AI 记不住上文」。
        页面里每条链接、每个表单本来就带着 s=<uid>，不读它等于白带。
        """
        uid = parse_cookies(self.headers.get("Cookie")).get(UID_COOKIE, "")
        if UID_RE.match(uid):
            self._uid_src = "cookie"
            return uid
        hint = self._sid_hint()
        if UID_RE.match(hint):
            self._uid_src = "s"           # Cookie 丢了，靠 URL/表单续上
            self._set_cookie(UID_COOKIE, hint)   # 顺手把 Cookie 补回去
            return hint
        uid = secrets.token_hex(16)
        self._uid_src = "new"             # 全新会话：直到这里历史才真的是空的
        self._set_cookie(UID_COOKIE, uid)
        return uid

    def _sid_hint(self) -> str:
        """从已解析的 query / 表单里取 s 参数（两者都在 _uid 之前解析完毕）。"""
        qs = getattr(self, "_qs", None) or {}
        got = qs.get("s") or []
        if got:
            return got[0]
        return (getattr(self, "_formdata", None) or {}).get("s", "")

    def _store(self) -> Store:
        return _ARTICLES["store"]          # type: ignore[return-value]

    def _cfg(self) -> dict:
        return _ARTICLES["cfg"]            # type: ignore[return-value]

    def _guarded(self) -> bool:
        """访问口令闸门。未配置口令时直接放行。"""
        code = (self._cfg().get("access_code") or "").strip()
        if not code:
            return True
        got = parse_cookies(self.headers.get("Cookie")).get(AUTH_COOKIE, "")
        return got == _AUTH_TOKEN

    def _prefs(self, uid: str) -> dict:
        return self._store().prefs(uid)

    # ---- GET

    def do_GET(self):                          # noqa: N802
        try:
            self._cookies = []
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = urllib.parse.parse_qs(parsed.query)
            self._qs = qs          # 供 _uid() 做 Cookie 丢失时的兜底
            store, cfg = self._store(), self._cfg()

            if path == "/favicon.ico":
                self._send(204, "", "text/plain")
                return

            if not self._guarded():
                if path == "/auth":
                    self._send(200, render.msg_page(
                        {"theme": "day", "font": "m"},
                        "需要口令", "请输入访问口令（在电脑端设置页填入）。", "/"))
                    return
                self._send(200, render.page(
                    {"theme": "day", "font": "m"}, "需要口令",
                    '<div class="hd">需要口令</div>'
                    '<form method="post" action="/auth">'
                    '<input class="txt" type="password" name="code" maxlength="40">'
                    ' <input class="btn" type="submit" value="进入"></form>'))
                return

            uid = self._uid()

            if path == "/":
                self._list(uid, qs, store, cfg, parsed.query)
            elif path.startswith("/a/"):
                self._article(uid, path[3:], qs, store, cfg)
            elif path.startswith("/i/"):
                self._image(path[3:], store, cfg)
            elif path == "/src":
                self._sources(uid, qs, store)
            elif path == "/me":
                self._me(uid, qs, store)
            elif path == "/summary":
                self._summary(uid, qs, store, cfg,
                              notice=(qs.get("m") or [""])[0])
            else:
                self._send(404, render.msg_page({"theme": "day", "font": "m"},
                                                "页面不存在", "地址有误。", "/"))
        except Exception as exc:               # noqa: BLE001
            # 服务端异常一律返回可读页面，绝不把堆栈吐给功能机
            try:
                self._send(500, render.msg_page(
                    {"theme": "day", "font": "m"}, "出错了",
                    "服务端异常，请稍后重试。(%s)" % type(exc).__name__, "/"))
            except Exception:
                pass

    def _list(self, uid: str, qs: dict, store: Store, cfg: dict, raw_query: str) -> None:
        prefs = self._prefs(uid)
        f = (qs.get("f") or ["all"])[0]
        page_no = max(1, int((qs.get("p") or ["1"])[0] or 1))
        order = (qs.get("o") or [prefs.get("order", "new")])[0]
        query = (qs.get("q") or [""])[0][:40]
        # 每页条数只认允许值：老用户的 Cookie 里可能存着已废弃的 20/30，
        # 不夹逼的话改了配置也看不出变化（他会以为自己没改成功）。
        size = str(prefs.get("size") or cfg.get("page_size", 5))
        if size not in render.PAGE_SIZES:
            size = render.PAGE_SIZES[0]
        size = int(size)

        # 时间范围偏好（1/3/7 天）。非法值一律回落一周，和 size 的夹逼同理：
        # Cookie 里存着已废弃的值时，不夹逼会让用户以为设置没生效。
        days = str(prefs.get("days") or render.DEFAULT_DAYS)
        if days not in render.DAY_VALUES:
            days = render.DEFAULT_DAYS

        cold = store.article_count() == 0
        notice = ""
        if cold:
            res = refresh_round(store, cfg, max_priority=3, budget=8.0)
            notice = ("已抓取 %d 个源，共 %d 条。若为空，请稍后点刷新。"
                      % (res["ok"], store.article_count())) if res["ok"] else \
                     "正在从新闻源获取内容，请 30 秒后点「刷新」。"
            page_no = 1

        only_star = f == "star"
        only_unread = f == "unread"
        # f=src:<源id> 是「只看这个源」，由文章页的源名链接触发
        source_id = f[4:] if f.startswith("src:") else ""
        category = "all" if (only_star or only_unread or source_id) else f
        # 收藏是用户主动保存的，不随时间流逝而消失，所以不吃时间窗；
        # 普通列表 / 未读 / 分类一律只在所选范围内取（下界按自然日算）。
        since = 0 if only_star else window_start(int(days))

        src_row = store.source_row(source_id) if source_id else None
        rows, total = store.list_articles(
            uid=uid, category=category, page=page_no, size=size,
            order=order, q=query, only_unread=only_unread, only_star=only_star,
            since=since, source_id=source_id,
            home_only=home_only(f, query, only_star, only_unread, source_id))
        # 首页「全部」按来源打散：界面/IT之家/中新网一天几十条，纯时间序会让
        # 第一屏 5 条里 3~4 条来自同一家，看着像那个站的镜像而不是聚合站。
        # **只在页内交换**，不跨页移动，所以总数与集合完全不变，分页不会重复或漏条。
        # 代价：详情页「上一条/下一条」仍按严格时间序，与页内展示顺序可能略有出入 ——
        # 那是个跳转辅助，按时间序才符合「前一条新闻」的直觉，刻意不做同步打散。
        if home_only(f, query, only_star, only_unread, source_id):
            rows = spread_sources(rows)
        read_ids = store.read_set(uid)
        hot = store.hot_articles(5)
        # 已译过的条目在列表里直接显示中文标题（纯查库）；没译过的外文标「英」，
        # 让用户点进去之前就知道要翻译。两条都只对当前页的 5~15 条做，开销可忽略。
        zh_map = store.zh_titles([r["id"] for r in rows])
        foreign = {r["id"] for r in rows
                   if r["id"] not in zh_map
                   and translate.is_foreign(r["title"], r["summary"])}
        html = render.list_page(
            uid=uid, prefs=prefs, rows=rows, total=total, page_no=page_no,
            page_size=size, category=f, order=order, query=query,
            only_unread=only_unread, read_ids=read_ids, hot=hot, notice=notice,
            cat_counts=store.cat_counts(since=since), days=days,
            source_name=(src_row["name"] if src_row else ""),
            # 今日条数与未读数：翻页时用来判断「是不是还有没看的」，不占列表位置
            today_count=store.count_since(window_start(1)),
            # 收藏页不吃时间窗，这里的「一周内未读」会与页面对不上，索性不显示
            unread_count=0 if only_star else store.unread_count(uid, since),
            zh_map=zh_map, foreign=foreign)
        self._send(200, html)

    def _article(self, uid: str, aid: str, qs: dict, store: Store, cfg: dict) -> None:
        prefs = self._prefs(uid)
        row = store.get(aid)
        if not row:
            self._send(404, render.msg_page(prefs, "文章不存在", "可能已被清理，请回列表。", "/?s=" + uid))
            return
        row = ensure_body(store, cfg, row)

        # 译文优先：`zh=1` 且确实有译文正文时才用中文，否则该参数只是残留链接。
        # 译完的正文按中文重新分页 —— 英译中缩水约 40%，沿用原文页码会出现
        # 「中文只有两页，页码却写着 3/5」这种自相矛盾的界面。
        tr = store.translation(aid)
        want_zh = (qs.get("zh") or [""])[0] == "1"
        show_zh = bool(tr and want_zh and (tr["body"] or "").strip())
        pages = render.paginate_body((tr["body"] if show_zh else row["body"]) or "")
        # 页数封顶：转载的长篇调查报道能有 4 万字，按 700 字一页是 58 页，
        # 在功能机上「下一页」要按 57 次 —— 那不是阅读，是折磨。
        cut = len(pages) > render.BODY_MAX_PAGES
        if cut:
            pages = pages[:render.BODY_MAX_PAGES]

        # 列表上下文（分类/页码/排序）。没有就退回「全部 · 第 1 页」——直接拷链接打开的情况。
        lf = (qs.get("lf") or ["all"])[0]
        lp = _pos_int(qs, "lp")
        lo = (qs.get("lo") or ["new"])[0]
        if lo not in ("new", "old"):
            lo = "new"

        if "p" in qs:                    # 显式翻页：以点的为准，不套续读位置
            page_no, resumed = _pos_int(qs, "p"), False
        else:                            # 从列表点进来：直接回到上次看到的那一页
            page_no, resumed = store.page_of(uid, aid), True
        page_no = min(page_no, len(pages))
        resumed = resumed and page_no > 1

        only_star, only_unread = lf == "star", lf == "unread"
        source_id = lf[4:] if lf.startswith("src:") else ""
        cat = "all" if (only_star or only_unread or source_id) else lf
        # 时间窗与列表保持同一套，否则「下一条」会翻到列表里根本看不到的旧文
        days = str(prefs.get("days") or render.DEFAULT_DAYS)
        if days not in render.DAY_VALUES:
            days = render.DEFAULT_DAYS
        since = 0 if only_star else window_start(int(days))

        prev_id, next_id = store.neighbors(
            aid=aid, uid=uid, category=cat, order=lo, only_unread=only_unread,
            only_star=only_star, since=since, source_id=source_id,
            home_only=home_only(lf, "", only_star, only_unread, source_id))

        back = "/?s=%s&f=%s&o=%s&p=%d" % (uid, lf, lo, lp)
        store.mark_read(uid, aid)
        store.set_page(uid, aid, page_no)
        html = render.article_page(
            uid=uid, prefs=prefs, row=row, pages=pages, page_no=page_no,
            starred=store.is_star(uid, aid), read=True, back=back,
            ctx={"f": lf, "p": lp, "o": lo},
            prev_id=prev_id, next_id=next_id, resumed=resumed,
            title=(tr["title"] if show_zh else ""),
            show_zh=show_zh, has_tr=bool(tr),
            # 只有确实有正文可翻、且标题是外文时才给按钮。中文文章挂个「译成中文」
            # 按钮只会让人困惑，点下去还会白花一次调用。
            can_tr=(bool(translate.source_text(row))
                    and translate.is_foreign(row["title"],
                                             (row["body"] or "") + (row["summary"] or ""))),
            truncated=bool(tr and len(row["body"] or "") > tr["src_chars"]),
            cut=cut, img_allow=cfg.get("img_allow_hosts") or [],
            # 带上缩图宽度做缓存版本号：改尺寸后 URL 变化，缓存自动失效
            img_width=self._pipeline_cfg(cfg)[0],
            notice=(qs.get("m") or [""])[0][:80])
        self._send(200, html)

    def _sources(self, uid: str, qs: dict, store: Store) -> None:
        prefs = self._prefs(uid)
        notice = (qs.get("m") or [""])[0]
        self._send(200, render.sources_page(
            uid=uid, prefs=prefs, sources=store.all_sources(), notice=notice,
            enabled_count=len(store.all_sources(only_enabled=True)),
            total=len(store.all_sources())))

    def _me(self, uid: str, qs: dict, store: Store) -> None:
        prefs = self._prefs(uid)
        notice = (qs.get("m") or [""])[0]
        read_count = len(store.read_set(uid, limit=99999))
        self._send(200, render.me_page(
            uid=uid, prefs=prefs, read_count=read_count,
            star_count=store.star_count(uid), stats=store.stats(), notice=notice))

    # ---- 图片代理

    def _image(self, name: str, store: Store, cfg: dict) -> None:
        if not IMG_RE.match(name):
            self._send(404, "not found", "text/plain; charset=utf-8")
            return
        path = IMG_DIR / name
        if path.is_file():
            meta = store.image_meta(name)
            raw = path.read_bytes()
            raw, ct = self._maybe_shrink(name, raw, meta, cfg, store)
            self._send_bytes(200, raw, ct)
            return

        url, referer = store.image_url(name)
        if not url:
            self._send(404, "not found", "text/plain; charset=utf-8")
            return
        if not host_allowed(url_host(url), cfg.get("img_allow_hosts") or []):
            self._send(404, "host not allowed", "text/plain; charset=utf-8")
            return
        if is_private_host(url_host(url)) and not cfg.get("img_allow_private"):
            # img_allow_private 只供离线自测使用（自测上游跑在 127.0.0.1），生产必须留空
            self._send(404, "host not allowed", "text/plain; charset=utf-8")
            return

        raw, ctype = b"", ""
        # 有些 CDN 的防盗链会直接重置「Referer 等于图片自身」的连接，
        # 所以先带文章页 Referer，失败再退化为不带 Referer（实测两者之一总能成）。
        for use_ref in (bool(referer), False):
            try:
                headers = {"User-Agent": IMG_UA,
                           "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"}
                if use_ref:
                    headers["Referer"] = referer
                req = urllib.request.Request(url, headers=headers)
                with build_opener(cfg.get("proxy", "")).open(req, timeout=8) as resp:
                    ct = (resp.headers.get("Content-Type") or "").split(";")[0].strip()
                    if not ct.startswith("image/"):
                        break
                    length = int(resp.headers.get("Content-Length") or 0)
                    if length > MAX_IMG_BYTES:
                        break
                    raw, ctype = resp.read(MAX_IMG_BYTES + 1), ct
                if raw:
                    break
            except Exception:                  # noqa: BLE001
                raw = b""
                continue
        if not raw or len(raw) > MAX_IMG_BYTES:
            self._send(404, "not available", "text/plain; charset=utf-8")
            return
        raw, ctype = self._shrink_and_store(path, name, raw, ctype, cfg, store)
        self._send_bytes(200, raw, ctype)

    def _pipeline_cfg(self, cfg: dict) -> tuple[int, int, int]:
        """取缩图参数 (目标宽, JPEG 质量, 超过多少才缩)。非法值一律回落默认。"""
        def _int(key, default, lo, hi):
            try:
                v = int(cfg.get(key, default))
            except (TypeError, ValueError):
                v = default
            return max(lo, min(hi, v))
        return (_int("img_max_width", imgproc.DEFAULT_WIDTH, 80, 1200),
                _int("img_quality", imgproc.DEFAULT_QUALITY, 30, 95),
                _int("img_shrink_over", imgproc.SHRINK_OVER, 8 * 1024, MAX_IMG_BYTES))

    def _shrink_and_store(self, path, name: str, raw: bytes, ctype: str,
                          cfg: dict, store: Store) -> tuple[bytes, str]:
        """缩图并落盘。返回实际要下发的 (数据, 类型)。

        关键：**替换**磁盘上那份原图。功能机永远用不到原图，留着只是占地方；
        而且下次请求能直接命中缩好的版本（幂等，缩完体积就低于阈值，不会重复缩）。

        注意这里**不按体积预先筛掉**：450×300 的缩略图可能只有 56KB（不超体积阈值）
        但宽度是目标的两倍，照样该缩。判断交给 `imgproc.shrink` —— 它同时看
        体积和宽度两个维度。代价是每张未处理过的图要解码一次，但结果会写进
        `scaled` 标记，之后不再重复解码。
        """
        width, quality, over = self._pipeline_cfg(cfg)
        if ctype not in imgproc.SUPPORTED:
            return raw, ctype
        if len(raw) <= over and not imgproc.HAVE_PIL:
            return raw, ctype
        out, changed = imgproc.shrink(raw, width, quality, over)
        if not changed:
            # 缩不动（够小/够窄/解码失败/反而更大）—— 记下来，下次直接返回
            store.set_image_meta(name, ctype, len(raw), scaled=-1)
            return raw, ctype
        try:
            path.write_bytes(out)
        except OSError:
            return out, "image/jpeg"       # 写不进去也要把小的发下去
        store.set_image_meta(name, "image/jpeg", len(out), scaled=1)
        sys.stderr.write("[img] %s %dKB → %dKB\n"
                         % (name, len(raw) // 1024, len(out) // 1024))
        return out, "image/jpeg"

    def _maybe_shrink(self, name: str, raw: bytes, meta: dict,
                      cfg: dict, store: Store) -> tuple[bytes, str]:
        """已落盘的图：只有「未处理」时才动手。

        `scaled != 0` 说明这图要么已经缩过、要么试过但缩不了，
        两种情况都不该每次请求重算一遍（那是纯 CPU 浪费）。
        """
        ct = (meta or {}).get("ct") or "image/jpeg"
        if not imgproc.HAVE_PIL:
            return raw, ct
        if meta.get("scaled", 0) != 0:
            return raw, ct
        return self._shrink_and_store(IMG_DIR / name, name, raw, ct, cfg, store)

    def _translate_post(self, uid: str, form: dict, store: Store, cfg: dict) -> None:
        """把一篇外文文章译成中文，然后 302 回详情页的译文视图。

        走 POST + 302（PRG）而不是 GET 链接：翻译要花钱、要等好几秒，
        而浏览器预取、用户误触「重新加载」都会重跑一次 GET —— 一次翻一页
        变成翻三次，既慢又多花钱。
        """
        aid = form.get("id", "")
        back = self._back(form.get("back", ""), uid)
        # back 里可能已经带着 zh=1（用户在译文页又点了一次），拼之前先剔掉，
        # 否则会攒成 zh=1&zh=1，虽然无害但日志和缓存会越来越脏。
        back = re.sub(r"[?&]zh=\d+", "", back) or ("/a/" + aid)
        sep = "&" if "?" in back else "?"

        row = store.get(aid) if aid else None
        if not row:
            self._redirect("/?s=" + uid)
            return
        # 已经译过就直接回页面。缓存命中不调模型、不花钱、不等待 ——
        # 这是「翻一次永久可用」的全部意义，重复点不该有第二次开销。
        if store.translation(aid) is None:
            t0 = time.time()
            title, body, err = translate.translate(cfg, row)
            cost = time.time() - t0
            if err:
                sys.stderr.write("[tr] %s 失败 %.1fs %s\n" % (aid, cost, err))
                self._redirect(back + sep + "m=" + urllib.parse.quote("翻译失败：" + err))
                return
            store.save_translation(aid, title, body, len(translate.source_text(row)))
            sys.stderr.write("[tr] %s 完成 %.1fs 标题%d字 正文%d字\n"
                             % (aid, cost, len(title), len(body)))
        self._redirect(back + sep + "zh=1")

    # ---- AI 每日总结

    def _summary(self, uid: str, qs: dict, store: Store, cfg: dict,
                 *, notice: str = "") -> None:
        """领域列表页。没给 c 参数就是列表；给了 c 就渲染正文。"""
        prefs = self._prefs(uid)
        scfg = cfg.get("summary") or {}
        day = (qs.get("day") or [""])[0].strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
            day = summary.yesterday()
        cat = (qs.get("c") or [""])[0].strip()

        if not cat:
            cats = summary.cats_for_day(store, day)
            start, end = summary.day_range(day)
            counts = store.day_cat_counts(start, end)
            made = {}
            for c in [summary.ALL_CAT] + [x[0] for x in cats]:
                row = store.get_summary(day, c)
                if row is not None:
                    made[c] = row["state"]
                elif _WORKER is not None and _WORKER.pending(day, c):
                    made[c] = 0      # 排队中
            # 白名单只影响**列表页摆什么**，不影响能做什么：名单外的领域
            # 收进「其他领域」一页，点开照样现生成。功能机一屏装不下 13 项，
            # 而名单外的东西点了要等十几秒，摆在首屏只会让人误点。
            wl = summary.whitelist(cfg)
            more = (qs.get("more") or [""])[0] == "1"
            # 名单里的名字与源的分类名对不上时，页面会只剩「全部要闻」一项。
            # 不解释的话看起来像功能坏了，这里直接说清是配置对不上。
            if wl is not None and not more:
                named = [c for c in wl if c != summary.ALL_CAT]
                avail = {c for c, _ in cats}
                if named and not (avail & set(named)):
                    notice = notice or (
                        "名单里的领域今天都没有新闻（%s）。若长期如此，"
                        "检查 summary.cats 的名字与源的分类是否一致。"
                        % "、".join(named))
            if wl is None or more:
                shown, hidden, show_all = cats, [], True
            else:
                shown = [(c, n) for c, n in cats if c in wl]
                hidden = [(c, n) for c, n in cats if c not in wl]
                show_all = summary.ALL_CAT in wl
            visible = {c for c, _ in shown}
            if show_all:
                visible.add(summary.ALL_CAT)
            self._send(200, render.summary_index_page(
                uid=uid, prefs=prefs, day=day, cats=shown, made=made,
                total=counts.get("all", 0), days=store.summary_days(),
                is_yesterday=(day == summary.yesterday()),
                pending=[c for c in made if made[c] == 0 and c in visible],
                min_items=summary.MIN_ITEMS, notice=notice,
                hidden=hidden, more=more, show_all=show_all))
            return

        row = store.get_summary(day, cat)

        # 有成品、且没有正在重做，就直接渲染（这条路径一次模型都不调）
        if (row is not None and row["state"] == 1
                and not (_WORKER is not None and _WORKER.pending(day, cat))):
            self._render_summary(uid, prefs, store, row, qs, notice)
            return

        # 条数不足：**先于任何缓存判断**。这是客观事实，比历史失败记录更准确，
        # 而且旧记录里可能写着「当天只有 3 条新闻，不够成篇」这种半截话。
        start0, end0 = summary.day_range(day)
        n_day = store.day_cat_counts(start0, end0).get(cat, 0)
        if n_day < summary.MIN_ITEMS:
            self._send(200, render.msg_page(
                prefs, "条数不够",
                "这一天%s只有 %d 条新闻，不够成篇（至少要 %d 条）。"
                % ("全部领域" if cat == summary.ALL_CAT else "「%s」" % cat,
                   n_day, summary.MIN_ITEMS),
                "/summary?s=%s&day=%s" % (uid, day)))
            return

        # 失败过就别再打模型，直接把原因说清楚
        if row is not None and row["state"] == 2 and row["err"]:
            start, end = summary.day_range(day)
            n = store.day_cat_counts(start, end).get(cat, 0)
            self._send(200, render.msg_page(
                prefs, "暂时没有总结",
                "%s。这一领域当天共 %d 条新闻。" % (row["err"], n),
                "/summary?s=%s&day=%s" % (uid, day)))
            return

        # 没生成过：排队 + 立刻返回「生成中」页（3 秒自动刷新）。
        # **绝不在这里同步等**：一次 10~20 秒，功能机上就是白屏，
        # 而且 Opera 转码器约 25 秒硬超时，踩线整页白掉。
        if not scfg.get("enabled", True):
            self._send(200, render.msg_page(
                prefs, "每日总结已关闭", "可以在电脑端设置里重新开启。",
                "/summary?s=%s&day=%s" % (uid, day)))
            return
        if _WORKER is not None:
            _WORKER.request(day, cat)
            self._send(200, render.summary_wait_page(uid=uid, prefs=prefs,
                                                     day=day, cat=cat))
            return
        # 没有 worker（比如被当作库导入）：退回同步生成，保证功能可用
        row2, err = summary.ensure(store, cfg, day, cat)
        if row2 is None:
            self._send(200, render.msg_page(
                prefs, "暂时没有总结", err or "生成失败",
                "/summary?s=%s&day=%s" % (uid, day)))
            return
        self._render_summary(uid, prefs, store, row2, qs, notice)

    def _render_summary(self, uid: str, prefs: dict, store: Store, row,
                        qs: dict, notice: str = "") -> None:
        secs = summary.parse_sections(row["body"])
        try:
            aid_map = {int(it["n"]): it["id"]
                       for it in json.loads(row["items"] or "[]")
                       if it.get("id")}
        except (ValueError, TypeError):
            aid_map = {}
        pages = render.summary_pages(secs, aid_map)
        try:
            pno = int((qs.get("p") or ["1"])[0])
        except ValueError:
            pno = 1
        self._send(200, render.summary_page(
            uid=uid, prefs=prefs, day=row["day"], cat=row["cat"], sections=secs,
            pages=pages, page_no=pno, n_items=row["n_items"],
            n_picked=row["n_picked"],
            chars=len(re.sub(r"\s", "", row["body"] or "")),
            aid_map=aid_map, notice=notice))

    def _summary_post(self, uid: str, form: dict, store: Store, cfg: dict) -> None:
        """「重新生成」：入队后 PRG 回页面。点一次只排一次，刷新不会重复花钱。"""
        day = (form.get("day") or "").strip()
        cat = (form.get("c") or "").strip()
        back = "/summary?s=%s&day=%s" % (uid, urllib.parse.quote(day))
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", day) or not cat:
            self._redirect(back)
            return
        scfg = cfg.get("summary") or {}
        if not scfg.get("enabled", True):
            self._redirect(back + "&m=" + urllib.parse.quote("每日总结已在配置里关闭"))
            return
        # 限次：每领域每天最多点几次，避免把模型当免费算力。
        # 计数放类属性（Handler 每请求一个实例，放实例上等于永远从 0 开始）。
        cap = int(scfg.get("regen_per_day") or 2)
        key = (day, cat)
        used = Handler._regen_count.get(key, 0)
        if cap and used >= cap:
            self._redirect("/summary?s=%s&c=%s&day=%s&m=%s" % (
                uid, urllib.parse.quote(cat), day,
                urllib.parse.quote("今天的重新生成次数已用完（%d 次）" % cap)))
            return
        Handler._regen_count[key] = used + 1
        # 删掉旧缓存：否则页面会一直显示旧内容，用户以为没生效
        store.conn.execute("DELETE FROM summaries WHERE day=? AND cat=?", (day, cat))
        store.conn.commit()
        if _WORKER is not None:
            _WORKER.request(day, cat)
        else:
            summary.build(store, cfg, day, cat)
        self._redirect("/summary?s=%s&c=%s&day=%s" % (
            uid, urllib.parse.quote(cat), day))

    # ---- POST

    def do_POST(self):                         # noqa: N802
        try:
            self._cookies = []
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            self._qs = urllib.parse.parse_qs(parsed.query)   # action="/summary?s=.." 的兜底来源
            store, cfg = self._store(), self._cfg()
            form = self._form()
            self._formdata = form   # 供 _uid() 兜底：POST 表单也带 s=

            if path == "/auth":
                code = (cfg.get("access_code") or "").strip()
                if code and auth_token(form.get("code", "")) == _AUTH_TOKEN:
                    self._set_cookie(AUTH_COOKIE, _AUTH_TOKEN)
                    self._redirect("/")
                else:
                    self._redirect("/auth?e=1")
                return

            if not self._guarded():
                self._redirect("/")
                return

            uid = self._uid()
            back = self._back(form.get("back", ""), uid)

            if path == "/star":
                store.toggle_star(uid, form.get("id", ""))
                self._redirect(back)
            elif path == "/read":
                if form.get("all") == "1":
                    store.mark_all_read(uid)
                elif form.get("id"):
                    store.mark_read(uid, form["id"])
                self._redirect(back)
            elif path == "/refresh":
                res = refresh_round(store, cfg, force=True, max_priority=5, budget=10.0)
                msg = ("刷新完成：成功 %d，失败 %d" % (res["ok"], res["fail"])) if res["tried"] \
                    else "没有启用中的源"
                sep = "&" if "?" in back else "?"
                self._redirect(back + sep + "m=" + urllib.parse.quote(msg))
            elif path == "/quick":
                # 文章页底部的一键调整：只改一个字，其余设置原样保留（set_prefs 是合并语义）
                act = form.get("act", "")
                cur = self._prefs(uid)
                if act in ("A-", "A+"):
                    font = cur.get("font", "m")
                    i = render.FONT_STEPS.index(font) if font in render.FONT_STEPS else 1
                    i = min(max(0, i + (-1 if act == "A-" else 1)), len(render.FONT_STEPS) - 1)
                    store.set_prefs(uid, {"font": render.FONT_STEPS[i]})
                elif act == "theme":
                    store.set_prefs(uid, {"theme": "day" if cur.get("theme") == "night" else "night"})
                self._redirect(back)
            elif path == "/prefs":
                d = form.get("days", render.DEFAULT_DAYS)
                store.set_prefs(uid, {
                    "font": form.get("font", "m"),
                    "theme": form.get("theme", "day"),
                    "imgs": form.get("imgs", "1"),
                    "size": form.get("size", "5"),
                    "days": d if d in render.DAY_VALUES else render.DEFAULT_DAYS,
                })
                self._redirect(back + ("&" if "?" in back else "?") + "m=" + urllib.parse.quote("已保存"))
            elif path == "/src":
                # 新表单把源 id 塞进按钮的 name（"off:<id>" / "on:<id>"），
                # 一个 input 顶掉两个 hidden —— 源多到三十几个以后，
                # 那两个 hidden 每个源占 60 字节，一页就是 2KB。
                hit = next((k for k in form if k.startswith(("off:", "on:"))), "")
                if hit:
                    act, _, sid = hit.partition(":")
                    store.set_source_enabled(sid, act == "on")
                else:                       # 兼容旧表单与外部脚本
                    store.set_source_enabled(form.get("id", ""),
                                             form.get("on") == "1")
                self._redirect("/src?s=" + uid)
            elif path == "/clear":
                store.clear_profile(uid)
                self._redirect("/me?s=" + uid + "&m=" + urllib.parse.quote("阅读记录已清除"))
            elif path == "/summary":
                self._summary_post(uid, form, store, cfg)
            elif path == "/tr":
                self._translate_post(uid, form, store, cfg)
            else:
                self._send(404, "not found", "text/plain; charset=utf-8")
        except Exception as exc:               # noqa: BLE001
            try:
                self._send(500, render.msg_page(
                    {"theme": "day", "font": "m"}, "出错了",
                    "提交失败，请返回重试。(%s)" % type(exc).__name__, "/"))
            except Exception:
                pass


# ---------------------------------------------------------------- 启动

class Server(ThreadingHTTPServer):
    """一个端口只允许一个实例。

    ThreadingHTTPServer 默认 `allow_reuse_address = 1`。Windows 下带
    SO_REUSEADDR 时**第二个进程能绑同一个端口**，连接随机落到哪个进程不确定
    —— 一个实例正好在长任务里卡住时，页面就随机挂死，现场排查出来的是
    「端口在听、favicon 秒回 204、首页卡 30 秒」。这条是硬约束，不能放开。

    与 _acquire_instance_lock 互补，两者挡的不是同一件事：
      - 那个锁的是**数据目录**：挡住「换个 --port 再起一个，仍写同一个库」
      - 这里锁的是**端口**：挡住「同一个端口被两个进程同时绑上」
    少了任何一个都留一个缺口。
    """
    allow_reuse_address = False
    daemon_threads = True


def _lock_holder(directory: Path) -> str:
    """读 pid 文件，用来在提示里告诉用户「是谁占着」。

    为什么不直接读锁文件：Windows 的 `LockFile` 是区间锁，一旦锁住，
    **连本进程的另一个句柄都读不了**（实测 PermissionError），所以要另写一份
    不加锁的 `.instance.pid`。它只在「锁已被占」时有意义，拿到锁的第一件事
    就是覆盖它，所以崩溃残留不会误导。
    """
    try:
        text = (directory / ".instance.pid").read_text(encoding="ascii", errors="replace")
    except OSError:
        return ""
    nums = re.findall(r"\d+", text)
    return nums[0] if nums else ""


def _acquire_instance_lock(directory: Path) -> tuple[bool, str]:
    """独占同一个 data 目录，保证「一个库只有一个写者」。

    为什么端口探测不够：端口和库不是一回事。换个 `--port` 就能再起一个实例，
    两个进程仍然指着同一个 `data/news.db` —— 重复抓同一批源、sqlite 写锁互相
    等、最后一次写覆盖前一次，而且**全程没有任何报错**。所以判据必须是数据目录。

    锁随进程生命周期存在，进程被 `taskkill /F` 杀掉时由内核释放，不会留下死锁；
    锁文件本身留着不删，下次启动直接复用（删了反而有 race）。

    拿不到锁文件（只读介质、权限不足）时**不阻止启动**，只在返回的说明里提示 ——
    单实例是保护措施，不该变成「换了台机器就打不开」的新故障。
    """
    global _INSTANCE_LOCK
    path = directory / ".instance.lock"
    try:
        path.touch(exist_ok=True)
        fh = open(path, "r+b")
    except OSError as exc:
        return True, "无法创建锁文件（%s），已跳过单实例检查" % exc

    try:
        fh.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        holder = _lock_holder(directory)
        fh.close()
        return False, ("（PID %s）" % holder) if holder else "（PID 未知）"

    _INSTANCE_LOCK = fh
    # PID 写到独立文件：区间锁会把锁文件自身锁成不可读，写在那里等于没写。
    try:
        (directory / ".instance.pid").write_text(str(os.getpid()), encoding="ascii")
    except OSError:
        pass
    return True, ""


def _harden_stdio() -> None:
    """保证「打印中文」这件事在任何控制台上都不会把进程搞死。

    两种情况要分开处理，混在一起会引出新问题：

    - 中文 Windows 的控制台是 cp936，本来就能显示中文，**必须保持原编码**。
      如果一律 reconfigure 成 utf-8，字节是 utf-8、控制台按 936 解码 —— 满屏乱码。
    - 英文/日文 Windows（cp437/cp932）与容器里的 C locale 根本表示不了中文，
      `print("  地址 …")` 会抛 UnicodeEncodeError。这个异常发生在 main() 里，
      表现是「双击 start.bat 一闪就退」，一句有用信息都留不下。

    所以：能表示中文就只放宽 errors（个别字符退化成 ? 而不是抛异常）；
    表示不了才切 UTF-8，至少进程能起来。
    """
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", "") or "").lower()
        try:
            "中文".encode(enc)
            stream.reconfigure(errors="replace")
        except Exception:                    # noqa: BLE001
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:                # noqa: BLE001  非 TextIOWrapper 就跳过
                pass


def _local_utc_offset_hours() -> float:
    """当前系统时区相对 UTC 的偏移（小时）。东八区是 8.0。"""
    try:
        off = -time.timezone
        if time.daylight and time.localtime().tm_isdst > 0:
            off = -time.altzone
        return off / 3600.0
    except Exception:                        # noqa: BLE001
        return 0.0


def main() -> int:
    global _AUTH_TOKEN
    _harden_stdio()
    ap = argparse.ArgumentParser(description="news-nokia · 多源新闻浏览页")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--refresh", action="store_true", help="启动时先同步抓一轮")
    args = ap.parse_args()

    cfg = load_config()
    port = args.port or int(cfg.get("port") or 8300)
    code = (cfg.get("access_code") or "").strip()
    if code:
        _AUTH_TOKEN = auth_token(code)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    # 先抢库，再抢端口，最后才起后台线程。
    # 顺序很重要：抓取线程和总结线程一旦跑起来就会写库，此时才发现端口冲突，
    # 用户重开一次就是两个进程抢同一个 sqlite。
    ok, why = _acquire_instance_lock(DATA_DIR)
    if not ok:
        sys.stderr.write(
            "\n[错误] 数据目录 %s 上已经有一个实例在跑%s —— 这个进程不再启动。\n"
            "       同一个库被两个进程同时写会互相抢锁、重复抓同一批源，\n"
            "       所以这里直接退出，而不是让两个实例轮流应答。\n"
            "\n"
            "       想再开一个（比如换端口做测试）：\n"
            "         换一个数据目录，两边就互不干扰 ——\n"
            "         cmd:  set NEWS_DATA_DIR=D:\\tmp\\news2 && python src\\app.py --port 8399\n"
            "         sh :  NEWS_DATA_DIR=/tmp/news2 python src/app.py --port 8399\n"
            "       只想重启：先在任务管理器结束那个 python.exe（或关掉它的窗口）\n"
            % (DATA_DIR, why)
        )
        return 3
    if why:
        sys.stderr.write("[init] %s\n" % why)

    # 端口必须在 Store() 之前抢下来。Store 初始化会跑 backfill_images（首次是
    # 一遍全表扫，机械盘上分钟级），重复实例卡在那一步会把正在服务的实例一起
    # 拖慢；而这时它还没开始对外服务，用户看到的就是全站超时。
    #
    # probe 用不设 SO_REUSEADDR 的裸 socket：Windows 的 reuse 语义允许抢占
    # 已绑定的端口，只有裸 socket 才会正确返回 10048，才能区分「端口被占」
    # 和「本机没有这个地址」两种完全不同的错。
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind((args.host, port))
    except OSError as exc:
        num = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
        if num in (48, 98, 10048):
            reason = "端口 %d 已被其它程序占用" % port
        elif num in (49, 99, 10049):
            reason = "本机没有地址 %s，换 --host 127.0.0.1 或 0.0.0.0" % args.host
        else:
            reason = str(exc)
        sys.stderr.write(
            "\n[错误] 无法在 %s:%d 上启动 —— %s\n"
            "       换个端口重试：python src/app.py --port %d\n"
            "       或查占用者：  netstat -ano | findstr :%d\n"
            % (args.host, port, reason, port + 1, port))
        return 2
    finally:
        probe.close()

    try:
        httpd = Server((args.host, port), Handler)
    except OSError as exc:
        sys.stderr.write("\n[错误] 端口 %d 绑定失败：%s\n" % (port, exc))
        return 2

    store = Store(DB_FILE)
    sync_sources(store, cfg)
    # 自愈：img_json 里有、images 表没有的图补上记录，否则请求进来只能 404
    fixed = store.backfill_images()
    if fixed:
        sys.stderr.write("[init] 补齐 %d 条图片记录\n" % fixed)
    # 自愈：历史库里可能有源给的未来时间戳，会把列表首位永久占住
    clamped = store.clamp_future()
    if clamped:
        sys.stderr.write("[init] 修正 %d 条未来时间戳\n" % clamped)
    _ARTICLES["store"] = store
    _ARTICLES["cfg"] = cfg

    tz = _local_utc_offset_hours()
    print("=" * 56)
    print("  news-nokia · 多源新闻浏览页")
    print("  地址  http://%s:%d/" % (args.host, port))
    if args.host in ("127.0.0.1", "localhost"):
        print("        仅本机可访问；要让局域网/虚拟机访问加 --host 0.0.0.0")
    print("  源    %d 个启用 / %d 个已配置"
          % (len(store.all_sources(only_enabled=True)), len(store.all_sources())))
    print("  文章  %d 条   数据库 %s" % (store.article_count(), DB_FILE.name))
    print("  数据  %s" % DATA_DIR)
    print("  时区  UTC%+.1f" % tz)
    if abs(tz - 8.0) > 0.01:
        print("  [注意] 本机不是东八区：「昨日总结」按本机时区划分自然日，日期会整体偏移")
    print("  口令  %s" % ("已启用" if code else "未设置（公网暴露前请务必设置）"))
    print("=" * 56)

    if args.refresh:
        res = refresh_round(store, cfg, force=True, budget=20.0)
        print("[init] 抓取 %d 个源：成功 %d 失败 %d，库内 %d 条"
              % (res["tried"], res["ok"], res["fail"], store.article_count()))

    # 总结生成线程必须先起：Refresher 每轮会往它的队列里排任务，
    # 顺序反了第一轮预生成会因为 _WORKER 还是 None 而空转（只是白等一轮，不致命）。
    global _WORKER
    _WORKER = SummaryWorker(store, cfg)
    _WORKER.start()

    Refresher(store, cfg).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[exit] 收到 Ctrl+C，正在退出")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
