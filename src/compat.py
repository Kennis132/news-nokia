"""文本清洗、时间格式化、Cookie 解析、网络安全校验等无依赖工具。

所有函数只依赖 Python 标准库，不引入任何第三方包。
"""

from __future__ import annotations

import html as _html
import ipaddress
import re
import socket
import time
import unicodedata
import urllib.request
from datetime import datetime, date
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit

# 连续无空白长串（URL、长英文 token）的硬折行阈值。
# 中文段落交给浏览器按字符自然折行，绝不人工插换行。
MAX_TOKEN_RUN = 40


# ---------------------------------------------------------------- 转义与清洗

def esc(text: str | None) -> str:
    """转义为 HTML 文本节点内容。"""
    return _html.escape(text or "", quote=False)


def esc_attr(text: str | None) -> str:
    """转义为 HTML 属性值。注意：URL 不用它（URL 要保留裸 &）。"""
    return _html.escape(text or "", quote=True)


def url_safe(url: str) -> str:
    """把 URL 整理成可直接放进 href 的形态。

    关键：**不转义 &**。Opera Mini 4.4 不解码属性值里的 HTML 实体，
    写成 `&amp;` 会被当作 URL 内容发给服务器，query 参数全废。
    这里只做最小清洗：去掉空白与控制字符、把引号和尖括号百分号编码。
    """
    u = (url or "").strip()
    u = re.sub(r"[\s\x00-\x1f]+", "", u)
    for ch, rep in (('"', "%22"), ("'", "%27"), ("<", "%3C"), (">", "%3E")):
        u = u.replace(ch, rep)
    return u


_PUNCT = re.compile(
    r"[\s\u3000\u00a0!-#%-/:-@\[-`{-~\u00b7\u2018\u2019\u201c\u201d"
    r"\u3001\u3002\uff01\uff1f\uff1b\uff1a\uff08\uff09\u300a\u300b\u3010\u3011"
    r"\u2014\u2026\uff0c\uff0e]+"
)


def fold(text: str | None) -> str:
    """标题指纹：全角转半角、去标点空白、转小写。用于跨源判重。"""
    t = unicodedata.normalize("NFKC", text or "").lower()
    return _PUNCT.sub("", t)


def clip(text: str | None, limit: int) -> str:
    """按字符数截断，加省略号。中文按字符计，不做按字节截断。"""
    t = (text or "").strip()
    return t if len(t) <= limit else t[: max(1, limit - 1)] + "…"


_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_text(text: str | None) -> str:
    """压平空白、去掉控制字符。"""
    t = _CTRL.sub("", text or "")
    return re.sub(r"[ \t\r\f\v]+", " ", t).strip()


def hard_wrap(text: str, limit: int = MAX_TOKEN_RUN) -> str:
    """只对超长的连续无空白串插入硬换行，避免功能机横向滚动。"""
    out = []
    for line in (text or "").split("\n"):
        buf = ""
        for part in re.split(r"(\s+)", line):
            if len(part) > limit and not part.isspace():
                part = "\n".join(part[i : i + limit] for i in range(0, len(part), limit))
            buf += part
        out.append(buf)
    return "\n".join(out)


class _TextExtractor(HTMLParser):
    """从 HTML 片段里抽纯文本，跳过脚本与样式。"""

    SKIP = {"script", "style", "noscript", "template"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.buf: list[str] = []
        self.depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.depth += 1
        elif tag in ("p", "br", "div", "li", "h1", "h2", "h3", "h4", "tr"):
            self.buf.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.depth:
            self.depth -= 1
        elif tag in ("p", "div", "li", "h1", "h2", "h3", "h4"):
            self.buf.append("\n")

    def handle_data(self, data):
        if not self.depth:
            self.buf.append(data)


def html_to_text(fragment: str | None) -> str:
    """HTML 片段 → 纯文本（段落以 \\n 分隔）。"""
    if not fragment:
        return ""
    p = _TextExtractor()
    try:
        p.feed(fragment)
        p.close()
    except Exception:
        return clean_text(re.sub(r"<[^>]+>", " ", fragment))
    lines = [clean_text(x) for x in "".join(p.buf).split("\n")]
    return "\n".join(x for x in lines if x)


# ---------------------------------------------------------------- 时间显示

def parse_date(raw: str | None, fallback: float | None = None) -> int:
    """解析 RSS 日期，返回 Unix 秒。失败退回 fallback（或当前时间）。"""
    text = (raw or "").strip()
    if text:
        try:
            return int(parsedate_to_datetime(text).timestamp())
        except Exception:
            pass
        try:
            return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
        except Exception:
            pass
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M", "%Y-%m-%d", "%Y%m%d"):
            try:
                return int(time.mktime(time.strptime(text[: len(fmt) + 4], fmt)))
            except Exception:
                continue
    return int(fallback if fallback is not None else time.time())


def window_start(days: int, now: float | None = None) -> int:
    """时间窗下界（秒）。按**自然日**算，不是滚动 N×24 小时。

    「今天」= 今天 00:00 起。若按滚动 24 小时算，晚上 8 点打开会看到
    昨天晚上 8 点的新闻，和「今天」的字面意思不符，用户会以为筛选没生效。
    「3 天」= 含今天在内的 3 个自然日，「一周」= 7 个自然日。
    """
    now = now if now is not None else time.time()
    lt = time.localtime(now)
    midnight = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                                0, 0, 0, 0, 0, -1)))
    return midnight - max(0, int(days) - 1) * 86400


def rel_time(ts: int, now: float | None = None) -> str:
    """六档相对时间：刚刚 / N 分钟前 / 今天 HH:MM / 昨天 HH:MM / MM-DD / YYYY-MM-DD。"""
    now = now if now is not None else time.time()
    ts = int(ts or now)
    delta = max(0.0, now - ts)
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return "%d 分钟前" % int(delta // 60)
    lt, ln = time.localtime(ts), time.localtime(now)
    if lt[:3] == ln[:3]:
        return time.strftime("今天 %H:%M", lt)
    d_ts, d_now = date(lt.tm_year, lt.tm_mon, lt.tm_mday), date(ln.tm_year, ln.tm_mon, ln.tm_mday)
    if (d_now - d_ts).days == 1:
        return time.strftime("昨天 %H:%M", lt)
    if lt.tm_year == ln.tm_year:
        return time.strftime("%m-%d", lt)
    return time.strftime("%Y-%m-%d", lt)


def full_time(ts: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ts or time.time())))


# ---------------------------------------------------------------- Cookie

def parse_cookies(header: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (header or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def build_cookie(name: str, value: str, max_age: int) -> str:
    """构造 Set-Cookie。

    刻意**不加 Secure**：本项目常跑在明文 HTTP（内网穿透）场景，加了 Cookie 不会回传。
    Expires 与 Max-Age 同时给：老浏览器对 Max-Age 支持不稳。
    """
    stamp = time.strftime("%a, %d-%b-%Y %H:%M:%S GMT", time.gmtime(time.time() + max_age))
    return "%s=%s; Path=/; Expires=%s; Max-Age=%d" % (name, value, stamp, max_age)


# ---------------------------------------------------------------- 网络安全

_PRIVATE_NETS = [
    ipaddress.ip_network(n)
    for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
              "127.0.0.0/8", "169.254.0.0/16", "0.0.0.0/8",
              "::1/128", "fc00::/7", "fe80::/10")
]


def host_allowed(host: str, allow_suffixes: list[str]) -> bool:
    """域名白名单：必须等于或后缀匹配（`x.com` 匹配 `img.x.com`，不匹配 `evilx.com`）。"""
    h = (host or "").lower().strip(".")
    if not h:
        return False
    for suffix in allow_suffixes:
        s = suffix.lower().strip(".")
        if h == s or h.endswith("." + s):
            return True
    return False


def is_private_host(host: str) -> bool:
    """解析域名并判断是否落在私网/回环/链路本地段。防 SSRF 探测内网。"""
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return True          # 解析不出就当作不安全，拒绝
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr.split("%")[0])
        except ValueError:
            return True
        if any(ip in net for net in _PRIVATE_NETS):
            return True
    return False


def build_opener(proxy: str = "") -> urllib.request.OpenerDirector:
    """构造直连（或指定代理）的 opener。

    绝不用 urllib.request.urlopen()：它会读 HTTP_PROXY / HTTPS_PROXY 与 Windows 系统代理，
    用户机器上没在运行的本机代理（Clash 7890 一类）会让请求以 WinError 10061 失败，
    而报错信息完全看不出是代理造成的。
    """
    py = urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {})
    return urllib.request.build_opener(py)


def url_host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except Exception:
        return ""
