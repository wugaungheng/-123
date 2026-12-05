# WEIGHTS — 权重清单

## 1. 本包内附

| 文件 | 大小 | 格式 | SHA256 |
| --- | --- | --- | --- |
| `weights/wgh_lora_20261022.gguf` | 44.1 MB (46,204,384 B) | llama.cpp LoRA adapter | `709c9355dfefe0906731a50e7e94cdd959856f3288720ada0c8990d41156aaed` |

这是自研微调产出的 LoRA 适配器，含全部 LoRA A/B 权重对（attention 与 FFN 全层）。
配 Qwen2.5-7B-Instruct 基座使用，加载方式见 [REPRODUCE.md](REPRODUCE.md) 路线 A。

## 2. 未内附、需自行获取或生成

| 文件 | 大小 | 说明 | 获取方式 |
| --- | --- | --- | --- |
| Qwen2.5-7B-Instruct 基座 | 约 14.5 GB | 官方基座，Apache-2.0 | `huggingface-cli download Qwen/Qwen2.5-7B-Instruct` |
| 合并后 f16 GGUF | 约 14.5 GB | 基座 + LoRA 合并 | REPRODUCE 路线 B 的 B1、B2 |
| `ire-agi-v8-core-q4_k_m.gguf` | 4.5 GB | Q4_K_M 量化，工程默认读取 | REPRODUCE 路线 B 的 B3 |

不把十几 GB 的二进制直接塞进 Git 仓库：一是 GitHub 单文件 100 MB 硬限制，二是每次迭代都重传
全量模型毫无意义。仓库给构建脚本，产出物按需本地生成。

已发布版本的量化模型哈希（供比对）：

| 文件 | 大小 | SHA256 |
| --- | --- | --- |
| `ire-agi-v8-core-q4_k_m.gguf` | 4,466.1 MB | `729ad203f566b5728de827841e64e739385799a39250ab9e222b04b27aff3fc4` |

该量化模型 `general.name` 为 `Distilled_Qwen25_7B_Merged`，架构 `qwen2`。

## 3. 权重与基座对应关系

```
Qwen2.5-7B-Instruct（官方基座，14.5 GB）
        │
        ├── + wgh_lora_20261022.gguf（LoRA，44 MB，可独立分发）  ← 本包内附
        │
        ├── 合并 → merged-f16.gguf（14.5 GB）
        │
        └── Q4_K_M 量化 → ire-agi-v8-core-q4_k_m.gguf（4.5 GB）  ← 工程运行时使用
```

适配器张量命名遵循 llama.cpp adapter 规范：`blk.{n}.attn_q.weight.lora_a` / `.lora_b`、
`blk.{n}.ffn_gate.weight.lora_a` / `.lora_b` 等，共 28 层全覆盖，含 `token_embd`、`output`、
`output_norm`。

## 4. 不包含的权重

以下权重与 RSI（递归自我改进）子系统以及训练过程中的中间检查点相关，不属于开源范围：

- RSI 自迭代权重与检查点
- 训练中间态 checkpoint（`checkpoint-*`、`optimizer.pt` 等）
- 完整性基线模型
- 工具调用实验产物

这些是运行时产物，不具备独立分发价值。

## 5. 硬件需求

| 场景 | 显存 | 内存 | 大致速度 |
| --- | --- | --- | --- |
| q4_k_m 全 GPU | ≥ 6 GB | 16 GB | 25–40 tok/s |
| q4_k_m 部分 offload | ≥ 4 GB | 32 GB | 8–15 tok/s |
| q4_k_m 纯 CPU | — | 32 GB | 2–5 tok/s |
| f16 全 GPU | ≥ 16 GB | 32 GB | 20–30 tok/s |
| LoRA 合并（CPU 可做） | — | ≥ 32 GB | 约 20–40 分钟 |

## 6. 校验

```bash
# Linux / macOS
sha256sum weights/wgh_lora_20261022.gguf

# Windows PowerShell
Get-FileHash weights\wgh_lora_20261022.gguf -Algorithm SHA256
```

或直接跑：

```bash
python verify.py --weights
```
