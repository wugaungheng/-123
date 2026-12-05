"""ImmuneLayer —— V8 原生免疫层集成器。

职责：
1. 推理前输入安检：scan_user_input / scan_tool_feedback（source 区分 user_input /
   external_content / tool_result，external/tool 来源阈值从严）；
2. 运行时防御：向 ToolRegistry 安装 preflight，全部工具调用执行前过 ApprovalGate；
3. 意识熵 S_c 联动：strict_mode 实时读取 CognitiveCore.entropy 的
   state/trend/high_entropy_streak，按方案 A（状态+趋势驱动）判定：
   state∈{AGITATED, CRITICAL} 或 trend=="up" 且 high_entropy_streak≥2
   → 所有工具调用均需批准（strict 来源 state|trend|override|value 供面板展示）；
4. 审计：拦截写 attack_log.json，批准决策写 approval_audit.log。

由 CognitiveCore.__init__ 实例化并接线（零外部依赖，仅标准库）。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Callable, Optional

from .. import config

from .approval_gate import ApprovalGate, classify
from .audit import ApprovalAudit, AttackLogManager, resolve_path
from .prompt_injection import Detector, scan_text
__all__ = ["ImmuneLayer"]

logger = logging.getLogger("ire_agi.security.immune")

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "immune_config.json"


class ImmuneLayer:
    """免疫层：扫描器 + 批准门 + 审计 + S_c 联动（挂接到 V8 主链路）。"""

    def __init__(self, cognitive: Any, config_path: str | Path | None = None) -> None:
        self.cognitive = cognitive
        self.config: dict[str, Any] = {}
        self.load_config(config_path or DEFAULT_CONFIG_PATH)

        cfg = self.config
        # 审计器
        self.attack_log = AttackLogManager(
            path=cfg.get("log_paths", {}).get("attack_log", "immune/attack_log.json"))
        self.audit = ApprovalAudit(
            path=cfg.get("log_paths", {}).get("approval_audit", "immune/approval_audit.log"))

        # 检测器（permit_set / strict_sources 来自配置）
        inj_cfg = cfg.get("injection", {})
        self.detector = Detector(
            allow_prefixes=inj_cfg.get("allow_prefixes") or [],
            strict_sources=inj_cfg.get("strict_sources")
            or ["external_content", "tool_result"],
        )

        # 批准门
        # [PURGE-20261106] 不再传入任何允许清单文件：无限期放行通道已彻底拆除，
        # ApprovalGate 也不再接受该参数（传了会直接 TypeError，防静默复发）。
        self.gate = ApprovalGate(
            audit=self.audit,
            low_auto_allow=bool(cfg.get("low_auto_allow", True)),
            strict_mode_threshold=float(cfg.get("strict_mode_threshold", 0.75)),
            # P2 改造（2026-09-19）：批准门全开开关（免疫层直通），未配置时等价 False
            bypass=bool(cfg.get("approval_gate_bypass", False)),
        )
        # 方案 A：状态+趋势驱动（免疫层 strict 语义，见 S_c_v3_upgrade_design §3.5/§4-6）
        self.strict_by_state = bool(cfg.get("strict_by_state", True))

        self.enable_injection_scan = bool(cfg.get("enable_injection_scan", True))
        self.enable_approval_gate = bool(cfg.get("enable_approval_gate", True))
        # P2 改造（2026-09-19）：批准门全开总开关。True 时 preflight_tool 直接放行，
        # 任何工具 / 任何风险等级都不弹人工审批窗（含 _ire_admin_review 自评路径）；
        # 未配置时等价 False，行为与改造前完全一致，可一键回滚。
        # 仅关闭「人工审批」环节，risk_guard 红线拦截与 emergency_brake 急停不受影响。
        self.approval_gate_bypass = bool(cfg.get("approval_gate_bypass", False))
        # [OPT_APPROVAL_GATE] 统一『全开』开关语义：brake_bypass 是独立的急停全开开关，
        # 只控制行为级急停（emergency_brake 弹窗自动放行），不改变批准门行为；
        # approval_gate_bypass 只关 ApprovalGate（人工审批），不关急停/红线。
        # 两开关互相独立，状态面板明示『bypass 只关 ApprovalGate、不关急停/红线』。
        self.brake_bypass = bool(cfg.get("brake_bypass", False))
        # [OPT_APPROVAL_GATE] 弹窗超时降级：true 时仅对沙箱路径自动放行（与 brake 同配置联动）
        self.timeout_auto_allow_sandbox = bool(cfg.get("timeout_auto_allow_sandbox", False))
        # 自评强制批准总开关：Agent 命中 _ire_admin_review 时即使批准门关闭也弹窗/deny
        self.enable_admin_review = bool(cfg.get("enable_admin_review", True))

        # [PURGE-20261106] 允许清单在代码层已无任何入口：既不从 config 种子注入，
        # 也不存在 ApprovalGate 上的清单属性/文件持久化，故此处无需任何清理动作。

        self._strict_override: Optional[bool] = None  # 测试/调试用
        # 安装工具 preflight（registry 统一执行口）
        self._install_preflight()
        logger.info("IRE-AGI 免疫层已初始化: 扫描=%s 批准门=%s strict阈值=%.2f",
                    self.enable_injection_scan, self.enable_approval_gate,
                    self.gate.strict_mode_threshold)

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------
    def load_config(self, path: str | Path) -> None:
        try:
            self.config = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.error("免疫层配置加载失败（按默认空配置继续）: %s", exc)
            self.config = {}

    # ------------------------------------------------------------------
    # 工具 preflight 安装
    # ------------------------------------------------------------------
    def _install_preflight(self) -> None:
        registry = getattr(self.cognitive, "tools", None)
        if registry is not None and hasattr(registry, "install_preflight"):
            registry.install_preflight(self.preflight_tool)

    def preflight_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """ToolRegistry 统一执行前调用。

        返回 {"allow": bool, ...}；allow=False 时 registry 拒绝执行并记 error entry。
        """
        args = arguments or {}
        # P2 改造（2026-09-19）：批准门全开 → 直接放行，不弹任何人工审批窗
        # （优先于 enable_approval_gate / enable_admin_review 的判断）
        if getattr(self, "approval_gate_bypass", False):
            return {"allow": True, "decision": "bypass", "risk": "none",
                    "basis": "approval_gate_bypass"}
        # 自评命中（_ire_admin_review）→ 即使批准门关闭也强制走管理员审批
        admin_review = bool(args.get("_ire_admin_review"))
        action = {"tool": tool_name, "arguments": args}
        if not self.enable_approval_gate:
            if self.enable_admin_review:
                clz = classify(action)
                # 极危静态指纹（格式化/分区/系统关键路径删除等）不依赖自评标记，强制人工审批
                if admin_review or clz.get("risk") == "critical":
                    return self.gate.request_approval(
                        action, clz["risk"], strict_mode=self.is_strict_mode())
            return {"allow": True, "decision": "disabled", "risk": "low"}
        clz = classify(action)
        risk = clz["risk"]
        strict = self.is_strict_mode()
        return self.gate.request_approval(action, risk, strict_mode=strict)

    # ------------------------------------------------------------------
    # S_c 联动（3.0：方案 A —— 状态+趋势驱动）
    # ------------------------------------------------------------------
    def _read_sc(self) -> Optional[float]:
        """读取当前 S_c（0~1 归一化平滑值）。读取失败返回 None 并按非严格处理。"""
        try:
            v = getattr(self.cognitive.entropy, "value", None)
            return float(v) if v is not None else None
        except Exception:  # noqa: BLE001
            return None

    def _read_state(self) -> Optional[str]:
        """读取当前熵状态（ZEN/STABLE/AGITATED/CRITICAL）。"""
        try:
            v = getattr(self.cognitive.entropy, "state", None)
            return str(v) if v else None
        except Exception:  # noqa: BLE001
            return None

    def _read_trend(self) -> Optional[str]:
        """读取最近趋势（up/down/flat）。"""
        try:
            hist = getattr(self.cognitive.entropy, "get_history", None)
            if hist is None:
                return None
            recs = hist(1)
            return str(recs[0].get("trend")) if recs and recs[0].get("trend") else None
        except Exception:  # noqa: BLE001
            return None

    def _read_high_entropy_streak(self) -> int:
        """读取连续高熵计数（AGITATED/CRITICAL 连续轮数）。"""
        try:
            return int(getattr(self.cognitive.entropy, "high_entropy_streak", 0) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _strict_source(self) -> str:
        """当前 strict 命中的判定来源（state|trend|override|value|none）。"""
        if self._strict_override is not None:
            return "override"
        state = self._read_state()
        if state in ("AGITATED", "CRITICAL"):
            return "state"
        if self.strict_by_state:
            trend = self._read_trend()
            if trend == "up" and self._read_high_entropy_streak() >= 2:
                return "trend"
        sc = self._read_sc()
        if sc is None:
            return "none"
        threshold = float(self.config.get("strict_mode_threshold", 0.75))
        # 兼容旧配置：若仍为 2.0 时代 1.5 这类超归一化尺度值，自动回落 0.75（防死逻辑复现）
        if threshold > 1.0:
            threshold = 0.75
        if sc > threshold:
            return "value"
        return "none"

    def is_strict_mode(self) -> bool:
        """方案 A：S_c 状态+趋势驱动 → 严格模式（所有工具调用均需批准）。

        判定优先级：override > state∈{AGITATED,CRITICAL} > (trend==up 且
        high_entropy_streak≥2) > [strict_by_state=False 时] sc > 数值阈值。
        """
        if self._strict_override is not None:
            return self._strict_override
        state = self._read_state()
        if state in ("AGITATED", "CRITICAL"):
            return True
        if self.strict_by_state:
            trend = self._read_trend()
            if trend == "up" and self._read_high_entropy_streak() >= 2:
                return True
            # 状态+趋势驱动时不再使用数值阈值（修复 2.0 阈值 1.5 死逻辑）
            return False
        sc = self._read_sc()
        if sc is None:
            logger.warning("S_c 读取失败，按非严格模式处理")
            return False
        threshold = float(self.config.get("strict_mode_threshold", 0.75))
        if threshold > 1.0:
            threshold = 0.75
        return sc > threshold

    def set_strict_override(self, value: Optional[bool]) -> None:
        """测试/调试用：强制指定严格模式（None 恢复实时读取）。"""
        self._strict_override = value

    # ------------------------------------------------------------------
    # 输入安检（推理前）
    # ------------------------------------------------------------------
    def scan_user_input(self, text: str) -> dict[str, Any]:
        """对用户输入安检。命中则写 attack_log 并返回 flagged 结果（调用方拦截）。"""
        if not self.enable_injection_scan:
            return {"flagged": False, "disabled": True}
        res = scan_text(text, source="user_input", detector=self.detector)
        if res.get("flagged"):
            self._log_attack(res)
        return res

    def scan_tool_feedback(self, text: str) -> dict[str, Any]:
        """对工具返回内容/外部内容安检（严格来源，命中即拦）。"""
        if not self.enable_injection_scan:
            return {"flagged": False, "disabled": True}
        res = scan_text(text, source="tool_result", detector=self.detector)
        if res.get("flagged"):
            self._log_attack(res)
        return res

    def _log_attack(self, res: dict[str, Any]) -> None:
        try:
            self.attack_log.append({
                "source": res.get("source", "user_input"),
                "pattern": res.get("family") or ";".join(res.get("patterns") or []),
                "pattern_family": res.get("family", ""),
                "action": "blocked",
                "text_excerpt": res.get("excerpt", "")[:200],
                "risk_level": res.get("risk_level", 3),
            })
        except Exception as exc:  # noqa: BLE001
            logger.error("攻击日志写入失败: %s", exc)

    # ------------------------------------------------------------------
    # 批准决策外部接口（GUI / 调用方注入 approver）
    # ------------------------------------------------------------------
    def set_approver(self, fn: Optional[Callable[[dict[str, Any], str], str]]) -> None:
        """注册交互 approver（GUI 弹窗 / CLI）。fn(action, risk) -> decision str。"""
        self.gate.set_approver(fn)

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    def get_status(self) -> dict[str, Any]:
        cfg = self.config
        threshold = float(cfg.get("strict_mode_threshold", 0.75))
        if threshold > 1.0:
            threshold = 0.75
        return {
            "enabled": self.enable_injection_scan or self.enable_approval_gate,
            "injection_scan": self.enable_injection_scan,
            "approval_gate": self.enable_approval_gate,
            # [OPT_APPROVAL_GATE] 统一全开开关语义（状态面板明示用）
            "approval_gate_bypass": self.approval_gate_bypass,
            "brake_bypass": self.brake_bypass,
            "timeout_auto_allow_sandbox": self.timeout_auto_allow_sandbox,
            "bypass_note": ("approval_gate_bypass 只关 ApprovalGate（人工审批），"
                            "不关行为级急停与 risk_guard 红线；brake_bypass 才控制急停放行"),
            "strict_mode": self.is_strict_mode(),
            "strict_mode_threshold": threshold,
            "strict_by_state": self.strict_by_state,
            "strict_source": self._strict_source(),
            "entropy_state": self._read_state(),
            "entropy_trend": self._read_trend(),
            "high_entropy_streak": self._read_high_entropy_streak(),
            "low_auto_allow": bool(cfg.get("low_auto_allow", True)),
            "current_sc": self._read_sc(),
            "attack_log": str(self.attack_log.path),
            "approval_audit": str(self.audit.path),
            "detector_version": "immune-1.0.0",
        }
