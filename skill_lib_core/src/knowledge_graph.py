"""SQLite 知识图谱 — 语义记忆层。

从 v7 KnowledgeGraph 完整迁移：实体-关系存储、关键词搜索、多跳关系查询，
替代扁平记忆，支持 conversation/experience/skill/tool/file/concept 实体。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Optional

from .semantic_index import (EmbedderRegistry, OllamaEmbedder, LSHIndex,
                             blob_to_vec, cosine, vec_to_blob)
__all__ = ["datetime_now_str", "self_echo_hit", "process_fact_hit", "govern_inject_filter", "govern_direct_ok", "KnowledgeGraph"]

logger = logging.getLogger(__name__)

# P2-2（2026-09-12）记忆内聚参数由 config 统一控制；包内相对导入优先，
# 兜底绝对导入（独立脚本/自测场景）以免破坏既有导入路径。
try:
    from .. import config
except Exception:  # noqa: BLE001
    import backend.config as config

# P3 时序重排（2026-09-26）：时序层纯函数内核 + 召回层组合逻辑（新增模块）。
# 包内相对导入优先，兜底绝对导入（独立脚本/自测场景）。
try:
    from . import temporal_graph as _p3_temporal
    from . import memory_recall as _p3_recall
except Exception:  # noqa: BLE001
    import backend.memory.temporal_graph as _p3_temporal
    import backend.memory.memory_recall as _p3_recall

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

# 低质量记忆过滤：经验库里混有 "？"、"测试"、"??????????" 这类无实义条目，
# 它们在向量空间里离任何提问都不远，会污染语义召回（实测 top3 常被噪声占据）。
# 元话语 = 模型道歉/自省式回复；落地词 = 明确产出结果，二者同时出现才保留。
_METATALK_RE = re.compile(
    r"(非常抱歉|对不起|抱歉[，,。]|我刚才的反应|认知偏差|理解错了|误解了|重新回答)")
_LANDED_RE = re.compile(
    r"(已写入|已保存|已生成|已创建|已修复|文件位于|路径[:：]|完成[，,。])")

# ---------------------------------------------------------------------------
# P0-2（2026-09-21）记忆治理：写入侧质量门（元对话 / 自指 / 指令类 + 测试口令 / 凭据）
#   - _METATALK_EXT_RE：扩展元对话句式（"我之前的喜好""您尚未提供""如果您是指"
#     "我目前没有可以分析的数据""请记住这个标识""回顾一下我们刚才"等）；
#   - _TESTTOKEN_RE：测试口令/标识（全大写连字符 token，如 MOBILE-9527、
#     REMOTE-KEY-7788、E2E-ALPHA-0919；须 len>=6 且含 2 位以上数字）；
#   - _CRED_KV_RE / _CRED_CN_RE：凭据键值（api_key / secret / password / token）
#     与中文口令表述（"口令是""密码为""密钥：""验证码是"）。
# 全部行为受 config.MEMORY_GOVERN_* 控制：MEMORY_GOVERN_ENABLED=False 一键回退
# 到治理前行为（子开关同时失效）；不改任何既有方法签名。
# ---------------------------------------------------------------------------
_METATALK_EXT_RE = re.compile(
    r"(我之前的(喜好|记忆|说法|记录)|您尚未提供|你尚未提供|如果您是指|如果你是指|"
    r"我目前没有可以分析的?数据|我没有可以分析的?数据|"
    r"回顾一下我们刚才|我们刚才(说|聊|讨论)的|"
    r"(^|[。；;！!\n])\s*(请|请你)?记住[^。；;\n]{0,12}(标识|事实|信息|编号|口令|号码)|"
    r"我是谁|你还记得我吗|我的喜好是什么|"
    # P0-2.2（2026-09-21）追加：P0-2 回归实测中仍能越过新注入线（>=0.62）的
    # 元对话/模板残渣族（如 id 303/537/536/676/585 的实测文本）。
    r"请告诉我您是指|您是指以下哪一|"
    r"我(会|将|要)立即(为您|基于|开始|进行|执行|处理|回答|给出|接续)|"
    r"(^|[。；;！!\n])\s*回答用户[一二三四1-4]个问题|"
    r"上一个话题[^。；;\n]{0,16}(卡断|断掉|断了|继续回复)|"
    r"第[一二三四五六1-6]轮对话[后之]|"
    r"(^|[：:]\s*)为了(准确|正确|更好|进一步)?(回答|提供|满足|完成|解答)|"
    r"(^|[：:]\s*)(我需要|我得)(检索|先|确认|查看|检查|读取|了解|知道)|"
    r"(^|[：:]\s*)由于这是一个|"
    r"我理解你可能对刚才|为了向你展示我的|我作为一个运行在本地的)")
_TESTTOKEN_RE = re.compile(r"\b[A-Z][A-Z0-9]{1,}(?:-[A-Z0-9]{2,})+\b")
_CRED_KV_RE = re.compile(
    r"(?i)\b(api[_-]?key|apikey|secret[_-]?key|secret|access[_-]?token|"
    r"password|passwd|pwd|token|credentials?)\b\s*[:：=]\s*\S+")
_CRED_CN_RE = re.compile(r"(口令|密码|密钥|验证码|凭据|令牌)\s*(是|为|:|：|=)\s*\S+")
# P0-2.3（2026-11-15）口令误杀收窄：_TESTTOKEN_RE 只判"全大写连字符 token"，
# 用户显式要求记住的标识（代号/暗号/编号/标识/命名为…）与真实凭据无关，
# 实测 NEBULA-093917 / E2E-ALPHA-0919 三类条目被误判为"测试口令"永久排除。
#   _MEMORY_INTENT_RE：显式记忆/标识语境词
#   _CRED_STRONG_RE：真实凭据词（出现即不可豁免，凭据过滤能力不变）
_MEMORY_INTENT_RE = re.compile(
    r"(记住|记一下|记下|请记|帮我记|别忘了|代号|暗号|编号|标识|标记|命名为|称为)")
_CRED_STRONG_RE = re.compile(
    r"(密码|口令|密钥|验证码|凭据|令牌|passwd|password|secret|token|"
    r"api[_-]?key|private[_-]?key|access[_-]?key|credential)", re.IGNORECASE)


# ---------------------------------------------------------------------------
# P3 时序重排（2026-09-26）：总闸 + 子开关判定（全部默认关闭 = 改造前行为）
#   MEMORY_P3_ENABLED=False 时所有子项一律失效，一键回退。
# ---------------------------------------------------------------------------
def _p3_on(sub: str) -> bool:
    """P3 子开关判定：主闸关闭即整体回退原行为（逐项关闭可单独灰度）。"""
    try:
        if not bool(getattr(config, "MEMORY_P3_ENABLED", False)):
            return False
        return bool(getattr(config, sub, False))
    except Exception:  # noqa: BLE001
        return False


def _p3_validity_mode() -> str:
    """P3-4 失效过滤档位：off / shadow（只统计）/ enforce（真过滤）。"""
    if not _p3_on("MEMORY_P3_VALIDITY_ENABLED"):
        return "off"
    mode = str(getattr(config, "MEMORY_P3_VALIDITY_MODE", "shadow") or "shadow").lower()
    legal = tuple(getattr(config, "MEMORY_P3_VALIDITY_MODES",
                          ("off", "shadow", "enforce")))
    return mode if mode in legal else "shadow"


def _p3_timeframe_intent(query: Any) -> bool:
    """P3-4：查询是否含"回溯历史窗口"意图（含则不放行失效过滤）。"""
    if not bool(getattr(config, "MEMORY_P3_VALIDITY_KEEP_ON_TIMEFRAME_INTENT", True)):
        return False
    try:
        return bool(_p3_temporal.timeframe_intent(query))
    except Exception:  # noqa: BLE001
        return False


def _cfg_float(name: str, default: float) -> float:
    """读取数值型配置（缺失 / 非法一律回落默认值，P3 各步共用）。"""
    try:
        return float(getattr(config, name, default))
    except Exception:  # noqa: BLE001
        return float(default)


def datetime_now_str() -> str:
    """P3 窗口时间戳：UTC 'YYYY-MM-DD HH:MM:SS'（与 SQLite datetime('now') 同口径）。"""
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _govern_enabled() -> bool:
    """P0-2 治理总开关（关闭后所有治理子项失效，行为同治理前）。"""
    try:
        return bool(getattr(config, "MEMORY_GOVERN_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


def _metatalk_hit(text: Any) -> bool:
    """P0-2：元对话 / 自指 / 指令类文本判定（旧 _METATALK_RE ∪ 扩展句式）。

    开关 MEMORY_GOVERN_METATALK_FILTER（默认 on）；总开关关闭时恒 False。
    """
    if not _govern_enabled():
        return False
    if not bool(getattr(config, "MEMORY_GOVERN_METATALK_FILTER", True)):
        return False
    s = str(text or "")
    if not s:
        return False
    return bool(_METATALK_RE.search(s) or _METATALK_EXT_RE.search(s))


def _secret_hit(text: Any) -> bool:
    """P0-2：测试口令 / 凭据类文本判定。

    命中条件（任一）：① 全大写连字符 token 且 len>=6、含 2 位以上数字
    （MOBILE-9527 / REMOTE-KEY-7788 / E2E-ALPHA-0919）；② KEY/SECRET/
    PASSWORD/TOKEN 键值对；③ 中文"口令/密码/密钥/验证码 是|为|:|= X"。
    开关 MEMORY_GOVERN_SECRET_BLOCK（默认 on）；总开关关闭时恒 False。

    P0-2.3（2026-11-15）：条件 ① 收窄——文本含显式记忆/标识语境（记住 / 代号 /
    编号 / 标识 …）且不含真实凭据词（密码 / 密钥 / token / key …）时，大写连字符
    token 属可复用事实标识而非口令，不再拦截；条件 ②③ 与凭据词判定保持无条件
    拦截，真实凭据过滤能力不变。开关 MEMORY_GOVERN_SECRET_INTENT_EXEMPT
    （默认 on），关闭即回退旧判定。
    """
    if not _govern_enabled():
        return False
    if not bool(getattr(config, "MEMORY_GOVERN_SECRET_BLOCK", True)):
        return False
    s = str(text or "")
    if not s:
        return False
    # ②③ 凭据键值对 / 中文"口令是 X"：无条件拦截（真实凭据过滤能力不变）
    if _CRED_KV_RE.search(s) or _CRED_CN_RE.search(s):
        return True
    # P0-2.3（2026-11-15）：显式记忆/标识语境 + 无真实凭据词 → 大写连字符 token
    # 视为可复用事实标识（代号/编号/测试标识），不再判为口令。开关
    # MEMORY_GOVERN_SECRET_INTENT_EXEMPT 关闭即回退旧判定（误杀复现）。
    if bool(getattr(config, "MEMORY_GOVERN_SECRET_INTENT_EXEMPT", True)) \
            and _MEMORY_INTENT_RE.search(s) and not _CRED_STRONG_RE.search(s):
        return False
    for m in _TESTTOKEN_RE.finditer(s):
        tok = m.group(0)
        if len(tok) >= 6 and re.search(r"\d{2,}", tok):
            return True
    return False


def _quality_ok(name: Any, content: Any) -> bool:
    """实体是否具备可召回的信息量。

    以**标题**为主体判断：经验条目正文一律是 "用户请求：X 处理结果：Y"，
    拿拼接正文判断会把 "？" 这种标题用长回复正文"洗白"（实测确实如此），
    所以标题本身必须可读，且不是单字符重复。

    另外剔除"元话语"条目：模型道歉/自省式回复（"非常抱歉，我之前出现了认知偏差…"）
    在向量空间里与**任何**记忆询问都高度相似（实测 0.687 挤掉正确答案），
    属于噪声；除非它同时带有明确的落地结果（已写入/已生成等）。
    """
    n = re.sub(r"[\W_]+", "", str(name or ""), flags=re.UNICODE)
    if len(n) < 4 or len(set(n)) == 1:
        return False
    c = re.sub(r"[\W_]+", "", str(content or ""), flags=re.UNICODE)
    if len(c) < 12:
        return False
    raw = str(content or "")
    # P0-2（2026-09-21）：元对话/自指（旧规则 ∪ 扩展句式）与测试口令/凭据类
    # 文本不视为可召回内容（受 MEMORY_GOVERN_* 开关控制，关闭即回退旧行为）。
    if _metatalk_hit(raw) and not _LANDED_RE.search(raw):
        return False
    if _secret_hit(raw):
        return False
    return True


# ---------------------------------------------------------------------------
# P0-2.2（2026-09-21）收口：entities 质量门回填 / 自指回声拦截 / 存量污染检索侧
# 硬排除 / 注入阈值分布自适应。全部由 config.MEMORY_GOVERN_* 子开关控制，总开关
# MEMORY_GOVERN_ENABLED 关闭时逐项回退（行为与本轮改动前一致）。
# 红线：不碰 S_c、不改 GUI 口径与落盘格式、不删除不修改任何存量数据。
# ---------------------------------------------------------------------------
# 对话沉淀类实体类型：需要完整质量门（自指回声 + 元对话 + 口令 + 信息量）
_ENTITY_GATED_TYPES = frozenset({"experience", "fact", "conversation", "chat", "memory"})
# 自指回声：纯询问式用户输入（提问本身不含知识；沉淀后自相似度 0.71~0.74 霸榜）
_ECHO_QUESTION_TAIL_RE = re.compile(r"[?？]\s*$")
_ECHO_QUESTION_WORD_RE = re.compile(
    r"(是什么|是多少|什么是|有哪些|有哪|什么|多少|怎么|如何|为什么|哪[个里些]|"
    r"谁|几点|吗|请(直接)?回答|请说明|请问)")
# 含"记录/落地/交付"意图的输入不是回声（如"记住：项目代号是 X"）→ 正常沉淀
_ECHO_KEEP_RE = re.compile(
    r"(记住|记一下|帮我记|记录|记下|存档|写入|已完成|已写入|已保存|已生成|已创建|"
    r"修复完成|配置(是|为)|位于|地址是|代号是|版本(是|为)|命名为)")
# 过程叙述句：模型自述检索/分析过程（"我检索了…""我分析了…"）不沉淀为事实
_PROCESS_FACT_RE = re.compile(
    r"^(我(先|已|会|将|正在|刚刚)?(检索|搜索|查询|分析|读取|解析|检查|扫描|调用|遍历|"
    r"回顾|重放|核对|比对|看了|查看了|确认了|找到|发现)|"
    r"(根据|依据)(检索|搜索|查询|分析|读取)?(结果|记录|日志)|"
    r"(本|这)次(检索|搜索|查询|分析|对话)|以上(检索|搜索|查询|分析))")


def self_echo_hit(text: Any) -> bool:
    """P0-2.2：自指回声判定——纯询问式输入不沉淀为记忆。

    实测（P0-2 回归）：用户问句自身被沉淀为 experience / fact（id 1165–1168），
    自相似度 0.71~0.74，会挤占召回头部。判据（命中任一即视为回声）：
    ① 整体以问号结尾；② 含疑问词且长度 <= 60（长句更可能是任务描述）。
    含"记住/记录/写入/已生成"等落地意图者例外。开关
    MEMORY_GOVERN_SELF_ECHO_FILTER（默认 on）；总开关关闭时恒 False。
    """
    if not _govern_enabled():
        return False
    if not bool(getattr(config, "MEMORY_GOVERN_SELF_ECHO_FILTER", True)):
        return False
    s = str(text or "").strip()
    if len(s) < 6:
        return False
    if _ECHO_KEEP_RE.search(s):
        return False
    if _ECHO_QUESTION_TAIL_RE.search(s):
        return True
    if len(s) <= 60 and _ECHO_QUESTION_WORD_RE.search(s):
        return True
    return False


def process_fact_hit(text: Any) -> bool:
    """P0-2.2：事实短句过程过滤——模型自述检索/分析过程的句子不沉淀为 fact。"""
    if not _govern_enabled():
        return False
    if not bool(getattr(config, "MEMORY_GOVERN_PROCESS_FACT_FILTER", True)):
        return False
    s = str(text or "").strip()
    if not s:
        return False
    return bool(_PROCESS_FACT_RE.search(s))


def _govern_digest(name: Any, content: Any) -> str:
    """P0-2.2：条目内容指纹（标题 + 正文归一化后 sha1 前 16 位），排除清单兜底用。"""
    n = re.sub(r"[\W_]+", "", str(name or ""), flags=re.UNICODE).lower()
    c = re.sub(r"[\W_]+", "", str(content or ""), flags=re.UNICODE).lower()
    return hashlib.sha1((n[:60] + "|" + c[:160]).encode("utf-8")).hexdigest()[:16]


# 存量污染检索侧硬排除清单（不删除、不修改数据，仅检索时跳过；按 mtime 热加载）
_GOVERN_EXCLUDE_CACHE: dict = {"path": None, "mtime": None,
                               "ids": {"entity": set(), "memory": set()},
                               "digests": set()}


def _govern_exclude_path() -> str:
    return str(getattr(config, "MEMORY_GOVERN_EXCLUDE_FILE", "") or "").strip()


def _govern_exclude_index() -> Optional[dict]:
    """加载排除清单；未配置 / 文件缺失 / 开关关闭时返回 None（等价不过滤）。"""
    if not _govern_enabled():
        return None
    if not bool(getattr(config, "MEMORY_GOVERN_EXCLUDE_ENABLED", True)):
        return None
    path = _govern_exclude_path()
    if not path:
        return None
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return None
    ca = _GOVERN_EXCLUDE_CACHE
    if ca.get("path") == path and ca.get("mtime") == mt:
        return ca
    ent: set = set()
    mem: set = set()
    digests: set = set()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.loads(fh.read() or "{}")
        for v in (data.get("entities") or []):
            try:
                ent.add(int(v))
            except Exception:  # noqa: BLE001
                pass
        for v in (data.get("memory_entries") or []):
            try:
                mem.add(int(v))
            except Exception:  # noqa: BLE001
                pass
        for v in (data.get("content_digests") or []):
            digests.add(str(v))
    except Exception as exc:  # noqa: BLE001
        logger.debug("治理排除清单加载失败（跳过排除）: %s", exc)
        return None
    ca.update({"path": path, "mtime": mt,
               "ids": {"entity": ent, "memory": mem}, "digests": digests})
    logger.info("P0-2.2 治理排除清单生效：entities=%d memory_entries=%d 指纹=%d",
                len(ent), len(mem), len(digests))
    return ca


def _govern_excluded(table: Any, eid: Any, name: Any = "", content: Any = "") -> bool:
    """条目是否命中存量污染排除清单（按 id 优先，内容指纹兜底）。"""
    ca = _govern_exclude_index()
    if not ca:
        return False
    tbl = "memory" if str(table or "").strip().lower() == "memory" else "entity"
    try:
        if int(eid) in ca["ids"].get(tbl, ()):
            return True
    except Exception:  # noqa: BLE001
        pass
    if ca.get("digests"):
        try:
            if _govern_digest(name, content) in ca["digests"]:
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


def _govern_block_entity(name: Any, entity_type: Any, content: Any) -> bool:
    """P0-2.2：entities 通道质量门判据（add_entity 入口使用）。

    P0-2 只给 memory_entries 通道装了质量门，entities 直写路径完全绕过——实测
    口令 token 探针落入 entities(id=5739)、用户问句自身沉淀为 experience 实体。
    覆盖：①口令/凭据类一律拒收；②对话沉淀类实体（experience/fact/conversation/
    chat/memory）叠加自指回声 + 完整 _quality_ok（元对话/信息量）；③其他类型
    （skill/tool/file/concept 等）仅拦强元对话句式，避免技能名被长度门误杀。
    开关 MEMORY_GOVERN_ENTITY_GATE（默认 on）。
    """
    if not _govern_enabled():
        return False
    if not bool(getattr(config, "MEMORY_GOVERN_ENTITY_GATE", True)):
        return False
    n = str(name or "")
    c = str(content or "")
    if _secret_hit(n + "\n" + c):
        return True
    et = str(entity_type or "").strip().lower()
    if et in _ENTITY_GATED_TYPES:
        if self_echo_hit(n) or self_echo_hit(c):
            return True
        if not _quality_ok(n, c):
            return True
    else:
        if _metatalk_hit(c) and not _LANDED_RE.search(c):
            return True
    return False


def govern_inject_filter(scores: list) -> list:
    """P0-2.2：注入阈值分布自适应判据（返回与入参等长的 bool 掩码）。

    P0-2 回归暴露的问题：bge-m3 实测分布下绝对底线 0.70 与真实得分不匹配——
    污染条目 0.7060/0.7067 越界、正常记忆 0.6036~0.6850 够不到，出现"污染 >
    正常"倒挂。改为分布自适应：候选先过质量门与排除清单，再按
    ① 绝对下限 MEMORY_GOVERN_INJECT_MIN_SCORE（0.62），或
    ② 相对头部跟随（score >= max(跟随下限 0.55, top - 余量 0.07)，且头部本身
       需过绝对下限）判定；相对分支只补"紧贴头部"的条目，兼顾正常记忆召回。
    开关 MEMORY_GOVERN_ADAPTIVE_INJECT（默认 on）；关闭时全部保留（回 P0-2 旧口径）。
    """
    n = len(scores or [])
    if n == 0:
        return []
    try:
        if not _govern_enabled():
            return [True] * n
        if not bool(getattr(config, "MEMORY_GOVERN_ADAPTIVE_INJECT", True)):
            return [True] * n
        abs_floor = float(getattr(config, "MEMORY_GOVERN_INJECT_MIN_SCORE", 0.62))
        follow_floor = float(getattr(config, "MEMORY_GOVERN_INJECT_FOLLOW_MIN_SCORE", 0.55))
        margin = float(getattr(config, "MEMORY_GOVERN_INJECT_REL_MARGIN", 0.07))
        vals = [float(s or 0.0) for s in scores]
        top = max(vals)
        anchored = top >= abs_floor
        rel_floor = max(follow_floor, top - margin)
        return [(v >= abs_floor) or (anchored and v >= rel_floor) for v in vals]
    except Exception as exc:  # noqa: BLE001
        logger.debug("注入自适应判据异常（全部保留）: %s", exc)
        return [True] * n


def govern_direct_ok(top_score: Any, scores: Optional[list] = None) -> bool:
    """P0-2.2 收口（2026-09-21）：直通返回判据（分布自适应，替代单一绝对底线）。

    P0-2 回归暴露：bge-m3 实测分布下污染条目 0.7060/0.7067 与正常记忆
    0.6036~0.6850 区间重叠，任何单一绝对线都无法同时做到"污染不直通 +
    正常可直通"。改为双分支：

    ① 绝对高置信线 MEMORY_GOVERN_DIRECT_MIN_SCORE（0.74）——命中即直通；
    ② 头部显著领先分支（仅 MEMORY_GOVERN_DIRECT_ADAPTIVE 开启时）——
       top ≥ MEMORY_GOVERN_DIRECT_REL_SCORE（0.71，取在实测污染上界
       0.7067 之上、绝对线 0.74 之下：漏网污染仍够不到，显著领先的
       0.71~0.74 正常权威记忆可直通）
       且 top − 次席 ≥ MEMORY_GOVERN_DIRECT_REL_MARGIN（0.07）
       且 top ≥ 注入绝对下限 MEMORY_GOVERN_INJECT_MIN_SCORE（0.62）。
       即"只有一条明显胜出"才允许当作原文直返；多候选并列（正常记忆
       1161=0.6846 / 1164=0.6850，差 0.0004）只注入、不直通。

    scores 为候选得分列表（含 top 自身；仅用于取次席）。总开关 / 自适应开关
    关闭时回退"单一绝对线"旧口径，行为与治理前一致。
    """
    try:
        top = float(top_score or 0.0)
    except Exception:  # noqa: BLE001
        return False
    try:
        abs_line = float(getattr(config, "MEMORY_GOVERN_DIRECT_MIN_SCORE", 0.74))
    except Exception:  # noqa: BLE001
        abs_line = 0.74
    if not _govern_enabled():
        return top >= abs_line
    if not bool(getattr(config, "MEMORY_GOVERN_DIRECT_ADAPTIVE", True)):
        return top >= abs_line
    if top >= abs_line:
        return True
    try:
        rel = float(getattr(config, "MEMORY_GOVERN_DIRECT_REL_SCORE", 0.71))
        margin = float(getattr(config, "MEMORY_GOVERN_DIRECT_REL_MARGIN", 0.07))
        inject_floor = float(getattr(config, "MEMORY_GOVERN_INJECT_MIN_SCORE", 0.62))
    except Exception:  # noqa: BLE001
        rel, margin, inject_floor = 0.71, 0.07, 0.62
    if top < max(rel, inject_floor):
        return False
    second = 0.0
    try:
        vals = sorted((float(v or 0.0) for v in (scores or [])), reverse=True)
        if len(vals) >= 2:
            second = max(vals[1], 0.0)
    except Exception:  # noqa: BLE001
        second = 0.0
    return (top - second) >= margin


def _embed_text(name: Any, content: Any) -> str:
    """构造嵌入文本：剔除 "用户请求/处理结果" 模板词。

    这些模板词出现在**每一条**记忆里，会把任意两条记忆的余弦相似度整体垫高
    （实测无关条目基线可达 0.5+），导致 top-k 被噪声挤占、真正相关的条目排不进去。
    """
    c = re.sub(r"(用户请求|处理结果)\s*[:：]", " ", str(content or ""))
    c = re.sub(r"\s+", " ", c).strip()
    n = re.sub(r"\s+", " ", str(name or "")).strip()
    return (n + "；" + c)[:2000]


def _ngrams(text: Any, n: int = 3) -> set:
    """字符 n-gram 集合（去标点/空白/小写），用于相近记忆的去重合并判定。"""
    s = re.sub(r"[\W_]+", "", str(text or "")).strip().lower()
    if len(s) < n:
        return {s} if s else set()
    return {s[i:i + n] for i in range(len(s) - n + 1)}


# ---------------------------------------------------------------------------
# P2-1（2026-09-19）L1 常驻核心记忆：layer 分层标签 + pinned 置顶 + core 块注入
# 兼容性约束：既有公开方法签名零改动（本阶段全部为新增方法 / 新增可选行为）；
# 关闭 config.MEMORY_P2_1_ENABLED 后 layer/pinned 不再写入（保持 NULL）、核心块不
# 注入，行为与 P2 Step 1 之后完全一致，等价一键回滚。
# ---------------------------------------------------------------------------
# entry_type → 默认 layer（L1 core / L2 episodic / L3 semantic / L4 procedural）
_P2_1_LAYER_BY_TYPE = {"core": "core", "experience": "episodic",
                       "fact": "semantic", "skill": "procedural"}
# 核心三块默认标签（首启为空，仅留手工录入 / 后续自动沉淀入口）
_P2_1_CORE_LABELS = {"profile": "用户画像", "goals": "长期目标", "project": "项目上下文"}
# 核心条目的 SQL 侧判定（pinned=1 或 layer='core'）；对存量 NULL 行恒为假，
# 故可直接拼进既有维护语句而不改变旧库行为
_CORE_WHERE = "(COALESCE(pinned, 0)=1 OR COALESCE(layer, '')='core')"
_NON_CORE_WHERE = "(COALESCE(pinned, 0)=0 AND COALESCE(layer, '')<>'core')"


# ---------------------------------------------------------------------------
# P1（2026-09-19）远程独立记忆域：远程/移动端会话写入 layer='remote' 的独立域；
# 本地召回与维护机制（语义召回 / 关键词检索 / 去重 / 衰减 / 归档）均显式排除该层，
# 保证"远程不污染本地"；远程条目也不参与本地维护，长期可回读。
# 关闭 config.REMOTE_MEMORY_DOMAIN_ENABLED 即一键回滚（远程恢复"不沉淀、不注入"）。
# ---------------------------------------------------------------------------
def _sql_literal(value: Any) -> str:
    """把字符串安全内联进 SQL（单引号转义），用于层名等常量。"""
    return "'" + str(value).replace("'", "''") + "'"


def _remote_layer() -> str:
    """P1：远程记忆域层标签（默认 'remote'）。"""
    try:
        v = str(getattr(config, "REMOTE_MEMORY_LAYER", "remote") or "remote").strip()
    except Exception:  # noqa: BLE001
        v = "remote"
    return v or "remote"


def _remote_domain_enabled() -> bool:
    """P1 总开关（默认 on）。关闭 = 远程既不沉淀也不回读（等同改前行为）。"""
    return bool(getattr(config, "REMOTE_MEMORY_DOMAIN_ENABLED", True))


def _exclude_remote() -> bool:
    """本地读路径是否排除远程层（开关关闭时返回 False，行为回到改前）。"""
    return _remote_domain_enabled()


def _remote_filter_sql() -> str:
    """本地召回用的远程层排除片段（开关关闭时返回空串，SQL 与改前完全一致）。"""
    if not _exclude_remote():
        return ""
    return " AND COALESCE(layer, '')<>" + _sql_literal(_remote_layer())


def _local_only_where() -> str:
    """本地维护范围：非核心且非远程层（远程域独立，不参与本地去重/衰减/归档）。"""
    return ("(COALESCE(pinned, 0)=0 AND COALESCE(layer, '')<>'core' "
            "AND COALESCE(layer, '')<>" + _sql_literal(_remote_layer()) + ")")


def _p2_1_enabled() -> bool:
    """P2-1 总开关（默认 on）。

    关闭 = 回 P2 Step 1 行为：layer/pinned 不写（保持 NULL）、核心块不注入。
    对既有读路径零影响（既有查询本就不涉及这两列）。
    """
    return bool(getattr(config, "MEMORY_P2_1_ENABLED", True))


def _default_layer(entry_type: Any) -> Optional[str]:
    """按 entry_type 推导默认 layer；未知类型返回 None（不强制打标）。"""
    mapping = getattr(config, "MEMORY_LAYER_TAGS", None) or _P2_1_LAYER_BY_TYPE
    try:
        return mapping.get(str(entry_type or "").strip().lower())
    except Exception:  # noqa: BLE001
        return _P2_1_LAYER_BY_TYPE.get(str(entry_type or "").strip().lower())


# ---------------------------------------------------------------------------
# P2-2（2026-09-19）会话归属：session_id 经既有可选参数 meta 透传写入
# memory_entries.session_id（P2 Step 1 已加列 + idx_mem_session）。
# 兼容性约束：既有公开方法签名零改动（不新增必填参数）；关闭
# config.MEMORY_P2_2_ENABLED 后不写 session_id（列保持 NULL），行为与 P2-1
# 之后完全一致，等价一键回滚。
# ---------------------------------------------------------------------------
def _p2_2_enabled() -> bool:
    """P2-2 总开关（默认 on）。关闭 = 不写会话归属（session_id 保持 NULL）。"""
    return bool(getattr(config, "MEMORY_P2_2_ENABLED", True))


def _p2_3_enabled() -> bool:
    """P2-3 关系挖掘总开关（默认 on，2026-09-20）。

    关闭后：add_entity 不建边、query_relations 走改造前旧逻辑、
    search_relations 直接返回空 —— 行为与改造前完全一致（等价一键回滚）。
    """
    try:
        return bool(getattr(config, "MEMORY_P2_3_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


def _p2_3_hops() -> int:
    """多跳召回默认跳数（越界自动收敛到 1..3）。"""
    try:
        h = int(getattr(config, "MEMORY_RELATION_HOPS", 2) or 2)
    except Exception:  # noqa: BLE001
        h = 2
    return max(1, min(3, h))


def _clean_session_id(value: Any) -> Optional[str]:
    """会话 id 归一化：去空白 + 长度上限；空值/非法返回 None（该列不写）。"""
    try:
        sid = str(value or "").strip()
    except Exception:  # noqa: BLE001
        return None
    if not sid:
        return None
    cap = int(getattr(config, "MEMORY_SESSION_ID_MAX_LEN", 128) or 128)
    return sid[:max(1, cap)]


# ---------------------------------------------------------------------------
# P2-2 补齐（2026-09-26）project_id 自动归属（工程路径口径）
#   优先级：显式 meta -> CURRENT_PROJECT_ID -> MEMORY_PROJECT_ROOT
#           -> MEMORY_PROJECT_DEFAULT -> 不写（None）
#   归一化后同一工程稳定得到同一标识；关闭 MEMORY_P2_2_PROJECT_ENABLED
#   即回到"project_id 恒为 NULL"的原行为（一键回退）。
# ---------------------------------------------------------------------------
def _p2_2_project_enabled() -> bool:
    """project_id 自动归属开关（默认 on：打标类开关，与 P2-1 layer 打标同口径）。"""
    try:
        return bool(getattr(config, "MEMORY_P2_2_PROJECT_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


def _normalize_project_id(value: Any) -> str:
    """工程路径 -> project_id 归一化：反斜杠转正斜杠、去尾斜杠、盘符小写、整体小写。

    例：<V8_ROOT>
        -> <V8_ROOT>
    非路径文本（自定义项目名）原样小写返回，保证同一工程稳定同一标识。
    """
    try:
        s = str(value or "").strip().strip('"').strip("'").strip()
    except Exception:  # noqa: BLE001
        return ""
    if not s:
        return ""
    s = s.replace("\\", "/")
    while len(s) > 1 and s.endswith("/"):
        s = s[:-1]
    if len(s) > 1 and s[1] == ":":
        s = s[0].lower() + s[1:]
    return s.lower()


def _project_root_raw() -> str:
    """工程根原始值（工程路径口径取数源）。

    MEMORY_PROJECT_ROOT 未配置（旧配置无该键）时回落本模块 BASE_DIR，保证首次
    接线即可自动归属；显式配置为空串时以配置为准（= 关闭自动归属与读侧回落）。
    """
    try:
        v = getattr(config, "MEMORY_PROJECT_ROOT", None)
    except Exception:  # noqa: BLE001
        v = None
    if v is None:
        return BASE_DIR
    try:
        return str(v or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _current_project_id() -> str:
    """读侧"当前工程标识"：CURRENT_PROJECT_ID 优先，否则回落归一化工程根。

    仅被 project 隔离档与 search_memory_scoped 消费；该档默认 off，
    故默认配置下不改变任何召回行为。
    """
    try:
        v = str(getattr(config, "CURRENT_PROJECT_ID", "") or "").strip()
    except Exception:  # noqa: BLE001
        v = ""
    if v:
        return _normalize_project_id(v)
    return _normalize_project_id(_project_root_raw())


def _project_id_from(meta: Any) -> Optional[str]:
    """按工程路径口径推导本次写入的 project_id；推导不到返回 None（列不写）。"""
    if not _p2_2_project_enabled():
        return None
    md = meta if isinstance(meta, dict) else {}
    raw = ""
    for k in ("project_id", "project_path", "project", "cwd", "workdir"):
        try:
            v = md.get(k)
        except Exception:  # noqa: BLE001
            v = None
        if v:
            raw = v
            break
    if not raw:
        try:
            raw = str(getattr(config, "CURRENT_PROJECT_ID", "") or "").strip()
        except Exception:  # noqa: BLE001
            raw = ""
    if not raw:
        raw = _project_root_raw()
    if not raw:
        try:
            raw = str(getattr(config, "MEMORY_PROJECT_DEFAULT", "") or "")
        except Exception:  # noqa: BLE001
            raw = ""
    pid = _normalize_project_id(raw)
    if not pid:
        return None
    cap = int(getattr(config, "MEMORY_PROJECT_ID_MAX_LEN", 256) or 256)
    return pid[:max(1, cap)]


# ---------------------------------------------------------------------------
# P2-2 补齐（2026-09-26）Engine 隔离：读侧引擎允许清单
#   默认（MEMORY_EMBED_PIN="" + ENFORCE=False）不产生任何 SQL 片段，
#   语义召回与改前完全一致；显式给 pin（或开 ENFORCE 绑定当前引擎）后，
#   仅允许清单引擎的向量行参与余弦计算，消除跨引擎混算的假相似。
# ---------------------------------------------------------------------------
def _engine_pin_conf() -> str:
    """配置层引擎允许清单（MEMORY_EMBED_PIN）；为空返回空串（由调用方决定是否绑定当前引擎）。"""
    try:
        return str(getattr(config, "MEMORY_EMBED_PIN", "") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _embed_allow_legacy() -> bool:
    """引擎列为空/NULL 的存量行是否放行（默认 True：不误伤历史行）。"""
    try:
        return bool(getattr(config, "MEMORY_EMBED_ALLOW_LEGACY", True))
    except Exception:  # noqa: BLE001
        return True


def _engine_filter_sql(pin: str) -> str:
    """引擎允许清单 SQL 片段；pin 为空返回空串（= 与改前 SQL 逐字一致，零影响）。"""
    if not pin:
        return ""
    ref = "COALESCE(embed_engine, '')"
    if _embed_allow_legacy():
        return " AND (" + ref + "='' OR " + ref + "=" + _sql_literal(pin) + ")"
    return " AND " + ref + "=" + _sql_literal(pin)


def _core_labels() -> dict:
    lb = getattr(config, "MEMORY_CORE_LABELS", None)
    return dict(lb) if isinstance(lb, dict) else dict(_P2_1_CORE_LABELS)


def _core_kinds() -> tuple:
    ks = getattr(config, "MEMORY_CORE_KINDS", None)
    return tuple(ks) if isinstance(ks, (list, tuple)) else ("profile", "goals", "project")


class KnowledgeGraph:
    """SQLite 知识图谱 — 语义记忆层"""

    DB_PATH = os.path.join(BASE_DIR, "memory", "knowledge_graph.db")

    def __init__(self, db_path: Optional[str] = None):
        if db_path:
            self.DB_PATH = db_path
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        # P0 语义检索：嵌入器注册表惰性创建；向量缓存按 (表, 是否含归档) 分组，
        # 以 (行数, 最大id, 向量总字节) 指纹失效。
        self._embedder: Optional[EmbedderRegistry] = None
        self._vec_cache: dict[Any, Any] = {}
        # P1-4 ANN（2026-09-15）：聚类倒排索引，指纹失效自动重建；
        # MEMORY_ANN_ENABLED 关闭时恒为 None（检索走旧版全量暴力余弦）
        self._ann_index: Optional[LSHIndex] = None
        self._ann_stamp: Optional[tuple] = None
        self._ann_rowmap: dict[int, tuple] = {}  # LSH row_key -> (table, row, seq)
        # P2-2 补齐（2026-09-26）：embed_engine 列可用性缓存（table -> bool），
        # 列缺失时读侧自动跳过引擎允许清单过滤，保证零破坏。
        self._engine_col_cache: dict = {}
        self._init_db()

    def _init_db(self) -> None:
        os.makedirs(os.path.dirname(self.DB_PATH), exist_ok=True)
        self._conn = sqlite3.connect(self.DB_PATH, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        # P1-1（2026-09-15）：显式开启外键约束（SQLite 默认关闭）。
        # 老库 relations 里混有 source_id='IRE-AGI' 这类字符串脏行，重建表后
        # 由 FK + 唯一索引在数据库层兜底，杜绝脏数据再入。
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS entities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                content TEXT,
                metadata TEXT DEFAULT '{}',
                embedding BLOB,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS relations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id INTEGER NOT NULL,
                target_id INTEGER NOT NULL,
                relation_type TEXT NOT NULL,
                weight REAL DEFAULT 1.0,
                properties TEXT DEFAULT '{}',
                created_at TEXT DEFAULT (datetime('now')),
                FOREIGN KEY (source_id) REFERENCES entities(id),
                FOREIGN KEY (target_id) REFERENCES entities(id)
            )
        """)
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_type ON entities(entity_type)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_name ON entities(name)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_rel_source ON relations(source_id)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_rel_target ON relations(target_id)")
        # 注：relations 唯一约束索引 idx_rel_unique 由 _migrate_relations()
        # 在数据清理（去重/剔脏）后的干净表上创建；此处不可提前创建，
        # 否则老库 8 行重复 derived_from 会直接触发 UNIQUE 冲突。
        # P2-2 记忆内聚（2026-09-12）：全量记忆沉淀/维护表 —— 覆盖全量历史对话
        # 与事实/经验数据（不限于 entities），含向量、权重(strength)、访问与归档状态。
        # 独立新表，不改动 entities/relations 既有结构，存量数据零破坏。
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS memory_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_type TEXT NOT NULL,
                name TEXT NOT NULL,
                content TEXT,
                source TEXT DEFAULT 'chat',
                dedup_key TEXT,
                embedding BLOB,
                embed_engine TEXT,
                strength REAL DEFAULT 1.0,
                last_access TEXT DEFAULT (datetime('now')),
                status TEXT DEFAULT 'active',
                archived_at TEXT,
                metadata TEXT DEFAULT '{}',
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_mem_type ON memory_entries(entry_type)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_mem_status ON memory_entries(status)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_mem_dedup ON memory_entries(entry_type, dedup_key)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_mem_access ON memory_entries(last_access)")
        # P2 Step 1（2026-09-19）：memory_entries 公共加列迁移（6 列 2 索引），
        # 幂等；默认 NULL / 索引 IF NOT EXISTS，存量数据零改动。
        self._migrate_p2_fields()
        # P2-2 补齐（2026-09-26）：entities 原地加 embed_engine 列（Engine 隔离），
        # 幂等；只加列、不重建表、不删行、不改存量数据。
        self._migrate_engine_isolation()
        # P3-0（2026-09-26）：valid_from / valid_to 加列确认 + 时序索引原地创建。
        # 幂等；只加列/加索引，不重建表、不删行、不改存量数据。
        self._migrate_p3_fields()
        # P4-a（2026-09-26）：演化治理底座建表（memory_snapshots /
        # memory_evolution_log）。幂等；仅 CREATE TABLE IF NOT EXISTS 两张新表，
        # 不改任何既有表结构、不加索引、不写入任何行。
        self._migrate_p4_fields()
        # V8-1（2026-10-12）：技能/模式实体表（skills/patterns）—— 技能库双份
        # 存储的知识图谱侧登记表。幂等；仅 CREATE TABLE IF NOT EXISTS 两张新表，
        # 不改任何既有表结构、不删行、不改存量数据。
        self._migrate_p5_skills_patterns()
        # P1-1（2026-09-15）：老库 relations 表迁移（去重/剔脏/加 FK + 唯一约束），幂等
        self._migrate_relations()
        self._conn.commit()

    def _migrate_p2_fields(self) -> None:
        """P2 Step 1（2026-09-19）：memory_entries 公共加列迁移（6 列 2 索引）。

        P2-1~P2-4（分层/时序/会话/项目/置顶）共用的基础列，统一在 Step 1 一次
        性补齐，避免各子项重复 ALTER。默认值均按细案取 NULL（不改变既有召回与
        写入语义，旧代码/旧查询零影响，存量 839 条零丢失）。

        幂等性：以 PRAGMA table_info 差集判断，已存在的列跳过；索引统一
        IF NOT EXISTS。重复执行无副作用、无报错。
        索引复用说明：P1-1 已建 idx_rel_unique（relations 表唯一约束），P2 不重
        建/不改动它；本方法只新建 idx_mem_pinned / idx_mem_session 两个新索引。

        回滚 SQL（SQLite >= 3.35，需先停写）：
            DROP INDEX IF EXISTS idx_mem_pinned;
            DROP INDEX IF EXISTS idx_mem_session;
            ALTER TABLE memory_entries DROP COLUMN pinned;
            ALTER TABLE memory_entries DROP COLUMN layer;
            ALTER TABLE memory_entries DROP COLUMN session_id;
            ALTER TABLE memory_entries DROP COLUMN project_id;
            ALTER TABLE memory_entries DROP COLUMN valid_from;
            ALTER TABLE memory_entries DROP COLUMN valid_to;
        （注：仅删列索引，不动数据行；memory_entries 其余列与 entities/relations
        结构均不受影响。）
        """
        try:
            with self._lock:
                cols = {row[1] for row in self._conn.execute(
                    "PRAGMA table_info('memory_entries')").fetchall()}


                wanted = (("pinned", "INTEGER"), ("layer", "TEXT"),
                          ("session_id", "TEXT"), ("project_id", "TEXT"),
                          ("valid_from", "TEXT"), ("valid_to", "TEXT"))
                for col, coltype in wanted:
                    if col not in cols:
                        self._conn.execute(
                            f"ALTER TABLE memory_entries ADD COLUMN "
                            f"{col} {coltype} DEFAULT NULL")
                        logger.info("P2 Step 1 加列：memory_entries.%s %s", col, coltype)
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_mem_pinned "
                    "ON memory_entries(pinned, layer)")
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_mem_session "
                    "ON memory_entries(session_id)")
        except Exception as exc:  # noqa: BLE001
            logger.warning("P2 Step 1 加列迁移失败（不阻断启动）: %s", exc)

    def _migrate_engine_isolation(self) -> None:
        """P2-2 补齐（2026-09-26）：Engine 隔离的原地加列迁移（幂等）。

        memory_entries.embed_engine 在建表语句中早已存在（无需加列）；
        entities 表此前没有引擎列 —— 此处原地 ALTER 加列，使 entities 向量也能
        标注来源引擎，供读侧允许清单过滤使用。

        安全性：只 ADD COLUMN（默认 ''），不重建表、不删行、不改任何存量数据；
        列已存在则跳过；失败只告警不阻断启动（读侧检测到列缺失会自动跳过引擎
        过滤，行为回到改前）。

        回滚 SQL（SQLite >= 3.35，需先停写）：
            ALTER TABLE entities DROP COLUMN embed_engine;
        """
        try:
            with self._lock:
                cols = {row[1] for row in self._conn.execute(
                    "PRAGMA table_info('entities')").fetchall()}
                if "embed_engine" not in cols:
                    self._conn.execute(
                        "ALTER TABLE entities ADD COLUMN embed_engine TEXT DEFAULT ''")
                    logger.info("P2-2 加列：entities.embed_engine TEXT DEFAULT ''")
                cols = {row[1] for row in self._conn.execute(
                    "PRAGMA table_info('entities')").fetchall()}
                self._engine_col_cache["entity"] = "embed_engine" in cols
        except Exception as exc:  # noqa: BLE001
            logger.warning("P2-2 entities 引擎列迁移失败（不阻断启动）: %s", exc)
            self._engine_col_cache["entity"] = False

    def _engine_col_ok(self, table: str) -> bool:
        """embed_engine 列是否可用（缺失即读侧跳过引擎过滤，零破坏降级）。"""
        try:
            cache = getattr(self, "_engine_col_cache", None)
            if not isinstance(cache, dict):
                cache = {}
                self._engine_col_cache = cache
            if table in cache:
                return bool(cache[table])
            name = "entities" if table == "entity" else "memory_entries"
            if self._conn is None:
                return False
            ok = any(row[1] == "embed_engine" for row in self._conn.execute(
                f"PRAGMA table_info('{name}')").fetchall())
            cache[table] = bool(ok)
            return bool(ok)
        except Exception:  # noqa: BLE001
            return False

    def _embed_pin_engine(self) -> str:
        """读侧生效的引擎允许清单（空串 = 不过滤，SQL 与改前逐字一致）。

        MEMORY_EMBED_PIN 显式指定优先；为空且 MEMORY_EMBED_PIN_ENFORCE=True 时
        隐式绑定当前嵌入器 model（等价"只和自己的引擎比"）；两者皆默认
        （"" + False）时不产生任何过滤片段 —— 一键回退原行为。
        """
        pin = _engine_pin_conf()
        if pin:
            return pin
        try:
            enforce = bool(getattr(config, "MEMORY_EMBED_PIN_ENFORCE", False))
        except Exception:  # noqa: BLE001
            enforce = False
        if not enforce:
            return ""
        try:
            return str(getattr(self.get_embedder(), "model", "") or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    # ------------------------------------------------------------------
    # V8-1（2026-10-12）：技能/模式实体表 —— 技能库双份存储的图谱登记侧。
    # 表：skills(name, kind, summary, tags, source, content, meta_json, ts)
    #      patterns(name, pattern, summary, tags, source, meta_json, ts)
    # 幂等：仅 CREATE TABLE IF NOT EXISTS；注册按 (name) 判重 upsert。
    # ------------------------------------------------------------------
    def _migrate_p5_skills_patterns(self) -> None:
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS skills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                kind TEXT DEFAULT 'skill',
                summary TEXT,
                tags TEXT DEFAULT '[]',
                source TEXT DEFAULT 'disk',
                content TEXT,
                meta_json TEXT DEFAULT '{}',
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS patterns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                pattern TEXT,
                summary TEXT,
                tags TEXT DEFAULT '[]',
                source TEXT DEFAULT 'manual',
                meta_json TEXT DEFAULT '{}',
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_skills_kind ON skills(kind)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_patterns_name ON patterns(name)")
        self._conn.commit()

    def register_skill_edge(self, name: str, summary: str = "",
                            tags: Optional[list] = None,
                            source: str = "disk",
                            content: str = "") -> int:
        """登记技能表条目（幂等 upsert，按 name 判重）；返回 id。"""
        n = str(name or "").strip()
        if not n:
            return 0
        tags = [str(t) for t in (tags or []) if str(t).strip()]
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM skills WHERE name=?", (n,)).fetchone()
            if row:
                eid = int(row[0])
                self._conn.execute(
                    "UPDATE skills SET summary=?, tags=?, source=?, content=?, "
                    "updated_at=datetime('now') WHERE id=?",
                    (str(summary or ""), json.dumps(tags, ensure_ascii=False),
                     str(source or "disk"), str(content or ""), eid))
                self._conn.commit()
            else:
                cur = self._conn.execute(
                    "INSERT INTO skills (name, summary, tags, source, content) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (n, str(summary or ""), json.dumps(tags, ensure_ascii=False),
                     str(source or "disk"), str(content or "")))
                self._conn.commit()
                eid = int(cur.lastrowid)
        return eid

    def register_pattern_edge(self, name: str, pattern: str = "",
                              summary: str = "", tags: Optional[list] = None,
                              source: str = "manual") -> int:
        """登记模式表条目（幂等 upsert，按 name 判重）；返回 id。"""
        n = str(name or "").strip()
        if not n:
            return 0
        tags = [str(t) for t in (tags or []) if str(t).strip()]
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM patterns WHERE name=?", (n,)).fetchone()
            if row:
                eid = int(row[0])
                self._conn.execute(
                    "UPDATE patterns SET pattern=?, summary=?, tags=?, source=?, "
                    "updated_at=datetime('now') WHERE id=?",
                    (str(pattern or ""), str(summary or ""),
                     json.dumps(tags, ensure_ascii=False), str(source or "manual"),
                     eid))
                self._conn.commit()
            else:
                cur = self._conn.execute(
                    "INSERT INTO patterns (name, pattern, summary, tags, source) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (n, str(pattern or ""), str(summary or ""),
                     json.dumps(tags, ensure_ascii=False), str(source or "manual")))
                self._conn.commit()
                eid = int(cur.lastrowid)
        return eid

    def search_skills_table(self, query: str, limit: int = 20,
                            kind: Optional[str] = None) -> list[dict]:
        """技能表检索（name/summary/content LIKE 精确匹配，防注入）。"""
        q = f"%{str(query or '').strip()}%"
        sql = ("SELECT id, name, kind, summary, tags, source, content, "
               "created_at FROM skills WHERE (name LIKE ? OR summary LIKE ? "
               "OR content LIKE ?)")
        params: list[Any] = [q, q, q]
        if kind:
            sql += " AND kind=?"
            params.append(str(kind))
        sql += " ORDER BY name LIMIT ?"
        params.append(int(limit))
        rows = self._conn.execute(sql, params).fetchall()
        return [{"id": int(r[0]), "name": r[1], "kind": r[2], "summary": r[3],
                 "tags": r[4], "source": r[5], "content": r[6],
                 "created_at": r[7]} for r in rows]

    def search_patterns_table(self, query: str, limit: int = 20) -> list[dict]:
        """模式表检索（name/pattern/summary LIKE 精确匹配，防注入）。"""
        q = f"%{str(query or '').strip()}%"
        rows = self._conn.execute(
            "SELECT id, name, pattern, summary, tags, source, created_at "
            "FROM patterns WHERE (name LIKE ? OR pattern LIKE ? OR summary LIKE ?) "
            "ORDER BY name LIMIT ?", (q, q, q, int(limit))).fetchall()
        return [{"id": int(r[0]), "name": r[1], "pattern": r[2], "summary": r[3],
                 "tags": r[4], "source": r[5], "created_at": r[6]} for r in rows]

    def _migrate_relations(self) -> None:
        """P1-1（2026-09-15）：relations 表迁移——清理重复/脏行并加固约束。

        老库 9 行：8 行重复 derived_from(source_id=1→target_id=2) + 1 行脏数据
        （source_id='IRE-AGI' 字符串非实体 id，外键未强制故混入）。
        SQLite 加 FK/唯一约束需重建表，流程：检测唯一索引 → 不存在则整表迁移
        （DISTINCT 去重 + 外键有效性过滤 + 重建 + 唯一索引），幂等可重入；
        迁移在本连接事务内，失败整体回滚，不阻断启动。

        FIX-DEFECT4（2026-10-06）四根因收口：
          a) 唯一索引探测恒假 —— PRAGMA index_list 的行是
             (seq, name, unique, origin, partial)，索引名在 row[1]；原实现用
             row[0]（seq 序号）与名字比较恒为 False，导致每次都重跑迁移。
          b) DDL 不在显式事务内 —— SQLite 的 CREATE/DROP 会隐式提交，原实现
             失败后 rollback() 回滚不了已落盘的 DDL，留下半成品状态。
          c) 残留暂存表未清理 —— 上次失败遗留的 relations_p1_migrate 会让 CTAS
             报 "table ... already exists"，迁移从此永久失败（现网实测残留 2177 行）。
          d) properties 取值不确定 —— GROUP BY 之外的裸列在 SQLite 中取"任意行"，
             同键多行时结果不稳定；改为按 weight DESC, id ASC 取同键代表行。
        """
        stage = "init"
        try:
            has_unique = any(
                row[1] == "idx_rel_unique" for row in
                self._conn.execute("PRAGMA index_list('relations')").fetchall())
            if has_unique:
                return
            with self._lock:
                if self._conn.in_transaction:
                    self._conn.commit()
                # FIX-DEFECT4(b)：显式事务把"建暂存 → 重建 → 回灌 → 建索引"
                # 收敛为一个原子单元，失败整体回滚。
                stage = "begin_immediate"
                self._conn.execute("BEGIN IMMEDIATE")
                # FIX-DEFECT4(c)：先清掉历史失败遗留的暂存表
                stage = "drop_stale_staging"
                self._conn.execute("DROP TABLE IF EXISTS relations_p1_migrate")
                # 1) 暂存干净数据：按 (source_id, target_id, relation_type) 去重，
                #    并剔除 source/target 不是有效实体 id 的脏行；
                #    properties 确定性取同键内 weight 最大（并列取 id 最小）的行。
                stage = "build_staging"
                self._conn.execute("""
                    CREATE TABLE relations_p1_migrate AS
                    SELECT source_id, target_id, relation_type,
                           MAX(weight) AS weight,
                           (SELECT r2.properties FROM relations r2
                             WHERE r2.source_id = r1.source_id
                               AND r2.target_id = r1.target_id
                               AND r2.relation_type = r1.relation_type
                             ORDER BY r2.weight DESC, r2.id ASC
                             LIMIT 1) AS properties,
                           MAX(created_at) AS created_at
                    FROM relations r1
                    WHERE source_id IN (SELECT id FROM entities)
                      AND target_id IN (SELECT id FROM entities)
                    GROUP BY source_id, target_id, relation_type
                """)
                # 2) 重建正式表（带 FK 约束）
                stage = "rebuild_relations"
                self._conn.execute("DROP TABLE relations")
                self._conn.execute("""
                    CREATE TABLE relations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        source_id INTEGER NOT NULL,
                        target_id INTEGER NOT NULL,
                        relation_type TEXT NOT NULL,
                        weight REAL DEFAULT 1.0,
                        properties TEXT DEFAULT '{}',
                        created_at TEXT DEFAULT (datetime('now')),
                        FOREIGN KEY (source_id) REFERENCES entities(id),
                        FOREIGN KEY (target_id) REFERENCES entities(id)
                    )
                """)
                self._conn.execute("""
                    INSERT INTO relations (source_id, target_id, relation_type,
                                           weight, properties, created_at)
                    SELECT source_id, target_id, relation_type,
                           weight, properties, created_at
                    FROM relations_p1_migrate
                """)
                stage = "drop_staging"
                self._conn.execute("DROP TABLE relations_p1_migrate")
                # 3) 重建索引（含唯一约束）
                stage = "create_indexes"
                self._conn.execute("CREATE INDEX idx_rel_source ON relations(source_id)")
                self._conn.execute("CREATE INDEX idx_rel_target ON relations(target_id)")
                self._conn.execute("""
                    CREATE UNIQUE INDEX idx_rel_unique
                    ON relations(source_id, target_id, relation_type)
                """)
                stage = "commit"
                self._conn.commit()
                logger.info("relations 表迁移完成：去重 + 剔脏 + FK/唯一约束已生效")
        except Exception as exc:  # noqa: BLE001
            # 迁移失败不得阻断启动；显式事务已回滚，旧表结构与数据保持原样。
            # 这里补 stage 追踪与 ERROR 级日志，避免原实现的静默吞错（缺陷④根因之一）。
            logger.error("relations 表迁移失败（stage=%s，已回滚，不影响主链路）: %s",
                         stage, exc, exc_info=True)
            try:
                self._conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            # FIX-DEFECT4(c-2)：失败兜底清理本次可能残留的暂存表，
            # 避免下次启动被它顶住而永久无法迁移。
            try:
                self._conn.execute("DROP TABLE IF EXISTS relations_p1_migrate")
                self._conn.commit()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------
    # P0-2.2（2026-09-21）治理收口：实例侧包装（与模块级判据同源，供 cognitive 复用）
    # ------------------------------------------------------------------
    def govern_self_echo(self, text: Any) -> bool:
        """自指回声判定（同一判据）。"""
        return self_echo_hit(text)

    def govern_inject_mask(self, scores: list) -> list:
        """注入阈值分布自适应掩码（同一判据）。"""
        return govern_inject_filter(scores)

    def govern_direct_gate(self, top_score: Any, scores: Optional[list] = None) -> bool:
        """直通返回判据（同一判据，供 cognitive 复用）。"""
        return govern_direct_ok(top_score, scores)

    def govern_block_entity(self, name: Any, entity_type: Any, content: Any) -> bool:
        """entities 通道质量门判定（同一判据）。"""
        return _govern_block_entity(name, entity_type, content)

    def add_entity(self, name: str, entity_type: str, content: str = "",
                   metadata: Optional[dict] = None) -> int:
        """添加实体，返回 id；已存在则更新。

        P2-3（2026-09-20）：落库后追加"写入即链接"（同步补建关系边），
        由 config.MEMORY_P2_3_ENABLED 控制；关闭时本方法行为与改造前
        逐字节一致（不建边、不额外查询）。**签名零改动**。
        """
        # P0-2.2（2026-09-21）：entities 通道质量门回填 —— 治理前 add_entity 无任何
        # 质量门，测试口令/凭据与自指回声可经经验实体直写路径落库（实测 id=5739）。
        # 命中判据时不写入：同名实体若已存在则返回其既有 id（既有内容保持不变，
        # 避免调用方拿到 0 后写坏关系边），否则返回 0（与"未落库"语义一致）。
        if self.govern_block_entity(name, entity_type, content):
            logger.info("P0-2.2 entities 质量门拦截：type=%s name=%s",
                        entity_type, str(name)[:40])
            try:
                with self._lock:
                    row = self._conn.execute(
                        "SELECT id FROM entities WHERE name=? AND entity_type=?",
                        (name, entity_type)).fetchone()
                if row:
                    return int(row[0])
            except Exception as exc:  # noqa: BLE001
                logger.debug("entities 质量门回查失败: %s", exc)
            return 0
        with self._lock:
            cur = self._conn.execute(
                "SELECT id FROM entities WHERE name=? AND entity_type=?", (name, entity_type))
            row = cur.fetchone()
            if row:
                eid = int(row[0])
                self._conn.execute(
                    "UPDATE entities SET content=?, metadata=?, updated_at=datetime('now') WHERE id=?",
                    (content, json.dumps(metadata or {}, ensure_ascii=False), eid))
                self._conn.commit()
            else:
                cur = self._conn.execute(
                    "INSERT INTO entities (name, entity_type, content, metadata) VALUES (?, ?, ?, ?)",
                    (name, entity_type, content, json.dumps(metadata or {}, ensure_ascii=False)))
                self._conn.commit()
                eid = int(cur.lastrowid)
        self._link_after_write(eid, name, entity_type, content)
        return eid

    def _link_after_write(self, entity_id: int, name: str, entity_type: str,
                          content: Any = "") -> int:
        """P2-3（2026-09-20）写入即链接：实体落库后同步补建关系边。

        即时通道（零向量依赖，不阻塞主写入链路）：共现边 co_occurs +
        技能领域边 in_domain。异常只记 debug 日志，绝不抛出、绝不影响
        写入返回值。开关关闭时直接返回 0（等价改造前行为）。
        """
        if not _p2_3_enabled():
            return 0
        try:
            from .relation_miner import link_new_entity
            return int(link_new_entity(self._conn, int(entity_id), str(name),
                                       str(entity_type), str(content or "")) or 0)
        except Exception as exc:  # noqa: BLE001
            logger.debug("写入即链接跳过(%s): %s", name, exc)
            return 0

    def add_relation(self, source_id: int, target_id: int, relation_type: str,
                     weight: float = 1.0) -> int:
        """添加关系"""
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO relations (source_id, target_id, relation_type, weight) "
                "VALUES (?, ?, ?, ?)",
                (source_id, target_id, relation_type, weight))
            self._conn.commit()
            return cur.lastrowid

    def search_entities(self, query: str, entity_type: Optional[str] = None,
                        limit: int = 20) -> list[dict]:
        """关键词搜索实体"""
        with self._lock:
            if entity_type:
                cur = self._conn.execute(
                    "SELECT id, name, entity_type, content, metadata, created_at FROM entities "
                    "WHERE entity_type=? AND (name LIKE ? OR content LIKE ?) "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (entity_type, f"%{query}%", f"%{query}%", limit))
            else:
                cur = self._conn.execute(
                    "SELECT id, name, entity_type, content, metadata, created_at FROM entities "
                    "WHERE name LIKE ? OR content LIKE ? "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (f"%{query}%", f"%{query}%", limit))
            return [dict(zip(["id", "name", "entity_type", "content", "metadata", "created_at"], row))
                    for row in cur.fetchall()]

    def query_relations(self, entity_id: int, hops: int = 1,
                        limit: int = 0) -> list[dict]:
        """查询实体的关联（支持多跳）。

        P2-3 修复（2026-09-20）：原实现把 **relations.id** 当作下一跳的
        entity id 继续查询（`next_ids.append(r_id)`），第二跳起实际查的是
        "id 等于这些关系 id 的实体"，多跳形同失效；且返回值不含
        source_id/target_id，调用方无法自行沿边继续扩展。

        现实现（同一签名）：SELECT 补齐 r.source_id / r.target_id 及两端
        entity_type；下一跳取"除起点外的另一端点实体 id"；seen 按 **关系 id**
        去重、visited 按 **实体 id** 去重，hops>=2 真实可用。
        返回字段向后兼容：原 5 个字段（id/source_name/target_name/
        relation_type/weight）全部保留，仅**新增** source_id/target_id/
        source_type/target_type/hop，不破坏既有调用方。
        关闭 MEMORY_P2_3_ENABLED 时走改造前旧逻辑（等价一键回滚）。

        [WGH-PERF-GATE 2026-11-08] 新增可选 ``limit``（0 = 不限，保持旧行为）。
        根因：search_hybrid 的关系通道以 ``limit=8`` 调用本函数，而本函数原签名
        只接受 (entity_id, hops)，导致每次调用抛 TypeError 并被调用方
        ``except Exception`` 静默吞掉 —— 关系通道在三路 RRF 中**永久 0 票**。
        这正是"调 w_relation / hops 完全无效果"的机制性原因（实测 13 题
        top6 共 78 个位置，relation 票数恒为 0）。补上 limit 后通道才能出票。
        """
        if not _p2_3_enabled():
            return self._query_relations_legacy(entity_id, hops)
        with self._lock:
            results: list[dict] = []
            seen_rel: set = set()
            visited = {int(entity_id)}
            current = [int(entity_id)]
            for hop in range(1, max(1, int(hops)) + 1):
                if not current:
                    break
                placeholders = ",".join("?" * len(current))
                cur = self._conn.execute(
                    f"SELECT r.id, s.name, t.name, r.relation_type, r.weight, "
                    f"r.source_id, r.target_id, s.entity_type, t.entity_type "
                    f"FROM relations r "
                    f"JOIN entities s ON r.source_id=s.id "
                    f"JOIN entities t ON r.target_id=t.id "
                    f"WHERE r.source_id IN ({placeholders}) OR r.target_id IN ({placeholders})",
                    current + current)
                next_ids: list[int] = []
                for row in cur.fetchall():
                    (rid, sname, tname, rtype, rweight,
                     sid, tid, stype, ttype) = row
                    if rid in seen_rel:
                        continue
                    seen_rel.add(rid)
                    results.append({
                        "id": rid, "source_name": sname, "target_name": tname,
                        "relation_type": rtype, "weight": rweight,
                        "source_id": int(sid), "target_id": int(tid),
                        "source_type": stype, "target_type": ttype, "hop": hop})
                    other = int(tid) if int(sid) in visited else int(sid)
                    if other not in visited:
                        next_ids.append(other)
                for eid in next_ids:
                    visited.add(eid)
                current = next_ids
            # [WGH-PERF-GATE 2026-11-08] 可选上限（limit=0/None 时保持旧行为）
            if limit and int(limit) > 0:
                results = results[:int(limit)]
            return results

    def _query_relations_legacy(self, entity_id: int, hops: int = 1) -> list[dict]:
        """P2-3 关闭时保留的改造前原始实现（逐字保留，作为回滚基线）。"""
        with self._lock:
            results = []
            seen = {entity_id}
            current = [entity_id]
            for _ in range(hops):
                if not current:
                    break
                placeholders = ",".join("?" * len(current))
                cur = self._conn.execute(
                    f"SELECT r.id, s.name as source_name, t.name as target_name, "
                    f"r.relation_type, r.weight FROM relations r "
                    f"JOIN entities s ON r.source_id=s.id "
                    f"JOIN entities t ON r.target_id=t.id "
                    f"WHERE r.source_id IN ({placeholders}) OR r.target_id IN ({placeholders})",
                    current + current)
                next_ids = []
                for row in cur.fetchall():
                    r = dict(zip(["id", "source_name", "target_name", "relation_type", "weight"], row))
                    r_id = r["id"]
                    if r_id in seen:
                        continue
                    seen.add(r_id)
                    results.append(r)
                    next_ids.append(r_id)
                current = next_ids
            return results

    def search_relations(self, query: str, limit: int = 10,
                         hops: Optional[int] = None,
                         min_score: Optional[float] = None) -> list[dict]:
        """关系增强召回（P2-3 新增，2026-09-20）：向量种子 → 沿边多跳扩散 → 合并排序。

        与 search_semantic / search_hybrid 的差异：召回集合不再只由"文本像"
        决定，还会带上与种子**存在真实关系**的邻居节点（共现 / 同源 /
        同领域 / 语义近邻），把孤立节点重新接回可检索面——这正是"多跳召回"
        的落点：query→种子节点→沿关系边走 1~N 跳→邻居节点。

        返回每项附 via / hop / seed / rank 字段，可审计召回路径；
        score = 种子分 × hop 衰减系数（1 跳 0.95 / 2 跳 0.75 / 3 跳 0.5），
        种子与邻居按同一分数轴混排——既保证直接命中优先，也让关系邻居
        （via=co_occurs / similar_to / in_domain / same_source）有展示位。
        开关 MEMORY_P2_3_ENABLED=False 时返回 []（该方法为新增，不影响旧行为）。
        """
        if not _p2_3_enabled():
            return []
        q = str(query or "").strip()
        if len(q) < 2:
            return []
        k = max(1, int(limit))
        h = int(hops) if hops else _p2_3_hops()
        ms = float(min_score if min_score is not None
                   else getattr(config, "SEMANTIC_MIN_SCORE", 0.35))
        seeds = self.search_semantic(q, limit=max(1, k // 2), min_score=ms)
        # 关系锚点补充：查询词拆词后按名称/内容精确命中实体（走既有
        # search_entities，纯 SQL LIKE，零嵌入开销），保证"关系通道"一定
        # 有落点——避免语义种子全部落在 memory_entries 侧（两表 id 空间
        # 不同）时关系扩展完全空转。
        anchor_ids: set = set()
        anchor_cap = max(1, k // 2)
        for w in self._query_terms(q):
            if len(anchor_ids) >= anchor_cap:
                break
            try:
                got = self.search_entities(w, limit=3)
            except Exception:  # noqa: BLE001
                got = []
            for e in got:
                if len(anchor_ids) >= anchor_cap:
                    break
                eid = int(e.get("id") or 0)
                if eid > 0 and eid not in anchor_ids:
                    anchor_ids.add(eid)
                    seeds.append({"id": eid, "name": e.get("name"),
                                  "entity_type": e.get("entity_type"),
                                  "content": e.get("content"),
                                  "score": 0.99, "source": "semantic"})
        if not seeds:
            return []
        per_seed = int(getattr(config, "MEMORY_RELATION_EXPAND_PER_SEED", 6) or 6)
        merged: dict = {}
        for rank, s in enumerate(seeds):
            sid = int(s.get("id") or 0)
            score = float(s.get("score") or 0.0)
            is_entity = (s.get("source") == "semantic")
            # 两个 id 空间互不相通（entities.id vs memory_entries.id），
            # 故实体种子用 node: 前缀、记忆种子用 mem: 前缀，避免撞号。
            if sid > 0:
                merged[("node:%d" if is_entity else "mem:%d") % sid] = {
                    "id": sid, "name": s.get("name"),
                    "entity_type": s.get("entity_type"),
                    "content": s.get("content"), "score": round(score, 4),
                    "via": "seed", "hop": 0, "seed": s.get("name"), "rank": rank}
            # 扩展种子：实体直接用自身 id；记忆条目按名称映射到同名实体
            seed_eid = sid if is_entity else self._entity_id_by_name(s.get("name"))
            if seed_eid <= 0:
                continue
            try:
                rels = self.query_relations(seed_eid, hops=h)
            except Exception as exc:  # noqa: BLE001
                logger.debug("关系扩展失败(%s): %s", seed_eid, exc)
                continue
            taken = 0
            for r in rels:
                if taken >= per_seed:
                    break
                if int(r.get("source_id") or 0) == seed_eid:
                    oid, oname, otype = (r.get("target_id"), r.get("target_name"),
                                         r.get("target_type"))
                else:
                    oid, oname, otype = (r.get("source_id"), r.get("source_name"),
                                         r.get("source_type"))
                oid = int(oid or 0)
                if oid <= 0 or oid == seed_eid:
                    continue
                hop = int(r.get("hop") or 1)
                cand = {"id": oid, "name": oname, "entity_type": otype,
                        "content": "", "score": round(
                            score * {1: 0.95, 2: 0.75}.get(hop, 0.5), 4),
                        "via": str(r.get("relation_type") or "relation"), "hop": hop,
                        "seed": s.get("name"), "rank": rank}
                key = f"node:{oid}"
                prev = merged.get(key)
                if prev is None or prev["score"] < cand["score"]:
                    merged[key] = cand
                taken += 1
        ranked = sorted(merged.values(), key=lambda x: (-x["score"], x["rank"]))
        return ranked[:k]

    def _query_terms(self, query: str) -> list[str]:
        """查询拆词（P2-3 辅助）：按空白/中英标点切分，保留长度 >= 2 的词。

        仅用于关系锚点匹配，不改变任何既有检索方法的分词行为。
        无有效词时回退整串（长度 >= 2）。
        """
        parts = re.split(r"[\s,，。;；、/|:：!！?？\-_]+", str(query or "").strip())
        terms = [p for p in parts if len(p) >= 2]
        if not terms:
            q = str(query or "").strip()
            terms = [q] if len(q) >= 2 else []
        return terms[:6]

    def _entity_id_by_name(self, name: Any) -> int:
        """按名称取实体 id（P2-3 辅助：记忆条目 → 同名实体 的扩展入口）。

        不改任何既有方法签名；查不到返回 0（调用方跳过扩展）。
        多条同名时取 id 最小者，保证可复现。
        """
        n = str(name or "").strip()
        if not n:
            return 0
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT id FROM entities WHERE name=? ORDER BY id LIMIT 1",
                    (n,)).fetchone()
            return int(row[0]) if row else 0
        except Exception:  # noqa: BLE001
            return 0

    def relation_stats(self) -> dict:
        """关系图谱统计（P2-3 新增，2026-09-20）：总量 / 分类型 / 孤立节点 / 平均出度。"""
        with self._lock:
            total = int(self._conn.execute(
                "SELECT COUNT(*) FROM relations").fetchone()[0])
            by_type = {str(t): int(c) for t, c in self._conn.execute(
                "SELECT relation_type, COUNT(*) FROM relations "
                "GROUP BY relation_type ORDER BY COUNT(*) DESC").fetchall()}
            ent = int(self._conn.execute(
                "SELECT COUNT(*) FROM entities").fetchone()[0])
            linked = int(self._conn.execute(
                "SELECT COUNT(*) FROM (SELECT source_id AS i FROM relations "
                "UNION SELECT target_id FROM relations)").fetchone()[0])
            avg_deg = self._conn.execute(
                "SELECT AVG(c) FROM (SELECT COUNT(*) AS c FROM relations "
                "GROUP BY source_id)").fetchone()[0]
        return {"relations_total": total, "by_type": by_type,
                "entities_total": ent, "linked_nodes": linked,
                "isolated_nodes": max(0, ent - linked),
                "avg_out_degree": round(float(avg_deg or 0.0), 3)}

    def get_entity(self, entity_id: int) -> Optional[dict]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT id, name, entity_type, content, metadata, created_at FROM entities WHERE id=?",
                (entity_id,))
            row = cur.fetchone()
            if not row:
                return None
            return dict(zip(["id", "name", "entity_type", "content", "metadata", "created_at"], row))

    # ==================================================================
    # P0 语义检索（2026-09-10）：向量召回 + 关键词混合
    # 改造前 embedding 列 241 条全为 NULL，检索只有 LIKE 子串。
    # ==================================================================
    def get_embedder(self) -> EmbedderRegistry:
        """惰性创建可插拔嵌入器注册表（Ollama bge-m3 → 本地哈希，可配置策略）。"""
        if self._embedder is None:
            self._embedder = EmbedderRegistry()
        return self._embedder

    def update_embedding(self, entity_id: int, blob: bytes) -> None:
        """写入单条实体的向量（BLOB）。"""
        with self._lock:
            self._conn.execute(
                "UPDATE entities SET embedding=? WHERE id=?", (blob, entity_id))
            self._conn.commit()

    def update_embedding_row(self, table: str, row_id: int, blob: bytes) -> None:
        """写入向量，支持 entities(entity) 与 memory_entries(memory) 两表。

        P2-2 补齐（2026-09-26）：entities 分支同步把当前嵌入器 model 写入
        embed_engine（Engine 隔离的写入侧标注来源）；列缺失时自动退回不带引擎
        列的旧 SQL，行为与改前一致（零破坏）。
        """
        _eng = str(getattr(self.get_embedder(), "model", "local") or "local")
        with self._lock:
            if table == "memory":
                self._conn.execute(
                    "UPDATE memory_entries SET embedding=?, embed_engine=?, "
                    "updated_at=datetime('now') WHERE id=?",
                    (blob, _eng, row_id))
            elif self._engine_col_ok("entity"):
                self._conn.execute(
                    "UPDATE entities SET embedding=?, embed_engine=? WHERE id=?",
                    (blob, _eng, row_id))
            else:
                self._conn.execute(
                    "UPDATE entities SET embedding=? WHERE id=?", (blob, row_id))
            self._conn.commit()

    def reset_embeddings(self) -> int:
        """清空全部向量，触发按新嵌入策略重算（换模型或改文本构造时用）。

        P2-2 补齐（2026-09-26）：entities 同步清空 embed_engine 标注，与
        memory_entries 保持一致（避免重算前残留旧引擎标号）；列缺失时退回旧
        SQL，行为与改前一致。
        """
        with self._lock:
            if self._engine_col_ok("entity"):
                c1 = self._conn.execute(
                    "UPDATE entities SET embedding=NULL, embed_engine=NULL")
            else:
                c1 = self._conn.execute("UPDATE entities SET embedding=NULL")
            c2 = self._conn.execute("UPDATE memory_entries SET embedding=NULL, embed_engine=NULL")
            self._conn.commit()
            n = (c1.rowcount or 0) + (c2.rowcount or 0)
        self._vec_cache.clear()
        return n

    def count_pending_embeddings(self) -> int:
        """返回尚未生成向量的实体数。"""
        with self._lock:
            cur = self._conn.execute(
                "SELECT COUNT(*) FROM entities "
                "WHERE embedding IS NULL OR LENGTH(embedding)=0")
            return int(cur.fetchone()[0])

    def count_pending_embeddings_all(self) -> int:
        """返回尚未生成向量的总数（entities + memory_entries active）。"""
        n = 0
        try:
            n += int(self._conn.execute(
                "SELECT COUNT(*) FROM entities "
                "WHERE embedding IS NULL OR LENGTH(embedding)=0").fetchone()[0])
        except Exception:  # noqa: BLE001
            pass
        try:
            n += int(self._conn.execute(
                "SELECT COUNT(*) FROM memory_entries "
                "WHERE status='active' AND (embedding IS NULL OR LENGTH(embedding)=0)"
            ).fetchone()[0])
        except Exception:  # noqa: BLE001
            pass
        return n

    def fetch_pending_embeddings(self, limit: int = 16) -> list[tuple[int, str]]:
        """取待补向量的实体 [(id, 用于嵌入的文本)]，优先最新写入的。"""
        with self._lock:
            cur = self._conn.execute(
                "SELECT id, name, content FROM entities "
                "WHERE embedding IS NULL OR LENGTH(embedding)=0 "
                "ORDER BY id DESC LIMIT ?", (int(limit),))
            rows = []
            for eid, name, content in cur.fetchall():
                text = _embed_text(name, content)
                rows.append((int(eid), text))
            return rows

    def fetch_pending_embeddings_all(self, limit: int = 16) -> list[tuple[str, int, str]]:
        """取待补向量行 [(表 'memory'/'entity', id, 嵌入文本)]，memory 优先。"""
        limit = int(limit)
        rows: list[tuple[str, int, str]] = []
        with self._lock:
            cur = self._conn.execute(
                "SELECT id, name, content FROM memory_entries "
                "WHERE status='active' AND (embedding IS NULL OR LENGTH(embedding)=0) "
                "ORDER BY id DESC LIMIT ?", (limit,))
            for mid, name, content in cur.fetchall():
                rows.append(("memory", int(mid), _embed_text(name, content)))
            if len(rows) < limit:
                cur = self._conn.execute(
                    "SELECT id, name, content FROM entities "
                    "WHERE embedding IS NULL OR LENGTH(embedding)=0 "
                    "ORDER BY id DESC LIMIT ?", (limit - len(rows),))
                for eid, name, content in cur.fetchall():
                    rows.append(("entity", int(eid), _embed_text(name, content)))
        return rows

    def _stamp(self, table: str = "entity", include_archived: bool = False) -> tuple:
        """缓存指纹：行数 + 最大 id + 向量总字节数（任一变化即失效）。"""
        if table == "memory":
            cond = "" if include_archived else " WHERE status='active' "
            cur = self._conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(id),0), "
                "COALESCE(SUM(LENGTH(embedding)),0) FROM memory_entries" + cond)
        else:
            cur = self._conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(id),0), "
                "COALESCE(SUM(LENGTH(embedding)),0) FROM entities")
        row = cur.fetchone()
        return tuple(int(x or 0) for x in row)

    def _load_vector_rows(self, table: str = "entity",
                          include_archived: bool = False) -> list[tuple]:
        """[(id, name, entry_type, content, created_at, vec)]，带指纹缓存。

        table='entity' 取 entities；table='memory' 取 memory_entries（active，
        或 include_archived=True 时连归档一起）。

        P2-2 补齐（2026-09-26）：读侧 Engine 允许清单 —— 生效 pin 非空且表内
        embed_engine 列可用时，只取该引擎（可含历史空标号行，由
        MEMORY_EMBED_ALLOW_LEGACY 控制）的向量参与余弦；pin 为空（默认）时
        不加任何 SQL 片段，与改前逐字一致。pin 计入缓存 key，开关切换即失效。
        """
        _pin = self._embed_pin_engine()
        key = (table, include_archived, _exclude_remote(), _pin)
        stamp = self._stamp(table, include_archived)
        entry = self._vec_cache.get(key)
        if entry and entry.get("stamp") == stamp and entry.get("rows"):
            return entry["rows"]
        with self._lock:
            _eng_sql = _engine_filter_sql(_pin) if self._engine_col_ok(table) else ""
            if table == "memory":
                cond = (" WHERE status='active' AND embedding IS NOT NULL "
                        "AND LENGTH(embedding)>0" + _remote_filter_sql())
                if include_archived:
                    cond = (" WHERE embedding IS NOT NULL AND LENGTH(embedding)>0"
                            + _remote_filter_sql())
                cur = self._conn.execute(
                    "SELECT id, name, entry_type, content, created_at, embedding "
                    "FROM memory_entries" + cond + _eng_sql)
            else:
                cur = self._conn.execute(
                    "SELECT id, name, entity_type, content, created_at, embedding "
                    "FROM entities WHERE embedding IS NOT NULL "
                    "AND LENGTH(embedding)>0" + _eng_sql)
            rows = []
            for eid, name, etype, content, created, blob in cur.fetchall():
                vec = blob_to_vec(blob)
                if vec:
                    rows.append((eid, name, etype, content, created, vec))
        self._vec_cache[key] = {"stamp": stamp, "rows": rows}
        return rows

    def search_semantic(self, query: str, limit: int = 6,
                        min_score: float = 0.35, include_archived: bool = False) -> list[dict]:
        """语义召回：query 向量 vs 实体向量 + 全量记忆向量，余弦合并排序。

        P2-2（2026-09-12）：语义索引覆盖全量记忆（memory_entries，含历史沉淀）
        而不只是 KG entities。嵌入器可插拔（Ollama bge-m3 → 本地哈希），
        嵌入通道彻底不可用（注册表内部也失败）时返回空列表，调用方降级关键词。

        P1-4（2026-09-15）：MEMORY_ENHANCED + MEMORY_ANN_ENABLED 时走
        LSH 聚类倒排粗筛 → 候选精排（打分/质量过滤/输出格式与旧版完全一致，
        仅候选范围缩小），指纹失效自动重建；候选不足/开关关闭/降级条件
        任一命中即回退全量暴力余弦（与 V8 旧版行为一致）。返回结果新增
        排序稳定性（同分时保持库内序号），字段结构不变。

        P2 Step 0（2026-09-19）：低阈值（min_score < MEMORY_ANN_MIN_SCORE_FOR_BRUTE，
        默认 0.5）直接走全量暴力余弦，修复 P1-4 遗留的低阈值漏召回缺口；
        min_score >= 阈值的路径仍走 ANN（行为与改动前完全一致）。
        """
        q = str(query or "").strip()
        if len(q) < 2:
            return []
        vecs = self.get_embedder().embed([q])
        if not vecs:
            return []
        qv = vecs[0]
        if (getattr(config, "MEMORY_ENHANCED", True)
                and getattr(config, "MEMORY_ANN_ENABLED", True)):
            # P2 Step 0（2026-09-19）：低阈值漏召回修复——min_score 低于阈值时，
            # 命中量级（百~千级）远超 _ann_search_scored 的补位门槛
            # （min_hits=limit），LSH 粗筛漏项无法回补，导致 ANN 命中集合小于
            # 暴力集合（P1-4 复验：0.35 下 281~510 vs 931~1231，缺项均为
            # entity 类）。故低阈值直接走全量暴力余弦，保证召回集合与暴力
            # 100% 一致；min_score >= 阈值的既有路径行为不变。
            _brute_floor = float(getattr(config, "MEMORY_ANN_MIN_SCORE_FOR_BRUTE", 0.5))
            if float(min_score) < _brute_floor:
                scored = self._brute_search_scored(
                    qv, float(min_score), include_archived)
            else:
                # P1-4 修复（2026-09-15 1951）：传入 min_hits=limit，ANN 精排命中
                # 不足时由 _ann_search_scored 用暴力结果补位，top-k 召回不劣于暴力。
                scored = self._ann_search_scored(
                    qv, float(min_score), include_archived, min_hits=int(limit))
        else:
            scored = self._brute_search_scored(qv, float(min_score), include_archived)
        if not scored:
            return []
        # P0-2.2（2026-09-21）：存量污染检索侧硬排除 —— 对已定位的污染条目（元对话/
        # 口令/自指回声）在排序前剔除，不删除、不修改数据，清单可回滚（删清单文件或
        # 关闭 MEMORY_GOVERN_EXCLUDE_ENABLED 即恢复）。覆盖暴力 + ANN 两条路径。
        try:
            scored = [x for x in scored
                      if not _govern_excluded(x[6], x[1], x[2], x[4])]
        except Exception as exc:  # noqa: BLE001
            logger.debug("存量污染排除跳过: %s", exc)
        # 批次4（2026-09-23）MEMORY_P2_2_ISOLATION_LEVEL 隔离等级补缺：
        # P2-2 的 session_id / project_id 此前只有写入侧（列 + 索引 + meta 透传），
        # 召回侧没有任何消费点。此处对 ANN / 暴力两条路径的合并结果统一施加
        # 会话/项目可见性过滤；等级为 "off"（默认）时不进入过滤分支，行为与改前
        # 100% 一致（一键回滚）。异常一律放行，不阻断召回。
        try:
            scored = self._apply_isolation_filter(scored)
        except Exception as exc:  # noqa: BLE001
            logger.debug("隔离等级过滤跳过: %s", exc)
        # P3-2 + P3-4（2026-09-26）：KG 检索层统一时序加权 + 失效窗口过滤。
        # 主闸 / 子开关全关时 _p3_apply_temporal 首行即原样返回（逐位等价
        # 改造前）；排序在加权之后执行，故加权真实影响 top-k 顺序与分值。
        try:
            scored = self._p3_apply_temporal(scored, query)
        except Exception as exc:  # noqa: BLE001
            logger.debug("P3 时序处理跳过: %s", exc)
        if not scored:
            return []
        scored.sort(key=lambda x: (-x[0], x[7]))
        out = []
        for s, eid, name, etype, content, created, table, _seq in scored[: int(limit)]:
            out.append({"id": eid, "name": name, "entity_type": etype,
                        "content": content, "created_at": created,
                        "score": round(float(s), 4),
                        "source": "memory" if table == "memory" else "semantic"})
        return out

    def _apply_isolation_filter(self, scored: list[tuple]) -> list[tuple]:
        """批次4（2026-09-23）P2-2 召回侧隔离等级消费点（新增私有方法）。

        MEMORY_P2_2_ISOLATION_LEVEL 三档：
          off     —— 原样返回（默认，与 P2-2 之后行为 100% 一致）
          session —— 仅保留 session_id 为空（全局沉淀）或等于当前会话的 memory 条目
          project —— 仅保留 project_id 为空或等于当前项目的 memory 条目
        KG entity 行（table='entity'）无会话归属语义，不参与隔离。
        既有公开方法签名零改动；任何异常均由调用方捕获后放行。
        """
        _lvl = str(getattr(config, "MEMORY_P2_2_ISOLATION_LEVEL", "off") or "off").lower()
        _legal = tuple(getattr(config, "MEMORY_P2_2_ISOLATION_LEVELS",
                               ("off", "session", "project")))
        if _lvl not in _legal:
            _lvl = "off"          # 非法值一律按 off，保证不误伤召回
        if _lvl == "off" or not scored:
            return scored
        _mem_ids = [int(x[1]) for x in scored if x[6] == "memory"]
        if not _mem_ids:
            return scored
        # 当前会话 / 项目标识：会话 id 取与写入侧同源的 entropy_bus
        _cur = ""
        if _lvl == "session":
            try:
                try:
                    from backend.core.entropy_bus import get_entropy_bus
                except Exception:  # noqa: BLE001
                    from ..core.entropy_bus import get_entropy_bus
                _cur = str(get_entropy_bus().get_session() or "")
            except Exception:  # noqa: BLE001
                _cur = ""
        else:
            # P2-2 补齐（2026-09-26）：CURRENT_PROJECT_ID 未显式配置时回落归一化
            # 的工程根（与写入侧同源的工程路径口径），保证 project 档开箱可用；
            # 两侧同源归一化，标识必然一致。
            try:
                _cur = _current_project_id()
            except Exception:  # noqa: BLE001
                _cur = ""
        _col = "session_id" if _lvl == "session" else "project_id"
        _marks = ",".join("?" for _ in _mem_ids)
        with self._lock:
            _rows = self._conn.execute(
                "SELECT id, COALESCE(" + _col + ", '') FROM memory_entries "
                "WHERE id IN (" + _marks + ")", _mem_ids).fetchall()
        _visible = set()
        for _rid, _sc in _rows:
            _sc = str(_sc or "")
            if not _sc or (_cur and _sc == _cur):
                _visible.add(int(_rid))
        _dropped = sum(1 for x in scored
                       if x[6] == "memory" and int(x[1]) not in _visible)
        if _dropped:
            _every = max(1, int(getattr(config, "MEMORY_P2_2_ISOLATION_LOG_EVERY", 20)))
            if _dropped >= _every:
                logger.info("P2-2 隔离等级[%s] 本次剔除 %d 条跨域记忆（当前=%s）",
                            _lvl, _dropped, (_cur or "<empty>")[:16])
        return [x for x in scored
                if x[6] != "memory" or int(x[1]) in _visible]

    def _brute_search_scored(self, qv: list[float], min_score: float,
                             include_archived: bool = False) -> list[tuple]:
        """旧版全量暴力余弦打分（P1-4 降级路径 / 开关关闭路径）。

        返回 [(score, eid, name, etype, content, created, table, seq)]，
        seq 为全库内序号（排序稳定性：同分保持库内顺序，与旧版一致）。
        """
        scored: list[tuple] = []
        seq = 0
        for table in ("entity", "memory"):
            rows = self._load_vector_rows(table=table, include_archived=include_archived)
            if not rows:
                continue
            for eid, name, etype, content, created, vec in rows:
                if not _quality_ok(name, content):
                    seq += 1
                    continue  # 噪声条目（"？"、"测试"、纯符号）不参与召回
                s = cosine(qv, vec)
                if s >= min_score:
                    scored.append((s, eid, name, etype, content, created, table, seq))
                seq += 1
        return scored

    def _ann_search_scored(self, qv: list[float], min_score: float,
                           include_archived: bool = False,
                           min_hits: Optional[int] = None) -> list[tuple]:
        """P1-4 ANN 检索：LSH 粗筛候选 → 与旧版一致的精排打分。

        候选不足 / numpy 不可用 / 索引构建失败 / 规模低于阈值 → 降级暴力。
        P1-4 修复（2026-09-15 1951）：min_hits（通常为输出 limit）传入时，
        精排命中不足 min_hits 会用暴力结果补位合并去重，保证 ANN 打开时
        top-k 召回不劣于暴力（LSH 粗筛在高阈值下会丢失部分近邻）。
        """
        try:
            cands = self._ann_candidates(qv, include_archived)
            if not cands:
                return self._brute_search_scored(qv, min_score, include_archived)
            scored: list[tuple] = []
            for table, row, seq in cands:
                _eid, name, etype, content, _created, vec = row
                if not _quality_ok(name, content):
                    continue
                s = cosine(qv, vec)
                if s >= min_score:
                    scored.append((s, row[0], name, etype, content, row[4], table, seq))
            if not scored:
                # P1-4 修复（2026-09-15）：候选存在但精排后无命中（全部低于
                # min_score / 质量过滤）时同样降级全量暴力余弦，保证 ANN 路径
                # 召回不劣于旧版（真实 bge-m3 数据下 LSH 粗筛会丢失部分近邻）。
                return self._brute_search_scored(qv, min_score, include_archived)
            if min_hits is not None and len(scored) < min_hits:
                # P1-4 修复（2026-09-15 1951）：补位降级——ANN 精排命中不足
                # min_hits 时，用暴力全量结果补位并去重合并（按 (table, eid)
                # 去重、保留更高分），与 search_hybrid 补位模式一致。
                brute = self._brute_search_scored(qv, min_score, include_archived)
                if brute:
                    merged: dict[tuple, tuple] = {}
                    for item in scored + brute:
                        mk = (item[6], item[1])
                        if mk not in merged or item[0] > merged[mk][0]:
                            merged[mk] = item
                    scored = list(merged.values())
            return scored
        except Exception as exc:  # noqa: BLE001
            logger.debug("ANN 检索失败，降级全量暴力余弦: %s", exc)
            return self._brute_search_scored(qv, min_score, include_archived)

    def _vector_count(self, include_archived: bool = False) -> int:
        """P1-4 修复（2026-09-15 1951）：全库向量行数（entities + memory_entries
        有 embedding 的行），用于 ANN 规模阈值判定。"""
        try:
            n = self._conn.execute(
                "SELECT COUNT(*) FROM entities "
                "WHERE embedding IS NOT NULL AND LENGTH(embedding)>0").fetchone()[0]
            if include_archived:
                n += self._conn.execute(
                    "SELECT COUNT(*) FROM memory_entries "
                    "WHERE embedding IS NOT NULL AND LENGTH(embedding)>0").fetchone()[0]
            else:
                n += self._conn.execute(
                    "SELECT COUNT(*) FROM memory_entries "
                    "WHERE embedding IS NOT NULL AND LENGTH(embedding)>0 "
                    "AND status='active'").fetchone()[0]
            return n
        except Exception:  # noqa: BLE001
            return 0

    def _ann_candidates(self, qv: list[float],
                        include_archived: bool = False) -> Optional[list[tuple]]:
        """构建/复用 ANN 索引并返回粗筛候选 [(table, row, seq)]；None 表示需降级。"""
        try:
            import numpy as np  # noqa: F401  （确认可用；不可用整体降级）
        except Exception:  # noqa: BLE001
            return None
        # P1-4 修复（2026-09-15 1951）：规模阈值——全库向量数低于
        # MEMORY_ANN_FORCE_BRUTE_THRESHOLD 时直接降级全量暴力（不构建/不使用
        # ANN 粗筛），保证小库召回 100% 与旧版一致（当前 1227 条暴力仅 ~0.08s）。
        total_vec = self._vector_count(include_archived)
        if total_vec < int(getattr(config, "MEMORY_ANN_FORCE_BRUTE_THRESHOLD", 5000)):
            return None
        stamp = (self._stamp("entity"), self._stamp("memory", include_archived),
                 str(getattr(self.get_embedder(), "model", "")),
                 int(getattr(config, "MEMORY_ANN_BITS", 10)),
                 int(getattr(config, "MEMORY_ANN_NEIGHBOR", 1)),
                 int(getattr(config, "MEMORY_ANN_TABLES", 2)))
        if self._ann_index is None or self._ann_stamp != stamp:
            ann = LSHIndex(
                n_bits=int(getattr(config, "MEMORY_ANN_BITS", 10)),
                neighbor=int(getattr(config, "MEMORY_ANN_NEIGHBOR", 1)),
                n_tables=int(getattr(config, "MEMORY_ANN_TABLES", 2)))
            rowmap: dict[int, tuple] = {}
            seq = 0
            for table in ("entity", "memory"):
                rows = self._load_vector_rows(table=table, include_archived=include_archived)
                for row in rows:
                    vec = row[5]
                    if not vec:
                        seq += 1
                        continue
                    rowmap[ann.add(vec)] = (table, row, seq)
                    seq += 1
            self._ann_index = ann
            self._ann_rowmap = rowmap
            self._ann_stamp = stamp
            logger.debug("ANN 索引重建完成：%d 条向量，%d 表 %d 桶",
                         seq, ann.n_tables,
                         sum(len(b) for b in ann._buckets))  # noqa: SLF001
        ann = self._ann_index
        if ann is None:
            return None
        # P1-4 修复（2026-09-15 1951）：候选覆盖提升——min_cand 默认 24→96
        # （config 侧同步改），max_cand 提高至 max(256, total*0.5)，为万级以上
        # 场景保住召回（LSH 粗筛候选不足是原 P1-4 漏召回根因之一）。
        min_cand = int(getattr(config, "MEMORY_ANN_MIN_CANDIDATES", 96))
        max_cand = max(256, int(total_vec * 0.5))
        keys = ann.query(qv, max_candidates=max_cand, min_candidates=min_cand)
        if not keys:
            return None
        return [self._ann_rowmap[k] for k in keys if k in self._ann_rowmap]

    def _search_hybrid_legacy(self, query: str, limit: int = 6) -> list[dict]:
        """混合召回（P5 之前的实现，保留作回滚路径）。

        语义结果优先，关键词 LIKE 结果补位去重。
        多字查询下纯 LIKE 召回率很低（中文换句说法即失效），故语义为主；
        语义不可用时退化为纯关键词，保证功能不中断。

        MEMORY_HYBRID_RRF_ENABLED=False 时 search_hybrid 原样走本方法，
        行为与改造前 100% 一致。
        """
        limit = int(limit)
        hits: list[dict] = []
        seen: set = set()
        try:
            for r in self.search_semantic(query, limit=limit):
                key = (r.get("name"), r.get("content"))
                if key in seen:
                    continue
                seen.add(key)
                hits.append(r)
        except Exception as exc:  # noqa: BLE001
            logger.debug("语义召回失败: %s", exc)
        if len(hits) < limit:
            for r in self.search_entities(query, limit=limit * 2):
                key = (r.get("name"), r.get("content"))
                if key in seen:
                    continue
                seen.add(key)
                r = dict(r)
                r["score"] = 0.0
                r["source"] = "keyword"
                hits.append(r)
                if len(hits) >= limit:
                    break
        return hits[:limit]

    # ------------------------------------------------------------------
    # P5 混合检索升级（2026-09-20）：语义 + 关键词 + 关系桥接 三路 RRF 融合
    # 目标：修复"语义优先截断导致关键词/关系通道候选被丢弃"的召回缺口
    # （原实现先塞满语义结果再补位，关键词命中项永远排在最后被截断）。
    # 约束：仅新增方法；search_hybrid 只追加可选参数，旧调用完全兼容；
    #       开关关闭时回退 _search_hybrid_legacy（行为与改前一致）。
    # ------------------------------------------------------------------
    def _term_df(self, term: str) -> int:
        """P5 辅助：查询词在库内的命中条数（memory_entries + entities 的 LIKE 计数）。

        只读查询；异常时返回 0（调用方据此丢弃该词）。
        """
        pat = "%" + str(term) + "%"
        total = 0
        try:
            with self._lock:
                for sql in (
                    "SELECT COUNT(*) FROM memory_entries "
                    "WHERE (content LIKE ? OR name LIKE ?)" + _remote_filter_sql(),
                    "SELECT COUNT(*) FROM entities "
                    "WHERE content LIKE ? OR name LIKE ?",
                ):
                    try:
                        row = self._conn.execute(sql, (pat, pat)).fetchone()
                        total += int(row[0]) if row else 0
                    except Exception:  # noqa: BLE001
                        continue
        except Exception:  # noqa: BLE001
            return 0
        return total

    def _like_rows(self, term: str, limit: int = 3) -> list[dict]:
        """P5 辅助：关键词通道——按 LIKE 命中条目（字段结构与 search_semantic 对齐）。

        score 恒为 0.0（关键词通道不产生语义分），融合排序由 RRF 负责。
        """
        pat = "%" + str(term) + "%"
        out: list[dict] = []
        try:
            with self._lock:
                # P0-2.2（2026-09-21）：关键词通道同样套用存量污染硬排除 —— SQL 多取
                # 一倍候选，Python 侧剔除后仍保持"每表最多 limit 条"的原语义。
                rows = self._conn.execute(
                    "SELECT id, name, content, created_at FROM memory_entries "
                    "WHERE (content LIKE ? OR name LIKE ?)" + _remote_filter_sql()
                    + " ORDER BY id DESC LIMIT ?",
                    (pat, pat, int(limit) * 2)).fetchall()
                out += [{"id": int(r[0]), "name": r[1] or "", "entity_type": "memory",
                         "content": r[2] or "", "created_at": r[3] or "",
                         "score": 0.0, "source": "memory"}
                        for r in rows if not _govern_excluded("memory", r[0], r[1], r[2])
                        ][:int(limit)]
                rows = self._conn.execute(
                    "SELECT id, name, entity_type, content, created_at FROM entities "
                    "WHERE content LIKE ? OR name LIKE ? ORDER BY id DESC LIMIT ?",
                    (pat, pat, int(limit) * 2)).fetchall()
                out += [{"id": int(r[0]), "name": r[1] or "", "entity_type": r[2] or "",
                         "content": r[3] or "", "created_at": r[4] or "",
                         "score": 0.0, "source": "semantic"}
                        for r in rows if not _govern_excluded("entity", r[0], r[1], r[3])
                        ][:int(limit)]
        except Exception as exc:  # noqa: BLE001
            logger.debug("关键词通道失败: %s", exc)
        return out

    # ------------------------------------------------------------------
    # P5.3（2026-09-20）：A 组「提问类条目降权」生产化所需的文本判据。
    # 与 P5.2 离线实验模块（backend/memory/retrieval_experiments.py）内的
    # 同名判据**逐字同源**，合并后由本处承载；两处等价性已用 95 条真实
    # query 做 top6 逐位自检（见交付记录）。
    # ------------------------------------------------------------------
    _ASK_REQ_RE = re.compile(r"用户请求[：:]\s*")
    # 记录类条目的正文标记（有该标记说明条目是"对话轮记录"而非提问本身）
    _ASK_RESP_RE = re.compile(r"(处理结果|助手回复|回复)[：:]")
    _ASK_QMARK_RE = re.compile(r"[?？]")
    _ASK_WH_RE = re.compile(
        r"(是什么|是什么样|什么样|哪些|哪个|哪一|哪一个|多少|几(个|条|次|页|张)|"
        r"怎么(样|做|办|回事)|如何|为什么|为何|是否|有没有|能不能|可不可以|"
        r"还记得|记不记得|记不记得|是谁|在哪|在哪里|什么时候|几点)")
    # 指令/偏好特征（防护②：这些"问句"承载用户指令或偏好，不降权）
    _ASK_DIRECTIVE_RE = re.compile(
        r"(帮我|帮忙|替我|给我|请(你)?(帮|把|给|问|查|找|打开|看|做|写|读)|"
        r"我要|我想|我需要|我希望|我倾向|我更喜欢|我习惯|我要求|务必|一定要|"
        r"记住|记下|别忘|不要忘|以后都|默认|保持|继续|接着|下一步|接下来|"
        r"用中文|用英文|简洁|详细(点|一点)|格式(为|用)|按照|按(照)?以下)")

    # 中文虚词字符集：n-gram 中非虚词字符少于 2 个即视为无区分度词（如
    # "之前的""我之前""是哪个""的记忆"），不进关键词通道。
    _QUERY_STOP_CHARS = frozenset(
        "的了是在我你他她它们这那哪什么怎多少吗呢吧啊呀哦嘛之与和及就都也不很"
        "太把被给对从向于为以会能要请帮让说做用着过还只但而或者一下没并则若"
        "其很且又再已使该当")

    def _term_is_informative(self, term: str) -> bool:
        """判断查询词是否有检索区分度（英文词 ≥2 字符；中文实词字符 ≥2 个）。"""
        t = str(term or "")
        if not t:
            return False
        if re.search(r"[A-Za-z0-9]", t):
            return len(t) >= 2
        return sum(1 for ch in t if ch not in self._QUERY_STOP_CHARS) >= 2

    def _hybrid_query_terms_df(self, query: str, max_terms: int = 10,
                               max_df: int = 30) -> list[tuple]:
        """同 _hybrid_query_terms，但额外返回每个词的 df（供关键词通道分档加权）。"""
        q = str(query or "")
        cands: list[str] = re.findall(r"[A-Za-z][A-Za-z0-9_\-\.]{1,}", q)
        for seg in re.findall(r"[\u4e00-\u9fff]+", q):
            if len(seg) <= 3:
                cands.append(seg)
            else:
                for n in (3, 2):
                    cands.extend(seg[i:i + n] for i in range(len(seg) - n + 1))
        uniq: list[str] = []
        seen: set = set()
        for t in cands:
            if t not in seen:
                seen.add(t)
                uniq.append(t)
        scored: list[tuple] = []
        for t in uniq:
            if not self._term_is_informative(t):
                continue
            df = self._term_df(t)
            if 1 <= df <= int(max_df):
                scored.append((df, -len(t), t))
        scored.sort()
        return [(t, df) for df, _, t in scored[: int(max_terms)]]

    def _hybrid_query_terms(self, query: str, max_terms: int = 10,
                            max_df: int = 30) -> list[str]:
        """P5 辅助：查询词抽取（英文/数字词 + 中文 2~3-gram），按库内稀有度取词。

        仅保留 df 落在 [1, max_df] 的词（df=0 无信息、df 过大是过泛词），
        且需通过 _term_is_informative（滤掉"之前的/是哪个"这类虚词 n-gram，
        它们 df 小但无区分度，会污染关键词通道）。
        按 df 升序、长度降序排序取前 max_terms 个。中文无空格，故做 n-gram；
        n-gram 噪声由虚词过滤 + df 上限 + 通道去重共同抑制。
        不改变既有 _query_terms（关系锚点用）的任何行为。
        """
        return [t for t, _ in self._hybrid_query_terms_df(query, max_terms=max_terms,
                                                          max_df=max_df)]

    # ------------------------------------------------------------------
    # P5.3（2026-09-20）：A 组「提问类条目降权」—— 合并入生产默认
    # ------------------------------------------------------------------
    def _ask_user_request_text(self, content: Any) -> str:
        """从"对话轮"条目正文中截取"用户请求"段（非对话轮条目返回空串）。

        真实态样例：
            ``用户请求：帮我看看这个脚本\\n处理结果：...``
            ``用户请求：我的偏好是中文回答？``
        """
        text = str(content or "")
        m = self._ASK_REQ_RE.search(text)
        if not m:
            return ""
        seg = text[m.end():]
        cut = len(seg)
        mm = self._ASK_RESP_RE.search(seg)
        if mm and mm.start() < cut:
            cut = mm.start()
        seg = seg[:cut]
        seg = seg.split("\n")[0]
        return re.sub(r"\s+", " ", seg).strip()

    def _ask_has_interrogative(self, text: Any) -> bool:
        """是否呈提问形态（问号或疑问词）。"""
        s = str(text or "")
        return bool(self._ASK_QMARK_RE.search(s) or self._ASK_WH_RE.search(s))

    def _hybrid_downweight_ask_items(self, pool: dict, terms: list) -> int:
        """A：对"提问类对话轮条目"做 RRF 降权（只降权不剔除）。

        严格三条件（与 P5.2 离线实验 A 组同源）：
          ① 只降权不剔除：乘性系数作用于 rrf，条目仍留在候选池；
          ② 指令/偏好类问句不降（"帮我…""请…""我要…"等祈使句/偏好陈述跳过）；
          ③ 仅当"同话题存在记录类条目"（有替代答案可用）时才生效。

        terms：``[(term, df)]``，来自 ``_hybrid_query_terms_df``，用于"同话题"判定。
        返回被降权条目数；调用方吞噬异常，检索不会因降权失败而中断。
        """
        if not pool:
            return 0
        penalty = float(getattr(config, "MEMORY_HYBRID_ASK_DOWNWEIGHT_PENALTY", 0.55))
        mid_df = int(getattr(config, "MEMORY_HYBRID_MID_DF", 10))
        rare_min = int(getattr(config, "MEMORY_HYBRID_ASK_TOPIC_RARE_MIN", 1))
        any_min = int(getattr(config, "MEMORY_HYBRID_ASK_TOPIC_ANY_MIN", 2))
        rare_terms = {t for t, df in terms if int(df) <= mid_df}
        all_terms = [t for t, _df in terms]
        n_down = 0
        for key, ent in list(pool.items()):
            item = ent["item"]
            if str(item.get("source") or "") != "memory":
                continue
            req = self._ask_user_request_text(item.get("content") or "")
            if not req:                          # 非对话轮条目 → 不降
                continue
            if not self._ask_has_interrogative(req):   # 纯陈述 → 不降
                continue
            if self._ASK_DIRECTIVE_RE.search(req):     # 防护②：指令/偏好类 → 不降
                continue
            # 防护③：池内存在"同话题的记录类条目"（有替代答案）才降权
            same_topic = False
            for k2, e2 in pool.items():
                if k2 == key:
                    continue
                it2 = e2["item"]
                if self._ask_user_request_text(it2.get("content") or ""):
                    continue                     # 也是提问类，不算记录类
                txt = (it2.get("name") or "") + "\n" + (it2.get("content") or "")
                n_rare = sum(1 for t in rare_terms if t and t in txt)
                n_any = sum(1 for t in all_terms if t and t in txt)
                if n_rare >= rare_min or n_any >= any_min:
                    same_topic = True
                    break
            if same_topic:
                ent["rrf"] = float(ent["rrf"]) * penalty
                n_down += 1
        return n_down

    def _kw_term_weight(self, df: int) -> float:
        """关键词通道分档权重：越稀有的词，命中越是强证据。"""
        rare_df = int(getattr(config, "MEMORY_HYBRID_RARE_DF", 3))
        mid_df = int(getattr(config, "MEMORY_HYBRID_MID_DF", 10))
        if int(df) <= rare_df:
            return float(getattr(config, "MEMORY_HYBRID_RARE_BOOST", 1.6))
        if int(df) <= mid_df:
            return float(getattr(config, "MEMORY_HYBRID_MID_BOOST", 1.1))
        return float(getattr(config, "MEMORY_HYBRID_FAR_BOOST", 0.6))

    def search_hybrid(self, query: str, limit: int = 6) -> list[dict]:
        """混合召回（P5 升级）：语义 + 关键词 + 关系桥接 三路 RRF 融合。

        **签名零改动**（仍为 query / limit）：新行为全部由 config 开关驱动，
        MEMORY_HYBRID_RRF_ENABLED=False 时完全回退 _search_hybrid_legacy。
        返回项在旧字段（id/name/content/created_at/score/source）基础上新增
        rrf / channels 字段，旧调用方读取旧字段不受影响。
        """
        if not bool(getattr(config, "MEMORY_HYBRID_RRF_ENABLED", True)):
            return self._search_hybrid_legacy(query, limit=limit)
        k = max(1, int(limit or 6))
        k0 = float(getattr(config, "MEMORY_HYBRID_RRF_K", 60.0))
        w_sem = float(getattr(config, "MEMORY_HYBRID_W_SEMANTIC", 1.0))
        w_kw = float(getattr(config, "MEMORY_HYBRID_W_KEYWORD", 0.7))
        w_rel = float(getattr(config, "MEMORY_HYBRID_W_RELATION", 0.5))
        pool: dict[tuple, dict] = {}

        def _add(item: dict, rank: int, channel: str, weight: float,
                 unit: float = 1.0) -> None:
            """向融合池投一票（每通道每文档只记一次最佳贡献）。

            标准 RRF 的语义是"每路每文档一次"，票权 = weight/(k0+rank)。
            若允许多个查询词各自累加，泛词（df 小但无区分度的虚词 n-gram）
            会靠"命中次数多"刷高分，把语义正解挤下去；故同通道只保留
            **最大单次贡献** max(weight/(k0+rank))，关键词通道的区分能力
            改由"词稀有度分档权重"承载。
            """
            key = (item.get("source"), int(item.get("id") or 0))
            if not key[1]:
                return
            ent = pool.get(key)
            if ent is None:
                ent = {"item": dict(item), "best": {}, "rrf": 0.0, "channels": [],
                       "coef": {}}
                pool[key] = ent
            contrib = float(weight) / (k0 + float(rank))
            if contrib > float(ent["best"].get(channel, 0.0)):
                ent["best"][channel] = contrib
                ent["coef"][channel] = float(unit) / (k0 + float(rank))
            ent["rrf"] = sum(ent["best"].values())
            if channel not in ent["channels"]:
                ent["channels"].append(channel)
            if float(item.get("score") or 0) > float(ent["item"].get("score") or 0):
                ent["item"] = dict(item)

        # 路 1：语义（放宽 min_score 并加深召回，让"语义靠后但字面有证据"的条目
        # 有资格参与后两路的共识加权）
        sem: list[dict] = []
        try:
            sem = self.search_semantic(
                query,
                limit=int(min(
                    int(getattr(config, "MEMORY_HYBRID_SEM_POOL_MAX", 300)),
                    max(k * 8, int(getattr(config, "MEMORY_HYBRID_SEM_POOL", 50))))),
                min_score=0.0) or []
        except Exception as exc:  # noqa: BLE001
            logger.debug("混合检索-语义通道失败: %s", exc)
        for i, it in enumerate(sem, 1):
            _add(it, i, "semantic", w_sem, 1.0)

        # 路 2：关键词（中文 n-gram + 英文词，滤虚词 + df 上限 + 稀有度分档加权）
        terms = self._hybrid_query_terms_df(
            query,
            max_terms=int(getattr(config, "MEMORY_HYBRID_TERM_MAX", 10)),
            max_df=int(getattr(config, "MEMORY_HYBRID_TERM_MAX_DF", 30)))
        for t, df in terms:
            _boost = self._kw_term_weight(df)
            w = w_kw * _boost
            for i, it in enumerate(self._like_rows(t, limit=2), 1):
                _add(it, i, "keyword", w, _boost)

        # 路 3：关系桥接（种子实体 → 关系邻居实体名 → 回捞条目）
        if bool(getattr(config, "MEMORY_HYBRID_REL_ENABLED", True)):
            h = int(getattr(config, "MEMORY_RELATION_HOPS", 2))
            seeds: list[int] = []
            for ent in sorted(pool.values(), key=lambda x: -x["rrf"])[:3]:
                eid = self._entity_id_by_name(ent["item"].get("name"))
                if eid and eid not in seeds:
                    seeds.append(eid)
            for sd in seeds:
                try:
                    nb = self.query_relations(sd, hops=h, limit=8) or []
                except Exception:  # noqa: BLE001
                    nb = []
                for it in nb:
                    nm = it.get("target_name") or it.get("name")
                    if not nm:
                        continue
                    for j, hit in enumerate(self._like_rows(nm, limit=1), 1):
                        _add(hit, j, "relation", w_rel, 1.0)

        # P5.3（2026-09-20）：A 组「提问类条目降权」合并入生产默认（开关驱动）。
        # 只降权不剔除；开关置 False 即回滚（行为与合并前逐位一致）。异常吞噬，
        # 检索绝不因降权失败而中断。
        if terms and bool(getattr(config, "MEMORY_HYBRID_ASK_DOWNWEIGHT_ENABLED", False)):
            try:
                self._hybrid_downweight_ask_items(pool, terms)
            except Exception as exc:  # noqa: BLE001
                logger.debug("混合检索-提问类降权失败(已忽略): %s", exc)

        # P3-3 + P3-4（2026-09-26）：时效通道（第 4 路 RRF 票权）+ 池内失效过滤。
        # 开关全关时不触碰 pool（逐位等价改造前）；异常一律吞掉，检索不中断。
        try:
            self._p3_hybrid_temporal(pool, _add, k0, query)
        except Exception as exc:  # noqa: BLE001
            logger.debug("P3 时效通道/失效过滤跳过: %s", exc)

        out: list[dict] = []
        # [WGH-PERF-GATE 2026-11-08] 任务模板残渣降权（默认 1.0 = 关闭，行为与改造前
        # 逐位一致）。背景：experience 类里"2. 调用 `file_read` 读取内容并展示给您"这类
        # 任务模板残渣，会被 keyword + relation 双通道投票抬到首位，压住语义上真正相关
        # （但只在 semantic 通道单票）的答案条目。离线基准实测：0.2 时 mrr 0.7292→0.7500
        # 且 8 题位次零退化；0.5 无效、0.1~0.3 结果一致（宽区间稳健）。
        # 设 MEMORY_HYBRID_TPL_PENALTY=0.2 即启用；异常一律吞掉，不影响检索。
        try:
            _tpl_pen = float(getattr(config, "MEMORY_HYBRID_TPL_PENALTY", 1.0) or 1.0)
            if 0.0 < _tpl_pen < 1.0:
                _tpl_re = re.compile(
                    r"^\s*\d+\.\s|^调用 |^处理结果"
                    r"|^我(会|将)(立即|马上|现在|严格|执行|调用|检查|读取|为您|基于|帮您|给你)"
                    r"|^已为您|^以下是|^抱歉|^目前我|^综上|^根据以上"
                    r"|(展示给您|读取内容并展示|如需我|希望对您|请告知我)")
                for _ent in pool.values():
                    _it = _ent.get("item") or {}
                    # 2026-11-08：范围由 experience 扩到 experience+memory。
                    # 依据：A04 的干扰项 id=2083 是 entity_type=memory 的同型模板残渣
                    # （"2. 调用 `file_read` 读取内容并展示给您"），只罚 experience
                    # 压不住它，位次卡在 rank=2。仍由 MEMORY_HYBRID_TPL_PENALTY 单开关控制，
                    # 设 1.0 即整体回滚。
                    if str(_it.get("entity_type") or "") not in ("experience", "memory"):
                        continue
                    if not _tpl_re.search(str(_it.get("name") or "")):
                        continue
                    _ent["tpl_hit"] = True
                    _ent["rrf"] = float(_ent["rrf"]) * _tpl_pen
        except Exception as exc:  # noqa: BLE001
            logger.debug("模板残渣降权跳过: %s", exc)

        if isinstance(getattr(self, "_hyb_trace", None), list):
            try:
                self._hyb_trace.append({
                    "query": query, "k": k, "k0": k0,
                    "w_sem": w_sem, "w_kw": w_kw, "w_rel": w_rel,
                    "tpl_pen": float(getattr(config, "MEMORY_HYBRID_TPL_PENALTY", 1.0)),
                    "ask_pen": float(getattr(config, "MEMORY_HYBRID_ASK_DOWNWEIGHT_PENALTY", 0.55)),
                    "pool": [{"id": ent["item"].get("id"),
                              "name": ent["item"].get("name") or "",
                              "content": ent["item"].get("content") or "",
                              "score": float(ent["item"].get("score") or 0),
                              "coef": dict(ent.get("coef") or {}),
                              "rrf": float(ent["rrf"]),
                              "tpl_hit": bool(ent.get("tpl_hit")),
                              "channels": list(ent["channels"])}
                             for ent in pool.values()]})
            except Exception:
                pass
        ranked = sorted(pool.values(), key=lambda x: (-x["rrf"],
                                                      -float(x["item"].get("score") or 0)))
        for ent in ranked[:k]:
            item = dict(ent["item"])
            item["rrf"] = round(float(ent["rrf"]), 6)
            item["channels"] = list(ent["channels"])
            out.append(item)
        return out

    # ==================================================================
    # P3 时序重排（2026-09-26）：P3-0 迁移 / P3-1 追加 / P3-2 加权 /
    #   P3-3 时效通道 / P3-4 失效窗口 —— 全部方法仅在开关打开时被调用；
    #   主闸 MEMORY_P3_ENABLED=False（默认）时任何分支都不会进入，
    #   既有公开方法签名零改动，行为与改造前逐位一致（一键回滚）。
    # ==================================================================
    def _migrate_p3_fields(self) -> None:
        """P3-0：valid_from / valid_to 加列确认 + 时序索引原地创建（幂等）。

        只加列 / 加索引，不重建表、不删行、不改存量数据；模板已含的列直接跳过。
        idx_mem_validity 服务 P3-4 失效过滤（valid_to 前缀），idx_mem_created
        服务 P3-3 时效通道与 P3-2 加权的时间排序。
        """
        try:
            cols = {str(r[1]) for r in self._conn.execute(
                "PRAGMA table_info(memory_entries)")}
        except Exception as exc:  # noqa: BLE001
            logger.warning("P3-0 迁移：读取表结构失败: %s", exc)
            return
        for col in ("valid_from", "valid_to"):
            if col in cols:
                continue
            try:
                self._conn.execute(
                    "ALTER TABLE memory_entries ADD COLUMN %s TEXT" % col)
                logger.info("P3-0 迁移：memory_entries 新增列 %s", col)
            except Exception as exc:  # noqa: BLE001
                logger.warning("P3-0 迁移：新增列 %s 失败: %s", col, exc)
        for ddl in ("CREATE INDEX IF NOT EXISTS idx_mem_validity "
                    "ON memory_entries(valid_to, valid_from)",
                    "CREATE INDEX IF NOT EXISTS idx_mem_created "
                    "ON memory_entries(created_at)"):
            try:
                self._conn.execute(ddl)
            except Exception as exc:  # noqa: BLE001
                logger.debug("P3-0 迁移：索引创建跳过: %s", exc)
        try:
            self._conn.commit()
        except Exception:  # noqa: BLE001
            pass

    def _migrate_p4_fields(self) -> dict:
        """P4-a：演化治理底座建表（幂等）。

        仅执行 CREATE TABLE IF NOT EXISTS memory_snapshots /
        memory_evolution_log 两张新表；不修改任何既有表结构、不加索引、
        不写入任何行，存量 2057 条记忆与实体/关系数据零改动。
        重复执行无副作用、无报错（已存在的表计入 existed）。
        本轮（P4-a）不接入任何演化逻辑，两表恒为空。

        回滚 SQL（SQLite >= 3.35，需先停写）：
            DROP TABLE IF EXISTS memory_evolution_log;
            DROP TABLE IF EXISTS memory_snapshots;
        """
        ddl_statements = (
            """CREATE TABLE IF NOT EXISTS memory_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                snapshot_id TEXT NOT NULL UNIQUE,
                created_at TEXT DEFAULT (datetime('now')),
                reason TEXT DEFAULT '',
                file_path TEXT DEFAULT '',
                file_size INTEGER DEFAULT 0,
                sha256 TEXT DEFAULT '',
                entry_count INTEGER DEFAULT 0,
                entity_count INTEGER DEFAULT 0,
                relation_count INTEGER DEFAULT 0,
                status TEXT DEFAULT 'active',
                metadata TEXT DEFAULT '{}'
            )""",
            """CREATE TABLE IF NOT EXISTS memory_evolution_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT DEFAULT (datetime('now')),
                run_id TEXT DEFAULT '',
                phase TEXT DEFAULT '',
                action TEXT DEFAULT '',
                target_table TEXT DEFAULT '',
                target_id INTEGER,
                before_state TEXT DEFAULT '',
                after_state TEXT DEFAULT '',
                status TEXT DEFAULT 'ok',
                error TEXT DEFAULT '',
                metadata TEXT DEFAULT '{}'
            )""",
        )
        created: list[str] = []
        existed: list[str] = []
        for ddl in ddl_statements:
            name = ddl.split("EXISTS ", 1)[1].split(" ", 1)[0].strip()
            try:
                already = self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (name,)).fetchone() is not None
                self._conn.execute(ddl)
                (existed if already else created).append(name)
            except Exception as exc:  # noqa: BLE001
                logger.warning("P4-a 迁移：建表 %s 失败: %s", name, exc)
        if created:
            logger.info("P4-a 迁移：新建底座表 %s", ",".join(created))
        try:
            self._conn.commit()
        except Exception:  # noqa: BLE001
            pass
        return {"phase": "P4-a", "created": created, "existed": existed}

    def p3_backfill_valid_from(self, apply: bool = False, only_active: bool = True,
                               report_path: Optional[str] = None) -> dict:
        """P3-0：存量条目 valid_from 回填为 created_at（推荐口径）。

        * ``apply=False``（默认）→ 只读预演，返回将受影响的明细，不写库；
        * ``apply=True`` → 逐行 UPDATE（仅置 valid_from，不触碰 valid_to /
          created_at / status 等任何其他列），并写 JSONL 明细便于反向回滚
          （把对应 id 的 valid_from 置空即还原）。
        仅回填 valid_from 为空的行；valid_to 一律不动（存量全空 = 全开窗）。
        """
        where = ("COALESCE(valid_from, '') = '' AND COALESCE(created_at, '') <> ''")
        if only_active:
            where += " AND status='active'"
        rows = self._conn.execute(
            "SELECT id, created_at, COALESCE(valid_from, ''), COALESCE(valid_to, '') "
            "FROM memory_entries WHERE " + where + " ORDER BY id").fetchall()
        items = [{"id": int(r[0]), "created_at": str(r[1] or ""),
                  "valid_from_before": str(r[2] or ""),
                  "valid_to_before": str(r[3] or "")} for r in rows]
        result = {"apply": bool(apply), "only_active": bool(only_active),
                  "targets": len(items), "updated": 0, "items": items}
        if apply:
            with self._lock:
                try:
                    self._conn.execute("BEGIN")
                except Exception:  # noqa: BLE001
                    pass
                for it in items:
                    self._conn.execute(
                        "UPDATE memory_entries SET valid_from=?, updated_at=updated_at "
                        "WHERE id=? AND COALESCE(valid_from, '')=''",
                        (it["created_at"], it["id"]))
                    result["updated"] += 1
                self._conn.commit()
            result["fingerprint_after"] = self._p3_fingerprint()
        if report_path:
            try:
                os.makedirs(os.path.dirname(report_path), exist_ok=True)
                with open(report_path, "w", encoding="utf-8") as fh:
                    for it in items:
                        fh.write(json.dumps(it, ensure_ascii=False) + "\n")
            except Exception as exc:  # noqa: BLE001
                logger.warning("P3-0 回填明细写入失败: %s", exc)
        return result

    def _p3_fingerprint(self) -> str:
        """P3 校验用全表指纹（id/status/created_at/valid_from/valid_to）。"""
        try:
            rows = self._conn.execute(
                "SELECT id, status, COALESCE(created_at, ''), COALESCE(valid_from, ''), "
                "COALESCE(valid_to, '') FROM memory_entries ORDER BY id").fetchall()
        except Exception:  # noqa: BLE001
            return ""
        text = "\n".join("|".join(str(x) for x in r) for r in rows)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _p3_memory_marks(self) -> dict:
        """P3-4：读取失效窗口标记 ``{id: (valid_from, valid_to)}``（只读）。

        列不存在 / 查询失败返回空 dict —— 调用方按"全部开窗"处理（不过滤），
        保证任何异常都不会误伤召回。
        """
        try:
            rows = self._conn.execute(
                "SELECT id, COALESCE(valid_from, ''), COALESCE(valid_to, '') "
                "FROM memory_entries").fetchall()
        except Exception:  # noqa: BLE001
            return {}
        return {int(r[0]): (str(r[1] or ""), str(r[2] or "")) for r in rows}

    def _p3_apply_temporal(self, scored: list, query: str = "") -> list:
        """P3-2 + P3-4：KG 检索层统一时序加权与失效过滤（语义路径）。

        返回元组结构与入参完全一致
        ``(score, eid, name, etype, content, created, table, seq)``，
        仅第 0 位分值与命中集合可能变化：
          * P3-4 失效过滤（档位 off/shadow/enforce；回溯历史窗口的查询不过滤）；
          * P3-2 时序加权（仅对 table='memory' 行，权重 0 时等价原行为）。
        开关全关时首个判断即原样返回 —— 与改造前逐位一致。
        """
        if not scored:
            return scored
        mode = _p3_validity_mode()
        recency_on = _p3_on("MEMORY_P3_RECENCY_ENABLED")
        if (not recency_on) and mode == "off":
            return scored
        rows = list(scored)
        if mode != "off":
            try:
                marks = self._p3_memory_marks()
                rows, would, dropped = _p3_recall.gate_semantic(
                    rows, marks, mode, _p3_timeframe_intent(query))
                if would:
                    logger.debug("P3-4 失效过滤：命中窗口 %d 条（档位 %s，实剔 %d）",
                                 len(would), mode, len(dropped))
            except Exception as exc:  # noqa: BLE001
                logger.debug("P3-4 失效过滤跳过: %s", exc)
        if recency_on:
            try:
                rows = _p3_recall.rescore_semantic(
                    rows,
                    weight=_cfg_float("MEMORY_P3_RECENCY_WEIGHT", 0.25),
                    halflife_days=_cfg_float("MEMORY_P3_RECENCY_HALFLIFE_DAYS", 180.0),
                    floor=_cfg_float("MEMORY_P3_RECENCY_FLOOR", 0.85),
                    tables=("memory",))
            except Exception as exc:  # noqa: BLE001
                logger.debug("P3-2 时序加权跳过: %s", exc)
        return rows

    def _p3_hybrid_temporal(self, pool: dict, add, k0: float,
                            query: str = "") -> tuple:
        """P3-3 + P3-4：时效通道（第 4 路 RRF 票权）+ 池内失效过滤（原地修改 pool）。

        顺序：先过滤失效条目（不给将被剔除的条目投票），再投时效票。
        时效票权 = weight/(k0+rank)，且只投给"时间排名前 top_ratio"的条目——
        否则全池都是新条目时会稀释三路共识（造出"时效霸榜"）。
        P3-4 收口（2026-09-26）：``query`` 透传到 timeframe_intent —— 回溯历史
        窗口的查询（"以前/当时/历史上"）与语义路径一致地不过滤失效条目。
        开关全关时返回 (0, 0)，pool 不被触碰（逐位等价改造前）。
        """
        time_on = _p3_on("MEMORY_P3_RRF_TIME_CHANNEL_ENABLED")
        mode = _p3_validity_mode()
        intent = _p3_timeframe_intent(query)
        n_drop = n_vote = 0
        if mode != "off" and pool:
            try:
                marks = self._p3_memory_marks()
                _p, _would, dropped = _p3_recall.gate_pool(pool, marks, mode, intent)
                n_drop = len(dropped)
            except Exception as exc:  # noqa: BLE001
                logger.debug("P3-4 池内失效过滤跳过: %s", exc)
        if time_on and pool:
            try:
                weight = _cfg_float("MEMORY_P3_RRF_TIME_WEIGHT", 0.75)
                ratio = max(0.0, min(1.0, _cfg_float("MEMORY_P3_RRF_TIME_TOP_RATIO", 0.5)))
                if weight > 0 and ratio > 0:
                    cand = [(key, (ent.get("item") or {}))
                            for key, ent in pool.items()]
                    ranks = _p3_recall.time_channel_ranks(cand)
                    top_n = max(1, int(len(ranks) * ratio))
                    for key, rank in ranks.items():
                        if rank > top_n:
                            continue
                        ent = pool.get(key)
                        if not ent:
                            continue
                        add(ent["item"], rank, "recency", weight)
                        n_vote += 1
            except Exception as exc:  # noqa: BLE001
                logger.debug("P3-3 时效通道跳过: %s", exc)
        return n_drop, n_vote

    def _p3_find_predecessor(self, entry_type: str, name: str,
                             content: str,
                             skip_embed: bool = False) -> Optional[dict]:
        """P3-1：向量相似判定"同话题"前驱（只读计算，不写库、不取锁）。

        推荐口径：相似判定**只用向量**——新内容嵌入向量与同类型活动条目嵌入
        向量求余弦，取最高分且 >= MEMORY_P3_ADD_ONLY_VEC_MIN 的一条；不做
        文本包含判定（换句说法的新内容同样应判为同话题）。核心条目
        （pinned / layer='core'）永不作为前驱（与维护机制例外口径一致）。
        P3-4 补（2026-09-26）：候选仅限**窗口未关闭**（valid_to 为空）的条目——
        已关窗行是历史版本，若被选为前驱只会改写其关窗痕迹，却让"真正在窗"的
        旧版本继续开窗，导致 enforce 档下新旧两版同时被召回。
        引擎不一致的行维度不同 → 余弦 0 → 不会误判为同话题。
        返回 ``{id, name, content, created_at, similarity}``；无前驱返回 None。
        """
        try:
            threshold = _cfg_float("MEMORY_P3_ADD_ONLY_VEC_MIN", 0.82)
            scan_limit = int(_cfg_float("MEMORY_P3_ADD_ONLY_SCAN_LIMIT", 200))
        except Exception:  # noqa: BLE001
            threshold, scan_limit = 0.82, 200
        # BOOT_OPT（2026-10-12）：启动回溯沉淀路径传 skip_embed=True 跳过同步
        # embed（Ollama HTTP），避免冷启动逐对对话挂起；运行期写入不传，行为不变。
        if skip_embed:
            return None
        text = ("%s\n%s" % (name or "", content or "")).strip()
        if not text:
            return None
        vecs = self.get_embedder().embed([text])
        if not vecs or not vecs[0]:
            return None
        qv = list(vecs[0])
        rows = self._conn.execute(
            "SELECT id, name, content, created_at, embedding, "
            "COALESCE(pinned, 0), COALESCE(layer, '') FROM memory_entries "
            "WHERE status='active' AND entry_type=? AND embedding IS NOT NULL "
            "AND LENGTH(embedding)>0 AND COALESCE(valid_to, '')='' "
            "ORDER BY id DESC LIMIT ?",
            (entry_type, int(max(1, scan_limit)))).fetchall()
        best = None
        for r in rows:
            if int(r[5] or 0) == 1 or str(r[6] or "") == "core":
                continue
            vec = blob_to_vec(r[4])
            if not vec or len(vec) != len(qv):
                continue
            sim = float(cosine(qv, vec))
            if best is None or sim > float(best["similarity"]):
                best = {"id": int(r[0]), "name": r[1], "content": r[2],
                        "created_at": r[3], "similarity": sim}
        if best is not None and float(best["similarity"]) >= threshold:
            return best
        return None

    def _p3_close_window(self, mid: int, evidence: Optional[dict] = None,
                         hold_lock: bool = True) -> bool:
        """P3-1：关闭指定条目的时间窗口（置 valid_to=now、valid_from 兜底 created_at）。

        仅改动 valid_from / valid_to 两列 + 追加窗口元数据（前驱关窗痕迹），
        内容 / 状态 / 分层 / 归属等列一律不动（旧行仍可被"回溯历史"召回）。
        hold_lock=False 供已持 self._lock 的调用方使用（非重入锁防自死锁）。
        """
        try:
            mid = int(mid)
        except Exception:  # noqa: BLE001
            return False
        closed_at = datetime_now_str()
        cols = ("p3_predecessor_id", "p3_closed_at", "p3_conflict_evidence")
        sets = ["valid_to=COALESCE(NULLIF(valid_to, ''), ?)",
                "valid_from=COALESCE(NULLIF(valid_from, ''), created_at)"]
        params: list = [closed_at]
        try:
            row = self._conn.execute(
                "SELECT metadata FROM memory_entries WHERE id=?", (mid,)).fetchone()
            meta = json.loads(row[0]) if (row and row[0]) else {}
            if not isinstance(meta, dict):
                meta = {}
        except Exception:  # noqa: BLE001
            meta = {}
        if evidence:
            meta[cols[0]] = evidence.get("predecessor_id")
            meta[cols[1]] = closed_at
            meta[cols[2]] = evidence.get("reason") or ""
            sets.append("metadata=?")
            params.append(json.dumps(meta, ensure_ascii=False))
        params.append(mid)
        try:
            # 锁纪律（2026-09-26 修复自死锁）：self._lock 为非重入 Lock，
            # 调用方若已持锁（_insert_memory 的 critical section）必须传
            # hold_lock=False，否则内层重新获取同一把锁会永久阻塞。
            def _apply() -> None:
                self._conn.execute(
                    "UPDATE memory_entries SET " + ", ".join(sets) + " WHERE id=?",
                    tuple(params))
                self._conn.commit()
            if hold_lock:
                with self._lock:
                    _apply()
            else:
                _apply()
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("P3-1 关窗失败 id=%s: %s", mid, exc)
            return False

    def _p3_patrol_windows(self) -> dict:
        """P3-4：窗口巡检统计（只读，不修改数据），供 maintain / 报告消费。"""
        try:
            rows = self._conn.execute(
                "SELECT id, entry_type, status, COALESCE(created_at, ''), "
                "COALESCE(valid_from, ''), COALESCE(valid_to, ''), "
                "COALESCE(metadata, '') FROM memory_entries"
            ).fetchall()
        except Exception:  # noqa: BLE001
            return {}
        data = []
        for r in rows:
            closed_by = ""
            try:
                _md = json.loads(r[6]) if r[6] else {}
                if isinstance(_md, dict):
                    closed_by = str(_md.get("p3_closed_at") or "")
            except Exception:  # noqa: BLE001
                closed_by = ""
            data.append({"id": r[0], "entry_type": r[1], "status": r[2],
                         "created_at": r[3], "valid_from": r[4], "valid_to": r[5],
                         "closed_by": closed_by})
        try:
            return _p3_temporal.patrol_windows(
                data, overdue_days=_cfg_float("MEMORY_P3_WINDOW_PATROL_OVERDUE_DAYS", 180))
        except Exception as exc:  # noqa: BLE001
            logger.debug("P3-4 窗口巡检跳过: %s", exc)
            return {}

    # ==================================================================
    # P2-2 记忆内聚（2026-09-12）：全量历史沉淀 + 去重/衰减/归档维护
    # ==================================================================
    @staticmethod
    def _dedup_key(text: Any) -> str:
        """归一化文本（去标点/空白/小写）的 md5，用于按内容幂等去重"""
        s = re.sub(r"[\W_]+", "", str(text or ""), flags=re.UNICODE).lower().strip()
        return hashlib.md5(s.encode("utf-8")).hexdigest() if s else ""

    @staticmethod
    def _content_key(name: Any, content: Any) -> str:
        """P0-2（2026-09-21）内容主键：同一内容跨 session / 跨 entry_type /
        跨重启的唯一指纹（标题 + 正文归一化后的 md5，带 "c:" 前缀避免与旧 key 混淆）。

        旧默认 key 只覆盖"同一调用方同一构造规则"的场景：同一内容换标题、
        换 entry_type、换 session 时 keys 不同，于是"同文本多条并存"（实测 26 组
        重复）。主键化后同一内容恒得同一 key；_find_existing_memory 再叠加
        跨 entry_type 内容指纹兜底，实现真正的"同内容只留一条"。
        """
        n = re.sub(r"[\W_]+", "", str(name or ""), flags=re.UNICODE).lower()
        c = re.sub(r"[\W_]+", "", str(content or ""), flags=re.UNICODE).lower()
        if not n and not c:
            return ""
        return hashlib.md5(("c:" + n + "|" + c).encode("utf-8")).hexdigest()

    @staticmethod
    def _summarize_facts(reply_text: Any, max_facts: int = 3) -> list[str]:
        """从回复文本中抽取短句作为事实/经验摘要（落地结论句优先）。"""
        text = str(reply_text or "").strip()
        if len(text) < 8:
            return []
        parts = [p for p in re.split(r"[。！？!?\n；;，,]+", text)]
        facts: list[str] = []
        for p in parts:
            p = re.sub(r"^(?:步骤\d+\s*\[[^\]]*\]|[\d.、*\-]+\s*)", "", p).strip()
            p = re.sub(r"\s+", " ", p).strip(" :：,，;；")
            if len(p) < 12 or len(p) > 220:
                continue
            if not _LANDED_RE.search(p) and not re.search(r"(结果|结论|返回|输出|是|为|配置|位于)", p):
                continue
            if re.search(r"^(以上|如下|接下来|首先|其次|综上所述|我建议|你可以尝试)", p):
                continue
            # P0-2：元对话/自指（含扩展句式）与测试口令/凭据类短句不沉淀为事实
            if _metatalk_hit(p) and not _LANDED_RE.search(p):
                continue
            if _secret_hit(p):
                continue
            # P0-2.2（2026-09-21）：过程叙述句（"我检索了…""我分析了…"）不是可
            # 复用事实，不沉淀为 fact（实测回声 1166–1168 属该类）。
            if process_fact_hit(p):
                continue
            facts.append(p)
            if len(facts) >= max_facts:
                break
        return facts

    def add_memory(self, entry_type: str, name: str, content: str,
                   source: str = "system", meta: Optional[dict] = None,
                   dedup_key: Optional[str] = None,
                   defer_embed: bool = False) -> tuple[int, bool]:
        """通用记忆沉淀入口：写入 memory_entries，相同 dedup_key 时合并去重。

        返回 (id, merged); merged=True 表示命中既有记忆做了合并而非新插入。
        """
        return self._insert_memory(entry_type, name, content, source=source,
                                   dedup_key=dedup_key, meta=meta,
                                   defer_embed=defer_embed)

    def _layer_pin_for(self, entry_type: str, meta: Any) -> tuple:
        """P2-1（2026-09-19）：推导本次写入的 (layer, pinned)。

        - layer：meta['layer'] 显式指定优先，否则按 entry_type 映射推导；
        - pinned：meta['pinned'] 为真、或 layer == 'core' 时置 1，否则 None（保持 NULL）。
        开关关闭（MEMORY_P2_1_ENABLED=False）时恒返回 (None, None) —— 列保持 NULL，
        与改前行为完全一致。
        """
        if not _p2_1_enabled():
            return None, None
        md = meta if isinstance(meta, dict) else {}
        layer = str(md.get("layer") or "").strip() or _default_layer(entry_type)
        pinned = 1 if (md.get("pinned") or (layer == "core")) else None
        return layer, pinned

    def _session_id_for(self, meta: Optional[dict]) -> Optional[str]:
        """P2-2（2026-09-19）：推导本次写入的会话归属 session_id。

        - 会话 id 由调用方（/api/chat 请求体 -> entropy_bus 线程局部载体 ->
          cognitive）经**既有可选参数** meta 透传而来，不新增方法签名参数；
        - 开关关闭（MEMORY_P2_2_ENABLED=False）时恒返回 None —— 列保持 NULL，
          与 P2-1 之后的行为完全一致（等价一键回滚）。
        """
        if not _p2_2_enabled():
            return None
        md = meta if isinstance(meta, dict) else {}
        return _clean_session_id(md.get("session_id"))

    def _project_id_for(self, meta: Optional[dict]) -> Optional[str]:
        """P2-2 补齐（2026-09-26）：推导本次写入的项目归属 project_id（工程路径口径）。

        - 取数优先级：meta 显式键（project_id/project_path/project/cwd/workdir）
          → config.CURRENT_PROJECT_ID → MEMORY_PROJECT_ROOT → MEMORY_PROJECT_DEFAULT；
        - 归一化为稳定标识（见 _normalize_project_id），推导不到返回 None（列保持 NULL）；
        - 关闭 MEMORY_P2_2_PROJECT_ENABLED 时恒返回 None —— 回到"project_id 恒为 NULL"
          的原行为（一键回退）；仅打标不参与任何删除/覆盖。
        """
        return _project_id_from(meta)

    def _insert_memory(self, entry_type: str, name: str, content: str,
                       source: str = "chat", dedup_key: Optional[str] = None,
                       meta: Optional[dict] = None,
                       defer_embed: bool = False,
                       skip_embed: bool = False) -> tuple[int, bool]:
        # P0-2（2026-09-21）治理：内容主键化去重 —— 默认 key 由"name+content 拼接"
        # 改为"内容摘要主键"（_content_key）：同一内容跨 session / 跨 entry_type /
        # 跨重启命中同一主键，从源头消除"同文本多条并存"。
        key = dedup_key or self._content_key(name, content)
        # P0-2 写入侧质量门：元对话/自指类与测试口令/凭据类文本拒收（不入库）。
        # core 条目（用户手工录入的画像/目标/项目上下文）例外"元对话"判定——
        # 用户可能主动记录含第一人称自指的内容；凭据类文本则一律拒收。
        # 返回 (0, False) 表示未落库，调用方须按"实际入库"计数。
        if _govern_enabled():
            _raw_w = "%s\n%s" % (name or "", content or "")
            _is_core = str(entry_type or "").strip().lower() == "core"
            if _secret_hit(_raw_w):
                logger.info("P0-2 写入侧拦截（测试口令/凭据类）：type=%s name=%s",
                            entry_type, str(name)[:40])
                return 0, False
            if (not _is_core) and _metatalk_hit(_raw_w) and not _LANDED_RE.search(_raw_w):
                logger.info("P0-2 写入侧拦截（元对话/自指类）：type=%s name=%s",
                            entry_type, str(name)[:40])
                return 0, False
            # P0-2.2（2026-09-21）收口补强：自指回声的写入侧底座拦截。
            # 真实入口（ingest_conversation / ingest_remote_conversation）已在入口拦截，
            # 但底层 add_memory 直调路径此前无该判据（实测问句回声可经此落库）。
            # 以标题为主体判定（与 _quality_ok 的"标题优先"口径一致，避免长正文洗白）；
            # core 条目例外（用户手工录入的画像/目标可能为自指表述）；判据受
            # MEMORY_GOVERN_SELF_ECHO_FILTER 控制，关闭即回退旧行为。
            if (not _is_core) and self_echo_hit(name):
                logger.info("P0-2.2 写入侧拦截（自指回声）：type=%s name=%s",
                            entry_type, str(name)[:40])
                return 0, False
        # P2-1：layer/pinned 打标（开关关闭时均为 None → 写 NULL，等同改前行为）
        layer, pinned = self._layer_pin_for(entry_type, meta)
        # P2-2：会话归属打标（开关关闭/未携带时均为 None → 写 NULL，等同 P2-1 行为）
        session_id = self._session_id_for(meta)
        # P2-2 补齐（2026-09-26）：项目归属打标（工程路径口径；开关关闭/推导不到
        # 时均为 None → 写 NULL，等同改前行为）
        project_id = self._project_id_for(meta)
        # P3-1（2026-09-26）：ADD-only 追加 —— 同话题「内容演进」不再覆盖旧行，
        # 改为「关旧窗 + 追加新行」，旧行内容/状态一律不动，历史版本可回溯。
        # 判定口径（推荐口径）：**向量相似** —— 新内容向量 vs 同类型活动条目向量
        # 的余弦最高分 ≥ MEMORY_P3_ADD_ONLY_VEC_MIN（不做文本包含判定）。
        # 主闸 / 子开关关闭时不进入任何分支：pred 恒为 None、SQL 逐字不变，
        # 覆盖合并语义与改造前逐位一致（一键回滚）。判定在取锁前完成，避免
        # 死锁（self._lock 为非重入 Lock）。
        _p3_add_on = _p3_on("MEMORY_P3_ADD_ONLY_ENABLED")
        # P3 写入侧落列（2026-09-26，验收建议②）：valid_from 落列与 ADD-only 解耦。
        # ``_p3_fill_vf`` 只决定"是否落 valid_from / 是否做重申开窗"；内容覆盖合并
        # 语义、前驱关窗与追加新行仍完全由 ``_p3_add_on`` 决定。两者皆关时不进入
        # 任何分支（SQL 与改造前逐字一致，一键回滚）。
        _p3_fill_vf = _p3_add_on or _p3_on("MEMORY_P3_VALID_FROM_ENABLED")
        _p3_pred = None
        _p3_now = None
        if _p3_add_on and not skip_embed:
            _p3_now = datetime_now_str()
            try:
                _p3_pred = self._p3_find_predecessor(
                    entry_type, name, content, skip_embed=skip_embed)
            except Exception as exc:  # noqa: BLE001
                logger.debug("P3-1 前驱向量判定跳过: %s", exc)
                _p3_pred = None
        elif _p3_fill_vf:
            _p3_now = datetime_now_str()
        with self._lock:
            row = self._find_existing_memory(entry_type, key, name, content)
            if row:
                mid, old_content = int(row[0]), row[1]
                # 保留更完整正文（既有语义）；核心条目（layer='core' / entry_type='core'）
                # 例外走"显式覆盖"——核心块是用户手工录入的画像/目标/项目上下文，
                # 改短同样应生效，否则手工录入入口无法修正既有内容。
                _force = (layer == "core") or \
                    (str(entry_type or "").strip().lower() == "core")
                new_content = content if (_force or
                                          len(str(old_content or "")) < len(str(content or ""))) \
                    else old_content
                # P2-1：layer 只在原值为 NULL 时补齐（COALESCE 不覆盖既有分层）；
                # pinned 只升不降（MAX 保底原值，None → 0 不改变原值）
                self._conn.execute(
                    "UPDATE memory_entries SET name=?, content=?, metadata=?, "
                    "strength=MIN(strength+0.1, 2.0), status='active', "
                    "last_access=datetime('now'), updated_at=datetime('now'), "
                    "layer=COALESCE(layer, ?), "
                    "pinned=MAX(COALESCE(pinned, 0), COALESCE(?, 0)), "
                    "session_id=COALESCE(session_id, ?), "
                    "project_id=COALESCE(project_id, ?) "
                    "WHERE id=?",
                    (name, new_content, json.dumps(meta or {}, ensure_ascii=False),
                     layer, pinned, session_id, project_id, mid))
                # P3-1：同内容重复写入 = "重新断言"。窗口此前可能已被新版本关闭，
                # 此处只补开窗口（valid_to 置空；valid_from 空则回落 created_at），
                # 不改动任何内容列；落列开关（含 ADD-only 联动）关闭时不执行
                # （SQL 与改造前逐字一致）。
                if _p3_fill_vf:
                    try:
                        self._conn.execute(
                            "UPDATE memory_entries SET valid_to=NULL, "
                            "valid_from=COALESCE(NULLIF(valid_from, ''), "
                            "COALESCE(NULLIF(created_at, ''), ?)) WHERE id=?",
                            (_p3_now, mid))
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("P3-1 重申开窗跳过: %s", exc)
                self._conn.commit()
                return mid, True
            # P3-1 追加分支：无同内容行、但存在同话题前驱（内容已演进）→
            # 先关前驱窗口（留痕：前驱 id / 关窗时间 / 冲突证据），再落新行。
            if _p3_add_on and _p3_pred is not None:
                try:
                    _verdict = _p3_temporal.conflict_verdict(
                        _p3_pred.get("content"), content,
                        _p3_pred.get("similarity"))
                    self._p3_close_window(int(_p3_pred["id"]), {
                        "predecessor_id": int(_p3_pred["id"]),
                        "reason": str(_verdict.get("reason") or ""),
                    }, hold_lock=False)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("P3-1 前驱关窗跳过: %s", exc)
            if _p3_fill_vf:
                cur = self._conn.execute(
                    "INSERT INTO memory_entries (entry_type, name, content, source, "
                    "dedup_key, metadata, layer, pinned, session_id, project_id, "
                    "valid_from, valid_to) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                    (entry_type, name, content, source, key or None,
                     json.dumps(meta or {}, ensure_ascii=False), layer, pinned,
                     session_id, project_id, _p3_now))
            else:
                cur = self._conn.execute(
                    "INSERT INTO memory_entries (entry_type, name, content, source, "
                    "dedup_key, metadata, layer, pinned, session_id, project_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (entry_type, name, content, source, key or None,
                     json.dumps(meta or {}, ensure_ascii=False), layer, pinned,
                     session_id, project_id))
            mid = int(cur.lastrowid)
            self._conn.commit()
        if not defer_embed:
            self._ensure_memory_embedding("memory", mid)
        return mid, False

    def _find_existing_memory(self, entry_type: str, key: str,
                              name: Any, content: Any) -> Optional[tuple]:
        """P1-2（2026-09-15）双写去重补齐：按 dedup_key 幂等查找既有行。

        相比旧实现的两处补齐：
        1. 状态范围放宽到 active+archived——同 dedup_key 的已归档条目同样
           视为"已入库"，合并复活而非再插新行（避免"同内容二进 → 旧行已
           归档 → 再插一条"的重复沉淀）；
        2. 兜底归一化 key——不同调用方 dedup_key 构造规则不一致（如
           ingest_conversation 用 "exp:"+user_text、add_memory 用默认
           name+content）时，按正文归一化 md5 再查一次，同内容跨 key 也
           合并，真正实现"同内容不重复入库"。
        """
        if key:
            cur = self._conn.execute(
                "SELECT id, content FROM memory_entries "
                "WHERE entry_type=? AND dedup_key=? "
                "AND status IN ('active','archived') "
                "ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, id LIMIT 1",
                (entry_type, key))
            row = cur.fetchone()
            if row:
                return row
        # P1-2 修复（2026-09-15 1951）：跨 key 双写去重——主查询 key 未命中后
        # 无条件再按 name+content 归一化指纹查一次（不再要求 fallback != key）。
        # fallback 与 key 相同（调用方未传 dedup_key 走默认构造）时主查询已覆盖
        # 同条件，跳过避免重复查询；不同时补查非归一化前缀 key 构造的调用方。
        fallback = self._dedup_key(str(name or "") + " " + str(content or ""))
        if fallback and fallback != key:
            cur = self._conn.execute(
                "SELECT id, content FROM memory_entries "
                "WHERE entry_type=? AND dedup_key=? "
                "AND status IN ('active','archived') "
                "ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, id LIMIT 1",
                (entry_type, fallback))
            row = cur.fetchone()
            if row:
                return row
        # 内容级兜底：库中存量行可能使用任意前缀 key（ingest 的 "exp:" / fact 的
        # "fact:"），归一化 key 无法命中；对同 entry_type 存量行按正文归一化指纹
        # 匹配，实现真正"同内容不重复入库"。仅主查询+fallback 双 miss 时触发
        # （小库 O(N)，万级记忆仅在去重 miss 场景付出该成本）。
        content_digest = self._dedup_key(str(content or ""))
        if content_digest:
            cur = self._conn.execute(
                "SELECT id, content FROM memory_entries "
                "WHERE entry_type=? AND status IN ('active','archived') "
                "ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, id",
                (entry_type,))
            for rid, rcontent in cur.fetchall():
                if rcontent and self._dedup_key(str(rcontent)) == content_digest:
                    return (rid, rcontent)
        # P0-2（2026-09-21）治理：跨 entry_type 内容主键兜底 —— 同一内容以不同
        # entry_type（如 experience / fact）写入时，此前会各留一条形成"同文本
        # 多条并存"；此处以内容摘要主键在**全表**再查一次，命中即合并到既有行
        # （entry_type 保持既有值），实现"同内容只留一条"。
        # 开关：MEMORY_GOVERN_DEDUP_CROSS_TYPE（默认 on；关闭即回滚该子项）。
        if _govern_enabled() and bool(getattr(config, "MEMORY_GOVERN_DEDUP_CROSS_TYPE", True)):
            if content_digest:
                cur = self._conn.execute(
                    "SELECT id, content FROM memory_entries "
                    "WHERE status IN ('active','archived') "
                    "ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, id")
                for rid, rcontent in cur.fetchall():
                    if rcontent and self._dedup_key(str(rcontent)) == content_digest:
                        return (rid, rcontent)
        return None

    def ingest_conversation(self, user_text: Any, reply_text: Any,
                            meta: Optional[dict] = None,
                            defer_embed: bool = False,
                            skip_embed: bool = False) -> dict:
        """对话写入时自动沉淀记忆（去重，避免重复沉淀）。

        1) 整轮对话沉淀为 experience 实体（既有 v7 通道，走 add_entity，
           与后面真正写入时以同一个 add_entity 幂等合并）；
        2) 对话摘要进入 memory_entries（experience 条目，dedup_key 幂等合并）；
        3) 从回复中抽取的事实/经验短句进入 memory_entries（fact 条目）。
        defer_embed=True 表示延迟补向量（由后台线程批量补齐）。
        """
        user_text = str(user_text or "").strip()
        reply_text = str(reply_text or "").strip()
        # P0-2：blocked 记录被写入侧质量门拦截（未落库）的条数
        result = {"added": 0, "facts": 0, "merged": False, "blocked": 0}
        if not user_text or len(reply_text) < 8:
            return result
        if not getattr(config, "MEMORY_INGEST_ENABLED", True):
            return result
        # P0-2.2（2026-09-21）：自指回声拦截 —— 纯询问式输入整轮不沉淀
        # （实测 id 1165–1168：用户问句自身被沉淀为 experience / fact 条目）。
        if self_echo_hit(user_text):
            result["blocked"] += 1
            logger.debug("P0-2.2 写入侧拦截（自指回声）：%s", user_text[:40])
            return result
        title = user_text[:60].replace("\n", " ")
        content = (f"用户请求：{user_text[:int(getattr(config, 'MEMORY_USER_MAX_CHARS', 800))]}\n"
                   f"处理结果：{reply_text[:int(getattr(config, 'MEMORY_REPLY_MAX_CHARS', 1600))]}")
        # P2-2（2026-09-19）会话归属：本轮会话 id 从 meta 统一提取，供对话摘要与
        # 事实条目共用（fact 条目 meta 只带 from，必须显式合并，否则事实条目丢归属）。
        _sid_meta: dict = {}
        if _p2_2_enabled():
            _sid_v = _clean_session_id((meta or {}).get("session_id")
                                       if isinstance(meta, dict) else None)
            if _sid_v:
                _sid_meta = {"session_id": _sid_v}
        if not _quality_ok(title or " ", content):
            # P0-2：整轮被质量门拒收时如实计入 blocked（未落库），便于观测。
            result["blocked"] += 1
            return result
        # 1) 经验实体（向后兼容既有检索通道 / GUIs）
        eid = self.add_entity(title, "experience", content, metadata=(meta or {}))
        result["added"] += 1
        if not defer_embed:
            self._ensure_memory_embedding("entity", eid)
        # 2) 对话摘要记忆条目
        _mid, merged = self._insert_memory("experience", title, content,
                                           source="chat",
                                           dedup_key=self._dedup_key("exp:" + user_text),
                                           meta=meta or {}, defer_embed=defer_embed,
                                           skip_embed=skip_embed)
        result["merged"] = merged
        # P0-2：_insert_memory 返回 id=0 表示被写入侧质量门拦截（未落库），
        # 计数必须如实反映"实际入库"而非"尝试写入"。
        if int(_mid or 0) > 0:
            result["added"] += 1
        else:
            result["blocked"] += 1
        # 3) 事实/经验摘要（P2-2：meta 显式合并本轮 session_id，事实条目同样带归属）
        for fact in self._summarize_facts(reply_text):
            _fid, _ = self._insert_memory("fact", fact[:60], fact, source="chat",
                                          dedup_key=self._dedup_key("fact:" + fact),
                                          meta=dict({"from": user_text[:40]}, **_sid_meta),
                                          defer_embed=defer_embed,
                                          skip_embed=skip_embed)
            if int(_fid or 0) > 0:
                result["facts"] += 1
            else:
                result["blocked"] += 1
        return result

    def _ensure_memory_embedding(self, table: str, row_id: int) -> None:
        """立即为单行（entities 或 memory_entries）补向量；失败静默等线程重算。"""
        try:
            if table == "memory":
                row = self._conn.execute(
                    "SELECT name, content FROM memory_entries WHERE id=?", (row_id,)).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT name, content FROM entities WHERE id=?", (row_id,)).fetchone()
            if not row:
                return
            name, content = row
            if not _quality_ok(name, content):
                return
            vecs = self.get_embedder().embed([_embed_text(name, content)])
            if vecs:
                self.update_embedding_row(table, row_id, vec_to_blob(vecs[0]))
        except Exception as exc:  # noqa: BLE001
            logger.debug("立即补向量失败 %s id=%s: %s", table, row_id, exc)

    def bootstrap_from_history(self, history_files: Optional[list] = None,
                               archive_dir: Optional[str] = None,
                               limit: Optional[int] = None,
                               defer_embed: bool = True,
                               skip_embed: bool = True) -> dict:
        """把存量对话历史分批沉淀进 memory_entries（去重幂等，可反复执行）。

        默认读取 config.CHAT_HISTORY_FILE；archive_dir 可指向按月归档目录，
        归档文件要求命名含 chat_ 且为 jsonl（逐行 {"role":...,"content":...}）。
        skip_embed=True（默认）：回溯回填不做 P3 前驱向量判定，纯 SQLite 写入，
        消除冷启动同步 embed（Ollama HTTP）挂起；运行期 ingest_conversation
        单独调用仍走原向量判定（该参数独立于 defer_embed，语义不耦合）。
        """
        result = {"pairs": 0, "facts": 0, "entries_added": 0, "files": 0}
        files: list[str] = []
        if isinstance(history_files, (list, tuple, set)):
            files.extend(str(f) for f in history_files if f)
        elif history_files:
            files.append(str(history_files))
        if not files:
            hist = getattr(config, "CHAT_HISTORY_FILE", None)
            if hist and os.path.exists(hist):
                files.append(hist)
        if archive_dir:
            dirs = archive_dir if isinstance(archive_dir, (list, tuple, set)) else [archive_dir]
            for ad in dirs:
                if ad and os.path.isdir(ad):
                    files.extend(sorted(str(p) for p in Path(ad).glob("chat_*.jsonl")))
        pair = 0
        buf_user: Optional[str] = None
        for fp in files:
            if not fp or not os.path.exists(fp):
                continue
            try:
                fh = open(fp, encoding="utf-8", errors="ignore")
            except OSError:
                continue
            with fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:  # noqa: BLE001
                        continue
                    if not isinstance(rec, dict):
                        continue
                    role = str(rec.get("role") or "")
                    content = str(rec.get("content") or "").strip()
                    if role == "user" and content:
                        buf_user = content
                    elif role == "assistant" and content and buf_user:
                        before = self._active_memory_count()
                        r = self.ingest_conversation(
                            buf_user, content, defer_embed=defer_embed,
                            skip_embed=skip_embed)
                        result["entries_added"] += (self._active_memory_count() - before)
                        result["facts"] += r["facts"]
                        pair += 1
                        buf_user = None
                        if limit and pair >= int(limit):
                            break
            result["files"] += 1
            if limit and pair >= int(limit):
                break
        result["pairs"] = pair
        return result

    def _active_memory_count(self) -> int:
        try:
            return int(self._conn.execute(
                "SELECT COUNT(*) FROM memory_entries WHERE status='active'").fetchone()[0])
        except Exception:  # noqa: BLE001
            return 0

    def search_memory(self, query: str, limit: int = 10,
                      entry_type: Optional[str] = None,
                      include_archived: bool = False) -> list[dict]:
        """关键词检索全量记忆（memory_entries），供内部直接调用。"""
        sql = ("SELECT id, entry_type, name, content, source, strength, "
               "created_at, last_access, metadata FROM memory_entries WHERE 1=1")
        params: list = []
        if not include_archived:
            sql += " AND status='active'"
        if entry_type:
            sql += " AND entry_type=?"
            params.append(entry_type)
        # P1（2026-09-19）：本地关键词检索排除远程域，避免远程会话内容进入本地召回
        if _exclude_remote():
            sql += " AND COALESCE(layer, '')<>?"
            params.append(_remote_layer())
        sql += " AND (name LIKE ? OR content LIKE ?) ORDER BY "
        sql += "status='active' DESC, strength DESC, last_access DESC LIMIT ?"
        params += [f"%{query}%", f"%{query}%", int(limit)]
        with self._lock:
            cur = self._conn.execute(sql, params)
            return [dict(zip(["id", "entry_type", "name", "content", "source",
                              "strength", "created_at", "last_access", "metadata"], row))
                    for row in cur.fetchall()]

    def search_memory_scoped(self, query: str, limit: int = 10,
                             entry_type: Optional[str] = None,
                             include_archived: bool = False,
                             scope: Optional[str] = None,
                             session_id: Optional[str] = None,
                             project_id: Optional[str] = None) -> list[dict]:
        """P2-2 补齐（2026-09-26）：带会话/项目范围的关键词检索（新增公开方法）。

        返回字段与排序口径与 search_memory 完全一致，仅额外按归属列做可见性裁剪：

        - scope：入参优先，缺省回落 config.MEMORY_P2_2_ISOLATION_LEVEL；
          非法值一律按 off。off 时**直接转发 search_memory**，行为逐字相同
          （默认配置即走此路，一键回退）。
        - session：仅保留 session_id 为空（全局沉淀）或 == 当前会话的条目；
          当前会话缺省取 entropy_bus 的线程局部会话 id（与写入侧同源）。
        - project：仅保留 project_id 为空或 == 当前项目的条目；当前项目缺省取
          CURRENT_PROJECT_ID，未配置时回落归一化工程根（与写入侧同源口径）。
        - 归属列为 NULL/'' 的存量行视为全局可见，不会被误伤；拿不到"当前范围"
          标识、或归属列读取异常时不做裁剪（宁可多召回也不误杀）。
        - 既有 search_memory 的签名与实现零改动（本方法以扩大候选池 + 二次裁剪
          实现）。
        """
        _legal = tuple(getattr(config, "MEMORY_P2_2_ISOLATION_LEVELS",
                               ("off", "session", "project")))
        _lvl = str(scope if scope is not None
                   else getattr(config, "MEMORY_P2_2_ISOLATION_LEVEL", "off")
                   or "off").lower()
        if _lvl not in _legal:
            _lvl = "off"
        def _base(n: int) -> list:
            return self.search_memory(query, limit=n, entry_type=entry_type,
                                      include_archived=include_archived)
        if _lvl == "off":
            return _base(int(limit))
        # 当前范围标识（与写入侧同源）
        if _lvl == "session":
            _cur = _clean_session_id(session_id) or ""
            if not _cur:
                try:
                    try:
                        from backend.core.entropy_bus import get_entropy_bus
                    except Exception:  # noqa: BLE001
                        from ..core.entropy_bus import get_entropy_bus
                    _cur = str(get_entropy_bus().get_session() or "")
                except Exception:  # noqa: BLE001
                    _cur = ""
        else:
            _p = str(project_id or "").strip()
            _cur = _normalize_project_id(_p) if _p else _current_project_id()
        if not _cur:
            return _base(int(limit))
        _col = "session_id" if _lvl == "session" else "project_id"
        _pool = max(int(limit) * 4, 40)
        base = _base(_pool)
        if not base:
            return []
        _ids = [int(x.get("id")) for x in base if x.get("id") is not None]
        if not _ids:
            return []
        try:
            _marks = ",".join("?" for _ in _ids)
            with self._lock:
                _rows = self._conn.execute(
                    "SELECT id, COALESCE(" + _col + ", '') FROM memory_entries "
                    "WHERE id IN (" + _marks + ")", _ids).fetchall()
        except Exception as exc:  # noqa: BLE001
            logger.debug("search_memory_scoped 归属列读取跳过: %s", exc)
            return base[:int(limit)]
        _ok = set()
        for _rid, _sc in _rows:
            _sc = str(_sc or "")
            if not _sc or _sc == _cur:
                _ok.add(int(_rid))
        _out = [x for x in base if int(x.get("id")) in _ok]
        _dropped = len(base) - len(_out)
        if _dropped:
            logger.debug("search_memory_scoped[%s] 候选 %d 条，剔除跨域 %d 条",
                         _lvl, len(base), _dropped)
        return _out[:int(limit)]

    # ------------------------------------------------------------------
    # 维护机制：去重 / 衰减 / 归档
    # ------------------------------------------------------------------
    # P2-1（2026-09-19）L1 常驻核心记忆：pinned / layer 读写链路 + core 条目
    # 说明：以下全部为新增方法，KnowledgeGraph 既有 23 个公开方法签名零改动；
    # 关闭 config.MEMORY_P2_1_ENABLED 后写入侧不再打标、核心块渲染返回空。
    # ------------------------------------------------------------------
    def set_memory_layer(self, entry_id: int, layer: Optional[str]) -> bool:
        """给既有条目设置 layer（None 表示清回未分层）。返回是否命中该行。"""
        try:
            with self._lock:
                cur = self._conn.execute(
                    "UPDATE memory_entries SET layer=?, updated_at=datetime('now') "
                    "WHERE id=?", (layer, int(entry_id)))
                self._conn.commit()
                return bool(cur.rowcount)
        except Exception as exc:  # noqa: BLE001
            logger.debug("set_memory_layer 失败 id=%s: %s", entry_id, exc)
            return False

    def set_memory_pinned(self, entry_id: int, pinned: bool = True) -> bool:
        """把既有条目置顶 / 取消置顶；置顶条目会进入 L1 常驻核心块。"""
        try:
            with self._lock:
                cur = self._conn.execute(
                    "UPDATE memory_entries SET pinned=?, updated_at=datetime('now') "
                    "WHERE id=?", (1 if pinned else 0, int(entry_id)))
                self._conn.commit()
                return bool(cur.rowcount)
        except Exception as exc:  # noqa: BLE001
            logger.debug("set_memory_pinned 失败 id=%s: %s", entry_id, exc)
            return False

    def upsert_core_memory(self, kind: str, content: str,
                           name: Optional[str] = None) -> tuple[int, bool]:
        """手工录入 / 覆盖 L1 常驻核心记忆（核心三块：画像 / 目标 / 项目上下文）。

        P2 已定口径：核心三块首启为空，本方法即"手工录入入口"；
        同一 kind 幂等覆盖（dedup_key='core:<kind>'），重复录入不堆叠重复条目。
        返回 (id, merged)：merged=True 表示覆盖了既有条目而非新建。
        """
        kind_s = str(kind or "").strip().lower()
        if not kind_s:
            return 0, False
        label = _core_labels().get(kind_s, kind_s)
        md = {"layer": "core", "pinned": True, "core_kind": kind_s}
        return self.add_memory("core", name or ("[核心] " + label),
                               str(content or ""), source="core", meta=md,
                               dedup_key=self._dedup_key("core:" + kind_s))

    def list_core_memory(self) -> list:
        """列出当前生效的 L1 常驻核心记忆（pinned=1 或 layer='core' 的 active 条目）。

        排序：核心三类按 config.MEMORY_CORE_KINDS 顺序（画像 → 目标 → 项目），
        其余按 id 升序，保证注入文本顺序稳定。
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, entry_type, name, content, layer, pinned, status, "
                "metadata, created_at, updated_at FROM memory_entries "
                "WHERE status='active' AND " + _CORE_WHERE + " "
                "ORDER BY id ASC").fetchall()
        keys = ["id", "entry_type", "name", "content", "layer", "pinned",
                "status", "metadata", "created_at", "updated_at"]
        out = []
        for r in rows:
            item = dict(zip(keys, r))
            try:
                md = json.loads(item.get("metadata") or "{}")
            except Exception:  # noqa: BLE001
                md = {}
            item["core_kind"] = str(md.get("core_kind") or "") if isinstance(md, dict) else ""
            out.append(item)
        order = {k: i for i, k in enumerate(_core_kinds())}
        out.sort(key=lambda x: (order.get(x.get("core_kind") or "", 99),
                                int(x.get("id") or 0)))
        return out

    def build_core_memory_block(self, char_cap: Optional[int] = None) -> str:
        """渲染 L1 常驻核心记忆文本块（供 system prompt 注入）。

        首启为空（无核心条目）时返回 '' —— 调用方据此零副作用跳过注入；
        超出 char_cap 时按条目顺序截断并加省略号，避免常驻块挤占上下文。
        """
        if not _p2_1_enabled():
            return ""
        try:
            items = self.list_core_memory()
        except Exception as exc:  # noqa: BLE001
            logger.debug("读取核心记忆失败: %s", exc)
            return ""
        if not items:
            return ""
        cap = int(char_cap if char_cap is not None
                  else getattr(config, "MEMORY_CORE_CHAR_CAP", 1200))
        labels = _core_labels()
        lines, used = [], 0
        for it in items:
            kind = str(it.get("core_kind") or it.get("entry_type") or "").strip()
            label = labels.get(kind, kind or "核心记忆")
            body = " ".join(str(it.get("content") or "").split())
            for tpl in ("用户请求：", "用户请求:", "处理结果：", "处理结果:"):
                body = body.replace(tpl, " ")
            body = body.strip()
            if not body:
                continue
            line = "- 【%s】%s" % (label, body)
            if cap > 0 and used + len(line) > cap:
                remain = cap - used
                if remain > 20:
                    lines.append(line[:remain] + "…")
                break
            lines.append(line)
            used += len(line)
        return "\n".join(lines)

    def core_memory_stats(self) -> dict:
        """P2-1 可观测：核心条目数 / layer 分布 / 开关状态（供 GUI、诊断与验收）。"""
        with self._lock:
            total = int(self._conn.execute(
                "SELECT COUNT(*) FROM memory_entries").fetchone()[0])
            active_n = int(self._conn.execute(
                "SELECT COUNT(*) FROM memory_entries WHERE status='active'").fetchone()[0])
            core_n = int(self._conn.execute(
                "SELECT COUNT(*) FROM memory_entries WHERE " + _CORE_WHERE).fetchone()[0])
            pinned_n = int(self._conn.execute(
                "SELECT COUNT(*) FROM memory_entries WHERE COALESCE(pinned,0)=1").fetchone()[0])
            rows = self._conn.execute(
                "SELECT COALESCE(NULLIF(layer, ''), '<untagged>') AS l, COUNT(*) "
                "FROM memory_entries GROUP BY l").fetchall()
        return {
            "enabled": _p2_1_enabled(),
            "total": total,
            "active": active_n,
            "core": core_n,
            "pinned": pinned_n,
            "by_layer": {str(r[0]): int(r[1]) for r in rows},
            "core_block_chars": len(self.build_core_memory_block()),
        }

    # ------------------------------------------------------------------
    # P1（2026-09-19）远程独立记忆域：远程/移动端会话的沉淀与回读
    # 保守边界：只写 layer=REMOTE_MEMORY_LAYER 的独立域（绝不写 layer='core'、
    # 绝不置 pinned）；读侧只回读该域自身会话；本地召回/维护均排除该层。
    # 以下全部为新增方法，KnowledgeGraph 既有公开方法签名零改动；
    # 关闭 config.REMOTE_MEMORY_DOMAIN_ENABLED 一键回滚（远程不沉淀也不回读）。
    # ------------------------------------------------------------------
    def _insert_remote_memory(self, entry_type: str, name: str, content: str,
                              source: str = "remote",
                              dedup_key: Optional[str] = None,
                              meta: Optional[dict] = None,
                              defer_embed: bool = False) -> tuple:
        """P1 专用写入：只与同 dedup_key 且同远程层的行合并，绝不跨域合并。

        与 _insert_memory 的三处差异（避免污染本地）：
        1. 去重只查 layer=远程层 的既有行，绝不复用 _find_existing_memory 的
           "同 entry_type 内容级兜底"（那会把远程内容并进本地条目）；
        2. 写入强制 layer=远程层、pinned=NULL（不进 L1 核心块）；
        3. session_id 仍走既有 _session_id_for（P2-2 开关口径一致）。
        """
        layer = _remote_layer()
        key = dedup_key or self._dedup_key(name + " " + str(content))
        session_id = self._session_id_for(meta)
        with self._lock:
            row = self._conn.execute(
                "SELECT id, content FROM memory_entries "
                "WHERE entry_type=? AND dedup_key=? AND COALESCE(layer, '')=? "
                "AND status IN ('active','archived') "
                "ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, id LIMIT 1",
                (entry_type, key, layer)).fetchone()
            if row:
                mid = int(row[0])
                self._conn.execute(
                    "UPDATE memory_entries SET name=?, content=?, metadata=?, "
                    "strength=MIN(strength+0.1, 2.0), status='active', "
                    "last_access=datetime('now'), updated_at=datetime('now'), "
                    "layer=?, session_id=COALESCE(session_id, ?) WHERE id=?",
                    (name, content, json.dumps(meta or {}, ensure_ascii=False),
                     layer, session_id, mid))
                self._conn.commit()
                return mid, True
            cur = self._conn.execute(
                "INSERT INTO memory_entries (entry_type, name, content, source, "
                "dedup_key, metadata, layer, pinned, session_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                (entry_type, name, content, source, key or None,
                 json.dumps(meta or {}, ensure_ascii=False), layer, session_id))
            mid = int(cur.lastrowid)
            self._conn.commit()
        if not defer_embed:
            self._ensure_memory_embedding("memory", mid)
        return mid, False

    def ingest_remote_conversation(self, user_text: Any, reply_text: Any,
                                   meta: Optional[dict] = None,
                                   defer_embed: bool = False) -> dict:
        """P1：把远程/移动端一轮对话沉淀进远程独立域（layer=远程层）。

        与本地 ingest_conversation 的边界差异：不写 KG entities、不写核心层，
        只写远程层的 experience/fact 条目（dedup_key 前缀 re:/refact: 与本地隔离）。
        返回 {"added": n, "facts": n, "merged": bool, "layer": str}。
        """
        result = {"added": 0, "facts": 0, "merged": False, "layer": _remote_layer(),
                  "blocked": 0}
        if not _remote_domain_enabled():
            return result
        user_text = str(user_text or "").strip()
        reply_text = str(reply_text or "").strip()
        if not user_text or len(reply_text) < 8:
            return result
        if not getattr(config, "MEMORY_INGEST_ENABLED", True):
            return result
        # P0-2.3（2026-09-21）：与本地 ingest_conversation 对齐——纯询问式输入
        # 不沉淀为记忆（远程通道此前缺失该拦截，实测同族自指回声 id 1165–1168）。
        if self_echo_hit(user_text):
            result["blocked"] += 1
            logger.debug("P0-2.3 远程写入侧拦截（自指回声）：%s", user_text[:40])
            return result
        md: dict = dict(meta) if isinstance(meta, dict) else {}
        md["layer"] = _remote_layer()
        md.pop("pinned", None)          # 远程域绝不置顶（不会进 L1 核心块）
        title = user_text[:60].replace("\n", " ")
        content = ("用户请求："
                   + user_text[:int(getattr(config, "MEMORY_USER_MAX_CHARS", 800))]
                   + "\n处理结果："
                   + reply_text[:int(getattr(config, "MEMORY_REPLY_MAX_CHARS", 1600))])
        if not _quality_ok(title or " ", content):
            return result
        try:
            _mid, merged = self._insert_remote_memory(
                "experience", "[远程] " + title, content, source="remote",
                dedup_key=self._dedup_key("re:" + user_text), meta=md,
                defer_embed=defer_embed)
            result["merged"] = bool(merged)
            result["added"] += 1
            for fact in self._summarize_facts(reply_text):
                self._insert_remote_memory(
                    "fact", fact[:60], fact, source="remote",
                    dedup_key=self._dedup_key("refact:" + fact), meta=md,
                    defer_embed=defer_embed)
                result["facts"] += 1
        except Exception as exc:  # noqa: BLE001
            logger.debug("远程域记忆沉淀失败: %s", exc)
        return result

    def list_remote_memory(self, session_id: Optional[str] = None,
                           limit: Optional[int] = None,
                           entry_type: Optional[str] = None) -> list:
        """P1：回读远程独立域记忆（供远程会话注入"自己的"历史）。

        - session_id 非空：只回读该会话自己的记录（会话隔离，默认口径）；
        - session_id 为空（未携带）：回读远程域最近记录兜底，保证仍有上下文；
        - 只读远程层，绝不触碰本地核心/本地条目；开关关闭返回 []。
        """
        if not _remote_domain_enabled():
            return []
        if not bool(getattr(config, "REMOTE_MEMORY_INJECT_ENABLED", True)):
            return []
        try:
            n = int(limit if limit is not None
                    else getattr(config, "REMOTE_MEMORY_INJECT_TOPK", 6))
        except Exception:  # noqa: BLE001
            n = 6
        if n <= 0:
            return []
        sql = ("SELECT id, entry_type, name, content, created_at, session_id "
               "FROM memory_entries WHERE COALESCE(layer, '')=? AND status='active'")
        params: list = [_remote_layer()]
        sid = _clean_session_id(session_id)
        if sid:
            sql += " AND COALESCE(session_id, '')=?"
            params.append(sid)
        if entry_type:
            sql += " AND entry_type=?"
            params.append(entry_type)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(n))
        try:
            with self._lock:
                rows = self._conn.execute(sql, params).fetchall()
        except Exception as exc:  # noqa: BLE001
            logger.debug("远程域回读失败: %s", exc)
            return []
        keys = ["id", "entry_type", "name", "content", "created_at", "session_id"]
        return [dict(zip(keys, r)) for r in rows]

    def remote_memory_stats(self) -> dict:
        """P1 可观测：远程域条目数 / 会话数 / 开关状态（供 GUI、诊断与验收）。"""
        out = {"enabled": _remote_domain_enabled(), "layer": _remote_layer(),
               "total": 0, "active": 0, "sessions": 0}
        try:
            with self._lock:
                out["total"] = int(self._conn.execute(
                    "SELECT COUNT(*) FROM memory_entries WHERE COALESCE(layer, '')=?",
                    (_remote_layer(),)).fetchone()[0])
                out["active"] = int(self._conn.execute(
                    "SELECT COUNT(*) FROM memory_entries WHERE COALESCE(layer, '')=? "
                    "AND status='active'", (_remote_layer(),)).fetchone()[0])
                out["sessions"] = int(self._conn.execute(
                    "SELECT COUNT(DISTINCT COALESCE(session_id, '')) "
                    "FROM memory_entries WHERE COALESCE(layer, '')=? "
                    "AND COALESCE(session_id, '')<>''",
                    (_remote_layer(),)).fetchone()[0])
        except Exception as exc:  # noqa: BLE001
            logger.debug("远程域统计失败: %s", exc)
        return out

    # ------------------------------------------------------------------
    def maintain(self) -> dict:
        """记忆维护总入口：去重相近条目 → 衰减旧记忆 → 超期沉淀归档。"""
        summary = {"dedupe_merged": 0, "decayed": 0, "archived": 0}
        try:
            summary["dedupe_merged"] = self._dedupe_close_entries()
        except Exception as exc:  # noqa: BLE001
            logger.debug("记忆去重失败: %s", exc)
        try:
            summary["decayed"] = self._decay_stale()
        except Exception as exc:  # noqa: BLE001
            logger.debug("记忆衰减失败: %s", exc)
        try:
            summary["archived"] = self._archive_stale()
        except Exception as exc:  # noqa: BLE001
            logger.debug("记忆归档失败: %s", exc)
        # P3-4：窗口巡检接线（只读统计，不动数据）。开关关闭时不新增任何返回键，
        # maintain 返回体与改造前逐字一致（一键回退）。
        if _p3_on("MEMORY_P3_WINDOW_PATROL_ENABLED"):
            try:
                summary["window_patrol"] = self._p3_patrol_windows()
            except Exception as exc:  # noqa: BLE001
                logger.debug("P3-4 窗口巡检接线跳过: %s", exc)
        if any(summary.values()):
            self._vec_cache.clear()
        return summary

    def _dedupe_close_entries(self, threshold: Optional[float] = None) -> int:
        """相近条目合并：字符 3-gram 相似度达阈值时合并，保留更早的条目，
        其余置为 archived（不删除数据）。返回合并条数。

        相似度采用「最小覆盖率」：inter / min(lenA, lenB)——近似重复的
        短事实文本 A 往往被 B 完整包含，严格 Jaccard 会因 B 尾部多几句
        而被显著拉低（实测几乎相同的两句话只有 0.77），覆盖率更贴合
        "一条是另一条的近超集"这一去重语义。同时用长度比护栏避免
        短句作为长文子集的误合并。
        """
        threshold = float(threshold if threshold is not None
                          else getattr(config, "MEMORY_DEDUP_THRESHOLD", 0.92))
        scan_max = int(getattr(config, "MEMORY_DEDUP_MAX_SCAN", 200))
        merged = 0
        with self._lock:
            for (etype,) in self._conn.execute(
                    "SELECT DISTINCT entry_type FROM memory_entries "
                    "WHERE status='active'"):
                rows = self._conn.execute(
                    "SELECT id, name, content FROM memory_entries "
                    "WHERE entry_type=? AND status='active' AND " + _local_only_where() + " "
                    "ORDER BY id LIMIT ?",
                    (etype, scan_max)).fetchall()
                for i in range(len(rows)):
                    ri = rows[i]
                    ti = _ngrams((ri[1] or "") + "。" + (ri[2] or ""))
                    if not ti:
                        continue
                    for j in range(i + 1, len(rows)):
                        rj = rows[j]
                        tj = _ngrams((rj[1] or "") + "。" + (rj[2] or ""))
                        if not tj:
                            continue
                        lo, hi = min(len(ti), len(tj)), max(len(ti), len(tj))
                        if lo / hi < 0.55:          # 长度悬殊护栏：避免短句子集误合并
                            continue
                        sim = len(ti & tj) / min(len(ti), len(tj))
                        if sim >= threshold:
                            # P2-1：核心条目（pinned/layer='core'）永不被去重归档
                            self._conn.execute(
                                "UPDATE memory_entries SET status='archived', "
                                "archived_at=datetime('now'), updated_at=datetime('now') "
                                "WHERE id=? AND " + _local_only_where(), (rj[0],))
                            merged += 1
            self._conn.commit()
        return merged

    def _decay_stale(self) -> int:
        """旧记忆权重衰减：超过 MEMORY_DECAY_DAYS 未访问的条目 strength 乘因子
        （下限 MEMORY_DECAY_FLOOR），使主检索库整体更精简。

        P2-1：核心条目（pinned=1 / layer='core'）不参与衰减，保证 L1 常驻块稳定。
        """
        days = int(getattr(config, "MEMORY_DECAY_DAYS", 90))
        factor = float(getattr(config, "MEMORY_DECAY_FACTOR", 0.5))
        floor = float(getattr(config, "MEMORY_DECAY_FLOOR", 0.2))
        with self._lock:
            cur = self._conn.execute(
                "UPDATE memory_entries SET strength=MAX(?, strength*?), "
                "updated_at=datetime('now') "
                "WHERE status='active' AND last_access < datetime('now', ?) "
                "AND strength > ? AND " + _local_only_where(),
                (floor, factor, f"-{int(days)} days", floor))
            self._conn.commit()
        return max(int(cur.rowcount or 0), 0)

    def _archive_stale(self) -> int:
        """超期沉淀归档：访问时间超 MEMORY_ARCHIVE_DAYS 且强度低于
        MEMORY_ARCHIVE_FLOOR 的条目转 archived（主检索库不再召回，保留数据）。

        P2-1：核心条目（pinned=1 / layer='core'）永不被归档。
        """
        days = int(getattr(config, "MEMORY_ARCHIVE_DAYS", 180))
        floor = float(getattr(config, "MEMORY_ARCHIVE_FLOOR", 0.5))
        with self._lock:
            cur = self._conn.execute(
                "UPDATE memory_entries SET status='archived', "
                "archived_at=datetime('now'), updated_at=datetime('now') "
                "WHERE status='active' AND last_access < datetime('now', ?) "
                "AND strength < ? AND " + _local_only_where(),
                (f"-{int(days)} days", floor))
            self._conn.commit()
        return max(int(cur.rowcount or 0), 0)

    def semantic_status(self) -> dict:
        """语义索引可观测状态（供 GUI/诊断）。"""
        pending = self.count_pending_embeddings_all()
        rows = self._load_vector_rows(table="entity")
        mrows = self._load_vector_rows(table="memory")
        emb = self.get_embedder()
        st = self.stats()
        # P2-2 补齐（2026-09-26）：Engine 隔离 / 项目归属可观测项（只读，不改行为）
        try:
            _pin = self._embed_pin_engine()
            _eng_dist = {"memory": {}, "entity": {}}
            with self._lock:
                for _t, _n in (("memory", "memory_entries"), ("entity", "entities")):
                    if self._engine_col_ok(_t):
                        for _e, _c in self._conn.execute(
                                "SELECT COALESCE(embed_engine, ''), COUNT(*) FROM "
                                + _n + " WHERE embedding IS NOT NULL "
                                "AND LENGTH(embedding)>0 GROUP BY 1").fetchall():
                            _eng_dist[_t][str(_e or "<empty>")] = int(_c)
        except Exception:  # noqa: BLE001
            _pin, _eng_dist = "", {"memory": {}, "entity": {}}
        return {
            "entities": st["entities"],
            "embedded": len(rows),
            "pending": pending,
            "model": str(getattr(emb, "model", "") or ""),
            "dim": int(getattr(emb, "dim", 0) or 0),
            "available": emb.available(),
            "memory_entries": st["memory"],
            "memory_active": st["memory_active"],
            "memory_embedded": len(mrows),
            # P2-2 补齐（2026-09-26）
            "p2_2_engine_pin": _pin,
            "p2_2_engine_pin_enforce": bool(
                getattr(config, "MEMORY_EMBED_PIN_ENFORCE", False)),
            "p2_2_allow_legacy": _embed_allow_legacy(),
            "p2_2_engine_dist": _eng_dist,
            "p2_2_isolation_level": str(
                getattr(config, "MEMORY_P2_2_ISOLATION_LEVEL", "off") or "off"),
            "p2_2_project_enabled": _p2_2_project_enabled(),
            "p2_2_current_project_id": _current_project_id(),
            "p2_2_scoped_search": hasattr(self, "search_memory_scoped"),
        }

    def stats(self) -> dict:
        with self._lock:
            e = self._conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
            r = self._conn.execute("SELECT COUNT(*) FROM relations").fetchone()[0]
            m = self._conn.execute("SELECT COUNT(*) FROM memory_entries").fetchone()[0]
            a = self._conn.execute(
                "SELECT COUNT(*) FROM memory_entries WHERE status='active'").fetchone()[0]
            return {"entities": e, "relations": r, "memory": m, "memory_active": a}
