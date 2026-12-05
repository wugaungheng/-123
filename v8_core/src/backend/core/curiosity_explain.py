"""curiosity_explain: self_code 生成的模块说明（V8 self_code 直改演示，非核心链路）。"""
# backend/core/curiosity_explain.py
# WGH 好奇心探索解说数据源层（V3 深化 2026-10-23）
# 职责：读取 WGH 好奇心探索状态与日志，构建自然语言中文解说。
# 数据源（全部只读，不修改原始记录）：
#   data/wgh_curiosity_state.json                       V2 状态机/统计/最近记录
#   sandbox/v8_code_sandbox/curiosity_log.jsonl         探索/写回主日志
#   sandbox/v8_code_sandbox/curiosity_verify_log.jsonl  候选沙箱验证日志
#   sandbox/v8_code_sandbox/proposal_apply.jsonl        写回提案与结果
#   sandbox/v8_code_sandbox/emergence_events.json       涌现事件（wgh_emergence.py 产出）
# 用法：GUI「系统状态与黑盒解说」面板刷新时调用 build_curiosity_summary()。
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional
__all__ = ["load_curiosity_state", "load_curiosity_logs", "load_emergence_events", "build_curiosity_block", "build_curiosity_summary"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]
STATE_PATH = PROJECT_ROOT / "data" / "wgh_curiosity_state.json"
SANDBOX_DIR = PROJECT_ROOT / "sandbox" / "v8_code_sandbox"
CURIOSITY_LOG = SANDBOX_DIR / "curiosity_log.jsonl"
VERIFY_LOG = SANDBOX_DIR / "curiosity_verify_log.jsonl"
PROPOSAL_LOG = SANDBOX_DIR / "proposal_apply.jsonl"
EMERGENCE_EVENTS = SANDBOX_DIR / "emergence_events.json"
# [P1-VISION 2026-10-25] 手机推帧感知事件（server.py /api/phone_frame 落盘），
# GUI 解说区"最近视觉"时间线数据源（只读）。
PERCEPTION_EVENTS = PROJECT_ROOT / "data" / "perception_events.jsonl"

TAIL_DEFAULT = 6


def _read_json(path: Path) -> Dict[str, Any]:
    """安全读取 JSON；缺失或损坏返回空 dict。"""
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        pass
    return {}


def _read_jsonl_tail(path: Path, n: int = TAIL_DEFAULT) -> List[Dict[str, Any]]:
    """读取 jsonl 尾部 n 条（只读）。"""
    rows: List[Dict[str, Any]] = []
    try:
        if not path.exists():
            return rows
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:  # noqa: BLE001
                    continue
    except Exception:  # noqa: BLE001
        return []
    return rows[-n:]


def _fmt_ts(ts: Any) -> str:
    return str(ts or "--")


def load_curiosity_state() -> Dict[str, Any]:
    """读 wgh_curiosity_state.json（不存在返回空 dict）。"""
    return _read_json(STATE_PATH)


def load_curiosity_logs(tail: int = TAIL_DEFAULT) -> Dict[str, List[Dict[str, Any]]]:
    """读探索/验证/写回三类日志尾部（只读）。"""
    return {
        "curiosity_log": _read_jsonl_tail(CURIOSITY_LOG, tail),
        "verify_log": _read_jsonl_tail(VERIFY_LOG, tail),
        "proposal_log": _read_jsonl_tail(PROPOSAL_LOG, tail),
    }


def load_emergence_events() -> Dict[str, Any]:
    """读涌现事件文件（wgh_emergence.py 产出，缺失返回空 dict）。"""
    return _read_json(EMERGENCE_EVENTS)


def _recent_ok_ratio(state: Dict[str, Any], n: int = 6) -> Optional[float]:
    """近 n 条 recent 记录成功率（无数据返回 None）。"""
    recent = state.get("recent") or []
    if not recent:
        return None
    win = recent[-n:]
    oks = sum(1 for r in win if r.get("ok"))
    return oks / len(win)


def _latest_new_tool_writeback(logs: Dict[str, List[Dict[str, Any]]],
                               kind: str = "new_tool") -> Optional[Dict[str, Any]]:
    """取 curiosity_log 中最近一条能力扩展写回记录（new_tool / new_skill，只读）。"""
    for row in reversed(logs.get("curiosity_log") or []):
        if row.get("phase") == "writeback" and row.get("kind") == kind:
            return row
    return None


def _new_tool_verify_stats(logs: Dict[str, List[Dict[str, Any]]],
                           kind: str = "new_tool") -> Dict[str, int]:
    """统计 verify_log 中能力扩展验证记录（new_tool / new_skill，只读）。"""
    rows = [r for r in (logs.get("verify_log") or []) if r.get("kind") == kind]
    return {"total": len(rows), "ok": sum(1 for r in rows if r.get("ok"))}


def build_curiosity_block(tail: int = TAIL_DEFAULT) -> Dict[str, Any]:
    """组装结构化好奇心探索数据块，供 GUI 与测试直接取用。"""
    state = load_curiosity_state()
    logs = load_curiosity_logs(tail)
    emergence = load_emergence_events()
    block: Dict[str, Any] = {
        "mode": state.get("mode", "--"),
        "mode_history": (state.get("mode_history") or [])[-1:],
        "stats": state.get("stats") or {},
        "recent": (state.get("recent") or [])[-tail:],
        "recent_ok_ratio": _recent_ok_ratio(state, tail),
        "cooldown_s": state.get("cooldown_s"),
        "focused_direction": state.get("focused_direction") or {},
        "llm": state.get("llm") or {},
        "curiosity_log": logs["curiosity_log"],
        "verify_log": logs["verify_log"],
        "proposal_log": logs["proposal_log"],
        "capability": {
            "latest_new_tool_writeback": _latest_new_tool_writeback(logs),
            "new_tool_verify": _new_tool_verify_stats(logs),
            "latest_new_skill_writeback": _latest_new_tool_writeback(logs, "new_skill"),
            "new_skill_verify": _new_tool_verify_stats(logs, "new_skill"),
        },
        "emergence": {
            "scanned_at": emergence.get("scanned_at"),
            "event_count": emergence.get("event_count", 0),
            "events": (emergence.get("events") or [])[-3:],
        },
    }
    return block


def build_curiosity_summary(tail: int = TAIL_DEFAULT) -> str:
    """生成一段中文自然语言的好奇心探索解说，供「系统状态与黑盒解说」面板展示。

    无任何数据时返回"暂无数据"说明，不编造内容。
    """
    state = load_curiosity_state()
    logs = load_curiosity_logs(tail)
    emergence = load_emergence_events()

    if not state and not any(logs.values()):
        return "（好奇心探索解说：暂无数据，等待 WGH 好奇心闭环产生记录）"

    lines: List[str] = []
    mode = state.get("mode", "--")
    mode_txt = "explore（探索期）" if mode == "explore" else (
        "exploit（利用期）" if mode == "exploit" else str(mode))
    lines.append("当前模式：" + mode_txt)

    mh = (state.get("mode_history") or [])[-1:]
    if mh:
        m = mh[-1]
        lines.append("最近切换：" + _fmt_ts(m.get("ts")) + " - " + str(m.get("trigger") or "--"))

    stats = state.get("stats") or {}
    if stats:
        lines.append(
            "探索统计：explore " + str(stats.get("explore_attempts", 0)) +
            " 次尝试 / " + str(stats.get("explore_success", 0)) +
            " 次成功，exploit " + str(stats.get("exploit_attempts", 0)) +
            " 次尝试 / " + str(stats.get("exploit_success", 0)) + " 次成功")

    ratio = _recent_ok_ratio(state, tail)
    if ratio is not None:
        recent_n = min(tail, max(1, len(state.get("recent") or [])))
        lines.append("近 " + str(recent_n) + " 轮成功率：" + str(round(ratio * 100)) + "%")

    recent = (state.get("recent") or [])[-tail:]
    if recent:
        latest = recent[-1]
        lines.append(
            "最近动作：" + str(latest.get("mode", "--")) + " - " +
            str(latest.get("kind", "--")) + " - " + str(latest.get("target", "--")) +
            " - " + ("成功" if latest.get("ok") else "失败"))

    # [SYNC-FIX-20261025] 探索扫描活动只写 curiosity_log 而不更新 state.recent，
    # 导致解说区"最近动作"长时间停留在旧写回记录。补充展示日志尾部最新 explore
    # 活动，使解说随最新探索刷新。
    cl = logs.get("curiosity_log") or []
    if cl:
        last_cl = cl[-1]
        last_recent_ts = (recent[-1].get("ts") or "") if recent else ""
        if (last_cl.get("ts") or "") > last_recent_ts and last_cl.get("phase") == "explore":
            top = ((last_cl.get("top_targets") or []) or [{}])[0]
            _top_txt = ""
            if top:
                _top_txt = "（top: " + str(top.get("rel", "--")) + " score=" + \
                    str(round(float(top.get("score", 0.0)), 1)) + "）"
            lines.append(
                "最近探索：" + _fmt_ts(last_cl.get("ts")) + " - 扫描 " +
                str(last_cl.get("scanned_targets", 0)) + " 个候选" + _top_txt)

    # [P1-VISION 2026-10-25] 视觉感知段：读手机推帧感知事件（成功帧），
    # 展示"最近视觉：HH:MM:SS - 帧 画面描述"时间线（参照最近探索段模式）。
    _percep = _read_jsonl_tail(PERCEPTION_EVENTS, n=8)
    _percep_ok = [p for p in _percep if p.get("ok") and not p.get("skipped")]
    _percep_ok = _percep_ok[-3:]
    if _percep_ok:
        for _p in reversed(_percep_ok):
            _pt = _fmt_ts(_p.get("ts"))
            try:
                _pts = float(_p.get("ts") or 0)
                if _pts > 0:
                    import time as _tm
                    _pt = _tm.strftime("%H:%M:%S", _tm.localtime(_pts))
            except Exception:  # noqa: BLE001
                pass
            _desc = str(_p.get("description_trunc") or "").strip() or "（无描述）"
            lines.append(
                "最近视觉：" + _pt + " - 帧 " +
                str(_p.get("attach_name") or "--") + " " + _desc[:120])
    elif _read_jsonl_tail(PERCEPTION_EVENTS, n=1):
        lines.append("最近视觉：感知事件已产生，但近 8 条均为静止帧（轻量筛帧过滤）")

    wb = logs["proposal_log"]
    if wb:
        ok_wb = [w for w in wb if w.get("applied")]
        if ok_wb:
            w = ok_wb[-1]
            lines.append(
                "最近写回：" + str(w.get("target", "--")) + "（patch " +
                str(w.get("patch_id", "--")) + "，" + str(w.get("basis", "auto")) +
                "）- " + str(w.get("summary", "") or ""))
        else:
            lines.append("最近写回：均未批准或失败（见 proposal_apply.jsonl）")

    v = logs["verify_log"]
    if v:
        ok_v = sum(1 for x in v if x.get("ok"))
        lines.append("候选验证：近 " + str(len(v)) + " 条中 " + str(ok_v) + " 条通过（verify_log）")

    # [P0-CAPABILITY] 能力扩展段（new_tool / new_skill）
    cap_wb = _latest_new_tool_writeback(logs)
    cap_v = _new_tool_verify_stats(logs)
    cap_skill_wb = _latest_new_tool_writeback(logs, "new_skill")
    cap_skill_v = _new_tool_verify_stats(logs, "new_skill")
    if cap_wb:
        lines.append(
            "能力扩展（P0）：新增工具 " + str(cap_wb.get("tool_name", "--")) +
            " → " + str(cap_wb.get("target", "--")) + "（" +
            str(cap_wb.get("basis", "auto")) + "，已注册 scripts_manifest.json）")
    elif cap_v.get("total", 0) > 0:
        lines.append(
            "能力扩展（P0）：new_tool 验证 " + str(cap_v["total"]) +
            " 次 / 通过 " + str(cap_v["ok"]) +
            " 次（尚无写回记录，处于沙箱验证阶段）")
    if cap_skill_wb:
        lines.append(
            "技能扩展（P0）：新增技能 " + str(cap_skill_wb.get("tool_name", "--")) +
            " → " + str(cap_skill_wb.get("target", "--")) + "（" +
            str(cap_skill_wb.get("basis", "auto")) + "，已注册 scripts_manifest.json）")
    elif cap_skill_v.get("total", 0) > 0:
        lines.append(
            "技能扩展（P0）：new_skill 验证 " + str(cap_skill_v["total"]) +
            " 次 / 通过 " + str(cap_skill_v["ok"]) +
            " 次（尚无写回记录，处于沙箱验证阶段）")

    cd = state.get("cooldown_s")
    if cd is not None:
        lines.append("冷却倒计时：" + str(cd) + "s（成功衰减后阈值）")

    fd = state.get("focused_direction") or {}
    if fd.get("dir"):
        lines.append("聚焦方向：" + str(fd.get("dir")) + " / " + str(fd.get("kind", "--")))

    evs = emergence.get("events") or []
    if evs:
        latest_ev = evs[-1]
        lines.append(
            "涌现提示：已检出 " + str(emergence.get("event_count", len(evs))) +
            " 类涌现事件（最新：" + str(latest_ev.get("type", "--")) +
            " @ " + str(latest_ev.get("ts", "--")) + "）")
    else:
        lines.append("涌现提示：尚未检出涌现事件（可运行 backend/tools/wgh_emergence.py）")

    return "好奇心探索解说：\n- " + "\n- ".join(lines)
