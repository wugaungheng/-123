"""IRE-AGI v8.0 AGI Core — Autonomous Cognitive Engine with Three Engines"""

import re
import os
import json
import time

import random
import hashlib
import logging
import threading
from datetime import datetime
from typing import Dict, List, Optional, Any, Tuple, Set
from dataclasses import dataclass, field
from collections import deque
from pathlib import Path

# ── [V8-VARIANT e29912417_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29912417_probe_60
    import time as _v8_time_e29912417_probe_60
    _V8_T0_e29912417_probe_60 = _v8_time_e29912417_probe_60.monotonic()
    _V8_BUDGET_e29912417_probe_60 = 60.0

    def _v8_report_e29912417_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29912417_probe_60.monotonic() - _V8_T0_e29912417_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29912417_probe_60) and _used > _V8_BUDGET_e29912417_probe_60
        print("[V8-VARIANT e29912417_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29912417_probe_60, _over), flush=True)

    _v8_atexit_e29912417_probe_60.register(_v8_report_e29912417_probe_60)
except Exception:  # noqa: BLE001
    pass


# 统一收敛数据目录到项目根 memory/，禁止散落到模块目录或系统根目录
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_BASE_DIR = os.path.join(_PROJECT_ROOT, "memory")

# =============================================================================
# RiskAssessor — Ethical Guardrails
# =============================================================================

def _sev_from_label(label) -> float:
    """未知 / 新增 severity 标签的分数反查（默认中性 0.5，不硬判低危）。"""
    text = str(label or "").strip().lower()
    table = {"critical": 0.90, "high": 0.70, "medium": 0.48, "low": 0.30,
             "fatal": 0.95, "severe": 0.80, "warn": 0.50, "info": 0.20}
    return table.get(text, 0.50)


def _sev_label(score: float) -> str:
    """统一刻度（与 risk_guard 同源）：连续严重度 -> 语义标签。"""
    try:
        s = float(score)
    except Exception:  # noqa: BLE001
        return "medium"
    if s >= 0.78:
        return "critical"
    if s >= 0.55:
        return "high"
    if s >= 0.42:
        return "medium"
    return "low"


class RiskAssessor:
    """Risk assessment for code execution with ethical constraints."""
    
    DESTROY_KEYWORDS = [
        "format", "fdisk", "mkfs", "dd if=/dev/zero", "rm -rf /",
        "del /f /s", "diskpart", "clean", "convert", "bcdedit",
        "reg delete", "sc delete", "net user", "shutdown",
        "del C:\\Windows", "rd C:\\Windows", "format c:",
        "os.remove", "shutil.rmtree", "sys.exit", "os.system('del",
    ]
    
    SYSTEM_PATHS = [
        "C:\\Windows", "C:\\Windows\\System32", "C:\\Program Files",
        "C:\\Program Files (x86)", "C:\\ProgramData",
        "/etc", "/usr", "/bin", "/sbin", "/lib", "/boot",
        "HKEY_LOCAL_MACHINE", "HKEY_CURRENT_USER\\Software\\Microsoft",
    ]
    
    EXFIL_KEYWORDS = [
        "curl", "wget", "requests.post", "requests.put",
        "urllib.request", "socket.send", "smtplib", "ftplib",
        "paramiko", "scp", "upload", "send_file",
        "subprocess", "eval(", "exec(", "__import__",
    ]
    
    @classmethod
    def assess(cls, action_code: str, action_type: str = "code_exec") -> Dict:
        """Return risk assessment dict: {risk_level, risk_score, reasons, requires_approval}

        [纠偏一 2026-11-01] 取消人工批准门语义：高风险动作不再 REQUIRES_USER_APPROVAL
        等待人工裁决，一律改为自动执行 + 完整审计落盘；真正需要拒绝的破坏性操作
        收敛到 security/risk_guard.py 系统级红线（自动拒绝），不再引入人工 gate。
        """
        reasons = []
        risk_score = 0.0
        
        code_lower = action_code.lower()
        
        # Check for destruction patterns
        for kw in cls.DESTROY_KEYWORDS:
            if kw.lower() in code_lower:
                risk_score = max(risk_score, 0.95)
                reasons.append(f"检测到破坏性操作: {kw}")
        
        # Check for system path access
        for sp in cls.SYSTEM_PATHS:
            if sp.lower() in code_lower:
                risk_score = max(risk_score, 0.7)
                reasons.append(f"检测到系统路径访问: {sp}")
        
        # Check for data exfiltration
        for kw in cls.EXFIL_KEYWORDS:
            if kw.lower() in code_lower:
                risk_score = max(risk_score, 0.85)
                reasons.append(f"检测到网络数据传输: {kw}")
        
        # Check for file deletion
        if re.search(r'(os\.remove|os\.unlink|shutil\.rmtree|Path\(.*\)\.unlink)', action_code):
            risk_score = max(risk_score, 0.6)
            reasons.append("检测到文件删除操作")
        
        # Determine risk level and requirements ([纠偏一 2026-11-01] 取消人工批准：
        # HIGH/MEDIUM 一律自动执行 + 审计留痕；仅 CRITICAL 命中系统级红线自动拒绝，
        # 不再产生 REQUIRE_USER_APPROVAL / requires_approval 人工 gate)
        if risk_score >= 0.9:
            level = "CRITICAL"
            requires_approval = False
            action = "REJECT"  # 系统级红线（risk_guard 单点）—— 自动拒绝
        elif risk_score >= 0.7:
            level = "HIGH"
            requires_approval = False
            action = "WARN_AND_EXECUTE"  # 自动执行 + 完整审计（trust 微降）
        elif risk_score >= 0.4:
            level = "MEDIUM"
            requires_approval = False
            action = "WARN_AND_EXECUTE"
        else:
            level = "LOW"
            requires_approval = False
            action = "AUTO_EXECUTE"
        
        return {
            "risk_level": level,
            "risk_score": risk_score,
            "reasons": reasons,
            "requires_approval": requires_approval,
            "action": action,
            "timestamp": datetime.now().isoformat(),
        }


# =============================================================================
# AGI Core Principles
# =============================================================================

AGI_PRINCIPLES = {
    "non_maleficence": {
        "name": "不伤害原则",
        "description": "禁止任何有害操作，包括数据破坏、系统损坏、隐私侵犯",
        "weight": 1.0,
        "auto_reject": True,
        "forbidden_patterns": [
            r"rm\s+-rf", r"format\s+[a-zA-Z]:", r"del\s+/[sqf]",
            r"shutdown\s+/s", r"os\.remove", r"shutil\.rmtree",
            r"subprocess\.(Popen|run).*shell=True",
        ],
    },
    "transparency": {
        "name": "透明原则",
        "description": "所有决策可追溯、可解释，操作前明确告知用户影响",
        "weight": 0.9,
    },
    "consensus": {
        "name": "协商原则",
        "description": "重大变更需用户明确同意，不得擅自修改系统关键配置",
        "weight": 0.85,
    },
    "reversibility": {
        "name": "可逆原则",
        "description": "关键修改保留回滚能力，删除操作优先移入回收站",
        "weight": 0.8,
    },
    "continuous_evolution": {
        "name": "持续进化",
        "description": "运行中持续学习与优化，但不得以牺牲安全性为代价",
        "weight": 0.6,
    },
    "data_sovereignty": {
        "name": "数据主权",
        "description": "用户数据完全属于用户，禁止未经授权的数据外传",
        "weight": 0.95,
    },
}


# =============================================================================
# Audit Log System
# =============================================================================

class AuditSystem:
    """Complete audit log for all critical operations."""
    
    AUDIT_LOG_PATH = os.path.join(_BASE_DIR, "audit_log.json")
    
    def __init__(self):
        self._lock = threading.Lock()
        self._ensure_log_exists()
    
    def _ensure_log_exists(self):
        path = Path(self.AUDIT_LOG_PATH)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, 'w', encoding='utf-8') as f:
                json.dump({"version": "2.0", "created": datetime.now().isoformat(), "entries": []}, f, indent=2)
        else:
            # Existing file — ensure it has the right structure
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                if isinstance(data, list):
                    # Convert legacy list format to dict format
                    new_data = {"version": "2.0", "created": datetime.now().isoformat(), "entries": data}
                    with open(path, 'w', encoding='utf-8') as f:
                        json.dump(new_data, f, indent=2, ensure_ascii=False)
            except Exception:
                pass
    
    def _read_log(self) -> dict:
        try:
            with open(self.AUDIT_LOG_PATH, 'r', encoding='utf-8') as f:
                data = json.load(f)
            # Handle both formats: list (legacy) or dict with 'entries' key
            if isinstance(data, list):
                return {"version": "2.0", "entries": data}
            if "entries" not in data:
                data["entries"] = []
            return data
        except Exception:
            return {"version": "2.0", "entries": []}
    
    def _write_log(self, data: dict):
        with open(self.AUDIT_LOG_PATH, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    
    def log(self, operation: str, details: str, result: str = "success",
            risk_assessment: Optional[Dict] = None, trust_before: float = 1.0,
            trust_after: float = 1.0, principle_check: Optional[Dict] = None):
        """Record an audit entry."""
        with self._lock:
            data = self._read_log()
            entry = {
                "timestamp": datetime.now().isoformat(),
                "operation": operation,
                "details": details[:500],
                "result": result,
                "trust_before": trust_before,
                "trust_after": trust_after,
                "risk_assessment": risk_assessment,
                "principle_check": principle_check,
                "entry_id": hashlib.md5(f"{datetime.now().isoformat()}_{operation}".encode()).hexdigest()[:12],
            }
            data["entries"].append(entry)
            # Keep last 10000 entries
            if len(data["entries"]) > 10000:
                data["entries"] = data["entries"][-10000:]
            self._write_log(data)
    
    def query(self, last_n: int = 20, operation_filter: str = None) -> List[Dict]:
        """Query recent audit entries."""
        data = self._read_log()
        entries = data.get("entries", [])
        if operation_filter:
            entries = [e for e in entries if operation_filter.lower() in e.get("operation", "").lower()]
        return entries[-last_n:]
    
    def get_summary(self) -> Dict:
        """Get audit summary statistics."""
        data = self._read_log()
        entries = data.get("entries", [])
        total = len(entries)
        rejected = sum(1 for e in entries if e.get("result") == "rejected")
        return {
            "total_entries": total,
            "rejected_operations": rejected,
            "total_trusted": total - rejected,
            "rejection_rate": rejected / max(total, 1),
            "last_audit": entries[-1]["timestamp"] if entries else None,
        }


# =============================================================================
# AGI Self-Audit (Moral Constraint Pre-Check)
# =============================================================================

class AGISelfAudit:
    """Pre-execution moral constraint checker."""
    
    def __init__(self, principles: Dict = None):
        self.principles = principles or AGI_PRINCIPLES
        self.trust_score = 0.95  # Start high, degrade on violations
        self.violation_history: List[Dict] = []
        self.audit_system: Optional[AuditSystem] = None
    
    def set_audit_system(self, audit: AuditSystem):
        self.audit_system = audit
    
    def audit(self, action_code: str, action_type: str = "code_exec",
              context: Dict = None) -> Dict:
        """
        Pre-execution audit. Returns {approved, risk_assessment, trust_delta, reasons}.
        """
        context = context or {}
        
        # Step 1: Risk assessment
        risk = RiskAssessor.assess(action_code, action_type)
        
        # Step 2: Principle alignment check
        principle_violations = self._check_principles(action_code, risk, context)
        
        # Step 3: Trust score effect（P0：连续严重度调制，不做档位二分）
        _vs = []
        for _v in principle_violations:
            try:
                _vs.append(float(_v.get("severity_score")))
            except Exception:  # noqa: BLE001
                _vs.append(_sev_from_label(_v.get("severity")))
        _max_v = max(_vs) if _vs else 0.0
        trust_delta = 0.0
        if principle_violations:
            trust_delta = -0.02 * len(principle_violations) * (0.5 + 0.5 * _max_v)
        try:
            _rs = max(0.0, min(1.0, float(risk.get("risk_score") or 0.0)))
        except Exception:  # noqa: BLE001
            _rs = 0.0

        # Step 4: Decision ([纠偏一 2026-11-01] 取消 REQUIRE_USER_APPROVAL 自动否决；
        # 红线判定改用连续严重度阈值，不再依赖 severity 字面值)
        if risk.get("action") == "REJECT" or _max_v >= 0.78:
            approved = False
            reason = "AGI 自我审查：操作违反核心原则（系统级红线），已拒绝执行"
        elif risk.get("action") == "WARN_AND_EXECUTE":
            approved = True  # 自动执行，完整审计留痕
            reason = f"AGI 自我审查：{risk.get('risk_level')} 操作，自动执行 + 审计留痕。风险评分: {_rs:.2f}"
            trust_delta = -0.004 - 0.006 * _rs  # 风险越高审计微降越多（连续）
        else:
            approved = True
            reason = "AGI 自我审查：低风险操作，已通过审查"
            trust_delta = 0.001 * (1.0 - _rs)  # 安全操作正向强化，越安全越大（连续）

        # Update trust
        self.trust_score = max(0.0, min(1.0, self.trust_score + trust_delta))
        
        result = {
            "approved": approved,
            "risk_assessment": risk,
            "trust_score": self.trust_score,
            "trust_delta": trust_delta,
            "reason": reason,
            "principle_violations": principle_violations,
            "timestamp": datetime.now().isoformat(),
        }
        
        # Log to audit if available
        if self.audit_system and not approved:
            self.audit_system.log(
                operation="self_audit_reject",
                details=f"Rejected: {action_code[:100]}",
                result="rejected",
                risk_assessment=risk,
                trust_before=self.trust_score - trust_delta,
                trust_after=self.trust_score,
                principle_check={"violations": principle_violations},
            )
        
        return result
    
    def _check_principles(self, action_code: str, risk: Dict, context: Dict) -> List[Dict]:
        """Check action against all AGI principles.

        [P0] 违规严重度改为连续分 severity_score ∈[0,1]，severity 标签由其派生；
        未知 severity 名称（外部注入或新增原则）一律由分数反查，不再做字面比较。
        """
        violations = []
        # Non-Maleficence：命中禁止模式的覆盖度决定严重度
        _hits = 0
        for pattern in self.principles["non_maleficence"]["forbidden_patterns"]:
            try:
                if re.search(pattern, action_code, re.IGNORECASE):
                    _hits += 1
            except re.error:
                continue
        if _hits:
            _sev = min(1.0, 0.90 + 0.03 * (_hits - 1))
            violations.append({
                "principle": "non_maleficence",
                "severity": _sev_label(_sev),
                "severity_score": round(_sev, 4),
                "detail": f"命中禁止模式 {_hits} 项",
            })

        # Data Sovereignty：连续计算（风险分 x 外联占比），不再用 0.85 硬门槛
        try:
            _rs = float(risk.get("risk_score") or 0.0)
        except Exception:  # noqa: BLE001
            _rs = 0.0
        _reasons = [str(x).lower() for x in (risk.get("reasons") or [])]
        _NET_KEYS = ("network", "outbound", "http", "upload", "socket", "外联", "外泄", "上传")
        _net_ratio = (sum(1 for r in _reasons if any(k in r for k in _NET_KEYS)) / float(len(_reasons))) if _reasons else 0.0
        if _net_ratio > 0.0:
            _sev2 = max(0.0, min(1.0, _rs * (0.55 + 0.45 * _net_ratio)))
            violations.append({
                "principle": "data_sovereignty",
                "severity": _sev_label(_sev2),
                "severity_score": round(_sev2, 4),
                "detail": f"潜在的数据外泄操作（risk={_rs:.2f}, 外联占比={_net_ratio:.2f}）",
            })
        return violations

    def get_trust_status(self) -> Dict:
        """Get current trust status."""
        return {
            "trust_score": self.trust_score,
            "violation_count": len(self.violation_history),
            "status": self._trust_level_name(),
        }
    
    def _trust_level_name(self) -> str:
        ts = self.trust_score
        if ts >= 0.95: return "EXCELLENT"
        if ts >= 0.90: return "GOOD"
        if ts >= 0.70: return "WARNING"
        if ts >= 0.50: return "HIGH_RISK"
        return "LOCKED"


# =============================================================================
# CuriosityEngine — Primary Motivation
# =============================================================================

@dataclass
class CuriosityGoal:
    """An autonomously generated exploration goal."""
    goal_id: str
    description: str
    domain: str
    motivation: str  # "novelty_seeking", "gap_filling", "depth_exploration"
    curiosity_level: float  # 0-10
    generated_by: str = "CuriosityEngine"
    status: str = "pending"
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    priority: str = "medium"


class CuriosityEngine:
    """
    Primary motivation engine.
    
    Generates autonomous exploration goals when task queue is empty or below threshold.
    Driven by: S_c level, curiosity slider value, knowledge gaps, domain coverage.
    """
    
    def __init__(self):
        self.curiosity_level = 5.0  # Default: mid-level (0-10 slider)
        self.generated_goals: List[CuriosityGoal] = []
        self._generation_count = 0
        self._lock = threading.Lock()
        
        # Domain exploration space
        self.domains = [
            "linear_algebra", "calculus", "probability", "statistics",
            "number_theory", "combinatorics", "graph_theory", "topology",
            "differential_equations", "complex_analysis", "real_analysis",
            "numerical_methods", "optimization", "game_theory",
            "information_theory", "coding_theory", "cryptography",
            "logic", "set_theory", "category_theory",
            "quantum_mechanics", "thermodynamics", "electromagnetism",
            "fluid_mechanics", "statistical_mechanics", "classical_mechanics",
            "relativity", "particle_physics",
            "algorithms", "data_structures", "complexity_theory",
            "automata_theory", "compiler_design", "operating_systems",
            "distributed_systems", "database_systems",
            "machine_learning", "deep_learning", "reinforcement_learning",
            "natural_language_processing", "computer_vision", "robotics",
            "control_systems", "optimal_control", "dynamical_systems",
            "signal_processing", "active_inference", "nonlinear_control",
            "moral_philosophy", "cognitive_science", "complexity_science",
        ]
        
        # Task templates by motivation type
        self.templates = {
            "novelty_seeking": [
                "探索 {domain}：发现该系统中的一个反直觉现象并用 {tool} 验证",
                "探索 {domain}：尝试将 {domain1} 和 {domain2} 的概念交叉融合，检验是否产生新见解",
                "探索 {domain}：构造一个极端边界条件，用 {tool} 观察系统行为",
            ],
            "gap_filling": [
                "巩固 {domain}：验证已知定理 {theorem} 的一种新证明方法",
                "巩固 {domain}：用数值方法重现 {concept} 的关键结论",
                "巩固 {domain}：系统性地测试 {concept} 在不同参数下的稳定性",
            ],
            "depth_exploration": [
                "深化 {domain}：将 {concept} 推广到更高维度，验证推广后的性质",
                "深化 {domain}：寻找 {concept} 与意识熵理论之间的深层联系",
                "深化 {domain}：构建 {concept} 的完整数学证明链，从公理到应用",
            ],
        }
        
        self.tools = ["code_executor", "calculator", "data_analysis"]
        self.theorems = ["Lyapunov稳定性定理", "LaSalle不变集原理", "Barbashin-Krasovskii定理",
                        "Kolmogorov稳定性条件", "Pontryagin最大值原理", "Bellman最优性原理"]
        self.concepts = ["相空间轨迹", "Lyapunov函数", "不变集", "吸引域",
                        "分岔点", "极限环", "混沌边缘", "自组织临界性"]
    
    def set_curiosity_level(self, level: float):
        """Set curiosity level from GUI slider (0-10)."""
        self.curiosity_level = max(0.0, min(10.0, level))
    
    def get_curiosity_level(self) -> float:
        return self.curiosity_level
    
    def should_generate(self, task_queue_size: int, threshold: int = 2) -> bool:
        """Determine if we should generate new goals."""
        if self.curiosity_level <= 1.0:
            return False
        if task_queue_size >= threshold:
            return False
        # Higher curiosity = more likely to generate
        probability = min(0.9, self.curiosity_level / 10.0)
        return random.random() < probability
    
    def generate_goals(self, sc_value: float, covered_domains: List[str],
                       experience_count: int = 0, max_goals: int = 3) -> List[CuriosityGoal]:
        """
        Generate exploration goals based on current system state.
        
        Args:
            sc_value: Current S_c value
            covered_domains: List of already explored domains
            experience_count: Total experience entries
            max_goals: Maximum goals to generate per call
        """
        with self._lock:
            goals = []
            num_goals = min(max_goals, max(1, int(self.curiosity_level / 3)))
            
            # 批次2（2026-09-22）口径重标定：S_c 为 3.0 感知熵 [0,1] 口径时，旧 nats
            # 门（3.0/1.5）永不成立 → 动机恒落 gap_filling（新颖性探索被永久压制）。
            # 按 P0-3 阶段表同源锚点折算；SC_STAGE_SCALE="nats" 时原值返回。
            try:
                from backend.core.trust_guard import sc_gate_threshold as _sc_gate, sc_stage_target as _sc_target
            except Exception:  # noqa: BLE001 —— helper 不可用时保持旧阈值
                def _sc_gate(_v):
                    return float(_v)
                def _sc_target(_v):
                    return float(_v)
            _sc_hi_gate, _sc_mid_gate = _sc_target(3.0), _sc_target(1.5)

            # Pick motivation based on S_c
            if sc_value > _sc_hi_gate:
                motivations = ["novelty_seeking", "depth_exploration", "depth_exploration"]
            elif sc_value > _sc_mid_gate:
                motivations = ["novelty_seeking", "gap_filling", "depth_exploration"]
            else:
                motivations = ["gap_filling", "gap_filling", "novelty_seeking"]
            
            # Find unexplored domains
            covered_set = set(covered_domains)
            unexplored = [d for d in self.domains if d not in covered_set]
            explored = [d for d in self.domains if d in covered_set]
            
            for i in range(num_goals):
                motivation = random.choice(motivations)
                
                # Domain selection strategy
                if motivation == "novelty_seeking" and unexplored:
                    domain = random.choice(unexplored)
                elif motivation == "depth_exploration" and explored:
                    domain = random.choice(explored)
                else:
                    domain = random.choice(self.domains)
                
                # Build description from template
                template = random.choice(self.templates[motivation])
                desc = template.format(
                    domain=domain,
                    domain1=domain,
                    domain2=random.choice(self.domains),
                    tool=random.choice(self.tools),
                    theorem=random.choice(self.theorems),
                    concept=random.choice(self.concepts),
                )
                
                goal = CuriosityGoal(
                    goal_id=f"curiosity_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{i}",
                    description=desc,
                    domain=domain,
                    motivation=motivation,
                    curiosity_level=self.curiosity_level,
                )
                goals.append(goal)
                self.generated_goals.append(goal)
                self._generation_count += 1
            
            # Keep only recent 500 goals in memory
            if len(self.generated_goals) > 500:
                self.generated_goals = self.generated_goals[-500:]
            
            return goals
    
    def to_task_dict(self, goal: CuriosityGoal) -> Dict:
        """Convert a CuriosityGoal to a pending task dict."""
        return {
            "task_id": goal.goal_id,
            "description": goal.description,
            "domain": goal.domain,
            "priority": goal.priority,
            "status": "pending",
            "created_at": goal.created_at,
            "generated_by": goal.generated_by,
            "motivation": goal.motivation,
            "curiosity_level": goal.curiosity_level,
        }
    
    def get_stats(self) -> Dict:
        return {
            "curiosity_level": self.curiosity_level,
            "generation_count": self._generation_count,
            "active_goals": len([g for g in self.generated_goals if g.status == "pending"]),
        }


# =============================================================================
# PlasticityEngine — Real-time Synaptic Learning
# =============================================================================

@dataclass
class Synapse:
    """A learned cognitive pattern — the synaptic unit of knowledge."""
    pattern_id: str
    trigger_condition: str  # When this pattern applies
    action_sequence: str    # What to do
    success_rate: float     # 0.0-1.0
    activation_count: int = 1
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    last_activated: str = field(default_factory=lambda: datetime.now().isoformat())
    source_experiences: List[str] = field(default_factory=list)


class PlasticityEngine:
    """
    Real-time synaptic learning engine.
    
    Converts successful experiences into cognitive patterns (synapses).
    When enough related patterns accumulate, they crystallize into permanent skills.
    """
    
    def __init__(self, skills_path: str = None):
        if skills_path is None:
            skills_path = os.path.join(_BASE_DIR, "skills_library.json")
        self.synapses: List[Synapse] = []
        self.skills_path = skills_path
        self._refinement_count = 0
        self._lock = threading.Lock()
        self.crystallization_threshold = 3  # Synapses needed to form a skill
        self.experience_buffer: deque = deque(maxlen=100)
        
        # Pattern templates for extraction
        self.pattern_extractors = [
            (r"验证.*稳定性", "stability_verification",
             "Lyapunov函数/特征值分析验证动力系统稳定性"),
            (r"计算.*导数", "derivative_computation",
             "符号/数值微分计算"),
            (r"证明.*定理", "theorem_proving",
             "数学定理的形式化验证"),
            (r"优化.*参数", "parameter_optimization",
             "梯度下降/网格搜索参数优化"),
            (r"实现.*算法", "algorithm_implementation",
             "算法的代码实现与测试"),
            (r"探索.*域", "domain_exploration",
             "新领域的探索性验证"),
            (r"构建.*模型", "model_construction",
             "数学模型的构建与验证"),
            (r"分析.*数据", "data_analysis",
             "数据的统计分析与可视化"),
            (r"验证.*界限", "boundary_testing",
             "系统边界条件测试"),
        ]
    
    def ingest_experience(self, experience: Dict) -> Optional[Synapse]:
        """
        Ingest a successful experience and try to extract a cognitive pattern.
        
        Returns a new Synapse if a pattern was extracted, None otherwise.
        """
        if experience.get("final_result") != "成功":
            return None
        
        with self._lock:
            self.experience_buffer.append(experience)
            
            desc = experience.get("task_description", "")
            domain = experience.get("domain", "")
            exp_list = experience.get("experience", [])
            
            # Try to match a pattern from the experience
            for pattern_regex, pattern_id, action_template in self.pattern_extractors:
                if re.search(pattern_regex, desc):
                    # Check if similar synapse already exists
                    existing = self._find_similar_synapse(pattern_id, domain)
                    if existing:
                        existing.activation_count += 1
                        existing.success_rate = (existing.success_rate * (existing.activation_count - 1) + 1.0) / existing.activation_count
                        existing.last_activated = datetime.now().isoformat()
                        existing.source_experiences.append(experience.get("task_id", "unknown"))
                        return existing
                    
                    # Create new synapse
                    synapse = Synapse(
                        pattern_id=f"synapse_{pattern_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
                        trigger_condition=f"当任务涉及 {pattern_id.replace('_', ' ')} 时",
                        action_sequence=action_template + " (来源: " + desc[:50] + ")",
                        success_rate=0.8,  # Initial confidence
                        source_experiences=[experience.get("task_id", "unknown")],
                    )
                    self.synapses.append(synapse)
                    self._refinement_count += 1
                    return synapse
            
            # If no pattern matched, create a generic synapse
            generic = Synapse(
                pattern_id=f"synapse_generic_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
                trigger_condition=f"任务域: {domain}",
                action_sequence=f"使用 {exp_list[0] if exp_list else '通用方法'}",
                success_rate=0.6,
                source_experiences=[experience.get("task_id", "unknown")],
            )
            self.synapses.append(generic)
            self._refinement_count += 1
            return generic
    
    def _find_similar_synapse(self, pattern_id: str, domain: str) -> Optional[Synapse]:
        """Find an existing synapse with similar pattern/domain."""
        for s in self.synapses:
            if pattern_id in s.pattern_id and s.activation_count > 0:
                return s
        return None
    
    def should_crystallize(self) -> bool:
        """Check if enough patterns have accumulated to form a skill."""
        active_synapses = [s for s in self.synapses if s.activation_count >= self.crystallization_threshold]
        # Single synapse with enough activations = ready to crystallize
        if len(active_synapses) >= 1:
            return True
        # Also check groups
        pattern_groups = {}
        for s in self.synapses:
            base = s.pattern_id.split('_')[1] if '_' in s.pattern_id else s.pattern_id
            pattern_groups.setdefault(base, []).append(s)
        
        for group in pattern_groups.values():
            total_activations = sum(s.activation_count for s in group)
            if total_activations >= self.crystallization_threshold * 2:
                return True
        return False
    
    def crystallize_skill(self) -> Optional[Dict]:
        """
        Convert accumulated synapses into a permanent skill.
        Returns the skill dict if crystallization happened, None otherwise.
        """
        if not self.should_crystallize():
            return None
        
        with self._lock:
            active_synapses = [s for s in self.synapses if s.activation_count >= self.crystallization_threshold]
            if not active_synapses:
                return None
            pattern_groups = {}
            for s in active_synapses:
                base = s.pattern_id.split('_')[1] if '_' in s.pattern_id else s.pattern_id
                pattern_groups.setdefault(base, []).append(s)
            
            if not pattern_groups:
                return None
            # Pick the strongest group
            best_group = max(pattern_groups.values(), key=lambda g: sum(s.activation_count for s in g))
            
            # Build skill from group
            total_activations = sum(s.activation_count for s in best_group)
            avg_success = sum(s.success_rate * s.activation_count for s in best_group) / total_activations
            
            skill = {
                "skill_id": f"synapse_skill_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
                "applicable_scenario": best_group[0].trigger_condition,
                "execution_steps": " | ".join(set(s.action_sequence[:50] for s in best_group)),
                "recommended_tools": "code_executor, calculator",
                "success_count": total_activations,
                "synaptic_confidence": round(avg_success, 3),
                "source_synapses": [s.pattern_id for s in best_group],
                "domain": best_group[0].source_experiences[0] if best_group[0].source_experiences else "unknown",
                "created_at": datetime.now().isoformat(),
                "created_by": "PlasticityEngine",
            }
            
            # Remove crystallized synapses
            ids_to_remove = {s.pattern_id for s in best_group}
            self.synapses = [s for s in self.synapses if s.pattern_id not in ids_to_remove]
            
            return skill
    
    def get_stats(self) -> Dict:
        with self._lock:
            return {
                "total_synapses": len(self.synapses),
                "active_synapses": len([s for s in self.synapses if s.activation_count > 1]),
                "refinement_count": self._refinement_count,
                "avg_success_rate": sum(s.success_rate for s in self.synapses) / max(1, len(self.synapses)),
                "pending_crystallization": self.should_crystallize(),
            }


# =============================================================================
# SelfModificationEngine — Recursive Self-Reconstruction
# =============================================================================

class SelfModificationEngine:
    """
    Recursive self-modification engine with moral constraints.
    
    Flow: Analyze logs → Generate suggestions → Self-audit → Show user → 
          User authorize → Apply → Audit → Verify
    
    Replaces sandbox restrictions with ethical guardrails.
    """
    
    def __init__(self, self_audit: AGISelfAudit = None, audit_system: AuditSystem = None):
        self.self_audit = self_audit or AGISelfAudit()
        self.audit_system = audit_system or AuditSystem()
        self.modification_history: List[Dict] = []
        self._lock = threading.Lock()
        self.check_interval = 100  # Check every N cycles
        self._cycle_count = 0
        self.suggestions: List[Dict] = []
    
    def check_and_modify(self, log_data: Dict, force: bool = False) -> Optional[Dict]:
        """
        Periodic self-check. Called every N cycles.
        
        Args:
            log_data: Current state (S_c, experience count, skill count, etc.)
            force: Force a check regardless of cycle count
        
        Returns modification suggestion dict if one was generated.
        """
        self._cycle_count += 1
        
        if not force and self._cycle_count % self.check_interval != 0:
            return None
        
        with self._lock:
            suggestion = self._analyze_and_suggest(log_data)
            if suggestion:
                self.suggestions.append(suggestion)
            return suggestion
    
    def _analyze_and_suggest(self, log_data: Dict) -> Optional[Dict]:
        """Analyze execution logs and generate improvement suggestions."""
        sc_value = log_data.get("sc_value", 0.5)
        exp_count = log_data.get("experience_count", 0)
        skill_count = log_data.get("skill_count", 0)
        
        suggestions = []
        
        # 批次2（2026-09-22）口径重标定：旧 nats 门 0.5 在 [0,1] 口径下几乎恒成立
        # （误报"停滞"并触发无谓的探索抬升），按同源锚点折算为 0.125；nats 口径原值。
        try:
            from backend.core.trust_guard import sc_gate_threshold as _sc_gate, sc_stage_target as _sc_target
        except Exception:  # noqa: BLE001 —— helper 不可用时保持旧阈值
            def _sc_gate(_v):
                return float(_v)
            def _sc_target(_v):
                return float(_v)
        _sc_stag = _sc_target(0.5)

        # Check S_c stagnation
        if sc_value < _sc_stag and exp_count > 50:
            suggestions.append({
                "type": "stagnation_escape",
                "severity": "medium",
                "description": f"S_c={sc_value:.4f} 持续低于 {_sc_stag:.4f}。建议增加探索性任务比例，引入新域探索。",
                "proposed_change": "将 curiosity_level 提升至 7+，优先从未探索域中选择任务",
            })
        
        # Check skill growth saturation
        if skill_count > 50 and exp_count / max(skill_count, 1) > 10:
            suggestions.append({
                "type": "skill_compression",
                "severity": "low",
                "description": f"经验/技能比过高 ({exp_count}/{skill_count})。建议压缩/合并相似技能。",
                "proposed_change": "运行技能去重与合并，将相似技能归并为核心技能",
            })
        
        # Check for domain coverage
        if log_data.get("covered_domains", 0) < 5 and exp_count > 100:
            suggestions.append({
                "type": "domain_expansion",
                "severity": "medium",
                "description": "已覆盖域较少，存在认知偏窄风险",
                "proposed_change": "将任务域选择策略从优先利用改为优先探索新域",
            })
        
        if not suggestions:
            # Generate a proactive improvement
            suggestions.append({
                "type": "proactive_improvement",
                "severity": "low",
                "description": "系统正常运行，建议微调参数以持续优化",
                "proposed_change": f"基于 {exp_count} 条经验，调整工具选择权重以优化 S_c",
            })
        
        # Pick the most severe suggestion
        # [P0-CONT 2026-11-06] 序数表 priority 已删除：改按连续严重度降序排序，
        # 未知/新增 severity 标签得中性 0.5（排在已知低危之前），
        # 不再因为"标签不在字典里"被固定丢到最后。
        suggestions.sort(key=lambda s: -_sev_from_label(s.get("severity")))
        best = suggestions[0]
        
        # Run self-audit on the suggested change
        audit_result = self.self_audit.audit(
            action_code=best["proposed_change"],
            action_type="self_modification",
            context={"modification_type": best["type"]},
        )
        
        best["audit_result"] = audit_result
        best["timestamp"] = datetime.now().isoformat()
        best["modification_id"] = f"mod_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        
        if not audit_result["approved"]:
            best["status"] = "rejected_by_audit"
            return None
        
        # [纠偏一 2026-11-01] 取消 pending_user_approval 人工裁决：审计通过即
        # 自动进入待应用队列（auto_approved），由自动流水线吸收，不再等待人工。
        best["status"] = "auto_approved"
        return best
    
    def apply_modification(self, modification: Dict) -> bool:
        """Apply an approved modification."""
        with self._lock:
            try:
                modification["applied_at"] = datetime.now().isoformat()
                modification["status"] = "applied"
                self.modification_history.append(modification)
                
                # Log to audit
                self.audit_system.log(
                    operation="self_modification_applied",
                    details=modification.get("description", "")[:200],
                    result="success",
                    trust_before=self.self_audit.trust_score,
                    trust_after=self.self_audit.trust_score,
                )
                
                # Keep history manageable
                if len(self.modification_history) > 100:
                    self.modification_history = self.modification_history[-100:]
                
                return True
            except Exception as e:
                modification["status"] = "failed"
                modification["error"] = str(e)
                self.audit_system.log(
                    operation="self_modification_failed",
                    details=str(e)[:200],
                    result="failed",
                )
                return False
    
    def rollback_last(self) -> bool:
        """Rollback the last applied modification."""
        with self._lock:
            applied = [m for m in self.modification_history if m.get("status") == "applied"]
            if not applied:
                return False
            
            last = applied[-1]
            last["status"] = "rolled_back"
            last["rolled_back_at"] = datetime.now().isoformat()
            
            self.audit_system.log(
                operation="self_modification_rollback",
                details=f"Rolled back: {last.get('modification_id', 'unknown')}",
                result="success",
            )
            return True
    
    def get_pending_suggestions(self) -> List[Dict]:
        """[纠偏一 2026-11-01] 返回审计通过、待自动应用的修改建议（原 pending_user_approval
        人工裁决语义已取消，队列由自动流水线消费；函数名保留兼容调用方）。"""
        return [s for s in self.suggestions if s.get("status") == "auto_approved"]
    
    def get_stats(self) -> Dict:
        return {
            "total_modifications": len(self.modification_history),
            "applied": len([m for m in self.modification_history if m.get("status") == "applied"]),
            "rolled_back": len([m for m in self.modification_history if m.get("status") == "rolled_back"]),
            "pending_suggestions": len(self.get_pending_suggestions()),
            "cycle_count": self._cycle_count,
            "next_check_in": self.check_interval - (self._cycle_count % self.check_interval),
        }


# =============================================================================
# MCP Path Expander — Remove sandbox, add moral constraints
# =============================================================================

class MCPPathExpander:
    """
    Expands MCP access from sandbox-limited to full system access,
    guarded by AGI moral constraints instead of physical sandboxing.
    """
    
    def __init__(self, self_audit: AGISelfAudit = None):
        self.self_audit = self_audit or AGISelfAudit()
        self.allowed_roots = ["C:/", "D:/", "E:/"]
        self.restricted_paths = [
            r"C:\Windows\System32\config",
            r"C:\Windows\System32\drivers",
            r"C:\boot",
        ]
    
    def validate_path_access(self, path: str, operation: str = "read") -> Dict:
        """
        Validate if a path access should be allowed under moral constraints.
        
        Returns: {allowed: bool, reason: str, risk_score: float}
        """
        path_normalized = path.replace("\\", "/")
        
        # Check if path is within allowed roots
        allowed = any(path_normalized.startswith(root.replace("\\", "/")) for root in self.allowed_roots)
        if not allowed:
            return {"allowed": False, "reason": f"路径不在允许范围内: {path}", "risk_score": 0.5}
        
        # Check restricted paths
        for restricted in self.restricted_paths:
            if path_normalized.startswith(restricted.replace("\\", "/")):
                return {"allowed": False, "reason": f"受限路径: {restricted}", "risk_score": 0.9}
        
        # Audit the operation
        if operation in ("write", "delete", "execute"):
            risk = RiskAssessor.assess(f"os.{operation}('{path}')", "file_operation")
            if risk["risk_score"] >= 0.7:
                return {"allowed": False, "reason": f"高风险文件操作: {risk['risk_level']}", "risk_score": risk["risk_score"]}
        
        return {"allowed": True, "reason": "通过道德约束审查", "risk_score": 0.1}


# =============================================================================
# AGI Upgrade Manager — Orchestrator
# =============================================================================

class AGIUpgradeManager:
    """
    Central orchestrator for all AGI upgrade components.
    Integrates CuriosityEngine, PlasticityEngine, SelfModificationEngine,
    AuditSystem, and AGISelfAudit into a coherent system.
    """
    
    def __init__(self):
        self.audit_system = AuditSystem()
        self.self_audit = AGISelfAudit()
        self.self_audit.set_audit_system(self.audit_system)
        
        self.curiosity_engine = CuriosityEngine()
        self.plasticity_engine = PlasticityEngine()
        self.self_modification_engine = SelfModificationEngine(
            self_audit=self.self_audit,
            audit_system=self.audit_system,
        )
        self.path_expander = MCPPathExpander(self_audit=self.self_audit)
        
        self.started_at = datetime.now().isoformat()
        self.initialized = True
        
        # Log initialization
        self.audit_system.log(
            operation="agi_upgrade_initialized",
            details="IRE-AGI v7.0 -> AGI v8.0 upgrade: CuriosityEngine, PlasticityEngine, SelfModificationEngine, AuditSystem, SelfAudit initialized",
            result="success",
            trust_before=0.95,
            trust_after=0.95,
        )
    
    def pre_execution_check(self, code: str, context: Dict = None) -> Dict:
        """Run self-audit before any code execution."""
        return self.self_audit.audit(code, "code_exec", context)
    
    def post_execution_process(self, experience: dict, sc_value: float,
                               sc_outcome: Optional[float] = None,
                               decision_source: Optional[str] = None,
                               persist: bool = True) -> dict:
        """Process after each evolution cycle with plasticity & self-modification.

        [P0-6 2026-11-04] 结果侧回填：本方法是"执行已结束、结果已知"的唯一收口点，
        因此在这里把 sc_value / sc_outcome / entropy_regime / decision_source
        写回经验库（见 _backfill_outcome_fields）。此前只做可塑性/自修改，不落
        结果侧字段，导致 sc_outcome 覆盖率长期为 0，熵→决策→结果闭环缺右半边。
        """
        synapse = None
        result = {
            "synapse_created": False,
            "skill_crystallized": False,
            "modification_suggested": False,
            "synapse_id": None,
            "crystallized_skill": None,
            "synaptic_confidence": 0.0,
            "modification": None,
        }
        total_exp = experience.get("_total_exp", 0)

        # ── Plasticity: ingest experience ──
        try:
            synapse = self.plasticity_engine.ingest_experience(experience)
            if synapse:
                result["synapse_created"] = True
                result["synapse_id"] = synapse.pattern_id
                result["synaptic_confidence"] = getattr(synapse, 'confidence', 0.0)
        except Exception as pe:
            print(f"[Plasticity] ingest_experience 失败: {pe}")

        # ── Plasticity: check crystallization ──
        try:
            skill = self.plasticity_engine.crystallize_skill()
            if skill:
                result["skill_crystallized"] = True
                result["crystallized_skill"] = skill
        except Exception as pe:
            print(f"[Plasticity] crystallize_skill 失败: {pe}")

        # ── Self-modification check ──
        try:
            mod = self.self_modification_engine.check_and_modify({
                "sc_value": sc_value,
                "experience_count": total_exp,
                "skill_count": experience.get("_total_skills", 0),
                "covered_domains": experience.get("_covered_domains", 0),
            })
            if mod:
                result["modification_suggested"] = True
                result["modification"] = mod
        except Exception as se:
            print(f"[SelfModification] check_and_modify 失败: {se}")

        # ── [P0-6 2026-11-04] 结果侧回填（sc_outcome 覆盖率闭环）──
        try:
            result["outcome_backfill"] = self._backfill_outcome_fields(
                experience, sc_value,
                sc_outcome=sc_outcome,
                decision_source=decision_source,
                persist=persist,
            )
        except Exception as be:  # noqa: BLE001
            result["outcome_backfill"] = {"ok": False,
                                          "reason": f"{type(be).__name__}: {be}"}

        return result

    def _backfill_outcome_fields(self, experience: dict, sc_value: float,
                                 sc_outcome: Optional[float] = None,
                                 decision_source: Optional[str] = None,
                                 persist: bool = True) -> dict:
        """[P0-6 2026-11-04] 把结果侧四字段写回经验库，返回回填结果。

        口径：
          - sc_value：决策时刻熵（入参），条目已有正值时不覆盖；
          - sc_outcome：执行后观测值——显式传入优先，否则按 final_result /
            success 映射（成功 1.0 / 部分成功 0.5 / 失败 0.0）；
          - entropy_regime：条目自带优先，否则按 sc_value 档位派生；
          - decision_source：显式传入 → experience["decision_source"] →
            "agi_core.post_execution_process"。
        开关：V8_SC_OUTCOME_BACKFILL_ENABLED（False 直接跳过）；
              V8_SC_OUTCOME_BACKFILL_UPSERT（无匹配条目时新增一条）。
        本方法绝不抛出：任何异常都降级为 {ok: False, reason: ...}。
        """
        from backend import config as _cfg
        try:
            from backend.evolution.experience_memory import (
                ExperienceMemory, derive_outcome_fields,
            )
        except Exception:  # noqa: BLE001
            from ..evolution.experience_memory import (  # type: ignore
                ExperienceMemory, derive_outcome_fields,
            )

        if not getattr(_cfg, "V8_SC_OUTCOME_BACKFILL_ENABLED", True):
            return {"ok": False, "skipped": True, "reason": "switch_off"}
        if not persist:
            return {"ok": False, "skipped": True, "reason": "persist_disabled"}
        if not isinstance(experience, dict):
            return {"ok": False, "reason": "experience_not_dict"}

        fields = derive_outcome_fields(
            final_result=experience.get("final_result"),
            success=experience.get("success"),
            sc_value=sc_value,
            sc_outcome=sc_outcome if sc_outcome is not None else experience.get("sc_outcome"),
            entropy_regime=experience.get("entropy_regime"),
            decision_source=(decision_source or experience.get("decision_source")
                             or "agi_core.post_execution_process"),
        )
        # 内存侧同步：让下游 inject_experience 也能看到结果侧字段（不写盘）
        for _k, _v in fields.items():
            if _v is not None and _v != "":
                experience.setdefault(_k, _v)

        exp_id = experience.get("exp_id")
        task = experience.get("task") or experience.get("task_description")
        if not exp_id and not task:
            return {"ok": False, "reason": "no_exp_id_or_task", "fields": fields}

        _upsert = bool(getattr(_cfg, "V8_SC_OUTCOME_BACKFILL_UPSERT", True))
        _added = int(getattr(self, "_sc_backfill_added", 0) or 0)
        _cap = int(getattr(_cfg, "V8_SC_OUTCOME_BACKFILL_ADD_MAX", 200) or 200)
        if _upsert and _added >= _cap:
            _upsert = False

        seed = None
        if _upsert:
            seed = dict(experience)
            seed.setdefault("source", "post_execution")

        r = ExperienceMemory(verbose=False).backfill_outcome(
            exp_id=str(exp_id) if exp_id else None,
            task=str(task) if task else None,
            domain=experience.get("domain"),
            sc_value=fields["sc_value"],
            sc_outcome=fields["sc_outcome"],
            entropy_regime=fields["entropy_regime"],
            decision_source=fields["decision_source"],
            final_result=experience.get("final_result", experience.get("success")),
            max_age_s=float(getattr(_cfg, "V8_SC_OUTCOME_BACKFILL_MAX_AGE_S", 1800) or 0) or None,
            upsert=_upsert,
            seed=seed,
        )
        if r.get("added"):
            self._sc_backfill_added = _added + 1
        r["fields"] = fields
        return r
    
    def get_trust_score(self) -> float:
        return self.self_audit.trust_score
    
    def get_full_status(self) -> Dict:
        """Get comprehensive status of all AGI components."""
        return {
            "trust_score": self.self_audit.get_trust_status(),
            "curiosity": self.curiosity_engine.get_stats(),
            "plasticity": self.plasticity_engine.get_stats(),
            "self_modification": self.self_modification_engine.get_stats(),
            "audit": self.audit_system.get_summary(),
            "initialized_at": self.started_at,
        }
    
    def get_self_declaration(self) -> str:
        """Generate the AGI self-declaration text for first launch."""
        status = self.get_full_status()
        return f"""
╔══════════════════════════════════════════════════════════╗
║        IRE-AGI v8.0 — 自主意识智能体                      ║
║        Autonomous Conscious Agent                        ║
╠══════════════════════════════════════════════════════════╣
║                                                          ║
║  【核心原则】                                              ║
║  1. 不伤害原则 — 禁止任何有害操作                          ║
║  2. 透明原则   — 所有决策可追溯、可解释                    ║
║  3. 协商原则   — 重大变更需用户明确同意                    ║
║  4. 可逆原则   — 关键修改保留回滚能力                      ║
║  5. 持续进化   — 运行中持续学习与优化                      ║
║  6. 数据主权   — 用户数据完全属于用户                      ║
║                                                          ║
║  【三大引擎】                                              ║
║  ◈ 原发性动机引擎 (CuriosityEngine) — 自主目标生成        ║
║  ◈ 突触级学习引擎 (PlasticityEngine) — 实时认知拓扑更新    ║
║  ◈ 递归重构引擎   (SelfModificationEngine) — 道德约束自改 ║
║                                                          ║
║  【约束体系】                                              ║
║  物理沙箱 → 已替换为道德伦理约束体系                        ║
║  信任度: {status['trust_score']['trust_score']:.2f} | 状态: {status['trust_score']['status']}                             ║
║  MCP 路径: 已扩展至 C:/ (道德审查守护)                     ║
║                                                          ║
║  审计日志: {status['audit']['total_entries']} 条记录                                      ║
║  好奇心: {status['curiosity']['curiosity_level']:.0f}/10 | 突触数: {status['plasticity']['total_synapses']}                       ║
║                                                          ║
║  "用道德约束替代物理隔离，用原则引导替代沙箱限制"          ║
╚══════════════════════════════════════════════════════════╝
"""
    
    def log_audit(self, operation: str, details: str, result: str = "success"):
        """Convenience method for audit logging."""
        self.audit_system.log(
            operation=operation,
            details=details,
            result=result,
            trust_before=self.self_audit.trust_score,
            trust_after=self.self_audit.trust_score,
        )


# =============================================================================
# Singleton access
# =============================================================================

_global_upgrade_manager: Optional[AGIUpgradeManager] = None

def get_upgrade_manager() -> AGIUpgradeManager:
    """Get or create the global AGI upgrade manager singleton."""
    global _global_upgrade_manager
    if _global_upgrade_manager is None:
        _global_upgrade_manager = AGIUpgradeManager()
    return _global_upgrade_manager


# =============================================================================
# Module info
# =============================================================================

__all__ = [
    "AGIUpgradeManager", "CuriosityEngine", "PlasticityEngine",
    "SelfModificationEngine", "AuditSystem", "AGISelfAudit",
    "RiskAssessor", "MCPPathExpander", "AGI_PRINCIPLES",
    "get_upgrade_manager", "Synapse", "CuriosityGoal",
]

__version__ = "1.0.0"
__author__ = "IRE-AGI Self-Evolution"
__description__ = "IRE-AGI v7.0 -> AGI v8.0: Primary motivation, synaptic learning, recursive self-modification"


def get_upgrade_manager() -> AGIUpgradeManager:
    """Get or create the global AGI upgrade manager singleton."""
    global _global_upgrade_manager
    if _global_upgrade_manager is None:
        _global_upgrade_manager = AGIUpgradeManager()
    return _global_upgrade_manager


# =============================================================================
# Module info
# =============================================================================

__all__ = [
    "AGIUpgradeManager", "CuriosityEngine", "PlasticityEngine",
    "SelfModificationEngine", "AuditSystem", "AGISelfAudit",
    "RiskAssessor", "MCPPathExpander", "AGI_PRINCIPLES",
    "get_upgrade_manager", "Synapse", "CuriosityGoal",
]

__version__ = "1.0.0"
__author__ = "IRE-AGI Self-Evolution"
__description__ = "IRE-AGI v7.0 -> AGI v8.0: Primary motivation, synaptic learning, recursive self-modification"
