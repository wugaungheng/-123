"""意识熵 S_c：高级意识熵 3.0（感知版，S_c_v3_upgrade_design.md 落地）。

与 2.0 相比的核心变更（对应设计文档 §3）：
1. 四分量架构：S_c3 = w_D·D_c + w_O·O_c + w_C·C_c + w_R·R_c，输出 [0,1]。
   - D_c 认知多样性   （← PDF 规律后验熵代理）：词汇多样性 + 规律激活熵 D_act
   - O_c 有序性       （← PDF 互信息 I(φ:K) 代理）：规律匹配 + KL 互信息 + 会话连贯
   - C_c 结构化复杂度 （← PDF C[φ]=H·D 离散形态）：准词级香农熵 × 密集度
   - R_c 本体运行态   （工程扩展项）：cpu/mem/gpu/latency/speed/failure/
                       timeout_rate/tool_fail_rate/heal_stress/ctx_util 加权
2. 权重理论锚定：按 (1 : β : γ)=(1 : 1.4427 : 0.4427) 归一化 (0.347,0.500,0.153)，
   再按 w_R=SC_RUNTIME_WEIGHT(0.25) 分配 → (D,O,C,R)=(0.26,0.37,0.12,0.25)。
3. 彻底移除"有无 logprobs"双权重分支（L1/L8 根除）：logprobs 可得时仅作
   D_c 的乘性增强因子 1+0.15·(1−perp_norm)，不作结构依赖。
4. 自适应 EMA：常规 α=SC_SMOOTHING(0.35)；事件轮（工具失败/重试/降级/ctx 近满）
   α 降至 SC_V3_EVENT_SMOOTHING(0.25) 更快反映压力（P0.3 标定：原 0.7 使旧值
   权重过大，S_c 被锁死在 0.09~0.26，状态机跨不了区）。
5. P0.3 值域标定：合成 raw 先经线性映射 [SC_V3_CAL_LO, SC_V3_CAL_HI] -> [0,1]
   再进 EMA，保证 S_c 真实跨越 ZEN/STABLE/AGITATED/CRITICAL；记录中同时保留
   未标定 raw（字段 raw）与标定后值（字段 raw_cal）便于回归对比。
6. P0.6 真实熵外发：每次 update 末尾向 memory/evolution/sc_live.jsonl 追加一行
   归一化样本（source=entropy.update），作为演化循环的唯一真实取值源，替代旧
   "读 sc_history[-1] 原样回灌"的自喂闭环；P0.2 另有分块 partial 样本。
7. 保留对外接口：update / value / state / get_history / reset / update_runtime /
   high_entropy_streak；历史记录保留旧字段并新增 components/sub（GUI/日志兼容）。

分词说明（工程近似）：
- D1 词汇多样性/原型词袋：ASCII 按词，中文按单字（避免整段中文被当作单个 token，
  修复中文长文本 C_c 恒 0 / 多样性失真的问题）；
- C_c 复杂度统计：ASCII 按词、中文按相邻双字（bigram）近似"准词频"分布，
  使自然语言文本 H·D 处于中高、复读≈0、随机乱码≈0。

纯本地：仅标准库；logprobs 为可选增强（无则自动让权，不产生假值）。
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from collections import Counter, deque
from pathlib import Path
from typing import Any, Optional

from .. import config
__all__ = ["ConsciousnessEntropy"]

_WORD_RE = re.compile(r"[A-Za-z0-9]+|[\u4e00-\u9fff]+")
_EPS = 1e-12

# P0.1：gemma4 系会在流首返回 <|channel>thought / <|turn|> 等控制 token，
# 不滤除会把困惑度污染成常数（方案 §4 风险 5）。命中即从统计中剔除。
_CTRL_TOKEN_RE = re.compile(r"<[\|/]?[A-Za-z0-9_\-\.\|/: ]*[\|>]\s*$")


def _is_control_token(token: Any) -> bool:
    """判断 logprobs 中的 token 是否为控制符/空白占位（需剔除后再算困惑度）。"""
    if not isinstance(token, str):
        return False
    t = token.strip()
    if not t:
        return True
    if t.startswith("<|") or t.endswith("|>") or t.startswith("</"):
        return True
    return bool(_CTRL_TOKEN_RE.match(t))


def _clamp01(x: float, field: str = "value", source: str = "entropy") -> float:
    """夹取到 [0,1]；P1.5 起越界不再静默（夹取 + 异常事件留痕）。

    改造前这里是**静默夹断**：越界值被悄悄改写、无任何记录，是"污染期间系统
    零自感知"的根因之一。现在统一走 trust_guard.clamp01_traced —— 返回值语义
    不变（仍 [0,1]），但越界 / NaN / Inf 会按 (field, 方向) 节流落一条 anomaly
    事件并广播到熵事件总线。守卫不可用时退回原行为，绝不影响主计算链路。
    """
    try:
        from .trust_guard import clamp01_traced
        return clamp01_traced(x, field=field or "value", source=source)
    except Exception:  # noqa: BLE001 —— 守卫异常不得污染熵计算
        return min(1.0, max(0.0, float(x)))


# 内置"规律原型"词袋（无 embedding 时的零依赖词袋近似；可被 config.SC_V3_PROTOTYPES 覆盖）。
# 每条原型代表一种规律/思维模式，用于计算激活分布 ρ（D_c/D_act）与匹配强度（O_c/match）。
_DEFAULT_PROTOTYPES: list[dict[str, Any]] = [
    {"name": "code_engineering", "words": {
        "python", "java", "代码", "函数", "bug", "调试", "算法", "api", "接口",
        "错误", "修复", "程序", "编程", "database", "class", "return", "compile"}},
    {"name": "mathematics", "words": {
        "数学", "计算", "等于", "公式", "概率", "统计", "方程", "导数", "矩阵",
        "数值", "求和", "平均", "sum", "mean", "value", "ratio"}},
    {"name": "science_knowledge", "words": {
        "科学", "物理", "化学", "生物", "地球", "宇宙", "细胞", "原子", "实验",
        "理论", "研究", "quantum", "energy", "gravity"}},
    {"name": "writing_language", "words": {
        "写作", "文章", "文档", "语言", "语法", "翻译", "段落", "标题", "文本",
        "报告", "总结", "表达", "叙述", "摘要"}},
    {"name": "emotion_social", "words": {
        "情感", "心理", "关系", "朋友", "感受", "建议", "沟通", "情绪", "支持",
        "关心", "安慰", "倾听"}},
    {"name": "tool_system", "words": {
        "文件", "目录", "系统", "进程", "网络", "磁盘", "删除", "复制", "移动",
        "安装", "服务", "命令", "桌面", "设置", "folder", "path"}},
    {"name": "daily_life", "words": {
        "天气", "时间", "日期", "行程", "美食", "旅行", "购物", "生活", "家务",
        "计划", "提醒", "早餐", "睡眠"}},
    {"name": "business_law", "words": {
        "公司", "合同", "法律", "费用", "价格", "发票", "项目", "管理", "会议",
        "协议", "条款", "预算", "成本"}},
    {"name": "llm_self", "words": {
        "意识", "熵", "模型", "智能", "认知", "演化", "机器人", "思维", "武光衡",
        "agi", "agent", "entropy", "consciousness"}},
]


def _prototypes() -> list[dict[str, Any]]:
    """返回规律原型集（可配置覆盖）。"""
    cfg = getattr(config, "SC_V3_PROTOTYPES", None)
    if isinstance(cfg, list) and cfg:
        return cfg
    return _DEFAULT_PROTOTYPES


def _text_parts(text: str) -> list[str]:
    """切分文本为连续 ASCII 词与连续中文字串（保留语言边界）。"""
    return _WORD_RE.findall((text or "").lower())


def _tokens(text: str) -> list[str]:
    """多样性/原型词袋 token：ASCII 按词，中文按单字。"""
    out: list[str] = []
    for part in _text_parts(text):
        if part and part[0].isascii():
            out.append(part)
        else:
            out.extend(list(part))  # 每个汉字一个 token
    return out


def _complexity_units(text: str) -> list[str]:
    """复杂度统计单元：ASCII 单词 + 中文相邻 bigram（准词级分布）。"""
    out: list[str] = []
    for part in _text_parts(text):
        if not part:
            continue
        if part[0].isascii():
            out.append(part)
        else:
            chars = list(part)
            if len(chars) >= 2:
                for i in range(len(chars) - 1):
                    out.append(chars[i] + chars[i + 1])
            else:
                out.append(part)
    return out


# ---------------------------------------------------------------------
# [欠项四 2026-11-06] R_c 分量权重单源化 + 感知熵独立分量 + ΔE_b 动态话语权
# 改造前：权重表是 _runtime_entropy 内的字面量（eb 恒 0.10），感知熵从未进入 R_c。
# 现在：① 权重表真源 = config.SC_RUNTIME_COMPONENT_WEIGHTS（缺项回退默认表）；
#       ② 新增 "pe" 分量 = tri_entropy 测得的感知熵独立通道；
#       ③ eb 权重随 |ΔE_b| 放大（SC_RUNTIME_W_EB_DELTA_GAIN），
#          让执行侧熵"变化多少"决定其话语权，而不是恒定系数。
# 回滚：SC_RUNTIME_RC_DYNAMIC=False 且 gain=0 → 与改造前数值一致。
# ---------------------------------------------------------------------
_DEFAULT_RUNTIME_COMPONENT_WEIGHTS = {
    "cpu": 0.10, "mem": 0.10, "gpu": 0.10,
    "latency": 0.15, "speed": 0.10, "ctx_util": 0.10,
    "failure": 0.10, "timeout_rate": 0.05,
    "tool_fail_rate": 0.05, "heal_stress": 0.05,
    "eb": 0.10, "pe": 0.10,
}


def runtime_component_weights() -> dict:
    """R_c 分量权重真源：config 覆盖默认表；缺测分量按剩余权重归一（不填默认值）。"""
    w = dict(_DEFAULT_RUNTIME_COMPONENT_WEIGHTS)
    over = getattr(config, "SC_RUNTIME_COMPONENT_WEIGHTS", None)
    if isinstance(over, dict):
        for k, v in over.items():
            try:
                w[str(k)] = float(v)
            except (TypeError, ValueError):
                continue
    return w


class ConsciousnessEntropy:
    """计算并维护意识熵 S_c（高级意识熵 3.0 感知版）。"""

    # 2026-09-11 修复 BUG-1：S_c 值域自适应标定窗口（类级共享，跨实例复用）。
    # 存放"标定前"的原始 raw，用其 P10/P90 在线推导标定边界。
    _CAL_WINDOW: "deque[float]" = deque(
        maxlen=max(8, int(getattr(config, "SC_V3_CAL_SELF_WINDOW", 120))))
    # 2026-09-25（修复3）：与 _CAL_WINDOW 一一对应的样本时间戳（单调递增），
    # 用于按 SC_V3_CAL_WINDOW_TTL_S 剔除陈旧样本（TTL<=0 时不剔除＝旧行为）。
    _CAL_TS: "deque[float]" = deque(
        maxlen=max(8, int(getattr(config, "SC_V3_CAL_SELF_WINDOW", 120))))
    # 2026-09-25（修复3）：最近一次标定口径标签（供展示层/统一管道标注）
    _LAST_SCALE_TAG: Optional[dict[str, Any]] = None
    # C 项修复（2026-09-26）：活体实例登记（弱引用）。sc_live 新鲜度保活看门狗
    # 据此在本进程内定位"承载最近真实样本"的实例；弱引用不阻止实例被回收。
    _LIVE_REFS: list = []
    @classmethod
    def _ensure_alive_ref(cls, instance: "ConsciousnessEntropy") -> None:
        """构造时注册强引用，防止弱引用链断裂导致 no_live_instance。

        当 ConsciousnessEntropy 实例被 GC 回收后，弱引用会自动断开，
        导致 get_live_instance() 始终返回 None，保活看门狗拿不到实例。
        本方法在构造时同步注册强引用到 _LIVE_REFS，防止此问题。

        [P5-SC-FIX3 2026-09-29] 原实现按 ``r() is instance`` 判重，而 __init__
        先注册弱引用、再调用本方法：此时弱引用已能解出同一实例 → 直接 return，
        **强引用从未登记**（与上面 docstring 声称的行为不符）。实例一旦被回收，
        弱引用失效 → get_live_instance() 恒为 None → 保活看门狗
        skipped=no_live_instance、保活行停写（取证：10:47:06 起）。
        修复：仅当"已存在同一实例的强引用"时跳过；并至多保留 1 个强引用
        （列表尾部最新者），避免长跑进程无限累积实例形成内存泄漏。
        """
        if instance is None:
            return
        refs = getattr(cls, "_LIVE_REFS", None) or []
        _strong_enabled = True
        try:  # 开关缺失/异常时按"修复后行为"运行（默认值 True）
            _strong_enabled = bool(
                getattr(config, "SC_LIVE_KEEPALIVE_STRONG_REF", True))
        except Exception:  # noqa: BLE001
            _strong_enabled = True
        if not _strong_enabled:
            # 逐位回退改造前口径：弱引用命中即跳过，强引用不参与登记。
            for r in refs:
                try:
                    if r() is instance:
                        return
                except Exception:  # noqa: BLE001
                    pass
            refs.append(instance)
            cls._LIVE_REFS = refs
            return
        for r in refs:
            if r is instance:  # 已有同一实例的强引用
                return
        _kept = []
        _strong_seen = []
        for r in refs:
            if cls._is_weak_ref_entry(r):
                if cls._deref_live_ref(r) is not None:
                    _kept.append(r)          # 存活弱引用：保留
            else:
                _strong_seen.append(r)       # 旧的强引用：只保留最新一个
        _kept.extend(_strong_seen[-1:])
        _kept.append(instance)
        cls._LIVE_REFS = _kept

    @staticmethod
    def _is_weak_ref_entry(r: Any) -> bool:
        """判断 _LIVE_REFS 条目是否为弱引用（非弱引用即强引用/实例）。"""
        try:
            import weakref as _wref

            return isinstance(r, _wref.ReferenceType)
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _deref_live_ref(r: Any) -> Optional["ConsciousnessEntropy"]:
        """解引用 _LIVE_REFS 条目：弱引用 → ``r()``；强引用（实例）→ 原样返回。

        [P5-SC-FIX3] 原 get_live_instance/判重对**所有**条目统一调用 ``r()``，
        当条目是实例（强引用）时等价调用 ``instance.__call__``（未定义）→ 抛异常
        → 被静默吞掉 → 强引用条目形同无效。
        """
        if r is None:
            return None
        if not ConsciousnessEntropy._is_weak_ref_entry(r):
            return r
        try:
            return r()
        except Exception:  # noqa: BLE001
            return None

    @classmethod
    def _cal_prune(cls) -> int:
        """按 TTL 剔除陈旧标定样本（2026-09-25 修复3）。

        TTL<=0 或关闭时不做任何裁剪（行为与改造前逐位一致）。返回剔除条数。
        """
        try:
            ttl = float(getattr(config, "SC_V3_CAL_WINDOW_TTL_S", 0.0) or 0.0)
        except Exception:  # noqa: BLE001
            return 0
        if ttl <= 0.0 or not cls._CAL_WINDOW:
            return 0
        cutoff = time.time() - ttl
        dropped = 0
        while cls._CAL_TS and cls._CAL_TS[0] < cutoff:
            cls._CAL_TS.popleft()
            cls._CAL_WINDOW.popleft()
            dropped += 1
        return dropped

    @classmethod
    def _cal_push(cls, raw: float, ts: Optional[float] = None) -> None:
        """向标定窗口追加一个 raw 样本（同时记录时间戳，保持两队列等长）。"""
        cls._CAL_WINDOW.append(raw)
        try:
            t = float(ts) if ts is not None else time.time()
        except (TypeError, ValueError):
            t = time.time()
        cls._CAL_TS.append(t)
        while len(cls._CAL_TS) > len(cls._CAL_WINDOW):
            cls._CAL_TS.popleft()
        while len(cls._CAL_TS) < len(cls._CAL_WINDOW):
            cls._CAL_TS.append(t)

    @classmethod
    def _cal_scale_tag(cls, mode: str, norm: str, n: int) -> Optional[dict[str, Any]]:
        """构造显示层标定口径标签（2026-09-25 修复3，纯标注、不改数值）。

        用途：明确 S_c 为 **engine3.0 归一值 [0,1]**（经 raw→标定→EMA），
        与理论层 2.0 的 nats 口径值分栏判读，避免跨层混读。
        """
        if not bool(getattr(config, "SC_V3_CAL_DISPLAY_SCALE_TAG", True)):
            return None
        tag = {
            "layer": "engine3.0",
            "unit": "normalized[0,1]",
            "cal_mode": str(mode),
            "cal_norm": str(norm),
            "window_n": int(n),
            "window_ttl_s": float(getattr(config, "SC_V3_CAL_WINDOW_TTL_S", 0.0) or 0.0),
            # [CTX-STAGE1 2026-09-29] 标定窗口重置闸门状态（epoch 秒；0.0＝闸门关闭）。
            # 纯追加观测字段：便于事后核对"num_ctx 提升后标定窗口是否已按新工况重建"。
            "cal_fresh_after_ts": float(getattr(config, "SC_V3_CAL_FRESH_AFTER_TS", 0.0) or 0.0),
        }
        cls._LAST_SCALE_TAG = tag
        return tag

    # ---- [AGI-REVIEW-P1-06 2026-09-26] 标定窗口区分度自检（纯只读） --------
    @classmethod
    def _cal_disc_stats(cls) -> Optional[dict[str, Any]]:
        """统计标定窗口的区分度，用于识别"分位标定把绝对幅度抹平"。

        背景：rank 模式输出 P(window<=raw)，在窗口内**严格均匀**；当窗口样本
        自身高度同质（真实熵长时间不变）时，输出退化为同一数值，下游
        sc_history 出现恒值（取证：末 20 项恒 0.3089、last_delta=0.0）。

        返回 {n, unique, ratio, low_disc, min_ratio, min_samples, span}；
        样本数不足 SC_V3_CAL_LOW_DISC_MIN_SAMPLES 时返回 None（不判定）。
        本方法**只读**，不写入窗口、不落盘。
        """
        try:
            n = len(cls._CAL_WINDOW)
            min_n = int(getattr(config, "SC_V3_CAL_LOW_DISC_MIN_SAMPLES", 12))
            if n < max(2, min_n):
                return None
            min_ratio = float(getattr(config, "SC_V3_CAL_MIN_UNIQUE_RATIO", 0.35))
            vals = [round(float(v), 6) for v in cls._CAL_WINDOW]
            uniq = len(set(vals))
            ratio = uniq / float(n)
            return {"n": int(n), "unique": int(uniq), "ratio": round(ratio, 4),
                    "min_ratio": min_ratio, "min_samples": int(min_n),
                    "span": round(max(vals) - min(vals), 6),
                    "low_disc": bool(uniq <= 1 or ratio < min_ratio)}
        except Exception:  # noqa: BLE001
            return None

    @classmethod
    def _cal_attach_disc(cls, tag: Optional[dict[str, Any]],
                         stats: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """[AGI-REVIEW-P1-06] 把窗口区分度统计挂到显示标签（纯标注，不改数值）。"""
        if tag is None or stats is None:
            return tag
        try:
            tag["rank_window"] = dict(stats)
            tag["low_disc_fallback"] = bool(stats.get("low_disc"))
        except Exception:  # noqa: BLE001
            pass
        return tag

    def __init__(self) -> None:
        self._recent_texts: deque[str] = deque(maxlen=config.SC_DIVERSITY_WINDOW)
        self._recent_perplexity: deque[float] = deque(maxlen=config.SC_DIVERSITY_WINDOW)
        self._smoothed: float = 0.0
        self._history: list[dict[str, Any]] = []
        # 运行指标窗口（自愈管理器每次调用 update_runtime 注入）
        self._runtime_samples: deque[dict[str, float]] = deque(maxlen=30)
        # 最近一次生成是否携带 logprobs（仅作 D_c 增强因子判定，无权重分支）
        self._has_logprobs: bool = False
        # 连续高熵计数（自愈触发参考）
        self._high_entropy_streak: int = 0
        # 造新闭环（2026-09-11）：正交"运行模式"标注——不改变 state 四态值域
        # （ZEN/STABLE/AGITATED/CRITICAL 语义与全部消费方零改动），仅作策略层
        # 区分"操作态回滚 vs 探索态放行"的附加维度。默认 operational = 旧行为。
        self._regime: str = "operational"
        # S_c 3.0：规律激活先验分布（O_c/KL 互信息用；EMA 更新，初始均匀）
        self._prototype_prior: Optional[list[float]] = None
        # 3.0 最近原始 raw（自适应 EMA / trend 参考）
        self._last_raw: float = 0.0
        # P0.2：流式喂熵节流时间戳与轨迹（仅内存，不落盘）
        self._last_stream_feed: float = 0.0
        self._stream_trace: list[dict[str, Any]] = []
        # P0.6：真实熵样本外发失败告警去重
        self._live_emit_warned: bool = False
        # P0.1-fix：流式喂熵独立通道。流式分块只更新 _stream_smoothed（只读预览），
        # 不写 _smoothed / _history / _prototype_prior / sc_live.jsonl，避免同一轮
        # 响应被分块重复喂入把主 EMA 稀释、把先验带偏、把演化取值源喂成假样本。
        self._stream_smoothed: float = 0.0
        self._stream_active: bool = False
        self._stream_smoothing: float = float(
            getattr(config, "SC_STREAM_SMOOTHING", 0.5))
        self._last_components: dict[str, float] = {}
        # 2026-09-11 修复 BUG-1：启动即回填自适应标定窗口，避免重启后前 N 轮
        # 因样本不足退回静态边界。
        self._bootstrap_cal_window()
        # C 项修复（2026-09-26）：最近一次真实样本的 wall 时刻（供保活样本标注
        # origin_ts/origin_time；_history 里的 "ts" 只有 HH:MM:SS，不足为凭）。
        self._last_real_emit_ts: float = 0.0
        self._last_real_emit_time: Optional[str] = None
        # C 项修复（2026-09-26）：登记活体实例（弱引用），供 sc_live 新鲜度保活
        # 看门狗在本进程内定位"承载最近真实样本"的实例；仅登记，不做任何写入。
        try:
            import weakref as _weakref
            _cls = type(self)
            # [P5-SC-FIX3 2026-09-29] 原实现对本列表**所有**条目统一调用 r()：
            # 一旦列表中已有强引用条目（实例），r() 会抛异常 → 整段登记被 except
            # 吞掉 → 新实例既不登记弱引用也不登记强引用，get_live_instance()
            # 只能看到旧实例。改为统一走 _deref_live_ref（弱引用 r()、实例原样），
            # 保证登记链路不再被强引用条目打断。
            _refs = [r for r in list(getattr(_cls, "_LIVE_REFS", None) or [])
                     if _cls._deref_live_ref(r) is not None]
            _refs.append(_weakref.ref(self))
            _cls._LIVE_REFS = _refs
            self._ensure_alive_ref(self)
        except Exception:  # noqa: BLE001
            pass
        # C 项修复（2026-09-26）：冷启动回灌入口。新建进程在首个认知回合前
        # _smoothed=0.0，界面/探针只能显示 0.000（与"测得 0"无法区分）；此处
        # 触发一次异步（守护线程）回灌：从 sc_live.jsonl 尾部最近一条真实样本把
        # S_c 恢复进内存，并按需补发一行保活样本维持新鲜度。只搬运已落盘的真实
        # 测量值，不重算/不编造；失败静默，绝不阻塞构造。开关见 config.
        # SC_LIVE_KEEPALIVE_COLD_START_ENABLED。
        try:
            from backend.evolution.sc_live_keepalive import bootstrap_on_start
            bootstrap_on_start()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    # 内部计算：旧接口兼容
    # ------------------------------------------------------------------
    @staticmethod
    def _perplexity_from_logprobs(logprobs: Optional[list[dict[str, Any]]]) -> float:
        """由 logprobs 列表估算困惑度。

        P0.1：剔除控制 token（<|channel>thought、<|turn|> 等）与纯空白占位后
        再累加 NLL——否则 gemma4 系首 token 控制符会把困惑度污染成常数。
        无有效 token 时返回 0.0（自动让权，不产生假值）。
        """
        if not logprobs:
            return 0.0
        total_nll = 0.0
        count = 0
        for item in logprobs:
            if not isinstance(item, dict):
                continue
            if _is_control_token(item.get("token")):
                continue
            lp = item.get("logprob")
            if lp is None:
                lp = item.get("logprobs")
            if isinstance(lp, (int, float)) and math.isfinite(lp):
                total_nll += -lp
                count += 1
        if count == 0:
            return 0.0
        avg_nll = total_nll / count
        return min(float(math.exp(min(avg_nll, 20.0))), 100.0)

    @staticmethod
    def _logprob_token_stats(logprobs: Optional[list[dict[str, Any]]]) -> tuple[int, int]:
        """返回 (logprobs 总条数, 过滤控制 token 后有效条数)。"""
        if not isinstance(logprobs, list):
            return 0, 0
        total = len(logprobs)
        kept = sum(
            1 for it in logprobs
            if isinstance(it, dict) and not _is_control_token(it.get("token"))
        )
        return total, kept

    @staticmethod
    def _normalize_perplexity(perp: float) -> float:
        """困惑度归一化到 [0,1]（经验映射：0~100 -> 0~1）。"""
        return min(1.0, perp / 100.0)

    # ------------------------------------------------------------------
    # P0.3 值域标定 / P0.6 真实样本外发 / P0.2 流式喂熵
    # ------------------------------------------------------------------
    @staticmethod
    def _static_bounds() -> tuple[float, float]:
        """静态标定区间 [LO, HI]（配置值；保证 LO < HI）。"""
        lo = float(getattr(config, "SC_V3_CAL_LO", 0.10))
        hi = float(getattr(config, "SC_V3_CAL_HI", 0.55))
        if hi - lo < 1e-6:
            lo, hi = 0.10, 0.55
        return lo, hi

    @classmethod
    def _bootstrap_cal_window(cls) -> None:
        """启动时从 sc_live.jsonl 回填自适应标定窗口（2026-09-11 新增）。

        只读最近 SC_V3_CAL_BOOTSTRAP_MAX 条样本的 raw；文件缺失/损坏则静默
        跳过（保持空窗口 → 回退静态边界，行为与旧版完全一致）。
        目的：避免重启后前 N 轮因样本不足退回静态区间，出现"重启即贴地"的
        观测断层。
        """
        if not bool(getattr(config, "SC_V3_CAL_ADAPTIVE", True)):
            return
        if not bool(getattr(config, "SC_V3_CAL_BOOTSTRAP", True)):
            return
        try:
            path = cls._live_log_path()
            if not path.is_file():
                return
            cap = max(1, int(getattr(config, "SC_V3_CAL_BOOTSTRAP_MAX", 200)))
            vals: list[float] = []
            tss: list[Optional[float]] = []
            with path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:  # noqa: BLE001 —— 单行损坏不影响其余样本
                        continue
                    r = rec.get("raw")
                    # [P0FIX 20261019] 过滤保活（carried）样本：keepalive 只延续旧值，
                    # 若混入标定窗口会使窗口被单一旧 raw 占满，rank 插值把真实小幅
                    # 波动放大成满量程 → S_c 恒 CRITICAL → 每轮强制自检/降级。
                    if rec.get("carried"):
                        continue
                    if isinstance(r, (int, float)):
                        vals.append(float(r))
                        # 2026-09-25（修复3）：同时回填样本时间戳，供 TTL 裁剪使用
                        _t = rec.get("ts")
                        tss.append(float(_t) if isinstance(_t, (int, float)) else None)
            # [CTX-STAGE1 2026-09-29] 标定窗口显式重置闸门：num_ctx 8192 -> 12288 提升后
            # ctx_util 分量（R_c 权重 0.10）下移会带动 S_c 整体下移，重置前的旧口径样本分布
            # 不再代表新工况（阶段1 before 基线：n=120/unique=8/P10P90=0.3003~0.5154），故按
            # config.SC_V3_CAL_FRESH_AFTER_TS（epoch 秒；0 或缺失＝关闭闸门，行为与改造前逐位
            # 一致）做只读过滤：ts 缺失或早于闸门的样本不回填 -> 窗口清空 -> 先回退静态边界
            # SC_V3_CAL_LO/HI，再由新工况在线样本重建。
            # 不动 sc_live.jsonl 原文件，回滚只需把该配置键改回 0.0。
            try:
                _fresh_after = float(getattr(config, "SC_V3_CAL_FRESH_AFTER_TS", 0.0) or 0.0)
            except Exception:  # noqa: BLE001 —— 闸门键非法按关闭处理，不阻断回填
                _fresh_after = 0.0
            for v, _t in list(zip(vals, tss))[-cap:]:
                if _fresh_after > 0.0 and (_t is None or float(_t) < _fresh_after):
                    continue
                cls._cal_push(_clamp01(v, field="sc_raw"), _t)
            # 2026-09-25（修复3）：回填完成后按 TTL 剔除超龄样本（TTL<=0 时不裁）
            cls._cal_prune()
        except Exception:  # noqa: BLE001 —— 回填失败不得影响构造
            return

    @classmethod
    def _calibration_bounds(cls) -> tuple[float, float]:
        """标定区间 [LO, HI]（2026-09-11 改为在线自适应）。

        原实现只返回静态配置区间，与 API 后端实测 raw 分布严重错配
        （598 条样本 34.6% 被压成 0、8.9% 被顶成 1，仅 56.5% 落在有效区间）。
        现改为：窗口样本充足时取 P10/P90 作为边界，否则回退静态值；
        边界跨度不足 SC_V3_CAL_MIN_SPAN 时以中点为轴强制撑开，避免分布过窄
        时把观测噪声线性放大成满量程跳变。
        """
        lo, hi = cls._static_bounds()
        if not bool(getattr(config, "SC_V3_CAL_ADAPTIVE", True)):
            return lo, hi
        win = sorted(cls._CAL_WINDOW)
        need = int(getattr(config, "SC_V3_CAL_MIN_SAMPLES", 20))
        if len(win) < need:
            return lo, hi
        p_lo = float(getattr(config, "SC_V3_CAL_P_LO", 0.10))
        p_hi = float(getattr(config, "SC_V3_CAL_P_HI", 0.90))
        last = len(win) - 1
        a = win[min(last, int(p_lo * last))]
        b = win[min(last, int(p_hi * last))]
        span = float(getattr(config, "SC_V3_CAL_MIN_SPAN", 0.12))
        if b - a < span:
            mid = (a + b) / 2.0
            a, b = mid - span / 2.0, mid + span / 2.0
        a = min(max(a, 0.0), 0.95)
        b = min(max(b, a + 1e-3), 1.0)
        return a, b

    @classmethod
    def _calibrate_raw(cls, raw: float) -> float:
        """P0.3：把合成 raw 线性映射到 [0,1]（值域标定）。

        旧实测：raw 长期落在 0.09~0.26，状态机阈值 0.25/0.5/0.75 下永远只能在
        ZEN/STABLE 边界，AGITATED/CRITICAL 不可达。映射后 raw∈[LO,HI] 会被
        铺满整个 [0,1] 区间，S_c 从而能真实跨区。关闭开关即回退旧行为。

        2026-09-11：标定边界改为由 _calibration_bounds 在线推导；本条原始 raw
        在算完 S_c 之后才记入窗口，避免当前样本自污染边界。
        """
        raw = _clamp01(raw, field="sc_raw")
        # 2026-09-25（修复3）：标定窗口 TTL 裁剪（SC_V3_CAL_WINDOW_TTL_S<=0 时
        # 不做任何裁剪，行为与改造前逐位一致）。
        cls._cal_prune()
        if not bool(getattr(config, "SC_V3_CALIBRATION_ENABLED", True)):
            cls._cal_scale_tag("disabled", "raw", len(cls._CAL_WINDOW))
            return raw
        mode = str(getattr(config, "SC_V3_CAL_MODE", "rank")).lower()
        need = int(getattr(config, "SC_V3_CAL_MIN_SAMPLES", 20))
        # [AGI-REVIEW-P1-06 2026-09-26] rank 标定低区分度回退 -------------------
        # 根因：rank 模式按窗口经验分位输出，令 S_c 在窗口内严格均匀，**绝对幅度
        # 被抹平**；窗口样本自身高度同质时输出退化为恒值（取证：sc_history 末 20
        # 项恒 0.3089、last_delta=0.0，演化选择失去区分度）。
        # 处理：窗口唯一值占比低于 SC_V3_CAL_MIN_UNIQUE_RATIO 时，本次改走 linear
        # 区间映射，保留 raw S_c 的绝对幅度；标签标注 rank_low_disc_linear 供审计。
        # 开关 SC_V3_CAL_LOW_DISC_FALLBACK=False → 恒用 rank（行为逐位回退）。
        _disc_stats: Optional[dict[str, Any]] = None
        if mode == "rank" and bool(
                getattr(config, "SC_V3_CAL_LOW_DISC_FALLBACK", True)):
            _disc_stats = cls._cal_disc_stats()
            if _disc_stats is not None and bool(_disc_stats.get("low_disc")):
                lo_d, hi_d = cls._calibration_bounds()
                cls._cal_push(raw)
                cls._cal_scale_tag(mode, "rank_low_disc_linear", len(cls._CAL_WINDOW))
                _tag = cls._LAST_SCALE_TAG
                if _tag is not None:
                    _tag["low_disc_fallback"] = True
                    _tag["rank_window"] = dict(_disc_stats)
                return _clamp01((raw - lo_d) / (hi_d - lo_d)) if hi_d > lo_d else 0.0
        if mode == "rank" and len(cls._CAL_WINDOW) >= need:
            # 2026-09-11 修复：经验分位映射。
            # 同源流式实测（601 条真实样本）：静态线性标定下 27.9% 的轮次 raw
            # 低于 LO 被压成 0、18.8% 高于 HI 被顶成 1 —— 合计 46.7% 的轮次
            # S_c 完全饱和、不携带信息，AGITATED 仅占 3%（状态机退化为
            # ZEN/CRITICAL 双峰）。根因是 raw 分布集中（IQR 仅 0.122），线性
            # 映射无论怎样选边界都会把窄分布放大成两端饱和。
            # rank 模式按窗口内经验分位输出：raw_cal = P(window <= raw)，
            # 结果在 [0,1] 上严格均匀 → 无饱和、四态各约 25%、免绝对标定。
            import bisect
            arr = sorted(cls._CAL_WINDOW)
            n = len(arr)
            left = bisect.bisect_left(arr, raw)
            right = bisect.bisect_right(arr, raw)
            cls._cal_push(raw)
            if bool(getattr(config, "SC_V3_CAL_RANK_INTERPOLATE", True)):
                # 2026-09-25（修复3）：连续插值消量化台阶。
                # 旧口径 rank/n 只取 k/n 离散档位（实测出现 0.875=7/8 这类固定
                # 台阶，展示层跳变且与理论层口径易混读）。改为在相邻样本之间
                # 线性插值求分位位置：无并列→(left-1)+frac，有并列→并列中点，
                # 再折算 (pos+0.5)/n，得到关于 raw 连续且单调的分位值。
                if left == right:
                    if left <= 0:
                        pos = 0.0
                    elif left >= n:
                        pos = float(n)
                    else:
                        a, b = arr[left - 1], arr[left]
                        frac = 0.0 if b <= a else (raw - a) / (b - a)
                        pos = float(left - 1) + max(0.0, min(1.0, frac))
                else:
                    pos = (left + right - 1) / 2.0
                val = (pos + 0.5) / float(n)
                cls._cal_scale_tag(mode, "rank_interp", n)
                cls._cal_attach_disc(cls._LAST_SCALE_TAG, _disc_stats)
                return _clamp01(val)
            # 旧口径（开关关闭）：中点秩 k/n，与改造前逐位一致
            rank = (left + right) / 2.0
            cls._cal_scale_tag(mode, "rank", n)
            cls._cal_attach_disc(cls._LAST_SCALE_TAG, _disc_stats)
            return _clamp01(rank / n)
        lo, hi = cls._calibration_bounds()
        cls._cal_push(raw)
        cls._cal_scale_tag(mode, "linear", len(cls._CAL_WINDOW))
        return _clamp01((raw - lo) / (hi - lo))

    @staticmethod
    def _live_log_path() -> Path:
        """真实熵样本落盘路径（相对项目根目录；缺失时回退 backend 上一级）。"""
        rel = str(getattr(config, "SC_LIVE_LOG", "memory/evolution/sc_live.jsonl"))
        p = Path(rel)
        if p.is_absolute():
            return p
        root = Path(__file__).resolve().parents[2]
        return root / p

    # 2026-09-25（修复5）：后端信息提供者（GUI/API 启动时注入真实 LLM 实例）
    _BACKEND_PROVIDER: Optional[Any] = None

    @classmethod
    def set_backend_provider(cls, provider: Optional[Any]) -> None:
        """注入后端信息提供者（返回 {"backend":..., "model":...} 或 get_model_info 结果）。

        只影响统一管道留痕里的 backend/model 标注，不参与任何 S_c 计算。
        传 None 解除注入。启动期 GUI/API 可调用一次，避免每轮穿透 llm 层。
        """
        cls._BACKEND_PROVIDER = provider

    def _backend_info_cached(self) -> dict[str, Any]:
        """当前 LLM 后端 + 本回合 logprobs 可得性（2026-09-25 修复5，只读标注）。

        仅用于统一管道留痕（区分 api / ollama / llamacpp 回合），带 30s 缓存避免
        每轮都穿透到 llm 层；取不到一律返回空字段，绝不抛错、绝不阻塞主链路。
        """
        now = time.time()
        cache = getattr(self, "_backend_info_cache", None)
        if cache and (now - float(cache.get("ts", 0.0))) < 30.0:
            out = dict(cache)
            out.pop("ts", None)
            out["logprobs_available"] = bool(self._has_logprobs)
            return out
        info: dict[str, Any] = {"backend": None, "model": None,
                                "backend_source": "unresolved"}
        # 解析顺序（全部只读、失败即降级，不编造）：
        #   ① 外部注入的提供者（GUI/API 可调 set_backend_provider 注入真实实例）；
        #   ② llm 模块暴露的单例/访问器（若存在）；
        #   ③ config 声明的后端与模型名（静态但真实，标注 backend_source）。
        try:
            _prov = (getattr(type(self), "_BACKEND_PROVIDER", None)
                     or getattr(self, "_backend_provider", None))
            mi: dict[str, Any] = {}
            if callable(_prov):
                mi = _prov() or {}
                info["backend_source"] = "injected_provider"
            else:
                import backend.llm as _llm_mod
                _accessor = getattr(_llm_mod, "get_llm", None)
                _inst = getattr(_llm_mod, "_ACTIVE_LLM", None)
                if callable(_accessor):
                    mi = _accessor().get_model_info() or {}
                    info["backend_source"] = "llm_accessor"
                elif _inst is not None:
                    mi = _inst.get_model_info() or {}
                    info["backend_source"] = "llm_instance"
            if mi:
                info["backend"] = mi.get("backend") or mi.get("backend_choice")
                info["model"] = (mi.get("api_model") or mi.get("ollama_model")
                                 or mi.get("model_path"))
            else:
                _b = str(getattr(config, "LLM_BACKEND", "") or "").strip().lower()
                if _b == "api":
                    info["backend"] = "api"
                    info["model"] = getattr(config, "API_MODEL", None)
                elif _b:
                    info["backend"] = _b
                    info["model"] = getattr(config, "OLLAMA_MODEL", None)
                info["backend_source"] = "config_declared"
        except Exception:  # noqa: BLE001
            pass
        cache = dict(info)
        cache["ts"] = now
        self._backend_info_cache = cache
        info["logprobs_available"] = bool(self._has_logprobs)
        return info

    def _emit_live_sample(
        self,
        sc: float,
        raw: float,
        raw_cal: float,
        state: str,
        components: Optional[dict[str, float]] = None,
        source: str = "entropy.update",
        regime: Optional[str] = None,
        unified_trace: bool = True,
        extra: Optional[dict[str, Any]] = None,
    ) -> None:
        """P0.6：向 sc_live.jsonl 追加一行真实熵样本（演化循环的唯一取值源）。

        仅追加、不读取、不阻塞（失败只告警一次）；样本携带 wall 时间戳供
        演化循环按 SC_LIVE_MAX_AGE_S 判定"新鲜度"，过旧视为无新输入。

        C 项修复（2026-09-26）新增两个可选参数（默认值 = 改造前行为）：
          · unified_trace：是否同步写 sc_trace.jsonl 统一管道。保活重发样本置
            False——保活不是认知回合，不占用/污染统一管道留痕。
          · extra：附加标注字段（setdefault 语义，绝不覆盖 sc/raw/state/ts 等
            实测核心字段）。保活样本据此写入 carried/origin_ts 等可审计标记。
        """
        try:
            path = self._live_log_path()

            # P0.6-fix（2026-09-11）S_c 单一真源写入去抖：
            # 同一 (sc, raw, state, regime, source) 在 SC_LIVE_DEBOUNCE_S 秒内
            # 只落一次盘，消除同秒同值重复行（V8 尾部曾出现 5 行完全同值）。
            # 开关 SC_LIVE_DEBOUNCE_ENABLED 默认 True（纯 bug 修复，不改下游语义）。
            if bool(getattr(config, "SC_LIVE_DEBOUNCE_ENABLED", True)):
                _dbg_s = float(getattr(config, "SC_LIVE_DEBOUNCE_S", 5.0))
                _sig = (round(float(sc), 4), round(float(raw), 4), state, regime, source)
                _now = time.time()
                _last_sig = getattr(self, "_live_last_sig", None)
                _last_ts = float(getattr(self, "_live_last_ts", 0.0))
                if _sig == _last_sig and (_now - _last_ts) < _dbg_s:
                    self._live_debounced = int(getattr(self, "_live_debounced", 0)) + 1
                    return
                self._live_last_sig = _sig
                self._live_last_ts = _now

            path.parent.mkdir(parents=True, exist_ok=True)
            rec = {
                "ts": time.time(),
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "sc": round(float(sc), 4),
                "raw": round(float(raw), 4),
                "raw_cal": round(float(raw_cal), 4),
                "state": state,
                "regime": regime,
                "components": {k: round(float(v), 4) for k, v in (components or {}).items()},
                "source": source,
                # 2026-09-25（修复3）：显示层标定口径标签（engine3.0 归一区间；
                # 与理论层 2.0 nats 口径分栏，避免跨层混读）。纯追加字段。
                # E4-D P3（2026-10-02）：未初始化时不再静默写空值，
                # 显式落到 unknown 占位（保守，不即时补算）。
                "scale_tag": (type(self)._LAST_SCALE_TAG
                              if type(self)._LAST_SCALE_TAG is not None
                              else {"unit": "unknown",
                                    "reason": "calibration_not_yet_run"}),
            }
            # C 项修复（2026-09-26）：附加标注字段（setdefault 语义）。保活样本由
            # 此写入 carried=True / origin_ts / origin_time 等，供下游与人工审计
            # 区分"实测样本"与"保活携带样本"；核心字段一律以本次实测值为准。
            if extra:
                for _k, _v in dict(extra).items():
                    rec.setdefault(str(_k), _v)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            # 2026-09-25（修复5）：统一管道补挂——认知回合（含 api 后端）也写入
            # sc_trace.jsonl 的 v8.unified.1 统一记录，与本地链路同源同字段。
            # 纯追加留痕；失败静默，绝不阻塞主链路与 sc_live 真源写入。
            try:
                if bool(unified_trace) and bool(
                        getattr(config, "SC_UNIFIED_CHAT_TRACE_ENABLED", True)):
                    from backend.core import sc_unified as _su_chat
                    self._last_chat_trace = _su_chat.append_chat_trace(
                        rec, source=source,
                        backend_info=self._backend_info_cached(),
                        state=state)
            except Exception:  # noqa: BLE001
                pass
            # C 项修复（2026-09-26）：真实样本（非保活携带）落盘后，记录其 wall
            # 时刻并启动 sc_live 新鲜度保活看门狗——进程空闲期（无对话驱动）由
            # 看门狗按间隔用最近真实样本原值刷新新鲜度，避免被 SC_LIVE_MAX_AGE_S
            # 判 STALE 而把已测得的真实 S_c 降级显示为 0.000。保活失败/关闭均不
            # 影响主链路，也不改变本方法的写入语义（全程 try/except 兜底）。
            try:
                if not (extra and extra.get("carried")):
                    self._last_real_emit_ts = float(rec.get("ts", 0.0) or 0.0)
                    self._last_real_emit_time = rec.get("time")
                    from backend.evolution.sc_live_keepalive import ensure_watchdog
                    ensure_watchdog()
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001 —— 外发失败不得影响主链路
            if not self._live_emit_warned:
                self._live_emit_warned = True
                import logging
                logging.getLogger(__name__).warning(
                    "P0.6 真实熵样本外发失败（sc_live.jsonl 不可写），已降级为仅内存记录",
                    exc_info=True)

    # ------------------------------------------------------------------
    # C 项修复（2026-09-26）：sc_live 新鲜度保活（供 backend.evolution.
    # sc_live_keepalive 看门狗调用；本类不主动写盘，只在被调用时重发一行）
    # ------------------------------------------------------------------
    @classmethod
    def get_live_instance(cls) -> Optional["ConsciousnessEntropy"]:
        """返回本进程内"最可能承载最近真实样本"的活体实例（无则 None）。

        只读择取，不构造实例、不触发任何计算：优先 ``_last_real_emit_ts`` 最新者，
        其次 ``_history`` 更长者。用于保活看门狗在无外部引用时定位真源实例。
        """
        live = []
        for ref in list(getattr(cls, "_LIVE_REFS", None) or []):
            # [P5-SC-FIX3] 统一走 _deref_live_ref：同时兼容弱引用与强引用（实例）条目。
            # 原实现对实例条目调用 r() → 抛异常被吞 → 强引用登记形同无效。
            inst = cls._deref_live_ref(ref)
            if inst is not None:
                live.append(inst)
        try:  # 顺手清理已被回收的弱引用（保留强引用与存活弱引用）
            _kept = []
            for r in cls._LIVE_REFS:
                if cls._deref_live_ref(r) is not None:
                    _kept.append(r)
            cls._LIVE_REFS = _kept
        except Exception:  # noqa: BLE001
            pass
        if not live:
            return None

        def _rank(o: "ConsciousnessEntropy") -> tuple:
            try:
                ts = float(getattr(o, "_last_real_emit_ts", 0.0) or 0.0)
            except Exception:  # noqa: BLE001
                ts = 0.0
            try:
                n = len(getattr(o, "_history", None) or [])
            except Exception:  # noqa: BLE001
                n = 0
            return (ts, n)

        return max(live, key=_rank)

    def last_real_sample(self) -> Optional[dict[str, Any]]:
        """取最近一次 sc>0 的真实测得样本（无可用样本返回 None）。

        优先本实例 ``_history`` 倒序（本进程实测）；本进程尚无实测样本时（典型为
        刚重启、尚未发生任何认知回合），**回退读取** ``sc_live.jsonl`` 尾部最近一条
        真实样本（口径与 ``EvolutionEngineV2.read_live_sc`` 对齐：跳过 chat 系来源、
        跳过非法/非正值），使冷启动回灌有真值可用。只读取，不重算、不写盘。
        """
        for rec in reversed(list(getattr(self, "_history", None) or [])):
            try:
                if float((rec or {}).get("sc", 0.0) or 0.0) > 0.0:
                    return dict(rec)
            except Exception:  # noqa: BLE001
                continue
        return self._read_last_live_sample_from_log()

    def _read_last_live_sample_from_log(self, max_scan: Optional[int] = None
                                        ) -> Optional[dict[str, Any]]:
        """读 sc_live.jsonl 尾部最近一条真实样本（只读；无则 None）。

        与 ``read_live_sc`` 同口径排除项：来源命中 ``SC_LIVE_EXCLUDE_SOURCES``
        （默认 chat 系）的样本跳过——对话输入不得充当演化自身的 S_c 证据；非数值、
        越界或非正值跳过。返回值附带 ``restored_from`` / ``carried`` 溯源标注：
        优先返回**未被携带**的原始实测行，尾部窗口内找不到原始行时才回退使用保活
        携带行（其 ``carried_origin_ts`` 保留原始实测时刻）。
        """
        try:
            path = self._live_log_path()
        except Exception:  # noqa: BLE001
            return None
        try:
            if not os.path.exists(path):
                return None
        except Exception:  # noqa: BLE001
            return None
        try:
            scan = int(max_scan if max_scan is not None
                       else getattr(config, "SC_LIVE_SCAN_LINES", 200) or 200)
        except Exception:  # noqa: BLE001
            scan = 200
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                tail = fh.readlines()[-max(1, scan):]
        except Exception:  # noqa: BLE001
            return None
        try:
            exclude = tuple(getattr(config, "SC_LIVE_EXCLUDE_SOURCES", ("chat",)) or ())
        except Exception:  # noqa: BLE001
            exclude = ("chat",)
        ex = {str(s).strip().lower() for s in exclude if str(s).strip()}
        carried_cand: Optional[dict[str, Any]] = None
        for line in reversed(tail):
            line = (line or "").strip()
            if not line:
                continue
            try:
                cand = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(cand, dict):
                continue
            src = str(cand.get("source", "") or "").strip().lower()
            if ex and src and any(s in src for s in ex):
                continue
            try:
                sc = float(cand.get("sc", cand.get("S_c", 0.0)) or 0.0)
            except Exception:  # noqa: BLE001
                continue
            if not (0.0 < sc <= 1.0):
                continue
            rec = dict(cand)
            rec.setdefault("sc", sc)
            rec["restored_from"] = "sc_live.jsonl"
            if bool(rec.get("carried")):
                rec["carried"] = True
                # [V8-ENTROPY 2026-11-02 A7] 陈旧 carried 兜底门槛：仅当"携带原值"仍
                # 在新鲜窗口内才可作为兜底样本；超龄 carried 视为无样本（不搬远古假值）。
                # 开关 SC_LIVE_KEEPALIVE_STALE_CARRIED_REFUSE=True 生效；False 维持旧行为。
                try:
                    _refuse = bool(getattr(
                        config, "SC_LIVE_KEEPALIVE_STALE_CARRIED_REFUSE", True))
                except Exception:  # noqa: BLE001
                    _refuse = True
                _accept = True
                if _refuse:
                    try:
                        _o = float(rec.get("carried_origin_ts", 0.0) or 0.0)
                        if _o <= 0.0:
                            _o = float(rec.get("ts", 0.0) or 0.0)
                        if _o > 0.0:
                            _max_a = float(getattr(
                                config,
                                "SC_LIVE_KEEPALIVE_CARRIED_MAX_ORIGIN_AGE_S",
                                3600.0) or 3600.0)
                            _accept = (time.time() - _o) <= _max_a
                    except Exception:  # noqa: BLE001
                        _accept = True
                if carried_cand is None and _accept:  # 仅作兜底：携带行不是原始实测
                    carried_cand = rec
                continue
            rec["carried"] = False
            return rec
        return carried_cand

    def restore_value_from_live_log(self) -> Optional[dict[str, Any]]:
        """冷启动回灌：把 sc_live.jsonl 最近一条真实样本恢复进本实例内存。

        C 项修复（2026-09-26）配套：重启后首个认知回合前，若内存内 S_c 仍是
        初始 0.000（与"测得 0"无法区分），仅凭该值无法证明链路健康，也会让界面与
        探针误判为"零熵"。本方法**只搬运已落盘的真实测量值**（原样恢复
        ``_smoothed`` / ``_last_raw``），不重算、不插值、不编造，且：
          · 只在本实例**尚无真实样本**时恢复（``_history`` 为空且 ``_smoothed<=0``），
            绝不覆盖运行中的实测值；
          · 不写 ``_history``（不伪造"本进程测过"），仅记录溯源信息
            ``_live_restore_info``；``_last_real_emit_ts/_time`` 取**原始实测时刻**；
          · 来源过旧（超过 ``SC_LIVE_KEEPALIVE_COLD_START_MAX_ORIGIN_AGE_S``）不恢复；
            关闭 ``SC_LIVE_KEEPALIVE_ENABLED`` / ``..._COLD_START_ENABLED`` 不恢复。
        返回恢复摘要（含 sc / state / origin_ts / carried 溯源）；未恢复返回 None。
        """
        try:
            if not bool(getattr(config, "SC_LIVE_KEEPALIVE_ENABLED", True)):
                return None
            if not bool(getattr(config, "SC_LIVE_KEEPALIVE_COLD_START_ENABLED", True)):
                return None
        except Exception:  # noqa: BLE001
            return None
        try:
            if self._history:
                return None
            if float(getattr(self, "_smoothed", 0.0) or 0.0) > 0.0:
                return None
        except Exception:  # noqa: BLE001
            return None
        rec = self._read_last_live_sample_from_log()
        if not rec:
            return None
        try:
            sc = float(rec.get("sc", 0.0) or 0.0)
        except Exception:  # noqa: BLE001
            return None
        if not (0.0 < sc <= 1.0):
            return None
        origin_ts = 0.0
        try:
            origin_ts = float(rec.get("carried_origin_ts", 0.0) or 0.0)
        except Exception:  # noqa: BLE001
            origin_ts = 0.0
        if origin_ts <= 0.0:
            try:
                origin_ts = float(rec.get("ts", 0.0) or 0.0)
            except Exception:  # noqa: BLE001
                origin_ts = 0.0
        age = None
        if origin_ts > 0.0:
            age = max(0.0, time.time() - origin_ts)
            try:
                max_origin = float(getattr(
                    config, "SC_LIVE_KEEPALIVE_COLD_START_MAX_ORIGIN_AGE_S", 604800.0)
                    or 604800.0)
            except Exception:  # noqa: BLE001
                max_origin = 604800.0
            if age > max_origin:
                return None
            # [V8-ENTROPY 2026-11-02 A7] 冷启动回灌陈旧 carried 拒绝：恢复的样本若是
            # 保活携带（carried）且原值已超新鲜窗口（SC_LIVE_KEEPALIVE_CARRIED_MAX_ORIGIN_AGE_S），
            # 不恢复进内存，避免 CRITICAL 假值在重启后被再次展示/驱动。
            try:
                _refuse = bool(getattr(
                    config, "SC_LIVE_KEEPALIVE_STALE_CARRIED_REFUSE", True))
            except Exception:  # noqa: BLE001
                _refuse = True
            if _refuse and bool(rec.get("carried")):
                try:
                    _max_c = float(getattr(
                        config, "SC_LIVE_KEEPALIVE_CARRIED_MAX_ORIGIN_AGE_S",
                        3600.0) or 3600.0)
                except Exception:  # noqa: BLE001
                    _max_c = 3600.0
                if age > _max_c:
                    return None
        try:
            raw = float(rec.get("raw", 0.0) or 0.0)
        except Exception:  # noqa: BLE001
            raw = 0.0
        self._smoothed = sc
        self._last_raw = raw
        if origin_ts > 0.0:
            self._last_real_emit_ts = origin_ts
        self._last_real_emit_time = (rec.get("carried_origin_time")
                                     or rec.get("time")
                                     or getattr(self, "_last_real_emit_time", None))
        info = {
            "restored": True,
            "restored_from": "sc_live.jsonl",
            "sc": sc,
            "state": self.get_state(sc),
            "raw": raw,
            "carried": bool(rec.get("carried")),
            "origin_ts": (round(origin_ts, 3) if origin_ts > 0.0 else None),
            "origin_time": self._last_real_emit_time,
            "origin_age_s": (round(age, 1) if age is not None else None),
            "source": rec.get("source"),
        }
        self._live_restore_info = dict(info)
        return info

    def reemit_live_sample(self, source: Optional[str] = None,
                           reason: Optional[str] = None
                           ) -> Optional[dict[str, Any]]:
        """用最近一次**真实测得**样本原值重发一行 sc_live 样本（只刷新 ts）。

        C 项修复（2026-09-26）：进程空闲期 sc_live.jsonl 停更 → 超
        SC_LIVE_MAX_AGE_S 被判 STALE → 已测得的真实 S_c 被降级显示 0.000。
        本方法按原值重发一行以维持新鲜度，行为边界（严格）：
          · 只重发本实例真实测过的值——**不重算、不插值、不编造**；本实例尚无
            实测样本时返回 None（调用方据此不写任何行，"无数据"保持"无数据"）；
          · 不更新 ``_smoothed`` / ``_history`` / EMA / 先验分布，只追加一行样本；
          · 不写 sc_trace 统一管道（``unified_trace=False``），认知回合留痕零改动；
          · 行内标注 ``carried=True`` 与 ``origin_ts`` / ``origin_time`` /
            ``origin_age_s``，供下游与人工审计区分"实测"与"保活携带"。
        返回写出的样本标注字典；无可承载样本或写入未生效返回 None。
        """
        rec = self.last_real_sample()
        if not rec:
            return None
        # [V8-ENTROPY 2026-11-02 A7] 陈旧样本拒绝再搬运：本进程尚无真实实测而回退到
        # 文件恢复样本（restored_from=sc_live.jsonl）时，若原值已超新鲜窗口
        # （SC_LIVE_KEEPALIVE_CARRIED_MAX_ORIGIN_AGE_S），直接返回 None（调用方不写任何行），
        # 杜绝冷启动反复搬运同一条陈旧样本导致 sc_live.jsonl 尾部被 keepalive 假值占满。
        # [P0 2026-11-02 A7-盲区修复] 原逻辑仅拦截 carried=True 的携带行；对从文件
        # 恢复的"原始实测行"（carried=False 但 ts 早已超龄）未做年龄校验，会在重启后
        # 把 12h 前的真值当作新鲜重发。现统一按 origin 时间（carried_origin_ts 或 ts）校验。
        try:
            _refuse = bool(getattr(
                config, "SC_LIVE_KEEPALIVE_STALE_CARRIED_REFUSE", True))
        except Exception:  # noqa: BLE001
            _refuse = True
        if _refuse:
            try:
                _o = float(rec.get("carried_origin_ts", 0.0) or 0.0)
                if _o <= 0.0:
                    _o = float(rec.get("ts", 0.0) or 0.0)
                if _o > 0.0:
                    _max_c = float(getattr(
                        config,
                        "SC_LIVE_KEEPALIVE_CARRIED_MAX_ORIGIN_AGE_S",
                        3600.0) or 3600.0)
                    if time.time() - _o > _max_c:
                        return None
            except Exception:  # noqa: BLE001
                pass
        try:
            sc = float(rec.get("sc", 0.0) or 0.0)
            raw = float(rec.get("raw", 0.0) or 0.0)
            raw_cal = float(rec.get("raw_cal", 0.0) or 0.0)
        except Exception:  # noqa: BLE001
            return None
        if sc <= 0.0:
            return None
        try:
            state = str(rec.get("state") or "") or self.get_state(sc)
        except Exception:  # noqa: BLE001
            state = "UNKNOWN"
        try:
            src = str(source or getattr(config, "SC_LIVE_KEEPALIVE_SOURCE",
                                        "entropy.keepalive") or "entropy.keepalive")
        except Exception:  # noqa: BLE001
            src = "entropy.keepalive"
        try:
            origin_ts = float(rec.get("carried_origin_ts", 0.0) or 0.0)
        except Exception:  # noqa: BLE001
            origin_ts = 0.0
        if origin_ts <= 0.0:
            try:
                origin_ts = float(getattr(self, "_last_real_emit_ts", 0.0) or 0.0)
            except Exception:  # noqa: BLE001
                origin_ts = 0.0
        origin_time = (rec.get("carried_origin_time") or rec.get("time")
                       or getattr(self, "_last_real_emit_time", None))
        try:
            carried_reason = str(
                reason
                or getattr(config, "SC_LIVE_KEEPALIVE_REASON",
                           "sc_live_freshness_keepalive")
                or "sc_live_freshness_keepalive")
        except Exception:  # noqa: BLE001
            carried_reason = "sc_live_freshness_keepalive"
        # 写入生效校验：_emit_live_sample 静默吞异常，故用文件 mtime 变化确证落盘，
        # 避免"报告已刷新但实际未写"的假成功（无文件时跳过校验，交由原流程处理）。
        path = None
        before = -1.0
        try:
            path = self._live_log_path()
            before = os.path.getmtime(path) if os.path.exists(path) else -1.0
        except Exception:  # noqa: BLE001
            path = None
        now = time.time()
        mark = {
            "carried": True,
            "carried_reason": carried_reason,
            "origin_ts": (round(origin_ts, 3) if origin_ts > 0.0 else None),
            "origin_time": origin_time,
            "origin_age_s": (round(now - origin_ts, 1) if origin_ts > 0.0 else None),
            "carried_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        self._emit_live_sample(
            sc, raw, raw_cal, state,
            components=(rec.get("components") or {}),
            source=src,
            regime=rec.get("regime"),
            unified_trace=False,
            extra=mark,
        )
        if path is not None:
            try:
                if os.path.getmtime(path) <= before:
                    return None
            except Exception:  # noqa: BLE001
                pass
        mark.update({"sc": sc, "state": state, "source": src,
                     "components": rec.get("components") or {}})
        return mark

    def feed_stream_chunk(
        self,
        partial_text: str,
        collector: Optional[dict[str, Any]] = None,
        query: Optional[str] = None,
        min_interval_s: Optional[float] = None,
    ) -> Optional[float]:
        """P0.2：流式生成过程中的节流喂熵（不落盘，不污染主熵）。

        每超过 min_interval_s（默认 config.SC_STREAM_FEED_MIN_S）触发一次，
        用当前累计 logprobs + 已生成文本片段算一次 S_c，供 GUI 实时观察。
        P0.1-fix：改走 provisional 独立通道——只更新 _stream_smoothed 并置
        _stream_active，不写主 EMA / _history / ρ_prior / sc_live.jsonl，
        轮末由正式 update() 单次结算，杜绝"一轮响应被分块重复喂入"的污染。
        返回本次算得的预览 S_c；未触发节流或文本为空时返回 None。
        """
        interval = (float(getattr(config, "SC_STREAM_FEED_MIN_S", 1.0))
                    if min_interval_s is None else float(min_interval_s))
        if interval <= 0:
            return None
        now = time.time()
        if self._last_stream_feed and (now - self._last_stream_feed) < interval:
            return None
        text = (partial_text or "").strip()
        if not text:
            return None
        self._last_stream_feed = now
        logprobs = (collector or {}).get("logprobs") if collector else None
        sc = self.update(text, logprobs=logprobs, query=query, provisional=True)
        self._stream_trace.append({
            "ts": round(now, 3),
            "sc": round(sc, 4),
            "chars": len(text),
        })
        if len(self._stream_trace) > 500:
            self._stream_trace = self._stream_trace[-500:]
        return sc

    @staticmethod
    def _text_diversity(text: str) -> float:
        """基于唯一词比例（中文按字）的简单多样性度量（D1 词汇多样性）。"""
        words = _tokens(text)
        if not words:
            return 0.0
        return len(set(words)) / len(words)

    # ------------------------------------------------------------------
    # 内部计算：S_c 3.0 新分量
    # ------------------------------------------------------------------
    @staticmethod
    def _softmax(scores: list[float]) -> list[float]:
        """数值稳定的 softmax。"""
        if not scores:
            return []
        m = max(scores)
        exps = [math.exp(s - m) for s in scores]
        s = sum(exps)
        if s <= 0:
            n = len(scores)
            return [1.0 / n] * n
        return [e / s for e in exps]

    def _activation_profile(self, text: str) -> tuple[list[float], list[float], float, float]:
        """计算规律激活分布 ρ 及匹配/激活熵指标。

        匹配得分 s_i 采用"原型关键词命中率"（原型词在响应中出现的比例），
        比词袋 Jaccard 更适合长响应，且对中文 substring 天然可用。

        返回 (rho, hit_ratios, match, H_act_norm)：
        - rho：softmax(命中率) 的激活分布（N 维）
        - hit_ratios：与每条原型的命中率
        - match：最高命中率（O_c/match，0~1）
        - H_act_norm：激活熵归一化（/ln N，0~1）
        """
        prots = _prototypes()
        n = len(prots)
        if n == 0:
            return [1.0], [0.0], 0.0, 0.0
        lower = (text or "").lower()
        hit_ratios: list[float] = []
        for p in prots:
            words = list(w.lower() for w in (p.get("words") or []))
            if not words:
                hit_ratios.append(0.0)
                continue
            hits = sum(1 for w in words if w and w in lower)
            hit_ratios.append(hits / len(words))
        match = max(hit_ratios)
        rho = self._softmax([s * 8.0 for s in hit_ratios])  # 温度缩放放大差异
        h_act = -sum(pi * math.log(pi + _EPS) for pi in rho if pi > 0)
        h_norm = (h_act / math.log(n)) if n > 1 else 0.0
        return rho, hit_ratios, match, _clamp01(h_norm)

    def _kl_eff(self, rho: list[float], prior: list[float]) -> float:
        """KL(ρ || ρ_prior) 归一化互信息代理（/ln N，0~1）。"""
        if not rho or len(rho) != len(prior):
            return 0.0
        kl = sum(pi * math.log((pi + _EPS) / (q + _EPS))
                 for pi, q in zip(rho, prior) if pi > 0)
        n = len(rho)
        if n <= 1:
            return 0.0
        return _clamp01(kl / math.log(n))

    @staticmethod
    def _coherence(query: Optional[str], response: str) -> float:
        """会话连贯性：query 与 response 词袋重叠率（无 query 时中性 0.5）。

        用 Dice 式重叠 inter/min(|A|,|B|)，对长文本更稳定。
        """
        if not query:
            return 0.5
        qs = set(_tokens(query))
        rs = set(_tokens(response))
        if not qs or not rs:
            return 0.5
        inter = len(qs & rs)
        m = min(len(qs), len(rs))
        return inter / m if m else 0.5

    @staticmethod
    def _complexity_c(text: str) -> tuple[float, float, float]:
        """结构化复杂度 C_c=H_norm·D_norm·S（PDF C[φ]=H·D 离散形态）。

        P0.4：原实现用"集中度超额"（Σp²−1/v 归一）作 D_norm，实测中文自然语言
        的相邻 bigram 几乎全为唯一项，Σp²≈1/v → D_norm≈0 → C_c 恒为 0 死分量。
        改为"归一化分散度"（Gini-Simpson）：分布越分散越接近 1，单值复读为 0；
        并叠加样本充分度 S（单元数不足时按比例衰减，避免"好的。"这类短句虚高）。
        返回 (H_norm, D_norm, C_c)。
        """
        units = _complexity_units(text)
        if not units:
            return 0.0, 0.0, 0.0
        if len(units) == 1:
            # P0.4-fix（2026-09-10）：单个统计单元（"好的。""收到"这类极短回复）
            # 无法测量分布形状，原实现直接 return 0 把它打成死分量——实测 C_c
            # 归零 26.1%（135/518）的主因即在此（C_c 呈双峰，左峰全是 0）。
            # 修复：给中性占位 H=D=0.5（"信息不足"不奖不罚，与 _coherence 无
            # query 返回 0.5 同约定），幅度再交由 sufficiency 压到很低，既消除
            # 死分量，又保住"短文本复杂度低"的语义。
            # 开关关掉时完全回退旧行为（含此处）。
            if not bool(getattr(config, "SC_V3_C_SUFF_SMOOTH", True)):
                return 0.0, 0.0, 0.0
            half = max(1.0, float(getattr(config, "SC_V3_C_SUFF_HALF_UNITS", 4.0)))
            s = 1.0 / (1.0 + half)
            return 0.5, 0.5, _clamp01(0.25 * s)
        cnt = Counter(units)
        total = len(units)
        v = len(cnt)
        probs = [c / total for c in cnt.values()]
        h_actual = -sum(p * math.log(p) for p in probs)
        h_norm = h_actual / math.log(v) if v > 1 else 0.0
        sum_sq = sum(p * p for p in probs)
        if v > 1:
            d_norm = (1.0 - sum_sq) / (1.0 - 1.0 / v)
        else:
            d_norm = 0.0
        d_norm = _clamp01(d_norm)
        h_norm = _clamp01(h_norm)
        # 样本充分度：结构统计需要足够单元；过短回复按比例衰减，不产生虚高复杂度
        # P0.4-fix（2026-09-10）：原 total/min_units 为硬截断（<20 单元时线性压向 0），
        # 实测 C_c 归零率 26.1%——几乎全部来自短中文回复。改饱和曲线
        # S=total/(total+HALF)（HALF 处取 0.5，单调递增、永不归零），既保留
        # "短文本不该拿满复杂度"的意图，又消除死分量；关闭开关即回退旧硬截断。
        if bool(getattr(config, "SC_V3_C_SUFF_SMOOTH", True)):
            half = max(1.0, float(getattr(config, "SC_V3_C_SUFF_HALF_UNITS", 4.0)))
            sufficiency = _clamp01(total / (total + half))
        else:
            min_units = max(1.0, float(getattr(config, "SC_V3_C_MIN_UNITS", 20)))
            sufficiency = _clamp01(total / min_units)
        c_c = h_norm * d_norm * sufficiency
        # P2 验收修复（2026-09-11）：H_norm 以"不同单元数 v"归一化会掩盖绝对信息量
        # ——同句重复 20 次时 bigram 分布仍均匀（v=29/total=580 → H_norm=D_norm=1.0
        # → C_c=0.993），与设计 §5.2"复读 C_c≈0"矛盾。乘唯一率 R=v/total：复读
        # （R=0.05）按重复比例衰减到≈0.05，自然语言（R≈0.98）几乎不受影响。
        # 关闭开关即完全回退旧行为（便于 A/B 回归对比）。
        if bool(getattr(config, "SC_V3_C_REPEAT_SUPPRESS", True)):
            c_c = c_c * _clamp01(v / total)
        return h_norm, d_norm, c_c

    @staticmethod
    def _runtime_entropy(metrics: dict[str, float]) -> float:
        """由真实运行指标合成运行熵 R_c 单样本（0~1）。

        指标均为 0~1 归一化：cpu/mem/gpu/latency/speed/failure/timeout_rate/
        tool_fail_rate/heal_stress/ctx_util；缺失项按剩余权重归一化（兼容旧注入方）。
        """
        weights = runtime_component_weights()
        # [欠项四] d_eb 是调制量（ΔE_b），不是 R_c 分量：先摘出，不参与加权平均
        try:
            _d_eb = float(metrics.get("d_eb"))
        except (TypeError, ValueError):
            _d_eb = 0.0
        if _d_eb and bool(getattr(config, "SC_RUNTIME_RC_DYNAMIC", True)):
            _gain = float(getattr(config, "SC_RUNTIME_W_EB_DELTA_GAIN", 1.0) or 0.0)
            if _gain:
                weights["eb"] = float(weights.get("eb", 0.10)) * (
                    1.0 + _gain * min(1.0, abs(_d_eb)))
        total_w = 0.0
        acc = 0.0
        for k, w in weights.items():
            if k in metrics:
                v = _clamp01(metrics[k])
                acc += v * w
                total_w += w
        if total_w <= 0:
            return 0.0
        return acc / total_w

    # ------------------------------------------------------------------
    # 批次7（2026-09-24）理论内核自洽锚定（只读常量，零数值变更）
    # 依据：综合核查报告差距"意识熵 2.0 理论层与 3.0 工程层分量语义不匹配"。
    # 事实：3.0 的 R_c 是"本体运行态"工程扩展项，理论侧 HyperConsciousnessEntropy
    #      无对应闭式解。故此处**显式声明锚定关系**，而不是伪造一个理论公式去"凑"：
    #        D_c ↔ posterior_entropy（后验熵）   O_c ↔ mutual_info（互信息）
    #        C_c ↔ complexity（复杂度）          R_c ↔ 理论侧无对应（工程扩展项）
    #      [欠项四 2026-11-06] 权重表改为相对权重（新增感知熵 pe 分量，总和 1.10）：
    #      缺失指标按剩余权重归一化，因此绝对和不为 1 不影响 R_c 数值语义。
    # 本表供离线复算 / 报告 / 统一管道字段对照引用；不参与任何既有计算路径。
    # ------------------------------------------------------------------
    THEORY_ANCHOR: dict[str, Any] = {
        "S_c_theory": "S_c = -Σρ·lnρ + β·I + γ·C（理论层 2.0，β=1.4427 γ=0.4427）",
        "S_c_engine": "S_c3 = w_D·D_c + w_O·O_c + w_C·C_c + w_R·R_c（工程层 3.0）",
        "component_map": {"D_c": "posterior_entropy", "O_c": "mutual_info",
                          "C_c": "complexity", "R_c": None},
        "runtime_weights": runtime_component_weights(),
        "runtime_weight_sum": round(sum(runtime_component_weights().values()), 6),
        "note": "R_c 为工程扩展项；理论层缺失项一律标注 None，禁止以数值硬凑。",
    }

    # 统一 schema 字段名对照（sc_live.jsonl ↔ 理论层 2.0 ↔ 信息方程场态）
    UNIFIED_FIELD_MAP: dict[str, str] = {
        "sc": "S_c（3.0 工程层真源值，sc_live.jsonl）",
        "state": "REAL/STALE/NO_DATA 与 ZEN/STABLE/AGITATED/CRITICAL 双轨状态",
        "components": "D_c/O_c/C_c/R_c",
        "regime": "operational/exploratory",
        "sc_theory2": "理论层 2.0：posterior_entropy/mutual_info/complexity/beta/gamma",
        "sc_field": "场态：sc_grad_norm/sc_state/complex_mode/write_back",
        "sc_plugin": "信息方程体检：ok/warnings_count/mode",
    }

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def update_runtime(self, metrics: dict[str, float]) -> None:
        """注入一次真实运行指标采样（由自愈管理器每轮调用）。"""
        self._runtime_samples.append(dict(metrics))

    def feed_embodied_entropy(self, eb: float = 0.0, components: Optional[dict] = None,
                             pe: Optional[float] = None,
                             d_eb: Optional[float] = None) -> None:
        """注入一次具身/感知熵采样，汇入 R_c 窗口（[欠项四] 三熵通道入口）。

        通道语义：
          eb   —— 执行侧熵 E_b（原有通道，来自 tool.call/api.call 成败与抖动）
          pe   —— 感知熵独立通道 P_e（tri_entropy.PerceptionEntropyChannel 对真实
                  感知事件流取熵，不再是 S_c 数值的五区间标签映射）
          d_eb —— 具身熵一阶差分 ΔE_b（调制 R_c 中 eb 分量的话语权，不进加权平均）
        兼容：旧调用方只传 eb 时行为与改造前逐位一致（pe/d_eb 均 None）。
        """
        if not bool(getattr(config, "EMBODIED_EB_FEED_SC", True)):
            return
        m = {}
        try:
            _v = _clamp01(float(eb or 0.0))
        except (TypeError, ValueError):
            _v = 0.0
        if _v > 0:
            m["eb"] = _v
        if pe is not None:
            try:
                m["pe"] = _clamp01(float(pe))
            except (TypeError, ValueError):
                pass
        if d_eb is not None:
            try:
                m["d_eb"] = max(-1.0, min(1.0, float(d_eb)))
            except (TypeError, ValueError):
                pass
        if components:
            for _k, _val in dict(components).items():
                try:
                    if str(_k) == "d_eb":
                        m["d_eb"] = max(-1.0, min(1.0, float(_val)))
                        continue
                    m[str(_k)] = float(_val)
                except (TypeError, ValueError):
                    continue
        if not m:
            return
        self.update_runtime(m)

    def update(
        self,
        response_text: str,
        logprobs: Optional[list[dict[str, Any]]] = None,
        runtime: Optional[dict[str, float]] = None,
        query: Optional[str] = None,
        provisional: bool = False,
        emit_source: Optional[str] = None,
        emit_extra: Optional[dict] = None,
        emit: bool = True,
    ) -> float:
        """输入一次响应（及可选运行指标/用户请求），更新 S_c 并返回最新值。

        向后兼容：query 为 3.0 新增可选参数；不传时 O_c/coherence 取中性 0.5。
        P0.1-fix：provisional=True 为流式分块预览通道——只更新独立平滑值
        _stream_smoothed 并置 _stream_active，不写主 EMA / 历史 / 先验 / 外发样本，
        返回值仅作 GUI 实时展示；轮末由正式 update() 单次结算。
        [P0-1 2026-11-06] emit_source / emit_extra：外发样本的来源与附加字段覆盖。
        供 sc_self_drive 空闲期自驱测量使用——同一套测量代码，但外发帧必须标
        source=self_drive.probe 且 real_frame_class=self_drive，否则会被下游误判为
        认知回合帧（污染 fresh 基准）。两者均缺省 None 时行为与旧版逐位一致。
        """
        text = response_text or ""
        # ---- 旧 2.0 分量信号（保留字段用） ----
        perp = self._perplexity_from_logprobs(logprobs)
        perp_norm = self._normalize_perplexity(perp)
        self._has_logprobs = bool(logprobs)
        # P0.1：logprobs 真实可得性统计（总条数 / 滤除控制 token 后的有效条数）
        lp_total, lp_kept = self._logprob_token_stats(logprobs)
        # P0.1-fix：分块预览不写多样性/困惑度窗口（否则同一轮响应被重复计入）
        if not provisional:
            self._recent_texts.append(text)
            if perp > 0:
                self._recent_perplexity.append(perp_norm)

        # ---- D_c 认知多样性 ----
        div_mean = (
            sum(self._text_diversity(t) for t in self._recent_texts)
            / len(self._recent_texts)
        ) if self._recent_texts else 0.0
        rho, _hits, _match_raw, h_act_norm = self._activation_profile(text)
        # D_act = 1 − H_act_norm（激活越均匀 → D_act 越小，符合设计 §3.2 D2）
        d_act = 1.0 - h_act_norm
        d_c = (_clamp01(getattr(config, "SC_V3_D_DIV_WEIGHT", 0.6)) * div_mean
               + _clamp01(getattr(config, "SC_V3_D_ACT_WEIGHT", 0.4)) * d_act)
        # logprobs 可得时的可选增强（乘性微调，无权重分支）
        if self._has_logprobs and perp_norm > 0:
            boost = 1.0 + float(getattr(config, "SC_V3_LOGPROBS_BOOST", 0.15)) * (1.0 - perp_norm)
            d_c = min(1.0, d_c * boost)

        # ---- O_c 有序性（互信息代理） ----
        _rho2, _hits2, match, _h2 = self._activation_profile(text)
        # ρ_prior：历史 EMA 激活先验（初始均匀）
        if self._prototype_prior is None or len(self._prototype_prior) != len(rho):
            self._prototype_prior = [1.0 / len(rho)] * len(rho) if rho else []
        kl_eff = self._kl_eff(rho, self._prototype_prior)
        # 更新先验（EMA λ=0.3）
        # P0.1-fix：分块预览不更新先验——否则一轮响应被分块多次喂入会把
        # ρ_prior 快速拖向本次文本的分布，KL 项失真（先验只在正式轮更新）。
        if rho and not provisional:
            lam = 0.3
            self._prototype_prior = [
                lam * pi + (1.0 - lam) * qi
                for pi, qi in zip(rho, self._prototype_prior)
            ]
        coherence = self._coherence(query, text)
        o_c = (_clamp01(getattr(config, "SC_V3_O_MATCH_WEIGHT", 0.5)) * match
               + _clamp01(getattr(config, "SC_V3_O_KL_WEIGHT", 0.3)) * kl_eff
               + _clamp01(getattr(config, "SC_V3_O_COH_WEIGHT", 0.2)) * coherence)
        o_c = _clamp01(o_c)

        # ---- C_c 结构化复杂度 ----
        h_norm, d_norm, c_c = self._complexity_c(text)

        # ---- R_c 本体运行态 ----
        # P0.1-fix：分块预览不注入运行指标（避免同一轮指标被多次采样进窗口）
        if runtime and not provisional:
            self._runtime_samples.append(runtime)
        runtime_entropy = 0.0
        if self._runtime_samples:
            runtime_entropy = sum(
                self._runtime_entropy(s) for s in self._runtime_samples
            ) / len(self._runtime_samples)
        r_c = _clamp01(runtime_entropy)

        # ---- 权重：理论锚定 + 可得性调制（修复 L7 cap 失效） ----
        base_w = dict(getattr(config, "SC_V3_WEIGHTS", {"D": 0.26, "O": 0.37, "C": 0.12, "R": 0.25}))
        w_d = _clamp01(float(base_w.get("D", 0.26)))
        w_o = _clamp01(float(base_w.get("O", 0.37)))
        w_c = _clamp01(float(base_w.get("C", 0.12)))
        w_r = _clamp01(float(base_w.get("R", 0.25)))
        # 若显式启用了理论锚定，按 (1:β:γ) 重新分配非 R 部分（配置默认值已锚定，此处兜底）
        if getattr(config, "SC_V3_THEORY_ANCHOR", True) and (w_d + w_o + w_c) > 0:
            anchor_r = _clamp01(getattr(config, "SC_RUNTIME_WEIGHT", 0.25))
            remaining = 1.0 - anchor_r
            if remaining > 0:
                w_d = remaining * 0.347
                w_o = remaining * 0.500
                w_c = remaining * 0.153
                w_r = anchor_r
        # 可得性调制：无运行样本时 R 让权给 D/O/C（再整体归一化）
        avail_r = 1.0 if self._runtime_samples else 0.0
        w_r *= avail_r
        total = w_d + w_o + w_c + w_r
        if total <= 0:
            w_d, w_o, w_c, w_r = 1.0, 0.0, 0.0, 0.0
            total = 1.0
        w_d, w_o, w_c, w_r = w_d / total, w_o / total, w_c / total, w_r / total

        # ---- 合成 raw 与自适应 EMA ----
        raw = w_d * d_c + w_o * o_c + w_c * c_c + w_r * r_c
        raw = _clamp01(raw, field="sc_raw")
        # P0.3：值域标定（[SC_V3_CAL_LO, SC_V3_CAL_HI] -> [0,1]）后再进 EMA，
        # 使 S_c 能真实跨越状态机各区；raw 原值同时保留在记录中便于回归对比。
        raw_cal = self._calibrate_raw(raw)

        # 事件型降权：工具失败/重试/降级/heal_stress/ctx 近满 → 当轮 α=0.4
        event = False
        if runtime:
            ctx_util = float(runtime.get("ctx_util", 0.0))
            tool_fail = float(runtime.get("tool_fail_rate", 0.0))
            heal_stress = float(runtime.get("heal_stress", 0.0))
            if (ctx_util >= float(getattr(config, "SC_V3_CTX_WARN", 0.9))
                    or tool_fail > 0.0 or heal_stress > 0.0):
                event = True
        alpha = float(getattr(config, "SC_V3_EVENT_SMOOTHING", 0.4)) if event \
            else float(getattr(config, "SC_SMOOTHING", 0.7))

        # P0.1-fix：分块预览走独立通道——只平滑 _stream_smoothed 并返回，
        # 主 EMA（_smoothed）、历史记录、趋势/streak、sc_live 外发全部不参与。
        if provisional:
            self._stream_active = True
            s_alpha = _clamp01(float(self._stream_smoothing))
            if self._stream_smoothed <= 0.0:
                self._stream_smoothed = raw_cal
            else:
                self._stream_smoothed = (
                    s_alpha * self._stream_smoothed + (1.0 - s_alpha) * raw_cal)
            return round(self._stream_smoothed, 4)

        # 正式轮：关闭流式预览通道，预览值交还给主 EMA 主导展示
        self._stream_active = False

        if self._smoothed <= 0.0 and not self._history:
            self._smoothed = raw_cal
        else:
            self._smoothed = alpha * self._smoothed + (1.0 - alpha) * raw_cal
        self._last_raw = raw_cal

        # ---- 趋势 / 高熵 streak / 记录 ----
        trend = "flat"
        if self._history:
            prev = self._history[-1].get("sc", self._smoothed)
            delta = self._smoothed - prev
            trend = "up" if delta > 0.02 else ("down" if delta < -0.02 else "flat")

        state = self.get_state(self._smoothed)
        if state in ("AGITATED", "CRITICAL"):
            self._high_entropy_streak += 1
        else:
            self._high_entropy_streak = 0

        # 造新闭环修复（2026-09-11）：regime 自动标注。
        # 原实现 _regime 只在 __init__ 赋初值 operational、set_regime 无调用方，
        # 导致"健康探索 vs 故障"永远无法区分、探索表策略形同虚设。此处按分量份额
        # 自动判定：R_c（运行态故障）份额 >= REGIME_R_SHARE_MAX 或开关关闭时判
        # operational（保守回滚）；否则判 exploratory（D_c/C_c 主导 = 健康探索）。
        # 开关关闭（默认）时恒 operational，与旧版行为逐位一致。
        self._regime_r_share = None
        try:
            if bool(getattr(config, "ENTROPY_REGIME_EXPLORATORY_ENABLED", True)):
                _r = max(0.0, float(r_c))
                _dc = max(0.0, float(d_c)) + max(0.0, float(c_c))
                _tot = _r + _dc
                _share = (_r / _tot) if _tot > 1e-9 else 1.0
                self._regime_r_share = round(_share, 4)
                _cap = float(getattr(config, "REGIME_R_SHARE_MAX", 0.5))
                self._regime = (self.REGIME_EXPLORATORY if _share < _cap
                                else self.REGIME_OPERATIONAL)
            else:
                self._regime = self.REGIME_OPERATIONAL
        except Exception:  # noqa: BLE001 —— 判定失败一律回退保守态
            self._regime = self.REGIME_OPERATIONAL

        record: dict[str, Any] = {
            "sc": round(self._smoothed, 4),
            "raw": round(raw, 4),
            # P0.3：标定后 raw（进入 EMA 的实际值）与标定开关，便于回归对比
            "raw_cal": round(raw_cal, 4),
            "perplexity": round(perp, 3),
            "perplexity_norm": round(perp_norm, 4),
            "diversity": round(div_mean, 4),
            "runtime_entropy": round(r_c, 4),
            # P0.1：logprobs 条数与滤除控制 token 后的有效条数
            "logprobs_total": lp_total,
            "logprobs_kept": lp_kept,
            # 2026-09-25（修复2）：logprobs 可得性/让权标注。缺失时**不打假值、
            # 不做乘性增强**（D_c 的困惑度增益通道权重让给 div/act 分量），
            # 并在记录中显式标注让权，供展示层与理论层分口径判读。纯标注。
            "logprobs_cede": bool(getattr(config, "SC_LOGPROBS_CEDE_ENABLED", True))
            and not self._has_logprobs,
            "availability": {
                "logprobs": ("active" if self._has_logprobs
                             else ("ceded" if bool(getattr(config, "SC_LOGPROBS_CEDE_ENABLED", True))
                                   else "unavailable")),
                "logprobs_channel": ("perplexity_boost" if self._has_logprobs else "none"),
                "runtime": ("active" if self._runtime_samples else "ceded"),
            },
            "weights": {
                # 旧 2.0 读取兼容（perp 恒 0 占位；div/run 近似映射新权重）
                "perp": 0.0,
                "div": round(w_d, 3),
                "run": round(w_r, 3),
                # 3.0 主权重
                "D": round(w_d, 3),
                "O": round(w_o, 3),
                "C": round(w_c, 3),
                "R": round(w_r, 3),
            },
            "components": {
                "D_c": round(d_c, 4),
                "O_c": round(o_c, 4),
                "C_c": round(c_c, 4),
                "R_c": round(r_c, 4),
            },
            "sub": {
                "div": round(div_mean, 4),
                "act_entropy": round(h_act_norm, 4),
                "d_act": round(d_act, 4),
                "match": round(match, 4),
                "kl_eff": round(kl_eff, 4),
                "coherence": round(coherence, 4),
                "H_norm": round(h_norm, 4),
                "D_norm": round(d_norm, 4),
                "ctx_util": round(float((runtime or {}).get("ctx_util", 0.0)), 4),
                "speed": round(float((runtime or {}).get("speed", 0.0)), 4),
                "tool_fail_rate": round(float((runtime or {}).get("tool_fail_rate", 0.0)), 4),
                "heal_stress": round(float((runtime or {}).get("heal_stress", 0.0)), 4),
                "event_smoothing": event,
            },
            "state": state,
            "regime": self._regime,
            "regime_r_share": getattr(self, "_regime_r_share", None),
            "trend": trend,
            "ts": time.strftime("%H:%M:%S"),
        }
        self._history.append(record)
        if len(self._history) > 200:
            self._history = self._history[-200:]
        # P0.6：外发真实熵样本（演化循环据此取数；无新值时不外发即等于断开自喂）
        # [P0-1 2026-11-06] 允许调用方覆盖 source/extra（自驱测量用），emit=False 时
        # 完全跳过外发（供调用方用自有标定口径自行落盘），缺省行为不变。
        if not emit:
            return self._smoothed
        if emit_source or emit_extra:
            self._emit_live_sample(
                self._smoothed, raw, raw_cal, state,
                {"D_c": d_c, "O_c": o_c, "C_c": c_c, "R_c": r_c},
                regime=self._regime,
                source=(emit_source or "entropy.update"),
                extra=(emit_extra or None),
            )
        else:
            self._emit_live_sample(
                self._smoothed, raw, raw_cal, state,
                {"D_c": d_c, "O_c": o_c, "C_c": c_c, "R_c": r_c},
                regime=self._regime,
            )
        return self._smoothed

    @staticmethod
    def get_state(sc: float) -> str:
        """状态机映射（0~1）。"""
        if sc < getattr(config, "SC_STATE_ZEN", 0.25):
            return "ZEN"
        if sc < getattr(config, "SC_STATE_STABLE", 0.5):
            return "STABLE"
        if sc < getattr(config, "SC_STATE_HIGH", 0.75):
            return "AGITATED"
        return "CRITICAL"

    @property
    def display_value(self) -> float:
        """展示用 S_c：生成中读流式预览通道，其余时刻读主 EMA 值。"""
        v = self._stream_smoothed if self._stream_active else self._smoothed
        return round(v, 4)

    @property
    def value(self) -> float:
        """当前 S_c 值（0~1）。

        P0.1-fix：主对话流式生成期间返回流式预览通道值（GUI 实时跳动），
        生成结束由 end_stream()/正式 update() 复位为主 EMA 值。语义上仍是
        "对外可见的当前熵值"，不改变调用方读取方式。
        """
        return self.display_value

    @property
    def state(self) -> str:
        return self.get_state(self._stream_smoothed if self._stream_active
                              else self._smoothed)

    def end_stream(self) -> float:
        """P0.1-fix：流式生成结束，关闭预览通道并返回主 EMA 值。

        预览值不并入主 EMA——主值只由轮末正式 update() 单次结算，
        避免同一轮响应被分块重复计入（这正是改造前 S_c 抖动的主因之一）。
        """
        self._stream_active = False
        return round(self._smoothed, 4)

    @property
    def high_entropy_streak(self) -> int:
        return self._high_entropy_streak

    # ------------------------------------------------------------------
    # V8 整合升级·阶段2：意识熵2.0 理论层耦合计算接线
    # （只增加、不改既有行为；理论层导入失败时返回 ok=False，不阻断主链）
    # ------------------------------------------------------------------
    def calculate_coupling(self,
                           components: Optional[dict[str, float]] = None) -> dict[str, Any]:
        """实际调用 theory/consciousness.py 的 CouplingConstants 做耦合计算。

        将 3.0 的 O_c（有序性/互信息代理）与 C_c（结构化复杂度代理）映射为
        2.0 的互信息 I 与复杂度 C，按理论层耦合系数 beta/gamma 计算 S_c2 =
        beta*I - gamma*C（nats 口径归一映射到 [0,1]），让理论层真正参与运行时。

        返回结构（供主链/验证脚本读取）：
            {ok, beta, gamma, coupling:{info_mutual, complexity, sc_theory2,
             d_c, r_c}, components_used}
        """
        try:
            from backend.theory.consciousness import CouplingConstants
            beta = float(getattr(CouplingConstants, "BETA", 1.0 / math.log(2)))
            gamma = float(getattr(CouplingConstants, "GAMMA",
                                  1.0 / math.log(2) - 1.0))
            try:
                CouplingConstants.verify_equality()
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        comp = dict(components or (self._history[-1].get("components")
                                   if self._history else None) or {})
        o_c = _clamp01(float(comp.get("O_c") or 0.0))
        c_c = _clamp01(float(comp.get("C_c") or 0.0))
        d_c = _clamp01(float(comp.get("D_c") or 0.0))
        r_c = _clamp01(float(comp.get("R_c") or 0.0))
        # 2.0 理论耦合：互信息提升有序性（+），结构化复杂度为代价（-）
        info = o_c
        complexity = c_c
        sc2 = max(0.0, min(1.0, beta * info - gamma * complexity))
        return {
            "ok": True,
            "beta": round(beta, 6),
            "gamma": round(gamma, 6),
            "coupling": {
                "info_mutual": round(info, 4),
                "complexity": round(complexity, 4),
                "sc_theory2": round(sc2, 4),
                "d_c": round(d_c, 4),
                "r_c": round(r_c, 4),
            },
            "components_used": list(comp.keys()),
        }

    # ------------------------------------------------------------------
    # 造新闭环（2026-09-11）：regime 正交标注（不改 state 值域，向后兼容）
    # ------------------------------------------------------------------
    REGIME_OPERATIONAL = "operational"
    REGIME_EXPLORATORY = "exploratory"
    _VALID_REGIMES = ("operational", "exploratory")

    @property
    def regime(self) -> str:
        """当前运行模式（operational/exploratory），与 state 四态正交。

        兼容性：state 值域与 get_state() 完全不变；本字段为纯新增，旧消费方
        （GUI / 免疫层 / 自检 / 自愈）不读取该字段，行为零变化。
        """
        return self._regime

    def set_regime(self, mode: str) -> str:
        """设置运行模式；非法值忽略并保持原值（防御式，不抛异常）。"""
        m = str(mode or "").strip().lower()
        if m in self._VALID_REGIMES:
            self._regime = m
        return self._regime

    @property
    def exploration_hint(self) -> float:
        """探索放行强度 0~1（仅 exploratory 模式非零），供策略层参考。

        不改变 S_c 数值与 state；operational 模式恒为 0，策略层据此保持旧行为。
        """
        if self._regime != self.REGIME_EXPLORATORY:
            return 0.0
        v = self._stream_smoothed if self._stream_active else self._smoothed
        return round(max(0.0, min(1.0, (float(v) - 0.5) / 0.5)), 4)

    def get_history(self, limit: int = 50) -> list[dict[str, Any]]:
        """返回最近 S_c 记录。"""
        return list(reversed(self._history[-limit:]))

    def reset(self) -> None:
        """重置熵状态（含 v3 窗口）。"""
        self._recent_texts.clear()
        self._recent_perplexity.clear()
        self._runtime_samples.clear()
        self._prototype_prior = None
        self._last_raw = 0.0
        self._last_stream_feed = 0.0
        self._stream_trace.clear()
        # P0.1-fix：流式预览通道一并复位，避免残留预览值被当作主值展示
        self._stream_smoothed = 0.0
        self._stream_active = False
        self._smoothed = 0.0
        self._high_entropy_streak = 0
        self._history.clear()
        # 2026-09-11 修复 BUG-1：标定窗口同步清空，避免 reset 后沿用旧分布边界
        type(self)._CAL_WINDOW.clear()
        # 2026-09-25（修复3）：时间戳队列与口径标签一并复位（保持两队列等长）
        type(self)._CAL_TS.clear()
        type(self)._LAST_SCALE_TAG = None
