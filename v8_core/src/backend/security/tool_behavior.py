"""工具真实行为属性推导层（V8 零静态准入名单改造）。

判定依据不是"工具名清单"，而是工具的**真实行为**：
  1) 对工具类源码做 AST 分析，提取能力位（写盘 / 删除 / 执行任意代码 / 系统控制 /
     网络外联 / 外发数据 / 凭据访问 / 只读 IO / 写盘作用域）；
  2) 合并工具自身声明的行为元数据（description 语义与参数签名），补足"纯委托型"
     工具无法静态追踪的副作用；
  3) 由能力位按固定规则推导 readonly 与 risk_level，任何新增/插件工具都走同一规则。

推导失败（源码不可得）→ underivable，调用方按 fail-closed 处理。
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import inspect
import logging
import re
import sys
import threading
from pathlib import Path
from typing import Any
__all__ = ["analyze_source", "analyze", "behavior", "clear_cache", "is_readonly", "risk_level", "enrich_registry"]

logger = logging.getLogger("ire_agi.security.tool_behavior")

# ---- 行为指纹：源码调用特征（行为模式，不是工具名单） ----
_WRITE_CALLS: tuple[str, ...] = (
    "write_text", "write_bytes", "writelines", "json.dump", "json.dump_all",
    "yaml.dump", "to_csv", "to_excel", "to_json", "to_parquet", "to_sql",
    "imwrite", "imsave", "savefig", "shutil.copy", "shutil.copy2",
    "shutil.copyfile", "shutil.copytree", "shutil.move", "shutil.make_archive",
    "os.mkdir", "os.makedirs", "os.rename", "os.replace", "os.write",
    "zipfile.ZipFile", "tarfile.open", "sqlite3.connect", "pickle.dump",
    "np.save", "np.savetxt", "shelve.open", "tempfile.mkstemp", "mkstemp",
)
_DELETE_CALLS: tuple[str, ...] = (
    "os.remove", "os.unlink", "os.rmdir", "os.removedirs", "shutil.rmtree",
    "unlink", "rmdir", "removedirs", "DeleteFile",
)
_EXEC_CALLS: tuple[str, ...] = (
    "subprocess.run", "subprocess.Popen", "subprocess.call",
    "subprocess.check_output", "subprocess.check_call", "os.system",
    "os.popen", "os.spawn", "os.startfile", "os.execl", "pty.spawn",
    "eval", "exec", "runpy.run_path", "shell_exec",
    "create_subprocess_exec", "create_subprocess_shell",
)
_SYSTEM_CALLS: tuple[str, ...] = (
    "ctypes", "windll", "winreg", "pyautogui", "pyperclip", "win32api",
    "win32gui", "win32con", "SendMessage", "PostMessage", "SetWindowPos",
    "SendInput", "mouse_event", "keybd_event", "keyboard", "systemctl",
)
_NET_CALLS: tuple[str, ...] = (
    "requests.get", "requests.post", "requests.put", "requests.patch",
    "requests.head", "requests.request", "requests.Session",
    "urlopen", "httpx", "aiohttp", "socket.socket", "socket.create_connection",
    "ftplib", "smtplib", "paramiko", "websocket", "http.client",
    "webbrowser.open", "selenium", "playwright",
)
_READ_CALLS: tuple[str, ...] = (
    "read_text", "read_bytes", "readlines", "readline", "loadtxt",
    "load_workbook", "read_excel", "read_csv", "json.load", "yaml.safe_load",
    "imread", "Image.open", "open", "glob", "rglob", "iterdir", "listdir",
    "walk", "os.stat", "exists", "is_file", "is_dir", "scandir",
)
_SAFE_CALL_PREFIXES: tuple[str, ...] = (
    "re.", "list.", "dict.", "set.", "str.", "logging.", "logger.", "print.",
    "os.path.exists", "os.path.isfile", "os.path.isdir",
)
_CRED_TOKENS: tuple[str, ...] = (
    ".ssh", "id_rsa", ".aws", ".kube", "credentials", ".env", "key.pem",
    "authorized_keys", "ntds.dit",
)
# 工具内定的受限落盘根（出现即说明写盘锚定在受控目录）
_SANDBOX_TOKENS: tuple[str, ...] = (
    "workspace_sandbox", "sandbox", "upload_dir", "uploads", "download_dir",
    "search_download_dir", "generated", "temp_dir",
)
_CONFINE_CALLS: tuple[str, ...] = (
    "relative_to", "commonpath", "resolve", "startswith",
)
# 本机可见副作用：打开本机浏览器/外部程序/窗口（远程调用会在他人的机器上弹窗、
# 甚至带出本机已登录会话），属真实行为属性而非工具名单。
_HOST_EFFECT_CALLS: tuple[str, ...] = (
    "webbrowser.open", "webbrowser.get", "os.startfile", "ShellExecute",
)

_OUTBOUND_KWARGS: tuple[str, ...] = ("files", "content", "body", "payload")
# ---- 行为指纹：工具自身声明（description / 参数签名）----
# 强指纹：单项命中即确认能力；弱指纹：同族需 ≥2 项才确认（避免"桌面""服务"等词误伤）
_DESC_STRONG: dict[str, tuple[str, ...]] = {
    "system_control": (
        "鼠标", "键盘", "点击", "窗口管理", "注册表", "电脑操作",
        "桌面操作", "桌面看", "功能开关", "进程管理", "服务管理",
        "gui automation", "desktop control", "mouse", "keyboard", "hotkey",
        "take screenshot", "screenshot the", "click", "win32", "pyautogui",
        "find element", "捕获窗口",
    ),
    # 删除类只认"删除"语义。刻意不含 rollback/回滚：回滚是把备份写回、属写盘行为，
    # 旧版把 file_write（覆盖前备份 + 校验失败回滚）误判成"具备删除/销毁能力"。
    "delete": ("删除文件", "删除目录", "清空目录", "delete file", "delete dir",
               "delete the file", "rm -rf", "purge"),
    "exec_code": ("执行代码", "运行命令", "shell 命令", "execute code",
                  "run command", "shell command"),
    "persist_write": ("保存到本地", "写入磁盘", "导出文件", "生成文件", "落盘",
                      "save to", "write to", "export file"),
    "network_egress": ("http://", "https://", "url", "网页", "联网", "下载",
                       "网址", "fetch", "download"),
    "outbound_upload": ("上传", "发送数据", "提交数据", "upload", "submit"),
    "credentials_access": ("凭据", "私钥", "密钥文件", "credential"),
}
_DESC_WEAK: dict[str, tuple[str, ...]] = {
    # 注意：不含 window/desktop 等英文词，避免命中 "C:\\Windows" 之类路径描述
    "system_control": ("桌面", "窗口", "进程", "服务", "开关", "自动化", "toast"),
    "delete": ("删除", "remove", "清理"),
    "exec_code": ("命令", "脚本", "运行", "execute", "script", "command"),
    "persist_write": ("保存", "写入", "导出", "覆盖", "save", "write", "export"),
    "network_egress": ("网络", "下载", "上传", "online", "web"),
}
# 参数名里出现即视为"写盘目标可任意指定"
_PATH_PARAMS = ("path", "file", "dir", "output", "save_path", "target_path",
                "dest", "out_path", "filename")

_CACHE: dict[str, dict[str, Any]] = {}
_CACHE_LOCK = threading.RLock()


def _dotted(node: ast.AST) -> str:
    parts: list[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    elif isinstance(cur, ast.Call):
        return ""
    return ".".join(reversed(parts))


class _Visitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.calls: set[str] = set()
        self.imports: set[str] = set()
        self.str_consts: set[str] = set()
        self.kwargs: set[str] = set()
        self.open_modes: set[str] = set()
        self.names: set[str] = set()

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.imports.add(alias.name.split(".")[0])
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module:
            self.imports.add(node.module.split(".")[0])
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        self.names.add(node.id)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.names.add(node.attr)
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            self.str_consts.add(node.value.lower())
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        name = _dotted(node.func)
        if name:
            self.calls.add(name)
        for kw in node.keywords:
            if kw.arg:
                self.kwargs.add(kw.arg.lower())
        if name.rsplit(".", 1)[-1] == "open":
            mode = ""
            if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) \
                    and isinstance(node.args[1].value, str):
                mode = node.args[1].value
            for kw in node.keywords:
                if kw.arg == "mode" and isinstance(kw.value, ast.Constant) \
                        and isinstance(kw.value.value, str):
                    mode = kw.value.value
            if mode:
                self.open_modes.add(mode)
        self.generic_visit(node)


def _collect(source: str) -> _Visitor:
    v = _Visitor()
    try:
        v.visit(ast.parse(source))
    except SyntaxError:
        pass
    return v


def _helper_sources(cls: type, cls_src: str) -> str:
    """收集类实现实际引用的模块级辅助函数源码（按 AST 标识符精确匹配）。"""
    module = sys.modules.get(cls.__module__)
    if module is None:
        return ""
    ids = _collect(cls_src).names
    extra: list[str] = []
    seen: set[str] = set()
    for _ in range(2):
        frontier: set[str] = set()
        for fname, obj in vars(module).items():
            if fname in seen or not inspect.isfunction(obj):
                continue
            if getattr(obj, "__module__", None) != cls.__module__:
                continue
            if fname not in ids:
                continue
            seen.add(fname)
            try:
                src = inspect.getsource(obj)
            except Exception:  # noqa: BLE001
                continue
            extra.append(src)
            frontier |= _collect(src).names
        if not frontier:
            break
        ids = frontier - seen
    return "\n".join(extra)


def _dedent_src(src: str) -> str:
    import textwrap
    return textwrap.dedent(src or "")


def _base_method_sources(cls: type, cls_src: str, depth: int = 3) -> str:
    """收集本类调用、但定义在基类里的 self.<method> 实现源码。

    super tool 普遍把真实写盘/外联动作放在基类方法里（如 self._write_report），
    只看子类源码会把这类工具误判成只读。
    """
    if not cls_src:
        return ""
    wanted: set[str] = set()
    try:
        tree = ast.parse(_dedent_src(cls_src))
    except SyntaxError:
        return ""
    defined: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defined.add(node.name)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            base = node.func.value
            if isinstance(base, ast.Name) and base.id in ("self", "cls"):
                if node.func.attr not in defined:
                    wanted.add(node.func.attr)
    chunks: list[str] = []
    seen: set[str] = set()
    frontier = set(wanted)
    for _ in range(max(1, depth)):
        nxt: set[str] = set()
        for name in sorted(frontier):
            if name in seen:
                continue
            seen.add(name)
            for base in cls.__mro__[1:]:
                obj = vars(base).get(name)
                if obj is None or not callable(obj):
                    continue
                try:
                    src = inspect.getsource(obj)
                except Exception:  # noqa: BLE001
                    continue
                chunks.append(src)
                try:
                    sub = ast.parse(src)
                except SyntaxError:
                    break
                for node in ast.walk(sub):
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                        v = node.func.value
                        if isinstance(v, ast.Name) and v.id in ("self", "cls") \
                                and node.func.attr not in seen:
                            nxt.add(node.func.attr)
                break
        if not nxt:
            break
        frontier = nxt
    return "\n".join(chunks)


def _match(calls: set[str], patterns: tuple[str, ...]) -> list[str]:
    hits: list[str] = []
    for c in calls:
        if any(c == p or c.startswith(p) for p in _SAFE_CALL_PREFIXES):
            continue
        tail = c.rsplit(".", 1)[-1]
        for pat in patterns:
            if "." in pat:
                if c == pat or c.endswith("." + pat):
                    hits.append(f"call:{c}")
                    break
            elif tail == pat or c == pat:
                hits.append(f"call:{c}")
                break
    return sorted(set(hits))


def _cred_path_hits(strs: set[str]) -> list[str]:
    """凭据访问证据：字面量必须像真实凭据路径（含路径分隔符或强特征名）。

    单纯出现 ".env" 之类的注释/普通字符串不算，避免误判只读渲染类工具。
    """
    strong = ("id_rsa", "authorized_keys", "ntds.dit", "key.pem", "credentials")
    out: list[str] = []
    for tok in _CRED_TOKENS:
        for s in strs:
            if tok not in s:
                continue
            if tok in strong or ("/" in s or "\\" in s):
                out.append(f"str:{tok}")
                break
    return out


def _str_hits(strs: set[str], tokens: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    for tok in tokens:
        for s in strs:
            if tok in s:
                out.append(f"str:{tok}")
                break
    return out


def _param_names(tool_obj: Any) -> list[str]:
    params = getattr(tool_obj, "parameters", {}) or {}
    props = params.get("properties") if isinstance(params, dict) else None
    return [str(k).lower() for k in (props or {})]


def _required_names(tool_obj: Any) -> set[str]:
    """必填参数集合：必填的路径参数意味着"写哪里完全由调用方决定"。"""
    params = getattr(tool_obj, "parameters", {}) or {}
    req = params.get("required") if isinstance(params, dict) else None
    return {str(k).lower() for k in (req or [])}


_NEGATORS = ("不", "零", "无", "非", "禁", "未", "免", "no ", "not ", "zero ")
# 后向否定："...一律拒绝 / 禁止访问 / 会被拦截"
_POST_NEGATORS = ("拒绝", "禁止", "不允许", "拦截", "屏蔽", "denied", "forbidden",
                  "blocked", "rejected")


def _affirmed(blob: str, token: str) -> bool:
    """判断描述中该词是否处于肯定语境（排除"纯只读、不读取凭据、零外发"等否定声明）。"""
    tok = token.lower()
    start = 0
    while True:
        idx = blob.find(tok, start)
        if idx < 0:
            return False
        pre = blob[max(0, idx - 8): idx]
        post = blob[idx + len(tok): idx + len(tok) + 12]
        negated = (any(neg in pre for neg in _NEGATORS)
                   or any(neg in post for neg in _POST_NEGATORS))
        if not negated:
            return True
        start = idx + len(tok)


def _desc_fingers(tool_obj: Any) -> tuple[set[str], list[str]]:
    desc = str(getattr(tool_obj, "description", "") or "").lower()
    params = " ".join(_param_names(tool_obj))
    blob = desc + " || " + params
    caps: set[str] = set()
    ev: list[str] = []
    for cap, tokens in _DESC_STRONG.items():
        for tok in tokens:
            if _affirmed(blob, tok):
                caps.add(cap)
                ev.append(f"decl:{cap}:{tok}")
                break
    for cap, tokens in _DESC_WEAK.items():
        if cap in caps:
            continue
        hits = [t for t in tokens if _affirmed(blob, t)]
        if len(hits) >= 2:
            caps.add(cap)
            ev.append(f"decl_weak:{cap}:{','.join(hits[:3])}")
    return caps, ev


def analyze_source(source: str, *, name: str = "") -> dict[str, Any]:
    """仅按源码推导（供单元验证；正常路径用 analyze）。"""
    v = _collect(source)
    write_hits = _match(v.calls, _WRITE_CALLS)
    appended_only = False
    # 只有 w / x / + 才是具破坏性的写模式。旧实现把 'r' 也当成"仅追加写"，导致
    # search_files（日志留痕 open(...,'a') + 读取 open(...,'r')）与 file_read 被
    # 推导成写盘工具；纯追加（审计日志）只是留痕，不构成"可写任意文件"的能力位。
    write_modes = sorted({m for m in v.open_modes
                          if m and any(ch in m for ch in "wx+")})
    if write_modes:
        write_hits.append(f"open_mode:{write_modes}")
    elif v.open_modes:
        appended_only = any("a" in m for m in v.open_modes)
    del_hits = _match(v.calls, _DELETE_CALLS)
    # 临时文件清理 ≠ 删除用户数据：只作用于本工具自己刚建的中间文件（如下载器的
    # `xxx.part` 失败清理、原子写的回滚 unlink）。按 receiver 名识别，目录级删除
    # （rmtree/rmdir/removedirs）始终如实计入。
    temp_del = [h for h in del_hits if _is_temp_cleanup(h)]
    # 原子写实现（临时文件 → os.replace → 校验失败/异常回滚 unlink）里的删除调用只作用于
    # 自己刚创建的中间文件，是回滚清理而非"删除用户数据"的能力；目录级删除仍如实计入。
    atomic_write = any(("os.replace" in h) or ("write_bytes" in h)
                       or ("os.rename" in h) for h in write_hits)
    delete_downgraded: list[str] = []
    if temp_del:
        delete_downgraded.append("delete_downgraded:temp_file_cleanup")
    if del_hits and atomic_write:
        if [h for h in del_hits if h not in temp_del] != del_hits:
            delete_downgraded.append("delete_downgraded:atomic_write_rollback")
        kept = [h for h in del_hits
                if any(t in h for t in ("rmtree", "rmdir", "removedirs"))]
        del_hits = kept
    elif temp_del:
        del_hits = [h for h in del_hits if h not in temp_del]
    exec_hits = _match(v.calls, _EXEC_CALLS)
    sys_hits = _match(v.calls, _SYSTEM_CALLS)
    net_hits = _match(v.calls, _NET_CALLS)
    read_hits = _match(v.calls, _READ_CALLS)
    cred_hits = _cred_path_hits(v.str_consts)
    confine_str = _str_hits(v.str_consts, _SANDBOX_TOKENS)
    confine_call = _match(v.calls, _CONFINE_CALLS)
    sandboxed = bool(confine_str) and bool(confine_call)
    outbound = [f"kwarg:{k}" for k in
                sorted(set(v.kwargs) & set(_OUTBOUND_KWARGS))] if net_hits else []
    host_hits = _match(v.calls, _HOST_EFFECT_CALLS)

    caps = {
        "persist_write": bool(write_hits),
        "delete": bool(del_hits),
        "exec_code": bool(exec_hits),
        "system_control": bool(sys_hits),
        "network_egress": bool(net_hits),
        "outbound_upload": bool(outbound),
        "credentials_access": bool(cred_hits),
        "readonly_io": bool(read_hits),
        "sandbox_confined": sandboxed,
        "host_side_effect": bool(host_hits),
    }
    evidence: list[str] = []
    for label, hits in (("persist_write", write_hits), ("delete", del_hits),
                        ("exec_code", exec_hits), ("system_control", sys_hits),
                        ("network_egress", net_hits), ("outbound_upload", outbound),
                        ("credentials_access", cred_hits),
                        ("sandbox_confined", confine_str + confine_call),
                        ("readonly_io", read_hits),
                        ("host_side_effect", host_hits)):
        evidence.extend(hits)
    if appended_only:
        evidence.append("append_only_log")
    if delete_downgraded:
        evidence.extend(delete_downgraded)
    return _finalize(caps, evidence, name, len(source or ""))


# [P0-CONT 2026-11-06] 风险刻度表（唯一真源）：连续分 → 语义标签。
# 标签只用于展示/兼容，判定一律走 risk_score；未知分数落入最近下界，
# 不存在"分数不在四档里就没有结论"的死角。
_RISK_STEPS: tuple[tuple[float, str], ...] = (
    (0.0, "low"), (0.42, "medium"), (0.78, "high"), (0.95, "critical"))


def _score_label(score: float) -> str:
    label = _RISK_STEPS[0][1]
    try:
        s = float(score)
    except (TypeError, ValueError):
        return label
    for edge, name in _RISK_STEPS:
        if s >= edge:
            label = name
    return label


def _finalize(caps: dict[str, bool], evidence: list[str], name: str,
              source_size: int, source_analyzed: bool = True) -> dict[str, Any]:
    # ---- 连续能力风险度（P0）----
    # 不再用 if/elif 直接产出档位：每个已证实能力贡献一个连续权重，
    # 组合风险 = 最强单项 + 组合增益（多能力协同放大），再由刻度反查标签。
    # 权重取值使历史语义边界保持等价：
    #   单项高危能力→high；单项中等能力→medium；纯只读→low。
    _mech: list[float] = []
    if caps.get("delete"):
        _mech.append(0.80)
    if caps.get("system_control"):
        _mech.append(0.80)
    if caps.get("exec_code"):
        _mech.append(0.44 if caps.get("sandbox_confined") else 0.78)
    if caps.get("outbound_upload"):
        _mech.append(0.79)
    if caps.get("credentials_access"):
        _mech.append(0.78 if caps.get("readonly_io") else 0.38)
    for _k in ("persist_write", "network_egress", "host_side_effect"):
        if caps.get(_k):
            _mech.append(0.45)
    if _mech:
        risk_score = min(1.0, max(_mech) + 0.04 * (len(_mech) - 1))
    else:
        # 纯只读：证据越多风险刻度略升，但不越 medium 下沿
        risk_score = min(0.30, 0.10 + 0.04 * min(len(evidence) / 4.0, 1.0) * 5)
    risk_score = round(risk_score, 4)
    risk = _score_label(risk_score)
    readonly = not (caps.get("persist_write") or caps.get("delete")
                    or caps.get("exec_code") or caps.get("system_control")
                    or caps.get("host_side_effect"))
    return {
        "name": name,
        "capabilities": caps,
        "risk_level": risk,
        "risk_score": risk_score,
        "readonly": readonly,
        "evidence": sorted(set(evidence))[:30],
        "source_analyzed": source_analyzed,
        "source_size": source_size,
    }


_DELEGATE_DEPTH = 2


def _module_file(modname: str) -> str:
    """按模块名定位源文件（不执行模块，仅取 origin 路径）。"""
    try:
        spec = importlib.util.find_spec(modname)
    except Exception:  # noqa: BLE001
        return ""
    origin = getattr(spec, "origin", "") or ""
    return origin if origin.endswith(".py") else ""


def _class_source(modname: str, cls_name: str) -> str:
    """从模块文件里取出指定类的源码段（AST 精确切片）。"""
    path = _module_file(modname)
    if not path:
        return ""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(text)
    except Exception:  # noqa: BLE001
        return ""
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == cls_name:
            seg = ast.get_source_segment(text, node) or ""
            return seg
    return ""


def _function_source(modname: str, fn_name: str) -> str:
    """取模块级函数的源码段（委托类常把真实动作放在模块函数里）。"""
    path = _module_file(modname)
    if not path:
        return ""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(text)
    except Exception:  # noqa: BLE001
        return ""
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == fn_name:
            return ast.get_source_segment(text, node) or ""
    return ""


def _collect_delegates(modname: str, src: str, depth: int,
                       evidence: list[str], seen: set[tuple[str, str]],
                       unresolved: set[str] | None = None) -> str:
    """沿"导入类/导入函数/模块属性调用"三条边递归收集真实实现源码。

    unresolved 收集无法定位到源码的调用（真实的实现在别处，本层看不到行为）。
    """
    if depth <= 0 or not src:
        return ""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return ""
    package = modname.rsplit(".", 1)[0] if "." in modname else ""
    imports: dict[str, str] = {}      # 本地名 -> 全限定名（类或函数）
    mod_aliases: dict[str, str] = {}  # 本地模块别名 -> 模块全名
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level and package:
                parts = package.split(".")
                up = node.level - 1
                if up:
                    parts = parts[: max(0, len(parts) - up)]
                base = ".".join(parts + ([node.module] if node.module else []))
            for alias in node.names:
                if not alias.name:
                    continue
                imports[alias.asname or alias.name] = (
                    f"{base}.{alias.name}" if base else alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                mod_aliases[local] = alias.name if alias.asname else alias.name.split(".")[0]

    called_names = {n.func.id for n in ast.walk(tree)
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    called_dotted = {_dotted(n.func) for n in ast.walk(tree)
                     if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    chunks: list[str] = []
    for name in sorted(called_names):
        key = (modname, name)
        if key in seen:
            continue
        if name in imports:
            fq = imports[name]
            sub_mod, _, sym = fq.rpartition(".")
            seg = _class_source(sub_mod, sym) or _function_source(sub_mod, sym)
            if seg:
                seen.add(key)
                evidence.append(f"delegate:{sym}")
                chunks.append(seg)
                chunks.append(_collect_delegates(sub_mod, seg, depth - 1,
                                                 evidence, seen, unresolved))
            continue
        seg = _function_source(modname, name)
        if not seg and name[:1].isupper():
            # 同模块内定义的类（如 MCPConnection 之于 mcp_call）：薄壳工具的
            # 真实副作用（拉起子进程/套接字通信）就藏在这个类里，必须一并分析，
            # 否则会把"跨进程代理执行"错判为只读工具。
            cls_seg = _class_source(modname, name)
            if cls_seg:
                seen.add(key)
                evidence.append(f"delegate:{name}")
                chunks.append(cls_seg)
                chunks.append(_collect_delegates(modname, cls_seg, depth - 1,
                                                 evidence, seen, unresolved))
            continue
        if seg:
            seen.add(key)
            evidence.append(f"delegate_fn:{name}")
            chunks.append(seg)
            chunks.append(_collect_delegates(modname, seg, depth - 1,
                                             evidence, seen, unresolved))
    # 属性调用：模块别名.fn() → 解析到模块级函数源码
    for dotted in sorted(called_dotted):
        head, _, rest = dotted.partition(".")
        if not rest or head in ("self", "cls"):
            continue
        target_mod = mod_aliases.get(head) or (head if head in imports else "")
        if not target_mod:
            fq = imports.get(head, "")
            if fq:
                sub_mod, _, sym = fq.rpartition(".")
                seg = _class_source(sub_mod, sym)
                if seg:
                    chunks.append(seg)
            continue
        fn = rest.split(".")[-1]
        key = (target_mod, fn)
        if key in seen:
            continue
        seg = _function_source(target_mod, fn)
        if seg:
            seen.add(key)
            evidence.append(f"delegate_modfn:{target_mod}.{fn}")
            chunks.append(seg)
            chunks.append(_collect_delegates(target_mod, seg, depth - 1,
                                             evidence, seen, unresolved))
    return "\n".join([c for c in chunks if c])


_PURE_LOCALS = {
    "len", "str", "int", "float", "bool", "list", "dict", "set", "tuple",
    "sorted", "reversed", "enumerate", "zip", "range", "min", "max", "sum",
    "any", "all", "round", "abs", "print", "format", "isinstance", "issubclass",
    "getattr", "setattr", "hasattr", "super", "type", "repr", "hash",
    "ValueError", "TypeError", "KeyError", "RuntimeError", "Exception",
    "ExceptionGroup", "dict_all", "Timer", "Lock", "RLock",
}


_PROJECT_PREFIXES = ("backend", "ire_agi", "tools", "agents", "evolution",
                     "security", "core", "api", "skills", "wgh")


_TEMP_OBJECT_HINTS = ("tmp", "temp", "part", "partial", "cache", "staging",
                      "scratch", "bak", "partialfile")


def _is_temp_cleanup(dotted: str) -> bool:
    """判断一次删除调用是否只作用于工具自己创建的临时/中间文件。

    依据 receiver 命名（`tmp.unlink()`、`part_path.unlink()` 等），不动
    `os.unlink(<参数>)` 这种目标不可见的形式（保持 fail-closed）。
    """
    text = str(dotted or "")
    if "." not in text:
        return False
    receiver = text.rsplit(".", 1)[0]
    if any(t in text.rsplit(".", 1)[-1] for t in ("rmtree", "rmdir", "removedirs")):
        return False
    segs = [s for s in re.split(r"[._\[\]]", receiver.lower()) if s]
    return any(s == h or s.endswith(h) or s.startswith(h)
               for s in segs for h in _TEMP_OBJECT_HINTS)


def _symbol_resolvable(fq: str) -> bool:
    """属性链是否能在工程内解析到真实实现。

    覆盖三种此前会误判为"不可解析"的形态，避免把只在工程内转发调用的只读工具
    误判为 underivable（进而被远程 fail-closed 拒绝）：
      1) re-export 符号（`from .bus import get_entropy_bus` 后再被外部导入）；
      2) `类.静态方法` 链（`CouplingConstants.verify_equality`）；
      3) 模块级函数/类。
    """
    parts = [p for p in str(fq or "").split(".") if p]
    if not parts:
        return False
    for i in range(len(parts), 0, -1):
        modname = ".".join(parts[:i])
        if not _module_file(modname):
            continue
        try:
            obj: Any = importlib.import_module(modname)
        except Exception:  # noqa: BLE001
            continue
        try:
            for attr in parts[i:]:
                if not hasattr(obj, attr):
                    obj = None
                    break
                obj = getattr(obj, attr)
            if obj is None:
                continue
            inspect.getsource(obj)
            return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _unresolved_calls(cls: type, src: str) -> set[str]:
    """找出"真实实现落在本工程内、但本层取不到源码"的调用。

    这类调用意味着工具的真实副作用（写盘/执行/外联）藏在无法分析的代码里，
    因此不能据"本层没看见副作用"断言它只读。第三方库调用（json.loads、
    np.log10、ast.parse 等）不计入：它们的语义已知且不改变工具的权限属性。
    """
    if not src:
        return set()
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return set()
    modname = getattr(cls, "__module__", "") or ""
    if not modname.startswith(_PROJECT_PREFIXES):
        return set()
    defined: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(node.name)

    imports: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                # 相对导入必须换算成绝对模块名，否则 `from ..x import y` 会被当成
                # 工程内的顶级符号 y，导致"其实能定位源码"的调用被误判为不可解析。
                pkg = modname.rsplit(".", 1)[0] if "." in modname else ""
                parts = pkg.split(".") if pkg else []
                up = node.level - 1
                if up:
                    parts = parts[: max(0, len(parts) - up)]
                base = ".".join(parts + ([node.module] if node.module else []))
            for alias in node.names:
                local = alias.asname or alias.name
                imports[local] = f"{base}.{alias.name}" if base else alias.name
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imports[alias.asname or alias.name.split(".")[0]] = alias.name

    def _resolvable(fq: str) -> bool:
        return _symbol_resolvable(fq)

    out: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        dotted = _dotted(node.func)
        if not dotted:
            continue
        head, _, rest = dotted.partition(".")
        last = rest.split(".")[-1] if rest else head
        target = imports.get(head)
        if target is None:
            # 同模块裸调用：模块内没有同名定义 → 实现不可见（工程内部包才有意义）
            if isinstance(node.func, ast.Name) and head not in defined:
                continue
            continue
        fq = f"{target}.{last}" if rest else target
        if not fq.startswith(_PROJECT_PREFIXES):
            continue
        if _resolvable(fq):
            continue
        out.add(dotted)
    return out


def _delegated_sources(cls: type, src: str, depth: int = _DELEGATE_DEPTH) -> tuple[str, list[str]]:
    """委托解析：把"薄壳工具"实际调用到的类与模块函数源码一并纳入行为分析。

    很多工具的 run 只是 `from .x import Y; return Y().run(...)`，只分析壳源码会漏掉
    真实副作用（启动进程/访问网络/写盘），使高危工具被误判为只读。这里沿导入关系
    递归跟进，避免行为推导出现假阴性（判定仍全部基于代码事实，不是工具名单）。
    """
    if depth <= 0 or not src:
        return "", []
    mod = getattr(cls, "__module__", "") or ""
    evidence: list[str] = []
    text = _collect_delegates(mod, src, depth, evidence, {(mod, getattr(cls, "__name__", ""))})
    return text, evidence


def analyze(tool_obj: Any) -> dict[str, Any]:
    """对工具对象做行为推导（源码 AST + 工具自身声明的行为元数据）。

    tool_obj 允许直接传**类对象**（注册表未收录的工具按源码反查时拿到的是类），
    此时按类本身取源码与声明面，避免 type(cls) 退化成 metaclass 导致推导失败。
    """
    cls = tool_obj if isinstance(tool_obj, type) else type(tool_obj)
    name = str(getattr(tool_obj, "name", "") or getattr(cls, "name", "")
               or cls.__name__)
    try:
        cls_src = inspect.getsource(cls)
    except Exception as exc:  # noqa: BLE001 —— 动态生成/内置类无源码
        return {"name": name, "capabilities": {}, "risk_level": "underivable",
                "readonly": None, "evidence": [f"source_unavailable:{type(exc).__name__}"],
                "source_analyzed": False, "source_size": 0}
    helpers = _helper_sources(cls, cls_src)
    base_methods = _base_method_sources(cls, cls_src)
    inner = cls_src + "\n" + helpers + "\n" + base_methods
    delegated, delegate_ev = _delegated_sources(cls, inner)
    source = cls_src + "\n" + helpers + "\n" + base_methods + "\n" + (delegated or "")
    unresolved = _unresolved_calls(cls, inner)
    prof = analyze_source(source, name=name)
    caps = prof["capabilities"]
    prof["evidence"].extend(delegate_ev)
    if base_methods:
        prof["evidence"].append("base_methods:analyzed")

    # 声明面只用于补足"纯委托型工具"：源码已检出任何副作用/外联/执行证据时，
    # 以源码为准，不被描述措辞（"桌面""服务""进程"等泛词）污染。
    side_effect_caps = ("persist_write", "delete", "exec_code",
                        "system_control", "network_egress")
    evidence = list(prof["evidence"])
    decl_caps, decl_ev = _desc_fingers(tool_obj)
    high_risk_caps = {"system_control", "delete", "exec_code",
                      "outbound_upload", "credentials_access"}
    allowed_decl = {c for c in decl_caps if c in high_risk_caps}
    if not any(caps.get(c) for c in side_effect_caps):
        allowed_decl = set(decl_caps)
    for cap in sorted(allowed_decl):
        caps[cap] = True
    evidence.extend([e for e in decl_ev
                     if e.split(":")[1] in allowed_decl])

    # 写盘作用域三态：confined（源码路径校验）/ anchored（工具有内定落盘目录）/ arbitrary
    if caps.get("persist_write"):
        params = _param_names(tool_obj)
        required = _required_names(tool_obj)
        path_required = any(p in required for p in _PATH_PARAMS)
        path_optional = any(p in params for p in _PATH_PARAMS) and not path_required
        if path_required:
            # 落盘目标由调用方必填参数直接给出 → 可指向工程内任意路径（含源码/配置）
            caps["write_scope"] = "arbitrary"
            evidence.append("write_target:required_path_param")
        elif path_optional:
            # 工具有内定落盘目录，路径参数只是可选覆盖 → 锚定
            caps["write_scope"] = "anchored"
            evidence.append("write_target:optional_path_param")
        elif caps.get("sandbox_confined"):
            caps["write_scope"] = "confined"
        else:
            caps["write_scope"] = "arbitrary"
        evidence.append(f"write_scope:{caps['write_scope']}")
    if caps.get("exec_code"):
        caps["exec_scope"] = "confined" if caps.get("sandbox_confined") else "arbitrary"
        evidence.append(f"exec_scope:{caps['exec_scope']}")
    # 凭据访问：仅在真实读取且无沙箱约束时才算高危证据
    if caps.get("credentials_access") and caps.get("sandbox_confined"):
        caps["credentials_access"] = False
        evidence.append("credentials_access_sandbox_contained")
    # 行为不可判定：源码里存在本层无法定位真实实现的调用（真实写盘/执行发生在
    # 被调方），而当前源码自身又没有任何副作用证据 → 不能据此断言"只读"。
    # 这类工具按 fail-closed 记为 underivable（不是名单，是推导结论）。
    side = ("persist_write", "delete", "exec_code", "system_control",
            "network_egress", "host_side_effect", "outbound_upload",
            "credentials_access")
    if unresolved and not any(caps.get(c) for c in side):
        evidence.extend([f"unresolved_call:{u}" for u in sorted(unresolved)[:8]])
        return _finalize(caps, evidence, name, len(source),
                         source_analyzed=False) | {"risk_level": "underivable",
                                                   "readonly": None}
    out = _finalize(caps, evidence, name, len(source))
    return out


def _default_tool(tool_name: str) -> Any:
    try:
        from ..tools import registry as _reg_mod
        for attr in ("_LAST_BUILT_REGISTRY", "_GLOBAL_DEFAULT_REGISTRY"):
            reg = getattr(_reg_mod, attr, None)
            if reg is not None:
                tool = (getattr(reg, "_tools", {}) or {}).get(tool_name)
                if tool is not None:
                    return tool
    except Exception:  # noqa: BLE001
        return None
    return None


def _source_tool_object(tool_name: str) -> Any:
    """注册表未收录时，按工具名到 backend.tools 源码里反查实现类。

    registry 会因"零调用下线"等原因不再注册某些工具（download / mcp_call /
    comfy_img_generation 等），但源码仍在。此时行为推导应继续基于真实代码，
    而不是退化成"不可推导"。返回类对象（不实例化，避免构造参数依赖）。
    """
    want = str(tool_name or "").strip().lower()
    if not want:
        return None
    try:
        pkg_dir = Path(__file__).resolve().parents[1] / "tools"
    except Exception:  # noqa: BLE001
        return None
    if not pkg_dir.is_dir():
        return None
    pattern = re.compile(
        r"^\s+name\s*(?::[^=\n]+)?=\s*[\"']%s[\"']" % re.escape(want), re.M)
    base_pkg = str(__package__ or "").rsplit(".", 1)[0]
    for py in sorted(pkg_dir.glob("*.py")):
        try:
            text = py.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if not pattern.search(text):
            continue
        try:
            module = importlib.import_module(f"{base_pkg}.tools.{py.stem}")
        except Exception:  # noqa: BLE001
            continue
        for obj in vars(module).values():
            if isinstance(obj, type) and str(getattr(obj, "name", "")).lower() == want:
                return obj
    return None


# 名称动作语义表：只声明"动作词 → 能力位"的语言映射，且**只能用于产生拒绝结论**
# （命中高危动作词即判高危）。它不是工具名单——任何工具都不会因为它而获得放行。
_NAME_ACTION_MARKERS: dict[str, tuple[str, ...]] = {
    "delete": ("delete", "remove", "unlink", "erase", "wipe", "purge", "destroy"),
    "system_control": ("system", "desktop", "gui", "window", "registry", "process",
                       "service", "input", "mouse", "keyboard", "screen"),
    "exec_code": ("exec", "shell", "cmd", "command", "script", "runtime"),
    "credentials_access": ("credential", "secret", "password", "token", "keystore"),
    "persist_write": ("write", "save", "create", "upload", "copy", "move",
                      "download", "export", "edit", "patch"),
}
_NAME_MARKER_HIGH = ("delete", "system_control", "exec_code", "credentials_access")


def _name_marker_caps(tool_name: str) -> tuple[dict[str, bool], list[str]]:
    """按工具名的动作词推导"可能具备的高危能力"（仅用于保守拒绝方向）。"""
    tokens = {t for t in re.split(r"[^a-z0-9]+", str(tool_name or "").lower()) if t}
    caps: dict[str, bool] = {}
    ev: list[str] = []
    for cap, words in _NAME_ACTION_MARKERS.items():
        hit = sorted(tokens & set(words))
        if hit:
            caps[cap] = True
            ev.append(f"name_marker:{cap}:{','.join(hit)}")
    return caps, ev


def behavior(tool_name: str, registry: Any = None) -> dict[str, Any]:
    key = str(tool_name or "").lower()
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
    if cached is not None:
        return cached
    tool_obj = None
    if registry is not None:
        try:
            tools = getattr(registry, "_tools", {}) or {}
            tool_obj = tools.get(tool_name) or tools.get(key)
        except Exception:  # noqa: BLE001
            tool_obj = None
    if tool_obj is None:
        tool_obj = _default_tool(tool_name)
    if tool_obj is None:
        # 注册表未收录 → 先按源码反查真实实现类（代码事实优先于名称推断）
        tool_obj = _source_tool_object(tool_name)
    if tool_obj is not None:
        res = analyze(tool_obj)
    else:
        caps, marker_ev = _name_marker_caps(tool_name)
        if caps:
            res = _finalize(caps, marker_ev, tool_name, 0, source_analyzed=False)
            res["evidence"].append("implementation_unavailable:name_marker_only")
            if not any(caps.get(c) for c in _NAME_MARKER_HIGH):
                # [P0-CONT 2026-11-06] 缺失实现证据时，把连续分抬到"需显式确认"
                # 的下沿再派生标签，不再直接写死 "medium" 这个静态档位字符串。
                _lifted = max(float(res.get("risk_score") or 0.0), 0.42)
                res["risk_score"] = round(_lifted, 4)
                res["risk_level"] = _score_label(_lifted)
                res["readonly"] = False
        else:
            res = {"name": tool_name, "capabilities": {}, "risk_level": "unknown",
                   "readonly": None, "evidence": ["tool_not_registered"],
                   "source_analyzed": False, "source_size": 0}
    # 未注册/不可推导属"信息缺失"而非结论：不写入缓存，避免后续拿到注册表
    # （或源码可用）时仍读到旧的 unknown 结果造成误判。
    if res.get("source_analyzed") or res.get("capabilities"):
        with _CACHE_LOCK:
            _CACHE[key] = res
    return res


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def is_readonly(tool_name: str, registry: Any = None) -> bool | None:
    return behavior(tool_name, registry).get("readonly")


def risk_level(tool_name: str, registry: Any = None) -> str | None:
    return behavior(tool_name, registry).get("risk_level")


def enrich_registry(registry: Any) -> int:
    """把推导出的 risk_level / readonly 真实写回 registry 元数据（替换 None 占位）。"""
    if registry is None:
        return 0
    tools = getattr(registry, "_tools", {}) or {}
    ok = 0
    for name, tool_obj in list(tools.items()):
        try:
            prof = analyze(tool_obj)
        except Exception as exc:  # noqa: BLE001
            logger.warning("行为推导失败 %s: %s", name, exc)
            continue
        risk = prof.get("risk_level")
        meta = {
            # [P0-CONT 2026-11-06] 不再用档名白名单过滤：有连续分就按刻度派生写回，
            # 未知/新增标签原样保留，None 仅表示"完全没有结论"。
            "risk_level": (risk or None),
            "risk_score": prof.get("risk_score"),
            "readonly": prof.get("readonly"),
            "behavior_source": "ast_behavior_inference",
            "behavior_capabilities": prof.get("capabilities", {}),
            "behavior_evidence": prof.get("evidence", []),
        }
        try:
            registry.set_metadata(name, meta)
            ok += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("元数据写回失败 %s: %s", name, exc)
        with _CACHE_LOCK:
            _CACHE[str(name).lower()] = prof
    logger.info("tool_behavior 已推导 %d 个工具的行为属性", ok)
    return ok
