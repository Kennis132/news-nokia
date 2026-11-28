"""用模型给新闻补分类：**只发标题，绝不发正文**。

为什么只发标题
--------------
1. **成本**：一批 20 条标题约 400 字，一次调用约 100 token 输出。整篇正文动辄
   3000 字，同样的钱只能判 2~3 条，差一个数量级。
2. **足够**：新闻分类的判别信息几乎全在标题里 ——「江南大学回应大学英语改为选修」
   不需要读正文就知道不属于数码。正文里反而充满「AI」「芯片」这类会干扰判断的词。
3. **速度**：标题批次一次往返 1~2 秒；正文批次要几秒，且必须做截断，
   截断后又出现「后半段信息没看到」的不确定性。

只处理「盲区」
--------------
`cat_src='rule'`（关键词命中）的不送 —— 那批多数已经对了。
只送 `source`（规则没命中，退回源分类）与 `none`（连源分类都没有）。
实测这类约占 44%，其中相当一部分是被源分类带偏的
（IT之家 → 数码，于是「大学英语改选修」也成了数码）。

失败怎么处理
------------
任何一条输出不可信就整条丢弃，保留原判 —— 分类错比不分类更糟。
调用失败不写库、不加计数，下一轮会再试。
"""

from __future__ import annotations

import re

import ask
import classify

# 一次送多少条。20 条标题约 400 字，模型一次答 20 行毫无压力；
# 再大就会遇到「答到一半开始偷懒，后面几条直接抄前面的类别」。
BATCH = 20
MAX_TITLE = 60          # 单条标题截断长度（够判别，且防超长标题撑爆 prompt）
MAX_TOKENS = 320        # 20 行「序号 类别」，每行约 10 token，留一倍余量
TIMEOUT = 20.0

_SYSTEM = (
    "你是新闻分类器。用户给一批编号标题，你给每条选一个类别。\n"
    "可选类别只有这些：%s。\n"
    "规则：\n"
    "1. 只输出「编号 类别」，一行一条，顺序与输入一致，不要编号以外的解释。\n"
    "2. 类别词必须与上面列表逐字一致，不要自创、不要加括号注释。\n"
    "3. 判断依据是标题本身；拿不准时选最贴近的主话题，不要一律选综合。\n"
    "4. 不要输出标题原文，不要空行，不要任何前缀或总结。"
) % "、".join(classify.ALL_CATEGORIES)

# 允许模型写得随意些：`3 财经`、`3. 财经`、`3、财经`、`3：财经` 都认
_LINE = re.compile(r"^\s*(\d{1,3})\s*[.、:：)）]?\s*(\S.*?)\s*$")


def build_prompt(rows) -> str:
    """拼一批标题。编号从 1 开始，与输出行号对齐。

    标题里的换行一律压掉：一条标题含换行会把「一行一条」的输出格式带偏，
    模型会以为那是两条。
    """
    lines = []
    for i, r in enumerate(rows, 1):
        t = " ".join((r["title"] or "").split())[:MAX_TITLE]
        lines.append("%d %s" % (i, t))
    return "\n".join(lines)


def _match_cat(text: str, valid: set[str]) -> str:
    """把模型写的类别词对到合法类别上。对不上就返回空（宁可不要，不能写错）。

    模型很爱加后缀或括注：「社会类」「财经（金融）」「国际 - 外交」「科技类新闻」。
    做法是逐级放宽：精确 → 去掉括注/后缀词 → 唯一前缀匹配。

    前缀匹配必须**唯一**才认：若「科技数码」同时以「科技」和「数码」开头就是歧义，
    这种情况直接放弃，保留原判 —— 分类写错比不写更糟。
    """
    t = (text or "").strip().strip("《》\"“”'").strip()
    if not t:
        return ""
    if t in valid:
        return t
    # 去掉括注与尾缀
    t = re.split(r"[（(\[]", t, 1)[0].strip()
    for suffix in ("类新闻", "类资讯", "类", "相关", "方面", "新闻", "频道"):
        if t.endswith(suffix) and t[: -len(suffix)] in valid:
            t = t[: -len(suffix)]
            break
    if t in valid:
        return t
    # 唯一前缀匹配
    hits = [c for c in valid if len(c) >= 2 and (t.startswith(c) or c.startswith(t))]
    return hits[0] if len(hits) == 1 else ""


def parse_reply(text: str, n: int) -> dict[int, str]:
    """把模型输出解析成 {序号: 类别}。

    严格校验，宁可少要几条，也不能写错类别：
    - 行号必须落在 1..n
    - 类别必须能对上 ALL_CATEGORIES（允许「社会类」这类写法，见 _match_cat）
    - 同一条重复出现时以第一次为准（模型偶尔会答两遍）
    """
    valid = set(classify.ALL_CATEGORIES)
    out: dict[int, str] = {}
    for raw in (text or "").splitlines():
        m = _LINE.match(raw)
        if not m:
            continue
        idx, cat = int(m.group(1)), _match_cat(m.group(2), valid)
        if not cat or not (1 <= idx <= n) or idx in out:
            continue
        out[idx] = cat
    return out


def classify_batch(cfg: dict, rows) -> tuple[dict[str, str], str, int]:
    """给一批文章分类。返回 ({文章id: 类别}, 错误, 实际调用次数)。

    调用次数用于计费统计：只有真正发出请求才算一次，本地校验失败不算。
    """
    ccfg = cfg.get("ai_classify") or {}
    if not rows:
        return {}, "", 0
    if not ccfg.get("enabled", True):
        return {}, "AI 分类未启用", 0
    acfg = cfg.get("summary") or {}
    if not (acfg.get("api_key") or cfg.get("api_key") or "").strip():
        return {}, "未配置 API Key", 0

    user = build_prompt(rows)
    reply, err = ask.call_model(cfg, _SYSTEM, user,
                               max_tokens=int(ccfg.get("max_tokens") or MAX_TOKENS),
                               timeout=float(ccfg.get("timeout") or TIMEOUT))
    if err:
        return {}, err, 1
    got = parse_reply(reply or "", len(rows))
    if not got:
        return {}, "模型输出无法解析", 1
    out = {}
    changed = 0
    for idx, cat in got.items():
        row = rows[idx - 1]
        out[row["id"]] = cat
        if cat != (row["cat"] or ""):
            changed += 1
    return out, ("" if out else "模型输出无法解析"), 1
