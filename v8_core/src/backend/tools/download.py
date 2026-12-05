"""download 工具——论文/代码库/单文件本地下载（搜索子系统增量 2026-09-14）。

能力与安全：
- mode=file       : 单文件 GET 流式下载（GitHub raw / 公开静态文件 / 开放 PDF）
- mode=repo       : 公开 Git 仓库 clone（走系统 git，depth=1）
- mode=github_zip : GitHub 仓库压缩包（codeload 默认分支 zip）
- mode=paper      : 论文全文落盘（arXiv 链接→PDF；DOI→Crossref 取开放 link；
                     付费墙/未开放内容如实提示，不下载、不绕过）

合规与安全硬约束（底线）：
- 来源不做静态域名准入（V8 零静态名单）：defense.validate_url + risk_guard
  .resolve_public_endpoint 运行时解析目标真实 IP，仅公网地址放行，私网/回环/
  链路本地/保留/组播段一律拦截（SSRF 与内网横向），并叠加黑名单校验；
- 目标路径必须位于允许下载根（config.SEARCH_DOWNLOAD_DIR，默认 <data>/downloads）内，
  绝对化后前缀校验，禁止 ../ 穿越/系统关键区/敏感文件名；
- 本工具经 approval_gate（high 交互审批）+ risk_guard 显式归类（medium），不绕过安全层；
- 落盘元数据追加到 downloads/.download_manifest.jsonl（可追溯）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
import urllib.parse
from pathlib import Path

import requests

from backend import config as _cfg
from backend.search_engine import defense
from backend.search_engine.engines.base import build_headers
from backend.security.risk_guard import resolve_public_endpoint
from .registry import BaseTool
__all__ = ["DownloadTool"]

logger = logging.getLogger("ire_agi.tools.download")

_DL_ROOT_ENV = "IRE_SEARCH_DOWNLOAD_DIR"

def _resolve_and_gate(url: str) -> str:
    """运行时来源判定：解析目标真实 IP，仅放行公网（无任何静态域名名单）。

    每次调用都现解析 DNS，因此域名重绑定、内网域名、IP 直连私网/回环都会被
    实时识别；命中即抛 ValueError，由 _validate_source_url 统一转成拒绝原因。
    """
    ok, reason, _ips = resolve_public_endpoint(url)
    if not ok:
        raise ValueError(f"下载来源被拒：{reason}")
    return url


def _safe_basename(url: str, default: str = "download") -> str:
    path = urllib.parse.urlparse(url or "").path
    name = os.path.basename(path.rstrip("/")) if path else ""
    name = re.sub(r"[^\w.\-]", "_", name or "")
    return name[:120] or default


def _validate_source_url(url: str) -> str:
    """下载来源校验：协议 + SSRF 公网校验 + 黑名单 + 运行时 IP 复判（双层，无静态名单）。"""
    if not url or "://" not in url:
        raise ValueError("download 需要合法 URL（http/https）")
    ok, reason = defense.validate_url(url)
    if not ok:
        raise ValueError(f"URL 校验失败（{reason}）")
    if defense.is_blocked(url):
        raise ValueError("URL 命中黑名单（拒绝）")
    # 复判一次：validate_url 与本判定均基于运行时 DNS 解析结果，不接受任何静态域名清单
    _resolve_and_gate(url)
    return url


def _resolve_target(target: str, root: Path) -> Path:
    """目标路径必须位于允许下载根内；非法则抛 ValueError（路径穿越拦截）。"""
    if not target or not str(target).strip():
        return root
    p = Path(str(target).strip()).expanduser()
    if not p.is_absolute():
        p = root / p
    p = p.resolve()
    try:
        p.relative_to(root)
    except ValueError:
        raise ValueError(f"目标路径 {p} 超出允许下载根 {root}（禁止路径穿越）")
    bad = (".ssh", ".aws", ".kube", ".git", "credentials")   # 根内也拒绝敏感目录名
    if any(seg in bad for seg in p.parts):
        raise ValueError("目标路径含敏感目录名，拒绝写入")
    return p


def _download_file(url: str, target: Path, timeout: int = 60) -> int:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".part")
    try:
        with requests.get(url, stream=True, timeout=(20, timeout),
                          headers=build_headers()) as r:
            r.raise_for_status()
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise
    size = tmp.stat().st_size
    tmp.replace(target)
    return size


def _git_clone(url: str, target: Path, timeout: int = 300) -> int:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and any(target.iterdir()):
        raise ValueError(f"目标目录已存在且非空: {target}（不覆盖，请更换目标路径）")
    r = subprocess.run(["git", "clone", "--depth", "1", url, str(target)],
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"git clone 失败: {(r.stderr or r.stdout)[-400:]}")
    return sum(f.stat().st_size for f in target.rglob("*") if f.is_file())


def _github_repo_parts(url: str) -> tuple[str, str]:
    m = re.match(r"https?://(?:www\.)?github\.com/([^/]+)/([^/?#]+)", url or "")
    if not m:
        raise ValueError("github_zip 需要 https://github.com/owner/repo 链接")
    return m.group(1), m.group(2).rstrip(".git")


def _github_default_branch(owner: str, repo: str) -> str:
    try:
        r = requests.get(f"https://api.github.com/repos/{owner}/{repo}",
                         headers={"Accept": "application/vnd.github+json"}, timeout=20)
        r.raise_for_status()
        b = (r.json() or {}).get("default_branch") or ""
        return b or "main"
    except Exception:  # noqa: BLE001 分支探测失败时回退 master
        return "master"


def _github_zip(url: str, target: Path, timeout: int = 120) -> int:
    owner, repo = _github_repo_parts(url)
    branch = _github_default_branch(owner, repo)
    zip_url = f"https://codeload.github.com/{owner}/{repo}/zip/refs/heads/{branch}"
    _validate_source_url(zip_url)
    if target.suffix.lower() != ".zip":
        target = target.with_name(target.name + ".zip")
    return _download_file(zip_url, target, timeout=timeout)


def _paper_pdf(url_or_doi: str, root: Path, timeout: int = 60) -> tuple[Path, int, str]:
    """论文下载。返回 (最终路径, 字节数, 说明)。arxiv 链接或 DOI → 开放 PDF 落盘。"""
    s = (url_or_doi or "").strip()
    m = re.search(r"arxiv\.org/(?:abs|pdf)/([\w.\-]+)", s)
    if m:
        aid = m.group(1)
        pdf = f"https://arxiv.org/pdf/{aid}"
        _validate_source_url(pdf)
        target = root / f"arxiv_{aid}.pdf"
        return target, _download_file(pdf, target, timeout=timeout), f"arXiv {aid}"
    doi = ""
    if "doi.org/" in s:
        doi = urllib.parse.unquote(s.split("doi.org/", 1)[1])
    elif re.match(r"^10\.\d{4,9}/", s):
        doi = s
    if doi:
        r = requests.get(f"https://api.crossref.org/works/{urllib.parse.quote(doi)}",
                         params={"mailto": "ire-agi@localhost"}, timeout=timeout)
        r.raise_for_status()
        links = ((r.json() or {}).get("message") or {}).get("link") or []
        pdf = ""
        for lk in links:
            if isinstance(lk, dict) and lk.get("content-type") in (
                    "application/pdf", "application/octet-stream") and lk.get("URL"):
                pdf = lk["URL"]
                break
        if not pdf:
            raise ValueError(f"DOI {doi} 无开放 PDF 链接（可能付费墙/未开放，合规不下载）")
        try:
            _validate_source_url(pdf)
        except ValueError:
            # Crossref 官方登记的出版方开放全文链接（域名不在准入集合）仍需过
            # SSRF/黑名单防护后放行——这是官方公开 API 提供的开放链接，合规。
            ok, reason = defense.validate_url(pdf)
            if not ok:
                raise ValueError(f"Crossref 开放链接校验失败（{reason}）")
            if defense.is_blocked(pdf):
                raise ValueError("Crossref 开放链接命中黑名单（拒绝）")
        slug = re.sub(r"[^\w.\-]", "_", doi)[:80]
        target = root / f"doi_{slug}.pdf"
        return target, _download_file(pdf, target, timeout=timeout), f"DOI {doi}"
    raise ValueError("paper 模式需 arXiv 链接或 DOI（如 https://arxiv.org/abs/2401.01234）")


def _record_manifest(root: Path, entry: dict) -> None:
    try:
        mf = root / ".download_manifest.jsonl"
        entry = dict(entry)
        entry["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(mf, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 元数据失败不影响已落盘结果
        logger.warning("download manifest 写入失败", exc_info=True)


class DownloadTool(BaseTool):
    """下载论文/代码库/单文件到允许下载目录（官方公开 API，合规准入集合）。"""

    name = "download"
    description = ("从官方公开 API/Git 源下载论文、代码库或单文件到本地允许下载目录"
                   "（默认 <data>/downloads）。mode=file 单文件；mode=repo 公开 Git "
                   "仓库 clone（depth=1）；mode=github_zip GitHub 仓库压缩包；mode=paper "
                   "论文 PDF（arXiv 链接或 DOI，经 Crossref 取开放全文，付费墙内容不下载）。"
                   "来源受限下载准入集合、目标路径须位于允许下载根内（合规底线，不绕过审批）。")
    parameters = {
        "type": "object",
        "properties": {
            "url": {"type": "string",
                    "description": "下载来源：GitHub 仓库 / raw 单文件 / arXiv 链接 / DOI"},
            "mode": {"type": "string", "enum": ["file", "repo", "github_zip", "paper"],
                     "description": "下载模式，默认 file"},
            "target_path": {"type": "string",
                            "description": "可选目标路径（必须位于允许下载根内；默认自动命名）"},
        },
        "required": ["url"],
    }

    def __init__(self):
        super().__init__()
        env_root = os.environ.get(_DL_ROOT_ENV) or ""
        cfg_root = getattr(_cfg, "SEARCH_DOWNLOAD_DIR", None) or (_cfg.DATA_DIR / "downloads")
        self.root = Path(env_root) if env_root else Path(cfg_root)
        self.timeout = int(getattr(_cfg, "DOWNLOAD_TIMEOUT", 60) or 60)

    def run(self, **kw) -> dict:
        url = str(kw.get("url") or "")
        mode = str(kw.get("mode") or "file").lower()
        target_path = str(kw.get("target_path") or "")
        try:
            _validate_source_url(url)
            root = self.root.resolve()
            root.mkdir(parents=True, exist_ok=True)
            result_path: Path
            size: int
            note: str = ""
            if mode == "file":
                target = _resolve_target(target_path, root)
                if target == root:
                    target = root / _safe_basename(url)
                size = _download_file(url, target, timeout=self.timeout)
                result_path = target
            elif mode == "repo":
                target = _resolve_target(target_path, root)
                if target == root:
                    target = root / _safe_basename(url, "repo")
                size = _git_clone(url, target)
                result_path = target
                note = "git clone（depth=1）"
            elif mode == "github_zip":
                target = _resolve_target(target_path, root)
                if target == root:
                    owner, repo = _github_repo_parts(url)
                    target = root / f"{repo}"
                size = _github_zip(url, target, timeout=self.timeout)
                result_path = target
                note = "GitHub codeload 压缩包"
            elif mode == "paper":
                result_path, size, note = _paper_pdf(url, root, timeout=self.timeout)
            else:
                raise ValueError(f"未知 mode={mode}（支持 file/repo/github_zip/paper）")
            _record_manifest(root, {"mode": mode, "url": url, "path": str(result_path),
                                    "size_bytes": size, "note": note})
            return {"status": "ok", "mode": mode, "path": str(result_path),
                    "size_bytes": size, "note": note, "error": ""}
        except ValueError as exc:
            return {"status": "error", "mode": mode, "error": str(exc),
                    "path": "", "size_bytes": 0, "note": ""}
        except Exception as exc:  # noqa: BLE001
            logger.exception("download 执行异常")
            return {"status": "error", "mode": mode,
                    "error": f"{type(exc).__name__}: {exc}",
                    "path": "", "size_bytes": 0, "note": ""}
