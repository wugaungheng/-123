"""插件 CLI（手动先验通道，只读）。

用法（在工程根目录执行）：
    python -m backend.plugins.cli --list              # 看总线/插件状态
    python -m backend.plugins.cli --probe             # 对 sc_trace.jsonl 离线复算体检
    python -m backend.plugins.cli --probe --tail 500  # 只看最近 500 条留痕
    python -m backend.plugins.cli --enable --once     # 先验使能并空跑一次 hook（不发模型）

说明：
  · `--enable` 只在**本次进程**内通过环境变量 IRE_AGI_PLUGINS 先验使能，
    不修改 config 默认值、不写任何文件（除 --once 时插件自身的旁路日志）；
  · 全程只读存量数据，不启动训练、不触碰模型。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
__all__ = ["cmd_list", "cmd_probe", "cmd_once", "main"]


def _root() -> str:
    return os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))


def _read_trace(tail: int = 0):
    from backend import config as cfg
    rel = str(getattr(cfg, "SC_TRACE_LOG", "memory/evolution/sc_trace.jsonl"))
    path = rel if os.path.isabs(rel) else os.path.join(_root(), rel)
    if not os.path.exists(path):
        return [], path
    recs = []
    with open(path, "r", encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                recs.append(json.loads(line))
            except Exception:  # noqa: BLE001
                continue
    if tail and tail > 0:
        recs = recs[-tail:]
    return recs, path


def cmd_list() -> int:
    from backend.plugins.registry import PluginBus
    bus = PluginBus.from_config()
    out = {"config": {"PLUGIN_ENABLED": bool(getattr(
        __import__("backend.config", fromlist=["x"]), "PLUGIN_ENABLED", False)),
        "CLI_PRIOR_ENV": os.environ.get("IRE_AGI_PLUGINS", "")},
        "bus": bus.describe()}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_probe(tail: int) -> int:
    from backend.plugins.sc_info_equation import offline_probe
    recs, path = _read_trace(tail)
    rep = offline_probe(recs)
    rep["path"] = path
    rep["tail"] = tail
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0 if rep.get("ok") else 1


def cmd_once() -> int:
    from backend.plugins.registry import PluginBus, reset_bus
    reset_bus()
    bus = PluginBus.from_config(force=True)
    if not bool(getattr(__import__("backend.config", fromlist=["x"]),
                        "PLUGIN_INFO_EQUATION_ENABLED", False)):
        # 先验：本次进程临时启用信息方程插件
        import backend.config as _c
        try:
            _c.PLUGIN_ENABLED = True
            _c.PLUGIN_INFO_EQUATION_ENABLED = True
        except Exception:  # noqa: BLE001
            pass
        reset_bus()
        bus = PluginBus.from_config(force=True)
    recs, _ = _read_trace(1)
    payload = recs[-1] if recs else {"stage": None, "note": "no_trace_yet"}
    rep = bus.emit("epoch_end", payload, engine=None)
    print(json.dumps({"bus": bus.describe(), "emit": rep,
                      "payload_used": bool(recs)}, ensure_ascii=False, indent=2))
    return 0 if (rep or {}).get("ok") else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="信息方程插件 CLI（只读先验）")
    ap.add_argument("--list", action="store_true", help="列出总线与插件状态")
    ap.add_argument("--probe", action="store_true", help="对 sc_trace.jsonl 离线复算体检")
    ap.add_argument("--tail", type=int, default=0, help="probe 只看最近 N 条")
    ap.add_argument("--enable", action="store_true", help="本次进程先验使能插件总线")
    ap.add_argument("--once", action="store_true", help="空跑一次 hook（不启动模型）")
    args = ap.parse_args(argv)
    if args.enable:
        os.environ["IRE_AGI_PLUGINS"] = "1"
    if args.probe:
        return cmd_probe(args.tail)
    if args.once:
        return cmd_once()
    return cmd_list()


if __name__ == "__main__":
    sys.exit(main())
