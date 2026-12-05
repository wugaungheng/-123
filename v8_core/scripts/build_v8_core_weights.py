#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IRE-AGI V8 Core 权重构建流水线。

链路（全部基于 llama.cpp，不需要 PyTorch）：

    基座 HF  ──convert_hf_to_gguf──▶  f16 GGUF
                                        │
                         wgh_lora_*.gguf（本包自带）
                                        │
                              ──llama-export-lora──▶  merged-f16 GGUF
                                        │
                              ──llama-quantize──▶  q4_k_m GGUF

用法:
    python scripts/build_v8_core_weights.py --check-only    # 只检查缺什么
    python scripts/build_v8_core_weights.py                 # 全流程
    python scripts/build_v8_core_weights.py --stage export  # 只做 LoRA 合并
"""
import argparse
import hashlib
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODELS = os.path.join(ROOT, "models")
LLAMA_DIR = os.path.join(ROOT, "third_party", "llama.cpp")

BASE_REPO = "Qwen/Qwen2.5-7B-Instruct"
LORA_FILE = os.path.join(ROOT, "weights", "wgh_lora_20261022.gguf")
LORA_SHA256 = "709c9355dfefe0906731a50e7e94cdd959856f3288720ada0c8990d41156aaed"
LORA_SIZE = 46204384

BASE_DIR = os.path.join(MODELS, "Qwen2.5-7B-Instruct")
BASE_F16 = os.path.join(MODELS, "qwen2.5-7b-instruct-f16.gguf")
MERGED_F16 = os.path.join(MODELS, "ire-agi-v8-core-f16.gguf")
Q4_GGUF = os.path.join(MODELS, "ire-agi-v8-core-q4_k_m.gguf")

# 已发布版本的量化模型哈希，供比对
Q4_SHA256 = "729ad203f566b5728de827841e64e739385799a39250ab9e222b04b27aff3fc4"


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def exists(p):
    return os.path.isfile(p)


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%.1f %s" % (n, unit)
        n /= 1024.0
    return "%.1f TB" % n


def run(cmd, cwd=None):
    print("\n$ " + cmd)
    r = subprocess.run(cmd, shell=True, cwd=cwd)
    if r.returncode != 0:
        print("命令失败，退出码 %d" % r.returncode)
        sys.exit(r.returncode)


def find_bin(names):
    """在 llama.cpp 下定位可执行文件。"""
    subdirs = ["build/bin/Release", "build/bin", "build", "."]
    for sd in subdirs:
        for n in names:
            p = os.path.join(LLAMA_DIR, sd.replace("/", os.sep), n)
            if exists(p):
                return p
    return None


def check():
    print("=" * 62)
    print("权重构建前置检查")
    print("=" * 62)
    items = [
        ("LoRA 适配器", LORA_FILE, LORA_SIZE),
        ("基座 config.json", os.path.join(BASE_DIR, "config.json"), None),
        ("基座 f16 GGUF", BASE_F16, None),
        ("合并后 f16 GGUF", MERGED_F16, None),
        ("q4_k_m GGUF", Q4_GGUF, None),
        ("llama.cpp 转换脚本", os.path.join(LLAMA_DIR, "convert_hf_to_gguf.py"), None),
    ]
    missing = []
    for label, path, expect in items:
        if exists(path):
            size = os.path.getsize(path)
            print("  [OK]   %-26s %s" % (label, human(size)))
            if expect and size != expect:
                print("         尺寸不符，期望 %s" % human(expect))
        else:
            print("  [MISS] %-26s %s" % (label, path))
            missing.append(label)

    for tool in ("llama-export-lora", "llama-quantize"):
        found = find_bin([tool + ".exe", tool])
        print("  [%s] %-26s %s" % ("OK" if found else "--", tool,
                                   found or "未编译，见下方提示"))

    if exists(LORA_FILE):
        print("\n校验 LoRA 哈希 ...")
        actual = sha256(LORA_FILE)
        if actual == LORA_SHA256:
            print("  [OK] 一致")
        else:
            print("  [BAD] 不一致")
            print("        期望 " + LORA_SHA256)
            print("        实际 " + actual)

    print("\n缺失 %d 项" % len(missing))
    return missing


def stage_llama():
    if exists(os.path.join(LLAMA_DIR, "convert_hf_to_gguf.py")):
        print("llama.cpp 已存在")
    else:
        os.makedirs(os.path.dirname(LLAMA_DIR), exist_ok=True)
        run('git clone --depth 1 https://github.com/ggerganov/llama.cpp "%s"' % LLAMA_DIR)
    if not find_bin(["llama-quantize.exe", "llama-quantize"]):
        print("\n需要先编译 llama.cpp（首次约 3-10 分钟）：")
        print('  cd "%s"' % LLAMA_DIR)
        print("  cmake -B build")
        print("  cmake --build build --config Release -j")
        print("\n或直接执行本脚本加 --build-llama 自动编译。")
        if "--build-llama" in sys.argv:
            run("cmake -B build", cwd=LLAMA_DIR)
            run("cmake --build build --config Release -j", cwd=LLAMA_DIR)


def stage_base():
    if exists(os.path.join(BASE_DIR, "config.json")):
        print("基座已存在，跳过下载")
        return
    os.makedirs(MODELS, exist_ok=True)
    print("下载基座 " + BASE_REPO + "（约 14.5 GB）")
    run('huggingface-cli download %s --local-dir "%s"' % (BASE_REPO, BASE_DIR))


def stage_convert():
    stage_llama()
    if exists(BASE_F16):
        print("基座 f16 已存在，跳过转换")
        return
    run('"%s" "%s" --outfile "%s" --outtype f16'
        % (sys.executable,
           os.path.join(LLAMA_DIR, "convert_hf_to_gguf.py"),
           BASE_DIR, BASE_F16))


def stage_export():
    exp = find_bin(["llama-export-lora.exe", "llama-export-lora"])
    if not exp:
        print("缺少 llama-export-lora，请先编译 llama.cpp")
        sys.exit(1)
    if not exists(BASE_F16):
        print("缺少基座 f16 GGUF，先跑 --stage convert")
        sys.exit(1)
    # 合并：把 LoRA 写入模型副本
    run('"%s" -m "%s" --lora "%s" -o "%s"'
        % (exp, BASE_F16, LORA_FILE, MERGED_F16))


def stage_quant():
    quant = find_bin(["llama-quantize.exe", "llama-quantize"])
    if not quant:
        print("缺少 llama-quantize，请先编译 llama.cpp")
        sys.exit(1)
    if not exists(MERGED_F16):
        print("缺少合并后 f16，先跑 --stage export")
        sys.exit(1)
    run('"%s" "%s" "%s" Q4_K_M' % (quant, MERGED_F16, Q4_GGUF))


def main():
    ap = argparse.ArgumentParser(description="IRE-AGI V8 Core 权重构建")
    ap.add_argument("--check-only", action="store_true", help="只检查，不执行")
    ap.add_argument("--stage", choices=["llama", "base", "convert", "export", "quant", "all"],
                    default="all", help="指定阶段")
    ap.add_argument("--build-llama", action="store_true", help="自动编译 llama.cpp")
    args = ap.parse_args()

    check()
    if args.check_only:
        return 0
    if not exists(LORA_FILE):
        print("\nLoRA 适配器缺失，无法继续。请确认 weights/wgh_lora_20261022.gguf 存在。")
        return 1

    s = args.stage
    if s in ("base", "all"):
        stage_base()
    if s in ("llama", "convert", "all"):
        stage_convert()
    if s in ("export", "all"):
        stage_export()
    if s in ("quant", "all"):
        stage_quant()

    print("\n" + "=" * 62)
    print("完成。产出：")
    for p in (BASE_F16, MERGED_F16, Q4_GGUF):
        if exists(p):
            size = os.path.getsize(p)
            line = "  %s  (%s)" % (p, human(size))
            if p == Q4_GGUF:
                h = sha256(p)
                line += "\n       sha256 %s" % h
                line += "  [与发布版一致]" if h == Q4_SHA256 else "  [与发布版不同，正常——你的合并参数可能不同]"
            print(line)
    print("=" * 62)
    return 0


if __name__ == "__main__":
    sys.exit(main())
