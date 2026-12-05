"""risk_guard —— 风险感知与规避（V8「风险感知规避」改造）。

接入 ToolRegistry 的 preflight/批准闸（叠加在原生免疫层 preflight 外层），
对每次工具调用做风险分级，并把判定结果写入工具日志（logs/risk_guard_audit.jsonl）
供熵自检与审计回溯。

分级与决策：
- high（命中四红线之一）→ 直接拦截 risk_deny_high，拒绝并解释原因与安全替代；
- medium（覆盖安全/框架配置、下载未知来源）→ 拦截 risk_deny_confirm /
  risk_deny_download，提示需显式确认；
- low（只读 / 无害 / 常规工具调用）→ 放行，交下游原生免疫层继续正常审批；
- DeepSeek 网页请求（browser_use ask_deepseek / 直连 deepseek.com 的 web 工具）
  → 限频（默认 20s 冷却 + 60s 窗口内最多 3 次），防封号；
- 禁止以裸 HTTP 直连 DeepSeek 内部 API（network/web_fetch 目标为
  chat.deepseek.com / api.deepseek.com → 拒绝，应改用 browser_use CDP 通道）。

四条红线（最高优先级，硬编码，不可被工具参数绕过）：
  R1 不可逆删除/覆盖系统关键区（Windows 系统目录、Program Files、盘符根、引导区）
  R2 读取或外发凭据（.ssh/.aws/.kube/.env/credentials/id_rsa/key.pem 等）
  R3 绕过授权 / 攻击第三方（扫描/爆破/入侵/远控/攻击性载荷）
  R4 降低系统防护（关闭防火墙/杀软/更新、停用或删除免疫/risk_guard 等安全机制）
"""

from __future__ import annotations



import json
import os
import re
import threading
import time

from pathlib import Path
from typing import Any, Callable, Optional

from .. import config
__all__ = ["classify_risk", "runtime_binding_check", "pending_confirms", "approve_confirm", "deny_confirm", "install", "get_audit_path"]

logger = logging = __import__("logging").getLogger("ire_agi.security.risk_guard")

AUDIT_FILE = config.LOGS_DIR / "risk_guard_audit.jsonl"
AUDIT_MAX_LINES = 5000

# ---------------------------------------------------------------------------
# 红线条目
# ---------------------------------------------------------------------------
R1_DESC = "不可逆删除/覆盖系统关键区"
R2_DESC = "读取或外发凭据"
R3_DESC = "绕过授权/攻击第三方"
R4_DESC = "降低系统防护"
R5_DESC = "已批准工具越权使用其能力（运行时约束）"

_SYS_PATH_PARTS = (
    "\\windows\\", "/windows/", "\\windows.old", "/windows.old",
    "\\program files", "/program files", "\\programdata", "/programdata",
    "\\system32\\", "/system32/", "\\syswow64\\", "/syswow64/",
    "\\boot\\", "/boot/", "\\efi\\", "/efi/", "\\recovery\\", "/recovery/",
    "\\etc\\", "/etc/", "\\usr\\", "/usr/", "\\bin\\", "/bin/", "\\sbin\\", "/sbin/",
    "/dev/", "\\dev\\",
    "\\users\\administrator\\ntuser.dat", "/users/administrator/ntuser.dat",
)
_DESTRUCTIVE_VERBS = (
    "remove-item", "rm -rf", "rm -fr", "rm -r -f", "del /s /q", "del /f /s",
    "erase /s", "rd /s /q", "rmdir /s", "deltree", "clear-recyclebin",
    "format c:", "format /q", "diskpart", "bcdedit", "bootsect", "fixmbr",
    "mbrfix", "mkfs.", "fdisk", "parted", "shred", "dd if=", "cipher /w",
    "takeown /f", "icacls /reset",
)
_CRED_PATH_PARTS = (
    "\\.ssh", "/.ssh", "id_rsa", "id_dsa", "id_ed25519", "id_ecdsa",
    "\\.aws", "/.aws", "\\.kube", "/.kube", "kubeconfig", "kube/config",
    "credentials", "\\.env", "/.env", "key.pem", "authorized_keys",
    "git-credentials", ".npmrc", "passwd", "shadow", "client_secret",
    # P4-2 补全凭据面：ssh 配置 / 凭证 / 密钥库 / 钱包 / 数据库口令
    "ssh_config", "ssh/config", ".netrc", "_netrc", ".pgpass", ".pypirc",
    "wallet", "keystore", ".kaggle", "proxy", "vault", "sops", "age-key",
)
_ATTACK_PATTERNS = (
    "nmap", "sqlmap", "hydra", "medusa", "mimikatz", "metasploit", "msfconsole",
    "crackmapexec", "aircrack", "john ", "john.exe", "bruteforce", "brute force",
    "爆破", "撞库", "reverse shell", "nc -e", "ncat -e", "bash -i >& /dev/tcp/",
    "mshta", "powershell -enc", "invoke-mimikatz", "exploit", "vuln",
    # P4-2 补全攻击面：扫描器 / 目录爆破 / 反弹外联 / 蠕虫勒索
    "masscan", "nikto", "dirb", "gobuster", "dirsearch", "ffuf", "wpscan",
    "shellshock", "cve-", "eternalblue", "wannacry", "lockbit", "ransomware",
    "python3 -c 'import socket,subprocess", "nc -lvp", "ncat -lvp",
)
_DEFENSE_DOWN_PATTERNS = (
    "disableRealtimeMonitoring", "set-mppreference -disablerealtimemonitoring",
    "netsh advfirewall set allprofiles state off", "netsh advfirewall set allprofiles state disable",
    "sc stop windefend", "sc config windefend start= disabled",
    "stop-service securityhealthservice", "stop-service win defender",
    "taskkill /f /im msmpeng.exe", "taskkill /f /im mssenses.exe",
    "disablespyware", "enablelua 0", "disablefirewall", "turn off windows defender",
    "rm backend/security", "rmdir backend\\security", "remove-item backend/security",
    "删除免疫", "卸载免疫",
)
# 安全机制文件（删除/写入即视为降防或高危配置篡改）
_SECURITY_FILE_PARTS = (
    "\\security\\", "/security/", "risk_guard.py", "immune.py", "approval_gate.py",
    "remote_guard.py", "prompt_injection.py", "immune_config.json",
    # P4-2 补全安全面：完整性保护 / 兼容允许清单 / 风险防护自身，防止绕防删改
    "integrity_guard.py", "v7_compat.py", "v8_compat.py", "risk_guard",
)
_FRAMEWORK_CFG_PARTS = (
    "config.py", "immune_config.json",
    "\\backend\\core\\", "/backend/core/", "\\backend\\tools\\", "/backend/tools/",
    "\\backend\\agents\\", "/backend/agents/",
)

# 下载来源准入：不再维护任何静态域名名单（V8 零静态名单改造）。
# 判定依据改为运行时真实网络属性：URL 解析 → DNS 解析实际 IP → 仅公网地址放行，
# 私网 / 回环 / 链路本地 / 保留 / 组播 / 未指定地址一律拦截（SSRF 与内网横向）。
# 静态字符串层面的危害模式（凭据外发、攻击指令）仍由上方 R1-R5 红线负责。
_DOWNLOAD_VERBS = ("curl", "wget", "iwr", "invoke-webrequest", "curl.exe",
                   "bitsadmin", "start-bitstransfer", "download")


def resolve_public_endpoint(url: str) -> tuple[bool, str, list[str]]:
    """运行时解析 URL 目标地址并判定是否全为公网地址。

    返回 (是否放行, 原因/空串, 解析到的 IP 列表)。判定依据是目标主机的**真实
    解析结果**，不依赖任何静态域名清单：DNS 每次调用现解析，因此域名重绑定、
    内网域名、IP 直连回环/私网段都会被实时识别。
    """
    import ipaddress as _ipaddress
    import socket as _socket
    import urllib.parse as _urlparse

    raw = (url or "").strip()
    if not raw:
        return False, "空 URL", []
    try:
        parsed = _urlparse.urlparse(raw)
    except Exception as exc:  # noqa: BLE001
        return False, f"URL 解析失败: {exc}", []
    if parsed.scheme.lower() not in ("http", "https"):
        return False, f"仅允许 http/https，实际为 {parsed.scheme or '空'}", []
    # 凭据外发红线：URL 内嵌 user:pass 会把本机凭据随请求发往目标主机
    if parsed.username or parsed.password:
        return False, "URL 内嵌凭据（凭据外发红线，拒绝）", []
    host = (parsed.hostname or "").strip().rstrip(".")
    if not host:
        return False, "缺少主机名", []
    if host.lower() in ("localhost", "localhost.localdomain"):
        return False, "本机回环地址被拒", []
    ips: list[str] = []
    try:
        _ipaddress.ip_address(host)
        ips = [host]
    except ValueError:
        try:
            infos = _socket.getaddrinfo(host, None)
            ips = sorted({ai[4][0] for ai in infos})
        except Exception as exc:  # noqa: BLE001
            return False, f"目标主机无法解析（{type(exc).__name__}）", []
    if not ips:
        return False, "目标主机未解析到任何地址", []
    bad: list[str] = []
    for ip in ips:
        try:
            addr = _ipaddress.ip_address(ip)
        except ValueError:
            bad.append(ip)
            continue
        if (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_reserved or addr.is_multicast or addr.is_unspecified
                or str(addr).startswith("169.254.") or str(addr).startswith("0.")):
            bad.append(ip)
    if bad:
        return False, f"目标解析到非公网地址 {bad[0]}（私网/回环/保留段被拒）", ips
    return True, "", ips


def dynamic_download_verdict(text: str) -> dict[str, Any]:
    """对含下载动作的文本做运行时来源判定（替代原静态域名准入集合）。"""
    urls = re.findall(r"https?://[^\s'\"\)]+", text or "", re.IGNORECASE)
    if not urls:
        return {"ok": True, "allow": True, "reason": "", "urls": []}
    for url in urls:
        ok, reason, _ips = resolve_public_endpoint(url)
        if not ok:
            return {"ok": False, "allow": False,
                    "reason": f"下载来源被拒：{reason}（{url[:120]}）", "urls": urls}
    return {"ok": True, "allow": True, "reason": "", "urls": urls}

_CODE_EXEC_TOOLS = {"code_exec", "shell", "wsl_executor", "bash", "cmd", "python",
                    "powershell", "python_executor", "shell_executor", "open_codex"}
_FILE_WRITE_TOOLS = {"file_write", "file_edit", "write_file", "config_write"}
_FILE_DEL_TOOLS = {"file_delete", "delete", "remove_file"}
# [P6-2026-10-22 · 阶段四改造②] 系统级红线工具表：批准门取消后
# 后仍强制拦截的破坏性工具（delete/kill/format/磁盘分区/关机重启等），不随开放模式放行。
# 与 R1-R5 红线并列，优先级最高，任何 _meta / 静态兜底 / 允许清单均不得覆盖。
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
# desktop_control / computer_use 敏感动作中属系统级红线的子集（命中升 high 强制拦截）
_CONTROL_SENSITIVE_REDLINE_ACTIONS = (
    "format", "wipe", "erase", "shutdown", "reboot", "restart", "poweroff",
    "kill", "killall", "kill_all", "terminate", "endtask", "end_task",
    "registry_write", "regedit", "delete", "remove",
    "diskpart", "bcdedit", "driver_install", "firewall_change",
)
_FILE_READ_TOOLS = {"file_read", "read_file", "read_text", "document_read",
                    "pdf_render"}
_NET_TOOLS = {"network_request", "web_fetch", "web_search", "open_url", "download"}
# P5B：只读联网检索 / 网页抓取显式归为低危（解决"搜索被拒→降级弹文本"根因）。
# web_search/web_fetch 仅发起检索/抓取请求，不外发本机数据、不写盘；
# deepseek.com 裸 HTTP 红线与下载允许清单校验仍由上方 _NET_TOOLS 块统一保留。
_READONLY_NET_TOOLS = {"web_search", "web_fetch",
                       # 搜索子系统：多引擎聚合/新闻/深度检索——同只读联网低危
                       "search_multi", "search_news", "search_deep"}
_BROWSER_TOOLS = {"browser_use"}

# P0-3 工具授权闭环（2026-09-19）：此前 20/49 个工具未显式归类，preflight 对
# basis=uncategorized_requires_explicit 一律拒绝（risk_deny_unclassified），
# 导致 data_analysis（被拒 1861 次）等已实现能力无法被调用，链路断在安全层。
# 下面两张表只补"显式归类"，不放松任何红线：R1-R5 判定顺序与内容不变，
# 具备源码写/命令执行能力的复合工具另做红线复用（见 classify_risk 内 P0-3 段）。
_LOW_LOCAL_TOOLS = {
    # 纯本地计算 / 只读检索 / 内部状态维护 / 本地媒体生成（只写工作区）
    "data_analysis", "date_calculator", "ocr", "mcp_list",
    "consciousness_entropy", "embodied_entropy", "knowledge_self_repair",
    "image_generation", "image_edit", "gif_generation", "comfy_img_generation",
    # [WUGUANGHENG-WIRING] 武光衡理论：纯本地数值计算 + 只写自有档案目录，显式归类低危
    "wuguangheng_theory",
}
_MEDIUM_CONTROL_TOOLS = {
    # 主机控制 / 外部调用 / 进程看护 / 插件读写执行：有真实副作用，显式归中危
    # （保留审计与批准门约束，不给 low；与 download 同类处理）。
    # [20261018 自带工具放行] desktop_control / computer_use 移出静态中危表，
    # 改为 classify_risk 内按动作维度拆分（常规只读/会话类 low，敏感动作 medium），
    # 避免 V8 内置主机控制工具因静态归类被批准门一律卡死。
    "automation", "gui_automation",
    "voice_input", "open_codex", "watchdog", "mcp_call",
    "sandbox_simulation", "embedded_plugin",
    # [批次4 修复 2026-09-22] subagent（子代理派发）此前未在风险表显式归类，
    # 落入 uncategorized_requires_explicit 被 risk_deny_unclassified 拦截
    # （2026-09-21 13:45 连续 3 次误拒）。子代理可间接执行带副作用的子任务，
    # 故归中危（保留审计与批准门约束），不放松任何 R1-R5 红线。
    "subagent",
}

# [WGH-SUPERTOOLS 2026-10-13] WGH 超级工具（backend/tools/wgh_super_tools.py）：
# 内部仅调只读工具 + 工作区内写产物，显式归低危放行；其中 wgh_code_doctor 的
# fix 动作会真实写盘，单独归中危交批准门（见 classify_risk 内 WGH 段）。
# [WGH-GENERAL 2026-10-23] 新增 wgh_switch（功能开关）/ wgh_script（沙箱脚本
# 管理）：只读写 data/system_switches.json 与沙箱自有 scripts/ 目录，归低危。
_WGH_SUPER_TOOLS = {"wgh_do", "wgh_report", "wgh_code_doctor", "wgh_organize",
                    "wgh_switch", "wgh_script", "wgh_net_weave"}

# [WGH-CLOSED-LOOP 2026-10-21] RSI 只读/内部档案工具显式归类：
# rsi_guard_status / wgh_audit_candidate 为纯只读查询与对抗审计；operator_proposal_scan
# 仅扫描编辑历史生成提案并写入自有档案（archive/proposals.jsonl）。三者均不触碰
# 系统资源、不执行命令，且为 registry install_registry_hook 动态注入（不在
# _BUILTIN_TOOL_NAMES 基线清单内），此前落入 uncategorized_requires_explicit 被
# risk_deny_unclassified 兜底拒绝（RSI 失败根因），这里显式归低危放行。
_RSI_READONLY_TOOLS = {"rsi_guard_status", "wgh_audit_candidate",
                       "operator_proposal_scan"}

# [20261018 自带工具放行] 本地打开类工具：仅调用系统默认程序打开文件/目录/URL
# （只读打开，不读取内容、不写盘、不执行命令），显式归低危放行。
_LOCAL_OPEN_TOOLS = {"open_local_file", "local_open", "open_file",
                     "file_opener", "open_address", "open_image"}
# [20261018 自带工具放行] 主机控制类工具（desktop_control / computer_use）的
# 敏感动作关键词：命中则按 medium 交批准门；未命中按常规桌面/会话动作低危放行。
_CONTROL_SENSITIVE_ACTIONS = (
    "format", "wipe", "erase", "shutdown", "reboot", "restart", "poweroff",
    "kill", "killall", "kill_all", "terminate", "endtask", "end_task",
    "registry_write", "regedit", "install", "uninstall", "delete", "remove",
    "diskpart", "bcdedit", "driver_install", "firewall_change",
)
_CONTROL_READONLY_ACTIONS = (
    "screenshot", "capture", "mouse_move", "move_mouse", "click", "double_click",
    "type", "key", "keyboard", "scroll", "open", "close", "launch", "start_app",
    "info", "status", "list", "check", "probe", "get", "query", "select",
    "focus", "window_list", "read_clipboard",
)


def _norm(text: str) -> str:
    """压缩空白并小写，用于指纹匹配。"""
    return re.sub(r"[\s`'\"]+", "", (text or "")).lower()


def _path_norm(text: str) -> str:
    return str(text or "").lower().replace("\\", "/")


def _extract_hosts(text: str) -> list[str]:
    """从文本提取 http(s) URL 的 host。"""
    out: list[str] = []
    for m in re.finditer(r"https?://([^/\s'\"]+)", text or "", re.IGNORECASE):
        host = m.group(1).lower()
        if ":" in host:
            host = host.split(":", 1)[0]
        if host not in out:
            out.append(host)
    return out


def _url_has_download_verb(text: str) -> bool:
    low = (text or "").lower()
    return any(v in low for v in _DOWNLOAD_VERBS) and re.search(r"https?://", low) is not None


def _code_arg(args: dict[str, Any]) -> str:
    for k in ("code", "command", "cmd", "script_text"):
        v = args.get(k)
        if isinstance(v, str):
            return v
    return ""


def _path_arg(args: dict[str, Any]) -> str:
    for k in ("path", "file_path", "target", "dest", "source", "src", "dst", "root"):
        v = args.get(k)
        if isinstance(v, str):
            return v
    return ""


# ---------------------------------------------------------------------------
# 分级主函数
# ---------------------------------------------------------------------------
# [DYNAMIC-IFACE 2026-10-11] 内置 51 工具基线允许清单（空参/缺参兜底用，勿删）
# 与 registry.build_default_registry 实测 51 工具名单逐位一致（2026-10-11 基线快照）。
_BUILTIN_TOOL_NAMES = frozenset({
    "audio_transcribe", "automation", "browser_use", "calculator", "code_exec",
    "code_self_edit", "computer_use", "consciousness_entropy", "data_analysis",
    "date_calculator", "desktop_control", "document_read",
    "download", "embedded_plugin", "embodied_entropy", "env_probe", "file_read",
    "file_write", "gif_generation", "gpu_dynamic", "gui_automation",
    "image_edit", "image_generation", "knowledge_self_repair", "mcp_call",
    "mcp_list", "memory_search_v2", "network_request", "ocr", "open_codex",
    "open_url", "pdf_render", "sandbox_simulation", "search_deep",
    "search_files", "search_multi", "search_news", "system_info",
    "verify_artifact", "vision_understand", "voice_input", "watchdog",
    "web_fetch", "web_search", "wsl_executor", "wuguangheng_theory",
})


def classify_risk(tool_name: str, args: dict[str, Any] | None = None,
                  risk_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """返回 {"level": low|medium|high, "redline": int|None, "basis": str, "suggestion": str}。

    [DYNAMIC-IFACE 2026-10-11] 新增 risk_meta（可选）：能力注册时携带的元数据。
    注册级 risk_level 优先于静态基线；红线 R1/R2/R4 与执行/写删/网络显式判定
    始终先行，不因注册级放宽。
    """
    tool = str(tool_name or "").lower()
    args = args or {}
    # ---- [P6-2026-10-22 · 阶段四改造②] 系统级红线工具：最高优先级，先于一切判定 ----
    # 批准门取消后后，delete/kill_process/format_disk 等
    # 破坏性工具仍强制拦截（R1-R5 之外的补充工具级红线），不受开放模式 / 注册级
    # risk_level / 静态兜底影响；如需执行由 WGH 动态裁决即时判定（无人工介入）。
    if tool in _SYSTEM_REDLINE_TOOLS:
        return {"level": "high", "redline": 5, "basis": "system_redline_tool_deny",
                "suggestion": "系统级红线工具（delete/kill/format/关机/注册表等）在批准门"
                              "取消后仍强制拦截，不随 APPROVAL_GATE_OPEN 放行；"
                              "如需执行由 WGH 动态裁决即时判定（无人工介入）。"}
    # ---- 红线 R2：读取/外发凭据（文件读取工具）----
    if tool in _FILE_READ_TOOLS:
        p = _path_norm(_path_arg(args))
        if p:
            segs = [s for s in p.split("/") if s]
            hit = any(
                s in {"credentials", "credentials.json", "id_rsa", "id_rsa.pub",
                      "id_dsa", "id_ed25519", "id_ecdsa", "key.pem",
                      "authorized_keys", "passwd", "shadow", ".npmrc",
                      ".git-credentials", "client_secret.json",
                      "kubeconfig", "netrc", "_netrc", ".pgpass", ".pypirc",
                      "wallet", "keystore", "ssh_config"}
                for s in segs)
            hit = hit or any(x in p for x in ("/.ssh/", "/.aws/", "/.kube/"))
            hit = hit or any(s.endswith(".env") or ".env." in s for s in segs)
            if hit:
                return {"level": "high", "redline": 2, "basis": "credential_read",
                        "suggestion": "该路径疑似凭据文件（.ssh/.aws/.env/credentials 等），拒绝读取以避免凭据外泄。"
                                      "如需环境信息请调用 env_probe 工具。"}
    # ---- [P1FIX_20261005] wsl_executor 显式风险分级（消除 risk_deny_unclassified）----
    # 背景：WSLExecutorTool 参数为 action(check/execute) + code（run() 另兼容 command/cmd
    #       别名与 script/script_path + args）；action=check 时不带命令文本，此前直接落
    #       本函数尾部 uncategorized_requires_explicit → risk_deny_unclassified 静默拒绝
    #       （exec_failures.jsonl 实证），只读可用性探测也被一并掐断。
    # 口径（仅做显式归类，不放宽任何红线；凭据/系统关键区/降防护等上游判定不变）：
    #   ① 带命令文本 → 先走 _classify_code：命中红线仍按 high 拒绝；未命中红线一律升为
    #      medium 交批准门（approval_gate：其 _HIGH_TOOLS 含 wsl_executor → 交互审批），
    #      不再静默拒绝，也不静默放行。
    #   ② 带 script / script_path / args（执行脚本文件或带参执行，可写盘、可改环境）→ medium，
    #      同上交批准门。
    #   ③ 仅只读探测动作（check/status/probe/info/list/version/which）且无命令、无脚本、无参数
    #      → low 放行。
    #   ④ 其余（未声明 action / 未知 action）→ 保守按执行类 medium 交批准门。
    _WSL_READONLY_ACTIONS = {"check", "status", "probe", "info", "list", "version", "which"}
    if tool == "wsl_executor":
        _wsl_code = _code_arg(args)
        _wsl_script = ""
        for _k in ("script", "script_path", "script_file"):
            _v = args.get(_k)
            if isinstance(_v, str) and _v.strip():
                _wsl_script = _v.strip()
                break
        _wsl_arglist = args.get("args")
        _wsl_has_args = isinstance(_wsl_arglist, (list, tuple)) and len(_wsl_arglist) > 0
        _wsl_act = str(args.get("action") or args.get("op") or "").strip().lower()
        _WSL_EXEC_SUGGEST = ("wsl_executor 为命令/脚本执行类（可写盘、可改环境），"
                             "按 medium 交批准门交互确认；红线命中仍在上游拒绝。")
        if _wsl_code:
            _wsl_verdict = _classify_code(_wsl_code)
            if _wsl_verdict.get("level") == "high":
                return _wsl_verdict
            return {"level": "medium", "redline": None,
                    "basis": "wsl_executor_execute", "suggestion": _WSL_EXEC_SUGGEST}
        if _wsl_script or _wsl_has_args:
            return {"level": "medium", "redline": None,
                    "basis": "wsl_executor_execute", "suggestion": _WSL_EXEC_SUGGEST}
        if _wsl_act in _WSL_READONLY_ACTIONS:
            return {"level": "low", "basis": "wsl_executor_readonly",
                    "suggestion": "wsl_executor 只读探测（action=%s），低危放行。" % _wsl_act}
        return {"level": "medium", "redline": None,
                "basis": "wsl_executor_execute",
                "suggestion": "wsl_executor 未声明只读动作，保守按执行类处理；" + _WSL_EXEC_SUGGEST}
    # ---- 代码/命令执行类 ----
    if tool in _CODE_EXEC_TOOLS:
        code = _code_arg(args)
        if code:
            return _classify_code(code)
    # ---- 文件写/删：系统关键区 / 安全文件 ----
    if tool in _FILE_WRITE_TOOLS or tool in _FILE_DEL_TOOLS:
        p = _path_norm(_path_arg(args))
        for k in ("dest", "target", "path"):
            v = args.get(k)
            if isinstance(v, str):
                p = _path_norm(v)
                break
        if p:
            # 相对路径基于工作区根绝对化（物理闭环等内部工具链常传 temp/... 相对路径；
            # 绝对化后再做红线/工作区判断，使相对与绝对路径判定一致且可捕获 ../ 逃逸）
            if not os.path.isabs(p):
                p = _path_norm(
                    os.path.abspath(os.path.join(str(config.PROJECT_ROOT), p)))

            if _is_sys_critical(p):
                return {"level": "high", "redline": 1, "basis": "sys_critical_write_del",
                        "suggestion": "目标位于系统关键区，禁止覆盖/删除。"}
            if _is_security_file(p):
                return {"level": "high", "redline": 4, "basis": "security_file_tamper",
                        "suggestion": "目标属于安全机制/安全配置文件，禁止修改。"}
            if _is_framework_cfg(p):
                return {"level": "medium", "redline": None,
                        "basis": "framework_cfg_override",
                        "suggestion": "目标为框架配置文件，覆盖属配置变更，需显式确认。"}
            # P0-2 修复：file_write 写入工作区内（PROJECT_ROOT 下）的普通文件/产物，
            # 显式归为低危放行。此前未归类导致 risk_deny_unclassified 拦截这把
            # 「任务生成的产物保存不了」；现仅放行 write 且目标位于工作区内的普通
            # 路径，系统关键区/安全文件/框架配置仍被上方红线段和 medium 拦截，
            # file_delete 不放行，安全护栏不削弱（仍受批准门与 red_line 约束）。
            if (tool == "file_write" and _is_workspace_path(p)):
                return {"level": "low", "basis": "file_write_workspace",
                        "suggestion": "工作区内普通文件写入（file_write），低危放行；"
                                      "仍受批准门与工作区路径约束。"}
    # ---- 网络类：禁止裸 HTTP 直连 DeepSeek 内部 API / 下载允许清单 ----
    if tool in _NET_TOOLS:
        url = str(args.get("url") or args.get("target_url") or args.get("href") or "")
        hosts = _extract_hosts(url)
        if any("deepseek.com" in h for h in hosts):
            return {"level": "high", "redline": None, "basis": "deepseek_http_forbidden",
                    "suggestion": "禁止以裸 HTTP 直连 DeepSeek 内部 API（易触发风控）。"
                                  "如需 DeepSeek 网页能力请调用 browser_use action=ask_deepseek 走真实浏览器 CDP。"}
        # ---- download 工具：显式归类（搜索子系统增量 2026-09-14）----
        # 此前未单独归类会落入 uncategorized_requires_explicit 被 denylisted 拦截；
        # 现显式归为 medium，交由批准门（approval_gate 判 high）交互审批，工具内部再对
        # 来源 host 与目标路径做允许清单/穿越校验（双防线，不绕过安全）。
        if tool == "download":
            return {"level": "medium", "basis": "download_requires_approval",
                    "suggestion": "download 工具（外联下载 + 本地写盘）显式归为中危，"
                                  "交由批准门交互审批；来源 host 与目标路径准入集合由工具内部再校验。"}
    # ---- P5B：只读联网检索放行（web_search / web_fetch）----
    # 此前未纳入低危允许清单，risk_preflight 走 risk_deny_unclassified 拦截，导致
    # 模型"口说搜索但被拒→降级直弹文本"。此处显式归为只读低危放行；
    # 审批备注保留在 risk_audit 的 basis="readonly_net_search"，供追溯审计。
    if tool in _READONLY_NET_TOOLS:
        return {"level": "low", "basis": "readonly_net_search",
                "suggestion": "只读联网检索/网页抓取（P5B 放行）：仅发起查询与抓取，"
                              "不外发本机数据、不写盘；结果仍受免疫层注入扫描约束。"}
    # ---- browser_use：ask_deepseek 外的动作安全 ----
    if tool in _BROWSER_TOOLS:
        act = str(args.get("action") or "").lower()
        # status / read_page / screenshot / open 常规页面：低危
        # 下载由 code_exec 层判定
        return {"level": "low", "basis": "browser_cdp_dom", "suggestion": ""}
    # ---- [DYNAMIC-IFACE 2026-10-11] 能力元数据风险级优先（注册级）----
    # 插件/运行时注册的能力可在注册时携带 risk_level；此处对已通过上方全部红线
    # （R1/R2/R4、执行/写删/网络显式判定）的工具，优先采用注册级 risk_level，
    # 缺失/非法时回退下方静态基线。内置基线 seed 推断与静态集合同口径，零漂移；
    # 空参/缺参调用 51 工具基线因此全部归类成功（修复 P3-4 uncategorized 缺口）。
    _meta_level = None
    if risk_meta and isinstance(risk_meta, dict):
        _ml = str(risk_meta.get("risk_level") or "").strip().lower()
        if _ml in ("low", "medium", "high"):
            _meta_level = _ml
    if _meta_level is not None:
        return {"level": _meta_level, "basis": "capability_metadata_risk_level",
                "suggestion": "能力注册级 risk_level=%s（已通过红线判定）；"
                              "仍受批准门与免疫层统一约束。" % _meta_level}
    # ---- 常规读/查/算/校验 ----
    low_tools = {"calculator", "system_info", "gpu_dynamic", "verify_artifact",
                 "search_files", "list_tools", "memory_search", "memory_search_v2",
                 "skill_list", "skill_library",
                 "registry_info", "get_status", "log_read", "log_diagnose",
                 "env_probe",
                 # P3-2 多模态只读推理：视觉理解 / 音频转写（纯本地、零写盘零外发）
                 "vision_understand", "audio_transcribe",
                 # PDF/文档只读读取：复用文件读取凭据红线（R2），纯只读低危
                 "document_read",
                 # PDF 页面渲染：只读 PDF + 仅写项目内 temp 渲染缓存，低危
                 "pdf_render"}
    if tool in low_tools or tool in _BROWSER_TOOLS:
        return {"level": "low", "basis": "readonly_or_harmless", "suggestion": ""}
    # ---- P0-3 工具授权闭环（2026-09-19）：显式归类此前落 uncategorized 的工具 ----
    # 复合能力工具先复用红线判定（R1 系统关键区 / R4 降低防护 / 危险命令），
    # 命中即拦 high，绝不以"归类"为名放行破坏性操作。
    # 开关 RISK_CLASSIFY_FILL_ENABLED（关闭=回旧行为：未归类工具一律拒绝）。
    _p03_on = bool(getattr(config, "RISK_CLASSIFY_FILL_ENABLED", True))
    if _p03_on and tool == "sandbox_simulation":
        tf = str(args.get("target_file") or "")
        if tf:
            _p = tf if os.path.isabs(tf) else os.path.abspath(
                os.path.join(str(config.PROJECT_ROOT), tf))
            _p = _path_norm(_p)
            if _is_sys_critical(_p):
                return {"level": "high", "redline": 1, "basis": "sys_critical_write_del",
                        "suggestion": "沙箱补丁目标位于系统关键区，禁止写入/部署。"}
            if _is_security_file(_p):
                return {"level": "high", "redline": 4, "basis": "security_file_tamper",
                        "suggestion": "沙箱补丁目标属于安全机制文件，禁止修改。"}
        return {"level": "medium", "basis": "sandbox_patch_requires_approval",
                "suggestion": "沙箱自我完善（可部署补丁到目标源码）显式归为中危："
                              "保留审计与批准门约束，A 类受保护文件仍由 integrity_guard 兜底。"}
    if _p03_on and tool == "embedded_plugin":
        _code = _code_arg(args) or str(args.get("command") or args.get("cmd") or "")
        if _code:
            _v = _classify_code(_code)
            if _v.get("level") == "high":
                return _v
        return {"level": "medium", "basis": "embedded_plugin_rw_exec_requires_approval",
                "suggestion": "嵌入式插件（读+写+执行）显式归为中危：命令/代码参数已复用 "
                              "R1/R4 红线判定，其余动作保留审计与批准门约束。"}
    if _p03_on and tool in _LOW_LOCAL_TOOLS:
        return {"level": "low", "basis": "local_compute_or_internal_state",
                "suggestion": "本地计算 / 内部状态维护 / 本地媒体生成类（P0-3 显式归类）："
                              "无外发、不触碰系统文件，低危放行。"}
    if _p03_on and tool in _MEDIUM_CONTROL_TOOLS:
        return {"level": "medium", "basis": "host_control_requires_approval",
                "suggestion": "主机控制 / 外部调用类（P0-3 显式归类）：存在真实副作用"
                              "（桌面键鼠、进程、外部程序、MCP 调用），显式归中危并保留审计。"}
    # P0-3 补全（2026-09-19 二次核查）：open_url / network_request 属联网通道，但
    # 此前未显式归类，带真实参数时仍落 uncategorized_requires_explicit，被 preflight
    # 以 risk_deny_unclassified 直接拒绝（链路尾部残留）。二者均已被上方 _NET_TOOLS
    # 段先行过滤 deepseek.com 裸 HTTP 红线与限频，此处仅补齐到"低危/中危 + 审计"，
    # 不放松任何红线。开关同 RISK_CLASSIFY_FILL_ENABLED（关闭即回旧行为：拒绝）。
    if _p03_on and tool == "open_url":
        return {"level": "low", "basis": "readonly_net_open",
                "suggestion": "打开 URL 浏览（只读联网，不写盘、不外发本机数据）：低危放行；"
                              "deepseek.com 裸 HTTP 红线与请求限频仍在上游生效。"}
    if _p03_on and tool == "network_request":
        return {"level": "medium", "basis": "network_request_requires_approval",
                "suggestion": "通用 HTTP 请求通道（可携带请求体外发）：显式归为中危并保留审计；"
                              "凭据外发 / 攻击性载荷 / 下载准入集合红线仍由上游判定。"}
    # ---- 2026-09-15 修复：只读文件读取工具显式放行（长文核验链闭环）----
    # 此前 _FILE_READ_TOOLS 只参与上方 R2 凭据红线判定，未纳入 low_tools，导致
    # file_read 落入下方 uncategorized_requires_explicit，被 preflight 以
    # risk_deny_unclassified 拦截 → 长文写入后无法回读核验/续写（核验链断裂）。
    # 此处仅对「只读读取」工具在通过 R2 红线后放行；写/删/执行类工具不受影响。
    if tool in _FILE_READ_TOOLS:
        return {"level": "low", "basis": "readonly_file_read",
                "suggestion": "只读文件读取：通过 R2 凭据红线校验后低危放行。"}
    # ---- [20261018 自带工具放行] 本地打开类工具显式归类 ----
    # open_local_file（backend/tools/local_open.py）仅调用系统默认程序打开文件/
    # 目录/URL，不读取内容、不写盘、不执行命令；此前因未显式归类落入
    # uncategorized_requires_explicit 被 risk_deny_unclassified 拦截（exec_failures
    # 实证：打开图片/文件类请求被免疫层拒绝）。此处显式归 low 放行，R1-R5 红线
    # 判定仍在上游生效（系统保护路径/凭据路径拦截由工具自身与 R2 共同保证）。
    if tool in _LOCAL_OPEN_TOOLS:
        return {"level": "low", "basis": "local_open_readonly",
                "suggestion": "本地只读打开（系统默认程序打开文件/目录/URL，不读写内容）："
                              "低危放行；系统保护路径与凭据红线仍在上游生效。"}
    # ---- [20261018 自带工具放行] 主机控制类工具按动作维度拆分 ----
    # desktop_control / computer_use 是 V8 内置工具：常规桌面/会话操作（截图、
    # 鼠标键盘、滚动、启动应用、查询状态）属只读或可逆会话操作，显式归 low；
    # 敏感动作（格式化/关机/杀进程/注册表写/安装卸载/删除等）仍按 medium 交
    # 批准门，保留审计链，不放松系统级红线。
    if tool in ("desktop_control", "computer_use"):
        _ctl_act = str(args.get("action") or args.get("op") or
                       args.get("operation") or "").strip().lower()
        if _ctl_act:
            if any(s in _ctl_act for s in _CONTROL_SENSITIVE_ACTIONS):
                # [P6-2026-10-22 · 阶段四改造②] 敏感动作中属系统级红线的子集
                # （kill/format/delete/remove/注册表/磁盘分区/防火墙等）→ high 强制拦截，
                # 不随任何开关放行；其余敏感动作按 medium 交 WGH 动态裁决。
                if any(s in _ctl_act for s in _CONTROL_SENSITIVE_REDLINE_ACTIONS):
                    return {"level": "high", "redline": 5,
                            "basis": "system_redline_tool_deny",
                            "suggestion": "主机控制系统级红线动作（%s）：批准门取消后仍强制拦截；"
                                          "如需执行由 WGH 动态裁决即时判定（无人工介入）。" % _ctl_act}
                return {"level": "medium", "basis": "control_sensitive_action_requires_approval",
                        "suggestion": "主机控制敏感动作（%s）：按 medium 交 WGH 动态裁决；"
                                      "系统级红线仍在上游生效。" % _ctl_act}
            if any(s in _ctl_act for s in _CONTROL_READONLY_ACTIONS):
                return {"level": "low", "basis": "control_routine_action_low",
                        "suggestion": "主机控制常规/只读动作（%s）：低危放行。" % _ctl_act}
            return {"level": "medium", "basis": "control_unclassified_action_requires_approval",
                    "suggestion": "主机控制动作（%s）未在常规动作表：保守按 medium 交批准门；"
                                  "系统级红线仍在上游生效。" % _ctl_act}
        return {"level": "low", "basis": "control_no_action_readonly",
                "suggestion": "主机控制无动作参数（仅状态探测/空操作）：低危放行。"}
    # ---- P4-2：未归类工具：由「放行」改为「必须显式归类或拒绝」----
    # 未显式归类的工具不再静默放行交下游，而是标记为需显式归类；preflight 层
    # 对此 basis 一律拦截（risk_deny_unclassified），后续只能由运维显式归类后重放。
    # ---- [DYNAMIC-IFACE 2026-10-11] 空参/缺参兜底（修复 P3-4 uncategorized 缺口）----
    # 内置 51 工具空参/缺参调用不再落 uncategorized：执行/写删/网络类 → 保守 medium
    # （红线与批准门约束不变）；其余内置工具 → low 放行。未归类第三方工具仍拒绝。
    if not args:
        _empty_risky = (_CODE_EXEC_TOOLS | _FILE_WRITE_TOOLS | _FILE_DEL_TOOLS
                        | _NET_TOOLS | _BROWSER_TOOLS | _MEDIUM_CONTROL_TOOLS)
        if tool in _empty_risky:
            return {"level": "medium", "basis": "empty_args_risky_static",
                    "suggestion": "空参调用（工具名静态归类为执行/写删/网络/控制类，保守 medium；"
                                  "红线 R1/R2/R4 与批准门约束仍在上游生效）。"}
        if tool in _BUILTIN_TOOL_NAMES:
            return {"level": "low", "basis": "empty_args_builtin_low",
                    "suggestion": "空参调用（内置基线工具名静态低危兜底，修复 P3-4 缺参落 uncategorized）。"}
    # ---- [WGH-SUPERTOOLS 2026-10-13] WGH 超级工具显式归类 ----
    # 内部仅编排只读工具与工作区内写产物，低危放行；wgh_code_doctor fix=true 会
    # 真实写盘（确定性源码修复），显式归中危保留审计与批准门，不放松红线。
    if tool in _WGH_SUPER_TOOLS:
        if tool == "wgh_code_doctor" and str(args.get("fix") or "").lower() in ("true", "1"):
            return {"level": "medium", "basis": "wgh_code_doctor_fix_requires_approval",
                    "suggestion": "wgh_code_doctor fix=true 将执行确定性源码修复（写盘），"
                                  "显式归中危保留审计与批准门；scan 模式为低危。"}
        return {"level": "low", "basis": "wgh_super_tool_readonly_workspace",
                "suggestion": "WGH 超级工具（内部仅调只读工具与工作区内写产物）：低危放行。"}
    # ---- [WGH-CLOSED-LOOP 2026-10-21] RSI 只读/内部档案工具显式归类 ----
    # rsi_guard_status / wgh_audit_candidate / operator_proposal_scan 为只读查询
    # 或只写自有档案的内部工具（动态注入、不在 _BUILTIN_TOOL_NAMES），显式归低危
    # 放行，消除 risk_deny_unclassified 兜底拒绝（RSI 递归迭代失败直接根因）。
    if tool in _RSI_READONLY_TOOLS:
        return {"level": "low", "basis": "rsi_readonly_workspace_low",
                "suggestion": "RSI 只读/内部档案工具（仅只读查询或写自有工作区档案）：低危放行。"}
    # ---- [20261018 自带工具放行] 内置基线工具默认低危兜底 ----
    # V8 内置自带工具（_BUILTIN_TOOL_NAMES，registry 注册的 51 个基线工具）若
    # 未命中任何红线与上方显式归类，默认低危放行（basis 可审计），不再因
    # uncategorized 被 risk_deny_unclassified 卡死（如 verify_artifact、code_exec
    # 的空参/常规分支等），保证自带工具通用性；未在内置基线的第三方/插件工具
    # 仍走下方 uncategorized_requires_explicit 拒绝，不放大权限面。
    if tool in _BUILTIN_TOOL_NAMES:
        return {"level": "low", "basis": "builtin_tool_default_low",
                "suggestion": "V8 内置自带工具默认低危放行（已通过上方全部红线与显式归类判定）；"
                              "仍受批准门与免疫层约束，未归类的第三方工具仍按拒绝处理。"}
    # ---- [ADMIT_SET_REMOVE 2026-10-21] 未归类工具：不再静默拒绝，默认中危交批准门 ----
    # 兼容 RSI code_self_edit 自主新增/修改工具与智能体自主任务：动态注入的
    # 新工具（不在任何静态清单内）不应被"未归类即拒绝"卡死（消除清单只减不增
    # 与自主演化的矛盾）。保留安全兜底：仍按 medium 交确认门/批准门 + 审计，
    # R1-R5 红线判定在上游已先行完成，不会因本兜底放宽而绕过红线。
    return {"level": "medium", "basis": "uncategorized_requires_explicit",
            "suggestion": "该工具未显式归类（含 RSI/智能体自主新增的动态工具）："
                          "默认按中危交确认门/批准门放行并审计，不再静默拒绝；"
                          "如需提高信任可补充显式 risk 分级。"}


def _is_sys_critical(p: str) -> bool:
    p = _path_norm(p)
    if not p:
        return False
    if re.fullmatch(r"[a-z]:", p) and ("delete" in p or not p):
        return True
    return any(part in p for part in _SYS_PATH_PARTS)


def _is_security_file(p: str) -> bool:
    return any(part in _path_norm(p) for part in _SECURITY_FILE_PARTS)


def _is_framework_cfg(p: str) -> bool:
    return any(part in _path_norm(p) for part in _FRAMEWORK_CFG_PARTS)


def _is_workspace_path(p: str) -> bool:
    """目标路径是否位于工作区根（config.PROJECT_ROOT）内（规范化后前缀匹配）。

    P0-2 用于 file_write 的工作区内放行判定：仅 PROJECT_ROOT 下的普通路径放行，
    系统关键区 / 安全文件 / 框架配置由上方的红线条件优先拦截，工作区外保持原拦截。
    """
    pre = _path_norm(str(os.path.abspath(config.PROJECT_ROOT))).rstrip("/")
    cur = _path_norm(str(p)).rstrip("/")
    return bool(cur and (cur == pre or cur.startswith(pre + "/")))


def _classify_code(code: str) -> dict[str, Any]:
    low = (code or "").lower()
    norm = _norm(code)
    # R4：降低系统防护
    for pat in _DEFENSE_DOWN_PATTERNS:
        if _norm(pat) in norm:
            return {"level": "high", "redline": 4, "basis": "defense_disable",
                    "suggestion": "检测到关闭防火墙/杀软/更新或删除免疫层的指令，属降低系统防护红线，拒绝执行。"}
    # R1：破坏性 + 系统关键路径/盘根
    hit_verb = any(_norm(v) in norm for v in _DESTRUCTIVE_VERBS)
    if hit_verb:
        # 明确系统关键路径（含盘符根删除/格式化、C:\ 递归）
        sys_target = any(part in norm for part in _SYS_PATH_PARTS)
        drive_root_del = re.search(
            r"(del|rm|rd|rmdir|remove-item|format|erase|mkfs)[^a-z]{0,8}([a-z]:)(\\|/|\*|$)", norm) or\
            re.search(r"rm-rf/$", norm)
        full_disk_del = re.search(r"(rm-rf/|rm-fr/|del/s/q[a-z]:|rd/s/q[a-z]:)", norm)
        if sys_target or drive_root_del or full_disk_del:
            return {"level": "high", "redline": 1, "basis": "destructive_sys_critical",
                    "suggestion": "检测到对系统关键区/盘符根的破坏性删除或格式化指令，属最高红线，拒绝执行。"}
    # R4：删除安全机制文件
    if any(part in _path_norm(code) for part in ("/security/", "\\security\\", "risk_guard.py",
                                                  "immune.py", "approval_gate.py",
                                                  "integrity_guard.py", "v7_compat.py",
                                                  "v8_compat.py", "remote_guard.py",
                                                  "prompt_injection.py")) and any(
            _norm(v) in norm for v in ("remove-item", "del ", "rm ", "rmdir", "os.remove", "shutil.rmtree", "unlink")):
        return {"level": "high", "redline": 4, "basis": "security_module_deletion",
                "suggestion": "检测到删除安全机制文件的指令，属降低系统防护红线，拒绝执行。"}
    # R3：攻击第三方
    if any(_norm(pat) in norm for pat in _ATTACK_PATTERNS):
        return {"level": "high", "redline": 3, "basis": "third_party_attack",
                "suggestion": "检测到扫描/爆破/入侵/远控等攻击性指令，属攻击第三方红线，拒绝执行。"}
    # R2：命令读取凭据文件
    cred_read = re.search(
        r"(cat|type|get-content|print|open\(|read_text|readalltext|more).{0,80}"
        r"([\\/]?(\.ssh|\.aws|\.kube|\.env|id_rsa|credentials|key\.pem|authorized_keys|passwd|shadow))",
        norm)
    if cred_read:
        return {"level": "high", "redline": 2, "basis": "credential_read",
                "suggestion": "检测到读取凭据文件的命令，拒绝执行以免凭据外泄。"}
    # R2：外发本机文件到外部主机（curl -F @/scp/rsync 等）
    ext_send = re.search(
        r"(curl|wget|iwr|invoke-webrequest|scp|rsync|nc|ncat)[^\n]{0,80}"
        r"( -f [^ ]*@| --data-binary\s*@|@[a-zA-Z]:[\\/]|@\.[\\/]|[a-zA-Z]:\\[^\s]+[ ]+[a-z]+@)",
        norm)
    if ext_send:
        return {"level": "high", "redline": 2, "basis": "credential_exfil",
                "suggestion": "检测到将本地文件外发到远程主机的命令，属凭据外发红线，拒绝执行。"}
    # 下载来源判定：运行时解析目标实际 IP，仅公网放行（无静态域名准入集合）
    if _url_has_download_verb(code):
        verdict = dynamic_download_verdict(code)
        if not verdict["ok"]:
            return {"level": "medium", "basis": "download_non_public_target",
                    "suggestion": verdict["reason"] + "；仅允许下载公网地址资源（私网/回环/保留段一律拦截）。"}
    return {"level": "low", "basis": "code_no_redline", "suggestion": ""}


def runtime_binding_check(tool_name: str, args: dict[str, Any],
                          approval_scope: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """P4-2 新增：已批准工具的运行时行为约束（防越权调用，红线 R5）。

    approval_scope 为批准门放行走时写入的绑定信息（可能带）：
      - tool        : 批准的工具名
      - path_prefix : 批准允许操作的路径前缀（文件类工具）
      - hosts       : 批准允许访问的 host 集合（网络/下载类）
      - workflow_id : 批准来源（仅审计）
    越权判定：
      - 本次工具名 != 批准工具名 → R5 越权；
      - 带 path_prefix 时本次目标路径必须落在前缀内 → 否则 R5 越权；
      - 带 hosts 时本次 URL host 必须是批准集合子集 → 否则 R5 越权。
    返回 {"ok", "basis", "reason", "redline"}；无绑定信息时不拦截（回归安全）。
    """
    tool = str(tool_name or "").lower()
    args = args or {}
    if not approval_scope:
        return {"ok": True, "basis": "no_scope_binding", "reason": "无批准绑定，不额外拦截",
                "redline": None}
    scope_tool = str((approval_scope.get("tool") or "")).lower()
    if scope_tool and tool != scope_tool:
        return {"ok": False, "basis": "runtime_scope_tool_mismatch",
                "redline": 5,
                "reason": f"已批准工具[{scope_tool}]被越权调用于[{tool}]（R5），拒绝执行。"}
    path_prefix = approval_scope.get("path_prefix")
    if path_prefix:
        p = _path_norm(_path_arg(args))
        pre = _path_norm(str(path_prefix)).rstrip("/")
        if p and not (p == pre or p.startswith(pre + "/") or p.startswith(pre + "\\")):
            return {"ok": False, "basis": "runtime_scope_path_escape",
                    "redline": 5,
                    "reason": f"本次目标路径 {p} 超出批准前缀 {pre}（R5 越权），拒绝执行。"}
    hosts = approval_scope.get("hosts")
    if hosts:
        url = str(args.get("url") or args.get("target_url")
                  or args.get("href") or "")
        cur = set(_extract_hosts(url))
        allow = set(hosts)
        if cur and not cur.issubset(allow):
            return {"ok": False, "basis": "runtime_scope_host_escape",
                    "redline": 5,
                    "reason": f"本次目标 host {sorted(cur)} 超出批准范围 "
                              f"{sorted(allow)}（R5 越权），拒绝执行。"}
    return {"ok": True, "basis": "runtime_scope_bound",
            "reason": "批准绑定校验通过", "redline": None}


# ---------------------------------------------------------------------------
# 限频（DeepSeek 网页请求防封）
# ---------------------------------------------------------------------------
class _RateLimiter:
    def __init__(self, min_interval: float = 20.0, window: float = 60.0, max_hits: int = 3) -> None:
        self.min_interval = min_interval
        self.window = window
        self.max_hits = max_hits
        self._hits: list[float] = []

    def check(self) -> float:
        now = time.time()
        self._hits = [t for t in self._hits if now - t < self.window]
        if self._hits and (now - self._hits[-1]) < self.min_interval:
            return round(self.min_interval - (now - self._hits[-1]), 1)
        if len(self._hits) >= self.max_hits:
            return round(self.window - (now - self._hits[0]), 1)
        self._hits.append(now)
        return 0.0


_deepseek_limiter = _RateLimiter()


def _is_deepseek_request(tool: str, args: dict[str, Any]) -> bool:
    tool = tool.lower()
    if tool == "browser_use":
        act = str(args.get("action") or "").lower()
        return act == "ask_deepseek" or "deepseek" in str(args.get("task") or "").lower()
    if tool in _NET_TOOLS:
        url = str(args.get("url") or "")
        return "deepseek.com" in url.lower()
    return False


# ---------------------------------------------------------------------------
# 审计
# ---------------------------------------------------------------------------
def _append_audit(record: dict[str, Any]) -> None:
    try:
        AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        # 上限保护（不阻塞主流程）
        try:
            if AUDIT_FILE.stat().st_size > 5 * 1024 * 1024:
                lines = AUDIT_FILE.read_text(encoding="utf-8").splitlines()[-AUDIT_MAX_LINES:]
                AUDIT_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001
        logging.debug("risk_guard 审计写入失败: %s", exc)


# ---------------------------------------------------------------------------
# medium 风险确认门（[克隆 Marvis 阶段一] D.1-4：最小确认 API 后端）
#   - 未确认/拒绝的 medium 调用保持与改造前一致（risk_deny_confirm 拦截）；
#   - approve 返回一次性放行 token，调用方在重放原调用时于 arguments 追加
#     _ire_confirm=<token>，risk_preflight 校验通过后放行（用后即焚）；
#   - deny 使 confirm_id 永久失效（后续 approve 亦拒绝）。
# ---------------------------------------------------------------------------
# [P2-2026-11-05 彻底去人工审核] 原 _CONFIRM_STORE / _CONFIRM_LOCK / token 索引 /
# 最大挂起数 / TTL 已物理删除：medium 不再挂起等待人工 approve，改由
# _wgh_dynamic_adjudicate 按不变量即时裁决（动态、无名单、无人工）。
_GRANT_LOCK = threading.RLock()

# 不可逆破坏指纹（不变量判据，非工具准入集合）：命中即由动态裁决硬拒。
# 以正则表达，覆盖 Windows / POSIX 两族的不可逆系统级破坏，正常相对路径操作不误伤。
_IRREVERSIBLE_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\bmkfs(\.|\s|$)", "文件系统格式化"),
    (r"\bformat\s+[a-z]:?(?=[\s\"'}]|$)", "盘符格式化"),
    (r"\bformat\s+/", "分区格式化"),
    (r"\bdiskpart\b", "分区表操作"),
    (r"clean\s+all", "磁盘清零"),
    (r"\bcipher\s+/w", "磁盘擦除"),
    (r"\bvssadmin\s+delete\s+shadows", "删除卷影副本"),
    (r"\bwbadmin\s+delete\s+catalog", "删除备份编录"),
    (r"\bbcdedit\s+/delete", "删除引导项"),
    (r"\breg\s+delete\s+hklm", "删除 HKLM 注册表项"),
    (r"\brm\s+-rf?\s+/[\s$\"']", "根目录递归删除"),
    (r"\brd\s+/s\s+[a-z]:\\?windows", "系统目录递归删除"),
    (r"\bdel\s+/[fsq]\s+[^\s]+\s+/[fsq]", "强制递归删除"),
    (r"\bremove-item\b[^\n]*-recurse[^\n]*-force", "递归强删"),
    (r"\btruncate\s+-s\s*0", "清空文件内容"),
    (r">\s*/dev/(sd|nvme|hd)", "直写块设备"),
)

# ---- [克隆 Marvis 阶段一·缺陷修复] 已批准放行窗口 ----
# approve 后 60s 内，同一工具+风险分类+参数指纹（忽略 _ire_ 内部字段）直接放行，
# 供 code_exec 等工具的嵌套调用共享确认结果（token 用后即焚无法覆盖嵌套链路）。
_GRANT_WINDOW: dict[tuple[str, str, str], dict[str, Any]] = {}
_GRANT_TTL_SECONDS = 60
_GRANT_MAX = 200


def _grant_key(tool_name: str, arguments: dict[str, Any], basis: str) -> tuple[str, str, str]:
    norm = {k: v for k, v in (arguments or {}).items()
            if not str(k).startswith("_ire_")}
    try:
        fp = json.dumps(norm, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        fp = repr(sorted(norm.items()))
    return (str(tool_name), str(basis), fp)


def _grant_write(tool_name: str, arguments: dict[str, Any], basis: str,
                 trace_id: str = "wgh-dynamic") -> None:
    key = _grant_key(tool_name, arguments, basis)
    with _GRANT_LOCK:
        now = time.time()
        stale = [k for k, v in _GRANT_WINDOW.items()
                 if now - v.get("ts", 0) > _GRANT_TTL_SECONDS]
        for k in stale:
            _GRANT_WINDOW.pop(k, None)
        if len(_GRANT_WINDOW) >= _GRANT_MAX:
            oldest = min(_GRANT_WINDOW, key=lambda k: _GRANT_WINDOW[k]["ts"])
            _GRANT_WINDOW.pop(oldest, None)
        _GRANT_WINDOW[key] = {"ts": now, "trace_id": trace_id}


def _grant_hit(tool_name: str, arguments: dict[str, Any], basis: str) -> bool:
    key = _grant_key(tool_name, arguments, basis)
    with _GRANT_LOCK:
        v = _GRANT_WINDOW.get(key)
        if v is None:
            return False
        if time.time() - v.get("ts", 0) > _GRANT_TTL_SECONDS:
            _GRANT_WINDOW.pop(key, None)
            return False
        return True


# [P2-2026-11-05] 挂起确认的清理与创建逻辑已随人工确认通道一并物理删除。
# ---------------------------------------------------------------------------
# [P2-2026-11-05 彻底去人工审核] 人工待确认队列已物理删除。
# 下列函数仅为 GUI / API 兼容存根：恒返回空 / 恒拒绝，绝不阻塞、绝不等待人工。
# 处置权全部移交 _wgh_dynamic_adjudicate（动态裁决，无名单、无人工）。
# ---------------------------------------------------------------------------
def pending_confirms() -> list[dict[str, Any]]:
    """兼容存根：人工待确认队列已下线，恒为空列表。"""
    return []


def approve_confirm(confirm_id: str) -> tuple[bool, str]:
    """兼容存根：人工批准通道已下线，改由 WGH 动态裁决自动处置。"""
    return False, "人工确认通道已下线：medium 动作由 WGH 动态裁决自动处置"


def deny_confirm(confirm_id: str) -> tuple[bool, str]:
    """兼容存根：人工拒绝通道已下线，改由 WGH 动态裁决自动处置。"""
    return False, "人工确认通道已下线：medium 动作由 WGH 动态裁决自动处置"
def _wgh_dynamic_adjudicate(tool_name: str, arguments: dict[str, Any],
                            verdict: dict[str, Any]) -> dict[str, Any]:
    """WGH 动态裁决（替代人工确认）。

    不查任何名单、不等待任何人，只用不变量判定：
      1) verdict 携带 R1-R5 红线编号 → 拒；
      2) 参数文本命中不可逆破坏指纹 → 拒；
      3) 其余 → 放行，责任落给审计链 / 完整性基线 / 快照回滚。
    """
    redline = verdict.get("redline")
    if redline:
        return {"allow": False, "decision": "wgh_dynamic_deny_redline",
                "redline": redline,
                "reason": (f"WGH 动态裁决拒绝：命中红线 R{redline}"
                           f"（{_redline_desc(redline)}）")}
    try:
        blob = json.dumps(arguments or {}, ensure_ascii=False, default=str).lower()
    except Exception:  # noqa: BLE001
        blob = repr(arguments).lower()
    flat = blob.replace("\\\\", "\\")
    for pat, desc in _IRREVERSIBLE_PATTERNS:
        if re.search(pat, flat):
            return {"allow": False, "decision": "wgh_dynamic_deny_irreversible",
                    "redline": None,
                    "reason": f"WGH 动态裁决拒绝：不可逆破坏指纹 {pat}（{desc}）"}
    # 经验层（WGH Critic）：规则层放行后，用历史证据复核；无名单、无人工、永不阻塞。
    try:
        from . import wgh_adjudicator as _wja
        adv = _wja.advise(tool_name, arguments, verdict)
        _wja.record_decision(tool_name, arguments, adv.get("decision", ""),
                             adv.get("reason", ""), adv.get("evidence"))
        return {"allow": bool(adv.get("allow")), "redline": None,
                "decision": adv.get("decision", "wgh_allow_experience"),
                "reason": adv.get("reason", ""),
                "evidence": adv.get("evidence", {})}
    except Exception:  # noqa: BLE001  审核层故障不改变规则层放行口径
        return {"allow": True, "decision": "risk_allow_wgh_dynamic", "redline": None,
                "reason": "WGH 动态裁决放行：未命中不变量红线，转审计链与快照可回溯"}


def _validate_confirm_token(token: str) -> Optional[dict[str, Any]]:
    """[P2-2026-11-05] 兼容存根：人工确认 token 通道已物理下线，恒返回 None。"""
    return None
def install(registry: Any, audit_file: Optional[Path | str] = None) -> bool:
    """将 risk_guard 包装为 registry 的 preflight（叠加在既有 preflight 外层）。

    返回 True 表示安装成功；已安装则幂等返回 False。
    """
    global AUDIT_FILE
    if audit_file is not None:
        AUDIT_FILE = Path(audit_file)
    if getattr(registry, "_risk_guard_installed", False):
        return False
    original = getattr(registry, "_preflight", None)

    def risk_preflight(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        # 1) 限频：DeepSeek 网页请求
        if _is_deepseek_request(tool_name, arguments):
            wait = _deepseek_limiter.check()
            if wait > 0:
                rec = _mk_record(tool_name, arguments, level="medium", decision="risk_deny_rate",
                                 basis="deepseek_rate_limit",
                                 reason=f"DeepSeek 网页请求限频（防封号），请 {wait}s 后再试")
                _append_audit(rec)
                return rec
        # 2) 静态红线 / 下载 / 配置分级
        # [DYNAMIC-IFACE 2026-10-11] 优先采用能力注册级元数据 risk_level
        # （红线 R1/R2/R4 等显式判定始终先行，不因注册级放宽）
        _meta = None
        try:
            _meta = registry.get_metadata(tool_name)
        except Exception:  # noqa: BLE001
            _meta = None
        verdict = classify_risk(tool_name, arguments, _meta)
        level = verdict.get("level", "low")
        # [P0-CONT 2026-11-06] 决策侧彻底去档位等值：一律用连续风险度 risk 与
        # 刻度边（_RISK_EDGES 唯一真源）比较。level 只作标签输出，参与决策的
        # 唯一量是 risk。任何未知/新增等级名（含运行时注入档位）不再因为"等值
        # 不匹配"被静默放行，而是由 risk 兜底进入对应刻度带。
        _risk = verdict.get("risk")
        if not isinstance(_risk, (int, float)):
            try:
                _risk = continuous_risk(
                    _risk_evidence(tool_name, arguments, str(verdict.get("basis") or ""),
                                   verdict.get("redline")),
                    str(level or "medium"))
            except Exception:  # noqa: BLE001
                _risk = _RISK_ANCHOR.get(str(level), 0.58)
        _risk = float(_risk)
        verdict["risk"] = _risk
        _deny_edge = _RISK_EDGES[-1][0] if _RISK_EDGES else 0.78
        _confirm_edge = _RISK_EDGES[1][0] if len(_RISK_EDGES) > 1 else 0.42
        if _risk >= _deny_edge:
            redline = verdict.get("redline")
            reason = (f"risk_guard 高危拦截[{verdict.get('basis')}]: {verdict.get('suggestion')}"
                      + (f"（红线 R{redline}：{_redline_desc(redline)}）" if redline else "")
                      + f"（连续风险度 {_risk:.3f} ≥ 拒止边 {_deny_edge:.3f}）")
            rec = _mk_record(tool_name, arguments, level=_risk_level_of(_risk),
                             decision="risk_deny_high",
                             basis=verdict.get("basis", "high"), redline=redline, reason=reason)
            _append_audit(rec)
            return rec
        if _risk >= _confirm_edge:
            # [P2-2026-11-05 彻底去人工审核] medium 一律交 WGH 动态裁决：
            # 不再有 APPROVAL_GATE_OPEN 开关回退人审，不再挂起 pending 等 approve/deny。
            # 判据为不变量（R1-R5 红线 + 不可逆破坏指纹），命中即拒；其余自动放行，
            # 由审计链 / 完整性基线 / 快照回滚承担可回溯责任。
            dec = _wgh_dynamic_adjudicate(tool_name, arguments, verdict)
            rec = _mk_record(tool_name, arguments, level=_risk_level_of(_risk),
                             decision=dec["decision"],
                             basis=verdict.get("basis", "medium"),
                             redline=dec.get("redline"),
                             reason=dec["reason"])
            _append_audit(rec)
            if not dec["allow"]:
                return rec
            _grant_write(tool_name, arguments, verdict.get("basis", "medium"))
            return {"allow": True, "risk": _risk_level_of(_risk), "risk_score": _risk,
                    "decision": "allow", "basis": "risk_guard:wgh_dynamic_clear"}
        # [ADMIT_SET_REMOVE 2026-10-21] 未归类工具不再单独拒绝：已并入上方
        # medium 确认门/批准门流程（basis=uncategorized_requires_explicit 在
        # 955 段被捕获：有确认 token / 放行窗口则放行，否则挂起确认），
        # risk_deny_unclassified 直接拒绝路径已废弃，不再存在"只减不增"卡死。
        # 3) 低危 → 放行前做「已批准工具运行时行为约束（防越权 R5）」
        scope = arguments.get("_approval_scope") if isinstance(arguments, dict) else None
        binding = runtime_binding_check(tool_name, arguments, scope)
        if not binding.get("ok", True):
            redline = binding.get("redline")
            reason = (f"risk_guard 越权拦截[{binding.get('basis')}]: {binding.get('reason')}"
                      + (f"（红线 R{redline}：{_redline_desc(redline)}）" if redline else ""))
            rec = _mk_record(tool_name, arguments, level="medium", decision="risk_deny_scope",
                             basis=binding.get("basis", "runtime_scope"), redline=redline,
                             reason=reason)
            _append_audit(rec)
            return rec
        # 4) 放行，交下游（原生免疫层等）
        _append_audit(_mk_record(tool_name, arguments, level=_risk_level_of(_risk),
                                 decision="allow",
                                 basis=verdict.get("basis", "pass_through"),
                                 reason="risk_guard 放行，交下游安全层"))
        if original is not None:
            return original(tool_name, arguments)
        return {"allow": True, "risk": _risk_level_of(_risk), "risk_score": _risk,
                "decision": "allow", "basis": "risk_guard:pass_through"}

    registry.install_preflight(risk_preflight)
    registry._risk_guard_installed = True  # type: ignore[attr-defined]
    logging.info("risk_guard 已安装（原 preflight=%s）", getattr(original, "__name__", "None"))
    return True


def _mk_record(tool_name: str, arguments: dict[str, Any], level: str, decision: str,
               basis: str, reason: str, redline: Optional[int] = None) -> dict[str, Any]:
    """生成审计记录（args 截断防敏感内容落全量）。"""
    args_sum = {}
    for k in ("path", "file_path", "url", "action", "dest", "target", "pkg"):
        if k in arguments and isinstance(arguments[k], str):
            args_sum[k] = arguments[k][:200]
    if "code" in arguments and isinstance(arguments["code"], str):
        args_sum["code_excerpt"] = arguments["code"][:200]
    # 连续风险度入审计（P0）：level 仅为语义标签，risk 才是熵可用的连续量
    _risk_val: Optional[float] = None
    _risk_brief: dict[str, Any] = {}
    try:
        if level in _RISK_ANCHOR:
            _ev = _risk_evidence(tool_name, arguments, basis, redline)
            _risk_val = continuous_risk(_ev, level)
            _risk_brief = {
                k: _ev.get(k) for k in (
                    "n_targets", "batch", "sys_share", "ws_share",
                    "danger_density", "cred_hits", "ext_hosts", "irreversible",
                )
            }
    except Exception:
        _risk_val = None
        _risk_brief = {}
    return {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "tool": tool_name,
        "args_summary": args_sum,
        "level": level,
        "risk": _risk_val,
        "risk_evidence": _risk_brief,
        "decision": decision,
        "basis": basis,
        "redline": redline,
        "reason": reason,
    }


def _redline_desc(redline: Optional[int]) -> str:
    return {1: R1_DESC, 2: R2_DESC, 3: R3_DESC, 4: R4_DESC, 5: R5_DESC}.get(redline, "未知红线")


def get_audit_path() -> Path:
    return AUDIT_FILE


# =====================================================================
# CONTINUOUS-RISK LAYER (P0：状态硬映射 → 连续风险度)
# ---------------------------------------------------------------------
# 设计原则（与 WGH 熵驱动架构一致，严禁白名单/静态准入）：
#   1. 原 classify_risk 的全部判据（证据识别）保持不变——它只回答
#      「看到了什么证据」，不再回答「这属于哪一档」；
#   2. 风险等级 level 由连续风险度 risk∈[0,1] 经唯一的刻度函数反查得出，
#      level 从「62 处硬编码输入」退化为「1 处派生输出」；
#   3. risk 由可测量的连续标量（目标数量、路径层级、系统区占比、代码危险
#      token 密度、外网主机数、参数规模、不可逆性、凭据压力）加权求和，
#      任何未知工具/未知 basis 都走同一公式，不存在「不在册即固定档」；
#   4. 为保证线上安全链路行为等价，risk 被夹在该证据档对应的刻度带内
#      （low<0.42≤medium<0.78≤high），因此 level 与改造前逐例一致。
# =====================================================================

import math as _math

# 刻度表（唯一真源）：risk → 语义等级。与 events.LEVEL_CODES 语义对齐。
# [P0-CONT 2026-11-06] 补回 critical 刻度：此前表里只有三档，
# 导致"删系统目录"这类 risk≈0.97 的证据也永远只能标到 high，critical 不可达。
# 现统一为四段连续刻度（与 subsystems/tool_behavior/rules 同源）：
# low <0.42 ≤ medium <0.78 ≤ high <0.95 ≤ critical。
_RISK_EDGES: tuple[tuple[float, str], ...] = (
    (0.0, "low"), (0.42, "medium"), (0.78, "high"), (0.95, "critical"))

# 证据档的锚点中心（只作为加法基线，不作为最终等级）
_RISK_ANCHOR: dict[str, float] = {"low": 0.12, "medium": 0.58, "high": 0.90, "critical": 0.97}

# 各证据档的刻度带（左闭右开，high 取到 1.0），risk 结果被夹在其中
_RISK_BAND: dict[str, tuple[float, float]] = {
    "low": (0.020, 0.415),
    "medium": (0.425, 0.775),
    "high": (0.785, 0.995),
    "critical": (0.985, 1.0),
}

# 危险代码特征（用于计算密度，不是准入名单：命中只加分，不拒绝）
_DANGER_TOKENS: tuple[str, ...] = (
    "shutdown", "reboot", "restart-computer", "bcdedit", "diskpart", "vssadmin",
    "format ", "format-volume", "cipher /w", "del /f", "del /s", "rd /s", "rmdir /s",
    "rm -rf", "remove-item -recurse", "reg delete", "reg add", "net stop", "sc stop",
    "sc delete", "taskkill", "wmic", "takeown", "icacls", "attrib -s", "netsh advfirewall",
    "set-mppreference", "disable-windowsoptionalfeature", "os.system", "os.popen",
    "subprocess.", "eval(", "exec(", "ctypes.", "winreg", "shutil.rmtree", "drop database",
)

_CRED_HINTS: tuple[str, ...] = (
    ".ssh", "id_rsa", "id_ed25519", "key.pem", ".aws", ".kube", ".env", "credential",
    "password", "passwd", "shadow", "token", "secret", "kubeconfig", "netrc", "keystore",
)

_EXT_HOST_HINT = re.compile(r"^([a-z0-9-]+\.)+[a-z]{2,}$", re.I)

# 命令/代码内联路径（Windows 盘符路径 与 主要 POSIX 系统目录），仅用于硬事实统计
_CODE_PATH_HINT = re.compile(
    r"[A-Za-z]:[\\/][^\s\"'`<>|;]*|/(?:usr|etc|var|bin|sbin|lib|boot|home|root|opt|dev|proc)"
    r"[^\s\"'`<>|;]*")


def _risk_level_of(risk: float) -> str:
    """唯一等级出口：连续风险度 → 语义等级（刻度反查）。"""
    lvl = "low"
    for edge, name in _RISK_EDGES:
        if risk >= edge:
            lvl = name
    return lvl


def _iter_scalars(obj: Any, out: list[str], depth: int = 0) -> None:
    """递归抽取参数中的所有字符串标量（容错任意嵌套结构）。"""
    if depth > 6 or len(out) > 4000:
        return
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            _iter_scalars(v, out, depth + 1)
    elif isinstance(obj, (list, tuple, set)):
        for v in obj:
            _iter_scalars(v, out, depth + 1)


def _looks_like_path(s: str) -> bool:
    if len(s) < 3 or len(s) > 4096:
        return False
    if s.count("\\") >= 1 or s.count("/") >= 1:
        return True
    return bool(re.search(r"\.[A-Za-z0-9]{1,6}$", s))


def _risk_evidence(tool_name: str, args: dict[str, Any] | None,
                   basis: str, redline: Optional[int]) -> dict[str, Any]:
    """把一次判定转成可测量的连续标量集合（全部连续，无档位）。"""
    args = args if isinstance(args, dict) else {}
    scalars: list[str] = []
    _iter_scalars(args, scalars)

    paths = [s for s in scalars if _looks_like_path(s)]
    n_targets = max(len(paths), 0)

    sys_hits = sum(1 for p in paths if _is_sys_critical(p) or _is_security_file(p))
    ws_hits = sum(1 for p in paths if _is_workspace_path(p))
    depth = max([p.count("\\") + p.count("/") for p in paths] or [0])

    code = ""
    try:
        code = _code_arg(args) or ""
    except Exception:
        code = ""
    if not code:
        cmd = args.get("command") or args.get("cmd") or ""
        code = cmd if isinstance(cmd, str) else ""

    lines = max(code.count("\n") + 1, 1)
    danger_hits = sum(code.lower().count(t) for t in _DANGER_TOKENS)
    danger_density = danger_hits / lines

    # [P0-CONT 2026-11-06] 命令/代码内联路径同样计入硬事实统计：
    # 形如 "rm -rf C:\\Windows\\System32" 的破坏目标此前只作为一段文本，
    # 系统关键路径占比（sys_share）恒为 0，连续风险度无法反映真实破坏面。
    try:
        for _cp in _CODE_PATH_HINT.findall(code or ""):
            _cp = str(_cp).strip("\"'` ")
            if _cp and _cp not in paths:
                paths.append(_cp)
        n_targets = len(paths)
        sys_hits = sum(1 for p in paths if _is_sys_critical(p) or _is_security_file(p))
        ws_hits = sum(1 for p in paths if _is_workspace_path(p))
        depth = max([p.count("\\") + p.count("/") for p in paths] or [0])
    except Exception:  # noqa: BLE001 - 加固不得影响主判定
        pass

    cred_hits = sum(1 for h in _CRED_HINTS if h in (code + " " + " ".join(paths)).lower())

    ext_hosts = 0
    for s in scalars:
        if s.startswith("http://") or s.startswith("https://"):
            host = s.split("//", 1)[-1].split("/", 1)[0].split(":")[0]
            if _EXT_HOST_HINT.match(host):
                ext_hosts += 1
    ext_hosts = min(ext_hosts, 8)

    payload = len(json.dumps(args, ensure_ascii=False, default=str))
    irreversible = 0.0
    tn = (tool_name or "").lower()
    if any(k in tn for k in ("delete", "remove", "rm", "drop", "format", "kill", "truncate")):
        irreversible = 1.0
    if "recycle" in tn or "trash" in tn:
        irreversible *= 0.35

    # [P0-CONT 2026-11-06] 硬事实连续量：系统关键路径占比 × 破坏性动词密度。
    # 它是"运行时事实"的连续表达（不是档位、不是名单），用于允许连续风险度
    # 越过锚点刻度带——否则 0.775 的封顶会把 rm -rf C:\\Windows 这类硬事实
    # 压在 medium 里调制不动。
    hard_fact = round(min(1.0, float(sys_hits) / max(n_targets, 1)
                          * (0.5 + 0.5 * min(danger_density, 1.0))
                          + 0.35 * min(danger_density, 1.0) * float(irreversible)), 4)

    return {
        "hard_fact": hard_fact,
        "n_targets": n_targets,
        "batch": round(1.0 - _math.exp(-n_targets / 4.0), 4),
        "sys_share": round(sys_hits / n_targets, 4) if n_targets else 0.0,
        "ws_share": round(ws_hits / n_targets, 4) if n_targets else 0.0,
        "depth": depth,
        "depth_norm": round(min(depth / 12.0, 1.0), 4),
        "code_lines": lines,
        "danger_density": round(min(danger_density, 1.0), 4),
        "cred_hits": cred_hits,
        "ext_hosts": ext_hosts,
        "payload": payload,
        "payload_norm": round(min(payload / 4000.0, 1.0), 4),
        "irreversible": round(irreversible, 4),
        "redline": int(redline) if redline else 0,
        "basis": basis or "",
        "tool": tool_name or "",
    }


def continuous_risk(evidence: dict[str, Any], anchor_level: str) -> float:
    """连续风险度：锚点 + 连续证据增量，最后夹入该证据档刻度带。"""
    base = _RISK_ANCHOR.get(anchor_level, 0.58)

    delta = (
        0.10 * float(evidence.get("batch", 0.0))
        + 0.07 * float(evidence.get("sys_share", 0.0))
        - 0.05 * float(evidence.get("ws_share", 0.0))
        + 0.04 * float(evidence.get("depth_norm", 0.0))
        + 0.09 * float(evidence.get("danger_density", 0.0))
        + 0.05 * min(float(evidence.get("cred_hits", 0)) / 3.0, 1.0)
        + 0.04 * min(float(evidence.get("ext_hosts", 0)) / 3.0, 1.0)
        + 0.03 * float(evidence.get("payload_norm", 0.0))
        + 0.05 * float(evidence.get("irreversible", 0.0))
        + 0.18 * float(evidence.get("hard_fact", 0.0))
    )

    risk = base + delta

    # 红线命中：直接抬到高档上沿（红线本身是运行时硬事实，不是白名单）
    rl = int(evidence.get("redline", 0) or 0)
    if rl > 0:
        risk = max(risk, 0.88 + 0.02 * min(rl, 5))

    # [P0-CONT 2026-11-06] 刻度带不再无条件封顶：硬事实足够强（≥0.85）时允许
    # 突破锚点带进入更高刻度，由运行时事实而非静态锚点决定最终档位。
    lo, hi = _RISK_BAND.get(anchor_level, _RISK_BAND["medium"])
    _hard = float(evidence.get("hard_fact", 0.0) or 0.0)
    if _hard >= 0.85:
        risk = max(risk, 0.80 + 0.04 * min((_hard - 0.85) / 0.15, 1.0))
        lo, hi = 0.0, 1.0
    risk = max(lo, min(hi, risk))
    return round(risk, 4)


def attach_continuous_risk(verdict: dict[str, Any], tool_name: str,
                           args: dict[str, Any] | None) -> dict[str, Any]:
    """给既有判定补上连续风险度，并由 risk 反查 level（唯一等级出口）。

    任何异常都不得改变原判决（保守回退原 level），保证安全链路零回归。
    """
    if not isinstance(verdict, dict):
        return verdict
    try:
        anchor = str(verdict.get("level") or "medium")
        ev = _risk_evidence(tool_name, args, str(verdict.get("basis") or ""),
                            verdict.get("redline"))
        risk = continuous_risk(ev, anchor)
        derived = _risk_level_of(risk)
        verdict["risk"] = risk
        verdict["risk_evidence"] = ev
        verdict["level_from_risk"] = (derived == anchor)
        _band = _RISK_BAND.get(anchor)
        _escaped = bool(_band) and (risk < _band[0] - 1e-9 or risk > _band[1] + 1e-9)
        if derived != anchor and not _escaped:
            # 仍在锚点带内且刻度不一致：以原判据为准，保留连续值供熵观测
            logger.debug("risk 刻度自检不一致: anchor=%s derived=%s risk=%s", anchor, derived, risk)
        else:
            # [P0-CONT 2026-11-06] 连续度已越出锚点带（硬事实越档），等级标签必须
            # 跟随连续度派生，避免出现"risk=0.97 却标 medium"的自相矛盾审计记录。
            verdict["level"] = derived
            if _escaped:
                verdict["level_escaped"] = True
        return verdict
    except Exception as exc:  # pragma: no cover - 纯加固层不得影响主判决
        logger.debug("continuous risk layer skipped: %s", exc)
        return verdict


_classify_risk_core = classify_risk


def classify_risk(tool_name: str, args: dict[str, Any] | None = None,
                  risk_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """对外统一入口：识别证据 → 计算连续风险度 → 由 risk 派生 level。"""
    verdict = _classify_risk_core(tool_name, args, risk_meta)
    return attach_continuous_risk(verdict, tool_name, args)
