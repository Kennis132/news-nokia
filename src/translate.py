"""外文新闻的中文翻译：按需触发、一次调用、结果永久缓存。

为什么是「点按钮才翻」而不是抓取时预翻：外文源每天新增 60~80 条，
预翻等于每轮刷新多几十次模型调用，而绝大多数没人看。按需翻只在用户
明确想看这一篇时花钱，其余时间零成本。

三个刻意的设计：

1. **一次调用同时拿标题和正文。** 拆成两次请求既多花一次往返，又容易出现
   标题和正文术语不一致（「导弹」和「飞弹」混着用）。约定第一行是标题、
   其后是正文，服务端切开即可。

2. **正文截到 3500 字符。** 外文源里 TWZ 有 14920 字符的长篇通讯，
   整篇塞进去会同时超过 max_tokens 和 25 秒硬超时 —— 那是一次必然失败
   的请求，而且用户已经等了十几秒。截断后明说「原文更长」。

3. **译完按中文重新分页。** 英译中字数缩水约 40%，沿用原文页码会出现
   「中文只有 2 页，页码却写着 3/5」这种自相矛盾的界面。
"""

from __future__ import annotations

import re

import ask

# 汉字占比低于这个值就按外文处理。用「汉字 / 全部字母」而不是「含不含英文」：
# 「iPhone Air 2 最新机模曝光」含 9 个英文单词，但它显然是中文标题。
CJK_RATIO = 0.25
MIN_CJK = 4                 # 少于 4 个汉字无法判断语种，改用正文
MAX_SRC_CHARS = 3500        # 送进模型的正文上限
MAX_TOKENS = 3000           # 译完 3500 字符正文约 2000 汉字，留足余量
MODEL_TIMEOUT = 22.0        # 后端硬超时 25 秒，留 3 秒给渲染与回写
MIN_BODY_CHARS = 40         # 正文太短就当没抓到，退回用摘要

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
# 模型爱在开头写这些，不剥掉会当成标题显示
_PREFIX_RE = re.compile(r"^(?:标题|中文标题|译文|翻译|中文)\s*[：:]\s*")
# 图片说明：短行，结尾是（Regent）（AP Photo）（路透社）这类出处。
# 它们在原文里就混在正文中，模型会照翻 —— 但页面上图片早被过滤掉了，
# 留下的这行只是「飞行中的某某。（Regent）」这种没有信息的碎片。
_CAPTION_RE = re.compile(r"^.{0,40}[（(][A-Za-z\u4e00-\u9fff][^）)]{0,24}[）)]\s*。?$")
_SENT_END = "。！？…；：」』）)"
TITLE_MAX = 80              # 超过这个长度的一定不是标题，是正文
_TITLE_SYSTEM = (
    "你是新闻标题翻译。只把用户给的标题译成中文，只输出译文本身，"
    "不要引号、不要「标题：」、不要任何说明，不要换行。"
)


def _is_caption(line: str) -> bool:
    return len(line) <= 48 and bool(_CAPTION_RE.match(line))


def _counts(text: str) -> tuple[int, int]:
    return len(_CJK_RE.findall(text)), sum(
        1 for c in text if c.isascii() and c.isalpha())


def is_foreign(title: str, body: str = "") -> bool:
    """判断一条文章是不是外文。

    先看标题：英文标题的汉字数为 0，直接命中。标题太短（「AI 来了」只有
    4 个字母）判不出来时才看正文开头，避免把中文短标题误判成外文。
    """
    cjk, en = _counts(title or "")
    if cjk + en < 6:
        c2, e2 = _counts((body or "")[:600])
        cjk, en = cjk + c2, en + e2
    if cjk + en == 0:
        return False
    return not (cjk >= MIN_CJK and cjk / (cjk + en) >= CJK_RATIO)


def source_text(row) -> str:
    """取要翻译的正文：优先 body，太短就退回 summary。"""
    body = (row["body"] or "").strip()
    if len(body) < MIN_BODY_CHARS:
        body = (row["summary"] or "").strip()
    return body[:MAX_SRC_CHARS]


_SYSTEM = (
    "你在把一个 240 像素宽的功能手机新闻站上的外文新闻译成中文。"
    "读者要的是「这件事到底怎么了」，不是学术译文。\n"
    "硬规则：\n"
    "1. 只翻译，不摘要、不评论、不删事实、不补充原文没有的信息。"
    "原文含糊的地方就照含糊译，不要替它说圆。\n"
    "2. 人名、地名、机构名、武器型号、专业术语第一次出现时写成"
    "「中文（原文）」的形式，同一篇里之后再出现只用中文。"
    "纯型号与缩写（F-35、NATO、HIMARS、GDP）保留原文不译。\n"
    "3. 数字、日期、金额、单位、直接引语必须与原文完全一致。"
    "不许四舍五入、不许换算单位、不许把两句话的数字合并。\n"
    "4. 原文里凡是加引号的话，译文也必须加引号，并保留说话人。\n"
    "5. 输出格式：**第一行只放标题译文**，然后每一段正文单独放一行，"
    "段落之间不要空行，也不要在句子中间换行。\n"
    "6. 不要输出「标题：」「译文：」「以下是」这类前缀，不要 Markdown、"
    "不要编号、不要图片说明、不要版权声明、不要 Read more 之类的推广。\n"
    "7. 中文用新闻通稿的写法：短句、主动语态、不用「被认为」「据悉」堆砌。\n"
)


def build_prompt(row) -> tuple[str, str]:
    """组装 system + user。

    格式要求**必须在 user 末尾再说一遍**：只在 system 里写「第一行放标题」时，
    模型会把它当成对整体风格的描述，直接从正文开始译（实测首轮就是这样，
    标题被整段丢掉，页面大标题还是英文）。指令离生成位置越近越管用。
    """
    title = (row["title"] or "").strip()
    body = source_text(row)
    user = (
        "标题（英文原文）：\n%s\n\n正文（英文原文）：\n%s\n\n"
        "----\n"
        "现在按要求输出中文译文：\n"
        "第 1 行只写上面标题的中文译文，不要带「标题：」字样；\n"
        "第 2 行起逐段输出正文译文，每段一行，不空行、不在句中换行；\n"
        "全文只输出译文本身，前后不要任何说明。"
        % (title, body if body else "（无正文，只译标题）"))
    return _SYSTEM, user


def split_reply(text: str) -> tuple[str, str]:
    """把模型返回切成 (标题, 正文)。

    第一行是标题；其余按行分段。**空行一律丢弃**（paginate_body 只认 \\n），
    同时剥掉模型偶尔加的「标题：」前缀和与标题重复的首行。

    首行超过 80 字时判定「模型没给标题」。这个兜底是必需的：把一整段正文
    塞进 <b> 会在 240px 屏幕上变成四行大字标题，而且真正的中文标题就丢了。
    """
    lines = [(_PREFIX_RE.sub("", ln.strip())).strip()
             for ln in (text or "").splitlines()]
    lines = [ln for ln in lines if ln and not _is_caption(ln)]
    if not lines:
        return "", ""
    title = lines[0]
    if len(title) > TITLE_MAX:
        return "", "\n".join(lines)
    # 模型有时会先回一行「翻译如下：」之类，判成标题就成了页面大标题
    if len(lines) > 1 and title.endswith(("：", ":")) and len(title) <= 12:
        title = lines[1]
        lines = lines[1:]
    body = "\n".join(lines[1:])
    # 正文第一段常常是标题的复述，去掉以免同一句话在屏幕上出现两次
    if body:
        first = body.split("\n", 1)[0].strip()
        if first and (first == title or (len(first) <= len(title) + 4
                                        and title[:8] in first)):
            body = body.split("\n", 1)[1] if "\n" in body else ""
    return title[:TITLE_MAX], body


def _retry_title(cfg: dict, row) -> str:
    """模型没按格式给标题时的兜底：单独再译一次标题。

    这一次请求很短（120 token、12 秒超时），只在格式失败时触发，
    正常情况下永远不会走到这里。
    """
    reply, err = ask.call_model(
        cfg, _TITLE_SYSTEM, (row["title"] or "")[:300],
        max_tokens=120, timeout=12)
    if err or not reply:
        return ""
    first = (reply or "").strip().splitlines()
    if not first:
        return ""
    return _PREFIX_RE.sub("", first[0]).strip().strip("《》\"“”")[:TITLE_MAX]


def translate(cfg: dict, row) -> tuple[str, str, str]:
    """翻译一篇。返回 (标题, 正文, 错误)。绝不抛异常给调用方。"""
    tcfg = cfg.get("translate") or {}
    if not tcfg.get("enabled", True):
        return "", "", "翻译功能已关闭。"
    system, user = build_prompt(row)
    reply, err = ask.call_model(cfg, system, user,
                                max_tokens=int(tcfg.get("max_tokens") or MAX_TOKENS),
                                timeout=float(tcfg.get("timeout") or MODEL_TIMEOUT))
    if err:
        return "", "", err
    title, body = split_reply(reply)
    if not title:
        title = _retry_title(cfg, row)
    if not title and not body:
        return "", "", "翻译结果为空，再试一次。"
    return title, body, ""


def truncated(row) -> bool:
    """原文是否比送去翻译的部分更长（页面要提示「原文更长」）。"""
    body = (row["body"] or "").strip()
    if len(body) < MIN_BODY_CHARS:
        body = (row["summary"] or "").strip()
    return len(body) > MAX_SRC_CHARS
