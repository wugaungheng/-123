# -*- coding: utf-8 -*-
"""工具调用统一 wrapper：timeout + retries + 错误分类 + 结构化返回。

背景（reply_audit tool_errors=23 取证）：工具层缺统一超时/重试/错误分类/降级，
调用方拿到失败 entry 后无法区分"路径非法 / 超时 / 权限拒绝 / 校验失败"等根因，
也无法按类型决定是否重试；部分失败返回体结构不一致，导致上层加工崩溃。

本模块提供：
  - ERROR_TYPES：8 类错误枚举（PATH_INVALID / TIMEOUT / PERMISSION_DENIED /
    NOT_FOUND / EXEC_FAILED / VERIFY_FAILED / NETWORK_ERROR / UNKNOWN）
  - classify_error()：按工具 + 返回体 + 异常文本映射错误类型
  - _is_retryable()：仅网络超时 / 临时占用可重试；路径非法、权限拒绝不可重试
  - call_tool()：显式统一调用入口（兼容 registry.call 的 entry 结构 + 增补字段）
  - install()：monkey patch ToolRegistry.call，全部既有调用点零改动受益

接入方式（二选一）：
  A. 启动路径（runtime_patch / main）调用 call_wrapper.install(registry_module)
     —— 所有 self.tools.call(...) 自动获得 timeout/retries/错误分类；
  B. 新代码显式 from ..tools.call_wrapper import call_tool 使用。

不新增工具；失败时返回结构化错误，不向上抛异常（raise_on_error=False 默认）。
"""

from __future__ import annotations

import concurrent.futures
import functools
import logging
import re
import threading
import time
from typing import Any, Callable
__all__ = ["classify_error", "circuit_snapshot", "circuit_reset", "call_tool", "ToolCallError", "install", "uninstall", "health_check", "status"]

logger = logging.getLogger("ire_agi.tools.call_wrapper")

# ---------------------------------------------------------------------------
# 错误类型枚举（8 类）
# ---------------------------------------------------------------------------
ERROR_PATH_INVALID = "PATH_INVALID"          # 参数/路径非法、父目录缺失
ERROR_TIMEOUT = "TIMEOUT"                    # 执行超时（本地工具）
ERROR_PERMISSION_DENIED = "PERMISSION_DENIED"  # 权限拒绝 / 免疫层拒绝
ERROR_NOT_FOUND = "NOT_FOUND"                # 文件/资源不存在
ERROR_EXEC_FAILED = "EXEC_FAILED"            # 执行失败（语法/退出码/内部异常）
ERROR_VERIFY_FAILED = "VERIFY_FAILED"        # 校验失败（verify_artifact）
ERROR_NETWORK = "NETWORK_ERROR"              # 网络异常（含网络超时）
ERROR_UNKNOWN = "UNKNOWN"                    # 无法归类的兜底
# [WGH-RSI-FIX 2026-10-23] 同失败指纹连续重复错误：同一 (tool, 参数指纹) 连续失败
# 达到上限后直接短路，要求上层降级（改参数/换目标/如实上报），不消耗熔断预算。
ERROR_REPEATED = "REPEATED_FAILURE"

ERROR_TYPES = (
    ERROR_PATH_INVALID, ERROR_TIMEOUT, ERROR_PERMISSION_DENIED, ERROR_NOT_FOUND,
    ERROR_EXEC_FAILED, ERROR_VERIFY_FAILED, ERROR_NETWORK, ERROR_UNKNOWN,
    ERROR_REPEATED,
)

# 网络类工具：超时/连接异常归类为 NETWORK_ERROR（可重试）
_NETWORK_TOOLS = frozenset({
    "web_search", "web_fetch", "web_crawl", "download", "network", "http",
    "search_news", "search_deep", "search_multi",
})

# 校验类工具：返回体校验失败归类为 VERIFY_FAILED
_VERIFY_TOOLS = frozenset({"verify_artifact"})

# ---------------------------------------------------------------------------
# 默认参数
# ---------------------------------------------------------------------------
_DEFAULT_TIMEOUT = 120.0        # 统一默认超时（秒），调用方可覆盖
_DEFAULT_RETRIES = 1            # 默认最大重试次数（仅可重试错误实际重试）
_RETRY_BACKOFF = 0.5            # 重试间隔基值（秒），随次数递增
_DETAIL_LIMIT = 300             # detail 截断长度

# ---------------------------------------------------------------------------
# 熔断器默认参数（2026-10-18，V8 工具健康检查与熔断机制）
# ---------------------------------------------------------------------------
ERROR_CIRCUIT_OPEN = "CIRCUIT_OPEN"   # 熔断短路错误（非底层错误，不重试）
_CIRCUIT_FAILURE_THRESHOLD = 5        # 连续失败 N 次 → 熔断（OPEN）
_CIRCUIT_COOLDOWN = 60.0              # 熔断冷却（秒），冷却后转 HALF_OPEN 试探
_CIRCUIT_HALF_OPEN_PROBES = 1         # 试探次数：成功即恢复 CLOSED，失败重回 OPEN

_circuit_states: dict[str, dict[str, Any]] = {}
_circuit_lock = threading.Lock()

# [WGH-RSI-FIX 2026-10-23] 同失败指纹去重计数：_fail_counts[tool][fingerprint] = 连续失败次数
# 目的：同一失败（同工具同参数）连续重复提交 ≥2 次即短路，阻断"同一失败重复提交 6 次"雪崩，
# 强制上层进入降级路径（改参数 / 换目标 / 如实上报）。
_REPEATED_FAILURE_LIMIT = 2          # 同指纹连续失败上限（第 2 次起直接短路）
_fail_counts: dict[str, dict[str, int]] = {}
_fail_lock = threading.Lock()

_exe: concurrent.futures.ThreadPoolExecutor | None = None
_exe_lock = threading.Lock()
_ORIG_CALL: Callable | None = None


def _get_executor() -> concurrent.futures.ThreadPoolExecutor:
    global _exe
    if _exe is None:
        with _exe_lock:
            if _exe is None:
                _exe = concurrent.futures.ThreadPoolExecutor(
                    max_workers=4, thread_name_prefix="tool-wrapper")
    return _exe


def _rg_capture() -> bool:
    """[P0-1 2026-11-06] 采集当前线程的「远程来源」标记。

    remote_guard 的远程状态存在 threading.local 中，而工具实际在
    tool-wrapper 线程池里执行，线程切换后标记丢失 → preflight 走
    local_unrestricted 放行（远程请求传内网 URL 被真实执行的根因）。
    故在提交线程采集、在工作线程内还原。
    """
    try:
        from ..security import remote_guard as _rg
        return bool(_rg.is_remote())
    except Exception:  # noqa: BLE001 —— 隔离层不可用时按本地处理，不改变既有行为
        return False


def _rg_bind(fn: Any, remote: bool) -> Any:
    """把远程标记带入工作线程：remote=False 时原样返回，零额外开销。"""
    if not remote:
        return fn

    def _wrapped(*a: Any, **kw: Any) -> Any:
        _rg = None
        try:
            from ..security import remote_guard as _rg_mod
            _rg = _rg_mod
            _rg.set_remote(True)
        except Exception:  # noqa: BLE001
            _rg = None
        try:
            return fn(*a, **kw)
        finally:
            if _rg is not None:
                try:
                    _rg.set_remote(False)
                except Exception:  # noqa: BLE001
                    pass

    return _wrapped


def _clip(text: Any, limit: int = _DETAIL_LIMIT) -> str:
    s = str(text or "").strip()
    if not s:
        return ""
    return s[:limit] + ("..." if len(s) > limit else "")


# ---------------------------------------------------------------------------
# 错误分类
# ---------------------------------------------------------------------------
# 关键字 → 错误类型（大小写不敏感，命中即归类；按顺序优先）
_KEYWORD_MAP: list[tuple[re.Pattern, str]] = [
    # 路径非法（优先级高于 NOT_FOUND：父目录/非法路径与"文件不存在"要区分）
    (re.compile(r"invalid\s+path|path\s+invalid|路径.{0,6}(非法|无效)|非法.{0,6}(路径|参数)"
                r"|invalid\s+(file\s+)?path|parent\s+dir(ectory)?.{0,4}(not\s+exist|missing)"
                r"|no\s+such\s+dir(ectory)?|找不到.{0,6}(目录|父路径)|not\s+a\s+valid\s+path", re.I),
     ERROR_PATH_INVALID),
    # 权限拒绝
    (re.compile(r"permission\s+denied|access\s+denied|拒绝访问|没有权限|权限不足|"
                r"permissionerror|winerror\s*[5]\b|error\s*\(13\)|unauthorized|forbidden\b", re.I),
     ERROR_PERMISSION_DENIED),
    # 文件/资源不存在
    (re.compile(r"filenotfounderror|no\s+such\s+file|does\s+not\s+exist|不存在|未找到|找不到"
                r"|not\s+found|missing\s+file|winerror\s*[2]\b|error\s*\(2\)", re.I),
     ERROR_NOT_FOUND),
    # 网络异常（含网络超时）
    (re.compile(r"network|net\.|connection\s+(error|refused|reset|aborted|closed)|"
                r"socket|dns|resolve|timeout\s+(error|exceeded)|timed?\s*out|"
                r"urlopen|http\s+error|requests\.|httpx\.|aiohttp|网络|连接.{0,4}(失败|超时|拒绝)|"
                r"remote\s+host|name\s+or\s+service\s+not\s+known|proxy\b", re.I),
     ERROR_NETWORK),
    # 校验失败
    (re.compile(r"校验失败|验证失败|verify\s+failed|verification\s+failed|"
                r"校验不通过|验证不通过|artifact\s+verify", re.I),
     ERROR_VERIFY_FAILED),
    # 执行失败
    (re.compile(r"执行失败|执行错误|exit\s+code|returncode|nonzero|非零退出|"
                r"syntaxerror|typeerror|valueerror|traceback|runtimeerror|失败", re.I),
     ERROR_EXEC_FAILED),
]


def classify_error(tool: str, entry: dict[str, Any] | None = None,
                   exception: BaseException | None = None,
                   detail: str = "") -> str:
    """按优先级把一次失败归类为 8 类错误枚举之一。

    优先级：免疫层拒绝 → 超时（本地/网络分派） → 工具特例 → 关键字 → UNKNOWN。
    """
    tool = str(tool or "")
    entry = entry or {}
    result = entry.get("result")
    err_text = " ".join(filter(None, [
        detail,
        _clip(entry.get("error_type") or ""),
        _clip(exception),
        str(exception or ""),
        _clip(entry.get("result", {}).get("error") if isinstance(result, dict) else result),
        _clip(entry.get("error") or ""),
    ]))

    # 1) 免疫层拒绝 / 审批拒绝 → 权限类
    if entry.get("immune_blocked") or str(entry.get("error_code")) == "3001":
        return ERROR_PERMISSION_DENIED
    if re.search(r"免疫层|批准门拒绝|被批准门拒绝|risk=.*deny", err_text, re.I):
        return ERROR_PERMISSION_DENIED

    # 2) 超时：网络类工具 → NETWORK_ERROR（可重试），其余 → TIMEOUT
    is_timeout = (
        str(entry.get("error_code")) == "2001"
        or bool((entry.get("result") or {}).get("timeout") if isinstance(result, dict) else False)
        or isinstance(exception, TimeoutError)
        or re.search(r"超时|timed?\s*out|timeout", err_text, re.I)
    )
    if is_timeout:
        if tool.lower() in _NETWORK_TOOLS or re.search(r"网络|connection|socket", err_text, re.I):
            return ERROR_NETWORK
        return ERROR_TIMEOUT

    # 3) 工具特例
    if tool.lower() in _VERIFY_TOOLS:
        if isinstance(result, dict) and result.get("ok") is False:
            return ERROR_VERIFY_FAILED
        if isinstance(result, dict) and (result.get("success") is False
                                         or result.get("verified") is False):
            return ERROR_VERIFY_FAILED
        if re.search(r"verify|校验|ok.?false", err_text, re.I):
            return ERROR_VERIFY_FAILED

    # 4) 关键字映射
    for pat, err_type in _KEYWORD_MAP:
        if pat.search(err_text):
            return err_type

    # 5) 兜底
    return ERROR_UNKNOWN


# ---------------------------------------------------------------------------
# 可重试判定
# ---------------------------------------------------------------------------
# 临时占用特征：文件被占用 / 端口被占 / 锁 / busy / 正在使用
_TEMP_BUSY_HINTS = (
    "being used by another process", "already in use", "address already in use",
    "winerror 32", "permissionerror: [winerror 32]", "锁", "占用", "busy",
    "file is locked", "temporarily unavailable", "resource temporarily",
    "try again", "connection reset",
)


def _is_retryable(error_type: str, detail: str = "") -> bool:
    """可重试：网络超时/网络错误、执行超时、临时占用。

    不可重试：PATH_INVALID / PERMISSION_DENIED / NOT_FOUND /
    VERIFY_FAILED / UNKNOWN（UNKNOWN 保守不重试）。
    """
    if error_type in (ERROR_NETWORK, ERROR_TIMEOUT):
        return True
    if error_type == ERROR_EXEC_FAILED:
        low = str(detail or "").lower()
        return any(hint in low for hint in _TEMP_BUSY_HINTS)
    return False


# ---------------------------------------------------------------------------
# 熔断器（per-tool circuit breaker）
# ---------------------------------------------------------------------------
# 状态机：CLOSED（正常）→ 连续失败 N 次 → OPEN（短路）→ 冷却 C 秒 → HALF_OPEN
# （放行少量试探）→ 试探成功回 CLOSED，失败重回 OPEN 重置冷却。
# 每个工具独立计数：一个工具熔断不影响其他工具；熔断期间直接返回
# CIRCUIT_OPEN 结构化错误，不调用底层，杜绝"单工具连续失败拖垮整轮"。

def _circuit_allow(tool: str) -> tuple[bool, dict[str, Any]]:
    """放行判定：返回 (是否放行, 当前熔断状态快照)。OPEN 冷却期内不放行。"""
    with _circuit_lock:
        st = _circuit_states.get(tool)
        if st is None:
            return True, {}
        now = time.time()
        if st["state"] == "OPEN":
            if now - st["opened_at"] >= _CIRCUIT_COOLDOWN:
                st["state"] = "HALF_OPEN"
                st["half_left"] = _CIRCUIT_HALF_OPEN_PROBES
            else:
                return False, dict(st)
        if st["state"] == "HALF_OPEN":
            if st["half_left"] <= 0:      # 试探配额耗尽（并发边界）：保守不放行
                return False, dict(st)
            st["half_left"] -= 1
            return True, dict(st)
        return True, dict(st)


def _circuit_record(tool: str, ok: bool) -> None:
    """按单次调用最终结果记账：成功清零连续失败；失败累加并触发熔断/重回熔断。"""
    with _circuit_lock:
        st = _circuit_states.setdefault(tool, {
            "state": "CLOSED", "failures": 0, "opened_at": 0.0, "half_left": 0,
        })
        if ok:
            if st["state"] in ("OPEN", "HALF_OPEN"):
                st["state"] = "CLOSED"
            st["failures"] = 0
            st["half_left"] = 0
            return
        st["failures"] += 1
        if st["state"] == "HALF_OPEN":
            # 试探失败 → 重回 OPEN 并重置冷却
            st["state"] = "OPEN"
            st["opened_at"] = time.time()
        elif st["state"] == "CLOSED" and st["failures"] >= _CIRCUIT_FAILURE_THRESHOLD:
            st["state"] = "OPEN"
            st["opened_at"] = time.time()


def _circuit_open_entry(tool: str, st: dict[str, Any]) -> dict[str, Any]:
    """熔断期间直接返回的可解释错误条目（不调用底层工具）。"""
    remain = max(0.0, _CIRCUIT_COOLDOWN - (time.time() - st.get("opened_at", 0.0)))
    detail = (f"工具 {tool} 已连续失败 {st.get('failures', 0)} 次，进入熔断状态"
              f"（冷却剩余 {remain:.0f}s）。本次未执行底层调用；"
              "请稍后重试，或检查网络连通、依赖可用性与参数配置。")
    return {
        "tool": tool,
        "status": "error",
        "result": {"error": detail},
        "error_type": ERROR_CIRCUIT_OPEN,
        "detail": detail,
        "duration_ms": 0.0,
        "retries": 0,
        "retryable": False,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "error_code": 2100,
        "request_id": "",
        "circuit": {"state": st.get("state", "OPEN"), "failures": st.get("failures", 0),
                    "cooldown": _CIRCUIT_COOLDOWN, "remain": round(remain, 1)},
    }


# ---------------------------------------------------------------------------
# [WGH-RSI-FIX 2026-10-23] 同失败指纹去重（防执行层雪崩）
# ---------------------------------------------------------------------------
def _failure_fingerprint(tool: str, args: dict[str, Any] | None) -> str:
    """稳定指纹：tool + 规范化参数 JSON（排序键），用于识别"同一失败重复提交"。"""
    import hashlib
    try:
        canon = json.dumps(args or {}, sort_keys=True, ensure_ascii=False,
                           default=str)
    except Exception:  # noqa: BLE001
        canon = repr(sorted((k, repr(v)) for k, v in (args or {}).items()))
    raw = f"{tool}\x1f{canon}"
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:16]


def _repeated_failure_entry(tool: str, fingerprint: str,
                            count: int) -> dict[str, Any]:
    """同指纹连续失败达到上限：直接短路返回，要求上层降级路径。"""
    detail = (f"工具 {tool} 以相同参数连续失败 {count} 次（已达上限 "
              f"{_REPEATED_FAILURE_LIMIT}），判定为重复失败，本次未执行底层调用。"
              "请降级处理：修改参数 / 更换目标路径 / 如实上报失败原因，"
              "禁止以相同参数继续重试。")
    return {
        "tool": tool,
        "status": "error",
        "result": {"error": detail},
        "error_type": ERROR_REPEATED,
        "detail": detail,
        "duration_ms": 0.0,
        "retries": 0,
        "retryable": False,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "error_code": 2101,
        "request_id": "",
        "repeated": {"fingerprint": fingerprint,
                     "fail_count": count,
                     "limit": _REPEATED_FAILURE_LIMIT},
    }


def _repeated_count(tool: str, fingerprint: str) -> int:
    with _fail_lock:
        return _fail_counts.get(tool, {}).get(fingerprint, 0)


def _repeated_record(tool: str, fingerprint: str, ok: bool) -> None:
    """成功清零 / 失败递增 同指纹计数（超过上限不再继续累计，避免溢出）。"""
    with _fail_lock:
        if ok:
            _fail_counts.pop(tool, None)
            return
        cnt = _fail_counts.setdefault(tool, {}).get(fingerprint, 0)
        if cnt < _REPEATED_FAILURE_LIMIT * 10:
            _fail_counts[tool][fingerprint] = cnt + 1


def circuit_snapshot() -> dict[str, Any]:
    """熔断器全局快照（健康检查 / 状态面板用，只读）。"""
    with _circuit_lock:
        return {
            "threshold": _CIRCUIT_FAILURE_THRESHOLD,
            "cooldown": _CIRCUIT_COOLDOWN,
            "half_open_probes": _CIRCUIT_HALF_OPEN_PROBES,
            "tools": {k: dict(v) for k, v in _circuit_states.items()},
        }


def circuit_reset(tool: str | None = None) -> int:
    """重置熔断计数：不传 tool 时全局清零，返回清理条数。"""
    with _circuit_lock:
        if tool is None:
            n = len(_circuit_states)
            _circuit_states.clear()
            return n
        n = _circuit_states.pop(tool, None) is not None
        return 1 if n else 0


# ---------------------------------------------------------------------------
# 核心 wrapper
# ---------------------------------------------------------------------------
def call_tool(registry: Any, tool: str, arguments: dict[str, Any] | None = None,
              *, timeout: float | None = None, retries: int = _DEFAULT_RETRIES,
              request_id: str | None = None,
              raise_on_error: bool = False,
              _call_fn: Callable | None = None) -> dict[str, Any]:
    """统一工具调用：timeout + 可重试错误重试 + 错误分类 + 结构化返回。

    返回（与 registry.call 的 entry 结构兼容，增补字段）：
      tool / status / result / duration_ms / timestamp / request_id / error_code
      error_type / detail / retries / retryable
    失败默认不抛异常（raise_on_error=False），返回结构化错误条目。

    _call_fn：内部透传的执行函数（install 包装时传 functools.partial(orig_call, self)，
    签名 (name, arguments, request_id=None)）；外部调用缺省为 registry.call（绑定）。
    注意：已 install 的 registry 不要再用 call_tool 直接包装同一 registry，避免双重包装。
    """
    t0 = time.time()
    tool = str(tool or "")
    # 熔断闸门：OPEN 冷却期内直接短路返回可解释错误，不调用底层工具
    _allowed, _circ = _circuit_allow(tool)
    if not _allowed:
        return _circuit_open_entry(tool, _circ)
    args = arguments or {}
    retries = max(0, int(retries or 0))
    timeout = timeout if timeout is not None else _DEFAULT_TIMEOUT
    if _call_fn is None:
        _call_fn = getattr(registry, "call")

    # [WGH-RSI-FIX 2026-10-23] 同失败指纹去重闸门：同参数连续失败 >= 上限 → 短路降级
    fp = _failure_fingerprint(tool, args)
    if _repeated_count(tool, fp) >= _REPEATED_FAILURE_LIMIT:
        return _repeated_failure_entry(tool, fp, _repeated_count(tool, fp))

    last_entry: dict[str, Any] | None = None
    last_exc: BaseException | None = None
    actual_retries = 0
    # [P0-1 2026-11-06] 远程来源标记随任务进入 tool-wrapper 线程池，
    # 否则远程请求在 preflight 中被判为 local_unrestricted 而整体失效。
    _rg_remote = _rg_capture()

    for attempt in range(retries + 1):
        try:
            if request_id:
                fut = _get_executor().submit(
                    _rg_bind(_call_fn, _rg_remote), tool, args, request_id)
            else:
                fut = _get_executor().submit(
                    _rg_bind(_call_fn, _rg_remote), tool, args)
            try:
                entry = fut.result(timeout=timeout)
            except concurrent.futures.TimeoutError:
                raise TimeoutError(f"工具执行超时: {tool} 超过 {timeout:.0f}s")
            except TimeoutError:
                raise
            last_entry = entry
            last_exc = None
            if isinstance(entry, dict) and entry.get("status") == "ok":
                break
            # 返回体即失败（registry 已下调 status）：提取文本用于分类/重试判定
            err_text = str(entry.get("result", {}).get("error") or entry.get("result"))[:400]
            if not _is_retryable(classify_error(tool, entry, detail=err_text), err_text):
                break
        except BaseException as exc:  # noqa: BLE001 —— wrapper 兜底：任何异常转结构化
            last_exc = exc
            last_entry = None
            if not _is_retryable(classify_error(tool, exception=exc, detail=str(exc)), str(exc)):
                break
        if attempt < retries:
            time.sleep(_RETRY_BACKOFF * (attempt + 1))
            actual_retries += 1

    duration_ms = round((time.time() - t0) * 1000, 1)

    # ---- 组装结构化返回 ----
    if last_entry is not None and isinstance(last_entry, dict) and last_entry.get("status") == "ok":
        out = dict(last_entry)
        out.setdefault("error_type", None)
        out.setdefault("detail", None)
        out.setdefault("retries", actual_retries)
        out.setdefault("retryable", False)
        out["duration_ms"] = duration_ms
        _circuit_record(tool, True)
        _repeated_record(tool, fp, True)   # [WGH-RSI-FIX] 成功清空同指纹连续失败计数
        return out

    # 失败路径：构建统一错误条目
    detail_text = ""
    if last_entry is not None and isinstance(last_entry, dict):
        res = last_entry.get("result")
        detail_text = _clip(res.get("error") if isinstance(res, dict) else res)
        if not detail_text:
            detail_text = _clip(last_entry.get("error") or "")
    elif last_exc is not None:
        detail_text = _clip(f"{type(last_exc).__name__}: {last_exc}")

    err_type = classify_error(tool, last_entry, last_exc, detail_text)
    out = {
        "tool": tool,
        "status": "error",
        "result": (last_entry.get("result") if last_entry is not None
                   else {"error": detail_text}),
        "error_type": err_type,
        "detail": detail_text,
        "duration_ms": duration_ms,
        "retries": actual_retries,
        "retryable": _is_retryable(err_type, detail_text),
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "error_code": (last_entry.get("error_code") if last_entry is not None else 2002),
        "request_id": (last_entry.get("request_id") if last_entry is not None
                       else (request_id or "")),
    }
    if raise_on_error:
        _circuit_record(tool, False)
        _repeated_record(tool, fp, False)   # [WGH-RSI-FIX] 失败递增同指纹计数
        raise ToolCallError(tool, err_type, detail_text, duration_ms)
    _circuit_record(tool, False)
    _repeated_record(tool, fp, False)       # [WGH-RSI-FIX] 失败递增同指纹计数
    logger.warning("工具 %s 失败: error_type=%s detail=%s duration_ms=%.0f retries=%d",
                   tool, err_type, detail_text[:120], duration_ms, actual_retries)
    return out


class ToolCallError(Exception):
    """raise_on_error=True 时抛出的结构化工具错误。"""

    def __init__(self, tool: str, error_type: str, detail: str,
                 duration_ms: float) -> None:
        self.tool = tool
        self.error_type = error_type
        self.detail = detail
        self.duration_ms = duration_ms
        super().__init__(f"[{tool}:{error_type}] {detail}")


# ---------------------------------------------------------------------------
# 零侵入接入：monkey patch ToolRegistry.call
# ---------------------------------------------------------------------------
def install(registry_module: Any = None, *, retries: int = _DEFAULT_RETRIES,
            timeout: float | None = None) -> dict[str, Any]:
    """包装 ToolRegistry.call，使既有 self.tools.call(...) 全部获得统一能力。

    幂等：重复安装直接返回已安装。与 runtime_patch / retry_guard 的链序无关
    （各层职责独立，谁先装谁在内层，均兼容）。
    """
    global _ORIG_CALL
    if registry_module is None:
        try:
            from .. import runtime_patch  # noqa: F401 —— 借道既有启动注入链
        except Exception:  # noqa: BLE001
            pass
        try:
            from . import registry as _reg_mod
        except Exception as exc:  # noqa: BLE001
            return {"installed": False, "reason": f"registry 导入失败: {exc}"}
        registry_module = _reg_mod

    reg_cls = getattr(registry_module, "ToolRegistry", None)
    if reg_cls is None:
        return {"installed": False, "reason": "ToolRegistry 缺失"}
    if getattr(reg_cls, "_ire_call_wrapper_patched", False):
        return {"installed": True, "already": True}

    orig_call = reg_cls.call
    _ORIG_CALL = orig_call

    @functools.wraps(orig_call)
    def call(self, *args, **kwargs):
        name = args[0] if args else kwargs.get("name")
        arguments = args[1] if len(args) > 1 else kwargs.get("arguments")
        # 内部重试参数透传：调用方可通过 kwargs 覆盖（registry.call 无 timeout 形参，
        # 这里专门接管 _ire_timeout / _ire_retries，不污染工具参数）。
        t = kwargs.pop("_ire_timeout", None)
        r = kwargs.pop("_ire_retries", None)
        if t is None:
            t = timeout
        if r is None:
            r = retries
        return call_tool(self, name, arguments, timeout=t, retries=r,
                         raise_on_error=False,
                         _call_fn=functools.partial(orig_call, self))

    reg_cls.call = call
    reg_cls._ire_call_wrapper_patched = True  # type: ignore[attr-defined]
    info = {"installed": True, "patched": ["ToolRegistry.call(wrapper)"],
            "timeout": timeout, "retries": retries,
            "error_types": list(ERROR_TYPES)}
    logger.info("工具调用统一 wrapper 已挂载: %s", info)
    return info


def uninstall(registry_module: Any = None) -> None:
    """回滚：恢复原始 call（仅当本模块安装过）。"""
    global _ORIG_CALL
    if _ORIG_CALL is None:
        return
    if registry_module is None:
        from . import registry as _reg_mod
        registry_module = _reg_mod
    reg_cls = getattr(registry_module, "ToolRegistry", None)
    if reg_cls is not None and getattr(reg_cls, "_ire_call_wrapper_patched", False):
        reg_cls.call = _ORIG_CALL
        reg_cls._ire_call_wrapper_patched = False  # type: ignore[attr-defined]
        _ORIG_CALL = None


# ---------------------------------------------------------------------------
# 启动健康检查（2026-10-18，V8 工具健康检查与熔断机制）
# 原则：零副作用、不真实调用网络搜索、不启动子进程；失败不抛异常，
# 返回结构化报告供启动日志 / status() 展示。网络类只做 DNS+TCP 连通探测。
# ---------------------------------------------------------------------------
def _registered_tool_names(reg: Any) -> list[str]:
    if reg is None:
        return []
    tools = getattr(reg, "tools", None)
    if isinstance(tools, dict):
        return list(tools.keys())
    keys = getattr(tools, "keys", None)
    if callable(keys):
        try:
            return list(keys())
        except Exception:  # noqa: BLE001
            return []
    return []


def _probe_read_path() -> str:
    from pathlib import Path as _Path
    try:
        from .. import config
        root = getattr(config, "PROJECT_ROOT", None)
        if root:
            return str(_Path(root) / "backend" / "path_utils.py")
    except Exception:  # noqa: BLE001
        pass
    return str(_Path(__file__).resolve().parent.parent / "path_utils.py")


def _network_probe(host: str, timeout: float = 3.0) -> dict[str, Any]:
    import socket as _socket
    import concurrent.futures as _cf
    t1 = time.time()

    def _probe() -> str:
        infos = _socket.getaddrinfo(host, 443, type=_socket.SOCK_STREAM)
        ip = infos[0][4][0]
        with _socket.create_connection((host, 443), timeout=timeout):
            pass
        return ip
    try:
        with _cf.ThreadPoolExecutor(max_workers=1) as ex:
            ip = ex.submit(_probe).result(timeout=timeout + 1.0)
        return {"status": "ok", "detail": f"DNS+TCP 连通 {host}（{ip}）",
                "latency_ms": round((time.time() - t1) * 1000, 1)}
    except Exception as exc:  # noqa: BLE001
        return {"status": "degraded",
                "detail": f"网络连通探测失败: {exc}（不影响启动，工具层由熔断兜底）",
                "latency_ms": round((time.time() - t1) * 1000, 1)}


def health_check(registry_module: Any = None,
                 probe_host: str = "www.baidu.com") -> dict[str, Any]:
    """启动时对 file_read / code_exec / 网络（web_search 链路）/ MCP 做轻量健康检查。"""
    from pathlib import Path as _Path
    t0 = time.time()
    checks: dict[str, dict[str, Any]] = {}

    # 1) file_read：文件系统读链路（读工程内真实小文件）
    try:
        probe_file = _Path(_probe_read_path())
        if probe_file.is_file():
            with probe_file.open("r", encoding="utf-8") as fh:
                head = fh.readline()
            checks["file_read"] = {"status": "ok",
                                   "detail": f"读取 {probe_file.name} 首行成功（{len(head)} 字符）",
                                   "latency_ms": round((time.time() - t0) * 1000, 1)}
        else:
            checks["file_read"] = {"status": "fail",
                                   "detail": f"探测文件不存在: {probe_file}",
                                   "latency_ms": 0}
    except Exception as exc:  # noqa: BLE001
        checks["file_read"] = {"status": "fail", "detail": str(exc), "latency_ms": 0}

    # 2) code_exec：解释器可用性 + 工具注册（不启动子进程；执行链路由熔断兜底）
    try:
        import sys as _sys
        reg_names = _registered_tool_names(registry_module)
        has_code = any(n.lower() in ("code_exec", "code", "python_exec", "exec_code")
                       for n in reg_names)
        checks["code_exec"] = {
            "status": "ok" if has_code else "degraded",
            "detail": (f"解释器 {_sys.executable} 可用；code_exec 工具"
                       f"{'已注册' if has_code else '未注册（跳过运行时探测）'}"),
            "latency_ms": round((time.time() - t0) * 1000, 1),
        }
    except Exception as exc:  # noqa: BLE001
        checks["code_exec"] = {"status": "degraded", "detail": f"注册表探测失败: {exc}",
                               "latency_ms": 0}

    # 3) 网络（web_search/web_fetch/network_request 链路）：DNS + TCP 连通探测
    checks["web_search"] = _network_probe(probe_host, timeout=3.0)

    # 4) MCP：注册表内 mcp 工具统计（连通性留待运行时，失败由熔断兜底）
    try:
        reg_names = _registered_tool_names(registry_module)
        mcp_names = [n for n in reg_names if "mcp" in n.lower()]
        checks["mcp"] = {
            "status": "ok" if mcp_names else "skip",
            "detail": (f"已注册 MCP 工具 {len(mcp_names)} 个: {mcp_names[:8]}"
                       if mcp_names else "无 MCP 工具注册（跳过）"),
            "latency_ms": round((time.time() - t0) * 1000, 1),
        }
    except Exception as exc:  # noqa: BLE001
        checks["mcp"] = {"status": "degraded", "detail": str(exc), "latency_ms": 0}

    bad = [k for k, v in checks.items() if v.get("status") == "fail"]
    degraded = [k for k, v in checks.items() if v.get("status") == "degraded"]
    overall = "fail" if bad else ("degraded" if degraded else "ok")
    return {
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "duration_ms": round((time.time() - t0) * 1000, 1),
        "overall": overall,
        "checks": checks,
        "circuit": circuit_snapshot(),
    }


def status() -> dict[str, Any]:
    return {"module": "backend.tools.call_wrapper",
            "error_types": list(ERROR_TYPES),
            "retryable": ["TIMEOUT", "NETWORK_ERROR", "EXEC_FAILED(临时占用)"],
            "non_retryable": ["PATH_INVALID", "PERMISSION_DENIED", "NOT_FOUND",
                              "VERIFY_FAILED", "UNKNOWN"],
            "circuit_open": ERROR_CIRCUIT_OPEN,
            "circuit": circuit_snapshot(),
            "health_check_available": True}
