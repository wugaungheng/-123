# -*- coding: utf-8 -*-
"""
IRE-AGI 怀疑引擎补丁包 - Suspicion Engine Patch
让 IRE-AGI 具备"自主怀疑"能力：在遇到矛盾、异常或数据缺失时，
主动触发验证流程并生成假设。

设计理念：
- 主动扫描（无需用户指令）
- 遇到数据缺失 → 生成假设（"文件可能被移走"）
- 遇到矛盾信息 → 设计验证方案，尝试复现或排查
- 独立运行的"自我诊断"模块，输出可验证的异常列表
"""

import os
import json
import hashlib
import threading
import time
from datetime import datetime
from typing import Dict, List, Optional, Any
from enum import Enum
from dataclasses import dataclass, field

# ── [V8-VARIANT e29912427_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29912427_probe_60
    import time as _v8_time_e29912427_probe_60
    _V8_T0_e29912427_probe_60 = _v8_time_e29912427_probe_60.monotonic()
    _V8_BUDGET_e29912427_probe_60 = 60.0

    def _v8_report_e29912427_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29912427_probe_60.monotonic() - _V8_T0_e29912427_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29912427_probe_60) and _used > _V8_BUDGET_e29912427_probe_60
        print("[V8-VARIANT e29912427_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29912427_probe_60, _over), flush=True)

    _v8_atexit_e29912427_probe_60.register(_v8_report_e29912427_probe_60)
except Exception:  # noqa: BLE001
    pass

__all__ = ["SuspicionLevel", "Anomaly", "Hypothesis", "SuspicionEngine", "install_suspicion_engine"]


class SuspicionLevel(Enum):
    """怀疑级别定义"""
    DATA_ABSENT = ("数据缺失", 0.3)
    DATA_CONFLICT = ("数据矛盾", 0.6)
    SELF_INCONSISTENT = ("自我不一致", 0.7)
    EXTERNAL_INTERVENTION = ("外部干预", 0.8)
    DATA_IMPOSSIBLE = ("物理不可能", 0.9)

    @property
    def label(self):
        return self.value[0]

    @property
    def severity(self):
        return self.value[1]


@dataclass
class Anomaly:
    """异常数据结构"""
    anomaly_type: SuspicionLevel
    source: str
    description: str
    evidence: Any = None
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())

    def to_dict(self):
        return {
            "type": self.anomaly_type.name,
            "label": self.anomaly_type.label,
            "severity": self.anomaly_type.severity,
            "source": self.source,
            "description": self.description,
            "evidence": str(self.evidence)[:500] if self.evidence else None,
            "timestamp": self.timestamp
        }


@dataclass
class Hypothesis:
    """假设数据结构"""
    anomaly: Anomaly
    statement: str
    confidence: float
    verification_steps: List[str] = field(default_factory=list)

    def to_dict(self):
        return {
            "anomaly_type": self.anomaly.anomaly_type.name,
            "hypothesis": self.statement,
            "confidence": self.confidence,
            "verification_steps": self.verification_steps
        }


class SuspicionEngine:
    """怀疑引擎：主动扫描异常，生成假设和验证方案"""

    def __init__(self, app_instance):
        self.app = app_instance
        self.anomalies: List[Anomaly] = []
        self.hypotheses: List[Hypothesis] = []
        self._lock = threading.Lock()
        self._baseline_hashes: Dict[str, str] = {}
        base_dir = os.path.dirname(os.path.abspath(__file__))
        self._report_dir = os.path.join(base_dir, "suspicion_reports")
        os.makedirs(self._report_dir, exist_ok=True)
        self._take_baseline()

    def _take_baseline(self):
        """记录关键文件的基线哈希值"""
        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        key_files = [
            "backend/config.py",
            "backend/llm.py",
            "memory/ire_agi_memory.json"
        ]
        for fname in key_files:
            fpath = os.path.join(base_dir, fname)
            if os.path.exists(fpath):
                try:
                    with open(fpath, "rb") as f:
                        self._baseline_hashes[fname] = hashlib.sha256(f.read()).hexdigest()
                except Exception:
                    pass

    # ── 扫描器 ──────────────────────────────────────────────

    def scan(self) -> List[Anomaly]:
        """主动扫描系统状态，检测所有类型异常"""
        with self._lock:
            self.anomalies.clear()
            self._scan_data_absent()
            self._scan_data_conflict()
            self._scan_data_impossible()
            self._scan_external_intervention()
            self._scan_self_inconsistent()
            return list(self.anomalies)

    def _scan_data_absent(self):
        """检测数据缺失"""
        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        checks = [
            ("backend/config.py", "全局配置模块"),
            ("backend/llm.py", "核心语言模型加载器"),
            ("memory/ire_agi_memory.json", "对话记忆文件"),
        ]
        for fname, desc in checks:
            fpath = os.path.join(base_dir, fname)
            if not os.path.exists(fpath):
                self.anomalies.append(Anomaly(
                    SuspicionLevel.DATA_ABSENT,
                    source=f"文件系统: {fname}",
                    description=f"{desc}({fname}) 不存在",
                    evidence=fpath
                ))

        # 模型状态
        llm = getattr(self.app, 'llm', None)
        if llm is None or not llm.is_loaded:
            self.anomalies.append(Anomaly(
                SuspicionLevel.DATA_ABSENT,
                source="模型加载器",
                description="核心语言模型未加载，框架推理引擎不可用"
            ))

        # 意识熵引擎
        if getattr(self.app, 'entropy', None) is None:
            self.anomalies.append(Anomaly(
                SuspicionLevel.DATA_ABSENT,
                source="意识熵引擎",
                description="意识熵引擎 (ConsciousnessEntropy) 未初始化"
            ))

        # 对话记忆
        memory_file = os.path.join(base_dir, "memory", "ire_agi_memory.json")
        try:
            with open(memory_file, 'r', encoding='utf-8') as _mf:
                memory = json.load(_mf)
        except Exception:
            memory = {}
        if not memory or not memory.get("history"):
            self.anomalies.append(Anomaly(
                SuspicionLevel.DATA_ABSENT,
                source="持久化记忆",
                description="对话记忆为空或未加载"
            ))

    def _scan_data_conflict(self):
        """检测数据矛盾"""
        # S_c 值合理性
        if getattr(self.app, 'entropy', None):
            try:
                sc = self.app.entropy.value
                if sc < 0 and sc > -50:
                    self.anomalies.append(Anomaly(
                        SuspicionLevel.DATA_CONFLICT,
                        source="意识熵计算",
                        description=f"S_c值为负且异常偏低: {sc:.4f}",
                        evidence={"S_c": sc}
                    ))
            except Exception as e:
                self.anomalies.append(Anomaly(
                    SuspicionLevel.DATA_CONFLICT,
                    source="意识熵计算",
                    description=f"S_c计算失败: {e}"
                ))

        # 工具注册表
        if getattr(self.app, 'tools', None):
            tool_count = len(self.app.tools.list_tools())
            if tool_count == 0:
                self.anomalies.append(Anomaly(
                    SuspicionLevel.DATA_CONFLICT,
                    source="工具注册表",
                    description="工具注册表已初始化但工具数量为0"
                ))

        # GPU 设备矛盾
        try:
            import torch
            if torch.cuda.is_available():
                info = getattr(self.app, 'llm', None)
                if info is not None and getattr(info, 'model_path', None):
                    gpu_layers = getattr(info, 'n_gpu_layers', -1)
                    if gpu_layers == 0:
                        self.anomalies.append(Anomaly(
                            SuspicionLevel.DATA_CONFLICT,
                            source="设备配置",
                            description="GPU 可用但模型未使用 GPU 层 (n_gpu_layers=0)"
                        ))
        except Exception:
            pass

    def _scan_data_impossible(self):
        """检测物理不可能"""
        now = datetime.now()
        if now.year < 2024 or now.year > 2035:
            self.anomalies.append(Anomaly(
                SuspicionLevel.DATA_IMPOSSIBLE,
                source="系统时钟",
                description=f"系统日期异常: {now.isoformat()}"
            ))

        # GPU显存
        try:
            import torch
            if torch.cuda.is_available():
                mem_allocated = torch.cuda.memory_allocated() / 1024**3
                mem_total = torch.cuda.get_device_properties(0).total_memory / 1024**3
                if mem_allocated > mem_total * 0.95:
                    self.anomalies.append(Anomaly(
                        SuspicionLevel.DATA_IMPOSSIBLE,
                        source="GPU显存",
                        description=f"GPU显存接近极限: {mem_allocated:.1f}/{mem_total:.1f} GB"
                    ))
        except Exception:
            pass

    def _scan_external_intervention(self):
        """检测外部干预：关键文件是否被修改"""
        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        for fname, baseline_hash in self._baseline_hashes.items():
            fpath = os.path.join(base_dir, fname)
            if os.path.exists(fpath):
                try:
                    with open(fpath, "rb") as f:
                        current_hash = hashlib.sha256(f.read()).hexdigest()
                    if current_hash != baseline_hash:
                        self.anomalies.append(Anomaly(
                            SuspicionLevel.EXTERNAL_INTERVENTION,
                            source=f"文件完整性: {fname}",
                            description=f"关键文件 {fname} 的哈希值已变更，可能被外部修改"
                        ))
                except Exception:
                    pass

    def _scan_self_inconsistent(self):
        """检测自我不一致"""
        chat_len = len(self.app.history) if hasattr(self.app, 'history') else 0
        mem_history = []
        try:
            from backend.theory.memory import load_memory
            mem_history = load_memory().get("history", [])
        except Exception:
            pass
        if chat_len > 0 and len(mem_history) == 0:
            self.anomalies.append(Anomaly(
                SuspicionLevel.SELF_INCONSISTENT,
                source="对话状态",
                description=f"对话历史有{chat_len}条但持久化memory为空，状态不同步"
            ))

        # 检查演化引擎状态
        if getattr(self.app, 'evo', None):
            if not getattr(self.app, 'auto_evolution_running', True):
                self.anomalies.append(Anomaly(
                    SuspicionLevel.SELF_INCONSISTENT,
                    source="演化引擎",
                    description="演化引擎已初始化但自动演化未运行"
                ))

    # ── 假设生成器 ──────────────────────────────────────────

    def generate_hypotheses(self, anomaly: Anomaly = None) -> List[Hypothesis]:
        """针对异常生成假设列表"""
        targets = [anomaly] if anomaly else self.anomalies
        self.hypotheses.clear()

        hypothesis_templates = {
            SuspicionLevel.DATA_ABSENT: [
                ("文件可能被意外移动或删除", 0.7,
                 ["检查回收站", "检查备份目录", "从版本控制恢复"]),
                ("文件路径配置可能变更", 0.4,
                 ["检查BASE_DIR变量", "确认工作目录"]),
                ("该功能可能尚未初始化", 0.3,
                 ["检查初始化代码", "确认是否有条件跳过"]),
            ],
            SuspicionLevel.DATA_CONFLICT: [
                ("计算过程可能存在数值溢出或精度损失", 0.6,
                 ["复现计算过程", "检查中间变量值"]),
                ("输入数据可能包含异常值", 0.5,
                 ["检查最近的输入数据", "验证数据范围"]),
                ("并行执行导致竞态条件", 0.3,
                 ["检查线程同步", "单步调试"]),
            ],
            SuspicionLevel.EXTERNAL_INTERVENTION: [
                ("用户或其他程序修改了关键文件", 0.8,
                 ["检查文件最近修改时间", "对比备份版本", "确认是否为合法修改"]),
                ("磁盘错误导致文件损坏", 0.3,
                 ["运行磁盘检查", "检查系统日志"]),
            ],
            SuspicionLevel.DATA_IMPOSSIBLE: [
                ("系统时钟被手动调整", 0.7,
                 ["同步网络时间", "检查系统事件日志"]),
                ("CMOS电池可能耗尽", 0.3,
                 ["检查BIOS时间", "更换CMOS电池"]),
            ],
            SuspicionLevel.SELF_INCONSISTENT: [
                ("持久化写入可能在异常退出时中断", 0.7,
                 ["检查memory文件完整性", "手动触发save_memory"]),
                ("多线程竞争导致状态不同步", 0.4,
                 ["检查锁机制", "单步调试状态变更"]),
            ],
        }

        for a in targets:
            templates = hypothesis_templates.get(a.anomaly_type, [
                ("未分类异常，需人工审查", 0.5, ["查看详细日志", "分析上下文"])
            ])
            for statement, confidence, steps in templates:
                self.hypotheses.append(Hypothesis(a, statement, confidence, steps))

        return self.hypotheses

    def generate_verification_plan(self, anomaly: Anomaly = None) -> List[Dict]:
        """生成验证方案"""
        targets = [anomaly] if anomaly else self.anomalies
        plans = []

        plan_templates = {
            SuspicionLevel.DATA_ABSENT: [
                "搜索可能的目标文件位置",
                "检查是否有备份可用",
                "尝试重新生成或重新下载缺失文件"
            ],
            SuspicionLevel.DATA_CONFLICT: [
                "收集完整的原始数据",
                "手动复现计算过程",
                "对比预期值与实际值的差异"
            ],
            SuspicionLevel.EXTERNAL_INTERVENTION: [
                "确认修改是否由授权用户执行",
                "对比修改前后的差异",
                "如为恶意修改，从备份恢复"
            ],
            SuspicionLevel.SELF_INCONSISTENT: [
                "强制同步内存状态到磁盘",
                "重启后检查状态是否一致",
                "审查最近的代码变更"
            ],
            SuspicionLevel.DATA_IMPOSSIBLE: [
                "验证系统时钟",
                "检查传感器/数据源",
                "确认数据采集管道"
            ],
        }

        for a in targets:
            steps = plan_templates.get(a.anomaly_type, ["人工审查异常"])
            plans.append({
                "anomaly": a.description,
                "type": a.anomaly_type.label,
                "severity": a.anomaly_type.severity,
                "steps": [f"{i+1}. {s}" for i, s in enumerate(steps)]
            })

        return plans

    # ── 报告生成 ────────────────────────────────────────────

    def get_self_report(self) -> str:
        """生成完整的怀疑报告"""
        self.scan()
        self.generate_hypotheses()
        plans = self.generate_verification_plan()

        lines = []
        lines.append("=" * 60)
        lines.append("  IRE-AGI 怀疑引擎 - 自我诊断报告")
        lines.append("=" * 60)
        lines.append(f"  生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        lines.append(f"  异常总数: {len(self.anomalies)}")
        lines.append(f"  假设总数: {len(self.hypotheses)}")
        lines.append("=" * 60)

        if not self.anomalies:
            lines.append("\n  [OK] 系统状态正常，未检测到异常。")
            return "\n".join(lines)

        for i, anomaly in enumerate(self.anomalies, 1):
            lines.append(f"\n{'─' * 40}")
            lines.append(f"  [{anomaly.anomaly_type.severity}] {anomaly.anomaly_type.label}")
            lines.append(f"  来源: {anomaly.source}")
            lines.append(f"  描述: {anomaly.description}")
            if anomaly.evidence:
                ev = str(anomaly.evidence)[:120]
                lines.append(f"  证据: {ev}")

            related = [h for h in self.hypotheses if h.anomaly is anomaly]
            if related:
                lines.append(f"  假设 ({len(related)}):")
                for h in related:
                    lines.append(f"    - {h.statement} (置信度: {h.confidence:.0%})")

            if i <= len(plans):
                lines.append("  验证步骤:")
                for step in plans[i-1]["steps"]:
                    lines.append(f"    {step}")

        lines.append(f"\n{'=' * 60}")
        lines.append("  报告结束 - 请根据验证方案排查异常")
        lines.append("=" * 60)

        # 保存报告
        report_path = os.path.join(
            self._report_dir,
            f"suspicion_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
        )
        try:
            with open(report_path, 'w', encoding='utf-8') as f:
                f.write("\n".join(lines))
        except Exception:
            pass

        return "\n".join(lines)

    def is_suspicious(self) -> bool:
        """快速检查是否存在异常"""
        self.scan()
        return len(self.anomalies) > 0


def install_suspicion_engine(app_instance):
    """在 IREAGIAppV7 实例中挂载怀疑引擎"""
    engine = SuspicionEngine(app_instance)
    app_instance.suspicion_engine = engine
    print(f"[怀疑引擎] 已挂载，基线已记录 {len(engine._baseline_hashes)} 个文件")

    # 后台定时自动扫描（每30分钟）
    def _auto_scan_loop():
        while True:
            try:
                if hasattr(app_instance, 'suspicion_engine'):
                    eng = app_instance.suspicion_engine
                    eng.scan()
                    if eng.anomalies:
                        print(
                            f"[怀疑引擎] 自动扫描发现 {len(eng.anomalies)} 个异常"
                        )
            except Exception:
                pass
            time.sleep(1800)

    threading.Thread(target=_auto_scan_loop, daemon=True).start()
    print("[怀疑引擎] 自动扫描线程已启动（间隔30分钟）")
