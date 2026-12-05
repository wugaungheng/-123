"""IRE-AGI V8 远程隔离层（Remote Guard）。

用途
----
任何非本机直连来源的连接（外部网络 / 其它设备），只能驱动 CognitiveCore 做
“受限会话”：可对话、可联网检索、可读 uploads 目录内文件；但 **不能**：

- 读写/修改 IRE-AGI 系统内部代码与配置（backend / frontend / skills 等）
- 执行系统命令、WSL、桌面控制、UI 自动化、子代理、嵌入式插件
  （受限执行类工具仅在行为推导出的受限作用域内放行，判定见 remote_admission）
- 写长期记忆 / 知识自修复 / 沙箱演化 / 图片生成等会改变系统状态的能力
- 访问本机回环服务（防把内网当跳板）

实现方式
--------
registry 的 preflight 批准闸是**所有工具调用**的统一入口（LLM 工具调用、
direct 快速通道、任务工作流均经过它）。远程隔离层用线程局部变量标记
“当前请求是否来自外部”，并以链式包装接管 preflight：本地请求完全不受
影响，远程请求按允许清单 + 路径/URL 约束放行，其余一律拒绝。
"""

from __future__ import annotations

import datetime
import ipaddress
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any


from .. import config
__all__ = ["is_remote", "set_remote", "remote_context", "usage_path", "log_usage", "install"]

_logger = logging.getLogger("ire_agi.security.remote_guard")

# ---------------------------------------------------------------------------
# 线程级上下文：remote 标记只对当前请求线程生效，不影响 GUI / 本地请求并发
# ---------------------------------------------------------------------------
_tls = threading.local()


def _state() -> dict[str, Any]:
    st = getattr(_tls, "remote_state", None)
    if st is None:
        st = {}
        _tls.remote_state = st
    return st


def is_remote() -> bool:
    """当前线程是否处于“外部/远程受限”模式。"""
    return bool(_state().get("remote", False))


def set_remote(active: bool) -> None:
    """设置当前线程远程模式标记。调用方负责 try/finally 复位。"""
    _state()["remote"] = bool(active)


class remote_context:
    """with remote_context(): ... 期间当前线程按远程受限模式执行。"""

    def __init__(self, active: bool = True) -> None:
        self.active = active

    def __enter__(self) -> "remote_context":
        self._prev = is_remote()
        set_remote(self.active)
        return self

    def __exit__(self, *exc: Any) -> None:
        set_remote(self._prev)


# ---------------------------------------------------------------------------
# 远程准入：按工具真实行为属性动态判定（V8 零静态准入名单）
# ---------------------------------------------------------------------------
# 判定依据全部来自 backend.security.tool_behavior 对工具源码的 AST 行为推导
# （capabilities / risk_level / readonly / write_scope / exec_scope），不维护任何
# 工具名清单：新增工具、插件工具、运行期注册工具一律按同一规则实时判定。
#
#   拒绝：删除、系统控制、凭据访问、外发上传、本机可见副作用（打开本机浏览器/
#         外部程序）、写盘作用域不受限（arbitrary）、代码执行作用域不受限、
#         危险参数（任意 HTTP 写方法 / 私网 URL）、行为不可推导（fail-closed）
#   放行：只读且 risk ∈ {low, medium}；或写盘作用域受限（confined/anchored）；
#         或代码执行作用域受限（confined）且静态危害扫描通过
# 参数级二次约束同样按参数行为生效：路径参数必须落在远程读/写根目录内，
# URL 参数必须解析到公网地址（复用 risk_guard.resolve_public_endpoint）。
_REMOTE_CONFINED_WRITE_SCOPES: tuple[str, ...] = ("confined", "anchored")
_REMOTE_CONFINED_EXEC_SCOPES: tuple[str, ...] = ("confined",)
_REMOTE_SAFE_HTTP_METHODS: tuple[str, ...] = ("get", "head", "options")
_REMOTE_PATH_ARG_KEYS: tuple[str, ...] = (
    "path", "file_path", "filepath", "filename", "dir", "directory", "folder",
    "target", "target_path", "output", "output_path", "save_path", "dest",
    "destination", "src", "source", "from_path", "to_path",
)
_REMOTE_URL_ARG_KEYS: tuple[str, ...] = ("url", "uri", "endpoint", "link", "href")
_REMOTE_METHOD_ARG_KEYS: tuple[str, ...] = ("method", "http_method", "verb")
_REMOTE_CODE_ARG_KEYS: tuple[str, ...] = (
    "code", "script", "source_code", "cmd", "command", "expression",
)


def _admission_behavior(tool_name: str, registry: Any = None) -> dict[str, Any]:
    """取工具真实行为画像（源码 AST 推导 + 注册表元数据）。"""
    from . import tool_behavior as _tb
    return _tb.behavior(tool_name, registry)


def _admission_public_url_ok(url: str) -> tuple[bool, str]:
    """URL 参数级校验：运行时解析目标 IP，仅放行公网地址（防 SSRF/内网跳板）。"""
    from . import risk_guard as _rg
    return _rg.resolve_public_endpoint(url)[:2]


def _args_first(arguments: dict[str, Any], keys: tuple[str, ...]) -> tuple[str, str]:
    for key in keys:
        if key in (arguments or {}):
            value = arguments.get(key)
            if isinstance(value, (str, Path)):
                return key, str(value).strip()
    return "", ""


def _tool_declares_code_arg(registry: Any, tool_name: str) -> bool:
    """工具是否**接受调用方传入的代码/命令**（参数表里声明了 code 类字段）。

    区分两种 exec 能力：
    - 调用方给代码（code_exec）：必须校验代码内容，缺失即拒绝；
    - 实现内部受限调用（如 download 的 git clone 子进程）：调用方不提供代码，
      只要 exec_scope 受限就放行，不能因为"没有 code 参数"就误拒。
    """
    tool = None
    tools = getattr(registry, "_tools", None)
    if isinstance(tools, dict):
        tool = tools.get(tool_name)
    if tool is None and registry is not None:
        getter = getattr(registry, "get", None)
        if callable(getter):
            try:
                tool = getter(tool_name)
            except Exception:  # noqa: BLE001
                tool = None
    if tool is None:
        return False
    schema = getattr(tool, "parameters", None)
    props = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(props, dict) or not props:
        return False
    return any(key in props for key in _REMOTE_CODE_ARG_KEYS)


def remote_admission(tool_name: str, arguments: dict[str, Any] | None = None,
                     registry: Any = None) -> dict[str, Any]:
    """远程来源工具准入判定（动态行为属性版）。

    返回 dict：allow / decision / risk / basis / reason / behavior。
    判定过程不使用任何工具名清单，只读取行为推导结果 + 参数真实取值。
    """
    args = dict(arguments or {})
    prof = _admission_behavior(tool_name, registry)
    caps = dict(prof.get("capabilities") or {})
    risk = str(prof.get("risk_level") or "unknown").lower()
    readonly = prof.get("readonly")
    brief = {
        "risk_level": risk,
        "readonly": readonly,
        "capabilities": sorted(k for k, v in caps.items() if v is True),
        "evidence": list(prof.get("evidence", [])[:6]),
    }

    def deny(basis: str, reason: str, level: str = "high") -> dict[str, Any]:
        return {"allow": False, "decision": "deny", "risk": level, "basis": basis,
                "reason": reason, "remote_blocked": True, "behavior": brief}

    if risk in ("unknown", "underivable") or readonly is None:
        return deny("remote_guard_behavior_underivable",
                    f"远程受限：工具 {tool_name} 的真实行为无法推导（未注册或源码不可得），"
                    "按 fail-closed 拒绝", "unknown")
    # 拒绝理由必须反映**真实命中的行为证据**：按"最具体 + 危害最高"的能力排序取首个命中项，
    # 并在理由里附上对应证据。旧实现固定以 delete 优先且文案写死"删除/销毁文件"，导致
    # file_write（写盘）与 desktop_control（系统控制）被错误归因为"具备删除能力"。
    _HIGH_RISK_ORDER = (
        ("system_control", "系统/桌面控制（操控窗口、键鼠、进程、注册表）",
         ("desktop", "system", "pyautogui", "win32", "keyboard", "mouse",
          "registry", "process", "窗口", "桌面", "鼠标", "键盘", "注册表", "进程")),
        ("delete", "删除/销毁文件",
         ("unlink", "rmtree", "rmdir", "removedirs", "delete", "删除", "清空")),
        ("credentials_access", "读取凭据/密钥",
         ("cred", "id_rsa", "ntds", "凭据", "私钥", "密钥")),
        ("outbound_upload", "外发数据", ("upload", "kwarg:", "上传", "外发")),
        ("host_side_effect", "触发本机可见副作用（打开本机程序/窗口）",
         ("webbrowser", "startfile", "shellexecute", "startfile")),
    )
    ev_all = [str(e) for e in prof.get("evidence", [])]
    for cap, label, tokens in _HIGH_RISK_ORDER:
        if caps.get(cap):
            hit = [e for e in ev_all if any(t.lower() in e.lower() for t in tokens)]
            suffix = f"（命中证据：{'; '.join(hit[:3])}）" if hit else ""
            return deny("remote_guard_behavior_highrisk",
                        f"远程受限：工具 {tool_name} 的实现具备「{label}」能力，远程一律拒绝{suffix}")

    if caps.get("exec_code"):
        scope = str(caps.get("exec_scope") or "arbitrary")
        if scope not in _REMOTE_CONFINED_EXEC_SCOPES:
            return deny("remote_guard_behavior_exec_scope",
                        f"远程受限：工具 {tool_name} 的代码执行作用域为 {scope}（非受限沙箱），"
                        "远程拒绝")
        _key, payload = _args_first(args, _REMOTE_CODE_ARG_KEYS)
        if not payload:
            if _tool_declares_code_arg(registry, tool_name):
                return deny("remote_guard_code", f"远程受限：工具 {tool_name} 缺少可执行内容参数")
        else:
            ok, reason = _remote_code_safe(payload)
            if not ok:
                return deny("remote_guard_code", "远程受限：" + reason)

    if caps.get("persist_write"):
        scope = str(caps.get("write_scope") or "arbitrary")
        if scope not in _REMOTE_CONFINED_WRITE_SCOPES:
            return deny("remote_guard_behavior_write_scope",
                        f"远程受限：工具 {tool_name} 具备写盘能力且落盘路径由调用方直接指定"
                        f"（write_scope={scope}，可写入/覆盖工程任意路径），远程拒绝")
        _key, raw_path = _args_first(args, _REMOTE_PATH_ARG_KEYS)
        ok, detail = _path_within_remote_write_roots(raw_path)
        if not ok:
            return deny("remote_guard_path", detail)

    if caps.get("network_egress"):
        # 写盘作用域已受控的工具（内定落盘目录 + 可选路径参数，如生成类工具调用云端
        # 服务后把结果落到自己的输出目录）不因"写型外联"再拒；其外联仍须过下面的
        # 方法准入集合与公网地址校验。
        write_confined = bool(caps.get("persist_write"))
        if readonly is not True and not write_confined:
            return deny("remote_guard_behavior_egress",
                        f"远程受限：工具 {tool_name} 具备写型网络外联能力，远程拒绝")
        m_key, method = _args_first(args, _REMOTE_METHOD_ARG_KEYS)
        if m_key and method.lower() not in _REMOTE_SAFE_HTTP_METHODS:
            return deny("remote_guard_arg_method",
                        "远程受限：只读外联仅允许 "
                        f"{'/'.join(m.upper() for m in _REMOTE_SAFE_HTTP_METHODS)}，"
                        f"实际为 {method.upper()}")
        u_key, url = _args_first(args, _REMOTE_URL_ARG_KEYS)
        if u_key and url:
            ok, detail = _admission_public_url_ok(url)
            if not ok:
                return deny("remote_guard_arg_url",
                            f"远程受限：{u_key} 目标须为公网地址（{detail}）")

    if readonly is True:
        _key, raw_path = _args_first(args, _REMOTE_PATH_ARG_KEYS)
        if raw_path:
            ok, detail = _path_within_remote_read_roots(raw_path)
            if not ok:
                return deny("remote_guard_path", detail)
        return {"allow": True, "decision": "allow",
                "risk": "low" if risk == "low" else "medium",
                "basis": "remote_guard_behavior_readonly",
                "reason": f"远程放行：{tool_name} 实现为只读（risk={risk}），无写盘/删除/"
                          "系统控制/外发证据", "behavior": brief}

    if caps.get("persist_write") or caps.get("exec_code"):
        return {"allow": True, "decision": "allow", "risk": "medium",
                "basis": "remote_guard_behavior_confined",
                "reason": f"远程放行：{tool_name} 具备受限写盘/受限执行能力且作用域受控，"
                          "参数已通过远程根目录校验", "behavior": brief}

    return deny("remote_guard_behavior_unclassified",
                f"远程受限：工具 {tool_name} 的行为属性无法归类为只读或受限作用域，拒绝")


def is_remote_invokable(tool_name: str, registry: Any = None) -> bool:
    """该工具是否可被远程来源调用（按真实行为属性实时判定，供 API/GUI 标记用）。"""
    try:
        return bool(remote_admission(tool_name, {}, registry).get("allow"))
    except Exception:  # noqa: BLE001  fail-closed
        return False


def admission_manifest(tool_names: list[str] | None = None,
                       registry: Any = None) -> dict[str, dict[str, Any]]:
    """批量准入画像（审计/展示用）：逐工具给出 allow 与拒绝依据，不含任何名单。"""
    names = list(tool_names or [])
    if not names:
        try:
            from ..tools import registry as _reg_mod
            reg = registry or getattr(_reg_mod, "_LAST_BUILT_REGISTRY", None)
            names = sorted(str(getattr(reg, "_tools", {}) or {}))
        except Exception:  # noqa: BLE001
            names = []
    out: dict[str, dict[str, Any]] = {}
    for name in names:
        verdict = remote_admission(name, {}, registry)
        out[name] = {"allow": verdict.get("allow", False),
                     "risk": verdict.get("risk", ""),
                     "basis": verdict.get("basis", ""),
                     "reason": verdict.get("reason", "")}
    return out


def clear_admission_cache() -> None:
    """注册表重建后清空行为推导缓存（避免沿用旧工具的推导结果）。"""
    try:
        from . import tool_behavior as _tb
        _tb.clear_cache()
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 远程受限代码执行（code_exec）——静态危害预扫描
# ---------------------------------------------------------------------------
# V8 动态准入：具备受限执行作用域的工具（如 code_exec）远程放行前先在
# _remote_verdict 做静态危害预扫描（_remote_code_safe），命中即拒绝；执行
# 时再由 code_exec.py 注入 runtime 守卫（写盘仅限 workspace_sandbox/uploads/
# temp，禁读写敏感路径，30s 超时、输出截断），两层纵深防护。
_REMOTE_CODE_BLOCK_PATTERNS: tuple[str, ...] = (
    # 进程 / 系统命令执行
    "os.system", "os.popen", "os.spawn", "os.startfile", "os.execl",
    "subprocess", "pty.spawn", "ctypes", "winreg", "wmic",
    # 动态执行（可绕过静态扫描 / 拼装 shell）
    "__import__", "importlib", "eval(", "exec(", "compile(",
    "__builtins__", "__subclasses__", "globals()['", "locals()['",
    # 网络外联 / 把本机当跳板
    "socket.", "requests.", "urllib.request", "http.client", "aiohttp.",
    "websocket.", "ftplib.", "smtplib.", "telnetlib.", "paramiko.",
    "xmlrpc.client", "webbrowser.open",
)
_REMOTE_CODE_BLOCK_IMPORTS = re.compile(
    r"\b(?:import|from)\s+(?:socket|requests|subprocess|ctypes|winreg|"
    r"urllib|http|aiohttp|websocket|telnetlib|smtplib|ftplib|paramiko|"
    r"xmlrpc|pty)\b"
)


def _remote_code_safe(code: str) -> tuple[bool, str]:
    """远程 code_exec 静态危害预扫描。返回 (是否放行, 命中原因/空串)。"""
    if not code:
        return True, ""
    compact = re.sub(r"\s+", "", code).lower()
    for pat in _REMOTE_CODE_BLOCK_PATTERNS:
        if pat in compact:
            return False, f"代码含远程禁止的危害模式: {pat}"
    if _REMOTE_CODE_BLOCK_IMPORTS.search(code):
        return False, "代码含远程禁止的危险模块导入"
    return True, ""


# 远程允许读取的根目录：uploads（手机上传）+ workspace_sandbox（执行沙箱/
# 实验脚本）+ outputs（结果）+ data（实验数据）。全部为只读，路径在下方
# _path_within_remote_read_roots 二次校验并排除敏感文件。
_REMOTE_READ_SENSITIVE_PARTS: tuple[str, ...] = (
    ".ssh", ".env", ".aws", ".kube", ".git", "credentials", "id_rsa",
    "passwd", "shadow", "key.pem", "token", "secret", "security",
    "chat_history", "remote_usage", ".venv", "venv", "__pycache__",
)


def _remote_read_roots() -> list[Path]:
    roots = [config.UPLOAD_DIR]
    for sub in ("workspace_sandbox", "outputs", "data"):
        p = config.PROJECT_ROOT / sub
        if p.exists():
            roots.append(p)
    return roots


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    host = host.strip().lower().rstrip(".")
    if host in ("localhost", "localtest.me"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _path_within_remote_read_roots(raw_path: str) -> tuple[bool, str]:
    """校验远程 file_read 路径：解析后必须位于放行读取根目录内。

    - uploads：手机上传文件，直接放行（目录内不再二次敏感过滤，避免误伤
      用户自传的含关键字文件名）；
    - workspace_sandbox / outputs / data：只读实验脚本与结果，路径含
      _REMOTE_READ_SENSITIVE_PARTS 任一敏感片段即拒绝。
    """
    try:
        p = Path(raw_path)
        if not p.is_absolute():
            p = config.PROJECT_ROOT / p
        p = p.resolve()
    except Exception as exc:  # noqa: BLE001
        return False, f"路径解析失败: {exc}"
    uploads_root = config.UPLOAD_DIR.resolve()
    if p == uploads_root or uploads_root in p.parents:
        return True, str(p)
    for root in _remote_read_roots():
        root = root.resolve()
        if p == root or root in p.parents:
            pl = str(p).lower().replace("\\", "/")
            for frag in _REMOTE_READ_SENSITIVE_PARTS:
                if frag.lower() in pl:
                    return False, f"远程受限：禁止读取敏感文件: {p}"
            return True, str(p)
    return False, f"远程仅允许读取 uploads/workspace_sandbox/outputs/data 内文件，禁止访问: {p}"


def _path_within_remote_write_roots(raw_path: str) -> tuple[bool, str]:
    """校验远程写盘工具（gif_generation）的 path：仅允许写入
    temp / workspace_sandbox 两个写盘根（临时产物/实验目录），且不含敏感片段；
    raw_path 为空表示让工具自动落盘（默认 temp/generated），直接放行。"""
    if not raw_path.strip():
        return True, ""
    try:
        p = Path(raw_path)
        if not p.is_absolute():
            p = config.PROJECT_ROOT / p
        p = p.resolve()
    except Exception as exc:  # noqa: BLE001
        return False, f"路径解析失败: {exc}"
    pl = str(p).lower().replace("\\", "/")
    for frag in _REMOTE_READ_SENSITIVE_PARTS:
        if frag.lower() in pl:
            return False, f"远程受限：禁止写入敏感路径: {p}"
    for sub in ("temp", "workspace_sandbox", "outputs"):
        root = (config.PROJECT_ROOT / sub).resolve()
        if p == root or root in p.parents:
            return True, str(p)
    return False, f"远程仅允许写入 temp/workspace_sandbox/outputs 内文件，禁止写入: {p}"


def _remote_verdict(tool_name: str, arguments: dict[str, Any],
                    registry: Any = None) -> dict[str, Any]:
    """远程来源工具放行判定（动态行为属性版，无静态名单）。

    判定语义见 remote_admission：按工具实现推导出的能力位与作用域决定放行/拒绝，
    再叠加参数级路径/URL 约束；任何推导不出的工具按 fail-closed 拒绝。
    """
    return remote_admission(tool_name, arguments, registry)


# ---------------------------------------------------------------------------
# 远程使用审计：data/remote_usage.jsonl（线程安全追加）
# ---------------------------------------------------------------------------
_USAGE_LOCK = threading.Lock()


def usage_path() -> Path:
    """远程使用/拦截审计日志路径：data/remote_usage.jsonl。"""
    return config.DATA_DIR / "remote_usage.jsonl"


def log_usage(event: dict[str, Any]) -> bool:
    """追加一条远程使用/拦截审计记录（jsonl，线程安全）。

    失败仅记 warning，不影响主流程（审计为旁路能力）。
    """
    try:
        rec = dict(event)
        rec.setdefault("time", datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        rec.setdefault("ts", time.time())
        path = usage_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with _USAGE_LOCK:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return True
    except Exception as exc:  # noqa: BLE001
        _logger.warning("remote_usage 记录失败: %s", exc)
        return False


def _safe_summary(arguments: dict[str, Any]) -> dict[str, Any]:
    """工具参数摘要：长字符串截断，避免审计文件膨胀。"""
    out: dict[str, Any] = {}
    for key, value in arguments.items():
        if isinstance(value, str) and len(value) > 120:
            value = value[:117] + "..."
        out[key] = value
    return out


# ---------------------------------------------------------------------------
# 链式包装 registry preflight
# ---------------------------------------------------------------------------
_INSTALLED_FLAG = "_remote_guard_installed"


def chained(tool_name: str, arguments: dict[str, Any] | None = None,
            registry: Any = None, original: Any = None) -> dict[str, Any]:
    """preflight 链（模块级对外接口，install 内部复用同一实现）。

    顺序：原批准闸（免疫层/其它 preflight）→ 远程准入闸（仅远程来源）→ 本地放行。
    外部也可直接调用 `remote_guard.chained("file_read", {...})` 做准入演练。
    """
    args = arguments or {}
    # 1) 原批准闸：拒绝则直接拒绝
    if original is not None:
        try:
            verdict = original(tool_name, args)
        except Exception:  # noqa: BLE001  fail-safe：原闸异常按拒绝处理
            verdict = {"allow": False, "decision": "deny",
                       "risk": "unknown", "basis": "original_preflight_error"}
        if not verdict.get("allow", False):
            return verdict
    # 2) 远程来源：叠加动态行为准入与路径/URL 约束，并落使用审计
    if is_remote():
        verdict = _remote_verdict(tool_name, args, registry)
        log_usage({
            "event": "tool_preflight",
            "tool": tool_name,
            "decision": verdict.get("decision", "deny"),
            "basis": verdict.get("basis", ""),
            "reason": verdict.get("reason", ""),
            "args": _safe_summary(args),
        })
        return verdict
    # 3) 本地来源：不受远程隔离影响
    return {"allow": True, "decision": "allow", "basis": "local_unrestricted"}


def _bind_preflight(registry: Any, original: Any) -> Any:
    """把 registry / 原闸绑定进 chained，得到 registry.install_preflight 需要的签名。"""

    def _preflight(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return chained(tool_name, arguments, registry=registry, original=original)

    return _preflight


def install(registry: Any) -> bool:
    """包装 registry 的 preflight：保留原免疫层批准闸，叠加远程准入闸。

    幂等：重复调用不会二次包装。
    """
    if registry is None:
        return False
    if getattr(registry, _INSTALLED_FLAG, False):
        return True
    original = getattr(registry, "_preflight", None)
    preflight = _bind_preflight(registry, original)

    try:
        registry.install_preflight(preflight)
    except Exception as exc:  # noqa: BLE001
        _logger.warning("remote_guard install failed: %s", exc)
        return False
    setattr(registry, _INSTALLED_FLAG, True)
    _logger.info("remote_guard 已安装（原 preflight: %s）", original is not None)
    return True
