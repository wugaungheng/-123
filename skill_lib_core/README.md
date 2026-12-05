# 技能库（Skill Library）实现参考包

> 版本：core-20261205
> 性质：**实现参考包（implementation reference package）**，不是生产数据发布包。
> 本包只包含技能子系统的实现源码 + 少量样板数据，**不含全量生产数据**（不包含 `knowledge_graph.db` 全量图谱库，也不包含全部技能条目）。

## 1. 这是什么

本包把 IRE-AGI V8 中"技能（Skill）"子系统的可执行实现抽出来，便于他人阅读实现、复现数据结构和跑通基本读写路径。原始工程中的技能运行依赖完整的 `backend.` 包体系（配置、熵总线、记忆召回、安全模块等），本包**不包含**这些上层依赖，因此源码以"可读、可参考、可移植"为目标，直接 `import` 运行需要自行补齐 `backend` 包（见第 6 节）。

## 2. 目录结构

```
skill_lib_core/
├─ README.md                     本文件
├─ QUICKSTART.md                 基于样板数据的加载/查询示例
├─ requirements.txt              运行与校验依赖
├─ verify.py                     自检脚本（源码数 / 样例合法性 / schema 可执行 / 脱敏残留），打印 PASS/FAIL
├─ src/                          11 个实现源文件
│  ├─ skill_extractor.py         技能抽取主流程（从任务轨迹中归纳技能）
│  ├─ skill_extraction_strategy.py 抽取策略（触发条件、候选筛选）
│  ├─ skill_quality.py           技能质量评分
│  ├─ skill_matcher.py           技能匹配/召回
│  ├─ skill_registry.py          技能注册表（内存 + 磁盘持久化）
│  ├─ skill_ledger.py            技能台账（增删改与版本记录）
│  ├─ skill_hotloader.py         热加载（运行期动态装载技能）
│  ├─ skill_graph_sync.py        技能与知识图谱同步
│  ├─ knowledge_graph.py         知识图谱（SQLite）读写、实体/关系/记忆与向量检索
│  ├─ relation_miner.py          关系挖掘（实体关系推断）
│  └─ auto_evo_skill_bridge.py   自动演化与技能桥接
├─ samples/
│  ├─ skills/                    3 个代表性技能 JSON（样板，非全量）
│  ├─ strategies/                1 个认知策略 YAML（样板）
│  └─ wgh_weights_sample.json    1 条权重注册记录（路径已占位化，不含权重二进制）
└─ schema/
   └─ schema.sql                 知识图谱建表语句 + 索引 + 每表 1 条样例数据
```

## 3. 与生产库的差异（重要）

| 项目 | 原始工程 | 本参考包 |
| --- | --- | --- |
| 技能源码 | 11 个模块 | **同 11 个模块**，完整保留实现逻辑 |
| `data/skills/*.json` | 约 231 个技能条目 | **3 个样板**：`Cross-Domain Theoretical Synthesis.json`、`Recursive Runtime Optimization.json`、`高精度数值发现链路.json` |
| `data/skills_library.json` | 211 条汇总索引 | **不提供**（结构同技能 JSON 的汇总，可由 3 个样板推断） |
| `data/skills/cognitive_strategies/*.yaml` | 6 个 | **1 个样板**：`reali_skill_skill_extraction.yaml` |
| `data/knowledge_graph.db` | 全量 SQLite 库（entities 1370 / relations 1429 / skills 245 / patterns 31 / memory_entries 3656 等） | **不提供全量库**，改为 `schema/schema.sql`（DDL + 索引 + 每表 1 条样例 INSERT） |
| `data/wgh_weights_registry.json` | 多条权重注册记录 | **1 条样板记录**，`model_path` 已替换为占位符，不打包权重二进制 |

即：**代码全给，数据只给"样"**，便于他人看清格式与调用方式，而不泄露生产期积累的私有内容。

## 4. 数据结构说明

### 4.1 技能记录（`samples/skills/*.json`）

单个技能 JSON 为扁平字典，文件名即技能名，字段仅 5 个：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `name` | str | 技能名，与文件名一致 |
| `description` | str | 能力描述（可含 Markdown，如"适用场景 / 执行逻辑 / 核心价值"三段式） |
| `prompt` | str | 注入模型的技能提示词正文（`技能名：` + 描述/步骤的可执行版本） |
| `score` | float | 技能质量分（0~1，由 `skill_quality.py` 评分写入） |
| `updated_at` | str | 最后更新日期 `YYYY-MM-DD` |

说明：技能库实际是"文件即记录"（file-per-skill），`data/skills_library.json` 只是这些记录的汇总索引；`skill_registry.py` 会扫描目录装载。因此只需保证文件名与 `name` 一致、`score` 可比较即可完成召回。

### 4.2 认知策略（`samples/strategies/*.yaml`）

策略 YAML 是"方法论策略包"：认知核心 `cognitive` 按需读取该文件，定位策略实现模块后反射调用对应函数。样板 `reali_skill_skill_extraction.yaml` 结构：

```yaml
id: skill_extraction
name: 技能/模式沉淀策略
category: 方法论/技能沉淀
module: backend.core.strategies.skill_extraction   # 反射目标模块
version: "1.0"
strategies:
  extract_skill:
    func: extract_skill
    source_method: _extract_skill
    description: ...
  extract_failure_skill: ...
  persist_skill: ...
```

字段含义：`module` 为模块路径，`strategies.*.func` 为可调用函数名，`source_method` 记录迁移前的原方法名（便于回溯）。`skill_extraction_strategy.py` 读取后据此选择"抽取成功技能 / 抽取失败技能 / 持久化技能"三条路径。

### 4.3 知识图谱（`schema/schema.sql`）

共 7 张表，均含 `created_at` / `updated_at` 时间戳：

| 表 | 用途 | 关键字段 |
| --- | --- | --- |
| `entities` | 图谱实体（技能、经验、概念、**文本原文均可入实体**） | `id`、`name`、`entity_type`、`content`、`embedding`(BLOB)、`created_at`、`updated_at` |
| `relations` | 实体间关系 | `id`、`source_id`、`target_id`、`relation_type`、`weight`、`meta_json` |
| `skills` | 技能主表（可按 `kind` 区分技能/策略） | `id`、`name`、`kind`、`summary`、`tags`、`source`、`content`、`meta_json` |
| `patterns` | 行为/决策模式（if-then 规则 + 统计） | `id`、`name`、`meta_json` |
| `memory_entries` | 记忆条目（含分层 `layer`、项目 `project_id`、向量） | `id`、`memory_type`、`content`、`embedding`(BLOB)、`layer`、`project_id`、`status` |
| `memory_evolution_log` | 记忆演化日志 | `id`、`entry_id`、`action`、`detail`、`ts` |
| `memory_snapshots` | 记忆快照登记（备份文件元信息） | `id`、`snapshot_id`(UNIQUE)、`file_path`、`sha256`、`entry_count`、`status` |

索引 15 个：`idx_entity_name`、`idx_entity_type`、`idx_rel_source`、`idx_rel_target`、`idx_rel_unique`、`idx_skills_kind`、`idx_patterns_name`、`idx_mem_access`、`idx_mem_created`、`idx_mem_dedup`、`idx_mem_pinned`、`idx_mem_session`、`idx_mem_status`、`idx_mem_type`、`idx_mem_validity`。

`schema.sql` 设计说明：

- 建表语句与索引**完整保留外键约束与原字段默认值**；
- 样例数据按表各自取样，跨表并不构成同一张真实子图，因此样例插入段临时 `PRAGMA foreign_keys=OFF`，插入结束后恢复 `ON`；
- `memory_snapshots` 在原生产库中尚无记录，该表样例行按表结构构造，仅用于演示写入方式；
- BLOB 向量字段统一写 `NULL`，避免把任何真实向量带出。

### 4.4 权重注册（`samples/wgh_weights_sample.json`）

```json
{
  "note": "1 条 wgh 权重注册样例记录（路径已占位化，不含权重二进制）",
  "weights": [
    {
      "artifact_id": "wgh_weights_20261011_loop_embed_1",
      "model_path": "<V8_ROOT>\\sandbox\\wgh_loop_weights\\wgh_embed_smoke.bin",
      "meta": {"name": "wgh_embed_smoke", "format": "bin"},
      "registered_at": "2026-10-11 18:59:12"
    }
  ]
}
```

真实部署时 `model_path` 指向本地权重文件；本包不含任何权重二进制。

## 5. 脱敏约定

源码与样例中的本机路径、用户名统一替换为占位符：

| 占位符 | 含义 |
| --- | --- |
| `<V8_ROOT>` | IRE-AGI V8 工程根目录 |
| `<BACKUP_ROOT>` | 备份/快照目录 |
| `<MODELS_ROOT>` | 模型/权重目录 |
| `<USER_HOME>` | 用户主目录 |
| `<SYS_ROOT>` | 系统目录（Program Files / Windows / ProgramData） |
| `<LOCAL_PATH>` | 其他本地绝对路径 |
| `<USER>` | 本机用户名 |

替换仅改变**字符串字面量**，未删减任何实现逻辑、分支或函数。

## 6. 依赖与运行环境

- Python ≥ 3.10
- 运行时第三方依赖：`numpy`（`knowledge_graph.py`、`relation_miner.py` 的向量/距离计算）
- `PyYAML`：仅在需要解析 `samples/strategies/*.yaml` 时使用（可选）
- SQLite：标准库 `sqlite3` 即可，无需外部数据库
- 详见 `requirements.txt`

**关于 `backend.` 导入**：源码中出现的 `from backend.xxx import ...` 属于原始工程的模块划分（`backend.config`、`backend.core.entropy_bus`、`backend.memory.*`、`backend.security` 等）。本包只发布技能库自身实现，不含 `backend` 包，因此：

- 阅读、移植、参考：无需任何改动；
- 直接运行某一模块：需要将这些导入替换为本工程内的等价实现（如占位配置、空实现熵总线），或把源码放回完整的 `backend/core`、`backend/evolution`、`backend/memory` 目录结构；
- **不依赖 `backend` 即可运行的部分**：`samples/` 数据解析、`schema/schema.sql` 建库与查询、`verify.py` 自检 —— 见 `QUICKSTART.md`。

## 7. 自检

```bash
python verify.py
```

校验项：11 个源码齐全、3 个技能 JSON 可解析、策略 YAML 非空可取键、权重样例为 1 条且路径为占位符、`schema.sql` 可在内存库执行且 7 张表均可查询、全包无本机路径/用户名残留。全部通过打印 `PASS`，否则 `FAIL` 并列出原因。

## 8. 使用边界

- 本包为**实现参考**，不对抽取质量、图谱语义正确性作任何效果承诺。
- 不包含生产期积累的技能内容、记忆内容与用户数据；如需完整能力，请基于本包结构与源码自行采集数据。
- 样例技能仅用于演示格式，来源为公开论文摘要类条目，不含敏感安全类技能（凭据、爆破、规避等）。
