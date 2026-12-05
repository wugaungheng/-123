# -*- coding: utf-8 -*-
"""P3 时序重排 —— 纯函数内核（新文件，2026-09-26）。

设计约束：
  * 零第三方依赖、零副作用、不触碰数据库；全部函数可独立单测。
  * 所有"现在"默认取 **UTC**（与 SQLite ``datetime('now')`` 写入口径一致），
    避免本地时区造成的年龄偏差。
  * 时间戳解析口径与既有 ``cognitive._govern_decay`` / KG 侧保持一致
    （同格式表、同样只取前 26 字符），保证改造前后对同一条目判定一致。

被引用位置：
  * ``knowledge_graph._p3_apply_temporal`` —— 时序加权因子 / 失效窗口判定
  * ``knowledge_graph._p3_hybrid_temporal`` —— 时效通道排序键
  * ``knowledge_graph._p3_find_predecessor`` —— 数值/极性冲突证据
  * ``knowledge_graph._p3_patrol_windows`` —— 窗口巡检统计
"""
import datetime
import re
from typing import Any, Optional

__all__ = [
    "now_utc", "parse_ts", "recency_factor", "weight_score",
    "is_closed", "coerce_window", "timeframe_intent",
    "numeric_delta", "antonym_conflict", "conflict_verdict",
    "patrol_windows",
]

_TS_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f",
               "%Y-%m-%d %H:%M", "%Y-%m-%d")


def now_utc() -> datetime.datetime:
    """当前 UTC 时间（naive），与 SQLite ``datetime('now')`` 同口径。"""
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def parse_ts(raw: Any) -> Optional[datetime.datetime]:
    """解析 created_at / valid_from / valid_to 等时间串；失败返回 None。"""
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1]
    head = text[:26]
    for fmt in _TS_FORMATS:
        try:
            return datetime.datetime.strptime(head, fmt)
        except Exception:  # noqa: BLE001
            continue
    try:
        return datetime.datetime.fromisoformat(head)
    except Exception:  # noqa: BLE001
        return None


def recency_factor(created_at: Any, halflife_days: Any = 180.0,
                   floor: Any = 0.85, now: Optional[datetime.datetime] = None) -> float:
    """时间新鲜度因子 f ∈ [floor, 1.0]：``0.5 ** (age_days / halflife)``。

    时间缺失 / 无法解析 → 1.0（不惩罚，等同改造前对无时间条目的处理）。
    未来时间（age < 0）→ 1.0。half <= 0 → 1.0（关闭衰减）。
    """
    ts = parse_ts(created_at)
    if ts is None:
        return 1.0
    try:
        half = float(halflife_days or 180.0)
    except Exception:  # noqa: BLE001
        half = 180.0
    if half <= 0:
        return 1.0
    try:
        floor_v = max(0.0, min(1.0, float(floor if floor is not None else 0.85)))
    except Exception:  # noqa: BLE001
        floor_v = 0.85
    ref = now or now_utc()
    age_days = (ref - ts).total_seconds() / 86400.0
    if age_days <= 0:
        return 1.0
    factor = 0.5 ** (age_days / half)
    return max(floor_v, min(1.0, factor))


def weight_score(score: Any, created_at: Any, weight: Any = 0.25,
                 halflife_days: Any = 180.0, floor: Any = 0.85,
                 now: Optional[datetime.datetime] = None) -> float:
    """时序加权得分：``score * (1 - w + w * f)``。

    w=0 时恒等于原 score（与改造前逐位一致）；w=1 时退化为纯新鲜度。
    """
    try:
        base = float(score or 0.0)
    except Exception:  # noqa: BLE001
        base = 0.0
    try:
        w = max(0.0, min(1.0, float(weight if weight is not None else 0.25)))
    except Exception:  # noqa: BLE001
        w = 0.25
    if w <= 0:
        return base
    factor = recency_factor(created_at, halflife_days, floor, now)
    return base * (1.0 - w + w * factor)


def is_closed(valid_to: Any) -> bool:
    """窗口是否已关闭（valid_to 非空即关闭）。"""
    return bool(str(valid_to or "").strip())


def coerce_window(valid_from: Any, valid_to: Any, created_at: Any = None) -> tuple:
    """归一化窗口：valid_from 空则回落 created_at（仅供展示/巡检口径）。"""
    vf = str(valid_from or "").strip() or str(created_at or "").strip()
    return vf, str(valid_to or "").strip()


# ---------------------------------------------------------------------------
# P3-4：查询侧"回溯历史窗口"意图识别
# ---------------------------------------------------------------------------
_PAST_INTENT_RE = re.compile(
    r"(以前|之前|曾经|过去|原先|原本|原来|早先|上次|上一次|上一版|历史(上)?|当时"
    r"|旧的|旧版|最初|起初|最开始的?|以前我|我以前)")
_PAST_TOPIC_RE = re.compile(
    r"(偏好|设置|配置|路径|方案|版本|规则|习惯|约定|结论|做法|策略|决定|选择"
    r"|采用|用过|使用过|划过|怎么(设|定)|如何(设|定)|是哪一?个|哪一版)")
_QUESTION_RE = re.compile(r"(是什么|是什么样|怎么样|怎么用|如何|哪一?个|哪一版|为什么)")


def timeframe_intent(query: Any) -> bool:
    """查询是否在"回溯历史窗口"（含则 P3-4 不放行失效过滤）。"""
    text = str(query or "")
    if not text:
        return False
    if not _PAST_INTENT_RE.search(text):
        return False
    return bool(_PAST_TOPIC_RE.search(text) or _QUESTION_RE.search(text))


# ---------------------------------------------------------------------------
# P3-1：新旧内容"冲突证据"判定（规则化，不引入额外模型调用）
# ---------------------------------------------------------------------------
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def numeric_delta(old_text: Any, new_text: Any) -> Optional[float]:
    """数值差异：两侧都有数字 → 数字集合相同返回 0.0，不同返回 1.0；否则 None。"""
    old_nums = set(_NUM_RE.findall(str(old_text or "")))
    new_nums = set(_NUM_RE.findall(str(new_text or "")))
    if not old_nums or not new_nums:
        return None
    return 0.0 if old_nums == new_nums else 1.0


# 常见偏好/设置维度的反义对（命中任一维度且取值相反 → 判定极性冲突）
_POLARITY_PAIRS = (
    ("优先", "不优先"), ("高", "低"), ("深", "浅"), ("亮", "暗"), ("大", "小"),
    ("多", "少"), ("快", "慢"), ("长", "短"), ("开", "关"), ("启用", "禁用"),
    ("中文", "英文"), ("左", "右"), ("上", "下"), ("增", "减"), ("加", "减"),
    ("允许", "禁止"), ("同步", "异步"), ("严格", "宽松"), ("浅色", "深色"),
)


def antonym_conflict(old_text: Any, new_text: Any) -> bool:
    """极性冲突：同一反义对的两个取值分别只出现在旧/新文本中。"""
    old = str(old_text or "")
    new = str(new_text or "")
    if not old or not new:
        return False
    for a, b in _POLARITY_PAIRS:
        if a in old and b not in old and b in new and a not in new:
            return True
        if b in old and a not in old and a in new and b not in new:
            return True
    return False


def conflict_verdict(old_text: Any, new_text: Any, similarity: Any = None) -> dict:
    """综合冲突证据（供 P3-1 记录到窗口元数据，便于人工复核）。"""
    num = numeric_delta(old_text, new_text)
    ant = antonym_conflict(old_text, new_text)
    try:
        sim = float(similarity) if similarity is not None else None
    except Exception:  # noqa: BLE001
        sim = None
    conflict = bool((num == 1.0) or ant)
    reason = []
    if num == 1.0:
        reason.append("数值差异")
    if ant:
        reason.append("极性相反")
    if sim is not None:
        reason.append("相似度%.3f" % sim)
    return {"conflict": conflict, "numeric_delta": num, "antonym": ant,
            "similarity": sim, "reason": "+".join(reason)}


# ---------------------------------------------------------------------------
# P3-4：窗口巡检（只统计，不修改数据）
# ---------------------------------------------------------------------------
def patrol_windows(rows: Any, now: Optional[datetime.datetime] = None,
                   overdue_days: Any = 180) -> dict:
    """统计失效窗口健康度。

    rows: 可迭代 dict，键含 id / status / created_at / valid_from / valid_to，
          可带 closed_by（关窗痕迹，P3-1 ADD-only 关前驱窗时写入的 p3_closed_at）。
    返回：{windows_open, windows_closed, windows_superseded, windows_orphan,
           windows_overdue, window_issues}；
          window_issues 为异常项计数（开窗缺 valid_from、被关窗但无接续痕迹）。
    P3-4 口径修正（2026-09-26）：ADD-only 语义下"旧行关窗但 status 仍 active"
    是**正常态**（新版本行接续），故只在缺少关窗痕迹时才计为异常；
    无痕迹的存量数据（含 P3 全关库）统计结果与修正前逐位一致。
    """
    ref = now or now_utc()
    try:
        overdue = float(overdue_days or 180)
    except Exception:  # noqa: BLE001
        overdue = 180.0
    open_n = closed_n = orphan_n = overdue_n = issues = superseded_n = 0
    for row in rows or []:
        try:
            status = str(row.get("status") or "").strip().lower()
            if status and status != "active":
                continue
            vf, vt = coerce_window(row.get("valid_from"), row.get("valid_to"),
                                   row.get("created_at"))
            if is_closed(vt):
                closed_n += 1
                # 有关窗痕迹（前驱被后继接续）→ 正常；无痕迹 → 异常，需人工确认
                if str(row.get("closed_by") or "").strip():
                    superseded_n += 1
                else:
                    issues += 1
                continue
            open_n += 1
            ts = parse_ts(vf)
            if ts is None:
                issues += 1
            elif (ref - ts).total_seconds() / 86400.0 > overdue:
                overdue_n += 1
            if str(row.get("entry_type") or "").strip() == "":
                orphan_n += 1
        except Exception:  # noqa: BLE001
            continue
    return {"windows_open": open_n, "windows_closed": closed_n,
            "windows_superseded": superseded_n, "windows_orphan": orphan_n,
            "windows_overdue": overdue_n, "window_issues": issues}
