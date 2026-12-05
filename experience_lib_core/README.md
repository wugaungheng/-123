# 经验库（Experience Library）实现参考包

> 版本：core-20261205
> 性质：**实现参考包（implementation reference package）**，不是生产数据发布包。
> 本包只包含经验/认知记忆子系统的实现源码 + 少量样板数据，**不含全量经验条目**（生产期 315 条经验、481 条失败经验均未随包发布）。

## 1. 这是什么

本包把 IRE-AGI V8 中"经验记忆（Experience Memory）"相关实现抽出来，包含经验记录、认知记忆、回灌（backflow）、信任门控（trust guard）四部分，并附 3 条经验、3 条失败经验、2 条事实卡片作为格式样板。原始工程中这些模块依赖 `backend` 包体系（配置、熵总线、图谱、技能抽取），本包**不包含**上层依赖，源码以"可读、可参考、可移植"为目标。

## 2. 目录结构

```
experience_lib_core/
├─ README.md                            本文件
├─ QUICKSTART.md                        基于样板数据的加载/召回示例
├─ requirements.txt                     依赖说明
├─ verify.py                            自检脚本，打印 PASS/FAIL
├─ src/                                 5 个实现源文件
│  ├─ experience_memory.py              经验记忆主流程：装载、归一化、写入、结果回填、统计
│  ├─ cognitive_memory.py               认知记忆：技能读写、模式分更新（CognitiveMemoryMixin）
│  ├─ cognitive_utils.py                认知工具：Skill 数据结构、产物校验、轮次状态
│  ├─ experience_backflow.py            经验回灌：技能表同步、模式蒸馏、召回
│  └─ trust_guard.py                    信任门控：sc 值校验、门限与阶段换算、异常上报
└─ samples/
   ├─ experiences_sample.json           3 条经验样例（成功 / 部分成功 / 失败 各 1）
   ├─ failure_experience_sample.jsonl   3 条失败经验样例（JSONL，每行 1 条）
   └─ facts/                            2 条事实卡片样例（Markdown）
      ├─ quantum_recall.md
      └─ API-E2E-9421.md
```

## 3. 与生产库的差异（重要）

| 项目 | 原始工程 | 本参考包 |
| --- | --- | --- |
| 经验库源码 | 5 个模块 | **同 5 个模块**，完整保留实现逻辑（共约 5600 行） |
| `data/experiences.json` | 315 条经验（成功 260 / 部分成功 39 / 失败 16） | **3 条样板**（三类结果各 1 条） |
| `data/experience_index.json` | 1231 条索引键（`sha1 短哈希 -> exp_id`） | **不提供**，索引可由样例经验现场重建 |
| `data/failure_experience.jsonl` | 481 条失败经验 | **3 条样板** |
| `data/facts/*.md` | 5 个事实卡片 | **2 条样板** |

即：**代码全给，数据只给"样"**。生产期的任务原文、用户对话内容、演化记录不随包发布。

## 4. 数据结构说明

### 4.1 经验记录（`samples/experiences_sample.json`）

文件为 JSON 数组，每条记录 23 个字段（由 `experience_memory.normalize_record` 归一化）：

| 分组 | 字段 | 说明 |
| --- | --- | --- |
| 标识 | `exp_id`、`ts` | 经验 ID（`exp<N>`）、时间戳 |
| 任务 | `task`、`task_description`、`domain`、`tool_used`、`duration` | 任务标题、任务正文、领域、所用工具、耗时 |
| 结果 | `final_result`、`success`、`outcome_score` | 结果标签（`成功` / `部分成功` / `失败`）、成功布尔、结果得分 0~1 |
| 自评（sc） | `sc_value`、`sc_outcome`、`sc_outcome_source`、`sc_value_external` | 自评值、自评结果、来源（`observed` / `inferred` 等）、外部自评值 |
| 归因 | `external_attribution`、`entropy_regime`、`entropy_regime_source`、`decision_source` | 外部归因明细（渠道、引用、语言、stars 等）、熵状态与来源、决策来源 |
| 来源 | `source`、`source_channel` | 记录来源、渠道 |
| 新颖性 | `novelty`、`novelty_max_sim`、`novelty_source` | 新颖度、最大相似度、新颖性来源 |

`experience_memory.derive_outcome_fields()` 会根据 `final_result` 与 `sc_outcome` 反推 `success` / `outcome_score`，因此手工造数时只需保证 `final_result` 与 `task_description` 存在。

### 4.2 失败经验（`samples/failure_experience_sample.jsonl`）

JSONL，每行一条，3 个字段：

```json
{"ts": "2026-08-28T08:07:24", "task": "任务描述（可多行）", "summary": "步骤2失败: 工具 code_exec 语法错误"}
```

`task` 为失败任务原文（可能较长且含换行，JSON 内已转义），`summary` 为失败节点摘要，供 `experience_memory` 归类失败模式。

### 4.3 事实卡片（`samples/facts/*.md`）

Markdown 短文，命名即主题（如 `quantum_recall.md`、`API-E2E-9421.md`），正文一般包含"检索范围 / 结论 / 交付物"三段，用于在对话前提供可复用事实，避免重复检索。

### 4.4 经验索引（未随包提供，说明其结构）

`data/experience_index.json` 是 `{ 短哈希: exp_id }` 映射（生产库 1231 条），哈希由任务文本与领域拼接后 sha1 截断 24 位得到，用于去重与快速命中。可由样板经验现场重建：

```python
import hashlib
def index_key(rec):
    raw = (rec.get("domain", "") + "|" + rec.get("task", "") + "|" + rec.get("task_description", ""))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]
```

（原实现细节见 `experience_memory.py` 的索引构造段，此处给出等价口径。）

## 5. 脱敏约定

本机路径与用户名统一替换为占位符，仅改字符串字面量，不删减任何实现逻辑：

| 占位符 | 含义 |
| --- | --- |
| `<V8_ROOT>` | IRE-AGI V8 工程根目录 |
| `<BACKUP_ROOT>` | 备份目录 |
| `<MODELS_ROOT>` | 权重目录 |
| `<USER_HOME>` | 用户主目录 |
| `<SYS_ROOT>` | 系统目录 |
| `<USER>` | 本机用户名 |

## 6. 依赖与运行环境

- Python ≥ 3.10
- **运行时零第三方依赖**：`src/` 全部使用标准库（`json` / `os` / `time` / `hashlib` / `argparse` / `atexit` / `importlib` 等）
- 源码中 `from backend.xxx import ...` 属于原工程模块划分（`backend.core.entropy_bus`、`backend.core.trust_guard`、`backend.memory.knowledge_graph`、`backend.evolution.*` 等）。本包不含 `backend`，直接 import 需补齐等价实现或放回完整包结构；**读取样例、重建索引、跑通数据结构示例不需要 `backend`**（见 `QUICKSTART.md`）。

## 7. 自检

```bash
python verify.py
```

校验项：5 个源码齐全、3 条经验 JSON 合法且三类结果齐全、3 条失败经验 JSONL 每行合法、2 条事实卡片非空、全包无本机路径/用户名残留。通过打印 `PASS`，否则 `FAIL` 并列出原因。

## 8. 使用边界

- 本包为**实现参考**，不对经验质量、自评（sc）值的准确性作效果承诺。
- 不包含生产期积累的经验原文、失败记录、用户对话与事实卡片全集。
- 样板经验取自公开来源类条目（GitHub 仓库元数据、公开论文检索）与演化循环摘要，不含个人隐私内容。
