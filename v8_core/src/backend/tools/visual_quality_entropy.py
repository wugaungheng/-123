# -*- coding: utf-8 -*-
"""视觉质量熵评估（Visual Quality Entropy）。

对生成图像 / 动画帧做确定性评估，产出可观测的质量熵 Q_e ∈ [0, 1]：
  - color_entropy   色彩丰富度：降采样后 HSV 色相直方图信息熵 + 量化色数占比
  - complexity      构图复杂度：相邻像素梯度能量（Sobel 边缘强度均值）
  - consistency     帧间一致性（动画）：相邻帧灰度平均绝对差（越小越一致）
  - quality_entropy Q_e = w1*color + w2*complexity (+ w3*(1-consistency) 动画)

经验回写（jsonl，与 sc_token_trace 同级 logs/ 目录）：
  logs/visual_quality_entropy.jsonl
  字段：ts / time / media_type / output_path / prompt / sc_value / sc_state /
        style_slot / palette / generated_params / quality_entropy / metrics

纯本地、无外部依赖；任何异常返回 None，绝不阻断生成主链。
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Optional
__all__ = ["evaluate_image", "evaluate_animation", "record_quality_entry", "run_quality_eval"]

_PROJECT_ROOT = str(os.environ.get("IRE_AGI_PROJECT_ROOT", "") or "")
if not _PROJECT_ROOT:
    try:
        from backend import config
        _PROJECT_ROOT = str(getattr(config, "PROJECT_ROOT", "") or "")
    except Exception:  # noqa: BLE001
        _PROJECT_ROOT = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        )

_LOG_REL = "logs/visual_quality_entropy.jsonl"


def _quality_log_path() -> str:
    if _PROJECT_ROOT:
        return os.path.join(_PROJECT_ROOT, _LOG_REL)
    return _LOG_REL


def _quantize_color_entropy(px_rgb: list) -> float:
    """量化 RGB -> 16 级桶，统计色数占比与香农熵（0-1）。"""
    counts: dict[int, int] = {}
    total = 0
    for r, g, b in px_rgb:
        key = ((r >> 4) << 8) | ((g >> 4) << 4) | (b >> 4)
        counts[key] = counts.get(key, 0) + 1
        total += 1
    if total == 0:
        return 0.0
    probs = [c / total for c in counts.values()]
    import math
    entropy = -sum(p * math.log2(p) for p in probs if p > 0)
    max_entropy = math.log2(len(counts)) if counts else 1.0
    richness = len(counts) / 4096.0
    entropy_norm = (entropy / max_entropy) if max_entropy > 0 else 0.0
    return 0.7 * entropy_norm + 0.3 * min(1.0, richness / 0.12)


def _sample_pixels(img) -> list:
    """降采样到 96x64 采样像素列表。"""
    img_s = img.resize((96, 64))
    w, h = img_s.size
    px = img_s.load()
    out = []
    for y in range(0, h, 4):
        for x in range(0, w, 4):
            c = px[x, y]
            out.append((int(c[0]), int(c[1]), int(c[2])))
    return out


def _edge_energy(img) -> float:
    """构图复杂度：灰度梯度能量均值（0-1）。"""
    import numpy as np

    g = np.asarray(img.convert("L").resize((160, 100)), dtype=np.float32) / 255.0
    dy = np.abs(np.diff(g, axis=0))
    dx = np.abs(np.diff(g, axis=1))
    if dy.size == 0 or dx.size == 0:
        return 0.0
    energy = 0.5 * (float(dy.mean()) + float(dx.mean()))
    return min(1.0, energy / 0.35)


def evaluate_image(image_path: str) -> Optional[dict[str, Any]]:
    """评估单张图像：色彩丰富度 + 构图复杂度 -> quality_entropy。"""
    try:
        from PIL import Image, ImageStat
        with Image.open(image_path) as im:
            im_rgb = im.convert("RGB")
        pixels = _sample_pixels(im_rgb)
        color_q = _colorize_entropy(pixels)
        complexity = _edge_energy(im_rgb)
        quality = 0.55 * color_q + 0.45 * complexity
        return {
            "color_entropy": round(color_q, 4),
            "complexity": round(complexity, 4),
            "consistency": None,
            "quality_entropy": round(max(0.0, min(1.0, quality)), 4),
        }
    except Exception:  # noqa: BLE001
        return None


def _colorize_entropy(pixels: list) -> float:
    try:
        return _color_entropy_raw(pixels)
    except Exception:  # noqa: BLE001
        return 0.0


def _color_entropy_raw(pixels: list) -> float:
    counts: dict[int, int] = {}
    total = 0
    for r, g, b in pixels:
        key = ((int(r) >> 4) << 8) | ((int(g) >> 4) << 4) | (int(b) >> 4)
        counts[key] = counts.get(key, 0) + 1
        total += 1
    if total == 0:
        return 0.0
    import math
    probs = [c / total for c in counts.values()]
    entropy = -sum(p * math.log2(p) for p in probs if p > 0)
    max_entropy = math.log2(len(counts)) if counts else 1.0
    richness = len(counts) / 4096.0
    entropy_norm = (entropy / max_entropy) if max_entropy > 0 else 0.0
    return 0.7 * entropy_norm + 0.3 * min(1.0, richness / 0.12)


def _frame_gray_arrays(path: str, max_frames: int = 24) -> list:
    """抽取动画帧灰度数组（gif/mp4 通用，最大 max_frames 帧）。"""
    import numpy as np
    from PIL import Image

    ext = os.path.splitext(path)[1].lower()
    arrays: list = []
    if ext in (".gif",):
        with Image.open(path) as im:
            n = getattr(im, "n_frames", 1)
            step = max(1, n // max_frames)
            for i in range(0, n, step):
                im.seek(i)
                frame = im.convert("L").resize((128, 80))
                arrays.append(np.asarray(frame, dtype=np.float32) / 255.0)
                if len(arrays) >= max_frames:
                    break
    elif ext == ".mp4":
        try:
            import cv2
            cap = cv2.VideoCapture(path)
            step = 1
            n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            if n > max_frames:
                step = n // max_frames
            idx = 0
            while cap.isOpened() and len(arrays) < max_frames:
                ret, frame = cap.read()
                if not ret:
                    break
                if idx % step == 0:
                    small = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (128, 80))
                    arrays.append(np.asarray(small, dtype=np.float32) / 255.0)
                idx += 1
            cap.release()
        except Exception:  # noqa: BLE001
            return []
    return arrays


def evaluate_animation(path: str, max_frames: int = 24) -> Optional[dict[str, Any]]:
    """评估动画：单帧质量熵均值 + 帧间一致性。"""
    try:
        arrays = _frame_gray_arrays(path, max_frames=max_frames)
        if not arrays:
            return None
        # 单帧熵：取 3 张代表帧
        import numpy as np
        idxs = set()
        n = len(arrays)
        for k in (0, n // 2, n - 1):
            idxs.add(min(k, n - 1))
        from PIL import Image
        color_vals, comp_vals = [], []
        for idx in sorted(idxs):
            a = arrays[idx]
            img = Image.fromarray((a * 255).astype("uint8")).convert("RGB")
            pixels = _sample_pixels(img)
            color_vals.append(_color_entropy_raw(pixels))
            comp_vals.append(_edge_energy(img))
        color_q = float(np.mean(color_vals)) if color_vals else 0.0
        complexity_q = float(np.mean(comp_vals)) if comp_vals else 0.0
        # 帧间一致性：相邻帧 MAE -> consistency = 1 - mean_mae
        diffs = [float(np.abs(arrays[i] - arrays[i - 1]).mean())
                 for i in range(1, len(arrays))]
        mean_mae = float(np.mean(diffs)) if diffs else 0.0
        consistency_q = max(0.0, 1.0 - mean_mae / 0.18)
        quality = 0.40 * color_q + 0.25 * complexity_q + 0.35 * consistency_q
        return {
            "color_entropy": round(color_q, 4),
            "complexity": round(complexity_q, 4),
            "consistency": round(consistency_q, 4),
            "frame_count": n,
            "quality_entropy": round(max(0.0, min(1.0, quality)), 4),
        }
    except Exception:  # noqa: BLE001
        return None


def record_quality_entry(entry: dict[str, Any]) -> str:
    """回写经验记录到 logs/visual_quality_entropy.jsonl（JSONL 追加）。"""
    try:
        rec = {
            "ts": time.time(),
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        rec.update(entry)
        path = _quality_log_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return path
    except Exception:  # noqa: BLE001
        return None


def run_quality_eval(path: str, media_type: str = "",
                     prompt: str = "", sc_value: Optional[float] = None,
                     sc_state: Optional[str] = None,
                     params: Optional[dict[str, Any]] = None) -> Optional[dict[str, Any]]:
    """一站式：评估 + 回写。返回评估结果（含落盘路径）。"""
    try:
        if media_type not in ("image", "animation"):
            ext = os.path.splitext(path)[1].lower()
            media_type = "animation" if ext in (".gif", ".mp4") else "image"
        if media_type == "animation":
            result = evaluate_animation(path)
        else:
            result = evaluate_image(path)
        if result is None:
            return None
        entry = {
            "media_type": media_type,
            "output_path": os.path.abspath(path),
            "prompt": prompt,
            "sc_value": sc_value,
            "sc_state": sc_state,
            "style_slot": (params or {}).get("style_slot"),
            "palette": (params or {}).get("palette"),
            "generated_params": params,
        }
        entry.update(result)
        log_path = record_quality_entry(entry)
        result["record_path"] = log_path
        return result
    except Exception:  # noqa: BLE001
        return None