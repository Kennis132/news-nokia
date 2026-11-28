"""SQLite 存储层：源、文章、全文索引、已读、收藏、偏好。

设计要点
- 文章与索引都在 SQLite 里，`data/news.db` 可随时删除重建（缓存性质）。
- 全文检索用 FTS5 trigram 分词：**≥3 字才命中**（实测「经济发展」有结果，
  「新闻」「正文」返回空）。<3 字一律回退 LIKE 全扫，数据量在万级以内足够快。
- 跨源去重在**入库时**完成：同指纹的后续文章标记 shadow=1 并挂到主文章上，
  这样分页条数稳定，不会因为事后合并而跳条。
"""

from __future__ import annotations

import functools
import json
import math
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Iterable

import classify

HOT_WINDOW = 6 * 3600      # 「热点」统计窗口：近 6 小时
KEEP_DAYS = 7              # 文章保留天数
DUP_WINDOW = 72 * 3600     # 判重时间窗：标题相同且 72 小时内视为同一事件
MAX_CHAT_TEXT = 8000       # 单条对话文本的防御上限（模型 max_tokens=500，实际远小于此）

# 编辑系统残留的占位条目。实测 SOFREP 的 feed 里混着
# 「ZZ THROWAWAY review-date test 7 form hand」这类东西 —— 它们是站点编辑的
# 测试稿，不是新闻，进了列表就是纯噪声（还会被 AI 分类硬判一个类别）。
# 只匹配多词组合：「test」「latest」这类单词太常见，单用会误杀正常新闻。
JUNK_TITLE = re.compile(
    r"\bthrowaway\b|lorem\s+ipsum|test\s+form\b|placeholder\s+text|"
    r"\bdummy\s+(post|article|entry|content)\b|\bsample\s+page\b", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
  id            TEXT PRIMARY KEY,
  name          TEXT NOT NULL,
  url           TEXT NOT NULL,
  category      TEXT NOT NULL DEFAULT '综合',
  enabled       INTEGER NOT NULL DEFAULT 1,
  priority      INTEGER NOT NULL DEFAULT 5,
  etag          TEXT,
  last_modified TEXT,
  last_fetch    INTEGER DEFAULT 0,
  last_status   TEXT DEFAULT '',
  fail_streak   INTEGER DEFAULT 0,
  home          INTEGER NOT NULL DEFAULT 1,
  limit_items   INTEGER NOT NULL DEFAULT 60,
  -- feed_full: 1 = 该源的 feed 内容就是全部，不必抓原文。
  -- 适用：原文页无正文（Solidot 只有版权与备案）或反爬（联合国新闻 406）。
  feed_full     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS articles (
  id            TEXT PRIMARY KEY,
  source_id     TEXT NOT NULL,
  guid          TEXT,
  url           TEXT NOT NULL,
  title         TEXT NOT NULL,
  author        TEXT DEFAULT '',
  published_at  INTEGER NOT NULL,
  summary       TEXT DEFAULT '',
  body          TEXT DEFAULT '',
  body_state    INTEGER NOT NULL DEFAULT 0,
  img_json      TEXT DEFAULT '[]',
  fp            TEXT DEFAULT '',
  cat           TEXT DEFAULT '',
  cat_src       TEXT DEFAULT '',   -- rule 关键词命中 / source 源兜底 / ai 模型判定
  shadow        INTEGER NOT NULL DEFAULT 0,
  dup_count     INTEGER NOT NULL DEFAULT 0,
  dup_json      TEXT DEFAULT '[]',
  fetched_at    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_art_pub ON articles(shadow, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_art_fp  ON articles(fp, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_art_src ON articles(source_id, published_at DESC);

CREATE TABLE IF NOT EXISTS read_marks (
  uid TEXT NOT NULL, article_id TEXT NOT NULL, ts INTEGER NOT NULL,
  PRIMARY KEY (uid, article_id)
);
CREATE TABLE IF NOT EXISTS stars (
  uid TEXT NOT NULL, article_id TEXT NOT NULL, ts INTEGER NOT NULL,
  PRIMARY KEY (uid, article_id)
);
CREATE TABLE IF NOT EXISTS profiles (
  uid TEXT PRIMARY KEY, prefs_json TEXT NOT NULL DEFAULT '{}', created_at INTEGER NOT NULL
);
-- 长文续读位置：记住每篇看到第几页，下次打开直接跳回
CREATE TABLE IF NOT EXISTS read_pos (
  uid TEXT NOT NULL, article_id TEXT NOT NULL,
  page INTEGER NOT NULL DEFAULT 1, ts INTEGER NOT NULL,
  PRIMARY KEY (uid, article_id)
);

-- 站内问答历史。存服务端而不是 Cookie：一条回答加引用 id 列表就上千字节，
-- Opera Mini 的单条 Cookie 上限 4KB 根本装不下。
-- text 存**完整**回答（不截断），上屏时才按预算裁剪：完整上下文是多轮记忆的前提，
-- 砍掉的后半段一旦丢了，下一轮模型就「忘了」自己刚说过什么。
-- q 存用户真正问的原话。「问这条」在页面上显示的是「问这条：<标题>」，
-- 拿这串去当上文的提问，模型根本不知道当时问的是什么。
CREATE TABLE IF NOT EXISTS chats (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  uid TEXT NOT NULL,
  role TEXT NOT NULL,             -- u 用户/a 助手
  text TEXT NOT NULL DEFAULT '',
  refs TEXT NOT NULL DEFAULT '',  -- 引用文章 id，逗号分隔
  scope TEXT NOT NULL DEFAULT '', -- 扫描范围说明，仅助手行有值
  q TEXT NOT NULL DEFAULT '',     -- 原始提问，仅用户行有值
  ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_uid ON chats(uid, id DESC);

-- 提问计数。**不能再用 chats 计数**：清空会话会把配额一起清零，
-- 等于给了一个「删对话就能无限问」的后门。
CREATE TABLE IF NOT EXISTS ask_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  uid TEXT NOT NULL,
  ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_asklog_uid ON ask_log(uid, ts);

-- AI 分类的每日调用计数。跟着日期走，跨天自动归零；
-- 和问答/翻译分开记，避免互相挤占额度。
CREATE TABLE IF NOT EXISTS ai_log (
  day TEXT PRIMARY KEY,
  n   INTEGER NOT NULL DEFAULT 0
);

-- 通用键值表：只放「一次性自愈/迁移跑过了」这类标记。
-- 存在的理由很具体：启动阶段的自愈要全表扫大字段（机械盘上分钟级），
-- 没有标记就等于每次重启都重扫一遍，配合看门狗会变成死循环。
CREATE TABLE IF NOT EXISTS kv (
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL DEFAULT ''
);

-- AI 每日总结。**按 (日期, 领域) 唯一**，全站共用一份：
-- 同一领域同一天的内容对所有人是一样的，按用户各存一份既浪费调用也浪费库。
-- body 存模型输出的**原始全文**，分页在渲染时做（700 字/页）——
-- 提前切页会把「重新生成」变成改数据，而且页数会随字号设置变化。
CREATE TABLE IF NOT EXISTS summaries (
  day       TEXT NOT NULL,          -- YYYY-MM-DD，本地时区
  cat       TEXT NOT NULL,          -- 领域名；all 表示「全部要闻」
  body      TEXT NOT NULL DEFAULT '',
  n_items   INTEGER NOT NULL DEFAULT 0,   -- 当日该领域新闻条数（分页头显示）
  n_picked  INTEGER NOT NULL DEFAULT 0,   -- 实际写入要闻的条数
  model     TEXT NOT NULL DEFAULT '',
  ts        INTEGER NOT NULL,
  -- 1=可展示 2=生成失败（当天不再重试，避免反复打模型）
  state     INTEGER NOT NULL DEFAULT 1,
  err       TEXT NOT NULL DEFAULT '',
  -- 被选中的原文（JSON：[{n,id,title,src}]）。渲染时把正文里的〔编号〕
  -- 换成 /a/<id> 链接，点小标题就能跳原文 —— 这一点必须在生成时记下来，
  -- 事后再想反推「第 3 条是哪篇」是不可能的。
  items     TEXT NOT NULL DEFAULT '[]',
  -- 本次生成实际烧掉的 token（接口 usage 原值，含缓存命中部分）。
  -- 存下来是为了能回答「这个月花了多少」，而不是靠估算 ——
  -- 按字符数估中文偏差不大，但英文源、JSON 结构和价目表一叠加就失真。
  in_tokens  INTEGER NOT NULL DEFAULT 0,
  out_tokens INTEGER NOT NULL DEFAULT 0,
  cache_tokens INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day, cat)
);

CREATE TABLE IF NOT EXISTS images (
  name TEXT PRIMARY KEY,          -- <sha1前12><扩展名>，同时也是磁盘文件名
  url  TEXT NOT NULL,             -- 原图地址，首次取图时才下载
  ref  TEXT DEFAULT '',
  ct   TEXT DEFAULT '',
  size INTEGER DEFAULT 0,
  ts   INTEGER DEFAULT 0
  -- scaled 用 ALTER 补（见 __init__），不能写在这里：老库执行 SCHEMA 时会报 no such column
);

-- 外文文章的中文译文。一篇一条：按需翻译、翻完永久复用。
-- 不塞进 articles 是因为它是**用户触发**的结果而不是抓取结果 ——
-- 重抓、去重合并、改分类都不该把它弄丢或弄脏。
CREATE TABLE IF NOT EXISTS translations (
  aid       TEXT PRIMARY KEY,
  title     TEXT NOT NULL DEFAULT '',
  body      TEXT NOT NULL DEFAULT '',
  src_chars INTEGER NOT NULL DEFAULT 0,
  ts        INTEGER NOT NULL
);
"""

FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts
USING fts5(id UNINDEXED, title, body, tokenize='trigram');
"""

DEFAULT_PREFS = {
    "theme": "day",      # day | night
    "font": "m",         # s | m | l
    "imgs": "1",         # 1 显示插图 0 关闭
    "size": "5",         # 列表每页条数（render.PAGE_SIZES 首项）
    "order": "new",      # new | old
    "days": "7",         # 只看最近几天（1/3/7），与 KEEP_DAYS 上限一致
}


def _synchronized(fn):
    """串行化 DB 访问。

    **这是必需的**：抓取用 4 个线程并发跑，而它们共用同一个 sqlite3 连接。
    sqlite3 连接不是线程安全的，并发写会抛 `OperationalError`，表现为
    「有的源明明抓到了却一条都没入库」—— 这个坑只有并发自测才能暴露出来。
    加锁只包住 DB 操作，网络 I/O 仍然并发，性能不受影响。
    """
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


def spread_sources(rows, key: str = "source_id", span: int = 5) -> list:
    """把同一来源的连续条目打散，避免首页被某个高频源刷屏。

    为什么需要：界面、IT之家、中新网一天几十上百条，纯粹按时间排的话，
    首页前 5 条经常 3~4 条来自同一家 —— 看着像那个站的镜像，不像新闻聚合。
    实测首页前 40 条里中新网 10 条、IT之家 9 条、快科技 7 条。

    为什么只在页内交换：**绝不跨页移动**。跨页会破坏分页边界，
    出现「第 2 页和第 3 页各出现同一条」或「某条谁都看不到」。
    页内交换后总条数与集合完全不变，只是顺序变了。

    span 是回看窗口，默认 5 = 一屏 5 条。取 3 时实测仍会出现
    「第 1、4、5 条都是 InfoQ」—— 第 4 条距离第 1 条正好跨出窗口，
    所以窗口要覆盖一整屏才有意义。
    """
    out = list(rows)
    n = len(out)
    for i in range(n):
        cur = out[i][key]
        recent = [out[j][key] for j in range(max(0, i - span), i)]
        if cur not in recent:
            continue
        # 往后找一个不同源、且它自己也不与更前面重复的条目来换
        for j in range(i + 1, min(n, i + span * 3)):
            if out[j][key] != cur and out[j][key] not in recent:
                out[i], out[j] = out[j], out[i]
                break
    return out


class Store:
    def __init__(self, db_path: Path) -> None:
        self._lock = threading.RLock()
        self.path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        # 默认缓存只有 2MB —— 索引加起来就超过它了。这台机器是机械盘，
        # 一次随机读 10~20ms，多翻一次索引就是几百毫秒。给到 16MB 让索引常驻，
        # 首页从「每次重读索引」变成「命中内存」。
        self.conn.execute("PRAGMA cache_size=-16000")
        self.conn.executescript(SCHEMA)
        # 轻量迁移：老库缺列时补上（缓存库，不追求完整迁移框架）
        for ddl in ("ALTER TABLE images ADD COLUMN ref TEXT DEFAULT ''",
                    # scaled: 0=未处理 1=已缩到手机尺寸 -1=试过但缩不了（原图保留）
                    "ALTER TABLE images ADD COLUMN scaled INTEGER DEFAULT 0",
                    "ALTER TABLE articles ADD COLUMN cat TEXT DEFAULT ''",
                    "ALTER TABLE articles ADD COLUMN cat_src TEXT DEFAULT ''",
                    "ALTER TABLE chats ADD COLUMN q TEXT DEFAULT ''",
                    "ALTER TABLE sources ADD COLUMN home INTEGER NOT NULL DEFAULT 1",
                    "ALTER TABLE sources ADD COLUMN limit_items INTEGER NOT NULL DEFAULT 60",
                    "ALTER TABLE sources ADD COLUMN feed_full INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE summaries ADD COLUMN items TEXT NOT NULL DEFAULT '[]'",
                    "ALTER TABLE summaries ADD COLUMN in_tokens INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE summaries ADD COLUMN out_tokens INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE summaries ADD COLUMN cache_tokens INTEGER NOT NULL DEFAULT 0",):
            try:
                self.conn.execute(ddl)
            except sqlite3.OperationalError:
                pass
        # cat 索引必须在 ALTER 补列之后建，否则旧库执行 SCHEMA 时直接报
        # `no such column: cat`
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_art_cat "
            "ON articles(shadow, cat, published_at DESC)")
        # 去重用的**覆盖索引**：dedupe_all 只需要按 url / fp 分组找重复键，
        # 用这两条索引就能在不回表的情况下顺序扫完（机械盘上 1 万条量级是毫秒级）。
        # 没有它们的时候 SQLite 要么全表 fetchall（读 body 大字段），要么每行
        # 随机回表查 shadow —— 前者实测 200 秒以上。
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_art_durl ON articles(shadow, url)")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_art_dfp "
            "ON articles(shadow, fp, published_at)")
        # 空分类回填是启动时唯一要扫全表的查询。用**部分索引**把它变成
        # 「有事才扫」：正常库里这个索引一条都不含，查询直接返回；
        # 只有真留下空分类的行时才会被走到。
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_art_nocat ON articles(id) "
            "WHERE cat IS NULL OR cat = ''")
        self.fts_ok = True
        try:
            self.conn.executescript(FTS_SCHEMA)
        except sqlite3.OperationalError:
            self.fts_ok = False          # 没有 FTS5 就整站退化为 LIKE，不让服务起不来
        self.conn.commit()
        self._backfill_cat()

    def _backfill_cat(self) -> int:
        """给 cat 为空的老文章补分类。库里最多几千条，全扫一遍即可。"""
        rows = self.conn.execute(
            """SELECT a.id, a.title, COALESCE(s.category,'') AS sc
               FROM articles a LEFT JOIN sources s ON s.id=a.source_id
               WHERE a.cat IS NULL OR a.cat=''""").fetchall()
        if not rows:
            return 0
        self.conn.executemany(
            "UPDATE articles SET cat=? WHERE id=?",
            [(classify.classify(r["title"], r["sc"]), r["id"]) for r in rows])
        self.conn.commit()
        return len(rows)

    # ------------------------------------------------------------ 源

    @_synchronized
    def source_row(self, sid: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()

    @_synchronized
    def all_sources(self, only_enabled: bool = False) -> list[sqlite3.Row]:
        sql = "SELECT * FROM sources"
        if only_enabled:
            sql += " WHERE enabled=1"
        sql += " ORDER BY priority, name"
        return self.conn.execute(sql).fetchall()

    @_synchronized
    def upsert_source(self, src: dict) -> None:
        self.conn.execute(
            """INSERT INTO sources
                 (id,name,url,category,enabled,priority,home,limit_items,feed_full)
               VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                 name=excluded.name, url=excluded.url,
                 category=excluded.category, priority=excluded.priority,
                 home=excluded.home, limit_items=excluded.limit_items,
                 feed_full=excluded.feed_full""",
            (src["id"], src["name"], src["url"], src.get("category", "综合"),
             1 if src.get("enabled", True) else 0, int(src.get("priority", 5)),
             1 if src.get("home", True) else 0, int(src.get("limit_items", 60)),
             1 if src.get("feed_full") else 0),
        )
        self.conn.commit()

    @_synchronized
    def set_source_enabled(self, sid: str, on: bool) -> None:
        self.conn.execute("UPDATE sources SET enabled=? WHERE id=?", (1 if on else 0, sid))
        self.conn.commit()

    @_synchronized
    def hide(self, aid: str) -> None:
        """把条目移出列表（shadow=1）。

        用于「无论如何都读不了」的文章：Al-Monitor 的付费墙条目
        既没有正文、feed 也没给摘要，点开是空白页 —— 留在列表里纯属浪费一次点击。
        """
        self.conn.execute("UPDATE articles SET shadow=1 WHERE id=?", (aid,))
        self.conn.commit()

    @_synchronized
    def due_sources(self, ttl_map: dict[str, int], force: bool = False,
                    max_priority: int = 99) -> list[sqlite3.Row]:
        """挑出该抓的源。ttl_map: {category: 秒}。"""
        now = int(time.time())
        out = []
        for row in self.all_sources(only_enabled=True):
            if row["priority"] > max_priority:
                continue
            ttl = ttl_map.get(row["category"], 1200)
            if force or now - (row["last_fetch"] or 0) >= ttl:
                out.append(row)
        return out

    @_synchronized
    def mark_fetch(self, sid: str, status: str, ok: bool) -> None:
        if ok:
            self.conn.execute(
                "UPDATE sources SET last_fetch=?, last_status=?, fail_streak=0 WHERE id=?",
                (int(time.time()), status, sid))
        else:
            self.conn.execute(
                "UPDATE sources SET last_fetch=?, last_status=?, fail_streak=fail_streak+1 WHERE id=?",
                (int(time.time()), status, sid))
            # 连续失败 8 次自动停用，避免每轮都白等超时
            self.conn.execute(
                "UPDATE sources SET enabled=0 WHERE id=? AND fail_streak>=8", (sid,))
        self.conn.commit()

    @_synchronized
    def save_etag(self, sid: str, etag: str | None, modified: str | None) -> None:
        self.conn.execute("UPDATE sources SET etag=?, last_modified=? WHERE id=?",
                          (etag, modified, sid))
        self.conn.commit()

    # ------------------------------------------------------------ 文章

    @_synchronized
    def article_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]

    @_synchronized
    def insert_article(self, art: dict) -> bool:
        """入库。返回是否真的新增。跨源判重在这里完成。

        判重不只是「留第一条」：同题文章里**正文更完整的那条当主文章**。
        否则会出现「先入库的是只有一句话摘要的源，后面带全文的源被降为影子」，
        列表点进去看不到正文 —— 这在真实源组合里很容易发生（中新网 212 字 vs 极客公园全文）。
        """
        # 超过保留期的条目直接丢弃，绝不入库。
        # feed 常常一次给出 2 周历史（实测极客公园一次 15 条是 7~11 天前的），
        # 只在查询层过滤的话，「prune 清掉 → 下一轮抓取又原样写回」会周期性复发，
        # 库里永远留着一批永远不该被看到的旧闻。
        if art["published_at"] < int(time.time()) - KEEP_DAYS * 86400:
            return False

        # 编辑系统残留的占位稿（「ZZ THROWAWAY review-date test 7 form hand」）
        # 不是新闻，进列表就是噪声
        if JUNK_TITLE.search(art.get("title") or ""):
            return False

        # 未来时间戳一律夹到现在。有的源会在发布前就写好 pubDate（实测 InfoQ
        # 一次给出比当前时间晚 7.6 小时的条目），这类条目会**永久霸占列表首位**，
        # 还一直显示「刚刚」—— 用户刷一天都看到同一条在最上面。
        # 留 10 分钟容忍度：正常源偶尔有几分钟时钟偏差，不该被改写。
        now = int(time.time())
        if art["published_at"] > now + 600:
            art["published_at"] = now

        if self.conn.execute("SELECT id FROM articles WHERE id=?", (art["id"],)).fetchone():
            return False

        # 判重两条线：**同 URL 一律视为同一条**（不受时间窗限制），
        # 不同 URL 则靠标题指纹 + 72 小时窗口认「同一事件的不同报道」。
        # 只按 fp 判重会漏掉「同一篇文章被总站滚动源和分频道源各抓一次」的情况。
        dup = self.conn.execute(
            """SELECT id, body_state, dup_json, dup_count FROM articles
               WHERE shadow=0 AND id<>?
                 AND (url=? OR (fp=? AND ABS(published_at-?) <= ?))
               ORDER BY CASE WHEN url=? THEN 0 ELSE 1 END, published_at DESC
               LIMIT 1""",
            (art["id"], art["url"], art["fp"], art["published_at"], DUP_WINDOW,
             art["url"])).fetchone()

        cat = art.get("cat") or ""
        cat_src = "rule"
        if not cat:
            sr = self.conn.execute("SELECT category FROM sources WHERE id=?",
                                   (art["source_id"],)).fetchone()
            cat, cat_src = classify.classify_ex(art["title"], sr[0] if sr else "")

        promote = bool(dup) and art.get("body_state", 0) > dup["body_state"]
        shadow = 1 if (dup and not promote) else 0

        self.conn.execute(
            """INSERT INTO articles
               (id,source_id,guid,url,title,author,published_at,summary,body,
                body_state,img_json,fp,cat,cat_src,shadow,dup_count,dup_json,fetched_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,'[]',?)""",
            (art["id"], art["source_id"], art.get("guid", ""), art["url"], art["title"],
             art.get("author", ""), art["published_at"], art.get("summary", ""),
             art.get("body", ""), art.get("body_state", 0),
             json.dumps(art.get("imgs", []), ensure_ascii=False),
             art["fp"], cat, cat_src, shadow, int(time.time())),
        )

        if dup:
            old_entry = self._dup_entry(dup["id"])
            if promote:
                # 新文章顶替为主：旧主降为影子，它的其它同题源一并挂到新主上
                self.conn.execute("UPDATE articles SET shadow=1 WHERE id=?", (dup["id"],))
                dups = [old_entry] + json.loads(dup["dup_json"] or "[]")
                self.conn.execute(
                    "UPDATE articles SET dup_json=?, dup_count=? WHERE id=?",
                    (json.dumps(dups, ensure_ascii=False), len(dups), art["id"]))
            else:
                dups = json.loads(dup["dup_json"] or "[]") + [self._dup_entry(art["id"])]
                self.conn.execute(
                    "UPDATE articles SET dup_json=?, dup_count=? WHERE id=?",
                    (json.dumps(dups, ensure_ascii=False), len(dups), dup["id"]))

        self.conn.commit()
        if self.fts_ok:
            self._reindex(art["id"], art["title"], art.get("body", ""), primary=not shadow)
            if promote:
                self._reindex(dup["id"], "", "", primary=False)
        self.save_images(art.get("imgs", []))
        return True

    def _dup_entry(self, aid: str) -> dict:
        row = self.conn.execute(
            """SELECT a.source_id, a.url, a.title, s.name
               FROM articles a LEFT JOIN sources s ON s.id=a.source_id
               WHERE a.id=?""", (aid,)).fetchone()
        if not row:
            return {"s": "", "n": aid, "u": "", "t": ""}
        return {"s": row[0], "n": row[3] or row[0], "u": row[1], "t": row[2]}

    def _reindex(self, aid: str, title: str, body: str, *, primary: bool) -> None:
        """同步全文索引：影子行不入索引，主文章变更时先删后插。"""
        if not self.fts_ok:
            return
        try:
            self.conn.execute("DELETE FROM articles_fts WHERE id=?", (aid,))
            if primary:
                self.conn.execute(
                    "INSERT INTO articles_fts (id,title,body) VALUES (?,?,?)",
                    (aid, title, body))
            self.conn.commit()
        except sqlite3.OperationalError:
            self.fts_ok = False

    @_synchronized
    def get(self, aid: str) -> sqlite3.Row | None:
        return self.conn.execute(
            """SELECT a.*, s.name AS source_name, s.category
               FROM articles a LEFT JOIN sources s ON s.id=a.source_id
               WHERE a.id=?""", (aid,)).fetchone()

    # ------------------------------------------------------------ 图片映射

    @_synchronized
    def save_images(self, imgs: list[dict]) -> None:
        """记录 name → 原图 URL，供 /i/<name> 首次取图时使用。幂等。"""
        if not imgs:
            return
        now = int(time.time())
        for d in imgs:
            if not d.get("n") or not d.get("u"):
                continue
            self.conn.execute(
                "INSERT OR IGNORE INTO images (name,url,ref,ct,size,ts)"
                " VALUES (?,?,?,'',0,?)",
                (d["n"], d["u"], d.get("r", ""), now))
        self.conn.commit()

    @_synchronized
    def image_url(self, name: str) -> tuple[str, str]:
        """返回 (原图 URL, 取图用 Referer)。"""
        row = self.conn.execute("SELECT url,ref FROM images WHERE name=?", (name,)).fetchone()
        return (row[0], row[1] or "") if row else ("", "")

    @_synchronized
    def image_meta(self, name: str) -> dict:
        row = self.conn.execute(
            "SELECT ct,size,scaled FROM images WHERE name=?", (name,)).fetchone()
        return ({"ct": row[0], "size": row[1], "scaled": row[2] or 0}
                if row else {})

    @_synchronized
    def set_image_meta(self, name: str, ct: str, size: int,
                       scaled: int | None = None) -> None:
        if scaled is None:
            self.conn.execute(
                "UPDATE images SET ct=?, size=? WHERE name=?", (ct, size, name))
        else:
            self.conn.execute(
                "UPDATE images SET ct=?, size=?, scaled=? WHERE name=?",
                (ct, size, scaled, name))
        self.conn.commit()

    @_synchronized
    def reset_scaled(self) -> int:
        """把所有图标记为「未缩过」，下次请求时重新按当前尺寸处理。

        改了 `img_max_width` 之后必须跑一次，否则已缩过的图不会重做 ——
        用户会以为配置没生效（和偏好里的 size 夹逼是同一类坑）。
        """
        cur = self.conn.execute("UPDATE images SET scaled=0 WHERE scaled<>0")
        self.conn.commit()
        return cur.rowcount

    @_synchronized
    def cached_image_paths(self) -> list[tuple[str, int]]:
        """已落盘的 (图片名, 字节数)。供批量重缩使用。"""
        return [(r[0], int(r[1] or 0)) for r in self.conn.execute(
            "SELECT name, size FROM images WHERE size>0")]

    @_synchronized
    def referenced_images(self) -> set[str]:
        """还在被文章引用的图片名。清理孤儿图时用它当白名单。"""
        out: set[str] = set()
        for r in self.conn.execute(
                "SELECT img_json FROM articles WHERE img_json NOT IN ('','[]')"):
            try:
                data = json.loads(r[0] or "[]")
            except Exception:                    # noqa: BLE001
                continue
            for d in data:
                n = d.get("n") if isinstance(d, dict) else ""
                if n:
                    out.add(n)
        return out

    @_synchronized
    def clamp_future(self) -> int:
        """把库里已有的未来时间戳夹到现在。返回修正条数。

        入库时已经夹过，这里处理历史数据 —— 不清的话那批条目会一直顶在
        列表最前面（实测 InfoQ 有 3 条比当前时间晚 7.6 小时）。
        """
        now = int(time.time())
        cur = self.conn.execute(
            "UPDATE articles SET published_at=? WHERE published_at > ?",
            (now, now + 600))
        self.conn.commit()
        return cur.rowcount

    @_synchronized
    def body_candidates(self, limit: int = 6, hours: int = 48) -> list[sqlite3.Row]:
        """待补全正文的条目：state=0（只有 feed 摘要）且足够新。

        排序按发布时间新→旧：用户最可能点开的是刚出来的新闻，
        先补它们，命中率最高。

        **窗口是「最近 N 小时」与「最新那批」取并集**：
        只写死 `published_at >= now - hours` 会有一个隐蔽的坑 ——
        服务停几天再启动时，库里最新一条也已经是几天前，窗口内空空如也，
        预抓会一直 `no-candidate`，那些文章永远补不上正文。
        所以额外放行「最新的一批」：即使它们整体偏旧也照补。
        """
        since = int(time.time()) - max(1, hours) * 3600
        # 排除 feed_full 源（Solidot / 联合国新闻 / 开源中国）：
        # 它们的 feed 内容就是全部，原文页要么没正文、要么反爬。
        # 不排除的话后台会反复去抓、全部失败、标成 state=3，
        # 而那本该是完整的正文。（新建的源没有这个字段，默认不排除。）
        return self.conn.execute(
            """SELECT a.id, a.title, a.url, a.source_id, a.summary, a.body, a.body_state
               FROM articles a LEFT JOIN sources s ON s.id = a.source_id
               WHERE a.shadow=0 AND a.body_state=0 AND a.url LIKE 'http%'
                 AND COALESCE(s.feed_full, 0) = 0
                 AND (a.published_at >= ? OR a.id IN (
                       SELECT a2.id FROM articles a2
                       LEFT JOIN sources s2 ON s2.id = a2.source_id
                       WHERE a2.shadow=0 AND a2.body_state=0 AND a2.url LIKE 'http%'
                         AND COALESCE(s2.feed_full, 0) = 0
                       ORDER BY a2.published_at DESC LIMIT ?))
               ORDER BY a.published_at DESC LIMIT ?""",
            (since, int(limit), int(limit))).fetchall()

    @_synchronized
    def ai_cat_candidates(self, limit: int = 20) -> list[sqlite3.Row]:
        """需要模型重新判断类别的文章：关键词没命中、只靠源分类兜底的那批。

        只取 `cat_src='source'`（有源分类但规则没命中）与 `'none'`（连源分类都没有）。
        规则命中的不送 —— 那批多数已经对了，送进去只是白花钱。空串是旧库数据，
        按「未判定」一并纳入，让历史条目也能被纠正一次。

        排序按发布时间新→旧：新内容先纠正，用户马上能看到效果。
        """
        return self.conn.execute(
            """SELECT id, title, cat, cat_src FROM articles
               WHERE shadow=0 AND COALESCE(cat_src,'') IN ('', 'source', 'none')
                 AND published_at >= ?
               ORDER BY published_at DESC LIMIT ?""",
            (int(time.time()) - KEEP_DAYS * 86400, int(limit))).fetchall()

    @_synchronized
    def set_cat_ai(self, aid: str, cat: str) -> None:
        """写入模型判定的类别。cat_src 标成 ai，之后不会再被送去判一次。"""
        self.conn.execute(
            "UPDATE articles SET cat=?, cat_src='ai' WHERE id=?", (cat, aid))
        self.conn.commit()

    @_synchronized
    def mark_cat_checked(self, aid: str) -> None:
        """模型看过但维持原判（或输出不可用时）也打个标记，避免每轮重复送。

        不标的话，同一批「规则判不出」的文章会被反复送进模型 —— 每轮都花钱，
        而且因为它们一直留在候选集里，新文章永远排不上。
        """
        self.conn.execute(
            "UPDATE articles SET cat_src=CASE WHEN COALESCE(cat_src,'')=''"
            " THEN 'source' ELSE cat_src END || '+chk' WHERE id=?", (aid,))
        self.conn.commit()

    @_synchronized
    def cat_src_stats(self) -> dict:
        out = {}
        for r in self.conn.execute(
                "SELECT COALESCE(NULLIF(cat_src,''),'(旧)') k, COUNT(*) n"
                " FROM articles WHERE shadow=0 GROUP BY k"):
            out[r[0]] = r[1]
        return out

    @_synchronized
    def ai_cat_log(self) -> dict:
        """今天已用掉多少次模型调用（用于每日上限）。"""
        key = time.strftime("%Y-%m-%d")
        row = self.conn.execute(
            "SELECT n FROM ai_log WHERE day=?", (key,)).fetchone()
        return {"day": key, "n": int(row[0]) if row else 0}

    @_synchronized
    def bump_ai_cat_log(self, n: int = 1) -> int:
        key = time.strftime("%Y-%m-%d")
        self.conn.execute(
            "INSERT INTO ai_log (day,n) VALUES (?,?)"
            " ON CONFLICT(day) DO UPDATE SET n=n+?", (key, n, n))
        self.conn.commit()
        return self.ai_cat_log()["n"]

    @_synchronized
    def backfill_images(self, interval_days: int = 7) -> int:
        """启动自愈：把 img_json 引用了、images 表却没有的图补上。

        没有记录就等于「不知道去哪取」，请求进来只能 404 —— 页面上就是破图。
        历史库里有这种残留（早期版本某些写入路径漏了存图），补一次即可自愈。

        **必须节流**：扫描条件是 `img_json NOT IN ('','[]')`，无法走任何索引，
        等于把 1.4 万行（含 body 大字段）全读一遍 —— 这台机械盘上实测 150 秒
        以上。它只是一次性自愈（早就补完了），不节流就是「每次重启都卡几分钟
        才能对外服务」；而看门狗 5 分钟判一次失败就会再杀一遍，形成
        「重启 → 没启动完 → 判失败 → 再重启」的死循环，服务永远起不来。
        用 kv 记时间，默认 7 天内不再重复扫。
        """
        now = int(time.time())
        row = self.conn.execute(
            "SELECT v FROM kv WHERE k='images_backfill_ts'").fetchone()
        try:
            last = int(str(row[0]).strip()) if row else 0
        except (TypeError, ValueError):
            last = 0
        if last and now - last < max(0, int(interval_days)) * 86400:
            return 0
        n = self._backfill_images_once(now)
        # 只在正常跑完后记时间；中途异常就不写，留给下次启动重试。
        self.conn.execute(
            "INSERT INTO kv (k,v) VALUES ('images_backfill_ts',?)"
            " ON CONFLICT(k) DO UPDATE SET v=excluded.v", (str(now),))
        self.conn.commit()
        return n

    def _backfill_images_once(self, now: int) -> int:
        missing: dict[str, str] = {}
        for r in self.conn.execute(
                "SELECT img_json FROM articles WHERE img_json NOT IN ('','[]')"):
            try:
                data = json.loads(r[0] or "[]")
            except Exception:                    # noqa: BLE001
                continue
            for d in data:
                if not isinstance(d, dict):
                    continue
                n, u = d.get("n") or "", d.get("u") or ""
                if n and u:
                    missing[n] = u
        if not missing:
            return 0
        have = {r[0] for r in self.conn.execute("SELECT name FROM images")}
        todo = [(n, u) for n, u in missing.items() if n not in have]
        if not todo:
            return 0
        self.conn.executemany(
            "INSERT OR IGNORE INTO images (name,url,ref,ct,size,ts)"
            " VALUES (?,?,'','',0,?)",
            [(n, u, now) for n, u in todo])
        self.conn.commit()
        return len(todo)

    @_synchronized
    def image_orphans(self, keep: set[str]) -> list[str]:
        """已经没有任何文章引用的图片名（文章过了保留期被 prune 掉之后产生）。

        不清理的话 images 表与 img 目录只增不减：单张上限已经放到 2.5MB，
        跑几天就是几百 MB 的死图。
        """
        return [r[0] for r in self.conn.execute("SELECT name FROM images")
                if r[0] not in keep]

    @_synchronized
    def drop_images(self, names: list[str]) -> int:
        if not names:
            return 0
        self.conn.executemany("DELETE FROM images WHERE name=?", [(n,) for n in names])
        self.conn.commit()
        return len(names)

    @_synchronized
    def image_cache_size(self) -> tuple[int, int]:
        """(已缓存张数, 总字节)。只统计真正落过盘的（size>0）。"""
        row = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(size),0) FROM images WHERE size>0").fetchone()
        return int(row[0] or 0), int(row[1] or 0)

    @_synchronized
    def oldest_cached_images(self, limit: int) -> list[tuple[str, int]]:
        """按记录时间从旧到新取已缓存的 (图片名, 字节数)，用于容量封顶时淘汰。"""
        return [(r[0], int(r[1] or 0)) for r in self.conn.execute(
            "SELECT name, size FROM images WHERE size>0 ORDER BY ts ASC LIMIT ?",
            (limit,))]

    @_synchronized
    def set_body(self, aid: str, body: str, imgs: list[dict], state: int) -> None:
        self.conn.execute(
            "UPDATE articles SET body=?, img_json=?, body_state=? WHERE id=?",
            (body, json.dumps(imgs, ensure_ascii=False), state, aid))
        # 抓完既没正文也没摘要 = 点开必然是空白页。
        # 实测中新网的「新闻早报 / 夜读」是 /iframe/ 页，正文在 iframe 里，
        # 提取器拿不到任何文字；留在列表里只会让用户白点一次。
        if state == 3 and not (body or "").strip():
            self.conn.execute("UPDATE articles SET shadow=1 WHERE id=?", (aid,))
        # 同源同正文 = 同一篇稿件换了 URL 和标题。
        # 实测 Al-Monitor 的 COP31 报道有 5 个 slug（标题分别是
        # "talks collapse / set to collapse / break down …"），页面互相 302 到同一篇，
        # 正文完全一样。不处理的话列表里会出现 5 条看起来不同的同一篇新闻。
        # 只按**完全相同的正文**判（≥150 字），不做相似度 —— 宁可漏判不可误杀。
        if state == 2 and body and len(body) >= 150:
            me = self.conn.execute(
                "SELECT source_id FROM articles WHERE id=?", (aid,)).fetchone()
            if me:
                other = self.conn.execute(
                    "SELECT id FROM articles WHERE shadow=0 AND id<>? AND source_id=?"
                    " AND body=? LIMIT 1", (aid, me["source_id"], body)).fetchone()
                if other:
                    self.conn.execute("UPDATE articles SET shadow=1 WHERE id=?", (aid,))
        if self.fts_ok:
            try:
                self.conn.execute("DELETE FROM articles_fts WHERE id=?", (aid,))
                title = self.conn.execute(
                    "SELECT title FROM articles WHERE id=?", (aid,)).fetchone()
                self.conn.execute(
                    "INSERT INTO articles_fts (id,title,body) VALUES (?,?,?)",
                    (aid, title[0] if title else "", body))
            except sqlite3.OperationalError:
                self.fts_ok = False
        self.conn.commit()
        self.save_images(imgs)

    # ---- 外文译文（用户点「译成中文」时才写，翻完永久复用）

    @_synchronized
    def save_translation(self, aid: str, title: str, body: str,
                         src_chars: int = 0) -> None:
        self.conn.execute(
            """INSERT INTO translations (aid,title,body,src_chars,ts)
               VALUES (?,?,?,?,?)
               ON CONFLICT(aid) DO UPDATE SET
                 title=excluded.title, body=excluded.body,
                 src_chars=excluded.src_chars, ts=excluded.ts""",
            (aid, title, body, int(src_chars), int(time.time())))
        self.conn.commit()

    @_synchronized
    def translation(self, aid: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT aid,title,body,src_chars,ts FROM translations WHERE aid=?",
            (aid,)).fetchone()

    @_synchronized
    def zh_titles(self, ids) -> dict[str, str]:
        """批量取中文标题，供列表页把已翻过的条目直接显示成中文。

        纯查库、零成本 —— 这正是「翻过的文章在列表里永久变中文」的实现，
        不需要为列表额外调模型。
        """
        ids = [i for i in dict.fromkeys(ids or []) if i]
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        rows = self.conn.execute(
            "SELECT aid,title FROM translations WHERE aid IN (%s)" % marks, ids)
        return {r["aid"]: r["title"] for r in rows if r["title"]}

    @_synchronized
    def translation_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM translations").fetchone()[0]

    @_synchronized
    def dedupe_all(self) -> int:
        """全表合并重复：同 URL、或同指纹且 72 小时内，只保留一条主文章。

        入库时已判重，但两个源在同一轮刷新的不同线程里可能各查各的
        （彼此的插入都还没提交），于是同一条新闻留成两条 shadow=0 ——
        实测中新网总站滚动源与财经频道源就出现过这种情况。
        每轮刷新后跑一次兜底，保证列表里 URL 与指纹都不重复。

        保留优先级：正文更完整的 > 发布更早的（同质量时保留首发）。

        **为什么不再全表 fetchall**：老实现把 shadow=0 的所有行（含 body
        大字段）取回内存再排序。库长到 1.4 万条、盘是机械盘时这一句要跑
        200 秒以上，而它每 30 秒来一次 —— 整站页面全堵在这把锁后面。
        现在先用覆盖索引分组，「确实有重复的键」一次只读索引（顺序扫，
        毫秒级），再只为这些组回表取整行。没有重复时开销接近 0。
        """
        dup_urls = [r[0] for r in self.conn.execute(
            "SELECT url FROM articles WHERE shadow=0"
            " GROUP BY url HAVING COUNT(*) > 1")]
        dup_fps = [r[0] for r in self.conn.execute(
            "SELECT fp FROM articles WHERE shadow=0 AND fp<>''"
            " GROUP BY fp HAVING COUNT(*) > 1")]
        if not dup_urls and not dup_fps:
            return 0
        merged = 0
        # url 先、fp 后，与老的单遍实现同序：被 url 判成重复的行降为影子后，
        # fp 那一遍的 `shadow=0` 自然把它排除，不会重复处理。
        for key, values in (("url", dup_urls), ("fp", dup_fps)):
            for i in range(0, len(values), 200):
                merged += self._merge_groups(key, values[i:i + 200])
        if merged:
            self.conn.commit()
        return merged

    def _merge_groups(self, key: str, values: list) -> int:
        """处理一批重复键：组内留一条主文章，其余降为影子。

        组内排序与老实现的全局排序完全一致（body_state DESC, published_at ASC,
        id ASC），所以「谁是主文章」的结果与改造前逐条相同 —— 这次只换查法，
        不换判定。
        """
        marks = ",".join("?" * len(values))
        rows = self.conn.execute(
            "SELECT id,url,fp,published_at,body_state,source_id,title"
            " FROM articles WHERE shadow=0 AND " + key + " IN (" + marks + ")",
            values).fetchall()
        groups: dict[str, list] = {}
        for r in rows:
            groups.setdefault(r[key], []).append(r)
        merged = 0
        for grp in groups.values():
            if len(grp) < 2:
                continue
            grp.sort(key=lambda r: (-r["body_state"], r["published_at"], r["id"]))
            master = grp[0]
            for r in grp[1:]:
                # 指纹相同但时间差超出窗口 = 不同事件（标题撞车的巧合），
                # 与老实现一致：不合并，也不把它当成新的锚点。
                if key == "fp" and abs(r["published_at"] - master["published_at"]) > DUP_WINDOW:
                    continue
                self._absorb(master["id"], r)
                merged += 1
        return merged

    def _absorb(self, master_id: str, row) -> None:
        """把重复行降为影子，并登记到主文章的「等 N 源」。"""
        self.conn.execute("UPDATE articles SET shadow=1 WHERE id=?", (row["id"],))
        m = self.conn.execute("SELECT dup_json FROM articles WHERE id=?",
                              (master_id,)).fetchone()
        dups = json.loads((m["dup_json"] if m else "") or "[]")
        if not any(d.get("u") == row["url"] and d.get("s") == row["source_id"]
                   for d in dups):
            src = self.conn.execute("SELECT name FROM sources WHERE id=?",
                                    (row["source_id"],)).fetchone()
            dups.append({"s": row["source_id"], "n": (src[0] if src else row["source_id"]),
                         "u": row["url"], "t": row["title"]})
        self.conn.execute(
            "UPDATE articles SET dup_json=?, dup_count=? WHERE id=?",
            (json.dumps(dups, ensure_ascii=False), len(dups), master_id))
        if self.fts_ok:
            self._reindex(row["id"], "", "", primary=False)

    @_synchronized
    def cat_counts(self, since: int = 0) -> dict[str, int]:
        """各频道现有条数，用于频道栏只显示非空分类。

        `since` 必须与列表页的时间窗一致，否则会出现「频道栏说有 20 条，
        点进去空页」的错位。
        """
        sql = "SELECT cat, COUNT(*) n FROM articles WHERE shadow=0"
        args: list = []
        if since:
            sql += " AND published_at>=?"
            args.append(since)
        # **必须按 cat 原列分组，不能 GROUP BY 表达式**。
        # 写成 `GROUP BY COALESCE(NULLIF(cat,''),'综合')` 时 SQLite 命中不了
        # idx_art_cat(shadow,cat,published_at)：执行计划退化成
        # 「SEARCH USING INDEX idx_art_pub + USE TEMP B-TREE FOR GROUP BY」，
        # 等于把 1.4 万行连 body 大字段一起扫出来再排序 —— 这台机械盘上
        # 实测 77 秒，首页每次请求都要跑这一句，直接把页面拖到超时。
        # 按原列分组后走 COVERING INDEX idx_art_cat，1.2 秒，结果完全相同。
        # 空分类的归并放在 Python 侧做（原 SQL 里的 NULLIF/COALESCE 语义保留）。
        rows = self.conn.execute(sql + " GROUP BY cat", args).fetchall()
        out: dict[str, int] = {}
        for r in rows:
            key = (r[0] or "").strip() or "综合"
            out[key] = out.get(key, 0) + r[1]
        return out

    @_synchronized
    def list_articles(self, *, uid: str, category: str = "", page: int = 1,
                      size: int = 20, order: str = "new", q: str = "",
                      only_unread: bool = False, only_star: bool = False,
                      since: int = 0, source_id: str = "", home_only: bool = False
                      ) -> tuple[list[sqlite3.Row], int]:
        where, args, empty = self._list_where(
            uid=uid, category=category, q=q, only_unread=only_unread,
            only_star=only_star, since=since, source_id=source_id,
            home_only=home_only)
        if empty:
            return [], 0

        w = " WHERE " + " AND ".join(where)
        base = ("FROM articles a LEFT JOIN sources s ON s.id=a.source_id" + w)
        # COUNT 只在 where 真的引用 sources 时才 JOIN。LEFT JOIN 会让 SQLite
        # 换一条更宽的索引并多一层查找 —— 机械盘上实测 0.44s（不 JOIN）
        # 对 11.05s（JOIN），而首页每次请求都要跑这一句。
        needs_src = any("s." in cond for cond in where)
        count_base = ("FROM articles a LEFT JOIN sources s ON s.id=a.source_id"
                      if needs_src else "FROM articles a")
        total = self.conn.execute("SELECT COUNT(*) " + count_base + w,
                                  args).fetchone()[0]
        direction = "ASC" if order == "old" else "DESC"
        if only_star:
            direction = "DESC"
            order_by = " (SELECT ts FROM stars WHERE uid=? AND article_id=a.id) DESC, a.id DESC "
            args2 = args + [uid]
            rows = self.conn.execute(
                """SELECT a.id,a.title,a.url,a.published_at,a.summary,a.body_state,
                          a.img_json,a.body,a.dup_count,a.dup_json,a.source_id,a.cat,
                          s.name AS source_name, s.category
                   """ + base + " ORDER BY " + order_by + " LIMIT ? OFFSET ?",
                args2 + [size, (page - 1) * size]).fetchall()
            return rows, total

        # 排序分 = 发布时间 - 同源排名 × 惩罚。
        #
        # 为什么需要：界面/IT之家/中新网一天几十条，纯按时间排会让首页第一屏
        # 5 条里 3~4 条来自同一家，看着像那个站的镜像而不是聚合站
        # （实测前 40 条里中新网 10 条、IT之家 9 条、快科技 7 条）。
        #
        # 惩罚取 30 分钟：某源的第 2 条要「退后半小时」才参与排队，第 3 条退后 1 小时。
        # 效果是其它源的新条目自然插进来，而整体仍是时间序 —— 不会把 3 天前的
        # 条目翻到今天前面。相对于「页内交换」，这个排序是**全局确定**的：
        # 分页边界稳定、上一条/下一条与列表顺序完全一致。
        #
        # 老库兼容：窗口函数需要 SQLite 3.25+，Python 3.8 起自带的都满足；
        # 万一环境更老，退回纯时间序（功能不受损，只是可能被单一源刷屏）。
        #
        # **两段式取页**：先只算「这一页是哪几条」（只读 id/published_at/
        # source_id，不碰 body 大字段），再按 id 取完整行。
        # 一段式要把 where 命中的 1.1 万行连 body 一起读出来排序 —— 机械盘上
        # 实测 20.83 秒；拆开后 0.16s + 0.07s，结果集与顺序完全一致。
        penalty = 1800
        id_base = count_base + w
        try:
            id_rows = self.conn.execute(
                """SELECT id FROM (
                     SELECT a.id AS id, a.published_at AS published_at,
                            a.source_id AS source_id,
                            ROW_NUMBER() OVER (
                              PARTITION BY a.source_id
                              ORDER BY a.published_at DESC, a.id DESC) - 1 AS rn
                       """ + id_base + """
                   )
                   ORDER BY (published_at - rn * ?) %s, id %s LIMIT ? OFFSET ?"""
                % (direction, direction),
                args + [penalty, size, (page - 1) * size]).fetchall()
        except sqlite3.OperationalError:
            id_rows = self.conn.execute(
                "SELECT a.id " + id_base
                + " ORDER BY a.published_at %s, a.id %s LIMIT ? OFFSET ?"
                % (direction, direction),
                args + [size, (page - 1) * size]).fetchall()
        ids = [r[0] for r in id_rows]
        if not ids:
            return [], total

        marks = ",".join("?" * len(ids))
        full = self.conn.execute(
            """SELECT a.id,a.title,a.url,a.published_at,a.summary,a.body_state,
                      a.img_json,a.body,a.dup_count,a.dup_json,a.source_id,a.cat,
                      s.name AS source_name, s.category
               FROM articles a LEFT JOIN sources s ON s.id=a.source_id
               WHERE a.id IN (""" + marks + ")", ids).fetchall()
        # IN 查询不保证顺序，按第一段算出的 id 次序重排
        by_id = {r["id"]: r for r in full}
        rows = [by_id[i] for i in ids if i in by_id]
        return rows, total

    def _list_where(self, *, uid: str, category: str, q: str, only_unread: bool,
                    only_star: bool, since: int, source_id: str,
                    home_only: bool = False
                    ) -> tuple[list[str], list, bool]:
        """列表与「上一条/下一条」共用同一套过滤条件。

        两边各写一套的话，邻居可能落在当前列表之外 —— 表现为「翻到一条不在本分类
        也不在本时间窗里的文章」，很难复现。

        home_only：只取「进首页」的源。外文源（英文军事/国际）只在对应频道出现，
        不挤占首页；但搜索、收藏、未读、单源查看一律不受此限 —— 否则用户主动去找
        的东西反而找不到。
        """
        where = ["a.shadow=0"]
        args: list = []
        if since:
            where.append("a.published_at>=?")
            args.append(since)
        if source_id:
            where.append("a.source_id=?")
            args.append(source_id)
        if home_only:
            where.append("COALESCE(s.home,1)=1")
        if category and category != "all":
            where.append("a.cat=?")
            args.append(category)
        if only_star:
            where.append("a.id IN (SELECT article_id FROM stars WHERE uid=?)")
            args.append(uid)
        if only_unread:
            where.append("a.id NOT IN (SELECT article_id FROM read_marks WHERE uid=?)")
            args.append(uid)
        if q:
            hit = self._search_ids(q)
            if not hit:
                return where, args, True
            where.append("a.id IN (%s)" % ",".join("?" * len(hit)))
            args.extend(hit)
        return where, args, False

    @_synchronized
    def neighbors(self, *, aid: str, uid: str, category: str = "", order: str = "new",
                  q: str = "", only_unread: bool = False, only_star: bool = False,
                  since: int = 0, source_id: str = "",
                  home_only: bool = False) -> tuple[str | None, str | None]:
        """按列表顺序返回相邻两条 id：(上一条, 下一条)，没有则 None。

        详情页用它实现「上一条/下一条」：功能机上回列表再点进来要滚很久、翻两次页，
        能直接翻就省掉这些动作。**过滤条件必须与列表完全一致**，所以复用 _list_where。
        """
        where, wargs, empty = self._list_where(
            uid=uid, category=category, q=q, only_unread=only_unread,
            only_star=only_star, since=since, source_id=source_id,
            home_only=home_only)
        if empty:
            return None, None
        base = "FROM articles a LEFT JOIN sources s ON s.id=a.source_id WHERE " + \
               " AND ".join(where)

        if only_star:
            row = self.conn.execute(
                "SELECT ts FROM stars WHERE uid=? AND article_id=?", (uid, aid)).fetchone()
            if not row:
                return None, None
            key, expr, oargs = row[0], "(SELECT ts FROM stars WHERE uid=? AND article_id=a.id)", [uid]
            desc = True
        else:
            row = self.conn.execute(
                "SELECT published_at FROM articles WHERE id=?", (aid,)).fetchone()
            if not row:
                return None, None
            key, expr, oargs = row[0], "a.published_at", []
            desc = order != "old"

        sign = ">" if desc else "<"
        # 当前条在列表里的下标（它前面有多少条），用 (排序键, id) 复刻 ORDER BY 的比较
        before = self.conn.execute(
            "SELECT COUNT(*) " + base + " AND (%s %s ? OR (%s = ? AND a.id %s ?))"
            % (expr, sign, expr, sign),
            wargs + oargs + oargs + [key, key, aid]).fetchone()[0]

        d = "DESC" if desc else "ASC"
        sql = ("SELECT a.id " + base + " ORDER BY " + expr + " " + d + ", a.id " + d +
               " LIMIT 1 OFFSET ?")

        def at(off: int) -> str | None:
            if off < 0:
                return None
            r = self.conn.execute(sql, wargs + oargs + [off]).fetchone()
            return r["id"] if r else None

        return at(before - 1), at(before + 1)

    @_synchronized
    def count_since(self, ts: int) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM articles WHERE shadow=0 AND published_at>=?",
            (ts,)).fetchone()[0]

    @_synchronized
    def unread_count(self, uid: str, since: int = 0) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM articles a WHERE a.shadow=0 AND a.published_at>=? "
            "AND a.id NOT IN (SELECT article_id FROM read_marks WHERE uid=?)",
            (since, uid)).fetchone()[0]

    @_synchronized
    def page_of(self, uid: str, aid: str) -> int:
        """上次看到第几页。1 表示没记录。"""
        row = self.conn.execute(
            "SELECT page FROM read_pos WHERE uid=? AND article_id=?", (uid, aid)).fetchone()
        return int(row[0]) if row else 1

    @_synchronized
    def set_page(self, uid: str, aid: str, page: int) -> None:
        if page <= 1:                    # 第 1 页不必记，省得下次进来还要判断
            self.conn.execute("DELETE FROM read_pos WHERE uid=? AND article_id=?", (uid, aid))
        else:
            self.conn.execute(
                "INSERT INTO read_pos (uid,article_id,page,ts) VALUES (?,?,?,?) "
                "ON CONFLICT(uid,article_id) DO UPDATE SET page=excluded.page, ts=excluded.ts",
                (uid, aid, int(page), int(time.time())))
        self.conn.commit()


    @_synchronized
    def _search_ids(self, q: str) -> list[str] | None:
        """≥3 字走 FTS trigram，<3 字退 LIKE。返回命中 id 列表（已按相关度截断）。"""
        term = q.strip()
        if not term:
            return []
        if self.fts_ok and len(term) >= 3:
            try:
                rows = self.conn.execute(
                    "SELECT id FROM articles_fts WHERE articles_fts MATCH ? LIMIT 300",
                    ('"%s"' % term.replace('"', '""'),)).fetchall()
                if rows:
                    return [r[0] for r in rows]
                # 命中为空也继续走 LIKE：trigram 对含标点/换行的串可能不匹配
            except sqlite3.OperationalError:
                pass
        like = "%" + term + "%"
        rows = self.conn.execute(
            "SELECT id FROM articles WHERE shadow=0 AND (title LIKE ? OR body LIKE ?) LIMIT 300",
            (like, like)).fetchall()
        return [r[0] for r in rows]

    @_synchronized
    def hot_articles(self, limit: int = 5) -> list[sqlite3.Row]:
        """近 6 小时内被 ≥3 个源同时报道的条目。"""
        since = int(time.time()) - HOT_WINDOW
        return self.conn.execute(
            """SELECT a.id,a.title,a.published_at,a.dup_count,
                      s.name AS source_name
               FROM articles a LEFT JOIN sources s ON s.id=a.source_id
               WHERE a.shadow=0 AND a.dup_count>=2 AND a.published_at>=?
               ORDER BY a.dup_count DESC, a.published_at DESC LIMIT ?""",
            (since, limit)).fetchall()

    # ------------------------------------------------------------ 站内问答

    @_synchronized
    def candidates(self, *, terms: list[str], cats: list[str], since: int,
                   limit: int = 25) -> tuple[list[sqlite3.Row], int]:
        """问答候选检索。返回 (候选行, 过滤后的命中总数)。

        **total 为 0 时调用方不应再调模型**：没有素材还让模型作答，它只会硬编。
        无关键词时按「多源同题 > 时间」排序 —— 被多家同时报道的通常更重要。

        有关键词时不再只数「命中了几个词」，而是按四件事加权打分：
        词的稀有度、命中在标题还是正文、是否多源同题、发布时间新旧。
        只数命中词数会把「价格」「公司」这类泛词的命中抬得和实体名一样高，
        用户问「比特币价格」，结果全是随便提到过「价格」的稿子。
        """
        base = ("SELECT a.id,a.title,a.summary,a.published_at,a.cat,a.dup_count,"
                "s.name AS source_name FROM articles a "
                "LEFT JOIN sources s ON s.id=a.source_id ")
        where = ["a.shadow=0"]
        args: list = []
        if since:
            where.append("a.published_at>=?")
            args.append(since)
        if cats:
            where.append("a.cat IN (%s)" % ",".join("?" * len(cats)))
            args.extend(cats)
        w = " WHERE " + " AND ".join(where)

        if not terms:
            rows = self.conn.execute(
                base + w + " ORDER BY (a.dup_count>0) DESC, a.published_at DESC LIMIT ?",
                args + [limit]).fetchall()
            total = self.conn.execute(
                "SELECT COUNT(*) FROM articles a" + w, args).fetchone()[0]
            return rows, total

        # 关键词检索：每个词单独查，再并集打分。词是本地规则切出来的，
        # 不保证每个词都有结果，所以必须并集而不是交集。
        hits: dict[str, list[str]] = {}
        for t in terms[:6]:
            ids_t = self._search_ids(t) or []
            if ids_t:
                hits[t] = ids_t
        if not hits:
            return [], 0

        # 稀有度即权重。命中 1 条的词（「英伟达」）权重约 5.6，命中 300 条的泛词
        # （「价格」）约 1.3 —— 差 4 倍，实体词不再被泛词淹没。
        weight = {t: 1.0 + math.log(1.0 + 100.0 / (1.0 + len(v)))
                  for t, v in hits.items()}
        score: dict[str, float] = {}
        for t, ids_t in hits.items():
            wt = weight[t]
            for aid in ids_t:
                score[aid] = score.get(aid, 0.0) + wt

        # 先按原始分取 150 条再精排：标题命中只有拿到行之后才知道，
        # 而 150 条足够覆盖真正的候选（单次查询上限也就 300 条）。
        ids = sorted(score, key=lambda a: -score[a])[:150]
        rows = self.conn.execute(
            base + w + " AND a.id IN (%s)" % ",".join("?" * len(ids)),
            args + ids).fetchall()

        now = int(time.time())

        def rank(r: sqlite3.Row) -> tuple:
            s = score.get(r["id"], 0.0)
            title = r["title"] or ""
            # 标题命中比正文命中强得多：问「英伟达」，标题里有它的才真是这条新闻，
            # 正文里顺嘴提一句的只能算沾边。
            for t, wt in weight.items():
                if t in title:
                    s += wt * 1.5
            # 多源同题：几家同时报的通常更值得看，但别让旧闻靠这个反超新稿
            s += min(r["dup_count"] or 0, 3) * 0.35
            if cats and (r["cat"] or "") in cats:
                s += 0.6
            # 新闻的相关性天然带衰减：同分时新的排前面
            age_h = max(0, now - (r["published_at"] or now)) / 3600.0
            s += 1.0 if age_h <= 24 else (0.5 if age_h <= 72 else 0.15)
            return (-round(s, 3), -(r["published_at"] or 0), r["id"])

        rows.sort(key=rank)
        return rows[:limit], len(rows)

    @_synchronized
    def chat_add(self, uid: str, role: str, text: str, refs: str = "",
                 scope: str = "", q: str = "", keep: int = 400) -> None:
        """追加一条对话。text 已是完整回答，这里只做防御性上限。

        keep=400 条 ≈ 200 轮：既要「记得住」，也不能让库无上限增长。
        按 1KB/条算，200 轮约 200KB，对一个单机小站完全不是负担。
        """
        self.conn.execute(
            "INSERT INTO chats (uid,role,text,refs,scope,q,ts) VALUES (?,?,?,?,?,?,?)",
            (uid, role, text[:MAX_CHAT_TEXT], refs, scope, q[:400], int(time.time())))
        # 每个 uid 只保留最近 keep 条，否则长期使用会把库撑大（无上限增长）
        self.conn.execute(
            "DELETE FROM chats WHERE uid=? AND id NOT IN "
            "(SELECT id FROM chats WHERE uid=? ORDER BY id DESC LIMIT ?)",
            (uid, uid, keep))
        self.conn.commit()

    @_synchronized
    def chat_history(self, uid: str, limit: int = 12) -> list[sqlite3.Row]:
        """最近 limit 条，按时间正序返回（渲染时由调用方决定倒序）。"""
        rows = self.conn.execute(
            "SELECT id,role,text,refs,scope,q,ts FROM chats WHERE uid=? "
            "ORDER BY id DESC LIMIT ?", (uid, limit)).fetchall()
        return list(reversed(rows))

    @_synchronized
    def chat_last_refs(self, uid: str) -> list[str]:
        """最近一条助手回答引用过的文章 id。

        追问「它具体说了什么」时，上一轮问题可能根本没有实体（「今天科技有什么」），
        这时「它」指的是上一轮答案里提到的那件事 —— 只能从引用条目倒推。
        """
        row = self.conn.execute(
            "SELECT refs FROM chats WHERE uid=? AND role='a' ORDER BY id DESC LIMIT 1",
            (uid,)).fetchone()
        return [a for a in ((row[0] if row else "") or "").split(",") if a]

    @_synchronized
    def chat_context(self, uid: str, *, max_turns: int = 10,
                     max_chars: int = 6000) -> list[tuple[str, str]]:
        """给模型的会话上下文：**按字符预算**从最近往前取，不写死轮数。

        固定「最近 3 轮」的后果很具体：聊到第 4 轮，模型就完全不知道前面
        问过什么，而用户那边看起来是「它突然失忆了」。库里明明存着 200 轮，
        却没喂进去 —— 存储完整不等于记忆完整。

        按预算取的好处是自适应：短的问答能带十几轮，长的回答自动少带几轮，
        上限（max_turns）只防「几千条超短对话」这种极端情况。
        返回正序、以 user 开头、以 assistant 结尾（Anthropic 协议要求交替）。
        """
        n = max(0, int(max_turns)) * 2
        if not n:
            return []
        rows = self.conn.execute(
            "SELECT role,text,q FROM chats WHERE uid=? ORDER BY id DESC LIMIT ?",
            (uid, n)).fetchall()
        picked: list[sqlite3.Row] = []
        used = 0
        for r in rows:                      # 从最新往旧累加，超预算立刻停
            txt = (r["q"] or "") if r["role"] == "u" else (r["text"] or "")
            cost = len(txt) + 8
            if picked and used + cost > max_chars:
                break
            picked.append(r)
            used += cost
        out: list[tuple[str, str]] = []
        for r in reversed(picked):
            txt = (r["q"] or "") if r["role"] == "u" else (r["text"] or "")
            out.append((r["role"], txt))
        # 首条必须是 user：按预算截断时可能从助手行开始
        while out and out[0][0] != "u":
            out.pop(0)
        # 末条必须是 assistant：留一个没有回答的提问，接口会当成
        # 「两条连续 user」而报 400（历史异常时才会出现，纯防御）
        while out and out[-1][0] != "a":
            out.pop()
        return out

    @_synchronized
    def chat_turns(self, uid: str, turns: int = 3) -> list[tuple[str, str]]:
        """取最近 turns 轮的 (role, 文本)。保留给自测与旧调用，正式路径用 chat_context。"""
        n = max(0, int(turns)) * 2
        if not n:
            return []
        rows = self.conn.execute(
            "SELECT role,text,q FROM chats WHERE uid=? ORDER BY id DESC LIMIT ?",
            (uid, n)).fetchall()
        out: list[tuple[str, str]] = []
        for r in reversed(rows):
            txt = (r["q"] or "") if r["role"] == "u" else (r["text"] or "")
            out.append((r["role"], txt))
        # 首条必须是 user：历史被 keep 截断时可能从助手行开始
        while out and out[0][0] != "u":
            out.pop(0)
        return out

    @_synchronized
    def chat_count(self, uid: str) -> int:
        """当前会话轮数（按提问次数算）。"""
        return self.conn.execute(
            "SELECT COUNT(*) FROM chats WHERE uid=? AND role='u'", (uid,)).fetchone()[0]

    @_synchronized
    def titles_of(self, ids) -> dict[str, str]:
        """批量取标题。对话历史只存文章 id，渲染时补标题；被清理的条目自然取不到。"""
        want = [i for i in dict.fromkeys(ids) if i][:80]
        if not want:
            return {}
        rows = self.conn.execute(
            "SELECT id,title FROM articles WHERE id IN (%s)"
            % ",".join("?" * len(want)), want).fetchall()
        return {r[0]: r[1] for r in rows}

    @_synchronized
    def by_ids(self, ids) -> list[sqlite3.Row]:
        """按 id 批量取候选行，保持传入顺序（追问时把上一轮的引用补进候选）。

        字段必须与 candidates() **完全一致**：那边是 JOIN sources 取了 source_name，
        这里若图省事用 SELECT *，行里就没有 source_name，build_prompt 会直接 KeyError。
        """
        want = [i for i in dict.fromkeys(ids or []) if i][:12]
        if not want:
            return []
        rows = self.conn.execute(
            "SELECT a.id,a.title,a.summary,a.published_at,a.cat,a.dup_count,"
            "s.name AS source_name FROM articles a "
            "LEFT JOIN sources s ON s.id=a.source_id "
            "WHERE a.shadow=0 AND a.id IN (%s)" % ",".join("?" * len(want)),
            want).fetchall()
        order = {i: n for n, i in enumerate(want)}
        return sorted(rows, key=lambda r: order.get(r["id"], 99))

    @_synchronized
    def chat_clear(self, uid: str) -> int:
        cur = self.conn.execute("DELETE FROM chats WHERE uid=?", (uid,))
        self.conn.commit()
        return cur.rowcount

    @_synchronized
    def ask_used_today(self, uid: str) -> int:
        """今天已提问次数。单独记账，清空会话不会把配额一起清零。"""
        lt = time.localtime()
        t0 = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)))
        return self.conn.execute(
            "SELECT COUNT(*) FROM ask_log WHERE uid=? AND ts>=?", (uid, t0)).fetchone()[0]

    @_synchronized
    def ask_mark_used(self, uid: str) -> None:
        self.conn.execute("INSERT INTO ask_log (uid,ts) VALUES (?,?)",
                          (uid, int(time.time())))
        # 只留最近 30 天，够配额判断，也不会无限长
        self.conn.execute("DELETE FROM ask_log WHERE ts<?", (int(time.time()) - 30 * 86400,))
        self.conn.commit()

    # ---- AI 每日总结（全站共用一份，按 日期+领域 唯一）

    @_synchronized
    def get_summary(self, day: str, cat: str):
        """取一份总结。没有就返回 None；state=2（失败）也算「有」，调用方据 state 决定。"""
        return self.conn.execute(
            "SELECT day,cat,body,n_items,n_picked,model,ts,state,err,items,"
            "in_tokens,out_tokens,cache_tokens FROM summaries"
            " WHERE day=? AND cat=?", (day, cat)).fetchone()

    @_synchronized
    def save_summary(self, day: str, cat: str, body: str, n_items: int,
                     n_picked: int = 0, model: str = "", state: int = 1,
                     err: str = "", items: list | None = None,
                     tokens: dict | None = None) -> None:
        t = tokens or {}
        self.conn.execute(
            """INSERT INTO summaries
                 (day,cat,body,n_items,n_picked,model,ts,state,err,items,
                  in_tokens,out_tokens,cache_tokens)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(day,cat) DO UPDATE SET
                 body=excluded.body, n_items=excluded.n_items,
                 n_picked=excluded.n_picked, model=excluded.model,
                 ts=excluded.ts, state=excluded.state, err=excluded.err,
                 items=excluded.items,
                 in_tokens=excluded.in_tokens, out_tokens=excluded.out_tokens,
                 cache_tokens=excluded.cache_tokens""",
            (day, cat, body, int(n_items), int(n_picked), model,
             int(time.time()), int(state), err[:300],
             json.dumps(items or [], ensure_ascii=False),
             int(t.get("in_tokens") or 0), int(t.get("out_tokens") or 0),
             int(t.get("cache_tokens") or 0)))
        self.conn.commit()

    @_synchronized
    def token_usage(self, since_day: str = "") -> dict:
        """累计 token 用量。用来看「最近花了多少」，不参与业务。"""
        sql = ("SELECT COUNT(*) n, COALESCE(SUM(in_tokens),0) i,"
               " COALESCE(SUM(out_tokens),0) o, COALESCE(SUM(cache_tokens),0) c"
               " FROM summaries WHERE state=1")
        args: list = []
        if since_day:
            sql += " AND day>=?"
            args.append(since_day)
        r = self.conn.execute(sql, args).fetchone()
        return {"count": int(r["n"]), "in": int(r["i"]),
                "out": int(r["o"]), "cache": int(r["c"])}

    @_synchronized
    def summary_days(self, limit: int = 30) -> list[str]:
        """有总结的日期，从新到旧。用于「换个日期看」。"""
        return [r[0] for r in self.conn.execute(
            "SELECT DISTINCT day FROM summaries WHERE state=1"
            " ORDER BY day DESC LIMIT ?", (limit,))]

    @_synchronized
    def day_cat_counts(self, start: int, end: int) -> dict[str, int]:
        """区间内各领域条数（含「all」= 全部）。领域页与预生成共用这一份口径。

        名字不能叫 cat_counts —— 已有同名方法是「频道栏用的、只给 since 下界」，
        两者语义不同（这个要上界、还要 all 合计），覆盖会静默改掉频道栏的行为。
        """
        out: dict[str, int] = {}
        total = 0
        for r in self.conn.execute(
                "SELECT cat, COUNT(*) n FROM articles"
                " WHERE shadow=0 AND published_at>=? AND published_at<?"
                " GROUP BY cat", (start, end)):
            out[r["cat"] or "综合"] = int(r["n"])
            total += int(r["n"])
        out["all"] = total
        return out

    @_synchronized
    def prune_summaries(self, keep_days: int = 60) -> int:
        """总结比文章留得久：一周内的新闻没人读，但一个月前的总结还能当资料翻。"""
        cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - keep_days * 86400))
        cur = self.conn.execute("DELETE FROM summaries WHERE day<?", (cutoff,))
        self.conn.commit()
        return cur.rowcount

    # ------------------------------------------------------------ 已读 / 收藏 / 偏好

    @_synchronized
    def read_set(self, uid: str, limit: int = 3000) -> set[str]:
        rows = self.conn.execute(
            "SELECT article_id FROM read_marks WHERE uid=? ORDER BY ts DESC LIMIT ?",
            (uid, limit)).fetchall()
        return {r[0] for r in rows}

    @_synchronized
    def mark_read(self, uid: str, aid: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO read_marks (uid,article_id,ts) VALUES (?,?,?)",
            (uid, aid, int(time.time())))
        self.conn.commit()

    @_synchronized
    def mark_all_read(self, uid: str) -> int:
        cur = self.conn.execute(
            """INSERT OR IGNORE INTO read_marks (uid,article_id,ts)
               SELECT ?, id, ? FROM articles WHERE shadow=0""",
            (uid, int(time.time())))
        self.conn.commit()
        return cur.rowcount

    @_synchronized
    def is_star(self, uid: str, aid: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM stars WHERE uid=? AND article_id=?", (uid, aid)).fetchone() is not None

    @_synchronized
    def toggle_star(self, uid: str, aid: str) -> bool:
        if self.is_star(uid, aid):
            self.conn.execute("DELETE FROM stars WHERE uid=? AND article_id=?", (uid, aid))
            self.conn.commit()
            return False
        self.conn.execute("INSERT INTO stars (uid,article_id,ts) VALUES (?,?,?)",
                          (uid, aid, int(time.time())))
        self.conn.commit()
        return True

    @_synchronized
    def star_count(self, uid: str) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM stars WHERE uid=?", (uid,)).fetchone()[0]

    @_synchronized
    def prefs(self, uid: str) -> dict:
        row = self.conn.execute("SELECT prefs_json FROM profiles WHERE uid=?", (uid,)).fetchone()
        if not row:
            self.conn.execute("INSERT OR IGNORE INTO profiles (uid,prefs_json,created_at)"
                              " VALUES (?,?,?)",
                              (uid, json.dumps(DEFAULT_PREFS), int(time.time())))
            self.conn.commit()
            return dict(DEFAULT_PREFS)
        try:
            merged = dict(DEFAULT_PREFS)
            merged.update(json.loads(row[0] or "{}"))
            return merged
        except Exception:
            return dict(DEFAULT_PREFS)

    @_synchronized
    def set_prefs(self, uid: str, prefs: dict) -> None:
        # 合并语义：只覆盖显式传入的键。详情页的「字号 +/−」「日/夜」只提交一个字段，
        # 如果这里用 DEFAULT_PREFS 打底，会把用户其它设置悄悄重置成默认值。
        merged = dict(DEFAULT_PREFS)
        merged.update(self.prefs(uid))
        merged.update({k: v for k, v in prefs.items() if k in DEFAULT_PREFS})
        self.conn.execute(
            "INSERT INTO profiles (uid,prefs_json,created_at) VALUES (?,?,?) "
            "ON CONFLICT(uid) DO UPDATE SET prefs_json=excluded.prefs_json",
            (uid, json.dumps(merged, ensure_ascii=False), int(time.time())))
        self.conn.commit()

    @_synchronized
    def clear_profile(self, uid: str) -> None:
        self.conn.execute("DELETE FROM read_marks WHERE uid=?", (uid,))
        self.conn.execute("DELETE FROM stars WHERE uid=?", (uid,))
        self.conn.execute("DELETE FROM read_pos WHERE uid=?", (uid,))
        self.conn.execute("DELETE FROM profiles WHERE uid=?", (uid,))
        self.conn.commit()

    # ------------------------------------------------------------ 维护

    @_synchronized
    def prune(self, days: int = KEEP_DAYS) -> int:
        cutoff = int(time.time()) - days * 86400
        ids = [r[0] for r in self.conn.execute(
            "SELECT id FROM articles WHERE published_at < ?", (cutoff,)).fetchall()]
        for aid in ids:
            self.conn.execute("DELETE FROM articles WHERE id=?", (aid,))
            if self.fts_ok:
                try:
                    self.conn.execute("DELETE FROM articles_fts WHERE id=?", (aid,))
                except sqlite3.OperationalError:
                    self.fts_ok = False
        # 文章没了，它的译文也就没有主人了。不清理的话这张表只增不减，
        # 而它存的是整篇中文正文，几百条就是几 MB 的纯垃圾。
        self.conn.execute(
            "DELETE FROM translations WHERE aid NOT IN (SELECT id FROM articles)")
        self.conn.commit()
        return len(ids)

    @_synchronized
    def stats(self) -> dict:
        total = self.conn.execute("SELECT COUNT(*) FROM articles WHERE shadow=0").fetchone()[0]
        oldest = self.conn.execute(
            "SELECT MIN(published_at) FROM articles").fetchone()[0] or 0
        return {"articles": total, "oldest": oldest}
