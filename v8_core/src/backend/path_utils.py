"""统一路径规范化工具（Windows 优先）。

背景：V8 日志出现 "C:Users<USER>Desktop<V8_DIR>Final_Test_Summary_Report.txt"
（缺反斜杠）导致 os.path.exists=False。根因有两类：
  A. 模型/Agent 生成的路径参数丢失反斜杠（drive-relative 形态 C:xxx）；
  B. 代码手写 "C:\\...\\" 字符串拼接或裸 r'C:Users...'。

本模块提供唯一公共入口 normalize_path()，四个文件工具入口
（file_read / file_write / verify_artifact / wgh_organize）必须统一调用。
只处理路径形态收敛，不参与业务逻辑、不拼接业务目录基准。
"""
from __future__ import annotations

import os
import re
from pathlib import Path
__all__ = ["normalize_path"]

# drive-relative 形态：C:xxx（反斜杠/正斜杠后的不算）
_DRIVE_REL_RE = re.compile(r"^([A-Za-z]):(?![\\/])")

# 缺分隔符修复时的已知目录锚点：C:Users<USER>Desktop 等形态
# 在这些段首插入分隔符，候选真实存在才采用。
_REPAIR_ANCHORS = (
    "Users", "Windows", "Program Files", "ProgramData", "Desktop",
    "Documents", "Downloads", "AppData", "IRE-AGI", "Recovery",
)


def _repair_missing_sep(s: str) -> str:
    """修复 drive-relative / 缺失分隔符路径（如 C:Users<USER>Desktop）。

    策略（绝不臆造路径）：
      1) 生成候选修复值，真实存在于磁盘才返回；
      2) 否则按已知锚点在首处插入分隔符重试；
      3) 否则逐段贪心匹配真实目录项还原；
      4) 仍无法还原时原样返回，由 normalize_path 转绝对形态供后续报错/创建。
    """
    m = _DRIVE_REL_RE.match(s)
    if not m:
        return s
    drive = m.group(1)
    rest = s[m.end():]
    cands = [f"{drive}:\\{rest}"]
    for anchor in _REPAIR_ANCHORS:
        i = rest.find(anchor)
        if i > 0:
            cands.append(f"{drive}:\\{rest[:i]}\\{rest[i:]}")
    for c in cands:
        try:
            if os.path.exists(c):
                return c
        except OSError:
            continue
    # 逐段贪心匹配真实目录项（C:Users<USER>Desktop -> <DESKTOP>）
    cur = f"{drive}:\\"
    while rest and os.path.isdir(cur):
        try:
            entries = os.listdir(cur)
        except OSError:
            entries = []
        hit = None
        for name in entries:
            low = name.lower()
            if rest.lower().startswith(low) and (hit is None or len(name) > len(hit)):
                hit = name
        if not hit:
            break
        cur = os.path.join(cur, hit)
        rest = rest[len(hit):]
    if not rest and cur != f"{drive}:\\":
        try:
            if os.path.exists(cur):
                return cur
        except OSError:
            pass
    # 修复失败但已消耗真实存在的目录段：返回 cur + 剩余段，避免 drive-relative
    # 转绝对时二次丢分隔符（如 C:\Users<USER>...）。
    if cur != f"{drive}:\\" and rest:
        return os.path.join(cur, rest)
    return s


def normalize_path(raw: str | os.PathLike | None, *, base: str | os.PathLike | None = None,
                   must_exist: bool = False) -> Path:
    """统一路径规范化（全工程唯一公共入口，返回 pathlib.Path）。

    兼容输入形态：
      - 反斜杠 / 正斜杠：C:\\Users\\x、C:/Users/x（Windows 下 Path 统一为 \\）
      - 中文 / 空格：<USER_HOME>\\桌面 项目\\笔记.md
      - 相对路径：backend/tools/file_tools.py（base 提供时拼接；base 缺省保持相对语义）
      - ~ / %USERPROFILE%：展开用户主目录与环境变量
      - 引号包裹：'"C:\\Users\\x\\a.txt"'（自动去包裹）
      - drive-relative / 缺分隔符：C:Users<USER>Desktop（修复或转绝对）

    绝不臆造：缺失分隔符修复仅在候选真实存在时生效；不存在的路径返回其
    规范化绝对形态，供调用方报错或写入时创建。NUL 字符与空路径直接拒绝。
    """
    s = "" if raw is None else str(raw).strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1].strip()
    s = os.path.expandvars(os.path.expanduser(s))
    if not s:
        raise ValueError("路径为空")
    if "\x00" in s:
        raise ValueError("路径含非法空字符（NUL）")

    # 1) 缺失分隔符修复（仅当修复后真实存在才生效）
    s = _repair_missing_sep(s)

    # 2) Windows drive-relative（C:xxx）未修复成功 -> 显式转绝对 C:\\xxx，
    #    避免 Path.is_absolute()/os.path.isabs() 把它误判为相对路径拼到业务基准下
    m = _DRIVE_REL_RE.match(s)
    if m and os.name == "nt":
        s = f"{m.group(1)}:\\{s[m.end():]}"

    p = Path(s)

    # 3) 相对路径拼接（base 提供时才拼）
    if base is not None and not p.is_absolute():
        p = Path(base) / p

    try:
        p = Path(os.path.realpath(str(p)))
    except OSError:
        pass

    if must_exist and not p.exists():
        raise FileNotFoundError(f"路径不存在: {p}")
    return p
