# -*- coding: utf-8 -*-
"""P2-5 认知核心解耦：技能/模式沉淀策略实现。

由 cognitive.py 对应方法【逐字节迁移】而来（见 p2_5_build.py），
第一个形参 host 即 CognitiveCore 实例（原 self）；函数体逻辑与原方法完全一致。
由 cognitive.py 的 _run_strategy 按 skills/cognitive_strategies/skill_extraction.yaml
描述的 module/func 反射执行（按需加载技能）。
"""

from __future__ import annotations

import logging
import re

import json
import time

from typing import Any, Optional

from ... import config

try:
    from ...security import remote_guard  # noqa: E402 ; 与 cognitive.py 一致降级 None
except Exception:  # noqa: BLE001
    remote_guard = None
from ..cognitive import _skill_noise_hit, _entry_ok, _skill_success_candidate, _extract_theme, _failure_text_from_logs, _FAIL_MODE_CN, Skill
__all__ = ["sanitize_user_text", "extract_skill", "extract_failure_skill", "persist_skill"]

logger = logging.getLogger("ire_agi.cognitive")

# ----------------------------------------------------------------------
# 2026-09-22 缺陷③修复（技能链路·提炼 0 成功）：对话侧用户文本净化。
# 根因：对话链路里的 user_text 常被上一轮渲染残留污染——Markdown 装饰符
#       （* ** ` > #）、PowerShell 提示符行、以及"执行路径：<LOCAL_PATH>\..."/"产出物：..."
#       这类元信息行；而 cognitive._SKILL_NOISE_PATTERNS 含 `[A-Za-z]:\\` 与
#       `C[:\\/]` 等路径特征，于是"用信息方程测试"这类正常请求也被 100% 判为
#       "噪声请求"丢弃（app.log 15:07/15:09 两条即此形态）。
# 解法：净化只作用于"噪声判定 + 主题抽取"，不改动技能落盘描述里的溯源原话。
# ----------------------------------------------------------------------
_MD_DECOR_RE = re.compile(r"[*_`>#~]+")
_PATH_LINE_RE = re.compile(
    r"^\s*(PS\s+[A-Za-z]:|[A-Za-z]:[\\/]|\.{0,2}[\\/]|~[\\/])")
_META_LINE_RE = re.compile(
    r"^\s*[-•\s]*(执行路径|产出物|产物|任务|目标|步骤|结论|状态|备注|路径|说明|"
    r"工具|参数|结果|文件|目录|命令)\s*[:：]")


def sanitize_user_text(text: str) -> str:
    """净化用户文本：去装饰符 / 去路径行 / 去元信息行前缀，返回语义主干。

    纯函数、零副作用；净化结果为空时调用方应回退原文（保证不因净化而丢内容）。
    """
    t = str(text or "")
    if not t.strip():
        return ""
    lines: list[str] = []
    for raw in t.splitlines():
        s = raw.strip()
        if not s:
            continue
        if _PATH_LINE_RE.match(s):
            continue  # 纯路径行：不是任务语义
        if _META_LINE_RE.match(s):
            s = re.sub(r"^\s*[-•\s]*[^:：]{1,6}\s*[:：]\s*", "", s)
            if not s:
                continue
            # 2026-09-22：剥离“路径: xxx”这类元信息前缀后，若残段本身是纯路径则丢弃，
            # 避免把工程路径当成任务语义参与技能名/主题词判定。
            if _PATH_LINE_RE.match(s.strip()):
                continue
        s = re.sub(r"`[^`]*`", " ", s)
        s = _MD_DECOR_RE.sub(" ", s)
        s = re.sub(r"[ \t\u3000]+", " ", s).strip()
        if s:
            lines.append(s)
    return " ".join(lines).strip()


def extract_skill(host, user_text: str, tool_logs: list[dict[str, Any]],
                   success: bool = True) -> bool:
    """自我提炼技能（V8.4 质量门槛版）：好的模式成技能，失败模式成避坑技能。

    - 成功闭环：仅当请求命中可复用任务模式（协议模板 或 动词+主题词）才提炼，
      技能名取协议/主题名，不再整句复制用户原话。
    - 失败闭环：能识别出失败模式时沉淀「XX避坑技能」（复用 failure_lesson 分类），
      闲聊/测试/代码片段/路径探针等噪声一律不固化。
    - 远程会话（手机）同样允许提炼：用户已主动放开用于防御系统训练；
      source 统一加 remote_ 前缀（remote_auto / remote_failure_lesson）以便审计。
    """
    if remote_guard is not None and remote_guard.is_remote():
        # 远程放行：允许把手机端训练闭环固化为技能（供防御系统训练），
        # 落盘来源经 _persist_skill 统一标记 remote_ 前缀；仍不触发演化/记忆
        pass
    try:
        user_text = (user_text or "").strip()
        if not user_text or not tool_logs:
            return False
        # 2026-09-22 缺陷③修复：先净化再做噪声判定 / 主题抽取。
        # 净化结果为空时回退原文（保证不因净化而丢内容）。
        clean_text = sanitize_user_text(user_text) or user_text
        # 噪声过滤：测试消息/路径探针/代码片段/纯闲聊等直接放弃
        if _skill_noise_hit(clean_text):
            logger.info("技能提炼跳过（噪声请求）: %s", clean_text[:40])
            return False
        # 失败闭环：有失败痕迹时走反向避坑技能
        if not success or any(not _entry_ok(e) for e in tool_logs):
            return host._extract_failure_skill(clean_text, tool_logs)
        # 成功闭环：质量门槛筛选可复用模式
        name, desc = _skill_success_candidate(clean_text, len(tool_logs))
        if not name:
            # P1-1 闭环修复（2026-10-02）：推理/逻辑/数学类任务提炼（原口径只认
            # "协议模板 / 动词+主题词"，逻辑题一律判为"无可复用模式"而跳过）。
            name, desc = _reasoning_skill_candidate(clean_text, len(tool_logs))
        if not name:
            logger.info("技能提炼跳过（无可复用模式）: %s", clean_text[:40])
            return False
        return host._persist_skill(name, desc, source="auto")
    except Exception as exc:
        logger.warning("技能提炼失败: %s", exc)
        return False

def extract_failure_skill(host, user_text: str,
                           tool_logs: list[dict[str, Any]]) -> bool:
    """失败反向技能：将失败经验按 failure_lesson 模式归类后结晶为避坑技能。

    无法识别失败模式（unknown）或同名避坑技能已存在时跳过，保持幂等。
    """
    try:
        from ..evolution.failure_lesson import (SUGGESTIONS as _FAIL_SUGGESTIONS,
                                                classify_failure)
    except Exception:
        return False
    fail_txt = _failure_text_from_logs(tool_logs) or user_text
    mode = classify_failure((user_text + " " + fail_txt)[:800])
    if mode == "unknown":
        return False
    cn = _FAIL_MODE_CN.get(mode, mode)
    name = f"{cn}避坑技能"
    if name in host.skills:
        return False  # 已有同类避坑技能，不重复堆叠
    suggestion = ""
    if isinstance(_FAIL_SUGGESTIONS, dict):
        suggestion = _FAIL_SUGGESTIONS.get(mode, "")
    if not suggestion:
        suggestion = "执行前确认前置依赖与配置，执行后按真实产物验证结果。"
    desc = (f"自动提炼避坑技能：执行「{user_text[:80]}」失败（模式={mode}）。"
            f"建议：{suggestion} 失败样例：{fail_txt[:200]}")
    return host._persist_skill(name, desc, source="failure_lesson")

def persist_skill(host, name: str, desc: str, source: str) -> bool:
    """技能统一落盘：内存 + knowledge_graph + skills/<name>.json 三层。

    远程会话（手机）提炼的技能在 source 前加 remote_ 前缀标记审计来源。
    """
    try:
        if remote_guard is not None and remote_guard.is_remote():
            source = "remote_" + source
        # ---- [P5.8 2026-11-21] 技能入库质量门：残句/指代/条件状语/噪声词名拒绝入库 ----
        try:
            from ..skill_quality import check_skill_name, reason_cn
            _qok, _qreason = check_skill_name(name)
            if not _qok:
                logger.info("技能入库拒绝（质量门）: %r 原因=%s source=%s",
                            name, reason_cn(_qreason), source)
                return False
        except Exception as _qexc:  # noqa: BLE001
            logger.debug("技能质量门不可用（放行）: %s", _qexc)
        if name in host.skills:
            return False
        if host.kg.search_entities(name, entity_type="skill"):
            return False
        prompt = (f"{name}（自动提炼，source={source}）：{desc} "
                  "遇到同类任务时按该模式执行，确保不依赖模型自觉。")
        host.kg.add_entity(name, "skill", desc[:300])
        skill = Skill(name=name, description=desc[:300], prompt=prompt[:500], score=0.5)
        skill_dict = skill.to_dict()
        # 改造2：技能绑定工具 schema（确定性规则，未命中保持 null/False）
        bind_fn = getattr(host, "_bind_skill_action", None)
        if callable(bind_fn):
            try:
                skill_dict = bind_fn(skill_dict) or skill_dict
            except Exception:
                pass
        skill_dict["source"] = source
        host.skills[name] = Skill.from_dict(skill_dict)
        safe = re.sub(r'[\\/:*?"<>|]', "_", name)
        fp = config.SKILLS_DIR / f"{safe}.json"
        fp.write_text(json.dumps(skill_dict, ensure_ascii=False, indent=2),
                      encoding="utf-8")
        # P0-2 闭环修复（2026-10-02）：JSON 为主口径（加载器读 .json），可选追加
        # .md 镜像便于人工审阅；镜像写入失败不影响技能入库。
        if bool(getattr(config, "SKILL_WRITE_MD_MIRROR", True)):
            try:
                _md = (f"# {name}\n\n- source: {source}\n"
                       f"- updated_at: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                       f"## 描述\n{desc[:300]}\n\n## 提示词\n{prompt[:500]}\n")
                (config.SKILLS_DIR / f"{safe}.md").write_text(_md, encoding="utf-8")
            except Exception as exc:  # noqa: BLE001
                logger.debug("技能 .md 镜像写入失败（忽略）: %s", exc)
        logger.info("自我提炼技能(%s): %s", source, name)
        return True
    except Exception as exc:
        logger.warning("技能落盘失败(%s): %s", name, exc)
        return False


# ---------------------------------------------------------------------------
# P1-1 闭环修复（2026-10-02）：推理类可复用模式提炼。
# 原 _skill_success_candidate 只认"协议模板 / 动词 + 合格主题词"，逻辑推演、
# 数学求解、条件约束类任务（如糖果逻辑题）一律判为"无可复用模式"而跳过，
# 造成"解题成功却零技能沉淀"。此处按确定性词面规则识别推理类任务并提炼
# 「XX推理协议」，技能名取题面主题词，不复制整句用户原话。
# ---------------------------------------------------------------------------
_REASONING_TASK_RE = re.compile(
    r"(推理|逻辑|智力题|脑筋急转弯|谜题|条件约束|约束满足|排列组合|"
    r"解方程|求(?:解|值|根)|计算|数学题|证明|推演|演绎|假设检验|概率题|"
    r"甲乙丙丁|糖果|多少(?:个|颗|块|元|天|只)|找出?规律|下一个数)")
_REASONING_STOP = ("请问", "帮我", "麻烦", "一下", "怎么", "如何", "多少", "什么", "一个")


def _reasoning_skill_candidate(user_text: str, n_steps: int) -> tuple:
    """推理类任务的技能候选 (技能名, 描述)；非推理类返回 ("", "")。纯确定性判定。"""
    if not bool(getattr(config, "SKILL_EXTRACT_REASONING_ENABLED", True)):
        return "", ""
    t = re.sub(r"\s+", " ", str(user_text or "")).strip()
    if len(t) < 6 or not _REASONING_TASK_RE.search(t):
        return "", ""
    theme = ""
    try:
        theme = _extract_theme(t) or ""
    except Exception:  # noqa: BLE001
        theme = ""
    if not theme:
        cands = [c for c in re.findall(r"[\u4e00-\u9fff]{2,6}", t)
                 if not any(s in c for s in _REASONING_STOP)]
        m2 = re.search(r"([\u4e00-\u9fff]{2,4})(?:逻辑|推理|智力)题", t)
        theme = (m2.group(1) + "逻辑" if m2 else (cands[0] if cands else "推理"))
    theme = str(theme).strip()
    if not theme or theme in _REASONING_STOP:
        theme = "推理"
    name = f"{theme}推理协议"
    desc = (f"自动提炼推理协议技能：针对「{theme}」类推理/逻辑任务，由请求"
            f"「{t[:80]}」经 {n_steps} 步工具调用闭环求解成功。执行要点：先抽取题面"
            "全部约束→逐条代入验证→给出唯一结论并回代检查，禁止跳步猜答案。")
    return name, desc
