# QUICKSTART — 技能库实现参考包

本文件中的所有示例都**只依赖本包内容与 Python 标准库**（除标注可选的 PyYAML），无需原始工程的 `backend` 包，可直接复制运行。示例围绕 `samples/` 里的 3 个技能、1 个策略 YAML 和 `schema/schema.sql` 展开。

前置：Python ≥ 3.10，工作目录为本包根目录（`skill_lib_core/`）。

## 1. 装载技能记录（文件即记录）

```python
import json, pathlib

root = pathlib.Path("samples/skills")
skills = []
for p in sorted(root.glob("*.json")):
    data = json.loads(p.read_text(encoding="utf-8"))
    skills.append({
        "name": data.get("name") or p.stem,
        "description": data.get("description", ""),
        "prompt": data.get("prompt", ""),
        "score": float(data.get("score") or 0.0),
        "updated_at": data.get("updated_at", ""),
        "path": str(p),
    })

print(len(skills), "skills loaded")
for s in sorted(skills, key=lambda x: x["score"], reverse=True):
    print(f'{s["score"]:.2f}  {s["name"]}  ({len(s["description"])} chars)')
```

预期输出（3 条）：

```
3 skills loaded
1.00  Cross-Domain Theoretical Synthesis  (... chars)
1.00  Recursive Runtime Optimization  (... chars)
1.00  高精度数值发现链路  (... chars)
```

> `skill_registry.py` 中的注册表就是这个装载逻辑的工程化版本：扫描目录 → 解析 JSON → 以 `name` 为键入表 → 按 `score` 排序参与召回。字段缺失时应回落默认值（`score=0`、空 `prompt`），因为生产库中存在早期版本写入的稀疏记录。

## 2. 按关键词做一次朴素召回

`skill_matcher.py` 的完整实现依赖 `backend.core.skill_matcher`（向量 + 关键词混合打分），此处用"关键词命中数 + 质量分"的最小逻辑演示召回主路径，结果确定、可比对：

```python
import json, pathlib

KEYWORDS = ["数学", "常数", "级数", "高精度", "数值", "闭式", "符号", "decima", "optimization"]

def hit_score(text):
    text = text.lower()
    return sum(text.count(k.lower()) for k in KEYWORDS)

skills = [json.loads(p.read_text(encoding="utf-8")) for p in pathlib.Path("samples/skills").glob("*.json")]
ranked = []
for s in skills:
    body = " ".join([s.get("name", ""), s.get("description", ""), s.get("prompt", "")])
    ranked.append((hit_score(body), float(s.get("score") or 0.0), s["name"]))

for hits, score, name in sorted(ranked, reverse=True):
    print(f"hits={hits:2d}  score={score:.2f}  {name}")
```

预期命中数排序（越高越相关）：

```
hits=28  score=1.00  高精度数值发现链路
hits= 2  score=1.00  Recursive Runtime Optimization
hits= 0  score=1.00  Cross-Domain Theoretical Synthesis
```

命中数相同则按 `score` 降序、再按名称排序；生产实现在此之上还会叠加向量相似度与图谱共现权重。

## 3. 读取策略 YAML

有 PyYAML 时：

```python
import yaml, pathlib
cfg = yaml.safe_load(pathlib.Path("samples/strategies/reali_skill_skill_extraction.yaml").read_text(encoding="utf-8"))
print(cfg["id"], "->", cfg["module"])
for key, spec in cfg["strategies"].items():
    print(key, spec["func"], spec.get("source_method"))
```

无 PyYAML 时的降级读法（只取顶层键，够用即可）：

```python
import pathlib
lines = pathlib.Path("samples/strategies/reali_skill_skill_extraction.yaml").read_text(encoding="utf-8").splitlines()
top = {l.split(":", 1)[0].strip(): l.split(":", 1)[1].strip()
       for l in lines if l and not l.startswith((" ", "#")) and ":" in l}
print(top["id"], top["module"])
```

## 4. 用 schema.sql 建库并查询

```python
import sqlite3, pathlib

con = sqlite3.connect(":memory:")
con.executescript(pathlib.Path("schema/schema.sql").read_text(encoding="utf-8"))

for t in ("entities", "relations", "skills", "patterns",
          "memory_entries", "memory_evolution_log", "memory_snapshots"):
    print(t, con.execute(f"select count(*) from {t}").fetchone()[0])

print(con.execute("select name, kind from skills limit 3").fetchall())
print([r[0] for r in con.execute(
    "select name from sqlite_master where type='index' and name not like 'sqlite_%' order by name")])
```

预期：每表至少 1 行，索引 15 个，`pragma integrity_check` 返回 `ok`。

若要用磁盘库：

```python
con = sqlite3.connect("knowledge_graph.db")
con.executescript(pathlib.Path("schema/schema.sql").read_text(encoding="utf-8"))
con.commit()
```

## 5. 样例权重记录

```python
import json, pathlib
w = json.loads(pathlib.Path("samples/wgh_weights_sample.json").read_text(encoding="utf-8"))
rec = w["weights"][0]
print(rec["artifact_id"], rec["model_path"])   # 路径为 <V8_ROOT>\... 占位符，需替换为真实路径
```

## 6. 接回完整工程时怎么用源码

`src/` 下 11 个模块与原始工程的对应关系：

| 想做什么 | 看哪个文件 | 依赖的 backend 模块 |
| --- | --- | --- |
| 从任务轨迹抽取技能 | `skill_extractor.py` | `backend.core.skill_quality`、`backend.evolution.*`、`backend.memory.knowledge_graph`、`backend.security` |
| 计算技能质量分 | `skill_quality.py` | 无第三方依赖（纯逻辑） |
| 匹配/召回技能 | `skill_matcher.py` | `backend.core.skill_matcher` |
| 注册表 / 台账 / 热加载 | `skill_registry.py`、`skill_ledger.py`、`skill_hotloader.py` | `backend`（配置与路径） |
| 技能与图谱同步 | `skill_graph_sync.py`、`knowledge_graph.py` | `backend.config`、`backend.memory.*`、`numpy` |
| 关系挖掘 | `relation_miner.py` | `numpy` |
| 演化桥接 | `auto_evo_skill_bridge.py` | `backend.config`、`backend.core.skill_matcher` |

把源码放回完整的 `backend/core`、`backend/evolution`、`backend/memory` 包结构，或在目标工程中提供同名占位模块，即可恢复原始调用链。`skill_quality.py`、`skill_graph_sync.py`、`skill_extraction_strategy.py` 依赖最少，适合作为阅读入口。

## 7. 自检

```bash
python verify.py       # 全部通过会打印 PASS
```

## 常见问题

- **`ModuleNotFoundError: backend`**：正常现象。本包不含上层工程包，见第 6 节。
- **YAML 解析失败**：未安装 PyYAML，用第 3 节的降级读法。
- **`schema.sql` 有 `foreign_keys=OFF`**：仅作用于样例插入段，避免跨表样例互相不满足外键；建表语句中的约束本身是完整的。
