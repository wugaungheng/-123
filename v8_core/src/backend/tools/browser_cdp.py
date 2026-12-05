"""browser_cdp —— 真实 CDP 浏览器自动化驱动（V8「通用能力」改造核心）。

替代 v7_compat.BrowserUseMCPTool 的纯端口探测占位，通过 Chrome DevTools Protocol
驱动本机真实浏览器会话，实现「打开页面 / 读取页面 / 向已登录 DeepSeek 网页版提问并读取回复 /
截图 / 状态探测」等动作。

设计原则：
1. 真实浏览器 CDP 交互，低频 + 真人化节奏（输入分块随机延时、页面加载冷却、
   ask_deepseek 全局限频冷却），禁止裸 HTTP 直连 DeepSeek 内部 API；
2. 驱动会话三通道：① attach 已有 CDP 调试端口 → ② 以项目专用
   data/deepseek_web_profile（若存在且未被占用）启动本机 Chrome/Edge 复用登录态
   → ③ 全新临时 profile（无登录态，仅普通页面自动化）；
3. 遇验证码 / 登录墙 / 风控时**不硬闯**，返回 need_human=True 信号，等待人工介入；
4. 绝不读取 Cookies / Login Data / Local State 等凭据文件内容，只做 DOM 级交互。

依赖：websocket-client（venv 已具备）；浏览器优先 Chrome，其次 Edge。
"""

from __future__ import annotations

import base64
import json
import os
import random
import re
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

from .registry import BaseTool
__all__ = ["CDPError", "CDPConn", "cdp_status", "cdp_open", "cdp_read_page", "cdp_screenshot", "cdp_ask_deepseek", "BrowserCDPTool"]

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_DS_PROFILE = PROJECT_ROOT / "data" / "deepseek_web_profile"

_BROWSER_EXES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]
_DEEPSEEK_URL = "https://chat.deepseek.com/"
# 冷却状态（进程级）：deepseek ask 最小间隔、普通动作最小间隔
_rate_lock = threading.Lock()
_rate_state = {"last_ask": 0.0, "last_action": 0.0}


# ---------------------------------------------------------------------------
# CDP 连接基础
# ---------------------------------------------------------------------------
class CDPError(RuntimeError):
    pass


class CDPConn:
    """极简 CDP 客户端：WebSocket 同步请求/响应。"""

    def __init__(self, ws_url: str, timeout: float = 30.0) -> None:
        try:
            import websocket  # type: ignore
        except ImportError as exc:  # pragma: no cover
            raise CDPError("缺少 websocket-client 依赖，请先 pip install websocket-client") from exc
        self._ws = websocket.create_connection(ws_url, timeout=timeout, enable_multithread=True)
        self._mid = 0
        self._lock = threading.Lock()

    def send(self, method: str, params: Optional[dict] = None, timeout: float = 30.0) -> dict:
        with self._lock:
            self._mid += 1
            mid = self._mid
            self._ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
            deadline = time.time() + timeout
            while True:
                remain = deadline - time.time()
                if remain <= 0:
                    raise CDPError(f"CDP 请求超时: {method}")
                self._ws.settimeout(remain)
                msg = json.loads(self._ws.recv())
                if msg.get("id") == mid:
                    if "error" in msg:
                        raise CDPError(f"CDP {method} 错误: {msg['error']}")
                    return msg.get("result") or {}
        # pragma: no cover
        return {}

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:  # noqa: BLE001
            pass


def _http_json(url: str, method: str = "GET", timeout: float = 3.0) -> Any:
    req = urllib.request.Request(url, method=method,
                                 headers={"User-Agent": "ire-agi-cdp/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _find_open_cdp_port(ports: list[int]) -> Optional[int]:
    for p in ports:
        try:
            ver = _http_json(f"http://127.0.0.1:{p}/json/version", timeout=0.8)
            if isinstance(ver, dict) and ver.get("webSocketDebuggerUrl"):
                return p
        except Exception:  # noqa: BLE001
            continue
    return None


def _first_browser_exe() -> Optional[str]:
    for exe in _BROWSER_EXES:
        if exe and Path(exe).exists():
            return exe
    return None


def _pick_free_port(start: int = 9222, end: int = 9242) -> int:
    for p in range(start, end):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(0.2)
            if s.connect_ex(("127.0.0.1", p)) != 0:
                s.close()
                return p
            s.close()
        except Exception:  # noqa: BLE001
            continue
    raise CDPError("无可用调试端口 (9222-9242)")


def _launch_browser(profile_dir: Optional[str], port: int) -> tuple[str, str]:
    """启动浏览器实例并返回 (webSocketDebuggerUrl, 提示信息)。profile_dir=None 时用临时目录。"""
    exe = _first_browser_exe()
    if not exe:
        raise CDPError("未找到 Chrome/Edge 可执行文件，无法启动 CDP 浏览器会话")
    import tempfile
    if not profile_dir:
        profile_dir = tempfile.mkdtemp(prefix="ire_agi_cdp_")
    cmd = [exe,
           f"--remote-debugging-port={port}",
           "--remote-allow-origins=*",
           f"--user-data-dir={profile_dir}",
           "--no-first-run", "--no-default-browser-check",
           "--disable-features=msEdgeSidebarV2",
           "about:blank"]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                creationflags=flags)
    except Exception as exc:  # noqa: BLE001
        raise CDPError(f"浏览器启动失败: {exc}") from exc
    # 轮询等待调试端口就绪（最迟 25s）
    deadline = time.time() + 25
    while time.time() < deadline:
        try:
            ver = _http_json(f"http://127.0.0.1:{port}/json/version", timeout=0.8)
            if isinstance(ver, dict) and ver.get("webSocketDebuggerUrl"):
                return ver["webSocketDebuggerUrl"], str(ver.get("Browser") or ver.get("Product") or "")
        except Exception:  # noqa: BLE001
            pass
        if proc.poll() is not None:
            break
        time.sleep(0.6)
    # 启动失败诊断：区分 profile 被占用 vs 其他
    if proc.poll() is not None:
        if Path(profile_dir).exists():
            raise CDPError(
                f"浏览器启动失败(profile 可能已被占用): {profile_dir}。"
                "请关闭占用该 profile 的浏览器进程，或换用临时 profile。")
        raise CDPError("浏览器启动失败：进程提前退出")
    raise CDPError(f"调试端口 {port} 未在 25s 内就绪")


def _get_page_ws(browser_ws: str, port: int, url: str) -> str:
    """获取页面级 websocket：优先复用已打开页面，否则新建 tab。"""
    try:
        pages = _http_json(f"http://127.0.0.1:{port}/json/list", timeout=3)
        pages = [p for p in pages if isinstance(p, dict) and p.get("type") == "page"]
        if pages:
            return pages[0]["webSocketDebuggerUrl"]
    except Exception:  # noqa: BLE001
        pass
    try:
        target_url = urllib.parse.quote(url, safe="")
        new_page = _http_json(f"http://127.0.0.1:{port}/json/new?{target_url}",
                              method="PUT", timeout=5)
        if isinstance(new_page, dict) and new_page.get("webSocketDebuggerUrl"):
            return new_page["webSocketDebuggerUrl"]
    except Exception:  # noqa: BLE001
        pass
    # 兜底：用 browser ws 创建 target
    conn = CDPConn(browser_ws, timeout=10)
    try:
        target = conn.send("Target.createTarget", {"url": url})
        return target["targetId"]  # 返回占位，无法直接用 —— 走 attach 流程
    finally:
        conn.close()
    raise CDPError("无法创建/获取浏览器页面")


# ---------------------------------------------------------------------------
# 页面级操作
# ---------------------------------------------------------------------------
def _ev(conn: CDPConn, expr: str, timeout: float = 15.0) -> Any:
    res = conn.send("Runtime.evaluate", {
        "expression": expr, "returnByValue": True, "awaitPromise": True}, timeout=timeout)
    if res.get("exceptionDetails"):
        raise CDPError(f"页面 JS 执行异常: {json.dumps(res['exceptionDetails'], ensure_ascii=False)[:300]}")
    return (res.get("result") or {}).get("value")


def _wait_dom_ready(conn: CDPConn, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            st = _ev(conn, "document.readyState")
            if st == "complete":
                return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.8)
    raise CDPError(f"页面加载超时（{timeout}s）")


def _page_text(conn: CDPConn, maxlen: int = 30000) -> str:
    txt = _ev(conn, "document.body ? document.body.innerText : ''")
    if not isinstance(txt, str):
        return ""
    return txt[:maxlen]


def _page_url(conn: CDPConn) -> str:
    u = _ev(conn, "location.href")
    return u if isinstance(u, str) else ""


def _human_type(conn: CDPConn, text: str) -> None:
    """真人化输入：分块 + 随机延时。先聚焦目标元素由调用方完成。"""
    import websocket  # noqa: F401  确保依赖存在
    for i in range(0, len(text), 3):
        chunk = text[i:i + 3]
        conn.send("Input.insertText", {"text": chunk})
        time.sleep(random.uniform(0.06, 0.18))


def _press_enter(conn: CDPConn) -> None:
    for ktype in ("rawKeyDown", "keyUp"):
        conn.send("Input.dispatchKeyEvent", {
            "type": ktype, "key": "Enter", "code": "Enter",
            "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})
        time.sleep(0.05)


def _focus_input_box(conn: CDPConn) -> bool:
    """尝试聚焦聊天输入框（textarea 优先，其次 contenteditable）。返回是否找到。"""
    js = r"""
    (() => {
      const sels = ['textarea#chat-input', 'textarea[placeholder*="DeepSeek"]',
                    'textarea[placeholder*="给DeepSeek"]', 'textarea',
                    'div[contenteditable="true"]'];
      for (const s of sels) {
        const els = [...document.querySelectorAll(s)]
          .filter(el => { const r = el.getBoundingClientRect();
            return r.width > 50 && r.height > 20; });
        if (els.length) { els[els.length - 1].focus(); return true; }
      }
      return false;
    })()
    """
    try:
        return bool(_ev(conn, js))
    except Exception:  # noqa: BLE001
        return False


def _click_send(conn: CDPConn) -> None:
    """兜底点击发送按钮（aria-label/文本含「发送」或带 svg 图标的按钮）。"""
    js = r"""
    (() => {
      const cands = [...document.querySelectorAll('button, [role="button"]')];
      const hit = cands.filter(b => {
        const al = (b.getAttribute('aria-label') || '');
        const t = (b.innerText || '').trim();
        return al.includes('发送') || t.includes('发送') ||
               (b.querySelector('svg') && t.length <= 1);
      });
      if (hit.length) { hit[hit.length - 1].click(); return true; }
      return false;
    })()
    """
    try:
        _ev(conn, js)
    except Exception:  # noqa: BLE001
        pass


def _detect_web_gate(conn: CDPConn) -> dict[str, Any]:
    """检测登录墙 / 验证码 / 风控信号。不硬闯，只返回信号。"""
    url = _page_url(conn).lower()
    txt = _page_text(conn, 6000)
    low = txt.lower()
    try:
        has_captcha = bool(_ev(conn, r"""
            (() => !!document.querySelector(
              'iframe[src*="captcha"], iframe[src*="si_"], [class*="captcha" i], [id*="captcha" i]'))()
        """))
    except Exception:  # noqa: BLE001
        has_captcha = False
    captcha_markers = ["请完成安全验证", "安全验证", "拖动滑块", "完成验证", "verify you are human",
                       "captcha", "请求过于频繁", "访问受限", "操作频繁"]
    for m in captcha_markers:
        if m in low:
            return {"signal": "captcha", "detail": f"页面出现验证/风控提示: {m}", "url": url}
    login_markers = ["请登录", "立即登录", "手机号登录", "邮箱登录", "log in", "sign in",
                     "欢迎使用deepseek", "扫码登录"]
    if has_captcha:
        return {"signal": "captcha", "detail": "页面存在 captcha 元素", "url": url}
    for m in login_markers:
        if m in low:
            return {"signal": "login", "detail": f"页面疑似登录墙: {m}", "url": url}
    return {"signal": "ok", "detail": "", "url": url}


def _wait_reply_converged(conn: CDPConn, question: str, timeout: float = 240.0) -> dict[str, Any]:
    """轮询等待回复收敛。返回 {answer, waited, note}。"""
    q_snippet = (question or "").strip()[:40]
    base = _page_text(conn, 60000)
    idx = base.rfind(q_snippet)
    start_pos = (idx + len(q_snippet)) if idx >= 0 else len(base)
    last_len = -1
    stable_rounds = 0
    start = time.time()
    while time.time() - start < timeout:
        time.sleep(2.5)
        cur = _page_text(conn, 60000)
        region = cur[start_pos:].strip() if len(cur) > start_pos else ""
        # 输入未送出（输入框仍有文本）→ 说明按键未生效，尝试点发送
        if not region and (time.time() - start) < 40:
            if _focus_input_box(conn):
                _click_send(conn)
        delta = abs(len(region) - last_len) if last_len >= 0 else 10**9
        last_len = len(region)
        if delta < 30 and region:
            stable_rounds += 1
        else:
            stable_rounds = 0
        if stable_rounds >= 2:
            return {"answer": region[:6000], "waited": round(time.time() - start, 1),
                    "note": "回复已收敛（连续两轮无显著增长）"}
        if not region and (time.time() - start) > 60:
            return {"answer": "", "waited": round(time.time() - start, 1),
                    "note": "等待 60s 未见新回复，输入可能未送达"}
    cur = _page_text(conn, 60000)
    region = cur[start_pos:].strip() if len(cur) > start_pos else ""
    return {"answer": region[:6000], "waited": round(time.time() - start, 1),
            "note": "达到超时上限，返回当前可见内容"}


# ---------------------------------------------------------------------------
# 公共入口
# ---------------------------------------------------------------------------
def _cooling_ok(kind: str, ask_interval: float, action_interval: float) -> float:
    """返回还需等待的秒数（0 = 允许）。"""
    with _rate_lock:
        now = time.time()
        if kind == "ask_deepseek":
            need = _rate_state["last_ask"] + ask_interval - now
        else:
            need = _rate_state["last_action"] + action_interval - now
        if need > 0:
            return round(need, 1)
        if kind == "ask_deepseek":
            _rate_state["last_ask"] = now
        _rate_state["last_action"] = now
        return 0.0


def cdp_status() -> dict[str, Any]:
    """浏览器/CDP/profile/依赖状态探测（不启动浏览器、不读凭据内容）。"""
    from . import env_probe
    br = env_probe.probe_browsers()
    exe = _first_browser_exe()
    try:
        import websocket  # noqa: F401
        ws_ok = True
    except Exception:  # noqa: BLE001
        ws_ok = False
    ds = br.get("deepseek_web_profile") or {}
    return {
        "browser_exe": exe or None,
        "chrome": bool(br.get("installed", {}).get("chrome")),
        "edge": bool(br.get("installed", {}).get("edge")),
        "cdp_ports_open": br.get("cdp_ports_open", []),
        "deepseek_profile": {
            "path": str(DEFAULT_DS_PROFILE),
            "exists": bool(ds.get("exists")),
            "has_login_state_files": bool(ds.get("has_login_state_files")),
            "note": "仅检测存在性，未读取凭据内容",
        },
        "websocket_client_ok": ws_ok,
        "hint": "驱动真实 DeepSeek 会话需浏览器实例已带 --remote-debugging-port 启动，"
                "或以 data/deepseek_web_profile 作为 user-data-dir 启动后打开 chat.deepseek.com",
    }


def cdp_open(url: str, profile_dir: Optional[str] = None, port: Optional[int] = None) -> dict[str, Any]:
    """打开页面并读取首屏文本。"""
    wait = _cooling_ok("open", 0, 2.5)
    if wait:
        return {"success": False, "result": f"操作过于频繁，请 {wait}s 后再试", "need_human": False}
    ws_root, browser_info = _ensure_browser_session(profile_dir, port)
    page_ws = _get_page_ws(ws_root, _current_port(), url)
    conn = CDPConn(page_ws, timeout=30)
    try:
        conn.send("Page.enable")
        conn.send("Runtime.enable")
        conn.send("Page.navigate", {"url": url})
        _wait_dom_ready(conn, timeout=25)
        time.sleep(random.uniform(1.2, 2.2))
        return {"success": True, "result": f"已打开 {url}\n标题: {_ev(conn, 'document.title')}\n"
                f"正文预览: {_page_text(conn, 1500)}", "browser": browser_info,
                "need_human": False}
    finally:
        conn.close()


def cdp_read_page(profile_dir: Optional[str] = None, port: Optional[int] = None,
                  maxlen: int = 8000) -> dict[str, Any]:
    wait = _cooling_ok("read", 0, 2.0)
    if wait:
        return {"success": False, "result": f"操作过于频繁，请 {wait}s 后再试", "need_human": False}
    ws_root, browser_info = _ensure_browser_session(profile_dir, port)
    page_ws = _get_page_ws(ws_root, _current_port(), "about:blank")
    conn = CDPConn(page_ws, timeout=30)
    try:
        conn.send("Runtime.enable")
        return {"success": True, "result": _page_text(conn, maxlen), "url": _page_url(conn),
                "browser": browser_info, "need_human": False}
    finally:
        conn.close()


def cdp_screenshot(save_path: str, profile_dir: Optional[str] = None,
                   port: Optional[int] = None) -> dict[str, Any]:
    wait = _cooling_ok("screenshot", 0, 3.0)
    if wait:
        return {"success": False, "result": f"操作过于频繁，请 {wait}s 后再试", "need_human": False}
    ws_root, browser_info = _ensure_browser_session(profile_dir, port)
    page_ws = _get_page_ws(ws_root, _current_port(), "about:blank")
    conn = CDPConn(page_ws, timeout=30)
    try:
        conn.send("Page.enable")
        shot = conn.send("Page.captureScreenshot", {"format": "png", "fromSurface": True})
        data = shot.get("data", "")
        if not data:
            return {"success": False, "result": "截图返回为空", "need_human": False}
        out = Path(save_path) if save_path else PROJECT_ROOT / "temp" / "cdp_screenshot.png"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(base64.b64decode(data))
        return {"success": True, "result": f"截图已保存: {out}", "path": str(out),
                "browser": browser_info, "need_human": False}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# DeepSeek 网页兜底
# ---------------------------------------------------------------------------
def cdp_ask_deepseek(question: str, profile_dir: Optional[str] = None, port: Optional[int] = None,
                     ask_interval: float = 20.0, timeout: float = 240.0) -> dict[str, Any]:
    """驱动已登录 DeepSeek 网页版提问并读取回复。

    若未登录 / 遇验证码 / 风控 → need_human=True，不硬闯。
    禁止裸 HTTP 直连 DeepSeek 内部 API（一律走真实浏览器 DOM/CDP）。
    """
    if not (question or "").strip():
        return {"success": False, "result": "question 不能为空", "need_human": False}
    wait = _cooling_ok("ask_deepseek", ask_interval, 3.0)
    if wait:
        return {"success": False,
                "result": f"DeepSeek 网页请求限频：请 {wait}s 后再试（防封号）", "need_human": False}
    ws_root, browser_info = _ensure_browser_session(profile_dir, port)
    page_ws = _get_page_ws(ws_root, _current_port(), _DEEPSEEK_URL)
    conn = CDPConn(page_ws, timeout=30)
    try:
        conn.send("Page.enable")
        conn.send("Runtime.enable")
        conn.send("Page.navigate", {"url": _DEEPSEEK_URL})
        _wait_dom_ready(conn, timeout=30)
        time.sleep(random.uniform(2.5, 4.5))  # 页面加载 + 真人节奏

        gate = _detect_web_gate(conn)
        if gate.get("signal") != "ok":
            return {"success": False, "need_human": True,
                    "result": f"DeepSeek 页面拦截信号({gate.get('signal')})：{gate.get('detail')}。"
                              "按安全策略不硬闯，请人工登录/完成验证后重试。",
                    "url": gate.get("url"), "browser": browser_info}

        if not _focus_input_box(conn):
            return {"success": False, "need_human": True,
                    "result": "未检测到 DeepSeek 聊天输入框：可能未登录或页面结构变化，请人工确认登录态。",
                    "browser": browser_info}

        time.sleep(random.uniform(0.4, 1.0))
        _human_type(conn, question)
        time.sleep(random.uniform(0.3, 0.8))
        _press_enter(conn)
        time.sleep(random.uniform(0.8, 1.6))

        # 若输入框仍残留文本（Enter 未发送）→ 兜底点发送按钮
        left_text = _ev(conn, "(() => { const el = document.activeElement; "
                              "return el && (el.value || el.innerText || '').length > 0; })()")
        if left_text:
            _click_send(conn)

        conv = _wait_reply_converged(conn, question, timeout=timeout)
        gate2 = _detect_web_gate(conn)
        if gate2.get("signal") != "ok":
            return {"success": False, "need_human": True,
                    "result": f"回复等待期间出现拦截信号({gate2.get('signal')})：{gate2.get('detail')}",
                    "browser": browser_info}
        return {"success": True, "need_human": False, "result": conv["answer"],
                "waited": conv.get("waited"), "note": conv.get("note", ""),
                "question": question[:200], "browser": browser_info}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 会话建立（attach / 复用 profile 启动 / 临时 profile 启动）
# ---------------------------------------------------------------------------
_SESS: dict[str, Any] = {"port": 9222, "profile": None}  # 本次进程内会话状态


def _current_port() -> int:
    # 供 _get_page_ws 使用：返回当前会话端口（attach/启动后统一记录）
    return int(_SESS.get("port") or 9222)


def _ensure_browser_session(profile_dir: Optional[str], port: Optional[int]) -> tuple[str, str]:
    """返回 (browser ws url, 说明)。"""
    # 1) attach：已有开放 CDP 调试端口（若 user 显式传 port 优先探测）
    probe_ports = [port] if port else list(range(9222, 9243))
    open_p = _find_open_cdp_port(probe_ports)
    if open_p is not None:
        ver = _http_json(f"http://127.0.0.1:{open_p}/json/version", timeout=2)
        ws_root = ver["webSocketDebuggerUrl"]
        _SESS.update({"port": open_p, "profile": "<attach>"})
        return ws_root, f"attach 已有 CDP 端口 {open_p}"

    # 2) profile_dir 参数归一化
    if profile_dir and profile_dir.strip().lower() == "temp":
        profile_dir = None
    elif profile_dir and not Path(profile_dir).exists():
        raise CDPError(f"指定的 profile 目录不存在: {profile_dir}")
    if not profile_dir and DEFAULT_DS_PROFILE.exists():
        # 项目专用 DeepSeek profile：若空闲则优先复用（可携带登录态）
        profile_dir = str(DEFAULT_DS_PROFILE)

    # 已有启动实例复用（进程内）
    if profile_dir and profile_dir in str(_SESS.get("profile") or ""):
        p = _SESS.get("port")
        try:
            ver = _http_json(f"http://127.0.0.1:{p}/json/version", timeout=1.5)
            return ver["webSocketDebuggerUrl"], f"复用已启动会话 profile={profile_dir}"
        except Exception:  # noqa: BLE001
            pass

    p = port or _pick_free_port()
    ws_root, browser_info = _launch_browser(profile_dir, p)
    _SESS.update({"port": p, "profile": profile_dir or "<temp>"})
    if profile_dir:
        return ws_root, f"已启动浏览器(profile={profile_dir}) {browser_info}"
    return ws_root, f"已启动浏览器(临时 profile) {browser_info}"


# ---------------------------------------------------------------------------
# BaseTool 包装（v7_compat.BrowserUseMCPTool 委托到此）
# ---------------------------------------------------------------------------
class BrowserCDPTool(BaseTool):
    """真实 CDP 浏览器自动化（供 registry 注册 / v7 兼容层委托）。"""

    name = "browser_use"
    description = (
        "真实 CDP 浏览器自动化。驱动本机浏览器（优先复用已登录 DeepSeek 的 "
        "data/deepseek_web_profile 会话）。动作:\n"
        "- action=status: 检测浏览器/profile/CDP/登录态信号（不启动浏览器）\n"
        "- action=open url=...: 打开页面并返回正文预览\n"
        "- action=ask_deepseek question=...: 向 DeepSeek 网页版提问并读取回复（已登录会话；"
        "遇验证码/登录墙/风控返回 need_human 等待人工，低频真人化+限频防封）\n"
        "- action=read_page: 读取当前页正文\n"
        "- action=screenshot save_path=...: 页面截图\n"
        "profile_dir 可指定用户数据目录；默认项目 data/deepseek_web_profile；"
        "传 'temp' 使用全新临时 profile（无登录态）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "action": {"type": "string",
                       "description": "status/open/ask_deepseek/read_page/screenshot，默认 status"},
            "url": {"type": "string", "description": "open/导航目标 URL"},
            "question": {"type": "string", "description": "ask_deepseek 要向 DeepSeek 提问的内容"},
            "profile_dir": {"type": "string", "description": "浏览器用户数据目录；默认 data/deepseek_web_profile；'temp' 用临时目录"},
            "save_path": {"type": "string", "description": "screenshot 保存路径"},
            "timeout": {"type": "number", "description": "ask_deepseek 等待回复超时秒数，默认 240"}
        },
        "required": []
    }

    def run(self, action: str = "status", url: str = "", question: str = "",
            profile_dir: Optional[str] = None, save_path: str = "", timeout: float = 240.0,
            **kwargs) -> dict:
        # 兼容旧版 task 自然语言入口
        task = str(kwargs.get("task") or "").strip()
        if not action or action == "auto":
            if not task:
                action = "status"
            elif any(k in task for k in ("deepseek", "DeepSeek", "问", "提问", "查询", "让deepseek")):
                action = "ask_deepseek"
                if not question:
                    question = task
            elif "http" in task:
                action = "open"
                if not url:
                    m = re.search(r"https?://\S+", task)
                    if m:
                        url = m.group(0).rstrip(".,;)]}")
            elif any(k in task for k in ("截图", "screenshot")):
                action = "screenshot"
            else:
                action = "read_page"
        try:
            if action == "status":
                return {"success": True, "result": json.dumps(cdp_status(), ensure_ascii=False, indent=2),
                        "need_human": False}
            if action == "open":
                if not url:
                    return {"success": False, "result": "open 需要 url 参数", "need_human": False}
                return cdp_open(url, profile_dir=profile_dir)
            if action == "read_page":
                return cdp_read_page(profile_dir=profile_dir)
            if action == "screenshot":
                return cdp_screenshot(save_path or "temp/cdp_screenshot.png", profile_dir=profile_dir)
            if action == "ask_deepseek":
                if not question:
                    return {"success": False, "result": "ask_deepseek 需要 question 参数", "need_human": False}
                return cdp_ask_deepseek(question, profile_dir=profile_dir, timeout=float(timeout))
            return {"success": False, "result": f"未知 action: {action}", "need_human": False}
        except CDPError as exc:
            return {"success": False, "result": f"浏览器 CDP 错误: {exc}", "need_human": False}
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "result": f"browser_use 执行失败: {exc}", "need_human": False}
