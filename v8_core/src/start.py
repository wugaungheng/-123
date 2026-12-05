"""IRE-AGI V8.0 一键启动入口。

用法：
    python start.py            # 启动 Flask 服务并自动打开浏览器
    python start.py --no-browser
"""

from __future__ import annotations

import argparse
import threading
import webbrowser

from backend import config
from backend.api import create_app
# P1-4 启动自愈：启动时探测 Ollama 后端，不可达则自拉起（仅告警不中断启动）
from backend.startup_self_heal import ensure_ollama_ready


def main() -> None:
    parser = argparse.ArgumentParser(description="IRE-AGI V8.0 启动器")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    parser.add_argument("--port", type=int, default=config.PORT, help="服务端口")
    args = parser.parse_args()

    config.ensure_dirs()

    # RSI 训练成果生效：启动时应用 memory/evolution/config_overrides.json
    # 失败只告警，不中断启动；清空该文件即恢复 config.py 原值
    try:
        from backend.evolution.runtime_config import apply_overrides
        _applied = apply_overrides()
        if _applied:
            print(f"[运行时覆盖] 已应用 {len(_applied)} 项: {_applied}")
    except Exception as _ov_exc:  # noqa: BLE001
        print(f"[运行时覆盖] 应用失败（不影响启动）: {_ov_exc!r}")
    if args.port != config.PORT:
        config.PORT = args.port

    # P1-4 启动自愈：仅在 Ollama 后端路径探测/自拉起；失败/跳过仅日志提示，
    # 不改变端口绑定与既有启动行为，也不中断服务启动。
    try:
        _heal = ensure_ollama_ready()
        print(f"[启动自愈] {_heal['message']}")
    except Exception as _heal_exc:  # noqa: BLE001
        print(f"[启动自愈] 自愈检测异常（不影响启动）: {_heal_exc!r}")

    if not args.no_browser:
        threading.Timer(2.0, lambda: webbrowser.open(
            f"http://{config.HOST}:{args.port}"
        )).start()

    app = create_app(preload_model=True)
    print(f"IRE-AGI V8.0 已启动: http://{config.HOST}:{args.port}")
    print(f"模型目录: {config.MODELS_DIR}")
    app.run(host=config.HOST, port=args.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
