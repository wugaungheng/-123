"""文档读取工具：按扩展名分流提取 PDF / 文本类文档的真实内容（纯只读）。

与 file_read（纯文本行读取）互补，补齐「PDF/文档 → 文本」能力闭环：
- .pdf        → pdfplumber 提取文本（默认前 20 页，max_pages 可调）
- .txt/.md/.csv/.json/.yaml/.log/.ini 等文本类 → UTF-8 优先、GBK 兜底的智能解码
- 超长内容支持 offset + max_chars 切段续读（truncated 标记）

安全约束（对齐 file_read）：
- 复用 file_tools._resolve_path(scope="read")：仅可读工作区 / 桌面 / 配置放开的本机盘符根，
  系统核心路径（C:\\Windows、C:\\Program Files 等）一律拒绝；
- 纯只读低危，已在 risk_guard 的 _FILE_READ_TOOLS（R2 凭据红线）+ low_tools 准入集合中归类；
- 扫描版/加密 PDF 无可用文本时显式返回 found=false + error，严禁以空文本冒充成功。

返回体统一 {"success": bool, "found": bool, ...}：registry 据此把 success=False
记为 error，保证「未抛异常 ≠ 成功」的审计语义一致（对齐 multimodal_tools）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .file_tools import _resolve_path
from .registry import BaseTool, ToolError
__all__ = ["DocumentReadTool"]

# 文本类扩展名（解码走 UTF-8 + GBK 兜底）
_TEXT_EXTS = {
    ".txt", ".md", ".csv", ".json", ".yaml", ".yml", ".log", ".ini",
    ".py", ".sh", ".ps1", ".bat", ".cfg", ".conf", ".html", ".htm",
    ".xml", ".css", ".js", ".ts", ".sql", ".toml",
}
# 文档类扩展名：本工具支持的全部类型
_SUPPORTED_EXTS = _TEXT_EXTS | {".pdf"}


def _smart_decode(data: bytes) -> str:
    """智能解码：UTF-8 优先，GBK 兜底（修复中文编码乱码）。"""
    for enc in ("utf-8", "gbk"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _extract_pdf_text(fp: Path, max_pages: int) -> tuple[str, int]:
    """pdfplumber 提取 PDF 文本，返回 (文本, 页数)。

    仅保留前 max_pages 页；无可用文本（扫描版/加密/图片型）时抛 RuntimeError。
    """
    from pdfplumber import open as pdf_open  # noqa: N813
    parts = []
    core_parts = []
    pages = 0
    with pdf_open(str(fp)) as pdf:
        for i, page in enumerate(pdf.pages[:max_pages]):
            body = page.extract_text() or ""
            parts.append(f"[第{i + 1}页]\n" + body)
            core_parts.append(body)
            pages = i + 1
    text = "\n".join(parts)
    # 扫描版/整页为图 PDF：仅有页标记、无任何真实文本 → 判定为无文本
    if not "".join(core_parts).strip():
        raise RuntimeError("pdf 无可用文本，可能为扫描版或加密文档")
    return text, pages


class DocumentReadTool(BaseTool):
    """文档读取工具：提取 PDF 或文本类文档的真实内容（纯只读）。"""

    name = "document_read"
    description = (
        "读取 PDF / 文本类文档的真实内容并返回结构化文本（纯只读、零写盘）。"
        "支持：① .pdf 用 pdfplumber 提取文本（默认前 20 页，max_pages 可调，"
        "每页带 [第N页] 标记）；② .txt/.md/.csv/.json/.yaml/.log 等文本类走"
        "UTF-8+GBK 智能解码。返回 found / 页数 / 字符数 / 文本片段（truncated "
        "标记超长截断，可用 offset+max_chars 切段续读）。适用于用户发来 PDF "
        "报告、合同、说明文档，或让模型读取本地文档再回答。"
        "安全约束：仅可读工作区 / 桌面 / 本机盘符根下的真实文件，系统核心路径"
        "（C:\\Windows、C:\\Program Files 等）与凭据文件一律拒绝；扫描版/加密 "
        "PDF 无可用文本时返回 found=false 并说明原因，绝不编造内容。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string",
                     "description": "文档绝对路径（如 '<DESKTOP>/报告.pdf'），"
                                    "也支持以工作区为基准的相对路径。"},
            "max_pages": {"type": "integer",
                          "description": "PDF 最多提取页数（默认 20，仅对 .pdf 生效）。"},
            "offset": {"type": "integer",
                       "description": "文本切段起始字符偏移（默认 0，配合 max_chars 续读超长内容）。"},
            "max_chars": {"type": "integer",
                          "description": "本次最多返回字符数（默认 20000，超出时 truncated=true）。"},
        },
        "required": ["path"],
    }

    def run(self, *, path: str = "", max_pages: int = 20,
            offset: int = 0, max_chars: int = 20000, **_: Any) -> dict[str, Any]:
        if not path or not str(path).strip():
            return {"success": False, "found": False, "error": "缺少 path 参数"}
        try:
            fp = _resolve_path(path, scope="read")
        except ToolError as exc:
            return {"success": False, "found": False, "error": str(exc)}
        if not fp.is_file():
            return {"success": False, "found": False, "error": f"文件不存在: {fp}"}
        ext = fp.suffix.lower()
        if ext not in _SUPPORTED_EXTS:
            return {"success": False, "found": False,
                    "error": f"暂不支持解析 {ext} 类型（支持: "
                             + ", ".join(sorted(_SUPPORTED_EXTS)) + "）"}
        try:
            if ext == ".pdf":
                text, pages = _extract_pdf_text(fp, int(max_pages or 20))
            else:
                text = _smart_decode(fp.read_bytes())
                pages = 1
        except Exception as exc:  # noqa: BLE001  解析失败统一显式原因
            return {"success": False, "found": False,
                    "error": f"文档读取失败: {exc}"}
        full_len = len(text)
        try:
            o = max(0, int(offset or 0))
            c = max(1, int(max_chars or 20000))
        except (TypeError, ValueError):
            o, c = 0, 20000
        segment = text[o:o + c]
        truncated = (o + c) < full_len
        return {
            "success": True,
            "found": True,
            "path": str(fp),
            "ext": ext,
            "pages": pages,
            "chars": full_len,
            "offset": o,
            "truncated": truncated,
            "text": segment,
            "hint": ("内容过长已截断，可用 offset+max_chars 续读"
                     if truncated else ""),
        }
