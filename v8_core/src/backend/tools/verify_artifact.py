"""产物核验工具（Self-Verification）：客观校验工具执行产生的真实产物。

设计目标：防幻觉闭环中"看图/验证"环节必须零 LLM 依赖、100% 客观可复现。
- 模型声称"已生成图片/已写入文件"时，用本工具对真实磁盘产物做客观检查；
- 图片：存在、可解码、尺寸>0、非空白/非纯色、可对比底图差异率；
- 文件：存在、大小>0、可选内容包含关键字、可选字数下限（min_chars）与
  占位/省略内容识别（forbid_placeholder）；
- 目录：存在且非空；
- 代码块：ast 语法校验（防截断/伪代码通过）。
校验结论直接作为交接报告的证据注入，禁止模型越过本工具谎报成功。

2026-09-16 缺陷3 修复（长文不达标）：
旧实现 type=file 只校验「存在 + size>0」，导致 577 字节的"大纲占位"长文产物
（正文写「（正文约5000字…）」+ 各章节省略号）被判 all_passed=true。现补两项客观校验：
  * min_chars          —— 文本类产物要求实际字数（中文按字、西文按词）达到下限；
  * forbid_placeholder —— 拒绝把"占位/省略"式内容当作有效正文。
两项默认关闭（0 / False），对既有调用零回归。
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Optional

from .. import config
from ..path_utils import normalize_path
from .registry import BaseTool

# [V8_FIX_20261029] 内容级去重表：{内容MD5前16位: 首次核验通过的归一化路径}
# 用途：拦截"确定性复刻/旧产物顶包"——同一轮或跨轮核验对象内容与历史已核验
# 产物逐字/逐字节一致（如 gif_generation 兜底确定性绘制出新路径文件、字节与
# 20:16 旧图完全相同），但路径不同时，判定为顶包，禁止通过。同路径重复核验
# 正常放行（不污染去重表语义）。
# [V8_FIX_20261029-2] 持久化：去重表落盘到 backend/data/，跨进程/重启仍生效
# （旧实现为进程内 dict，V8 重启后即清空，旧图顶包在重启后第一单放行）。
_VERIFIED_CONTENT_MD5: dict[str, str] = {}
_DEDUP_STORE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data", "verified_content_md5.json")
_DEDUP_STORE_LOCK = None


def _load_dedup_store() -> None:
    """启动时从磁盘加载去重表（失败静默回退空表，不阻断核验）。"""
    global _VERIFIED_CONTENT_MD5
    try:
        if os.path.exists(_DEDUP_STORE_PATH):
            with open(_DEDUP_STORE_PATH, "r", encoding="utf-8") as _f:
                _raw = json.loads(_f.read() or "{}")
            if isinstance(_raw, dict):
                _VERIFIED_CONTENT_MD5 = {str(k)[:16]: str(v)
                                         for k, v in _raw.items() if str(k)}
    except Exception:  # noqa: BLE001
        _VERIFIED_CONTENT_MD5 = {}


def _save_dedup_store() -> None:
    """增量落盘去重存储（单文件原子写）。"""
    global _DEDUP_STORE_LOCK
    try:
        if _DEDUP_STORE_LOCK is None:
            import threading
            _DEDUP_STORE_LOCK = threading.Lock()
        with _DEDUP_STORE_LOCK:
            os.makedirs(os.path.dirname(_DEDUP_STORE_PATH), exist_ok=True)
            _tmp = _DEDUP_STORE_PATH + ".tmp"
            with open(_tmp, "w", encoding="utf-8") as f:
                json.dump(_VERIFIED_CONTENT_MD5, f, ensure_ascii=False)
            if os.path.exists(_DEDUP_STORE_PATH):
                os.replace(_tmp, _DEDUP_STORE_PATH)
            else:
                os.rename(_tmp, _DEDUP_STORE_PATH)
    except Exception:  # noqa: BLE001 —— 持久化失败不影响主流程判定
        pass


_load_dedup_store()


def _norm_vpath(p: str) -> str:
    try:
        return os.path.normcase(os.path.abspath(p))
    except Exception:  # noqa: BLE001
        return str(p)
from .text_metrics import content_truth_reason, count_text, detect_placeholder
__all__ = ["VerifyArtifactTool"]


def _artifact_path_gate(path: str) -> Optional[dict]:
    """批次1（2026-09-23）产出物交付路径闸门。

    路径规范化后命中临时/沙盒标记（config.ARTIFACT_GATE_BLOCKED_MARKERS）且未命中
    交付目录准入集合时，返回拦截结论（dict）；放行或闸门关闭时返回 None。
    背景：08:43 会话用沙盒演示库 temp\\memory_graph.db 冒充 P2-2 交付物并通过核验。
    """
    try:
        if not path or not bool(getattr(config, "ARTIFACT_GATE_ENABLED", True)):
            return None
        _abs = os.path.abspath(os.path.expanduser(path))
        _norm = _abs.replace("\\", "/").lower()
        allowed = tuple(getattr(config, "ARTIFACT_GATE_ALLOWED_MARKERS", ()) or ())
        blocked = tuple(getattr(config, "ARTIFACT_GATE_BLOCKED_MARKERS", ()) or ())
        # INTERCEPT_FP_FIX_20261002：内部受信工作区优先放行。
        # 会话工作区 sandbox_simulation/chat_session/<ts>/ 同时命中 blocked 的
        # "\sandbox_simulation\"，旧逻辑会拦下"本轮会话自己写出的产物"；
        # 现改为：命中 ARTIFACT_GATE_TRUSTED_MARKERS 一律放行（信任优先）。
        trusted = tuple(getattr(config, "ARTIFACT_GATE_TRUSTED_MARKERS", ()) or ())
        if trusted and bool(getattr(config, "ARTIFACT_GATE_TRUSTED_OVERRIDES_BLOCKED", True)):
            if any(str(m).replace("\\", "/").lower() in _norm for m in trusted):
                return None
        if any(str(m).replace("\\", "/").lower() in _norm for m in allowed):
            return None
        hit = [str(m) for m in blocked
               if str(m).replace("\\", "/").lower() in _norm]
        if not hit:
            return None
        return {
            "ok": False,
            "gate": "artifact_path_gate",
            "path": path,
            "reason": (f"交付路径闸门拦截：{_abs} 位于临时/沙盒目录（命中 {hit[0]}），"
                       "临时/沙盒产物不计为交付物。下一步二选一：①把产物写入交付目录"
                       "（output/ 等，见 ARTIFACT_GATE_ALLOWED_MARKERS）后重新核验；"
                       "②确需核验该临时中间产物时显式传 allow_sandbox=true。"),
            "checks": {"gate_blocked": True, "normalized_path": _abs,
                       "blocked_marker_hit": hit[0]},
        }
    except Exception:  # noqa: BLE001 —— 闸门自身异常不得影响核验主流程
        return None


def _mixed_platform_path_check(path: str) -> Optional[dict]:
    """P2FIX_20261006（P2 项2）：核验路径"平台混拼"前置预检。

    【失败形态取证】副本 1987 复现的假闭环：用户要求写入
    /home/v8/.../output/p1_probe_real.txt，实际产物落到
    /home/v8/.../<V8_DIR>/C:/Users/.../temp/p1_probe_real.txt
    —— Windows 盘符段被拼进 POSIX 路径后仍"存在于磁盘"，核验层只需存在性即可
    通过，核验对象与用户目标错位却无人拦截。

    判定规则（窄口径，只拦真正的混拼，不误伤正常单平台路径）：
      ① 以 "/" 开头的 POSIX 绝对路径内部再出现盘符段 "X:/" -> 混拼；
      ② 以 "/" 开头的 POSIX 绝对路径内含反斜杠分隔符 -> 混拼。
    命中即 ok=false（不伪造通过），并在 reason 中给出混拼段位置与纠正建议；
    其它形态一律返回 None（放行，原语义不变）。
    """
    try:
        raw = str(path or "").strip().strip('"').strip("'")
        if not raw or not raw.startswith("/"):
            return None
        fwd = raw.replace("\\", "/")
        _seg = ""
        _m = re.search(r"[A-Za-z]:/", fwd[1:])
        if _m:
            _seg = _m.group(0).replace("/", "\\")
        _reason = ""
        if _seg:
            _reason = ("核验路径平台混拼：POSIX 绝对路径内部嵌入了 Windows 盘符段"
                       f"（{_seg}）。该路径即使真实存在，也只是落盘错位的产物，"
                       "不能作为交付物证据。请改用用户给定/工程基准下的真实绝对路径"
                       "重新写入并核验。")
        elif "\\" in raw:
            _reason = ("核验路径平台混拼：POSIX 绝对路径内混用了 Windows 反斜杠分隔符。"
                       "该形态在磁盘上多半对应错位路径，不能作为交付物证据。请改用"
                       "与当前平台一致的绝对路径重新写入并核验。")
        if not _reason:
            return None
        return {
            "ok": False,
            "gate": "mixed_platform_path",
            "path": raw,
            "reason": _reason,
            "checks": {"mixed_platform": True, "normalized_path": fwd,
                       "mixed_segment": _seg or "\\"},
        }
    except Exception:  # noqa: BLE001 —— 预检自身异常不得影响核验主流程
        return None


def _resolve_artifact_path(path: str) -> tuple[str, str, bool, bool]:
    """D4 修复（2026-09-23）：核验路径基准统一（与 file_write 对齐）。

    【失败形态取证】GUI 真实链路（22:46 复现）：模型对相对路径 output/xxx.md 核验，
    file_write 把相对路径按 config.PROJECT_ROOT 解析后落盘，而 verify_artifact 旧实现
    直接 os.path.exists(相对路径) —— 按**进程 CWD** 解析。两者基准不一致时核验对象
    会错位到另一个文件，出现"产物未真实落盘却核验 ok / 核验的不是本轮产物"的失真。
    file_tools._resolve_path 的基准是 config.PROJECT_ROOT（见 file_tools 文档"相对路径
    以 PROJECT_ROOT 为基准"），此处统一采用同一基准。

    规则（磁盘上真实存在者优先，绝不凭空判存在）：
      ① 绝对路径 → 原样使用（基准 abs）；
      ② 相对路径：PROJECT_ROOT/p 存在 → 用 PROJECT_ROOT 基准（与写入侧一致）；
         否则 CWD/p 存在 → 用 CWD 基准，并置 base_bad=True（产物未按写入基准落盘，
         交付位置不一致，核验不得判通过）；两者都存在 → 取 PROJECT_ROOT 下的那个，
         置 dup=True（仅记事实，不判失败）；
      ③ 两处都不存在 → 仍按 PROJECT_ROOT 基准解析（与写入侧一致，保证报错路径可读）。
    返回 (解析后绝对路径, 基准标签, 是否基准错位, 是否两处并存)。
    """
    try:
        # Windows 路径修复（2026-10-18）：统一入口 normalize_path 收敛引号 / ~ /
        # 环境变量 / drive-relative 缺失分隔符（C:Users<USER>Desktop...）。
        # 修复后 drive-relative 已转绝对，isabs 判断不再误判为相对路径。
        raw = str(normalize_path(path))
        if not raw:
            return path, "empty", False, False
        if os.path.isabs(raw):
            return os.path.abspath(os.path.expanduser(raw)), "abs", False, False
        base = str(getattr(config, "PROJECT_ROOT", ".") or ".")
        p_proj = os.path.abspath(os.path.join(base, raw))
        p_cwd = os.path.abspath(os.path.join(os.getcwd(), raw))
        proj_hit = os.path.exists(p_proj)
        cwd_hit = os.path.exists(p_cwd) and p_cwd != p_proj
        if proj_hit:
            return p_proj, "project_root", False, bool(cwd_hit)
        if cwd_hit:
            return p_cwd, "cwd", True, False
        return p_proj, "project_root", False, False
    except Exception:  # noqa: BLE001 —— 解析失败不得改变既有行为
        return path, "raw", False, False

# 可做字数/占位校验的文本类扩展名（二进制文件不做读取校验）
_TEXT_EXTS = (".md", ".markdown", ".txt", ".text", ".rst", ".tex", ".html", ".htm",
              ".csv", ".json", ".log", ".jsonl", ".yml", ".yaml", ".svg")

# ---------------------------------------------------------------------------
# D3-O2 修复（2026-09-23）：调用侧误用治理（参数校验 + 纠偏 + 明确指引）
#
# 【失败形态取证】logs/exec_failures.jsonl + app.log（269 次调用 / 112 次 error）：
#   ① type 幻觉 16 次：模型自创 type=existence(4)/exists(3)/file_exists(1)/
#      text(5)/syntax(3)，工具返回「未知类型」→ 核验链断裂；
#   ② 参数幻觉：同时传未声明参数 expected_content（被 registry 丢弃后语义丢失）；
#   ③ 交付路径闸门 5+ 次：对 temp\ 下产物反复核验被判拦截，reason 未给出下一步；
#   ④ type=launch 核验 .md（2 次）：文档已在既有窗口中打开、无新窗口 → 判失败，
#      模型不知为何失败。
# 修正：近义 type 自动纠偏（记 checks.type_alias，不改变判定真实性）；无法识别时
# 返回**可执行指引**（合法枚举 + 最近似建议 + 用法示例）而非干巴巴「未知类型」；
# 捕获未声明参数并映射到等价声明参数（记 checks.param_alias）。
# ---------------------------------------------------------------------------
_VALID_TYPES = ("image", "file", "dir", "code", "launch")
_TYPE_ALIASES = {
    # 存在性类 → file
    "exists": "file", "exist": "file", "existence": "file", "file_exists": "file",
    "isfile": "file", "file_exist": "file", "check_file": "file", "path": "file",
    # 文本内容类 → file（内容校验靠 contains/min_chars）
    "text": "file", "text_match": "file", "text_content": "file", "content": "file",
    "contains": "file", "read": "file", "read_file": "file", "string": "file",
    # 语法类 → code
    "syntax": "code", "syntax_check": "code", "ast": "code", "compile": "code",
    "python": "code", "code_syntax": "code", "lint": "code",
    # 打开/运行类 → launch
    "open": "launch", "run": "launch", "execute": "launch", "launch_check": "launch",
    "open_check": "launch", "start": "launch",
    # 目录类 → dir
    "folder": "dir", "directory": "dir", "isdir": "dir", "dir_exists": "dir",
    # 图片类 → image
    "pic": "image", "picture": "image", "photo": "image", "screenshot": "image",
    "img": "image",
}
# 未声明参数 → 等价声明参数（模型偶发发明参数名，直接丢弃会让语义被误解）
_PARAM_ALIASES = {
    "expected_content": "contains", "expect_content": "contains",
    "expected_text": "contains", "expect_text": "contains",
    "keyword": "contains", "keywords": "contains", "contains_text": "contains",
    "min_length": "min_chars", "minlength": "min_chars", "min_words": "min_chars",
    "expected_chars": "min_chars", "require_chars": "min_chars",
    "file_path": "path", "output_path": "path", "target": "path",
    "target_path": "path", "filepath": "path", "artifact_path": "path",
    "expect_window_title": "expect_window", "window_title": "expect_window",
}
# type=launch 判定失败时的文档类提示（既有窗口已打开 → 无新窗口，不是产物坏了）
_DOC_EXTS = (".md", ".markdown", ".txt", ".text", ".rst", ".log", ".csv", ".json")


def _usage_hint() -> dict[str, Any]:
    return {
        "valid_types": list(_VALID_TYPES),
        "usage": {
            "image": '{"type":"image","path":"D:/x.png","require_nonblank":true}',
            "file": ('{"type":"file","path":"D:/x.md","contains":"关键词",'
                     '"min_chars":3000,"forbid_placeholder":true}'),
            "dir": '{"type":"dir","path":"D:/out"}',
            "code": '{"type":"code","code":"print(1)"}',
            "launch": '{"type":"launch","path":"D:/x.py","timeout":10}',
        },
        "note": ("不存在 type=text/text_match/exists/existence/file_exists/syntax 等取值；"
                 "校验文本内容请用 type=file 配 contains/min_chars，"
                 "校验语法请用 type=code，校验能否打开请用 type=launch。"),
    }


def _utf8_child_env() -> dict[str, Any]:
    """强制子进程以 UTF-8 输出（2026-09-13 乱码修复，与 code_exec/v7_compat 同源）。"""
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    return env


# 灰度标准差低于该值视为"空白/纯色"产物（防生成空图/占位图）
_BLANK_STDDEV = 8.0
# 两图差异率低于该值视为"未发生有效修改"
_DIFF_EPS = 0.02
# type=launch 默认等待窗口/进程出现的秒数
_LAUNCH_TIMEOUT = 10.0


# ---------------------------------------------------------------------
# type=launch 支撑：真启动产物并客观判定"是否真的能打开/运行"
# 零 LLM 依赖，全部基于操作系统事实（新窗口 / 新进程 / 退出码）
# ---------------------------------------------------------------------
def _visible_window_titles() -> set[str]:
    """当前可见顶层窗口标题集合（用于判定"打开后是否出现新窗口"）。"""
    try:
        from pywinauto import Desktop as _WinDesktop
        return {w.window_text() for w in _WinDesktop(backend="uia").windows() if w.window_text()}
    except Exception:  # noqa: BLE001
        pass
    # 兜底：用 tasklist 取有窗口标题的进程（无 pywinauto 时）
    try:
        out = subprocess.run(["tasklist", "/fo", "csv", "/v"], capture_output=True,
                             text=True, encoding="utf-8", errors="replace", timeout=8).stdout
        titles = set()
        for line in out.splitlines():
            m = re.findall(r'"([^"]*)"', line)
            if len(m) >= 2 and m[-1].strip() and m[-1].upper() not in ("N/A", "暂缺"):
                titles.add(m[-1].strip())
        return titles
    except Exception:  # noqa: BLE001
        return set()


def _process_name_map() -> dict[int, str]:
    """pid -> 进程名 快照（psutil 缺失时退回 tasklist）。"""
    try:
        import psutil
        return {p.pid: (p.info.get("name") or "") for p in psutil.process_iter(["name"])}
    except Exception:  # noqa: BLE001
        return {}


def _launch_check(path: str, timeout: float, expect_window: str, args: str,
                  keep_alive: bool, cwd: str) -> dict[str, Any]:
    """真实启动产物，并客观校验其"能打开/能运行"。

    [WGH-RSI-FIX 2026-10-23] 执行核验熔断修复（B）：
      1. .py 脚本执行前强制 py_compile 预检——语法错误直接拒绝，不消耗重试预算；
      2. 运行工作目录强制为脚本所在目录（cwd 缺省时 = dirname(path)），并显式回填；
      3. 退出码 0 但 stdout/stderr 均为空 → 判失败（空输出=疑似未真实执行），
         防止「exit_code=0 但输出为空、工作目录错误」的假通过。
    """
    ext = os.path.splitext(path)[1].lower()
    workdir = cwd or os.path.dirname(path) or None
    extra: list[str] = []
    if args:
        try:
            extra = shlex.split(args, posix=False)
        except Exception:  # noqa: BLE001
            extra = args.split()

    # ---------- 0) .py 预检：语法错误直接拒绝，不启动子进程 ----------
    if ext == ".py":
        import py_compile
        try:
            py_compile.compile(path, doraise=True)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False,
                    "reason": f"语法错误未通过预检（不消耗重试预算）: {exc}",
                    "checks": {"launch_mode": "script", "precheck": "py_compile"}}

    # ---------- 1) 脚本类：以解释器运行，看退出码 / 是否持续运行 ----------
    if ext == ".py":
        cmd = [sys.executable, path] + extra
    elif ext in (".bat", ".cmd"):
        cmd = [os.environ.get("COMSPEC", "cmd.exe"), "/c", path] + extra
    elif ext == ".ps1":
        cmd = [shutil.which("powershell") or "powershell", "-NoProfile",
               "-ExecutionPolicy", "Bypass", "-File", path] + extra
    else:
        cmd = None

    if cmd is not None:
        started = time.time()
        try:
            proc = subprocess.Popen(cmd, cwd=workdir, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True,
                                    encoding="utf-8", errors="replace",
                                    env=_utf8_child_env())
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": f"启动失败: {exc}",
                    "checks": {"launch_mode": "script", "cmd": cmd,
                               "work_dir": workdir}}
        try:
            out, err = proc.communicate(timeout=timeout)
            rc = proc.returncode
            checks = {
                "launch_mode": "script", "cmd": cmd, "exit_code": rc,
                "elapsed_s": round(time.time() - started, 2),
                "stdout_tail": (out or "")[-600:], "stderr_tail": (err or "")[-600:],
                "work_dir": workdir,
                "empty_output": bool(not (out or "").strip() and not (err or "").strip()),
            }
            if rc == 0:
                if checks["empty_output"]:
                    return {"ok": False, "checks": checks,
                            "reason": "退出码 0 但 stdout/stderr 均为空，疑似未真实执行或输出被吞（工作目录 "
                                      + f"{workdir}）"}
                return {"ok": True, "checks": checks, "reason": "脚本正常运行并以退出码 0 结束"}
            return {"ok": False, "checks": checks,
                    "reason": f"脚本运行后异常退出（退出码 {rc}）"}
        except subprocess.TimeoutExpired:
            running = proc.poll() is None
            out = err = ""
            if not keep_alive:
                try:
                    proc.terminate()
                    out, err = proc.communicate(timeout=3)
                except Exception:  # noqa: BLE001
                    pass
            checks = {
                "launch_mode": "script", "cmd": cmd, "still_running": running,
                "elapsed_s": round(time.time() - started, 2),
                "kept_alive": bool(keep_alive),
                "stdout_tail": (out or "")[-300:], "stderr_tail": (err or "")[-600:],
            }
            if running:
                # 窗口/服务类脚本持续运行属正常表现
                return {"ok": True, "checks": checks,
                        "reason": f"脚本启动后持续运行 {timeout}s 未崩溃（判定可正常运行）"}
            return {"ok": False, "checks": checks, "reason": "脚本启动后异常终止"}

    # ---------- 2) 文档/图片/网页等：交给系统默认关联程序打开 ----------
    if not os.path.exists(path):
        return {"ok": False, "reason": f"文件不存在: {path}", "checks": {"launch_mode": "shell"}}
    if not hasattr(os, "startfile"):
        return {"ok": False, "reason": "当前系统不支持 startfile 打开",
                "checks": {"launch_mode": "shell"}}

    before_wins = _visible_window_titles()
    before_pids = _process_name_map()
    try:
        os.startfile(path)  # noqa: S606 —— 系统默认程序打开
    except OSError as exc:
        return {"ok": False, "checks": {"launch_mode": "shell", "error": str(exc)},
                "reason": f"系统无法打开该文件（无关联程序或调用失败）: {exc}"}

    deadline = time.time() + timeout
    new_wins: set[str] = set()
    hit = False
    while time.time() < deadline:
        time.sleep(0.6)
        new_wins = _visible_window_titles() - before_wins
        if new_wins:
            if not expect_window or any(expect_window.lower() in t.lower() for t in new_wins):
                hit = True
                break
    if not new_wins:
        new_wins = _visible_window_titles() - before_wins

    new_procs = sorted({n for pid, n in _process_name_map().items()
                        if pid not in before_pids and n}) if before_pids else []

    after_titles = _visible_window_titles()
    stem = os.path.splitext(os.path.basename(path))[0]
    name_matches = sorted(t for t in after_titles if stem and stem.lower() in t.lower())

    checks = {
        "launch_mode": "shell",
        "new_windows": sorted(new_wins)[:10],
        "new_processes": new_procs[:10],
        "windows_matching_filename": name_matches[:5],
        "expect_window": expect_window or None,
        "elapsed_limited_s": round(timeout, 2),
    }
    # 只认窗口级证据：进程启动不足以证明"打开了"，避免假成功
    if expect_window:
        matched = sorted(t for t in (new_wins or after_titles)
                         if expect_window.lower() in t.lower())
        if matched:
            checks["matched_windows"] = matched[:5]
            return {"ok": True, "checks": checks,
                    "reason": f"期望窗口已出现: {matched[:3]}"}
        return {"ok": False, "checks": checks,
                "reason": (f"未出现标题包含 {expect_window!r} 的窗口"
                           + (f"（新窗口: {sorted(new_wins)[:3]}）" if new_wins else ""))}
    if new_wins:
        return {"ok": True, "checks": checks,
                "reason": f"已成功打开，出现新窗口: {sorted(new_wins)[:3]}"}
    if name_matches:
        return {"ok": True, "checks": checks,
                "reason": f"产物已在窗口 {name_matches[:2]} 中处于打开状态"}
    hint = (f"，仅检测到关联进程 {new_procs[:3]}（进程启动不能证明窗口已打开）"
            if new_procs else "")
    return {"ok": False, "checks": checks,
            "reason": f"调用默认程序后 {timeout}s 内未出现新窗口{hint}，判定无法正常打开"}


def _blank_check(image_path: str) -> dict[str, Any]:
    """检测图片是否空白/纯色。返回 (is_blank, stddev, mean)。"""
    try:
        from PIL import Image, ImageStat
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"PIL 不可用: {exc}"}
    try:
        with Image.open(image_path) as img:
            img.load()
            gray = img.convert("L")
            stat = ImageStat.Stat(gray)
            stddev = stat.stddev[0]
            mean = stat.mean[0]
        is_blank = stddev < _BLANK_STDDEV
        return {"ok": not is_blank, "stddev": round(float(stddev), 2),
                "mean": round(float(mean), 2),
                "blank": is_blank,
                "reason": "纯色/空白图（灰度标准差过低）" if is_blank else "非空白"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"图片打开/解码失败: {exc}"}


def _diff_ratio(a: str, b: str) -> float:
    """两图平均绝对差异率（0~1）。尺寸不同先缩放到同宽。"""
    try:
        from PIL import Image, ImageChops, ImageStat
        with Image.open(a) as ia, Image.open(b) as ib:
            ia = ia.convert("RGB")
            ib = ib.convert("RGB")
            w = min(ia.width, ib.width)
            ia = ia.resize((w, int(ia.height * w / ia.width)))
            ib = ib.resize((w, int(ib.height * w / ib.width)))
            h = min(ia.height, ib.height)
            ia = ia.crop((0, 0, w, h))
            ib = ib.crop((0, 0, w, h))
            diff = ImageChops.difference(ia, ib)
            stat = ImageStat.Stat(diff.convert("L"))
            return round(float(stat.mean[0]) / 255.0, 4)
    except Exception:  # noqa: BLE001
        return -1.0


class VerifyArtifactTool(BaseTool):
    """产物核验工具：客观校验本地文件/图片/目录/代码的真实存在与质量。"""

    name = "verify_artifact"
    description = (
        "产物核验工具：对磁盘上真实存在的产物做客观校验，用于自检闭环，防止编造成功。"
        "type=image 校验图片可解码、非空白纯色、尺寸与内容（可传 compare_against 对比底图"
        "以确认确实发生了修改）；type=file 校验文件存在且非空（可传 contains 校验关键内容，"
        "可传 min_chars 校验文本字数下限、forbid_placeholder=true 拒绝「此处省略/正文约N字」"
        "式占位内容，长文类产物必须带上这两项）；"
        "type=dir 校验目录存在非空；type=code 用 ast 校验 Python 代码语法；"
        "type=launch 真实启动产物（脚本用解释器运行看退出码；文档/图片/网页交给系统默认程序"
        "打开并确认出现新窗口或新进程），用于回答「这个产物到底能不能打开/运行」，杜绝靠"
        "文件存在性冒充「已验证可打开」。返回 ok=false 表示产物未通过核验，此时禁止宣称成功。"
        "【type 取值仅 5 种】image/file/dir/code/launch——不存在 text、text_match、exists、"
        "existence、file_exists、syntax 等取值：校验文本内容用 type=file 配 contains/min_chars；"
        "校验语法用 type=code；校验能否打开/运行用 type=launch；参数名固定为 path/code/"
        "contains/min_chars 等（无 expected_content，请用 contains）。"
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "type": {"type": "string", "enum": ["image", "file", "dir", "code", "launch"],
                     "description": "产物类型；launch = 真实打开/运行核验"},
            "path": {"type": "string", "description": "产物绝对路径（type=code 时忽略）"},
            "code": {"type": "string", "description": "type=code 时的 Python 代码文本"},
            "min_size": {"type": "integer", "description": "可选，要求文件字节数 >= min_size"},
            "require_nonblank": {"type": "boolean",
                                 "description": "type=image 时要求非空白/纯色，默认 true"},
            "compare_against": {"type": "string",
                                "description": "type=image 时可传入原图路径，校验两图差异率"},
            "diff_min": {"type": "number", "description": "与 compare_against 的最小差异率阈值，默认 0.02"},
            "contains": {"type": "string", "description": "type=file 时要求文件内容包含的关键字"},
            "min_chars": {"type": "integer",
                          "description": "type=file 时要求文本类产物实际字数（中文字+西文词）"
                                         "达到该下限，默认 0（不校验）"},
            "forbid_placeholder": {"type": "boolean",
                                   "description": "type=file 时拒绝「（正文约N字）」「此处省略」"
                                                  "「篇幅所限」等占位/省略内容，默认 false"},
            "expect_window": {"type": "string",
                              "description": "type=launch 时要求出现的新窗口标题需包含该子串"},
            "timeout": {"type": "number", "description": "type=launch 等待秒数，默认 10"},
            "args": {"type": "string", "description": "type=launch 运行脚本时附加的命令行参数"},
            "keep_alive": {"type": "boolean",
                           "description": "type=launch 脚本超时后是否保留进程，默认 false（结束它）"},
            "cwd": {"type": "string", "description": "type=launch 运行时的工作目录"},
            "allow_sandbox": {"type": "boolean",
                              "description": "批次1 交付路径闸门放行开关：默认 false，"
                                             "此时路径位于 temp/沙盒目录将直接判 ok=false"
                                             "（临时产物不算交付物）；确需核验临时中间产物时传 true。"},
            "allow_placeholder": {"type": "boolean",
                                  "description": "D3 内容真实性核验放行开关：默认 false，"
                                                 "此时文本类产物若「去掉未渲染占位符后有效正文过少」"
                                                 "或「正文是任务指令残句」将判不通过"
                                                 "（如 49 字节的 {{vision_understand_result}}）；"
                                                 "仅当被核验对象本身就是模板文件、需保留 {{...}} 时传 true。"},
        },
        "required": ["type"],
    }

    def run(
        self,
        type: str = "file",
        path: str = "",
        code: str = "",
        min_size: int = 0,
        require_nonblank: bool = True,
        compare_against: str = "",
        diff_min: float = _DIFF_EPS,
        contains: str = "",
        min_chars: int = 0,
        forbid_placeholder: bool = False,
        expect_window: str = "",
        timeout: float = _LAUNCH_TIMEOUT,
        args: str = "",
        keep_alive: bool = False,
        cwd: str = "",
        allow_sandbox: bool = False,
        allow_placeholder: bool = False,
        **extra: Any,
    ) -> dict[str, Any]:
        checks: dict[str, Any] = {}
        ok_all: list[bool] = []

        # ------------------------------------------------------------------
        # D3-O2 修复（2026-09-23）：先做入参自愈/校验，再进入核验。
        # ① 近义 type 纠偏（type=exists/existence/text/syntax → file/code…），
        #    事实写入 checks.type_alias，判定真实性不变；
        # ② 未声明参数（expected_content 等）映射到等价声明参数，记 checks.param_alias；
        # ③ 无法识别的 type → 直接返回可执行指引（合法枚举 + 最近似建议 + 示例），
        #    而不是只回一句「未知类型」让模型继续瞎试。
        # ------------------------------------------------------------------
        _raw_type = str(type or "").strip()
        _tkey = _raw_type.lower().replace("-", "_").replace(" ", "")
        if not _tkey or _tkey in _VALID_TYPES:
            type = _tkey or "file"
        elif _tkey in _TYPE_ALIASES:
            type = _TYPE_ALIASES[_tkey]
            checks["type_alias"] = {"requested": _raw_type, "used": type}
        else:
            import difflib as _dl
            _close = _dl.get_close_matches(
                _tkey, list(_VALID_TYPES) + list(_TYPE_ALIASES), n=3, cutoff=0.4)
            _hint = _usage_hint()
            _hint["suggest"] = [str(_TYPE_ALIASES.get(c, c)) for c in _close] or ["file"]
            return {
                "ok": False, "path": path,
                "reason": (f"不支持的 type: {_raw_type!r}（合法取值: "
                           f"{', '.join(_VALID_TYPES)}）；{_hint['note']}"),
                "checks": {"invalid_type": _raw_type,
                           "valid_types": list(_VALID_TYPES),
                           "suggest_types": _hint["suggest"]},
                "hint": _hint,
            }
        if extra:
            _applied: dict[str, str] = {}
            for _k, _v in list(extra.items()):
                _tgt = _PARAM_ALIASES.get(str(_k).strip().lower())
                if not _tgt:
                    continue
                try:
                    if _tgt == "contains" and not contains and isinstance(_v, str):
                        contains = _v
                    elif _tgt == "min_chars" and not int(min_chars or 0):
                        min_chars = int(_v)
                    elif _tgt == "path" and not path and isinstance(_v, str):
                        path = _v
                    elif _tgt == "expect_window" and not expect_window and isinstance(_v, str):
                        expect_window = _v
                    else:
                        continue
                    _applied[str(_k)] = _tgt
                except Exception:  # noqa: BLE001 —— 单个参数纠偏失败不影响主流程
                    continue
            if _applied:
                checks["param_alias"] = _applied
            _unknown = sorted(str(k) for k in extra if str(k) not in _applied)
            if _unknown:
                checks["ignored_params"] = _unknown

        # ------------------------------------------------------------------
        # ------------------------------------------------------------------
        # P1-1 修复（2026-10-14）：路径占位符预检——防止"校验空转"。
        # 背景：模型把上一步输出的「<步骤N输出的最新命中文件路径>」这类未解析
        # 模板占位符原样传入 verify_artifact，磁盘上自然不存在，仅返回"文件不存在"
        # 而模型反复用同一占位符重试，形成空转闭环。
        # 规则：path 含未解析占位符形态（<...> / {{...}} / ${...} 等）时直接返回
        # ok=False + 明确 reason，引导替换为真实绝对路径；allow_placeholder=true
        # 或占位符命中真实存在文件时放行（兼容既有调用）。
        # ------------------------------------------------------------------
        if path and type in ("file", "image", "dir", "launch") and not allow_placeholder:
            import re as _re
            _pstr = str(path or "")
            _ph_patterns = (_re.search(r"<[^>]{1,80}>", _pstr),
                            _re.search(r"\{\{[^}]{1,80}\}\}", _pstr),
                            _re.search(r"\$\{[^}]{1,80}\}", _pstr))
            if any(_ph_patterns):
                _hit = next((m.group(0) for m in _ph_patterns if m), "")
                return {
                    "ok": False, "path": path,
                    "reason": (f"路径含未解析占位符 {_hit!r}：请先用真实落盘绝对路径替换后重试"
                               "（占位符只是步骤描述，不是可核验路径）"),
                    "checks": {"placeholder_path": True, "placeholder_hit": _hit,
                               "hint": "替换为形如 C:/.../xxx.html 的真实路径"},
                }

        # D4 修复（2026-09-23）：相对路径基准统一为 config.PROJECT_ROOT
        # （与 file_write / file_read 同基准），核验对象 = 写入侧真正会落盘的那个
        # 绝对路径；基准错位（只在 CWD 下存在）时按未通过处理。
        # 解析事实写入 checks（original_path / resolved_path / resolved_base），
        # 便于交付审计与取证。开关 config.VERIFY_PATH_BASE_STRICT 默认 True。
        # ------------------------------------------------------------------
        _path_base_bad = False
        if path and type in ("file", "image", "dir", "launch"):
            _orig_path = str(path)
            _rp, _rbase, _bad, _dup = _resolve_artifact_path(_orig_path)
            checks["original_path"] = _orig_path
            checks["resolved_path"] = _rp
            checks["resolved_base"] = _rbase
            if _rp != _orig_path:
                checks["path_normalized"] = True
            if _dup:
                checks["path_dup_cwd"] = True
            path = _rp
            if _bad and bool(getattr(config, "VERIFY_PATH_BASE_STRICT", True)):
                _path_base_bad = True
                checks["path_base_ok"] = False
                checks["path_base_mismatch"] = True
            else:
                checks["path_base_ok"] = True

        # ------------------------------------------------------------------
        # P2FIX_20261006（P2 项2）：核验路径"平台混拼"前置预检（早于交付路径闸门）。
        # 背景：副本复现的假闭环中，"POSIX 路径 + Windows 盘符段"的混拼路径在磁盘上
        # 真实存在，存在性核验因此通过，而用户目标路径下并无产物。此处先拦下混拼形态。
        # ------------------------------------------------------------------
        _mix = _mixed_platform_path_check(path)
        if _mix is not None:
            if checks:
                _mix.setdefault("checks", {}).update(checks)
            return _mix

        # ------------------------------------------------------------------
        # 批次1（2026-09-23）产出物交付路径闸门：拦截 temp/沙盒路径冒充交付物。
        # 背景：08:43 会话把沙盒演示库 temp\memory_graph.db（3 行演示数据）作为
        # P2-2 交付物并"核验通过"，核验层缺少"此路径能否算交付"的前置闸门。
        # 规则：命中临时/沙盒标记且不在交付准入集合 → 直接 ok=false（不伪造通过）。
        # 兼容：闸门默认 on；allow_sandbox=true 或 ARTIFACT_GATE_ENABLED=false 时放行。
        # ------------------------------------------------------------------
        _gate = None if allow_sandbox else _artifact_path_gate(path)
        if _gate is not None:
            # D3-O2：闸门拦截时保留入参自愈信息，避免纠偏事实丢失
            if checks:
                _gate.setdefault("checks", {}).update(checks)
            return _gate

        # ------------------------------------------------------------------
        # 2026-09-22 缺陷①修复（闭环失真）：路径实体与校验类型纠偏。
        # 旧实现 type 缺省为 file，但调用方常把「目录」当产物传入；目录走文件语义时
        # Windows 上 getsize(目录)≈0，核验结果在"偶然通过/偶然失败"之间漂移，
        # 使"空目录"也能被记成已核验产物（幻觉完成的通道之一）。
        # 现在：实体是目录而 type 声明为 file/image 时，自动纠偏为目录语义并按
        # 「非空 + 条目数」客观判定；实体是文件而 type 声明为 dir 时反向纠偏。
        # 纠偏事实写入 checks（type_corrected / type_requested），不伪造通过。
        # ------------------------------------------------------------------
        _type_requested = type
        if path and os.path.isdir(path):
            if type in ("file", "image"):
                type = "dir"
                checks["type_corrected"] = "dir"
                checks["type_requested"] = _type_requested
        elif path and os.path.isfile(path) and type == "dir":
            type = "file"
            checks["type_corrected"] = "file"
            checks["type_requested"] = _type_requested

        if type == "image":
            if not path:
                return {"ok": False, "reason": "缺少 path"}
            if not os.path.exists(path):
                return {"ok": False, "reason": f"图片不存在: {path}", "path": path}
            size = os.path.getsize(path)
            checks["exists"] = True
            checks["size_bytes"] = size
            ok_all.append(size > 0)
            if _path_base_bad:
                ok_all.append(False)  # D4：核验对象未按写入基准落盘
            if min_size > 0:
                ok_all.append(size >= min_size)
                checks["min_size_ok"] = size >= min_size
            if path.lower().endswith(".gif"):
                # GIF 动图：真实多帧 + 内容核验（多帧聚合，防"纯色静态截图伪装动画"，
                # 也避免首帧空白起始帧被误判空白）
                try:
                    from PIL import Image as _PILImage
                    from PIL import ImageStat as _PILStat
                    with _PILImage.open(path) as _gif:
                        nf = int(getattr(_gif, "n_frames", 1))
                        checks["frames"] = nf
                        checks["multi_frame"] = nf >= 2
                        ok_all.append(nf >= 2)
                        # 解码首帧（验证文件完整可解码）
                        _gif.seek(0)
                        _gif.load()
                        checks["decode"] = True
                        ok_all.append(True)
                        # 抽查若干帧灰度方差，要求至少一帧非空白（物理动画起始帧常为空）
                        max_std = 0.0
                        n_sample = min(nf, 12)
                        sample_step = max(1, nf // max(n_sample, 1))
                        for fi in range(0, nf, sample_step):
                            _gif.seek(fi)
                            _gif.load()
                            _st = _PILStat.Stat(_gif.convert("L"))
                            max_std = max(max_std, float(_st.stddev[0]))
                        checks["max_frame_stddev"] = round(max_std, 2)
                        if require_nonblank:
                            gif_nonblank = max_std >= _BLANK_STDDEV
                            checks["gif_nonblank"] = gif_nonblank
                            ok_all.append(gif_nonblank)
                except Exception as exc:  # noqa: BLE001
                    checks["frames"] = 0
                    checks["multi_frame"] = False
                    checks["decode"] = False
                    ok_all.append(False)
                    checks["gif_error"] = str(exc)
                # 跳过下方通用（单帧）blank 判定：GIF 内容已按多帧聚合校验
                blank = {"ok": True, "stddev": checks.get("max_frame_stddev"), "mean": None}
                decoded = True
                blank_ok = True
            else:
                blank = _blank_check(path)
                # 可解码判定：能成功算出灰度统计即视为解码成功（纯色图也会给出 stddev）
                decoded = blank.get("stddev") is not None
                checks["stddev"] = blank.get("stddev")
                checks["mean"] = blank.get("mean")
                blank_ok = bool(blank.get("ok", False))
                checks["decode"] = decoded
                ok_all.append(decoded)
            if require_nonblank and not path.lower().endswith(".gif"):
                ok_all.append(blank_ok)
                checks["nonblank"] = blank_ok
            elif not path.lower().endswith(".gif"):
                checks["nonblank"] = None
            if compare_against:
                ratio = _diff_ratio(compare_against, path)
                checks["diff_ratio"] = ratio
                if ratio >= 0:
                    ok_all.append(ratio >= diff_min)
                    checks["diff_ok"] = ratio >= diff_min
                else:
                    ok_all.append(False)
                    checks["diff_ok"] = False
        elif type == "file":
            if not path:
                return {"ok": False, "reason": "缺少 path"}
            if not os.path.exists(path):
                return {"ok": False, "reason": f"文件不存在: {path}（请先确认产物已真实落盘"
                                               "（建议绝对路径）后再核验，勿对未生成文件核验）",
                        "path": path, "checks": checks}
            size = os.path.getsize(path)
            checks["exists"] = True
            checks["size_bytes"] = size
            ok_all.append(size > 0)
            if _path_base_bad:
                # D4：核验对象只在 CWD 下存在 → 产物未按写入基准（PROJECT_ROOT）落盘
                ok_all.append(False)
            # D4 修复：落盘回读（真实读到字节才算"确实落盘"，不只看 stat）
            if bool(getattr(config, "VERIFY_READBACK_ENABLED", True)):
                try:
                    with open(path, "rb") as _fh:
                        _head = _fh.read(64)
                        _fh.seek(max(0, size - 64))
                        _tail = _fh.read(64)
                    checks["readback_ok"] = True
                    checks["readback_bytes"] = len(_head) + len(_tail)
                    _tok = re.search(rb"__IREFILE__\s*(\d+)", _head)
                    if _tok:
                        checks["write_token"] = _tok.group(1).decode("ascii", "ignore")
                except Exception as exc:  # noqa: BLE001
                    checks["readback_ok"] = False
                    checks["readback_error"] = str(exc)
                    ok_all.append(False)
            if min_size > 0:
                ok_all.append(size >= min_size)
                checks["min_size_ok"] = size >= min_size
            # C 修复（2026-10-10）：报告/总结/自检类产物强制内容下限——即使调用侧未传
            # min_chars（默认 0），报告类路径也强制 >= VERIFY_REPORT_MIN_CHARS（默认
            # 200），杜绝"存在+非空"假成功（38B 单行自检报表即因此漏网）。
            _report_like = bool(re.search(
                r"(report|报告|总结|summary|验收|自检|test_functionality|检测结果|纪要|清单|明细)",
                str(path), re.IGNORECASE))
            if _report_like and not allow_placeholder and bool(
                    getattr(config, "VERIFY_REPORT_MIN_CHARS_ENABLED", True)):
                _forced_min = int(getattr(config, "VERIFY_REPORT_MIN_CHARS", 200))
                if int(min_chars or 0) < _forced_min:
                    checks["report_min_chars_forced"] = _forced_min
                    checks["report_min_chars_source"] = ("default" if int(min_chars or 0) <= 0
                                                         else "raised")
                    min_chars = _forced_min
            _need_text = bool(contains) or int(min_chars) > 0 or bool(forbid_placeholder)
            _is_text = path.lower().endswith(_TEXT_EXTS)
            if _need_text or _is_text:
                try:
                    with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                        content = fh.read(500000)
                    checks["text_readable"] = True
                except Exception as exc:  # noqa: BLE001
                    content = ""
                    checks["text_readable"] = False
                    checks["read_error"] = str(exc)
                # D4 修复：回读一致性——stat 到的字节数必须与实际读到的字节数一致，
                # 并留 sha256 摘要供交付审计比对"核验的确实是本轮真实落盘内容"。
                try:
                    with open(path, "rb") as _rb:
                        _raw = _rb.read(2097152)
                    checks["raw_bytes"] = len(_raw)
                    checks["sha256"] = hashlib.sha256(_raw).hexdigest()[:16]
                    _consistent = (len(_raw) == size) or (len(_raw) >= 2097152)
                    checks["readback_consistent"] = _consistent
                    ok_all.append(_consistent)
                except Exception as exc:  # noqa: BLE001
                    checks["readback_consistent"] = False
                    checks["readback_error"] = str(exc)
                    ok_all.append(False)
                _m = count_text(content)
                checks["char_count"] = _m["count"]
                checks["cjk_count"] = _m["cjk"]
                checks["word_count"] = _m["words"]
                if contains:
                    found = contains in content
                    ok_all.append(found)
                    checks["contains_ok"] = found
                # 2026-09-16 缺陷3：字数下限 + 占位内容识别（仅文本类产物生效）
                if int(min_chars) > 0:
                    if _is_text:
                        hit = _m["count"] >= int(min_chars)
                        checks["min_chars"] = int(min_chars)
                        checks["min_chars_ok"] = hit
                        ok_all.append(hit)
                    else:
                        checks["min_chars_skipped_nontext"] = True
                if forbid_placeholder:
                    if _is_text:
                        _ph = detect_placeholder(content)
                        checks["placeholder"] = _ph
                        checks["placeholder_ok"] = not _ph
                        ok_all.append(not _ph)
                    else:
                        checks["placeholder_skipped_nontext"] = True
                if _is_text and _need_text:
                    checks["placeholder_probe"] = detect_placeholder(content)
                # ------------------------------------------------------------------
                # D3 修复（2026-09-23）：内容真实性核验（默认开启，不再"存在+非空"放行）
                # 背景：output/p4_desk_report_4.md（49B）正文是
                # 「桌面内容概括：{{vision_understand_result}}」——未渲染占位符被静默落盘，
                # 核验因只查存在/大小而判"通过"，交付审计与真实产物不一致。
                # 现在：任何文本类产物都必须通过 content_truth_reason（与 write_guard
                # 写入护栏同源判定）：未渲染占位符构成实质内容、或正文是任务指令残句 → 不通过。
                # 边界：代码/模板载体（.py/.js/.vue/.html/.json 等）不做占位符判定；
                # 关闭开关 config.VERIFY_CONTENT_TRUTH_ENABLED=False 或传 allow_placeholder=true
                # 可放行（用于核验模板文件本身）。
                # ------------------------------------------------------------------
                if _is_text and not allow_placeholder and bool(
                        getattr(config, "VERIFY_CONTENT_TRUTH_ENABLED", True)):
                    _truth = content_truth_reason(content, path)
                    checks["content_truth"] = _truth or "ok"
                    checks["content_truth_ok"] = not _truth
                    ok_all.append(not _truth)
                    if _truth:
                        checks["content_truth_reason"] = _truth
        elif type == "dir":
            if not path or not os.path.isdir(path):
                return {"ok": False, "reason": f"目录不存在: {path}", "path": path}
            items = os.listdir(path)
            checks["exists"] = True
            checks["count"] = len(items)
            ok_all.append(len(items) > 0)
            if _path_base_bad:
                ok_all.append(False)  # D4：核验对象未按写入基准落盘
            # 2026-09-22 缺陷①修复：目录"存在"不等于"有产物"。空目录一律判失败并在
            # checks 里显式标注 empty=true，供闭环层识别"空转闭环"；同时给出条目抽样
            # （sample）作为"确有产物落盘"的客观证据，避免只看一个 ok 值。
            checks["empty"] = not items
            if items:
                _entries = sorted(items)
                checks["sample"] = _entries[:8]
                _files = [n for n in _entries
                          if os.path.isfile(os.path.join(path, n))]
                checks["file_count"] = len(_files)
                checks["dir_count"] = len(_entries) - len(_files)
                checks["file_sample"] = _files[:8]
            if int(min_size) > 0:
                # type=dir 时 min_size 表示"最少条目数"（复用参数，避免新增 schema 面）
                _min_entries = int(min_size)
                _enough = len(items) >= _min_entries
                checks["min_entries"] = _min_entries
                checks["min_entries_ok"] = _enough
                ok_all.append(_enough)
        elif type == "code":
            if not code or not code.strip():
                return {"ok": False, "reason": "代码为空"}
            try:
                ast.parse(code)
                checks["syntax_ok"] = True
                ok_all.append(True)
            except SyntaxError as exc:
                checks["syntax_ok"] = False
                checks["error"] = f"第{exc.lineno}行: {exc.msg}"
                ok_all.append(False)
        elif type == "launch":
            if not path:
                return {"ok": False, "reason": "缺少 path"}
            if not os.path.exists(path):
                return {"ok": False, "reason": f"产物不存在: {path}", "path": path,
                        "checks": {"launch_mode": "missing"}}
            # 空白/截断的脚本即便能"打开"也无意义，先做前置体检
            if path.lower().endswith((".py", ".ps1", ".bat", ".cmd")):
                try:
                    if os.path.getsize(path) <= 0:
                        return {"ok": False, "reason": "脚本为空文件，无法运行", "path": path,
                                "checks": {"launch_mode": "script", "size_bytes": 0}}
                except OSError as exc:  # noqa: BLE001
                    return {"ok": False, "reason": f"读取产物失败: {exc}", "path": path}
            res = _launch_check(path, float(timeout or _LAUNCH_TIMEOUT), expect_window,
                                args, bool(keep_alive), cwd)
            res["path"] = path
            if _path_base_bad:
                # D4：发布/打开类核验同样以"写入基准下的产物"为准
                res["ok"] = False
                res["reason"] = ("产物未按写入基准（PROJECT_ROOT）落盘：该路径仅在其它工作"
                                 "目录下存在，不得计为有效交付物。"
                                 + str(res.get("reason") or ""))
            res["checks"] = dict(res.get("checks") or {}, path_base_ok=not _path_base_bad)
            if not res.get("ok") and not expect_window:
                _ext = os.path.splitext(path)[1].lower()
                if _ext in _DOC_EXTS:
                    res["hint"] = ("文档类产物常被已有程序窗口复用（不产生新窗口），"
                                   "type=launch 失败不代表产物不可打开；"
                                   "校验文档完整性与内容请改用 type=file + min_chars/contains，"
                                   "或传 expect_window 指定应有的窗口标题。")
            return res
        else:
            return {"ok": False, "reason": f"未知类型: {type}"}

        ok = all(ok_all) if ok_all else False
        # [V8_FIX_20261029] 内容级去重闸门（确定性复刻 / 旧产物顶包拦截）。
        # 覆盖 type 为 file/image/gif 且核验对象确为磁盘文件时：计算内容 MD5，
        # 若与历史已核验产物内容一致但路径不同 → 判定顶包（新路径伪造/旧图新名），
        # 强制 ok=false；同路径重复核验（同 md5 同路径）正常放行。
        _dedup_norm = ""
        if ok and path and os.path.isfile(path):
            try:
                _dedup_norm = _norm_vpath(path)
                with open(path, "rb") as _fh:
                    _dedup_md5 = hashlib.md5(_fh.read()).hexdigest()[:16]
                _prev = _VERIFIED_CONTENT_MD5.get(_dedup_md5)
                if _prev is not None and _prev != _dedup_norm:
                    ok = False
                    checks["content_dedup"] = True
                    checks["content_dedup_md5"] = _dedup_md5
                    checks["content_dedup_prev"] = _prev
                elif _prev is None:
                    _VERIFIED_CONTENT_MD5[_dedup_md5] = _dedup_norm
                    _save_dedup_store()
            except Exception as exc:  # noqa: BLE001
                # 计算失败不阻断核验（保持原判定），仅记审计字段
                checks["content_dedup_error"] = str(exc)[:120]
        _dedup_reason = ""
        if checks.get("content_dedup"):
            _dedup_reason = (
                "内容级查重未通过：产物内容与已验证产物完全一致"
                f"（MD5={checks.get('content_dedup_md5')}，"
                f"先验于 {checks.get('content_dedup_prev')}），"
                "疑似确定性复刻/旧产物顶包，请改为真实新内容后重试")
        # D3 修复：reason 带上可读失败原因（核验判定须与真实产物一致，便于交付审计定位）
        _detail = ""
        if not ok:
            if checks.get("content_dedup"):
                _detail = _dedup_reason or "内容级查重未通过（疑似顶包/复刻）"
            elif checks.get("content_truth_ok") is False:
                _detail = (f"内容真实性未通过：{checks.get('content_truth_reason')}"
                           "（未渲染占位符/指令残句不得计为有效交付物）")
            elif checks.get("placeholder_ok") is False:
                _detail = f"内容含占位/省略片段：{checks.get('placeholder')}"
            elif checks.get("min_chars_ok") is False:
                _detail = (f"文本字数不足：实际 {checks.get('char_count')} 字，"
                           f"要求 >= {checks.get('min_chars')} 字")
            elif checks.get("path_base_ok") is False:
                _detail = ("核验对象未按写入基准（PROJECT_ROOT）落盘："
                           f"路径仅在其它工作目录下存在（resolved={checks.get('resolved_path')}），"
                           "不得计为有效交付物")
            elif checks.get("readback_ok") is False or checks.get("readback_consistent") is False:
                _detail = ("落盘回读失败：核验时无法从磁盘真实读到产物内容"
                           f"（{checks.get('readback_error')}）")
        reason = ("全部核验通过" if ok
                  else (f"存在未通过的核验项（{_detail}）" if _detail else "存在未通过的核验项"))
        return {"ok": ok, "checks": checks, "reason": reason, "path": path}
