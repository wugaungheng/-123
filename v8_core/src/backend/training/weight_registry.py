"""权重登记与 RSI 闭环回填（W4）。

职责：
1. ``register_weight`` —— 把真实训练产出的权重文件（GGUF / LoRA adapter）登记进
   ``data/wgh_artifacts_registry.json`` 的 nodes，字段包含真实的 loss、来源 patch/脚本、
   熵值、训练参数、文件大小、sha256、工具链，供后续轮次读取。
2. ``record_effect`` —— 部署后效果回填（loss / ppl / 验证结果），写回同一节点，
   形成「权重产出 → 部署 → 效果回填 → 指导下一轮」的真实闭环。
3. ``latest_real_loss`` —— 下一轮训练的 loss 读取入口（绝不返回占位值）。

硬约束：无允许清单、无例外、无人工审核分支；登记只做真实性校验（文件存在 + 大小>0 +
sha256 可算），校验不通过的条目拒绝登记并返回明确原因，不会静默跳过。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Optional
__all__ = ["sha256_of", "register_weight", "mark_deployed", "record_effect", "latest_real_loss", "list_weights"]

logger = logging.getLogger("ire_agi.weight_registry")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
REGISTRY = DATA_DIR / "wgh_artifacts_registry.json"
DEPLOY_LOG = PROJECT_ROOT / "backend" / "evolution" / "deploy_log.json"


def _now() -> str:
    t = time.localtime()
    return (f"{t.tm_year}-{t.tm_mon:02d}-{t.tm_mday:02d} "
            f"{t.tm_hour:02d}:{t.tm_min:02d}:{t.tm_sec:02d}")


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_registry() -> dict:
    """读取 registry，兼容 nodes 为 list（生产真实格式）或 dict。

    [RSI-W4 2026-11-04] 生产 data/wgh_artifacts_registry.json 的 nodes 是 list
    （378 条节点，其中存在同一 artifact_id 的多次历史记录，唯一 id 仅 264 个）。
    因此严禁按 id 建索引回写——那会丢 112 条历史节点。此处保持原始容器形态，
    仅提供查找/原位更新/追加三类操作。
    """
    if not REGISTRY.is_file():
        return {"schema_version": 1, "nodes": []}
    try:
        data = json.loads(REGISTRY.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"registry 无法解析: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("registry 结构异常：顶层不是对象")
    nodes = data.get("nodes")
    if nodes is None:
        data["nodes"] = []
    elif not isinstance(nodes, (list, dict)):
        raise RuntimeError(f"registry 结构异常：nodes 类型={type(nodes).__name__}")
    return data


def _save_registry(data: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = REGISTRY.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, REGISTRY)


def _iter_nodes(data: dict):
    nodes = data.get("nodes") or []
    it = nodes.values() if isinstance(nodes, dict) else nodes
    for n in it:
        if isinstance(n, dict):
            yield n


def _find_node(data: dict, artifact_id: str) -> Optional[dict]:
    """按 id 找最新一条节点（list 场景下取最后一条）。"""
    hit = None
    for n in _iter_nodes(data):
        if str(n.get("artifact_id")) == str(artifact_id):
            hit = n
    return hit


def _upsert_node(data: dict, artifact_id: str, node: dict) -> None:
    """原位更新（保留历史位置与条数）或追加，绝不重建容器、绝不按 id 去重。"""
    nodes = data.setdefault("nodes", [])
    if isinstance(nodes, dict):
        nodes[artifact_id] = node
        return
    for i, n in enumerate(nodes):
        if isinstance(n, dict) and str(n.get("artifact_id")) == str(artifact_id):
            nodes[i] = node
            return
    nodes.append(node)


def _real_file_check(path: Path) -> tuple[bool, str]:
    """真实性校验：必须存在、是文件、大小 > 0（拒绝 597B 级占位）。"""
    if not path.exists():
        return False, f"文件不存在: {path}"
    if not path.is_file():
        return False, f"不是文件: {path}"
    size = path.stat().st_size
    if size <= 0:
        return False, f"文件大小为 0: {path}"
    if size < 1024:
        return False, f"文件过小疑似占位({size}B): {path}"
    return True, f"ok({size}B)"


def register_weight(
    artifact_id: str,
    weight_path: str | Path,
    *,
    loss: Optional[float] = None,
    loss_history: Optional[list] = None,
    entropy: Optional[float] = None,
    train_params: Optional[dict] = None,
    source: Optional[dict] = None,
    tool: Optional[str] = None,
    base_model: Optional[str] = None,
    adapter_path: Optional[str | Path] = None,
    merged_path: Optional[str | Path] = None,
    extra: Optional[dict] = None,
    deploy: bool = True,
) -> dict:
    """登记一个真实权重。返回节点内容；校验失败抛 ValueError（不静默跳过）。"""
    wpath = Path(weight_path)
    ok, why = _real_file_check(wpath)
    if not ok:
        raise ValueError(f"权重未通过真实性校验: {why}")

    node: dict[str, Any] = {
        "artifact_id": artifact_id,
        "artifact_type": "weights",
        "version": 1,
        "parent_artifact_id": None,
        "generated_by": "self_finetune.real_train",
        "created_at": _now(),
        "status": "pending",
        "archive_dir": "",
        "weight_path": str(wpath),
        "weight_size": wpath.stat().st_size,
        "weight_sha256": sha256_of(wpath),
        "base_model": base_model,
        "tool": tool,
        "train_loss": loss,
        "best_loss": loss,
        "loss_history": list(loss_history or []),
        "entropy": entropy,
        "train_params": dict(train_params or {}),
        "source": (dict(source) if isinstance(source, dict)
                   else {"path": str(source)}) if source else {},
    }
    if adapter_path:
        ap = Path(adapter_path)
        node["adapter_path"] = str(ap)
        node["adapter_size"] = ap.stat().st_size if ap.is_file() else None
        node["adapter_sha256"] = sha256_of(ap) if ap.is_file() else None
    if merged_path:
        node["merged_path"] = str(merged_path)
    if extra:
        node.update(extra)

    data = _load_registry()
    _upsert_node(data, artifact_id, node)
    _save_registry(data)
    logger.info("权重已登记: %s (%s)", artifact_id, node["weight_path"])

    if deploy:
        node = mark_deployed(artifact_id)
    return node


def mark_deployed(artifact_id: str, deploy_log: bool = True,
                  real_deploy: bool = False) -> dict:
    """登记即部署：写入 deployed 状态并追加 deploy_log（真实副作用）。"""
    data = _load_registry()
    node = _find_node(data, artifact_id)
    if not isinstance(node, dict):
        raise ValueError(f"未登记: {artifact_id}")
    node["status"] = "deployed"
    node["deployed_at"] = _now()
    _save_registry(data)
    if deploy_log:
        # [FIX 2026-11-13] 原实现裸 append 单行对象到 JSON 数组文件，使 deploy_log.json
        # 失去合法 JSON 结构（下游 server.py 解析失败→部署成功率恒空）。改为恢复+原子写数组。
        try:
            append_deploy_log({"ts": _now(), "artifact_id": artifact_id,
                               "weight_path": node.get("weight_path"),
                               "sha256": node.get("weight_sha256"),
                               "by": "weight_registry.auto_deploy"})
        except Exception as exc:  # noqa: BLE001
            logger.warning("deploy_log 写入失败: %s", exc)
    # [DEPLOY 2026-11-13] 真实部署挂钩：real_deploy=True 才 ollama create + 评测 + 切换 + 回填。
    # 默认 False 保持旧语义（仅状态与留痕），避免既有调用方被动触发 GB 级模型导入。
    if real_deploy:
        outcome = {"status": "skipped",
                   "reason": "节点无 .gguf 产物（adapter/algg 不参与 ollama 部署）"}
        gguf = node.get("merged_path") or node.get("weight_path")
        if gguf and str(gguf).lower().endswith(".gguf"):
            try:
                from . import deploy_ollama as _dep
                res = _dep.deploy_and_record(artifact_id, gguf)
                outcome = {k: res.get(k) for k in ("status", "model", "reason", "gate")}
            except Exception as exc:  # noqa: BLE001
                logger.warning("真实部署失败（不静默）: %s", exc)
                outcome = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
        try:
            data = _load_registry()
            n2 = _find_node(data, artifact_id)
            if isinstance(n2, dict):
                n2["deploy_result"] = outcome
                _save_registry(data)
            node["deploy_result"] = outcome
        except Exception as exc:  # noqa: BLE001
            logger.warning("回写 deploy_result 失败: %s", exc)
    return node


def _recover_deploy_records(text: str) -> list:
    """从历史 deploy_log 中尽量恢复全部记录。

    背景：mark_deployed 长期用裸 append 往「JSON 数组」文件尾部追加单行对象，
    导致 deploy_log.json 早已不是合法 JSON（下游 server.py 的 _read_json_file
    解析失败后退化为 {}，"部署成功率"因此恒为空）。这里用 raw_decode 顺序扫描，
    既能吃下原数组元素，也能吃下历史追加的裸行。
    """
    dec = json.JSONDecoder()
    out: list = []
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i] in " \t\r\n,[]":
            i += 1
        if i >= n:
            break
        try:
            obj, end = dec.raw_decode(text, i)
        except Exception:  # noqa: BLE001
            nxt = text.find("\n", i)
            if nxt < 0:
                break
            i = nxt + 1
            continue
        if isinstance(obj, list):
            out.extend([x for x in obj if isinstance(x, dict)])
        elif isinstance(obj, dict):
            out.append(obj)
        i = end
    return out


def append_deploy_log(rec: dict, max_keep: int = 4000) -> dict:
    """追加一条部署留痕并保持文件为合法 JSON 数组（原子写）。"""
    path = Path(DEPLOY_LOG)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        records: list = []
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            try:
                loaded = json.loads(text or "[]")
                records = loaded if isinstance(loaded, list) else [loaded]
            except Exception:  # noqa: BLE001
                records = _recover_deploy_records(text)
        records.append(rec)
        if len(records) > max_keep:
            records = records[-max_keep:]
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(path))
        return {"ok": True, "count": len(records)}
    except Exception as exc:  # noqa: BLE001
        logger.warning("deploy_log 写入失败（不静默）: %s", exc)
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def record_effect(artifact_id: str, effect: dict, guidance: Optional[dict] = None) -> dict:
    """效果回填：把部署后的真实评估结果写回节点（闭环上行的关键一环）。"""
    data = _load_registry()
    node = _find_node(data, artifact_id)
    if not isinstance(node, dict):
        raise ValueError(f"未登记: {artifact_id}")
    effects = node.get("effects") if isinstance(node.get("effects"), list) else []
    rec = {"ts": _now(), **dict(effect or {})}
    effects.append(rec)
    node["effects"] = effects

    for _k in ("ppl", "eval_loss", "val_loss", "train_loss"):
        if rec.get(_k) is not None:
            node["last_eval_loss"] = rec.get(_k)
            break
    if rec.get("loss") is not None:
        node["last_eval_loss"] = rec.get("loss")
    node["last_eval_at"] = rec["ts"]
    if guidance:
        node["next_round_guidance"] = dict(guidance)
    if node.get("status") in ("pending", "deployed"):
        node["status"] = "validated"
    _upsert_node(data, artifact_id, node)
    _save_registry(data)
    logger.info("效果已回填: %s", artifact_id)
    return node


def latest_real_loss() -> Optional[float]:
    """下一轮训练的 loss 读取入口：返回最近一次真实 loss（非占位）。"""
    try:
        from backend.training import entropy_train_params as _etp
        return _etp.latest_previous_loss()
    except Exception:  # noqa: BLE001
        return None


def list_weights() -> list[dict]:
    data = _load_registry()
    out = []
    for node in _iter_nodes(data):
        if str(node.get("artifact_type", "")).startswith("weights"):
            out.append(node)
    out.sort(key=lambda n: str(n.get("created_at") or ""))
    return out


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    ws = list_weights()
    print(json.dumps({"n_weights": len(ws),
                      "weights": [{k: w.get(k) for k in
                                   ("artifact_id", "weight_path", "weight_size",
                                    "train_loss", "entropy", "status", "last_eval_loss")}
                                  for w in ws]},
                     ensure_ascii=False, indent=2))
