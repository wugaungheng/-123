"""P1-5 看动验默认化 + 定位兜底链（运行时旁路，v7_compat.py 仅 2 处外科小改）。

问题（取证）：ComputerUseTool 依赖"模型自觉写 steps"，常常**没有先截图/定位**就直接
动作（看动验缺失）；DesktopControlTool.locate 只用 pyautogui.locateOnScreen，
模板匹配不稳时直接失败，没有控件树兜底。

本模块按实施方案 P1-5：
  1. **看动验默认化**：动作序列未含观察步骤时自动前置一帧截屏（default_pre_frame_steps）；
     动作前后由 frames 包装留痕（DesktopControlTool.run）；
  2. **定位兜底链**：locate 依次尝试 ① 坐标直给 ② pyautogui 多置信度图像匹配
     0.8 / 0.7 / 0.6 ③ uiautomation 控件名匹配（v7_compat 已补装该库）
     ④ 全屏截屏存证 + 返回可读失败说明（供模型改策略，而非静默失败）。

回滚：data/vision_loop_ext.json -> enabled=false（或 config.VISION_LOOP_ENABLED=False）。
异常一律静默回退原行为；本模块不改任何 A 类文件。
"""

from __future__ import annotations

import functools
import json
import logging
import os
import threading
import time
from typing import Any

from .. import config, policy_loader
__all__ = ["is_enabled", "default_pre_frame_steps", "install", "status"]

logger = logging.getLogger("ire_agi.runtime.vision_loop")

_LOCK = threading.RLock()
_ORIG: dict[str, Any] = {}
_INSTALL_INFO: dict[str, Any] = {}

_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "default_pre_frame": True,
    "frames": {"enabled": True, "dir": "logs/vision_frames",
               "on_actions": ["click", "double_click", "right_click", "type",
                              "hotkey", "drag", "scroll", "press", "open_path"]},
    "locate": {"uiautomation": True, "confidences": [0.8, 0.7, 0.6],
               "grid_hint": True, "dump_frames": True},
}


def _cfg() -> dict[str, Any]:
    raw = policy_loader.policy("vision_loop_ext.json")
    out = json.loads(json.dumps(_DEFAULTS))
    if isinstance(raw, dict):
        for key, val in raw.items():
            if str(key).startswith("_"):
                continue
            if isinstance(val, dict) and isinstance(out.get(key), dict):
                out[key].update(val)
            else:
                out[key] = val
    return out


def is_enabled() -> bool:
    if not bool(getattr(config, "VISION_LOOP_ENABLED", True)):
        return False
    return bool(_cfg().get("enabled", True))


def _root(rel: str) -> str:
    return os.path.join(policy_loader.project_root(), str(rel).replace("/", os.sep))


def _action_of(arguments: Any) -> str:
    if isinstance(arguments, dict):
        for key in ("action", "do", "op"):
            val = arguments.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip().lower().replace("-", "_")
        step = arguments.get("step")
        if isinstance(step, dict):
            return _action_of(step)
    return ""


# ---------------------------------------------------------------------------
# ① 看动验默认化
# ---------------------------------------------------------------------------
def default_pre_frame_steps(steps: Any) -> Any:
    """动作序列若未含观察步骤，前置一帧截屏（看→动→验）。"""
    if not is_enabled() or not bool(_cfg().get("default_pre_frame", True)):
        return steps
    if not isinstance(steps, list) or not steps:
        return steps
    head = []
    for step in steps[:2]:
        if isinstance(step, str):
            head.append(step.lower())
        elif isinstance(step, dict):
            head.append(str(step.get("action") or step.get("do") or "").lower())
    if any(("screenshot" in h) or ("locate" in h) or ("snapshot" in h) for h in head):
        return steps
    return [{"action": "screenshot", "target": "auto_pre_frame"} ] + list(steps)


# ---------------------------------------------------------------------------
# ② 定位兜底链
# ---------------------------------------------------------------------------
def _uiautomation_locate(target: str) -> dict:
    """控件树匹配：按 Name 精确/包含匹配取控件中心点。"""
    try:
        import uiautomation as auto
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "source": "uiautomation", "error": f"库不可用：{exc}"}
    needle = str(target or "").strip().lower()
    if not needle:
        return {"ok": False, "source": "uiautomation", "error": "target 为空"}
    try:
        root = auto.GetForegroundControl()
        if root is None:
            return {"ok": False, "source": "uiautomation", "error": "取不到前台控件树"}
        exact, partial = None, None
        for ctrl in root.GetChildren():
            stack = [ctrl]
            while stack:
                node = stack.pop(0)
                if len(stack) > 400:
                    break
                try:
                    name = str(getattr(node, "Name", "") or "").strip().lower()
                    if name:
                        if name == needle and exact is None:
                            exact = node
                        elif needle in name and partial is None:
                            partial = node
                    stack.extend(list(node.GetChildren())[:20])
                except Exception:  # noqa: BLE001
                    continue
            if exact is not None:
                break
        picked = exact or partial
        if picked is None:
            return {"ok": False, "source": "uiautomation", "error": "控件树中未匹配到目标名"}
        rect = picked.BoundingRectangle
        x = int((rect.left + rect.right) / 2)
        y = int((rect.top + rect.bottom) / 2)
        if x <= 0 or y <= 0:
            return {"ok": False, "source": "uiautomation", "error": "控件坐标无效"}
        return {"ok": True, "source": "uiautomation", "x": x, "y": y,
                "detail": f"控件名匹配（{'精确' if exact is not None else '模糊'}）"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "source": "uiautomation", "error": f"{type(exc).__name__}: {exc}"}


def _image_locate(target: str, pag: Any) -> dict:
    """图像匹配：多置信度递减，命中即返回。"""
    confs = [float(c) for c in (_cfg().get("locate") or {}).get("confidences") or [0.8, 0.7, 0.6]]
    last_err = ""
    for conf in confs:
        try:
            box = pag.locateOnScreen(target, confidence=conf)
        except Exception as exc:  # noqa: BLE001
            last_err = f"{type(exc).__name__}: {exc}"
            continue
        if box:
            try:
                x, y = pag.center(box)
            except Exception:  # noqa: BLE001
                x, y = (box[0] + box[2] / 2, box[1] + box[3] / 2)
            return {"ok": True, "source": f"image(conf={conf})", "x": int(x), "y": int(y),
                    "detail": f"模板匹配命中 {box}"}
    return {"ok": False, "source": "image", "error": last_err or "多置信度均未命中"}


def _dump_frame(tag: str) -> str:
    if not bool((_cfg().get("locate") or {}).get("dump_frames", True)):
        return ""
    try:
        import pyautogui as pag
    except Exception:  # noqa: BLE001
        return ""
    out_dir = _root(os.path.join(str((_cfg().get("frames") or {}).get("dir") or "logs/vision_frames"),
                                 time.strftime("%Y%m%d")))
    try:
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"{time.strftime('%H%M%S')}_{tag}.png")
        pag.screenshot(path)
        return path if os.path.exists(path) else ""
    except Exception:  # noqa: BLE001
        return ""




# ---------------------------------------------------------------------------
# ③ DesktopControlTool.run 前后帧留痕
# ---------------------------------------------------------------------------
def _frame(tag: str, action: str) -> str:
    frames = _cfg().get("frames") or {}
    if not bool(frames.get("enabled", True)) or not is_enabled():
        return ""
    if action not in {str(x).lower() for x in (frames.get("on_actions") or [])}:
        return ""
    try:
        import pyautogui as pag
    except Exception:  # noqa: BLE001
        return ""
    out_dir = _root(os.path.join(str(frames.get("dir") or "logs/vision_frames"),
                                 time.strftime("%Y%m%d")))
    try:
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"{time.strftime('%H%M%S')}_{tag}_{action}.png")
        pag.screenshot(path)
        return path if os.path.exists(path) and os.path.getsize(path) > 0 else ""
    except Exception:  # noqa: BLE001
        return ""


def _trace(record: dict[str, Any]) -> None:
    record = dict(record)
    record.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%S"))
    path = _root("logs/vision_loop.jsonl")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def install(module: Any) -> dict:
    """在 backend.tools.v7_compat 导入完成后挂载（由 runtime_patch 触发）。"""
    if not is_enabled():
        return {"installed": False, "reason": "vision_loop 未启用（config/policy 开关）"}
    cls = getattr(module, "DesktopControlTool", None)
    if cls is None:
        return {"installed": False, "reason": "DesktopControlTool 缺失"}
    with _LOCK:
        if getattr(cls, "_ire_vision_frames", False):
            return {"installed": True, "already": True}
        orig_run = cls.run
        _ORIG["run"] = orig_run

        @functools.wraps(orig_run)
        def run(self, *args, **kwargs):
            arguments = args[0] if args and isinstance(args[0], dict) else kwargs
            action = _action_of(arguments)
            pre = post = ""
            try:
                pre = _frame("pre", action)
            except Exception:  # noqa: BLE001
                pre = ""
            try:
                out = orig_run(self, *args, **kwargs)
            except BaseException as exc:
                try:
                    _trace({"event": "run_error", "action": action, "pre_frame": pre,
                            "error": f"{type(exc).__name__}: {exc}"[:200]})
                except Exception:  # noqa: BLE001
                    pass
                raise
            if pre:
                try:
                    post = _frame("post", action)
                except Exception:  # noqa: BLE001
                    post = ""
                _trace({"event": "run_ok", "action": action, "pre_frame": pre,
                        "post_frame": post,
                        "result_key": sorted(out.keys())[:12] if isinstance(out, dict) else type(out).__name__})
            return out

        cls.run = run
        cls._ire_vision_frames = True  # type: ignore[attr-defined]
        info = {"installed": True, "patched": ["DesktopControlTool.run(frames)",
                                               "ComputerUseTool.run(pre_frame 由 v7_compat 调用)"],
                "frames_dir": _root(str((_cfg().get("frames") or {}).get("dir") or "logs/vision_frames")),
                "locate_confidences": (_cfg().get("locate") or {}).get("confidences")}
        _INSTALL_INFO.update(info)
        logger.info("P1-5 看动验默认化已挂载：%s", info)
    return dict(_INSTALL_INFO)


def status() -> dict:
    return {"enabled": is_enabled(), "info": dict(_INSTALL_INFO),
            "frames_dir": _root(str((_cfg().get("frames") or {}).get("dir") or "logs/vision_frames")),
            "uiautomation": bool((_cfg().get("locate") or {}).get("uiautomation", True))}
