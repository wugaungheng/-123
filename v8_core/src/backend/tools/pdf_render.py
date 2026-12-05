"""PDF 页面渲染工具：把 PDF 页面渲染为 PNG（纯只读 PDF + 写项目内 temp 渲染缓存）。

与 document_read（提取文本）互补，补齐「PDF 内在图片 → 可见 → 可识别」闭环：
- 用已就绪的 pypdfium2 把指定页渲染为 PNG（自动降级 pdfplumber page.to_image）；
- 输出 PNG 落盘到 <PROJECT_ROOT>/temp/pdf_render/（供 GUI 内嵌缩略图 / 打开原图 /
  送本地 VLM 视觉识别），文件名以 PDF 内容 md5 前缀防串档、可重复渲染覆盖；
- 返回 rendered 列表（页码 + PNG 绝对路径 + 尺寸 + 大小），total_pages 供扫描版全页探测。

安全约束（对齐 document_read）：
- 输入 path 复用 file_tools._resolve_path(scope="read")：仅可读工作区 / 桌面 / 本机盘符根，
  系统核心路径与凭据文件一律拒绝（R2 凭据红线由 risk_guard 对 _FILE_READ_TOOLS 统一拦截）；
- 读 PDF 纯只读；仅在项目内 temp 写渲染缓存 PNG，不触碰任何用户文件；
- 不引入任何未安装依赖：pypdfium2 为主、pdfplumber 兜底，均已在 venv 实测可用。

返回体统一 {"success": bool, ...}：registry 据此把 success=False 记为 error。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from .file_tools import _resolve_path
from .registry import BaseTool, ToolError
__all__ = ["PdfRenderTool"]

_RENDER_CACHE_REL = Path("temp") / "pdf_render"


def _project_temp_dir() -> Path:
    """项目内渲染缓存目录（<PROJECT_ROOT>/temp/pdf_render/）。"""
    try:
        from backend.config import PROJECT_ROOT
        base = Path(PROJECT_ROOT)
    except Exception:  # noqa: BLE001
        base = Path(__file__).resolve().parent.parent.parent
    d = base / _RENDER_CACHE_REL
    d.mkdir(parents=True, exist_ok=True)
    return d


def _parse_pages(spec: str | None, total: int, max_pages: int) -> list[int]:
    """解析页码参数（1-based）。空/None → 第 1 页；'all' → 前 max_pages 页；
    '1,2,5' → 指定页（超界忽略，最终受 max_pages 上限保护防刷屏）。"""
    if spec is None or str(spec).strip() == "":
        return [1]
    if str(spec).strip().lower() == "all":
        return list(range(1, min(total, max_pages) + 1))
    pages: list[int] = []
    for tok in str(spec).split(","):
        tok = tok.strip()
        if tok.isdigit():
            p = int(tok)
            if 1 <= p <= total:
                pages.append(p)
    if not pages:
        return [1]
    return pages[:max_pages]


class PdfRenderTool(BaseTool):
    """PDF 页面渲染工具：把 PDF 指定页渲染为 PNG（纯只读 PDF + 写项目内 temp 缓存）。"""

    name = "pdf_render"
    description = (
        "把 PDF 文件的指定页面渲染为 PNG 图片（纯只读、仅写项目内 temp 缓存），"
        "用于让 PDF 内在图片/扫描页可见并送视觉模型识别。参数：path（PDF 绝对路径）、"
        "pages（页码，默认第 1 页；'all' 渲染全部页但受 max_pages 上限保护；'1,2,5' "
        "渲染指定页）、scale（渲染倍率，默认 144，支持 96~288）、"
        "max_pages（单次最多渲染页数，默认 6，防刷屏）。返回 total_pages 与 rendered "
        "列表（每页含页码、PNG 绝对路径、宽高、大小），供 GUI 内嵌缩略图/打开原图/送 "
        "视觉识别。文档文本仍走 document_read，本工具专管页面图像。安全约束：仅可读"
        "工作区/桌面/本机盘符根下的真实文件，系统核心路径与凭据文件拒绝；扫描版 PDF "
        "文本层为空时也先渲染页面图，再由视觉/OCR 链路识别。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string",
                     "description": "PDF 绝对路径（如 '<DESKTOP>/扫描件.pdf'），"
                                    "也支持以工作区为基准的相对路径。"},
            "pages": {"type": "string",
                      "description": "页码（1-based）：默认第 1 页；'all'=全部页（受 max_pages 限制）；"
                                     "'1,2,5'=指定页。"},
            "scale": {"type": "integer",
                      "description": "渲染 DPI（默认 144，范围 96~288，越大越清晰文件越大）。"},
            "max_pages": {"type": "integer",
                          "description": "单次最多渲染页数（默认 6，防刷屏）。"},
        },
        "required": ["path"],
    }

    def run(self, *, path: str = "", pages: str | None = None, scale: int = 144,
            max_pages: int = 6, **_unused: Any) -> dict[str, Any]:
        if not path or not str(path).strip():
            return {"success": False, "error": "缺少 path 参数"}
        try:
            fp = _resolve_path(path, scope="read")
        except ToolError as exc:
            return {"success": False, "error": str(exc)}
        if not fp.is_file():
            return {"success": False, "error": f"文件不存在: {fp}"}
        if fp.suffix.lower() != ".pdf":
            return {"success": False, "error": f"仅支持 .pdf 渲染，收到 {fp.suffix}"}
        try:
            scale = max(96, min(288, int(scale or 144)))
            max_pages = max(1, min(20, int(max_pages or 6)))
        except (TypeError, ValueError):
            scale, max_pages = 144, 6
        try:
            info = self._render(fp, pages, scale, max_pages)
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "error": f"PDF 渲染失败: {exc}"}
        return {"success": True, "path": str(fp), **info,
                "click_hint": "rendered[].image 为页面图 PNG 绝对路径，可缩略展示、打开原图或送视觉识别"}

    @staticmethod
    def _render(fp: Path, pages_spec: str | None, scale: int,
                max_pages: int) -> dict[str, Any]:
        """按可用度选择渲染引擎，每条路径内部自带 total 探测与页码解析。"""
        cache = _project_temp_dir()
        stem = hashlib.md5(fp.read_bytes()).hexdigest()[:10]
        try:
            import pypdfium2 as pdfium
            pdf = pdfium.PdfDocument(str(fp))
        except Exception:  # noqa: BLE001  pypdfium2 不可用时降级 pdfplumber
            from pdfplumber import open as pdf_open  # noqa: N813
            with pdf_open(str(fp)) as pdf:
                total = len(pdf.pages)
                pages = _parse_pages(pages_spec, total, max_pages)
                rendered = []
                for pno in pages:
                    page = pdf.pages[pno - 1]
                    img = page.to_image(resolution=max(72, scale)).original.convert("RGB")
                    out = cache / f"{stem}_p{pno:03d}.png"
                    img.save(out, "PNG")
                    rendered.append({"page": pno, "image": str(out),
                                     "width": img.width, "height": img.height,
                                     "size_kb": round(out.stat().st_size / 1024, 1)})
            return {"total_pages": total, "rendered": rendered,
                    "cache_dir": str(cache), "engine": "pdfplumber"}
        try:
            total = len(pdf)
            pages = _parse_pages(pages_spec, total, max_pages)
            rendered = []
            for pno in pages:
                page = pdf[pno - 1]
                bitmap = page.render(scale=scale / 72.0)  # pdfium 单位 px/pt：144dpi => scale=2
                img = bitmap.to_pil().convert("RGB")
                out = cache / f"{stem}_p{pno:03d}.png"
                img.save(out, "PNG")
                rendered.append({"page": pno, "image": str(out),
                                 "width": img.width, "height": img.height,
                                 "size_kb": round(out.stat().st_size / 1024, 1)})
            return {"total_pages": total, "rendered": rendered,
                    "cache_dir": str(cache), "engine": "pypdfium2"}
        finally:
            pdf.close()
