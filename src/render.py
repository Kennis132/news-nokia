"""HTML 渲染。所有 CSS 内联，页面按 240px 设计，零 JS、零外部资源。"""

from __future__ import annotations

import re
import time

import classify
from compat import (clip, esc, esc_attr, hard_wrap, host_allowed, rel_time,
                     url_host, url_safe)

BODY_PAGE_CHARS = 700       # 详情页正文每页字数上限
# 页数硬上限。转载的调查报道会有 4 万字（实测 ProPublica 那篇 40390 字符），
# 按 700 字一页就是 58 页 —— 功能机上一个「下一页」点 57 次，没有实际意义。
# 超出部分不渲染，直接引导去看原文。
BODY_MAX_PAGES = 30
SITE_TITLE = "Nokia新闻浏览站"
FONT_PX = {"s": "13px", "m": "15px", "l": "17px"}
FONT_STEPS = ("s", "m", "l")
# 频道列表与 classify 共用一份定义，避免两处各写一套导致「分类有但不显示」
CATEGORIES = [("all", "全部")] + [(c, c) for c in classify.ALL_CATEGORIES]

SUMMARY_CHARS = 28          # 列表条目摘要字数：再多就挤掉一条新闻的位置

PAGE_SIZES = ("5", "10", "15")     # 每页条数，首项即默认
# 时间范围（天）。库内只保留 KEEP_DAYS=7 天，所以这里最宽就是一档「一周」
DAY_OPTIONS = (("1", "今天"), ("3", "3 天"), ("7", "一周"))
DAY_VALUES = tuple(v for v, _ in DAY_OPTIONS)
DEFAULT_DAYS = "7"


def _css(prefs: dict) -> str:
    size = FONT_PX.get(prefs.get("font", "m"), "15px")
    if prefs.get("theme") == "night":
        bg, fg, dim, link, line = "#111", "#ddd", "#999", "#7cb8ff", "#444"
    else:
        bg, fg, dim, link, line = "#fff", "#000", "#666", "#0033aa", "#ccc"
    return (
        "body{width:240px;margin:0 auto;padding:3px;background:%s;color:%s;"
        "font-size:%s}"
        "a{color:%s;text-decoration:none}"
        ".mt{color:%s;font-size:12px}"
        ".hd{border-bottom:2px solid %s;padding:2px 0;font-weight:bold}"
        ".it{padding:4px 0;border-bottom:1px solid %s}"
        ".hot{background:%s;padding:3px;margin:3px 0}"
        ".nav{padding:5px 0;text-align:center}"
        ".nb{display:inline-block;padding:3px 6px;border:1px solid %s;margin:1px}"
        ".btn{border:1px solid %s;background:%s;color:%s;font-size:%s;padding:2px 6px}"
        "input.txt{width:150px;font-size:%s;border:1px solid %s;padding:1px}"
        "p{margin:6px 0}"
        "img{border:1px solid %s;margin:4px 0}"
        ".bar{border-bottom:1px solid %s;padding:3px 0 4px;margin:2px 0 4px;"
        "color:%s;font-size:12px}"
        "select{font-size:%s}"
    ) % (bg, fg, size, link, dim, line, line, line, line, line,
         bg, fg, size, size, line, line, line, dim, size)


def page(prefs: dict, title: str, body: str) -> str:
    return (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        '<meta name="viewport" content="width=240">'
        "<title>%s</title><style>%s</style></head><body>%s</body></html>"
    ) % (esc(title), _css(prefs), body)


def _q(uid: str, **kw) -> str:
    """拼 query 串。**& 保持裸符号**（Mini 不解码属性值里的实体）。"""
    parts = ["s=" + uid]
    for k, v in kw.items():
        if v not in (None, "", "0") or k in ("p",):
            parts.append("%s=%s" % (k, v))
    return "&".join(parts)


def _nav_bar(uid: str, prefs: dict) -> str:
    """页面顶部的功能栏。原先固定在页脚，功能机上一页 5 条新闻翻到底才点得到；
    现在紧跟标题行，任何页面都不用滚动就能进别的板块。"""
    return ('<div class="bar">'
            '<a href="/?%s">首页</a> · <a href="/summary?%s">总结</a> · '
            '<a href="/?%s">收藏</a> · <a href="/src?%s">源管理</a> · '
            '<a href="/me?%s">设置</a>'
            "</div>") % (
        _q(uid), _q(uid), _q(uid, f="star", p=1), _q(uid), _q(uid),
    )


def _cat_bar(uid: str, cur: str, order: str, counts: dict | None = None) -> str:
    """频道栏。counts 里有条数的才显示 —— 12 个类别全排出来会吃掉 240px 屏的 4 行，
    而空频道点进去只是空页。当前频道无论条数都保留，否则用户没有返回入口。
    """
    out = []
    for key, label in CATEGORIES:
        if key != cur and key != "all" and counts is not None and not counts.get(key):
            continue
        if key == cur:
            out.append('<span class="nb">%s</span>' % label)
        else:
            out.append('<a class="nb" href="/?%s">%s</a>'
                       % (_q(uid, f=key, p=1, o=order), label))
    return "".join(out)


def list_page(*, uid: str, prefs: dict, rows, total: int, page_no: int, page_size: int,
              category: str, order: str, query: str, only_unread: bool,
              read_ids: set[str], hot, notice: str = "",
              cat_counts: dict | None = None, days: str = DEFAULT_DAYS,
              source_name: str = "", today_count: int = 0, unread_count: int = 0,
              zh_map: dict | None = None, foreign: set | None = None) -> str:
    zh_map = zh_map or {}
    foreign = foreign or set()
    b: list[str] = []
    b.append('<div class="hd">%s</div>' % SITE_TITLE)
    b.append(_nav_bar(uid, prefs))
    # 时间与统计放小字行：标题行只放站名，240px 下塞不进「站名 + 时间 + 范围」
    _days_label = dict(DAY_OPTIONS).get(days, "")
    meta = [time.strftime("%m-%d %H:%M")]
    if days != DEFAULT_DAYS:
        meta.append(_days_label)
    if category.startswith("src:") and source_name:
        meta.append("源:" + source_name)
    # 「今日 429 条 · 未读 491」这种并列会让人以为自相矛盾 —— 未读是**所选范围**里的，
    # 所以范围不是「今天」时必须写清，收藏页更不该显示「今日」
    if today_count and category != "star":
        meta.append("今日 %d 条" % today_count)
    if unread_count:
        meta.append("未读 %d" % unread_count if days == "1"
                    else "%s内未读 %d" % (_days_label, unread_count))
    if meta:
        b.append('<div class="mt">%s</div>' % esc(" · ".join(meta)))

    if notice:
        b.append('<div class="mt">%s</div>' % esc(notice))

    # 刷新也放在顶部：功能栏上移后，底部只剩它一个按钮，要翻到底才能刷很别扭
    b.append('<form method="post" action="/refresh?s=%s"><input type="hidden" name="back" value="%s">'
             '<input class="btn" type="submit" value="刷新"></form>'
             % (uid, url_safe(_q(uid, f=category, p=page_no, o=order, q=query))))

    # 搜索
    b.append('<form method="get" action="/"><input type="hidden" name="s" value="%s">'
             '<input type="hidden" name="f" value="all">'
             '<input class="txt" type="text" name="q" value="%s" maxlength="30">'
             ' <input class="btn" type="submit" value="搜索"></form>'
             % (esc_attr(uid), esc_attr(query)))

    b.append('<div>%s</div>' % _cat_bar(uid, category, order, cat_counts))

    # 快捷筛选
    unread_mark = '<span class="nb">未读</span>' if only_unread else \
        '<a class="nb" href="/?%s">未读</a>' % _q(uid, f="unread", p=1, o=order)
    star_link = '<a class="nb" href="/?%s">收藏</a>' % _q(uid, f="star", p=1, o=order)
    order_link = ('<a class="nb" href="/?%s">最旧</a>' % _q(uid, f=category, p=1, o="old")
                  if order == "new" else
                  '<a class="nb" href="/?%s">最新</a>' % _q(uid, f=category, p=1, o="new"))
    b.append("<div>%s %s %s</div>" % (unread_mark, star_link, order_link))

    if query:
        # 搜索也受时间范围约束，不说明的话用户会以为「明明有这条却搜不到」
        scope = "" if days == DEFAULT_DAYS else "（限%s）" % _days_label
        b.append('<div class="mt">搜索「%s」%s：%d 条 · <a href="/?%s">清空</a></div>'
                 % (esc(query), scope, total, _q(uid, f=category, p=1, o=order)))

    # 热点
    if hot and not query and page_no == 1 and not only_unread and category in ("all", "综合"):
        items = []
        for h in hot:
            items.append('<div><a href="/a/%s?%s">%s</a> <span class="mt">%d 源</span></div>'
                         % (h["id"], _q(uid, p=1), esc(clip(h["title"], 46)), h["dup_count"] + 1))
        b.append('<div class="hot"><b>热点</b>%s</div>' % "".join(items))

    if not rows:
        if days != DEFAULT_DAYS:
            b.append('<div class="mt">这个时间范围内暂无新闻。'
                     '到「设置 → 时间」里放宽一点试试。</div>')
        else:
            b.append('<div class="mt">暂无内容。稍后刷新，或检查源管理里的订阅状态。</div>')

    for r in rows:
        unread = "" if r["id"] in read_ids else "• "
        dup = (" 等%d源" % (r["dup_count"] + 1)) if r["dup_count"] else ""
        # 源名可点：直接看这个媒体的其它报道
        src = r["source_name"] or r["source_id"]
        src_link = '<a href="/?%s">%s</a>' % (
            _q(uid, f="src:" + r["source_id"], p=1, o=order), esc(src))
        # 源名里已经含类别词时不再重复显示（「中新网·财经」不必写成「财经·中新网·财经」）
        cat = r["cat"] or "综合"
        meta_src = src_link if cat in src else esc(cat) + "·" + src_link
        # 译过的条目直接用中文标题：既省得每次回详情页，也让阅读进度自然中文化。
        # 摘要只有原文语言版，译后不再显示 —— 英文摘要挂在中文标题下面只会让人犹豫。
        zh_title = zh_map.get(r["id"])
        title = zh_title or r["title"]
        summary = "" if zh_title else _summary_of(r["title"], r["summary"])
        # 未翻译的外文条目标一个「英」：不标的话用户点进去才知道是英文，白跑一趟
        flag = ('<span class="mt"> 英</span>'
                if r["id"] in foreign and not zh_title else "")
        b.append('<div class="it">%s<a href="/a/%s?%s">%s</a>%s'
                 '<div class="mt">%s · %s%s</div>%s</div>'
                 % (unread, r["id"],
                    _q(uid, lf=category, lp=page_no, lo=order),
                    esc(clip(title, 60)), flag,
                    meta_src, esc(rel_time(r["published_at"])), dup,
                    ('<div class="mt">%s</div>' % esc(summary)) if summary else ""))

    # 分页
    pages = max(1, (total + page_size - 1) // page_size)
    if pages > 1:
        bits = []
        # 翻到第 20 页想回开头时，逐页点「上一页」在功能机上太痛苦
        if page_no > 2:
            bits.append('<a class="nb" href="/?%s">首页</a>'
                        % _q(uid, f=category, p=1, o=order, q=query))
        if page_no > 1:
            bits.append('<a class="nb" href="/?%s">‹ 前页</a>'
                        % _q(uid, f=category, p=page_no - 1, o=order, q=query))
        bits.append('<span class="mt">%d/%d</span>' % (page_no, pages))
        if page_no < pages:
            bits.append('<a class="nb" href="/?%s">后页 ›</a>'
                        % _q(uid, f=category, p=page_no + 1, o=order, q=query))
        if page_no < pages - 1:
            bits.append('<a class="nb" href="/?%s">末页</a>'
                        % _q(uid, f=category, p=pages, o=order, q=query))
        b.append('<div class="nav">%s</div>' % " ".join(bits))

    return page(prefs, SITE_TITLE, "".join(b))


def _summary_of(title: str, summary: str | None) -> str:
    """列表条目摘要。开头和标题重复的不显示 —— 很多源把标题原样抄进摘要，
    那样只是白占半屏、多耗流量，没有新信息。"""
    s = " ".join((summary or "").split())
    if not s:
        return ""
    t = " ".join((title or "").split())
    if s[:6] and (s[:6] in t[:20] or t[:6] in s[:20]):
        return ""
    return clip(s, SUMMARY_CHARS)


def paginate_body(body: str, limit: int = BODY_PAGE_CHARS) -> list[list[str]]:
    """按段落切分正文为多页，绝不在句子中间下刀。"""
    paras = [p for p in (body or "").split("\n") if p.strip()]
    pages: list[list[str]] = []
    cur: list[str] = []
    used = 0
    for p in paras:
        if cur and used + len(p) > limit:
            pages.append(cur)
            cur, used = [], 0
        if len(p) > limit * 2:              # 单段超长（罕见）按句号降级切
            chunks = [p[i : i + limit] for i in range(0, len(p), limit)]
            for c in chunks[:-1]:
                pages.append(cur + [c])
                cur, used = [], 0
            p = chunks[-1]
        cur.append(p)
        used += len(p)
    if cur:
        pages.append(cur)
    return pages or [[""]]


def article_page(*, uid: str, prefs: dict, row, pages: list[list[str]], page_no: int,
                 starred: bool, read: bool, back: str, ctx: dict | None = None,
                 prev_id: str | None = None, next_id: str | None = None,
                 resumed: bool = False, title: str = "", show_zh: bool = False,
                 has_tr: bool = False, can_tr: bool = False,
                 truncated: bool = False, notice: str = "", cut: bool = False,
                 img_allow: list[str] | None = None,
                 img_width: int = 0) -> str:
    total = len(pages)
    page_no = min(max(1, page_no), total)
    ctx = ctx or {}

    def aq(p: int = 0) -> str:
        """站内链接：带上列表上下文（分类/页码/排序）。

        不带 p 时详情页会读「续读位置」，所以中途的链接也不能悄悄丢 p ——
        点「下一条」应该从新文章的开头看，而不是新文章的续读位置。
        """
        parts = ["s=" + uid]
        for k, v in (("lf", ctx.get("f")), ("lp", ctx.get("p")), ("lo", ctx.get("o"))):
            if v:
                parts.append("%s=%s" % (k, v))
        if p:
            parts.append("p=%d" % p)
        return "&".join(parts)

    b: list[str] = []
    # 返回列表保留分类与页码：写死 /?p=1 会让从「财经第 5 页」进来的人掉回「全部第 1 页」
    b.append('<div class="hd"><a href="%s">‹ 返回列表</a></div>' % url_safe(back))
    b.append(_nav_bar(uid, prefs))

    # 当前页地址（不含 zh 参数）。翻译按钮据此在「原文 / 译文」之间切换，
    # 且必须带上分页，否则在中文第 3 页切回原文会跳回第 1 页。
    cur = "/a/%s?%s" % (row["id"], aq(p=page_no))

    b.append("<div><b>%s</b></div>" % esc(title or row["title"]))
    src = row["source_name"] or row["source_id"]
    b.append('<div class="mt"><a href="/?%s">%s</a> · %s</div>'
             % (_q(uid, f="src:" + row["source_id"], p=1), esc(src),
                esc(time.strftime("%Y-%m-%d %H:%M", time.localtime(row["published_at"])))))

    # 翻译入口。三种状态各占一行，不叠加：
    #   有译文且正在看译文 → 「看原文」；有译文但看原文 → 「看译文」；没有译文 → 按钮。
    if show_zh:
        bits = ['<a class="nb" href="%s">看原文</a>' % url_safe(cur),
                '<span class="mt">AI 译</span>']
        if truncated:
            bits.append('<span class="mt">原文更长</span>')
        b.append('<div class="nav">%s</div>' % " ".join(bits))
    elif has_tr:
        b.append('<div class="nav"><a class="nb" href="%s&zh=1">看译文</a>'
                 '<span class="mt"> 已译</span></div>' % url_safe(cur))
    elif can_tr:
        b.append('<div class="nav">'
                 '<form method="post" action="/tr?s=%s">'
                 '<input type="hidden" name="id" value="%s">'
                 '<input type="hidden" name="back" value="%s">'
                 '<input class="btn" type="submit" value="译成中文"></form>'
                 '</div>' % (uid, row["id"], url_safe(cur)))

    if notice:
        b.append('<div class="mt">%s</div>' % esc(notice))

    if read:
        b.append('<div class="mt">已读</div>')
    if resumed and page_no > 1:
        b.append('<div class="mt">续读第 %d/%d 页 · <a href="/a/%s?%s">从头看</a></div>'
                 % (page_no, total, row["id"], aq(p=1)))

    # 插图按页均分：同一张图只在本页出现一次，不再每页重复渲染全部插图
    imgs = _slice_imgs(_imgs_of(row, prefs, img_allow, img_width),
                       page_no, total)
    body_paras = pages[page_no - 1]
    img_at = 1 if len(body_paras) > 1 else 0   # 在第 2 段之后插图；只有一段时插在段末
    for i, para in enumerate(body_paras):
        b.append("<p>%s</p>" % esc(hard_wrap(para)))
        if i == img_at and imgs:
            b.append("".join(imgs))

    if not any(x.strip() for x in body_paras):
        b.append('<div class="mt">正文抓取失败，请点下方「看原文」。</div>')

    # 分页
    if total > 1:
        prev = ('<a class="nb" href="/a/%s?%s">‹ 上一页</a>'
                % (row["id"], aq(page_no - 1))) if page_no > 1 else ""
        nxt = ('<a class="nb" href="/a/%s?%s">下一页 ›</a>'
               % (row["id"], aq(page_no + 1))) if page_no < total else ""
        b.append('<div class="nav">%s <span class="mt">%d/%d</span> %s</div>'
                 % (prev, page_no, total, nxt))

    if cut:
        # 到顶了要明说，否则用户看到「30/30」会以为文章就这么多
        b.append('<div class="mt">正文过长，这里只到第 %d 页；余下内容点下方「看原文」。</div>'
                 % total)

    # 上下条：按当前列表顺序直接翻，免去「回列表 → 找位置 → 再点进来」
    if prev_id or next_id:
        bits = []
        if prev_id:
            bits.append('<a class="nb" href="/a/%s?%s">‹ 上一条</a>' % (prev_id, aq()))
        if next_id:
            bits.append('<a class="nb" href="/a/%s?%s">下一条 ›</a>' % (next_id, aq()))
        b.append('<div class="nav">%s</div>' % " ".join(bits))

    # 操作
    star_txt = "取消收藏" if starred else "收藏"
    b.append('<div class="nav">'
             '<form method="post" action="/star?s=%s" style="display:inline">'
             '<input type="hidden" name="id" value="%s">'
             '<input type="hidden" name="back" value="%s">'
             '<input class="btn" type="submit" value="%s"></form> '
             '<a class="nb" href="%s">看原文</a></div>'
             % (uid, row["id"], url_safe(cur), star_txt, url_safe(row["url"])))

    dups = _dups_of(row)
    if dups:
        b.append('<div class="mt">同题报道：%s</div>'
                 % " · ".join('<a href="%s">%s</a>' % (url_safe(d.get("u", "")), esc(d.get("n", "")))
                              for d in dups))

    # 快捷调整：正文字号与日夜主题，省得为改一个字号退回设置页
    # 两个独立表单：按钮的 value 既是提交值也是显示文字，混在一起得写 ASCII 术
    b.append('<div class="nav">'
             '<form method="post" action="/quick?s=%s" style="display:inline">'
             '<input type="hidden" name="back" value="%s">'
             '<input class="btn" type="submit" name="act" value="A-"> '
             '<input class="btn" type="submit" name="act" value="A+"></form> '
             '<form method="post" action="/quick?s=%s" style="display:inline">'
             '<input type="hidden" name="back" value="%s">'
             '<input type="hidden" name="act" value="theme">'
             '<input class="btn" type="submit" value="%s"></form></div>'
             % (uid, url_safe(cur), uid, url_safe(cur),
                "日间" if prefs.get("theme") == "night" else "夜间"))

    return page(prefs, title or row["title"], "".join(b))


def _imgs_of(row, prefs: dict, allow: list[str] | None = None,
             width: int = 0) -> list[str]:
    """取这一篇要显示的插图标签。

    `allow` 是图片代理的域名白名单。**必须按它过滤**：白名单外的图请求进来只会
    得到 404，功能机上就是一个个破图方块 —— 与其显示破图，不如不显示。
    白名单为空（老配置）时不过滤，保持原来的行为。

    `width` 带上 URL 查询串 `/i/x.jpg?w=220`，作用是**给缓存做版本号**：
    图片响应带 `Cache-Control: max-age=86400`，中间的 nginx / CDN / 浏览器会缓存一整天。
    改了缩图尺寸后如果不换 URL，用户会继续拿到缓存里的旧图 —— 实测改完缩图后
    公网拿到的还是 279KB 的旧原图，本地已经是 14KB，就是缓存没失效。
    带上尺寸后，尺寸一变 URL 就变，缓存自动作废；尺寸不变时 URL 稳定，缓存照常命中。
    """
    import json
    if prefs.get("imgs", "1") != "1":
        return []
    try:
        data = json.loads(row["img_json"] or "[]")
    except Exception:
        return []
    q = "?w=%d" % width if width else ""
    out = []
    for d in data[:4]:
        name = d.get("n") or ""
        if not name:
            continue
        if allow and not host_allowed(url_host(d.get("u") or ""), allow):
            continue
        out.append('<img src="/i/%s%s" width="220" alt="[图]">'
                   % (esc_attr(name), q))
    return out


def _slice_imgs(imgs: list[str], page_no: int, total: int) -> list[str]:
    """把插图按页均分，保证同一张图不会在多页重复出现。

    原先 article_page 每页都渲染整组插图，导致翻页时反复看到同样的图。
    这里按 ceil(图数/页数) 分配：5 图 3 页 → 2/2/1，2 图 5 页 → 1/1/0/0/0。
    """
    if not imgs or total < 1:
        return []
    per = -(-len(imgs) // total)
    start = (page_no - 1) * per
    return imgs[start:start + per]


def _dups_of(row) -> list[dict]:
    import json
    try:
        return json.loads(row["dup_json"] or "[]")
    except Exception:
        return []


def sources_page(*, uid: str, prefs: dict, sources, notice: str = "",
                 enabled_count: int = 0, total: int = 0) -> str:
    b: list[str] = []
    b.append('<div class="hd"><a href="/?%s">‹ 首页</a> 源管理</div>' % _q(uid))
    b.append(_nav_bar(uid, prefs))
    if notice:
        b.append('<div class="mt">%s</div>' % esc(notice))
    b.append('<div class="mt">共 %d 个源 · 启用 %d 个</div>' % (total, enabled_count))
    # 源涨到三十多个以后，逐个铺开（带 URL、两个 hidden 字段）会把页面顶到 15KB，
    # 而 Opera Mini 单页有硬上限。压缩三处：不显示源 URL、状态词并进分类行、
    # 把源 id 塞进按钮的 name（一个 input 顶掉两个 hidden + 一行状态）。
    for s in sources:
        state = "" if s["enabled"] else '<span class="mt">[停用]</span>'
        flag = ""
        if (s["fail_streak"] or 0) >= 3:
            flag = '<span class="mt">[!%s]</span>' % esc((s["last_status"] or "失败")[:10])
        act = "off" if s["enabled"] else "on"
        last = rel_time(s["last_fetch"]) if s["last_fetch"] else "未抓取"
        b.append('<div class="it"><b>%s</b>%s%s<br><span class="mt">%s · %s</span>'
                 '<form method="post" action="/src?s=%s">'
                 '<input class="btn" type="submit" name="%s:%s" value="%s"></form></div>'
                 % (esc(s["name"]), state, flag, esc(s["category"]), esc(last),
                    uid, act, esc_attr(s["id"]),
                    "停用" if s["enabled"] else "启用"))
    return page(prefs, "源管理", "".join(b))


def me_page(*, uid: str, prefs: dict, read_count: int, star_count: int, stats: dict,
            notice: str = "") -> str:
    def sel(name, options, cur):
        opts = "".join('<option value="%s"%s>%s</option>'
                       % (v, " selected" if v == cur else "", t) for v, t in options)
        return '<select name="%s">%s</select>' % (name, opts)

    b: list[str] = []
    b.append('<div class="hd"><a href="/?%s">‹ 首页</a> 设置</div>' % _q(uid))
    b.append(_nav_bar(uid, prefs))
    if notice:
        b.append('<div class="mt">%s</div>' % esc(notice))
    b.append('<form method="post" action="/prefs?s=%s"><input type="hidden" name="back" value="%s">'
             % (uid, url_safe(_q(uid))))
    b.append("<div>字号 %s</div>" % sel("font", [("s", "小"), ("m", "中"), ("l", "大")],
                                     prefs.get("font", "m")))
    b.append("<div>主题 %s</div>" % sel("theme", [("day", "日间"), ("night", "夜间")],
                                     prefs.get("theme", "day")))
    b.append("<div>插图 %s</div>" % sel("imgs", [("1", "显示"), ("0", "关闭")],
                                     prefs.get("imgs", "1")))
    b.append("<div>每页 %s</div>" % sel(
        "size", [(n, "%s 条" % n) for n in PAGE_SIZES], prefs.get("size", PAGE_SIZES[0])))
    b.append("<div>时间 %s</div>" % sel(
        "days", list(DAY_OPTIONS), prefs.get("days", DEFAULT_DAYS)))
    b.append('<div class="nav"><input class="btn" type="submit" value="保存"></div></form>')

    b.append('<div class="it">已读记录 %d 条 · 收藏 %d 条</div>' % (read_count, star_count))
    b.append('<div class="mt">库内文章 %d 条</div>' % stats.get("articles", 0))
    b.append('<div class="nav"><form method="post" action="/read?s=%s">'
             '<input type="hidden" name="all" value="1">'
             '<input type="hidden" name="back" value="%s">'
             '<input class="btn" type="submit" value="全部标为已读"></form></div>'
             % (uid, url_safe(_q(uid))))
    b.append('<div class="nav"><form method="post" action="/clear?s=%s">'
             '<input type="hidden" name="back" value="%s">'
             '<input class="btn" type="submit" value="清除我的阅读记录"></form></div>'
             % (uid, url_safe(_q(uid, f="all"))))
    b.append('<div class="mt">阅读记录只与这个浏览器的匿名标识关联，不含任何个人信息。</div>')
    return page(prefs, "设置", "".join(b))


ASK_PRESETS = ("总结今天", "科技看点", "财经近期")
ANSWER_VIEW = 600        # 单条回答上屏字数上限（库里存的是完整回答）
ANSWER_VIEW_TOTAL = 2200  # 所有回答的上屏总字数预算：条数多时自动压缩每条
LINK_BUDGET = 12         # 整页「相关」链接总预算，10 轮各 5 个会把页面撑爆


# ---------------------------------------------------------------- AI 每日总结

# 总结每页字数。**比文章页的 700 更激进**，因为两者成本结构不同：
# 翻一页要重新请求 + 经 Opera 转码器重排（3~5 秒），而在页内滚动几乎免费。
# 3500 字的总结按 700 切是 7 页 = 7 次往返；按 1000 切是 4 页。
# 页面体积仍在预算内（1000 汉字约 3KB UTF-8 + 结构，实测最大 5.6KB）。
SUM_PAGE_CHARS = 1000
SUM_MAX_PAGES = 20          # 兜底：超过就不再渲染（正常 4000 字约 5 页）

# 三行结构的标签。模型被要求严格照抄这三个词，但偶尔会写「关键数据」之类的变体，
# 这里只认最常见的三种，其余按普通段落渲染 —— 认不出也不该丢内容。
_LABEL_RE = re.compile(r"^(发生了什么|关键细节|影响与后续|关键信息|背景)[：:]\s*")
_NUM_RE = re.compile(r"〔(\d+)〕")


def summary_blocks(sections: list[tuple[str, list[str]]],
                   aid_map: dict | None = None) -> list[tuple[str, object]]:
    """把四节内容拆成**不可分割的排版块**。

    为什么需要单独的块结构：一条要闻是「小标题 + 三行」共 4 段，
    按段落分页会把小标题留在上一页、正文跑到下一页，
    功能机上翻过去看到的就是一段没有标题的残文。
    """
    aid_map = aid_map or {}
    out: list[tuple[str, object]] = []
    for name, paras in sections:
        if name:
            out.append(("sec", name))
        if name == "要闻详述":
            cur = None
            for p in paras:
                if p.startswith("·"):
                    if cur:
                        out.append(("news", cur))
                    cur = {"title": p.lstrip("·").strip(), "lines": []}
                elif cur is not None:
                    cur["lines"].append(p)
                else:
                    out.append(("p", p))
            if cur:
                out.append(("news", cur))
        else:
            for p in paras:
                out.append(("p", p))
    return out


def _block_len(block: tuple[str, object]) -> int:
    kind, data = block
    if kind == "news":
        return len(data["title"]) + sum(len(x) for x in data["lines"])
    return len(str(data))


def _pack_summary(blocks: list, limit: int) -> list[list]:
    """贪心装页。节标题不留页尾（它后面必然跟内容，单独一行没意义）。"""
    pages: list[list] = []
    cur: list = []
    used = 0
    for blk in blocks:
        n = _block_len(blk)
        if cur and used + n > limit:
            if cur[-1][0] == "sec":
                carry = cur.pop()
                pages.append(cur)
                cur = [carry]
                used = _block_len(carry)
            else:
                pages.append(cur)
                cur, used = [], 0
        cur.append(blk)
        used += n
    if cur:
        pages.append(cur)
    return pages or [[("p", "")]]


def summary_pages(sections, aid_map=None,
                  limit: int = SUM_PAGE_CHARS) -> list[list[tuple[str, object]]]:
    """按块切页，并把字数**均摊到目标页数**。

    只按 limit 硬切会出现「最后一页只有 39 字」：实测社会领域 3509 字被切成
    827/790/878/966/**39** —— 用户点了「下一页」，看到的是一行字。

    做法：先算目标页数 ceil(总字数/limit)，再二分找出「刚好能装进这么多页的
    最小容量」重切一次。这样每页字数接近，且单页可能略超 limit —— 这是刻意的：
    在功能机上多滚半屏几乎免费，多一次翻页却是 3~5 秒的往返加重排。
    """
    blocks = summary_blocks(sections, aid_map)
    if not blocks:
        return [[("p", "")]]
    total = sum(_block_len(b) for b in blocks)
    target = max(1, -(-total // max(1, limit)))          # ceil
    if target <= 1:
        # _pack_summary 返回的就是「页的列表」，这里**不能再包一层** ——
        # 多包一层会让 pages 的元素变成 page 而不是 block，渲染时解包直接 ValueError。
        return _pack_summary(blocks, total)
    lo, hi = 1, total
    while lo < hi:
        mid = (lo + hi) // 2
        if len(_pack_summary(blocks, mid)) <= target:
            hi = mid
        else:
            lo = mid + 1
    return _pack_summary(blocks, hi)


def _render_block(block, uid: str, aid_map: dict) -> str:
    kind, data = block
    if kind == "sec":
        return '<div style="font-weight:bold;padding:6px 0 2px">【%s】</div>' % esc(data)
    if kind == "news":
        title = data["title"]
        m = _NUM_RE.search(title)
        label = _NUM_RE.sub("", title).strip()
        if m and m.group(1).isdigit():
            aid = aid_map.get(int(m.group(1)))
            if aid:
                # 编号换成原文链接：点小标题直接跳过去，省一次检索
                label = '<a href="/a/%s?%s">%s</a>' % (
                    aid, _q(uid), esc(label))
            else:
                label = esc(label)
        else:
            label = esc(label)
        parts = ['<div style="padding:3px 0 0">· %s</div>' % label]
        for line in data["lines"]:
            mm = _LABEL_RE.match(line)
            if mm:
                parts.append('<div style="padding:1px 0"><span class="mt">%s：</span>%s</div>'
                             % (esc(mm.group(1)), esc(line[mm.end():])))
            else:
                parts.append('<div style="padding:1px 0">%s</div>' % esc(line))
        parts.append('<div style="height:6px"></div>')
        return "".join(parts)
    return "<p>%s</p>" % esc(str(data))


def summary_index_page(*, uid: str, prefs: dict, day: str, cats: list[tuple[str, int]],
                       made: dict, total: int, days: list[str] | None = None,
                       is_yesterday: bool = True, pending: list[str] | None = None,
                       min_items: int = 5, notice: str = "",
                       hidden: list[tuple[str, int]] | None = None,
                       more: bool = False, show_all: bool = True) -> str:
    """领域选择页。零 JS：每一项就是一个链接。

    `made` 是 {领域: state}，state=1 已生成、2 生成失败、0/缺失 未生成。
    把状态直接写在链接后面，用户点之前就知道要不要等 15 秒。

    `hidden` / `more` / `show_all` 服务于预生成白名单：`cats` 只装白名单内的领域，
    名单外的收进 `hidden`，底部留一行「其他领域」进 `more=1` 的完整列表。
    这样首屏是常看的几项（一屏装得下），冷门领域也不丢入口。
    """
    b: list[str] = []
    b.append('<div class="hd">AI 每日总结</div>')
    b.append(_nav_bar(uid, prefs))
    if notice:
        b.append('<div class="hot">%s</div>' % esc(notice))
    b.append('<div class="mt">%s%s · 共 %d 条%s</div>'
             % (esc(day), "（昨日）" if is_yesterday else "", total,
                " · 全部领域" if more else ""))
    if not total:
        b.append('<p>这一天还没有抓到的新闻。</p>')
        return page(prefs, "AI 每日总结", "".join(b))

    # 「全部要闻」放最上面：只看得懂一份的人从这里点
    if show_all:
        st = made.get("all")
        if total < min_items:
            b.append('<div class="it">全部要闻 <span class="mt">%d 条 · 太少</span></div>' % total)
        else:
            b.append('<div class="it"><a href="/summary?%s">%s</a> <span class="mt">%s</span></div>'
                     % (_q(uid, c="all", day=day),
                        "全部要闻", "已生成" if st == 1 else ("生成失败" if st == 2 else "未生成")))
    for cat, n in cats:
        st = made.get(cat)
        # 条数不足的直接不给链接：点进去也只有一句「不够成篇」，
        # 白烧一次跳转（功能机上每次跳转都要 2~5 秒重新请求 + 转码）。
        if n < min_items:
            b.append('<div class="it">%s <span class="mt">%d 条 · 太少，不成篇</span></div>'
                     % (esc(cat), n))
            continue
        b.append('<div class="it"><a href="/summary?%s">%s</a> <span class="mt">%d 条 · %s</span></div>'
                 % (_q(uid, c=cat, day=day), esc(cat), n,
                    "已生成" if st == 1 else ("生成失败" if st == 2 else "未生成")))
    if pending:
        b.append('<div class="hot">%s 正在生成，稍等十几秒再点。</div>'
                 % esc("、".join("全部要闻" if c == "all" else c for c in pending)))
    b.append('<div class="mt">没生成的点开会立刻开始生成（约 10~20 秒，'
             '页面自动刷新）；做好之后当天一律秒开。</div>')
    # 白名单外的领域：**给入口但不摆在首屏**。条数不够的单独拎出来数，
    # 否则「其他领域 9 个」点进去发现一半是「太少，不成篇」。
    extra = [(c, n) for c, n in (hidden or []) if n >= min_items]
    if extra and not more:
        b.append('<div class="it"><a href="/summary?%s">其他领域（%d 个，未预生成）›</a></div>'
                 % (_q(uid, day=day, more="1"), len(extra)))
    if more:
        b.append('<div class="it"><a href="/summary?%s">‹ 只看常用领域</a></div>'
                 % _q(uid, day=day))
    older = [d for d in (days or []) if d != day]
    if older:
        b.append('<div class="hd" style="margin-top:6px">往期</div>')
        for d in older[:7]:
            b.append('<div class="it"><a href="/summary?%s">%s</a></div>'
                     % (_q(uid, day=d), esc(d)))
    return page(prefs, "AI 每日总结", "".join(b))


def summary_page(*, uid: str, prefs: dict, day: str, cat: str, sections,
                 pages: list[list], page_no: int, n_items: int, n_picked: int,
                 chars: int, aid_map: dict | None = None,
                 notice: str = "") -> str:
    """总结正文。分页在 app 层切好传进来，这里只管画。"""
    total = max(1, len(pages))
    page_no = min(max(1, page_no), total)
    aid_map = aid_map or {}
    label = "全部要闻" if cat == "all" else cat

    def aq(p: int = 0) -> str:
        parts = [_q(uid, c=cat, day=day)]
        if p:
            parts.append("p=%d" % p)
        return "&".join(parts)

    b: list[str] = []
    b.append('<div class="hd"><a href="/summary?%s">‹ 领域</a> %s · %s</div>'
             % (_q(uid, day=day), esc(label), esc(day[5:])))
    b.append(_nav_bar(uid, prefs))
    if notice:
        b.append('<div class="hot">%s</div>' % esc(notice))
    b.append('<div class="mt">%d 条新闻 → %d 条要闻 · %d 字 · %d/%d</div>'
             % (n_items, n_picked, chars, page_no, total))

    for blk in pages[page_no - 1]:
        b.append(_render_block(blk, uid, aid_map))

    # 分页条：上一页 / 页码 / 下一页。功能机上「下一页」是主要动作，放右边不够显眼时
    # 靠整行居中显示，两侧都能点。
    nav = []
    if page_no > 1:
        nav.append('<a href="/summary?%s">‹ 上一页</a>' % aq(page_no - 1))
    else:
        nav.append('<span class="mt">‹ 上一页</span>')
    nav.append('<span class="mt">%d/%d</span>' % (page_no, total))
    if page_no < total:
        nav.append('<a href="/summary?%s">下一页 ›</a>' % aq(page_no + 1))
    else:
        nav.append('<span class="mt">下一页 ›</span>')
    b.append('<div class="nav" style="border-top:1px solid #ccc;margin-top:4px">%s</div>'
             % " ".join(nav))

    b.append('<div class="nav">'
             '<form method="post" action="/summary?s=%s" style="display:inline">'
             '<input type="hidden" name="c" value="%s">'
             '<input type="hidden" name="day" value="%s">'
             '<input type="hidden" name="regen" value="1">'
             '<input class="btn" type="submit" value="重新生成"></form> '
             '<a class="nb" href="/summary?%s">领域</a></div>'
             % (uid, esc_attr(cat), esc_attr(day), _q(uid, day=day)))
    b.append('<div class="mt">内容由 AI 依据站内当日 %d 条新闻生成，可能出错；'
             '点小标题可看原文。</div>' % n_items)
    return page(prefs, "%s · %s" % (label, day), "".join(b))


def summary_wait_page(*, uid: str, prefs: dict, day: str, cat: str) -> str:
    """生成中的提示页。**这不是死路**：带 3 秒自动刷新（零 JS 用 meta refresh），
    生成完成后自动跳到正文 —— 15 秒的等待里用户不需要手动点第二次。"""
    label = "全部要闻" if cat == "all" else cat
    b: list[str] = []
    b.append('<div class="hd">正在生成 %s · %s</div>' % (esc(label), esc(day[5:])))
    b.append('<p>这个领域当天有几十条新闻，模型要先挑出最重要的几条，'
             '再把每条写透，总共 10~20 秒。</p>')
    b.append('<p class="mt">本页 3 秒后自动刷新，不用一直点；'
             '做好后会自动显示正文。</p>')
    b.append('<div class="nav"><a class="nb" href="/summary?%s">‹ 换个领域</a></div>'
             % _q(uid, day=day))
    html = page(prefs, "生成中", "".join(b))
    return html.replace("<head>", '<head><meta http-equiv="refresh" content="3">', 1)


def msg_page(prefs: dict, title: str, text: str, link: str = "/") -> str:
    return page(prefs, title,
                '<div class="hd">%s</div><p>%s</p><div class="nav">'
                '<a class="nb" href="%s">返回</a></div>'
                % (esc(title), esc(text), url_safe(link)))
