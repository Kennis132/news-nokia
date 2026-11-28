"""正文与插图提取。

不需要第三方库：用 html.parser 建一棵轻量树，再按「文本多、链接少」给容器打分，
取分最高者作为正文区。版式固定的站点可在源配置里用 `content_selector` 直接指定 class/id 关键字，
命中就跳过打分 —— 这条兜底比任何通用算法都稳。

只用到的合法性：这是**只读解析**，不执行任何脚本、不解析外部实体。
"""

from __future__ import annotations

import hashlib
import html as html_mod
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

BLOCK_TAGS = {"p", "h1", "h2", "h3", "h4", "li", "blockquote", "pre"}
CONTAINER_TAGS = {"div", "article", "section", "td", "main"}
VOID_TAGS = {"img", "br", "hr", "meta", "link", "input", "source", "area", "base", "col"}
SKIP_TAGS = {"script", "style", "noscript", "template", "iframe", "svg", "form",
             "nav", "footer", "header", "aside", "button", "select"}

# 行内元素：它们出现在段落内部，**不构成段落边界**。
# 判断「这个容器是不是一段纯文本」时必须排除它们，否则正文里只要有一个
# `<a>` 或 `<strong>`，整段就会被当成结构节点而丢掉（实测卫星社 27 条因此提取 0 字）。
INLINE_TAGS = {"a", "strong", "b", "em", "i", "span", "sub", "sup", "small",
               "mark", "u", "abbr", "cite", "q", "time", "font", "label",
               "img", "br", "wbr", "s", "del", "ins", "code", "kbd", "var"}

BAD_CONTAINER = re.compile(
    r"comment|sidebar|footer|foot|nav|menu|ad[-_]|ads|share|related|recommend|"
    r"toolbar|copyright|banner|popup|login|subscribe|qr|breadcrumb|pagination|"
    r"hot[-_]?list|rank|tag[-_]?list|taglist", re.I)

# 正文区块级的黑名单。**只允许放极其特异的词。**
#
# 为什么不能放 share / nav / banner / footer 这类常见词：它们几乎必然命中
# 正常正文的容器 class。实测第一版放进 `share` 后，CGTN 的正文字段
# `new-detailWrap-v3 cg-share-page` 被整棵剪掉，5416 字 → 192 字，
# 一个源直接废掉。这里的每个词都必须在真实站点上验证过「只出现在非正文区」。
BAD_BLOCK = re.compile(
    r"only-title|article__meta|article__footer|article__header|schema_org|"
    # 侧栏。中新网把正文放在 con_left、把「推荐阅读」的几十条标题放在 con_right，
    # 两者是 main_content 的同级兄弟。只按「推荐标题」拦不住 —— 那个标题在
    # con_right 内部，信号传不出来（实测一篇 100 字短讯提取出 40 段 950 字）。
    # 这里只匹配明确的侧栏命名，不能用宽泛的 `right`（会命中 copyright）。
    r"con_right|content_right|main_right|article_right|right_side|"
    r"sidebar|side_bar|sidebox|side\-box|"
    # 界面新闻的「AI 快讯」栏目：li.top3-article-item（标题 + 相对时间）。
    # 这一整块是别的文章的标题，与本文无关。`top3-` 前缀非常特异，
    # 只属于这个栏目，不会误伤正文。
    r"top3-keywords|top3-article|top3-company", re.I)

# 以相对时间结尾的短段落 = 推荐位条目（「英伟达盘前短线下跌 3小时前」）。
# 正文段落不会以「3小时前」这种孤立时间词收尾。
REL_TIME_TAIL = re.compile(
    r"\d+\s*(秒|分钟|小时|天|周)前\s*$|"
    r"(刚刚|昨天|前天)\s*$")

BAD_IMAGE = re.compile(
    r"logo|icon|avatar|head[-_]?img|qrcode|ewm|erweima|blank|spacer|pixel|"
    r"loading|placeholder|/ad[s]?/|banner|button|btn_|share|weixin|weibo|"
    r"\.svg$", re.I)

# 站点装饰图与占位图。实测中新网图集页会把这些东西当「新闻图」抓下来：
#   //image.cns.com.cn/2022homepage/images/toparr.png   ← 导航箭头
#   //image.cns.com.cn/default/5ddb9ec3/.../qw.jpg      ← 默认占位图
# 在功能机上每张都要下载一次，而且完全不是内容。
BAD_IMAGE2 = re.compile(
    r"toparr|arrow|/qw\.jpg|/jw\.jpg|ecns\d|/default/|/images/20\d\d|"
    r"/fileftp/20\d\d/", re.I)

# 图集里同一张照片的小尺寸副本：「wc200x133_xxx.jpg」「200x133_xxx.jpg」。
# 它们和大图内容相同、只是更小 —— 功能机上等于白占一个图位。
# 只看文件名，不对整条 URL 用 `^`（那样永远匹配不到）。
THUMB_NAME = re.compile(r"^(wc)?\d{2,4}x\d{2,4}_", re.I)

# 「这个容器其实是导航菜单」的判据。
#
# 实测：中新网图集页（/tp/ 模板，没有 left_zw）配置的 selector 匹配不到，
# 代码回退到通用打分，把 5517 字的**站点导航**（各地 安徽|北京|重庆|…）
# 选成了正文 —— 用户点开看到的全是无关信息、一句新闻都没有。
#
# 导航菜单的特征非常干净：
#   导航容器：655 字，标点密度 0.000，| 分隔符 114 个
#   真实正文：1200~5800 字，标点密度 0.027~0.081，| 分隔符 0~2 个
# 所以「| 很多 + 几乎没有句号」就是可靠信号，正常文章不可能满足。
MENU_BAR = re.compile(r"[|｜]")


def _looks_like_menu(text: str) -> bool:
    t = re.sub(r"\s+", "", text or "")
    if len(t) < 60:
        return False
    if len(MENU_BAR.findall(t)) < 10:
        return False
    punct = len(re.findall(r"[。！？；，、,.;!?]", t))
    return punct / len(t) < 0.02

MIN_PARA = 12          # 少于这个字数且无标点的段落视为噪声
# 整篇正文的最低字数。设 15 而不是 100：
# 卫星社大量「一句话新闻」正文只有 40~60 字，界面快讯更短 ——
# 「英伟达盘前短线下跌，涨幅收窄至1.6%。」只有 20 字，25 也会把它判失败。
# 100 字门槛会把这类全部判成提取失败、返回空白页，而这就是这条新闻的全部内容。
#
# 与段落级 MIN_PARA 保持一致（12 字 + 含标点），避免两处门槛打架：
# 图集新闻的单条说明「图为比赛现场。杨孝永 摄」只有 14 字，
# 段落级放行、整篇门槛却不放行，结果整篇文章被判空。
MIN_BODY_CHARS = 12
MAX_IMAGES = 4         # 每篇最多保留 4 张插图
GOOD_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}

# 版面元信息行，不是正文。界面新闻的正文第一块就是
# 「原创新闻界面快报 · 来源：界面新闻」—— 18 个字，在 240px 屏上占掉近一行，
# 而它不含任何信息。这类行有固定套路，用模式匹配比按长度过滤可靠。
META_LINE = re.compile(
    # 允许开头带日期时间：中新网的行是
    # 「2026-11-27 21:45:52 来源：中国新闻网 作者：李太源 责任编辑：李太源」
    r"^[\s·\-—|]*(\d{4}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}\s*日?"
    r"(\s+\d{1,2}:\d{2}(:\d{2})?)?)?\s*"
    r"(原创|独家|快讯|快报|直播|专题|视频|图集|转载)?\s*"
    r"(新闻|资讯|财经|科技)?\s*"
    r"(界面|澎湃|新华|人民|央视|中国|环球|每日|第一财经)?\s*"
    r"(快报|新闻|网|日报|晚报|商报)?\s*"
    r"[·\-—|、]?\s*"
    r"(来源|编辑|作者|记者|责编|审核|校对)\s*[:：]"
    r"|^\s*(本文|原文)(来自|转自|来源)"
    r"|^\s*(责任编辑|编辑|校对|审核)\s*[:：]"
    # 「图片来源：视觉中国」「摄影：张三」这类，要求后面紧跟机构名且到行尾。
    # 不能只写「图：」—— 「视频：记者在现场看到的情况」是正文，会被误删。
    r"|^\s*(图片|图|摄影)\s*(来源)?\s*[:：]\s*\S{2,16}$",
    re.I)


def _is_meta_line(text: str) -> bool:
    """短小的版面元信息（来源/编辑/原创声明/版权/Cookie 政策），不是正文内容。"""
    t = (text or "").strip()
    # 括号包裹的署名行：「【编辑：王祎】」「（责任编辑：张三）」
    # 中新网每篇末尾都有，功能机上占掉一行。
    inner = re.sub(r"^[【（(\[]\s*|\s*[】）)\]]$", "", t)
    if inner != t and len(inner) <= 40 and META_LINE.search(inner):
        return True
    # UI 文案最长的（cookie 同意条实测 164 字）可能远超 60 字，所以先按 240 字判 UI，
    # 再按 60 字判其余元信息。顺序反了会把长 cookie 条漏出去（实际踩过）。
    if len(t) <= 240 and UI_LINE.match(t):
        return True
    if len(t) > 60:
        return False
    if DATE_LINE.match(t):
        return True
    if META_LINE.search(t):
        return True
    # 版权行与 Cookie 政策行通常出现在正文末尾，靠特征词识别
    return bool(FOOTER_LINE.search(t))


# 正文尾部常见的非内容行。实测界面新闻末尾是
# 「上海界面财联社科技股份有限公司 版权所有 © 2014-2026 JIEMIAN.COM」，
# 卫星社末尾是「使用Cookie和自动日志记录政策」。
FOOTER_LINE = re.compile(
    r"版权|©|copyright|all rights reserved|"
    r"本文字数|阅读完需|阅读时长|预计阅读|全文\s*\d+\s*字|"
    r"cookie|隐私政策|服务条款|用户协议|ICP[备证]|"
    r"互联网新闻信息服务许可证|违法和不良信息举报",
    re.I)

# 「本文字数：373 字 阅读完需：约 1 分钟」这类阅读器元信息。
# 它会出现在正文**中间**（InfoQ 放在导语后），所以不能只按尾部剥。
META_ANY = re.compile(r"^(本文字数|阅读完需|阅读时长|预计阅读|全文\s*\d+\s*字)")

# 纯日期/时间行（如 ifanr 正文首段的「2026-11-22 09:35」）。
# 它有冒号，会被「含标点」判据误当成正文，所以单独拦。
DATE_LINE = re.compile(
    r"^\s*\d{4}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}\s*日?"
    r"(\s+\d{1,2}:\d{2}(:\d{2})?)?\s*$")

# 界面控件文案。实测 CGTN 首段是 cookie 同意条、SOFREP 首段是
# 「Already have an account? Sign in」。这些是 UI，不是文章内容。
UI_LINE = re.compile(
    r"^\s*(by continuing to browse|by clicking|we use cookies|this (site|website) uses|"
    r"already have an account|sign in|log ?in|register|create an account|"
    r"subscribe|two ways to read|access this article|continue reading|"
    r"免费注册|立即登录|登录后|注册登录)", re.I)

# 推荐位的标题特征。命中后 **它后面的内容全部丢弃** ——
# 文章正文结束之后才出现「相关阅读/精选/推荐」，这是最可靠的边界信号。
#
# 为什么必须这么做：中新网的国际新闻页里，
# `<h4 class="newsRecommendTitle">国际新闻精选：</h4>` 后面跟一长串 `<li>`
# （每条是别的新闻标题+时间）。那些 li **没有任何 class**，靠黑名单拦不住。
#
# **只按文字判断，不看 class。** 曾经按 class 匹配 `related`，
# 结果 SOFREP 的 `<h2 class="related-title">COMMENTS</h2>` 被当成推荐位边界，
# 正文被从中间截断（6095 字 → 1177 字）。class 名在真实站点上太不可靠。
RECOMMEND_HEAD = re.compile(
    r"精选|推荐|相关阅读|相关新闻|延伸阅读|热门|猜你|更多精彩|"
    r"阅读排行|点击排行|编辑推荐|大家都在看|相关文章", re.I)

HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}


def _is_recommend_head(node: Node) -> bool:
    """这个标题是不是「下面开始是推荐位」的分界点。

    只看文字、且要求标题很短（≤ 20 字）—— 正文里正常的小标题不会
    恰好是「推荐」「精选」这种纯列表引导语。
    """
    if node.tag not in HEADING_TAGS:
        return False
    txt = " ".join(node.text().split())
    if not txt or len(txt) > 20:
        return False
    return bool(RECOMMEND_HEAD.search(txt))


class Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: dict, parent: "Node | None") -> None:
        self.tag = tag
        self.attrs = attrs
        self.children: list = []
        self.parent = parent

    def cls_id(self) -> str:
        return "%s %s" % (self.attrs.get("class", ""), self.attrs.get("id", ""))

    def text(self) -> str:
        buf: list[str] = []
        self._walk_text(buf)
        return "".join(buf)

    def _walk_text(self, buf: list[str]) -> None:
        for ch in self.children:
            if isinstance(ch, str):
                buf.append(ch)
            elif ch.tag not in SKIP_TAGS:
                ch._walk_text(buf)

    def find_all(self, *tags: str) -> list["Node"]:
        out: list[Node] = []
        self._collect(out, tags)
        return out

    def _collect(self, out: list["Node"], tags: tuple) -> None:
        for ch in self.children:
            if isinstance(ch, Node):
                if ch.tag in tags:
                    out.append(ch)
                ch._collect(out, tags)


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#root", {}, None)
        self.stack: list[Node] = [self.root]

    def handle_starttag(self, tag, attrs):
        node = Node(tag, {k.lower(): (v or "") for k, v in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        node = Node(tag, {k.lower(): (v or "") for k, v in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if data:
            self.stack[-1].children.append(data)


def build_tree(html: str) -> Node:
    b = _TreeBuilder()
    try:
        b.feed(html or "")
        b.close()
    except Exception:
        pass
    return b.root


# ---------------------------------------------------------------- 图片

# 内嵌在相对路径里的完整地址。实测界面新闻的 img src 写成
# `/article/https:/img.jiemian.com/101/original/xxx.png` —— urljoin 会把它当成
# 「相对路径」，拼出 `https://www.jiemian.com/article/https:/img.jiemian.com/...`，
# 这个地址必然 404。要求内嵌片段自带域名和路径，避免误伤 query 里带 URL 的图床。
_EMBED_URL = re.compile(r"https?:/+[a-z0-9][a-z0-9.\-]*\.[a-z]{2,}(?::\d+)?/", re.I)


def _norm_image_url(src: str, base: str) -> str:
    s = (src or "").strip()
    if not s or s.startswith("data:"):
        return ""
    if s.startswith("//"):
        s = "https:" + s
    # 先看有没有「地址里套地址」，有就取内嵌的那一段
    m = _EMBED_URL.search(s, 1)
    if m:
        s = s[m.start():]
    # 再把开头的方案斜杠规范化：`https:/x.com/a.png`（少一个斜杠）也要能修好
    s = re.sub(r"^(https?):/+", r"\1://", s)
    s = urljoin(base, s)
    if not s.startswith("http"):
        return ""
    path = urlsplit(s).path.lower()
    ext = ""
    for e in GOOD_EXT:
        if path.endswith(e):
            ext = e
            break
    if not ext:
        return ""                     # 无扩展名的图不接：功能机认不出，也没法命名缓存
    if BAD_IMAGE.search(s) or BAD_IMAGE2.search(s):
        return ""
    # 尺寸前缀写在文件名上（`wc200x133_xxx.jpg`），要拿 basename 判断，
    # 直接对整条 URL 用 `^` 永远匹配不到。
    if THUMB_NAME.match(path.rsplit("/", 1)[-1]):
        return ""
    return s


def img_hash(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]


def img_name(url: str) -> str:
    """缓存文件名：<sha1前12><扩展名>。URL 必须带扩展名（功能机识别规则）。"""
    path = urlsplit(url).path.lower()
    for e in (".jpeg", ".jpg", ".png", ".webp", ".gif", ".bmp"):
        if path.endswith(e):
            return img_hash(url) + (".jpg" if e == ".jpeg" else e)
    return img_hash(url) + ".jpg"


def _imgs_in(node: Node, base: str, limit: int = MAX_IMAGES) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for img in node.find_all("img"):
        url = _norm_image_url(img.attrs.get("src", ""), base)
        if not url or url in seen:
            continue
        # 小于 3px 的跟踪像素直接丢
        try:
            w = int(img.attrs.get("width") or 0)
            h = int(img.attrs.get("height") or 0)
            if 0 < w <= 3 or 0 < h <= 3:
                continue
        except ValueError:
            pass
        seen.add(url)
        # r = 取图时的 Referer。实测部分 CDN 会拒掉"Referer 等于图片自身"的请求
        # （直接 TCP 重置），必须给文章页地址或不给。没抓到文章地址时退回站点根。
        out.append({"u": url, "h": img_hash(url), "n": img_name(url),
                    "a": (img.attrs.get("alt") or "")[:40], "r": _referer_of(base)})
        if len(out) >= limit:
            break
    return out


def _referer_of(base: str) -> str:
    try:
        parts = urlsplit(base)
        if parts.scheme and parts.netloc:
            return "%s://%s/" % (parts.scheme, parts.netloc)
    except Exception:
        pass
    return ""


def images_from_fragment(fragment: str, base_url: str, limit: int = MAX_IMAGES) -> list[dict]:
    """从一段 HTML 片段里取可用插图（用于 feed 自带全文的情况）。"""
    if not fragment or "<img" not in fragment.lower():
        return []
    return _imgs_in(build_tree(fragment), base_url, limit)


# ---------------------------------------------------------------- 正文

def _score(node: Node) -> float:
    text = re.sub(r"\s+", "", node.text())
    if len(text) < 40:
        return -1.0
    # 导航菜单直接出局：文字再多也不是正文
    if _looks_like_menu(node.text()):
        return -1.0
    link_chars = 0
    for a in node.find_all("a"):
        link_chars += len(re.sub(r"\s+", "", a.text()))
    score = len(text) - 0.5 * link_chars
    paras = node.find_all("p")
    score += 25 * len(paras)                     # 段落数是最强的结构信号
    name = node.cls_id()
    if name and BAD_CONTAINER.search(name):
        score -= 400
    return score


def dedupe_lines(text: str) -> str:
    """去掉正文里重复的整行（保留首次出现）。

    有的源把同一条图注在 feed 里写 3~6 遍（实测中新网图集：
    「图为比赛现场。杨孝永 摄」×5），功能机上一屏就是这五行一模一样的字。
    按整行去重比按前缀去重安全：前缀相同、后半段不同（署名不同）的段落会被保留。
    """
    seen: set[str] = set()
    out: list[str] = []
    for line in (text or "").split("\n"):
        key = re.sub(r"\s+", "", line)
        if not key:
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(line.strip())
    return "\n".join(out)


def _para_ok(text: str) -> bool:
    t = text.strip()
    if _is_meta_line(t):
        return False
    # 推荐位条目：短文本 + 以相对时间收尾（「英伟达盘前短线下跌 3小时前」）
    if len(t) <= 80 and REL_TIME_TAIL.search(t):
        return False
    if len(t) < MIN_PARA:
        # 短段落只有在含中文标点时才留（常见于 "他说道。" 这类独立行）
        return bool(re.search(r"[，。！？；：]", t)) and len(t) >= 6
    return True


def _find_title_heading(node: Node, title: str) -> Node | None:
    """在容器里找「内容等于文章标题」的那个标题元素。

    用途是给正文定起点。实测 InfoQ 的正文之前有一大段站点投稿引导
    （「记录自己日常工作的实践、心得 / 针对感兴趣的事件发表随笔或者杂谈 …」），
    那是全站通用文案、每篇都有，但它含顿号、够长，靠「短行」判据拦不住。
    而它一定在 `<h1>` 标题**之前** —— 以标题为界最稳。

    只在容器里确实存在这样的标题时才启用（大多数站点没有），
    找不到就走原来的逻辑，因此对既有源零影响。
    """
    if not title:
        return None
    for h in node.find_all(*HEADING_TAGS):
        if _same_text(h.text(), title):
            return h
    return None


def _collect_blocks(node: Node, out: list[str], depth: int = 0,
                    stop: list[bool] | None = None,
                    start_at: Node | None = None,
                    state: dict | None = None) -> None:
    """收集正文块。

    `stop` 是一个单元素列表，用来**把「正文已结束」的信号向上传播**：

    中新网的国际新闻页是 `<div class="main_content">` 包着
    `<div class="con_left">`（正文）和 `<div class="con_right">`（侧栏），
    侧栏里有 `<h4 class="newsRecommendTitle">国际新闻精选：</h4>` + 几十条 `<li>`。
    那些 li 没有 class，只能靠「推荐标题」这个边界信号拦。
    但如果只在同级 `break`，信号传不出 `con_right`，父层的后续内容照样会被收。

    实测效果：一篇 100 字的短讯提取出 40 段 950 字，几乎全是别的新闻标题。

    `start_at` 是「正文起点」的那个标题节点：在遍历到它之前，一切都不收集。
    `state` 用一个 dict 在全树共享 `{"started": bool}`，实现跨层级的状态。
    """
    if stop is None:
        stop = [False]
    if state is None:
        state = {"started": start_at is None}
    if depth > 12 or stop[0]:
        return
    for ch in node.children:
        if stop[0]:
            return
        if isinstance(ch, str):
            continue
        if ch.tag in SKIP_TAGS:
            continue
        if start_at is not None and not state["started"]:
            # 还没走到标题：一路上什么都不收，到了才开门
            if ch is start_at:
                state["started"] = True
                continue
            _collect_blocks(ch, out, depth + 1, stop, start_at, state)
            continue
        # 推荐位标题 = 正文结束的标志，后面的内容全部丢弃
        if _is_recommend_head(ch):
            stop[0] = True
            return
        # 命中黑名单的子树整棵跳过。
        # 界面新闻的推荐位是 <li class="only-title__item">，原逻辑照样当正文收，
        # 一篇 200 字的短讯会被掺进 10 条别的新闻标题（实测 743 字里只有 1 段是真的）。
        name = ch.cls_id()
        if name.strip() and BAD_BLOCK.search(name):
            continue
        if ch.tag in BLOCK_TAGS:
            txt = re.sub(r"\s+", " ", ch.text()).strip()
            if txt and _para_ok(txt):
                out.append(txt)
        else:
            _collect_blocks(ch, out, depth + 1, stop, start_at, state)


def _collect_leaf_blocks(node: Node, out: list[str], depth: int = 0,
                         stop: list[bool] | None = None) -> None:
    """兜底模式：把「没有**块级**子元素的容器」自身文本当成一段。

    为什么需要：卫星通讯社的正文是

        <div class="article__body">
          <div class="article__block" data-type="text">
            <div class="article__text">11月20日爱沙尼亚政府决定…</div>

    **一个 <p> 都没有，全是 div 裸文本**。`_collect_blocks` 只认
    p/h1-4/li/blockquote/pre，这类站点会提取失败。

    **叶子判定必须只看「块级子元素」，不能看「任何元素」**：
    `article__text` 的子节点是 `[文本, <a>, 文本]` —— 里面只要有**一个链接**
    （正文里引用了另一篇文章），原来的 `elems = [c for c in ...]` 就非空，
    于是不当叶子处理、递归进去，而递归层里的纯文本会被
    `if isinstance(ch, str): continue` 丢掉 —— 整段正文凭空消失。

    这就是「27 条卫星社文章页面明明有 text 块、提取却是 0 字」的根因。
    行内元素（a/strong/em/span/b/i/img/br/sub/sup）不构成段落边界。

    **「推荐标题」的停止信号这里也要判**：中新网的国际新闻页正文极短（68 字），
    必然走到本兜底，而它的推荐位藏在 con_left 内部，靠外面的侧栏黑名单拦不到。
    """
    if stop is None:
        stop = [False]
    if depth > 14 or stop[0]:
        return
    for ch in node.children:
        if stop[0]:
            return
        if isinstance(ch, str):
            continue
        if ch.tag in SKIP_TAGS:
            continue
        if _is_recommend_head(ch):
            stop[0] = True
            return
        name = ch.cls_id()
        if name.strip() and BAD_BLOCK.search(name):
            continue
        if ch.tag in BLOCK_TAGS:
            txt = re.sub(r"\s+", " ", ch.text()).strip()
            if txt and _para_ok(txt):
                out.append(txt)
            continue
        # 只有「块级/容器级」子元素才说明这里是个结构节点；
        # 行内元素（a/strong/span…）不阻止本节点自成一段。
        elems = [c for c in ch.children
                 if isinstance(c, Node) and c.tag not in INLINE_TAGS]
        if not elems:
            # 叶子容器即一段。判据直接用 `_para_ok`（12 字以上 + 含标点），
            # 不再单独设门槛：
            # 中新网的图集新闻正文就是一条条图片说明 ——
            # 「图为村民采摘蘑菇。刘家荣 摄」只有 14 字，任何 15/30 字的门槛
            # 都会把一半说明漏掉，用户看到的图集不完整。
            # `_para_ok` 同时挡掉「分享到微博」（5 字）、「相关阅读：」（5 字）。
            txt = re.sub(r"\s+", " ", ch.text()).strip()
            if (txt and _para_ok(txt)
                    and not (len(txt) <= 80 and REL_TIME_TAIL.search(txt))):
                out.append(txt)
            continue
        _collect_leaf_blocks(ch, out, depth + 1, stop)


def _looks_like_prose(text: str) -> bool:
    """这段文字像不像正文（而不是版面控件/日期/栏目名）。

    只看两个信号：够长，或者含句子标点。用来清理**开头的**噪声行 ——
    实测各源正文首段常是这些东西：

        solidot    「文章 往日文章 往日投票」
        ifanr      「2026-11-22 09:35」
        mydrivers  「0 QQ好友 微博 微信好友 QQ空间 复制链接」
        sofrep     「Military News」

    它们在 240px 屏上占掉一整行，却是纯噪声，用户第一眼就看到了。
    """
    t = (text or "").strip()
    if len(t) >= 30:
        return True
    return bool(re.search(r"[。！？，；：、.!?;:,]", t))


def _strip_leading_noise(paras: list[str], keep: int = 6) -> list[str]:
    """去掉开头的非正文行。

    只在还有别的段落时才删 —— 整篇就一段时，那一段就是全部内容，
    删掉会把文章清空（中新网的一条国际短讯正文只有 52 字，正是这种情况）。

    除了「不像正文」，「元信息」也要清：日期行与 UI 文案带冒号，
    会被 `_looks_like_prose` 误判成正文，得靠 `_is_meta_line` 兜住。
    """
    out = list(paras)
    for _ in range(keep):
        if len(out) <= 1:
            break
        if _is_meta_line(out[0]):
            out.pop(0)
            continue
        if _looks_like_prose(out[0]):
            break
        out.pop(0)
    return out


# 正文尾部的声明/版权/推广行。实测 IT之家的每篇文章末尾都有
# 「广告声明：文内含有的对外跳转链接……均包含本声明。」—— 在功能机上占掉近一屏。
TAIL_NOISE = re.compile(
    r"广告声明|免责声明|版权声明|特别声明|声明[:：]|"
    r"本文(仅代表|系|由)|以上内容(仅|不)|"
    r"未经授权(禁止|不得)转载|转载请注明|"
    r"扫描二维码|关注(我们|公众号)|欢迎关注[^\n]{0,20}(公众号|微信)|"
    # 「下载 App」必须贴着行尾，否则会误伤正常句子。
    # 实测小众软件正文里「用不着再下载 App、填密码」被旧规则判成推广行，
    # 整篇被 boddy_has_junk 标脏（假阳性）。
    r"下载\s*[^\n]{0,6}APP[^\n]{0,10}$|"
    r"更多(精彩|内容)请|点击(查看|阅读)原文",
    re.I)

# 正文的**硬边界**：从这里开始后面全是站点模板，直接截断。
#
# 为什么不能只「从尾部逐行剥」：雷锋网正文末尾是
#   雷峰网原创文章，未经授权禁止转载。详情见转载须知。
#   <推广图>
#   相关文章标题 ×8
# 逐行剥到声明行就停了（它后面不是噪声），后面 8 条别的文章标题就留在正文里。
# 从**第一次命中的位置**整段砍掉才干净。
#
# 守卫条件：只在文章后半段找，且命中行之后还有 ≥2 行才截
# （防止把「本文来自…」这种开篇导语误当成结尾）。
CUT_TAIL = re.compile(
    r"^(本文来自|本文由|本文转自|本文系|本文为[^\n]{0,20}原创文章|原标题[:：]|"
    r"原文[:：]\s*https?://|请务必在总结开头增加这段话|"
    r"未经授权[，,、]?\s*(禁止|不得)转载|未经[^\n]{0,6}授权[^\n]{0,6}(严禁|禁止|不得)转载|"
    r"雷峰网原创文章|雷峰网\s*雷峰网$|"
    r"本文部分内容可能由第三方\s*AI|"
    r"This one's on us\.?$|Our correspondents are already on the next chapter|"
    r"©\s*\d{4}|Copyright\s*©|All rights reserved|"
    r"关注少数派小红书|^[>＞]\s*实用、好用的正版软件|"
    r"^热门排行|^点击查看更多\s*\d+\s*篇|^更多测评|"
    r"全球人工智能开发与应用大会)", re.I)

# 拼在最后一段末尾的署名/编辑行：「…积蓄强大势能。(王 浩） 【编辑:何颖】」。
# 它不是独立行，逐行剥不掉，只能在末行做一次尾部替换。
INLINE_SIGN = re.compile(r"\s*[【（(]\s*(责任编辑|编辑|责编|记者|来源|作者)\s*[:：][^】）)]{0,20}[】）)]\s*$")

# 站点导航条：「关于我们我要投稿合作伙伴加入我们关注我们」。
# InfoQ 的页脚在正文容器里，靠 class 剪不掉；特征是「一堆功能入口连在一起、
# 没有一个句号」。正常正文不会这样。
NAV_LINE = re.compile(
    r"(关于我们|联系我们|加入我们|我要投稿|广告服务|合作伙伴|意见反馈|"
    r"用户协议|隐私政策|友情链接|人才招聘|商务合作|"
    # InfoQ 正文容器里的会议推广条：「…近期会议上海 · QCon 全球软件开发大会…」
    r"全球\s*InfoQ|近期会议)")

# 尾部「别的文章标题」行：推荐位/热门排行里的条目。
# 两种稳定特征 —— 以相对时间收尾（「…5天前」）、以日期收尾（「…2026-11-23」），
# 且整行没有句号（标题不会带句末标点）。
JUNK_TAIL_LINE = re.compile(r"(\d+\s*(秒|分钟|小时|天|周)前|20\d{2}-\d{1,2}-\d{1,2})\s*$")


def _is_nav_line(text: str) -> bool:
    t = (text or "").strip()
    # 200 字上限：InfoQ 的页脚把邮箱、电话、地址连成一长条（~100 字），
    # 只按 80 字判会漏掉。仍然要求「没有一个句号」，正常段落不会满足。
    return len(t) <= 200 and "。" not in t and bool(NAV_LINE.search(t))


def _is_junk_tail_line(text: str) -> bool:
    t = (text or "").strip()
    if len(t) > 80 or "。" in t:
        return False
    return bool(JUNK_TAIL_LINE.search(t)) or bool(REL_TIME_TAIL.search(t))

# 尾部内联残留：WordPress 的「The post … appeared first on …」。
# 它被拼在最后一段的句尾，不是独立行，只能对末段做正则删。
WP_TAIL = re.compile(r"\s*(The post\s+)?[^.\n]{0,120}\s+appeared first on\s+[^.\n]{0,60}\.\s*$",
                     re.I)

# 付费墙（Al-Monitor 这类「读到这里就没了」的站）。
# 判据必须**同时**看内容和长度：一篇 3000 字的正文末尾也可能带订阅推广，
# 那种情况只要把推广行剪掉就行；只有当剩下的正文本身就只剩订阅文案时，
# 才认为这条抓取失败、应退回 feed 摘要。
PAYWALL = re.compile(
    r"this one's on us|read everything they file|"
    r"our correspondents are already on the next chapter|"
    r"\$\s*\d+\s*(/\s*)?(week|month|year)|subscribe to (continue|read)|"
    r"already a subscriber|to continue reading|"
    r"订阅(后|即可)(继续)?阅读(全文)?|付费阅读全文|本文为付费(文章|内容)|"
    r"剩余\s*\d+\s*%?\s*内容.{0,6}(登录|订阅)", re.I)


def is_paywall(text: str, limit: int = 900) -> bool:
    """这段文字是不是「只剩付费提示」。

    **长度必须参与判断**：正常文章里出现「付费订阅用户」「付费订阅者」很常见
    （实测 IT之家讲 Gemini 套餐、快科技讲 AI 网红变现，正文里都有这两个词），
    只看关键词会把它们误判成付费墙、把整篇正文丢掉。
    真正的付费墙页是「只有几行订阅文案、没有任何正文」，所以限死在 900 字以内。
    """
    t = (text or "").strip()
    return bool(t) and len(t) < limit and bool(PAYWALL.search(t))


def _cut_at_end_marker(paras: list[str]) -> list[str]:
    """在正文后半段找到模板边界，把后面的内容整段砍掉。

    起点取 1/3 而不是 1/2：雷锋网那篇正文 27 段，
    「雷峰网原创文章，未经授权禁止转载」在第 12 段（44%），
    按一半找就漏掉，后面 16 条「相关文章」标题全留在正文里。
    前 3 段永远不动（导语区，可能含「本文由…授权转载」这类正常开头）。
    """
    n = len(paras)
    if n < 5:
        return paras
    for i in range(max(3, int(n * 0.34)), n - 1):
        if CUT_TAIL.match(paras[i].strip()):
            return paras[:i]
    return paras


def _strip_trailing_noise(paras: list[str], keep: int = 4) -> list[str]:
    """去掉结尾的声明/版权/推广行（与开头清理对称）。

    同样只在还有别的段落时才删：整篇一段时不动。
    """
    out = _cut_at_end_marker(list(paras))
    if out and INLINE_SIGN.search(out[-1]):
        trimmed = INLINE_SIGN.sub("", out[-1]).strip()
        if trimmed:
            out[-1] = trimmed
        else:
            out.pop()
    if out and WP_TAIL.search(out[-1]):
        trimmed = WP_TAIL.sub("", out[-1]).strip()
        if trimmed:
            out[-1] = trimmed
        else:
            out.pop()
    for _ in range(keep):
        if len(out) <= 1:
            break
        last = out[-1]
        if (_is_meta_line(last) or _is_junk_tail_line(last)
                or (len(last) <= 200 and TAIL_NOISE.search(last))):
            out.pop()
            continue
        break
    return out


def clean_body(text: str) -> str:
    """feed 正文入库前的统一清洗（原文抓取走 extract_article 的收尾逻辑）。

    feed 里的正文同样会带模板尾巴：华尔街见闻每条都以
    「本文来自华尔街见闻，欢迎下载APP查看更多」结尾（库里 105/105 条都有），
    中文科技站还常带「欢迎关注公众号」「本文由第三方 AI 提炼」。
    这些内容在功能机上要占好几行，必须在入库时就去掉。
    """
    lines = [re.sub(r"\s+", " ", x).strip() for x in (text or "").split("\n")]
    lines = [x for x in lines if x]
    # 中途夹着的导航条（InfoQ 页脚在正文容器里）先整行摘掉
    lines = [x for x in lines if not _is_nav_line(x)]
    lines = [x for x in lines if not META_ANY.match(x)]
    lines = _cut_at_end_marker(lines)
    while len(lines) > 1 and (_is_meta_line(lines[-1]) or CUT_TAIL.match(lines[-1])
                              or _is_junk_tail_line(lines[-1])
                              or (len(lines[-1]) <= 200 and TAIL_NOISE.search(lines[-1]))):
        lines.pop()
    while len(lines) > 1 and (_is_meta_line(lines[0]) or UI_LINE.match(lines[0])):
        lines.pop(0)
    if lines and INLINE_SIGN.search(lines[-1]):
        trimmed = INLINE_SIGN.sub("", lines[-1]).strip()
        if trimmed:
            lines[-1] = trimmed
        else:
            lines.pop()
    if lines and WP_TAIL.search(lines[-1]):
        trimmed = WP_TAIL.sub("", lines[-1]).strip()
        if trimmed:
            lines[-1] = trimmed
        else:
            lines.pop()
    return "\n".join(_dedupe(lines))


def body_has_junk(body: str) -> bool:
    """正文里是否明显掺了推荐位/声明/导航（旧内容脏了）。

    用途：决定「要不要用更短但更干净的新正文替换旧的」。
    实测两例：
    - 界面新闻 3 条正文是「正文 + 两条 `…3小时前` 的推荐位」共 110 字，
      修好提取器后新抓的版本只有 50 字纯正文，但被「不更短」规则挡住了。
    - 中新网图集页有 1 条正文是 541 字的**站点导航**（「各地 安徽|北京|…」），
      正确正文只有 104 字的图集说明 —— 同样被长度规则挡住，脏内容一直留着。
    这种时候**质量应该优先于长度**。
    """
    if _looks_like_menu(body):
        return True
    lines = [x.strip() for x in (body or "").split("\n") if x.strip()]
    # 大段重复行也是脏数据。实测中新网有个图集页把同一条说明写了 6 遍
    # （「图为当地市民观展。中新社记者 贡嘎来松 摄」×6，共 137 字），
    # 去重后其实只有 1 段 —— 旧内容因为「更长」被保留，但那是 6 遍重复。
    if len(lines) >= 3 and len(set(lines)) <= max(1, len(lines) // 3):
        return True
    for t in lines:
        if len(t) <= 80 and REL_TIME_TAIL.search(t):
            return True
        if TAIL_NOISE.search(t) or _is_meta_line(t):
            return True
    return False


def _dedupe(paras: list[str]) -> list[str]:
    """去掉完全相同的段落。

    key 用**完整文本**（只压空白），不用「前 60 字」：
    中新网的图集新闻正文是一条条图片说明，
    「图为村民采摘蘑菇。刘家荣 摄」和「图为村民采摘蘑菇。刘剑灵 摄」
    前 60 字完全相同、只有署名不同，用前缀做 key 会把它们合成一条，
    用户看到 3 条说明而不是 5 条。
    代价是「同一段文字带不同尾巴」的情况不再合并 —— 那种情况极少，
    而误合段落是每篇图集新闻都会遇到的。
    """
    out: list[str] = []
    seen: set[str] = set()
    for p in paras:
        key = re.sub(r"\s+", "", p)
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def _same_text(a: str, b: str) -> bool:
    """按「去掉空白和标点」比较两段文字是否相同。"""
    na = re.sub(r"[\s\W_]+", "", a or "")
    nb = re.sub(r"[\s\W_]+", "", b or "")
    return bool(na) and na == nb


# meta description 尾部的站点名与日期，如
# 「…守卫任务。 2026年11月27日, 俄罗斯卫星通讯社」或「… - 新浪科技」
_DESC_TAIL = re.compile(
    r"\s*[-–—|]\s*[^-–—|]{2,20}$"                    # 「- 站点名」
    r"|[\s,，]*\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日"
    r"[\s,，]*[^，,。]{0,20}$",                        # 「2026年11月27日, 站点名」
    re.I)

_META_DESC = re.compile(
    r'<meta[^>]+(?:name=["\']description["\']|property=["\']og:description["\'])'
    r'[^>]+content=["\']([^"\']{20,})["\']', re.I)
_META_DESC2 = re.compile(
    r'<meta[^>]+content=["\']([^"\']{20,})["\'][^>]+'
    r'(?:name=["\']description["\']|property=["\']og:description["\'])', re.I)


def _description_fallback(html: str, title: str = "") -> str:
    """页面提取不到正文时，用 meta description 兜底。

    为什么需要：卫星社有一类页面**正文只在视频或图集里**，HTML 里除标题外
    没有任何文字段落。这类条目 feed 也不给摘要，用户点开就是**完全空白**，
    只显示「正文抓取失败」—— 体验最差的一种。

    而这类页面的 meta description 往往是完整的一句话导语：

        <meta name="description" content="俄罗斯卫星通讯社北德文斯克11月27日电
        俄罗斯总统普京表示，"彼尔姆"号核潜艇近期将入列太平洋舰队，
        并将担负起俄罗斯海上边界-远东和北极的守卫任务。 2026年11月27日, 俄罗斯卫星通讯社">

    清洗掉尾部的站点名与日期就是可用内容。它比空白好得多，也比让用户点
    「看原文」去一个满是 JS 的页面实在（功能机根本打不开那种页面）。

    只在正文为空时调用，因此对正常站点零影响。
    """
    m = _META_DESC.search(html) or _META_DESC2.search(html)
    if not m:
        return ""
    txt = html_mod.unescape(m.group(1)).strip()
    txt = re.sub(r"\s+", " ", txt)
    # 去掉尾部「站点名 / 日期」等附属信息，最多削两轮
    for _ in range(2):
        cut = _DESC_TAIL.search(txt)
        if not cut:
            break
        trimmed = txt[:cut.start()].strip(" -–—|,，")
        if len(trimmed) < 30:        # 削过头就停，别把正文削没了
            break
        txt = trimmed
    # 与标题基本相同就没价值（用户已经看到标题了）
    if title and _same_text(txt, title):
        return ""
    if len(re.sub(r"\s+", "", txt)) < 30:
        return ""
    return txt


def extract_article(html: str, base_url: str, selector_hint: str = "",
                    title: str = "") -> tuple[str, list[dict]]:
    """返回 (正文纯文本, 插图列表)。正文段落以 \\n 分隔。

    `title` 传入文章标题时，会把正文首段等于标题的那段去掉 ——
    界面新闻的正文第一个块就是 <h1> 的标题，白白占掉功能机的一屏。
    """
    root = build_tree(html)
    best: Node | None = None
    hint_matched = False

    # `content_selector` 支持逗号分隔的多个候选，**按顺序取第一个命中的**。
    #
    # 为什么需要：同一个源常有多个版式模板。中新网的文章页是 `left_zw`，
    # 而图片频道（/tp/）完全是另一套模板、根本没有 left_zw。
    # 只配一个 selector 时，图集页匹配不到就回退到通用打分，
    # 结果把整页导航当成了正文（实测 541 字全是「各地 安徽|北京|重庆|…」）。
    if selector_hint:
        for hint in re.split(r"[,;\s]+", selector_hint):
            hint = hint.strip().lower()
            if not hint:
                continue
            hit: Node | None = None
            for node in root.find_all(*CONTAINER_TAGS):
                if hint in node.cls_id().lower():
                    if hit is None or _score(node) > _score(hit):
                        hit = node
            if hit is not None:
                best = hit
                hint_matched = True
                break

    if best is None:
        candidates = [n for n in root.find_all(*CONTAINER_TAGS) if _score(n) > 0]
        if candidates:
            best = max(candidates, key=_score)

    if best is None:
        best = root

    paras: list[str] = []
    start_at = _find_title_heading(best, title)
    _collect_blocks(best, paras, start_at=start_at)
    paras = _dedupe(paras)

    body = "\n".join(paras)
    if len(re.sub(r"\s+", "", body)) < 100:
        # 兜底一：再试「div 裸文本」模式（卫星社这类没有 p 的站点）。
        # 两种模式取字多的那个 —— 有的站点正文一半在 p、一半在 div 里。
        leaf_paras: list[str] = []
        _collect_leaf_blocks(best, leaf_paras)
        leaf_paras = _dedupe(leaf_paras)
        leaf_body = "\n".join(leaf_paras)
        if len(leaf_body) > len(body):
            paras, body = leaf_paras, leaf_body

    # 兜底二：全文档所有 p。
    #
    # **指定了 content_selector 就绝不走这里。** 站点已经明确告诉我们正文在哪，
    # 再回头扫全文档必然把导航、侧栏、推荐位一起收进来。实测中新网国际频道的
    # 短讯正文只有 52 字（就在 left_zw 里），全文档兜底扫出了 40 段 950 字，
    # 几乎全是「国际新闻精选」里的其他新闻标题。
    if len(re.sub(r"\s+", "", body)) < 100 and not hint_matched:
        alt = _dedupe([re.sub(r"\s+", " ", p.text()).strip()
                       for p in root.find_all("p") if _para_ok(p.text())])
        alt_body = "\n".join(alt)
        # 取更长的那个，而不是无条件覆盖 —— 原来直接替换，
        # 会把已经提取好的短正文换成全文档里更长的噪声。
        if len(alt_body) > len(body):
            paras, body = alt, alt_body
            best = root

    # 最终门槛：**25 字**，不是 100。
    #
    # 卫星通讯社大量「一句话新闻」的原文正文只有 40~60 字
    # （例：「10月9日，俄总统普京与美总统特朗普就俄向全球市场供应柴油一事达成协议。」）。
    # 100 字门槛会把它们判成「提取失败」返回空，用户点开就是空白页 ——
    # 而这 41 字恰恰就是这条新闻的全部内容。
    #
    # 25 字的下限仍然能挡掉「分享到」「相关阅读」这类残留（它们通常更短或无标点），
    # 而一句话新闻的完整句子必然超过 25 字。
    if len(re.sub(r"\s+", "", body)) < MIN_BODY_CHARS:
        # 兜底三：页面确实没有正文（视频/图集页），退到 meta description。
        # 这一步把「点开完全空白」变成「至少有一句导语」。
        desc = _description_fallback(html, title)
        if desc:
            return desc, []
        return "", []
    paras = body.split("\n")

    # 首段等于标题就丢掉。只比第一段，且要求「几乎完全相同」，
    # 避免把正文里正常复述标题的段落误删。
    if title and paras and _same_text(paras[0], title):
        paras = paras[1:]
    # 再清掉开头的版面控件行（栏目名、日期、分享按钮、导航）
    paras = _strip_leading_noise(paras)
    # 以及结尾的声明/版权/推广行
    paras = _strip_trailing_noise(paras)
    body = "\n".join(paras)

    # 最后的保险：万一选中的容器仍然是导航（selector 配错、页面改版），
    # 宁可返回空、让调用方降级，也不要把「各地 安徽|北京|重庆」当成正文展示。
    if _looks_like_menu(body):
        body = ""

    imgs = _imgs_in(best, base_url)
    if body and not imgs:
        # 正文容器里没有图，但页面可能把图放在外层 —— 图集页就是这种结构：
        # 正文说明在 .current_img_desc，主图在它上层的 .tuji_current_img。
        # 最多向上看 3 层，找到带图的祖先就用它的图（避免误收整页装饰图）。
        up, depth = best.parent, 0
        while up is not None and depth < 3:
            got = _imgs_in(up, base_url)
            if got:
                imgs = got
                break
            up, depth = up.parent, depth + 1

    return body, imgs
