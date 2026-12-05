# -*- coding: utf-8 -*-
"""生成自主闭环校验（Vision-Verify Loop）。

把「感知 -> S_c -> 生成调控器 -> 真生成后端 -> 视觉看产物 -> 质量熵评估 -> 经验回写 -> 低质自动重做」
串成智能体的自主闭环：产物落盘后自动执行
  1) 抽帧（gif/mp4 取中间帧；图片直接用原图）
  2) 视觉模型（qwen2.5vl）看画面，核验与 prompt 是否相关、画面是否完整
  3) 质量熵评估（visual_quality_entropy）得到 Q_e ∈ [0,1]
  4) 经验回写 logs/visual_quality_entropy.jsonl
  5) Q_e 低于阈值且有重试额度时，自动以新随机种子重生成一次再验

本模块只做"生成后的自检自证"，不改变智能体选工具/选路逻辑（非强制路由）。
任何异常均 fail-safe 返回，绝不阻断生成主链。
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable, Optional
__all__ = ["verify_generated"]

try:
    from ..multimodal import vision_describe as _vision_describe
except Exception:  # noqa: BLE001
    _vision_describe = None

try:
    from ..tools.visual_quality_entropy import (
        evaluate_image as _eval_image,
        evaluate_animation as _eval_animation,
        record_quality_entry as _record_quality,
    )
except Exception:  # noqa: BLE001
    _eval_image = None
    _eval_animation = None
    _record_quality = None

_QUALITY_THRESHOLD = float(os.environ.get("V8_GEN_QUALITY_THRESHOLD", "0.34") or 0.34)
_MAX_RETRY = int(os.environ.get("V8_GEN_VERIFY_RETRY", "1") or 1)


def _media_type_of(path: str, media_type: str = "") -> str:
    if media_type in ("image", "animation"):
        return media_type
    ext = os.path.splitext(path)[1].lower()
    return "animation" if ext in (".gif", ".mp4") else "image"


def _extract_mid_frame(path: str) -> str:
    """抽动画中间帧为 png；图片直接原样返回；失败返回空串。"""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
        return path
    try:
        from PIL import Image
        frame_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "temp", "verify_frames")
        os.makedirs(frame_dir, exist_ok=True)
        out = os.path.join(frame_dir, "verify_%d.png" % int(time.time() * 1000))
        with Image.open(path) as im:
            n = getattr(im, "n_frames", 1)
            im.seek(max(0, n // 2))
            im.convert("RGB").resize((512, 384)).save(out, "PNG")
        return out
    except Exception:  # noqa: BLE001
        return ""


def _eval_quality_metrics(path: str, media_type: str = "") -> Optional[dict]:
    try:
        mt = _media_type_of(path, media_type)
        if mt == "animation":
            return _eval_animation(path) if _eval_animation else None
        return _eval_image(path) if _eval_image else None
    except Exception:  # noqa: BLE001
        return None


def _vision_review(path: str, prompt: str, verify: bool = True) -> dict:
    """视觉模型核验产物画面。verify=False 跳过（省耗时可设 auto_verify 关闭）。"""
    if not verify or _vision_describe is None:
        return {"vision_check": "skipped", "vision_desc": ""}
    frame = _extract_mid_frame(path)
    if not frame:
        return {"vision_check": "error", "vision_desc": "抽帧失败"}
    try:
        r = _vision_describe(
            image_path=frame,
            prompt=("用中文2~3句话严格核验这张生成画面："
                    "1) 是否与主题『%s』相关？2) 画面是否完整、无明显残缺？3) 整体是否像样？" % prompt),
        )
        if r.get("success"):
            desc = str(r.get("result", {}).get("text", ""))[:500]
            # [20261030] 语义相关性判定：视觉模型明确说"不相关/没有/无关"时判 mismatch
            _neg = ("不相关", "无关", "没有看见", "没有看到", "没有出现", "没有体现",
                    "不是", "看不出", "未体现", "缺少", "不存在", "不符合", "看不到")
            _mismatch = any(k in desc for k in _neg)
            return {"vision_check": "mismatch" if _mismatch else "ok",
                    "vision_desc": desc,
                    "vision_mismatch": _mismatch}
        return {"vision_check": "error",
                "vision_desc": str(r.get("result", {}).get("error", ""))[:300]}
    except Exception as exc:  # noqa: BLE001
        return {"vision_check": "error", "vision_desc": str(exc)[:300]}


def _compute_quality_flow(path: str, prompt: str, sc_value, sc_state,
                          params, verify_vision: bool) -> dict:
    """单次：视觉核验 + 质量熵 + 经验回写。绝不抛异常。"""
    q: dict[str, Any] = {}
    try:
        q = _vision_review(path, prompt, verify=verify_vision)
    except Exception:  # noqa: BLE001
        q = {"vision_check": "error", "vision_desc": ""}
    quality = _eval_quality_metrics(path, (params or {}).get("media_type", "") if params else "")
    if quality:
        q.update(quality)
        if _record_quality is not None:
            try:
                _safe_params = None
                if params is not None:
                    try:
                        import json as _json
                        _safe_params = _json.loads(_json.dumps(params, default=lambda o: None))
                    except Exception:  # noqa: BLE001
                        _safe_params = {k: (v if isinstance(v, (str, int, float, bool)) or v is None else None)
                                        for k, v in params.items()}
                entry = {
                    "media_type": _media_type_of(path, (params or {}).get("media_type", "") if params else ""),
                    "output_path": os.path.abspath(path),
                    "prompt": prompt,
                    "sc_value": sc_value,
                    "sc_state": sc_state,
                    "generated_params": _safe_params,
                    "vision": q.get("vision_desc", ""),
                }
                q["record_path"] = _record_quality(entry)
            except Exception:  # noqa: BLE001
                pass
    _qe = quality.get("quality_entropy") if quality else None
    if q.get("vision_mismatch") and _qe is not None:
        _qe = round(_qe * 0.35, 4)  # 语义不匹配 → 压低质量熵触发自动重做
    q["quality_entropy"] = _qe
    return q


def verify_generated(path: str, prompt: str, *,
                     media_type: str = "", sc_value: Optional[float] = None,
                     sc_state: Optional[str] = None,
                     params: Optional[dict] = None,
                     verify_vision: bool = True,
                     regenerate: Optional[Callable[[], dict]] = None,
                     max_retry: Optional[int] = None) -> dict[str, Any]:
    """生成产物自主闭环校验入口。

    regenerate: 可选的"整轮重生成"函数，返回含 success/path 的 dict；
                低质量且还有重试额度时自动以新随机种子重做一次再验。
    返回统一结构，绝不抛异常。
    """
    q = _compute_quality_flow(path, prompt, sc_value, sc_state, params, verify_vision)
    out = {
        "ts": time.time(),
        "media_path": os.path.abspath(path) if path else "",
        "media_type": _media_type_of(path, media_type),
        "retried": 0,
    }
    out.update(q)

    limit = _MAX_RETRY if max_retry is None else int(max_retry)
    attempt = 0
    while (regenerate is not None and attempt < limit
           and out.get("quality_entropy") is not None
           and float(out["quality_entropy"]) < _QUALITY_THRESHOLD
           and os.path.exists(os.path.abspath(path))):
        attempt += 1
        try:
            rr = regenerate()
        except Exception:  # noqa: BLE001
            break
        if not (rr and rr.get("success") and rr.get("path")
                and os.path.exists(rr["path"])):
            break
        path = rr["path"]
        q2 = _compute_quality_flow(path, prompt, sc_value, sc_state,
                                   rr.get("sc_params") or params, verify_vision)
        q2["retried"] = attempt
        q2["path"] = os.path.abspath(path)
        out = q2
        if (q2.get("quality_entropy") is not None
                and float(q2["quality_entropy"]) >= _QUALITY_THRESHOLD):
            break
    out["pass"] = bool(out.get("quality_entropy") is not None
                       and float(out["quality_entropy"]) >= _QUALITY_THRESHOLD)
    return out
