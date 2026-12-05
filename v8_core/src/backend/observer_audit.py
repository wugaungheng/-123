# -*- coding: utf-8 -*-
"""observer_audit.py — 独立观察者审计底座（只观察 / 只报警 / 不动手）。

本模块是**纯新增**文件，不 import 任何 backend 业务模块，不修改任何现有执行逻辑，
不写任何现有状态文件。它只做四件事：

1) 证据源隔离
   判定依据只允许来自文件系统硬指标：文件 sha256、mtime、字节数、jsonl 行数、目录条目数，
   以及数据帧内的数值字段（ts / sc / source / novelty 等）。解析 JSON 时走**字段白名单**，
   白名单外的键一律丢弃并计数（`isolation.dropped`）。
   显式禁止项：status / success / running / last_changed / fail_streak / recovered /
   healthy / ok 等系统自述字段，绝不参与判定。

2) 双向记忆
   向内（只追加）：每轮硬证据快照写入 `observer_audit/snapshots/YYYYMMDD.jsonl`。
       独立目录，严禁写入 `data/` 与 `memory/evolution/`（写盘前 `_assert_safe_out` 硬断言）。
   向外（只读）：问题模式库 `observer_audit/patterns.json`。
       存在则只读比对；不存在则使用内置 `DEFAULT_PATTERNS`。本模块永不写该文件。

3) 硬规则判形态（结构化 JSON，不产出散文）
   先把 sc_live 的帧按**文件时间关系**切成三类独立计数（不读任何自述字段）：
   - real_cognitive    真实认知帧：无法归因到机器轮次窗口、也非自驱探针产出的帧
   - machine_backfill  机器补帧：ts 落在某条 rsi_autoloop trace 轮次记录运行窗口内
                       （同轮次 + 秒级先后：窗口 = min(max(round.cost + slack, 60s), 180s)，双向）
   - probe             探针帧：自驱探针通道（self_drive.probe）产出的遥测帧
   再判五种空转形态：
   - VACUUM      真空型：彻底断供（任何帧的末次 ts 龄都 > 阈值，连补帧/探针都没有新帧）
   - FRAME_ONLY  有帧无认知：补帧/探针仍在产出，但真实认知帧零增量超阈值（与真空型互斥）
   - COLLAPSE    塌陷型：真实认知帧 S_c 方差趋零（近 N 帧标准差/极差 < 阈值）
   - DEGENERATE  退化型：novelty 并列饱和（最大 novelty 并列占比高且顶到上限）
   - AGITATED    躁动型：真实认知帧 S_c 剧烈震荡且不收敛（方向反转率与区间幅度同时超阈值）
   机器补帧**单独计量**，绝不计入认知增量，也绝不作为熵源自治复活的证据。

4) 双入口
   - 命令行：`python backend/observer_audit.py --root <项目根> [--no-write] [--pretty]`
   - 被调用：`from backend.observer_audit import observe; observe(root=..., write=False)`

安全约束：全部采集为只读；唯一写操作是把快照/报警追加进 `observer_audit/`，
可用 `--no-write` 完全关闭写盘。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import sys
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple
__all__ = ["Isolation", "read_sc_frames", "split_real_origin", "read_autoloop_rounds", "classify_frame_origin",
          "read_novelty", "classify_forms", "build_alerts", "load_patterns", "ensure_patterns", "match_patterns", "read_last_snapshot", "collect", "observe", "status", "main"]

__version__ = "1.1.0"

# ---------------------------------------------------------------------------
# 常量：路径、阈值、白名单
# ---------------------------------------------------------------------------

DEFAULT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIRNAME = "observer_audit"

#: 允许参与判定的数据字段（白名单）。白名单外一律丢弃。
ALLOWED_FIELDS = frozenset({
    "ts", "time", "ts_unix", "iso",
    "sc", "sc_raw", "sc_raw_cal", "state", "regime", "source", "scale_tag",
    "self_drive", "real_frame_class", "measure_kind", "producer", "carried",
    "carried_reason", "origin_ts", "origin_age_s",
    "novelty", "novelty_ratio", "hit_count", "kind", "title", "suppressed",
    "external_stimulus", "engine",
    "reason", "round", "rounds", "depth", "dry_run", "record_type", "origin",
    "size", "bytes", "lines", "count", "n",
    "cost", "truesource", "elapsed_s",
})

#: 显式禁止参与判定的系统自述字段（即使出现在白名单外也单独记账，便于审计自查）。
FORBIDDEN_FIELDS = frozenset({
    "status", "success", "ok", "running", "last_changed", "fail_streak",
    "last_ok", "healthy", "recovered", "degraded", "attention", "alive",
    "last_success", "consecutive_success", "completion_rate",
})

#: 默认阈值（全部可通过 CLI 覆盖；不放宽任何既有工程阈值，仅本观察者自有判据）。
DEFAULTS: Dict[str, Any] = {
    "gap_s": 3600.0,             # 真空型：末真源帧龄阈值（秒）
    "vacuum_crit_mult": 2.0,     # 真空型升级为 crit 的倍数
    "window_frames": 24,         # S_c 判形窗口帧数
    "min_frames": 8,             # 判形最少帧数（不足则不判塌陷/躁动）
    "flat_std": 1e-4,            # 塌陷型：标准差阈值
    "flat_range": 1e-4,          # 塌陷型：极差阈值
    "mode_ratio": 0.8,           # 塌陷型：众数占比阈值
    "novelty_frames": 20,        # novelty 判形窗口
    "novelty_min": 8,            # novelty 最少样本
    "saturation_ratio": 0.6,     # 退化型：最大值并列占比阈值
    "saturation_ceiling": 0.999, # 退化型：视为顶到上限的取值
    "unique_ratio": 0.4,         # 退化型：多样性枯竭阈值
    "osc_range": 0.5,            # 躁动型：区间幅度阈值
    "osc_reversal": 0.6,         # 躁动型：方向反转率阈值
    "osc_tail_range": 0.25,      # 躁动型：末段（后 3 帧）不收敛幅度
    "probe_pair_s": 120.0,       # 旧判据（已废弃，仅保留兼容旧快照字段，不参与补帧判定）
    "backfill_slack_s": 10.0,    # 机器补帧：轮次实测 cost 之外的秒级余量
    "backfill_window_s": 60.0,   # 机器补帧：双向时间窗下界（覆盖轮内 emit 与轮后同轮衍生写帧）
    "backfill_cap_s": 180.0,     # 机器补帧：双向时间窗上限（防 cost 异常放大吞掉真实帧）
    "frame_only_gap_s": 600.0,   # 有帧无认知：真实认知帧零增量的末帧龄阈值（秒）
    "frame_only_active_s": 600.0, # 有帧无认知：仍算「帧仍在产出」的最后帧龄上限（秒）
    "tail_window_bytes": 6 * 1024 * 1024,  # 读取 jsonl 尾部的最大字节数
}

#: 观测目标（相对项目根）。kind=jsonl 采集行数；kind=file 采集 sha/mtime/size；kind=dir 采集条目数。
WATCH_TARGETS: Tuple[Dict[str, str], ...] = (
    {"rel": "memory/evolution/sc_live.jsonl", "kind": "jsonl", "role": "sc_live"},
    {"rel": "memory/evolution/rsi_autoloop_trace.jsonl", "kind": "jsonl", "role": "autoloop_trace"},
    {"rel": "memory/evolution/hot_reload.jsonl", "kind": "jsonl", "role": "hot_reload"},
    {"rel": "memory/evolution/external_stimulus.jsonl", "kind": "jsonl", "role": "stimulus"},
    {"rel": "memory/evolution/rsi_best.json", "kind": "file", "role": "rsi_best"},
    {"rel": "data/wgh_goal_queue.jsonl", "kind": "jsonl", "role": "wgh_queue"},
    {"rel": "logs/wgh_deploy_audit.jsonl", "kind": "jsonl", "role": "deploy_audit"},
    {"rel": "backend/evolution/self_code_vcs/objects", "kind": "dir", "role": "vcs_objects"},
    {"rel": "memory/evolution", "kind": "dir", "role": "evolution_dir"},
)

#: 内置只读问题模式库（外部 patterns.json 存在时以外部为准，本模块不写该文件）。
DEFAULT_PATTERNS: Tuple[Dict[str, Any], ...] = (
    {
        "pattern_id": "P-VAC-01",
        "name": "真源绑定用户对话，自主运行期必然断流",
        "form": "VACUUM",
        "signature_hint": "forms.VACUUM.last_non_probe_age_s 持续增长，同时 probe_last_age_s 显示探针帧仍活跃",
        "evidence_required": ["forms.VACUUM.last_non_probe_ts", "forms.VACUUM.non_probe_frames_in_window",
                                 "forms.VACUUM.probe_adjacent_frames", "targets.sc_live.age_s"],
        "advice": "检查是否存在非用户触发的 entropy.update 调用点；不得以免检/豁免代替补调用。",
    },
    {
        "pattern_id": "P-COL-01",
        "name": "自测自评闭环：同一文本反复测熵导致 S_c 方差趋零",
        "form": "COLLAPSE",
        "signature_hint": "近 N 条非探针帧 sc 标准差/极差 < flat_std/flat_range，或众数占比超阈值",
        "evidence_required": ["forms.COLLAPSE.stats", "forms.COLLAPSE.basis", "frames.counts.keepalive"],
        "advice": "核对熵输入是否同源重复；S_c 恒定不等于系统稳态，应判为无信息量。",
    },
    {
        "pattern_id": "P-DEG-01",
        "name": "外部刺激 novelty 并列饱和，新颖度失去区分力",
        "form": "DEGENERATE",
        "signature_hint": "novelty 最大值并列占比 >= threshold_ratio 且顶到上限（suppressed 条目同样计入）",
        "evidence_required": ["forms.DEGENERATE.detail.max_tie_ratio", "frames.counts.novelty_rows"],
        "advice": "核对 novelty 计算是否被截断到上限；饱和后不应继续作为进步证据。",
    },
    {
        "pattern_id": "P-AGI-01",
        "name": "S_c 剧烈震荡不收敛，回头覆盖自身进度",
        "form": "AGITATED",
        "signature_hint": "reversal_ratio 与 range 双向超阈且末 3 帧区间不收敛",
        "evidence_required": ["forms.AGITATED.detail"],
        "advice": "核对是否存在相互抵消的写回路径；震荡不等于探索。",
    },
    {
        "pattern_id": "P-MUL-01",
        "name": "多形态并存：结构性空转的复合表征",
        "form": "MULTI",
        "signature_hint": ">=2 种形态同时命中",
        "evidence_required": ["forms"],
        "advice": "按命中形态逐项取证，禁止用单项改善声称打通。",
    },
    {
        "pattern_id": "P-FRM-01",
        "name": "有帧不等于有认知：补帧与探针帧持续产出而真实认知帧零增量",
        "form": "FRAME_ONLY",
        "signature_hint": ("forms.FRAME_ONLY.hit=true：last_real_cognitive_age_s 超 frame_only_gap_s，"
                           "同时 last_any_frame_age_s 仍小于 frame_only_active_s，"
                           "且 frame_class_counts.machine_backfill/probe 非零"),
        "evidence_required": ["forms.FRAME_ONLY.frame_class_counts",
                              "forms.FRAME_ONLY.last_real_cognitive_ts",
                              "forms.FRAME_ONLY.last_any_frame_ts",
                              "forms.FRAME_ONLY.backfill_evidence"],
        "advice": ("补帧与探针帧都不是认知。禁止用 sc_live 有新行、文件 mtime 变新、"
                   "truesource.emitted=true 之类材料声称真源已自治复活；只有真实认知帧的独立增量算认知。"),
    },
    {
        "pattern_id": "P-MTD-01",
        "kind": "principle",
        "name": "mtime 新鲜不等于活着",
        "form": "",
        "signature_hint": "任何以文件 mtime / age_s 变小就推断『组件存活 / 真源在跑』的结论",
        "evidence_required": ["targets.*.mtime", "targets.*.age_s",
                              "forms.FRAME_ONLY.frame_class_counts"],
        "advice": ("mtime 只证明发生过写入动作，不证明写入内容来自真实认知。存活判定必须由"
                   "真实认知帧的独立增量支撑，且该增量需与机器轮次窗口解耦后仍成立。"),
    },
    {
        "pattern_id": "P-SLF-01",
        "kind": "principle",
        "name": "状态自述不可作为判定依据",
        "form": "",
        "signature_hint": ("判定链路里出现 ok / success / running / healthy / recovered / "
                           "emitted / status / last_changed 等自述字段"),
        "evidence_required": ["isolation.forbidden_fields_blocked", "isolation.dropped_by_key"],
        "advice": ("自述字段只记录『它说自己如何』，不构成证据。一切结论须回落到文件时间关系与数值关系；"
                   "自述字段出现在白名单外时应被丢弃并计入 isolation.dropped。"),
    },
)


# ---------------------------------------------------------------------------
# 基础硬指标采集（全部只读）
# ---------------------------------------------------------------------------

def _now() -> float:
    return time.time()


def _iso(ts: Optional[float]) -> Optional[str]:
    if not ts:
        return None
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except (ValueError, OSError):
        return None

def _age(now: float, ts: Optional[float]) -> Optional[float]:
    """now 与 ts 的秒差；ts 缺失返回 None。ts 晚于 now（时钟回拨/回放）时钳位为 0，不产生负龄。"""
    if ts is None:
        return None
    d = float(now) - float(ts)
    return round(d, 3) if d > 0 else 0.0


def _sha256(path: str, chunk: int = 1 << 20) -> Optional[str]:
    """整文件 sha256（只读）。文件不可读时返回 None，不抛异常。"""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for blk in iter(lambda: fh.read(chunk), b""):
                h.update(blk)
        return h.hexdigest()
    except OSError:
        return None


def _stat_meta(path: str) -> Dict[str, Any]:
    """字节数 / mtime / 龄期。不读取文件内容。"""
    try:
        st = os.stat(path)
    except OSError:
        return {"exists": False}
    return {
        "exists": True,
        "size_bytes": int(st.st_size),
        "mtime": round(float(st.st_mtime), 3),
        "mtime_iso": _iso(st.st_mtime),
        "age_s": round(_now() - float(st.st_mtime), 3),
    }


def _jsonl_rows(path: str) -> Dict[str, Any]:
    """流式统计非空行数（只读，不解析字段，不看内容语义）。"""
    rows = 0
    blank = 0
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if line.strip():
                    rows += 1
                else:
                    blank += 1
    except OSError as exc:
        return {"rows": None, "error": "%s: %s" % (type(exc).__name__, exc)}
    return {"rows": rows, "blank_lines": blank}


def _dir_entries(path: str) -> Dict[str, Any]:
    """只数一级条目数，避免 os.walk 大目录超时。"""
    try:
        with os.scandir(path) as it:
            n = sum(1 for _ in it)
    except OSError as exc:
        return {"entries": None, "error": "%s: %s" % (type(exc).__name__, exc)}
    return {"entries": n}


def _tail_lines(path: str, window_bytes: int) -> List[str]:
    """读取文件尾部若干字节并按行切分（只读）。"""
    try:
        size = os.path.getsize(path)
    except OSError:
        return []
    win = min(size, max(0, int(window_bytes)))
    try:
        with open(path, "rb") as fh:
            if win:
                fh.seek(size - win)
            blob = fh.read()
    except OSError:
        return []
    lines = blob.decode("utf-8", "ignore").splitlines()
    if win < size and lines:
        lines = lines[1:]  # 首行可能被截断
    return [ln for ln in lines if ln.strip()]


# ---------------------------------------------------------------------------
# 证据源隔离：字段白名单过滤
# ---------------------------------------------------------------------------

class Isolation(object):
    """记录白名单过滤情况，供审计自查（证明判定未触碰自述字段）。"""

    def __init__(self) -> None:
        self.allowed = 0
        self.dropped: Dict[str, int] = {}
        self.forbidden_seen: Dict[str, int] = {}

    def sanitize(self, obj: Any) -> Any:
        if isinstance(obj, dict):
            out: Dict[str, Any] = {}
            for key, val in obj.items():
                k = str(key)
                if k in ALLOWED_FIELDS:
                    self.allowed += 1
                    out[k] = self.sanitize(val)
                else:
                    self.dropped[k] = self.dropped.get(k, 0) + 1
                    if k in FORBIDDEN_FIELDS:
                        self.forbidden_seen[k] = self.forbidden_seen.get(k, 0) + 1
            return out
        if isinstance(obj, list):
            return [self.sanitize(x) for x in obj[:64]]
        return obj

    def as_dict(self) -> Dict[str, Any]:
        return {
            "allowed_field_hits": self.allowed,
            "dropped_field_hits": int(sum(self.dropped.values())),
            "dropped_by_key": dict(sorted(self.dropped.items(), key=lambda kv: -kv[1])[:20]),
            "forbidden_fields_blocked": dict(sorted(self.forbidden_seen.items())),
            "note": "判定只使用白名单字段；上列字段出现但被丢弃，不参与任何形态判定。",
        }


# ---------------------------------------------------------------------------
# 帧解析（只取白名单字段）
# ---------------------------------------------------------------------------

def _num(val: Any) -> Optional[float]:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


def read_sc_frames(root: str, window_bytes: int, iso_guard: Isolation) -> Dict[str, Any]:
    """解析 sc_live.jsonl 尾部帧，按 source 分类，供熵形态判定使用。"""
    path = os.path.join(root, "memory", "evolution", "sc_live.jsonl")
    out: Dict[str, Any] = {
        "path": path,
        "real": [],       # source == entropy.update 且无 self_drive 标记（唯一真源帧）
        "probe": [],      # source == self_drive.probe（自驱探针自测帧）
        "keepalive": [],  # source == entropy.keepalive（仅搬运旧值）
        "other": 0,
        "parsed": 0,
        "bad_lines": 0,
    }
    for line in _tail_lines(path, window_bytes):
        try:
            raw = json.loads(line)
        except ValueError:
            out["bad_lines"] += 1
            continue
        row = iso_guard.sanitize(raw)
        ts = _num(row.get("ts"))
        if ts is None:
            ts = _num(row.get("origin_ts"))
        ts_f = float(ts) if ts is not None else None
        sc = _num(row.get("sc"))
        src = str(row.get("source") or "")
        rec = {"ts": ts_f, "iso": _iso(ts_f), "sc": sc, "source": src}
        out["parsed"] += 1
        if src == "entropy.update" and not row.get("self_drive"):
            out["real"].append(rec)
        elif src == "self_drive.probe":
            out["probe"].append(rec)
        elif src == "entropy.keepalive":
            out["keepalive"].append(rec)
        else:
            out["other"] += 1
    for key in ("real", "probe", "keepalive"):
        out[key].sort(key=lambda r: (r["ts"] or 0.0))
    return out


def _parse_iso_ts(val: Any) -> Optional[float]:
    """把 trace 里的秒级 ISO 时间串换成 unix 秒；失败返回 None（只读，不抛异常）。"""
    try:
        text = str(val)
    except Exception:  # noqa: BLE001
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
        try:
            return round(time.mktime(time.strptime(text[:26], fmt)), 3)
        except (ValueError, OverflowError):
            continue
    return None


def read_autoloop_rounds(root: str, window_bytes: int, iso_guard: Isolation) -> Dict[str, Any]:
    """只读解析 rsi_autoloop trace 里的**轮次记录**（机器循环每轮一条，带实测 cost）。

    仅取两类文件事实：轮次开始时刻 ts、本轮实测耗时 cost（数值字段）。
    不使用 ok / error / emitted 等自述字段支撑任何结论。
    """
    path = os.path.join(root, "memory", "evolution", "rsi_autoloop_trace.jsonl")
    rows: List[Dict[str, Any]] = []
    events = 0
    bad = 0
    for line in _tail_lines(path, window_bytes):
        try:
            raw = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if not isinstance(raw, dict):
            bad += 1
            continue
        if "event" in raw:      # start/stop/watchdog/empty_rounds_fault 等事件行，不是轮次
            events += 1
            continue
        if "round" not in raw:  # 非轮次行
            continue
        ts = _parse_iso_ts(raw.get("ts"))
        if ts is None:
            continue
        row = iso_guard.sanitize(raw)
        tsrc = row.get("truesource") if isinstance(row.get("truesource"), dict) else {}
        rows.append({
            "ts": ts,
            "round": row.get("round"),
            "sc": _num(row.get("sc")),
            "cost_s": _num(row.get("cost")),
            "emitted_sc": _num(tsrc.get("sc")),
        })
    rows.sort(key=lambda r: r["ts"])
    sess = 0
    for i, r in enumerate(rows):
        r["seq"] = i
        # round 字段在进程重启后会重置，故会话按时间断点切分（>24h 视为另一段历史）
        if i and (r["ts"] - rows[i - 1]["ts"]) > 86400.0:
            sess += 1
        r["session"] = sess
    return {"path": path, "rounds": rows, "count": len(rows),
            "event_lines": events, "bad_lines": bad}


def classify_frame_origin(frames: Dict[str, Any], rounds: Dict[str, Any],
                          cfg: Dict[str, Any]) -> Dict[str, Any]:
    """按**文件时间关系**把帧切成三类独立计数：真实认知帧 / 机器补帧 / 探针帧。

    判据只用时间与数值，不读任何自述字段：
      * machine_backfill：存在轮次记录 R，使 |frame.ts - R.ts| <= min(max(R.cost + slack, 60), 180)。
        rsi_autoloop.run_once 在轮内调用唯一真源出口（entropy.update）产帧、随后落 trace，
        故机器补帧必然落在其所属轮次的运行窗口内；一条轮次记录最多认领一帧
        （每轮只 emit 一次），多条帧争抢同一轮次时只认最早一条，其余不得借该轮冒充。
      * probe：self_drive.probe 通道产出。生产者标签仅用于分类计数，不作存活证据。
      * real_cognitive：其余 entropy.update 帧，即**无法被机器轮次窗口解释**的帧。
    边界必须诚实：real_cognitive 只是「无法归因到机器轮次」，不等于已证用户认知回合；
    本模块不宣称任何一帧证明真源已自治复活。
    """
    import bisect

    slack = float(cfg.get("backfill_slack_s") or 0.0)
    win_min = float(cfg.get("backfill_window_s") or 0.0)
    win_cap = float(cfg.get("backfill_cap_s") or 0.0)
    rlist = sorted([r for r in (rounds.get("rounds") or [])
                    if r.get("ts") is not None], key=lambda r: float(r["ts"]))
    rts = [r["ts"] for r in rlist]
    real_cog: List[Dict[str, Any]] = []
    backfill: List[Dict[str, Any]] = []
    probe = [dict(r) for r in frames.get("probe") or []]

    def _win(cost):
        base = (float(cost) + slack) if (cost is not None and float(cost) >= 0) else 0.0
        w = max(base, win_min)
        if win_cap > 0:
            w = min(w, win_cap)
        return w

    for r in sorted(frames.get("real") or [], key=lambda x: (x.get("ts") or 0.0)):
        ts = r.get("ts")
        rec = dict(r)
        owner = None
        if ts is not None and rts:
            k = bisect.bisect_left(rts, ts)
            for j in (k - 2, k - 1, k, k + 1):
                if not (0 <= j < len(rlist)):
                    continue
                cand = rlist[j]
                dt = float(ts) - cand["ts"]
                win = _win(cand.get("cost_s"))
                if win <= 0 or abs(dt) > win:
                    continue
                if owner is None or abs(dt) < abs(owner[2]):
                    owner = (j, cand, dt, win)
        if owner is not None:
            j, cand, dt, win = owner
            rec.update({
                "origin": "machine_backfill",
                "round_seq": cand.get("seq"),
                "round_session": cand.get("session"),
                "round_no": cand.get("round"),
                "round_dt_s": round(dt, 3),
                "round_cost_s": cand.get("cost_s"),
                "round_window_s": round(win, 3),
                "sc_matched_with_round": bool(
                    rec.get("sc") is not None and cand.get("emitted_sc") is not None
                    and abs(float(rec["sc"]) - float(cand["emitted_sc"])) < 1e-6),
            })
            backfill.append(rec)
        else:
            rec["origin"] = "real_cognitive"
            if ts is not None and rts:      # 记录与最近轮次的绝对距离，供人工核对边界帧
                k = bisect.bisect_left(rts, ts)
                gaps = [abs(rlist[j]["ts"] - float(ts)) for j in (k - 1, k) if 0 <= j < len(rlist)]
                rec["nearest_round_gap_s"] = round(min(gaps), 3) if gaps else None
                # 辅助线索（不参与归类）：该帧 sc 是否与近邻轮次记录的 sc 数值精确相等
                suspect = None
                for j in (k - 1, k, k + 1):
                    if not (0 <= j < len(rlist)) or rec.get("sc") is None:
                        continue
                    cand = rlist[j]
                    for field in ("emitted_sc", "sc"):
                        v = cand.get(field)
                        if v is None:
                            continue
                        if abs(float(rec["sc"]) - float(v)) < 1e-6:
                            suspect = {"round_no": cand.get("round"), "matched_field": field,
                                       "round_dt_s": round(float(ts) - cand["ts"], 3)}
                            break
                    if suspect:
                        break
                rec["suspicious_machine_value"] = suspect
            real_cog.append(rec)

    strong = sum(1 for r in backfill if r.get("sc_matched_with_round"))
    return {
        "real_cognitive": real_cog,
        "machine_backfill": backfill,
        "probe": probe,
        "criteria": {
            "basis": "file_time_relation_only",
            "backfill_window": "|frame.ts - round.ts| <= min(max(round.cost + slack, window_min), cap)",
            "slack_s": slack,
            "window_min_s": win_min,
            "cap_s": win_cap,
            "frames_per_round": "unbounded_within_window",
            "rounds_available": len(rlist),
            "no_self_report_fields": "补帧判定只用轮次 ts 与实测 cost；不读 ok/emitted/status 等自述字段",
            "boundary": "real_cognitive 只表示无法归因到机器轮次，不代表已证用户认知回合",
        },
        "counts": {
            "real_cognitive": len(real_cog),
            "machine_backfill": len(backfill),
            "machine_backfill_sc_confirmed": strong,
            "real_cognitive_suspicious": sum(1 for r in real_cog if r.get("suspicious_machine_value")),
            "probe": len(probe),
            "real_total": len(real_cog) + len(backfill),
            "non_probe": len(real_cog),      # 兼容旧快照字段名（旧判据已废弃）
            "probe_adjacent": 0,             # 兼容旧快照字段名（旧判据已废弃）
        },
        "backfill_evidence": [
            {"iso": r.get("iso"), "sc": r.get("sc"), "round_no": r.get("round_no"),
             "round_dt_s": r.get("round_dt_s"), "round_cost_s": r.get("round_cost_s"),
             "round_window_s": r.get("round_window_s"),
             "sc_matched_with_round": r.get("sc_matched_with_round")}
            for r in backfill[-12:]
        ],
    }


def split_real_origin(frames: Dict[str, Any], pair_s: float,
                      rounds: Optional[Dict[str, Any]] = None,
                      slack_s: float = 10.0) -> Dict[str, Any]:
    """兼容旧入口：请优先用 classify_frame_origin（需要轮次证据）。

    未提供轮次证据时无法识别机器补帧，此时所有 entropy.update 帧只能标为
    real_cognitive（并在 criteria.warning 声明证据缺失、补帧计数为下界），
    宁可承认无法归因，也不把无证据的帧说成已证真认知。
    """
    cfg = {"backfill_window_s": float(pair_s or 0.0), "backfill_slack_s": float(slack_s or 0.0)}
    rset = rounds if isinstance(rounds, dict) else {"rounds": []}
    out = classify_frame_origin(frames, rset, cfg)
    if not rset.get("rounds"):
        out["criteria"]["rounds_available"] = 0
        out["criteria"]["warning"] = ("no_round_evidence: 无轮次证据，无法识别机器补帧，"
                                      "counts.machine_backfill 为下界 (0)")
    return out



def read_novelty(root: str, window_bytes: int, iso_guard: Isolation) -> List[Dict[str, Any]]:
    """解析 external_stimulus.jsonl 尾部的 novelty 数据字段。"""
    path = os.path.join(root, "memory", "evolution", "external_stimulus.jsonl")
    recs: List[Dict[str, Any]] = []
    for line in _tail_lines(path, window_bytes):
        try:
            raw = json.loads(line)
        except ValueError:
            continue
        row = iso_guard.sanitize(raw)
        stim = row.get("external_stimulus")
        stem = stim if isinstance(stim, dict) else {}
        nov = _num(stem.get("novelty"))
        if nov is None:
            nov = _num(stem.get("novelty_ratio"))
        if nov is None:
            nov = _num(row.get("novelty"))
        ts = _num(stem.get("ts")) or _num(row.get("ts"))
        recs.append({
            "ts": float(ts) if ts is not None else None,
            "iso": _iso(float(ts)) if ts is not None else None,
            "novelty": nov,
            "suppressed": bool(row.get("suppressed")),
            "reason": str(row.get("reason") or "")[:64],
        })
    recs.sort(key=lambda r: (r["ts"] or 0.0))
    return recs


# ---------------------------------------------------------------------------
# 硬规则判形态
# ---------------------------------------------------------------------------

def _sc_stats(seq: List[float]) -> Dict[str, Any]:
    if not seq:
        return {"n": 0}
    std = statistics.pstdev(seq) if len(seq) > 1 else 0.0
    return {
        "n": len(seq),
        "min": round(min(seq), 6),
        "max": round(max(seq), 6),
        "range": round(max(seq) - min(seq), 6),
        "mean": round(statistics.fmean(seq), 6),
        "std": round(std, 8),
        "last": round(seq[-1], 6),
    }


def _reversal_ratio(seq: List[float]) -> float:
    diffs = [seq[i + 1] - seq[i] for i in range(len(seq) - 1)]
    signs = [1 if d > 0 else (-1 if d < 0 else 0) for d in diffs]
    flips = sum(1 for i in range(len(signs) - 1)
                if signs[i] and signs[i + 1] and signs[i] != signs[i + 1])
    denom = max(1, len(signs) - 1)
    return flips / float(denom)


def classify_forms(eve: Dict[str, Any], cfg: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
    """按硬规则判定四种空转形态。纯算术，输入只有硬指标与数值字段。"""
    now = now or _now()
    forms: Dict[str, Any] = {}

    # --- 三类帧独立计数：真实认知帧 / 机器补帧 / 探针帧（只读文件时间关系）---
    grp0 = eve.get("read_sc_live") or {}
    rounds = eve.get("read_autoloop_rounds") or {"rounds": []}

    def _upto(rows):
        return [r for r in (rows or []) if r.get("ts") is None or float(r["ts"]) <= now]

    grp = {"real": _upto(grp0.get("real")), "probe": _upto(grp0.get("probe")),
           "keepalive": _upto(grp0.get("keepalive")),
           "other": grp0.get("other"), "parsed": grp0.get("parsed")}
    cls = classify_frame_origin(grp, rounds, cfg)
    all_real_cog = list(cls.get("real_cognitive") or [])
    all_backfill = list(cls.get("machine_backfill") or [])
    real_cog = [r for r in all_real_cog if r.get("sc") is not None]
    backfill = [r for r in all_backfill if r.get("sc") is not None]
    probe_frames = grp.get("probe") or []
    counts = cls.get("counts") or {}

    def _last(rows):
        vals = [r["ts"] for r in rows if r.get("ts")]
        return max(vals) if vals else None

    last_real_ts = _last(all_real_cog)
    last_backfill_ts = _last(all_backfill)
    last_probe_ts = _last(probe_frames)
    last_any_ts = _last(list(grp.get("real") or []) + list(grp.get("probe") or []))
    real_age = _age(now, last_real_ts)
    backfill_age = _age(now, last_backfill_ts)
    probe_age = _age(now, last_probe_ts)
    any_age = _age(now, last_any_ts)
    sc_meta = (eve.get("targets") or {}).get("sc_live") or {}

    # --- 真空型：彻底断供（任何帧都不再产出，连补帧与探针都没有）---
    vac_hit = bool(any_age is None or any_age > cfg["gap_s"])
    forms["VACUUM"] = {
        "hit": vac_hit,
        "value": any_age,
        "threshold_s": cfg["gap_s"],
        "basis": "all_frames_silent",
        "last_any_frame_ts": _iso(last_any_ts),
        "last_any_frame_age_s": any_age,
        "last_real_cognitive_ts": _iso(last_real_ts),
        "last_real_cognitive_age_s": real_age,
        "backfill_last_ts": _iso(last_backfill_ts),
        "backfill_last_age_s": backfill_age,
        "probe_last_age_s": probe_age,
        "frame_class_counts": counts,
        # 旧字段名保留为别名（语义已迁移到真实认知帧，供历史快照比对）
        "last_non_probe_ts": _iso(last_real_ts),
        "last_non_probe_age_s": real_age,
        "non_probe_frames_in_window": len(real_cog),
        "probe_adjacent_frames": 0,
        "probe_adjacent_only": False,
        "all_update_frames_in_window": len(all_real_cog) + len(all_backfill),
        "frame_origin_counts": counts,
        "sc_live_age_s": sc_meta.get("age_s"),
        "evidence": ("真空型判据 = 全部 sc_live 帧（含 machine_backfill 与 probe）的末次 ts 龄 > gap_s，"
                     "即彻底断供；不使用任何 running/status/last_changed 自述字段。"),
    }

    # --- 有帧无认知：补帧/探针仍在产出，真实认知帧零增量 ---
    fo_hit = False
    fo_why = ""
    if real_age is None or real_age > cfg["frame_only_gap_s"]:
        if any_age is not None and any_age <= cfg["frame_only_active_s"]:
            fo_hit = True
            fo_why = ("补帧/探针仍在产出（末帧龄 %.0fs），真实认知帧%s"
                      % (any_age, "在窗口内为空" if real_age is None
                         else "末帧龄 %.0fs 已超阈值 %.0fs"
                              % (real_age, cfg["frame_only_gap_s"])))
    forms["FRAME_ONLY"] = {
        "hit": fo_hit,
        "value": real_age,
        "threshold_s": cfg["frame_only_gap_s"],
        "active_threshold_s": cfg["frame_only_active_s"],
        "basis": "real_cognitive_frames_only",
        "last_real_cognitive_ts": _iso(last_real_ts),
        "last_real_cognitive_age_s": real_age,
        "last_any_frame_ts": _iso(last_any_ts),
        "last_any_frame_age_s": any_age,
        "backfill_last_ts": _iso(last_backfill_ts),
        "backfill_last_age_s": backfill_age,
        "probe_last_age_s": probe_age,
        "frame_class_counts": counts,
        "backfill_evidence": cls.get("backfill_evidence"),
        "why": fo_why,
        "evidence": ("有帧不等于有认知：机器补帧与探针帧照常产出时，真实认知帧可以零增量。"
                     "本形态只认真实认知帧的末次 ts，机器补帧与探针帧一律不计入认知。"),
        "not_revival_evidence": "机器补帧不能作为熵源自治复活的证据。",
        "vs_vacuum": ("真空型=任何帧都停了（彻底断供）；有帧无认知=有人往 sc_live 里写帧，"
                      "但没有一处真实认知回合在发生。"),
    }


    # --- 塌陷型：S_c 方差趋零（只用真实认知帧，机器补帧与探针帧一律排除）---
    real_sc = [float(r["sc"]) for r in real_cog][-cfg["window_frames"]:]
    stats = _sc_stats(real_sc)
    col_hit = False
    col_why = ""
    if stats.get("n", 0) >= cfg["min_frames"]:
        if stats["std"] < cfg["flat_std"] or stats["range"] < cfg["flat_range"]:
            col_hit = True
            col_why = "std/range 低于阈值"
        else:
            cnt: Dict[float, int] = {}
            for v in real_sc:
                k = round(v, 6)
                cnt[k] = cnt.get(k, 0) + 1
            mode_val, mode_n = max(cnt.items(), key=lambda kv: kv[1])
            if mode_n / float(len(real_sc)) >= cfg["mode_ratio"]:
                col_hit = True
                col_why = "众数占比超阈值（mode=%.6f 占 %.2f）" % (mode_val, mode_n / float(len(real_sc)))
    forms["COLLAPSE"] = {
        "hit": col_hit,
        "value": stats.get("std"),
        "threshold_std": cfg["flat_std"],
        "threshold_range": cfg["flat_range"],
        "stats": stats,
        "basis": ("real_cognitive_frames" if stats.get("n", 0) >= cfg["min_frames"]
                  else "insufficient_real_cognitive_frames"),
        "why": col_why,
        "evidence": "仅用真实认知帧（无法归因到机器轮次窗口的 entropy.update 帧）的 sc 值；"
                    "机器补帧与探针帧不参与。帧数不足 min_frames 时不判定，交由真空型/有帧无认知承载。",
    }

    # --- 退化型：novelty 并列饱和 ---
    nov = [r for r in (eve.get("read_novelty") or []) if r.get("novelty") is not None][-cfg["novelty_frames"]:]
    deg_hit = False
    deg_why = ""
    deg_detail: Dict[str, Any] = {"n": len(nov)}
    if len(nov) >= cfg["novelty_min"]:
        vals = [float(r["novelty"]) for r in nov]
        mx = max(vals)
        mx_n = sum(1 for v in vals if abs(v - mx) < 1e-9)
        uniq = len({round(v, 6) for v in vals})
        sup = sum(1 for r in nov if r.get("suppressed")) / float(len(nov))
        deg_detail = {
            "n": len(vals), "max": round(mx, 6), "max_ties": mx_n,
            "max_tie_ratio": round(mx_n / float(len(vals)), 4),
            "unique": uniq, "unique_ratio": round(uniq / float(len(vals)), 4),
            "suppressed_ratio": round(sup, 4),
            "last_reason": nov[-1].get("reason"),
        }
        if mx_n / float(len(vals)) >= cfg["saturation_ratio"] and mx >= cfg["saturation_ceiling"]:
            deg_hit = True
            deg_why = "最大 novelty 并列占比超阈值且顶到上限"
        elif uniq / float(len(vals)) <= cfg["unique_ratio"]:
            deg_hit = True
            deg_why = "novelty 取值多样性枯竭"
    forms["DEGENERATE"] = {
        "hit": deg_hit,
        "value": deg_detail.get("max_tie_ratio"),
        "threshold_ratio": cfg["saturation_ratio"],
        "detail": deg_detail,
        "why": deg_why,
        "evidence": "只看 external_stimulus.jsonl 的 novelty 数值分布，不看 success/failed 等自述。",
    }

    # --- 躁动型：剧烈震荡且不收敛 ---
    agit_hit = False
    agit_detail: Dict[str, Any] = {}
    if stats.get("n", 0) >= cfg["min_frames"]:
        rev = _reversal_ratio(real_sc)
        tail = real_sc[-3:]
        tail_range = round(max(tail) - min(tail), 6)
        drift = round(abs(real_sc[-1] - stats["mean"]), 6)
        agit_detail = {
            "reversal_ratio": round(rev, 4),
            "range": stats["range"],
            "tail3_range": tail_range,
            "drift_from_mean": drift,
        }
        if (stats["range"] >= cfg["osc_range"] and rev >= cfg["osc_reversal"]
                and tail_range >= cfg["osc_tail_range"]):
            agit_hit = True
    forms["AGITATED"] = {
        "hit": agit_hit,
        "value": agit_detail.get("reversal_ratio"),
        "thresholds": {"range": cfg["osc_range"], "reversal": cfg["osc_reversal"],
                       "tail_range": cfg["osc_tail_range"]},
        "detail": agit_detail,
        "evidence": "sc 序列方向反转率与区间幅度，全部由帧内 sc/ts 计算。",
    }

    hits = [k for k, v in forms.items() if v.get("hit")]
    if not hits:
        verdict = "HEALTHY"
    elif len(hits) == 1:
        verdict = hits[0]
    else:
        verdict = "MULTI:" + "+".join(hits)
    return {"forms": forms, "hits": hits, "verdict": verdict, "judged_at": _iso(now),
            "frame_classes": counts, "frame_criteria": cls.get("criteria")}


# ---------------------------------------------------------------------------
# 报警（只报警，不动手）
# ---------------------------------------------------------------------------

def build_alerts(judgement: Dict[str, Any], eve: Dict[str, Any], cfg: Dict[str, Any],
                 patterns: Dict[str, Any]) -> List[Dict[str, Any]]:
    alerts: List[Dict[str, Any]] = []
    forms = judgement["forms"]
    vac = forms["VACUUM"]
    if vac["hit"]:
        if vac.get("last_any_frame_age_s") is None:
            msg = "彻底断供：尾部窗口内 0 条 sc_live 帧（真实认知帧 / 机器补帧 / 探针帧均为空）"
            age = cfg["gap_s"] * (cfg["vacuum_crit_mult"] + 1)
        else:
            age = vac.get("last_any_frame_age_s") or 0.0
            fcls = vac.get("frame_class_counts") or {}
            msg = ("彻底断供：全部帧末次 ts 龄 %.0fs（阈值 %.0fs）；"
                   "窗口内真实认知帧 %d 条 / 机器补帧 %d 条 / 探针帧 %d 条"
                   % (age, cfg["gap_s"], int(fcls.get("real_cognitive") or 0),
                      int(fcls.get("machine_backfill") or 0),
                      int(fcls.get("probe") or 0)))
        level = "crit" if age > cfg["gap_s"] * cfg["vacuum_crit_mult"] else "warn"
        alerts.append({
            "level": level, "form": "VACUUM", "code": "OBS_SC_NO_NEW_FRAME",
            "msg": msg,
            "evidence": {"last_any_frame_ts": vac["last_any_frame_ts"],
                         "last_any_frame_age_s": vac["last_any_frame_age_s"],
                         "last_real_cognitive_ts": vac["last_real_cognitive_ts"],
                         "frame_class_counts": vac.get("frame_class_counts")},
            "action": "只报警，不修改任何执行逻辑；请在外部决定是否补真实调用点。",
        })
    if forms["FRAME_ONLY"]["hit"]:
        fo = forms["FRAME_ONLY"]
        alerts.append({
            "level": "crit", "form": "FRAME_ONLY", "code": "OBS_FRAME_ONLY_NO_COGNITION",
            "msg": "有帧无认知：%s" % (fo.get("why") or "真实认知帧零增量，但补帧/探针仍在产出"),
            "evidence": {"last_real_cognitive_ts": fo["last_real_cognitive_ts"],
                         "last_real_cognitive_age_s": fo["last_real_cognitive_age_s"],
                         "last_any_frame_ts": fo["last_any_frame_ts"],
                         "last_any_frame_age_s": fo["last_any_frame_age_s"],
                         "frame_class_counts": fo["frame_class_counts"]},
            "action": ("只报警；有帧不等于有认知，补帧与探针帧持续产出不能作为真源存活的证据，"
                       "需补真实认知调用点。"),
        })
    fcls = forms["FRAME_ONLY"].get("frame_class_counts") or {}
    if int(fcls.get("machine_backfill") or 0) > 0:
        alerts.append({
            "level": "warn", "form": "FRAME_ONLY", "code": "OBS_BACKFILL_PRESENT",
            "msg": ("检测到 %d 条机器补帧（其中 %d 条与轮次 emit 数值精确匹配）："
                    "补帧不能作为熵源自治复活证据"
                    % (int(fcls.get("machine_backfill") or 0),
                       int(fcls.get("machine_backfill_sc_confirmed") or 0))),
            "evidence": {"frame_class_counts": fcls,
                         "backfill_evidence": forms["FRAME_ONLY"].get("backfill_evidence")},
            "action": "只报警；机器补帧单独计量，禁止计入认知增量。",
        })
    if forms["COLLAPSE"]["hit"]:
        alerts.append({
            "level": "crit", "form": "COLLAPSE", "code": "OBS_SC_VARIANCE_ZERO",
            "msg": "S_c 方差趋零：%s" % (forms["COLLAPSE"].get("why") or "std/range 低于阈值"),
            "evidence": forms["COLLAPSE"]["stats"],
            "action": "只报警；S_c 恒定不等于稳态，需人工核对熵输入是否同源重复。",
        })
    if forms["DEGENERATE"]["hit"]:
        alerts.append({
            "level": "crit", "form": "DEGENERATE", "code": "OBS_NOVELTY_SATURATED",
            "msg": "novelty 并列饱和：%s" % (forms["DEGENERATE"].get("why") or ""),
            "evidence": forms["DEGENERATE"]["detail"],
            "action": "只报警；饱和的 novelty 不应继续作为进展证据。",
        })
    if forms["AGITATED"]["hit"]:
        alerts.append({
            "level": "warn", "form": "AGITATED", "code": "OBS_SC_OSCILLATING",
            "msg": "S_c 剧烈震荡且不收敛：反转率 %.2f，区间 %.4f"
                   % (forms["AGITATED"]["detail"].get("reversal_ratio") or 0.0,
                      forms["AGITATED"]["detail"].get("range") or 0.0),
            "evidence": forms["AGITATED"]["detail"],
            "action": "只报警；核对是否存在相互抵消的写回路径。",
        })
    if len(judgement["hits"]) >= 2:
        alerts.append({
            "level": "crit", "form": "MULTI", "code": "OBS_MULTI_FORM",
            "msg": "多形态并存：%s" % "+".join(judgement["hits"]),
            "evidence": {"hits": judgement["hits"]},
            "action": "只报警；禁止用单项改善声称已打通。",
        })
    if patterns.get("matched"):
        alerts.append({
            "level": "warn", "form": "REPEAT", "code": "OBS_KNOWN_PATTERN",
            "msg": "命中已登记问题模式：%s" % ",".join(
                m["pattern_id"] for m in patterns["matched"]),
            "evidence": {"matched": patterns["matched"]},
            "action": "只报警；比对历史快照确认是否为重复踩坑。",
        })
    return alerts


def load_patterns(root: str) -> Dict[str, Any]:
    """只读加载问题模式库；文件缺失时用内置默认集，绝不写盘。"""
    path = os.path.join(root, OUT_DIRNAME, "patterns.json")
    lib: Iterable[Dict[str, Any]] = DEFAULT_PATTERNS
    src = "builtin"
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                data = json.load(fh)
            got = data.get("patterns") if isinstance(data, dict) else data
            if isinstance(got, list) and got:
                lib = [p for p in got if isinstance(p, dict)]
                src = "file"
        except (OSError, ValueError):
            src = "builtin(fallback:patterns_unreadable)"
    return {"library": src, "path": path, "patterns": list(lib)}


def ensure_patterns(root: str) -> Dict[str, Any]:
    """首次运行把内置问题模式库落到 observer_audit/patterns.json（仅当不存在时创建一次）。

    之后本模块对该文件**只读**：任何后续运行都不会覆盖或改写它，
    外部可安全地人工扩充该库，观察者只做比对。
    """
    path = os.path.join(root, OUT_DIRNAME, "patterns.json")
    if os.path.isfile(path):
        return {"created": False, "path": path}
    _assert_safe_out(root, path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    doc = {
        "version": 2,
        "readonly_after_creation": True,
        "created_at": _iso(_now()),
        "created_by": "observer_audit.py/%s" % __version__,
        "note": "问题模式库：观察者只读比对，不自动改写；扩充请人工编辑本文件。",
        "patterns": [dict(p) for p in DEFAULT_PATTERNS],
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    os.replace(tmp, path)
    return {"created": True, "path": path}


def match_patterns(judgement: Dict[str, Any], lib: Dict[str, Any]) -> Dict[str, Any]:
    """只读比对问题模式库。

    kind=principle 的条目是「判定准则」沉淀（如 mtime 新鲜不等于活着、状态自述不可作为判定依据），
    不参与形态命中与报警，只在 principles 字段随快照留存，供后续熵复盘比对引用。
    """
    hits = set(judgement["hits"])
    matched = []
    principles = []
    for p in lib["patterns"]:
        if str(p.get("kind") or "") == "principle":
            principles.append({"pattern_id": p.get("pattern_id"), "name": p.get("name"),
                               "advice": p.get("advice")})
            continue
        form = str(p.get("form") or "")
        if form == "MULTI":
            if len(hits) >= 2:
                matched.append({"pattern_id": p.get("pattern_id"), "name": p.get("name"),
                                "advice": p.get("advice")})
        elif form in hits:
            matched.append({"pattern_id": p.get("pattern_id"), "name": p.get("name"),
                            "advice": p.get("advice")})
    return {
        "library": lib["library"],
        "library_path": lib["path"],
        "signature": judgement["verdict"],
        "matched": matched,
        "principles": principles,
        "principle_count": len(principles),
        "readonly": True,
    }



# ---------------------------------------------------------------------------
# 双向记忆（向内只追加）
# ---------------------------------------------------------------------------

FORBIDDEN_OUT_PREFIX = ("data", "memory/evolution", "memory\\evolution")


def _assert_safe_out(root: str, path: str) -> None:
    rel = os.path.relpath(os.path.abspath(path), os.path.abspath(root)).replace("\\", "/")
    for pre in FORBIDDEN_OUT_PREFIX:
        p = pre.replace("\\", "/")
        if rel == p or rel.startswith(p + "/"):
            raise RuntimeError("拒绝写入受保护目录：%s（只允许写入 %s/）"
                               % (rel, OUT_DIRNAME))


def _append_jsonl(root: str, path: str, obj: Dict[str, Any]) -> Dict[str, Any]:
    """原子追加：单行 JSON + os.O_APPEND，写前做路径白名单断言。"""
    _assert_safe_out(root, path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    line = json.dumps(obj, ensure_ascii=False, sort_keys=False) + "\n"
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    try:
        size = os.path.getsize(path)
    except OSError:
        size = None
    return {"path": path, "bytes_after": size}


def read_last_snapshot(root: str) -> Optional[Dict[str, Any]]:
    """读取上一轮快照（用于计算增量），只读。"""
    snap_dir = os.path.join(root, OUT_DIRNAME, "snapshots")
    if not os.path.isdir(snap_dir):
        return None
    files = sorted(f for f in os.listdir(snap_dir) if f.endswith(".jsonl"))
    if not files:
        return None
    path = os.path.join(snap_dir, files[-1])
    last = None
    for line in _tail_lines(path, 256 * 1024):
        try:
            last = json.loads(line)
        except ValueError:
            continue
    return last


def _deltas(prev: Optional[Dict[str, Any]], cur: Dict[str, Any]) -> Dict[str, Any]:
    """与上一轮快照的硬指标增量（行数/字节数/目录条目数），用于检测"零新增"。"""
    if not prev:
        return {}
    out: Dict[str, Any] = {}
    pt = (prev.get("targets") or {})
    ct = (cur.get("targets") or {})
    for role, meta in ct.items():
        pm = pt.get(role) or {}
        for key in ("rows", "size_bytes", "entries"):
            if key in meta and key in pm and isinstance(meta[key], int) and isinstance(pm[key], int):
                out.setdefault(role, {})[key + "_delta"] = meta[key] - pm[key]
    return out


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def collect(root: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    iso_guard = Isolation()
    targets: Dict[str, Any] = {}
    for t in WATCH_TARGETS:
        path = os.path.join(root, t["rel"].replace("/", os.sep))
        role = t["role"]
        meta: Dict[str, Any] = {"rel": t["rel"], "kind": t["kind"]}
        if t["kind"] == "dir":
            meta.update(_dir_entries(path))
        else:
            meta.update(_stat_meta(path))
            if meta.get("exists"):
                meta["sha256"] = _sha256(path)
                if t["kind"] == "jsonl":
                    meta.update(_jsonl_rows(path))
        targets[role] = meta

    frames = read_sc_frames(root, cfg["tail_window_bytes"], iso_guard)
    rounds = read_autoloop_rounds(root, cfg["tail_window_bytes"], iso_guard)
    frames["origin"] = classify_frame_origin(frames, rounds, cfg)
    novelty = read_novelty(root, cfg["tail_window_bytes"], iso_guard)
    eve = {"targets": targets, "read_sc_live": frames,
           "read_autoloop_rounds": rounds, "read_novelty": novelty}
    return {"evidence": eve, "isolation": iso_guard.as_dict()}


def observe(root: Optional[str] = None,
            write: bool = True,
            config: Optional[Dict[str, Any]] = None,
            as_of: Optional[float] = None) -> Dict[str, Any]:
    """执行一轮观测，返回结构化 JSON（并可选写入自身独立目录）。

    as_of 仅用于**回放**：把判定时点设为该 unix 秒，只采信 ts <= as_of 的帧，
    用于与历史时点对照；不改变任何磁盘状态。
    """
    t0 = time.time()
    root = os.path.abspath(root or DEFAULT_ROOT)
    cfg = dict(DEFAULTS)
    if config:
        for k, v in config.items():
            if k in cfg:
                cfg[k] = v
    raw = collect(root, cfg)
    eve = raw["evidence"]
    prev = read_last_snapshot(root)
    fcls = classify_frame_origin(eve["read_sc_live"],
                                 eve.get("read_autoloop_rounds") or {}, cfg)
    judgement = classify_forms(eve, cfg, now=as_of)
    seeded = (ensure_patterns(root) if write
              else {"created": False, "path": os.path.join(root, OUT_DIRNAME, "patterns.json")})
    lib = load_patterns(root)
    patterns = match_patterns(judgement, lib)
    alerts = build_alerts(judgement, eve, cfg, patterns)
    now = _now()

    snap: Dict[str, Any] = {
        "snapshot_id": "%s#%d" % (time.strftime("%Y%m%dT%H%M%S", time.localtime(now)), os.getpid()),
        "ts": round(now, 3),
        "iso": _iso(now),
        "root": root,
        "observer_version": __version__,
        "as_of": _iso(as_of) if as_of else None,
        "policy": {
            "evidence_isolation": "只采文件系统硬指标 + 白名单数值字段",
            "readonly_scope": "不 import 业务模块、不写现有状态文件、不修改执行逻辑",
            "write_scope": "%s/ 内 snapshots 与 alerts（可用 --no-write 关闭）" % OUT_DIRNAME,
            "forbidden_out": list(FORBIDDEN_OUT_PREFIX),
        },
        "targets": eve["targets"],
        "frames": {
            "real_cognitive_sc": [r["sc"] for r in fcls.get("real_cognitive") or []
                                  if r.get("sc") is not None][-cfg["window_frames"]:],
            "real_cognitive_ts_iso": [r["iso"] for r in fcls.get("real_cognitive") or []][-cfg["window_frames"]:],
            "machine_backfill_sc": [r["sc"] for r in fcls.get("machine_backfill") or []
                                    if r.get("sc") is not None][-cfg["window_frames"]:],
            "probe_sc": [r["sc"] for r in eve["read_sc_live"]["probe"]
                         if r.get("sc") is not None][-8:],
            "novelty": [r["novelty"] for r in eve["read_novelty"]
                        if r.get("novelty") is not None][-cfg["novelty_frames"]:],
            "counts": {
                "real_cognitive": int((judgement.get("frame_classes") or {}).get("real_cognitive") or 0),
                "machine_backfill": int((judgement.get("frame_classes") or {}).get("machine_backfill") or 0),
                "machine_backfill_sc_confirmed": int(
                    (judgement.get("frame_classes") or {}).get("machine_backfill_sc_confirmed") or 0),
                "probe": int((judgement.get("frame_classes") or {}).get("probe") or 0),
                "keepalive": len(eve["read_sc_live"]["keepalive"]),
                "other": eve["read_sc_live"]["other"],
                "parsed_in_window": eve["read_sc_live"]["parsed"],
                "novelty_rows": len(eve["read_novelty"]),
                "autoloop_rounds": int((eve.get("read_autoloop_rounds") or {}).get("count") or 0),
            },
            "frame_classes": judgement.get("frame_classes"),
            "frame_criteria": judgement.get("frame_criteria"),
            "backfill_evidence": (judgement["forms"].get("FRAME_ONLY") or {}).get("backfill_evidence"),
            "origin_counts": (eve["read_sc_live"].get("origin") or {}).get("counts"),
        },
        "isolation": raw["isolation"],
        "forms": judgement["forms"],
        "hits": judgement["hits"],
        "verdict": judgement["verdict"],
        "patterns": patterns,
        "patterns_seed": seeded,
        "alerts": alerts,
        "deltas": _deltas(prev, {"targets": eve["targets"]}),
        "config": {k: cfg[k] for k in sorted(cfg) if k != "tail_window_bytes"},
        "elapsed_ms": int((time.time() - t0) * 1000),
        "readonly": True,
        "writes": [],
    }

    if write:
        out_dir = os.path.join(root, OUT_DIRNAME)
        snap_dir = os.path.join(out_dir, "snapshots")
        day = time.strftime("%Y%m%d", time.localtime(now))
        snap_path = os.path.join(snap_dir, "%s.jsonl" % day)
        snap["writes"].append(_append_jsonl(root, snap_path, snap))
        if alerts:
            alert_path = os.path.join(out_dir, "alerts.jsonl")
            for a in alerts:
                rec = dict(a)
                rec["ts"] = snap["ts"]
                rec["iso"] = snap["iso"]
                rec["snapshot_id"] = snap["snapshot_id"]
                snap["writes"].append(_append_jsonl(root, alert_path, rec))
    return snap


def status(root: Optional[str] = None) -> Dict[str, Any]:
    """只读返回上一轮快照摘要，供外部调用（不触发新采集）。"""
    root = os.path.abspath(root or DEFAULT_ROOT)
    prev = read_last_snapshot(root)
    if not prev:
        return {"ok": True, "has_snapshot": False, "out_dir": os.path.join(root, OUT_DIRNAME)}
    return {
        "ok": True,
        "has_snapshot": True,
        "iso": prev.get("iso"),
        "verdict": prev.get("verdict"),
        "hits": prev.get("hits"),
        "alert_count": len(prev.get("alerts") or []),
        "readonly": True,
    }


def _print_json(obj: Dict[str, Any], pretty: bool) -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # 防 Windows 控制台 GBK 编码异常
    except Exception:  # noqa: BLE001
        pass
    text = json.dumps(obj, ensure_ascii=False, indent=2 if pretty else None)
    sys.stdout.write(text + "\n")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="observer_audit",
        description="独立观察者审计底座：只采集文件系统硬指标，按文件时间关系分类三类帧，硬规则判五种空转形态，只报警不动手。")
    ap.add_argument("--root", default=DEFAULT_ROOT, help="项目根目录（默认按本文件位置推断）")
    ap.add_argument("--gap-s", type=float, default=DEFAULTS["gap_s"],
                    help="真空型：真源帧龄阈值（秒），默认 %(default)s")
    ap.add_argument("--window-frames", type=int, default=DEFAULTS["window_frames"],
                    help="S_c 判形窗口帧数，默认 %(default)s")
    ap.add_argument("--novelty-frames", type=int, default=DEFAULTS["novelty_frames"],
                    help="novelty 判形窗口，默认 %(default)s")
    ap.add_argument("--as-of", default="", help="回放判定时点（'YYYY-MM-DD HH:MM:SS' 或 ISO），只采信该时刻之前的帧")
    ap.add_argument("--backfill-window-s", type=float, default=DEFAULTS["backfill_window_s"],
                    help="机器补帧双向窗口下界（秒），默认 %(default)s")
    ap.add_argument("--frame-only-gap-s", type=float, default=DEFAULTS["frame_only_gap_s"],
                    help="有帧无认知：真实认知帧末帧龄阈值（秒），默认 %(default)s")
    ap.add_argument("--no-write", action="store_true", help="只计算不写盘（完全只读）")
    ap.add_argument("--pretty", action="store_true", help="缩进输出")
    ap.add_argument("--status", action="store_true", help="只读返回上一轮快照摘要")
    ap.add_argument("--compact", action="store_true", help="输出精简字段（不含完整 frames）")
    args = ap.parse_args(argv)

    if args.status:
        _print_json(status(args.root), True)
        return 0

    cfg = {"gap_s": args.gap_s, "window_frames": args.window_frames,
           "novelty_frames": args.novelty_frames,
           "backfill_window_s": args.backfill_window_s,
           "frame_only_gap_s": args.frame_only_gap_s,
           "frame_only_active_s": args.frame_only_gap_s}
    as_of = _parse_iso_ts(args.as_of) if args.as_of else None
    if args.as_of and as_of is None:
        _print_json({"error": "无法解析 --as-of: %s" % args.as_of}, True)
        return 2
    res = observe(root=args.root, write=not args.no_write, config=cfg, as_of=as_of)
    if args.compact:
        res = {k: v for k, v in res.items() if k not in ("targets", "forms")}
    _print_json(res, args.pretty)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
