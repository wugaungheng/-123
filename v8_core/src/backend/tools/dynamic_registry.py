"""动态能力注册表（DYNAMIC-IFACE 2026-10-11 阶段一）。

把 V8 的能力接口从「静态写死」升级为「动态注册 / 动态发现 / 通用协议」：

- 能力元数据模型：name / version / group / description / parameters(schema) /
  risk_level / readonly / timeout / enabled / owner / registered_at / updated_at；
- register / unregister / update / get / list(filter)；
- 持久化：data/capability_registry.json（启动加载 + 变更落盘；代码内置 51 工具
  为「内置基线」，插件/运行时注册为「外部增量」，两者启动时合并）；
- 事件总线：register/unregister/update 变更事件（供 /api/capabilities/events SSE
  与审计消费）。

安全口径：
- 内置基线（owner=builtin）不可 unregister（防止误伤 51 工具基线）；
- 外部增量（插件/运行时注册）可注册/注销/更新，与内置基线不重名；
- 本层只维护「能力元数据」，不承载执行；执行仍走 ToolRegistry.call + preflight
  （免疫闸 / risk_guard 不绕过）。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from .registry import _DEFAULT_TIMEOUT_TOOLS
__all__ = ["now_str", "get_refresh_bus", "DynamicCapabilityRegistry"]

logger = logging.getLogger("ire_agi.tools.dynamic_registry")

VALID_GROUPS = {"tools", "subagents", "skills", "system", "plugin"}
VALID_RISK_LEVELS = {"low", "medium", "high"}

# [P1-DYNSYNC 2026-10-24] 统一四类能力类型：file / skill / agent / script
# （tool/plugin/subagent 兼容旧 group 语义，归入对应类别）
CAPABILITY_TYPES = {"file", "skill", "agent", "script",
                    "tool", "plugin", "subagent"}
_GROUP_TO_TYPE = {"tools": "tool", "subagents": "agent",
                  "skills": "skill", "system": "tool", "plugin": "plugin"}

# 内置只读/本地低危准入集合（与 risk_guard.classify_risk 内 low_tools 同口径，
# 仅用于能力元数据的展示与空参兜底；带参执行判定仍由 risk_guard 完整红线链负责）。
_BUILTIN_LOW_TOOLS = {
    "calculator", "system_info", "gpu_dynamic", "verify_artifact",
    "search_files", "list_tools", "memory_search", "memory_search_v2",
    "skill_list", "registry_info", "get_status", "log_read", "log_diagnose",
    "env_probe", "vision_understand", "audio_transcribe", "document_read",
    "pdf_render", "image_generation", "image_edit", "gif_generation",
    "ocr", "date_calculator", "data_analysis", "consciousness_entropy",
    "knowledge_self_repair", "mcp_list", "wuguangheng_theory",
}

# 有持久副作用的工具集合（readonly 推断用；与 risk_guard 静态集合同口径）
_WRITE_EXEC_TOOLS = {
    "code_exec", "shell", "wsl_executor", "bash", "cmd", "python",
    "powershell", "python_executor", "shell_executor", "open_codex",
    "file_write", "file_edit", "write_file", "config_write",
    "file_delete", "delete", "remove_file",
    "network_request", "web_fetch", "web_search", "open_url", "download",
    "automation", "gui_automation", "desktop_control", "computer_use",
    "voice_input", "watchdog", "mcp_call", "sandbox_simulation",
    "embedded_plugin", "subagent", "browser_use",
}


def now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


# [P1-DYNSYNC 2026-10-24] 能力刷新事件总线单例（GUI 前端监听入口）。
# 注册/注销/更新时 publish "capability.refresh"，desktop_gui 侧订阅同一实例热刷新。
_GLOBAL_BUS: Any = None


def get_refresh_bus() -> Any:
    """返回能力刷新事件总线单例（发布与订阅共享；无则惰性创建）。

    [P2-DYNSYNC 2026-10-24] 统一接入全局 domain_bus（DomainBus 为 EventBus
    子类，subscribe/unsubscribe/publish 签名兼容，Mixin 无需改动）；
    事件按 topic 持久化由总线统一完成。
    """
    global _GLOBAL_BUS
    if _GLOBAL_BUS is None:
        from ..core.domain_bus import get_domain_bus
        _GLOBAL_BUS = get_domain_bus()
    return _GLOBAL_BUS


def _infer_builtin_risk_level(name: str) -> str:
    """内置基线风险级推断（仅用于元数据展示与空参兜底）。

    带真实参数的执行判定仍由 risk_guard.classify_risk 完整红线链负责；
    本函数只提供「空参/缺参」兜底口径：
    - 只读/本地/检索类 → low；
    - 控制/网络/执行/写删类 → medium（保守，保留批准门约束）。
    """
    try:
        from ..security import risk_guard as rg
        low = (getattr(rg, "_FILE_READ_TOOLS", set())
               | getattr(rg, "_READONLY_NET_TOOLS", set())
               | getattr(rg, "_BROWSER_TOOLS", set())
               | getattr(rg, "_LOW_LOCAL_TOOLS", set())
               | _BUILTIN_LOW_TOOLS)
        if name in low:
            return "low"
    except Exception:  # noqa: BLE001
        if name in _BUILTIN_LOW_TOOLS:
            return "low"
    return "medium"


def _infer_builtin_readonly(name: str) -> bool:
    """只读推断：无持久副作用的低危工具视为只读（展示用）。"""
    return name not in _WRITE_EXEC_TOOLS


def _norm_meta(meta: dict[str, Any]) -> dict[str, Any]:
    """元数据规范化：准入集合校验 + 默认字段补齐（不修改传入对象）。"""
    out = dict(meta or {})
    if out.get("group") not in VALID_GROUPS:
        out["group"] = "plugin"
    if out.get("risk_level") not in VALID_RISK_LEVELS:
        out["risk_level"] = "medium"
    out.setdefault("version", "1.0")
    out.setdefault("description", "")
    out.setdefault("parameters", {})
    out.setdefault("readonly", False)
    try:
        out["timeout"] = float(out.get("timeout") or 30.0)
    except (TypeError, ValueError):
        out["timeout"] = 30.0
    out.setdefault("enabled", True)
    out.setdefault("owner", "runtime")
    # [P1-DYNSYNC 2026-10-24] capability_type：显式指定优先，其次按 group 推断；
    # P0 既有 externals 条目（无 capability_type）按 group 兜底，不破坏存量。
    ctype = out.get("capability_type")
    if ctype not in CAPABILITY_TYPES:
        ctype = _GROUP_TO_TYPE.get(out.get("group"), "plugin")
    out["capability_type"] = ctype
    out.setdefault("registered_at", now_str())
    out.setdefault("updated_at", now_str())
    return out


class DynamicCapabilityRegistry:
    """动态能力注册表：内置基线 + 外部增量合并视图，事件总线，持久化。"""

    def __init__(self, persist_path: str | Path | None = None,
                 project_root: str | Path | None = None,
                 event_capacity: int = 500) -> None:
        self._baseline: dict[str, dict[str, Any]] = {}
        self._externals: dict[str, dict[str, Any]] = {}
        self._tool_registry: Any = None
        if persist_path is None and project_root is not None:
            persist_path = Path(project_root) / "data" / "capability_registry.json"
        self._persist_path = Path(persist_path) if persist_path else None
        self._event_capacity = max(10, int(event_capacity))
        self._events: deque[dict[str, Any]] = deque(maxlen=self._event_capacity)
        self._seq: int = 0
        self._updated_at: str = ""
        self._lock = threading.RLock()
        # [P1-DYNSYNC 2026-10-24] 构造即自动加载既有持久化增量（load 幂等）。
        # 防御：防止调用方未先 load 就直接 register+save 覆盖磁盘上既有条目。
        if self._persist_path is not None:
            try:
                self.load()
            except Exception as exc:  # noqa: BLE001
                logger.warning("能力注册表自动加载失败（fail-safe）: %s", exc)

    # ------------------------------------------------------------------ 基线
    def seed_baseline(self, registry: Any) -> None:
        """从代码注册表生成内置基线元数据（51 工具；不落盘，仅存内存视图）。

        同时保存 ToolRegistry 引用，供 load_plugins 将插件工具注册进同一执行链。
        """
        self._tool_registry = registry
        now = now_str()
        tools = getattr(registry, "_tools", {})
        for name in list(tools.keys()):
            tool = tools[name]
            # [DYNAMIC-IFACE 2026-10-11] 外部增量（插件/运行时注册）保留在
            # _externals，不并入内置基线——否则插件能力会变成「内置不可注销」，
            # 破坏「外部增量可热注销」语义（阶段一验收 3）。
            if name in self._externals:
                continue
            meta = dict(getattr(registry, "_metadata", {}).get(name) or {})
            base = {
                "name": name,
                "version": "1.0",
                "group": "tools",
                "description": getattr(tool, "description", ""),
                "parameters": getattr(tool, "parameters", {}),
                "risk_level": _infer_builtin_risk_level(name),
                "readonly": _infer_builtin_readonly(name),
                "timeout": 120.0 if name in _DEFAULT_TIMEOUT_TOOLS else 30.0,
                "enabled": True,
                "owner": "builtin",
                "registered_at": now,
                "updated_at": now,
            }
            # registry 已挂载的元数据优先（不覆盖 None 值）
            for k, v in meta.items():
                if v is not None and k in base:
                    base[k] = v
            self._baseline[name] = base
        self._updated_at = now

    def load_plugins(self, project_root: str | Path | None = None) -> list[dict[str, Any]]:
        """加载能力插件（扫描 + importlib；准入集合 + 开关 + fail-safe）。

        返回 [{module, ok, error?, capabilities_added?}]；无插件目录/开关关闭返回 []。
        插件工具注册进 seed_baseline 时注入的 ToolRegistry，与内置 51 工具走
        同一条执行链（registry.call → preflight，免疫闸 / risk_guard 不绕过）。
        project_root 用于插件目录相对路径解析（缺省按模块默认）。
        """
        try:
            from .plugin_loader import load_plugins as _load
            if project_root is not None:
                try:
                    from .. import config
                    # 兼容相对插件目录配置：以 project_root 为基准解析
                    _p = str(getattr(config, "DYNAMIC_PLUGIN_DIR", "") or "")
                    if _p and not Path(_p).is_absolute():
                        import backend.tools.plugin_loader as _pl
                        _pl.__dict__["_plugin_dir_override"] =\
                            str(Path(project_root) / _p)
                except Exception:  # noqa: BLE001
                    pass
            return _load(self._tool_registry, self)
        except Exception as exc:  # noqa: BLE001 —— fail-safe：插件面异常不阻断启动
            logger.warning("能力插件加载入口异常（fail-safe）: %s", exc)
            return []

    # ------------------------------------------------------------ 持久化
    def load(self) -> None:
        """从持久化文件加载外部增量。文件不存在时自动生成初始文件。"""
        if self._persist_path is None:
            return
        try:
            if self._persist_path.exists():
                data = json.loads(self._persist_path.read_text(encoding="utf-8"))
                ex = data.get("externals") or {}
                self._externals = {str(k): _norm_meta(v) for k, v in ex.items()}
                if data.get("generated_at"):
                    self._updated_at = str(data["generated_at"])
        except Exception as exc:  # noqa: BLE001 —— 损坏文件按空增量处理，不阻断启动
            logger.warning("能力注册表持久化文件读取失败（按空增量处理）: %s", exc)
            self._externals = {}
        try:
            self.save()
        except Exception as exc:  # noqa: BLE001
            logger.warning("能力注册表初始落盘失败: %s", exc)

    def save(self) -> None:
        """外部增量落盘；内置基线以只读快照段写入（供审计/展示）。"""
        if self._persist_path is None:
            return
        with self._lock:
            self._persist_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "generated_at": self._updated_at or now_str(),
                "baseline_count": len(self._baseline),
                "baseline": {k: dict(v) for k, v in self._baseline.items()},
                "externals": {k: dict(v) for k, v in self._externals.items()},
            }
            self._persist_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8")

    # ------------------------------------------------------------ 动态管理
    def register(self, name: str, meta: dict[str, Any] | None = None,
                 owner: str = "runtime") -> tuple[bool, str]:
        """注册外部能力。与内置基线重名时拒绝；携带 evidence 时强制校验。"""
        name = str(name or "").strip()
        if not name:
            return False, "能力名不能为空"
        # [P2-DYNSYNC 2026-10-24] 统一证据 schema：登记入口复用 validate_evidence，
        # 证据不合格不得登记（不影响无证据的普通运行时注册）。
        if meta is not None and meta.get("evidence") is not None:
            from .evidence_schema import validate_evidence
            _ok_ev, _reason_ev = validate_evidence(meta["evidence"], mode="generic")
            if not _ok_ev:
                return False, "evidence_rejected:" + _reason_ev
        with self._lock:
            if name in self._baseline:
                return False, "与内置基线重名，不允许覆盖内置能力"
            m = _norm_meta(meta)
            m.update({"name": name, "owner": owner or "runtime",
                      "registered_at": now_str(), "updated_at": now_str()})
            existed = name in self._externals
            self._externals[name] = m
            self._emit("update" if existed else "register", name, m)
            self.save()
            return True, "updated" if existed else "registered"

    def unregister(self, name: str) -> tuple[bool, str]:
        """注销外部能力。内置基线不可注销（防误伤 51 工具基线）。"""
        name = str(name or "").strip()
        with self._lock:
            if name in self._baseline:
                return False, "内置基线能力不可注销（防止误伤内置工具基线）"
            if name not in self._externals:
                return False, "能力不存在"
            del self._externals[name]
            self._emit("unregister", name)
            self.save()
            return True, "unregistered"

    def update(self, name: str, patch: dict[str, Any]) -> tuple[bool, str]:
        """更新能力元数据（局部合并）。内置基线仅更新内存视图，不落 externals。"""
        name = str(name or "").strip()
        if not name:
            return False, "能力名不能为空"
        with self._lock:
            if name in self._baseline:
                merged = dict(self._baseline[name])
                merged.update(patch or {})
                merged["name"] = name
                merged["updated_at"] = now_str()
                self._baseline[name] = _norm_meta(merged)
                self._emit("update", name, self._baseline[name])
                return True, "updated(builtin)"
            if name not in self._externals:
                return False, "能力不存在"
            m = dict(self._externals[name])
            m.update(patch or {})
            m["updated_at"] = now_str()
            self._externals[name] = _norm_meta(m)
            self._emit("update", name, self._externals[name])
            self.save()
            return True, "updated"

    def get(self, name: str) -> dict[str, Any] | None:
        """取能力详情（外部增量优先于内置基线）。"""
        with self._lock:
            m = self._externals.get(name)
            if m is None:
                m = self._baseline.get(name)
            return dict(m) if m else None

    def list(self, flt: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """列出全部能力（合并视图）。支持 group / keyword / enabled 过滤。"""
        flt = flt or {}
        group = flt.get("group")
        keyword = (flt.get("keyword") or "").strip().lower()
        enabled = flt.get("enabled")
        with self._lock:
            merged: dict[str, dict[str, Any]] = {}
            merged.update(self._baseline)
            merged.update(self._externals)  # 外部增量覆盖同名校验（注册时已防重名）
            out = []
            for name in sorted(merged.keys()):
                m = merged[name]
                if group and str(m.get("group")) != group:
                    continue
                if enabled is not None and bool(m.get("enabled")) != enabled:
                    continue
                if keyword:
                    hay = " ".join(str(x) for x in (
                        m.get("name"), m.get("group"), m.get("description"),
                        m.get("owner"))).lower()
                    if keyword not in hay:
                        continue
                out.append(dict(m))
            return out




    def updated_at(self) -> str:
        return self._updated_at or now_str()

    def snapshot(self) -> dict[str, Any]:
        """返回注册表当前可比较快照（SSE 轮询用，内容与 list() 一致）。"""
        return {
            "version": 1,
            "updated_at": self.updated_at(),
            "count": len(self._baseline) + len(self._externals),
            "items": [dict(c) for c in self.list()],
        }

    # ------------------------------------------------------------ 事件总线
    def _emit(self, etype: str, name: str, meta: dict[str, Any] | None = None) -> None:
        self._seq += 1
        ctype = (meta or {}).get("capability_type", "tool")
        ev = {"seq": self._seq, "type": etype, "name": name,
              "capability_type": ctype, "at": now_str(), "meta": meta}
        self._events.append(ev)
        self._updated_at = now_str()
        # [P2-DYNSYNC 2026-10-24] 统一走全局 domain_bus：capability.refresh 供
        # GUI 刷新（签名不变），capability.<etype> 供能力域事件审计；持久化由
        # 总线按 topic 落盘 data/events/<topic>.jsonl，替代原 _log_refresh_event
        # 分散直发（fail-safe：总线异常不阻断注册流程）。
        try:
            get_refresh_bus().publish("capability.refresh", ev)
        except Exception as exc:  # noqa: BLE001
            logger.warning("能力刷新事件发布失败（fail-safe）: %s", exc)
        try:
            get_refresh_bus().publish("capability." + str(etype), ev)
        except Exception as exc:  # noqa: BLE001
            logger.warning("能力变更事件发布失败（fail-safe）: %s", exc)

    def _log_refresh_event(self, ev: dict[str, Any]) -> None:
        """能力刷新事件落盘 data/events/capability_refresh.jsonl（GUI 刷新审计）。"""
        if self._persist_path is None:
            return
        ev_dir = self._persist_path.parent / "events"
        ev_dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps(ev, ensure_ascii=False)
        with (ev_dir / "capability_refresh.jsonl").open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    # [P1-DYNSYNC 2026-10-24] 四类能力统一查询 / 分类注销
    def list_by_type(self, ctype: str,
                     enabled: bool | None = None) -> list[dict[str, Any]]:
        """按能力类型（file/skill/agent/script/tool/plugin/subagent）列出。"""
        ctype = str(ctype or "").strip()
        return [m for m in self.list()
                if m.get("capability_type") == ctype
                and (enabled is None or bool(m.get("enabled")) == enabled)]

    def unregister_by_type(self, ctype: str) -> tuple[int, str]:
        """按能力类型批量注销外部能力（内置基线及 p1_protected 保护条目不受影响）。

        返回 (注销数量, 消息)。用于热卸载：skill/agent/script 分类卸载。
        受保护条目（meta.p1_protected=true，如跨阶段保留的正式登记）会被跳过。
        """
        ctype = str(ctype or "").strip()
        with self._lock:
            victims = [n for n, m in self._externals.items()
                       if m.get("capability_type") == ctype
                       and not bool(m.get("p1_protected"))]
            for n in victims:
                del self._externals[n]
                self._emit("unregister", n, {"capability_type": ctype})
            if victims:
                self.save()
            return len(victims), f"unregistered {len(victims)} {ctype}"

    def query_capability(self, name: str,
                         ctype: str | None = None) -> dict[str, Any] | None:
        """按名称查能力（可选按类型限定）；未命中返回 None。"""
        m = self.get(name)
        if m is None:
            return None
        if ctype and m.get("capability_type") != str(ctype).strip():
            return None
        return m


