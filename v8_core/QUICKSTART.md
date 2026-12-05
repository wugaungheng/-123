# QUICKSTART — 10 分钟跑起来

## 0. 环境

- Python 3.11（3.10–3.12 均可）
- 内存 ≥ 16 GB；要跑本地 7B 模型建议 32 GB + 支持 CUDA 的显卡（无显卡可用 CPU，只是慢）

## 1. 校验包完整性

```bash
cd v8_core
python verify.py
```

期望输出末尾为 `ALL CHECKS PASSED`。若失败，说明下载或解压不完整，重新拉一遍。

```bash
# 逐文件比对 sha256
python verify.py --checksums
```

## 2. 装依赖

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# Linux / macOS
source .venv/bin/activate

pip install -r requirements.txt
```

`requirements.txt` 里带 `# optional` 注释的包属于可选能力（语音、OCR、浏览器自动化等），
装不上不影响主程序启动——相关工具会在运行时提示缺少依赖。

## 3. 配模型

工程根路径与桌面路径都是自动推断的（`PROJECT_ROOT = config.py 的上级目录`，桌面目录按
`USERPROFILE` / `$USER` 探测），不需要手改代码。真正要配的只有模型：

```bash
# 复制配置模板
cp config/llm_providers.json.example src/data/llm_providers.json
# Windows
copy config\llm_providers.json.example src\data\llm_providers.json
```

编辑 `src/data/llm_providers.json`，按你实际用的后端改一处即可：

**走 Ollama（推荐）**

```json
"backend": { "name": "ollama" },
"ollama": { "model": "ire-agi-v8" }
```

模型名需与 `ollama list` 里的一致。该模型的准备方式见 [REPRODUCE.md](REPRODUCE.md) 路线 A。

**走本地 GGUF 直载**

```json
"backend": { "name": "llamacpp" },
"llamacpp": {
  "model_candidates": ["models/ire-agi-v8-core-q4_k_m.gguf"],
  "lora_enabled": true,
  "lora_path": "weights/wgh_lora_20261022.gguf"
}
```

**走 API**

```json
"backend": { "name": "api" },
"api": { "enabled": true, "base_url": "https://api.openai.com",
         "model": "gpt-4o-mini", "key_env": "OPENAI_API_KEY" }
```

密钥只从环境变量或 `data/llm_api_key.txt` 读取，不要写进 JSON。

## 4. 启动

```bash
cd src
python start.py
```

或直接起桌面 GUI：

```bash
cd src
python desktop_gui.py
```

后端服务单独起：

```bash
cd src
python -m backend.api.server
```

默认监听 `127.0.0.1:1985`，健康检查 `GET /healthz` 应返回 200。

## 5. 没有模型时的最小验证

不做权重复现也能验证主链路是否通：程序会退化为无 LLM 模式，工具调用、文件操作、
记忆读写仍可工作，只是对话能力受限。完整对话能力见 [REPRODUCE.md](REPRODUCE.md)。

## 常见问题

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `ModuleNotFoundError: backend.xxx` | 不在 `src/` 目录下启动 | `cd src` 后再运行 |
| 启动即报路径不存在 | 没配 `IRE_V8_ROOT` | 见第 3 步 |
| `llama_cpp` 编译失败 | 缺 C++ 编译工具链 | 装 Visual Studio Build Tools，或改用 Ollama 后端（见 REPRODUCE.md） |
| GUI 起不来但服务正常 | 缺 tkinter | Linux 装 `python3-tk`；Windows 重装 Python 时勾选 tcl/tk |
| 中文路径报错 | 部分工具对非 ASCII 路径敏感 | 把工程放到纯英文路径下 |
