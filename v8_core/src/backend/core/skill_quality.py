# -*- coding: utf-8 -*-
"""P5.8 技能入库质量门（skill quality gate）。

背景
----
P5.7 验收发现技能注入 top-K 混入语义垃圾技能名（「了他的缓存文件处理协议」
「但返回内容较长经验技能」「一篇约200字的桌面文件分类处理协议」），这类名字是
对话残句/指代/条件状语的机械截取，注入后既不能指导执行，又会让该轮
SKILL_CAUSAL_CLOSE 判 fail，把伪负样本灌进 A 账本与 B 因果链。

挂载三条通道：
  1) 写侧·自动提炼  backend/core/strategies/skill_extraction.persist_skill
  2) 写侧·经验结晶  backend/evolution/skill_extractor._persist_skill
  3) 读侧·运行加载  backend/core/cognitive_memory.load_skills（存量脏数据不删，跳过加载）

设计原则
--------
- 纯规则、零依赖、可单测，不调用模型。
- 只拦「语义不成立」的名字，不拦「语义成立但泛化」的名字。
- ASCII 技能名（file_dedup / github_xxx / arxiv_xxx）不做句式与长度判定，避免误伤外部技能包。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Tuple

__all__ = [
    "QUALITY_GATE_VERSION",
    "strip_suffix",
    "core_of",
    "check_skill_name",
    "check_skill",
    "reason_cn",
]

QUALITY_GATE_VERSION = "P5.8-20261121"

SUFFIXES = (
    "经验技能", "专精技能", "避坑技能", "处理协议", "技能", "协议", "模式", "方法",
    "策略", "定律", "框架", "方案",
)

FUNC_HEAD = (
    "但", "而", "却", "则", "就", "也", "还", "又", "因", "若", "当",
    "以及", "并且", "而且", "同时", "另外", "因此", "所以", "由于", "如果",
    "那么", "为了", "随着", "通过", "对于", "关于", "根据", "按照",
    "一段", "一篇", "一条", "一句", "一个", "一种", "一部分", "两者", "其中",
    "上述", "以下", "了", "的", "之", "并", "且", "除非", "即使", "虽然",
    "请", "用", "以", "获得", "向", "往", "替", "轮",
)

FRAGMENT_PATTERNS = (
    re.compile(r"[关放写改摆输存][着至到成就]"),
    re.compile(r"记录至|整理至|输出至|写到|移至|跳转至"),
    re.compile(r"[这那][台个条篇份]"),
)

QUESTION_WORDS = ("是否", "吗", "？", "?", "怎么", "为什么", "如何", "怎样", "多少", "有没有")

ANAPHORA = ("他的", "你的", "我的", "它的", "他们的", "她们的", "两者", "其中",
            "上述", "以下", "该文本", "这次", "那次")

CONDITIONAL = ("情况下", "的时候", "时优先", "在不", "在没有", "在不满")

NOISE_WORDS = ("无意义", "占用的", "填充", "以上内容", "以下内容", "较长", "较长内容")

COLLOQUIAL = ("否则", "就是", "无法进行", "无法确认", "可能是", "而已", "吧", "呢", "啊",
              "很长", "先看看", "可看", "可以看到", "能看")

_CJK = re.compile("[\u4e00-\u9fff]")
_ASCII_NAME = re.compile("^[A-Za-z0-9_\\-. :&/()+]+$")


def strip_suffix(name: str) -> str:
    """剥离合法技能后缀。"""
    n = str(name or "").strip()
    for s in SUFFIXES:
        if n.endswith(s) and len(n) > len(s):
            return n[: -len(s)]
    return n


def core_of(name: str) -> str:
    """技能名核心：去后缀、去空白与标点符号。"""
    return re.sub("[\\s\\W_]+", "", strip_suffix(name))


def _cjk_len(text: str) -> int:
    return len(_CJK.findall(text or ""))


def check_skill_name(name: str) -> Tuple[bool, str]:
    """判定技能名是否准入；返回 (ok, reason)，reason 为英文拒绝码。"""
    raw = str(name or "").strip()
    if not raw:
        return False, "empty_name"
    if "\n" in raw or "\r" in raw or "\t" in raw:
        return False, "control_char"

    if _ASCII_NAME.match(raw) and not _CJK.search(raw):
        if len(raw) > 80:
            return False, "name_too_long"
        return True, ""

    core = core_of(raw)
    if not core:
        return False, "core_empty"
    if _cjk_len(core) > 14:
        return False, "core_too_long"
    if _cjk_len(core) < 2 and not re.search("[A-Za-z]{2,}", core):
        return False, "core_too_short"

    if any(q in core for q in QUESTION_WORDS):
        return False, "question_fragment"
    if any(a in raw for a in ANAPHORA):
        return False, "anaphora_fragment"
    if any(c in core for c in CONDITIONAL):
        return False, "conditional_fragment"
    if any(w in core for w in NOISE_WORDS):
        return False, "noise_word"
    if any(w in core for w in COLLOQUIAL):
        return False, "colloquial_fragment"
    if "：" in raw or ":" in raw:
        return False, "sentence_title"
    if any(p.search(core) for p in FRAGMENT_PATTERNS):
        return False, "mid_sentence_fragment"
    if core.startswith(FUNC_HEAD):
        return False, "func_head"
    if "的" in core:
        return False, "de_particle"
    return True, ""


def check_skill(skill: Dict[str, Any]) -> Tuple[bool, str]:
    """判定技能条目是否准入（名字 + 描述有效性）。"""
    if not isinstance(skill, dict):
        return False, "not_dict"
    ok, reason = check_skill_name(skill.get("name"))
    if not ok:
        return False, reason
    desc = str(skill.get("description") or "").strip()
    if len(desc) < 8:
        return False, "description_too_short"
    return True, ""


_REASON_CN = {
    "empty_name": "空技能名",
    "control_char": "含控制字符",
    "name_too_long": "名称过长",
    "core_empty": "无有效核心词",
    "core_too_long": "核心过长（语句截取）",
    "core_too_short": "核心过短（无领域语义）",
    "question_fragment": "疑问残句",
    "anaphora_fragment": "指代残句",
    "conditional_fragment": "条件状语残句",
    "noise_word": "噪声填充词",
    "colloquial_fragment": "口语残句",
    "func_head": "虚词开头残句",
    "de_particle": "含「的」的句子残片",
    "sentence_title": "长句标题",
    "mid_sentence_fragment": "句中残片",
    "not_dict": "非字典",
    "description_too_short": "描述为空或过短",
}


def reason_cn(reason: str) -> str:
    """拒绝码 -> 中文说明。"""
    return _REASON_CN.get(reason, reason or "未知")
