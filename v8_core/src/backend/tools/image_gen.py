# -*- coding: utf-8 -*-
"""图像生成工具：根据文本描述生成图片（PIL 程序化生成 + matplotlib 图表）。

在没有 Stable Diffusion 等文生图后端时，提供确定性的程序化图像生成能力：
- 数据/图表类描述 -> matplotlib 绘制（折线/柱状/散点）
- 艺术/风景/抽象描述 -> PIL 程序化生成（渐变、几何、噪点、分形）
- 纯文字海报 -> PIL 绘制文字图

意识熵驱动（S_c）：
  经 GenEntropyModulator 将实时 S_c 连续映射为 配色板/复杂度/密度/风格档，
  使配色与图形风格随 S_c 连续变化；返回结果携带 sc_params 供观测对照。
  S_c 无信号时旁路（applied=False），配色/密度采用默认值，行为与旧版兼容。

生成的图片统一写入项目 temp/generated/ 目录，返回绝对路径。
"""

from __future__ import annotations

import os
import random
import re
import time
from typing import Any, Optional

from .. import config  # P2FIX_20261006（P2 项1）
from .registry import BaseTool

try:  # noqa: E402
    from ..core.gen_entropy_modulator import build_generation_params as _build_gp
    from ..core.vision_verify_loop import verify_generated as _verify_generated
except Exception:  # noqa: BLE001
    def _build_gp(prompt="", sc_value=None, sc_state=None, **kw):
        return {"applied": False, "state": "normal", "source": "",
                "reason": "modulator_unavailable", "sc_value": None,
                "style_slot": "flatcute 平涂可爱", "palette": "macaron_ocean",
                "palette_name": "马卡龙海洋",
                "colors": ["#E0FBFC", "#98C1D9", "#3D5A80", "#2EC4B6",
                           "#0B132B", "#FFF6E6", "#FFC6C6", "#FFD6E0"],
                "stroke": "#0B132B", "fps": 24, "duration_ms": 42,
                "complexity": 1.0, "motion": 1.0, "rhythm": 1.0, "density": 1.0}


__all__ = ["ImageGenerationTool"]

_PROJECT_ROOT = str(getattr(config, "PROJECT_ROOT", "") or "")
_GEN_DIR = os.path.join(_PROJECT_ROOT, "temp", "generated")


def _ensure_gen_dir() -> str:
    os.makedirs(_GEN_DIR, exist_ok=True)
    return _GEN_DIR


def _safe_filename(prompt: str, ts: int, ext: str = "png") -> str:
    stem = re.sub(r"[^\w\u4e00-\u9fff]+", "_", prompt.strip())[:40]
    stem = stem.strip("_") or "image"
    return f"{stem}_{ts}.{ext}"


def _hex_rgb(h: str) -> tuple[int, int, int]:
    h = (h or "#000000").lstrip("#")
    if len(h) < 6:
        h = (h + "0" * (6 - len(h)))
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _lerp_color(c1: tuple, c2: tuple, t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3))


def _norm_params(params: dict[str, Any] | None) -> dict[str, Any]:
    params = params or {}
    colors = list(params.get("colors") or [])
    while len(colors) < 8:
        colors.append("#E0FBFC")
    return {
        "colors": [c for c in colors[:8]],
        "stroke": params.get("stroke") or "#0B132B",
        "complexity": float(params.get("complexity", 1.0) or 1.0),
        "density": float(params.get("density", 1.0) or 1.0),
        "motion": float(params.get("motion", 1.0) or 1.0),
        "palette_name": params.get("palette_name", ""),
        "style_slot": params.get("style_slot", ""),
        "applied": bool(params.get("applied")),
    }


def _is_chart_request(prompt: str) -> bool:
    return any(k in prompt for k in ("折线", "柱状", "柱状图", "散点", "曲线", "趋势",
                                     "图表", "plot", "chart", "line", "bar", "scatter",
                                     "统计图", "曲线图", "走势"))


def _probe_px(path: str):
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.size
    except Exception:  # noqa: BLE001
        return None


def _gen_with_matplotlib(prompt: str, path: str, params: dict[str, Any] | None = None) -> str:
    """用 matplotlib 绘制数据图表（主色取自 S_c 调控配色板）。"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np

    params = _norm_params(params)
    palette = params["colors"]
    main_color = _hex_rgb(palette[2] if len(palette) > 2 else "#4C9BE8")
    main_color_hex = "#%02X%02X%02X" % main_color
    accent_color_hex = "#%02X%02X%02X" % _hex_rgb(palette[4] if len(palette) > 4 else "#E8714C")

    for fname in ("Microsoft YaHei", "SimHei", "SimSun"):
        try:
            matplotlib.rcParams["font.sans-serif"] = [fname]
            matplotlib.rcParams["axes.unicode_minus"] = False
            break
        except Exception:  # noqa: BLE001
            continue

    rng = np.random.default_rng(int(time.time()) % (2**31))
    fig, ax = plt.subplots(figsize=(8, 5), dpi=110)
    if "柱状" in prompt or "bar" in prompt.lower():
        cats = ["A", "B", "C", "D", "E", "F"]
        vals = rng.integers(10, 100, len(cats))
        ax.bar(cats, vals, color=main_color_hex)
        ax.set_title(prompt[:40])
        ax.set_ylabel("value")
    elif "散点" in prompt or "scatter" in prompt.lower():
        n = 60
        x = rng.normal(50, 15, n)
        y = rng.normal(50, 15, n)
        ax.scatter(x, y, c=rng.random(n), cmap="viridis", alpha=0.8)
        ax.set_title(prompt[:40])
        ax.set_xlabel("x")
        ax.set_ylabel("y")
    else:  # 折线/趋势
        n = 20
        x = np.arange(n)
        y = np.cumsum(rng.normal(1, 3, n))
        ax.plot(x, y, marker="o", color=accent_color_hex, linewidth=2)
        ax.fill_between(x, y, alpha=0.12, color=accent_color_hex)
        ax.set_title(prompt[:40])
        ax.set_xlabel("time")
        ax.set_ylabel("value")
    fig.tight_layout()
    fig.savefig(path, dpi=110)
    plt.close(fig)
    return "matplotlib 图表(sc-aware)"


def _gen_with_pil(prompt: str, path: str, params: dict[str, Any] | None = None) -> str:
    """用 PIL 程序化生成示意图：渐变/几何/噪点/文字海报（配色随 S_c）。"""
    from PIL import Image, ImageDraw, ImageFont

    params = _norm_params(params)
    palette_rgb = [_hex_rgb(c) for c in params["colors"]]
    stroke_rgb = _hex_rgb(params["stroke"])
    density = params["density"]
    complexity = params["complexity"]

    w, h = 768, 512
    mode = "gradient" if any(k in prompt for k in ("渐变", "天空", "晚霞", "极光", "海洋", "星空", "海")) else \
           "geometry" if any(k in prompt for k in ("几何", "抽象", "图案", "图形", "线条", "分形")) else \
           "noise" if any(k in prompt for k in ("噪点", "纹理", "随机")) else \
           "poster"
    rng = random.Random(int(time.time()) % (2**31))

    if mode == "gradient":
        top = palette_rgb[0 if params["applied"] else rng.randint(0, len(palette_rgb) - 1)]
        bottom = palette_rgb[2 if params["applied"] else rng.randint(0, len(palette_rgb) - 1)]
        img = Image.new("RGB", (w, h))
        px = img.load()
        for y in range(h):
            t = y / (h - 1)
            row = tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
            for x in range(w):
                px[x, y] = row
        draw = ImageDraw.Draw(img)
        n_bubble = int(40 * density)
        for _ in range(n_bubble):
            x0 = rng.randint(0, w)
            y0 = rng.randint(0, h)
            r = rng.randint(10, 120)
            col = palette_rgb[rng.randint(3, len(palette_rgb) - 1)]
            draw.ellipse((x0 - r, y0 - r, x0 + r, y0 + r),
                         fill=(col[0], col[1], col[2], 60))
    elif mode == "geometry":
        bg = palette_rgb[-1] if params["applied"] else (rng.randint(20, 60), rng.randint(20, 60), rng.randint(20, 60))
        img = Image.new("RGB", (w, h), tuple(bg))
        draw = ImageDraw.Draw(img)
        n_shape = int(120 * density)
        for _ in range(n_shape):
            shape = rng.choice(["rect", "ellipse", "line", "poly"])
            color = palette_rgb[rng.randrange(len(palette_rgb))]
            if shape == "rect":
                rx = rng.randint(0, w)
                ry = rng.randint(0, h)
                rw = rng.randint(10, 120)
                rh = rng.randint(10, 120)
                draw.rectangle((rx, ry, min(rx + rw, w), min(ry + rh, h)), outline=color, width=2)
            elif shape == "ellipse":
                ex = rng.randint(0, w)
                ey = rng.randint(0, h)
                er = rng.randint(10, 80)
                draw.ellipse((ex - er, ey - er, ex + er, ey + er), outline=color, width=2)
            elif shape == "line":
                draw.line((rng.randint(0, w), rng.randint(0, h),
                           rng.randint(0, w), rng.randint(0, h)), fill=color, width=2)
            else:
                pts = [(rng.randint(0, w), rng.randint(0, h)) for _ in range(4)]
                draw.polygon(pts, outline=color)
    elif mode == "noise":
        base_l = palette_rgb[2]
        span = palette_rgb[4]
        img = Image.new("RGB", (w, h))
        px = img.load()
        for y in range(h):
            for x in range(w):
                g = int(base_l[0] + (span[0] - base_l[0]) * rng.random())
                px[x, y] = (g, g, g)
    else:  # poster：文字海报
        bg = palette_rgb[-1] if params["applied"] else (rng.randint(30, 90), rng.randint(30, 90), rng.randint(30, 90))
        img = Image.new("RGB", (w, h), tuple(bg))
        draw = ImageDraw.Draw(img)
        for _ in range(int(30 * density)):
            x0 = rng.randint(0, w)
            y0 = rng.randint(0, h)
            r = rng.randint(20, 90)
            col = palette_rgb[rng.randrange(len(palette_rgb))]
            draw.ellipse((x0 - r, y0 - r, x0 + r, y0 + r),
                         outline=col, width=2)
        try:
            font = ImageFont.truetype("msyh.ttc", 42)
        except Exception:  # noqa: BLE001
            font = ImageFont.load_default()
        lines = [prompt[i:i + 14] for i in range(0, len(prompt), 14)][:3] or ["生成图片"]
        y = h // 2 - len(lines) * 28
        for line in lines:
            bbox = draw.textbbox((0, 0), line, font=font)
            tw = bbox[2] - bbox[0]
            draw.text(((w - tw) / 2, y), line, fill=(255 - bg[0], 255 - bg[1], 255 - bg[2]), font=font)
            y += 56

    # 底部标注 prompt（poster 模式已包含文字则跳过）
    if mode != "poster":
        draw = ImageDraw.Draw(img)
        try:
            font = ImageFont.truetype("msyh.ttc", 22)
        except Exception:  # noqa: BLE001
            font = ImageFont.load_default()
        draw.text((16, h - 40), prompt[:50], fill=(255, 255, 255), font=font)
    img.save(path, "PNG")
    return f"PIL {mode} (S_c-aware, palette={params['palette_name'] or 'default'})"


class ImageGenerationTool(BaseTool):
    """图像生成工具：根据描述生成 PNG 图片并返回绝对路径（S_c 意识熵驱动）。"""

    name = "image_generation"
    description = ("根据文本描述生成一张 PNG 图片并保存到本地，返回图片绝对路径。"
                   "支持数据图表（折线/柱状/散点/趋势）、渐变/几何/噪点示意图、文字海报。"
                   "配色与图形风格随意识熵 S_c 连续变化（可选 sc_value/sc_state 注入，"
                   "缺省读取实时 S_c）。参数 prompt 为图片内容描述，path 可选（默认自动生成）。")
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string",
                       "description": "图片内容描述，如：近一周气温变化折线图 / 海洋渐变 / 几何抽象图案"},
            "path": {"type": "string",
                     "description": "可选，输出图片绝对路径，默认自动生成到 temp/generated/ 目录"},
            "sc_value": {"type": "number",
                         "description": "可选，显式指定意识熵 S_c 值（0-1），缺省读实时"},
            "sc_state": {"type": "string",
                         "description": "可选，显式指定 S_c 状态（high_entropy/low_entropy/normal）"},
        },
        "required": ["prompt"],
    }

    def run(self, prompt: str, path: str = "",
            sc_value: Optional[float] = None, sc_state: Optional[str] = None,
            _inner: bool = False) -> dict[str, Any]:
        if not prompt or not prompt.strip():
            return {"error": "prompt 不能为空"}
        prompt = prompt.strip()
        if not path:
            gen_dir = _ensure_gen_dir()
            path = os.path.join(gen_dir, _safe_filename(prompt, int(time.time())))
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

        # [20261030] 自主闭环：低质自动重做一次（限1次）
        def _regen_cb():
            if _inner:
                return None
            return self.run(prompt=prompt, path="",
                            sc_value=sc_value, sc_state=sc_state,
                            _inner=True)

        try:
            params = _build_gp(prompt, sc_value=sc_value, sc_state=sc_state)
        except Exception:  # noqa: BLE001
            params = _build_gp(prompt, sc_value=sc_value, sc_state=sc_state)

        # [V8_PIC_NATIVE_20261029] 真图像引擎优先：非图表类请求先走 ComfyUI SD1.5，
        # 服务不可用/失败时自动回退 PIL 程序化兜底（不返回虚假路径）。
        if not _is_chart_request(prompt):
            try:
                from .comfy_img_gen import comfy_image_generate, comfy_available
                if comfy_available(timeout=2.0):
                    _r = comfy_image_generate(prompt, path=path)
                    if _r.get("success") and os.path.exists(_r["path"]):
                        path = _r["path"]
                        _vh = _verify_generated(
                            os.path.abspath(path), prompt,
                            media_type="image",
                            sc_value=sc_value, sc_state=sc_state,
                            params=params, verify_vision=True,
                            regenerate=_regen_cb)
                        _final_path = _vh.get("path") or os.path.abspath(path)
                        return {
                            "success": True,
                            "backend": _r.get("backend", "comfy_sd15"),
                            "prompt": prompt,
                            "path": _final_path,
                            "size_bytes": os.path.getsize(_final_path),
                            "size_px": _probe_px(_final_path),
                            "sc_params": params,
                            "quality_entropy": _vh.get("quality_entropy"),
                            "vision_check": _vh.get("vision_check"),
                            "vision_desc": _vh.get("vision_desc", ""),
                            "record_path": _vh.get("record_path"),
                            "retried": _vh.get("retried", 0),
                        }
                    # ComfyUI 失败：静默回退 PIL（不把失败当结果，也不造假路径）
            except Exception:  # noqa: BLE001
                pass

        if _is_chart_request(prompt):
            try:
                backend = _gen_with_matplotlib(prompt, path, params)
            except Exception as exc:  # noqa: BLE001
                backend = _gen_with_pil(prompt, path, params)
        else:
            backend = _gen_with_pil(prompt, path, params)

        if not os.path.exists(path):
            return {"error": "图片生成失败：输出文件未创建"}
        try:
            from PIL import Image
            with Image.open(path) as im:
                size_px = im.size
        except Exception:  # noqa: BLE001
            size_px = None
        _vh = _verify_generated(
            os.path.abspath(path), prompt, media_type="image",
            sc_value=sc_value, sc_state=sc_state,
            params=params, verify_vision=True,
            regenerate=_regen_cb)
        _final_path = _vh.get("path") or os.path.abspath(path)
        try:
            _final_size = os.path.getsize(_final_path)
        except Exception:  # noqa: BLE001
            _final_size = os.path.getsize(path) if os.path.exists(path) else 0
        return {
            "success": True,
            "backend": backend,
            "prompt": prompt,
            "path": _final_path,
            "size_bytes": _final_size,
            "size_px": _probe_px(_final_path),
            "sc_params": params,
            "quality_entropy": _vh.get("quality_entropy"),
            "vision_check": _vh.get("vision_check"),
            "vision_desc": _vh.get("vision_desc", ""),
            "record_path": _vh.get("record_path"),
            "retried": _vh.get("retried", 0),
        }