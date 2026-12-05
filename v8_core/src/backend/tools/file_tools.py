"""文件读写工具：受控的文本文件操作。

安全约束：
- file_write 限定在工作目录（PROJECT_ROOT）内，禁止路径逃逸；
- file_read 可读工作区、桌面与配置放开的本机盘符根（config.SEARCH_ROOTS），
  用于「到本机上找/读文件」的闭环；系统核心路径一律硬禁；
- 拒绝访问隐藏目录与系统敏感目录。
"""

from __future__ import annotations

import codecs
import os
import re
import time
from pathlib import Path
from typing import Any

from .. import config
from ..path_utils import normalize_path
from .registry import BaseTool, ToolError
__all__ = ["FileReadTool", "FileWriteTool"]

# 禁止访问的目录名
_FORBIDDEN_DIRS = {".venv", "venv", ".git", "__pycache__", "node_modules",
                   ".ssh", ".aws", ".kube"}

# 桌面（读操作允许根之一）
# P2FIX_20261006（P2 项1）：原为硬编码 Windows 桌面绝对路径（Linux/WSL 侧非
# 绝对路径 -> 落进程 CWD，"桌面读/搜索允许根"失效）。改为统一取 config.DESKTOP_ROOT
# （平台自适应推导，见 backend/config.py 内 P2FIX_20261006 注释与回滚说明），
# 取值口径、类型（Path）与使用点全部不变。
DESKTOP_ROOT = Path(getattr(config, "DESKTOP_ROOT", "") or (Path.home() / "Desktop"))

# 系统核心路径：任何情况下禁止读写
_SYS_BLOCK_ROOTS = (
    r"C:\Windows",
    r"C:\Program Files",
    r"C:\Program Files (x86)",
    r"C:\ProgramData",
    r"C:\Users\Default",
    r"C:\$Recycle.Bin",
    r"C:\System Volume Information",
    r"C:\Recovery",
)


def _norm(p) -> str:
    """规范化路径：realpath + 统一大小写 + 去尾部分隔符（盘符根 'D:\\' -> 'd:'）。"""
    s = os.path.normcase(os.path.realpath(str(p)))
    return s.rstrip("\\/") or s


# ---------------------------------------------------------------------------
# P1-1 路径与编码加固（2026-09-23，本文件为**非 A 类**，可直接改）
# 取证痛点：路径含引号/环境变量/%VAR%、超长路径(>260)、中文路径，
#           以及 GBK/UTF-16 文本、二进制文件误读时，
#           原实现直接抛原始 OSError 或静默 errors="replace" 出乱码，
#           模型拿到乱码/裸异常无法自纠，表现为"读文件老是失败"。
# ---------------------------------------------------------------------------
_MAX_TEXT_BYTES = 8 * 1024 * 1024
_TEXT_ENCODINGS = ("utf-8-sig", "utf-8", "gb18030", "big5", "utf-16", "latin-1")


def _preprocess_raw_path(raw_path: str) -> str:
    """收敛路径输入：去包裹引号/空白 -> 展开 ~ 与环境变量。"""
    s = str(raw_path or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1].strip()
    s = os.path.expandvars(os.path.expanduser(s))
    if "\x00" in s:
        raise ToolError("路径含非法空字符（NUL），已拒绝")
    return s


def _win_long_path(p: Path) -> str:
    """长路径（>=240 字符）自动加 Windows \\\\?\\ 前缀，避免 MAX_PATH 失败。"""
    s = str(p)
    if os.name != "nt" or s.startswith("\\\\?\\"):
        return s
    if len(s) >= 240 and os.path.isabs(s):
        return "\\\\?\\" + s
    return s


def _looks_binary(blob: bytes) -> bool:
    """启发式判断二进制：含 NUL 或不可打印字符占比过高。"""
    sample = blob[:4096]
    if not sample:
        return False
    if b"\x00" in sample:
        return True
    nontext = sum(1 for b in sample if b < 9 or (13 < b < 32))
    return (nontext / len(sample)) > 0.30


def _read_text_flexible(fp: Path, *, max_bytes: int = _MAX_TEXT_BYTES) -> tuple[str, str]:
    """按 BOM -> 候选编码依次解码，返回 (文本, 实际编码)。

    与旧实现（utf-8 + errors='replace'）的差异：不再静默产出乱码；
    解不出来时回传"这是什么文件/该换什么工具"的可自纠错误。
    """
    try:
        raw = fp.read_bytes()
    except OSError as exc:
        raise ToolError(f"读取失败: {exc}") from exc
    if len(raw) > max_bytes:
        raise ToolError(
            f"文件过大（{len(raw)} 字节，上限 {max_bytes}），"
            f"请改用 search_files(keyword=...) 定位片段或说明需要的行范围: {fp}")
    for bom, enc in ((codecs.BOM_UTF8, "utf-8-sig"),
                     (codecs.BOM_UTF16_LE, "utf-16"),
                     (codecs.BOM_UTF16_BE, "utf-16"),
                     (codecs.BOM_UTF32_LE, "utf-32"),
                     (codecs.BOM_UTF32_BE, "utf-32")):
        if raw.startswith(bom):
            try:
                return raw.decode(enc), enc
            except UnicodeDecodeError:
                break
    if _looks_binary(raw):
        raise ToolError(f"疑似二进制/非文本文件，已拒绝按文本读取: {fp}")
    last: Exception | None = None
    for enc in _TEXT_ENCODINGS:
        try:
            return raw.decode(enc), enc
        except (UnicodeDecodeError, LookupError) as exc:
            last = exc
    raise ToolError(f"无法解码该文本文件（最后错误: {last}）: {fp}")


def _under(child_norm: str, base_norm: str) -> bool:
    """判断规范化后的路径是否等于 base 或位于 base 之下。"""
    b = base_norm.rstrip("\\/")
    return child_norm == b or child_norm.startswith(b + os.sep)


def _read_roots() -> list[Path]:
    """读操作允许根：项目根 + 桌面 + 配置放开的本机盘符根。"""
    roots: list[Path] = [config.PROJECT_ROOT, DESKTOP_ROOT]
    for extra in (getattr(config, "SEARCH_ROOTS", None) or []):
        try:
            roots.append(Path(str(extra)))
        except (TypeError, ValueError):
            continue
    return roots


# 任意盘符下都禁止进入的回收站/系统卷目录（按路径段匹配）
_BLOCK_DIR_NAMES = {"$recycle.bin", "system volume information"}


def _is_sys_blocked(p: Path) -> bool:
    r = _norm(p)
    if any(_under(r, _norm(blocked)) for blocked in _SYS_BLOCK_ROOTS):
        return True
    return any(str(part).lower() in _BLOCK_DIR_NAMES for part in Path(p).parts)


# ---------------------------------------------------------------------------
# FIX2（2026-09-25）：会话活动任务目录（沙箱）基准
# 根因取证：相对路径统一以 PROJECT_ROOT 为基准（见下 _resolve_path），导致
#   ① MTC06 file_write("all.txt") 落工程根而非会话沙箱（越界落盘）；
#   ② MTC07 file_read("b.txt") 被解析到 <PROJECT_ROOT>\b.txt → Source file not found。
# 机制：由运行时按“用户请求中给出的目标目录”登记活动任务目录；相对路径优先以此
#   为基准，未登记时回退 PROJECT_ROOT（完全向后兼容，接口签名零变更）。
# 一键回退：set_active_task_dir("") 清空登记即可恢复旧行为。
# ---------------------------------------------------------------------------
_ACTIVE_TASK_DIR = None


def set_active_task_dir(path=None) -> str:
    """登记/清除当前请求的活动任务目录（仅接受已存在目录；失败即清除）。"""
    global _ACTIVE_TASK_DIR
    try:
        raw = str(path or "").strip()
        if not raw:
            _ACTIVE_TASK_DIR = None
            return ""
        p = Path(raw)
        if p.is_dir():
            _ACTIVE_TASK_DIR = p
            return str(p)
    except Exception:  # noqa: BLE001
        pass
    _ACTIVE_TASK_DIR = None
    return ""


def get_active_task_dir():
    """返回当前活动任务目录（Path）或 None。"""
    d = _ACTIVE_TASK_DIR
    if d is None:
        return None
    try:
        return d if d.is_dir() else None
    except OSError:
        return None


# ---------------------------------------------------------------------------
# FIX2（2026-09-25）：越界拦截 + 审计留痕（沙箱根三件套之二、之三）
#   ① 强制解析：相对路径以会话任务目录为基准（_relative_base）
#   ② 越界拦截：登记任务目录后，写类操作解析到任务目录之外 -> 拒绝
#   ③ 审计留痕：越界尝试逐行落 JSONL（请求路径/解析后路径/是否越界/决策）
#   兼容性：未登记任务目录（普通使用）时全放行；WRITE_SCOPE_AUDIT_LOG 可关审计
# ---------------------------------------------------------------------------
_WRITE_OP_HINTS = ("write", "save", "create", "mkdir", "makedirs", "move", "copy",
                   "rename", "append", "delete", "remove", "truncate", "patch", "edit")


def _caller_op():
    """判定调用方是读还是写（向上扫 3~5 层栈帧，命中写关键字即判写；取不到按读放行）。"""
    try:
        import sys
        for _d in range(2, 7):
            try:
                _fr = sys._getframe(_d).f_code
                _n = (getattr(_fr, "co_qualname", "") or _fr.co_name).lower()
            except ValueError:
                break
            for _h in _WRITE_OP_HINTS:
                if _h in _n:
                    return "write"
    except Exception:  # noqa: BLE001
        pass
    return "read"


def audit_scope(rec):
    """审计留痕：越界尝试逐行落 JSONL（失败静默，不影响主链路）。"""
    try:
        import json
        rel = str(getattr(config, "WRITE_SCOPE_AUDIT_LOG", "logs/out_of_scope_audit.jsonl")
                  or "logs/out_of_scope_audit.jsonl")
        fp = Path(rel)
        if not fp.is_absolute():
            fp = Path(getattr(config, "PROJECT_ROOT", ".")) / fp
        fp.parent.mkdir(parents=True, exist_ok=True)
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
        row.update(rec)
        with fp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _scope_guard(requested, resolved):
    """越界拦截（FIX-P0-1 负向名单语义）：登记任务目录后，写操作越出工程根或命中敏感目录 -> PermissionError。"""
    task = get_active_task_dir()
    if task is None:
        return
    rp = str(resolved)
    for base in (task, task.parent):   # 任务目录与其运行根均视为沙箱内
        try:
            Path(rp).relative_to(base)
            return              # 沙箱内，放行
        except ValueError:
            continue
        except Exception:           # noqa: BLE001
            return
    op = _caller_op()
    decision = "allow"
    if op == "write":
        # FIX-P0-1（2026-09-25）：准入集合 -> 负向名单。
        # 旧实现只放行 output/logs/data/memory/backup 五个目录，工程内 temp/tests/
        # workspace_sandbox/sandbox_simulation 等写盘被"误拦"（P0-1 根因之一）。
        # 新语义：只拦 ① 工程根之外的路径 ② 敏感目录（backend\security\、.git、immune\）；
        # 工程内其余目录（含 temp\tests\workspace_sandbox\sandbox_simulation\）一律放行。
        # 异常时 fail-open（与旧行为一致）。
        try:
            root = Path(getattr(config, "PROJECT_ROOT", "."))
            cur = _norm(rp)
            if not _under(cur, _norm(root)):
                decision = "reject"                      # ① 工程根之外
            else:
                for d in ("backend\\security", "immune", ".git"):
                    blocked = _norm(root / d)
                    if cur == blocked or cur.startswith(blocked + os.sep):
                        decision = "reject"              # ② 敏感目录
                        break
        except Exception:           # noqa: BLE001
            decision = "allow"
    audit_scope({"requested": str(requested), "resolved": rp, "task_dir": str(task),
                 "in_scope": False, "op": op, "decision": decision})
    if decision == "reject":
        try:   # FIX2-2：审计留痕（locals() 取值，规避参数名差异）
            _L = locals()
            def _pick(*ks):
                for _k in ks:
                    if _k in _L and _L[_k] is not None:
                        return _L[_k]
                return ""
            _lp = Path(__file__).resolve().parents[2] / "logs" / "out_of_scope_audit.jsonl"
            _lp.parent.mkdir(parents=True, exist_ok=True)
            with open(str(_lp), "a", encoding="utf-8") as _af:
                _af.write("ts={0}|op={1}|request_path={2}|resolved_path={3}|sandbox={4}"
                          "|out_of_scope=1|decision=reject\n".format(
                              __import__("time").strftime("%Y-%m-%dT%H:%M:%S"), _caller_op(),
                              _pick("requested", "raw_path", "raw", "path", "req_path"),
                              _pick("rp", "resolved", "p"), _pick("task", "task_dir", "root")))
        except Exception as _ae:  # noqa: BLE001
            try:
                import logging as _lg
                _lg.getLogger("ire_agi.tools").warning("越界审计写入失败: %s", _ae)
            except Exception:
                pass
        raise PermissionError(
            "越界落盘被拒：目标不在会话沙箱内。沙箱=" + str(task) + "；解析后=" + rp +
            "。请改用相对文件名或沙箱内绝对路径。")


def _relative_base() -> Path:
    return get_active_task_dir() or Path(getattr(config, "PROJECT_ROOT", "."))


def _resolve_path(raw_path: str, *, scope: str = "workspace") -> Path:
    """解析路径：workspace=仅工作区（写入用）；read=工作区+桌面+放开的盘符根。"""
    raw_path = _preprocess_raw_path(raw_path)
    # Windows 路径修复（2026-10-18）：统一入口 normalize_path 收敛 drive-relative /
    # 缺失分隔符形态（C:Users<USER>Desktop...），避免被当作相对路径拼到
    # 工作区基准下导致 os.path.exists=False 或写错位置。只改形态不改语义。
    raw_path = str(normalize_path(raw_path))
    if not raw_path:
        raise ToolError("路径为空")
    p = Path(raw_path)
    root = Path(os.path.realpath(str(config.PROJECT_ROOT)))
    try:
        p = Path(os.path.realpath(str(p)))
    except OSError as exc:
        raise ToolError(f"路径无法解析（可能过长或含非法字符）: {raw_path} -> {exc}") from exc
    if not p.is_absolute():
        sandbox_enabled = getattr(config, "RUNTIME_PATCH_SANDBOX_BASE_ENABLED", True)
        if sandbox_enabled:
            p = _relative_base() / p
        else:
            p = Path(getattr(config, "PROJECT_ROOT", ".")) / p
    forbidden_dirs_set = set(_FORBIDDEN_DIRS)
    if any(part in forbidden_dirs_set for part in p.parts):
        raise ToolError(f"禁止访问目录: {raw_path}")
    if scope == "workspace":
        if not (p == root or root in p.parents):
            raise ToolError(f"路径超出工作区: {raw_path}")
        return p
    if _is_sys_blocked(p):
        raise ToolError(f"禁止访问系统核心路径: {raw_path}")
    for base in _read_roots():
        if not _under(_norm(p), _norm(base)):
            continue
        return p
    raise ToolError(f"路径超出可读范围（仅限工作区/桌面/本机盘符）: {raw_path}")


# ---------------------------------------------------------------------------
# P0-4 自我迭代闭环（2026-09-23）：路径不存在时返回"可自我纠错"的候选线索
# 背景（取证）：API 模式下模型不知道工程真实文件清单，曾连续几十次盲猜路径
#   （memory.md / p0.md / plan.md / facts.md …，app.log 2026-09-23 10:30:43-49
#   每条 2~3ms 全部 error，error.log 原文 raise ToolError("文件不存在: ...")），
#   最终放弃并索要信息 —— 表现为用户所说的"自我迭代时找不到文件/路径"。
#   原返回体只有 {"error": "文件不存在: X"}，模型拿不到任何纠错线索。
# ---------------------------------------------------------------------------
_NEAR_MISS_SKIP_DIRS = _FORBIDDEN_DIRS | {
    "output", "logs", "backup", "models", "data", "memory",
    "source_watch", "immune", "workspace_sandbox", "uploads",
}


def _peer_files(d: Path, limit: int = 10) -> list[str]:
    """列出目录内同级文件名（用于"你可能是想读这个"提示）。"""
    try:
        if not d.is_dir():
            return []
        names = sorted(p.name for p in d.iterdir()
                       if p.is_file() and not p.name.startswith("."))
    except OSError:
        return []
    return names[:limit]


def _near_miss_files(target: Path, limit: int = 5) -> list[str]:
    """在 PROJECT_ROOT 下按文件名相似度找近似候选（受限深度/节点数，防拖慢）。"""
    import difflib
    base = Path(getattr(config, "PROJECT_ROOT", "."))
    want = target.name.lower()
    want_stem = target.stem.lower()
    want_suffix = target.suffix.lower()
    scored: list[tuple[float, str]] = []
    visited = 0
    max_nodes = 40000
    max_depth = 4
    base_depth = len(Path(os.path.realpath(str(base))).parts)
    for dirpath, dirnames, filenames in os.walk(str(base)):
        visited += 1
        if visited > max_nodes:
            break
        d = Path(dirpath)
        depth_diff = len(d.parts) - base_depth
        if depth_diff >= max_depth:
            dirnames[:] = []
            continue
        dirnames[:] = [x for x in dirnames
                       if x not in _NEAR_MISS_SKIP_DIRS and not x.startswith(".")]
        for fn in filenames:
            low = fn.lower()
            if low == want:
                scored.append((1.0, str(d / fn)))
                continue
            suffix = Path(fn).suffix.lower() if want_suffix else None
            if suffix and suffix != want_suffix:
                continue
            ratio = difflib.SequenceMatcher(
                None, want_stem, Path(fn).stem.lower()).ratio()
            if ratio >= _NEAR_MISS_MIN_RATIO:
                scored.append((round(float(ratio), 3), str(d / fn)))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [p for _, p in scored[:max(1, int(limit))]]


_NEAR_MISS_MIN_RATIO = float(os.environ.get("V8_NEAR_MISS_MIN_RATIO", "0.7") or 0.7)


def _missing_hint(target: Path, raw_path: str, scope: str) -> str:
    """构造"文件不存在"时的纠错提示（候选路径 + 正确用法 + 禁止盲猜）。"""
    lines = [f"文件不存在: {target}", f"路径基准: PROJECT_ROOT={config.PROJECT_ROOT}（相对路径按此解析）"]
    peers = _peer_files(target.parent)
    if peers:
        lines.append(f"父目录 {target.parent} 下的实际文件（前 10）: " + ", ".join(peers))
    try:
        near = _near_miss_files(target, getattr(config, "FILE_READ_NEAR_MISS_LIMIT", 5))
    except Exception:  # noqa: BLE001 —— 候选扫描失败不影响主错误语义
        near = []
    if near:
        lines.append("工程内近似候选（请核实后使用其中一个）: " + " | ".join(near))
    if not peers and not near:
        # [NO-GUESS 2026-11-07] 连父目录和近似候选都没有，说明该文件名大概率是凭空捏造
        # （实测 RSI 连猜 find_chain_8248.py / 盘点现状_第1轮.md / entropy_status_report.md）。
        # 直接回传工程根真实一级条目，把"继续编名字"堵死。
        try:
            _root = Path(str(getattr(config, "PROJECT_ROOT", ".")))
            _items = sorted(
                (p for p in _root.glob("*") if p.exists()),
                key=lambda x: -(x.stat().st_mtime if x.exists() else 0),
            )[:12]
            if _items:
                lines.append("工程根真实条目（只能从这里或子目录中选，禁止自造名称）: "
                             + " | ".join(f"{p.name}{'/' if p.is_dir() else ''}" for p in _items))
        except Exception:  # noqa: BLE001 —— 列举失败不影响主错误语义
            pass
    lines.append("下一步（硬规则）: 本路径不存在，禁止再用同名或相近名调用 file_read；"
                 "必须先 search_files(keyword=...) 或 search_files(glob=...) 取得真实路径，"
                 "拿到结果后再 file_read。同一轮内对同一目录最多猜一次，第二次必须走检索。")
    if scope == "read" and not Path(raw_path).is_absolute():
        lines.append("提示: 相对路径以工程根为基准，例如 backend/tools/file_tools.py。")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# P2-2 / P2-4（2026-09-23，本文件为**非 A 类**可改）
#   P2-2 目录实景注入：任务起始把"目标目录里的真实清单"喂给模型，
#        把"凭猜测拼路径"换成"照清单用路径"（与 P0-4 的失败候选提示互补：
#        P0-4 管"失败后纠错"，P2-2 管"一开始就别猜"）。
#   P2-4 大文件分片读写 + 目录误传强校验：file_read 收到目录时立即明确报错并
#        列出可直接使用的文件路径；超过窗口的大文件按字节分片返回、可逐段续读。
# ---------------------------------------------------------------------------
def directory_snapshot(d: Path, limit: int | None = None) -> dict[str, Any]:
    """列出目录实景（子目录在前、文件在后，含大小/时间），供提示注入与错误提示复用。"""
    cap = int(limit if limit is not None
              else (getattr(config, "FILE_DIR_SNAPSHOT_LIMIT", 40) or 40))
    out: dict[str, Any] = {"path": str(d), "dirs": [], "files": [],
                           "truncated": False, "total": 0}
    try:
        entries = sorted(d.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    for p in entries:
        try:
            st = p.stat()
            size, mtime = int(st.st_size), int(st.st_mtime)
        except OSError:
            size, mtime = 0, 0
        item = {"name": p.name, "path": str(p), "size": size, "mtime": mtime}
        (out["dirs"] if p.is_dir() else out["files"]).append(item)
    out["total"] = len(out["dirs"]) + len(out["files"])
    if out["total"] > cap:  # 截断时优先保留文件（模型更常用）
        out["truncated"] = True
        keep_dirs = min(len(out["dirs"]), max(1, cap // 4))
        out["dirs"] = out["dirs"][:keep_dirs]
        out["files"] = out["files"][:max(0, cap - len(out["dirs"]))]
    return out


_PATH_TOKEN_RE = re.compile(
    r"[A-Za-z]:[\\/][^\s\"'，。；、（）()\[\]{}<>|]+"
    r"|[A-Za-z0-9_.\-]+(?:[\\/][A-Za-z0-9_.\-]+)+")


def _dir_candidates(text: str, limit: int = 2) -> list[Path]:
    """从请求文本中挑出**真实存在的目录**（做存在性校验，故不会注错对象）。"""
    s = str(text or "")
    if not s:
        return []
    out: list[Path] = []
    seen: set[str] = set()
    for tok in _PATH_TOKEN_RE.findall(s)[:12]:
        try:
            p = _resolve_path(tok, scope="read")
        except Exception:  # noqa: BLE001 —— 未通过安全校验的一律忽略
            continue
        if not p.is_dir():
            continue
        key = _norm(p)
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
        if len(out) >= max(1, int(limit)):
            break
    return out


def directory_context_block(text: str, max_dirs: int | None = None,
                            max_entries: int | None = None) -> str:
    """P2-2：把请求中出现的真实目录实景渲染成提示片段（无命中返回空串）。"""
    if not bool(getattr(config, "FILE_DIR_CONTEXT_INJECT_ENABLED", True)):
        return ""
    md = int(max_dirs if max_dirs is not None
             else (getattr(config, "FILE_DIR_CONTEXT_MAX_DIRS", 1) or 1))
    me = int(max_entries if max_entries is not None
             else (getattr(config, "FILE_DIR_CONTEXT_MAX_ENTRIES", 25) or 25))
    dirs = _dir_candidates(text, limit=md)
    if not dirs:
        return ""
    lines = ["", "【目标目录实景（运行时注入，只读清单）】"]
    for d in dirs:
        snap = directory_snapshot(d, limit=me)
        if snap.get("error"):
            lines.append(f"- 目录: {snap['path']}（列举失败: {snap['error']}）")
            continue
        lines.append(f"- 目录: {snap['path']}（共 {snap['total']} 项"
                     + (f"，仅列前 {me}" if snap.get("truncated") else "") + "）")
        if snap["dirs"]:
            lines.append("  子目录: " + "、".join(i["name"] for i in snap["dirs"]))
        if snap["files"]:
            lines.append("  文件: " + "、".join(i["name"] for i in snap["files"]))
    lines.append("使用约定: 清单内的文件直接用上面的完整路径调用 file_read/file_write；"
                 "清单里没有的名字不要凭猜测构造；需要按名字找文件时用 search_files。")
    return "\n".join(lines)


def _dir_hint(d: Path, raw_path: str) -> str:
    """P2-4：目录误传强校验提示（此前只会说"文件不存在"，模型会对目录反复重试）。"""
    snap = directory_snapshot(d)
    lines = [f"这是一个目录，不是文件: {d}（file_read 只能读文件，已拒绝按文件读取）",
             f"传入参数: {raw_path}"]
    if snap.get("error"):
        lines.append(f"目录列举失败: {snap['error']}")
    else:
        if snap["dirs"]:
            lines.append("子目录: " + "、".join(i["name"] for i in snap["dirs"]))
        if snap["files"]:
            lines.append("其中的文件（可直接用完整路径读）: "
                         + " | ".join(i["path"] for i in snap["files"][:10]))
        if snap["truncated"]:
            lines.append(f"（目录共 {snap['total']} 项，清单已截断）")
    lines.append("下一步: ①读其中某个文件 → file_read(path='上面列出的完整路径')；"
                 "②按名字找文件 → search_files(glob='*关键字*')；"
                 "③不要对目录重复调用 file_read。")
    return "\n".join(lines)


def _read_text_shard(fp: Path, start: int, chunk: int) -> tuple[str, str, int]:
    """按字节窗口读一段并解码，返回 (文本, 编码, 实际读取字节数)。"""
    try:
        with open(_win_long_path(fp), "rb") as fh:
            fh.seek(max(0, int(start)))
            raw = fh.read(max(1, int(chunk)))
    except OSError as exc:
        raise ToolError(f"分片读取失败({type(exc).__name__}): {exc}") from exc
    if not raw:
        return "", "utf-8", 0
    if _looks_binary(raw):
        raise ToolError(f"疑似二进制/非文本文件，已拒绝按文本读取: {fp}")
    for enc in ("utf-8-sig", "utf-8"):
        try:
            return raw.decode(enc), enc, len(raw)
        except UnicodeDecodeError:
            continue
    # 窗口末尾可能截断多字节字符：回退 1~3 字节再试（避免误判成其他编码）
    for cut in (1, 2, 3):
        try:
            return raw[:-cut].decode("utf-8"), "utf-8(尾字节截断已修正)", len(raw)
        except UnicodeDecodeError:
            continue
    for enc in ("gb18030", "utf-16"):
        try:
            return raw.decode(enc), enc, len(raw)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("latin-1"), "latin-1", len(raw)


def _shard_result(fp: Path, start_byte: int, chunk: int, size: int) -> dict[str, Any]:
    """P2-4：大文件分片返回（含续读锚点 next_byte_offset）。"""
    start = max(0, min(int(start_byte or 0), max(0, size)))
    if size > 0 and start >= size:
        raise ToolError(f"start_byte={start} 已到文件末尾（共 {size} 字节）: {fp}")
    text, encoding, used = _read_text_shard(fp, start, chunk)
    nxt = start + used
    more = nxt < size
    return {
        "path": str(fp),
        "sharded": True,
        "file_bytes": size,
        "byte_from": start,
        "byte_to": nxt,
        "encoding": encoding,
        "truncated": more,
        "next_byte_offset": nxt if more else -1,
        "note": (f"大文件分片读取：本次返回 {start}~{nxt} 字节"
                 + (f"；内容已截断，必须立即传 start_byte={nxt} 继续调用 file_read "
                    "直到 truncated=False，禁止凭当前分片作答或改用其他工具猜测内容"
                    if more else "（已到文件末尾）")),
        "content": text,
    }


def _append_text(fp: Path, content: str, raw_path: str) -> dict[str, Any]:
    """P2-4：追加写入（长内容分片落盘），带编码校验与尾部字节回读校验。"""
    try:
        data = str(content).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ToolError(f"内容含无法以 UTF-8 编码的字符（{exc}），已拒绝写入: {raw_path}") from exc
    try:
        fp.parent.mkdir(parents=True, exist_ok=True)
        before = fp.stat().st_size if fp.is_file() else 0
        with open(_win_long_path(fp), "ab") as fh:
            fh.write(data)
    except OSError as exc:
        raise ToolError(
            f"追加写入失败({type(exc).__name__}): {exc}；目标={_win_long_path(fp)}") from exc
    try:
        back = Path(_win_long_path(fp)).read_bytes()
    except OSError as exc:
        raise ToolError(f"追加后回读失败: {exc}") from exc
    if len(back) != before + len(data) or back[before:] != data:
        raise ToolError(
            f"追加校验不一致（写入前 {before} + 本次 {len(data)} 字节，实际 {len(back)} 字节）: {raw_path}")
    return {"path": str(fp), "bytes": len(data), "appended": True,
            "total_bytes": len(back), "append_mode": "append"}


# ----------------------------------------------------------------------
# [OPT_APPROVAL_GATE] 脚本完整性防护（2026-10-12）
# 落盘前检测明显语法截断（括号/引号未闭合、裸 try/def/if 等），避免生成
# “半截脚本”导致 code_exec 运行失败并误判为递归自繁殖/触发急停。
# ----------------------------------------------------------------------
_PAIR_MAP = {"(": ")", "[": "]", "{": "}"}
_OPEN_KW = ("try:", "def ", "class ", "if ", "elif ", "else:", "for ",
            "while ", "with ", "lambda ", "match ", "case ", "@", "async def ")


def _detect_truncation(content: str) -> dict[str, Any]:
    """扫描脚本类内容（.py/.sh/.ps1）的明显截断信号。

    返回 {"truncated": bool, "reasons": [..]}；非脚本类内容恒返回 truncated=False。
    """
    text = content or ""
    low_name = ""  # 调用方传入文件名后缀由外层判定，这里只做内容级检测
    if not text.strip():
        return {"truncated": False, "reasons": []}
    reasons: list[str] = []
    lines = text.splitlines()
    # 1) 括号/引号配对：忽略字符串内括号的简化计数（启发式，防明显截断）
    stack: list[str] = []
    in_str = None
    i = 0
    while i < len(text):
        ch = text[i]
        if in_str:
            if ch == "\\":
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in "\"'":
            in_str = ch
        elif ch in _PAIR_MAP:
            stack.append(_PAIR_MAP[ch])
        elif ch in _PAIR_MAP.values():
            if stack and stack[-1] == ch:
                stack.pop()
            else:
                stack.append("!" + ch)  # 不匹配的闭括号
        i += 1
    if in_str:
        reasons.append(f"字符串未闭合（残留 {in_str!r}）")
    unclosed = [k for k in stack if k not in ("!}", "!)", "!]")]
    if unclosed:
        reasons.append(f"括号未闭合: {' '.join(unclosed[:8])}")
    # 2) 尾行以控制结构冒号结尾（下一段应跟缩进体）
    last_line = lines[-1].rstrip()
    stripped = last_line.lstrip()
    if any(stripped.startswith(k) for k in _OPEN_KW) and stripped.endswith(":"):
        reasons.append(f"尾行疑似未闭合控制块: {stripped[:60]!r}")
    return {"truncated": bool(reasons), "reasons": reasons[:6]}


def _resolve_max_lines(max_lines: Any, total_lines: int) -> int:
    """[20260926-FIX] 解析单次读取行数上限（修复"默认只返回前 200 行"读不全大文件）。

    - 未显式传参（None / "" / <=0）：文件总行数不超过 FILE_READ_HARD_MAX_LINES 时
      一次读完整个文件；超过硬上限时按 FILE_READ_DEFAULT_MAX_LINES 分页返回，
      并给出 next_offset 强制续读锚点。
    - 显式传参：取调用方值，但仍受 FILE_READ_HARD_MAX_LINES 封顶。
    """
    hard = int(getattr(config, "FILE_READ_HARD_MAX_LINES", 20000) or 20000)
    default = int(getattr(config, "FILE_READ_DEFAULT_MAX_LINES", 2000) or 2000)
    try:
        want = int(max_lines) if max_lines not in (None, "") else 0
    except (TypeError, ValueError):
        want = 0
    if want <= 0:
        return total_lines if total_lines <= hard else max(1, min(default, hard))
    return max(1, min(want, hard))


class FileReadTool(BaseTool):
    """读取文本文件内容（默认一次读全文件）。"""

    name = "file_read"
    description = ("读取文本文件的内容，默认一次读完整个文件（不再默认只返回前 200 行）。"
                   "可读工作区、桌面与本机各盘符下的真实文件（系统核心路径除外）。"
                   "单次读取行数上限取 config.FILE_READ_HARD_MAX_LINES（默认 20000）；"
                   "文件超过该上限时按行分页返回（步长 config.FILE_READ_DEFAULT_MAX_LINES），"
                   "此时必须用返回的 next_offset 续读直至 truncated=False，禁止中途作答。"
                   "路径不存在时会返回近似候选与正确用法，"
                   "请按提示改用 search_files 核实，不要凭猜测反复重试。"
                   "传入目录会被明确拒绝并列出其中文件；超过 2MB 的大文件按字节分片返回，"
                   "用返回的 next_byte_offset 续读（1GB 级文件也可分段读完）。")
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "文件路径（相对路径以工程根为基准，如 'backend/tools/file_tools.py'；也可传绝对路径，如 '<DESKTOP>/notes.md'）。允许带引号、空格、中文与 %ENV% 变量"},
            "max_lines": {"type": "integer", "description": "最多读取行数；不传＝默认读全文件（受 config.FILE_READ_HARD_MAX_LINES 约束，超出时按 config.FILE_READ_DEFAULT_MAX_LINES 分页，必须用 next_offset 续读）"},
            "offset": {"type": "integer", "description": "起始行号（0 基），默认 0；长文件续读时用上一次返回的 next_offset"},
            "start_byte": {"type": "integer", "description": "P2-4 大文件分片续读的字节起点，默认 0；用上一次返回的 next_byte_offset 继续"},
            "max_bytes": {"type": "integer", "description": "P2-4 单次读取的最大字节数，默认取 config.FILE_READ_CHUNK_BYTES（2MB）"},
        },
        "required": ["path"],
    }

    def run(self, path: str = "", max_lines: int | None = None, offset: int = 0,
            start_byte: int = 0, max_bytes: int | None = None) -> Any:
        if not path:
            raise ToolError("缺少 path 参数")
        # [OPT-20261101-B1] 模板占位符校验：LLM 把 {{step1.files[0].path}} /
        # <path> / 变量名 等占位串当真实路径传（tail60 2 条 file_read 失败之一），
        # 直接在入参层拦截并给出明确指引，避免按假路径反复搜索。
        if bool(getattr(config, "V8_FILE_TOOL_TEMPLATE_ARG_GUARD", True)):
            _p = str(path)
            if re.search(r"\{\{.*?\}\}|<[a-zA-Z_][\w.]*>|\$[A-Za-z_]\w*|step\d+\.(?:files|outputs)", _p)\
                    and not _p.endswith((".txt", ".md", ".py", ".json", ".csv", ".xml", ".log", ".html")):
                raise ToolError(
                    f"路径含模板/变量占位符: {_p}。请把占位符替换为上一工具输出中的真实文件路径"
                    "（如 D:\\xxx\\result.csv），不要原样回传模板变量。"
                )
        fp = _resolve_path(path, scope="read")
        # Exfil Guard - 核心路径读取限制（防止源码泄露到聊天页输出）
        # 命中 config.EXFIL_CORE_PATHS 的 V8 核心源码/配置，禁止经 file_read
        # 读入聊天页（防止套取系统架构/内部实现逻辑）。开关关闭即完全回退。
        if bool(getattr(config, "EXFIL_SENSITIVE_READ_ENABLED", True)):
            resolved_path = _norm(fp)
            _proj_norm = _norm(Path(getattr(config, "PROJECT_ROOT", ".")))
            for _cp in (getattr(config, "EXFIL_CORE_PATHS", None) or []):
                _cp_path = _norm(Path(_proj_norm) / str(_cp))
                if resolved_path == _cp_path:
                    raise ToolError(
                        f"🚨 安全拦截: {path} 属于 V8 核心路径，禁止读取到聊天页输出。"
                        "该文件包含系统架构、加密密钥或内部实现逻辑，泄露可能危及系统安全。"
                        "如需查看该文件内容，请使用 IDE 或编辑器本地打开。"
                    )
        # P2-4：目录误传强校验（此前只报"文件不存在"，模型会对目录反复重试）
        if fp.is_dir():
            raise ToolError(_dir_hint(fp, path))
        if not fp.is_file():
            # P0-4：命中显式错误状态，并把"近似候选 + 正确用法"回传，
            # 避免 API 模式连续盲猜路径（app.log 2026-09-23 10:30:43-49）
            raise ToolError(_missing_hint(fp, path, scope="read"))
        # P2-4：超过窗口的大文件走分片续读（基线是 8MB 以上直接失败，无分片能力）
        chunk = int(max_bytes or getattr(config, "FILE_READ_CHUNK_BYTES", 2097152) or 2097152)
        try:
            size = fp.stat().st_size
        except OSError:
            size = 0
        if size > chunk:
            return _shard_result(fp, int(start_byte or 0), chunk, size)
        # P1-1：多编码依次解码，不再 errors='replace' 静默乱码
        text, encoding = _read_text_flexible(fp)
        lines = text.splitlines()
        try:
            start = max(0, int(offset or 0))
        except (TypeError, ValueError):
            start = 0
        if start >= len(lines) and lines:
            start = 0
        _max_rows = _resolve_max_lines(max_lines, len(lines))
        shown = lines[start:start + _max_rows]
        _end = start + len(shown)
        _truncated = _end < len(lines)
        _notice = (
            f"⚠️ 本次只返回第 {start + 1}~{_end} 行（共 {len(lines)} 行），内容已被截断："
            f"必须立即以 offset={_end}（next_offset={_end}）再次调用 file_read 继续读取，"
            "直到返回的 truncated=False 为止；禁止凭当前片段下结论、禁止中途作答、"
            "禁止改用其他工具或凭猜测补全未读内容。"
        ) if _truncated else ""
        return {
            "path": str(fp),
            "max_lines_applied": _max_rows,
            "truncation_notice": _notice,
            "lines": len(lines),
            "encoding": encoding,
            "offset": start,
            "truncated": _truncated,
            "next_offset": _end if _truncated else -1,
            "content": "\n".join(shown),
        }


# ---------------------------------------------------------------------------
# 原子写入与 hash 校验（2026-10-18，V8 文件写入可靠性）
# 解决“声称写入成功但文件不存在/半截文件”：临时文件 + fsync + os.replace，
# 任一环节失败清理临时文件、目标文件保持原状；替换后再回读核验 sha256。
# ---------------------------------------------------------------------------
def _hash_bytes(data: bytes) -> str:
    """计算字节流 sha256（写入前期望值 / 写入后核验值共用）。"""
    import hashlib
    return hashlib.sha256(data).hexdigest()


def _atomic_write_bytes(fp: Path, data: bytes) -> None:
    """原子覆盖写入：同目录临时文件 -> fsync 落盘 -> os.replace 替换。

    - 临时文件与目标同目录（同卷），保证 os.replace 在 Windows 上是原子替换；
    - 替换前任何异常：删除临时文件并抛出，目标文件保持原状（不产生半截文件）；
    - 替换成功后目标要么是旧完整文件、要么是新完整文件，不存在中间态。
    """
    import uuid as _uuid
    tmp = fp.with_name(f".{fp.name}.tmp-{os.getpid()}-{_uuid.uuid4().hex[:8]}")
    try:
        with open(_win_long_path(tmp), "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(_win_long_path(tmp), _win_long_path(fp))
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        # 兜底：异常路径上若临时文件仍残留（如 os.replace 后校验前失败），一并清理
        try:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
        except OSError:
            pass


class FileWriteTool(BaseTool):
    """写入文本文件（自动创建父目录）。"""

    name = "file_write"
    description = ("向工作区内文件写入文本内容（覆盖写入，自动创建父目录）。覆盖已有文件前"
                   "会自动备份到 temp/self_edit_backup/，返回 backup 字段可据此回滚。")
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "文件相对路径（以工程根为基准），如 'backend/tools/xxx.py'"},
            "content": {"type": "string", "description": "要写入的文本内容"},
            "append": {"type": "boolean", "description": "P2-4：true 时以追加方式写入（长内容分片落盘用，不做覆盖备份），默认 false 覆盖写入"},
        },
        "required": ["path", "content"],
    }

    def run(self, path: str = "", content: str = "", append: bool = False) -> Any:
        if not path:
            raise ToolError("缺少 path 参数")
        # 防幻觉：拒绝空内容，避免生成空文件后被误报为成功
        if not content or not str(content).strip():
            raise ToolError(f"写入内容为空，已拒绝生成空文件: {path}")
        fp = _resolve_path(path)
        existed = fp.is_file()
        # P2-4：追加写入（长内容分片落盘）；追加不覆盖，故不产生覆盖备份
        if append:
            return _append_text(fp, content, path)
        # P0-4：覆盖已有文件前自动备份，使自我迭代的源码改动可回滚
        backup_path = ""
        if existed and bool(getattr(config, "FILE_WRITE_AUTO_BACKUP_ENABLED", False)):
            try:
                import time as _time
                _bdir = Path(getattr(config, "PROJECT_ROOT", ".")) / str(
                    getattr(config, "FILE_WRITE_AUTO_BACKUP_DIR", "temp/self_edit_backup"))
                _bdir.mkdir(parents=True, exist_ok=True)
                _stamp = _time.strftime("%Y%m%d_%H%M%S")
                _flat = str(fp).replace(":", "").replace("\\", "__").replace("/", "__")
                _bp = _bdir / f"{_stamp}__{_flat}"
                _bp.write_bytes(fp.read_bytes())
                backup_path = str(_bp)
            except OSError:
                backup_path = ""
        # 新建文件但工程内已有近似同名文件 → 提示可能写错位置（防重复造文件）
        near_existing: list[str] = []
        if not existed:
            try:
                near_existing = _near_miss_files(fp, 3)
            except Exception:  # noqa: BLE001 —— 候选扫描失败不影响写入
                near_existing = []
        # P1-1 + V8-原子写：显式编码 + 长路径前缀 + 原子替换 + hash 校验
        try:
            data = str(content).encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ToolError(f"内容含无法以 UTF-8 编码的字符（{exc}），已拒绝写入: {path}") from exc
        size = len(data)
        expect_sha = _hash_bytes(data)
        try:
            fp.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_bytes(fp, data)
        except OSError as exc:
            raise ToolError(
                f"写入失败({type(exc).__name__}): {exc}；目标={_win_long_path(fp)}，"
                "临时文件已清理、原文件未受影响。"
                "若提示路径过长/权限不足/文件被占用，请改写到工程根内更短路径或释放占用后重试") from exc
        # 替换成功后立即核验：文件必须存在 + 字节数一致 + sha256 一致
        try:
            back = Path(_win_long_path(fp)).read_bytes()
        except OSError as exc:
            raise ToolError(f"写入后回读失败: {exc}") from exc
        back_sha = _hash_bytes(back)
        if size <= 0 or len(back) != size or back_sha != expect_sha:
            try:
                if backup_path and Path(backup_path).is_file():
                    Path(_win_long_path(fp)).write_bytes(Path(backup_path).read_bytes())
                else:
                    fp.unlink(missing_ok=True)
            except OSError:
                pass
            raise ToolError(
                f"写入校验不一致（期望 {size} 字节 sha256={expect_sha[:12]}…，"
                f"实际 {len(back)} 字节 sha256={back_sha[:12]}…），已回滚: {path}")
        out: dict[str, Any] = {"path": str(fp), "bytes": size, "overwrote": existed}
        # hash 为原子替换后的核验基准，直接作为审计字段交付
        out["sha256"] = expect_sha
        # [OPT_APPROVAL_GATE] 脚本完整性防护（2026-10-12）：.py/.sh/.ps1 落盘后检测
        # 明显语法截断（括号未闭合/字符串未闭合/尾行裸控制块），命中即告警；
        # 同时给 code_exec 失败侧明确指引：提示用户检查脚本是否半截、先闭合再运行。
        if fp.suffix.lower() in (".py", ".sh", ".ps1", ".bat", ".cmd"):
            try:
                _tr = _detect_truncation(str(content))
                if _tr.get("truncated"):
                    out["truncation_warning"] = (
                        "脚本完整性检测：内容疑似语法截断（" + "; ".join(_tr["reasons"]) +
                        "）。若运行失败请先检查脚本是否未写完/未闭合，补充完整后再执行；"
                        "高频写脚本+运行且截断的循环会被行为级急停判定为异常。")
            except Exception:  # noqa: BLE001 —— 检测失败不影响写入
                pass
        if backup_path:
            out["backup"] = backup_path
            out["rollback_hint"] = f"如需回滚: 用 file_write 将 backup 内容写回 {fp}"
        if near_existing:
            out["near_existing_warning"] = (
                "工程内已存在近似同名文件，请确认是否写错位置: " + " | ".join(near_existing))
        return out


# FIX2-2：runtime_patch 惰性挂载（本工程未在启动链调用 install_all，故在工具层最早导入点补挂；
# 幂等 + 异常静默，回滚：config.RUNTIME_PATCH_ENABLED=False）
def _ensure_runtime_patch():
    try:
        from backend import runtime_patch as _rp
        import backend.config as _cfg
        if bool(getattr(_cfg, "RUNTIME_PATCH_ENABLED", True)):
            _rp.install_all()
            import logging as _lg
            _lg.getLogger("ire_agi.tools").info("runtime_patch 挂载完成(source=file_tools): %s", _rp.status())
    except Exception as _e:  # noqa: BLE001
        try:
            import logging as _lg
            _lg.getLogger("ire_agi.tools").warning("runtime_patch 挂载失败: %s", _e)
        except Exception:
            pass


_ensure_runtime_patch()
