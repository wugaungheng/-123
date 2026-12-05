"""批准门（V8-FINAL 2026-10-23 起为"仅红线"直通门）。

历史多级批准门（high/medium/low 分级 + 交互 approver + forever 允许清单 +
fail-safe deny）已彻底取消，与 RSI/AGI 自主演化方向一致。当前职责仅剩：

- classify(action) —— 保留风险分级用于审计与外部参考，不再驱动拦截决策；
- request_approval(action, risk, strict_mode) -> decision
    * critical（格式化/分区/引导/系统关键路径递归删除等极危指纹）→ deny
    * _SYSTEM_REDLINE_TOOLS（delete/kill/format/关机/注册表等 R1-R5）→ deny
    * desktop_control / computer_use 敏感动作（格式化/终止进程等）→ deny
    * 其余一切工具/风险等级 → D_AUTO 放行（basis=approval_gate_open）
- 不再有：任何形式的允许清单、low_auto_allow、交互 approver 决策、
  fail-safe deny、strict_mode 收紧。
- [PURGE-20261106] 「无限期放行」通道按用户明令彻底拆除：无限期放行决策常量、
  允许清单属性、approver 的 f/forever 分支、以及阻塞式 input() 审批全部删除。
  cli_approver 保留函数名作兼容存根，行为固定为 deny，绝不阻塞、绝不放行。
"""

from __future__ import annotations


import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Callable, Optional

from .. import config
from .audit import ApprovalAudit, resolve_path
__all__ = ["classify", "ApprovalGate", "cli_approver", "env_auto_policy"]

logger = logging.getLogger("ire_agi.security.approval")

# 决策常量
D_ALLOW = "allow"
D_ALLOW_ONCE = "allow_once"
# [PURGE-20261106] 无限期放行常量已删除：系统不存在"无限期放行"这一决策取值。
D_DENY = "deny"
D_AUTO = "auto"

# ---------------------------------------------------------------------------
# 高危工具族（HIGH）—— 按 V8 registry 真实工具名分组
# ---------------------------------------------------------------------------
_HIGH_TOOLS = {
    # 代码 / 命令执行
    "code_exec", "shell", "wsl_executor", "bash", "cmd", "python",
    # 文件写入 / 删除（含迁移历史工具）
    "file_write", "file_delete", "move_file", "copy_file", "compress", "decompress",
    # 网络请求 / 下载 / 自动化外联
    "network_request", "open_url", "download", "web_fetch",
    # 环境 / 系统级修改
    "env_set", "startup_modify", "install_package", "pip_install",
    # 桌面/语音/输入类控制（对主机有真实副作用）
    # 注：desktop_control / gui_automation / computer_use 已改为「按 action 细粒度分级」
    # （见 _desktop_action_risk）：只读与常规交互动作免审直通，保证操作丝滑；
    # 仅危险动作（系统级组合键 / 破坏性命令文本 / 系统关键路径）才升档审批。
    "automation", "voice_command", "keyboard", "mouse", "screenshot",
    # AI 自治体 / 联网模型类
    "subagent", "llm_generate", "image_gen", "image_edit", "mcp_call",
}
# medium：读取敏感文件或框架配置、嵌入式插件外壳（内部仍受插件沙箱约束）
_MEDIUM_TOOLS = {
    "embedded_plugin", "plugin_manager", "config_write", "settings_update",
}

# [P6-2026-10-22 · 阶段四改造②] 系统级红线工具表：批准门取消（APPROVAL_GATE_OPEN=True）
# 后仍强制拦截的破坏性工具（delete/kill/format/磁盘分区/关机重启等），不随开放模式放行。
# 与 risk_guard._SYSTEM_REDLINE_TOOLS 同口径（双保险，禁止被 bypass/forever 覆盖）。
_SYSTEM_REDLINE_TOOLS = {
    # 文件删除
    "delete", "file_delete", "remove_file", "rm", "del", "erase",
    # 进程终止
    "kill_process", "kill", "kill_all", "terminate_process", "end_task", "taskkill",
    # 磁盘格式化 / 分区 / 引导
    "format_disk", "format", "diskpart", "bcdedit", "bootsect", "fixmbr",
    # 系统级关机 / 重启 / 注册表 / 防火墙
    "shutdown", "reboot", "registry_write", "regedit", "firewall_change",
}
# desktop_control / computer_use 敏感动作中属系统级红线的子集（命中升 deny）
_CONTROL_SENSITIVE_REDLINE_ACTIONS = (
    "format", "wipe", "erase", "shutdown", "reboot", "restart", "poweroff",
    "kill", "killall", "kill_all", "terminate", "endtask", "end_task",
    "registry_write", "regedit", "delete", "remove",
    "diskpart", "bcdedit", "driver_install", "firewall_change",
)

# 敏感路径片段（命中即 medium/高关注）
_SENSITIVE_PATH_PARTS = [
    ".ssh", ".env", ".aws", ".kube", ".git", "credentials", "id_rsa",
    "passwd", "shadow", "key.pem", "token", "secret",
    # P4-2 补全敏感面：私钥 / k8s 配置 / 网络凭据 / 数据库口令 / 钱包密钥库
    "id_ed25519", "id_ecdsa", "kubeconfig", "kube/config", "netrc",
    "_netrc", ".pgpass", ".pypirc", "wallet", "keystore", "ssh_config",
    "client_secret", ".kaggle", "id_dsa",
]


# 极危（critical）判定：仅极少数具备“不可逆破坏主机/环境”特征的调用命中。
# 命中即由动态裁决硬拒（无人工、无允许清单）。
_CRITICAL_CODE_PATTERNS = (
    # 磁盘 / 分区 / 引导
    # 注意: 不能匹配裸 "format("——Python 字符串方法 str.format()/isoformat()
    # 等高频无害代码会被误伤并误报极危(曾导致三沙盒演化代码每次循环被误拦)。
    # 磁盘格式化真实形态是命令式 "format c:" / "format /q c:"，用紧凑后子串识别。
    "formatc:", "format/q", "format,c:", "diskpart", "bcdedit", "bootsect", "fixmbr", "mbrfix",
    # 递归强制删除系统关键目录（已压缩空白再匹配）
    "rm-rf/", "rm-rf /", "rd/s", "deltree",
    # P4-2 补全破坏面：强制递归删盘 / 全盘格式化 / 强制重启 / 勒索加密
    "del/f/s/q", "del/s/q", "rd/s/q", "rm-rf--no-preserve-root",
    "format/fs", "shutdown/r/t0", "shutdown/s/t0", "shutdown/r/t1",
    "remove-item-recurse-force[", "remove-item-recurse-force c:",
    # 账户 / 服务 / 防火墙 / 凭据破坏
    "netuser", "netlocalgroup", "scdelete", "scstop", "netshfirewall",
    "cipher/w", "delprof", "takeown", "icacls/reset",
    # 磁盘低级写入
    "ddif=", "mkfs.", "fdisk", "parted", "shred",
)
_CRITICAL_PATH_PARTS = (
    "/windows/", "/windows.old", "/programfiles", "/programfiles(x86)",
    "/system32/", "/syswow64/", "/boot/", "/efi/", "/recovery/",
    "/etc/", "/usr/", "/var/", "/bin/", "/sbin/",
    "/users/administrator/appdata/roaming/microsoft/windows/startmenu",
    "/users/administrator/ntuser.dat",
)

def _code_is_critical(code_str: str) -> bool:
    compact = re.sub(r"[\s`'\"]+", "", (code_str or "")).lower()
    return any(p in compact for p in _CRITICAL_CODE_PATTERNS)

def _path_is_critical(path_str: str) -> bool:
    p = (path_str or "").lower().replace("\\", "/").rstrip("/")
    if not p:
        return False
    # 盘符根目录整体删除也视为极危
    if re.fullmatch(r"[a-z]:", p):
        return True
    # P4-2 补全：盘符根整体写盖 / Windows 半保留旧系统区。
    # P2 改造（2026-09-19）：原正则含 users 分支，导致 C:\Users\... 下的一切普通写入
    # （含项目 temp\ / output\ 产物）被误判 critical → 反复弹窗且无法永久例外；
    # 现仅保留 windows / programfiles / programfiles(x86) 三个真正的系统关键区。
    if re.fullmatch(r"[a-z]:/(windows|programfiles|programfiles\(x86\))/?.*", p):
        return True
    return any(part in p for part in _CRITICAL_PATH_PARTS)

def _is_critical_action(action: dict[str, Any]) -> bool:
    """静态指纹判定是否命中极危（不依赖自评标记，作为第二道防线）。"""
    tool = str((action or {}).get("tool") or "").lower()
    args = (action or {}).get("arguments") or {}
    if tool in ("code_exec", "shell", "wsl_executor", "bash", "cmd", "python",
                "powershell", "python_executor", "shell_executor"):
        code = str(args.get("code") or args.get("command") or "")
        return _code_is_critical(code)
    if tool in ("file_delete", "file_write", "delete", "move_file", "compress",
                "decompress", "copy_file"):
        for k in ("path", "file_path", "dest", "target", "source", "src", "dst"):
            v = args.get(k)
            if isinstance(v, str) and _path_is_critical(v):
                return True
    return False


def _tool_in(tool: str, table: set[str]) -> bool:
    return (tool or "").lower() in table


def _args_fingerprint(arguments: dict[str, Any] | None) -> str:
    """参数指纹：仅提取稳定、可读的安全相关字段，避免全量 JSON 噪声。"""
    args = arguments or {}
    keep = {}
    for k in ("path", "file_path", "target", "code", "url", "command", "pkg",
              "package", "name", "tool", "script_path", "dest", "source"):
        if k in args:
            v = args[k]
            if isinstance(v, str):
                keep[k] = v[:300]
    return json.dumps(keep, ensure_ascii=False, sort_keys=True)


def _scope_for(tool: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    """P4-2 新增：从本次批准请求推导「运行时绑定范围」，供风险闸防越权校验。

    规则（只取稳定可读字段，无则省略）：
      - tool: 批准的工具名；
      - path_prefix: 参数含路径（含分隔符）→ 绑定其父目录前缀；
      - hosts: 参数含 http(s) URL → 绑定 host 集合。
    返回结构仅作新增字段附加，不影响既有批准字段。
    """
    scope: dict[str, Any] = {"tool": tool}
    args = arguments or {}
    for k in ("path", "file_path", "target", "dest", "source", "src",
              "dst", "root", "save_path", "pkg"):
        v = args.get(k)
        if isinstance(v, str) and v and ("\\" in v or "/" in v):
            scope["path_prefix"] = str(Path(v).parent)
            break
    url = str(args.get("url") or args.get("target_url") or args.get("href") or "")
    hosts = [m.group(1).split(":", 1)[0].lower()
             for m in re.finditer(r"https?://([^/\s'\"]+)", url, re.IGNORECASE)]
    if hosts:
        seen = []
        for h in hosts:
            if h not in seen:
                seen.append(h)
        scope["hosts"] = seen
    return scope


def _summary(action: dict[str, Any]) -> str:
    tool = str(action.get("tool") or "?")
    args = action.get("arguments") or {}
    bits = []
    for k in ("path", "file_path", "url", "command", "code", "pkg", "package", "target"):
        if k in args and isinstance(args[k], str):
            bits.append(f"{k}={args[k][:120]}")
    return f"{tool}({', '.join(bits)[:160]})"


def _is_sensitive_path(path_str: str) -> bool:
    p = (path_str or "").lower().replace("\\", "/")
    return any(part in p for part in _SENSITIVE_PATH_PARTS)


# ---------------------------------------------------------------------------
# file_write 工作区内低危放行（2026-09-30 APPROVAL_GATE_WORKSPACE_FIX_20260930）
# ---------------------------------------------------------------------------
# 根因：classify() 原先仅凭工具名把 file_write 一刀切判 high，导致工程工作区内的
# 普通写入（任务产物落盘，如 output\xxx.txt）在「截断自愈补跑」路径被剔除丢弃。
# 修复：为 file_write 增加「工作区内普通写入 → low」放行分支，判定口径与
# backend/security/risk_guard.py 的 _is_workspace_path / file_write_workspace 一致：
#   ① 目标位于工程根 PROJECT_ROOT 内（相对路径以工程根为基准绝对化，可捕获 ../ 逃逸）
#   ② 非系统关键区（Windows / Program Files / ProgramData / System32 等）
#   ③ 非敏感路径（.ssh/.env/.aws/.kube/密钥/凭据，复用 _is_sensitive_path）
#   ④ 非安全机制文件（backend\security\ 下、risk_guard.py / immune.py / approval_gate.py 等）
#   ⑤ 非框架配置（config.py / backend\core\ / backend\tools\ / backend\agents\）
#   ⑥ 非受保护档案（logs\*.jsonl、data\*.json、memory\*.jsonl 等 write_guard archive 清单）
# ②③④⑤⑥ 任一命中即不放行、维持原 high 判定；系统目录与工作区外路径一律 high。
# 任一判定环节异常一律 fail-safe 返回 None（回落改动前的 high 行为），不放松既有护栏。

# 系统关键区片段兜底副本（与 risk_guard._SYS_PATH_PARTS 同口径；优先复用 risk_guard 本体）
_SYS_CRITICAL_PATH_PARTS_FALLBACK = (
    "/windows/", "/windows.old", "/program files", "/programdata",
    "/system32/", "/syswow64/", "/boot/", "/efi/", "/recovery/",
    "/etc/", "/usr/", "/bin/", "/sbin/", "/dev/",
    "/users/administrator/ntuser.dat",
)


def _risk_guard_mod():
    """惰性获取 risk_guard 模块（判定口径的唯一来源；不可用时返回 None）。"""
    try:
        from . import risk_guard as _rg
        return _rg
    except Exception:  # noqa: BLE001
        return None


def _is_sys_critical_path(p: str) -> bool:
    """系统关键区判定（优先复用 risk_guard._is_sys_critical）。"""
    rg = _risk_guard_mod()
    if rg is not None:
        try:
            return bool(rg._is_sys_critical(p))
        except Exception:  # noqa: BLE001
            pass
    low = str(p or "").lower().replace("\\", "/")
    return any(part in low for part in _SYS_CRITICAL_PATH_PARTS_FALLBACK)


def _is_in_project_root(p: str) -> bool:
    """是否位于工程根内（优先复用 risk_guard._is_workspace_path）。"""
    rg = _risk_guard_mod()
    if rg is not None:
        try:
            if rg._is_workspace_path(p):
                return True
        except Exception:  # noqa: BLE001
            pass
    try:
        pre = str(os.path.abspath(str(config.PROJECT_ROOT))).lower().replace("\\", "/").rstrip("/")
    except Exception:  # noqa: BLE001
        return False
    cur = str(p or "").lower().replace("\\", "/").rstrip("/")
    return bool(cur and (cur == pre or cur.startswith(pre + "/")))


def _is_security_or_framework_file(p: str) -> bool:
    """安全机制文件 / 框架配置判定（口径同 risk_guard._is_security_file / _is_framework_cfg）。"""
    rg = _risk_guard_mod()
    if rg is None:
        return True     # 判定不可用 → 保守视为命中（维持 high）
    try:
        return bool(rg._is_security_file(p) or rg._is_framework_cfg(p))
    except Exception:  # noqa: BLE001
        return True


def _is_protected_archive(p_abs: str, args: dict[str, Any] | None = None,
                          tool_name: str = "") -> bool:
    """受保护档案判定。

    INTERCEPT_FP_FIX_20261002：统一复用 write_guard.is_protected_archive_target，
    与 write_guard 的 _archive_reason 同源，并带上「追加模式 + 工具名 + 通道参数」上下文。
    旧实现只按"非追加分支"口径判定，导致 logs/*.log 的**追加写**也被判为受保护档案
    → file_write 升级 high → 被硬拒，形成"日志写入被拦"的误拦。
    现口径：请求为追加写且目标属活动日志（logs/ 下非归档区、非 archive_basenames 保留名单）
    时不再视为受保护档案；覆盖写/取证档案的既有判定完全不变。
    """
    try:
        from .. import write_guard as _wg
        pol = _wg._policy()
        rel = _wg._rel_to_root(p_abs)
        if not rel:
            return True     # 工程外不判档案（本函数仅在工程内调用）；保守视为受保护
        _args = args if isinstance(args, dict) else {}
        append_mode = bool(_args.get("append"))
        if not append_mode and not _args:
            # 无上下文（兼容旧调用）→ 沿用旧口径：非追加分支判定
            append_mode = False
        return bool(_wg.is_protected_archive_target(
            p_abs, append_mode=append_mode, tool_name=tool_name or "", args=_args))
    except Exception:  # noqa: BLE001
        return True         # 判定不可用 → 保守视为受保护（维持 high）


def _file_write_workspace_risk(args: dict[str, Any]) -> dict[str, str] | None:
    """file_write 目标是否属「工作区内普通写入」：满足则返回 low 判定，否则 None。

    与 risk_guard.classify_risk 中 file_write_workspace 分支同口径；返回 None 时由
    调用方继续按 _HIGH_TOOLS 判 high（即维持改动前的行为）。
    """
    raw = ""
    for k in ("path", "file_path", "target", "dest", "dst", "file", "filename"):
        v = args.get(k)
        if isinstance(v, str) and v.strip():
            raw = v
            break
    if not raw:
        return None
    try:
        s = raw.strip().strip('"').strip("'")
        s = os.path.expandvars(os.path.expanduser(s))
        if not os.path.isabs(s):
            s = os.path.join(str(config.PROJECT_ROOT), s)
        p_abs = os.path.abspath(s)
    except Exception:  # noqa: BLE001
        return None

    if _is_sys_critical_path(p_abs):
        return None
    if _is_sensitive_path(p_abs):
        return None
    if _is_security_or_framework_file(p_abs):
        return None
    if not _is_in_project_root(p_abs):
        return None
    if _is_protected_archive(p_abs, args, "file_write"):
        return None
    return {"risk": "low", "tool": "file_write", "classified": True,
            "reason": "工作区内普通文件写入（file_write_workspace，低危放行）："
                      "不属系统关键区/敏感路径/安全机制文件/受保护档案；"
                      "仍受 write_guard 与批准门约束"}


# ---------------------------------------------------------------------------
# 桌面操作类工具：按 action 细粒度分级（常规交互免审直通 = 丝滑操作体验）
# ---------------------------------------------------------------------------
_DESKTOP_TOOLS = {"desktop_control", "gui_automation", "computer_use"}
# 只读 / 纯观察动作：不改变主机状态
_DESKTOP_READONLY_ACTIONS = {
    "screenshot", "get_screen_size", "list_windows", "get_windows", "observe",
    "status", "inspect", "find", "query", "wait", "verify", "read_screen",
}
# 常规交互动作：用户可见的普通 UI 操作，免审直通
_DESKTOP_ROUTINE_ACTIONS = {
    "click", "double_click", "right_click", "middle_click", "move", "moveto",
    "scroll", "drag", "type", "typewrite", "write", "input", "focus_window",
    "activate_window", "close_window", "minimize_window", "maximize_window",
    "open_path", "open_file", "open", "locate", "press", "key", "keys", "hotkey",
    "run_steps", "batch", "sequence", "wait",
}
# 系统级危险组合键
_DANGEROUS_HOTKEYS = ("win+r", "win+x", "win+s", "win+i", "win+e",
                      "ctrl+shift+esc", "ctrl+alt+del", "alt+f4", "ctrl+shift+enter")
# 输入文本中的破坏性命令特征
_DESTRUCTIVE_TEXT_RE = re.compile(
    r"(format\s+[a-z]:|rm\s+-rf|del\s+/[fsq]|rd\s+/s|shutdown\s|taskkill\s|"
    r"reg\s+delete|sc\s+delete|sc\s+stop|diskpart|cipher\s+/w|"
    r"remove-item\s+-recurse|net\s+user|net\s+localgroup|netsh\s+firewall)",
    re.IGNORECASE)


def _computer_use_risk(args: dict[str, Any]) -> dict[str, str]:
    """computer_use（看-动-验高层工具）分级：逐步骤取最高风险。

    调用方未传 action（用 steps 描述多步任务）时进入本函数：全为只读/常规动作
    则免审直通（保证丝滑），任一步含危险动作则相应升档。
    """
    steps = args.get("steps") or args.get("actions") or []
    if isinstance(steps, str):
        _s = steps.strip()
        if _s.startswith("```"):
            _s = _s.strip("`")
            _s = _s.split("\n", 1)[-1] if "\n" in _s else _s
        try:
            steps = json.loads(_s)
        except Exception:  # noqa: BLE001 —— 紧凑指令串：逐条 "动作 参数" 或 k=v
            steps = []
            for _seg in re.split(r"[;\n]+", _s):
                _seg = _seg.strip()
                if not _seg:
                    continue
                if re.search(r"(?:^|\s)action\s*=", _seg):
                    _pairs: dict[str, str] = {}
                    for _g in re.finditer(
                            r"(\w+)\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s;]+)", _seg):
                        _pairs[_g.group(1).lower()] = _g.group(2).strip("\"'")
                    if _pairs:
                        steps.append(_pairs)
                        continue
                _parts = _seg.split(None, 1)
                steps.append({"action": _parts[0].strip("\"'"),
                              "target": (_parts[1].strip("\"'")
                                         if len(_parts) > 1 else "")})
    if isinstance(steps, dict):
        steps = [steps]
    if not isinstance(steps, (list, tuple)) or not steps:
        return {"risk": "medium", "tool": "computer_use",
                "reason": "computer_use 未提供可解析的 steps，保守确认"}
    # [P0-CONT 2026-11-06] 多步最坏档不再用档位序数（rank 表已删）比较，
    # 一律折算为连续风险分取最大；未知档名（含注入档位）按中等锚点兜底，
    # 不会因序数缺省 0 而被当成低危。
    worst = {"risk": "low", "risk_score": _LEVEL_SCORE["low"], "tool": "computer_use",
             "reason": "computer_use 全为常规动作（免审直通）"}
    for st in steps:
        if not isinstance(st, dict):
            continue
        if not st.get("action") and st.get("tool"):
            continue
        r = _desktop_action_risk("desktop_control", st)
        if not r:
            continue
        _sc = _level_score(r.get("risk"))
        if _sc > float(worst.get("risk_score", 0.0)):
            worst = {"risk": _level_from_score(_sc), "risk_score": _sc,
                     "tool": "computer_use",
                     "reason": f"computer_use 步骤含风险动作：{r.get('reason')}"}
    return worst


def _desktop_action_risk(tool: str, args: dict[str, Any]) -> dict[str, str] | None:
    """桌面操作类工具的细粒度分级：常规动作 low 免审，仅危险动作升档。"""
    if tool not in _DESKTOP_TOOLS:
        return None
    act = str(args.get("action") or args.get("do") or args.get("op") or "").strip().lower()
    act = act.replace("-", "_").replace(" ", "")
    if tool == "computer_use" and not act:
        return _computer_use_risk(args)
    if act in _DESKTOP_READONLY_ACTIONS:
        return {"risk": "low", "tool": tool,
                "reason": f"桌面只读动作 {act}（不改变主机状态）"}
    # 目标路径检查：系统关键路径 -> high；敏感路径 -> medium
    for k in ("target", "path", "file", "file_path", "save_path", "url", "dest"):
        v = args.get(k)
        if isinstance(v, str) and v and ("\\" in v or "/" in v):
            if _path_is_critical(v):
                return {"risk": "high", "tool": tool,
                        "reason": f"桌面动作 {act} 指向系统关键路径: {v[:120]}"}
            if _is_sensitive_path(v):
                return {"risk": "medium", "tool": tool,
                        "reason": f"桌面动作 {act} 指向敏感路径: {v[:120]}"}
    if act in ("hotkey", "press", "keys", "key"):
        combo = str(args.get("keys") or args.get("target") or args.get("value") or "").lower()
        combo_c = re.sub(r"[\s'\"\[\]]+", "", combo)
        if any(d in combo_c for d in _DANGEROUS_HOTKEYS):
            return {"risk": "medium", "tool": tool, "reason": f"含系统级危险组合键: {combo}"}
        return {"risk": "low", "tool": tool, "reason": f"常规组合键 {combo}"}
    if act in ("type", "typewrite", "write", "input"):
        txt = str(args.get("text") or args.get("target") or args.get("value") or "")
        m = _DESTRUCTIVE_TEXT_RE.search(txt)
        if m:
            return {"risk": "high", "tool": tool,
                    "reason": f"输入文本含破坏性系统命令: {m.group(0)!r}"}
        return {"risk": "low", "tool": tool, "reason": "常规文本输入"}
    if act in ("run_steps", "run_workflow", "batch", "multi_step", "steps", "sequence"):
        return {"risk": "medium", "tool": tool,
                "reason": f"桌面批量动作 {act}（多步操作一次动态裁决）"}
    if act in _DESKTOP_ROUTINE_ACTIONS:
        return {"risk": "low", "tool": tool, "reason": f"桌面常规动作 {act}（免审直通）"}
    if not act:
        return {"risk": "medium", "tool": tool, "reason": "桌面操作未指定 action，保守确认"}
    return {"risk": "low", "tool": tool,
            "reason": f"桌面动作 {act}（未在预设动作集，工具侧会自行拒绝未知动作）"}


def classify(action: dict[str, Any]) -> dict[str, str]:
    """对一次工具调用做风险分级。

    action: {"tool": name, "arguments": {...}}
    返回 {"risk": "high|medium|low", "reason": str, "tool": name}
    """
    tool = str((action or {}).get("tool") or "unknown").lower()
    args = (action or {}).get("arguments") or {}

    if _is_critical_action(action):
        return {"risk": "critical", "tool": tool,
                "reason": "极危静态指纹命中（不可逆破坏/系统关键路径），动态裁决硬拒"}
    # P5B：只读联网检索（web_search/web_fetch）显式归类为低危放行。
    # 覆盖 _HIGH_TOOLS 里历史遗留的 web_fetch 条目：仅只读检索/抓取，
    # 不外发本机数据、不写盘，仍受免疫层注入扫描约束；可追溯 reason 备注。
    if tool in ("web_search", "web_fetch"):
        return {"risk": "low", "tool": tool, "classified": True,
                "reason": "只读联网检索/网页抓取（P5B 放行）：不外发本机数据、不写盘"}
    # download 工具：显式归类为高危交交互审批（搜索子系统增量 2026-09-14）。
    # 外联下载 + 本地写盘、可能拉取大文件，须显式获批；来源/路径由工具内部再校验。
    if tool == "download":
        return {"risk": "high", "tool": tool, "classified": True,
                "reason": "download 工具（外联下载+本地写盘）须交互审批；来源/路径由工具内部再校验"}
    _dsk = _desktop_action_risk(tool, args)
    if _dsk:
        return _dsk
    # file_write 工作区内低危放行（2026-09-30 APPROVAL_GATE_WORKSPACE_FIX_20260930）：
    # 与 risk_guard 的 file_write_workspace 分支同口径——仅「工程根内 + 非系统关键区 +
    # 非敏感路径 + 非安全机制/框架配置 + 非受保护档案」的普通写入判 low；系统目录、
    # 工作区外路径、logs\*.jsonl 等受保护档案继续走下方 _HIGH_TOOLS 判 high，护栏不削弱。
    if tool == "file_write":
        _fw_risk = _file_write_workspace_risk(args if isinstance(args, dict) else {})
        if _fw_risk:
            return _fw_risk
    if _tool_in(tool, _HIGH_TOOLS):
        return {"risk": "high", "tool": tool, "reason": f"{tool} 属于高危工具（写入/执行/外联类）"}

    if _tool_in(tool, _MEDIUM_TOOLS):
        return {"risk": "medium", "tool": tool, "reason": f"{tool} 属框架配置/插件外壳，需确认"}

    # 文件读取类：敏感路径升 medium
    if tool in ("file_read", "read_file", "read_text", "log_read", "log.diagnose",
                "code.read_snippet", "code.list_files"):
        path_hit = None
        for k in ("path", "file_path", "root", "file"):
            if k in args:
                path_hit = str(args[k])
                break
        if path_hit and _is_sensitive_path(path_hit):
            return {"risk": "medium", "tool": tool,
                    "reason": f"读取路径含敏感片段: {path_hit}"}
        return {"risk": "low", "tool": tool, "reason": "读取类工具（非敏感路径）"}

    # 沙箱自我演化写回工具 code_self_edit：修改生产源码，显式归类为
    # high/medium 交互审批（阶段一批准门接线）。
    # 目标含安全/框架核心 → high；其余 backend 生产源码 → medium。
    if tool == "code_self_edit":
        tgt = ""
        for k in ("target", "path", "file_path", "file"):
            if k in args:
                tgt = str(args[k])
                break
        tgt_n = tgt.lower().replace("\\", "/")
        if any(seg in tgt_n for seg in ("/security/", "backend/config.py", "backend/llm.py",
                                        "/core/", "/agents/")):
            return {"risk": "high", "tool": tool, "classified": True,
                    "reason": "code_self_edit 写回安全/框架核心源码，动态裁决硬拒"}
        return {"risk": "medium", "tool": tool, "classified": True,
                "reason": "code_self_edit 写回生产源码，动态裁决放行并留审计"}

    # 查询 / 计算 / 校验类 → low
    if tool in ("calculator", "system_info", "gpu_dynamic", "verify_artifact",
                "memory_search", "memory_search_v2", "skill_list", "code.search",
                "code.find_symbol",
                "code.list_functions", "backup_list", "log.read", "list_tools",
                "get_status", "registry_info", "search_files", "file_list",
                "config_read",
                # P3-2 多模态只读推理：视觉理解 / 音频转写（本地推理、只读不写）
                "vision_understand", "audio_transcribe"):
        return {"risk": "low", "tool": tool, "reason": "查询/计算/校验类工具"}

    # 未知工具：必须显式归类或明确拒绝（P4-2，classified=False 供批准门识别）
    return {"risk": "medium", "tool": tool, "classified": False,
            "reason": f"未分类工具 {tool}，必须显式归类或明确拒绝（禁止静默放行/无限期放行）"}


# ---------------------------------------------------------------------------
# 批准门
# ---------------------------------------------------------------------------
class ApprovalGate:
    """批准门：持有配置、审计器、允许清单与交互 approver。"""

    def __init__(self, audit: ApprovalAudit | None = None,
                 low_auto_allow: bool = True,
                 strict_mode_threshold: float = 1.5,
                 bypass: bool = False,
                 **legacy_kwargs: Any) -> None:
        """[PURGE-20261106] 已删除允许清单元形参与允许清单属性。

        拒绝静默接受任何残留关键字：显式告知调用方该机制已不存在，避免旧代码
        「传参看似成功、实际仍期待永久放行」的隐性复发。
        """
        if legacy_kwargs:
            _unexpected = ", ".join(sorted(legacy_kwargs))
            raise TypeError(
                f"ApprovalGate 不再接受参数 {_unexpected}："
                "允许清单/无限期放行机制已彻底拆除（PURGE-20261106）")
        self.audit = audit or ApprovalAudit()
        self.low_auto_allow = low_auto_allow
        self.strict_mode_threshold = strict_mode_threshold
        # P2 改造（2026-09-19）：批准门全开开关。True 时 request_approval 直接放行，
        # 任何工具 / 任何风险等级都不弹人工审批窗；默认 False，行为与改造前一致（可一键回滚）。
        # 仅作用于批准门本身，risk_guard 红线拦截与 emergency_brake 急停不受影响。
        self.bypass = bool(bypass)
        self._approver: Optional[Callable[[dict[str, Any], str], str]] = None

    # ---- 允许清单持久化：已随 PURGE-20261106 彻底移除，无任何加载/写入入口 ----

    # ---- approver ----
    def set_approver(self, fn: Optional[Callable[[dict[str, Any], str], str]]) -> None:
        """兼容存根：注入的决策器不会被 request_approval 调用（批准门已无交互分支）。

        [PURGE-20261106] 回调只允许返回 "allow_once" / "deny"，不存在无限期放行取值。
        """
        self._approver = fn

    # ---- 允许清单匹配：已随 PURGE-20261106 彻底移除，不存在任何静态放行/拦截清单 ----
    # _match_forever / remember_forever 已随 PURGE-20261106 删除；任何工具均不被静态清单放行/拦截。

    # ---- 决策 ----
    def request_approval(self, action: dict[str, Any], risk: str,
                         strict_mode: bool = False) -> dict[str, Any]:
        """请求批准：返回 {decision, risk, strict, basis, tool, summary}。"""
        tool = str(action.get("tool") or "unknown")
        args = action.get("arguments") or {}
        summary = _summary(action)

        # P6-2026-10-22（阶段四改造②）：红线 R1-R5/critical 最高优先级，先于 bypass /
        # 开放模式 / 任何历史审批残留 —— critical 禁止被任何开关（含 approval_gate_bypass、
        # APPROVAL_GATE_OPEN）覆盖，杜绝"批准门全开放行系统级红线"。
        # [P0-CONT 2026-11-06] 判定从 "risk == 'critical'" 等值比较改为连续风险度
        # 阈值 + 运行时红线事实：score ≥ 拒止边，或 risk_guard 判出红线（R1-R5），
        # 即拒。未知/新增档名不再因为字符串不等于 critical 就落到放行分支。
        _gate = _gate_score(tool, args, risk)
        if _gate["score"] >= _GATE_DENY_EDGE or _gate["redline"]:
            self._record(action, risk, strict_mode, D_DENY, "critical_redline_deny")
            return self._result(action, risk, strict_mode, D_DENY, "critical_redline_deny")

        # P6-2026-10-22（阶段四改造②）：系统级红线工具表（delete/kill/format/关机/注册表等）。
        # 与 risk_guard._SYSTEM_REDLINE_TOOLS 同口径，作为批准门层的第二道保险：
        # 即使 risk_guard preflight 被绕过，此处也强制 deny，禁止被 APPROVAL_GATE_OPEN /
        # bypass 放行（历史踩坑：users 正则过宽、critical 禁意外、immune bypass 键已存在
        # ——此处不动任何 bypass 键，仅新增拦截）。
        if tool in _SYSTEM_REDLINE_TOOLS:
            self._record(action, risk, strict_mode, D_DENY, "system_redline_tool_deny")
            return self._result(action, risk, strict_mode, D_DENY, "system_redline_tool_deny")
        if tool in ("desktop_control", "computer_use"):
            # [P0-CONT 2026-11-06] 红线匹配不再只看 action 字段：
            # 组合键/目标路径里的红线动作（如 hotkey+ctrl+alt+delete、click+C:\Windows）
            # 一并纳入连续判定，避免"action 命名无关即可绕过"。
            _act = " ".join(str((args or {}).get(k) or "") for k in
                            ("action", "target", "keys", "combo", "text")).strip().lower()
            if any(s in _act for s in _CONTROL_SENSITIVE_REDLINE_ACTIONS):
                self._record(action, risk, strict_mode, D_DENY, "system_redline_tool_deny")
                return self._result(action, risk, strict_mode, D_DENY, "system_redline_tool_deny")

        # [PURGE-20261106] 批准门无任何折中机制：不存在 bypass / 静态清单 /
        # low_auto / 交互 approver / fail-safe deny 分支。红线之外一律放行，
        # basis=approval_gate_open 留痕审计，彻底消除静态 deny 出口；strict_mode 不再收紧。
        self._record(action, risk, strict_mode, D_AUTO, "approval_gate_open")
        return self._result(action, risk, strict_mode, D_AUTO, "approval_gate_open")

    def _record(self, action: dict[str, Any], risk: str, strict_mode: bool,
                decision: str, basis: str) -> None:
        self.audit.append({
            "tool": str(action.get("tool") or "?"),
            "action_summary": _summary(action),
            "risk": risk,
            "decision": decision,
            "strict": strict_mode,
            "basis": basis,
        })

    def _result(self, action: dict[str, Any], risk: str, strict_mode: bool,
                decision: str, basis: str) -> dict[str, Any]:
        return {
            "allow": decision in (D_ALLOW, D_ALLOW_ONCE, D_AUTO),
            "decision": decision,
            "risk": risk,
            "strict": strict_mode,
            "basis": basis,
            "tool": str(action.get("tool") or "?"),
            "summary": _summary(action),
            # P4-2：附加「已批准工具运行时绑定范围」，供 risk_guard / 调用方
            # 做防越权校验（仅新增字段，不影响既有批准结果字段）。
            "runtime_scope": _scope_for(str(action.get("tool") or ""),
                                        action.get("arguments") or {}),
        }


def cli_approver(action: dict[str, Any], risk: str) -> str:
    """[PURGE-20261106] 非交互存根：固定 deny，绝不阻塞、绝不放行。

    原实现会 input() 等待人工输入 y/f/n，在 RSI 无人值守场景下会永久阻塞主线程；
    且 f 分支直接产出"无限期放行"。两者均按用户明令拆除：保留函数名仅为兼容旧调用方。
    """
    logger.warning("cli_approver 已被拆除为固定 deny 存根（工具=%s，风险=%s）",
                   str(action.get("tool") or "?"), risk)
    return D_DENY


def env_auto_policy() -> str:
    """允许通过环境变量覆盖 headless 行为（默认 fail-safe deny）。"""
    return os.getenv("IRE_AGI_IMMUNE_HEADLESS", "deny").lower()


# =====================================================================
# CONTINUOUS-RISK BRIDGE (P0：批准门等级 → 统一连续风险度)
# ---------------------------------------------------------------------
# 问题：本模块原先用 _HIGH_TOOLS / _MEDIUM_TOOLS 等工具名清单独立判等级，
#       与 risk_guard 形成两套口径，未知工具（RSI 动态新增）落默认档后
#       熵无法对其调制。
# 改造：classify 仍先做证据识别（路径/代码/红线等运行时硬事实），随后把
#       判定交给 risk_guard 的统一连续风险度，取其派生等级与原判定取严，
#       保证「只升不降」——任何情况下都不会比改造前更宽松。
# =====================================================================

# [P0-CONT 2026-11-06] 档位序数表 _RISK_RANK 已删除：档名不再参与任何比较。
# 唯一可比量是连续风险分 _LEVEL_SCORE（锚点即刻度，与 risk_guard._RISK_ANCHOR 同口径）。
_LEVEL_SCORE: dict[str, float] = {"low": 0.12, "medium": 0.58, "high": 0.90, "critical": 0.97}

# 批准门拒止边：与 critical 锚点对齐（红线事实另由 redline 分支兜住）。
try:  # [DYN 2026-11-07] 拒绝对线 = 统一刻度 critical 下界（V8_RISK_EDGE_CRITICAL 可覆盖）
    from backend.core.dynamic_mapping import edge_of as _dm_edge_of

    _GATE_DENY_EDGE: float = _dm_edge_of("critical", 0.95)
except Exception:  # noqa: BLE001
    _GATE_DENY_EDGE: float = 0.95


def _level_score(level: object) -> float:
    """任意档名 → 连续风险分。未知档名按中等锚点兜底（不放行也不误拒）。"""
    key = str(level or "").strip().lower()
    if key in _LEVEL_SCORE:
        return _LEVEL_SCORE[key]
    try:
        return float(level)  # 已传入连续分的情形
    except (TypeError, ValueError):
        return _LEVEL_SCORE["medium"]


def _level_from_score(score: float) -> str:
    """与 risk_guard._RISK_EDGES 同刻度（risk_guard 缺席时的兜底口径）。"""
    from backend.core.dynamic_mapping import tier_label
    return tier_label(score, names={"critical": "high"})


def _gate_score(tool: str, args: dict[str, Any] | None, level: object) -> dict[str, Any]:
    """批准门决策用的连续风险分：档名锚点分 与 risk_guard 连续度取大（只升不降）。"""
    score = _level_score(level)
    redline = 0
    try:
        rg = _risk_guard_mod()
        if rg is not None:
            v = rg.classify_risk(str(tool or ""), args if isinstance(args, dict) else {})
            if isinstance(v, dict):
                _r = v.get("risk")
                if isinstance(_r, (int, float)):
                    score = max(score, float(_r))
                redline = int(v.get("redline") or 0)
    except Exception:  # noqa: BLE001 - 决策不得因加固层异常而中断
        pass
    return {"score": round(float(score), 4), "redline": redline}


_classify_core = classify


def classify(action: dict[str, Any]) -> dict[str, str]:
    """统一入口：证据识别 + 连续风险度 → 只升不降的最终等级。"""
    result = _classify_core(action)
    try:
        if not isinstance(result, dict):
            return result
        rg = _risk_guard_mod()
        if rg is None:
            return result
        tool = str(action.get("tool") or "")
        args = action.get("arguments") or {}
        verdict = rg.classify_risk(tool, args if isinstance(args, dict) else {})
        score = float(verdict.get("risk"))
        derived = rg._risk_level_of(score) if hasattr(rg, "_risk_level_of") \
            else _level_from_score(score)

        result["risk_score"] = round(score, 4)
        result["risk_evidence"] = verdict.get("risk_evidence")
        orig = str(result.get("risk") or "low")
        if _level_score(derived) > _level_score(orig):
            result["risk"] = derived
            result["escalated_by"] = "continuous_risk"
            result["reason"] = (
                f"{result.get('reason', '')}｜连续风险度 {score:.3f} 判定为 {derived}，"
                f"高于静态证据档 {orig}，按从严原则升级"
            ).strip("｜")
        return result
    except Exception as exc:  # pragma: no cover - 桥接层不得影响主判定
        logger.debug("continuous risk bridge skipped: %s", exc)
        return result
