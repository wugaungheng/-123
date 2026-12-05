# -*- coding: utf-8 -*-
"""GIF/MP4 动态图生成工具（防路径幻觉加固版 + 意识熵 S_c 驱动）。

背景（V8 路径幻觉修复）：
- 历史故障：模型曾在未真实生成文件的情况下声称
  "已生成 workspace_sandbox/dynamic_spiral.gif"，该文件实际不存在。
- 本工具从源头封堵：调用后必须真实写出文件，并经三重落盘校验
  （文件存在 && size > 0 && 可解码且为多帧动画）后才返回真实绝对路径；
  任一校验失败均返回错误，不返回任何路径。

生成方式：PIL 逐帧绘制程序化动画（纯本地、无外部服务）。
支持主题：
  - spiral（螺旋/旋转粒子）
  - chaos（混沌/分形粒子）
  - wave（正弦波动）/ pulse（呼吸律动）
  - pelican（鹈鹕骑车·海洋平涂可爱风，2D 动画样例同风格，
    平涂块面 + 深色描边 + 马卡龙海洋配色 + 连续运动，可输出 mp4）

意识熵驱动（S_c）：
  经 GenEntropyModulator 将实时 S_c 连续映射为 风格档/配色板/帧率/复杂度/
  节奏/密度；pelican 主题按 S_c 自动调整。保留原有四主题且不依赖 S_c
  （S_c 无信号时旁路，行为与旧版兼容）。
"""

from __future__ import annotations

import math
import os
import random
import re
import time
from typing import Any, List, Optional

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


__all__ = ["GifGenerationTool"]


def _json_safe(obj: Any) -> Any:
    """递归剔除/替换不可 JSON 序列化对象（如 PIL Image 实例）。

    [20261030 FIX] pelican 主题把 SD 背景图（PIL Image）注入 params["_bg_pil"]
    供帧渲染使用，若整包 params 放进返回 dict 的 sc_params，会经 ToolRegistry
    _call_log -> /api/status tool_logs -> flask jsonify 触发
    "Object of type Image is not JSON serializable"。这里对返回链路做兜底清洗：
    仅剔除/置空不可序列化叶子，标量参数原样保留，不改变生成行为。
    """
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return None


_PROJECT_ROOT = str(getattr(config, "PROJECT_ROOT", "") or "")
_GEN_DIR = os.path.join(_PROJECT_ROOT, "temp", "generated")

_W = 640
_H = 400
_N_FRAMES = 36
_DURATION_MS = 70


def _ensure_gen_dir() -> str:
    os.makedirs(_GEN_DIR, exist_ok=True)
    return _GEN_DIR


def _safe_filename(prompt: str, ts: int, ext: str = "gif") -> str:
    stem = re.sub(r"[^\w\u4e00-\u9fff]+", "_", prompt.strip())[:40]
    stem = stem.strip("_") or "anim"
    return f"{stem}_{ts}.{ext}"


def _detect_theme(prompt: str) -> str:
    p = prompt.lower()
    if any(k in p for k in ("鹈鹕", "pelican", "骑车", "自行车", "海洋平涂",
                            "平涂可爱", "栈道", "海边", "海鸥")):
        return "pelican"
    if any(k in p for k in ("螺旋", "spiral", "旋转", "旋涡", "涡旋", "rotat")):
        return "spiral"
    if any(k in p for k in ("混沌", "分形", "chaos", "fractal", "粒子", "湍流")):
        return "chaos"
    if any(k in p for k in ("波浪", "正弦", "wave", "sine", "呼吸", "律动", "pulse")):
        return "wave"
    if any(k in p for k in ("弹跳", "跳动", "心跳", "bounce")):
        return "pulse"
    return "spiral"


# ---------------------------------------------------------------------------
# 平涂可爱辅助：颜色工具 + 描边椭圆/多边形
# ---------------------------------------------------------------------------
def _hex_rgb(h: str) -> tuple[int, int, int]:
    h = (h or "#000000").lstrip("#")
    if len(h) < 6:
        h = (h + "0" * (6 - len(h)))
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _lerp_color(c1: tuple, c2: tuple, t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3))


def _draw_outline_ellipse(draw, box, fill, outline, width=3):
    draw.ellipse(box, fill=fill, outline=outline, width=width)


# ---------------------------------------------------------------------------
# pelican 主题：鹈鹕骑车 · 海洋平涂可爱风（2D 样例风格还原）
# 平涂块面 + 深色描边 + 马卡龙海洋配色 + 连续相位运动
# ---------------------------------------------------------------------------
def _draw_pelican_body(draw, body_c, body_r, fill, outline, width=3):
    """鹈鹕身体：平涂椭圆 + 描边 + 腹部弧线（平涂可爱风）。"""
    x, y = body_c
    draw.ellipse((x - body_r, y - body_r, x + body_r, y + body_r),
                 fill=fill, outline=outline, width=width)
    draw.arc((x - body_r, y - body_r, x + body_r, y + body_r),
             start=30, end=150, fill=outline, width=2)


# [V8_FIX_20261029-2] pelican 主题内容级随机化：构图/配色/尺寸/朝向/描边
# 由 _vseed 派生布局，保证同 prompt 每次调用产生肉眼可见不同的画面。
_PELICAN_PALETTES: list[list[str]] = [
    # 0 马卡龙海洋（原默认）
    ["#E0FBFC", "#98C1D9", "#3D5A80", "#2EC4B6", "#0B132B", "#FFF6E6",
     "#FFC6C6", "#FFD6E0"],
    # 1 黄昏海风（暖橙粉紫）
    ["#FFD6A5", "#FF9F6E", "#6A6875", "#457B9D", "#1D3557", "#FFE8D6",
     "#FFAFCC", "#FADADD"],
    # 2 冷冽深海（深蓝青）
    ["#A9BCD6", "#5D8392", "#0B395B", "#087E8B", "#011638", "#E8F1F2",
     "#98C1D9", "#7DB9B6"],
    # 3 春日清新（粉绿）
    ["#BDE0FE", "#A2D2FF", "#4A6FA5", "#06B49A", "#2B2D42", "#FFF1E5",
     "#FFAFCC", "#CDB4DB"],
]


def _pelican_layout(seed: int) -> dict[str, Any]:
    """由随机种子派生 pelican 构图参数（内容级，肉眼可见差异）。"""
    rng = random.Random((seed or 0) ^ 0x5EED)
    palette = _PELICAN_PALETTES[rng.randrange(len(_PELICAN_PALETTES))]
    return {
        "palette": palette,          # 配色板（多套切换）
        "scale": rng.uniform(0.78, 1.18),        # 主体缩放
        "offset_x": rng.randint(-70, 90),         # 主体横向偏移
        "flip": rng.random() < 0.42,              # 是否水平镜像（朝向随机）
        "stroke_w": rng.randint(2, 4),            # 描边粗细（笔触感）
        "sun_x": rng.randint(30, 210),            # 太阳位置
        "sun_y": rng.randint(36, 110),
        "cloud_n": rng.randint(2, 4),             # 云数量
        "bird_n": rng.randint(2, 4),              # 海鸥数量
        "boat_n": rng.randint(1, 2),              # 帆船数量
        "wheel_r": rng.uniform(40, 54),           # 车轮半径
        "board_y": rng.uniform(0.72, 0.84),       # 栈道水平线位置
        "sea_y": rng.uniform(0.56, 0.68),          # 海平面位置
        "pedal_speed": rng.uniform(1.6, 2.6),      # 蹬踏速率
        "wing_amp": rng.uniform(6, 18),            # 翅膀摆幅
        "beak_w": rng.uniform(40, 54),             # 喙长
    }


# [V8_FIX_20261029-2] prompt 语义 → 布局/配色映射（让不同描述产生不同画面）
_MOOD_RULES: list[tuple[tuple[str, ...], str, dict[str, Any]]] = [
    # (命中词, mood_name, 布局覆盖)
    (("sunset", "黄昏", "日落", "晚霞", "dusk"), "sunset",
     {"palette": _PELICAN_PALETTES[1], "sun_y": 96, "flip": False,
      "sea_y": 0.60, "board_y": 0.82}),
    (("night", "夜晚", "星空", "月光", "moon"), "night",
     {"palette": _PELICAN_PALETTES[2], "sun_y": 42, "scale": 0.92,
      "sea_y": 0.64, "board_y": 0.80}),
    (("rain", "下雨", "雨天", "rainy"), "rain",
     {"palette": _PELICAN_PALETTES[2], "cloud_n": 4, "flip": True,
      "sun_y": 96, "sea_y": 0.66}),
    (("spring", "春天", "春日"), "spring",
     {"palette": _PELICAN_PALETTES[3], "cloud_n": 3, "bird_n": 4,
      "board_y": 0.74}),
    (("sad", "悲伤", "忧郁", "blue"), "sad",
     {"palette": _PELICAN_PALETTES[2], "scale": 0.85, "offset_x": -40,
      "flip": True, "wing_amp": 20}),
    (("happy", "开心", "欢乐", "阳光"), "happy",
     {"palette": _PELICAN_PALETTES[0], "sun_x": 190, "sun_y": 45,
      "bird_n": 4, "wing_amp": 18}),
    (("rainbow", "彩虹", "colorful", "彩色"), "rainbow",
     {"palette": _PELICAN_PALETTES[3], "bird_n": 4, "boat_n": 2}),
    (("minimal", "极简", "简约"), "minimal",
     {"palette": _PELICAN_PALETTES[0], "cloud_n": 2, "bird_n": 2,
      "boat_n": 1, "scale": 0.9}),
]


def _mood_seed(prompt: str) -> int:
    """由 prompt 文本派生稳定哈希种子（mood 语义种子）。"""
    h = 0
    for ch in str(prompt or ""):
        h = (h * 31 + ord(ch)) & 0x7FFFFFFF
    return h


def _apply_prompt_mood(layout: dict[str, Any], prompt: str) -> None:
    """命中 mood 关键词时覆盖布局，使不同描述产出不同画面（更改优化）。"""
    p = str(prompt or "").lower()
    for keys, _mood, overrides in _MOOD_RULES:
        if any(k.lower() in p for k in keys):
            for k, v in overrides.items():
                if k == "palette" and isinstance(v, list):
                    layout[k] = v
                else:
                    layout[k] = v
            layout["mood"] = _mood
            break


def _frame_pelican(frame: int, total: int, params: dict[str, Any]) -> Any:
    from PIL import Image, ImageDraw

    # [V8_PIC_NATIVE_20261029] SD 真图背景注入：若 ComfyUI 已生成背景图
    # （海洋木栈道海景），以此为底避免纯平涂；前景动画元素照常叠加。
    _bg = params.get("_bg_pil") or None
    if _bg is not None:
        img = _bg.copy()
    else:
        img = Image.new("RGB", (_W, _H))
    draw = ImageDraw.Draw(img)

    # [V8_FIX_20261029-2] 内容级布局：由 _vseed 派生配色/构图/尺寸/朝向，
    # 使同 prompt 每次生成的画面肉眼可见不同（不再只是相位/参数微抖动）
    _layout = params.get("_layout") or _pelican_layout(int(params.get("_vseed", 0) or 0))
    colors = [c for c in (_layout.get("palette") or params.get("colors") or [])]
    while len(colors) < 8:
        colors.append(colors[-1] if colors else "#FFFFFF")
    sky_top = _hex_rgb(colors[0])       # 浅蓝
    sky_mid = _hex_rgb(colors[5])       # 米白粉
    sea_deep = _hex_rgb(colors[2])      # 深蓝
    sea_light = _hex_rgb(colors[1])     # 中蓝
    teal = _hex_rgb(colors[3])          # 青绿
    stroke = _hex_rgb(params.get("stroke") or "#0B132B")
    white = (255, 255, 255)
    sun_c = _hex_rgb(colors[6]) if len(colors) > 6 else (255, 198, 198)
    sand = _hex_rgb(colors[5]) if len(colors) > 5 else (255, 246, 230)
    orange = _hex_rgb("#FF9F6E")
    bike_blue = _hex_rgb("#3399CC")
    eye_b = (20, 20, 30)

    motion = float(params.get("motion", 1.0) or 1.0)
    density = float(params.get("density", 1.0) or 1.0)
    complexity = float(params.get("complexity", 1.0) or 1.0)
    # [V8_FIX_20261029] phase 偏移接兜底随机种子：破坏确定性复刻
    phase = (frame / total) * 2.0 * math.pi + float(params.get("_phase_offset", 0.0))

    # --- 天空渐变（逐行）；有 SD 真图背景时跳过纯色天空 ---
    _sea_y = int(_H * _layout.get("sea_y", 0.62))
    if _bg is None:
        px = img.load()
        for y in range(_sea_y):
            t = y / (int(_H * 0.62) - 1)
            col = _lerp_color(sky_top, sky_mid, t)
            for x in range(_W):
                px[x, y] = col

    # --- 太阳（位置随布局变动） ---
    sun_r = int((26 + 4 * math.sin(phase * 0.5) * motion) * _layout.get("scale", 1.0))
    _sun_x, _sun_y = int(_layout.get("sun_x", 52)), int(_layout.get("sun_y", 54))
    draw.ellipse((_sun_x - sun_r, _sun_y - sun_r, _sun_x + sun_r, _sun_y + sun_r),
                 fill=sun_c)

    # --- 云朵（横移，受 rhythm 控制） ---
    n_cloud = int(_layout.get("cloud_n", 3))
    for i in range(n_cloud):
        cx = (i * 190 + frame * (3.2 + i * 0.6) * motion) % (_W + 120) - 60
        cy = 44 + i * 34
        r = 16 + i * 4
        for dx, dy, rr in ((-8, 3, r), (8, 4, r * 0.8), (0, -6, r * 1.1)):
            draw.ellipse((cx + dx - rr, cy + dy - rr, cx + dx + rr, cy + dy + rr),
                         fill=white)

    # --- 海面（水平带 + 波浪弧线）；有 SD 真图背景时跳过纯色海面 ---
    sea_y = _sea_y
    if _bg is None:
        for y in range(sea_y, _H):
            t = (y - sea_y) / max(1, (_H - sea_y - 1))
            px_row = _lerp_color(sea_light, sea_deep, t) if t < 0.4 else \
                _lerp_color(sea_light, sea_deep, 0.4 + (t - 0.4) * 0.7)
            for x in range(_W):
                px[x, y] = px_row
    # 海浪泡沫/波纹：随帧移动的白色弧线
    wave_n = int(4 * density)
    for w in range(wave_n):
        wy = sea_y + 14 + w * 22 + int(3 * math.sin(phase + w))
        off = (frame * (1.5 + w * 0.7) * motion) % (_W + 80) - 40
        pts = []
        for sx in range(0, _W + 8, 8):
            x = sx
            yv = wy + math.sin((sx + off) / 46.0 + phase * 0.8 + w) * 3.5
            pts.append((x, yv))
        draw.line(pts, fill=_lerp_color(white, teal, 0.35), width=2)

    # --- 沙滩/木栈道（前景区，左中向远收缩） ---
    board_y = int(_H * _layout.get("board_y", 0.78))
    draw.polygon([(0, _H), (0, board_y), (150, int(_H * 0.66)),
                  (int(_W * 0.5), int(_H * 0.66)), (int(_W * 0.62), _H)],
                 fill=sand)
    # 栈道木板（斜向透视）
    n_boards = int(6 + round(density * 4))
    for b in range(n_boards):
        t = b / n_boards
        y0 = int(board_y + (_H - board_y) * 0.25 * t)
        x_left = int(150 * (1 - t) ** 1.3)
        x_right = int(150 + 150 * (1 - t) * 1.0 + 150 * t * 0.25)
        draw.line((x_left, y0, x_right, y0), fill=stroke, width=2)

    # --- 海鸥（横移飞动） ---
    n_bird = int(_layout.get("bird_n", 3))
    for b in range(n_bird):
        bx = (_W * 0.15 + frame * (7 + b * 2.5) * motion + b * 150) % (_W + 100) - 50
        by = 96 + b * 26 + int(4 * math.sin(phase * 1.3 + b * 2.0))
        flap = int(5 * math.sin(phase * 1.7 + b * 0.5) * motion)
        draw.line((bx - 10, by - flap, bx, by + 2), fill=white, width=3)
        draw.line((bx + 10, by - flap, bx, by + 2), fill=white, width=3)

    # --- 自行车 + 鹈鹕（主体，带连续运动；[V8_FIX_20261029-2] 内容级布局） ---
    _s = _layout.get("scale", 1.0)
    cx, cy = _W // 2 + int(_layout.get("offset_x", 0)), int(_H * 0.60)
    wheel_r = int(_layout.get("wheel_r", 46) * _s)
    wl = (cx - 38, cy + 12)   # 后轮
    wr = (cx + 56, cy + 12)   # 前轮
    rot = phase * _layout.get("pedal_speed", 2.2) * motion  # 轮子转速受 motion 控制
    _sw = int(_layout.get("stroke_w", 3))

    def _wheel(pos, ang):
        x0, y0 = pos
        draw.ellipse((x0 - wheel_r, y0 - wheel_r, x0 + wheel_r, y0 + wheel_r),
                     fill=bike_blue, outline=stroke, width=4)
        draw.ellipse((x0 - 7, y0 - 7, x0 + 7, y0 + 7), fill=white, outline=stroke, width=2)
        for k in range(5):
            a0 = ang + k * math.pi * 2 / 5
            a1 = a0 + math.pi
            draw.line((x0 + math.cos(a0) * (wheel_r - 9), y0 + math.sin(a0) * (wheel_r - 9),
                       x0 + math.cos(a1) * (wheel_r - 9), y0 + math.sin(a1) * (wheel_r - 9)),
                      fill=white, width=_sw)

    _wheel(wl, rot)
    _wheel(wr, -rot * 0.85)

    # 车架（平涂块面 + 描边）
    draw.polygon([(wl[0] + 6, wl[1] - 6), (wr[0] - 4, wr[1] - 8),
                  (cx + 22, cy - 34), (cx + 6, cy - 6)],
                 fill=_hex_rgb("#E0FBFC"), outline=stroke, width=_sw)
    draw.ellipse((cx + 8, cy - 30, cx + 30, cy - 8), fill=bike_blue, outline=stroke, width=_sw)
    draw.line((wr[0] - 2, wr[1] - 10, cx + 14, cy - 24), fill=stroke, width=4)
    draw.line((wl[0] + 2, wl[1] - 12, cx + 6, cy - 10), fill=stroke, width=4)
    # 车把 + 座垫
    draw.line((cx + 2, cy - 8, cx - 10, cy - 14), fill=stroke, width=4)
    draw.ellipse((cx + 12, cy - 44, cx + 30, cy - 34), fill=stroke, width=2)
    # 脚踏 + 蹬腿
    pedal = rot * 2.0
    hip = (cx + 30, cy - 30)
    foot_l = (cx + 20 + int(16 * math.cos(pedal)), cy - 12 + int(16 * math.sin(pedal)))
    foot_r = (cx + 20 - int(16 * math.cos(pedal)), cy - 12 - int(16 * math.sin(pedal)))
    draw.line((hip[0] - 10, hip[1] - 2, foot_l[0], foot_l[1]), fill=stroke, width=5)
    draw.line((hip[0] + 4, hip[1] - 6, foot_r[0], foot_r[1]), fill=stroke, width=5)
    for fx, fy in (foot_l, foot_r):
        draw.ellipse((fx - 6, fy - 3, fx + 6, fy + 3), fill=stroke)

    # 鹈鹕身体（白身平涂 + 描边；头颈、大嘴、翅、尾）
    body_c, body_r = (cx + 26, cy - 78), int(34 * _s)
    wing_amp = int(_layout.get("wing_amp", 12) * math.sin(phase * 1.5) * motion)
    # 尾巴
    draw.polygon([(body_c[0] - body_r + 4, body_c[1] + 6),
                  (body_c[0] - body_r - 22 - int(4 * math.sin(phase * 1.1) * motion), body_c[1] + 16),
                  (body_c[0] - body_r + 2, body_c[1] + 22)],
                 fill=teal, outline=stroke, width=_sw)
    # 身体
    _draw_pelican_body(draw, body_c, body_r, white, stroke)
    # 翅膀（摆动）
    draw.ellipse((body_c[0] - 6, body_c[1] + wing_amp,
                  body_c[0] + 44, body_c[1] + 20 + wing_amp),
                 fill=sand, outline=stroke, width=_sw)
    # 头 + 眼睛 + 大嘴（橙）
    head_c = (body_c[0] + 40, body_c[1] - 26)
    draw.ellipse((head_c[0] - 15, head_c[1] - 15, head_c[0] + 15, head_c[1] + 15),
                 fill=white, outline=stroke, width=_sw)
    # 嘴（大而圆润的鹈鹕喙，随帧轻微张合）
    beak_open = 3 + int(3 * abs(math.sin(phase * 1.2)) * motion)
    _bw = int(_layout.get("beak_w", 46))
    draw.polygon([(head_c[0] + 8, head_c[1] + 2),
                  (head_c[0] + _bw, head_c[1] - 2 + beak_open),
                  (head_c[0] + 8, head_c[1] + 12)],
                 fill=orange, outline=stroke, width=_sw)
    draw.ellipse((head_c[0] + _bw - 4, head_c[1] - 1 + beak_open,
                  head_c[0] + _bw + 6, head_c[1] + 8 + beak_open),
                 fill=orange, outline=stroke, width=2)
    # 眼（黑点，随帧眨眼/看前方）
    eye_x = head_c[0] + 7 - int(2 * math.sin(phase * 2.0) * motion)
    ey_x, ey_y, ey_r = eye_x, head_c[1] - 9, 3
    draw.ellipse((ey_x - ey_r, ey_y - ey_r, ey_x + ey_r, ey_y + ey_r),
                 fill=eye_b)
    # 蓝冠羽
    draw.polygon([(head_c[0] - 6, head_c[1] - 12),
                  (head_c[0] - 2 - int(5 * math.sin(phase * 1.3) * motion), head_c[1] - 30),
                  (head_c[0] + 6, head_c[1] - 14)],
                 fill=teal, outline=stroke, width=2)
    # 脖子连接
    draw.line((head_c[0] - 4, head_c[1] + 12, body_c[0] + 22, body_c[1] - 6),
              fill=white, width=int(10 * _s))

    # --- 装饰元素（复杂度/密度） ---
    if complexity >= 0.8:
        # 帆船（数量随布局）
        for boat in range(int(_layout.get("boat_n", 1))):
            bx = (frame * (2.0 + boat * 0.4) * motion + boat * 260) % (_W + 80) - 40
            by = sea_y + 18 + boat * 20
            draw.polygon([(bx, by), (bx - 16, by), (bx + 6, by)],
                         fill=_lerp_color(white, teal, 0.4), outline=stroke, width=2)
        # 小鱼（泡泡）
        for bb in range(int(2 + density * 2)):
            bx2 = (_W * 0.1 + bb * 37 + frame * (1.2 + bb * 0.5) * motion) % (_W + 60) - 30
            by2 = sea_y + 26 + bb * 22
            draw.ellipse((bx2, by2 - 3, bx2 + 14, by2 + 3), fill=_lerp_color(teal, white, 0.4))
            draw.line((bx2 + 14, by2 - 1, bx2 + 22, by2 - 5), fill=stroke, width=2)
    # 浪花点缀
    for sp in range(int(8 * density)):
        sx2 = (sp * 83 + frame * 3.0 * motion) % (_W + 80) - 40
        sy2 = sea_y + 8 + (sp % 3) * 12
        draw.ellipse((sx2, sy2 - 2, sx2 + 6, sy2 + 2), fill=white)
    # [V8_FIX_20261029-2] 水平镜像翻转（朝向随机化）
    if _layout.get("flip"):
        img = img.transpose(Image.FLIP_LEFT_RIGHT)
    return img


def _outline_polygon(draw, pts, fill, outline, width=3):
    import math
    draw.polygon(pts, fill=fill, outline=outline, width=width)


def _pelican_wing(draw, p0, p1, p2, fill, stroke, width=3):
    draw.polygon([p0, p1, p2], fill=fill, outline=stroke, width=width)


def _outline_line(draw, pts, fill, width=3):
    draw.line(pts, fill=fill, width=width)


def _frame_spiral(frame: int, total: int, params: dict[str, Any] | None = None) -> Any:
    from PIL import Image, ImageDraw
    params = params or {}
    img = Image.new("RGB", (_W, _H), (8, 10, 20))
    draw = ImageDraw.Draw(img)
    cx, cy = _W // 2, _H // 2
    rng = random.Random(7 ^ int(params.get("_vseed", 0)))  # [V8_FIX] 种子变异防复刻
    base = (frame / total) * 2 * math.pi
    n = int(260 * float(params.get("density", 1.0) or 1.0))
    n = max(60, min(400, n))
    for i in range(n):
        t = i / max(1, n)
        ang = base + t * 14.0 * math.pi
        rad = 24 + t * (min(cx, cy) - 40)
        x = cx + math.cos(ang) * rad
        y = cy + math.sin(ang) * rad * 0.72
        hue = int((t * 360 + frame * 6) % 360)
        col = _hsv_to_rgb(hue / 360.0, 0.85, 1.0)
        r0 = int(1 + 3.5 * (1 - t))
        draw.ellipse((x - r0, y - r0, x + r0, y + r0), fill=col)
    draw.ellipse((cx - 6, cy - 6, cx + 6, cy + 6), fill=(255, 255, 255))
    return img


def _frame_chaos(frame: int, total: int, params: dict[str, Any] | None = None) -> Any:
    from PIL import Image, ImageDraw
    params = params or {}
    img = Image.new("RGB", (_W, _H), (6, 8, 16))
    draw = ImageDraw.Draw(img)
    rng = random.Random((11 + frame) ^ int(params.get("_vseed", 0)))  # [V8_FIX] 种子变异防复刻
    cx, cy = _W // 2, _H // 2
    n_streams = 4
    for s in range(n_streams):
        x0, y0 = cx + rng.randint(-60, 60), cy + rng.randint(-50, 50)
        ang = rng.uniform(0, 2 * math.pi)
        pts = []
        x, y = x0, y0
        for step in range(120):
            ang += rng.uniform(-0.45, 0.45)
            vx = math.cos(ang) * (0.4 + 0.9 * (step / 120.0))
            vy = math.sin(ang) * (0.4 + 0.9 * (step / 120.0))
            x += vx * 3.2
            y += vy * 3.2
            pts.append((x, y))
        tail = 60
        start = min(frame * 3, len(pts) - tail)
        seg = pts[max(0, start - frame): start + tail][:tail]
        for i in range(1, len(seg)):
            col = _hsv_to_rgb(((s * 0.25 + i * 0.004 + frame * 0.004) % 1.0), 0.9, 1.0)
            draw.line((seg[i - 1], seg[i]), fill=col, width=2)
    return img


def _frame_wave(frame: int, total: int, params: dict[str, Any] | None = None) -> Any:
    from PIL import Image, ImageDraw
    params = params or {}
    img = Image.new("RGB", (_W, _H), (8, 12, 26))
    draw = ImageDraw.Draw(img)
    phase = (frame / total) * 2 * math.pi + float(params.get("_phase_offset", 0.0))  # [V8_FIX] phase 变异
    n_waves = 4 + int(float(params.get("density", 1.0) or 1.0) * 2)
    for w in range(min(n_waves, 7)):
        amp = 42 + w * 14
        base_y = 90 + w * 72
        speed = 1.0 + w * 0.35
        pts = []
        for x in range(0, _W, 4):
            y = base_y + math.sin(x / 90.0 * speed + phase + w) * amp * 0.5
            pts.append((x, y))
        col = _hsv_to_rgb((0.52 + w * 0.09 + frame * 0.002) % 1.0, 0.8, 1.0)
        draw.line(pts, fill=col, width=3)
    return img


def _frame_pulse(frame: int, total: int, params: dict[str, Any] | None = None) -> Any:
    from PIL import Image, ImageDraw
    params = params or {}
    img = Image.new("RGB", (_W, _H), (10, 8, 20))
    draw = ImageDraw.Draw(img)
    cx, cy = _W // 2, _H // 2
    t = (frame / total + float(params.get("_phase_offset", 0.0)) / (2 * math.pi)) % 1.0  # [V8_FIX] phase 变异
    for ring in range(5):
        rad = (60 + ring * 52 + t * 52) % (min(cx, cy) + 40)
        alpha_r = max(0.0, 1.0 - ring / 5.0 - t * 0.4)
        col = _hsv_to_rgb((0.82 + ring * 0.05 + t * 0.1) % 1.0, 0.85, 0.8)
        draw.ellipse((cx - rad, cy - rad, cx + rad, cy + rad),
                     outline=col, width=2 + int(8 * alpha_r))
    return img


def _hsv_to_rgb(h: float, s: float, v: float) -> tuple[int, int, int]:
    i = int(h * 6.0)
    f = h * 6.0 - i
    p = v * (1.0 - s)
    q = v * (1.0 - f * s)
    tt = v * (1.0 - (1.0 - f) * s)
    i %= 6
    r, g, b = ((v, tt, p), (q, v, p), (p, v, tt),
               (p, q, v), (tt, p, v), (v, p, q))[i]
    return int(r * 255), int(g * 255), int(b * 255)


def _body_pelican_tail(draw, body_c, body_r, teal, stroke):
    pass


def _frame_saver(path: str, frames: List[Any], duration_ms: int = 40) -> None:
    """gif 落盘（保留所有旧主题能力）。"""
    frames[0].save(path, save_all=True, append_images=frames[1:],
                   duration=duration_ms, loop=0, optimize=False)


def _write_mp4(path: str, frames: List[Any], fps: int = 20) -> None:
    """用 cv2 写 mp4（venv 含 opencv）。"""
    import cv2
    import numpy as np

    h, w = frames[0].size[1], frames[0].size[0]
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(path, fourcc, float(fps), (w, h))
    for fr in frames:
        frame = np.array(fr)
        bgr = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
        writer.write(bgr)
    writer.release()


def _verify_mp4(path: str) -> tuple[bool, str, int]:
    try:
        import cv2
        cap = cv2.VideoCapture(path)
        n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        cap.release()
        ok = os.path.getsize(path) > 0 and n > 1 and w > 0 and h > 0
        return ok, f"mp4 frames={n} {w}x{h}", n
    except Exception as exc:  # noqa: BLE001
        return False, f"verify_error:{exc}", 0


class GifGenerationTool(BaseTool):
    """GIF/MP4 动态图生成工具：真实写盘 + 落盘校验，杜绝路径幻觉。"""

    name = "gif_generation"
    description = (
        "根据描述生成一张真实的 GIF 或 MP4 动态图并保存到本地（纯本地 PIL 程序化动画，"
        "无需外部服务）。支持主题：鹈鹕骑车/海洋平涂可爱(pelican)、螺旋/旋转(spiral)、"
        "混沌/分形/粒子(chaos)、波浪/正弦(wave)、呼吸/律动(pulse)，未命中时默认螺旋动画。"
        "参数 prompt 必填，path 可选（默认自动生成到 temp/generated/），fmt 可选 gif/mp4"
        "（默认 gif）。支持 sc_value/sc_state 显式注入意识熵（可选，缺省读取实时 S_c）。"
        "防幻觉铁律：只有真实写盘且校验通过（文件存在且 size>0 且为多帧）才返回 path；"
        "校验失败返回 error，绝不返回不存在的路径。"
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string",
                       "description": "动画内容描述，如：鹈鹕骑车海洋平涂可爱风 / 彩色螺旋动态图"},
            "path": {"type": "string",
                     "description": "可选，输出文件绝对路径，默认自动生成到 temp/generated/"},
            "fmt": {"type": "string", "enum": ["gif", "mp4"],
                    "description": "输出格式，默认 gif"},
            "sc_value": {"type": "number",
                         "description": "可选，显式指定意识熵 S_c 值（0-1），缺省读实时"},
            "sc_state": {"type": "string",
                         "description": "可选，显式指定 S_c 状态（high_entropy/low_entropy/normal）"},
        },
        "required": ["prompt"],
    }

    def run(self, prompt: str = "", path: str = "", fmt: str = "gif",
            sc_value: Optional[float] = None, sc_state: Optional[str] = None,
            _inner: bool = False) -> dict[str, Any]:
        if not prompt or not prompt.strip():
            return {"success": False, "error": "prompt 不能为空，未生成任何文件"}
        prompt = prompt.strip()
        fmt = (fmt or "gif").lower().lstrip(".")
        if fmt not in ("gif", "mp4"):
            return {"success": False, "error": f"不支持的输出格式: {fmt}，仅支持 gif/mp4"}
        if not path:
            gen_dir = _ensure_gen_dir()
            path = os.path.join(gen_dir, _safe_filename(prompt, int(time.time()), fmt))
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

        theme = _detect_theme(prompt)
        # 意识熵驱动：S_c -> 生成参数（fail-safe）
        try:
            params = _gen_gp(prompt, sc_value, sc_state)
        except Exception:  # noqa: BLE001
            params = _gen_gp(prompt, sc_value, sc_state)
        # [V8_FIX_20261029] 兜底随机化：注入随机种子+参数变异，避免确定性复刻。
        # 背景：WGH 两连败后 gif_generation 兜底，纯程序化绘制同参数逐字节相同，
        # 产出与历史旧图 MD5 完全一致（1793278012.gif == 20:16 旧图 998e829b…），
        # 被 verify 以"内容相同"顶包通过。此处每次调用注入随机 phase/振幅/密度
        # 抖动，保证同 prompt 每次落盘产物不同；帧间差异仍满足多帧动画核验。
        _vseed = int((time.time() * 1000) % 1000000007) ^ random.getrandbits(31)
        _vrng = random.Random(_vseed)
        params = dict(params or {})
        params["_vseed"] = _vseed
        params["_phase_offset"] = _vrng.uniform(0.0, 2 * math.pi)
        # [V8_FIX_20261029-2] 注入内容级布局：pelican 主题由 vseed + prompt 语义派生
        _layout = _pelican_layout(_vseed ^ _mood_seed(prompt))
        _apply_prompt_mood(_layout, prompt)
        params["_layout"] = _layout
        for _pk in ("motion", "density", "complexity", "rhythm"):
            try:
                _pv = float(params.get(_pk, 1.0) or 1.0)
                params[_pk] = max(0.4, _pv * _vrng.uniform(0.85, 1.15))
            except Exception:  # noqa: BLE001
                pass
        duration_ms = int(params.get("duration_ms", _DURATION_MS) or _DURATION_MS)
        fps = int(params.get("fps", 24) or 24)
        n_frames = int(params.get("n_frames", _N_FRAMES) or _N_FRAMES)
        if n_frames < 8:
            n_frames = _N_FRAMES

        # [20261030] 自主闭环：低质产物自动以新种子重做一次（限1次）
        def _regen_cb():
            if _inner:
                return None
            return self.run(prompt=prompt, fmt=fmt,
                            sc_value=sc_value, sc_state=sc_state,
                            _inner=True)

        try:
            frames: list[Any] = []
            # [V8_PIC_NATIVE_20261029] pelican 主题接入 SD 真图背景：
            # 先用 ComfyUI 生成一张海洋木栈道海景作为底图，前景动画元素照常叠加。
            # ComfyUI 不可用/失败时保持纯 PIL 兜底（不改变原行为）。
            _bg_pil = None
            if theme == "pelican":
                try:
                    from .comfy_img_gen import comfy_image_generate, comfy_available
                    if comfy_available(timeout=2.0):
                        _bgr = comfy_image_generate(
                            "beach boardwalk by the sea at golden hour, gentle waves, "
                            "wooden path, soft sky, background scenery, no people, "
                            "no vehicles, no animals", timeout=90)
                        if _bgr.get("success") and os.path.exists(_bgr["path"]):
                            from PIL import Image as _PILImage
                            _bg_pil = _PILImage.open(_bgr["path"]).convert("RGB").resize((_W, _H))
                            params = dict(params or {})
                            params["_bg_pil"] = _bg_pil
                except Exception:  # noqa: BLE001
                    _bg_pil = None
            for i in range(n_frames):
                if theme == "chaos":
                    frames.append(_frame_chaos(i, n_frames, params))
                elif theme == "wave":
                    frames.append(_frame_wave(i, n_frames, params))
                elif theme == "pulse":
                    frames.append(_frame_pulse(i, n_frames, params))
                elif theme == "pelican":
                    frames.append(_frame_pelican(i, n_frames, params))
                else:
                    frames.append(_frame_spiral(i, n_frames, params))

            if fmt == "mp4":
                _write_mp4(path, frames, fps=fps)
                ok, verify_msg, n_frames_out = _verify_mp4(path)
                if not ok:
                    return {
                        "success": False,
                        "error": f"MP4 落盘校验失败: {verify_msg}",
                        "theme": theme,
                        "path": None,
                    }
                size = os.path.getsize(path)
                _vh = _verify_generated(
                    os.path.abspath(path), prompt, media_type="animation",
                    sc_value=sc_value, sc_state=sc_state,
                    params=params, verify_vision=True,
                    regenerate=_regen_cb if _regen_cb else None)
                _final_path = _vh.get("path") or os.path.abspath(path)
                try:
                    _final_size = os.path.getsize(_final_path)
                except Exception:  # noqa: BLE001
                    _final_size = size
                return {
                    "success": True,
                    "theme": theme,
                    "prompt": prompt,
                    "path": _final_path,
                    "size_bytes": _final_size,
                    "frames": n_frames_out,
                    "fmt": "mp4",
                    "fps": fps,
                    "sc_params": _json_safe(params),
                    "quality_entropy": _vh.get("quality_entropy"),
                    "vision_check": _vh.get("vision_check"),
                    "vision_desc": _vh.get("vision_desc", ""),
                    "record_path": _vh.get("record_path"),
                    "retried": _vh.get("retried", 0),
                }
            # gif 落盘 + 三重校验
            _frame_saver(path, frames, duration_ms)  # GIF 落盘（保留旧主题能力）
            try:
                size = os.path.getsize(path)
                from PIL import Image
                with Image.open(path) as im:
                    im.seek(0)
                    n_gif = getattr(im, "n_frames", 1)
            except Exception as exc:  # noqa: BLE001
                return {
                    "success": False, "error": f"GIF 落盘校验失败（文件异常）: {exc}",
                    "theme": theme, "path": None,
                }
            if size <= 0:
                return {"success": False,
                        "error": "GIF 落盘校验失败：文件大小为 0（空文件不视为产物）",
                        "theme": theme, "size_bytes": size, "path": None}
            if n_gif < 2:
                return {"success": False, "error": "GIF 落盘校验失败：非多帧动画",
                        "theme": theme, "frames": n_gif, "path": None}
            _vh = _verify_generated(
                os.path.abspath(path), prompt, media_type="animation",
                sc_value=sc_value, sc_state=sc_state,
                params=params, verify_vision=True,
                regenerate=_regen_cb if _regen_cb else None)
            _final_path = _vh.get("path") or os.path.abspath(path)
            try:
                _final_size = os.path.getsize(_final_path)
            except Exception:  # noqa: BLE001
                _final_size = size
            return {
                "success": True, "theme": theme, "prompt": prompt,
                "path": _final_path, "size_bytes": _final_size,
                "frames": n_gif, "fmt": "gif", "duration_ms": duration_ms,
                "sc_params": _json_safe(params),
                "quality_entropy": _vh.get("quality_entropy"),
                "vision_check": _vh.get("vision_check"),
                "vision_desc": _vh.get("vision_desc", ""),
                "record_path": _vh.get("record_path"),
                "retried": _vh.get("retried", 0),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "success": False,
                "error": f"{fmt.upper()} 生成失败: {exc}",
                "theme": theme,
            }


def _gen_gp(prompt: str, sc_value, sc_state) -> dict[str, Any]:
    """统一入口（含兜底）。"""
    return _build_gp(prompt, sc_value=sc_value, sc_state=sc_state)


def _frame_frames(frames: list, path: str, duration_ms: int) -> None:
    frames[0].save(path, save_all=True, append_images=frames[1:],
                   duration=duration_ms, loop=0, optimize=False)