# IRE-AGI V8 Core

IRE-AGI V8 本地自主智能体的**主体源码包**。含桌面 GUI、后端服务、工具层、记忆层、智能体编排、
理论计算模块，以及一条可复现的本地权重构建链路。

> 本包**不含** RSI（递归自我改进）相关源码与权重，不含生产运行数据、全量图谱库、全量技能/经验流水。
> 它们是主体之外的独立系统，不在开源范围内。

## 目录结构

```
v8_core/
├── src/                     # 源码主体（285 个 Python 文件 + 前端资源）
│   ├── desktop_gui.py       # tkinter 桌面入口
│   ├── desktop_gui_parts/   # GUI 混入组件
│   ├── backend/
│   │   ├── api/             # Flask 服务与网关
│   │   ├── agents/          # 智能体编排、子智能体管理
│   │   ├── core/            # 认知内核、任务调度、记忆协调
│   │   ├── memory/          # 长期记忆、知识图谱、经验回流
│   │   ├── tools/           # 工具集（文件、文档、检索、桌控）
│   │   ├── training/        # 微调训练与权重转换流水线
│   │   ├── theory/          # 统一方程 / 熵计算
│   │   ├── security/        # 出口守卫、完整性校验
│   │   ├── search_engine/   # 检索后端
│   │   ├── defense/         # 防护模块
│   │   └── plugins/         # 插件加载器
│   └── frontend/            # Web 界面静态资源
├── weights/                 # 权重样板（本包内附 LoRA 适配器）
├── scripts/                 # 权重获取与合并脚本
├── config/
│   └── llm_providers.json.example   # 模型后端配置模板
├── requirements.txt         # 依赖清单
├── verify.py                # 完整性自检（校验和 + 结构 + 语法）
├── CHECKSUMS.sha256         # 全文件校验和
├── QUICKSTART.md            # 10 分钟跑起来
├── REPRODUCE.md             # 权重复现全流程
└── WEIGHTS.md               # 权重清单与获取方式
```

## 复现材料入口

| 目标 | 直接看 |
| --- | --- |
| 只想把程序跑起来 | [QUICKSTART.md](QUICKSTART.md) |
| 想要可对话的本地模型 | [REPRODUCE.md](REPRODUCE.md) 第 2 节「基座 + LoRA 合并」 |
| 只想用已发布的量化模型 | [WEIGHTS.md](WEIGHTS.md) 第 1 节 |
| 想重新训练/微调 | [REPRODUCE.md](REPRODUCE.md) 第 4 节 |
| 校验下载是否完整 | `python verify.py --checksums` |

## 快速开始

```bash
pip install -r requirements.txt
python verify.py            # 结构自检
cd src
python start.py             # 或 python desktop_gui.py
```

需要本地模型时，先按 [REPRODUCE.md](REPRODUCE.md) 准备好权重，再把模型目录填进
`src/data/llm_providers.json`（见下节）。

## 路径与配置

源码中出现的 `<V8_ROOT>`、`<DESKTOP>`、`<USER_HOME>`、`<USER>`、`<V8_DIR>` 是脱敏占位符，
替换前对应作者本机的绝对路径，仅在注释与示例中出现。运行时路径不依赖它们：

- 工程根：`PROJECT_ROOT = Path(__file__).resolve().parent.parent`，自动推断
- 桌面目录：按 `USERPROFILE` / `$USER` 探测，可用 `IRE_DESKTOP_USER` 指定用户名
- 数据目录：`PROJECT_ROOT / "data"`

真正需要配置的是模型后端。把 `config/llm_providers.json.example` 复制到
`src/data/llm_providers.json` 后修改，可切换 `ollama` / `api` / `llamacpp` 三种推理后端。
密钥只从环境变量或 `data/llm_api_key.txt` 读取，不进配置文件。

## 关键模块

| 模块 | 作用 |
| --- | --- |
| `backend/core/cognitive_chat.py` | 主对话闭环（意图解析 → 工具选择 → 执行 → 回填） |
| `backend/core/cognitive_memory.py` | 工作记忆与认知状态调度 |
| `backend/memory/knowledge_graph.py` | 知识图谱存储与检索 |
| `backend/memory/experience_backflow.py` | 经验回流与复用 |
| `backend/agents/subagent_manager.py` | 子智能体派发与结果验收 |
| `backend/training/self_finetune.py` | 微调训练主流程 |
| `backend/theory/` | 统一方程、熵类指标计算 |

## 复现权重

本包内附一份 LoRA 适配器（`weights/wgh_lora_20261022.gguf`，约 44 MB），可直接叠加在
Qwen2.5-7B-Instruct 基座上使用；量化后的合并模型通过脚本现场生成，不把十几 GB 的二进制塞进仓库。

详细步骤见 [REPRODUCE.md](REPRODUCE.md)。

## 许可

仅供学习与研究使用。
