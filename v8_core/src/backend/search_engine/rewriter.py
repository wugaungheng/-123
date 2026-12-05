"""搜索子系统——查询改写与多轮精化。

- intent 分类（时效/学术/代码/新闻/百科/通用）；
- 子查询生成（1-3 个并行）：清洗检索动词 -> 精炼原始意图 -> 核心词 -> 中英双语
  （对命中内置常见词表的中文查询补英文子查询；英文查询保持原样并生成核心词变体）；
- 多轮精化（最多 2 轮）：首轮融合交叉命中不足时，依据 top 结果提炼二次查询。
"""

from __future__ import annotations

import re
__all__ = ["classify_intent", "build_sub_queries", "refine_queries"]

try:  # 复用主链检索词抽取（动词切片/年份挪尾/时效词保留），失败则用内置轻量清洗
    from ..tools.web_query import extract_search_query as _extract_search_query
except Exception:  # noqa: BLE001
    _extract_search_query = None

# 中英双语常用词映射（技术/通用热词；仅用于补英文子查询，故意保守不追求全面）
_COMMON_TERMS = {
    "人工智能": "artificial intelligence", "机器学习": "machine learning",
    "深度学习": "deep learning", "大语言模型": "large language model",
    "编程": "programming", "算法": "algorithm", "算法题": "algorithm",
    "代码": "code", "开源": "open source", "论文": "paper",
    "新闻": "news", "天气": "weather", "股票": "stock",
    "数据库": "database", "云计算": "cloud computing", "区块链": "blockchain",
    "加密货币": "cryptocurrency", "网络安全": "cybersecurity",
    "操作系统": "operating system", "浏览器": "browser",
}

# 检索动词/请求语气词（清洗用）
_VERB_RE = re.compile(
    r"^(请|帮我|麻烦|给(我)?|想知道|请问|搜(索|一下)?|查(一?下|询)?|查找|找(一?下)?|"
    r"介绍一下|说说|解释(一下)?|分析(一下)?|列举|汇总|看看|询问)\s*", re.IGNORECASE)
_TAIL_RE = re.compile(r"\s*(是什么|有哪些|怎么样|如何|怎么|吗|呢|怎么样|如何做|是什么意思)\s*$")

# 时效词（意图=时效/新闻）
_TIME_WORDS = ("最新", "今天", "昨天", "本周", "本月", "年份", "行情", "走势",
               "时事", "快讯", "盘面", "股价", "赛事", "天气")
# 代码意图词
_CODE_WORDS = ("python", "javascript", "java", "c++", "c#", "代码", "编程",
               "语法", "api", "函数", "库", "框架", "依赖", "安装", "报错", "bug")

_INTENT_HINT = {
    "academic": ("论文", "research", "文献", "arxiv", "期刊", "doi", "综述"),
    "news": _TIME_WORDS,
    "code": _CODE_WORDS,
    "wiki": ("定义", "百科", "是什么", "历史", "概念", "维基"),
}


def classify_intent(query: str) -> str:
    q = (query or "").lower()
    for intent, hints in _INTENT_HINT.items():
        if any(h in q for h in hints):
            return intent
    return "general"


def _clean_query(query: str) -> str:
    q = (query or "").strip()
    if not q:
        return ""
    if _extract_search_query is not None:
        try:
            ext = _extract_search_query(q)
            stripped_src = re.sub(r"\s+", " ", q).strip()
            if ext and (ext.strip() and ext.strip().lower() not in ("搜索", "查询", "search", "query")):
                # 保护：原句以大写英文缩写（RAG/LLM/API…）开头且 extract 结果明显
                # 短于原句时，说明“检索/查询”类动词可能命中了技术名词本身而被误切
                # （实测 "RAG 检索增强生成" -> "增强生成"）。此时回退原句轻清洗，
                # 保住完整检索核心。
                ext_s = ext.strip()
                if re.match(r"^[A-Z]{2,}\b", stripped_src) and len(ext_s) <= len(stripped_src) / 2:
                    q = stripped_src
                else:
                    q = ext_s
        except Exception:  # noqa: BLE001
            q = q
    q = _VERB_RE.sub("", q)
    q = _TAIL_RE.sub("", q)
    q = re.sub(r"\s+", " ", q).strip().strip("？?。，,！!；;：:")
    return q


def _core_tokens(query: str) -> str:
    """去修饰后的核心关键词（取名词性/实义词，去停用词与修饰副词）。"""
    stop = {"的", "了", "吗", "呢", "和", "与", "或", "是", "有", "在", "对",
            "里", "中", "及", "以及", "并", "而", "也", "就", "这", "那",
            "什么", "哪些", "怎么", "如何", "一个", "一些", "请", "帮"}
    toks = [t for t in re.split(r"[\s,，。、/\-_]", query) if t.strip() and t.strip() not in stop]
    return " ".join(toks[:8])


def build_sub_queries(query: str) -> list[str]:
    """生成 1-3 个并行子查询（主链只要 1 个时取第一个）。"""
    cleaned = _clean_query(query)
    if not cleaned:
        cleaned = query.strip()
    subs: list[str] = [cleaned]
    # 中英双语：中文查询若命中常见词表 -> 补英文子查询
    eng_parts = [_COMMON_TERMS[t] for t in _COMMON_TERMS if t in cleaned]
    if eng_parts and not re.search(r"[a-zA-Z]{3,}", cleaned):
        subs.append(" ".join(sorted(set(eng_parts), key=len, reverse=True)))
    # 核心词变体（与主查询差异足够大才追加）
    core = _core_tokens(cleaned)
    if core and core not in subs and len(subs) < 3:
        subs.append(core)
    # 英文查询：追加去引号精确版本
    if re.search(r"[a-zA-Z]{4}", cleaned) and cleaned not in subs and len(subs) < 3:
        subs.append(cleaned)
    # 去重保序
    seen, out = set(), []
    for s in subs:
        key = s.strip().lower()
        if key and key not in seen:
            seen.add(key)
            out.append(s.strip())
    return out[:3]


def refine_queries(query: str, first_meta: dict, round_no: int) -> list[str] | None:
    """多轮精化：交叉命中普遍 < 2 且轮次 < max_rounds 时，依据 top 结果提炼二次查询。

    first_meta: orchestrator 首轮返回的元信息（含 results 与交叉命中统计）。
    返回新的子查询列表，否则 None（无需精化）。
    """
    max_rounds = int(first_meta.get("max_rounds", 2) or 0)
    if round_no >= max_rounds:
        return None
    cross = first_meta.get("cross_hits_stats") or {}
    vals = [v for v in cross.values() if isinstance(v, (int, float))]
    enough = bool(vals) and max(vals) >= 2
    if enough:
        return None
    # 依据 top1 标题/摘要提炼二次查询
    results = first_meta.get("results") or []
    if not results:
        return None
    top_snip = (results[0].get("title", "") + " " + results[0].get("snippet", "")).strip()
    if not top_snip:
        return None
    refined = _clean_query(top_snip)
    if not refined or refined.lower() in (query.lower(),):
        return None
    return [refined]
