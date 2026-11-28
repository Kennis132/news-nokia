#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AI 每日总结：两阶段生成（选材 → 撰写）。

为什么要两阶段
--------------
实测昨日一个领域就有 165 条、18 万字正文（财经）。一次全喂进去，模型只会
「每条蜻蜓点水」——那与「详细」正好相反。所以先把 165 条压到 12 条，再写透。

    阶段 A  全部条目（标题 + 摘要 + 正文字数） → 6~12 个编号    0.5~0.9 秒
    阶段 B  选中条目的正文（每条 ≤1200 字）    → 2000~3500 字   14 秒

为什么必须缓存
--------------
合计约 15 秒。功能机整页刷新等 15 秒是极差体验，而 25 秒硬超时踩线就是白屏。
所以生成一次、按 (日期, 领域) 全站共用，之后所有人秒开。
"""

from __future__ import annotations

import re
import sys
import time

import ask

# ---------------------------------------------------------------- 参数

MIN_ITEMS = 5              # 少于这么多条新闻就不成篇，不给模型硬凑
MAX_INPUT_ITEMS = 220      # 阶段 A 最多喂多少条（再多就只给最新的）
PICK_MIN, PICK_MAX = 6, 12
BODY_PER_ITEM = 1200       # 阶段 B 每条正文上限
PICK_SUMMARY = 70          # 阶段 A 每条附带的摘要上限
MIN_OK_CHARS = 400         # 短于这个判生成失败（半截内容不能缓存一天）
MAX_OK_CHARS = 6000        # 长于这个截断（分页会到 9 页，再多没人看得完）

ALL_CAT = "all"
ALL_LABEL = "全部要闻"

# 输出契约里的四节。顺序即展示顺序；缺节就跳过，不补空标题。
SECTIONS = ("今日概览", "要闻详述", "其他动态", "值得关注")
NEWS_HEAD = "【要闻详述】"

# ---------------------------------------------------------------- 提示词

_PICK_RULES = (
    "判断标准，按优先级：\n"
    "1. 影响面：涉及多少国家/人群、是否改变既有格局；\n"
    "2. 确定性：已发生、有具体事实（数字、型号、金额、票数、表态），不是预测或传闻；\n"
    "3. 信息量：有正文可供展开，能讲清前因后果；\n"
    "4. 独特性：同一事件的多条报道只算一条。\n"
    "硬规则：\n"
    "- 同一事件最多选 1 条，选正文最完整的那条；\n"
    "- 评论、榜单、招聘、广告、纯视频、赛事花絮、纪念文章一律不选；\n"
    "- 宁可少选，不要凑数；不足 %d 条时就只给实际够格的。\n"
    "输出严格两行，不要任何解释：\n"
    "第一行：编号，用英文逗号分隔，%d~%d 个，按重要性从高到低；\n"
    "第二行：以「缺：」开头，列出「重要但正文不足 200 字」的编号，没有就写「缺：无」。"
    % (PICK_MIN, PICK_MIN, PICK_MAX))

SYS_PICK = (
    "你在「Nokia新闻浏览站」编辑部做每日要闻筛选，读者用 240 像素宽的功能手机阅读，"
    "屏幕小、翻页贵，所以只能保留真正值得展开的条目。\n" + _PICK_RULES)

SYS_PICK_ALL = (
    "你在「Nokia新闻浏览站」编辑部做每日要闻筛选，读者用 240 像素宽的功能手机阅读。\n"
    "下面是**当天全部领域**的条目，要从中选出跨领域最重要的几条，读者只看这一份。\n"
    "所以除了单条的分量，还要照顾**领域平衡**：不要 10 条全来自同一领域，"
    "同一领域最多占一半。\n" + _PICK_RULES)

_SCOPE_ONE = "领域：%s"
_SCOPE_ALL = "范围：全部领域（跨领域精选）"


def _sys_write(cat: str) -> str:
    scope = ("这个领域今天最核心的一到两件事" if cat != ALL_CAT
             else "全站今天最核心的两到三件事（跨领域，不要只讲一个领域）")
    return (
        "你在「Nokia新闻浏览站」编辑部写每日简报。读者在 240 像素宽的功能手机上阅读。\n"
        "要求是**详细**：不是一句话一条，而是每条都把来龙去脉讲清楚，"
        "让人读完不用再点原文。\n"
        "\n"
        "严格按下面四节输出，节标题原样照抄（含【】），不要 Markdown、不要 # 号、"
        "不要链接、不要表情符号、不要表格：\n"
        "\n"
        "【今日概览】\n"
        "2~4 句。说清" + scope + "，以及它们之间的关系。\n"
        "必须点名具体国家、机构、公司、人物和他们的动作。禁止「多个方面取得进展」"
        "「引发广泛关注」这类不承载信息的句子。\n"
        "\n"
        "【要闻详述】\n"
        "每条严格按三行格式，条与条之间空一行：\n"
        "· 小标题（不超过 18 字，说清是谁做了什么）〔编号〕\n"
        "发生了什么：2~3 句，交代事实、时间、地点、当事方。\n"
        "关键细节：1~2 句，必须含具体数字、型号、金额、票数、伤亡数等硬信息；"
        "确实没有硬信息时，写这一条的核心争议或关键条件。\n"
        "影响与后续：1~2 句，说明对谁有影响、下一步看什么。\n"
        "共 6~10 条，按重要性从高到低，每条总长 120~200 字。\n"
        "\n"
        "【其他动态】\n"
        "每条一行，以「· 」开头，不超过 45 字，只写事实，3~8 条。\n"
        "\n"
        "【值得关注】\n"
        "2~3 条，每条一句话，写接下来要盯的节点（会议、投票、交付、截止日期）。"
        "只写材料里出现过的时间点，材料没提就不要编。\n"
        "\n"
        "写作硬规则：\n"
        "1. 只用材料里写明的事实。材料没写的数字、原因、评价一律不写；不确定就不说。\n"
        "2. 同一件事不要在两节里重复出现。\n"
        "3. 材料之间说法冲突时，明确指出分歧，不要挑一个装作没看见。\n"
        "4. 全文 1800~2600 字。宁可 6 条写透，不要 12 条写浅。\n"
        "5. 外文材料里的人名、机构名用通行中文译名，首次出现时可在括号里保留原名。")


# ---------------------------------------------------------------- 取数与拼装

def day_range(day: str) -> tuple[int, int]:
    """YYYY-MM-DD → [当日 00:00, 次日 00:00)。空串表示昨天。"""
    if day:
        t = time.strptime(day, "%Y-%m-%d")
    else:
        t = time.localtime(time.time() - 86400)
    start = int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1)))
    return start, start + 86400


def yesterday() -> str:
    return time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))


def load_items(store, cat: str, start: int, end: int) -> list[dict]:
    """取当日条目。all = 不限领域。正文过短的排在后面（选材时优先级低）。"""
    sql = ("SELECT a.id,a.title,a.source_id,a.summary,a.body,a.cat,a.published_at "
           "FROM articles a WHERE a.shadow=0 AND a.published_at>=? AND a.published_at<?")
    params: list = [start, end]
    if cat != ALL_CAT:
        sql += " AND a.cat=?"
        params.append(cat)
    sql += " ORDER BY a.published_at DESC"
    out = []
    for r in store.conn.execute(sql, params):
        out.append({
            "id": r["id"], "title": (r["title"] or "").strip(),
            "src": r["source_id"], "summary": (r["summary"] or "").strip(),
            "body": (r["body"] or "").strip(), "cat": r["cat"] or "综合",
            "ts": r["published_at"],
        })
    return out


def build_pick_prompt(items: list[dict], cat: str, day: str) -> str:
    show = items[:MAX_INPUT_ITEMS]
    lines = []
    for i, it in enumerate(show, 1):
        sm = it["summary"]
        # 很多源把标题原样抄进 summary，再附一遍纯属浪费 token
        if sm.startswith(it["title"][:12]):
            sm = ""
        tag = ("｜" + it["cat"]) if cat == ALL_CAT else ""
        lines.append("[%d] %s｜%s%s｜%d字%s" % (
            i, it["title"][:56], it["src"], tag, len(it["body"]),
            ("｜" + sm[:PICK_SUMMARY]) if sm else ""))
    head = (_SCOPE_ONE % cat) if cat != ALL_CAT else _SCOPE_ALL
    if len(items) > len(show):
        head += "\n（当日共 %d 条，这里按时间倒序给出最新的 %d 条）" % (len(items), len(show))
    return "%s\n日期：%s\n条目数：%d\n\n%s" % (head, day, len(show), "\n".join(lines))


def build_write_prompt(picked: list[dict], cat: str, day: str, total: int) -> str:
    blocks = []
    for i, it in enumerate(picked, 1):
        body = it["body"]
        if len(body) > BODY_PER_ITEM:
            body = body[:BODY_PER_ITEM] + "…"
        if not body:
            body = it["summary"]
        head = "[%d] %s\n来源：%s | %s" % (
            i, it["title"], it["src"],
            time.strftime("%m-%d %H:%M", time.localtime(it["ts"])))
        if cat == ALL_CAT:
            head += " | " + it["cat"]
        blocks.append(head + "\n正文：" + body)
    head = (_SCOPE_ONE % cat) if cat != ALL_CAT else _SCOPE_ALL
    return ("%s\n日期：%s（当日共有 %d 条新闻，下面是从中选出的 %d 条要闻）\n\n%s" %
            (head, day, total, len(picked), "\n\n".join(blocks)))


# ---------------------------------------------------------------- 解析

def parse_picks(reply: str, n: int) -> tuple[list[int], list[int]]:
    """从模型回复里取编号。返回 (要闻编号, 缺正文编号)。

    **不能只按第一个字符判**：模型常先说「以下是选中的编号：」，或者把编号
    写成「[4]、[14]」。这里逐行找「含 ≥2 个数字」的第一行当编号行，
    带「缺」的行先单独摘出来，免得把缺正文的编号也算进要闻。
    """
    picks: list[int] = []
    lacking: list[int] = []
    for line in (reply or "").split("\n"):
        line = line.strip()
        if not line:
            continue
        if line.startswith("缺") or "缺：" in line[:4]:
            for tok in re.split(r"[^0-9]+", line):
                if tok and tok.isdigit() and 1 <= int(tok) <= n:
                    lacking.append(int(tok))
            continue
        if picks:
            continue
        raw_nums = [int(t) for t in re.split(r"[^0-9]+", line) if t and t.isdigit()]
        nums = [k for k in raw_nums if 1 <= k <= n]
        # 「这是编号行」按**过滤前**的数字个数判断：模型给出「1,99,200」时
        # 越界的两个要丢掉，但这一行确实是答案，不能因为过滤后只剩 1 个就否定。
        # 同时要求过滤后非空，避免把回复里偶然出现的一串数字（日期等）当编号。
        if len(raw_nums) >= 2 and nums:
            picks = nums
    # 去重保序，并在缺正文名单里排除已选中的（模型有时两行都写同一个编号）
    seen, uniq = set(), []
    for k in picks:
        if k not in seen:
            seen.add(k)
            uniq.append(k)
    lacking = [k for k in dict.fromkeys(lacking) if k not in seen]
    return uniq[:PICK_MAX], lacking


_SECTION_RE = re.compile(r"【\s*(%s)\s*】" % "|".join(SECTIONS))
_MD_RE = re.compile(r"(^|\s)[#*`>|]+")


def clean_model_text(text: str) -> str:
    """去掉模型偶尔残留的 Markdown 记号。功能机上 # 和 ** 会原样显示成噪声。"""
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t)
    t = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", t)
    t = re.sub(r"(?m)^\s{0,3}[-*+]\s+", "· ", t)
    # 表格与链接一律降级为纯文字（功能机没有表格）
    t = re.sub(r"\[(.+?)\]\((.+?)\)", r"\1", t)
    t = re.sub(r"(?m)^\s*\|.*\|\s*$", "", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def parse_sections(text: str) -> list[tuple[str, list[str]]]:
    """按【节标题】切。返回 [(节名, 段落列表)]，保持出现顺序。

    **认不出任何节标题时不返回空**：降级成 [(「」, 全部段落)]，
    让调用方按普通段落展示 —— 宁可排版难看，也不要把内容丢掉。
    """
    text = clean_model_text(text)
    marks = list(_SECTION_RE.finditer(text))
    if not marks:
        paras = [p.strip() for p in text.split("\n") if p.strip()]
        return [("", paras)] if paras else []
    out: list[tuple[str, list[str]]] = []
    for i, m in enumerate(marks):
        name = m.group(1)
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        chunk = text[m.end():end]
        paras = [p.strip() for p in chunk.split("\n") if p.strip()]
        if paras:
            out.append((name, paras))
    return out


def count_news(paras: list[str]) -> int:
    """数「要闻详述」里有多少条（以「· 」开头的行）。"""
    return sum(1 for p in paras if p.startswith("·"))


def check_len(body: str) -> str:
    """返回空串表示合格，否则返回给用户看的原因。"""
    n = len(re.sub(r"\s", "", body or ""))
    if n < MIN_OK_CHARS:
        return "生成内容过短（%d 字）" % n
    return ""


# ---------------------------------------------------------------- 主流程

def model_name(cfg: dict) -> str:
    return ((cfg.get("summary") or {}).get("model")
            or (cfg.get("ask") or {}).get("model") or "deepseek-flash")


def whitelist(cfg: dict) -> list[str] | None:
    """后台**预生成**的领域白名单；返回 None 表示不限（所有领域都预生成）。

    为什么要有它：预生成是每天 00:10 后自己跑、不需要任何人点的固定开销。
    12 领域 + 全部要闻实测 147,124 token/天，只留 国际/数码/军事/全部要闻
    是 55,594 token/天（省 62%），而且「全部要闻」的 12 条里 75% 本来
    就来自这三块之外 —— 说明这三块 + 跨领域精选已经覆盖了实际会看的。

    **名单为空、缺失、或不是列表时一律返回 None**：老配置文件里根本没有
    `cats` 这个键，必须让升级前后行为完全一致，不能莫名少生成东西。
    名单里写了当天没新闻的领域名也不会出错，只是轮不到它。
    """
    raw = ((cfg or {}).get("summary") or {}).get("cats")
    if not isinstance(raw, list):
        return None
    out: list[str] = []
    for c in raw:
        c = str(c).strip()
        if c and c not in out:
            out.append(c)
    return out or None


def build(store, cfg: dict, day: str, cat: str) -> dict:
    """生成一份总结并落库。返回 {ok, body, n_items, n_picked, err}。

    **绝不抛异常给调用方**：后台线程与请求线程都会调它，
    一次没网/一次接口 5xx 不该让整个循环挂掉。
    """
    scfg = cfg.get("summary") or {}
    start, end = day_range(day)
    day = day or yesterday()
    res = {"ok": False, "body": "", "n_items": 0, "n_picked": 0, "err": ""}

    items = load_items(store, cat, start, end)
    res["n_items"] = len(items)
    if len(items) < MIN_ITEMS:
        res["err"] = "%s：当天只有 %d 条新闻，不够成篇" % (cat, len(items))
        return res

    # ---- 阶段 A：选材
    sys_a = SYS_PICK_ALL if cat == ALL_CAT else SYS_PICK
    ua: dict = {}
    reply, err = ask.call_model(
        cfg, sys_a, build_pick_prompt(items, cat, day), usage=ua,
        max_tokens=int(scfg.get("pick_tokens") or 120),
        timeout=float(scfg.get("pick_timeout") or 45),
        temperature=float(scfg.get("pick_temp") or 0.2))
    if err:
        res["err"] = "选材失败：" + err
        return res
    picks, _lacking = parse_picks(reply, min(len(items), MAX_INPUT_ITEMS))
    if not picks:
        res["err"] = "选材未返回有效编号"
        return res

    # ---- 阶段 B：撰写
    picked = [items[k - 1] for k in picks if k - 1 < len(items)]
    ub: dict = {}
    text, err = ask.call_model(
        cfg, _sys_write(cat), build_write_prompt(picked, cat, day, len(items)),
        usage=ub,
        max_tokens=int(scfg.get("write_tokens") or 4200),
        timeout=float(scfg.get("write_timeout") or 150),
        temperature=float(scfg.get("write_temp") or 0.35))
    if err:
        res["err"] = "撰写失败：" + err
        return res

    body = clean_model_text(text)
    bad = check_len(body)
    if bad:
        # 页面上只说「过短」；回复开头记到日志里，便于分清是模型抽风、
        # 接口返回了错误 JSON，还是被某个环节截断了。
        res["err"] = bad
        sys.stderr.write("[sum] %s %s 回复开头：%s\n"
                         % (day, cat, (text or "")[:60].replace("\n", " ")))
        return res
    if len(body) > MAX_OK_CHARS:
        body = body[:MAX_OK_CHARS].rstrip() + "\n（已截断）"

    secs = dict(parse_sections(body))
    res["n_picked"] = count_news(secs.get("要闻详述") or [])
    res["body"] = body
    res["ok"] = True
    # 记下「编号 → 文章」，渲染时把〔n〕换成原文链接。
    # 编号是阶段 A 的下标（1 起），阶段 B 沿用同一套编号。
    picked_meta = [{"n": i, "id": it["id"], "title": it["title"][:60],
                    "src": it["src"]}
                   for i, it in enumerate(picked, 1)]
    # 真实输入 = 未命中 + 缓存命中 + 缓存写入。**只看 input_tokens 会少一个数量级**：
    # Anthropic 协议把命中缓存的部分单独放在 cache_read_input_tokens 里，
    # 实测 10743 token 的输入里 10496 命中缓存，input_tokens 只剩 247。
    res["tokens"] = {
        "in_tokens": sum(u.get("input_tokens", 0) + u.get("cache_read", 0)
                         + u.get("cache_write", 0) for u in (ua, ub)),
        "out_tokens": ua.get("output_tokens", 0) + ub.get("output_tokens", 0),
        "cache_tokens": ua.get("cache_read", 0) + ub.get("cache_read", 0),
    }
    store.save_summary(day, cat, body, len(items), res["n_picked"],
                       model_name(cfg), 1, "", items=picked_meta,
                       tokens=res["tokens"])
    return res


def ensure(store, cfg: dict, day: str, cat: str, force: bool = False):
    """取缓存；没有（或失败过）就生成。返回 (row, err)。

    force=True 忽略缓存强制重生成（「重新生成」按钮用）。
    生成失败会写一条 state=2 的记录：当天不再反复重试，
    否则每刷新一次就打两次模型。
    """
    day = day or yesterday()
    if not force:
        row = store.get_summary(day, cat)
        if row is not None and row["state"] == 1:
            return row, ""
        if row is not None and row["state"] == 2 and row["err"]:
            # 当天已判过失败：直接告诉用户原因，别再打模型
            return None, row["err"]
    res = build(store, cfg, day, cat)
    if res["ok"]:
        return store.get_summary(day, cat), ""
    store.save_summary(day, cat, "", res["n_items"], 0,
                       model_name(cfg), 2, res["err"])
    return None, res["err"]


def cats_for_day(store, day: str) -> list[tuple[str, int]]:
    """当日各领域条数（含 all），条数多的在前。领域页直接用它排序。"""
    start, end = day_range(day)
    counts = store.day_cat_counts(start, end)
    rows = [(c, n) for c, n in counts.items() if c != ALL_CAT and n > 0]
    rows.sort(key=lambda x: (-x[1], x[0]))
    return rows


def has_body(row) -> bool:
    return bool(row is not None and row["state"] == 1 and (row["body"] or "").strip())
