"""backend 包。"""

from . import config

# [TRACE-FIX-2026-10-23] 显式 re-export runtime_patch 依赖的扁平导入符号。
# runtime_patch.on_llm / on_registry / on_approval_gate 等回调使用
# `from backend import output_budget / exec_forensics` 的扁平导入方式；
# 此前 __all__ 仅含 config，符号虽可通过子模块独立导入，但依赖 __init__
# 命名空间的回调在部分环境（如沙箱副本）仍会失败并触发静默降级。
# 这里显式导出，保证 `import backend` 后符号契约稳定可用。
from . import output_budget, exec_forensics  # noqa: E402

__all__ = ["config", "output_budget", "exec_forensics"]

# ---------------------------------------------------------------------------
# P0 止血批次（2026-09-23）：外置策略 + 运行时挂载总线
# 这里只注册「惰性后置导入钩子」，不提前导入任何重型模块（llm / cognitive / torch 链路），
# 因此不改变启动耗时与导入顺序。
# [TRACE-FIX-2026-10-23] 挂载失败由「静默回退」升级为「显式告警」：
#   - logger.error 输出（可被日志系统查询）；
#   - 同时追加写入 logs/runtime_patch_boot.jsonl（结构化落盘，GUI/审计可读）。
# 详见 backend/runtime_patch.py 与《IRE-AGI_V8_P0落地报告》。
# ---------------------------------------------------------------------------
_runtime_patch_boot: dict = {"ok": False, "error": "未执行", "ts": ""}
try:
    import datetime as _dt
    import json as _json
    from pathlib import Path as _Path

    from . import runtime_patch as _runtime_patch

    _runtime_patch.install_all()
    _runtime_patch_boot = {
        "ok": True,
        "ts": _dt.datetime.now().isoformat(timespec="seconds"),
    }
except Exception as _exc:  # noqa: BLE001
    import datetime as _dt2
    import json as _json2
    import logging as _logging
    from pathlib import Path as _Path2

    _logging.getLogger("ire_agi.runtime.patch").error(
        "P0 运行时挂载总线安装失败（升级为显式告警，行为回退改造前）：%s", _exc)
    _runtime_patch_boot = {
        "ok": False,
        "error": repr(_exc)[:500],
        "ts": _dt2.datetime.now().isoformat(timespec="seconds"),
    }
finally:
    # 告警/成功状态统一落盘 logs/runtime_patch_boot.jsonl（可查询，不静默）
    try:
        import json as _json3
        from pathlib import Path as _Path3

        _log_dir = _Path3(__file__).resolve().parent.parent / "logs"
        try:
            _log_dir.mkdir(parents=True, exist_ok=True)
        except Exception:  # noqa: BLE001
            pass
        _boot_path = _log_dir / "runtime_patch_boot.jsonl"
        with open(_boot_path, "a", encoding="utf-8") as _fh:
            _fh.write(_json3.dumps(_runtime_patch_boot, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 —— 告警落盘失败不应再次阻断导入
        pass
