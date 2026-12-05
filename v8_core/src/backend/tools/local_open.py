"""2026-10-17 新增：open_local_file —— 打开本地图片/文件/文件夹工具。

背景：用户反馈「叫它打开图片都说不会」——主链工具链里 open_url 只能打开
网络 URL（且受 AUTO_OPEN_BROWSER_ENABLED 总闸控制，默认 False 直接抛错），
vision_understand 只「理解」图片不「打开」，verify_artifact type=launch 能
打开但模型（本地小模型）极少主动选用。结果：用户给图片/文件路径要求打开时，
模型只能回「纯文本问答」或英文模板，造成「打不开/不会」。

本工具提供明确的「打开本地路径」语义：Windows 系统默认程序打开（os.startfile），
打开即返回成功状态；支持图片/文档/文件夹/脚本关联程序。只读打开，不做任何
文件内容读写或修改。
"""

from __future__ import annotations

import os
import sys
from typing import Any

from .registry import BaseTool
__all__ = ["OpenLocalFileTool"]

# 系统核心禁区：即使只是"打开"，也禁止对系统目录、程序目录发起 startfile 拉起
_OPEN_FORBIDDEN_PREFIXES = (
    os.path.normcase(os.path.expandvars(r"%SystemRoot%")),
    os.path.normcase(r"C:\Windows"),
    os.path.normcase(r"C:\Program Files"),
    os.path.normcase(r"C:\Program Files (x86)"),
    os.path.normcase(r"C:\ProgramData"),
    os.path.normcase(r"C:\Users\Default"),
    os.path.normcase(r"C:\Users\Public"),
)


class OpenLocalFileTool(BaseTool):
    """打开本地图片/文件/文件夹工具（Windows 系统默认程序，只打开不读写）。"""

    name = "open_local_file"
    description = (
        "打开本地图片/文件/文件夹（用 Windows 系统默认关联程序显示/播放/打开，"
        "只打开不修改内容）。参数 path 传本地文件或文件夹的绝对路径（如用户刚生成"
        "的图片路径、本地文档、图片、视频、压缩包、文件夹等）。适用于用户说"
        "「打开这张图 / 打开图片 / 打开文件 / 打开地址（本地路径）/ 地址打不开，"
        "你帮我打开 / 打开这个文件夹」等场景。注意：打开网络网址/网页/链接应使用"
        " open_url 工具，不要用本工具传 http 链接。"
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "path": {"type": "string",
                     "description": "本地文件或文件夹的绝对路径（Windows 路径，"
                                    "如 D:\\images\\a.png 或 C:\\Users\\me\\Desktop\\报告.pdf）。"},
        },
        "required": ["path"],
    }

    def run(self, *, path: str | None = None, **_: Any) -> dict[str, Any]:
        import platform
        if not path or not str(path).strip():
            return {"success": False, "error": "缺少 path 参数（本地文件绝对路径）。"}
        p = str(path).strip().strip('"').strip("'")
        if p.lower().startswith(("http://", "https://", "www.")):
            return {"success": False,
                    "error": "open_local_file 只打开本地路径；网络网址请用 open_url。"}
        if not os.path.exists(p):
            return {"success": False, "error": f"本地路径不存在：{p}"}
        norm = os.path.normcase(os.path.abspath(p))
        for _prefix in _OPEN_FORBIDDEN_PREFIXES:
            if norm == _prefix or norm.startswith(_prefix + os.sep):
                return {"success": False,
                        "error": f"系统保护路径不允许通过本工具打开：{_prefix}"}
        try:
            if sys.platform.startswith("win"):
                os.startfile(p)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                import subprocess
                subprocess.Popen(["open", p], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            else:
                import subprocess
                subprocess.Popen(["xdg-open", p], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            _is_dir = os.path.isdir(p)
            _kind = "文件夹" if _is_dir else os.path.splitext(p)[1].lstrip(".").upper() or "文件"
            return {"success": True,
                    "result": {"path": p, "kind": _kind,
                               "message": f"已调用系统默认程序打开{_kind}：{p}"}}
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "error": f"打开失败：{exc}"}
