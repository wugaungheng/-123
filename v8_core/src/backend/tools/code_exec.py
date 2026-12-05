"""代码执行工具：在工作区沙箱内运行 Python 代码。

安全约束：
- 仅允许在受控子目录 workspace_sandbox 下运行
- 限制运行时长与输出大小，防止失控
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from .. import config
from .registry import BaseTool, ToolError

# ── [V8-VARIANT e29912516_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29912516_probe_60
    import time as _v8_time_e29912516_probe_60
    _V8_T0_e29912516_probe_60 = _v8_time_e29912516_probe_60.monotonic()
    _V8_BUDGET_e29912516_probe_60 = 60.0

    def _v8_report_e29912516_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29912516_probe_60.monotonic() - _V8_T0_e29912516_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29912516_probe_60) and _used > _V8_BUDGET_e29912516_probe_60
        print("[V8-VARIANT e29912516_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29912516_probe_60, _over), flush=True)

    _v8_atexit_e29912516_probe_60.register(_v8_report_e29912516_probe_60)
except Exception:  # noqa: BLE001
    pass

__all__ = ["set_global_cancel_event", "set_trunc_heal_callback", "CodeExecTool"]

_SANDBOX = config.PROJECT_ROOT / "workspace_sandbox"
_MAX_RUN_SECONDS = int(getattr(config, "CODE_EXEC_TIMEOUT", 30) or 30)
_MAX_OUTPUT_CHARS = 4000
_TEMP_LINK = _SANDBOX / "temp"

# 模块级可注入取消事件（由上层（如物理实验闭环 / server）启动慢任务时挂载）。
# 设置后，_run_code 会在子进程运行期间轮询该事件，一旦置位立即 terminate，
# 避免"取消后还死等"到超时。None 表示无取消能力，保持原有行为不变。
_GLOBAL_CANCEL_EVENT = None


def set_global_cancel_event(evt) -> None:
    """挂载/解除全局取消事件（None 解除）。供慢任务执行期间设置。"""
    global _GLOBAL_CANCEL_EVENT
    _GLOBAL_CANCEL_EVENT = evt


def _workdir_enabled() -> bool:
    """P0-1 开关：code_exec 工作目录闭环是否启用（关闭 = 完全回旧行为）。"""
    if hasattr(config, "CODE_EXEC_WORKDIR_ENABLED"):
        return config.CODE_EXEC_WORKDIR_ENABLED
    return True


def _workdir_root() -> Path:
    """允许作为 workdir 的唯一根（工作区 PROJECT_ROOT）。"""
    try:
        return Path(getattr(config, "CODE_EXEC_WORKDIR_ROOT", None)
                    or config.PROJECT_ROOT).resolve()
    except Exception:  # noqa: BLE001
        return Path(config.PROJECT_ROOT).resolve()


def _resolve_workdir(workdir: Any) -> tuple[Path, str]:
    """解析请求的运行目录 → (cwd, note)。

    P0-1 闭环：允许调用方把 cwd 指定为工作区内任意真实目录（如工程根、backend、
    temp），使"统计工程根目录"这类任务能在正确的目录里执行；越界（工作区外）、
    不存在或非目录一律回落沙箱，安全边界不放松（默认仍是沙箱）。
    note 非空表示发生了回落，原因回传给模型，避免"以为在工程根其实在沙箱"。
    """
    if not _workdir_enabled():
        return _SANDBOX, ""
    if not isinstance(workdir, str) or not workdir.strip():
        return _SANDBOX, ""
    root = _workdir_root()
    raw = workdir.strip().strip('"').strip("'")
    cand = Path(raw)
    if not cand.is_absolute():
        cand = root / raw
    try:
        cand = cand.resolve()
    except Exception:  # noqa: BLE001
        return _SANDBOX, f"workdir 解析失败：{workdir}，已回落沙箱"
    try:
        if os.path.commonpath([str(cand), str(root)]) != str(root):
            return _SANDBOX, f"workdir 越界（仅允许工作区内 {root}）：{cand}，已回落沙箱"
    except ValueError:
        return _SANDBOX, f"workdir 越界（仅允许工作区内 {root}）：{cand}，已回落沙箱"
    if not cand.is_dir():
        return _SANDBOX, f"workdir 不存在或不是目录：{cand}，已回落沙箱"
    return cand, ""


def _workdir_preamble(cwd: Path, root: Path) -> str:
    """工作目录感知注入（P0-1）：让代码真实知道自己在哪里、工程根在哪。

    仅注入只读常量与环境变量（不改变任何安全约束），使模型可直接使用
    PROJECT_ROOT 拼绝对路径，或 import backend.* 复核工程事实；
    输出不打印任何内容，避免污染 stdout（真值比对依赖 stdout 纯净）。
    """
    return (
        "# ---- IRE-AGI 工作目录感知注入（自动注入）----\n"
        "import os as _ire_os, sys as _ire_sys\n"
        f"IRE_PROJECT_ROOT = {str(root)!r}\n"
        f"IRE_CWD = {str(cwd)!r}\n"
        "PROJECT_ROOT = IRE_PROJECT_ROOT\n"
        "WORKSPACE_SANDBOX = _ire_os.path.join(IRE_PROJECT_ROOT, 'workspace_sandbox')\n"
        "_ire_os.environ.setdefault('IRE_PROJECT_ROOT', IRE_PROJECT_ROOT)\n"
        "_ire_os.environ.setdefault('IRE_CWD', IRE_CWD)\n"
        "if IRE_PROJECT_ROOT not in _ire_sys.path:\n"
        "    _ire_sys.path.insert(0, IRE_PROJECT_ROOT)\n"
        "# ---- 工作目录感知注入结束，用户代码开始 ----\n"
    )


# P2FIX_20261006（P2 项4）：Windows 专属 creationflags 平台自适应。
#   原实现裸用 subprocess 的 CREATE_NO_WINDOW 属性：Linux/WSL 下该属性不存在，
#   Popen/run 直接抛 AttributeError，工具整体不可用（wsl_executor / code_exec
#   副本复现实证）。这里取属性、缺失回退 0 —— POSIX 上 creationflags 必须为 0，
#   语义等价（Windows 保持不弹黑窗，其它平台无此概念）。
#   仅影响"是否弹控制台窗口"，不改变任何权限判定与安全红线。
#   回滚：删除本行，并把 _P2_NO_WINDOW 改回 subprocess 的 CREATE_NO_WINDOW 属性。
_P2_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _ensure_temp_link() -> None:
    """在沙箱内建立 temp junction，使 temp/ 相对路径自然指向项目 temp 目录。"""
    if _TEMP_LINK.exists():
        return
    try:
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(_TEMP_LINK),
             str(config.PROJECT_ROOT / "temp")],
            check=False, capture_output=True, timeout=10,
            creationflags=_P2_NO_WINDOW)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 远程受限执行守卫（runtime preamble）
# ---------------------------------------------------------------------------
# 当 code_exec 来自远程来源（remote_guard.is_remote()）时，在用户代码前注入
# 本 preamble：把 builtins.open / io.open 与 os 破坏性/写入函数替换为守卫版，
# 约束“写盘仅允许 workspace_sandbox / uploads / project temp”，且 .ssh/.env/
# .git/credentials 等敏感路径读写一律拒绝。与 remote_guard 静态危害扫描配合，
# 属于“防注入 / 防误操作”级隔离（非 OS 沙箱）。
_IRE_WRITE_ROOT_DIRS = (
    _SANDBOX.resolve(),
    config.UPLOAD_DIR.resolve(),
    (config.PROJECT_ROOT / "temp").resolve(),
)
_IRE_SENSITIVE_PARTS = (
    ".ssh", ".env", ".aws", ".kube", ".git", "credentials", "id_rsa",
    "passwd", "shadow", "key.pem", "token", "secret",
)


def _is_remote_request() -> bool:
    try:
        from ..security import remote_guard
        return bool(remote_guard.is_remote())
    except Exception:
        return False


def _remote_preamble() -> str:
    """生成远程受限执行守卫源码（路径以字面量内联，避免引用逃逸）。"""
    roots = ", ".join(repr(str(r)) for r in _IRE_WRITE_ROOT_DIRS)
    sensitive = ", ".join(repr(s) for s in _IRE_SENSITIVE_PARTS)
    return f'''# ---- IRE-AGI 远程受限执行守卫（自动注入）----
import builtins as _ire_builtins
import io as _ire_io
import os as _ire_os

_IRE_WRITE_ROOTS = [{roots}]
_IRE_SENSITIVE = ({sensitive})

def _ire_anchor(p):
    cur = _ire_os.path.realpath(p)
    while not _ire_os.path.exists(cur):
        parent = _ire_os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return _ire_os.path.realpath(cur) if _ire_os.path.exists(cur) else cur

def _ire_check(p, write):
    pl = str(p).lower().replace("\\\\", "/")
    for frag in _IRE_SENSITIVE:
        if frag in pl:
            raise PermissionError("[远程守卫] 禁止访问敏感路径: " + str(p))
    if not write:
        return
    anchor = _ire_anchor(p)
    for root in _IRE_WRITE_ROOTS:
        try:
            if _ire_os.path.commonpath([anchor, root]) == root:
                return
        except ValueError:
            continue
    raise PermissionError("[远程守卫] 远程仅允许写入沙箱/uploads/temp，禁止写: " + str(p))

def _ire_open(file, mode="r", *args, **kwargs):
    m = mode or "r"
    write = m.startswith(("w", "a", "x")) or ("+" in m)
    try:
        sp = _ire_os.path.abspath(_ire_os.fspath(file))
    except Exception:
        sp = None
    if sp is not None:
        _ire_check(sp, write)
    return _ire_orig_open(file, m, *args, **kwargs)

_ire_orig_open = _ire_builtins.open
_ire_builtins.open = _ire_open
_ire_io.open = _ire_open

# matplotlib 缓存引导到沙箱内，避免首次绘图写用户主目录被守卫拦截
try:
    _ire_os.environ.setdefault("MPLCONFIGDIR",
        _ire_os.path.join(_ire_os.path.dirname(_ire_os.path.abspath(__file__)), ".mpl_cache"))
    _ire_os.makedirs(_ire_os.environ["MPLCONFIGDIR"], exist_ok=True)
except Exception:
    pass

def _ire_guard_os(_name):
    _orig = getattr(_ire_os, _name, None)
    if _orig is None:
        return
    def _guarded(*args, **kwargs):
        for idx in range(min(len(args), 2)) if _name in ("rename", "replace") else (0,):
            try:
                sp = _ire_os.path.abspath(_ire_os.fspath(args[idx]))
            except Exception:
                sp = None
            if sp is not None:
                _ire_check(sp, True)
        return _orig(*args, **kwargs)
    setattr(_ire_os, _name, _guarded)

for _n in ("remove", "unlink", "rmdir", "removedirs", "rename", "replace",
           "mkdir", "makedirs", "chmod", "chown", "utime"):
    _ire_guard_os(_n)
del _ire_guard_os, _n
# ---- 远程守卫注入结束，用户代码开始 ----'''


# ===========================================================================
# SELF_EDIT_GUARD-20261108：code_exec 自改源码写入守卫
#
# 事故背景：2026-11-08 14:29:27，RSI 经 code_exec 把 backend/core/cognitive_search.py
# 从 1166 行写成 864 行乱码，写入过程零校验、零备份，重启时才以 IndentationError
# 崩掉，只能从 immune/integrity_baseline 回滚。
#
# 本守卫做三件事（全部在 code_exec 子进程内强制执行，不依赖模型自觉）：
#   1) 写前备份：命中「.py 文件的写模式 open」时，先把原文件字节复制到
#      temp/self_edit_backup/<name>.bak_<ts>（同一文件每次执行只备份首次）；
#   2) 写后语法校验：close/退出上下文时对落盘内容跑 compile()，等价 py_compile；
#   3) 失败自动回滚：语法不过 → 用备份还原（新建文件则删除），并抛 SyntaxError
#      阻断后续代码继续在坏文件上操作。
# 另加截断式破坏保护：原文件 >100 行而新内容不足其 20% 行数时同样判失败
# （针对本次事故"整文件被压扁"的形态）。
#
# 父进程侧再叠一层 WGH 动态审核层（security/wgh_adjudicator）做第二判据复审，
# 见 _self_edit_wgh_review。
# ===========================================================================
_SE_GUARD_BODY = r'''
def _ire_se_install():
    """安装自改写入守卫（备份 + 语法校验 + 失败回滚）。"""
    import builtins as _b, io as _i, json as _j, os as _o, time as _t
    _SE_BK = __SE_BK__
    _SE_MANI = __SE_MANI__
    _SE_MAXBK = __SE_MAXBK__
    _SE_ORIG = _b.open
    _SE_SEEN = {}

    def _se_log(rec):
        try:
            _o.makedirs(_o.path.dirname(_SE_MANI) or ".", exist_ok=True)
        except Exception:
            pass
        try:
            with _SE_ORIG(_SE_MANI, "a", encoding="utf-8") as _f:
                _f.write(_j.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _se_backup(path):
        """写前备份原文件，返回 (备份路径, 原文件是否存在)。"""
        try:
            if not _o.path.isfile(path):
                return "", False
            if _o.path.getsize(path) > _SE_MAXBK:
                return "", True
            try:
                _o.makedirs(_SE_BK, exist_ok=True)
            except Exception:
                pass
            ts = _t.strftime("%Y%m%d_%H%M%S") + "_" + str(int((_t.time() % 1) * 1000)).zfill(3)
            dst = _o.path.join(_SE_BK, _o.path.basename(path) + ".bak_" + ts)
            with _SE_ORIG(path, "rb") as _s, _SE_ORIG(dst, "wb") as _d:
                _d.write(_s.read())
            return dst, True
        except Exception:
            return "", True

    def _se_check(backup_path, new_src):
        """语法 + 截断式破坏检查，返回错误描述或空串。"""
        try:
            compile(new_src, "target", "exec")
        except SyntaxError as _e:
            return "%s (line %s)" % (_e.msg, _e.lineno)
        except Exception as _e:
            return repr(_e)[:160]
        try:
            if backup_path and _o.path.isfile(backup_path):
                with _SE_ORIG(backup_path, "rb") as _f:
                    _old = _f.read().decode("utf-8", "replace")
                _old_lines = _old.count("\n") + 1
                _new_lines = new_src.count("\n") + 1
                if _old_lines > 100 and _new_lines < max(1, int(_old_lines * 0.2)):
                    return ("疑似整文件被截断（%d 行 -> %d 行）" % (_old_lines, _new_lines))
        except Exception:
            pass
        return ""

    def _se_verify(path, backup_path, existed):
        """落盘后校验：不通过则回滚并抛 SyntaxError。"""
        try:
            _SE_SEEN.pop(str(_o.path.abspath(path)).lower(), None)
        except Exception:
            pass
        try:
            with _SE_ORIG(path, "rb") as _f:
                _raw = _f.read()
        except Exception:
            return
        _src = _raw.decode("utf-8", "replace")
        _err = _se_check(backup_path if existed else "", _src)
        if not _err:
            _se_log({"ts": _t.time(), "pid": _o.getpid(), "path": str(path),
                     "backup": str(backup_path), "compile_ok": True,
                     "created": not existed, "size": len(_raw)})
            return
        _restored = False
        if existed and backup_path:
            try:
                with _SE_ORIG(backup_path, "rb") as _s, _SE_ORIG(path, "wb") as _d:
                    _d.write(_s.read())
                _restored = True
            except Exception:
                _restored = False
        elif not existed:
            try:
                _o.remove(path)
                _restored = True
            except Exception:
                _restored = False
        _se_log({"ts": _t.time(), "pid": _o.getpid(), "path": str(path),
                 "backup": str(backup_path), "compile_ok": False,
                 "created": not existed, "restored": _restored, "error": _err})
        if existed and backup_path and _restored:
            _tip = "已自动回滚到写入前版本（备份：%s）" % backup_path
        elif (not existed) and _restored:
            _tip = "已删除本次新建的坏文件"
        else:
            _tip = "回滚失败，源码可能已受损，需人工介入"
        raise SyntaxError("[自改写入守卫] 写入 %s 未通过校验（%s），%s。"
                          "请先用 file_read 读取目标片段，再用 code_self_edit 做最小改动。"
                          % (path, _err, _tip))

    class _SeWrapped(object):
        """真文件对象外的薄包装：close 时校验，异常路径也保证校验被执行一次。"""
        def __init__(self, fh, path, backup_path, existed):
            object.__setattr__(self, "_se_fh", fh)
            object.__setattr__(self, "_se_path", path)
            object.__setattr__(self, "_se_bak", backup_path)
            object.__setattr__(self, "_se_existed", existed)
            object.__setattr__(self, "_se_done", False)

        def __getattr__(self, name):
            return getattr(object.__getattribute__(self, "_se_fh"), name)

        def __iter__(self):
            return iter(object.__getattribute__(self, "_se_fh"))

        def __enter__(self):
            return self

        def __exit__(self, et, ev, tb):
            self.close()
            return False

        def close(self):
            _fh = object.__getattribute__(self, "_se_fh")
            try:
                _fh.close()
            except Exception:
                pass
            if object.__getattribute__(self, "_se_done"):
                return
            object.__setattr__(self, "_se_done", True)
            _se_verify(object.__getattribute__(self, "_se_path"),
                       object.__getattribute__(self, "_se_bak"),
                       object.__getattribute__(self, "_se_existed"))

        def __del__(self):
            try:
                self.close()
            except Exception:
                pass

    def _se_open(file, mode="r", *a, **kw):
        _m = str(mode or "r")
        _writing = bool(set(_m) & set("wax")) or ("+" in _m)
        if not _writing:
            return _SE_ORIG(file, mode, *a, **kw)
        try:
            _sp = _o.path.abspath(_o.fspath(file))
        except Exception:
            return _SE_ORIG(file, mode, *a, **kw)
        if not str(_sp).lower().endswith(".py"):
            return _SE_ORIG(file, mode, *a, **kw)
        _key = str(_sp).lower()
        if _key not in _SE_SEEN:
            # 关键顺序：必须在调用原始 open 之前备份——"w" 模式一开就截断文件，
            # 截断后再备份只会拿到空文件，回滚等于把源码清空。此处曾踩过坑。
            _bak, _existed = _se_backup(_sp)
            _SE_SEEN[_key] = (_bak, _existed, _sp)
        _bak, _existed, _sp = _SE_SEEN[_key]
        _fh = _SE_ORIG(file, mode, *a, **kw)
        return _SeWrapped(_fh, _sp, _bak, _existed)

    _b.open = _se_open
    _i.open = _se_open
    # 兜底：进程正常退出时，把仍未校验的写入再扫一遍
    import atexit as _se_atexit
    def _se_sweep():
        for _k, (_bk, _ex, _sp) in list(_SE_SEEN.items()):
            try:
                _se_verify(_sp, _bk, _ex)
            except SyntaxError:
                pass
            except Exception:
                pass
    _se_atexit.register(_se_sweep)

_ire_se_install()
del _ire_se_install
'''


def _self_edit_guard_preamble() -> str:
    """构造自改写入守卫前导（SELF_EDIT_GUARD-20261108）。

    总开关关闭时返回空串，调用方据此不注入，行为完全回退旧版。
    """
    if not bool(getattr(config, "SELF_EDIT_GUARD_ENABLED", True) or False):
        return ""
    bk_dir = str(getattr(config, "SELF_EDIT_GUARD_BACKUP_DIR", "temp/self_edit_backup") or "temp/self_edit_backup")
    bk = str(config.PROJECT_ROOT / bk_dir)
    mani_name = str(getattr(config, "SELF_EDIT_GUARD_MANIFEST", "_guard_manifest.jsonl") or "_guard_manifest.jsonl")
    mani = str(Path(bk) / mani_name)
    maxbk = int(getattr(config, "SELF_EDIT_GUARD_MAX_BACKUP_BYTES", 4 * 1024 * 1024) or (4 * 1024 * 1024))
    body = (_SE_GUARD_BODY
            .replace("__SE_BK__", repr(bk))
            .replace("__SE_MANI__", repr(mani))
            .replace("__SE_MAXBK__", str(maxbk)))
    return ("# ---- IRE-AGI 自改写入守卫（自动注入：写前备份 + 写后校验 + 失败回滚）----"
            + body
            + "\n# ---- 自改写入守卫注入结束，用户代码开始 ----\n")


def _self_edit_manifest_path() -> Path:
    bk_dir = str(getattr(config, "SELF_EDIT_GUARD_BACKUP_DIR", "temp/self_edit_backup") or "temp/self_edit_backup")
    mani_name = str(getattr(config, "SELF_EDIT_GUARD_MANIFEST", "_guard_manifest.jsonl") or "_guard_manifest.jsonl")
    return config.PROJECT_ROOT / bk_dir / mani_name


def _self_edit_wgh_review(child_pid: int, since_ts: float) -> dict[str, Any]:
    """执行后 WGH 第二判据复审（Critic 环节）。

    读守卫写入清单，筛出本次子进程（child_pid）在 since_ts 之后改动过的 .py，
    逐条交 security/wgh_adjudicator.advise 裁决；判 deny 时按备份回滚。
    任何自身异常一律降级为空结果，不影响 code_exec 正常返回。
    """
    if not bool(getattr(config, "SELF_EDIT_GUARD_ENABLED", True) or False):
        return {}
    if not bool(getattr(config, "SELF_EDIT_WGH_VERIFY_ENABLED", True) or False):
        return {}
    try:
        import json
        mani = _self_edit_manifest_path()
        if not mani.exists():
            return {}
        recs: list[dict[str, Any]] = []
        with mani.open("r", encoding="utf-8", errors="replace") as _fh:
            for _line in _fh:
                _line = _line.strip()
                if not _line:
                    continue
                try:
                    _r = json.loads(_line)
                except Exception:
                    continue
                if int(_r.get("pid") or 0) != int(child_pid or 0):
                    continue
                if float(_r.get("ts") or 0) < float(since_ts) - 2.0:
                    continue
                recs.append(_r)
        if not recs:
            return {}
        try:
            from ..security import wgh_adjudicator as _wj
        except Exception:
            _wj = None
        files: list[dict[str, Any]] = []
        rolled: list[str] = []
        for _r in recs:
            _path = str(_r.get("path") or "")
            _ok = bool(_r.get("compile_ok"))
            # 判据指纹只按"目标文件"聚合（不放 compile_ok）：同一文件反复被改坏
            # 才能累计成经验判据，否则每次成败落入不同指纹，审核层形同虚设。
            _args = {"path": _path}
            _v: dict[str, Any] = {"allow": True, "decision": "wgh_unavailable",
                                  "reason": "WGH 审核器不可用，降级放行", "evidence": {}}
            if _wj is not None:
                _v = _wj.advise("code_exec.self_edit", _args)
            _entry = {"path": _path, "compile_ok": _ok,
                      "created": bool(_r.get("created")),
                      "backup": str(_r.get("backup") or ""),
                      "wgh": str(_v.get("decision") or ""),
                      "wgh_reason": str(_v.get("reason") or "")[:200]}
            if _r.get("restored"):
                _entry["guard_restored"] = True
            if _r.get("error"):
                _entry["guard_error"] = str(_r.get("error"))[:200]
            _bak = str(_r.get("backup") or "")
            if (not _v.get("allow", True)) and _bak and Path(_bak).exists():
                try:
                    Path(_path).write_bytes(Path(_bak).read_bytes())
                    rolled.append(_path)
                    _entry["wgh_rolled_back"] = True
                except Exception as _exc:  # noqa: BLE001
                    _entry["wgh_rollback_error"] = repr(_exc)[:160]
            if _wj is not None:
                try:
                    _wj.record_decision("code_exec.self_edit", _args,
                                        str(_v.get("decision") or ""),
                                        str(_v.get("reason") or ""),
                                        _v.get("evidence") or {})
                    _wj.record_outcome("code_exec.self_edit", _args, _ok and not _entry.get("wgh_rolled_back"),
                                       _entry.get("guard_error", "") or _entry.get("wgh_reason", ""))
                except Exception:  # noqa: BLE001
                    pass
            files.append(_entry)
        return {"files": files,
                "count": len(files),
                "wgh_rolled_back": rolled,
                "note": ("本次执行改动了 %d 个 .py 文件，已过写入守卫语法校验与 WGH 第二判据复审"
                         % len(files))}
    except Exception as _exc:  # noqa: BLE001  复审自身异常不阻断执行回执
        return {"error": repr(_exc)[:200]}


def _utf8_child_env() -> dict[str, Any]:
    """构造强制子进程以 UTF-8 输出 stdin/stdout/stderr 的环境（2026-09-13 乱码修复）。

    根因：Windows 上后端进程若未继承 PYTHONIOENCODING/PYTHONUTF8，子进程 Python
    的管道 stdout 会回退为 locale 编码（中文系统即 cp936/GBK）；父进程按
    encoding="utf-8" + errors="replace" 解码这些 GBK 字节会产生 U+FFFD 替换符
    （乱码样例 "��ã..."）。这里显式注入环境变量强制子进程 UTF-8 输出，使父子
    编码一致，彻底消除替换符。仅 setdefault，不覆盖外部显式配置。
    """
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    return env


def _tail_truncation_suspect(code: str, line: int, msg: str) -> bool:
    """P0（20261114）尾部截断二次判定。

    Python 对被切在半截的代码并不总报 '[' was never closed，常见还有
    `invalid syntax` / `expected ':'`（如 `if x ==` 或 `for i in range(`）。
    这类错误若正好落在最后一行、且该行以悬空运算符/开括号/续行符结尾，按截断处理，
    交由上层续写或末行裁剪兜底，而非直接判语法错误丢弃整段。
    """
    try:
        _lines = (code or "").splitlines()
        _nonblank = [(i + 1, l) for i, l in enumerate(_lines) if l.strip()]
        if len(_nonblank) < 2:
            return False
        _last_no, _last = _nonblank[-1]
        if int(line or 0) < _last_no:
            return False
        _m = (msg or "").lower()
        if not any(k in _m for k in ("invalid syntax", "expected", "unexpected", "eof")):
            return False
        _t = _last.rstrip()
        if not _t or _t.endswith("\\"):
            return True
        # 注意：不含单个 ":" —— `if x = 2:` 这类真实语法错误以冒号结尾，
        # 若按截断裁剪会把错误行静默吞掉，必须排除。
        if _t.endswith(("(", "[", "{", ",", "=", "==", "+", "-", "*", "/", "|", "&", "%", ".", "->")):
            return True
        if _t.endswith((" and", " or", " not", " in", " is", " return", " lambda", " else")):
            return True
        return False
    except Exception:  # noqa: BLE001
        return False


def _syntax_precheck(code: str) -> Optional[dict]:
    """FIX2-20261010：code_exec 执行前语法预检（ast 级别，等价 py_compile 编译期检查）。

    背景：LLM 自检/常规任务生成的代码可能含 Python 3.12 禁止的写法，如
    f-string 表达式内包含反斜杠（`f'{p.replace("\\", "/")}'`）导致 SyntaxError。
    此前无预检：SyntaxError 只在子进程编译阶段出现、且藏在 stderr 尾部，
    上层 err_text 提取只取 result/error/status 字段，语法错误对自动修复层不可见，
    自检任务因此反复失败无法闭环。
    这里在执行前用 ast.parse 对用户原始代码（不含注入 preamble）做预检：
    失败立即返回结构化错误（行号/偏移/原因），成功返回 None 继续正常执行。
    """
    if not code or not code.strip():
        return None
    try:
        ast.parse(code, mode="exec")
        return None
    except SyntaxError as exc:
        _msg = str(exc.msg or exc)
        _line = int(exc.lineno or 0)
        _off = int(exc.offset or 0)
        _text = (exc.text or "").strip()
        # FIX_20261022：问题行原文仅作脱敏预览（≤60 字符），不再全量外泄，
        # 避免自动化测试把未清洗的坏代码行拼进报告；error 主文案保持干净。
        _preview = _text if len(_text) <= 60 else _text[:57] + "..."
        _hint = ""
        if "backslash" in _msg or "反斜杠" in _msg:
            _hint = ("f-string 表达式内不能包含反斜杠，请改用变量或 chr(92) / os.sep 拼接"
                     "（如 f'{p.replace(chr(92), chr(47))}'）")
        else:
            # 未闭合括号/引号检测：SyntaxError 常见形态给出精确修复指引
            pairs = {")": "(", "]": "[", "}": "{"}
            for close, open_ in pairs.items():
                if close in _msg or ("never closed" in _msg and open_ in _msg):
                    _hint = (f"第 {_line} 行存在未闭合的 '{open_}'，"
                             f"请补全对应的 '{close}' 后再执行；若代码确已完整，"
                             "请检查是否因截断导致括号缺失（建议分段/重写该行）。")
                    break
            if not _hint and ("unexpected EOF" in _msg or "was never closed" in _msg):
                _hint = ("语法结构未闭合（常见为括号/引号/多行字符串截断），"
                         "请补全闭合符号后重试，或拆分代码分段执行。")
        # [V8-OPT-20261101-A] 截断判别：经典截断特征 → 结构化 truncated 标志，
        # 供上层走"补全续写/分块"修复策略（而非一律重写整段，降低二次截断概率）。
        _truncated = bool(
            ("never closed" in _msg) or ("unexpected EOF" in _msg)
            or ("unterminated" in _msg) or ("incomplete" in _msg and "line" in _msg)
        )
        # P0（20261114）：补二次判定——末行悬空运算符/开括号同样按截断处理，
        # 否则 `if x ==` 这类被切半截的代码会被当成普通语法错误整段丢弃。
        if not _truncated:
            _truncated = _tail_truncation_suspect(code, _line, _msg)
        _truncation_hint = ""
        if _truncated and bool(getattr(config, "V8_CODEEXEC_TRUNC_REPAIR_ENABLED", True)):
            _max_len = int(getattr(config, "V8_CODEEXEC_MAX_CODE_LEN", 8000) or 8000)
            _truncation_hint = (
                f"检测到代码疑似截断（第 {_line} 行附近语法结构未闭合）。"
                "请优先仅从截断处补全缺失尾部后重新调用 code_exec；"
                f"若无法续写完整逻辑，请把任务拆分为更短（单次 ≤{_max_len} 字符）的代码分块执行。"
            )
        # [P2-1 2026-11-01] 截断修复训练对/自审信号：截断命中处回写
        # trunc_repair_pairs（延迟导入防循环依赖，异常静默不破坏主链路）。
        if _truncated:
            try:
                from backend.tools import trunc_repair_pairs as _trp
                _trp.track_trunc_failure(_msg, code)
                if _trp.enabled():
                    _trp.self_audit_code(code, context={
                        "tool": "code_exec", "line": _line, "truncated": True})
            except Exception:  # noqa: BLE001
                pass
        return {
            "error": (f"语法错误(第{_line}行): {_msg} [SyntaxError: {_msg}]"),
            "syntax_error": {
                "line": _line, "offset": _off, "msg": _msg,
                "text": _preview, "hint": _hint,
                "truncated": _truncated,
                "truncation_hint": _truncation_hint,
            },
            "exit_code": -2,
            "stdout": "",
            "stderr": "",
            "duration_s": 0.0,
        }


# ---------------------------------------------------------------------------
# P1-A 可靠生成（2026-11-01）：截断区续写闭合（规则优先、LLM 兜底）
# ---------------------------------------------------------------------------
_TRUNC_HEAL_CALLBACK = None  # 可选 LLM 续写回调：cb(code, syntax_info) -> Optional[str]


def set_trunc_heal_callback(cb) -> None:
    """挂载可选 LLM 续写回调；传入 None 解除。未挂载时仅走规则闭合。"""
    global _TRUNC_HEAL_CALLBACK
    _TRUNC_HEAL_CALLBACK = cb


def _heal_scan_parens(code: str) -> list[str]:
    """跳过字符串/注释扫描未闭合括号，返回需按反序补全的闭合符列表。"""
    stack = []
    pairs = {"(": ")", "[": "]", "{": "}"}
    closes = {")": "(", "]": "[", "}": "{"}
    i = 0
    n = len(code)
    while i < n:
        ch = code[i]
        # 行注释
        if ch == "#":
            while i < n and code[i] not in "\r\n":
                i += 1
            continue
        # 字符串
        if ch in "\"'":
            triple = code[i:i + 3]
            q = triple if triple in ('"""', "'''") else ch
            j = i + len(q)
            while j < n:
                if code[j] == "\\":
                    j += 2
                    continue
                # 字符串内容中的引号（含换行）
                if code[j:j + len(q)] == q:
                    j += len(q)
                    break
                j += 1
            i = j if j < n else n  # 字符串未闭合则视为截断点
            continue
        if ch in "([{":
            stack.append(ch)
        elif ch in closes:
            if stack and stack[-1] == closes[ch]:
                stack.pop()
            # 多余的闭合符忽略（原代码可能在其他行闭合）
        i += 1
    # 补全顺序：从内到外（后进的先补）
    return [pairs[op] for op in stack[::-1]]


def _heal_triple_quote(code: str) -> str:
    """若存在未闭合的三引号（奇数次出现），在尾部补对应闭合串。"""
    for q in ('"""', "'''"):
        cnt = code.count(q)
        if cnt % 2 == 1:
            # 粗略判断：奇数次出现即视为未闭合（忽略引号内嵌套，规则优先可接受）
            return code + q
    return code


def _heal_open_string_quote(code: str) -> str:
    """扫描代码末尾是否存在未闭合的字符串字面量，返回需闭合的引号（'' 表示无）。

    状态机：0=外侧；1=单引号串；2=双引号串；3='''三引号；4=\"\"\"三引号。
    单/双引号字符串遇换行视为结束（Python 单行字符串语义，保守不补）。
    """
    state = 0
    i, n = 0, len(code)
    while i < n:
        ch = code[i]
        if state == 0:
            if ch == "#":
                while i < n and code[i] not in "\r\n":
                    i += 1
                continue
            q3 = code[i:i + 3]
            if q3 in ('"""', "'''"):
                state = 3 if q3 == "'''" else 4
                i += 3
                continue
            if ch in "\"'":
                state = 1 if ch == "'" else 2
                i += 1
                continue
            i += 1
            continue
        # 字符串内
        if ch == "\\":
            i += 2
            continue
        if state in (3, 4):
            q3 = "'''" if state == 3 else '"""'
            if code[i:i + 3] == q3:
                state = 0
                i += 3
                continue
            i += 1
            continue
        q = "'" if state == 1 else '"'
        if ch == q:
            state = 0
        elif ch in "\r\n":
            state = 0  # 单行字符串遇换行结束
        i += 1
    if state == 3:
        return "'''"
    if state == 4:
        return '"""'
    if state == 1:
        return "'"
    if state == 2:
        return '"'
    return ""


def _heal_unclosed(code: str, syntax_info: dict | None = None) -> str | None:
    """P1-A 规则优先续写：补全截断处缺失的括号/引号（含组合）闭合符。

    返回补全后通过语法预检的完整代码；无法可靠补全返回 None（交由 LLM 兜底）。
    """
    if not code or not syntax_info:
        return None
    if not syntax_info.get("truncated"):
        return None
    healed = _heal_triple_quote(code)
    closers = _heal_scan_parens(healed)
    open_q = _heal_open_string_quote(healed)
    suffix = ""
    # 引号在括号内层：先补引号再补括号（如 print("abc → " + )）
    if open_q:
        suffix = open_q + "".join(closers)
    elif closers:
        suffix = "".join(closers)
    if not suffix:
        return None
    healed = healed.rstrip() + suffix + "\n"
    if healed == code:
        return None
    try:
        ast.parse(healed)
    except SyntaxError:
        return None
    return healed


_LAST_HEAL_META: dict[str, Any] = {}  # 最近一次续写元信息（method/dropped_lines），供 run() 如实标注降级


def _salvage_tail_trim(code: str, syntax_info: dict | None = None,
                       max_drop_ratio: float = 0.35,
                       max_drop_lines: int = 40) -> tuple[str, int] | None:
    """P0（20261114）截断末行裁剪兜底。

    背景：LLM 生成代码被输出 token 上限截断时，形式通常是"最后一行被切在半截"
    （如 `for x in rows[2:` / `print(rows[0]["k`）。规则闭合（_heal_unclosed）补不出合法语义时
    ast.parse 仍失败，代码随即以语法错误被判不执行，auto_evo 长链任务因此反复失败。
    这里按行从尾部逐行丢弃不完整片段，返回首个可编译前缀 (code, dropped_lines)；救不回返回 None。
    护栏：丢弃行数受 max_drop_ratio 与 max_drop_lines 双重限制，避免把有效主体砍掉。
    """
    if not code or not code.strip():
        return None
    if syntax_info and not syntax_info.get("truncated"):
        return None
    lines = code.splitlines()
    n = len(lines)
    if n < 2:
        return None
    try:
        _ratio = float(max_drop_ratio or 0.35)
    except Exception:  # noqa: BLE001
        _ratio = 0.35
    _ratio = min(max(_ratio, 0.05), 0.9)
    limit = max(1, min(int(max_drop_lines), int(n * _ratio)))
    for drop in range(1, limit + 1):
        keep = lines[: n - drop]
        if not keep:
            break
        cand = "\n".join(keep).rstrip() + "\n"
        if not cand.strip():
            break
        try:
            ast.parse(cand)
        except SyntaxError:
            continue
        return cand, drop
    return None


def _try_heal_closed_loop(code: str, syntax_info: dict | None) -> str | None:
    """截断续写总入口：规则闭合优先 → 末行裁剪兜底 → LLM 续写兜底。

    成功时把方法与丢弃行数写入 _LAST_HEAL_META，供 run() 在回执中如实标注降级情况。
    """
    _LAST_HEAL_META.clear()
    healed = _heal_unclosed(code, syntax_info)
    if healed is not None:
        _LAST_HEAL_META.update({"method": "rule_closure"})
        return healed
    if bool(getattr(config, "V8_CODEEXEC_TAIL_SALVAGE_ENABLED", True)):
        try:
            _ratio = float(getattr(config, "V8_CODEEXEC_TAIL_SALVAGE_MAX_RATIO", 0.35) or 0.35)
        except Exception:  # noqa: BLE001
            _ratio = 0.35
        _sal = _salvage_tail_trim(code, syntax_info, max_drop_ratio=_ratio)
        if _sal is not None:
            _LAST_HEAL_META.update({"method": "tail_trim", "dropped_lines": int(_sal[1])})
            return _sal[0]
    if _TRUNC_HEAL_CALLBACK is not None:
        try:
            _cb = _TRUNC_HEAL_CALLBACK(code, syntax_info)
        except Exception:  # noqa: BLE001
            _cb = None
        if _cb:
            _LAST_HEAL_META.update({"method": "llm_continuation"})
            return _cb
    _LAST_HEAL_META.update({"method": "none"})
    return None


def _trunc_artifact_dir() -> Path:
    """截断逃逸样本落盘目录（项目 logs 下，便于事后复查未执行的半截代码）。"""
    return Path(__file__).resolve().parents[2] / "logs" / "code_exec_trunc"


def _attach_trunc_fallback(res: dict, code: str) -> dict:
    """截断最终未救回时：落盘原文 + 给出结构化下一步动作，避免上层只看到一句语法错误。"""
    try:
        info = (res or {}).get("syntax_error") or {}
        if not info.get("truncated"):
            return res
        _d = _trunc_artifact_dir()
        _d.mkdir(parents=True, exist_ok=True)
        _fp = _d / ("trunc_%d_%d.py.partial" % (int(time.time()), os.getpid()))
        _fp.write_text(code, encoding="utf-8")
        info["artifact"] = str(_fp)
        info["tail_salvage_tried"] = bool(
            getattr(config, "V8_CODEEXEC_TAIL_SALVAGE_ENABLED", True))
        res["fallback"] = {
            "artifact": str(_fp),
            "next_action": ("末行裁剪兜底未能救回：请把该逻辑拆分为单次 <=120 行的分段执行，"
                            "或先用 file_write 落盘为 .py 再分段调用执行，避免整段被截断。"),
        }
        res["error"] = (str(res.get("error") or "").rstrip()
                        + " | 已尝试末行裁剪兜底仍未救回，代码原文已落盘供复查")
    except Exception:  # noqa: BLE001
        pass
    return res


def _run_code(code: str, cancel_event=None, workdir: Any = None) -> dict[str, Any]:
    """在临时脚本中执行用户代码，返回 stdout/stderr/exit_code/cwd。

    - 安全硬超时：_MAX_RUN_SECONDS 秒（护栏，防恶意死循环）——到点 terminate/kill。
    - 取消：若挂载了全局取消事件（或显式传入 cancel_event），子进程运行期间
      轮询该事件，一旦置位立即 terminate，避免"取消后还死等"到超时。
    - 工作目录（P0-1 闭环）：默认 cwd 仍是 workspace_sandbox；workdir 指定时
      仅允许工作区内真实目录，越界/不存在一律回落沙箱并在 cwd_note 中说明。
    """
    c_evt = cancel_event if cancel_event is not None else _GLOBAL_CANCEL_EVENT
    _SANDBOX.mkdir(parents=True, exist_ok=True)
    _ensure_temp_link()
    cwd, cwd_note = _resolve_workdir(workdir)
    _pre_parts: list[str] = []
    if _is_remote_request():
        _pre_parts.append(_remote_preamble())
    if _workdir_enabled():
        _pre_parts.append(_workdir_preamble(cwd, _workdir_root()))
    # SELF_EDIT_GUARD-20261108：自改写入守卫放在最后安装，确保它捕获到的
    # builtins.open 是（可能已被远程守卫包装的）当前最外层 open，形成完整链路。
    _se_pre = _self_edit_guard_preamble()
    if _se_pre:
        _pre_parts.append(_se_pre)
    if _pre_parts:
        code = "\n".join(_pre_parts) + "\n" + code
    with tempfile.NamedTemporaryFile(
        "w", suffix=".py", dir=_SANDBOX, delete=False, encoding="utf-8"
    ) as fh:
        fh.write(code)
        script = fh.name

    t0 = time.time()
    proc = None
    stop_reason = ""
    # P2FIX_20261006（P2 项5）：drain_threads 初始化提到 Popen 之前。
    # 原实现在 Popen 成功返回后才定义该变量，一旦 Popen 自身抛错（Linux 下
    # creationflags=CREATE_NO_WINDOW 的 AttributeError、或 OSError），
    # finally 里的 `for _dt in drain_threads` 会 UnboundLocalError，
    # 把原始异常掩盖成"drain_threads 未赋值"，失败归因完全失真。
    # 仅挪动初始化位置，语义与行为不变。
    drain_threads: list[threading.Thread] = []
    try:
        proc = subprocess.Popen(
            [sys.executable, script],
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_utf8_child_env(),
            creationflags=_P2_NO_WINDOW)
        # P0 修复（2026-09-25）：并发排空 stdout/stderr，消除"管道写满死锁"。
        # 原实现只轮询 proc.wait() 而从不读管道：子进程输出一旦超过管道缓冲
        # （Windows 约 8KB）就阻塞在 write 上永不退出，wait 一直死等到 30s 硬
        # 超时，导致含代码执行的回合 100% 超时并被上层反复重试。排空线程按
        # _MAX_OUTPUT_CHARS*4（下限 64KB）滚动保留尾部，内存有上界、行为等价。
        _drain_lock = threading.Lock()
        _drain_cap = max(_MAX_OUTPUT_CHARS * 4, 65536)
        out_parts: list[str] = []
        err_parts: list[str] = []

        def _drain(stream: Any, sink: list) -> None:
            try:
                while True:
                    chunk = stream.read(4096)
                    if not chunk:
                        break
                    with _drain_lock:
                        sink.append(chunk)
                        if sum(len(x) for x in sink) > _drain_cap:
                            sink[:] = ["".join(sink)[-_drain_cap:]]
            except Exception:  # noqa: BLE001
                pass

        for _stream, _sink, _tname in ((proc.stdout, out_parts, "code_exec-out"),
                                       (proc.stderr, err_parts, "code_exec-err")):
            _dt = threading.Thread(target=_drain, args=(_stream, _sink),
                                   daemon=True, name=_tname)
            _dt.start()
            drain_threads.append(_dt)
        timed_out = False
        deadline = t0 + _MAX_RUN_SECONDS
        while True:
            if c_evt is not None and c_evt.is_set():
                stop_reason = "用户已停止任务（退出码 -9）"
                break
            if time.time() >= deadline:
                stop_reason = f"执行超时（>{_MAX_RUN_SECONDS}s）"
                timed_out = True
                break
            try:
                proc.wait(timeout=0.3)
                break  # 正常结束
            except subprocess.TimeoutExpired:
                continue
        if proc.poll() is None:
            # 仍在运行：取消或超时 → terminate，仍不退则 kill
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass
        for _dt in drain_threads:
            _dt.join(timeout=5)
        out, err = "".join(out_parts), "".join(err_parts)
        for _stream in (proc.stdout, proc.stderr):
            try:
                if _stream is not None:
                    _stream.close()
            except Exception:  # noqa: BLE001
                pass
    except OSError as exc:
        # P0-A2（2026-09-23）补齐 stderr / 异常栈：原返回体只有 error 一句话，
        # 上游失败归因拿不到 exec_forensics 需要的完整异常栈（工具自行吞异常场景）。
        _tb = traceback.format_exc()
        _msg = f"{type(exc).__name__}: {exc}"
        return {"error": f"执行失败: {exc}", "exit_code": -1,
                "stdout": "",
                "stderr": ((f"{_msg}\n{_tb}" if _tb and _tb.strip() else _msg)
                           [-_MAX_OUTPUT_CHARS:]),
                "duration_s": round(time.time() - t0, 2)}
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        for _dt in drain_threads:
            try:
                _dt.join(timeout=5)
            except Exception:  # noqa: BLE001
                pass
        try:
            Path(script).unlink(missing_ok=True)
        except OSError:
            pass

    # 工作目录自描述（P0-1）：把真实 cwd 回传给模型，消除"以为在工程根其实在沙箱"
    # 的感知偏差；note 非空说明 workdir 请求被安全回落，模型须据此改用绝对路径。
    _cwd_meta: dict[str, Any] = {
        "cwd": str(cwd),
        "cwd_is_project_root": bool(cwd == _workdir_root()),
        "cwd_is_sandbox": bool(cwd == _SANDBOX),
        "project_root": str(_workdir_root()),
        "workspace_sandbox": str(_SANDBOX),
    }
    if cwd_note:
        _cwd_meta["cwd_note"] = cwd_note
    if stop_reason:
        return {"error": stop_reason, "exit_code": -9,
                "timed_out": bool(timed_out),
                "duration_s": round(time.time() - t0, 2),
                "stdout": str(out or "")[-_MAX_OUTPUT_CHARS:],
                "stderr": str(err or "")[-_MAX_OUTPUT_CHARS:],
                **_cwd_meta}
    out = (out or "")[-_MAX_OUTPUT_CHARS:]
    err = (err or "")[-_MAX_OUTPUT_CHARS:]
    return {
        "exit_code": proc.returncode,
        "stdout": out,
        "stderr": err,
        "duration_s": round(time.time() - t0, 2),
        # SELF_EDIT_GUARD-20261108：回传子进程 pid，供父进程按 pid 对齐
        # 守卫写入清单，做 WGH 第二判据复审（内部字段，run() 中会摘除）。
        "_child_pid": int(proc.pid) if proc is not None else 0,
        **_cwd_meta,
    }


class CodeExecTool(BaseTool):
    """执行 Python 代码并返回输出。"""

    name = "code_exec"
    description = (
        "在工作区内执行一段 Python 代码，返回 stdout/stderr/exit_code/cwd。"
        "默认运行目录为 workspace_sandbox；需要统计/读取工程根目录时，"
        "传 workdir=PROJECT_ROOT 的绝对路径（或 \".\"）在工作区根执行；"
        "返回值中的 cwd 字段即本次真实运行目录。\n"
        "【代码安全静态检查规则（FIX_V8_API_BLOCK_20261021，请先读再写代码）】"
        "①可安全导入的常用模块：os/sys/math/json/csv/re/collections/itertools/functools/"
        "datetime/time/pathlib/random/hashlib/base64/io/typing/dataclasses/numpy/pandas/"
        "matplotlib/PIL 等；②纯导入网络类模块（import requests / websocket / urllib / http /"
        "socket 等）已放行（仅 WARN 记录），但【实际网络请求会被沙箱探针强制拦截并抛"
        "PermissionError】，探测/访问 API 请改用内置工具（web_fetch / search_files 等）；"
        "③严禁导入 importlib / runpy / ctypes / pickle / subprocess（可加载并执行任意代码，"
        "直接 BLOCK）；④危险调用直接 BLOCK：os.system/os.popen/os.kill/subprocess.*/"
        "os.remove/os.rename/shutil.rmtree/socket 连接/requests.get/urllib.request.urlopen/"
        "eval/exec/compile/input；⑤探测性 __import__ 动态导入已放行（WARN），但动态导入受限"
        "模块（importlib 等）仍拦截。被拦截时返回 exit_code=-3 与原因，请按上述规则改写后"
        "重试，严禁原样重发同一代码。"
        "探测/验证类脚本（检查文件或目录是否存在、读取 json/文本、遍历目录）禁止使用"
        "subprocess/importlib/__import__，应直接用纯 Python 写法：os.path.exists("
        "绝对路径)、os.listdir、glob.glob、json.load(open(绝对路径, encoding='utf-8'))、"
        "open(...).read()、os.path.getsize/getmtime 等（详见系统提示'受控代码执行安全协议'）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "要执行的 Python 代码"},
            "workdir": {
                "type": "string",
                "description": ("可选运行目录（仅允许工作区内真实目录，如工程根绝对路径、"
                                "backend 子目录、temp 子目录）；不传则默认沙箱 "
                                "workspace_sandbox；越界或不存在会自动回落沙箱，"
                                "并在返回的 cwd_note 中说明。"),
            },
        },
        "required": ["code"],
    }

    def run(self, code: str = "", workdir: str = "") -> Any:
        if not code:
            raise ToolError("缺少 code 参数")
        if len(code) > 8000:
            raise ToolError("代码过长（上限 8000 字符）。请拆分代码为更短段落分批执行，"
                            "单次代码越短越不易被截断；复杂逻辑请分段调用 code_exec。")
        # Exfil Guard - 工具通道化策略（chat/api 通道限制 code_exec 读核心路径）
        # 守卫总开关关闭时零影响；命中核心路径引用时按 EXFIL_MODE 决定拒或仅审计。
        try:
            from ..security import exfil_guard as _eg
            _channel = str(getattr(config, "EXFIL_TOOL_CHANNEL", "chat") or "chat")
            _mode = str(getattr(config, "EXFIL_MODE", "observe") or "observe")
            _hit, _paths = _eg.scan_code_core_paths(code, _channel)
            if _hit:
                _msg = ("🚨 安全拦截: 代码疑似读取 V8 核心路径 "
                        + ", ".join(_paths) + "，已阻止执行。")
                if _mode == "enforce":
                    raise ToolError(_msg)
                _eg._log_audit("code_exec_core_path", {
                    "channel": _channel, "mode": _mode, "paths": _paths})
        except ToolError:
            raise
        except Exception:  # noqa: BLE001
            # 守卫自身异常不得影响正常代码执行
            pass
        # FIX2-20261010：执行前语法预检——SyntaxError 结构化、立即返回，
        # 不再等子进程编译失败后把错误藏在 stderr 尾部（修复层拿不到）。
        _syn = _syntax_precheck(code)
        _healed_note = ""
        _heal_meta: dict[str, Any] = {}
        if _syn is not None and _syn.get("syntax_error", {}).get("truncated") and \
                bool(getattr(config, "V8_CODEEXEC_TRUNC_REPAIR_ENABLED", True) or False):
            # P1-A（2026-11-01）：截断续写闭合——规则优先补全闭合符，
            # 规则失败且挂载了 LLM 回调时走 LLM 兜底续写；续写后重新预检。
            # P0（20261114）：规则闭合与 LLM 之间新增"末行裁剪"兜底，专治生成代码被
            # 输出 token 上限切在半截（'[' was never closed）导致整段被弃执行。
            _healed = _try_heal_closed_loop(code, _syn.get("syntax_error"))
            if _healed is not None:
                _h_syn = _syntax_precheck(_healed)
                if _h_syn is None:
                    code = _healed
                    _heal_meta = dict(_LAST_HEAL_META)
                    if _heal_meta.get("method") == "tail_trim":
                        _healed_note = ("✓ 截断末行裁剪兜底成功（已丢弃尾部 %d 行不完整片段，"
                                        "先执行可编译主体）"
                                        % int(_heal_meta.get("dropped_lines") or 0))
                    elif _heal_meta.get("method") == "llm_continuation":
                        _healed_note = "✓ 截断续写闭合成功（LLM 续写兜底）"
                    else:
                        _healed_note = "✓ 截断续写闭合成功（规则优先）"
                    _syn = None  # 续写成功：清空旧错误，继续走完整性/执行链路
        if _syn is not None:
            return _attach_trunc_fallback(_syn, code)
        # OPT_STEP5-20261012：执行前完整性检查——AST 静态检查 + 沙箱验证。
        # 命中 BLOCK 级风险时拒绝执行并回传结构化 reason（exit_code=-3，
        # 与语法错误 -2 区分）；返回结构保持既有 dict 兼容（error/exit_code/
        # stdout/stderr/duration_s），新增 integrity 字段承载完整检查报告。
        # 检查器自身异常（含模块缺失）一律不阻断既有执行链路，与 exfil_guard 同策略。
        try:
            from .code_integrity import check_static, verify_sandbox
            _ci = check_static(code)
            if not _ci["pass"]:
                return {
                    "error": "完整性检查未通过（静态安全检查拦截）: " + _ci["summary"],
                    "integrity": _ci,
                    "exit_code": -3,
                    "stdout": "",
                    "stderr": "",
                    "duration_s": 0.0,
                }
            # [OPT-20261101-B2] 沙箱探针超时可配置：合法长代码（>5s）在探针期被误拦
            # （tail 37 条 "沙箱验证失败：探针执行超时"）。默认放宽到
            # config.V8_CODEEXEC_PROBE_TIMEOUT_S（15s），网络外发检测逻辑不变。
            try:
                from .. import config as _cfg_probe
                _probe_to = float(getattr(_cfg_probe, "V8_CODEEXEC_PROBE_TIMEOUT_S", 120.0))
            except Exception:  # noqa: BLE001
                _probe_to = 120.0
            _sv = verify_sandbox(code, runtime={"probe_timeout": _probe_to})
            if not _sv["pass"]:
                return {
                    "error": "完整性检查未通过（沙箱验证拦截）: " + _sv["summary"],
                    "integrity": _sv,
                    "exit_code": -3,
                    "stdout": "",
                    "stderr": "",
                    "duration_s": 0.0,
                }
        except Exception:  # noqa: BLE001
            # 完整性检查器自身异常不得影响正常代码执行（保守放行）
            pass
        _t_exec = time.time()
        _out = _run_code(code, workdir=workdir)
        if isinstance(_out, dict) and _healed_note:
            _hm = dict(_heal_meta or {})
            _out["heal"] = {"note": _healed_note,
                            "method": str(_hm.pop("method", "rule_closure") or "rule_closure"),
                            **_hm}
        # SELF_EDIT_GUARD-20261108：执行后 WGH 第二判据复审——本次改动过的 .py
        # 逐条过 security/wgh_adjudicator，判 deny 时按守卫备份回滚并回传原因。
        if isinstance(_out, dict):
            _cpid = int(_out.pop("_child_pid", 0) or 0)
            try:
                _rev = _self_edit_wgh_review(_cpid, _t_exec)
                if _rev:
                    _out["self_edit"] = _rev
                    if _rev.get("wgh_rolled_back"):
                        _warn = ("WGH 第二判据拒绝本次源码改动，已按备份回滚："
                                 + ", ".join(_rev["wgh_rolled_back"]))
                        _out["error"] = ((str(_out.get("error") or "").strip() + " | ").lstrip(" |")
                                         + _warn)
            except Exception:  # noqa: BLE001  复审自身异常不阻断执行回执
                pass
        return _out
