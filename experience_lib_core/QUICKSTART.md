# QUICKSTART — 经验库实现参考包

本文件示例**只依赖本包内容与 Python 标准库**，无需原始工程的 `backend` 包，可直接复制运行。工作目录为本包根目录（`experience_lib_core/`）。

## 1. 装载 3 条经验样例并统计

```python
import json, pathlib
from collections import Counter

recs = json.loads(pathlib.Path("samples/experiences_sample.json").read_text(encoding="utf-8"))
print("样例条数:", len(recs))
print("结果分布:", dict(Counter(r["final_result"] for r in recs)))

for r in recs:
    print(f'{r["exp_id"]:>6}  {r["final_result"]:<4}  {r["domain"]:<16}  score={r.get("outcome_score")}  {r["task"][:40]}')
```

预期输出形如：

```
样例条数: 3
结果分布: {'成功': 1, '部分成功': 1, '失败': 1}
  exp22    成功    external_knowledge  score=0.95  外部代码库收录：psf/requests
  exp89    部分成功  evolution           score=0.52  [好奇心] 探索 particle_physics：尝试将 particle_physics 和 quantum_mec
  exp65    失败    evolution_loop      score=0.1   wgh_loop:solidification
```

时长、`sc` 值等字段因记录而异，不必逐字比对；重点是三条结果类型齐全。

## 2. 归一化与结果字段反推

`experience_memory.py` 的 `normalize_record()` 会补齐缺省字段，`derive_outcome_fields()` 会由 `final_result` 与 `sc_outcome` 反推 `success` / `outcome_score`。等价最小实现（可直接跑，用于理解字段口径）：

```python
import json, pathlib

DEFAULTS = {
    "domain": "general", "tool_used": "", "duration": 0.0,
    "sc_value": 0.0, "sc_outcome": 0.0, "sc_outcome_source": "observed",
    "success": False, "outcome_score": 0.0, "source": "unknown",
}

def derive_outcome_fields(rec):
    """按结果标签推导 success / outcome_score。"""
    label = str(rec.get("final_result", "")).strip()
    sc = float(rec.get("sc_outcome") or 0.0)
    if label == "成功":
        success, score = True, max(0.9, sc)
    elif label == "部分成功":
        success, score = False, min(max(sc, 0.4), 0.85)
    else:
        success, score = False, min(sc, 0.35)
    return success, round(score, 4)

def normalize_record(rec):
    out = dict(DEFAULTS)
    out.update({k: v for k, v in rec.items() if v is not None})
    out["success"], out["outcome_score"] = derive_outcome_fields(rec)
    return out

recs = json.loads(pathlib.Path("samples/experiences_sample.json").read_text(encoding="utf-8"))
for r in map(normalize_record, recs):
    print(r["exp_id"], r["final_result"], "->", r["success"], r["outcome_score"])
```

> 上述阈值仅为演示。`src/experience_memory.py` 中的原始实现还结合 `sc_value`、`external_attribution`、`entropy_regime` 做修正，阅读该文件 `derive_outcome_fields` 函数可看到完整口径。

## 3. 重建经验索引（去重键）

`data/experience_index.json` 未随包提供（生产库 1231 条），其结构是 `{24 位短哈希: exp_id}`。可现场重建：

```python
import hashlib, json, pathlib

def index_key(rec):
    raw = "|".join([str(rec.get("domain", "")), str(rec.get("task", "")), str(rec.get("task_description", ""))])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]

recs = json.loads(pathlib.Path("samples/experiences_sample.json").read_text(encoding="utf-8"))
index = {index_key(r): r["exp_id"] for r in recs}
for k, v in index.items():
    print(k, "->", v)
```

拿到同一任务再次写入时，先查 `index` 是否已存在，即可实现去重（`add_experience` 的判重思路）。

## 4. 读取失败经验（JSONL）

```python
import json, pathlib

rows = [json.loads(line) for line in
        pathlib.Path("samples/failure_experience_sample.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()]
print("失败经验条数:", len(rows))
for r in rows:
    print("-", r["ts"], "|", r["summary"][:60])
    print("   任务首行:", r["task"].splitlines()[0][:60] if r["task"] else "")
```

注意：`task` 字段可能包含多行原文，解析后是含 `\n` 的单个字符串，不要按行再切分 JSONL。

## 5. 读取事实卡片

```python
import pathlib
for p in sorted(pathlib.Path("samples/facts").glob("*.md")):
    text = p.read_text(encoding="utf-8")
    first = next((l for l in text.splitlines() if l.strip()), "")
    print(f"{p.name:22} {len(text):5} bytes  标题: {first}")
```

事实卡片是"对话前加载的既有结论"，用于避免重复检索；命名即主题键。

## 6. 信任门控（trust_guard）口径

`trust_guard.py` 的核心是把连续自评值 `sc` 映射为三档门控：

| 函数 | 作用 |
| --- | --- |
| `clamp01_traced(x)` | 把输入夹到 [0,1]，并记录越界痕迹 |
| `derive_sc_state(rec)` | 由记录推导状态（正常 / 存疑 / 异常） |
| `sc_gate_scale()` / `sc_gate_threshold()` | 读取门控缩放系数与阈值 |
| `sc_stage_target()` | 由 sc 推导所处阶段目标 |
| `validate_sc(rec)` | 校验 sc 字段合法性与一致性 |
| `report_anomaly(...)` | 上报异常（依赖 `backend.core.entropy_bus`） |

最小组装示例（不依赖 backend）：

```python
def clamp01(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if v < 0 else (1.0 if v > 1 else v)

def sc_state(sc, threshold=0.5):
    sc = clamp01(sc)
    if sc >= threshold:
        return "normal"
    return "suspect" if sc >= threshold * 0.5 else "anomaly"

for v in (-1, 0.2, 0.45, 0.9):
    print(v, "->", sc_state(v))
```

## 7. 接回完整工程时怎么用源码

| 想做什么 | 看哪个文件 | 依赖的 backend 模块 |
| --- | --- | --- |
| 经验写入/装载/结果回填/统计 | `experience_memory.py` | `backend.agents.subsystems`、`backend.core.dynamic_mapping`、`backend.core.trust_guard`、`backend.evolution.heredity` |
| 技能与模式分读写 | `cognitive_memory.py` | `backend.core.entropy_bus` |
| 产物校验、轮次状态、Skill 结构 | `cognitive_utils.py` | `backend.core.entropy_bus` |
| 经验回灌（技能表同步/模式蒸馏/召回） | `experience_backflow.py` | `backend`、`backend.evolution.skill_extractor`、`backend.memory.knowledge_graph` |
| 自评门控与异常上报 | `trust_guard.py` | `backend`、`backend.core.entropy_bus` |

`experience_memory.py` 自带 `demo()` 入口，补齐 backend 后可用 `python experience_memory.py demo` 直接观察写入与召回过程。

## 8. 自检

```bash
python verify.py     # 全部通过打印 PASS
```

## 常见问题

- **`ModuleNotFoundError: backend`**：正常现象，本包不含上层工程包，见第 7 节。
- **`experiences_sample.json` 是数组还是对象**：本包为数组；生产版 `experiences.json` 是 `{"experiences": [...], "next_id": N, "updated_at": ...}`，读取时优先取 `data["experiences"]`，取不到再当数组处理。
- **失败经验里出现很长的 `task`**：属正常，原文未截断，仅做了路径脱敏。
