"""程序化图像编辑工具（Image Edit）：对已有图片执行几何修改，弥补 image_generation 无编辑能力。

适用：翻转/镜像/旋转等方向类修改（如"箭头改横向/面朝右边/倒过来"）。
- 必须基于 source_path 原图操作，输出为真实新图，返回绝对路径；
- 生成后调用方（模型或任务闭环）应使用 verify_artifact 核验差异率，确认确实发生了修改。
"""

from __future__ import annotations

import os
import re
import time
from typing import Any

from .. import config  # P2FIX_20261006（P2 项1）
from .registry import BaseTool
__all__ = ["ImageEditTool"]

# P2FIX_20261006（P2 项1）：硬编码 Windows 工程根 -> 取运行时 PROJECT_ROOT。
# 根因：副本（Linux）侧该字面量是"含反斜杠的相对路径"，拼出来的绝对路径形如
# <cwd>/C:\Users\...\temp\x.png（Windows/Linux 混拼），产物既不在用户目标
# 目录、也无法被交付核验命中，是"假闭环"的直接成因之一。
# 保持模块自包含（不新增跨模块依赖），仅换取值来源；产物目录语义不变。
_PROJECT_ROOT = str(getattr(config, "PROJECT_ROOT", "") or "")
_EDIT_DIR = os.path.join(_PROJECT_ROOT, "temp", "edited")


def _ensure_edit_dir() -> str:
    os.makedirs(_EDIT_DIR, exist_ok=True)
    return _EDIT_DIR


def _safe_outname(source_path: str, action: str, ts: int) -> str:
    stem = re.sub(r"[^\w\u4e00-\u9fff]+", "_", os.path.splitext(os.path.basename(source_path))[0])
    stem = stem.strip("_") or "image"
    return os.path.join(_EDIT_DIR, f"{stem}_{action}_{ts}.png")


class ImageEditTool(BaseTool):
    """图像编辑工具：对原图执行水平/垂直翻转、旋转等几何修改，输出新图路径。"""

    name = "image_edit"
    description = (
        "图像编辑工具：基于 source_path 原图执行几何修改并输出新图，返回新图绝对路径。"
        "action 可选：hflip=水平翻转(左右镜像，方向改向横/反向)、vflip=垂直翻转(上下倒置)、"
        "rot90/rot180/rot270=逆时针旋转 90/180/270 度、mirror=同 hflip。"
        "只能修改已有图片的方向/姿态，不能改变图中物体内容。生成后必须用 verify_artifact 校验。"
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "source_path": {"type": "string", "description": "原图绝对路径"},
            "action": {"type": "string", "enum": ["hflip", "vflip", "rot90", "rot180", "rot270", "mirror"],
                       "description": "几何操作：hflip/mirror=水平翻转，vflip=垂直翻转，rot90/180/270=旋转"},
            "path": {"type": "string", "description": "可选，输出新图绝对路径，默认生成到 temp/edited/"},
        },
        "required": ["source_path", "action"],
    }

    def run(self, source_path: str, action: str, path: str = "") -> dict[str, Any]:
        try:
            from PIL import Image
        except Exception as exc:  # noqa: BLE001
            return {"error": f"PIL 不可用: {exc}"}
        if not source_path or not os.path.exists(source_path):
            return {"error": f"原图不存在: {source_path}"}
        action = (action or "").strip().lower()
        if action not in self.parameters["properties"]["action"]["enum"]:
            return {"error": f"未知操作: {action}"}

        if action == "mirror":
            action = "hflip"

        if not path:
            path = _safe_outname(source_path, action, int(time.time()))
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

        try:
            with Image.open(source_path) as img:
                img.load()
                if action == "hflip":
                    out = img.transpose(Image.FLIP_LEFT_RIGHT)
                elif action == "vflip":
                    out = img.transpose(Image.FLIP_TOP_BOTTOM)
                elif action == "rot90":
                    out = img.rotate(-90, expand=True)
                elif action == "rot180":
                    out = img.rotate(-180, expand=True)
                elif action == "rot270":
                    out = img.rotate(-270, expand=True)
                else:
                    return {"error": f"未知操作: {action}"}
                out.save(path, "PNG")
        except Exception as exc:  # noqa: BLE001
            return {"error": f"图像编辑失败: {exc}"}

        if not os.path.exists(path):
            return {"error": "图像编辑失败：输出文件未创建"}
        return {
            "success": True,
            "action": action,
            "source_path": source_path,
            "path": path,
            "size_bytes": os.path.getsize(path),
        }
