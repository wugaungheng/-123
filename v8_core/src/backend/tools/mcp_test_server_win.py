"""Windows 兼容 MCP 测试服务器：echo + add 工具。

与 v7 的 mcp_test_server.py 协议一致（stdio + JSON-RPC 2.0 + Content-Length 帧），
但改为同步读写 stdin/stdout，规避 Windows ProactorEventLoop 管道缺陷。
"""

import json
import sys
__all__ = ["send", "recv", "main"]

TOOLS = [
    {
        "name": "echo",
        "description": "Echo back the message",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "The message to echo"}
            },
            "required": ["message"],
        },
    },
    {
        "name": "add",
        "description": "Add two numbers",
        "inputSchema": {
            "type": "object",
            "properties": {
                "a": {"type": "number", "description": "First number"},
                "b": {"type": "number", "description": "Second number"},
            },
            "required": ["a", "b"],
        },
    },
]


def send(msg: dict) -> None:
    body = json.dumps(msg, ensure_ascii=False).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    sys.stdout.buffer.write(header + body)
    sys.stdout.buffer.flush()


def recv() -> dict | None:
    line = sys.stdin.buffer.readline()
    if not line:
        return None
    line = line.decode("ascii", errors="ignore").strip()
    if not line.lower().startswith("content-length:"):
        return None
    length = int(line.split(":", 1)[1].strip())
    sys.stdin.buffer.readline()  # blank line
    body = sys.stdin.buffer.read(length)
    return json.loads(body)


def main() -> int:
    req = recv()  # initialize
    if req is None:
        return 1
    send({
        "jsonrpc": "2.0",
        "id": req["id"],
        "result": {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "test-server", "version": "1.0"},
        },
    })
    recv()  # notifications/initialized

    while True:
        req = recv()
        if req is None:
            break
        method = req.get("method", "")
        rid = req.get("id")
        if method == "tools/list":
            send({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            params = req.get("params", {})
            tname = params.get("name", "")
            args = params.get("arguments", {})
            if tname == "echo":
                text = args.get("message", "")
            elif tname == "add":
                text = str(args.get("a", 0) + args.get("b", 0))
            else:
                text = f"unknown tool: {tname}"
            send({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": text}]},
            })
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
    return 0


if __name__ == "__main__":
    sys.exit(main())
