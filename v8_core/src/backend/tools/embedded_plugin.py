"""嵌入式智能体插件工具（Embedded Agent Plugin）——V8 主系统连线层。

将桌面独立插件 IRE-AGI_Embedded_Plugin 的源码探索 / 日志分析能力包装为
标准 BaseTool 注册进 V8 ToolRegistry，使 CognitiveCore 的 chat() 直通链与
主 LLM 强制工具协议都能像调用内置工具一样调用 code.search / log.diagnose。

设计要点：
- 懒加载：V8 启动时不 import 外部插件（插件目录可移动/卸载，不阻塞主系统）；
  首次 run() 时把插件 src 注入 sys.path 并按 plugin_config.json 实例化。
- 不越权：所有能力均由插件自身的 CodeExplorer / LogAnalyzer 执行，越权防护
  沿用插件配置（code_root / log_sources 限定）。
- 路由规则：无显式 tool 时按自然语言指令调用插件 route()；route 未命中返回
  matched=False，交由主对话继续处理，避免误吞普通聊天。
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

from .registry import BaseTool
__all__ = ["EmbeddedPluginTool"]

logger = logging.getLogger("ire_agi.tools.embedded_plugin")

DEFAULT_PLUGIN_DIR = r"<DESKTOP>\IRE-AGI_Embedded_Plugin"

# 汇总器优先展示的顶层字段（按优先级顺序）
_SUMMARY_KEYS = ("findings", "diagnosis", "summary", "conclusion", "result")
_MATCH_LIST_KEYS = ("matches", "records", "logs", "top_messages")

# 中文意图 -> 常见符号名（供 find_symbol 优先命中）
_CN_SYMBOL_MAP = [
    ("登录", "login"), ("登出", "logout"), ("退出", "logout"),
    ("用户", "user"), ("支付", "pay"), ("下单", "order"), ("订单", "order"),
    ("注册", "register"), ("认证", "auth"), ("鉴权", "auth"),
    ("请求", "request"), ("响应", "response"), ("处理", "handle"),
]
# 英文符号优先 token（用于识别指令里的函数名候选）
_SYM_HINT_RE = re.compile(
    r"((?:handle|process|do|get|set|find|create|delete|update|run|init|main)_?[A-Za-z0-9_]*|"
    r"login|logout|register|auth|pay|user|order|request|response|handler)", re.IGNORECASE,
)


def _pick_symbol_name(task: str) -> str | None:
    """从自然语言指令中尽量抽一个可查的符号名；抽不到返回 None。"""
    if not task:
        return None
    # 1) 引号包裹的标识符最可信
    for m in re.finditer(r"[\"''']([A-Za-z_][A-Za-z0-9_]*)[\"''']", task):
        return m.group(1)
    # 2) 中文意图映射
    low = task.lower()
    for cn, en in _CN_SYMBOL_MAP:
        if cn in task:
            return en
    # 3) 英文符号候选（排除文件名/扩展名常见词）
    for m in re.finditer(r"\b[A-Za-z_][A-Za-z0-9_]*\b", task):
        tok = m.group(0)
        if tok.lower() in ("app", "py", "the", "in", "of", "code", "log", "file"):
            continue
        if _SYM_HINT_RE.search(tok):
            return tok
    return None


def _compact_text(value: Any, cap: int = 1600) -> str:
    """把插件 handler 返回的任意结构压成可读短文本（供 summary 使用）。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()[:cap]
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, list):
        parts = []
        for item in value:
            t = _compact_text(item, cap)
            if t:
                parts.append(t)
        if not parts:
            return ""
        joiner = "\n" if any("\n" in p for p in parts) else "；"
        text = joiner.join(parts)
        return text[:cap]
    if isinstance(value, dict):
        # 优先字段
        for key in _SUMMARY_KEYS:
            if key in value:
                sub = _compact_text(value[key], cap)
                if sub:
                    return sub[:cap]
        for key in _MATCH_LIST_KEYS:
            if key in value and isinstance(value[key], list):
                items = value[key]
                out = []
                for item in items[:8]:
                    if isinstance(item, dict):
                        # 符号/记录类条目：拼 symbol 名与文件位置/消息正文
                        sym = item.get("symbol") or {}
                        seg = []
                        nm = sym.get("qualname") or sym.get("name")
                        fp = sym.get("file") or item.get("file") or item.get("source")
                        if nm:
                            seg.append(str(nm))
                        if fp:
                            seg.append(f"@{fp}")
                        msg = item.get("message") or item.get("snippet")
                        if msg:
                            if isinstance(msg, str):
                                msg = msg.strip().splitlines()
                                if len(msg) > 12:
                                    msg = msg[:12] + ["..."]
                                msg = "\n    ".join(msg)
                            seg.append(str(msg))
                        if seg:
                            out.append(" | ".join(seg))
                    elif isinstance(item, str):
                        out.append(item)
                if out:
                    return "\n".join(out)[:cap]
        # 顶层小字典直接拍平
        flat = []
        for k, v in list(value.items())[:6]:
            t = _compact_text(v, 400)
            if t:
                flat.append(f"{k}: {t}")
        return "\n".join(flat)[:cap]
    return str(value)[:cap]


class EmbeddedPluginTool(BaseTool):
    """把独立嵌入式插件的能力暴露为 V8 BaseTool。"""

    name = "embedded_plugin"
    description = (
        "嵌入式智能体插件（Embedded Agent Plugin，完整版 read+write+exec）：在受控沙箱内"
        "读取、修改目标应用源码并执行受限命令。只读工具 code.search/code.find_symbol/"
        "code.read_snippet/code.list_files/log.read/log.diagnose/code.backup_list；"
        "写入工具 code.edit（语义修改，自动备份+验证+失败回滚）/code.revert/write.file；"
        "执行工具 exec.run（cwd 锁沙箱、超时、危险命令拦截）。"
        "app 参数可切换沙箱示例（demo=内置只读示例 / v7=V7 sandbox_env 沙箱）。"
        "当用户要求读取/分析/诊断/修改/执行目标应用的代码或日志时使用。"
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "task": {
                "type": "string",
                "description": "自然语言指令，如：找出 app.py 中处理用户登录的函数；读取应用最新日志并诊断错误。",
            },
            "tool": {
                "type": "string",
                "description": "可选，显式插件工具名（code.search / code.find_symbol / "
                               "code.read_snippet / code.list_files / log.read / log.diagnose）；"
                               "缺省时按 task 关键词自动路由。",
            },
        },
        "required": ["task"],
    }

    def __init__(self, plugin_dir: str | os.PathLike[str] | None = None) -> None:
        self.plugin_dir = Path(
            plugin_dir
            or os.environ.get("IRE_AGI_EMBEDDED_PLUGIN_DIR")
            or DEFAULT_PLUGIN_DIR
        ).resolve()
        self._manager: Any = None
        self._plugin_load_error: str | None = None

    # ------------------------------------------------------------------
    # 插件懒加载
    # ------------------------------------------------------------------
    def _load_plugin(self) -> Any:
        if self._manager is not None:
            return self._manager
        if not self.plugin_dir.is_dir():
            raise FileNotFoundError(
                f"嵌入式插件目录不存在: {self.plugin_dir}"
            )
        src_dir = self.plugin_dir / "src"
        init_file = src_dir / "__init__.py"
        if not init_file.is_file():
            raise FileNotFoundError(f"嵌入式插件缺少 src/__init__.py: {src_dir}")
        try:
            # 以独立包名加载插件 src（内部使用相对导入），避免与主项目顶层包名冲突
            pkg_name = "ireagi_embedded_plugin"
            if pkg_name in sys.modules:
                plugin_mod = importlib.import_module(f"{pkg_name}.plugin_manager")
            else:
                spec = importlib.util.spec_from_file_location(
                    pkg_name, str(init_file),
                    submodule_search_locations=[str(src_dir)],
                )
                if spec is None or spec.loader is None:
                    raise RuntimeError("嵌入式插件包 spec 创建失败")
                pkg = importlib.util.module_from_spec(spec)
                sys.modules[pkg_name] = pkg
                spec.loader.exec_module(pkg)
                plugin_mod = importlib.import_module(f"{pkg_name}.plugin_manager")
            cfg = self.plugin_dir / "plugin_config.json"
            if cfg.is_file():
                import json as _json
                with open(cfg, encoding="utf-8") as _f:
                    raw_cfg = _json.load(_f)
                # 将配置内相对路径基于配置文件所在目录转绝对，避免依赖进程 cwd
                base = cfg.parent
                for key in ("code_root", "log_file"):
                    val = raw_cfg.get(key)
                    if isinstance(val, str) and val:
                        p = Path(val)
                        raw_cfg[key] = str(base / p if not p.is_absolute() else p)
                sources = raw_cfg.get("log_sources")
                if isinstance(sources, list):
                    abs_sources = []
                    for s in sources:
                        p = Path(str(s))
                        abs_sources.append(str(base / p if not p.is_absolute() else p))
                    raw_cfg["log_sources"] = abs_sources
                self._manager = plugin_mod.PluginManager(raw_cfg)
            else:
                self._manager = plugin_mod.PluginManager.load_default()
        except Exception as exc:  # noqa: BLE001
            self._plugin_load_error = f"{type(exc).__name__}: {exc}"
            raise RuntimeError(self._plugin_load_error) from exc
        logger.info("嵌入式插件已加载: dir=%s", self.plugin_dir)
        return self._manager

    # ------------------------------------------------------------------
    # BaseTool 语义
    # ------------------------------------------------------------------
    def run(self, task: str | None = None,
            tool: str | None = None, **kwargs: Any) -> dict[str, Any]:
        """执行插件调用。

        返回统一结构：
        {
          "matched": bool,      # 指令是否命中插件能力（False 表示放行给主对话）
          "tool": str,          # 实际执行的插件工具名
          "ok": bool,
          "summary": str,       # 可读结果文本（供直通链直接转述）
          "detail": dict|None,  # 插件完整返回（供上层深度使用）
          "error": str|None,
        }
        """
        task = (task or "").strip()
        if not task and not tool:
            return {"matched": False, "ok": False,
                    "summary": "", "detail": None,
                    "error": "缺少 task 指令或 tool 名称"}
        try:
            pm = self._load_plugin()
        except Exception as exc:  # noqa: BLE001
            return {"matched": False, "ok": False,
                    "summary": "", "detail": None,
                    "error": f"嵌入式插件不可用: {exc}"}

        # 显式指定 app（沙箱示例）时切换目标应用（demo=只读 / v7=读写执行全开）
        app_name = kwargs.pop("app", None)
        if app_name:
            try:
                pm.select_app(str(app_name))
            except Exception as exc:  # noqa: BLE001
                return {"matched": False, "ok": False,
                        "summary": "", "detail": None,
                        "error": f"嵌入式插件切换 app 失败: {exc}"}

        # 显式工具名：直接调用（不经意图路由）
        if tool:
            try:
                out = pm.call_tool(tool, **kwargs)
            except Exception as exc:  # noqa: BLE001
                return {"matched": True, "ok": False,
                        "tool": tool, "summary": f"[嵌入式插件] 调用失败: {exc}",
                        "detail": None, "error": str(exc)}
            return self._pack(out, label=tool)

        # 自然语言路由
        try:
            name = pm.route(task)
        except Exception as exc:  # noqa: BLE001
            return {"matched": False, "ok": False,
                    "summary": "", "detail": None,
                    "error": f"嵌入式插件路由异常: {exc}"}
        if not name:
            # 未命中插件能力（普通对话 / 其它领域请求），放行给主对话
            return {"matched": False, "ok": True,
                    "tool": "", "summary": "",
                    "detail": None, "error": None}
        # code.search 意图增强：尝试抽符号名走 find_symbol，命中优先（更精准）
        if name == "code.search":
            sym = _pick_symbol_name(task)
            if sym:
                try:
                    fs = pm.call_tool("code.find_symbol", name=sym)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("find_symbol 尝试失败: %s", exc)
                    fs = None
                if fs and fs.get("ok") and (fs.get("result") or {}).get("total"):
                    return self._pack(fs, label="code.find_symbol")
        out = pm.run_via_base_tool(task)
        return self._pack(out, label=name)

    def _pack(self, out: dict[str, Any], label: str) -> dict[str, Any]:
        tool = out.get("tool") or label
        if not out.get("ok"):
            return {"matched": True, "ok": False, "tool": tool,
                    "summary": f"[嵌入式插件·{tool}] {out.get('error') or '执行失败'}",
                    "detail": out, "error": out.get("error")}
        detail = out.get("result")
        text = _compact_text(detail)
        if not text:
            text = f"[嵌入式插件·{tool}] 执行完成（无输出内容）"
        return {"matched": True, "ok": True, "tool": tool,
                "summary": f"[嵌入式插件·{tool}]\n{text}", "detail": detail,
                "error": None}
