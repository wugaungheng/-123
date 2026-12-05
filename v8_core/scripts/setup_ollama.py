#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 IRE-AGI V8 Core 的权重注册为 Ollama 模型。

用法:
    python scripts/setup_ollama.py                     # 基座 qwen2.5:7b + 本包 LoRA
    python scripts/setup_ollama.py --base qwen2.5:7b
    python scripts/setup_ollama.py --model-name ire-agi-v8
    python scripts/setup_ollama.py --no-lora           # 只拉基座

前提: 本机已安装 Ollama 并启动（ollama serve）。
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LORA_FILE = os.path.join(ROOT, "weights", "wgh_lora_20261022.gguf")
OLLAMA_API = "http://127.0.0.1:11434/api"


def have_ollama():
    return shutil.which("ollama") is not None


def api_ok():
    try:
        with urllib.request.urlopen(OLLAMA_API + "/tags", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def run(cmd):
    print("\n$ " + cmd)
    r = subprocess.run(cmd, shell=True)
    if r.returncode != 0:
        print("命令失败，退出码 %d" % r.returncode)
        return False
    return True


def pull_base(base):
    print("拉取基座模型 %s ..." % base)
    return run("ollama pull %s" % base)


def create_with_lora(base, model_name):
    if not os.path.isfile(LORA_FILE):
        print("LoRA 文件缺失: " + LORA_FILE)
        return False
    # Ollama 支持通过 Modelfile 的 ADAPTER 指令挂 LoRA
    modelfile = tempfile.NamedTemporaryFile(mode="w", suffix=".Modelfile",
                                            delete=False, encoding="utf-8")
    lora_path = LORA_FILE.replace("\\", "/")
    modelfile.write("FROM %s\n" % base)
    modelfile.write("ADAPTER %s\n" % lora_path)
    modelfile.write("PARAMETER temperature 0.7\n")
    modelfile.write("PARAMETER top_p 0.9\n")
    modelfile.write("PARAMETER num_ctx 8192\n")
    modelfile.close()
    print("Modelfile:")
    print("-" * 40)
    print(open(modelfile.name, encoding="utf-8").read())
    print("-" * 40)
    ok = run('ollama create %s -f "%s"' % (model_name, modelfile.name))
    try:
        os.unlink(modelfile.name)
    except OSError:
        pass
    return ok


def main():
    ap = argparse.ArgumentParser(description="注册 IRE-AGI V8 Core 到 Ollama")
    ap.add_argument("--base", default="qwen2.5:7b", help="基座模型名")
    ap.add_argument("--model-name", default="ire-agi-v8", help="注册后的模型名")
    ap.add_argument("--no-lora", action="store_true", help="只拉基座，不挂 LoRA")
    args = ap.parse_args()

    if not have_ollama():
        print("未检测到 ollama 命令。先安装：https://ollama.com/download")
        return 1
    if not api_ok():
        print("Ollama 服务未响应，请先启动：ollama serve")
        return 1

    if not pull_base(args.base):
        return 1
    if args.no_lora:
        print("\n完成，基座 %s 已就绪" % args.base)
        return 0

    if not create_with_lora(args.base, args.model_name):
        print("\n挂载 LoRA 失败，基座 %s 仍可直接使用" % args.base)
        return 1

    print("\n完成。试试：")
    print("  ollama run %s" % args.model_name)
    print("\n在 IRE-AGI 中配置：")
    print(json.dumps({"provider": "ollama",
                      "base_url": "http://127.0.0.1:11434",
                      "model": args.model_name}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
