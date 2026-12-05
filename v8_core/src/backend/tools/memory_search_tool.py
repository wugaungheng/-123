# -*- coding: utf-8 -*-
"""
P0-1 记忆召回断裂修复 —— 真实「记忆检索」工具 memory_search_v2。

背景：
- risk_guard / approval_gate 低危准入集合里长期存在占位名 memory_search，
  但 ToolRegistry 从未注册对应真实 BaseTool 实现；模型按提示调用
  memory_search 只会命中「未知工具」，表现为「记忆写入成功但读回失败」。
- 本工具遵循项目 search_*_v2 命名约定（search_multi_v2 / search_news_v2 /
  search_deep_v2），新增真实实现 memory_search_v2，与占位名 memory_search
  区分开，注册后模型可正确触发并回读记忆。

数据源（与既有认知一致）：
1. backend/evolution/knowledge_facts.json —— 知识事实库（KnowledgeSelfRepairTool
   同源同文件，结构 {"facts": {fid: {claim, confidence, added_at, status, category}}}）；
2. memory/ire_agi_memory.json —— 对话记忆（{"history": [...]} 主题索引摘要）。

安全：纯只读、不写盘、不外发、零权限面，已按只读低危归入 risk_guard /
approval_gate 低危准入集合。
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

from .registry import BaseTool
__all__ = ["install_agentic_executor", "agentic_active", "agentic_criteria", "agentic_status", "MemorySearchToolV2"]

_FACTS_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "evolution", "knowledge_facts.json")
_MEMORY_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "memory", "ire_agi_memory.json")
# 2026-10-11 记忆召回断链修复（MEMFIX1）：接入知识图谱库 memory/knowledge_graph.db。
# 根因：写入侧（knowledge_graph.add_memory / P0-2.2）把记忆写入 knowledge_graph.db
#       （memory_entries 表），而本工具只检索 knowledge_facts.json 与
#       ire_agi_memory.json（后者常为空壳），导致"写进去的记忆读不回来"——
#       GUI 闭环裁决据此报"记忆检索失败/无可信事实串"（实测复现：用户问
#       "P5 验证对标目标/跨会话连续性 80%"时，库中 id=900 核心长期目标明确含该
#       内容却无法召回）。修复：新增 knowledge_graph.db 只读数据源，与事实库
#       命中合并、统一过实体对齐与可信分门槛。
_KG_DB = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "memory", "knowledge_graph.db")

_STOP_WORDS = {"一", "把", "个", "我", "你", "他", "让", "请", "了", "的", "是",
               "吗", "呢", "吧", "啊", "对", "好", "有", "在", "和", "与", "或",
               "the", "a", "an", "of", "to", "in", "on", "and", "or", "is"}


# ----------------------------------------------------------------------
# 2026-09-22 缺陷②修复（自指召回）：记忆条目若只是"本轮提问自身"，不得回灌。
# 根因：local_memory 落盘侧曾把当前提问原句当记忆写入，检索侧又原样召回，
#       形成"记忆=我刚说的话"的自指闭环（假记忆、断层时还接不上）。
# 本工具为只读检索侧，在此做最后一道过滤：同文/高度重合条目直接剔除，
#       并在返回里如实报告剔除条数（self_referential_filtered）。
# ----------------------------------------------------------------------
def _norm_text(text: str) -> str:
    """归一化：去空白与常见中英标点，便于"同文判定"。"""
    s = "".join(str(text or "").split())
    for ch in "，。！？；：、,.!?;:\"'`（）()【】[]{}<>「」《》—-·~":
        s = s.replace(ch, "")
    return s.lower()


def _is_self_referential(qn: str, text: str) -> bool:
    """判定记忆条目是否只是"本轮提问"本身（自指召回）。

    规则（归一化后）：完全相同；或任一方是另一方子串且占比 > 0.6 且长度 ≥ 8。
    长度门槛用于避免短词（如"测试"）被误判。
    """
    tn = _norm_text(text)
    if not qn or not tn:
        return False
    if qn == tn:
        return True
    if len(tn) >= 8 and tn in qn and (len(tn) / len(qn)) > 0.6:
        return True
    if len(qn) >= 8 and qn in tn and (len(qn) / len(tn)) > 0.6:
        return True
    return False


def _tokenize(text: str) -> set[str]:
    """中文按单字 + 英文按词拆 token（剔除停用词）。"""
    text = str(text or "")
    toks: set[str] = set()
    for m in re.finditer(r"[A-Za-z0-9_]+", text):
        w = m.group(0).lower()
        if w not in _STOP_WORDS and len(w) >= 2:
            toks.add(w)
    for ch in re.sub(r"[A-Za-z0-9_\s]", "", text):
        if ch not in _STOP_WORDS:
            toks.add(ch)
    toks.discard("")
    return toks


# ----------------------------------------------------------------------
# 2026-09-22 缺陷③二次修复：降级依据从"召回到任何事实"改为"命中被问实体"
#
# 根因（定向复验 r3zero_2c / r3zero_3，2/3 稳定复现 N1）：模型以空参调用
# （arguments={}，"keywords" 被丢弃）→ query="" → 检索侧按"最近添加"全量返回并统一
# 给 score=1.0 → qualified>0、retrieval_ok=true → 闭环报告头部误标 [任务闭环完成]，
# 且回读渲染的是与实际提问无关的事实串（伪造命中）。
# 本段提供"被问实体"提取与对齐判据：
#   ① 提取：长度 >= 2 的字母数字串（标识符/编号，严格原样匹配）与经泛化字切分后的
#      汉字连续段（长度 >= 2 字）；
#   ② 对齐：字母数字实体必须原样出现在条目文本中；中文实体按字符覆盖率判定（默认 0.6）；
#   ③ 无实体词时由 run() 入口短路 → 零命中 + 未完成态（不产生任何命中）。
# 置 config.MEMORY_RECALL_ENTITY_ALIGN=False 即完全退回改造前行为。
# ----------------------------------------------------------------------
# 泛化字（语气词/动作词/检索元词）：不承载"实体"信息，仅用于切分，不参与对齐
_QUERY_FILLER_CHARS = set(
    "请帮我找查看到想法告诉说下一下的了吗呢吧啊以及还有和与或在为是目前之前"
    "记住回忆记忆检索搜索关键词工具调用查询记录")
# 泛化英文词：同为检索元词，不作实体
_QUERY_GENERIC_WORDS = {
    "memory", "search", "query", "queries", "fact", "facts", "result", "results",
    "keyword", "keywords", "tool", "tools", "call", "find", "lookup", "recall",
    "info", "information", "data", "content", "check", "please", "pls", "the",
    "and", "all", "list", "show", "get",
}


def _entity_align_cfg() -> tuple:
    """读取实体对齐配置（读不到时用默认值，保证不因配置缺失而报错）。"""
    try:
        from .. import config as _cfg
        _on = bool(getattr(_cfg, "MEMORY_RECALL_ENTITY_ALIGN", True))
        _cover = float(getattr(_cfg, "MEMORY_RECALL_ENTITY_COVER", 0.6) or 0.6)
        _cap = int(getattr(_cfg, "MEMORY_RECALL_ENTITY_MAX", 8) or 8)
        return (_on, _cover, max(1, _cap))
    except Exception:  # noqa: BLE001
        return (True, 0.6, 8)


def _query_entity_terms(text: str) -> list:
    """提取"被问实体"词（小写归一）：字母数字串（>=2 位）+ 泛化字切分后的汉字段（>=2 字）。"""
    s = str(text or "")
    out: list = []
    for m in re.finditer(r"[A-Za-z0-9_]{2,}", s):
        w = m.group(0).lower()
        if w not in _QUERY_GENERIC_WORDS and w not in _STOP_WORDS:
            out.append(w)
    joined = "".join("|" if ch in _QUERY_FILLER_CHARS else ch for ch in s)
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", joined):
        if seg not in _QUERY_GENERIC_WORDS:
            out.append(seg)
    seen: set = set()
    uniq: list = []
    for t in out:
        if t and t not in seen:
            seen.add(t)
            uniq.append(t)
    return uniq


def _entity_aligned(terms: list, claim_norm: str, cover: float = 0.6) -> bool:
    """条目文本是否与"被问实体"对齐（字母数字原样命中；中文按字符覆盖率）。"""
    if not terms or not claim_norm:
        return False
    _cov = float(cover or 0.6)
    for t in terms:
        if not t:
            continue
        if t in claim_norm:
            return True
        if re.search(r"[\u4e00-\u9fff]", t):
            chars = set(t)
            if len(chars) >= 2:
                hit = sum(1 for ch in chars if ch in claim_norm)
                if hit / float(len(chars)) >= _cov:
                    return True
    return False


# ----------------------------------------------------------------------
# 2026-09-22 缺陷③修复：回读渲染约束（零可信命中必须表态"检索失败"，禁止占位声明完成）
#
# 根因：闭环报告在"零可信命中 / 占位符"场景仍以 [任务闭环完成] 声明完成（e2e 3/3）。
# 生成该头部的 cognitive.py 属 A 类保护文件（不可改），其判据为
#   workflow_done = all("失败" not in s for s in step_results) and verify_ok
# → 本工具在"零可信命中"时必须让返回文本含"检索失败"字样，闭环即自动降级为未完成态。
# 同时把命中里的**原始事实串**直接渲染进 answer_facts，供最终回答逐条原样引用，
# 从源头消除"用未填充模板占位符声明完成"的诱因。
# ----------------------------------------------------------------------
_RECALL_RENDER_RULE = (
    "回读渲染约束（强制）：① answer_facts 非空时，最终回答必须逐条**原样引用**其中的"
    "事实串（数字/编号/代号/校验码不得改写、概括或省略）；若单条事实被截断，必须到"
    " results 中同 id 的 claim 字段取完整原文并完整输出，禁止只给摘要；"
    "② answer_facts 为空或 retrieval_ok=false 时，禁止输出'已完成/已交付/见上方步骤输出/"
    "检索结果见上'等占位式完成声明，必须如实说明未检索到可信事实；"
    "③ 禁止使用未填充的模板占位符（如 <...>、TODO、待补全、xxx）声明任务完成；"
    "④【P0-1 实时优先裁决，2026-10-21】answer_facts 全部来自本地记忆库，属于**历史记录**"
    "（每条均已标注写入时间戳），仅供参考佐证，绝不构成当前事实依据；若某条历史事实与本轮"
    "真实工具执行/实时日志结果冲突，必须以本轮实时结果为准：严禁引用记忆中的旧失败结论"
    "覆盖或取代本轮已成功的实时结果；引用历史记忆条目时须注明其为历史记录并附时间戳，"
    "原样渲染时同样保留其历史记录标注。"
)


def _recall_min_score() -> float:
    """回读'可信事实'分数阈值（缺陷③口径）。"""
    try:
        from .. import config as _c
        v = float(getattr(_c, "MEMORY_RECALL_MIN_SCORE", 0.5) or 0.5)
    except Exception:  # noqa: BLE001
        v = 0.5
    return max(0.0, min(v, 1.0))


def _recall_facts_limits() -> tuple[int, int]:
    """(answer_facts 最多条数, 单条最大字符数)。"""
    try:
        from .. import config as _c
        n = int(getattr(_c, "MEMORY_RECALL_ANSWER_FACTS_MAX", 5) or 5)
        m = int(getattr(_c, "MEMORY_RECALL_ANSWER_FACTS_CHARS", 300) or 300)
    except Exception:  # noqa: BLE001
        n, m = 5, 300
    return max(1, min(n, 20)), max(40, m)


def _strict_degrade() -> bool:
    """零可信命中时是否返回"检索失败"标记（触发闭环未完成态）。"""
    try:
        from .. import config as _c
        return bool(getattr(_c, "MEMORY_RECALL_STRICT_DEGRADE", True))
    except Exception:  # noqa: BLE001
        return True


def _build_answer_facts(ordered: list, min_score: float,
                        max_n: int = 0, max_chars: int = 0) -> list[str]:
    """把达标命中渲染成"可直接引用"的原始事实串（供缺陷③闭环报告使用）。

    元素格式：``<id>｜<claim 原文>``；超长时截断并显式提示到 results 取全文，
    绝不静默省略（避免模型据此编造或写占位符）。
    """
    if not max_n or not max_chars:
        mn, mc = _recall_facts_limits()
        max_n, max_chars = max_n or mn, max_chars or mc
    out: list[str] = []
    for h in ordered or []:
        try:
            score = float((h or {}).get("score", 0.0) or 0.0)
        except Exception:  # noqa: BLE001
            score = 0.0
        if score < min_score:
            continue
        fid = str(h.get("id", "?"))
        claim = str(h.get("claim", "") or "")
        # P0-1（2026-10-21）：事实串显式标注"历史记录"标识与写入时间戳（added_at），
        # 供下游裁决层区分新旧事实，避免模型把记忆中的旧失败结论当作本轮实时结果引用。
        _added = str(h.get("added_at", "") or "").strip()
        _tag = ("历史记录@%s" % _added) if _added else "历史记录@时间未知"
        if len(claim) > max_chars:
            claim = (claim[:max_chars] + "…（全文共 %d 字，见 results 中 id=%s 的 claim 字段，"
                     "引用时必须原样完整输出）" % (len(str(h.get("claim", "") or "")), fid))
        out.append("%s｜[%s] %s" % (fid, _tag, claim))
        if len(out) >= max_n:
            break
    return out


# ----------------------------------------------------------------------
# 2026-09-22 批次B3：agentic 只读补全层（"思考 + 调工具"，旁路按窗口安装）
#
# 设计约束（与 A 类保护清单 / 安全层一致）：
#  - 不新增工具名（registry.py 受保护）：能力内嵌在本工具的 run() 内部；
#  - 只读：执行器由旁路注入，名单内的工具必须已是低危只读工具（默认仅本工具自身）；
#  - 步数上限 / 总预算 / 无新增即止损：绝不做无界探索；
#  - 默认不激活：未安装执行器或窗口过期时，run() 行为与改造前逐位一致；
#  - fail-safe：子循环任何异常都被吞掉，绝不影响主检索结果。
# ----------------------------------------------------------------------
_AGENTIC: dict[str, Any] = {
    "executor": None,      # 由 backend/evolution/fallback_retrieval_sidecar.py 注入
    "until_ts": 0.0,       # 窗口截止时间戳（过期即失效）
    "steps_max": 2,
    "budget_s": 20.0,
    "admit_set": ("memory_search_v2",),
    "installs": 0,
    "in_progress": False,  # 重入保护：子循环执行期间，嵌套调用不再开新子循环
    "last": None,          # 最近一次补全的留痕（供自检/报告取证）
}


def install_agentic_executor(executor: Any, window_s: float = 90.0, steps_max: int = 2,
                             budget_s: float = 20.0,
                             admit_set: tuple = ("memory_search_v2",)) -> None:
    """安装只读补全执行器并开启时间窗口（旁路调用；非持久、可过期自失效）。"""
    import time as _t
    _AGENTIC["executor"] = executor
    _AGENTIC["until_ts"] = _t.time() + max(0.0, float(window_s or 0.0))
    _AGENTIC["steps_max"] = max(0, min(int(steps_max or 0), 5))
    _AGENTIC["budget_s"] = max(0.0, float(budget_s or 0.0))
    _AGENTIC["admit_set"] = tuple(admit_set or ("memory_search_v2",))
    _AGENTIC["installs"] = int(_AGENTIC["installs"]) + 1


def agentic_active() -> bool:
    """当前是否处于 agentic 生效窗口（未安装/已过期/开关关闭均为 False）。"""
    import time as _t
    if _AGENTIC["executor"] is None:
        return False
    if _t.time() > float(_AGENTIC["until_ts"]):
        return False
    try:
        from .. import config as _c
        return bool(getattr(_c, "FALLBACK_AGENTIC_ENABLED", False))
    except Exception:  # noqa: BLE001
        return False


def agentic_criteria() -> tuple[float, int]:
    """B3 启动判据（2026-09-22 缺陷①修复）：按命中**质量**而非**数量**判缺口。

    返回 (min_score, min_qualified)：命中分数 ≥ min_score 记为"达标"；仅当
    达标数 < min(min_qualified, limit) 时才启动只读补全子循环。
    旧判据 ``len(ordered) < lim`` 在"召回恒填满 limit"下恒为 False，导致子循环
    从未启动（e2e h5/h6 稳定复现 reason=enough_hits、executor_calls=[]）。
    """
    try:
        from .. import config as _c
        ms = float(getattr(_c, "FALLBACK_AGENTIC_MIN_SCORE", 0.5) or 0.5)
        mq = int(getattr(_c, "FALLBACK_AGENTIC_MIN_QUALIFIED", 3) or 3)
    except Exception:  # noqa: BLE001
        ms, mq = 0.5, 3
    return max(0.0, min(ms, 1.0)), max(1, mq)


def _qualified_count(items: list, min_score: float) -> int:
    """达标（score ≥ min_score）命中条数——B3 判据与缺陷③回读渲染共用的质量口径。"""
    n = 0
    for h in items or []:
        try:
            if float((h or {}).get("score", 0.0) or 0.0) >= float(min_score):
                n += 1
        except Exception:  # noqa: BLE001
            continue
    return n


def agentic_status() -> dict[str, Any]:
    """状态快照（供自检 / 报告取证）。"""
    import time as _t
    return {"installed": _AGENTIC["executor"] is not None,
            "active": agentic_active(),
            "in_progress": bool(_AGENTIC.get("in_progress")),
            "remain_s": round(max(0.0, float(_AGENTIC["until_ts"]) - _t.time()), 1),
            "steps_max": _AGENTIC["steps_max"], "budget_s": _AGENTIC["budget_s"],
            "admit_set": list(_AGENTIC["admit_set"]),
            "installs": _AGENTIC["installs"], "last": _AGENTIC["last"]}


class MemorySearchToolV2(BaseTool):
    """记忆/事实库检索：按关键词召回知识事实与对话记忆主题，返回到 top-N 命中。

    与 knowledge_self_repair（写入侧）配套构成「写入 → 搜索 → 回读」闭环：
    写入走 knowledge_self_repair add，回读走本工具 memory_search_v2。
    """

    name = "memory_search_v2"
    description = (
        "记忆/事实库检索工具：按关键词搜索已记忆的知识事实（knowledge_facts）与"
        "对话记忆索引，返回匹配条目（含事实声明、置信度、分类、添加时间）。"
        "用于回答'我之前记过什么/上次提到过X吗/回忆一下XX'等记忆回溯类问题。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "检索关键词/问题（核心实体词，如 偏好、项目名）。"
            },
            "limit": {
                "type": "integer",
                "description": "返回命中上限（1-20，默认 10）。"
            },
            "category": {
                "type": "string",
                "description": "可选：仅检索指定分类（如 general/evolution/failure_lesson/merged）。"
            }
        },
        "required": ["query"]
    }

    def _load_facts(self) -> dict[str, dict[str, Any]]:
        if not os.path.exists(_FACTS_FILE):
            return {}
        try:
            with open(_FACTS_FILE, encoding="utf-8") as f:
                data = json.load(f)
            facts = data.get("facts", {})
            return facts if isinstance(facts, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _load_memory_topics(self) -> list[str]:
        if not os.path.exists(_MEMORY_FILE):
            return []
        try:
            with open(_MEMORY_FILE, encoding="utf-8") as f:
                data = json.load(f)
            topics: list[str] = []
            hist = data.get("history", []) if isinstance(data, dict) else []
            if isinstance(hist, list):
                for item in hist[-50:]:
                    if isinstance(item, dict):
                        for k in ("topic", "title", "summary", "subject"):
                            v = item.get(k)
                            if isinstance(v, str) and v.strip():
                                topics.append(v.strip())
                                break
            return topics
        except Exception:  # noqa: BLE001
            return []

    # ------------------------------------------------------------------
    # 2026-10-11 MEMFIX1：知识图谱库只读召回（memory/knowledge_graph.db）
    #
    # 与写入侧同源同库：memory_entries 表（entry_type=core/experience/...，
    # name 为标题、content 为正文）。只读、限量、可失败（连不上/被锁/损坏时
    # 返回空，绝不影响主检索链路）。检索词取"被问实体" terms（实体级匹配，
    # 而非整句 LIKE——整句 LIKE 在长问句下几乎永远不命中，是 search_memory
    # 弱召回的另一诱因，本实现用 terms 逐项检索后合并池，避免"常见词把高
    # 价值实体条目挤出候选池"（如 P5 核心目标条目 last_access 较旧，按
    # strength/last_access 单轮 LIMIT 会被压力测试填充条目淹没）。
    # ------------------------------------------------------------------
    def _load_kg_entries(self, terms: list, limit: int = 20) -> list[dict]:
        if not terms or not os.path.exists(_KG_DB):
            return []
        _lim = max(1, min(int(limit or 20), 50))
        _per_term = max(60, _lim * 3)          # 每个实体词独立取候选上限
        _pool = max(200, _lim * 10)            # 合并池总量上限（防膨胀）
        _seen: dict = {}
        def _esc(s: str) -> str:               # LIKE 通配符转义（防 %/_ 泛命中）
            return (s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_"))
        try:
            import sqlite3 as _sqlite
            with _sqlite.connect(_KG_DB) as _con:
                _con.row_factory = _sqlite.Row
                _con.execute("PRAGMA query_only=1")
                for t in terms:
                    t = str(t or "").strip()
                    if not t:
                        continue
                    _like = "%" + _esc(t) + "%"
                    rows = _con.execute(
                        "SELECT id, entry_type, name, content, strength, created_at, "
                        "last_access FROM memory_entries "
                        "WHERE status='active' AND (name LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\') "
                        "ORDER BY strength DESC, last_access DESC LIMIT ?",
                        (_like, _like, _per_term)).fetchall()
                    for r in rows:
                        _seen[int(r["id"])] = r
                    if len(_seen) >= _pool:
                        break
        except Exception:  # noqa: BLE001
            return []
        out: list[dict[str, Any]] = []
        for _rid in list(_seen.keys()):
            r = _seen[_rid]
            claim = str(r["content"] or r["name"] or "")
            if not claim.strip():
                continue
            out.append({
                "id": "kg:%s" % _rid,
                "name": str(r["name"] or ""),
                "claim": claim,
                "entry_type": str(r["entry_type"] or ""),
                "confidence": float(r["strength"] if r["strength"] is not None else 0.0),
                "category": "knowledge_graph",
                "status": "active",
                "added_at": str(r["created_at"] or ""),
                "last_access": str(r["last_access"] or ""),
                "score": 0.0,
                "entity_aligned": False,
                "source": "knowledge_graph",
            })
        return out

    # ------------------------------------------------------------------
    # B3：agentic 只读补全（仅在旁路安装的窗口内生效；否则返回 None → 接口不变）
    # ------------------------------------------------------------------
    def _agentic_complete(self, q: str, ordered: list, lim: int) -> Any:
        """重入保护包装：子循环内部再次调用本工具时不再开新子循环（防无限递归）。"""
        if _AGENTIC.get("in_progress"):
            return None
        _AGENTIC["in_progress"] = True
        try:
            return self._agentic_complete_inner(q, ordered, lim)
        finally:
            _AGENTIC["in_progress"] = False

    def _agentic_complete_inner(self, q: str, ordered: list, lim: int) -> Any:
        import time as _t
        if not agentic_active():
            return None
        st = _AGENTIC
        t0 = _t.time()
        budget = float(st["budget_s"] or 0.0)
        steps_max = int(st["steps_max"] or 0)
        admit_set = tuple(st["admit_set"] or ())
        # [NO-ADMIT_SET 2026-11-04] 空准入集合不再视为"禁用"：准入集合已取消，仅按步数/预算判启用。
        if steps_max <= 0 or budget <= 0.0:
            return {"enabled": False, "reason": "zero_steps_or_budget"}
        thoughts: list[str] = []
        used: list[str] = []
        added = 0
        steps = 0
        # 思考①（2026-09-22 缺陷①修复）：按"命中质量"判缺口，而非按"命中条数"。
        # 旧判据 len(ordered) < lim 在召回恒填满 limit 时恒为 False → 子循环从未启动。
        min_score, min_qualified = agentic_criteria()
        target_qualified = max(1, min(int(min_qualified), int(lim)))
        qual_before = _qualified_count(ordered, min_score)
        top_score = float((ordered[0].get("score", 0.0) or 0.0)) if ordered else 0.0
        if not ordered:
            reason = "zero_hits"
            thoughts.append("首轮零命中（达标 0/%d）→ 先做最近条目只读兜底再退回原式"
                            % target_qualified)
        elif top_score < min_score:
            reason = "low_quality_hits"
            thoughts.append("首轮最高分 %.3f < 可信阈值 %.2f（达标 %d/%d）→ 启动只读补全"
                            % (top_score, min_score, qual_before, target_qualified))
        elif qual_before < target_qualified:
            reason = "sparse_quality_hits"
            thoughts.append("首轮达标 %d/%d 条不足（总条数 %d/%d，top=%.3f）→ 用命中条目实体词扩展"
                            % (qual_before, target_qualified, len(ordered), lim, top_score))
        else:
            return {"enabled": False, "reason": "enough_quality_hits",
                    "qualified": qual_before, "target_qualified": target_qualified,
                    "top_score": round(top_score, 3), "min_score": min_score}
        # 思考②：构造只读补全计划（第 1 步：零命中→最近条目兜底 / 有命中→实体词扩展；
        # 第 2 步退回原式兜底），全程只读、限量、可止损
        base = _tokenize(q)
        extra: list[str] = []
        for h in ordered[:3]:
            for tok in list(_tokenize(str(h.get("claim", "") or "")))[:4]:
                if tok not in base and tok not in extra:
                    extra.append(tok)
        plan: list[tuple[str, int]] = []
        if not ordered:
            plan.append(("", min(3, lim)))   # 空查询＝按最近添加只读兜底（限量 3 条）
            plan.append((q, lim))            # 再退回原式
        elif extra:
            plan.append(((q + " " + " ".join(extra[:6])).strip(), lim))
            plan.append((q, lim))
        else:
            plan.append((q, lim))
        extra_cap = max(1, min(5, lim))      # 补全注入上限（防结果膨胀）
        seen = {(h.get("id"), h.get("claim")) for h in ordered}
        stopped = ""
        while steps < steps_max and (_t.time() - t0) < budget:
            if steps >= 1 and _qualified_count(ordered, min_score) >= target_qualified:
                stopped = "qualified_enough"
                break
            steps += 1
            # [NO-ADMIT_SET 2026-11-04] 名单为空时回退默认检索工具，不再要求名单首项。
            name = str(admit_set[0]) if admit_set else "memory_search_v2"
            q_step, lim_step = plan[min(steps - 1, len(plan) - 1)]
            args = {"query": q_step, "limit": lim_step}
            try:
                res = st["executor"](name, args)
            except Exception:  # noqa: BLE001
                thoughts.append("第%d步 %s 调用异常 → 止损" % (steps, name))
                break
            used.append(name)
            body = res.get("result", res) if isinstance(res, dict) else {}
            if not isinstance(body, dict):
                body = {}
            got = 0
            for h in (body.get("results") or []):
                if not isinstance(h, dict):
                    continue
                key = (h.get("id"), h.get("claim"))
                if key in seen:
                    continue
                seen.add(key)
                item = dict(h)
                item["agentic_step"] = steps
                item["source"] = item.get("source") or "agentic"
                if not q_step:
                    # 空查询兜底＝"最近条目"而非关键词匹配 → 强制降到不可信档并打标
                    item["agentic_recent"] = True
                    item["score_origin"] = "agentic_recent_fallback"
                    item["score"] = 0.35
                ordered.append(item)
                got += 1
                added += 1
                if added >= extra_cap:
                    stopped = "extra_cap"
                    break
            thoughts.append("第%d步 %s(%s) 新增 %d 条" % (
                steps, name, "最近条目兜底" if not q_step else "扩展查询", got))
            if stopped == "extra_cap":
                thoughts.append("补全注入达上限 %d 条 → 止损" % extra_cap)
                break
            if got == 0:
                thoughts.append("无新增 → 止损，不做无界探索")
                break
        ordered.sort(key=lambda x: -float(x.get("score", 0.0) or 0.0))
        qual_after = _qualified_count(ordered, min_score)
        info = {"enabled": True, "reason": reason, "steps": steps, "tools_used": used,
                "added": added, "thoughts": thoughts,
                "qualified_before": qual_before, "qualified_after": qual_after,
                "target_qualified": target_qualified, "min_score": min_score,
                "top_score": round(top_score, 3), "stopped": stopped,
                "elapsed_ms": round((_t.time() - t0) * 1000, 1),
                "budget_s": budget, "steps_max": steps_max,
                "admit_set": list(admit_set)}
        _AGENTIC["last"] = info
        return info

    def run(self, query: str = "", limit: int = 10, category: str = "") -> dict:
        q = str(query or "").strip()
        lim = max(1, min(int(limit or 10), 50))
        # 2026-09-22 缺陷②修复：自指召回过（滤除"看起来是记忆、其实是本轮提问"的条目）
        qn = _norm_text(q)
        self_ref_removed = 0
        # 2026-09-22 缺陷③二次修复：提取"被问实体"，命中须与实体对齐（详见模块头注释）
        _entity_on, _ent_cover, _ent_cap = _entity_align_cfg()
        entity_mismatch_dropped = 0
        terms = _query_entity_terms(q)[:_ent_cap] if _entity_on else []

        # 空参 / 纯泛化词（"记忆""检索""关键词"等）→ 无被问实体：一律不计命中，
        # 且不做"最近条目"泛召回，直接返回零命中 + 未完成态（消除 N1 伪造命中）。
        if _entity_on and not terms:
            return {
                "found": False,
                "count": 0,
                "retrieval_ok": False,
                "qualified_count": 0,
                "answer_facts": [],
                "render_rule": _RECALL_RENDER_RULE,
                "results": [],
                "query": q,
                "reason": "no_entity_terms",
                "entity_terms": [],
                "entity_aligned_count": 0,
                "entity_mismatch_dropped": 0,
                "self_referential_filtered": self_ref_removed,
                "hint": ("检索失败：未提供有效检索关键词/被问实体（空参或纯泛化词不计命中），"
                         "本次未做泛召回。禁止用'最近条目'充当命中，必须用提问中的具体实体词"
                         "（人名/项目名/编号/代码串）重新调用 memory_search_v2；若仍无命中，"
                         "须如实告知用户'未查到相关记忆'并保持任务未完成态，禁止编造。")
                        if _strict_degrade() else
                        ("未提供有效检索关键词/被问实体，本次未做检索；"
                         "请用提问中的具体实体词重试。"),
            }

        facts = self._load_facts()
        tokens = _tokenize(q)
        hits: list[dict[str, Any]] = []

        for fid, f in facts.items():
            if not isinstance(f, dict):
                continue
            if f.get("status") == "deprecated":
                continue
            if category and str(f.get("category", "")) != str(category):
                continue
            claim = str(f.get("claim", "") or "")
            # 2026-09-22 缺陷②修复：自指条目剔除（条目内容 == 本轮提问 → 不是历史记忆）
            if _is_self_referential(qn, claim):
                self_ref_removed += 1
                continue
            cat = str(f.get("category", "") or "")
            score = 0.0
            aligned = False
            if tokens:
                ctoks = _tokenize(claim) | _tokenize(cat)
                hit_toks = ctoks & tokens
                if not hit_toks:
                    continue
                # 2026-09-22 缺陷③二次修复：命中必须与"被问实体"对齐才计入；否则丢弃
                # （空参/纯泛化词已在入口短路，此处 terms 非空；开关关闭时不设门槛）。
                if _entity_on:
                    aligned = _entity_aligned(terms, _norm_text(claim + " " + cat), _ent_cover)
                    if not aligned:
                        entity_mismatch_dropped += 1
                        continue
                score = len(hit_toks) / max(len(tokens), 1) * 0.8 + 0.2
            else:
                # 无关键词：按最近添加排序全量返回（仅实体对齐开关关闭时可达）
                score = 1.0
            hits.append({
                "id": fid,
                "claim": claim,
                "confidence": float(f.get("confidence", 0.0) or 0.0),
                "category": cat,
                "status": f.get("status", "active"),
                "added_at": f.get("added_at", ""),
                "score": round(score, 3),
                "entity_aligned": bool(aligned) if _entity_on else True,
            })

        # 2026-10-11 MEMFIX1：追加知识图谱库命中（与事实库同口径：自指剔除、
        # 实体对齐、可信分按 token 覆盖率计算）。terms 为空时入口已短路，
        # 此处 terms 非空；开关关闭（_entity_on=False）时 _load_kg_entries
        # 拿到空 terms 会直接返回 []，自动退回改造前行为。
        for krow in self._load_kg_entries(terms, max(20, lim)):
            if _is_self_referential(qn, krow["claim"]):
                self_ref_removed += 1
                continue
            score = 0.0
            aligned = False
            if tokens:
                ctoks = _tokenize(krow["claim"]) | _tokenize(krow.get("name", ""))
                hit_toks = ctoks & tokens
                if not hit_toks:
                    continue
                if _entity_on:
                    _knorm = _norm_text(krow["claim"] + " " + krow.get("name", ""))
                    aligned = _entity_aligned(terms, _knorm, _ent_cover)
                    if not aligned:
                        entity_mismatch_dropped += 1
                        continue
                    # MEMFIX1 硬门槛：至少一个完整实体词以原样子串出现在条目文本中，
                    # 防 LIKE 通配符与单字覆盖率造成的泛召回（如 "zzz_" 里 "_" 被
                    # 当通配符命中无关条目）。
                    if not any(str(t) in _knorm for t in terms):
                        entity_mismatch_dropped += 1
                        continue
                score = len(hit_toks) / max(len(tokens), 1) * 0.8 + 0.2
            else:
                score = 1.0
            krow["score"] = round(score, 3)
            krow["entity_aligned"] = bool(aligned) if _entity_on else True
            hits.append(krow)

        # 事实命中不足时，追加对话记忆主题命中（次要来源）
        if len(hits) < lim:
            for t in self._load_memory_topics():
                # 2026-09-22 缺陷②修复：主题条目同样做自指剔除
                if _is_self_referential(qn, t):
                    self_ref_removed += 1
                    continue
                if not tokens or (tokens & _tokenize(t)):
                    # 2026-09-22 缺陷③二次修复：主题分支同做实体对齐门槛 ——
                    # 该分支固定 score=0.5，恰等于 MEMORY_RECALL_MIN_SCORE=0.5，
                    # 不设门槛就会成为"无关命中"的旁路（零命中场景也会被填成达标）。
                    t_aligned = (not _entity_on) or _entity_aligned(
                        terms, _norm_text(t), _ent_cover)
                    if not t_aligned:
                        entity_mismatch_dropped += 1
                        continue
                    hits.append({
                        "id": "mem",
                        "claim": t,
                        "confidence": 0.5,
                        "category": "memory",
                        "status": "active",
                        "added_at": "",
                        "score": round(0.5, 3),
                        "source": "ire_agi_memory.json",
                        "entity_aligned": bool(t_aligned),
                    })

        # 去重 + 排序（score 降序，其次 added_at 倒序）
        seen: set[str] = set()
        ordered: list[dict[str, Any]] = []
        for h in sorted(hits, key=lambda x: (-x["score"], x["added_at"] or ""), reverse=False):
            key = (h["id"], h["claim"])
            if key in seen:
                continue
            seen.add(key)
            ordered.append(h)
            if len(ordered) >= lim:
                break
        # sort by score desc
        ordered.sort(key=lambda x: -x["score"])

        # 2026-09-22 批次B3：agentic 只读补全（未安装/窗口过期 → None，接口不变；
        # 任何异常一律吞掉，绝不影响主检索结果）
        agentic = None
        try:
            agentic = self._agentic_complete(q, ordered, lim)
        except Exception:  # noqa: BLE001
            agentic = {"enabled": False, "reason": "agentic_error_swallowed"}

        # 2026-09-22 缺陷③修复：回读质量口径（可信事实串 + 完成态约束）
        recall_min = _recall_min_score()
        qual_count = _qualified_count(ordered, recall_min)
        answer_facts = _build_answer_facts(ordered, recall_min)
        # 2026-09-22 缺陷③二次修复：达标命中还需"与被问实体对齐"才算检索成功，
        # 消除空参广召回/泛化词命中导致的 retrieval_ok=true 伪闭环（开关关闭退回旧口径）。
        aligned_count = sum(1 for h in ordered if h.get("entity_aligned"))
        retrieval_ok = ((qual_count > 0 and aligned_count > 0) if _entity_on
                        else (qual_count > 0))
        top_hit_score = float(ordered[0].get("score", 0.0) or 0.0) if ordered else 0.0

        if not ordered:
            out = {
                "found": False,
                "count": 0,
                # 2026-09-22 缺陷③修复：零可信命中必须表态"检索失败"（闭环自动降级为未完成态），
                # 并给出原始事实串口径（此处为空）与渲染规则，禁止占位声明完成。
                "retrieval_ok": False,
                "qualified_count": 0,
                "answer_facts": [],
                "render_rule": _RECALL_RENDER_RULE,
                "results": [],
                "query": q,
                # 2026-09-22 缺陷③二次修复：实体对齐诊断（零命中时对齐命中数必为 0）
                "entity_terms": list(terms),
                "entity_aligned_count": 0,
                "entity_mismatch_dropped": entity_mismatch_dropped,
                "self_referential_filtered": self_ref_removed,
                "hint": ("检索失败：本地事实库/记忆索引中未检索到与关键词匹配的条目。"
                         "必须如实告知用户'未查到相关记忆'，保持任务未完成态，禁止编造，"
                         "禁止以占位内容或'已完成'声明闭环。") if _strict_degrade() else
                        ("本地事实库/记忆索引中未检索到与关键词匹配的条目，"
                         "请如实告知用户'未查到相关记忆'，禁止编造。"),
            }
            if agentic:
                out["agentic"] = agentic
            return out
        out = {
            "found": True,
            "count": len(ordered),
            # 2026-09-22 缺陷③修复：可信事实串（原始文本，供闭环报告逐条原样引用）+
            # 质量口径 + 渲染规则（禁止占位内容声明完成）
            "retrieval_ok": retrieval_ok,
            "qualified_count": qual_count,
            "min_score": recall_min,
            "answer_facts": answer_facts,
            "render_rule": _RECALL_RENDER_RULE,
            "results": ordered,
            "query": q,
            # 2026-09-22 缺陷③二次修复：实体对齐诊断（entity_aligned_count=0 表示
            # 命中均与被问实体无关 → 即便有条目也必须按未完成态处理）
            "entity_terms": list(terms),
            "entity_aligned_count": aligned_count,
            "entity_mismatch_dropped": entity_mismatch_dropped,
            # 2026-09-22 缺陷②修复：自指召回的剔除条数（>0 表示本轮提问曾被当作记忆回灌）
            "self_referential_filtered": self_ref_removed,
            "source": ",".join(sorted({h.get("source", "knowledge_facts")
                                       for h in ordered})),
        }
        if not retrieval_ok:
            out["hint"] = (("检索失败：%d 条命中均低于可信分阈值 %.2f（最高 %.3f），视为未检索到"
                            "可信事实。禁止以'已完成/已交付'或占位内容声明任务完成，必须如实"
                            "说明未查到。") % (len(ordered), recall_min, top_hit_score)
                           if _strict_degrade() else
                           ("命中共 %d 条但均低于可信分阈值 %.2f（最高 %.3f），请谨慎引用，"
                            "不得据此声明完成。") % (len(ordered), recall_min, top_hit_score))
        if agentic:
            out["agentic"] = agentic
        return out
