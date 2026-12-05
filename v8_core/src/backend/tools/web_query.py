"""搜索词抽取（克隆 ire_agi_v7._extract_search_query 并补强）。

V7 原逻辑：
  1) 定位搜索动词（取最后出现的动词）→ 截取其后的内容；
  2) 去尾部请求语（总结/汇总/发给我/告诉我/列出来 等）；
  3) 去时间修饰词（最新/最近/今天/昨天/本周/今年/具体日期 等）。

V8 补强（覆盖 V7 未处理干净的口语延续问句，避免脏词污染搜索）：
  - 去句首疑问延续语（还有没有/还有啥/还有哪些/有没有）；
  - 去“做个总结 / 帮我整理”等 动作+请求语 残留；
  - 去动词切片后开头的残余疑问短语（有什么/有哪些/啥/哪些）；
  - 清理半角/全角标点与语气词。

使用方：backend/core/cognitive.py（_try_web_direct）与 backend/tools/web.py（WebSearchTool）。
纯标准库实现，不依赖 requests/bs4。
"""

from __future__ import annotations

import re
__all__ = ["set_semantic_extract_hook", "is_pure_search_trigger", "extract_search_query"]

# P9 LLM 语义抽取 hook（由 backend/core/cognitive.CognitiveCore 在 __init__ 注入）。
# web_query 保持纯标准库实现：hook 未注册 / 调用失败 / 返回空时，
# extract_search_query 自动回退原正则清洗链路（接口零回归）。
_semantic_extract_hook = None


def set_semantic_extract_hook(fn):
    """注入/清除 LLM 语义抽取 hook：fn(_user_text) -> str | None。

    返回非空字符串即作为最终抽取结果；返回 None / 抛异常 / 未注册时，
    extract_search_query 全部回退内建正则逻辑。
    """
    global _semantic_extract_hook
    _semantic_extract_hook = fn

# 搜索动词列表（与 V7 一致；长度降序优先长匹配）
_SEARCH_VERBS = [
    "搜索一下", "查找一下", "查询一下", "搜一搜", "查一查",
    "搜一下", "查一下", "找一下", "搜索", "查找", "查询", "查看",
    "检索", "搜", "查", "找",
]

# ---------------------------------------------------------------------------
# 纯搜索触发词判定（2026-09-15 修复：触发词被当作搜索词透传）
# ---------------------------------------------------------------------------
# 用户输入只有"搜索动作"、没有任何检索目标时（"帮我搜""搜索一下""查一下"），
# 抽取函数不得回退为原文——旧行为把触发词本身喂给搜索引擎，Bing 判为词典/字词
# 查询并返回 10/10 词典结果、被防跑题过滤，最终误报"联网搜索暂时不可用（搜索词：帮我搜）"。
_PURE_TRIGGER_FILLERS = (
    "麻烦", "烦请", "请", "帮忙", "帮我", "给我", "替我", "你能", "你可以", "你",
    "我要", "我想", "去", "来", "再", "顺便", "现在", "一下", "一搜", "一查",
    "看看", "看", "吧", "呗", "呀", "啊", "呢", "哦", "的", "个", "好", "么", "下",
    # 多轮延续类裸指令（"帮我搜 继续"这类输入同样不含检索目标，命中即引导）
    "继续", "接着", "然后", "开始", "再来", "继续吧", "还有", "别的",
)


def is_pure_search_trigger(text: str) -> bool:
    """判定文本是否「只有搜索动作、没有检索目标」（如"帮我搜""搜索一下"）。

    判定口径（保守，宁可放过不可误伤）：① 必须含搜索动词；② 把搜索动词与
    礼貌/语气填充词全部剔除后仍无任何残留，才视为纯触发词。
    含具体名词/术语（"帮我搜 AGI 最新进展"）一律返回 False，行为零回归。
    """
    s = re.sub(r"[\s，,。.!！?？;；:：、·\"'“”‘’（）()\[\]【】]+", "", str(text or ""))
    if not s:
        return True
    if not any(v in s for v in _SEARCH_VERBS):
        return False
    rest = s
    for tok in sorted(list(_SEARCH_VERBS) + list(_PURE_TRIGGER_FILLERS),
                      key=len, reverse=True):
        rest = rest.replace(tok, "")
    return not rest

# 句首疑问延续语（V8 补强：多轮追问“还有没有最新agi新闻”）
_LEAD_ASK_RE = re.compile(
    r"^(还有没有|还有啥|还有哪些|还有吗|有没有|还有|再帮我|帮我再|还帮我)\s*"
)

# 尾部请求语（克隆 V7 tail_patterns）
_TAIL_REQUEST_RE = re.compile(
    r"(总结|汇总|整理|归纳|概括|概述|摘要|清单|列表)"
    r"\s*(好)?\s*(发给我|给我|告诉我|写出来|输出|列出来|一下)?\s*[，,。.]?\s*$"
)
_TAIL_VERB_REQUEST_RE = re.compile(
    r"\s*(做个|做一下|写个|写一下|列个|列一下|整理个|整理一下|来一份|来一个|帮个)"
    r"\s*(总结|汇总|归纳|概括|概述|摘要|整理|清单|列表)?\s*[，,。.]?\s*$"
)
_TAIL_GIVE_RE = re.compile(
    r"\s*(发给我|给我|帮我|告诉我|写出来|输出|列出来|总结一下|总结好|汇总一下|整理一下)\s*[，,。.]?\s*$"
)
_TAIL_PARTICLE_RE = re.compile(r"\s*(一下|吧|吗|呢|啊|哦|然后|接着|并且|好|好了)\s*$")

# 时间/修饰词（克隆 V7 time_keywords，补充“今日/昨日/明日”）
# 拆成两组：
#  - _TREND_WORD_PATTERNS：时效意图词（最新/最近/近期），仅在“非时效查询”时删除；
#    时效查询（新闻/进展/动态…）里它们就是检索意图本身，必须保留。
#  - _DATE_PATTERNS：日期类（今天/昨天/YYYY年M月/M月D日/纯X月），一律删除。
#    特别地，必须覆盖“纯 X月”（如“9月”）——Bing 中文分词会把日期残留的
#    数字“9”当独立强词，返回 9 Air/一加9/数字9/CCTV-9 等整页跑题结果（2026-09
#    真网回归实测：“9月人工智能领域的最新进展 2026”返回 5/6 条与数字 9 相关）。
_TREND_WORD_PATTERNS = [
    r"(最新|最近|近期|近期内)\s*(的)?",
]
_DATE_PATTERNS = [
    r"(今天|今日|明天|明日|昨天|昨日|前天|本周|本月|今年|去年|明年)\s*(的)?",
    r"(\d{4})\s*年\s*\d{1,2}\s*月(\s*\d{1,2}\s*[日号]?)?\s*(的)?",
    r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]?\s*(的)?",
    r"\d{1,2}\s*月\s*(的)?",
]

# P2 修复：时效意图提示词。查询命中这些词时视为“时效检索”，保留
# “最新/最近/近期”与年份限定不删除（见步骤 4 的使用处）。
_TREND_HINT_RE = re.compile(
    r"(新闻|要闻|资讯|快讯|热点|热搜|进展|动态|消息|发布|更新|公告|前沿|"
    r"趋势|排行榜|榜单|最新情况|最新动态)",
    re.IGNORECASE,
)

# 动词切片后开头的残余疑问短语
_LEAD_QUESTION_RE = re.compile(
    r"^(有什么|有哪些|有啥|哪些|什么|怎么样|如何|怎么|请问|想问下|想问一下|帮我看看|帮我查查)\s*"
)
# 宽泛范围词（领域/方面/行业/方向 等）：必须删除——Bing 中文分词会把
# “人工智能领域”切成“人工|智能领域”并整体命中“人工”字词类/概念页，
# 返回整页“人工(汉语词汇)_百度百科”类跑题结果（2026-09 真网回归实测：
# “人工智能领域的最新进展/人工智能 领域 最新进展/人工智能领域最新动态”
# 三种写法 Bing 全部返回 10/10 词典类；“人工智能最新进展”删词后 10/10
# 正常命中 AI 资讯）。仅当其后或主题词侧还有实质内容时影响 Bing 分词，
# 故统一删除，保留主题词+时效词（语义损失可忽略）。
_FIELD_WORD_RE = re.compile(
    r"(领域|方面|范畴|板块|方向)\s*(的|最新|最近|进展|动态|消息|新闻|资讯|发展)?\s*"
)

# 中置疑问插入语（“AI最近有什么新闻”→“AI新闻”）
_MID_QUESTION_RE = re.compile(r"(有什么|有哪些|有啥|是什么|咋样|怎么样|如何|哪些|什么)\s*")
# 中置动作残留（“苹果发布了什么新品”→“苹果 新品”）
_MID_ACTION_RE = re.compile(r"\s*(发布了|推出了|上架了|官宣了)\s*")

_STRIP_CHARS = " \t，,。.!?！？?!;；、:：·\"'“”‘’"

# 4 位年份（可带“年”字）。Bing 对“2026年人工智能最新发展趋势”这类
# 以年份开头的无空格中文整句，会优先命中“2026 年”的日历/节假日/世界杯意图，
# 返回完全跑题的年份榜；实测把年份挪到句尾（如“人工智能最新发展趋势 2026”）
# 后 Bing 才按真实话题返回结果。V7 通过 time_keywords 直接删除常见年份词
# 规避此坑；V8 改为“年份挪尾”保留语义且不丢年份限定。
_YEAR_FULL_RE = re.compile(r"(\d{4})\s*年")


def _year_to_tail(q: str) -> str:
    """把查询中首个 4 位年份从原位移到句尾（去掉“年”字，保留年份语义）。

    仅当年份之外还有实质话题词时移动；纯年份查询原样返回。
    “2026年人工智能最新发展趋势” → “人工智能最新发展趋势 2026”
    若年份后紧跟“M月(M日)?”日期残留一并删除，只挪年份到句尾——
    残留“9月”会让 Bing 把数字 9 当独立强词返回跑题结果（2026-09 实测）。
    """
    if not q:
        return q
    m = _YEAR_FULL_RE.search(q)
    if not m:
        return q
    year = m.group(1)
    rest = (q[: m.start()] + q[m.end():]).strip(_STRIP_CHARS).strip()
    rest = re.sub(
        r"^\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号]?)?\s*(?:的)?",
        "",
        rest,
    ).strip(_STRIP_CHARS).strip()
    if not rest:
        return q
    return (rest + " " + year).strip(_STRIP_CHARS).strip()


def extract_search_query(user_text: str) -> str:
    """从用户原始输入中提取纯净搜索词（克隆 V7 并补强）。

    P3-3 加固：非字符串输入（None/数字/列表等）先归一为字符串，
    拒绝在入口抛 TypeError 中断搜索链（上层调用不做类型假设）。
    """
    if not isinstance(user_text, str):
        user_text = str(user_text or "")
    q = user_text.strip()
    if not q:
        return ""

    # P0 修复（2026-09-15）：纯触发词直接返回空串，由上层引导用户补充检索目标。
    # 旧行为会在下方末段回退为原文，把"帮我搜/搜索一下"当搜索词透传，最终误报
    # "联网搜索暂时不可用（搜索词：帮我搜）"。含具体目标的输入不受影响。
    if is_pure_search_trigger(q):
        return ""

    # A3 修复（2026-10-10）：本地对象词拦截（与 cognitive 抽词 hook 同源双保险）——
    # 读取/总结/搜索日志、技能库、记忆、知识库、本地文档等属本地任务，绝不压词
    # 送联网，返回空串由上层引导本地路径，避免被 web 直通抢占。
    if re.search(r"(日志|log|技能库|技能|记忆|知识库|本地|本地文档|evolution)", q, re.IGNORECASE):
        return ""

    # P9 语义抽取优先：认知层经 set_semantic_extract_hook 注入 LLM 抽取器，
    # 返回非空即采用；否则回退下方 V7 正则清洗链路（零回归）。
    _hook = _semantic_extract_hook
    if _hook is not None:
        try:
            _sem = _hook(user_text)
            if isinstance(_sem, str) and _sem.strip():
                return _sem.strip()
        except Exception:  # noqa: BLE001
            pass

    # 1) 句首疑问延续语
    q = _LEAD_ASK_RE.sub("", q).strip()

    # 1.5) 剥离“【测试…】”式前置标签：标签内常含“搜索/查/找”等动词，
    #      不剥掉会让动词切片命中的是标签词而非用户真正的搜索指令。
    q = re.sub(r"^[【\[(（][^】\]）)]{0,30}[】\]）)]\s*", "", q).strip()

    # 1.6) 资讯头前缀剥离：“最新消息：X”“热榜：X”“今日热搜 X”等资讯标题头，
    #      不剥掉会被当成检索主体的一部分（实测“最新消息：OpenAI 发布了什么新产品”
    #      会带出“消息：”前缀，Bing 命中率下降）。仅当分隔符后还有 ≥2 字内容时剥离。
    _head_m = re.match(r"^(?:最新消息|热点消息|今日热点|今日头条|热榜|热搜|今日热搜|头条)[:：、\s]+(.{2,})$", q)
    if _head_m:
        q = _head_m.group(1).strip()

    # 2) 引号内主词优先（用户显式声明的检索词，最高保真）：在整句层面先检测。
    #    典型话术：“请用 web_search 搜索“OpenAI Codex 团队 Eric Provencher GPT-6”。
    #    如果搜索结果中有该技术博客，请直接抓取第三段……”——若先做动词切片，
    #    切片点落在后半句“如果搜索结果中…”的“搜索”，会把引号内核心词整段切丢，
    #    搜出“结果/词典释义”等完全跑题内容（2026-09 真网回归实测）。因此必须
    #    优先整句取引号；命中后直接返回引号内原样文本，跳过时间词/疑问短语清洗，
    #    避免“最新/2026年”等用户显式指定词被误删。
    _quote_m = re.search(r"[“\"『「]([^”\"』」]{1,80})[”\"』」]", q)
    if _quote_m:
        inner = _quote_m.group(1).strip()
        if len(inner) >= 2:
            # 仍须做年份挪尾：否则“2026年人工智能最新发展趋势”整串喂给 Bing，
            # Bing 会误判为“2026 年”日历/世界杯意图返回跑题结果（实测确认）。
            return _year_to_tail(inner)

    # 3) V7 动词切片：取“首个搜索动词”之后的内容（V7 原逻辑用 find 取首次出现）。
    #    注意不能用 rfind 取最后一次出现：句尾“如果搜索结果中/搜索出来的/搜到的”
    #    等“结果提及”会抢走切片点，把真正的检索目标丢在切片之前，导致答非所问
    #    （如“请搜索“X”。如果搜索结果中有该技术博客…”被切成“结果中有该技术博客…”）。
    #    前置标签已在 1.5 剥离，find 命中“【测试7：搜索与抓取】”类残留的风险可控；
    #    若仍残留，切片后以“】”等闭合符开头，下面会二次向前寻找更早动词。
    # 收集全部动词命中位置，取“首个非标签内”的动词（对齐 V7 find 语义，
    # 但跳过【…】式标签内的命中，避免切片残留“】”前缀）。
    hits = []
    for verb in sorted(_SEARCH_VERBS, key=len, reverse=True):
        start = 0
        while True:
            idx = q.find(verb, start)
            if idx < 0:
                break
            hits.append((idx, idx + len(verb)))
            start = idx + 1
    best_idx, best_len = -1, 0
    for idx, end in sorted(hits, key=lambda p: (p[0], -p[1])):
        cut = q[end:].strip()
        if re.match(r"^[】」』)\]）]", cut):
            continue  # 命中在“【测试…：搜索…】”标签内，跳过继续找更早动词
        best_idx, best_len = idx, end - idx
        break
    if best_idx >= 0:
        q = q[best_idx + best_len:].strip()
        for verb in sorted(_SEARCH_VERBS, key=len, reverse=True):
            if q.startswith(verb):
                q = q[len(verb):].strip()
                break
        q = re.sub(r"^(的|一下|一下的|下|个|看看)\s*", "", q).strip()
        # 动作编排尾巴截断：动词切片后若残留“，并抓取/然后总结/请直接发给我”等
        # 后续任务编排，只保留首个逗号前的检索核心（V8 补强，防整句后半段污染搜索词）
        q = re.split(
            r"[，,]\s*(?:并|然后|接着|再|请|帮我|再帮我|帮我用|用)\s*"
            r"(?:抓取|读取|打开|访问|总结|汇总|概括|翻译|转成|下载|保存|告诉|发给|写|列出|回复)",
            q,
        )[0].strip()

    # 4) 去尾部请求语
    q = _TAIL_REQUEST_RE.sub("", q).strip()
    q = _TAIL_VERB_REQUEST_RE.sub("", q).strip()
    q = _TAIL_GIVE_RE.sub("", q).strip()
    q = _TAIL_PARTICLE_RE.sub("", q).strip()

    # 4) 去时间/修饰词
    #    日期类（今天/昨天/YYYY年M月/X月/纯X月）一律删除：残留日期数字会让
    #    Bing 把“9”等数字当独立强词返回跑题结果（9 Air/一加9/数字9）。
    #    时效意图词（最新/最近/近期）仅当“非时效查询”时删除——时效查询
    #    （新闻/进展/动态…）里它们是检索意图本身，需保留（见 P2 修复）。
    for pat in _DATE_PATTERNS:
        q = re.sub(pat, "", q, flags=re.IGNORECASE).strip()
    # 4.1) 去宽泛范围词（领域/方面/方向…）：Bing 会把“人工智能领域”切成
    #     “人工”字词类返回整页词典结果，删除后保留主题词+时效词（见 _FIELD_WORD_RE）
    q = _FIELD_WORD_RE.sub("", q).strip(_STRIP_CHARS).strip()
    # 4.1.1) 范围词删除后，残留的介词“在/于”紧贴拉丁词前（“苹果在AI进展”）
    #        会让 Bing 把“在”当独立词；仅当后随拉丁/数字时删除，避免误伤
    #        “现在/存在”等词内“在”。
    if re.search(r"[A-Za-z0-9]", q):
        q = re.sub(r"[在於于]\s*(?=[A-Za-z0-9])", "", q).strip(_STRIP_CHARS).strip()
    if not _TREND_HINT_RE.search(q):
        # 非时效查询：最新/最近/近期 一律删除（V7 time_keywords 语义）
        for pat in _TREND_WORD_PATTERNS:
            q = re.sub(pat, "", q, flags=re.IGNORECASE).strip()
    else:
        # 时效查询：保留“最新/最近/近期”（它是 Bing 中文分词“人工智能+最新进展”
        # 的润滑剂——删掉后“人工智能进展”反而被切成“人工”返回整页词典，实测）。
        # 但若紧跟拉丁/数字词（“最近的AI 新闻”“最新AI新闻”），Bing 会把
        # “最近/最新”切为“最近(汉语词语)/最新”词条或泛化到今日热榜，须删除。
        q = re.sub(
            r"(最新|最近|近期|近期内)\s*(的)?\s*(?=[A-Za-z0-9])",
            "",
            q,
            flags=re.IGNORECASE,
        ).strip()

    # 5) 去动词切片后开头的残余疑问短语/中置疑问插入语
    if best_idx >= 0:
        q = _LEAD_QUESTION_RE.sub("", q).strip()
        q = _MID_QUESTION_RE.sub("", q).strip()
        q = _MID_ACTION_RE.sub(" ", q).strip()

    # 6) 收尾：压缩空白 + 去头尾标点/语气词
    q = re.sub(r"\s+", " ", q).strip(_STRIP_CHARS)
    q = re.sub(r"^(的|了|吗|呢|啊|哦|吧)+", "", q)
    q = q.strip(_STRIP_CHARS)

    # 7) Bing 分词友好：拉丁/数字话题与“新闻”类词之间补空格
    #    （“AGI新闻”在 Bing 中会被视为一个整词导致命中概念页；“AGI 新闻”才命中资讯；
    #      “AI大模型新闻”→话题含拉丁词时同样在“新闻”前分隔）
    if re.search(r"[A-Za-z0-9]", q):
        q = re.sub(r"(?<=[A-Za-z0-9])(新闻|要闻|资讯|快讯|热点)", r" \1", q)
        q = re.sub(r"(?<=[\u4e00-\u9fa5])(新闻|要闻|资讯|快讯|热点)$", r" \1", q)

    # 8) 年份挪尾（对齐 V7 删除年份规避 Bing 年份意图误判，保留语义放句尾）
    q = _year_to_tail(q)

    if q and len(q) >= 2:
        return q
    raw = (user_text or "").strip()
    # 清洗后无有效词：原文若只是纯触发词，返回空串交由上层引导（2026-09-15 新增）；
    # 其余情况保持旧行为（回退原文），兼容既有调用方（WebSearchTool 等）。
    return "" if is_pure_search_trigger(raw) else raw
