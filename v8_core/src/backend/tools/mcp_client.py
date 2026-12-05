"""MCP 客户端工具：连接外部 MCP 服务器，列出并调用其工具。

V8 通过 stdio + JSON-RPC 2.0（Content-Length 帧）与 MCP 服务器通信，
支持任意符合 MCP 规范的服务器（如 v7 的 mcp_test_server.py）。
服务器列表可通过 backend/tools/mcp_servers.json 或环境变量 IRE_MCP_SERVERS 扩展。
"""

from __future__ import annotations

import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from typing import Any

from .registry import BaseTool, ToolError
__all__ = ["MCPConnection", "MCPListTool", "MCPCallTool", "auto_start_mcp_services"]

logger = logging.getLogger("ire_agi.tools.mcp")

# 默认 MCP 服务器配置：名称 -> 启动命令（list[str]）
DEFAULT_MCP_SERVERS: dict[str, list[str]] = {
    "test-server": [
        sys.executable,
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp_test_server_win.py"),
    ],
}


def _load_server_config() -> dict[str, list[str]]:
    """从默认配置 / mcp_servers.json / 环境变量合并 MCP 服务器列表。"""
    servers: dict[str, list[str]] = dict(DEFAULT_MCP_SERVERS)
    cfg = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp_servers.json")
    if os.path.exists(cfg):
        try:
            with open(cfg, encoding="utf-8") as f:
                servers.update(json.load(f))
        except Exception as exc:  # noqa: BLE001
            logger.warning("mcp_servers.json 解析失败: %s", exc)
    env = os.environ.get("IRE_MCP_SERVERS", "")
    if env:
        try:
            servers.update(json.loads(env))
        except Exception as exc:  # noqa: BLE001
            logger.warning("IRE_MCP_SERVERS 解析失败: %s", exc)
    return servers


class MCPConnection:
    """单个 MCP 服务器的 stdio 连接（懒启动，进程复用）。"""

    def __init__(self, name: str, command: list[str], timeout: float = 30.0) -> None:
        self.name = name
        self.command = command
        self.timeout = timeout
        self.proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._req_id = 0

    # ---------- 底层帧读写 ----------
    def _send(self, msg: dict) -> None:
        body = json.dumps(msg, ensure_ascii=False).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        if self.proc is None or self.proc.stdin is None:
            raise ToolError(f"MCP 服务器 {self.name} 未启动")
        self.proc.stdin.write(header + body)
        self.proc.stdin.flush()

    def _receive(self) -> dict:
        if self.proc is None or self.proc.stdout is None:
            raise ToolError(f"MCP 服务器 {self.name} 未启动")
        result_queue: queue.Queue[dict | Exception | None] = queue.Queue()

        def _read() -> None:
            try:
                length: int | None = None
                while True:
                    line = self.proc.stdout.readline()  # type: ignore[union-attr]
                    if not line:
                        result_queue.put(ToolError(f"MCP 服务器 {self.name} 已退出"))
                        return
                    line = line.decode("ascii", errors="ignore").strip()
                    if not line:
                        break
                    if line.lower().startswith("content-length:"):
                        length = int(line.split(":", 1)[1].strip())
                if length is None:
                    result_queue.put(ToolError("MCP 响应缺少 Content-Length"))
                    return
                body = self.proc.stdout.read(length)  # type: ignore[union-attr]
                result_queue.put(json.loads(body))
            except Exception as exc:  # noqa: BLE001
                result_queue.put(exc)

        t = threading.Thread(target=_read, daemon=True)
        t.start()
        t.join(self.timeout)
        if t.is_alive():
            # P1-2：子进程僵死不留下落——kill 清理并置为未启动状态，调用方可重试全新拉起
            self._kill_proc()
            raise ToolError(f"MCP 服务器 {self.name} 响应超时（已终止子进程）")
        item = result_queue.get()
        if isinstance(item, Exception):
            raise item
        return item

    def _kill_proc(self) -> None:
        """终止并回收子进程（含僵死场景），置为未启动状态供重新拉起。"""
        if self.proc is None:
            return
        try:
            self.proc.terminate()
            self.proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            try:
                self.proc.kill()
            except Exception:  # noqa: BLE001
                pass
        self.proc = None

    # ---------- 会话管理 ----------
    def _ensure_started(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            return
        self.proc = subprocess.Popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self._request_nowait({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "ire-agi-v8", "version": "8.0"},
        }})
        self._send_nowait({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        logger.info("MCP 服务器 %s 已连接", self.name)

    def _send_nowait(self, msg: dict) -> None:
        with self._lock:
            self._send(msg)

    def _request_nowait(self, msg: dict) -> dict:
        self._req_id += 1
        msg["id"] = self._req_id
        with self._lock:
            self._send(msg)
            resp = self._receive()
        if "error" in resp:
            raise ToolError(f"MCP 错误: {resp['error']}")
        return resp.get("result", {})

    # ---------- MCP 方法 ----------
    def list_tools(self) -> list[dict[str, Any]]:
        self._ensure_started()
        result = self._request_nowait({"jsonrpc": "2.0", "method": "tools/list", "params": {}})
        return result.get("tools", [])

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        self._ensure_started()
        result = self._request_nowait({
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        })
        texts = [c.get("text", "") for c in result.get("content", [])
                 if isinstance(c, dict) and c.get("type") == "text"]
        if texts:
            joined = "\n".join(texts)
            try:
                return json.loads(joined)
            except (ValueError, TypeError):
                return joined
        if result.get("structuredContent") is not None:
            return result["structuredContent"]
        return result

    def close(self) -> None:
        self._kill_proc()


_connections: dict[str, MCPConnection] = {}


def _get_connection(name: str) -> MCPConnection:
    servers = _load_server_config()
    if name not in servers:
        raise ToolError(f"未知 MCP 服务器: {name}，可用: {list(servers)}")
    conn = _connections.get(name)
    if conn is None:
        conn = MCPConnection(name, servers[name])
        _connections[name] = conn
    return conn


class MCPListTool(BaseTool):
    """列出 MCP 服务器的可用工具。"""

    name = "mcp_list"
    description = ("列出已配置 MCP 服务器（默认 test-server）中的全部可用工具。"
                   "可用于发现外部 MCP 服务的能力清单。")
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "server": {"type": "string", "description": "MCP 服务器名称，默认 test-server"},
        },
    }

    def run(self, server: str = "test-server", **kwargs: Any) -> Any:
        conn = _get_connection(server)
        tools = conn.list_tools()
        return {"server": server, "tools": tools}


class MCPCallTool(BaseTool):
    """调用 MCP 服务器上的工具。"""

    name = "mcp_call"
    description = ("调用 MCP 服务器上的工具（如 test-server 的 echo / add）。"
                   "arguments 为工具参数对象。")
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "server": {"type": "string", "description": "MCP 服务器名称，默认 test-server"},
            "tool": {"type": "string", "description": "MCP 工具名"},
            "arguments": {"type": "object", "description": "MCP 工具参数"},
        },
        "required": ["tool"],
    }

    def run(self, tool: str = "", server: str = "test-server",
            arguments: dict[str, Any] | None = None, timeout: float = 30.0,
            max_retries: int = 2, **kwargs: Any) -> Any:
        if not tool or not str(tool).strip():
            # 必填参数缺失：主动探测可用工具并给出结构化指引，供上层（LLM/自检）自愈，
            # 避免抛裸 TypeError("missing 1 required positional argument: 'tool'")。
            names: list[str] = []
            probe_err = ""
            try:
                conn = _get_connection(server)
                names = [t.get("name", "") for t in conn.list_tools()]
            except Exception as exc:  # noqa: BLE001
                probe_err = f"（探测失败: {exc}）"
            avail = "、".join(names) if names else "无可用工具或服务器不可达"
            raise ToolError(
                "mcp_call 缺少必填参数 tool。用法："
                f'{{"tool": "<工具名>", "server": "{server}", "arguments": {{...}}}}；'
                f"服务器 {server} 当前可用工具: {avail}{probe_err}"
            )
        try:
            conn = _get_connection(server)
        except Exception as exc:  # noqa: BLE001
            # P1-2：连接/拉起失败不抛裸异常，返回显式 status/error
            return {"server": server, "tool": tool, "result": None,
                    "status": "error",
                    "error": f"无法连接 MCP 服务器 {server}: {exc}"}
        last_err = ""
        # P1-2：调用级重试（默认 2 次重试，共 3 次尝试）。进程退出/僵死时清理缓存，
        # 重试时由 _ensure_started 全新拉起；整体超时由 _receive 内 timeout 生效并发起 kill。
        for attempt in range(max_retries + 1):
            try:
                result = conn.call_tool(tool, arguments or {})
                return {"server": server, "tool": tool, "result": result, "status": "ok"}
            except ToolError as exc:
                last_err = str(exc)
                # 服务器进程已退出/异常：重置连接，重试时重新拉起
                if getattr(conn, "proc", None) is None or conn.proc.poll() is not None:
                    conn._kill_proc()  # noqa: SLF001
                if attempt < max_retries:
                    time.sleep(0.5 * (attempt + 1))
                    continue
        return {"server": server, "tool": tool, "result": None,
                "status": "error", "error": last_err}


# ---------------------------------------------------------------------------
# 自动启动 browser-use MCP 服务（等价 V7 ire_agi_v7.py _auto_start_mcp_services）
# ---------------------------------------------------------------------------
_MCP_BROWSER_USE_HOST = "127.0.0.1"
_MCP_BROWSER_USE_PORT = 8383
_MCP_BROWSER_USE_DIR = r"C:\IRE-AGI\mcp-browser-use"


def _probe_port(host: str, port: int, timeout: float = 2.0) -> bool:
    """快速探测 TCP 端口是否可达。"""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect((host, port))
        s.close()
        return True
    except (socket.timeout, ConnectionRefusedError, OSError):
        return False


# WSL 侧常驻服务：Ubuntu 发行版内以 systemd 托管 mcp-browser-use.service / ollama.service
_WSL_DISTRO = "Ubuntu"
_WSL_WAKE_WAIT_S = 30.0


def _try_wake_wsl(
    host: str = _MCP_BROWSER_USE_HOST,
    port: int = _MCP_BROWSER_USE_PORT,
    distro: str = _WSL_DISTRO,
    wait_s: float = _WSL_WAKE_WAIT_S,
) -> bool:
    """唤醒 WSL 发行版，等待其 systemd 常驻的 browser-use MCP 服务就绪。

    WSL 实例启动后 systemd 自动拉起 mcp-browser-use.service（监听 host:port）。
    本函数阻塞至端口可达或超时；非 Windows / WSL 不可用时返回 False，
    由调用方回退到 Windows 侧 uv 拉起逻辑。
    """
    if os.name != "nt":
        return False
    try:
        subprocess.run(
            ["wsl.exe", "-d", distro, "-e", "true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=wait_s,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:
        print(f"[MCP Auto] 唤醒 WSL({distro}) 失败: {exc}")
        return False
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if _probe_port(host, port, timeout=1.5):
            print(f"[MCP Auto] WSL({distro}) 已就绪，browser-use 服务在端口 {port} 监听")
            return True
        time.sleep(1.0)
    print(f"[MCP Auto] WSL({distro}) 已唤醒，但端口 {port} 在 {wait_s:.0f}s 内未就绪")
    return False


def auto_start_mcp_services(
    host: str = _MCP_BROWSER_USE_HOST,
    port: int = _MCP_BROWSER_USE_PORT,
    mcp_dir: str = _MCP_BROWSER_USE_DIR,
) -> subprocess.Popen | None:
    """自动检测并启动 browser-use MCP 服务。

    - 端口可达：说明服务已在运行，直接返回 None。
    - 端口不可达：先唤醒 WSL 发行版（其 systemd 自启 mcp-browser-use.service，
      端口随之可达），成功返回 None。
    - WSL 唤醒失败且 mcp_dir 存在：以 cwd=mcp_dir 无窗口拉起
      `uv run mcp-server-browser-use server`（DEVNULL + CREATE_NO_WINDOW/
      DETACHED_PROCESS，Windows 兼容），返回 Popen 进程。
    - 目录缺失或启动失败：仅打印诊断，返回 None。

    探测超时 2 秒且 Popen 立即返回，不阻塞调用方。
    """
    if _probe_port(host, port):
        print(f"[MCP Auto] browser-use 服务已在端口 {port} 运行")
        return None
    # 端口不通：先唤醒 WSL 常驻实例，避免在 Windows 侧执行 uv run
    # （uv 会被 Smart App Control 拦截并弹窗）
    if _try_wake_wsl(host, port):
        return None
    if not os.path.isdir(mcp_dir):
        print(f"[MCP Auto] mcp-browser-use 目录未找到: {mcp_dir}")
        return None
    try:
        print(f"[MCP Auto] 正在启动 browser-use MCP 服务 (cwd={mcp_dir})...")
        flags = 0
        if os.name == "nt":  # Windows：无窗口 + 脱离控制台，避免弹黑窗
            flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
            flags |= getattr(subprocess, "DETACHED_PROCESS", 0)
        proc = subprocess.Popen(
            ["uv", "run", "mcp-server-browser-use", "server"],
            cwd=mcp_dir,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        print(f"[MCP Auto] browser-use MCP 服务已启动（端口 {port}）pid={proc.pid}")
        return proc
    except Exception as exc:  # noqa: BLE001
        print(f"[MCP Auto] 启动失败: {exc}")
        return None
