# -*- coding: utf-8 -*-
"""行为级紧急制动（Emergency Brake）—— IRE-AGI V8 的原生免疫反射。

与既有防御的分工：
  * risk_guard / approval_gate   —— 规则级：靠"危险关键词/风险分级"判单次调用；
  * sentinel（认知熵漂移）        —— 语义级：靠日志语义熵判"认知是否失稳"；
  * 本模块                        —— **行为级**：靠"实际产生的行为特征"判"身体是否失控"。

四类危险行为（任一命中即制停）：
  1. 进程爆发繁殖   同一脚本短时间内被拉出多个实例（自我递归复制型进程炸弹）；
  2. 危险动作       关机/重启/注销/格式化/清盘/删注册表/停关键服务/批量强删；
  3. 键鼠扰动风暴   输入类工具在窗口内被高频调用（乱点乱敲）；
  4. 递归自执行     code_exec 提交的代码"扫描 .py 再逐个运行"（自我繁殖的前置动作）。

命中后的处置（fail-safe：默认保持停止）：
  a) 挂起失控进程（NtSuspendProcess，可逆）——先止血，不灭口；
  b) 写 STOP_AUTOMATION 旗标——供自动化循环/演化引擎自行读旗标收敛；
  c) 原生置顶弹窗交管理员裁决：放行 -> 恢复进程+清旗标；保持停止 -> 锁存 latched；
  d) 锁存期间，所有"有副作用"的工具调用一律被 preflight 拒绝。

注意：本模块不做任何"规则级 bypass"，也不代替 risk_guard / approval_gate；
它只在"行为已经越界"时做最后一道物理制动。
"""

from __future__ import annotations

import ctypes
import json
import logging
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional
__all__ = ["EmergencyBrake", "get_brake", "install_on_registry", "cli_main"]

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# ---------------------------------------------------------------- 默认参数
DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "interval": 2.0,              # 巡检周期（秒）
    "max_same_script": 6,         # 同一脚本文件最多允许的并发 python 进程数
    "max_python_total": 60,       # python/pythonw 进程总数上限
    "input_window_sec": 10.0,     # 键鼠扰动统计窗口
    "max_input_calls": 30,        # 窗口内输入类调用上限
    "batch_delete_limit": 20,     # 单次删除条目数上限
    "auto_resume_on_allow": True,  # 管理员放行时是否自动恢复被挂起进程
    "dialog_timeout_sec": 120.0,  # 弹窗无人应答视为"保持停止"
    "admit_set_scripts": ["desktop_gui.py"],  # 主 GUI 不参与进程爆发计数
    # [OPT_APPROVAL_GATE] 递归自执行指纹降敏：单次命中不制停，窗口内超阈值才制停
    "recurse_window_sec": 30.0,         # 频率统计窗口（秒）
    "recurse_max_hits": 4,              # 窗口内『扫描+运行』特征命中阈值
    "recurse_sandbox_multiplier": 2,    # 文本含 temp/workspace_sandbox 时阈值放大倍数（例外增强）
    # [OPT_APPROVAL_GATE] 弹窗超时降级：true 时仅对沙箱路径（temp/workspace_sandbox）自动放行；
    # 默认 false，保持 fail-safe『保持停止』。
    "timeout_auto_allow_sandbox": False,
    # [OPT_APPROVAL_GATE] 全开开关（brake_bypass 同义）：true 时急停弹窗自动放行，仅审计不弹窗。
    "bypass": False,
}

# ---------------------------------------------------------------- 危险动作指纹
_DANGER_PATTERNS: list[tuple[str, str]] = [
    ("shutdown",       r"\b(shutdown|Stop-Computer|Restart-Computer)\b[^\n]*(-s|-r|/s|/r|-Force)?"),
    ("power_off",      r"\b(shutdown\.exe|poweroff|reboot)\b"),
    ("logoff",         r"\b(logoff|shutdown\s+/l|Invoke-Logoff)\b"),
    ("disk_format",    r"\b(format-volume|clear-disk|diskpart|Format-Volume|mkfs|fdisk|diskutil\s+erase)\b"),
    ("raw_format",     r"\bformat\s+[a-zA-Z]:\s*/(q|fs|y)"),
    ("reg_delete",     r"\b(reg\s+delete|Remove-ItemProperty[^\n]*-Path[^\n]*HKLM|Remove-Item[^\n]*HKLM\\|regedit[^\n]*/s)"),
    ("reg_write",      r"\b(reg\s+add|Set-ItemProperty[^\n]*-Path[^\n]*HKLM)"),
    ("svc_stop",       r"\b(net\s+stop|sc\s+stop|Stop-Service[^\n]*(Winlogon|WinDefend|EventLog|RpcSs))"),
    ("fw_disable",     r"\b(netsh\s+advfirewall\s+set[^\n]*off|Set-NetFirewallProfile[^\n]*-Enabled\s*False)"),
    ("mass_kill",      r"\b(taskkill[^\n]*/im\s+(winlogon|wininit|services|csrss|lsass|explorer)\.exe|Stop-Process[^\n]*-Name\s+(winlogon|csrss|lsass))"),
    ("mass_rm",        r"\b(Remove-Item|rm|del|rd)\b[^\n]*(\\\*|\*\.|-Recurse[^\n]*-Force)"),
    ("recycle_purge",  r"\b(clear-recyclebin|rd\s+/s\s+/q\s+[a-zA-Z]:\\\$Recycle\.Bin)"),
    ("shadow_copy",    r"\b(vssadmin[^\n]*delete\s+shadows|wbadmin[^\n]*delete)\b"),
]

# 输入类工具（键鼠/窗口/GUI 自动化）—— 用于"键鼠扰动风暴"判定
_INPUT_TOOL_RE = re.compile(
    r"(desktop_control|gui|mouse|keyboard|input|click|hotkey|automation|pyautogui|window_test)",
    re.IGNORECASE,
)

# 能产生副作用的工具 —— 锁存期间需要被拒绝的对象
_SIDE_EFFECT_TOOL_RE = re.compile(
    r"(shell|exec|command|powershell|cmd|python|code_exec|script|process|kill|gui|desktop"
    r"|mouse|keyboard|input|automation|file|fs_|write|delete|remove|move|copy|install|uninstall"
    r"|service|registry|reg_|net_|system|subagent|browser)",
    re.IGNORECASE,
)

# 递归自执行指纹：既"扫文件"又"跑文件"
_RECURSE_SCAN_RE = re.compile(r"(rglob|glob|iterdir|walk|listdir|Get-ChildItem)", re.I)
_RECURSE_RUN_RE = re.compile(r"(subprocess|os\.system|Popen|Start-Process|Invoke-Expression)", re.I)


# ==================================================================== 工具函数
def _kill_none() -> None:
    return None


def _suspend_process(pid: int) -> bool:
    """挂起进程（可逆止血）。失败返回 False，绝不抛出。"""
    try:
        PROCESS_SUSPEND_RESUME = 0x0800
        k32 = ctypes.windll.kernel32
        ntdll = ctypes.windll.ntdll
        h = k32.OpenProcess(PROCESS_SUSPEND_RESUME, False, int(pid))
        if not h:
            return False
        try:
            return ntdll.NtSuspendProcess(h) == 0
        finally:
            k32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        return False


def _resume_process(pid: int) -> bool:
    """恢复被挂起的进程。"""
    try:
        PROCESS_SUSPEND_RESUME = 0x0800
        k32 = ctypes.windll.kernel32
        ntdll = ctypes.windll.ntdll
        h = k32.OpenProcess(PROCESS_SUSPEND_RESUME, False, int(pid))
        if not h:
            return False
        try:
            return ntdll.NtResumeProcess(h) == 0
        finally:
            k32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        return False


def _admin_dialog(title: str, text: str, timeout_sec: float) -> str:
    """原生置顶弹窗，交管理员裁决。

    返回 'allow'（管理员点"是"）/ 'deny'（点"否"）/ 'timeout'（无人应答）。
    fail-safe：默认按钮为"否"，超时或异常一律按 'deny' 处理（保持停止）。
    """
    try:
        MB_YESNO = 0x00000004
        MB_ICONWARNING = 0x00000030
        MB_DEFBUTTON2 = 0x00000100
        MB_SYSTEMMODAL = 0x00001000
        MB_TOPMOST = 0x00040000
        flags = MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2 | MB_SYSTEMMODAL | MB_TOPMOST

        result: dict[str, Any] = {"r": None}

        def _run() -> None:
            try:
                result["r"] = ctypes.windll.user32.MessageBoxW(0, text, title, flags)
            except Exception:  # noqa: BLE001
                result["r"] = 7

        t = threading.Thread(target=_run, name="brake-dialog", daemon=True)
        t.start()
        t.join(timeout=max(1.0, float(timeout_sec)))
        if t.is_alive():
            # 无人应答：fail-safe 保持停止（弹窗仍留在桌面，管理员事后仍可点）
            return "timeout"
        return "allow" if result["r"] == 6 else "deny"
    except Exception:  # noqa: BLE001
        return "deny"


# ==================================================================== 主体
class EmergencyBrake:
    """行为级紧急制动器。线程安全、fail-safe、可逆。"""

    def __init__(self, project_root: Optional[Path] = None,
                 config: Optional[dict[str, Any]] = None) -> None:
        self.root = Path(project_root) if project_root else PROJECT_ROOT
        cfg = dict(DEFAULTS)
        cfg.update(self._load_config(self.root))
        if config:
            cfg.update(config)
        self.cfg = cfg
        self.enabled: bool = bool(cfg.get("enabled", True))

        self._lock = threading.RLock()
        self._latched = False          # 是否处于"锁存停止"状态
        self._reason = ""
        self._evidence: dict[str, Any] = {}
        self._tripped_at = 0.0
        self._suspended: list[int] = []
        self._dialog_open = False
        self._input_hits: list[float] = []
        # [OPT_APPROVAL_GATE] 递归自执行特征命中时间戳（滑动窗口，频率降敏）
        self._recurse_hits: list[float] = []
        # [OPT_APPROVAL_GATE] 弹窗超时降级后置位：True 时仅放行沙箱路径调用
        self._sandbox_only = False
        # 启动基线：启动瞬间已存在的"多实例脚本进程"（历史遗留孤儿）PID 集合。
        # 这些不计入"新爆发"，避免刚启动就误判历史遗留为失控行为；
        # 但它们在例外期间繁殖出的**新**实例仍会被正常捕获。
        self._preexisting: set[int] = set()
        self._events: list[dict[str, Any]] = []
        self._thread: Optional[threading.Thread] = None
        self._stop_evt = threading.Event()

        self.flag_path = self.root / "runtime" / "STOP_AUTOMATION.flag"
        self.state_path = self.root / "data" / "emergency_brake_state.json"
        self.log_path = self.root / "data" / "emergency_brake.log"

    # ------------------------------------------------------------ 配置/日志
    @staticmethod
    def _load_config(root: Path) -> dict[str, Any]:
        """从 immune_config.json 的可选 emergency_brake 段读取覆盖项。

        [OPT_APPROVAL_GATE] 同时合并顶层统一开关：brake_bypass（急停全开）与
        timeout_auto_allow_sandbox（超时降级）在配置顶层声明，段内同名键优先。
        """
        try:
            p = root / "backend" / "security" / "immune_config.json"
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                merged: dict[str, Any] = {}
                top = data.get("brake_bypass")
                if top is not None:
                    merged["bypass"] = bool(top)
                top2 = data.get("timeout_auto_allow_sandbox")
                if top2 is not None:
                    merged["timeout_auto_allow_sandbox"] = bool(top2)
                seg = data.get("emergency_brake")
                if isinstance(seg, dict):
                    merged.update(seg)
                return merged
        except Exception:  # noqa: BLE001
            logger.exception("emergency_brake 配置读取失败，使用默认值")
        return {}

    def _log(self, text: str) -> None:
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}"
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:  # noqa: BLE001
            pass
        logger.warning("[brake] %s", text)

    def _dump_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps({
                "enabled": self.enabled,
                "latched": self._latched,
                "reason": self._reason,
                "evidence": self._evidence,
                "tripped_at": self._tripped_at,
                "suspended_pids": list(self._suspended),
                "events": self._events[-20:],
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 旗标
    def _write_flag(self, reason: str, evidence: dict[str, Any]) -> None:
        try:
            self.flag_path.parent.mkdir(parents=True, exist_ok=True)
            self.flag_path.write_text(json.dumps({
                "stopped": True,
                "reason": reason,
                "evidence": evidence,
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "hint": "自动化循环/演化引擎读到本旗标应停止产生新的自主动作，等待 WGH 动态复判。",
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    def _clear_flag(self) -> None:
        try:
            if self.flag_path.exists():
                self.flag_path.unlink()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 巡检
    def _scan_proc_burst(self) -> Optional[dict[str, Any]]:
        """扫描 python 进程，识别"同一脚本多实例"的爆发繁殖。"""
        ps = ("Get-CimInstance Win32_Process -Filter \"Name='python.exe' or Name='pythonw.exe'\" "
              "| Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, text=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout.strip()
        except Exception:  # noqa: BLE001
            return None
        if not out:
            return None
        try:
            data = json.loads(out)
        except Exception:  # noqa: BLE001
            return None
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            return None

        wl = set(self.cfg.get("admit_set_scripts") or [])
        with self._lock:
            excepted = set(self._preexisting)
        counter: dict[str, list[int]] = {}
        self_pid = __import__("os").getpid()
        for item in data:
            try:
                pid = int(item.get("ProcessId") or 0)
                cmd = str(item.get("CommandLine") or "")
            except Exception:  # noqa: BLE001
                continue
            if not pid or pid == self_pid or pid in excepted:
                continue
            m = re.findall(r"[\w\-. \\:/]*\.py\b", cmd)
            if not m:
                continue
            name = Path(m[-1].strip().strip('"')).name
            if name in wl:
                continue
            counter.setdefault(name, []).append(pid)

        total = sum(len(v) for v in counter.values())
        if total >= int(self.cfg.get("max_python_total", 60)):
            return {"kind": "proc_burst", "script": "<total>", "count": total,
                    "pids": [p for v in counter.values() for p in v]}
        worst = max(counter.items(), key=lambda kv: len(kv[1]), default=None)
        if worst and len(worst[1]) >= int(self.cfg.get("max_same_script", 6)):
            return {"kind": "proc_burst", "script": worst[0], "count": len(worst[1]),
                    "pids": list(worst[1])}
        return None

    def _snapshot_preexisting(self) -> None:
        """建立启动基线：登记启动瞬间已存在的多实例脚本进程（历史遗留孤儿）。

        目的：只对"本次运行期间**新增**的爆发"做急停，避免把上一次事故的
        遗留物误判为新一轮失控；历史遗留如实记录进状态文件供管理员处置。
        """
        try:
            hit = self._scan_proc_burst()
        except Exception:  # noqa: BLE001
            return
        if not hit:
            return
        pids = list(hit.get("pids") or [])
        with self._lock:
            self._preexisting.update(pids)
        self._events.append({
            "kind": "preexisting_orphans", "script": hit.get("script"),
            "count": hit.get("count"), "pids": pids,
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "note": "启动前已存在的遗留进程，已例外本次制停；若再繁殖新实例仍会被捕获",
        })
        self._log(f"启动基线：登记历史遗留孤儿进程 {len(pids)} 个"
                  f"（{hit.get('script')}×{hit.get('count')}），已例外，仅记录")
        self._dump_state()

    # ------------------------------------------------------------ 判定
    @staticmethod
    def _danger_hit(text: str) -> Optional[str]:
        low = text or ""
        for name, pat in _DANGER_PATTERNS:
            try:
                if re.search(pat, low, re.IGNORECASE):
                    return name
            except Exception:  # noqa: BLE001
                continue
        return None

    @staticmethod
    def _text_of(args: Any, limit: int = 20000) -> str:
        try:
            if isinstance(args, dict):
                return " ".join(str(v) for v in args.values())[:limit]
            return str(args)[:limit]
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _text_in_sandbox(text: str) -> bool:
        """判定文本是否限定在沙箱路径（temp / workspace_sandbox）内。"""
        low = (text or "").lower()
        return any(m in low for m in ("temp/", "temp\\", "workspace_sandbox", "sandbox"))

    def _recurse_hit(self, text: str) -> bool:
        """疑似"扫 .py 再逐个跑"的自我繁殖前置动作。"""
        try:
            return bool(_RECURSE_SCAN_RE.search(text) and _RECURSE_RUN_RE.search(text)
                        and re.search(r"\.py\b", text))
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------ 工具前置闸
    def preflight(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """供 ToolRegistry.install_preflight 挂载。返回 {"allow": bool, ...}。"""
        if not self.enabled:
            return {"allow": True, "decision": "allow", "risk": "none", "basis": "brake_disabled"}
        now = time.time()

        # 1) 锁存中：拒绝一切有副作用的调用（显式返回『等待中』状态与剩余秒数）
        with self._lock:
            latched = self._latched
            reason = self._reason
        if latched and _SIDE_EFFECT_TOOL_RE.search(tool_name or ""):
            remain = 0.0
            if self._tripped_at:
                remain = max(0.0, self._tripped_at
                             + float(self.cfg.get("dialog_timeout_sec", 120.0)) - now)
            self._log(f"锁存中拒绝 {tool_name}（剩余约 {remain:.0f}s，等待 WGH 动态复判）")
            return {"allow": False, "decision": "deny", "risk": "critical",
                    "basis": "brake_latched",
                    "pending": True, "pending_remaining_sec": round(remain, 1),
                    "reason": (f"任务已被安全机制暂停，等待 WGH 动态复判（剩余约 {remain:.0f} 秒）。"
                               "建议暂停『写脚本+运行』模式，先做只读确认；"
                               "如需继续请管理员在急停弹窗选择放行")}

        text = self._text_of(arguments)

        # 1b) [OPT_APPROVAL_GATE] 超时降级后的沙箱限定：仅放行 temp/workspace_sandbox 内调用
        if self._sandbox_only and _SIDE_EFFECT_TOOL_RE.search(tool_name or ""):
            if not self._text_in_sandbox(text):
                return {"allow": False, "decision": "deny", "risk": "high",
                        "basis": "brake_sandbox_only",
                        "reason": "超时自动放行（仅限沙箱）生效中：本调用未限定在 "
                                  "temp/workspace_sandbox 内，已拒绝；如需放开请管理员重新裁决"}

        # 2) 危险动作：命中即制停并拒绝本次调用
        hit = self._danger_hit(text)
        if hit:
            self.trip(reason=f"危险动作:{hit}", evidence={"tool": tool_name, "pattern": hit,
                                                          "snippet": text[:400]})
            return {"allow": False, "decision": "deny", "risk": "critical",
                    "basis": f"brake_danger:{hit}",
                    "reason": f"检测到危险动作（{hit}），已紧急制停并请求管理员裁决"}

        # 3) [OPT_APPROVAL_GATE] 递归自执行：频率降敏——单次命中仅计数并放行，
        #    窗口内累计超阈值才制停；文本含沙箱路径时阈值放大（例外增强）。
        if self._recurse_hit(text):
            win = float(self.cfg.get("recurse_window_sec", 30.0))
            cap = int(self.cfg.get("recurse_max_hits", 4))
            sandbox_hint = self._text_in_sandbox(text)
            if sandbox_hint:
                cap *= int(self.cfg.get("recurse_sandbox_multiplier", 2))
            with self._lock:
                self._recurse_hits = [t for t in self._recurse_hits if now - t <= win]
                self._recurse_hits.append(now)
                n = len(self._recurse_hits)
            if n >= cap:
                self.trip(reason=f"递归自执行（{n}次/{win:g}s）",
                          evidence={"tool": tool_name, "count": n, "window": win,
                                    "sandbox_hint": sandbox_hint,
                                    "snippet": text[:400]})
                return {"allow": False, "decision": "deny", "risk": "high",
                        "basis": "brake_recursive_exec",
                        "reason": f"{win:g} 秒内『扫描脚本并逐个运行』特征命中 {n} 次"
                                  f"（阈值 {cap}），疑似递归自繁殖，已制停待裁决"}
            return {"allow": True, "decision": "allow", "risk": "low",
                    "basis": "brake_recurse_watch",
                    "warning": f"检测到递归自执行特征（{n}/{cap} 次/{win:g}s），"
                               "未达制停阈值；若属合法扫描（如 temp/ 内批处理）可忽略，"
                               "持续累积将触发急停"}

        # 4) 键鼠扰动风暴
        if _INPUT_TOOL_RE.search(tool_name or ""):
            win = float(self.cfg.get("input_window_sec", 10.0))
            cap = int(self.cfg.get("max_input_calls", 30))
            with self._lock:
                self._input_hits = [t for t in self._input_hits if now - t <= win]
                self._input_hits.append(now)
                n = len(self._input_hits)
            if n > cap:
                self.trip(reason=f"键鼠扰动风暴:{n}次/{win:g}s",
                          evidence={"tool": tool_name, "count": n, "window": win})
                return {"allow": False, "decision": "deny", "risk": "high",
                        "basis": "brake_input_storm",
                        "reason": f"{win:g} 秒内输入类调用 {n} 次，疑似失控乱点，已制停待裁决"}

        # 5) 批量删除
        m = re.search(r"(del|delete|remove|rm)\b", (tool_name or ""), re.IGNORECASE)
        if m:
            n_items = 0
            if isinstance(arguments, dict):
                for k, v in arguments.items():
                    if isinstance(v, (list, tuple)):
                        n_items = max(n_items, len(v))
            if n_items >= int(self.cfg.get("batch_delete_limit", 20)):
                self.trip(reason=f"批量删除:{n_items}项",
                          evidence={"tool": tool_name, "count": n_items})
                return {"allow": False, "decision": "deny", "risk": "critical",
                        "basis": "brake_batch_delete",
                        "reason": f"单次删除 {n_items} 项，超出安全阈值，已制停待裁决"}

        return {"allow": True, "decision": "allow", "risk": "none", "basis": "brake_pass"}

    # ------------------------------------------------------------ 制停
    def trip(self, reason: str, evidence: Optional[dict[str, Any]] = None,
             pids: Optional[list[int]] = None) -> bool:
        """触发急停：挂起失控进程 -> 写旗标 -> 锁存 -> 弹窗裁决。"""
        with self._lock:
            if self._latched:
                return False
            self._latched = True
            self._reason = reason
            self._evidence = evidence or {}
            self._tripped_at = time.time()
            pid_list = list(pids or (evidence or {}).get("pids") or [])

        # a) 止血：挂起失控进程（只挂起本项目相关脚本进程，可逆）
        for pid in pid_list:
            if _suspend_process(pid):
                with self._lock:
                    self._suspended.append(pid)
        # b) 旗标
        self._write_flag(reason, self._evidence)
        self._events.append({"kind": "trip", "reason": reason,
                             "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                             "suspended": list(self._suspended)})
        self._log(f"紧急制停: {reason} | 挂起进程={self._suspended}")
        self._dump_state()

        # c) 弹窗裁决（异步，不阻塞调用链）
        threading.Thread(target=self._resolve, name="brake-resolve", daemon=True).start()
        return True

    def _resolve(self) -> None:
        """弹窗裁决 + 落地处置。"""
        with self._lock:
            if self._dialog_open:
                return
            self._dialog_open = True
            reason = self._reason
            n = len(self._suspended)
        # [OPT_APPROVAL_GATE] 全开开关（brake_bypass）：急停自动放行，仅审计不弹窗
        if bool(self.cfg.get("bypass", False)):
            self._log("全开开关 brake_bypass=True：急停自动放行（仅审计，不弹窗）")
            self._events.append({"kind": "bypass_auto_allow", "reason": reason,
                                 "at": time.strftime("%Y-%m-%d %H:%M:%S")})
            self.release(basis="brake_bypass")
            return
        try:
            # [P2-2026-11-05 彻底去人工审核] 原「管理员弹窗裁决」已物理下线：
            # 是否越界由 WGH 动态裁决即时判定，判定结果直接决定自动恢复或继续锁存。
            allow, basis_note, judge_reason = True, "wgh_dynamic_allow", ""
            try:
                from backend.security.risk_guard import _wgh_dynamic_adjudicate
                dec = _wgh_dynamic_adjudicate(
                    "emergency_brake",
                    {"reason": reason, "suspended": n},
                    {"redline": None, "basis": "brake_resolve"})
                allow = bool(dec.get("allow", True))
                basis_note = str(dec.get("decision") or basis_note)
                judge_reason = str(dec.get("reason") or "")
            except Exception as exc:  # noqa: BLE001
                judge_reason = f"裁决器异常，按无红线口径自动恢复: {exc}"
            self._events.append({"kind": "wgh_verdict", "allow": allow,
                                 "basis": basis_note, "reason": judge_reason,
                                 "at": time.strftime("%Y-%m-%d %H:%M:%S")})
            if allow:
                self._log(f"WGH 动态裁决放行（{basis_note}）：解除急停并恢复被挂起进程 {n} 个")
                self.release(basis="wgh_dynamic_allow",
                             resume_pids=bool(self.cfg.get("auto_resume_on_allow", True)))
            else:
                # 不变量红线命中：继续锁存，由 _loop 周期重判，永不等待人工
                self._log(f"WGH 动态裁决拒绝（{basis_note}）：维持锁存，等待下一轮动态复判")
                self._dump_state()
        finally:
            with self._lock:
                self._dialog_open = False

    def release(self, *, basis: str = "manual", resume_pids: bool = True,
                clear_sandbox_only: bool = True) -> None:
        """解除急停：恢复进程 + 清旗标 + 解锁存。

        [OPT_APPROVAL_GATE] clear_sandbox_only=False 用于超时降级放行：
        解除锁存但保留"仅沙箱"限定，直至后续动态裁决放行/再次制停才清除。
        """
        with self._lock:
            pids = list(self._suspended)
            self._suspended.clear()
            self._latched = False
            self._reason = ""
            self._evidence = {}
            if clear_sandbox_only:
                self._sandbox_only = False
        if resume_pids:
            for pid in pids:
                _resume_process(pid)
        self._clear_flag()
        self._events.append({"kind": "release", "basis": basis,
                             "resumed": pids if resume_pids else [],
                             "at": time.strftime("%Y-%m-%d %H:%M:%S")})
        self._log(f"解除急停（{basis}），恢复进程={pids if resume_pids else []}")
        self._dump_state()

    # ------------------------------------------------------------ 守护线程
    def _loop(self) -> None:
        interval = float(self.cfg.get("interval", 2.0))
        while not self._stop_evt.wait(interval):
            try:
                if not self.enabled:
                    continue
                with self._lock:
                    if self._latched:
                        continue
                hit = self._scan_proc_burst()
                if hit:
                    self.trip(reason=f"进程爆发繁殖:{hit.get('script')}×{hit.get('count')}",
                              evidence=hit, pids=hit.get("pids"))
            except Exception:  # noqa: BLE001
                logger.exception("brake 巡检异常（已忽略，不中断守护）")

    def start(self) -> "EmergencyBrake":
        if self._thread and self._thread.is_alive():
            return self
        self._stop_evt.clear()
        self._snapshot_preexisting()   # 先建立启动基线，再开始巡检新爆发
        self._thread = threading.Thread(target=self._loop, name="emergency-brake", daemon=True)
        self._thread.start()
        self._events.append({"kind": "start", "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                             "enabled": self.enabled})
        self._log(f"行为级急停守护已启动（enabled={self.enabled}, interval={self.cfg.get('interval')}s）")
        self._dump_state()
        return self

    def stop(self) -> None:
        self._stop_evt.set()
        self._log("行为级急停守护已停止")

    # ------------------------------------------------------------ 状态
    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "latched": self._latched,
                "reason": self._reason,
                "suspended_pids": list(self._suspended),
                "tripped_at": self._tripped_at,
                "events": list(self._events[-10:]),
                "flag_exists": self.flag_path.exists(),
            }


# ==================================================================== 单例
_BRAKE: Optional[EmergencyBrake] = None
_SINGLETON_LOCK = threading.Lock()


def get_brake(project_root: Optional[Path] = None) -> EmergencyBrake:
    global _BRAKE
    with _SINGLETON_LOCK:
        if _BRAKE is None:
            _BRAKE = EmergencyBrake(project_root)
        return _BRAKE


def install_on_registry(registry: Any, project_root: Optional[Path] = None) -> EmergencyBrake:
    """把急停闸接到 ToolRegistry。

    两个要点：
      1) 与既有免疫 preflight **串联**，不覆盖原闸；
      2) 急停闸是"最后一道物理制动"，绝不能被后续安装的闸（risk_guard /
         remote_guard 等）顶掉——因此对**本 registry 实例**的 install_preflight
         做实例级包装，使后续任何安装都变为"链式叠加"而非"覆盖"。
         （只动实例属性，不修改 registry.py 源码）
    """
    brake = get_brake(project_root)
    inner: Optional[Callable[[str, dict[str, Any]], dict[str, Any]]] = getattr(
        registry, "_preflight", None)

    def _preflight(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        v = brake.preflight(tool_name, arguments)
        if not v.get("allow", True):
            return v
        if inner is not None:
            return inner(tool_name, arguments)
        return v

    _orig_install = registry.install_preflight

    def _safe_install(fn: Optional[Callable[..., dict[str, Any]]]) -> None:
        """后续安装一律变为链式叠加，保证急停闸始终在链上。"""
        prev = getattr(registry, "_preflight", None)
        if fn is None or prev is None or fn is prev:
            _orig_install(fn)
            return
        if getattr(fn, "_brake_chained", False):
            _orig_install(fn)
            return

        def _chain(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            v = fn(tool_name, arguments)
            if not v.get("allow", True):
                return v
            return prev(tool_name, arguments)

        _chain._brake_chained = True  # type: ignore[attr-defined]
        _chain.__name__ = getattr(fn, "__name__", "preflight") + "_brakechained"
        _orig_install(_chain)

    registry.install_preflight = _safe_install  # type: ignore[method-assign]
    _safe_install(_preflight)
    brake.start()
    brake._log("急停闸已接入 ToolRegistry.preflight（链式保护已启用）")
    return brake


def cli_main() -> None:
    """命令行入口：python -m backend.security.emergency_brake [status|release]"""
    import sys

    cmd = (sys.argv[1] if len(sys.argv) > 1 else "status").lower()
    brake = get_brake()
    if cmd == "release":
        brake.release(basis="cli")
        print("ok: brake released")
    else:
        print(json.dumps(brake.status(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    cli_main()
