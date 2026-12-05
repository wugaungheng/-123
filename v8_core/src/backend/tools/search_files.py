"""通用文件搜索工具（具身闭环文件搜索）。

与 IRE-AGI 理论框架联动：
- 感知：把每次命中的文件数值特征（路径层级/文件名长度/大小档/扩展名/命中数）
  构造成"感知信号序列"，视为对规律空间的局部检索采样；
- 熵计算：调用具身智能熵插件 embodied_entropy 计算本次搜索的信息增益熵
  （entropy_bits / window_avg_bits），随结果返回并写入工具日志；
- 防幻觉：零命中返回显式 found=false，绝不产生可被误读为"存在"的空结果，
  模型侧输出路径前必须以真实命中为准（配套认知提示词）。

安全约束：
- 默认搜索范围：项目根目录 PROJECT_ROOT 与用户桌面 DESKTOP_ROOT；
- 明确禁止搜索系统核心路径（C:\\Windows、C:\\Program Files 等）；
- 自动跳过隐藏目录、node_modules/.git/venv/__pycache__ 等噪声目录；
- root 参数只允许指向允许根或其子目录，禁止路径逃逸。
"""

from __future__ import annotations

import math
import os
import time
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

from .. import config
from .registry import BaseTool, ToolError
__all__ = ["SearchFilesTool"]

# 允许的搜索根：项目根目录与用户桌面
# P2FIX_20261006（P2 项1）：原为硬编码 Windows 桌面绝对路径（Linux/WSL 侧非
# 绝对路径 -> 落进程 CWD，"桌面读/搜索允许根"失效）。改为统一取 config.DESKTOP_ROOT
# （平台自适应推导，见 backend/config.py 内 P2FIX_20261006 注释与回滚说明），
# 取值口径、类型（Path）与使用点全部不变。
DESKTOP_ROOT = Path(getattr(config, "DESKTOP_ROOT", "") or (Path.home() / "Desktop"))

# 系统核心路径：任何情况下禁止进入
_SYSTEM_BLOCK_ROOTS = (
    r"C:\Windows",
    r"C:\Program Files",
    r"C:\Program Files (x86)",
    r"C:\ProgramData",
    r"C:\Users\Default",
    r"C:\$Recycle.Bin",
    r"C:\System Volume Information",
    r"C:\Recovery",
)

# 递归搜索时需要跳过的噪声/依赖目录
_SKIP_DIR_NAMES = {
    "node_modules", ".git", ".svn", ".hg", "venv", ".venv", "env", ".env",
    "__pycache__", ".idea", ".vscode", ".mypy_cache", ".pytest_cache",
    "site-packages", "dist", "build", ".gradle", "target", ".next", ".cache",
    "backup_20260907", "workspace_sandbox",
}
# 纯文件名/glob 搜索仍跳过的隐藏前缀
_SKIP_HIDDEN_PREFIX = "."

# 代码/实现类扩展名（keyword 少命中时自动内容兜底，帮助"找工具实现源码"类任务）
import re as _re

# [P0FIX 20261019-2] 定义查找前缀剥离：模型以 'def wgh_organize' /
# 'class WGHOrganizeTool' / 'import os' 形式搜索"找定义"时，源码里往往
# 只有 class 定义与 name 属性、并无该字面量。剥离定义前缀，保留核心
# 标识符用于内容匹配（文件名/路径匹配仍用原始 query）。
_DEF_PREFIX_RE = _re.compile(
    r"^(?:async\s+|nonlocal\s+|global\s+)?(?:def|class|import|from|function)\s+"
    r"([A-Za-z_][A-Za-z0-9_]*)"
)


def _strip_def_prefix(kw_lower: str) -> str:
    """若 keyword 以 def/class/import/from 等定义前缀开头，返回核心标识符（小写）；
    否则原样返回。用于 keyword-only 内容兜底的匹配词。"""
    if not kw_lower:
        return kw_lower
    m = _DEF_PREFIX_RE.match(kw_lower.strip())
    if m:
        return m.group(1).lower()
    # 'from x import y' 取导入的最后一个标识符（如 'from backend.core import entropy'）
    fi = _re.search(r"import\s+([A-Za-z_][A-Za-z0-9_]*)", kw_lower)
    if fi:
        return fi.group(1).lower()
    return kw_lower
_CODE_EXTS = {
    ".py", ".js", ".ts", ".jsx", ".tsx", ".java", ".cpp", ".cc", ".cxx",
    ".c", ".h", ".hpp", ".go", ".rs", ".rb", ".php", ".cs", ".kt", ".kts",
    ".swift", ".lua", ".sh", ".ps1", ".bat", ".sql", ".vue", ".svelte",
}
# 内容搜索的文本类扩展名（避免读二进制大文件）
_TEXT_EXTS = {
    ".py", ".md", ".json", ".yaml", ".yml", ".toml", ".ini", ".txt", ".csv",
    ".log", ".sh", ".ps1", ".bat", ".cfg", ".conf", ".html", ".htm", ".css",
    ".js", ".ts", ".jsx", ".tsx", ".xml", ".rst", ".tex", ".sql", ".env",
    ".properties", ".gitignore", ".gitkeep",
}
# 内容搜索的单文件大小上限（字节）
_CONTENT_MAX_BYTES = 2 * 1024 * 1024


def _norm(p: str | Path) -> str:
    """规范化路径为小写绝对路径（Windows 比较用）。"""
    return os.path.normcase(os.path.realpath(str(p)))


def _available_drives() -> list[Path]:
    """枚举本机可用盘符根（固定盘/可移动盘），枚举失败时回退 C:\\。"""
    drives: list[Path] = []
    try:
        import ctypes
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if bitmask & (1 << i):
                letter = chr(ord("A") + i)
                try:
                    dtype = ctypes.windll.kernel32.GetDriveTypeW(f"{letter}:\\")
                except Exception:  # noqa: BLE001
                    dtype = 3
                if dtype in (2, 3, 4):  # 可移动 / 固定 / 网络
                    drives.append(Path(f"{letter}:\\"))
    except Exception:  # noqa: BLE001
        drives = []
    return drives or [Path("C:\\")]


def _allowed_roots() -> list[Path]:
    """允许的搜索根清单：配置扩展根（可选）+ 项目根 + 桌面。

    config.SEARCH_ROOTS 可配置为盘符根（如 ["C:\\", "D:\\"]）或具体目录，
    未配置时保持旧的「项目根 + 桌面」行为。
    """
    roots: list[Path] = []
    extra = getattr(config, "SEARCH_ROOTS", None)
    if extra:
        for p in extra:
            try:
                roots.append(Path(str(p)).expanduser())
            except (TypeError, ValueError):
                continue
    roots.extend([config.PROJECT_ROOT, DESKTOP_ROOT])
    return roots


def _under(child_norm: str, base_norm: str) -> bool:
    """规范化路径的从属判断（兼容盘符根带尾部分隔符 'd:\\' 的情况）。"""
    c = child_norm.rstrip("\\/")
    b = base_norm.rstrip("\\/")
    return c == b or c.startswith(b + os.sep)


def _allowed_root(root: Path) -> bool:
    """校验搜索根是否属于允许范围（项目根/桌面/配置扩展根或其子目录）。"""
    return any(_under(_norm(root), _norm(base)) for base in _allowed_roots())


# 任意盘符下都禁止进入的回收站/系统卷目录（按路径段匹配）
_BLOCK_DIR_NAMES = {"$recycle.bin", "system volume information"}


def _is_system_blocked(root: Path) -> bool:
    if any(_under(_norm(root), _norm(blocked)) for blocked in _SYSTEM_BLOCK_ROOTS):
        return True
    return any(str(part).lower() in _BLOCK_DIR_NAMES for part in Path(root).parts)


def _skip_dir(name: str) -> bool:
    """目录是否需要跳过（隐藏/噪声/系统目录名）。"""
    if name in _SKIP_DIR_NAMES:
        return True
    if name.startswith(_SKIP_HIDDEN_PREFIX):
        return True
    return False


def _fmt_time(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _bucket_size(size: int) -> int:
    """文件大小离散档位 0..9（按字节数量级分桶）。"""
    if size <= 0:
        return 0
    return min(9, int(math.log2(max(1, size)) // 4))


class SearchFilesTool(BaseTool):
    """通用文件搜索：按文件名/glob/内容关键词在项目根与桌面递归查找。"""

    name = "search_files"
    description = (
        "通用文件搜索：按文件名关键词 / glob 模式 / 内容关键词在允许的搜索根下"
        "递归搜索文件，自动跳过系统目录与依赖目录（node_modules/.git/venv 等）。"
        "返回每个命中文件的绝对路径、大小、修改时间与命中说明，并返回本次搜索的"
        "具身熵信息增益（entropy_bits）。当用户询问'某个文件的地址/脚本位置'时，"
        "必须先调用本工具搜索真实文件；输出路径前必须核对返回的 matches 中确实存在"
        "该路径，禁止编造任何文件路径。root 用法：默认=项目根+桌面；"
        "root='*'（或 all/全盘）=枚举本机盘符做全盘搜索；也可指定具体绝对路径"
        "（如 'C:\\\\IRE-AGI'、'temp'、'backend/tools'）。大范围搜索受 budget_sec"
        "（默认 20 秒）时间熔断保护，返回体中的 truncated=true 表示结果可能不完整；"
        "depth 默认 0 表示不限制递归深度。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "keyword": {
                "type": "string",
                "description": "文件名/路径关键词（子串匹配，如 'desktop_test'、'gui_diag'）",
            },
            "glob": {
                "type": "string",
                "description": "glob 模式（如 '*.py'、'*report*.xlsx'）；与 keyword 同时给出时取并集",
            },
            "content": {
                "type": "string",
                "description": "内容关键词（仅扫描文本类文件：.py/.md/.json/.txt 等，单文件<=2MB）；可选",
            },
            "root": {
                "type": "string",
                "description": "搜索根目录（相对路径以 PROJECT_ROOT 为基准；绝对路径可为项目根/桌面，或配置放开的本机盘符根及其子目录）。默认不传=项目根+桌面；传 '*' 或 all 表示全盘搜索本机所有盘符",
            },
            "depth": {
                "type": "integer",
                "description": "递归深度上限（0=不限制），默认 0",
            },
            "limit": {
                "type": "integer",
                "description": "最多返回命中数，默认 30",
            },
        },
        "required": [],
    }

    def _walk(self, root: Path, max_depth: int):
        """迭代遍历目录（自动跳过系统/噪声目录）。"""
        root = Path(root)
        stack: list[tuple[Path, int]] = [(root, 0)]
        while stack:
            cur, depth = stack.pop()
            try:
                with os.scandir(cur) as it:
                    dirs: list[str] = []
                    for entry in it:
                        try:
                            name = entry.name
                            full = Path(entry.path)
                            if entry.is_symlink():
                                continue
                            if entry.is_dir():
                                if _skip_dir(name):
                                    continue
                                dirs.append(name)
                            else:
                                yield full, name, depth, entry.stat()
                        except OSError:
                            continue
                    if max_depth <= 0 or depth < max_depth:
                        for d in dirs:
                            stack.append((cur / d, depth + 1))
            except OSError:
                continue

    def _score_reason(self, path: str, keyword: str, glob: str, content: str) -> str:
        """构造命中说明。"""
        reasons: list[str] = []
        base = os.path.basename(path).lower()
        if keyword and keyword.lower() in base:
            reasons.append(f"文件名含 '{keyword}'")
        if glob and fnmatch(os.path.basename(path), glob):
            reasons.append(f"匹配 glob '{glob}'")
        if keyword and keyword.lower() in path.lower():
            reasons.append(f"路径含 '{keyword}'")
        if content:
            reasons.append(f"内容含 '{content}'")
        return "; ".join(reasons) or "命中"

    def _search(
        self,
        roots: list[Path],
        keyword: str,
        glob: str,
        content: str,
        depth: int,
        limit: int,
        deadline: float | None = None,
    ) -> list[dict[str, Any]]:
        """在给定根目录下执行搜索，返回命中元数据。

        deadline 为绝对时间戳；超出即停止遍历并置 self._truncated=True（时间熔断，
        保证全盘/大范围搜索不会把响应拖死）。
        """
        matches: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        kw_l = keyword.lower() if keyword else ""
        gp = glob.lower() if glob else ""
        cp = content.lower() if content else ""
        # keyword-only 兜底：仅按文件名/路径搜且未指定 content 时，若命中集合里
        # 没有任何代码/实现类文件（模型常见诉求是"找某工具的源代码实现"，而源码
        # 文件名往往不含该关键词），则在遍历后自动追加一次内容匹配，把含该关键词
        # 的源码/文本文件也带出来，避免"搜不到实现"误判。
        kw_only_backfill = bool(kw_l) and not gp and not cp
        # [P0FIX 20261019-2] 定义查找前缀剥离：模型常以 'def wgh_organize' /
        # 'class WGHOrganizeTool' 形式搜"找定义"，但源码是 class/name 属性写法，
        # 字面量里没有 'def wgh_organize'。剥离前缀后保留核心标识符用于内容匹配，
        # 文件名/路径匹配仍用原 query 不变（避免过度泛化）。
        kw_core = _strip_def_prefix(kw_l)
        _content_backfill: list[dict[str, Any]] = []
        _code_backfill_count = 0
        tick = 0

        for root in roots:
            if _is_system_blocked(root) or not _allowed_root(root):
                continue
            if not root.is_dir():
                continue
            for path, name, d, st in self._walk(root, depth):
                tick += 1
                if deadline is not None and (tick & 0x7F) == 0 and time.time() > deadline:
                    self._truncated = True
                    return matches
                if len(matches) >= limit:
                    return matches
                key = _norm(path)
                if key in seen_paths:  # 项目根与桌面可能指向同一物理文件（项目在桌面下）
                    continue
                hit = False
                reason = ""
                if kw_l:
                    if kw_l in name.lower() or kw_l in str(path).lower():
                        hit, reason = True, f"文件名/路径含 '{keyword}'"
                if not hit and gp:
                    if fnmatch(name, glob) or fnmatch(name, gp):
                        hit, reason = True, f"匹配 glob '{glob}'"
                if not hit and cp:
                    if os.path.splitext(name)[1].lower() in _TEXT_EXTS:
                        try:
                            if st.st_size > _CONTENT_MAX_BYTES:
                                continue
                            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                                if cp in fh.read().lower():
                                    hit, reason = True, f"内容含 '{content}'"
                        except OSError:
                            continue
                # keyword-only 内容兜底：未被文件名/路径命中且属文本类时顺带记录
                # 含该关键词的候选（仅在最终无代码命中时合并，见循环后逻辑）。
                # 匹配用剥离前缀后的核心词 kw_core（见 P0FIX 20261019-2）。
                # 收集策略：代码/实现类文件优先（找实现源码场景），文本类候选
                # 仅在已收集到 >=8 个代码候选后才开始收，防止 output 报告/日志
                # 把实现源码挤出 20 条上限（P0FIX 20261019-2 补充）。
                if (not hit and kw_only_backfill and len(_content_backfill) < 20
                        and os.path.splitext(name)[1].lower() in _TEXT_EXTS):
                    is_code = os.path.splitext(name)[1].lower() in _CODE_EXTS
                    if is_code or _code_backfill_count >= 8:
                        try:
                            if st.st_size <= _CONTENT_MAX_BYTES:
                                with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                                    if kw_core in fh.read().lower():
                                        _content_backfill.append({
                                            "path": str(Path(path)),
                                            "size": int(st.st_size),
                                            "mtime": _fmt_time(st.st_mtime),
                                            "depth": int(d),
                                            "hit_reason": f"内容含 '{kw_core}'（keyword 自动内容兜底）",
                                        })
                                        if is_code:
                                            _code_backfill_count += 1
                        except OSError:
                            continue
                if hit:
                    seen_paths.add(key)
                    matches.append({
                        "path": str(Path(path)),
                        "size": int(st.st_size),
                        "mtime": _fmt_time(st.st_mtime),
                        "depth": int(d),
                        "hit_reason": reason,
                    })
        # keyword-only 内容兜底合并：只要存在含核心关键词的候选即合并（去重且
        # 不超 limit）。不设"已命中代码就跳过"条件——无关测试/文档文件可能提前
        # 命中导致真正的实现源码被整体跳过（P0FIX 20261019-2 补充）。
        if kw_only_backfill and _content_backfill:
            for cb in _content_backfill:
                if len(matches) >= limit:
                    break
                ck = _norm(cb["path"])
                if ck in seen_paths:
                    continue
                seen_paths.add(ck)
                matches.append(cb)
        return matches

    def _build_signal(self, matches: list[dict[str, Any]], scanned_dirs: int) -> list[int]:
        """把命中集合数值化为感知信号序列（离散档位 0..9）。

        每一命中文件提供 4 个信号：路径层级 / 文件名长度档 / 大小档 / 扩展名哈希档；
        额外追加 1 个目录采样量档，构成可供具身熵插件消费的序列。
        """
        signal: list[int] = []
        for m in matches:
            name = os.path.basename(m["path"])
            ext = os.path.splitext(name)[1].lower()
            ext_bucket = sum(ord(c) for c in ext[-3:]) % 10
            signal.extend([
                min(9, int(m["depth"])),
                min(9, len(name) // 5),
                _bucket_size(int(m["size"])),
                ext_bucket,
            ])
        signal.append(min(9, scanned_dirs // 10))
        return signal[:200]

    _truncated = False

    def run(self, keyword: str = "", glob: str = "", content: str = "",
            root: str = "", depth: int = 0, limit: int = 30,
            budget_sec: float = 20.0, query: str = "") -> Any:
        # 参数兜底：模型惯用 query 表达搜索意图（带 * ? 视为通配），
        # registry 别名层已归一，这里再兜一层，避免任何路径下直接报缺参数。
        if not any([keyword, glob, content]) and query:
            if any(ch in query for ch in "*?["):
                glob = query
            else:
                keyword = query
        if not any([keyword, glob, content]):
            raise ToolError("缺少搜索条件：keyword / glob / content 至少提供一个")

        self._truncated = False
        # 确定搜索根（root="*" / "all" = 全盘枚举；否则按允许根校验）
        _root_s = str(root or "").strip()
        if _root_s in ("*", "all", "全盘", "所有盘", "all_drives"):
            roots = [d for d in _available_drives() if not _is_system_blocked(d)]
            if not roots:
                raise ToolError("未枚举到任何可用盘符，无法执行全盘搜索")
        elif root:
            rp = Path(root)
            if not rp.is_absolute():
                rp = config.PROJECT_ROOT / rp
            rp = Path(os.path.realpath(rp))
            if not _allowed_root(rp):
                raise ToolError(
                    f"搜索根不在允许范围（仅限项目根/桌面/配置扩展根及其子目录）: {root}")
            if _is_system_blocked(rp):
                raise ToolError(f"禁止搜索系统核心路径: {root}")
            roots = [rp]
        else:
            roots = [config.PROJECT_ROOT, DESKTOP_ROOT]

        limit = max(1, min(int(limit or 30), 200))
        depth = int(depth or 0)
        try:
            budget = max(3.0, min(float(budget_sec or 20.0), 120.0))
        except (TypeError, ValueError):
            budget = 20.0
        deadline = time.time() + budget
        scanned_dirs = 0
        for r in roots:
            if r.is_dir():
                scanned_dirs += sum(
                    1 for _ in os.scandir(r) if _.is_dir() and not _skip_dir(_.name))

        matches = self._search(roots, keyword, glob, content, depth, limit, deadline)
        found = bool(matches)
        count = len(matches)

        # ---- 具身熵联动：命中集合 -> 感知信号序列 -> 信息增益熵 ----
        signal = self._build_signal(matches, scanned_dirs)
        entropy: dict[str, Any] = {"entropy_bits": 0.0, "window_avg_bits": 0.0}
        entropy_note = ""
        try:
            from .embodied_entropy import EmbodiedEntropyTool
            ent = EmbodiedEntropyTool().run(values=signal, window=10, mode="discrete")
            if isinstance(ent, dict):
                entropy = ent
            entropy_note = (
                f"本次搜索在规律空间中坍缩出 {count} 条候选落点；"
                f"感知信息增益熵 {entropy.get('entropy_bits', 0.0)} bits"
                f"（窗口均值 {entropy.get('window_avg_bits', 0.0)} bits），"
                "熵越高表示候选分布越分散、越需二次核验。"
            )
        except Exception as exc:  # noqa: BLE001  熵计算失败不阻塞搜索主结果
            entropy_note = f"具身熵计算失败（不影响搜索结果）: {exc}"

        # 精简字段：命中说明保留，避免超长
        brief = matches[:limit]

        result = {
            "found": found,
            "count": count,
            "matches": brief,
            "searched_roots": [str(r) for r in roots if r.is_dir()],
            "truncated": bool(self._truncated),
            "entropy_bits": entropy.get("entropy_bits", 0.0),
            "window_avg_bits": entropy.get("window_avg_bits", 0.0),
            "note": (
                (entropy_note if found else
                 "未找到任何匹配文件（found=false）：不要编造或猜测路径；"
                 "如需扩大范围请调整关键词/root 后重试。")
                + ("（注意：本次搜索达到时间预算已提前熔断，结果可能不完整，"
                   "truncated=true；可加大 budget_sec 或用更精确的关键词/root 重搜）"
                   if self._truncated else "")
            ),
        }

        # ---- 日志回流：搜索摘要写入 logs/search_files.log ----
        try:
            log_dir = config.PROJECT_ROOT / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            with open(log_dir / "search_files.log", "a", encoding="utf-8") as lf:
                lf.write(
                    f"[{_fmt_time(time.time())}] keyword={keyword!r} glob={glob!r} "
                    f"content={content!r} root={root!r} depth={depth} "
                    f"found={found} count={count} "
                    f"entropy_bits={result['entropy_bits']} "
                    f"window_avg_bits={result['window_avg_bits']}\n")
        except Exception:  # noqa: BLE001  日志失败不影响工具结果
            pass

        return result
