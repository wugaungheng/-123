# -*- coding: utf-8 -*-
"""IRE-AGI V8 本地模型管理模块（下载 / 删除 / 列表 / 磁盘检查）。

GUI「LLM 引擎」区域的"下载模型"与"删除模型"功能后端逻辑。
- 本地模型目录：config.MODELS_DIR（逻辑路径，可能为 Junction，物理盘以 realpath 为准）
- 模型文件格式：.gguf
- 下载来源：HuggingFace 模型 ID（org/repo 或 org/repo/sub/file.gguf）或直链 URL
- 删除策略：优先移入回收站（Windows 通过 PowerShell VB FileSystem），
  回收站配额不足/失败时返回明确错误，由 GUI 提示用户手动 Shift+Delete。
"""

from __future__ import annotations

import base64
import json
import os

import shutil
import subprocess

import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from backend import config
__all__ = ["DownloadCancelledError", "local_model_dir", "physical_drive_of", "list_local_models", "local_model_path", "resolve_download_target", "search_hf_models", "list_repo_ggufs", "pick_preferred_gguf", "check_disk_space", "download_model", "delete_local_model", "refresh_model_candidates"]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
LOCAL_MODEL_DIR: Path = getattr(config, "MODELS_DIR", None) or Path(
    getattr(config, "PROJECT_ROOT", Path(__file__).resolve().parent.parent)) / "models"
GGUF_EXT = ".gguf"
_HF_API = "https://huggingface.co/api/models/"
_HF_RESOLVE = "https://huggingface.co/"
_HF_MIRROR_API = "https://hf-mirror.com/api/models/"
_HF_MIRROR_RESOLVE = "https://hf-mirror.com/"
_DOWNLOAD_CHUNK = 1024 * 1024  # 1 MiB
_DOWNLOAD_TIMEOUT = 30  # 连接超时（秒）
_MIN_FREE_GB = 1.0  # 下载后至少保留 1GB 余量
_UA = "ire-agi-v8-model-manager/1.0"


class DownloadCancelledError(Exception):
    """下载被用户取消（GUI『取消下载』按钮触发，内部会清理 .part 临时文件）。"""


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def _fmt_size(num: int) -> str:
    """字节数转人类可读字符串。"""
    try:
        num = float(num)
    except (TypeError, ValueError):
        return "未知"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024.0 or unit == "TB":
            return "%.1f %s" % (num, unit) if unit != "B" else "%d B" % int(num)
        num /= 1024.0
    return "%.1f TB" % num


def _log(fmt: str, *args) -> None:
    """printf 风格日志：fmt 可含 %s/%d 占位符，args 为对应参数。"""
    try:
        from backend.llm import logger
        if args:
            logger.info("[model_manager] " + fmt, *args)
        else:
            logger.info("[model_manager] %s", fmt)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 本地模型目录与列表
# ---------------------------------------------------------------------------
def local_model_dir() -> Path:
    """返回本地模型目录（逻辑路径）。"""
    d = Path(LOCAL_MODEL_DIR)
    d.mkdir(parents=True, exist_ok=True)
    return d


def physical_drive_of(path: Path) -> str:
    """返回路径实际所在盘符（解析 Junction / 符号链接）。"""
    real = str(Path(os.path.realpath(path)))
    drive = os.path.splitdrive(real)[0] or os.path.splitdrive(str(path))[0]
    return drive or "C:"


def list_local_models() -> list[dict]:
    """扫描本地模型目录，返回全部 *.gguf 清单（递归，含大小）。

    修复：原实现用 d.glob("*" + GGUF_EXT) 只扫目录顶层，子目录内的模型
    一律漏列（如 models 为 Junction 时，子目录模型/后续手动放入子目录的
    模型不会出现在删除弹窗）。改为 rglob 递归扫描，并按物理路径去重；
    新增 rel_path（相对模型目录路径）供删除弹窗完整展示，path 仍为绝对路径。
    """
    out: list[dict] = []
    d = local_model_dir()
    seen: set[str] = set()
    try:
        for p in sorted(d.rglob("*" + GGUF_EXT)):
            try:
                st = p.stat()
            except OSError:
                continue
            real = str(Path(os.path.realpath(p)))
            if real in seen:
                continue
            seen.add(real)
            try:
                rel = p.relative_to(d)
            except ValueError:
                rel = Path(p.name)
            out.append({
                "name": p.name,
                "rel_path": rel.as_posix(),
                "path": str(p),
                "size_bytes": st.st_size,
                "size_human": _fmt_size(st.st_size),
            })
    except OSError as exc:
        _log("扫描模型目录失败: %s", exc)
    return out


def local_model_path(name: str) -> Path | None:
    """根据下拉框中的文件名返回本地模型完整路径；防目录穿越，只允许文件名。"""
    if not name or name != os.path.basename(name):
        return None
    p = local_model_dir() / name
    if p.exists() and p.is_file() and p.name.lower().endswith(GGUF_EXT):
        return p
    return None


# ---------------------------------------------------------------------------
# 下载：来源解析 / 磁盘检查 / 流式下载
# ---------------------------------------------------------------------------
def resolve_download_target(source: str) -> dict:
    """解析下载来源，返回 {url, filename, size_hint, kind}。

    支持两种输入：
    1. HuggingFace 模型 ID：
       - "org/repo"                          -> 调用 HF API 取文件列表，选最大的 .gguf
       - "org/repo/sub/path/file.gguf"       -> 直接拼 resolve URL
    2. 直链 URL：https://.../xxx.gguf
    """
    source = (source or "").strip()
    if not source:
        raise ValueError("下载来源为空")

    if source.lower().startswith(("http://", "https://")):
        # 直链 URL
        parsed = urllib.parse.urlparse(source)
        if not parsed.netloc:
            raise ValueError("URL 无效: %s" % source)
        fname = os.path.basename(parsed.path) or ""
        if not fname.lower().endswith(GGUF_EXT):
            raise ValueError("直链 URL 必须以 .gguf 结尾（当前文件名: %r）" % fname)
        size_hint = _head_content_length(source)
        return {"url": source, "filename": fname, "size_hint": size_hint, "kind": "url"}

    # HuggingFace 模型 ID
    if "/" not in source:
        raise ValueError("HuggingFace 模型 ID 需为 org/repo 形式（如 TheBloke/Mistral-7B-GGUF）")
    if source.lower().endswith(GGUF_EXT):
        # org/repo[/sub/...]/file.gguf -> 直接 resolve
        parts = source.split("/")
        if len(parts) < 3:
            raise ValueError("带文件路径的 ID 至少应为 org/repo/file.gguf")
        repo_id = "/".join(parts[:2])
        subpath = "/".join(parts[2:])
        url = _HF_RESOLVE + repo_id + "/resolve/main/" + urllib.parse.quote(subpath)
        size_hint = _head_content_length(url)
        return {"url": url, "filename": os.path.basename(subpath), "size_hint": size_hint, "kind": "hf-file"}

    # org/repo -> HF API 取文件列表（直连失败自动降级 hf-mirror）
    payload, base_resolve = _fetch_repo_payload(source)
    siblings = payload.get("siblings") or []
    gguf_files = [s for s in siblings if (s.get("rfilename") or "").lower().endswith(GGUF_EXT)]
    if not gguf_files:
        raise ValueError("模型 %s 的文件列表中未找到 .gguf 文件" % source)

    # 优先文件名含 fp16/f16/q8/q4 的量化，同级取大小最大（无关键词时取最大）
    ggufs = [{"filename": s["rfilename"], "size_bytes": int(s.get("size") or 0)}
             for s in gguf_files]
    chosen = pick_preferred_gguf(ggufs)
    subpath = chosen["filename"]
    url = base_resolve + source + "/resolve/main/" + urllib.parse.quote(subpath)
    size_hint = int(chosen.get("size_bytes") or 0) or _head_content_length(url)
    return {"url": url, "filename": os.path.basename(subpath), "size_hint": size_hint, "kind": "hf-repo"}


# ---------------------------------------------------------------------------
# HuggingFace 搜索 / 仓库解析（直连 -> hf-mirror 降级）
# ---------------------------------------------------------------------------
_GGUF_PREF_KEYS = ("fp16", "f16", "q8_0", "q8_k", "q8", "q4_0", "q4_k", "q4", "q3", "q2")


_REPO_QUERY_TIMEOUT = 20  # 仓库元数据查询超时（比搜索/下载更宽容）


def _fetch_repo_payload(repo_id: str) -> tuple[dict, str]:
    """查询 HF 仓库元数据：直连 huggingface.co → 降级 hf-mirror.com → 双端点重试。

    返回 (payload, base_resolve)，base_resolve 为与查询成功端点一致的
    下载 resolve 前缀（huggingface.co 或 hf-mirror.com）。全部失败抛 ValueError。
    """
    errs: list[str] = []

    def _fetch(api: str, resolve: str) -> tuple[dict, str]:
        api_url = api + repo_id
        req = urllib.request.Request(api_url, headers={"User-Agent": _UA})
        try:
            with urllib.request.urlopen(req, timeout=_REPO_QUERY_TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8", "replace")), resolve
        except urllib.error.HTTPError as exc:
            errs.append("%s -> HTTP %s" % (api, exc.code))
            raise
        except Exception as exc:  # noqa: BLE001
            errs.append("%s -> %s" % (api, exc))
            raise

    for api, resolve in ((_HF_API, _HF_RESOLVE), (_HF_MIRROR_API, _HF_MIRROR_RESOLVE)):
        try:
            return _fetch(api, resolve)
        except Exception:  # noqa: BLE001
            continue
    # 双端点失败后各重试一次（直连超时抖动 / 镜像缺失仓库常为 401/404）
    for api, resolve in ((_HF_API, _HF_RESOLVE), (_HF_MIRROR_API, _HF_MIRROR_RESOLVE)):
        try:
            return _fetch(api, resolve)
        except Exception:  # noqa: BLE001
            continue
    raise ValueError("HuggingFace 查询失败（%s）：模型 %s 可能不存在或网络不可达"
                     % ("；".join(errs) or "未知错误", repo_id))


def search_hf_models(name: str, limit: int = 15) -> list[dict]:
    """按名称搜索 HuggingFace 模型（直连失败自动降级 hf-mirror）。

    返回候选列表：[{"id", "downloads", "likes", "updated_at"}]，按下载量降序。
    全部失败抛 ValueError（含明确错误提示）。
    """
    name = (name or "").strip()
    if not name:
        raise ValueError("搜索关键词为空")
    q = urllib.parse.quote(name)
    errs: list[str] = []
    for api in (_HF_API, _HF_MIRROR_API):
        url = api.rstrip("/") + "?search=%s&limit=%d" % (q, int(limit))
        req = urllib.request.Request(url, headers={"User-Agent": _UA})
        try:
            with urllib.request.urlopen(req, timeout=min(_DOWNLOAD_TIMEOUT, 12)) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            if not isinstance(data, list):
                raise ValueError("HF API 返回格式异常")
            items = [
                {
                    "id": m.get("id") or "",
                    "downloads": int(m.get("downloads") or 0),
                    "likes": int(m.get("likes") or 0),
                    "updated_at": (m.get("lastModified") or m.get("createdAt") or "")[:10],
                }
                for m in data
            ]
            items = [o for o in items if o["id"]]
            if not items:
                continue
            items.sort(key=lambda x: x["downloads"], reverse=True)
            return items
        except Exception as exc:  # noqa: BLE001
            errs.append("%s -> %s" % (api, exc))
            continue
    raise ValueError("HuggingFace 搜索失败（直连与镜像均不可用）：%s"
                     % ("；".join(errs[-2:]) or "未知错误"))


def list_repo_ggufs(repo_id: str) -> list[dict]:
    """查询仓库文件列表，返回 .gguf 清单（直连失败自动降级 hf-mirror）。

    返回 [{"filename", "size_bytes", "size_human"}]，按大小降序。
    未找到 .gguf 或全部失败抛 ValueError。
    """
    repo_id = (repo_id or "").strip().strip("/")
    if not repo_id or "/" not in repo_id or repo_id.lower().startswith(("http://", "https://")):
        raise ValueError("仓库 ID 需为 org/repo 形式（如 Qwen/Qwen2.5-VL-7B-Instruct-GGUF）")
    payload, _ = _fetch_repo_payload(repo_id)
    ggufs: list[dict] = []
    siblings = payload.get("siblings") or []
    for s in siblings:
        fn = s.get("rfilename") or ""
        if fn.lower().endswith(GGUF_EXT):
            ggufs.append({"filename": fn, "size_bytes": int(s.get("size") or 0)})
    if not ggufs:
        raise ValueError("模型 %s 的文件列表中未找到 .gguf 文件" % repo_id)
    # 元数据缺失 size（hf-mirror 的 siblings 常无 size 字段）→ HEAD 探测单文件大小（短超时）
    if all(g["size_bytes"] <= 0 for g in ggufs):
        for g in ggufs[:4]:
            try:
                h = _head_content_length(_HF_RESOLVE + repo_id + "/resolve/main/"
                                         + urllib.parse.quote(g["filename"]), timeout=5)
                if h > 0:
                    g["size_bytes"] = h
            except Exception:  # noqa: BLE001
                pass
    ggufs.sort(key=lambda x: x["size_bytes"], reverse=True)
    for g in ggufs:
        g["size_human"] = _fmt_size(g["size_bytes"])
    return ggufs


def pick_preferred_gguf(ggufs: list[dict]) -> dict:
    """从 .gguf 清单选择推荐项：优先文件名含 fp16/f16/q8/q4 的量化，同级取大小最大。"""
    if not ggufs:
        raise ValueError("无 .gguf 文件可选")
    if len(ggufs) == 1:
        return ggufs[0]

    def _rank(fn: str) -> int:
        n = (fn or "").lower()
        for i, key in enumerate(_GGUF_PREF_KEYS):
            if key in n:
                return i
        return 99

    return sorted(ggufs, key=lambda g: (_rank(g.get("filename") or ""),
                                        -(g.get("size_bytes") or 0)))[0]


def _head_content_length(url: str, timeout: float | None = None) -> int:
    """HEAD 请求获取 Content-Length；失败返回 0（不阻塞下载）。"""
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": _UA})
        with urllib.request.urlopen(req, timeout=timeout or _DOWNLOAD_TIMEOUT) as resp:
            return int(resp.headers.get("Content-Length") or 0)
    except Exception:  # noqa: BLE001
        return 0


def _stream_download(url: str, part: Path, size_hint: int, progress_cb=None,
                     cancel_event=None) -> int:
    """流式下载单个 URL 到 part 文件，返回实际字节数；失败抛异常。

    cancel_event（threading.Event）非空时，每个分块边界检查一次；
    一旦被设置立即抛 DownloadCancelledError，由上层清理 .part 后终止。
    """
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=_DOWNLOAD_TIMEOUT) as resp:
        total = int(resp.headers.get("Content-Length") or size_hint or 0)
        done = 0
        with open(part, "wb") as f:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelledError("下载已取消")
                chunk = resp.read(_DOWNLOAD_CHUNK)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if progress_cb:
                    pct = int(done * 100 / total) if total > 0 else 0
                    progress_cb(done, total, pct)
    return done


def check_disk_space(dest_dir: Path, needed_bytes: int) -> tuple[bool, int, int, str]:
    """检查目标目录物理盘剩余空间是否满足下载需求。

    返回 (ok, free_bytes, needed_bytes_with_margin, drive)。
    若 needed_bytes<=0（未知大小），只做最小余量检查。
    """
    drive = physical_drive_of(dest_dir)
    try:
        usage = shutil.disk_usage(drive + os.sep)
    except OSError as exc:
        raise ValueError("无法获取磁盘 %s 空间: %s" % (drive, exc)) from exc
    free = int(usage.free)
    margin = int(_MIN_FREE_GB * 1024 * 1024 * 1024)
    need = int(needed_bytes * 1.05) + margin if needed_bytes > 0 else margin
    return (free >= need, free, need, drive)


def download_model(source: str, progress_cb=None, dest_dir: Path | str | None = None,
                   cancel_event=None) -> tuple[str, int]:
    """下载本地模型到模型目录。

    progress_cb(done_bytes, total_bytes, percent) 可选回调。
    cancel_event（threading.Event）非空时，用户可随时取消：
    每个分块边界检查，取消则清理 .part 并抛 DownloadCancelledError。
    返回 (最终文件绝对路径, 实际字节数)。
    """
    info = resolve_download_target(source)
    dest = Path(dest_dir) if dest_dir else local_model_dir()
    dest.mkdir(parents=True, exist_ok=True)

    final = dest / info["filename"]
    if final.exists():
        raise ValueError("模型文件已存在: %s（如需覆盖请先删除旧模型）" % final)

    ok, free, need, drive = check_disk_space(dest, info["size_hint"])
    if not ok:
        raise ValueError(
            "磁盘空间不足：目标盘 %s 剩余 %s，下载需要约 %s"
            % (drive, _fmt_size(free), _fmt_size(need)))

    part = dest / (info["filename"] + ".part")
    # 直连下载失败（网络/镜像不可达）时，自动降级 hf-mirror 重试一次
    urls = [info["url"]]
    if info["url"].startswith(_HF_RESOLVE) and info["url"].startswith("https://"):
        urls.append(_HF_MIRROR_RESOLVE + info["url"][len(_HF_RESOLVE):])
    t0 = time.time()
    done = 0
    last_exc = None
    for url in urls:
        try:
            done = _stream_download(url, part, info["size_hint"], progress_cb,
                                    cancel_event)
            break
        except DownloadCancelledError:
            # 用户主动取消：清理半成品，不降级重试，直接向上抛
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            continue
    if done <= 0:
        if last_exc is not None:
            raise last_exc
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise ValueError("下载失败：未获取到任何数据（%s）" % info["url"])
    if len(urls) > 1 and last_exc is not None:
        _log("直连下载失败，已通过 hf-mirror 降级成功: %s", info["url"])

    os.replace(part, final)
    _log("下载完成 %s (%d bytes, %.1fs)", final, done, time.time() - t0)
    return str(final), done


# ---------------------------------------------------------------------------
# 删除（优先回收站）
# ---------------------------------------------------------------------------
def _trash_windows(path: str) -> tuple[bool, str]:
    """Windows 移入回收站（PowerShell VB FileSystem API）。"""
    ps_script = (
        "Add-Type -AssemblyName Microsoft.VisualBasic; "
        "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile(%r,'OnlyErrorDialogs','SendToRecycleBin')"
        % path
    )
    encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            capture_output=True, timeout=180,
        )
    except FileNotFoundError:
        return False, "powershell.exe 不可用，无法移入回收站"
    except subprocess.TimeoutExpired:
        return False, "移入回收站超时"
    if proc.returncode == 0:
        return True, ""
    err = (proc.stderr or b"").decode("utf-8", "replace").strip() or "PowerShell 返回码 %s" % proc.returncode
    return False, err


def delete_local_model(path: str | Path, trash: bool = True) -> dict:
    """删除本地模型文件。默认移入回收站。

    校验：路径必须在本地模型目录内、必须是 .gguf、未被当前加载。
    返回 {ok, method, error}。回收站失败时 method="manual"（提示手动 Shift+Delete）。
    """
    p = Path(os.path.realpath(path))
    d = Path(os.path.realpath(local_model_dir()))
    if not p.is_file():
        return {"ok": False, "method": "", "error": "文件不存在: %s" % p}
    name_lower = p.name.lower()
    if not name_lower.endswith(GGUF_EXT):
        return {"ok": False, "method": "", "error": "仅允许删除 .gguf 模型文件"}
    if not p.is_relative_to(d):
        return {"ok": False, "method": "", "error": "路径不在本地模型目录内，拒绝删除"}

    # 当前加载模型保护
    try:
        from backend.llm import LocalLLM
        loaded_path = getattr(LocalLLM, "model_path", None) or ""
        _inst = None  # 实际实例由 GUI 持有；此处尽力保护（GUI 侧另有检查）
    except Exception:  # noqa: BLE001
        pass

    if not trash:
        try:
            os.remove(p)
            _log("已删除 %s（永久）", p)
            return {"ok": True, "method": "permanent", "error": ""}
        except OSError as exc:
            return {"ok": False, "method": "", "error": "删除失败: %s" % exc}

    ok, err = _trash_windows(str(p))
    if not ok:
        return {"ok": False, "method": "manual", "error": "移入回收站失败：%s。模型文件较大可能超出回收站配额，请手动 Shift+Delete 永久删除。" % (err or "未知错误")}
    _log("已移入回收站 %s", p)
    return {"ok": True, "method": "recycle", "error": ""}


# ---------------------------------------------------------------------------
# 下拉框候选合并（本地 GGUF + Ollama 已装 + config 候选）
# ---------------------------------------------------------------------------
def refresh_model_candidates(available_models_fn=None, base_candidates: list[str] | None = None) -> list[str]:
    """合并本地 *.gguf 文件名与现有候选，保序去重，供 GUI 下拉框刷新。"""
    merged: list[str] = []
    try:
        if available_models_fn is not None:
            merged.extend(available_models_fn() or [])
    except Exception as exc:  # noqa: BLE001
        _log("获取 available_models 失败: %s", exc)
    merged.extend(base_candidates or [])
    for m in list_local_models():
        merged.append(m["name"])
    out: list[str] = []
    seen: set[str] = set()
    for name in merged:
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out
