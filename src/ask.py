"""站内问答：本地检索 + 模型作答。

为什么不是「把全库塞给模型」：库里一天就有 400+ 条，几万字，既超预算也没必要。
这里先用本地规则从问题里解析出「分类 / 时间 / 关键词」，检索出最多 25 条候选，
再让模型只读这些候选作答 —— 相当于临时给它开一个上下文窗口。

三个刻意的设计：

1. **模型只输出条目编号，永不输出 URL。** 服务端再把编号换成站内链接，
   于是「AI 编一个不存在的链接」在结构上就不可能发生。
   靠事后正则校验 URL 是补不住的 —— 编得越像越通不过。

2. **命中 0 条时不调模型。** 没有素材还让它答，它只会硬编。直接回关键词建议，
   既省钱又不骗人。

3. **不启用 web_search。** 新闻本来就在本地库里，联网搜索只会让单次耗时翻倍，
   而整页刷新（零 JS）的等待成本全压在用户身上。
"""

from __future__ import annotations

import json
import re
import socket
import time
import urllib.error
import urllib.request

from compat import build_opener

MAX_CANDIDATES = 25         # 喂给模型的候选条数上限
MAX_REFS = 5                # 回答里最多回几个相关条目
MAX_QUESTION = 120          # 与输入框 maxlength 一致
SUMMARY_CHARS = 110         # 每条候选附带的摘要字数
ANSWER_MAX = 4000           # 回答存库/记忆的上限（防御性，模型实际输出远小于此）
BODY_LIMIT = 600            # 上屏显示的截断字数：完整回答留在库里，屏幕只放得下这些
MEMORY_TURNS = 10           # 记忆轮数**上限**；实际带几轮由字符预算决定
MEMORY_CHARS = 6000         # 每次喂给模型的历史字符预算（约 3~4k token）
MEMORY_PER_MSG = 600        # 历史里单条助手回答的截断，防止一条长回答吃掉整个预算

# 分类词表：命中即把问题归到该频道，并从待检索串里剥掉（「财经」不该再当关键词查）
CAT_WORDS = {
    "时政": ("时政", "政治", "官员", "人事", "任免", "反腐", "纪委", "政府", "政策", "会议", "两会"),
    "财经": ("财经", "经济", "股市", "股票", "金融", "财报", "基金", "降息", "加息", "央行",
           "汇率", "楼市", "房价", "上市", "营收", "市值"),
    "科技": ("科技", "技术", "芯片", "半导体", "人工智能", "大模型", "算力", "量子", "航天"),
    "数码": ("数码", "手机", "笔记本", "平板", "耳机", "相机", "苹果", "华为", "小米", "硬件"),
    "软件": ("软件", "系统", "开源", "漏洞", "更新", "应用", "编程", "补丁"),
    "国际": ("国际", "美国", "欧洲", "日本", "韩国", "俄罗斯", "乌克兰", "中东", "以色列",
           "外交", "联合国", "欧盟"),
    "社会": ("社会", "民生", "教育", "交通", "事故", "天气", "气温", "暴雨", "台风", "就业"),
    "文化": ("文化", "电影", "图书", "文学", "展览", "博物馆", "音乐", "艺术", "影视"),
    "体育": ("体育", "足球", "篮球", "奥运", "比赛", "球员", "联赛", "世界杯", "冠军"),
    "健康": ("健康", "医疗", "医药", "疫苗", "疾病", "医院", "药品", "流感", "病毒"),
    "军事": ("军事", "军队", "军演", "导弹", "国防", "战机", "航母", "演习"),
}

# 时间词：数字为天数，None 表示「用设置里的默认范围」
DAY_WORDS = (
    ("今天", 1), ("今日", 1), ("当天", 1),
    ("昨天", 2), ("昨日", 2), ("近两天", 2), ("两天", 2),
    ("三天", 3), ("3天", 3), ("这两天", 3),
    ("本周", 7), ("这周", 7), ("一周", 7), ("七天", 7), ("7天", 7),
    ("最近", None), ("近期", None), ("这几天", None),
)

# 停用短语。**必须按长度倒序剥离**，否则「有什么」会被「什么」先吃掉一半。
STOP_PHRASES = (
    "总结一下", "概括一下", "介绍一下", "有什么值得注意", "有什么重要", "有没有", "有什么",
    "有哪些", "是什么", "什么时候", "怎么样", "为什么", "怎么", "如何", "能否", "可以",
    "帮我", "给我",
    "我想", "想看", "我要", "想要", "请",
    "总结", "概括", "梳理", "归纳", "介绍", "讲讲", "说说", "看看", "找一下", "找找", "搜",
    "相关", "新闻", "消息", "资讯", "报道", "内容", "情况", "方面", "一些", "一下",
    "值得", "注意", "重要", "最新", "最近", "近期", "关于", "有关", "以及", "和", "与", "及",
    # 下面这些是「意图词」而不是「检索词」：它们在正文标题里几乎不出现，
    # 拿去查库既查不到又稀释排序，一律剥掉后靠分类/时间兜底。
    "大事", "小事", "进展", "动态", "关系", "目前", "现在", "看法", "评价", "分析", "解读",
    "看点", "亮点", "热点", "要闻", "头条",
    "的", "了", "吗", "呢", "啊", "呀", "这", "那",
    # 疑问代词与泛称：留在检索串里只会拼出查不到的怪词（「它股价」剥完剩
    # 「股价多少」，「这家公司」剥完剩「家公司」）。泛称在库里命中几千条，
    # 靠它们检索等于没有检索。
    "多少", "几个", "哪些", "哪个", "怎样", "什么", "具体",
    "其他", "其它", "公司", "企业", "东西", "事情",
    # 纯追问套话：它们不含任何实体，留着只会去库里捞一堆不相干的文章，
    # 而用户真正想要的是「接着说上文那个」。剥掉后 terms 为空，
    # answer() 才会走「继承上一轮话题」这条路。
    "后来", "然后", "接着", "还有", "另外", "补充", "展开", "再说说",
    "详细一点", "详细说说", "详细点", "什么意思", "意思", "影响大吗", "有什么影响",
)
_STOP_SORTED = sorted(STOP_PHRASES, key=len, reverse=True)

# 指代型追问：这类问题本身没有实体词（「它股价多少」里的「它」），
# 单看这一句检索必然落空。命中这些词就把上一轮的检索词借过来。
# 刻意不收单字「那」：「那科技方面呢」是换话题，不是追问同一件事。
_REFERENTIAL = ("它", "他", "她", "这个", "那个", "这条", "那条", "这篇", "那篇",
                "上述", "刚才", "前面提", "上面提", "继续", "然后呢", "还有呢", "接着呢")

# 剥离用：这些词留在检索串里会粘成一个查不到的怪词（「它股价」）。
# 「其他」里的「他」不是指代，用后置否定排除，否则「其他公司」会被切成「其 公司」。
_REF_STRIP = re.compile(
    r"(?<!其)[它他她]|这个|那个|这条|那条|这篇|那篇|上述|刚才|前面提|上面提"
    r"|继续|然后呢|还有呢|接着呢")

_SEP = re.compile(r"[^\u4e00-\u9fa5A-Za-z0-9]+")
# 星号而不是加号：模型常照抄格式写成「相关：」却不给编号，加号匹配不到，
# 那行空标签就会原样留在屏幕上。
_REF_RE = re.compile(r"(?:相关|参考|参考条目)[：:]\s*([0-9,，、\s]*)")
_URL_RE = re.compile(r"https?://\S+")
# 标题开头的动词短语：抽实体词时要切掉，否则「宁夏出台……指导书」会抽成「宁夏出」
_TITLE_CUT = ("出台", "发布", "宣布", "启动", "完成", "举行", "表示", "回应", "警告",
              "否认", "确认", "获批", "上市", "起诉", "召回", "收购", "投资", "建设",
              "开工", "签署", "公布", "披露", "计划", "拟", "将", "称")
# 泛主语：剥掉后往往只剩动词，说明这个标题开头不是实体（「我国成功发射……」）
_SEED_SKIP = ("我国", "中国", "全国", "全球", "世界", "美国", "日本", "韩国", "欧洲",
              "昨天", "今天", "近日", "日前", "今年", "明年")
# 结果性开头：开头是「首次/连续/实现」这类，主体在更后面，抽出来也没意义
_SEED_WEAK = ("成功", "首次", "实现", "完成", "突破", "刷新", "创下", "连续", "累计")


def parse_question(q: str) -> dict:
    """把自然语言问题拆成 {cats, days, terms}。纯规则，不调模型。

    多调一次模型让它「想检索词」既慢又不可控（它可能返回库里根本没有的词），
    而这里要的只是「往哪几个方向查」，规则足够。
    """
    s = (q or "").strip()[:MAX_QUESTION]
    cats: list[str] = []
    for cat, words in CAT_WORDS.items():
        for i, w in enumerate(words):
            if w in s:
                cats.append(cat)
                # 每类的第一个词是类别名本身（科技/财经…），必须剥掉：
                # 拿「科技」去查库毫无意义，它只该用来限制频道。
                # 其余是示例实体（芯片/疫苗/台风），剥掉就把检索词丢了 ——
                # 问「疫苗」得到一堆泛健康稿，正是这么来的。
                if i == 0:
                    s = s.replace(w, " ")
                break

    days: int | None = None
    for w, d in DAY_WORDS:
        if w in s:
            days = d
            s = s.replace(w, " ")
            break

    for w in _STOP_SORTED:
        s = s.replace(w, " ")

    # 指代词在检索串里只会拖累：「它股价」查不到，「股价」才查得到。
    # 借上一轮实体的逻辑在 answer() 里，这里只负责剥干净。
    s = _REF_STRIP.sub(" ", s)

    return {"cats": cats, "days": days, "terms": _terms(s)}


def _terms(text: str, limit: int = 6) -> list[str]:
    """切出检索词。中文没有分词器，长片段用 3 字滑窗切开保证召回。

    「英伟达财报」整串去查 FTS trigram 要求五个字连续出现，基本查不到；
    切成「英伟达」「达财报」两个 3 字窗口，第一个就能命中。
    """
    out: list[str] = []
    for seg in _SEP.split(text):
        seg = seg.strip()
        if len(seg) < 2:
            continue
        if seg.isascii():
            # 英文/数字整词保留。按 3 字窗口切只会切出「Ant」「hro」「pic」这种
            # 碎片 —— 既查不到，范围说明里也没法看。trigram 对整词照样能匹配。
            out.append(seg)
        elif len(seg) <= 4:
            out.append(seg)
        else:
            # 步长 3 而不是 2：步长 2 会把「英伟达财报」切成「英伟达」+「达财报」，
            # 后者是纯噪声。不重叠的 3 字窗口噪声更少，且 trigram 正好按 3 字建索引。
            for i in range(0, len(seg) - 2, 3):
                out.append(seg[i:i + 3])
    seen: set[str] = set()
    res: list[str] = []
    for t in out:
        if t not in seen:
            seen.add(t)
            res.append(t)
    return res[:limit]


def prev_terms(history) -> list[str]:
    """从最近一次用户提问里取出检索词，供指代型追问借用。

    只往回找一轮带实体的问句：「它怎么样」→「那这家公司呢」这种连续追问，
    第二句就借不到词了，再往回追反而容易串到更早的话题上。
    """
    for role, text in reversed(list(history or [])):
        if role == "u" and (text or "").strip():
            t = parse_question(text)["terms"]
            if t:
                return t
    return []


def _seed_term(title: str) -> str:
    """从文章标题里倒推一个可检索的实体词（上一轮没有实体时的兜底）。

    直接拿 `_terms()` 切标题会得到「宁夏出」这类滑窗碎片 —— 检索出来是
    宁夏所有新闻，跟上文话题毫无关系，等于把「承接上文」做成了「换话题」。

    两类标题**必须放弃抽取、宁可返回空**：
      · 泛主语开头（「我国成功发射……」）：剥掉主语只剩动词，抽出来是「我国成功」；
      · 结果性开头（「首次实现……」「连续三年增长」）：开头根本没有主体。
    返回空时调用方只带上一轮的引用条目，比硬借一个错词干净得多。
    """
    s = (_SEP.split(title or "")[0] or "").strip()
    for w in _SEED_SKIP:
        if s.startswith(w):
            s = s[len(w):]
            break
    if not s or s.startswith(_SEED_WEAK):
        return ""
    cut = len(s)
    for w in _TITLE_CUT:
        i = s.find(w)
        if i >= 2:
            cut = min(cut, i)
    s = s[:cut]
    if len(s) < 2:
        return ""
    return s[:4] if len(s) > 4 else s


def degrade_terms(terms: list[str]) -> list[list[str]]:
    """关键词 0 命中时，给出几组「更宽松的词」按顺序再试。

    中文实体常有后缀差异（「宁德时代」/「宁德新能源」），整串查不到时缩到
    前 2 字往往就命中了。这是本地查询、不调模型，多试几次不增加用户等待，
    比直接回一句「没有相关内容」有用得多。
    """
    out: list[list[str]] = []
    short = [t[:2] if len(t) >= 3 else t for t in terms]
    short = [t for t in dict.fromkeys(short) if t]
    if short and short != terms:
        out.append(short)
    if len(terms) > 1:
        longest = max(terms, key=len)
        out.append([longest])
        if len(longest) >= 3:
            out.append([longest[:2]])
    # 去重：不同降级路径可能给出同一组词，重复查一遍纯属浪费
    seen: set[tuple] = {tuple(terms)}
    res: list[list[str]] = []
    for g in out:
        k = tuple(g)
        if k not in seen:
            seen.add(k)
            res.append(g)
    return res


def clean_answer(text: str) -> str:
    """去掉模型爱写的 Markdown。240px 屏上 # ** ` 都是纯噪声。"""
    s = _URL_RE.sub("", text or "")            # 链接一律抹掉：站内链接由我们生成
    # 模型爱在句尾写 [3]「指向第 3 条」。屏幕上它不是链接，只是个碍眼的方括号，
    # 真正的引用由页面底部的「相关」清单统一给出。
    s = re.sub(r"\[\s*\d+\s*\]", "", s)
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", s)
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"[`*_#>|]", "", s)
    s = re.sub(r"(?m)^\s*[-•*]\s*", "· ", s)
    # 编号列表不要删号：240px 上「1. 2. 3.」比一串连着的句子好扫得多，
    # 但统一换成中点，免得模型用中文括号数字（「（1）」）时漏掉变成噪点。
    s = re.sub(r"(?m)^\s*\d+\s*[.、)）]\s*", "· ", s)
    s = re.sub(r"(?m)^\s*[（(]\s*\d+\s*[）)]\s*", "· ", s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def split_reply(text: str, n: int) -> tuple[str, list[int]]:
    """拆出正文与条目编号。返回 (正文, 1 基编号列表)。

    编号做三道过滤：越界丢弃（模型会数错）、去重、限 5 个。
    这是「链接一定真实」的最后一道闸 —— 通过这里之后就只剩查库了。
    """
    raw = text or ""
    refs: list[int] = []
    m = _REF_RE.search(raw)
    if m:
        for tok in re.findall(r"\d+", m.group(1)):
            i = int(tok)
            if 1 <= i <= n and i not in refs:
                refs.append(i)
        raw = (raw[:m.start()] + raw[m.end():])
    body = clean_answer(raw)
    # 编号为空时模型常留「相关：无」「相关：暂无」这类尾巴，屏上一行空标签纯属噪声
    body = re.sub(r"(?m)^\s*(?:无|没有|暂无|空)\s*$", "", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    if len(body) > ANSWER_MAX:
        body = body[:ANSWER_MAX].rstrip() + "…"
    return body, refs[:MAX_REFS]


# 两种任务用两份提示词。混用会同时坏两边：检索模式要「相关：编号」，
# 单篇模式里那行毫无意义（页面本来就在这篇上），模型却会硬凑几个编号出来。
_SYSTEM_COMMON = (
    "你在「Nokia新闻浏览站」的站内问答里工作，回答显示在 240 像素宽的功能手机屏幕上，"
    "用户翻页很贵。\n"
    "硬规则：\n"
    "1. 只用下面「可用条目」里写明的事实。没写的就不说，不确定就直说不知道，"
    "绝不用常识补全细节、绝不编造数字和表态。\n"
    "2. 只说中文。不要 Markdown、不要 # 和 **、不要链接、不要表情符号，"
    "也不要「根据条目」「综上所述」这类空话，直接讲内容。\n"
    "3. 短句，整篇控制在 200 字以内。宁可少说一条，也不要把页面撑满。\n"
    "4. 上面是**同一场对话的最近几轮**，不是背景资料：用户说「它」「这个」「那件事」时，"
    "按上文确定指的是谁；上文已经讲过的事实直接接着说，不要重新介绍一遍。"
    "用户追问「为什么」「具体呢」「然后呢」时，接着上文那个话题展开，别换话题。"
    "本条「可用条目」只用来补充新信息，与上文话题无关的条目不要硬扯进来。"
    "但条目编号只能取本轮的「可用条目」，上文出现过的编号一律作废。\n"
    "5. 用户用「为什么」「后来呢」「具体说说」这类省略主语的追问时，默认指上一条回答里"
    "最先提到的那件事，直接展开答，不要在回答里反问「你指哪一条」——"
    "在 240px 的屏幕上，反问一句就要多一次往返。\n"
    "6. 你看到的每条只是标题加一小段摘要，全文比这长。所以只能说「没有专门讲某事的报道」，"
    "不要说「这些条目都没提某某」—— 摘要里没出现，不等于全文没有。\n"
)

_SYSTEM_SEARCH = _SYSTEM_COMMON + (
    "输出格式，严格照做：\n"
    "第一行：一句话结论，直接回答问题本身，不超过 60 字。\n"
    "接着 2 到 4 条要点，每条另起一行、以「· 」开头，一条只说一件事，不超过 40 字，"
    "按重要性从高到低排。\n"
    "条目之间说法或数字不一致时，指出分歧，不要挑一个装作没看见；"
    "条目只够回答一半时，明说还缺哪一半。\n"
    "最后另起一行写「相关：」，后面跟 1 到 4 个条目编号，从最相关排起、"
    "只列上面真正用到的，用逗号分隔。\n"
    "如果条目与问题基本无关，第一行写「站内没有直接相关的内容」，不要硬答，"
    "「相关：」后面留空。\n"
)

_SYSTEM_ONE = _SYSTEM_COMMON + (
    "下面只给一篇文章，问题是针对这篇的。输出格式：\n"
    "第一行：这篇文章讲了什么，一句话，不超过 60 字。\n"
    "接着 3 到 5 条要点，每条另起一行、以「· 」开头：发生了什么、关键数字或当事方、"
    "影响或后续，按重要性排。\n"
    "最后另起一行，一句话提醒读者该注意什么，比如「细节以原文为准」「后续还有变数」。\n"
    "只有标题和摘要、正文没抓到时，就只答能确认的部分，并说明信息有限。\n"
    "这里不需要列条目编号。\n"
)


def build_prompt(question: str, rows, scope: str,
                 use_body: bool = False) -> tuple[str, str]:
    """组装 system + user。条目格式越紧凑越好：省 token 就是省等待时间。

    use_body 只在「问这条」时为真：单篇问答必须给正文，否则模型只能看到
    一句摘要，回答必然是「正文未提供」——这既没用又白花一次调用。
    列表检索模式不给正文，25 篇正文加起来会爆预算。
    """
    system = _SYSTEM_ONE if use_body else _SYSTEM_SEARCH
    lines = []
    for i, r in enumerate(rows, 1):
        title = r["title"] or ""
        text = ""
        if use_body and "body" in r.keys():
            body = (r["body"] or "").strip().replace("\n", " ")
            if len(body) >= 40:
                text = body[:2000]
        if not text:
            sm = (r["summary"] or "").strip().replace("\n", " ")
            # 很多源把标题原样抄进 summary，那样再附一遍纯属浪费 token
            if not sm.startswith(title[:12]):
                text = sm[:SUMMARY_CHARS]
        lines.append("[%d] %s（%s，%s，%s）%s" % (
            i, title[:50], r["source_name"] or "-", r["cat"] or "综合",
            time.strftime("%m-%d %H:%M", time.localtime(r["published_at"])),
            ("：" + text) if text else ""))
    user = "问题：%s\n\n可用条目（共 %d 条，%s）：\n%s" % (
        question, len(lines), scope, "\n".join(lines))
    return system, user


def _history_messages(history) -> list[dict]:
    """把 [(role, text)] 转成 Anthropic messages。**助手行里的「相关：」必须剥掉。**

    这是编号复用 bug 的唯一根治办法：上一轮的「相关：1,3」指向上一轮的候选，
    本轮候选换了内容，模型若照抄编号，服务端会用本轮的 1、3 去映射 ——
    用户点进去就是一篇毫不相干的文章，而且看起来「AI 答得挺像」。
    光靠 system 里写「编号只引用本轮」不可靠，直接让旧编号不存在更省事。
    """
    out: list[dict] = []
    for role, text in history or []:
        t = (text or "").strip()
        if not t:
            continue
        if role != "u":
            t = _REF_RE.sub("", t).strip()[:MEMORY_PER_MSG]
        else:
            t = t[:MAX_QUESTION]
        if not t:
            continue
        role2 = "user" if role == "u" else "assistant"
        # 同角色连续会让 Anthropic 接口直接 400（历史里偶有异常数据，防御一下）
        if out and out[-1]["role"] == role2:
            continue
        out.append({"role": role2, "content": [{"type": "text", "text": t}]})
    # Anthropic 协议要求 user/assistant 交替且首条为 user；历史异常时宁可丢弃
    if out and out[0]["role"] != "user":
        out.pop(0)
    return out


# 最近一次调用的 token 用量。**只在需要核算成本时读**，不参与业务逻辑。
# 接口在响应的 usage 字段里直接给出 input_tokens / output_tokens，
# 自己去数汉字估 token 必然偏差（中英混排、JSON 结构、价格表都会算错）。
LAST_USAGE: dict = {}


def call_model(cfg: dict, system: str, user: str,
               history=None, max_tokens: int | None = None,
               timeout: float | None = None,
               temperature: float | None = None,
               usage: dict | None = None) -> tuple[str | None, str | None]:
    """调用 DeepSeek 的 Anthropic 兼容接口。

    走这条协议（而不是 /chat/completions）是为了和 chat-nokia 保持一致，
    并且能显式关掉 thinking —— V4 系列不传该字段**并不等于关闭**，
    会额外返回一段推理块，白白拉长等待。

    history 是之前几轮的 (role, text)；为空时退化成单轮，与旧行为一致。
    max_tokens / timeout 由调用方覆盖：翻译一篇正文远比回答一个问题长，
    用问答的 500 token 会把译文从中间截断，而截断的译文看起来完全正常，
    只有读到结尾才发现最后一段没了。

    temperature 只在**明确传入时**才写进 payload：不传就沿用接口默认值，
    保持其余调用（翻译、分类）的行为一字不变。

    usage 传入一个 dict 时，会把本次的 token 用量填进去（并同时写进
    LAST_USAGE）。字段：input_tokens / output_tokens / cache_read / cache_write。
    这是**唯一准确**的成本口径 —— 按字符数估算，中文与英文能差 2 倍以上。
    """
    # 凭据段名历史：ask → summary → model。见 app.load_config 的迁移逻辑。
    acfg = cfg.get("model") or {}
    key = (acfg.get("api_key") or cfg.get("api_key") or "").strip()
    if not key:
        return None, "未配置 API Key，请先在电脑端填好再使用。"
    msgs = _history_messages(history)
    msgs.append({"role": "user", "content": [{"type": "text", "text": user}]})
    payload = {
        "model": acfg.get("model") or "deepseek-flash",
        "max_tokens": int(max_tokens or acfg.get("max_tokens") or 500),
        "thinking": {"type": "disabled"},
        "system": system,
        "messages": msgs,
    }
    if temperature is not None:
        payload["temperature"] = round(float(temperature), 2)
    req = urllib.request.Request(
        acfg.get("api_url") or "https://api.deepseek.com/anthropic/v1/messages",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "Accept": "application/json",
            "User-Agent": "NokiaWeb-News/1.0",
        },
    )
    opener = build_opener(cfg.get("proxy", "") or "")
    timeout = float(timeout or acfg.get("timeout") or 20)
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        hint = {
            401: "API Key 无效或已过期。",
            402: "账户余额不足。",
            429: "问得太频繁了，等一会儿再试。",
            500: "接口服务端异常。",
            503: "接口服务繁忙。",
        }.get(exc.code, "")
        return None, "接口返回 %d。%s" % (exc.code, hint) if hint else "接口返回 %d。" % exc.code
    except (socket.timeout, TimeoutError):
        return None, "等了 %d 秒还没返回，已中止。问题问短一点会快很多。" % int(timeout)
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return None, "等了 %d 秒还没返回，已中止。" % int(timeout)
        if "10061" in str(reason) or "refused" in str(reason).lower():
            return None, "连不上接口服务（本机代理没开？）。"
        return None, "网络异常：%s" % str(reason)[:60]
    except (ValueError, json.JSONDecodeError):
        return None, "接口返回的内容无法解析。"

    u = data.get("usage") or {}
    try:
        stat = {
            "input_tokens": int(u.get("input_tokens") or 0),
            "output_tokens": int(u.get("output_tokens") or 0),
            # Anthropic 协议的缓存字段；DeepSeek 兼容层有就取、没有就是 0
            "cache_read": int(u.get("cache_read_input_tokens") or 0),
            "cache_write": int(u.get("cache_creation_input_tokens") or 0),
        }
    except (TypeError, ValueError):
        stat = {"input_tokens": 0, "output_tokens": 0,
                "cache_read": 0, "cache_write": 0}
    LAST_USAGE.clear()
    LAST_USAGE.update(stat)
    if usage is not None:
        usage.update(stat)

    blocks = data.get("content") or []
    # 只取 text 块：thinking / server_tool_use 等一律丢弃
    reply = "\n".join(b.get("text", "") for b in blocks
                      if isinstance(b, dict) and b.get("type") == "text").strip()
    if not reply:
        return None, "接口返回了空内容，再问一次试试。"
    return reply, None


def days_start(days: int) -> int:
    """自然日下界：今天 00:00 往前推 days-1 天。

    用滚动 N×86400 的话，晚上 8 点选「今天」会看到昨晚 8 点的新闻。
    """
    lt = time.localtime()
    t0 = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)))
    return t0 - (max(1, days) - 1) * 86400


def scope_label(parsed: dict, days: int, total: int, scanned: int) -> str:
    """给用户看的范围说明。

    关键词检索时**不显示总命中数**：用户问「比特币价格」，主词 0 命中、
    「价格」却命中 63 条，写成「命中 63 条」会让人以为站内真有一堆比特币新闻。
    只有「范围内 N 条」是准确的，因为它来自分类+时间过滤而非关键词。
    """
    parts = []
    if parsed["cats"]:
        parts.append("/".join(parsed["cats"]))
    if parsed["terms"]:
        parts.append("关键词 " + "、".join(parsed["terms"][:3]))
    elif total:
        parts.append("范围内 %d 条" % total)
    parts.append("今天" if days == 1 else "近 %d 天" % days)
    parts.append("已扫 %d 条" % scanned)
    return " · ".join(parts)


def answer(store, cfg: dict, question: str, *, default_days: int = 7,
           aid: str = "", history=None, seed_ids=None) -> dict:
    """问答主流程。返回 dict，绝不抛异常给调用方。

    返回字段：ok / text / refs(文章行) / scope / scanned / total / err
    aid 非空时是「问这条」：候选只有该文章，不走检索。
    history 是最近几轮的 (role, text)，让模型能承接「它」「这个」之类的指代。
    seed_ids 是上一轮答案引用过的文章 id，只在追问且上一轮没有实体词时用来找回话题。
    """
    q = (question or "").strip()[:MAX_QUESTION]
    out = {"ok": False, "text": "", "refs": [], "scope": "", "scanned": 0,
           "total": 0, "err": "", "terms": []}
    if len(q) < 2:
        out["err"] = "问题太短了，再多写几个字。"
        return out

    if aid:
        row = store.get(aid)
        if not row:
            out["err"] = "这篇已被清理了，请回列表重选。"
            return out
        # 正文没抓到就别调模型：只凭一个标题，它只能回「无法说明」——
        # 既没帮上忙，又白花一次调用。
        if len(((row["body"] or "") + (row["summary"] or "")).strip()) < 40:
            out["err"] = "这篇没抓到正文，点原文看更靠谱。"
            return out
        system, user = build_prompt(q, [row], "当前文章", use_body=True)
        reply, err = call_model(cfg, system, user, history=history)
        if err:
            out["err"] = err
            return out
        body, _ = split_reply(reply, 1)
        # 不回收「相关」编号：页面本来就停在这篇上，引用自己没有任何意义
        out.update(ok=True, text=body, scope="当前文章", scanned=1, total=1)
        return out

    parsed = parse_question(q)
    # 承接上文的两类问题，都必须先借到「上文在说什么」，否则检索出来的
    # 25 条会和用户的问题毫无关系（模型再强也只能拿这些废料作答）：
    #   1. 带指代：「它股价多少」「这条呢」——词里有实体之外的东西；
    #   2. **整句没有实体**：「为什么」「后来呢」「具体说说」——套话剥完 terms 为空，
    #      这种最容易被漏掉，而不识别上下文的感觉恰恰主要来自它。
    carry = False
    if history and (not parsed["terms"] or any(w in q for w in _REFERENTIAL)):
        carry = True
        borrowed = prev_terms(history)
        if not borrowed and seed_ids:
            # 上一轮问的是「今天科技有什么」这种没有实体的问题，「它」指的是上一轮
            # 答案里排第一的那件事。从引用条目的标题取头一个词，比瞎猜强。
            titles = store.titles_of(list(seed_ids)[:3])
            first = next((titles[i] for i in seed_ids if i in titles), "")
            seed = _seed_term(first)
            borrowed = [seed] if seed else []
        if borrowed:
            merged = list(dict.fromkeys(parsed["terms"] + borrowed))
            parsed["terms"] = merged[:6]

    # 既没关键词、也没分类、也没说时间范围 —— 这不是在提问，是没说完。
    # 此时去扫全库 25 条喂给模型，它只能胡诌；不如直接要一句更具体的话。
    # （连上文也借不到实体时才算「没说清」，借到了就是正常追问。）
    if not parsed["terms"] and not parsed["cats"] and not parsed["days"]:
        out["err"] = "说说你想看哪方面的？比如「英伟达为什么跌」「今天科技有什么」。"
        return out

    days = parsed["days"] or default_days
    since = days_start(days)

    # 依次尝试由严到宽：原词 + 分类 → 原词（不带分类）→ 降级词。
    # 分类只是加分项，不能当绊脚石：实体词（华为/疫苗）常被归到相邻频道，
    # 严格按频道查会直接 0 结果。降级同理，长实体词缩成前两字往往就中了。
    attempts: list[tuple[list[str], list[str]]] = [(parsed["terms"], parsed["cats"])]
    if parsed["cats"]:
        attempts.append((parsed["terms"], []))
    for alt in degrade_terms(parsed["terms"]):
        attempts.append((alt, parsed["cats"]))
        if parsed["cats"]:
            attempts.append((alt, []))

    rows: list = []
    total = 0
    tried: set[tuple] = set()
    for ts, cs in attempts:
        key = (tuple(ts), tuple(cs))
        if key in tried:
            continue
        tried.add(key)
        rows, total = store.candidates(terms=ts, cats=cs, since=since,
                                       limit=MAX_CANDIDATES)
        if rows:
            break

    # 承接上文的追问，把上一轮引用过的那几篇直接补回候选。
    # 只靠从标题抽一个词去检索，常常只剩 1 条命中 —— 模型能说的比上一轮还少，
    # 那就不叫「接着聊」了。补回原条目，它才有料回答「为什么」「后来呢」。
    if carry and seed_ids:
        seen = {r["id"] for r in rows}
        extra = [r for r in store.by_ids(list(seed_ids)) if r["id"] not in seen]
        if extra:
            rows = (extra + rows)[:MAX_CANDIDATES]
            total = max(total, len(rows))

    scope = scope_label(parsed, days, total, len(rows))
    out.update(scope=scope, scanned=len(rows), total=total, terms=parsed["terms"])

    if not rows:
        # 不调模型：没素材让它答，它只会编
        hint = "站内没有找到相关内容。"
        if parsed["terms"]:
            hint += "换个说法，或试试更短的词。"
        else:
            hint += "试试带上类别，比如「今天的财经新闻」。"
        out["text"] = hint
        out["ok"] = True
        return out

    system, user = build_prompt(q, rows, scope)
    reply, err = call_model(cfg, system, user, history=history)
    if err:
        out["err"] = err
        return out

    body, refs = split_reply(reply, len(rows))
    out["text"] = body
    out["refs"] = [rows[i - 1] for i in refs]
    out["ok"] = True
    return out
