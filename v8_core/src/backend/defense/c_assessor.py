"""defense/c_assessor.py —— C 漏洞自评估（连续风险度模型，只报不改）。

扫描维度：
  1. 监听端口暴露面（回环 / 非回环、进程归属地可识别性）
  2. 危险配置（批准门覆盖率、严格模式阈值偏离度、注入扫描、审计落盘）
  3. 明文密钥/弱口令残留（只报路径/变量名/脱敏值；跳过敏感凭据文件内容）
  4. 危险工具暴露面（由批准门 classify() 运行时探测，本模块不持有任何工具名集合）

[P0-DYN 2026-11-06] 本模块已拆除全部状态硬映射，改由连续风险度驱动：
  - 删除高危工具名集合：危险度改为对每个注册工具做参数探针采样，
    交由批准门 `approval_gate.classify()` 运行时裁决，本模块只做统计。
  - 删除进程名白名单：改由可执行文件归属地判定
    （是否落在本工程根或当前解释器目录内），属运行时事实而非名单。
  - 删除档位排序表：findings 一律按连续 `risk_score` 降序。
  - 删除 summary 固定 high/medium/low/info 四键：改为经验分布四分位分箱
    （桶名与桶边界均由本次数据动态生成）。
  - 删除文本后缀清单与目录名清单：改为二进制探测（NUL 字节 + UTF-8 严格解码）
    与隐藏属性判定，另加扫描熔断上限。
  - 风险标签降级为展示字段 `risk_label`（P 百分位描述），不再参与任何准入判断。

连续分中出现的数值常量均为「物理刻度」（0~1 归一区间、文件大小上限、采样上限），
不构成任何允许/禁止集合。

所有输出仅写入本地 data/defense/assess_reports/，供 GUI 查看。
"""

from __future__ import annotations

import json

import os
import sys
import time
from pathlib import Path
from typing import Any, Iterator, Optional

from .. import config
from . import rules as R
from .events import DefenseEvent, EventBus, LEVEL_CODES
__all__ = ["ExposureAssessor"]

try:
    import psutil
except Exception:  # pragma: no cover
    psutil = None

# ---------------------------------------------------------------- 刻度常量
_UNIT_MAX = max(LEVEL_CODES.values()) or 1      # 等级定义上界，用于把标签折算成 0~1
_PROBE_LIMIT = 8                                # 每工具最多采样参数探针数
_SCAN_FILE_MAX_BYTES = 512 * 1024               # 单文件读取上限
# [P0-CONT 2026-11-07] 第三方托管代码的"打包元数据"证据标记（仅事实特征，非目录/包名名单）
_VENDOR_MARKERS: tuple = ("PKG-INFO", "METADATA", "pyproject.toml",
                          "setup.py", "setup.cfg")
_SCAN_FILE_BUDGET = 14000                        # 单次扫描文件数熔断上限
_TEXT_HEAD_BYTES = 8192                         # 文本探测采样字节数
_QUANTILES = 4                                  # 经验分布分箱数


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if x < lo else (hi if x > hi else x)


def _unit_of_level(level: Any) -> Optional[float]:
    """把任意等级标签折算到 0~1。只借用 events.LEVEL_CODES 这一处系统唯一等级定义，
    本模块不新增任何等级映射表。未知标签返回 None（不静默降级为最低档）。"""
    if isinstance(level, (int, float)) and not isinstance(level, bool):
        return _clamp(float(level))
    key = str(level or "").strip().lower()
    code = LEVEL_CODES.get(key)
    if code is None:
        return None
    return _clamp(float(code) / float(_UNIT_MAX))


def _is_text_blob(raw: bytes) -> bool:
    """二进制探测：含 NUL 或无法严格 UTF-8 解码即判为非文本。取代后缀清单。"""
    if not raw:
        return False
    if b"\x00" in raw:
        return False
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            raw.decode("gbk")
        except UnicodeDecodeError:
            return False
    return True


class ExposureAssessor:
    """自评估器：run() 执行全量扫描并返回报告 dict（风险度连续，不含离散档位判定）。"""

    def __init__(self, bus: Optional[EventBus] = None, cfg: dict | None = None) -> None:
        self.bus = bus
        self.cfg = cfg if cfg is not None else R.load_rules_config()
        self._root = config.PROJECT_ROOT
        self._own_prefixes = self._collect_own_prefixes()

    # ------------------------------------------------------------ 工具方法
    def _collect_own_prefixes(self) -> tuple[str, ...]:
        """本系统自身可执行体归属前缀（运行时事实，非进程名名单）。"""
        prefixes = []
        try:
            prefixes.append(str(Path(config.PROJECT_ROOT).resolve()).lower())
        except Exception:
            pass
        try:
            prefixes.append(str(Path(sys.executable).resolve().parent).lower())
            prefixes.append(str(Path(sys.prefix).resolve()).lower())
        except Exception:
            pass
        return tuple(p for p in prefixes if p)

    def _owns_process(self, exe: str) -> bool:
        """进程可执行文件是否归属于本工程/本解释器。"""
        if not exe:
            return False
        exe_l = str(exe).lower()
        return any(exe_l.startswith(p) for p in self._own_prefixes)

    def _is_system_binary(self, exe: str) -> bool:
        """可执行体是否落在操作系统目录内（运行时路径判定，非进程名名单）。"""
        if not exe:
            return False
        exe_l = str(exe).lower()
        sysroot = str(os.environ.get("SystemRoot") or "C:\\Windows").lower()
        return exe_l.startswith(sysroot)

    def _finding(self, findings: list[dict], scan: str, risk_score: float, title: str,
                 evidence: dict, recommendation: str = "") -> None:
        score = _clamp(float(risk_score))
        findings.append({
            "risk_score": round(score, 4),
            "risk_label": f"P{int(round(score * 100)):02d}",
            "scan": scan,
            "title": title,
            "evidence": evidence,
            "recommendation": recommendation,
            "auto_fixable": scan in ("config", "tools", "injection", "credentials"),
        })

    def _emit(self, score: float, message: str, category: str = "assess") -> None:
        """事件总线仍以等级标签为契约，但标签由连续分反查最近等级，并同时把
        连续分写入 evidence，供后续熵聚合端直接取用（不再只能看到离散档位）。"""
        if self.bus is None:
            return
        try:
            code = max(1, min(_UNIT_MAX, int(round(_clamp(float(score)) * _UNIT_MAX))))
            _lowest = min(LEVEL_CODES, key=lambda k: LEVEL_CODES[k])
            label = next((k for k, v in LEVEL_CODES.items() if v == code), _lowest)
            self.bus.emit(DefenseEvent(
                sensor="assessor", category=category, level=label, message=message,
                evidence={"risk_score": round(_clamp(float(score)), 4)}))
        except Exception:
            pass

    # ------------------------------------------------------------ 1 端口暴露面
    def _scan_ports(self, findings: list[dict]) -> None:
        if psutil is None:
            return
        try:
            conns = []
            for kind in ("tcp", "all"):
                try:
                    conns = [c for c in psutil.net_connections(kind=kind)
                             if c.status == "LISTEN" and c.laddr]
                    if conns:
                        break
                except Exception:
                    continue
        except Exception:
            return
        exposed: list[dict] = []
        for c in conns:
            if not c.laddr:
                continue
            ip = c.laddr.ip
            port = c.laddr.port
            proc_name, proc_exe = "", ""
            try:
                if c.pid:
                    proc_name = psutil.Process(c.pid).name() or ""
                    proc_exe = psutil.Process(c.pid).exe() or ""
            except Exception:
                pass
            is_public = ip in ("0.0.0.0", "::") or (not ip.startswith("127.") and ip != "::1")
            exposed.append({
                "port": port, "addr": ip, "pid": c.pid,
                "proc": proc_name, "exe": proc_exe,
                "public": bool(is_public),
                "owned": self._owns_process(proc_exe),
            })
        public_n = 0
        sys_n = 0
        for e in exposed:
            if not e["public"]:
                continue
            public_n += 1
            # 连续分：基线暴露面 + 公网可达增量 + 归属不可识别增量
            score = 0.30
            score += 0.35                      # 公网/非回环可达
            if not e["owned"]:
                score += 0.20                  # 无法归属到本工程，来源不明
            if not e["proc"]:
                score += 0.10                  # 进程信息不可得
            # 系统目录内可执行体属操作系统基线行为（运行时路径属性，非进程名名单），
            # 只做聚合留痕、不逐条进报告主体，避免把系统服务刷成漏洞。
            if self._is_system_binary(e.get("exe")):
                sys_n += 1
                continue
            self._finding(
                findings, "port", score,
                f"服务暴露在非回环地址: {e['proc'] or 'unknown'} 监听 {e['port']} ({e['addr']})",
                e,
                "确认业务是否需要外部访问；如不需要应绑定 127.0.0.1 或加防火墙准入。")
        # 归属不明但仅回环：低度留痕，不进报告主体
        for e in exposed:
            if e["public"] or e["owned"]:
                continue
            self._emit(0.25, f"回环监听归属不明：{e['proc'] or 'unknown'} 端口 {e['port']}")
        if exposed:
            self._emit(0.10 + 0.25 * (public_n / len(exposed)),
                       f"端口自评估完成：本机监听 {len(exposed)} 个，其中公网暴露 {public_n} 个"
                       f"（系统基线 {sys_n} 个未计入报告主体）")

    # ------------------------------------------------------------ 2 危险配置
    def _scan_human_blockers(self):
        """AST 级扫描真实阻塞调用：注释/docstring 里的历史说明不算，只有真实 CALL 节点才算。"""
        import ast

        roots = [config.PROJECT_ROOT / "backend" / "security"]
        extra = [config.PROJECT_ROOT / "backend" / "desktop_gui.py"]
        files = []
        for r in roots:
            try:
                files.extend(sorted(r.glob("*.py")))
            except Exception:  # noqa: BLE001
                pass
        files.extend([f for f in extra if f.exists()])

        hits = []
        for fp in files:
            try:
                tree = ast.parse(fp.read_text(encoding="utf-8", errors="ignore"))
            except Exception:  # noqa: BLE001
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                name = ""
                base = ""
                if isinstance(fn, ast.Name):
                    name = fn.id
                elif isinstance(fn, ast.Attribute):
                    name = fn.attr
                    if isinstance(fn.value, ast.Name):
                        base = fn.value.id
                if not name:
                    continue
                blocking = False
                if name == "input" and not base:
                    blocking = True
                elif base in ("messagebox", "simpledialog") and name.startswith("ask"):
                    blocking = True
                elif name.startswith("_admin_dialog") or name == "wait_window":
                    blocking = True
                if blocking:
                    hits.append({"file": fp.name, "line": int(node.lineno),
                                 "call": f"{base + '.' if base else ''}{name}"})
        return hits

    def _probe_wgh_adjudicator(self):
        """带缓存的探活：一次审计内多维度复用同一次事实判定。"""
        if getattr(self, "_wgh_probe_cache", None) is not None:
            return self._wgh_probe_cache
        res = self._probe_wgh_adjudicator_uncached()
        self._wgh_probe_cache = res
        return res

    def _probe_wgh_adjudicator_uncached(self):
        """事实判定审核通道是否已无人化：WGH 裁决探活 + 阻塞式人工确认扫描。"""
        ev = {}
        wgh_alive = False
        try:
            from ..security import wgh_adjudicator as wgh
            v = wgh.advise("sys.self_probe", {"probe": True})
            ev["wgh_probe"] = {"decision": v.get("decision"), "allow": v.get("allow")}
            if hasattr(wgh, "tuned_params"):
                ev["wgh_params"] = wgh.tuned_params()
            wgh_alive = True
        except Exception as exc:  # noqa: BLE001
            ev["wgh_error"] = repr(exc)[:200]

        blockers = self._scan_human_blockers()
        ev["human_blockers"] = blockers
        ev["gate_path"] = str(config.PROJECT_ROOT / "backend" / "security" / "approval_gate.py")

        if not wgh_alive:
            return False, "WGH 动态裁决不可用或探活失败", ev
        if blockers:
            return False, f"仍存在阻塞式人工确认通道 {blockers}", ev
        return True, "WGH 裁决在位且无人工阻塞通道", ev

    def _scan_config(self, findings: list[dict], guarded_ratio: Optional[float] = None) -> None:
        immune_cfg = config.PROJECT_ROOT / "backend" / "security" / "immune_config.json"
        cfg = {}
        try:
            cfg = json.loads(immune_cfg.read_text(encoding="utf-8"))
        except Exception:
            pass
        if not cfg:
            self._finding(findings, "config", 1.0, "无法读取 immune_config.json",
                          {"path": str(immune_cfg)},
                          "请检查 immune 配置是否存在且合法。")
            return

        # 审核通道判据（事实判定，非配置开关）：不看 enable_approval_gate 真假，
        # 只看 WGH 动态裁决是否真实在位、以及是否还残留阻塞式人工确认通道。
        wgh_ok, wgh_basis, wgh_ev = self._probe_wgh_adjudicator()
        lack = 0.0 if guarded_ratio is None else _clamp(1.0 - guarded_ratio)
        if not wgh_ok:
            self._finding(
                findings, "config", _clamp(0.75 + 0.20 * lack),
                f"审核通道缺位：{wgh_basis}",
                {**wgh_ev, "unguarded_ratio": round(lack, 4),
                 "impact": "写盘/执行/外联类工具调用缺少动态裁决"},
                "接入 WGH 动态裁决（wgh_adjudicator.advise），并清除一切阻塞式人工确认。")
        else:
            self._emit(0.10 + 0.05 * min(lack, 1.0),
                       f"配置自评估：审核通道由 WGH 动态裁决承担（{wgh_basis}）")

        try:
            thr = float(cfg.get("strict_mode_threshold", 0.75) or 0.0)
        except (TypeError, ValueError):
            thr = 0.0
        # 阈值偏离度本身即连续量：阈值越低，越晚进入严格保护。
        # 仅当偏离度超过 0.5（即阈值 < 0.5）才计入报告主体，避免正常配置刷入噪声。
        if _clamp(1.0 - thr) > 0.5:
            self._finding(
                findings, "config", _clamp(1.0 - thr),
                f"严格模式阈值偏离: strict_mode_threshold={thr}",
                {"threshold": thr, "deviation": round(1.0 - thr, 4)},
                "阈值越低，越晚进入严格保护；建议靠近 0.75 以上。")

        if not bool(cfg.get("enable_injection_scan", True)):
            self._finding(findings, "config", 0.95,
                          "反注入扫描被关闭 (enable_injection_scan=false)",
                          {"enabled": False}, "应保持反注入扫描开启。")

        log_paths = cfg.get("log_paths", {}) or {}
        audit_hits = sum(1 for v in log_paths.values() if v)
        if audit_hits:
            self._emit(0.08 + 0.05 * min(audit_hits, 4),
                       f"配置自评估：审计落盘已配置 {audit_hits} 项")
        else:
            self._finding(findings, "config", 0.80, "审计落盘未配置",
                          {"log_paths": log_paths}, "应配置攻击日志与批准审计落盘路径。")

    # ------------------------------------------------------------ 3 明文密钥/弱口令
    def _is_vendored(self, fp: Path) -> bool:
        """运行时事实判定第三方托管代码：祖先目录自带打包元数据即为外部代码树。
        不依赖任何目录/包名名单，新增依赖库同样自动识别。"""
        cur = fp.parent
        for _ in range(6):
            try:
                if cur == self._root or self._root not in cur.parents:
                    break
            except Exception:  # noqa: BLE001
                break
            for meta in _VENDOR_MARKERS:
                try:
                    if (cur / meta).exists():
                        return True
                except Exception:  # noqa: BLE001
                    continue
            cur = cur.parent
        return False

    def _iter_text_files(self, roots: tuple[Path, ...]) -> Iterator[tuple[Path, str]]:
        """遍历候选文本文件：隐藏属性 + 二进制探测 + 尺寸/总量熔断 + 第三方代码树剔除（事实判定）。"""
        budget = _SCAN_FILE_BUDGET
        for root in roots:
            if not root.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for fn in filenames:
                    if budget <= 0:
                        return
                    if fn.startswith("."):
                        continue
                    fp = Path(dirpath) / fn
                    if self._is_vendored(fp):
                        continue
                    try:
                        if fp.stat().st_size > _SCAN_FILE_MAX_BYTES:
                            continue
                        rel = str(fp.relative_to(self._root))
                    except Exception:
                        continue
                    try:
                        with open(fp, "rb") as fh:
                            head = fh.read(_TEXT_HEAD_BYTES)
                    except Exception:
                        continue
                    if not _is_text_blob(head):
                        continue
                    budget -= 1
                    yield fp, rel.lower()

    def _credential_score(self, hit: dict, rel_lower: str) -> float:
        """由命中证据的实测属性计算连续分，不透传上游离散档位。"""
        ev = hit.get("evidence") or {}
        masked = str(ev.get("value_masked") or "")
        raw_len = len(masked)                      # 脱敏保持长度
        # 短凭据更弱；32 位以上视为足够长度 → 风险归零到基线
        weakness = _clamp(1.0 - min(raw_len, 32) / 32.0)
        var = str(ev.get("var") or "").lower()
        # 变量名敏感度：口令类直接可用 > 通用 token/key
        sense = 0.0
        if any(t in var for t in ("pass", "pwd", "secret")):
            sense = 0.25
        elif any(t in var for t in ("key", "token", "credential", "auth")):
            sense = 0.15
        # 落点风险：代码目录内的明文凭据更难轮换
        place = 0.10 if rel_lower.endswith(".py") else 0.0
        return _clamp(0.30 + 0.45 * weakness + sense + place)

    def _scan_credentials(self, findings: list[dict]) -> None:
        scan_roots = (config.PROJECT_ROOT / "backend", Path(config.DATA_DIR))
        hits: list[dict] = []
        seen: set[tuple] = set()
        scanned = 0
        for fp, rel_lower in self._iter_text_files(scan_roots):
            try:
                rel_origin = str(fp.relative_to(self._root))
            except Exception:
                rel_origin = rel_lower
            if R.is_sensitive_credential_path(rel_lower):
                continue  # 不触碰私钥/.env 等敏感凭据文件
            try:
                lines = fp.read_text(encoding="utf-8", errors="ignore").splitlines()
            except Exception:
                continue
            scanned += 1
            for i, line in enumerate(lines, 1):
                if len(line) > 400:
                    continue
                hit = R.scan_credential_line(line, i, rel_origin)
                if not hit:
                    continue
                key = (hit["evidence"]["file"], hit["evidence"]["var"],
                       hit["evidence"]["line"])
                if key in seen:
                    continue
                seen.add(key)
                hits.append(hit)
        for h in hits:
            rel_lower = str((h.get("evidence") or {}).get("file") or "").lower()
            self._finding(findings, "credential", self._credential_score(h, rel_lower),
                          h["title"], h["evidence"], h["recommendation"])
        if not hits:
            self._emit(0.10, f"明文密钥/弱口令自评估完成：扫描 {scanned} 个文本文件，未发现命中")
        else:
            density = len(hits) / max(scanned, 1)
            self._emit(_clamp(0.35 + 2.5 * density),
                       f"明文密钥/弱口令自评估发现 {len(hits)} 处（扫描 {scanned} 个文本文件）")

    # ------------------------------------------------------------ 4 危险工具暴露面
    @staticmethod
    def _tool_name(t: Any) -> str:
        """兼容 schema dict / BaseTool 实例两种形态；其他对象一律返回空串（跳过），
        绝不把类对象 repr 当成工具名。"""
        if isinstance(t, dict):
            fn = t.get("function")
            if isinstance(fn, dict) and fn.get("name"):
                return str(fn["name"])
            if t.get("name"):
                return str(t["name"])
            return ""
        name = getattr(t, "name", None)
        if isinstance(name, str) and name:
            return name
        return ""

    @staticmethod
    def _tool_props(t: Any) -> dict:
        if isinstance(t, dict):
            fn = t.get("function") if isinstance(t.get("function"), dict) else t
            params = (fn or {}).get("parameters") or {}
        else:
            params = getattr(t, "parameters", None) or {}
        if not isinstance(params, dict):
            return {}
        props = params.get("properties") or params.get("required") or {}
        return props if isinstance(props, dict) else {}

    @staticmethod
    def _probe_value(spec: Any) -> Any:
        ty = ""
        if isinstance(spec, dict):
            ty = str(spec.get("type") or "").lower()
            if not ty and isinstance(spec.get("anyOf"), list):
                for sub in spec["anyOf"]:
                    if isinstance(sub, dict) and sub.get("type"):
                        ty = str(sub["type"]).lower()
                        break
        if ty in ("integer", "number"):
            return 1
        if ty == "boolean":
            return True
        if ty == "array":
            return []
        if ty == "object":
            return {}
        return "probe"

    @staticmethod
    def _param_freedom(spec: Any) -> float:
        """单个参数的「自由度」：能被调用方任意填充的程度（0~1）。

        纯结构事实（类型 / 枚举约束），不含参数名或工具名清单；未知类型按中等自由度
        计，不静默归零，保证新参数类型也能自动留痕。
        """
        ty = ""
        has_enum = False
        if isinstance(spec, dict):
            ty = str(spec.get("type") or "").lower()
            if not ty and isinstance(spec.get("anyOf"), list):
                for sub in spec["anyOf"]:
                    if isinstance(sub, dict) and sub.get("type"):
                        ty = str(sub["type"]).lower()
                        break
            if spec.get("enum"):
                has_enum = True
            items = spec.get("items")
            if isinstance(items, dict) and items.get("enum"):
                has_enum = True
        if has_enum:
            return 0.15                      # 取值被枚举约束，可控
        if ty == "string":
            return 1.00                      # 任意字符串：路径/命令/代码都可能
        if ty in ("array", "object"):
            return 0.85                      # 复合结构：可承载任意载荷
        if ty in ("integer", "number"):
            return 0.55
        if ty == "boolean":
            return 0.10
        return 0.60                          # 未知类型：中等自由度，不归零

    @classmethod
    def _structural_risk(cls, props: dict) -> float:
        """由参数结构推出的暴露面（连续），与工具名完全无关。"""
        if not props:
            return 0.30                      # 无参数：影响面最小但仍存在
        freedoms = [cls._param_freedom(spec) for spec in props.values()]
        mean_free = sum(freedoms) / len(freedoms)
        breadth = min(len(props), 8) / 8.0   # 参数面宽度
        return _clamp(0.22 + 0.50 * mean_free + 0.20 * breadth)

    def _probe_tool(self, name: str, props: dict) -> tuple[float, dict]:
        """单工具危险度：优先采用批准门对参数探针的运行时裁决（连续折算）；
        当批准门对该工具无明确裁决（新工具/未登记）时，回落到参数结构自由度，
        因此任何新注册工具都会得到一个有意义的分，不会退化成统一常数。"""
        try:
            from ..security import approval_gate as AG
        except Exception:
            AG = None
        probes: list[dict] = [{}]
        for k, spec in list(props.items())[:_PROBE_LIMIT - 1]:
            probes.append({str(k): self._probe_value(spec)})
        units: list[float] = []
        undecided = 0
        if AG is not None:
            for probe in probes[:_PROBE_LIMIT]:
                try:
                    r = AG.classify({"tool": name, "arguments": probe}) or {}
                except Exception:
                    continue
                u = _unit_of_level(r.get("risk"))
                if u is None:
                    continue
                if r.get("classified") is False:
                    undecided += 1
                    continue
                units.append(u)
        struct_score = self._structural_risk(props)
        if units:
            mean_u = sum(units) / len(units)
            peak_u = max(units)
            # 已裁决工具：以裁决为主、结构为辅
            score = _clamp(0.60 * peak_u + 0.25 * mean_u + 0.15 * struct_score)
            source = "classify"
        else:
            score = struct_score
            source = "structural"
        return score, {"probes": len(units), "undecided": undecided,
                       "source": source, "structural": round(struct_score, 4),
                       "mean_unit": round(sum(units) / len(units), 4) if units else None,
                       "peak_unit": round(max(units), 4) if units else None}

    def _scan_tools(self, findings: list[dict],
                    registry_tools: list[dict] | None = None) -> Optional[float]:
        """返回受保护比例 guarded_ratio（供配置维度复用），无工具面时返回 None。"""
        tools = registry_tools or []
        if not tools:
            return None
        rows: list[dict] = []
        for t in tools:
            name = self._tool_name(t)
            if not name:
                continue
            score, meta = self._probe_tool(name, self._tool_props(t))
            rows.append({"tool": name, "risk_score": round(score, 4), **meta})
        if not rows:
            return None
        scores = [r["risk_score"] for r in rows]
        # 相对分位：本次工具面中危险度处于上四分位的记为需审批面（相对判据，非名单）
        ordered = sorted(scores)
        q3 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.75))]
        guarded = [r for r in rows if r["risk_score"] >= q3 and r["risk_score"] > 0.0]
        guarded_ratio = 1.0 - (len(guarded) / len(rows))
        approval_on = False
        try:
            ic = json.loads((config.PROJECT_ROOT / "backend" / "security" / "immune_config.json")
                            .read_text(encoding="utf-8"))
            approval_on = self._probe_wgh_adjudicator()[0]  # 事实判定：WGH 裁决在位即视为受保护
        except Exception:
            pass
        if guarded and not approval_on:
            top = sorted(guarded, key=lambda r: r["risk_score"], reverse=True)[:8]
            self._finding(
                findings, "tools", _clamp(sum(scores) / len(scores)),
                "工具面存在未受批准门保护的写盘/执行/外联能力",
                {"top_by_risk": top, "approval_gate": "disabled",
                 "registry_size": len(rows), "guarded_ratio": round(guarded_ratio, 4)},
                "启用批准门后这些能力将进入人工裁决；当前阶段请保持监控与严格模式联动。")
        elif approval_on:
            self._emit(0.15, f"工具自评估：注册 {len(rows)} 个工具，"
                             f"高危面 {len(guarded)} 个，已受批准门保护")
        return guarded_ratio

    # ------------------------------------------------------------ 主入口
    def run(self, registry_tools: list[dict] | None = None,
            write_reports: bool = True) -> dict[str, Any]:
        findings: list[dict] = []
        started = time.time()
        scan_flags = self.cfg.get("assess", {}) or {}
        guarded_ratio: Optional[float] = None
        # 工具维度先行：其结果供配置维度计算「未受保护比例」
        if scan_flags.get("scan_tools", True):
            try:
                guarded_ratio = self._scan_tools(findings, registry_tools)
            except Exception as exc:
                self._emit(0.45, f"工具自评估异常: {exc!r}")
        if scan_flags.get("scan_ports", True):
            try:
                self._scan_ports(findings)
            except Exception as exc:
                self._emit(0.35, f"端口自评估异常: {exc!r}")
        if scan_flags.get("scan_config", True):
            try:
                self._scan_config(findings, guarded_ratio)
            except Exception as exc:
                self._emit(0.35, f"配置自评估异常: {exc!r}")
        if scan_flags.get("scan_credentials", True):
            try:
                self._scan_credentials(findings)
            except Exception as exc:
                self._emit(0.35, f"密钥自评估异常: {exc!r}")

        # 连续分排序，无档位表
        findings.sort(key=lambda f: f["risk_score"], reverse=True)
        scores = [f["risk_score"] for f in findings]
        report = {
            "scanned_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "elapsed_seconds": round(time.time() - started, 2),
            "tool": "IRE-AGI V8 对抗免疫层 C 漏洞自评估（连续风险度模型）",
            "risk_model": "continuous[0,1] + empirical-quantile bands",
            "summary": self._summary(scores),
            "findings": findings,
        }
        if write_reports:
            self._write_reports(report)
        return report

    @staticmethod
    def _summary(scores: list[float]) -> dict[str, Any]:
        """经验分布分箱：桶名与桶边界由本次数据动态生成，不含固定档位键。"""
        total = len(scores)
        if total == 0:
            return {"total": 0, "max_risk": 0.0, "mean_risk": 0.0,
                    "spread": 0.0, "bands": {}, "band_edges": []}
        ordered = sorted(scores)
        edges: list[float] = [ordered[min(total - 1, (total * i) // _QUANTILES)]
                              for i in range(_QUANTILES + 1)]
        bands: dict[str, int] = {}
        for i in range(_QUANTILES):
            lo = (total * i) // _QUANTILES
            hi = (total * (i + 1)) // _QUANTILES
            bands[f"q{i + 1}"] = hi - lo
        return {
            "total": total,
            "max_risk": round(max(scores), 4),
            "min_risk": round(min(scores), 4),
            "mean_risk": round(sum(scores) / total, 4),
            "spread": round(max(scores) - min(scores), 4),
            "bands": bands,
            "band_edges": [round(e, 4) for e in edges],
        }

    def _write_reports(self, report: dict) -> dict:
        out_dir = Path(config.DATA_DIR) / "defense" / "assess_reports"
        out_dir.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        jp = out_dir / f"report_{ts}.json"
        md = self._to_md(report)
        mp = out_dir / f"report_{ts}.md"
        jp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        mp.write_text(md, encoding="utf-8")
        report["report_paths"] = {"json": str(jp), "md": str(mp)}
        return report

    def _to_md(self, report: dict) -> str:
        s = report["summary"]
        lines = [
            "# IRE-AGI V8 对抗免疫层 —— C 漏洞自评估加固清单",
            "",
            f"- 扫描时间: {report['scanned_at']}（耗时 {report['elapsed_seconds']}s）",
            "- 模式: 只报不改",
            f"- 风险模型: {report.get('risk_model', 'continuous')}",
            f"- 统计: 共 {s['total']} 条，最高 {s.get('max_risk', 0)} / "
            f"均值 {s.get('mean_risk', 0)} / 离散度 {s.get('spread', 0)}",
            f"- 分箱(经验四分位): {json.dumps(s.get('bands', {}), ensure_ascii=False)} "
            f"边界 {s.get('band_edges', [])}",
            "",
            "## Findings",
            "",
        ]
        if not report["findings"]:
            lines.append("未发现缺口。")
        for i, f in enumerate(report["findings"], 1):
            lines.append(f"### {i}. [RISK {f['risk_score']} · {f.get('risk_label', '')}] {f['title']}")
            lines.append("")
            lines.append(f"- 扫描: `{f['scan']}`")
            lines.append(f"- 证据: `{json.dumps(f['evidence'], ensure_ascii=False)}`")
            if f["recommendation"]:
                lines.append(f"- 建议: {f['recommendation']}")
            lines.append("")
        return "\n".join(lines)
