# -*- coding: utf-8 -*-
"""ComfyUI 真文生图工具（图像生成真后端，替代平涂 PIL 兜底）。

背景（V8_PIC_NATIVE_20261029）：
- V8 原有 image_generation / gif_generation 为纯 PIL 程序化绘制（平涂渐变/几何），
  无真图像引擎，产出"残疾样"，verify 环节易造假、易顶包。
- 本机 E:\\ComfyUI 已装 SD1.5 模型（sd15.safetensors），经 API 端到端验证可 6s 出图。
- 本工具作为"真图引擎"接入：提交 SD1.5 txt2img workflow → 轮询 history → 下载产物
  到 V8 temp/generated/ 并落盘校验，仅返回真实存在的绝对路径。

降级策略：
- ComfyUI 服务不可达 / 超时 / 空产物时返回 error（带 cause），上层 image_gen /
  gif_gen 据此回退 PIL 旧链路，不影响既有兜底能力。

安全边界：
- 仅请求本机 127.0.0.1:8188，无外联；写盘仅限 V8 temp/generated 与显式 path。
- 单次生成有硬超时（COMFY_GEN_TIMEOUT），防服务卡死无限等待。
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.request
import urllib.error
from typing import Any, Optional

from .. import config
from .registry import BaseTool

__all__ = ["ComfyImgGenerationTool", "comfy_image_generate"]

_PROJECT_ROOT = str(getattr(config, "PROJECT_ROOT", "") or "")
_GEN_DIR = os.path.join(_PROJECT_ROOT, "temp", "generated")

# 服务地址与默认采样参数（可在 config.py 覆盖）
_COMFY_BASE = str(getattr(config, "COMFY_BASE_URL", "http://127.0.0.1:8188") or "http://127.0.0.1:8188")
_COMFY_CKPT = str(getattr(config, "COMFY_CKPT", "sd15.safetensors") or "sd15.safetensors")
_COMFY_STEPS = int(getattr(config, "COMFY_STEPS", 20) or 20)
_COMFY_WIDTH = int(getattr(config, "COMFY_WIDTH", 512) or 512)
_COMFY_HEIGHT = int(getattr(config, "COMFY_HEIGHT", 512) or 512)
_COMFY_CFG = float(getattr(config, "COMFY_CFG", 7.0) or 7.0)
_COMFY_TIMEOUT = int(getattr(config, "COMFY_GEN_TIMEOUT", 120) or 120)


def _ensure_gen_dir() -> str:
    os.makedirs(_GEN_DIR, exist_ok=True)
    return _GEN_DIR


def _safe_filename(prompt: str, ts: int, ext: str = "png") -> str:
    stem = re.sub(r"[^\w\u4e00-\u9fff]+", "_", prompt.strip())[:40]
    stem = stem.strip("_") or "comfy"
    return f"{stem}_{ts}.{ext}"


def _build_workflow(prompt: str, negative: str = "", seed: int = 0) -> dict[str, Any]:
    """构造 SD1.5 txt2img workflow 图（与已验证的端到端测试一致）。"""
    return {
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": _COMFY_STEPS,
                "cfg": _COMFY_CFG,
                "sampler_name": "euler",
                "scheduler": "normal",
                "denoise": 1.0,
                "model": ["4", 0],
                "positive": ["6", 0],
                "negative": ["7", 0],
                "latent_image": ["5", 0],
            },
        },
        "4": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": _COMFY_CKPT},
        },
        "5": {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": _COMFY_WIDTH, "height": _COMFY_HEIGHT, "batch_size": 1},
        },
        "6": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": prompt, "clip": ["4", 1]},
        },
        "7": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": negative or "lowres, bad anatomy, watermark, text, jpeg artifacts", "clip": ["4", 1]},
        },
        "8": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["3", 0], "vae": ["4", 2]},
        },
        "9": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": "v8_txt2img", "images": ["8", 0]},
        },
    }


def _post_json(url: str, payload: dict, timeout: float = 30.0) -> dict[str, Any]:
    """POST JSON 并解析响应。"""
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _get_json(url: str, timeout: float = 30.0) -> Any:
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _download_to(url: str, path: str, timeout: float = 60.0) -> bool:
    with urllib.request.urlopen(url, timeout=timeout) as resp, open(path, "wb") as fh:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            fh.write(chunk)
    return os.path.exists(path) and os.path.getsize(path) > 0


def comfy_available(timeout: float = 3.0) -> bool:
    """ComfyUI 服务是否在线（system_stats 可访问）。"""
    try:
        _get_json(_COMFY_BASE.rstrip("/") + "/system_stats", timeout=timeout)
        return True
    except Exception:  # noqa: BLE001
        return False


def comfy_image_generate(
    prompt: str,
    path: str = "",
    negative: str = "",
    seed: Optional[int] = None,
    timeout: Optional[int] = None,
) -> dict[str, Any]:
    """ComfyUI 文生图：提交 workflow → 轮询 history → 下载到 path → 落盘校验。

    返回：
    - 成功：{"success": True, "path": abs, "prompt": ..., "seed": ..., "reason": "comfy_sd15_20steps"}
    - 失败：{"success": False, "error": <原因>, "reason": <阶段>}
    """
    t0 = time.time()
    if not comfy_available(timeout=min(5.0, (timeout or 5.0))):
        return {"success": False, "error": "ComfyUI 服务不可达（127.0.0.1:8188 无响应），回退程序化兜底", "reason": "comfy_down"}
    if seed is None:
        seed = int(time.time() * 1000) % (2**31)
    if not path:
        gen_dir = _ensure_gen_dir()
        path = os.path.join(gen_dir, _safe_filename(prompt, int(time.time())))
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

    base = _COMFY_BASE.rstrip("/")
    wf = _build_workflow(prompt, negative=negative, seed=seed)
    try:
        resp = _post_json(base + "/prompt", {"prompt": wf, "client_id": "v8_tool"}, timeout=max(30.0, timeout or 30.0))
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": f"ComfyUI 提交失败: {exc}", "reason": "comfy_submit_fail"}
    prompt_id = resp.get("prompt_id")
    if not prompt_id:
        return {"success": False, "error": "ComfyUI 未返回 prompt_id", "reason": "comfy_no_prompt_id"}

    # 轮询 history 直到完成 / 异常 / 超时
    deadline = time.time() + (timeout or _COMFY_TIMEOUT)
    outputs: list[dict[str, Any]] = []
    while time.time() < deadline:
        try:
            hist = _get_json(base + f"/history/{prompt_id}", timeout=15.0)
        except Exception:  # noqa: BLE001
            time.sleep(1.0)
            continue
        entry = hist.get(prompt_id)
        if entry is None:
            time.sleep(1.0)
            continue
        status = entry.get("status", {})
        if status.get("status_str") in ("error", "failed"):
            msgs = []
            for m in (status.get("messages") or [])[:3]:
                if isinstance(m, list) and m and m[0] == "execution_error":
                    msgs.append(str(m[1])[:300])
            return {"success": False,
                    "error": "ComfyUI 执行失败: " + (" | ".join(msgs) or "无错误详情"),
                    "reason": "comfy_exec_error"}
        # 取输出图片
        outs = (entry.get("outputs") or {})
        for node, odata in outs.items():
            for img in (odata.get("images") or []):
                outputs.append(img)
        if outputs:
            break
        time.sleep(1.0)
    if not outputs:
        return {"success": False, "error": "ComfyUI 生成超时或未产出图片", "reason": "comfy_timeout"}

    img = outputs[0]
    filename = img.get("filename")
    subfolder = img.get("subfolder", "")
    img_type = img.get("type", "output")
    if not filename:
        return {"success": False, "error": "ComfyUI 输出无文件名", "reason": "comfy_no_filename"}
    view_url = f"{base}/view?filename={urllib.request.quote(filename)}&type={img_type}"
    if subfolder:
        view_url += f"&subfolder={urllib.request.quote(subfolder)}"
    try:
        ok = _download_to(view_url, path, timeout=timeout or 90.0)
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": f"ComfyUI 产物下载失败: {exc}", "reason": "comfy_download_fail"}

    if not ok:
        return {"success": False, "error": "产物下载后大小为 0", "reason": "comfy_empty_file"}
    return {
        "success": True,
        "path": os.path.abspath(path),
        "prompt": prompt,
        "seed": seed,
        "source_filename": filename,
        "size_bytes": os.path.getsize(path),
        "duration_s": round(time.time() - t0, 2),
        "backend": f"comfy_sd15_{_COMFY_STEPS}steps",
    }


class ComfyImgGenTool(BaseTool):
    """ComfyUI 真文生图工具：SD1.5 生成真实图片并返回本地路径。"""

    name = "comfy_img_generation"
    description = (
        "使用本机 ComfyUI + SD1.5 文生图引擎生成一张真实 PNG 图片并保存到本地，返回绝对路径。"
        "输出质量远高于程序化平涂兜底，适合需要真实视觉/海报/场景/插图的图像任务。"
        "参数 prompt 为英文/中文描述（推荐加入风格词：photorealistic, illustration, anime 等），"
        "path 可选（默认写到 temp/generated/），negative 可选负向提示词，seed 可选固定复现。"
        "服务不可达或生成失败时返回 error 且 reason 说明原因，不返回虚假路径。"
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "图像内容描述（推荐英文提示词）"},
            "path": {"type": "string", "description": "可选，输出 PNG 绝对路径，默认自动生成"},
            "negative": {"type": "string", "description": "可选，负向提示词"},
            "seed": {"type": "integer", "description": "可选，固定随机种子以便复现"},
        },
        "required": ["prompt"],
    }

    def run(self, prompt: str, path: str = "", negative: str = "",
            seed: Optional[int] = None) -> dict[str, Any]:
        if not prompt or not prompt.strip():
            return {"success": False, "error": "prompt 不能为空"}
        return comfy_image_generate(prompt.strip(), path=path, negative=negative, seed=seed)