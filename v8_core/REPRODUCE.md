# REPRODUCE — 权重全流程复现

本文件给出从零拿到可用本地模型的完整路径。三条路线，按需选一条。

| 路线 | 耗时 | 产出 | 适用 |
| --- | --- | --- | --- |
| A. 直接加载 LoRA | 约 20 分钟（主要是下基座） | 基座 + 44 MB 适配器，即开即用 | 想快速验证效果 |
| B. 合并并量化 | 约 1–2 小时 | 单文件 GGUF，约 4.5 GB（q4_k_m） | 想复现发布版模型 |
| C. 重新训练 | 数小时到数天 | 自己的适配器 | 想改数据/改超参 |

---

## 路线 A：基座 + LoRA 直接加载

### A1. 拉基座模型

```bash
pip install huggingface_hub
huggingface-cli download Qwen/Qwen2.5-7B-Instruct --local-dir ./models/Qwen2.5-7B-Instruct
```

国内网络可用镜像：

```bash
export HF_ENDPOINT=https://hf-mirror.com
```

### A2. 确认适配器

本包自带 `weights/wgh_lora_20261022.gguf`（44 MB，llama.cpp adapter 格式，含 `lora_a` / `lora_b`
权重对）。校验：

```bash
sha256sum weights/wgh_lora_20261022.gguf
# Windows: Get-FileHash weights\wgh_lora_20261022.gguf -Algorithm SHA256
```

比对 [WEIGHTS.md](WEIGHTS.md) 中记录的哈希值。

### A3. 加载

**方式一：llama.cpp 直接叠 LoRA**

```bash
# 先把基座转成 gguf（若尚无）
python convert_hf_to_gguf.py ./models/Qwen2.5-7B-Instruct --outfile ./models/qwen2.5-7b-f16.gguf --outtype f16

# 推理时挂 LoRA
llama-cli -m ./models/qwen2.5-7b-f16.gguf \
          --lora ./weights/wgh_lora_20261022.gguf \
          -p "你好" -n 256
```

**方式二：Ollama（推荐，最省事）**

```bash
python scripts/setup_ollama.py --base qwen2.5:7b
```

脚本会拉基座、注册带 LoRA 的模型变体，注册名默认 `ire-agi-v8:latest`。

**方式三：用本工程自带的部署脚本**

```bash
cd src
python -m backend.training.deploy_ollama --model ./weights/wgh_lora_20261022.gguf
```

---

## 路线 B：合并 LoRA 并量化成单文件发布版

本包内的适配器是 **llama.cpp adapter 格式**（不是 PEFT/HuggingFace 的 safetensors 格式），
所以不能用 `peft` 直接合并，要走 llama.cpp 自己的工具链。好处是不需要装 PyTorch。

```bash
# B0. 准备 llama.cpp
git clone --depth 1 https://github.com/ggerganov/llama.cpp third_party/llama.cpp
cd third_party/llama.cpp
cmake -B build
cmake --build build --config Release -j
cd ../..

# B1. 基座 HF → f16 GGUF
python third_party/llama.cpp/convert_hf_to_gguf.py \
    ./models/Qwen2.5-7B-Instruct \
    --outfile ./models/qwen2.5-7b-instruct-f16.gguf --outtype f16

# B2. 把 LoRA 合并进模型
./third_party/llama.cpp/build/bin/llama-export-lora \
    -m ./models/qwen2.5-7b-instruct-f16.gguf \
    --lora ./weights/wgh_lora_20261022.gguf \
    -o ./models/ire-agi-v8-core-f16.gguf

# B3. 量化
./third_party/llama.cpp/build/bin/llama-quantize \
    ./models/ire-agi-v8-core-f16.gguf \
    ./models/ire-agi-v8-core-q4_k_m.gguf Q4_K_M
```

Windows 下把 `./` 换成 `.\`，可执行文件带 `.exe` 后缀，位于 `build\bin\Release\`。

合并后 f16 约 14.5 GB，Q4_K_M 量化后约 4.5 GB。工程内默认读取文件名
`ire-agi-v8-core-q4_k_m.gguf`，放在 `models/` 下即可被自动发现。

上面四步已封装成一条命令：

```bash
python scripts/build_v8_core_weights.py --check-only      # 先看缺什么，不执行
python scripts/build_v8_core_weights.py --build-llama     # 全流程，含编译 llama.cpp
python scripts/build_v8_core_weights.py --stage export    # 只做 LoRA 合并
python scripts/build_v8_core_weights.py --stage quant     # 只做量化
```

脚本会自动核对 LoRA 文件的 sha256，并在结束时打印 q4 产出物的哈希。

---

## 路线 C：重新训练

训练主流程在 `src/backend/training/`：

| 脚本 | 用途 |
| --- | --- |
| `self_finetune.py` | 微调主流程（数据装配 → 训练 → 导出） |
| `wgh_train_pipeline.py` | 训练流水线编排 |
| `convert_algg_to_gguf.py` | 训练产物转 gguf |
| `deploy_ollama.py` | 注册到 Ollama |
| `eval_holdout.py` | 留出集评测 |
| `train_gate.py` / `wgh_test_gate.py` | 训练准入与出包闸门 |

```bash
cd src
python -m backend.training.self_finetune --help
```

数据格式、超参、评测口径均由上述脚本内的配置项控制，按需修改后重跑即可。

---

## 复现校验清单

跑完后逐项核对：

- [ ] `python verify.py --checksums` 全部 PASS
- [ ] `weights/wgh_lora_20261022.gguf` 的 sha256 与 WEIGHTS.md 一致
- [ ] 基座模型为 Qwen2.5-7B-Instruct（`config.json` 中 `model_type` 为 `qwen2`）
- [ ] 加载后模型能正常输出中文，非乱码
- [ ] `GET /healthz` 返回 200

## 已知限制

- LoRA 适配器必须配 **Qwen2.5-7B-Instruct** 基座。换成其他尺寸或其他系列（Llama、Mistral 等）
  权重张量形状不匹配，无法加载。
- 本包不提供训练所用的原始语料，仅提供训练脚本与产物权重的构建方法。想完全复现训练结果，
  需自备数据并重跑路线 C。
- 未纳入 RSI 相关的迭代权重与检查点，这部分不属于开源范围。
