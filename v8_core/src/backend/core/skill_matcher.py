"""skill_matcher.py —— 轻量技能匹配器（无 LLM 依赖，确定性规则）。

功能：输入当前用户任务/对话文本，对技能库条目按语义相关性召回技能，
返回按相关性降序的 top-K（K 可配置，默认 6）。

评分方法：词重叠 + TF 加权 + 字段权重 + 余弦式归一化。
- 分词：英文/数字按 [a-z0-9]+ 切小写 token（下划线自然分隔）；
        中文按 2-gram（bigram）切分，缓解无空格分词问题。
- 字段权重：技能 name ×3、description ×2、prompt ×1（TF 用 sqrt 压缩）。
- 归一化：overlap / (sqrt(查询token数) × sqrt(技能token数))，类余弦相似度。
- 名字加分：查询 token（长度≥3）整体出现在技能 name 中时额外 +0.05（×min(w,1)）。
- 最低匹配阈值 min_score（默认 0.25）：低于该分的技能不返回，避免通用任务
  注入弱相关噪声技能（"非误触发"闸门）。
- 纯标准库实现，llm_enabled=false 环境下可用；不触发任何外部网络/模型调用。

用法（CognitiveCore.build_system_prompt 接线）：
    from backend.core.skill_matcher import match_skills
    matched = match_skills(user_text, self.skills.values(), top_k=K)
    # matched: [(Skill, score), ...]
"""

from __future__ import annotations

import logging
import math
import re
from typing import Any, Iterable
__all__ = ["match_skills"]

logger = logging.getLogger("cognitive.skill_matcher")

_ENG_TOKEN_RE = re.compile(r"[a-z0-9]+")
_HAN_SEG_RE = re.compile(r"[\u4e00-\u9fff]+")
_STOP_EN = {
    "the", "a", "an", "of", "for", "and", "or", "in", "on", "to",
    "with", "from", "at", "by", "is", "are", "it", "this", "that",
}

# ----------------------------------------------------------------------
# 2026-09-22 缺陷③修复（技能链路·释放无效 / 断层场景 0 触发）
# 根因：①用户以延续语追问（"怎么解决？"/"然后呢"）时查询 token 极少，与任何技能
#          都算不出 ≥ min_score 的相似度 → 记忆断层类场景 0 触发；
#       ②此前技能库无对口技能（skills/ 下无"上下文断链"类条目）→ 永远 0 命中。
# 规则：确定性强制命中表 + 空召回直连兜底（不依赖模型自觉，纯规则、不调 LLM）。
# ----------------------------------------------------------------------
_SKILL_FORCE_TRIGGERS = ("记忆", "上下文", "断层", "断链", "超窗", "忘了",
                         "不记得", "记不住", "遗忘", "召回", "记不起")
# 延续语弱触发词：仅在短查询（<= _SKILL_FORCE_WEAK_MAX_LEN 字符）时生效 ——
# 这正是"跨轮断层 / 接不上上一句"的典型形态（如"怎么解决？""然后呢"）。
_SKILL_FORCE_TRIGGERS_WEAK = ("说到哪", "刚说", "刚才", "上面说", "之前说", "上文",
                              "接着", "继续", "然后呢", "怎么解决", "上一步", "前文")
_SKILL_FORCE_WEAK_MAX_LEN = 24
_SKILL_FORCE_ANCHORS = ("记忆", "上下文", "断层", "断链", "召回", "遗忘", "跨轮")
_LOW_RECALL_FLOOR = 0.12


# ----------------------------------------------------------------------
# 2026-11-20 P2 缺陷修复（强制通道在延续语上误触发）
# 根因：弱触发词包含"继续""接着"等高频延续词，而"好的，继续""继续回答"这类
#      纯承接语不含任何断层语义，却因技能描述带"上下文/记忆"锚词被强行置顶
#      「上下文占用的无意义填充文本处理协议」等强协议技能（真实请求 38 条中
#      2 条误触发，污染 prompt 且与用户意图无关）。
# 规则：先剥离确认词/延续词，剩余几乎没有实质内容即判为延续语 → 跳过强制
#      置顶与低分兜底注入（>= min_score 的正常打分召回保留）。
# ----------------------------------------------------------------------
_CONTINUATION_TOKENS = (
    "好的", "好滴", "好", "嗯", "行", "可以", "收到", "明白", "了解", "谢谢",
    "继续回答", "继续吧", "继续执行", "继续做", "继续", "接着做", "接着",
    "然后呢", "然后", "往下", "下一步", "来吧", "开始", "没问题",
    "okay", "ok", "yes", "yeah", "continue", "goon", "go", "next",
)
_CONTINUATION_STRIP_RE = re.compile(r"[\s,，.。!！?？~、:：;；\"'“”‘’()（）\[\]【】]+")


def _is_continuation(user_text: str) -> bool:
    """判断是否为纯承接/确认语（如"好的，继续""继续回答"）。"""
    s = _CONTINUATION_STRIP_RE.sub("", str(user_text or "")).lower()
    if not s:
        return False
    for t in sorted(_CONTINUATION_TOKENS, key=len, reverse=True):
        s = s.replace(t, "")
    return len(s) <= 2


def _skill_field(skill: Any, key: str, default: str = "") -> str:
    """兼容 Skill 对象与 dict：优先取属性，其次取字典键。

    V8-1（2026-10-12）：此前 match_skills 只认对象属性（getattr），
    直接喂 memory/skills_library.json 的 dict 时 name/description/prompt
    全部取到空串 → 技能 token 为空 → 100% 零召回。本函数统一两路取值。
    """
    if isinstance(skill, dict):
        v = skill.get(key)
        return default if v is None else str(v)
    return str(getattr(skill, key, default) or default)


def _forced_matches(user_text: str, skills: list[Any]) -> list[tuple[Any, float]]:
    """断层/记忆类场景的确定性强命中（命中即置顶，score=1.0）。"""
    q = str(user_text or "")
    hit = any(t in q for t in _SKILL_FORCE_TRIGGERS)
    if not hit:
        # 纯延续/确认语（"好的，继续"）不含断层语义，禁止凭弱触发词强制置顶
        if _is_continuation(q):
            logger.info("技能匹配（强制通道抑制·延续语）: query=%r", q[:60])
            return []
        if len(q) <= _SKILL_FORCE_WEAK_MAX_LEN:
            hit = any(t in q for t in _SKILL_FORCE_TRIGGERS_WEAK)
    if not hit:
        return []
    out: list[tuple[Any, float]] = []
    for sk in skills:
        blob = (_skill_field(sk, "name") + " "
                + _skill_field(sk, "description"))
        if any(a in blob for a in _SKILL_FORCE_ANCHORS):
            out.append((sk, 1.0))
    return out


def _tokenize_eng(text: str) -> list[str]:
    return _ENG_TOKEN_RE.findall(text.lower())


def _tokenize_zh(text: str) -> list[str]:
    """中文 bigram：取每段连续汉字串的两两相邻对；单字段原样保留。"""
    grams: list[str] = []
    for seg in _HAN_SEG_RE.findall(text):
        if len(seg) == 1:
            grams.append(seg)
        else:
            grams.extend(seg[i:i + 2] for i in range(len(seg) - 1))
    return grams


def _query_tokens(text: str) -> dict[str, float]:
    """查询侧 token -> 出现次数（英文去停用词；中文 bigram 保留）。"""
    toks: dict[str, float] = {}
    for t in _tokenize_eng(text):
        if t not in _STOP_EN:
            toks[t] = toks.get(t, 0.0) + 1.0
    for g in _tokenize_zh(text):
        toks[g] = toks.get(g, 0.0) + 1.0
    return toks


def _skill_tokens(skill: Any) -> dict[str, float]:
    """技能侧 token -> 加权频次（name×3 / description×2 / prompt×1，sqrt 压缩）。

    V8-1（2026-10-12）：改用 _skill_field 兼容 Skill 对象与 dict（双份存储）。
    """
    name = _skill_field(skill, "name")
    desc = _skill_field(skill, "description")
    prompt = _skill_field(skill, "prompt")

    toks: dict[str, float] = {}

    def _add(text: str, weight: float) -> None:
        for t in _tokenize_eng(text):
            if t not in _STOP_EN:
                toks[t] = toks.get(t, 0.0) + weight
        for g in _tokenize_zh(text):
            toks[g] = toks.get(g, 0.0) + weight

    _add(name, 3.0)
    _add(desc, 2.0)
    _add(prompt, 1.0)
    return {t: math.sqrt(v) for t, v in toks.items()}


def match_skills(
    user_text: str,
    skills: Iterable[Any],
    top_k: int = 6,
    min_score: float = 0.25,
) -> list[tuple[Any, float]]:
    """按任务文本召回 top-K 技能。

    Args:
        user_text: 当前用户任务/对话文本。
        skills: 可迭代技能对象（Skill 或 dict，含 name/description/prompt）。
        top_k: 返回条数上限（>0 生效；0 表示不截断）。
        min_score: 最低保留分（默认 0.25，低于该分的技能不返回，
            防止通用任务注入弱相关噪声，实现"非误触发"闸门）。

    Returns:
        [(skill, score), ...] 按分数降序；score ∈ [0, 1]。
    """
    if not skills:
        return []
    if not isinstance(skills, (list, tuple)):
        # 需可重复遍历：强制命中通道与空召回兜底会二次遍历技能集
        skills = list(skills)
    q = _query_tokens(user_text or "")
    if not q:
        return []
    q_len = sum(q.values())

    scored: list[tuple[Any, float]] = []
    for sk in skills:
        st = _skill_tokens(sk)
        if not st:
            continue
        overlap = 0.0
        for t, w in q.items():
            v = st.get(t)
            if v:
                overlap += w * v
        denom = math.sqrt(q_len) * math.sqrt(sum(st.values()))
        score = overlap / denom if denom > 0 else 0.0
        # 名字直连加分：查询 token 完整出现在技能名中（如 self_improvement）
        name = _skill_field(sk, "name").lower()
        for t, w in q.items():
            if len(t) >= 3 and t in name:
                score += 0.05 * min(w, 1.0)
        score = min(1.0, score)
        if score >= min_score:
            scored.append((sk, round(score, 4)))

    # P5.7-A（2026-11-20）：技能使用-成功账本重排。
    #   只对已过 min_score 闸门的候选重排（不增不减召回集合），幅度受
    #   config.SKILL_LEDGER_BONUS_MAX（默认 0.10 << 闸门 0.25）约束；
    #   SKILL_LEDGER_ENABLED=False 或账本缺失时与未接入前逐位等价。
    try:
        from . import skill_ledger as _skill_ledger
        scored = _skill_ledger.apply_bonus(
            scored, name_of=lambda s: _skill_field(s, "name"))
    except Exception as _exc:  # noqa: BLE001
        logger.debug("技能账本重排不可用: %s", _exc)

    scored.sort(key=lambda x: x[1], reverse=True)

    # 2026-09-22 缺陷③修复：记忆/断层场景确定性置顶通道 —— 只要查询命中触发词、
    # 且技能名/描述含锚词，就直接给最高分（不依赖相似度阈值，避免"注入了也不生效"）。
    forced = _forced_matches(user_text, skills)[:2]
    if forced:
        _fnames = {_skill_field(s, "name") for s, _ in forced}
        scored = forced + [(s, sc) for s, sc in scored
                           if _skill_field(s, "name") not in _fnames]
        logger.info("技能匹配（记忆/断层强制通道）: query=%r hits=%d",
                    str(user_text or "")[:60], len(forced))

    # 2026-09-22 缺陷③修复：空召回直连兜底 —— 短查询/延续语时，只要技能名或描述
    # 直接包含查询 token，就给出低分命中（>= _LOW_RECALL_FLOOR），杜绝"永远 0 命中"。
    if not scored:
        _q_text = str(user_text or "")
        _cont_q = (_is_continuation(_q_text)
                   and not any(t in _q_text for t in _SKILL_FORCE_TRIGGERS))
        if _cont_q:
            # 延续语无断层语义：低分兜底只会注入字面撞词的噪声技能
            logger.info("技能匹配（空召回兜底抑制·延续语）: query=%r", _q_text[:60])
        else:
            _toks = {t for t in q.keys() if len(t) >= 2}
            for _sk in skills:
                _blob = (_skill_field(_sk, "name") + " "
                         + _skill_field(_sk, "description"))
                if any(t in _blob for t in _toks):
                    scored.append((_sk, _LOW_RECALL_FLOOR))
            if scored:
                scored.sort(key=lambda x: x[1], reverse=True)
                logger.info("技能匹配（空召回直连兜底）: query=%r hits=%d",
                            _q_text[:60], len(scored))

    if top_k and top_k > 0:
        scored = scored[:top_k]
    if scored:
        logger.info(
            "技能匹配: query=%r top%d=%s",
            (user_text or "")[:60], len(scored),
            [_skill_field(s[0], "name") for s in scored],
        )
    return scored
