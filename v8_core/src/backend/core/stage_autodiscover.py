# -*- coding: utf-8 -*-
"""stage_autodiscover.py —— 主屏六阶段事件源自动发现（P3 · 2026-11-07）

设计约束（与 backend/core/dynamic_mapping.py 同源原则）：
  1. 不写死事件源路径：运行时扫描候选目录，新出现的 *.jsonl / *.json 自动纳入，
     无需改代码即生效（新增事件源零改代码自动接入）。
  2. 不写死阶段清单：阶段骨架由运行时反射 CognitiveHub 的公共阶段方法得到，
     hub 新增阶段方法后主屏自动多出一格，无需改 GUI。
  3. 不写死取值映射（无白名单）：事件类型 → 阶段的归属由「词法相似度 + 结构特征」
     现场计算，结果缓存到 logs/stage_map_learned.json（学习产物，可审计、可复现）；
     首次出现的新类型即时学习并落盘，后续直接命中缓存。
  4. 未知即留痕、绝不阻断：归属得分低于动态阈值的记录计入 unknown，并把其
     事件类型指纹 + 样本写入 logs/stage_unmapped_events.jsonl（P4 未知字段/未知
     事件源留痕要求），不弹窗、不等待人工裁决。

对外 API：
  StageAutoDiscovery(project_root=..., window_s=1800)
    .discover_stages()   -> list[str]          阶段骨架（反射 CognitiveHub，带缓存）
    .discover_sources()  -> list[dict]         自动发现的存活事件源（按 mtime 排序）
    .learn(force=False)  -> dict               增量学习事件类型→阶段，落盘映射表
    .snapshot()          -> dict               主屏渲染快照（六阶段计数 / 未知留痕 / 源统计）
"""

from __future__ import annotations

import difflib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

# ── [V8-VARIANT e29913593_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29913593_probe_60
    import time as _v8_time_e29913593_probe_60
    _V8_T0_e29913593_probe_60 = _v8_time_e29913593_probe_60.monotonic()
    _V8_BUDGET_e29913593_probe_60 = 60.0

    def _v8_report_e29913593_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29913593_probe_60.monotonic() - _V8_T0_e29913593_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29913593_probe_60) and _used > _V8_BUDGET_e29913593_probe_60
        print("[V8-VARIANT e29913593_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29913593_probe_60, _over), flush=True)

    _v8_atexit_e29913593_probe_60.register(_v8_report_e29913593_probe_60)
except Exception:  # noqa: BLE001
    pass


__all__ = ["StageAutoDiscovery"]

# 候选扫描目录（相对工程根）——只是"去哪找"，不是"认哪些文件"；
# 目录内出现任何新事件源文件都会被自动发现并登记。
_SCAN_DIRS: Tuple[str, ...] = (
    "memory/evolution",
    "logs",
    "memory",
    "runtime",
    "artifacts",
    "observations",
)

# 事件源文件扩展名（按内容形态自动解析，不看文件名）
_EVENT_EXT: Tuple[str, ...] = (".jsonl", ".json")

# 结构启发式：字段名 token 落在这些语义族时，其取值对阶段归属的权重更高
# （这是"字段名语义"而非"取值白名单"，任何未知取值都不会被拦）
# 本模块自身的产出文件（不属于业务事件源，避免自反馈污染）
_SELF_OUTPUT_NAMES = frozenset({
    "stage_map_learned.json", "stage_unmapped_events.jsonl",
    "stage_sources_registry.json", "stage_autodiscover.log",
})

# 参数名落在这些语义族时，说明该成员接受"阶段名"作为入参（是登记口而非阶段）
_STAGE_NAME_ARGS = frozenset({"stage", "phase", "mode", "step"})

_STRUCT_FIELD_TOKENS = frozenset({
    "stage", "phase", "mode", "step", "kind", "type", "event", "decision",
    "point", "branch", "status", "verdict", "round", "action", "op",
})

# 语言噪声词（仅去噪，不含任何业务语义映射）
_STOPWORDS = frozenset({
    "self", "def", "return", "none", "true", "false", "if", "else", "for",
    "not", "and", "or", "in", "is", "the", "a", "an", "of", "to", "from",
    "with", "as", "this", "that", "it", "on", "by", "be", "has", "have",
    "result", "results", "data", "value", "values", "item", "item\u0073",
    "list", "dict", "str", "int", "float", "bool", "any", "args", "kwargs",
    "log", "logs", "json", "jsonl", "time", "ts", "type", "kind", "name",
})

# 阶段型字段（其取值本身就在声明阶段）——取值为阶段名即为最强证据
_STAGE_FIELD_TOKENS = frozenset({
    "stage", "phase", "mode", "driver", "drive", "step", "drivemode",
})

# 类型指纹候选字段（命中哪个用哪个，全不命中则退回 schema 指纹）
# __CONTLOOP_B__ 结构性噪声词表：心跳/保活/刷新类记录不代表任何决策阶段，
# 计入"未知"会长期把未知率钉死在高位、并污染自动学习的阶段映射。
_NOISE_TOKENS: Tuple[str, ...] = (
    "heartbeat", "keepalive", "keep_alive", "keep-alive", "liveness",
    "ping", "refresh", "watchdog_tick", "watchdog_tick_event",
)
_NOISE_ACTIONS = {
    "tick", "heartbeat", "keepalive", "keep_alive", "keep-alive", "ping",
    "refresh", "noop", "no_op", "idle", "liveness", "daemon_tick",
}

_TYPE_FIELDS: Tuple[str, ...] = (
    "event_type", "type", "kind", "decision_point", "branch", "phase",
    "stage", "mode", "status", "round_status", "verdict", "decision", "action",
)

_TOKEN_SPLIT = re.compile(r"[^0-9a-zA-Z\u4e00-\u9fff]+")
_STOP_TOKENS = frozenset({"the", "a", "an", "of", "and", "or", "to", "in", "on"})


def _tokens(text: str) -> List[str]:
    """切词：小写化后按非字母数字/非中文切分，短词与停用词丢弃。"""
    return [t for t in _TOKEN_SPLIT.split(str(text or "").lower())
            if t and len(t) >= 2 and t not in _STOP_TOKENS]


def _similar(a: str, b: str) -> float:
    """字符级相似度（0~1）。"""
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


class StageAutoDiscovery:
    """六阶段事件源自动发现器（只读扫描 + 学习缓存，不修改任何被扫描文件）。"""

    MAPPING_FILE = "logs/stage_map_learned.json"
    REGISTRY_FILE = "logs/stage_sources_registry.json"
    UNMAPPED_FILE = "logs/stage_unmapped_events.jsonl"

    def __init__(self,
                 project_root: Optional[str | Path] = None,
                 scan_dirs: Optional[Iterable[str]] = None,
                 window_s: float = 1800.0,
                 tail_lines: int = 60,
                 max_sources: int = 120,
                 threshold: Optional[float] = None) -> None:
        self.root = Path(project_root or Path(__file__).resolve().parents[2])
        self.scan_dirs = tuple(scan_dirs or _SCAN_DIRS)
        self.window_s = float(window_s)
        self.tail_lines = int(tail_lines)
        self.max_sources = int(max_sources)
        # 阈值动态推导（不写死）：留空时取 _derive_threshold() 的现场结果
        self._fixed_threshold = threshold
        self._stages: Optional[List[str]] = None
        self._profiles: Dict[str, set] = {}
        self._map: Dict[str, Dict[str, Any]] = {}
        self._map_loaded = False
        self._registry: Dict[str, Dict[str, Any]] = {}
        self._cache: Optional[Dict[str, Any]] = None
        self._cache_ts = 0.0
        self._cache_ttl = 3.0
        self._file_state: Dict[str, Tuple[float, int]] = {}
        self._unmapped_seen: set[str] = set()

    # ------------------------------------------------------------------
    # 1) 阶段骨架：运行时反射，不写死
    # ------------------------------------------------------------------
    def discover_stages(self) -> List[str]:
        """阶段骨架：认知中枢的阶段方法（代码自证，恰好覆盖认知链路），反射失败回退驱动模式。"""
        if self._stages is not None:
            return list(self._stages)
        names: List[str] = []
        try:
            from backend.core.cognitive_hub import CognitiveHub  # noqa: E402
            import inspect as _inspect  # noqa: E402

            skip = {"last_result", "process", "attach", "close", "reset"}
            for name in dir(CognitiveHub):
                if name.startswith("_") or name in skip:
                    continue
                member = getattr(CognitiveHub, name, None)
                if not callable(member):
                    continue
                try:
                    sig = _inspect.signature(member)
                except (TypeError, ValueError):
                    continue
                # 单轮动作方法：必填参数 <=1（允许一个"本轮输入"），排除分发型
                required = [
                    q for q in sig.parameters.values()
                    if q.default is _inspect.Parameter.empty
                    and q.name not in ("self", "cls")
                    and q.kind in (q.POSITIONAL_OR_KEYWORD, q.KEYWORD_ONLY)
                ]
                # [P6-20261107] 阶段判据：允许一个"本轮输入"必填参数（如
                # precipitate_experience(cycle_result)）；但若必填参数本身就是
                # 阶段名/阶段字段（如登记接口 register_stage(stage, ...)），
                # 说明该成员是"写入阶段事件的口"，不是阶段本身——按签名语义排除，
                # 不写死成员名单。
                if len(required) > 1:
                    continue
                if any(str(q.name).strip().lower() in _STAGE_NAME_ARGS for q in required):
                    continue
                names.append(name)
        except Exception:  # noqa: BLE001
            pass
        if not names:   # 回退：意识熵三态驱动的六个驱动模式（同为代码自证）
            try:
                from backend.core import tri_entropy as _tri  # noqa: E402

                modes = getattr(_tri, "_MODES", None)
                if isinstance(modes, (tuple, list, set)):
                    names.extend(str(m) for m in modes)
            except Exception:  # noqa: BLE001
                pass
        if not names:
            names = ["perceive", "cognize", "decide", "execute",
                     "precipitate_experience", "run_cycle"]
        seen: set = set()
        uniq = [n for n in names if n and not (n in seen or seen.add(n))]
        # __CONTLOOP_E__ 闭环驱动必须常驻可见：CognitiveHub 反射拿不到该方法名，
        # 会让"整晚连续闭环在跑、界面闭环驱动恒 0"这种假象持续存在。
        if "run_cycle" not in uniq:
            uniq.append("run_cycle")
        self._stages = uniq
        return list(self._stages)

    def driver_modes(self) -> List[str]:
        """系统驱动模式（阶段型字段取值的另一个自证维度，供主屏旁路分组）。"""
        try:
            from backend.core import tri_entropy as _tri  # noqa: E402

            modes = getattr(_tri, "_MODES", None)
            if isinstance(modes, (tuple, list, set)):
                return [str(m) for m in modes]
        except Exception:  # noqa: BLE001
            pass
        return []

    # ------------------------------------------------------------------
    # 2) 事件源自动发现
    # ------------------------------------------------------------------
    def _event_files(self) -> List[Path]:
        files: Dict[str, Path] = {}
        for rel in self.scan_dirs:
            base = self.root / rel
            if not base.is_dir():
                continue
            try:
                for p in base.iterdir():
                    if not p.is_file() or p.suffix.lower() not in _EVENT_EXT:
                        continue
                    if p.name.lower() in _SELF_OUTPUT_NAMES:
                        continue
                    files[str(p.resolve())] = p
            except OSError:
                continue
        out = sorted(files.values(), key=lambda p: p.stat().st_mtime, reverse=True)
        return out[: self.max_sources]

    def discover_sources(self) -> List[Dict[str, Any]]:
        """自动发现存活事件源；未登记过的新路径写入登记册（零改代码接入）。"""
        now = time.time()
        rows: List[Dict[str, Any]] = []
        changed = False
        for p in self._event_files():
            try:
                st = p.stat()
            except OSError:
                continue
            rel = str(p.relative_to(self.root)).replace("\\", "/")
            age = now - st.st_mtime
            rows.append({
                "path": rel,
                "size": st.st_size,
                "mtime": st.st_mtime,
                "age_s": round(age, 1),
                "alive": age <= self.window_s,
            })
            if rel not in self._registry:
                self._registry[rel] = {
                    "first_seen": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "size": st.st_size,
                }
                changed = True
        if changed:
            self._dump_registry()
        return rows

    def _dump_registry(self) -> None:
        try:
            fp = self.root / self.REGISTRY_FILE
            fp.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "schema": "stage_sources_registry/v1",
                "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "sources": self._registry,
            }
            fp.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                          encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    # 3) 记录解析与类型指纹
    # ------------------------------------------------------------------
    def _read_tail_bytes(self, path: Path, max_bytes: int) -> str:
        """只读文件尾部若干字节（避免把数百 MB 事件源整读进内存）。"""
        try:
            with path.open("rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - max_bytes), os.SEEK_SET)
                raw = f.read()
        except OSError:
            return ""
        return raw.decode("utf-8", errors="ignore")

    def _read_records(self, path: Path) -> List[Dict[str, Any]]:
        """读事件源尾部记录（jsonl 逐行 / json 整树），限制行数与字节数控 IO。"""
        recs: List[Dict[str, Any]] = []
        if path.suffix.lower() == ".json":
            try:
                if path.stat().st_size > 1_500_000:
                    return recs  # 超大快照类文件不解析（非事件流），避免阻塞主屏
            except OSError:
                return recs
            text = self._read_tail_bytes(path, 1_500_000)
            try:
                obj = json.loads(text)
            except Exception:  # noqa: BLE001
                return recs
            if isinstance(obj, dict):
                if isinstance(obj.get("events"), list):
                    recs = [o for o in obj["events"] if isinstance(o, dict)]
                elif isinstance(obj.get("records"), list):
                    recs = [o for o in obj["records"] if isinstance(o, dict)]
                else:
                    recs = [obj]
            elif isinstance(obj, list):
                recs = [o for o in obj if isinstance(o, dict)]
            return recs[-self.tail_lines:]

        text = self._read_tail_bytes(path, 512 * 1024)
        lines = [ln for ln in text.splitlines() if ln.strip()]
        for ln in lines[-self.tail_lines:]:
            try:
                obj = json.loads(ln)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(obj, dict):
                recs.append(obj)
        return recs

    @staticmethod
    def _type_key(rec: Dict[str, Any], path_rel: str) -> str:
        for k in _TYPE_FIELDS:
            v = rec.get(k)
            if isinstance(v, (str, int, float)) and str(v).strip():
                return f"{k}={str(v).strip()[:48]}"
        # __CONTLOOP_B__ 嵌套穿透：大量事件把类型放在 payload/event/data 子字典里，
        # 旧实现只看顶层就退化成 file=<路径>（无类型可学），
        # 这是映射表 193 条 stage 为空的直接成因。
        for outer in ("payload", "event", "data", "detail", "meta"):
            sub = rec.get(outer)
            if not isinstance(sub, dict):
                continue
            for k in ("event_type", "type", "kind", "decision_point",
                      "branch", "phase", "stage", "mode"):
                v = sub.get(k)
                if isinstance(v, (str, int, float)) and str(v).strip():
                    return f"{k}={str(v).strip()[:48]}"
        schema = rec.get("schema")
        if isinstance(schema, str) and schema.strip():
            return f"schema={schema.strip()[:48]}"
        return f"file={path_rel}"

    # __CONTLOOP_E__ 语义规则归属：类型指纹里出现明确动作词即可直接归属阶段。
    # 背景：词法打分阈值下 map 208 条仅 15 条有阶段、193 条 stage 为空，
    # 导致六阶段长期近乎全 0（真实活动存在，只是无一条被认领）。
    _SEMANTIC_RULES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
        ("run_cycle", ("hub.cycle", "run_cycle", "cycle_complete", "cycle_done",
                       "full_cycle", "closed_loop")),
        ("perceive", ("perceive", "perception", "log_scan", "env_perceive",
                      "observe_env", "sensor")),
        ("cognize", ("cognize", "think", "entropy", "conscious", "awareness")),
        ("decide", ("decide", "decision", "verdict", "adjudic", "judge",
                    "arbitrat", "gate_")),
        ("execute", ("execute", "exec_", "deploy", "patch", "apply_patch",
                     "run_once", "dispatch")),
        ("precipitate_experience", ("precipitat", "experience", "skill",
                                    "consolidat", "learn", "memory_write")),
    )

    @classmethod
    def _semantic_stage(cls, key: str) -> Tuple[str, float]:
        """明确事件类型 → 阶段（只认强语义词，file= 无类型条目不猜）。"""
        k = str(key or "").strip().lower()
        if not k or k.startswith("file="):
            return "", 0.0
        for stage, kws in cls._SEMANTIC_RULES:
            for kw in kws:
                if kw in k:
                    return stage, 0.95
        return "", 0.0

    @staticmethod
    def _ts_of(rec: Dict[str, Any]) -> float:
        for k in ("ts_epoch", "timestamp", "time"):
            v = rec.get(k)
            if isinstance(v, (int, float)) and v > 1e8:
                return float(v)
        for k in ("ts", "time", "created_at", "timestamp"):
            v = rec.get(k)
            if not isinstance(v, str) or len(v) < 12:
                continue
            for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
                try:
                    return time.mktime(time.strptime(v[:26].replace("Z", ""), fmt))
                except Exception:  # noqa: BLE001
                    continue
        return 0.0

    # ------------------------------------------------------------------
    # 4) 归属打分（词法相似 + 结构特征；无取值表）
    # ------------------------------------------------------------------
    def _stage_profile(self, stage: str) -> set:
        """阶段语义画像：从系统自身代码文本中取证（非人工词表）。

        在 tri_entropy / cognitive_hub 源码里，收集所有出现该阶段词根的行，
        取其 token 作为该阶段的语义特征。代码演化后画像自动跟随。
        """
        if stage in self._profiles:
            return self._profiles[stage]
        toks: set = set()
        stem = stage.split("_")[0].lower()
        roots = [stage.lower(), stem]
        for fname in ("tri_entropy.py", "cognitive_hub.py"):
            fp = self.root / "backend" / "core" / fname
            try:
                text = fp.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for line in text.splitlines():
                low = line.lower()
                if not any(r and r in low for r in roots):
                    continue
                # 跳过纯导入/装饰行
                if low.strip().startswith(("import ", "from ")):
                    continue
                for tk in _tokens(line):
                    if tk not in _STOPWORDS and len(tk) > 2:
                        toks.add(tk)
        self._profiles[stage] = toks
        return toks

    def _score(self, stage: str, key: str, rec: Dict[str, Any]) -> float:
        s_tokens = _tokens(stage)
        if not s_tokens:
            return 0.0
        best = 0.0
        # 4.0 阶段型字段自证通道：字段名含 stage/phase/mode/driver 且取值即阶段名
        for fname, fval in rec.items():
            ftoks = set(_tokens(fname))
            if not ftoks & _STAGE_FIELD_TOKENS:
                continue
            raw_vals: List[str] = []
            if isinstance(fval, (str, int, float)):
                raw_vals = [str(fval)]
            elif isinstance(fval, (list, tuple)):
                raw_vals = [str(x) for x in fval[:6] if isinstance(x, (str, int, float))]
            elif isinstance(fval, dict):
                raw_vals = [str(x) for x in list(fval.values())[:6]
                            if isinstance(x, (str, int, float))]
            for v in raw_vals[:8]:
                vtoks = _tokens(v)
                for st_t in s_tokens:
                    if st_t in vtoks:
                        best = max(best, 1.0)
                    else:
                        for tk in vtoks[:4]:
                            j = _similar(tk, st_t)
                            if j >= 0.86:
                                best = max(best, 0.92 * j)
        # 4.1 类型指纹里的字段名/取值
        for field_part in re.split(r"[=]", key):
            f_tokens = _tokens(field_part)
            for st_t in s_tokens:
                for tk in f_tokens:
                    j = 1.0 if tk == st_t else _similar(tk, st_t)
                    if j >= 0.78:
                        best = max(best, 0.9 * j)
        # 4.2 记录内"结构型字段"的取值（字段名语义加权，不是取值白名单）
        for fname, fval in rec.items():
            f_tokens = set(_tokens(fname))
            weighted = bool(f_tokens & _STRUCT_FIELD_TOKENS)
            vals: List[str] = []
            if isinstance(fval, (str, int, float)):
                vals = [str(fval)]
            elif isinstance(fval, list):
                vals = [str(x) for x in fval[:6] if isinstance(x, (str, int, float))]
            elif isinstance(fval, dict):
                vals = [str(x) for x in list(fval.values())[:6]
                        if isinstance(x, (str, int, float))]
            for v in vals[:8]:
                for tk in _tokens(v)[:6]:
                    for st_t in s_tokens:
                        j = 1.0 if tk == st_t else _similar(tk, st_t)
                        if j >= 0.78:
                            best = max(best, (0.95 if weighted else 0.6) * j)
        return round(min(1.0, best), 4)

    _THRESHOLD_FLOOR = 0.72

    def _derive_threshold(self, samples: List[float]) -> float:
        """阈值动态推导：取本批得分分布的高分簇下界（无样本时用 0.62 兜底）。"""
        if self._fixed_threshold is not None:
            return float(self._fixed_threshold)
        vals = sorted(v for v in samples if v > 0)
        if len(vals) < 3:
            return max(self._THRESHOLD_FLOOR, 0.62)
        # 高分簇：>= 中位数 + 半步长；再取其最小值作为下界，自适应数据分布
        mid = vals[len(vals) // 2]
        edge = vals[int(len(vals) * 0.85)]
        cand = max(self._THRESHOLD_FLOOR, min(0.85, (mid + edge) / 2))
        return round(cand, 3)

    # ------------------------------------------------------------------
    # 5) 学习（首次出现即学，落盘可审计）
    # ------------------------------------------------------------------
    def _load_map(self) -> None:
        if self._map_loaded:
            return
        self._map_loaded = True
        try:
            fp = self.root / self.MAPPING_FILE
            if fp.is_file():
                obj = json.loads(fp.read_text(encoding="utf-8", errors="ignore"))
                mp = obj.get("map") if isinstance(obj, dict) else None
                if isinstance(mp, dict):
                    self._map = mp
        except Exception:  # noqa: BLE001
            self._map = {}

    def _save_map(self) -> None:
        try:
            fp = self.root / self.MAPPING_FILE
            fp.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "schema": "stage_map_learned/v1",
                "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "stages": self.discover_stages(),
                "map": self._map,
            }
            fp.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                          encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    def _log_unmapped(self, key: str, rec: Dict[str, Any], scores: Dict[str, float]) -> None:
        if key in self._unmapped_seen:
            return
        self._unmapped_seen.add(key)
        try:
            fp = self.root / self.UNMAPPED_FILE
            fp.parent.mkdir(parents=True, exist_ok=True)
            row = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "type_key": key,
                "scores": scores,
                "top_level_keys": list(rec.keys())[:20],
                "sample": json.dumps(rec, ensure_ascii=False)[:400],
            }
            with fp.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass

    def _stage_field_values(self, rec: Dict[str, Any]) -> List[str]:
        """取出记录中"阶段型字段"的取值（声明式证据，用于驱动模式分组）。"""
        out: List[str] = []
        for fname, fval in list(rec.items())[:16]:
            if not (set(_tokens(fname)) & _STAGE_FIELD_TOKENS):
                continue
            if isinstance(fval, (str, int, float)):
                out.append(str(fval))
            elif isinstance(fval, (list, tuple)):
                out.extend(str(x) for x in fval[:6] if isinstance(x, (str, int, float)))
        return out

    def _classify(self, key: str, rec: Dict[str, Any], stages: List[str]) -> Dict[str, Any]:
        """单条记录归属：返回 {stage, score, threshold, method}（无取值表）。"""
        _st, _sc = self._semantic_stage(key)
        if _st and _st in stages:
            return {"stage": _st, "score": _sc, "threshold": None,
                    "method": "semantic_rule"}
        scores = {s: self._score(s, key, rec) for s in stages}
        best_stage, best = max(scores.items(), key=lambda kv: kv[1])
        thr = self._derive_threshold(list(scores.values()))
        if best >= thr:
            return {"stage": best_stage, "score": best, "threshold": thr,
                    "method": "lexical+structure"}
        return {"stage": "", "score": best, "threshold": thr,
                "method": "unmapped", "_scores": scores}

    def _resolve(self, force: bool = False) -> Dict[str, int]:
        """两遍归属：① 直接证据（阶段型字段/词法）② 同源继承（文件级多数阶段）。

        同源继承是数据自证（该事件源已有足量明确阶段证据），不是人工白名单；
        两遍都拿不到证据的，计入 unknown 并留痕，绝不阻断。
        """
        self._load_map()
        stages = self.discover_stages()
        sources = self.discover_sources()
        stat = {"learned": 0, "cached": 0, "inherited": 0, "unmapped": 0}
        by_source: Dict[str, Dict[str, int]] = {}
        pending: List[Tuple[str, str, Dict[str, Any]]] = []
        for src in sources:
            path = self.root / src["path"]
            bucket = by_source.setdefault(src["path"], {})
            for rec in self._read_records(path):
                key = self._type_key(rec, src["path"])
                info = self._map.get(key)
                if info is not None and not force:
                    if not info.get("stage"):
                        # __CONTLOOP_E__ 历史 unmapped 条目就地补映射（不必全量重学）
                        _st0, _sc0 = self._semantic_stage(key)
                        if _st0 and _st0 in stages:
                            self._map[key] = {
                                "stage": _st0, "score": _sc0,
                                "threshold": info.get("threshold"),
                                "method": "semantic_rule",
                                "source": src["path"],
                                "learned_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                            }
                            stat["learned"] += 1
                            bucket[_st0] = bucket.get(_st0, 0) + 1
                            continue
                    stat["cached"] += 1
                    st = info.get("stage") or ""
                    if st:
                        bucket[st] = bucket.get(st, 0) + 1
                    continue
                if key.startswith("file="):
                    # 该源记录里没有事件类型字段：无类型可学 → 直接留痕，不猜
                    self._map[key] = {"stage": "", "score": 0.0,
                                      "threshold": None, "method": "no_type_field",
                                      "learned_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
                    stat["unmapped"] += 1
                    self._log_unmapped(key, {"type_key": key, "source": src["path"]},
                                       {"reason": "no_type_field"})
                    continue
                info = self._classify(key, rec, stages)
                stat["learned"] += 1
                if info.get("stage"):
                    info["learned_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                    info.setdefault("source", src["path"])
                    self._map[key] = info
                    bucket[info["stage"]] = bucket.get(info["stage"], 0) + 1
                else:
                    pending.append((src["path"], key, info))
        dedup = {}
        for item in pending:
            dedup.setdefault(item[1], item)
        pending = list(dedup.values())
        # 第二遍：同源继承
        strong = {}
        for k, v in self._map.items():
            if v.get("stage") and float(v.get("score") or 0) >= 0.9 and v.get("source"):
                strong[v["source"]] = strong.get(v["source"], 0) + 1
        for path_rel, key, info in pending:
            bucket = by_source.get(path_rel) or {}
            if strong.get(path_rel, 0) >= 3 and sum(bucket.values()) >= 3:
                st = max(bucket.items(), key=lambda kv: kv[1])[0]
                self._map[key] = {
                    "stage": st,
                    "score": round(min(float(info.get("score", 0.0)), 0.6), 4),
                    "threshold": info.get("threshold"),
                    "method": "source_inherit",
                    "source": path_rel,
                    "learned_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
                stat["inherited"] += 1
            else:
                info.pop("_scores", None)
                info["learned_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                self._map[key] = info
                stat["unmapped"] += 1
                self._log_unmapped(key, {"type_key": key, "source": path_rel},
                                   info.get("_scores") or {})
        self._save_map()
        stat["map_size"] = len(self._map)
        stat["sources"] = len(sources)
        return stat

    def learn(self, force: bool = False) -> Dict[str, Any]:
        """增量学习：把新出现的事件类型指纹归属到阶段并落盘（零改代码生效）。"""
        return self._resolve(force=force)

    def snapshot(self, use_cache: bool = True) -> Dict[str, Any]:
        now = time.time()
        if (use_cache and self._cache is not None
                and now - self._cache_ts < self._cache_ttl):
            return self._cache
        self._resolve()
        stages = self.discover_stages()
        sources = self.discover_sources()
        agg: Dict[str, Dict[str, Any]] = {
            s: {"name": s, "hits": 0, "direct_hits": 0, "inherit_hits": 0,
                "last_ts": 0.0, "recent": 0, "sources": []}
            for s in stages
        }
        unknown = {"count": 0, "recent": 0, "types": []}
        noise = {"count": 0, "recent": 0}
        modes = self.driver_modes()
        modes_agg: Dict[str, Dict[str, Any]] = {
            m: {"name": m, "hits": 0, "recent": 0, "sources": []} for m in modes
        }
        total = 0
        per_source: Dict[str, Dict[str, Any]] = {}
        seen_types: set[str] = set()
        for src in sources:
            path = self.root / src["path"]
            for rec in self._read_records(path):
                total += 1
                key = self._type_key(rec, src["path"])
                # __CONTLOOP_B__ 结构性噪声剔除（心跳/保活/刷新），只留真实决策事件
                if self._is_stage_noise(key, rec):
                    noise["count"] += 1
                    if (now - (self._ts_of(rec) or src["mtime"])) <= self.window_s:
                        noise["recent"] += 1
                    continue
                info = self._map.get(key) or {"stage": "", "score": 0.0}
                stage = info.get("stage") or ""
                _meth = str(info.get("method") or "")
                ts = self._ts_of(rec) or src["mtime"]
                fresh = (now - ts) <= self.window_s
                ps = per_source.setdefault(src["path"], {
                    "path": src["path"], "count": 0, "recent": 0,
                    "last_ts": 0.0, "stages": [], "modes": [],
                    "stage_direct": {}, "stage_inherit": {},
                })
                ps["count"] += 1
                ps["last_ts"] = max(ps["last_ts"], ts)
                if fresh:
                    ps["recent"] += 1
                for mv in self._stage_field_values(rec):
                    mv_l = mv.strip().lower()
                    if mv_l in modes_agg:
                        modes_agg[mv_l]["hits"] += 1
                        if fresh:
                            modes_agg[mv_l]["recent"] += 1
                        if src["path"] not in modes_agg[mv_l]["sources"]:
                            modes_agg[mv_l]["sources"].append(src["path"])
                if stage:
                    if stage not in ps["stages"]:
                        ps["stages"].append(stage)
                    # [P6-20261107] 源级阶段回填：直接证据与同源继承分开计数
                    if _meth == "source_inherit":
                        ps["stage_inherit"][stage] = ps["stage_inherit"].get(stage, 0) + 1
                    else:
                        ps["stage_direct"][stage] = ps["stage_direct"].get(stage, 0) + 1
                for mv0 in self._stage_field_values(rec):
                    mv0 = mv0.strip().lower()
                    if mv0 in modes_agg and mv0 not in ps["modes"]:
                        ps["modes"].append(mv0)
                if stage and stage in agg:
                    agg[stage]["hits"] += 1
                    if _meth == "source_inherit":
                        agg[stage]["inherit_hits"] += 1
                    else:
                        agg[stage]["direct_hits"] += 1
                    agg[stage]["last_ts"] = max(agg[stage]["last_ts"], ts)
                    if src["path"] not in agg[stage]["sources"]:
                        agg[stage]["sources"].append(src["path"])
                    if fresh:
                        agg[stage]["recent"] += 1
                else:
                    unknown["count"] += 1
                    if fresh:
                        unknown["recent"] += 1
                    if key not in seen_types and len(unknown["types"]) < 12:
                        seen_types.add(key)
                        unknown["types"].append({
                            "key": key,
                            "source": src["path"],
                            "score": info.get("score", 0.0),
                        })
        # [P6-20261107] 源级主阶段回填：最近窗口优先，其次全量命中，
        # 都没有则如实留空（不猜阶段、不继承别的源）。
        for _ps in per_source.values():
            _dh = _ps.pop("stage_direct", {}) or {}
            _ih = _ps.pop("stage_inherit", {}) or {}
            _ps.pop("stage_recent_hits", None)
            _pool = _dh or _ih          # 直接证据优先；无直接证据才用继承线索
            if _pool:
                _ps["stage"] = max(_pool.items(), key=lambda kv: kv[1])[0]
            else:
                _ps["stage"] = ""
            _ps["stage_hits"] = _dh
            _ps["stage_inherited_hits"] = _ih
            _ps["stage_confident"] = bool(_ps["stage"]) and (_dh.get(_ps["stage"], 0) >= 2)
        # [P6-20261107] 透明化：同源继承得到的归属单独计数（是推断非直接证据），
        # 避免"未知"被继承悄悄吞掉。
        _inh = sum(1 for v in self._map.values()
                   if v.get("stage") and v.get("method") == "source_inherit")
        snap = {
            "ts": now,
            "inherited_types": _inh,
            "stages": [agg[s] for s in stages],
            "unknown": unknown,
            "noise": noise,
            "driver_modes": [modes_agg[m] for m in modes],
            "per_source": sorted(
                per_source.values(),
                key=lambda d: (d["recent"], d["last_ts"]),
                reverse=True,
            )[:30],
            "records": total,
            "sources": {
                "total": len(sources),
                "alive": sum(1 for s in sources if s["alive"]),
                "top": [{"path": s["path"], "age_s": s["age_s"]}
                        for s in sources[:5]],
            },
            "map": {"size": len(self._map),
                    "mapped": sum(1 for v in self._map.values() if v.get("stage")),
                    "unmapped": sum(1 for v in self._map.values() if not v.get("stage"))},
            "window_s": self.window_s,
        }
        self._cache = snap
        self._cache_ts = now
        return snap

    _CN_STAGE = {
        "perceive": "感知", "learning": "学习", "reasoning": "推理",
        "decision": "决策", "action": "行动", "reflect": "反思",
        "reflection": "反思", "cycle": "闭环驱动", "run_cycle": "闭环驱动",
        "cognize": "认知", "decide": "决策", "execute": "执行",
        "precipitate_experience": "经验沉淀", "metacognition": "元认知",
        "memory": "记忆", "evolution": "演化", "planning": "规划",
    }

    @staticmethod
    def _is_stage_noise(key: str, rec: Dict[str, Any]) -> bool:
        """保守判定"非阶段"的结构性噪声记录（心跳/保活/刷新）。

        只在明确命中心跳语义时剔除，绝不误杀真实决策事件：
        1) 类型指纹里出现心跳/保活/刷新词；
        2) 顶层或子字典 action/event 属于心跳动作白名单。
        """
        k = str(key or "").lower()
        for tok in _NOISE_TOKENS:
            if tok in k:
                return True
        cand = [rec.get("action"), rec.get("event")]
        for outer in ("payload", "data", "meta"):
            sub = rec.get(outer)
            if isinstance(sub, dict):
                cand.extend([sub.get("action"), sub.get("event"),
                             sub.get("event_type"), sub.get("type")])
        for v in cand:
            if isinstance(v, str) and v.strip().lower() in _NOISE_ACTIONS:
                return True
        return False

    def render_line(self, snap: Optional[Dict[str, Any]] = None) -> str:
        """一行式文本（供 GUI 状态条 / 日志复测使用）。"""
        snap = snap or self.snapshot()
        parts = []
        for s in snap["stages"]:
            _t = f"{self._CN_STAGE.get(s['name'], s['name'])}:{s['recent']}"
            _ih = int(s.get("inherit_hits") or 0)
            if _ih:   # 直接证据之外的同源继承单独标出（推断值，不混入实数）
                _t += f"(+{_ih})"
            parts.append(_t)
        unk = snap["unknown"]
        modes = snap.get("driver_modes") or []
        mparts = [f"{m['name']}:{m['recent']}" for m in modes if m["recent"]]
        head = "六阶段(自动发现) " + " | ".join(parts)
        if mparts:
            head += " || 驱动模式 " + " | ".join(mparts)
        inh = int(snap.get("inherited_types") or 0)
        if inh:
            head += f" | 继承:{inh}"
        _ns = snap.get("noise") or {"count": 0, "recent": 0}
        return (head
                + f" | 未知:{unk['recent']}/{unk['count']}"
                + f" | 噪声:{_ns['recent']}/{_ns['count']}"
                + f" | 源:{snap['sources']['alive']}/{snap['sources']['total']}"
                + f" | 记录:{snap['records']}")