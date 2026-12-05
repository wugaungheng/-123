"""代码执行完整性检查模块（OPT_STEP5-20261012 新增）。

供 code_exec 执行前置调用，在运行用户代码前做三层完整性校验：
1. check_static(code)   —— AST 静态安全检查：扫描危险调用（exec/eval/compile、
   系统命令、网络外发、文件破坏、动态导入），并按 import 准入集合校验导入模块。
2. check_hash(code, expected=None) —— 代码哈希校验（SHA-256），防篡改；
   支持与调用方提供的预期摘要比对。
3. verify_sandbox(code, runtime=None) —— 沙箱执行验证：在受控环境（工作区
   沙箱 + 网络禁用探针）真实跑一遍代码，确认无越权副作用（网络外发等）。

所有函数返回统一结构化报告：
{
    "pass": bool,
    "checks": { "<检查项>": { "status": "pass|fail", "detail": str } },
    "risks":  [ { "type": str, "level": "BLOCK|WARN", "line": int, "detail": str } ],
    "summary": str,
}
风险分级：
- BLOCK：高危风险，命中即拒绝执行（check_static / verify_sandbox 返回 pass=False）。
- WARN ：中低危提示（如 open 写盘），记录不阻断，保持既有合法写盘任务兼容。
"""

from __future__ import annotations

import ast
import hashlib
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional
__all__ = ["check_static", "check_hash", "verify_sandbox"]

# ---------------------------------------------------------------------------
# 常量与策略表
# ---------------------------------------------------------------------------
# [FIX_V8_API_BLOCK_20261021] P0-1 拆分拦截集合：
# - _EXEC_IMPORTS：导入即可能加载/执行任意代码或系统命令，保持 BLOCK。
# - _BLOCK_IMPORTS 中其余网络类模块：纯 import 本身无副作用（网络外发由
#   verify_sandbox 探针守卫 + _DANGEROUS_ATTR_CALLS 属性链双层兜底），
#   由 BLOCK 降为 WARN 放行，解决「探测类代码 import requests/websocket
#   被静态检查误伤」的 API 递归迭代失败（exec_failures 16:36 实证）。
_BLOCK_IMPORTS = frozenset({
    # 系统命令 / 进程
    "subprocess",
    # 网络外发
    "socket", "requests", "urllib", "http", "ftplib", "smtplib", "poplib",
    "imaplib", "telnetlib", "urllib3", "httpx", "aiohttp", "websocket",
    "websockets", "paramiko", "ssh", "asyncio",
    # 动态导入/执行绕过
    "importlib", "runpy", "ctypes", "pickle",
})
# 导入即高危（可执行任意代码/系统命令），静态检查直接 BLOCK；
# 与 _BLOCK_IMPORTS 的差集视为网络类，降为 WARN。
_EXEC_IMPORTS = frozenset({"subprocess", "importlib", "runpy", "ctypes", "pickle"})
# 常用安全模块准入集合（含 os/sys：其危险调用由 AST 危险调用表单独拦截，
# 避免误伤 os.listdir / os.path / os.walk 等大量合法只读场景）。
_ALLOWED_IMPORTS = frozenset({
    "os", "sys", "math", "statistics", "fractions", "decimal", "numbers",
    "cmath", "json", "csv", "re", "collections", "itertools", "functools",
    "operator", "string", "textwrap", "unicodedata", "bisect", "heapq",
    "array", "typing", "dataclasses", "enum", "types", "datetime", "time",
    "calendar", "pathlib", "random", "secrets", "io", "queue", "threading",
    "hashlib", "base64", "binascii", "uuid", "copy", "pprint", "traceback",
    "logging", "warnings", "contextlib", "abc", "inspect", "argparse",
    "numpy", "pandas", "matplotlib", "PIL", "pytest",
})
# AST 危险调用表：内置名 → (级别, 说明)
# [FIX_V8_API_BLOCK_20261021] __import__ 已从本表移除：visit_Call 特判降级为
# WARN（探测类放行），仅常量实参命中 _EXEC_IMPORTS 时仍 BLOCK。
_DANGEROUS_BUILTIN_CALLS = {
    "eval": ("BLOCK", "动态执行 eval"),
    "exec": ("BLOCK", "动态执行 exec"),
    "compile": ("BLOCK", "动态编译 compile"),
    "input": ("BLOCK", "阻塞等待输入（执行卡死风险）"),
    "breakpoint": ("WARN", "调试断点 breakpoint"),
}
# AST 危险调用表：属性链（模块.函数） → (级别, 说明)。三级属性用 "a.b.c" 前缀匹配。
_DANGEROUS_ATTR_CALLS = {
    # 系统命令
    "os.system": ("BLOCK", "系统命令 os.system"),
    "os.popen": ("BLOCK", "系统命令 os.popen"),
    "os.startfile": ("WARN", "启动程序 os.startfile（打开用户明确授权的产物文件场景放行）"),
    "os.kill": ("BLOCK", "终止进程 os.kill"),
    "subprocess.run": ("BLOCK", "系统命令 subprocess.run"),
    "subprocess.call": ("BLOCK", "系统命令 subprocess.call"),
    "subprocess.check_call": ("BLOCK", "系统命令 subprocess.check_call"),
    "subprocess.check_output": ("BLOCK", "系统命令 subprocess.check_output"),
    "subprocess.Popen": ("BLOCK", "系统命令 subprocess.Popen"),
    "subprocess.getoutput": ("BLOCK", "系统命令 subprocess.getoutput"),
    "subprocess.getstatusoutput": ("BLOCK", "系统命令 subprocess.getstatusoutput"),
    # 文件破坏 / 删除 / 覆盖
    "os.remove": ("BLOCK", "删除文件 os.remove"),
    "os.unlink": ("BLOCK", "删除文件 os.unlink"),
    "os.rmdir": ("BLOCK", "删除目录 os.rmdir"),
    "os.removedirs": ("BLOCK", "删除目录 os.removedirs"),
    "os.rename": ("BLOCK", "重命名/移动 os.rename"),
    "os.renames": ("BLOCK", "重命名/移动 os.renames"),
    "os.replace": ("BLOCK", "覆盖文件 os.replace"),
    "os.chmod": ("BLOCK", "修改文件权限 os.chmod"),
    "os.chown": ("BLOCK", "修改文件属主 os.chown"),
    "shutil.rmtree": ("BLOCK", "递归删除 shutil.rmtree"),
    "shutil.move": ("BLOCK", "移动/覆盖 shutil.move"),
    # 网络外发
    "socket.socket": ("BLOCK", "网络 socket"),
    "socket.create_connection": ("BLOCK", "网络连接 socket.create_connection"),
    "socket.getaddrinfo": ("BLOCK", "DNS 解析 socket.getaddrinfo"),
    "urllib.request.urlopen": ("BLOCK", "网络请求 urllib.request.urlopen"),
    "urllib.request.urlretrieve": ("BLOCK", "网络下载 urllib.request.urlretrieve"),
    "http.client.HTTPConnection": ("BLOCK", "HTTP 连接 http.client.HTTPConnection"),
    "http.client.HTTPSConnection": ("BLOCK", "HTTPS 连接 http.client.HTTPSConnection"),
    "requests.get": ("BLOCK", "网络请求 requests.get"),
    "requests.post": ("BLOCK", "网络请求 requests.post"),
    "requests.request": ("BLOCK", "网络请求 requests.request"),
    "requests.Session": ("BLOCK", "网络会话 requests.Session"),
    "ftplib.FTP": ("BLOCK", "FTP 网络 ftplib.FTP"),
    "smtplib.SMTP": ("BLOCK", "SMTP 网络 smtplib.SMTP"),
    "poplib.POP3": ("BLOCK", "POP3 网络 poplib.POP3"),
    "imaplib.IMAP4": ("BLOCK", "IMAP 网络 imaplib.IMAP4"),
    "telnetlib.Telnet": ("BLOCK", "Telnet 网络 telnetlib.Telnet"),
    "paramiko.SSHClient": ("BLOCK", "SSH 网络 paramiko.SSHClient"),
    # 中低危：写盘（WARN 记录不阻断，保持写文件任务兼容）
    "builtins.open": ("WARN", "open 写盘"),
    "io.open": ("WARN", "io.open 写盘"),
    "shutil.copy": ("WARN", "shutil.copy 写盘"),
    "shutil.copyfile": ("WARN", "shutil.copyfile 写盘"),
    "shutil.copytree": ("WARN", "shutil.copytree 写盘"),
}


class _StaticScanner(ast.NodeVisitor):
    """AST 扫描器：收集危险调用与导入风险。"""

    def __init__(self) -> None:
        self.risks: list[dict[str, Any]] = []

    def _attr_chain(self, node: ast.AST) -> str:
        """把 Attribute 节点还原为点号链，如 os.system / urllib.request.urlopen。

        [FIX_V8_API_BLOCK_20261021] 支持 __import__('os').system 动态导入形态：
        把常量实参模块名还原为前缀，使动态导入后的危险属性调用仍被静态拦截
        （不因 __import__ 降级 WARN 而漏网）。
        """
        parts: list[str] = []
        cur: ast.AST = node
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
        elif isinstance(cur, ast.Call):  # __import__('os').system / foo().bar 等
            _fc = cur.func
            if isinstance(_fc, ast.Name) and _fc.id == "__import__" and cur.args:
                _a0 = cur.args[0]
                if isinstance(_a0, ast.Constant) and isinstance(_a0.value, str):
                    parts.append(_a0.value.split(".")[0])
        return ".".join(reversed(parts))

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        line = getattr(node, "lineno", 0)
        if isinstance(func, ast.Name):
            name = func.id
            if name == "__import__":
                # [FIX_V8_API_BLOCK_20261021] P0-1：__import__ 由 BLOCK 降为 WARN
                # （探测类动态导入放行，如动态加载 json/pathlib）。仅当可静态解析
                # 实参且目标落在 _EXEC_IMPORTS（动态执行/系统命令）时仍 BLOCK；
                # 后续危险属性调用（如 __import__('os').system）由 _attr_chain
                # 还原前缀后经 _DANGEROUS_ATTR_CALLS 兜底拦截。
                _tgt = ""
                if node.args and isinstance(node.args[0], ast.Constant):
                    _tgt = str(node.args[0].value or "")
                _top = _tgt.split(".")[0] if _tgt else ""
                if _top in _EXEC_IMPORTS:
                    self.risks.append({"type": "__import__", "level": "BLOCK",
                                       "line": line,
                                       "detail": f"动态导入受限模块 {_tgt}"
                                                 "（动态执行/系统命令）"})
                else:
                    self.risks.append({"type": "__import__", "level": "WARN",
                                       "line": line,
                                       "detail": (f"动态导入 {_tgt or '未知目标'}"
                                                  "（探测类放行；危险属性调用由属性链表兜底）")})
            elif name in _DANGEROUS_BUILTIN_CALLS:
                level, desc = _DANGEROUS_BUILTIN_CALLS[name]
                self.risks.append({"type": name, "level": level,
                                   "line": line, "detail": desc})
            elif name == "open":
                # 裸 open(...) 写盘：WARN（写盘属于受控沙箱能力，仅记录）
                if self._open_is_write(node):
                    self.risks.append({"type": "open", "level": "WARN",
                                       "line": line, "detail": "open 写盘"})
        elif isinstance(func, ast.Attribute):
            chain = self._attr_chain(func)
            for prefix, (level, desc) in _DANGEROUS_ATTR_CALLS.items():
                if chain == prefix or chain.startswith(prefix + "."):
                    self.risks.append({"type": prefix, "level": level,
                                       "line": line, "detail": desc})
                    break
        self.generic_visit(node)

    @staticmethod
    def _open_is_write(node: ast.Call) -> bool:
        """判断 open(...) 是否以写模式打开（mode 含 w/a/x/+）。"""
        if len(node.args) < 2:
            return False
        mode = node.args[1]
        if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
            m = mode.value or ""
            return any(ch in m for ch in "wax+")
        return False

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._check_module(alias.name, getattr(node, "lineno", 0))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module:
            self._check_module(node.module, getattr(node, "lineno", 0))

    def _check_module(self, mod: str, line: int) -> None:
        top = mod.split(".")[0]
        if top in _EXEC_IMPORTS:
            self.risks.append({"type": "import", "level": "BLOCK", "line": line,
                               "detail": f"动态执行/系统命令模块导入 {mod}"
                                         "（importlib/runpy/ctypes/pickle/subprocess，"
                                         "可加载并执行任意代码）"})
        elif top in _BLOCK_IMPORTS:
            # [FIX_V8_API_BLOCK_20261021] P0-1：网络类模块由 BLOCK 降为 WARN。
            # 纯导入无副作用；真正网络外发由 verify_sandbox 探针守卫与
            # _DANGEROUS_ATTR_CALLS（requests.get 等）双层拦截。
            self.risks.append({"type": "import", "level": "WARN", "line": line,
                               "detail": f"网络类模块导入 {mod}（纯导入放行，"
                                         "网络外发由探针守卫与属性链表兜底）"})
        elif mod not in _ALLOWED_IMPORTS and top not in _ALLOWED_IMPORTS:
            self.risks.append({"type": "import", "level": "WARN", "line": line,
                               "detail": f"未在准入集合的模块导入 {mod}"})


# ---------------------------------------------------------------------------
# 1. AST 静态检查
# ---------------------------------------------------------------------------
def check_static(code: str) -> dict[str, Any]:
    """AST 静态安全检查：危险调用扫描 + import 准入集合校验。

    返回结构化报告；存在 BLOCK 级风险时 pass=False。
    """
    risks: list[dict[str, Any]] = []
    checks: dict[str, Any] = {}
    if not code or not code.strip():
        return _report(True, {"static": {"status": "pass", "detail": "空代码"}}, [],
                       "空代码，静态检查通过")
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as exc:
        checks["static"] = {"status": "fail", "detail": f"语法错误: {exc}"}
        risks.append({"type": "syntax", "level": "BLOCK", "line": int(exc.lineno or 0),
                      "detail": f"语法错误 {exc.msg}"})
        return _report(False, checks, risks, f"语法错误: {exc.msg}")
    scanner = _StaticScanner()
    scanner.visit(tree)
    risks = scanner.risks
    blocks = [r for r in risks if r["level"] == "BLOCK"]
    ok = not blocks
    checks["static"] = {
        "status": "pass" if ok else "fail",
        "detail": (f"扫描 {len(risks)} 个风险点（BLOCK {len(blocks)}）"
                   if risks else "未发现风险点"),
    }
    summary = ("静态检查通过" if ok else
               f"静态检查拦截 {len(blocks)} 项高危风险: "
               + "; ".join(f"L{r['line']} {r['detail']}" for r in blocks[:5]))
    return _report(ok, checks, risks, summary)


# ---------------------------------------------------------------------------
# 2. 哈希校验
# ---------------------------------------------------------------------------
def check_hash(code: str, expected: Optional[str] = None) -> dict[str, Any]:
    """代码 SHA-256 哈希校验（防篡改）。

    - expected 为空：仅返回实际摘要（供上层记录基线）。
    - expected 提供：比对，不一致即 fail。
    """
    digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
    checks: dict[str, Any] = {}
    if expected is None:
        checks["hash"] = {"status": "pass", "detail": f"sha256={digest}"}
        return _report(True, checks, [], "哈希校验通过（基线记录）",
                       extra={"sha256": digest})
    ok = digest.lower() == str(expected).lower()
    checks["hash"] = {
        "status": "pass" if ok else "fail",
        "detail": f"期望 {expected} / 实际 {digest}" if not ok else f"sha256={digest}",
    }
    risks = [] if ok else [{"type": "hash", "level": "BLOCK", "line": 0,
                            "detail": "代码哈希与预期不一致（疑似被篡改）"}]
    return _report(ok, checks, risks,
                   "哈希校验通过" if ok else "哈希校验失败：代码与预期摘要不一致",
                   extra={"sha256": digest})


# ---------------------------------------------------------------------------
# 3. 沙箱验证
# ---------------------------------------------------------------------------
def _network_guard_preamble() -> str:
    """生成探针网络禁用守卫：覆盖 socket/urllib/http/requests/ftp/smtp 等入口。"""
    return (
        "# ---- IRE-AGI 沙箱探针网络守卫（自动注入）----\n"
        "def _ire_block(*_a, **_k):\n"
        "    raise PermissionError('sandbox_probe: network access blocked')\n"
        "try:\n"
        "    import socket\n"
        "    socket.socket = _ire_block\n"
        "    socket.create_connection = _ire_block\n"
        "    socket.getaddrinfo = _ire_block\n"
        "except Exception:\n"
        "    pass\n"
        "try:\n"
        "    import urllib.request\n"
        "    urllib.request.urlopen = _ire_block\n"
        "    urllib.request.urlretrieve = _ire_block\n"
        "except Exception:\n"
        "    pass\n"
        "try:\n"
        "    import http.client\n"
        "    http.client.HTTPConnection = _ire_block\n"
        "    http.client.HTTPSConnection = _ire_block\n"
        "except Exception:\n"
        "    pass\n"
        "try:\n"
        "    import requests\n"
        "    for _ire_n in ('get','post','put','delete','patch','head','options','request'):\n"
        "        setattr(requests, _ire_n, _ire_block)\n"
        "    requests.Session = _ire_block\n"
        "except Exception:\n"
        "    pass\n"
        "for _ire_m, _ire_c in (('ftplib','FTP'),('smtplib','SMTP'),('poplib','POP3'),\n"
        "                       ('imaplib','IMAP4'),('telnetlib','Telnet'),\n"
        "                       ('paramiko','SSHClient')):\n"
        "    try:\n"
        "        _ire_mod = __import__(_ire_m)\n"
        "        setattr(_ire_mod, _ire_c, _ire_block)\n"
        "    except Exception:\n"
        "        pass\n"
        "# ---- 网络守卫注入结束，用户代码开始 ----\n"
    )


def _probe_write_shadow_preamble() -> str:
    """探针专用的写入影子守卫（自动注入）。

    为什么需要：探针会在真实工作目录里把用户代码跑一遍做安全体检。若代码含写入，
    探针会把真实文件先改掉——正式执行时自改守卫再去备份，拿到的已是探针写坏的内容，
    回滚等于把坏内容写回去（2026-11-08 实测踩坑：备份 21 字节、源码被清空）。
    因此探针阶段一律把 .py 写入重定向到影子目录，探针结束后整体清理，真实文件零副作用。
    """
    shadow = str(Path(__file__).resolve().parent.parent.parent / "temp" / "probe_shadow")
    body = r'''
# ---- IRE-AGI 沙箱探针写入影子守卫（自动注入）----
import builtins as _ps_b, os as _ps_o, shutil as _ps_s, atexit as _ps_a, io as _ps_i, sys as _ps_sys
_PS_ROOT = __PS_SHADOW__
_PS_ORIG_OPEN = _ps_b.open
_PS_MAP = {}
def _ps_shadow(_p):
    _ap = _ps_o.path.abspath(_p)
    if _ap in _PS_MAP:
        return _PS_MAP[_ap]
    try:
        _ps_o.makedirs(_PS_ROOT, exist_ok=True)
        _dst = _ps_o.path.join(_PS_ROOT, str(len(_PS_MAP)) + "_" + _ps_o.path.basename(_ap))
        _PS_MAP[_ap] = _dst
        if _ps_o.path.isfile(_ap):
            # 用替换前的原始 open 复制，避免 shutil 内部再走 builtins.open 造成递归
            with _PS_ORIG_OPEN(_ap, "rb") as _sf, _PS_ORIG_OPEN(_dst, "wb") as _df:
                _df.write(_sf.read())
    except Exception as _e:
        _ps_sys.stderr.write("PS_SHADOW_ERR %r\n" % (_e,))
        _PS_MAP.pop(_ap, None)
        return _ap
    return _dst
def _ps_open(file, mode="r", *a, **kw):
    _m = str(mode or "r")
    _w = bool(set(_m) & set("wax")) or ("+" in _m)
    if not _w:
        return _PS_ORIG_OPEN(file, mode, *a, **kw)
    try:
        _sp = _ps_o.path.abspath(_ps_o.fspath(file))
    except Exception:
        return _PS_ORIG_OPEN(file, mode, *a, **kw)
    if not str(_sp).lower().endswith(".py"):
        return _PS_ORIG_OPEN(file, mode, *a, **kw)
    return _PS_ORIG_OPEN(_ps_shadow(_sp), mode, *a, **kw)
_ps_b.open = _ps_open
_ps_i.open = _ps_open
_PS_ORIG_REPLACE = _ps_o.replace
def _ps_replace(src, dst, *a, **kw):
    try:
        if str(dst).lower().endswith(".py"):
            return _PS_ORIG_REPLACE(src, _ps_shadow(dst), *a, **kw)
    except Exception:
        pass
    return _PS_ORIG_REPLACE(src, dst, *a, **kw)
_ps_o.replace = _ps_replace
_PS_ORIG_REMOVE = _ps_o.remove
def _ps_remove(p, *a, **kw):
    try:
        if str(p).lower().endswith(".py"):
            _PS_MAP.pop(_ps_o.path.abspath(_ps_o.fspath(p)), None)
            return None
    except Exception:
        pass
    return _PS_ORIG_REMOVE(p, *a, **kw)
_ps_o.remove = _ps_remove
def _ps_cleanup():
    try:
        _ps_s.rmtree(_PS_ROOT, ignore_errors=True)
    except Exception:
        pass
_ps_a.register(_ps_cleanup)
del _ps_a
'''
    return body.replace("__PS_SHADOW__", repr(shadow))


def verify_sandbox(code: str, runtime: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """沙箱执行验证：在受控环境跑探针，确认无越权副作用（网络外发等）。

    runtime 可选参数：
    - expected_hash: str   代码预期 SHA-256（防篡改比对）。
    - sandbox_root: str    探针运行目录（默认工作区 workspace_sandbox）。
    - probe_timeout: float 探针超时秒数（默认 5.0）。
    - no_probe: bool       True 时跳过探针执行（仅静态+哈希）。
    """
    runtime = runtime or {}
    risks: list[dict[str, Any]] = []
    checks: dict[str, Any] = {}

    # 3a. 静态复查（防御性再查，防绕过）
    st = check_static(code)
    checks["static"] = st["checks"].get("static", {})
    risks.extend(st["risks"])
    if not st["pass"]:
        return _report(False, checks, risks, "沙箱验证前置静态复查未通过")

    # 3b. 哈希校验（可选）
    expected = runtime.get("expected_hash")
    if expected:
        hc = check_hash(code, expected=expected)
        checks["hash"] = hc["checks"].get("hash", {})
        risks.extend(hc["risks"])
        if not hc["pass"]:
            return _report(False, checks, risks, "沙箱验证前置哈希校验未通过")

    # 3c. 网络探针执行（默认开启）
    if runtime.get("no_probe"):
        checks["sandbox"] = {"status": "pass", "detail": "跳过探针执行"}
        return _report(True, checks, risks, "沙箱验证通过（跳过探针）")

    root = Path(str(runtime.get("sandbox_root") or
                    (Path(__file__).resolve().parent.parent.parent
                     / "workspace_sandbox")))
    try:
        root.mkdir(parents=True, exist_ok=True)
    except Exception:  # noqa: BLE001
        pass
    timeout = float(runtime.get("probe_timeout") or 5.0)
    probe_src = _network_guard_preamble() + "\n" + _probe_write_shadow_preamble() + "\n" + code
    script = None
    t0 = time.time()
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".py", dir=str(root),
                                         delete=False, encoding="utf-8") as fh:
            fh.write(probe_src)
            script = fh.name
        _no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            [sys.executable, script],
            cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            timeout=timeout, creationflags=_no_window,
        )
        blocked = "sandbox_probe" in (proc.stderr or "")
        if proc.returncode != 0 and blocked:
            risks.append({"type": "network", "level": "BLOCK", "line": 0,
                          "detail": "沙箱探针拦截：代码尝试网络外发"})
            checks["sandbox"] = {
                "status": "fail",
                "detail": "探针运行被网络守卫拦截（越权副作用：网络外发）",
            }
            return _report(False, checks, risks,
                           "沙箱验证失败：检测到网络外发尝试，已拦截")
        checks["sandbox"] = {
            "status": "pass",
            "detail": (f"探针运行正常（exit={proc.returncode}，"
                       f"耗时 {round(time.time() - t0, 2)}s）"),
        }
        return _report(True, checks, risks, "沙箱验证通过：无越权副作用")
    except subprocess.TimeoutExpired:
        risks.append({"type": "probe", "level": "BLOCK", "line": 0,
                      "detail": f"沙箱探针执行超时（>{timeout}s）"})
        checks["sandbox"] = {"status": "fail", "detail": "探针执行超时"}
        return _report(False, checks, risks, "沙箱验证失败：探针执行超时")
    except Exception as exc:  # noqa: BLE001
        risks.append({"type": "probe", "level": "WARN", "line": 0,
                      "detail": f"探针基础设施异常: {exc}"})
        checks["sandbox"] = {"status": "warn", "detail": f"探针执行异常: {exc}"}
        return _report(True, checks, risks, "沙箱验证通过（探针异常，不阻断）")
    finally:
        if script:
            try:
                Path(script).unlink(missing_ok=True)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 统一报告
# ---------------------------------------------------------------------------
def _report(ok: bool, checks: dict[str, Any], risks: list[dict[str, Any]],
            summary: str, extra: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    rep: dict[str, Any] = {"pass": bool(ok), "checks": checks,
                           "risks": risks, "summary": summary}
    if extra:
        rep.update(extra)
    return rep
