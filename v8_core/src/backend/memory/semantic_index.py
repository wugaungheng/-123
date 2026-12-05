"""本地语义记忆索引（P0，2026-09-10）。

背景
----
改造前 `memory/knowledge_graph.db` 的 `entities.embedding` 列 241 条全部为 NULL，
检索只能 `name/content LIKE '%q%'` 子串匹配；对话窗口 `MAX_HISTORY_MESSAGES=50`，
跨天长文本记忆实际不存在——换种说法提问就召不回。

本模块用**本地 Ollama** 的 `bge-m3`（1024 维，零 API Key）为实体生成向量，
并提供余弦召回，作为长文本记忆的语义通道；同时由后台线程自动补齐历史 NULL 向量。

降级原则
--------
Ollama 未启动 / 模型缺失 / 请求超时 → 全部静默降级（返回 None 或空列表），
绝不阻塞主对话链路；调用方需自行 fallback 到关键词检索。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import struct
import threading
import time
import urllib.request
from typing import Any, Optional

from .. import config

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------
# 向量编解码（BLOB：float32 小端连续排列）
# --------------------------------------------------------------------------
def vec_to_blob(vec: list[float]) -> bytes:
    """float 列表 -> BLOB。"""
    return struct.pack("<%df" % len(vec), *[float(x) for x in vec])


def blob_to_vec(blob: bytes) -> list[float]:
    """BLOB -> float 列表；非法数据返回空列表。"""
    if not blob:
        return []
    n = len(blob) // 4
    if n <= 0:
        return []
    try:
        return list(struct.unpack("<%df" % n, blob[: n * 4]))
    except struct.error:
        return []


def cosine(a: list[float], b: list[float]) -> float:
    """余弦相似度；任一为空或维度不一致返回 0。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


# --------------------------------------------------------------------------
# Ollama Embedding 客户端
# --------------------------------------------------------------------------
class OllamaEmbedder:
    """调用本地 Ollama `/api/embed` 生成向量（批量）。"""

    def __init__(self, model: Optional[str] = None, url: Optional[str] = None,
                 timeout: Optional[float] = None):
        self.model = model or getattr(config, "EMBED_MODEL", "bge-m3")
        self.url = url or getattr(config, "EMBED_API_URL",
                                  "http://127.0.0.1:11434/api/embed")
        self.timeout = float(timeout or getattr(config, "EMBED_TIMEOUT_S", 60.0))
        # BOOT_OPT（2026-10-12）：可用性探测用短超时（默认 5s），Ollama 无响应时
        # 快速降级本地哈希，不阻塞启动链路；实际 embed 仍用 EMBED_TIMEOUT_S。
        self.probe_timeout = float(getattr(config, "EMBED_PROBE_TIMEOUT_S", 5.0))
        self.dim = 0
        self._probe_ts = 0.0
        self._ok = False
        self._lock = threading.Lock()
        self.last_error = ""

    # ---------------- 可用性探测（60s 内复用结果，避免每轮都打一次） -------------
    def available(self) -> bool:
        now = time.time()
        with self._lock:
            if now - self._probe_ts < 60.0:
                return self._ok
            self._probe_ts = now
        try:
            vecs = self._request(["ping"], timeout=self.probe_timeout)
            self._ok = bool(vecs and vecs[0])
            if self._ok:
                self.dim = len(vecs[0])
        except Exception as exc:  # noqa: BLE001
            self._ok = False
            self.last_error = str(exc)[:200]
        return self._ok

    def _request(self, texts: list[str],
                 timeout: Optional[float] = None) -> list[list[float]]:
        payload = json.dumps({"model": self.model, "input": list(texts)}).encode("utf-8")
        req = urllib.request.Request(
            self.url, data=payload,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=(timeout or self.timeout)) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        vecs = data.get("embeddings")
        if vecs is None and data.get("embedding") is not None:
            vecs = [data["embedding"]]
        if not isinstance(vecs, list) or len(vecs) != len(texts):
            raise ValueError("embedding 返回条数与请求不一致")
        return [list(map(float, v)) for v in vecs]

    def embed(self, texts: list[str]) -> Optional[list[list[float]]]:
        """批量嵌入；失败返回 None（交由调用方降级）。"""
        texts = [t if str(t).strip() else " " for t in texts]
        if not texts:
            return []
        try:
            vecs = self._request(texts)
            if vecs and vecs[0]:
                self.dim = len(vecs[0])
            self._ok = True
            return vecs
        except Exception as exc:  # noqa: BLE001
            self._ok = False
            self.last_error = str(exc)[:200]
            logger.debug("embedding 失败（降级为关键词检索）: %s", exc)
            return None


# --------------------------------------------------------------------------
# 本地 n-gram 哈希嵌入器（P2-2 记忆内聚，2026-09-12）
# --------------------------------------------------------------------------
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")


def _is_cjk(ch: str) -> bool:
    return bool(_CJK_RE.match(ch))


class LocalHashEmbedder:
    """纯本地 n-gram 哈希 TF 嵌入器（零下载 / 零 API Key / 确定性）。

    原理：将文本按「CJK 单字 + 二字 + 三字组合 + 拉丁词 + 单字符」抽取加权
    特征，经 hashing trick 映射到固定维度（默认与 bge-m3 的 1024 对齐，便于
    两通道向量混合余弦）。embed() 永不失败，作为 Ollama 离线时的本地语义兜底，
    让语义检索不再强依赖外部在线服务。
    """

    def __init__(self, dim: Optional[int] = None, model: Optional[str] = None):
        self.dim = int(dim or getattr(config, "LOCAL_EMBED_DIM", 1024) or 1024)
        self.model = model or "local/n-gram-hash"
        self.last_error = ""

    def available(self) -> bool:
        return True

    def _features(self, text: str) -> dict:
        s = re.sub(r"\s+", " ", str(text or "").strip().lower())
        feats: dict = {}
        n = len(s)
        for i, ch in enumerate(s):
            if _is_cjk(ch):
                key = "u:" + ch
                feats[key] = feats.get(key, 0) + 1
                if i + 1 < n and _is_cjk(s[i + 1]):
                    key = "b:" + s[i:i + 2]
                    feats[key] = feats.get(key, 0) + 2
                    if i + 2 < n and _is_cjk(s[i + 2]):
                        key = "t:" + s[i:i + 3]
                        feats[key] = feats.get(key, 0) + 3
            elif ch.isalnum():
                key = "c:" + ch
                feats[key] = feats.get(key, 0) + 1
        for tok in re.findall(r"[a-z0-9]{2,}", s):
            key = "w:" + tok
            feats[key] = feats.get(key, 0) + 2
        return feats

    def embed(self, texts: list[str]) -> list[list[float]]:
        """批量嵌入；返回与输入等长的向量列表，永不返回 None。"""
        texts = [str(t) if str(t).strip() else " " for t in texts]
        out: list[list[float]] = []
        for t in texts:
            vec = [0.0] * self.dim
            for feat, cnt in self._features(t).items():
                h = hashlib.md5(feat.encode("utf-8")).digest()
                idx = int.from_bytes(h[:4], "little") % self.dim
                sign = 1.0 if (int.from_bytes(h[4:6], "little") & 1) else -1.0
                vec[idx] += sign * float(cnt)
            norm = math.sqrt(sum(v * v for v in vec))
            if norm > 0.0:
                inv = 1.0 / norm
                vec = [v * inv for v in vec]
            out.append(vec)
        return out


# --------------------------------------------------------------------------
# OpenAI 兼容 API 嵌入通道（P5-STAGE1：EmbeddingProvider 抽象之一）
# --------------------------------------------------------------------------
class ApiEmbedding:
    """OpenAI 兼容嵌入端点（/embeddings）。

    配置来源（三级回退）：data/llm_providers.json["embed"]（api_base_url /
    api_model / api_key_env）→ ["api"]（base_url / model / key_env）→
    config 常量（API_BASE_URL / API_MODEL / API_KEY_ENV）。仅当
    llm_providers.json["embed"]["provider"] == "api" 时由 EmbedderRegistry 启用，
    失败自动回退本地哈希，绝不阻塞语义检索。
    """

    def __init__(self, model: Optional[str] = None, url: Optional[str] = None,
                 key: Optional[str] = None, timeout: Optional[float] = None):
        self.model = model or str(
            config.provider_cfg("embed", "api_model", "") or
            config.provider_cfg("api", "model", "") or
            getattr(config, "API_MODEL", "deepseek-chat") or "deepseek-chat")
        _base = str(
            config.provider_cfg("embed", "api_base_url", "") or
            config.provider_cfg("api", "base_url", "") or
            getattr(config, "API_BASE_URL", "") or "")
        self.url = url or (_base.rstrip("/") + "/embeddings")
        self.key = key or self._load_key()
        self.timeout = float(timeout or
                             config.provider_cfg("embed", "timeout", 60.0) or
                             getattr(config, "EMBED_TIMEOUT_S", 60.0) or 60.0)
        self.dim = 0
        self._probe_ts = 0.0
        self._ok = False
        self._lock = threading.Lock()
        self.last_error = ""

    def _load_key(self) -> str:
        key_env = str(
            config.provider_cfg("embed", "api_key_env", "") or
            config.provider_cfg("api", "key_env", "") or
            getattr(config, "API_KEY_ENV", "") or "")
        key = os.environ.get(key_env, "") if key_env else ""
        if not key:
            key_file = getattr(config, "API_KEY_FILE", None)
            try:
                if key_file and os.path.isfile(str(key_file)):
                    key = open(key_file, "r", encoding="utf-8").read().strip()
            except Exception:  # noqa: BLE001
                pass
        return key

    # ---------------- 可用性探测（60s 内复用结果） ----------------
    def available(self) -> bool:
        now = time.time()
        with self._lock:
            if now - self._probe_ts < 60.0:
                return self._ok
            self._probe_ts = now
        if not self.key:
            self._ok = False
            self.last_error = "API 嵌入 Key 未配置"
            return False
        try:
            vecs = self._request(["ping"])
            self._ok = bool(vecs and vecs[0])
            if self._ok:
                self.dim = len(vecs[0])
        except Exception as exc:  # noqa: BLE001
            self._ok = False
            self.last_error = str(exc)[:200]
        return self._ok

    def _request(self, texts: list[str]) -> list[list[float]]:
        payload = json.dumps({"model": self.model, "input": list(texts)}).encode("utf-8")
        req = urllib.request.Request(
            self.url, data=payload, method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + self.key})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        items = (data or {}).get("data") or []
        vecs = [it.get("embedding") for it in items]
        if not isinstance(vecs, list) or len(vecs) != len(texts):
            raise ValueError("embedding 返回条数与请求不一致")
        return [list(map(float, v)) for v in vecs]

    def embed(self, texts: list[str]) -> Optional[list[list[float]]]:
        """批量嵌入；失败返回 None（交由调用方降级）。"""
        texts = [t if str(t).strip() else " " for t in texts]
        if not texts:
            return []
        try:
            vecs = self._request(texts)
            if vecs and vecs[0]:
                self.dim = len(vecs[0])
            self._ok = True
            return vecs
        except Exception as exc:  # noqa: BLE001
            self._ok = False
            self.last_error = str(exc)[:200]
            logger.debug("API embedding 失败（降级）: %s", exc)
            return None


class EmbedderRegistry:
    """可插拔嵌入器注册表（P2-2 记忆内聚；P5-STAGE1 增加 API 通道）。

    通道：
      - ollama：本地 Ollama bge-m3（在线时语义质量最高，可配置为一级来源）
      - api   ：OpenAI 兼容嵌入端点（P5-STAGE1：embed.provider == "api" 时启用）
      - local ：LocalHashEmbedder（纯本地，永远可用 —— 离线兜底主用）
    Provider 选择（data/llm_providers.json["embed"]["provider"]，config 兜底 "ollama"）：
      - ollama：沿用原 auto/ollama/local 策略（默认，行为与改造前一致）
      - api   ：优先 API 嵌入通道，失败回退本地哈希
      - local ：强制本地哈希（彻底不依赖外部服务）
    策略（config.MEMORY_EMBED_PRIORITY）：
      - auto  ：Ollama 可用则用 bge-m3，否则本地哈希（默认）
      - local ：强制本地哈希（彻底不依赖外部服务）
      - ollama：优先 bge-m3，不可用时回退本地哈希
    对外暴露与 OllamaEmbedder 兼容的接口（available / embed / model / dim / last_error）。
    """

    def __init__(self):
        self.ollama = OllamaEmbedder()
        self.api = ApiEmbedding()
        self.local = LocalHashEmbedder()
        self.provider = str(config.provider_cfg("embed", "provider", "ollama") or "ollama")
        self.priority = str(getattr(config, "MEMORY_EMBED_PRIORITY", "auto") or "auto")
        self.last_error = ""

    def _resolve(self) -> Any:
        p = self.priority
        prv = self.provider
        try:
            if prv == "api":
                # P5-STAGE1：API 嵌入通道为主，失败回退本地（永不阻塞检索）
                return self.api if self.api.available() else self.local
            if prv == "local":
                return self.local
            if p == "local":
                return self.local
            if p == "ollama":
                return self.ollama if self.ollama.available() else self.local
            if self.ollama.available():  # auto
                return self.ollama
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)[:200]
        return self.local

    @property
    def model(self) -> str:
        return str(getattr(self._resolve(), "model", "local/n-gram-hash"))

    @property
    def dim(self) -> int:
        e = self._resolve()
        return int(getattr(e, "dim", 0) or getattr(config, "LOCAL_EMBED_DIM", 1024))

    def available(self) -> bool:
        # local 通道恒可用 → 语义检索永远可闭环（Ollama 仅作增强）
        return True

    def embed(self, texts: list[str]) -> Optional[list[list[float]]]:
        """当前策略下的嵌入通道；首选通道失败时自动回退本地哈希。"""
        e = self._resolve()
        try:
            vecs = e.embed(texts)
            if vecs is not None:
                return vecs
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(e).__name__}: {str(exc)[:200]}"
            logger.debug("嵌入器 %s 失败，回退本地哈希: %s", type(e).__name__, exc)
        try:
            return self.local.embed(texts)
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)[:200]
            return None


# --------------------------------------------------------------------------
# 后台补向量线程
# --------------------------------------------------------------------------
class SemanticIndexer(threading.Thread):
    """后台守护线程：持续把待补向量的行（entities + memory_entries）补上向量。

    嵌入器默认可插拔注册表：Ollama 在线用 bge-m3，离线自动回退本地哈希嵌入，
    因此补向量永不因外部服务不可用而停滞。存量行会在启动后数分钟内补齐，
    此后新写入的记忆与实体也会被增量补齐。
    """

    def __init__(self, kg: Any, embedder: Optional[EmbedderRegistry] = None,
                 interval: Optional[float] = None):
        super().__init__(name="semantic-indexer", daemon=True)
        self.kg = kg
        self.embedder = embedder or EmbedderRegistry()
        self.interval = float(interval or getattr(
            config, "EMBED_BACKFILL_INTERVAL_S", 5.0))
        self.batch = int(getattr(config, "EMBED_BATCH_SIZE", 16))
        self._stop = threading.Event()
        self.processed = 0
        self.failed_rounds = 0
        self.last_run = 0.0

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> dict:
        return {
            "processed": self.processed,
            "pending": self._pending_count(),
            "model": getattr(self.embedder, "model", ""),
            "dim": int(getattr(self.embedder, "dim", 0) or 0),
            "available": self.embedder.available(),
            "last_error": getattr(self.embedder, "last_error", "") or "",
        }

    def _pending_count(self) -> int:
        try:
            return int(self.kg.count_pending_embeddings_all())
        except Exception:  # noqa: BLE001
            return -1

    def run(self) -> None:  # noqa: D401
        # 先等主程序起来（GUI 初始化期间不要抢资源）
        if self._stop.wait(8.0):
            return
        while not self._stop.is_set():
            try:
                rows = self.kg.fetch_pending_embeddings_all(limit=self.batch)
            except Exception as exc:  # noqa: BLE001
                logger.debug("查询待补向量失败: %s", exc)
                rows = []
            if not rows:
                self._stop.wait(self.interval)
                continue
            # 注册表 local 通道恒可用：embed() 即使首选失败也会回退本地哈希，
            # 这里不再依赖 ollama.available() 做退避，避免外部服务缺失导致补向量停滞。
            items = [(tab, rid, str(txt or "")[:2000]) for (tab, rid, txt) in rows]
            texts = [it[2] for it in items]
            vecs = self.embedder.embed(texts)
            if not vecs:
                self.failed_rounds += 1
                if self._stop.wait(30.0):
                    break
                continue
            ok = 0
            for (tab, rid, _txt), vec in zip(items, vecs):
                try:
                    self.kg.update_embedding_row(tab, rid, vec_to_blob(vec))
                    ok += 1
                except Exception as exc:  # noqa: BLE001
                    logger.debug("写入向量失败 %s id=%s: %s", tab, rid, exc)
            self.processed += ok
            self.last_run = time.time()
            if ok == 0 and self._stop.wait(self.interval):
                break
        logger.info("语义索引线程退出（累计补向量 %d 条）", self.processed)


class MemoryMaintainer(threading.Thread):
    """记忆维护线程（P2-2 记忆内聚，2026-09-12）。

    周期性执行 knowledge_graph.maintain()（去重相近条目 / 衰减旧记忆权重 /
    超期沉淀归档），保持主检索库精简、可维护。

    P4-b（2026-09-26）：周期与 maintain() 行为不变，仅在每轮末尾追加一次
    memory_evolution.tick()（空闲演化调度骨架，总闸默认关闭时零副作用）。
    """

    def __init__(self, kg: Any, interval: Optional[float] = None):
        super().__init__(name="memory-maintainer", daemon=True)
        self.kg = kg
        self.interval = float(interval or getattr(
            config, "MEMORY_MAINTAIN_INTERVAL_S", 3600.0))
        self._stop = threading.Event()
        self.last_summary: dict = {}
        self.last_error = ""
        # P4-b 观测字段：上一轮空闲演化返回体 / 时间戳（默认关时恒为空、0）
        self.last_evolution: dict = {}
        self.last_evolution_at = 0.0

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        if self._stop.wait(10.0):
            return
        while not self._stop.is_set():
            try:
                self.last_summary = self.kg.maintain() or {}
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)[:200]
                logger.debug("记忆维护失败: %s", exc)
            # P4-b：既有周期末尾追加一次空闲演化 tick。总闸关闭（默认）时
            # 连模块都不导入，保证默认行为与改造前一致；不影响 maintain()
            # 的周期与返回体。
            if getattr(config, "MEMORY_P4_ENABLED", False):
                try:
                    from . import memory_evolution
                    evo = memory_evolution.tick(self.kg, source="memory-maintainer")
                    self.last_evolution = evo or {}
                    if not evo.get("skipped"):
                        self.last_evolution_at = time.time()
                except Exception as exc:  # noqa: BLE001
                    self.last_evolution = {"error": str(exc)[:200]}
                    logger.debug("P4-b 空闲演化调度失败: %s", exc)
            if self._stop.wait(self.interval):
                break


# --------------------------------------------------------------------------
# P1-4 ANN 检索（2026-09-15）：随机投影 LSH 聚类倒排（纯标准库 + numpy）
# --------------------------------------------------------------------------
class LSHIndex:
    """余弦相似度的随机投影 LSH 倒排索引（近似最近邻，ANN）。

    设计（对齐 P1-4 约束：万级条目检索 <100ms，纯标准库 + numpy，零新依赖）：
      1. 投影：随机高斯矩阵 P ∈ R^{n_bits x dim}，签名 = sign(q · Pᵀ) ∈ {0,1}^n_bits；
         随机投影保序期望上对应余弦相似度（余弦距离 → 符号位海明距离），
         适合稠密嵌入（bge-m3 / n-gram 哈希）的近似近邻粗筛。
      2. 桶号：签名比特串转 int → 桶号；同桶向量为候选。
      3. 邻居扩展：查询时翻转 1..neighbor 个比特得到相邻桶，弥补投影碰撞损失。
      4. 精排：候选集交给调用方做与旧版一致的完整余弦打分（保序、保质量过滤），
         因此本类只负责"缩小候选范围"，不改变打分/排序语义。
      5. 兜底：候选不足 MEMORY_ANN_MIN_CANDIDATES 时调用方降级全量扫描，
         小库/冷启动召回与旧版完全一致。
    签名稳定性：numpy 确定性种子生成投影矩阵，同库同参数结果可复现。
    """

    def __init__(self, n_bits: int = 10, neighbor: int = 1,
                 n_tables: int = 2, seed: int = 42):
        self.n_bits = max(4, int(n_bits))
        self.neighbor = max(0, int(neighbor))
        self.n_tables = max(1, int(n_tables))
        self.seed = int(seed)
        self.dim = 0
        self._Ps: list = []  # 每表一个随机高斯投影矩阵 (n_bits, dim)
        self._buckets: list = [{} for _ in range(self.n_tables)]  # 每表一个 桶号 -> [(row_key, vec)]
        self._row_keys: dict[int, list] = {}  # row_key -> 各表桶号（删除/更新时反查）
        self._next_key = 0

    def _ensure_matrix(self, dim: int) -> None:
        if self._Ps and self.dim == dim:
            return
        import numpy as np
        rng = np.random.RandomState(self.seed)
        self._Ps = [rng.randn(self.n_bits, dim).astype(np.float32)
                    for _ in range(self.n_tables)]
        self.dim = dim

    def _hash_vec(self, vec: list[float]) -> tuple:
        """向量 -> 各表桶号 tuple（长度 n_tables）。"""
        import numpy as np
        if not vec:
            return tuple([0] * self.n_tables)
        v = np.asarray(vec, dtype=np.float32)
        self._ensure_matrix(v.shape[0])
        out = []
        for P in self._Ps:
            proj = P @ v  # (n_bits,)
            bits = (proj > 0.0).astype(np.uint8)
            h = 0
            for b in bits.tolist():
                h = (h << 1) | int(b)
            out.append(h)
        return tuple(out)

    def add(self, vec: list[float]) -> int:
        """加入一条向量（写入全部表），返回 row_key（调用方持有，用于删除/重建）。"""
        key = self._next_key
        self._next_key += 1
        hashes = self._hash_vec(vec)
        for t in range(self.n_tables):
            self._buckets[t].setdefault(hashes[t], []).append((key, vec))
        self._row_keys[key] = list(hashes)
        return key

    def neighbor_buckets(self, h: int, radius: Optional[int] = None) -> set[int]:
        """自身桶 + 海明距离 <= radius 的相邻桶（多距离翻转，逐层生效）。

        P1-4（2026-09-15）修复：原实现内层循环未随 dist 变化，neighbor>1
        时实际只翻转 1 位；现用 itertools.combinations 生成 dist 位翻转组合，
        neighbor=2 时覆盖 C(n,2)+C(n,1)+1 个桶，显著提升高维余弦近邻召回。
        """
        import itertools
        r = self.neighbor if radius is None else radius
        out = {h}
        if r > 0 and self.n_bits < 63:
            max_flip = min(r, self.n_bits)
            for dist in range(1, max_flip + 1):
                for combo in itertools.combinations(range(self.n_bits), dist):
                    mask = 0
                    for p in combo:
                        mask |= (1 << p)
                    out.add(h ^ mask)
        return out

    def query(self, vec: list[float], max_candidates: int = 512,
              min_candidates: int = 24, max_expand: int = 2) -> list:
        """粗筛：返回候选 row_key 列表（按桶序，不精排）。

        max_candidates：候选硬上限（防桶过载）；min_candidates：候选不足
        时返回空列表，由调用方决定是否降级全量扫描。
        P1-4（2026-09-15）：候选不足 min_candidates 时自动扩展汉明半径
        （最多 max_expand 层），降低小库/稀疏桶场景下无谓的全量降级。
        """
        h = self._hash_vec(vec)  # tuple（每表一个桶号）
        radius = self.neighbor
        for _ in range(max_expand + 1):
            cands: list = []
            seen: set = set()
            for t in range(self.n_tables):
                for bh in self.neighbor_buckets(h[t], radius):
                    for key, _vec in self._buckets[t].get(bh, []):
                        if key in seen:
                            continue
                        seen.add(key)
                        cands.append(key)
                        if len(cands) >= max_candidates:
                            return cands
            if len(cands) >= min_candidates or radius >= self.n_bits - 1:
                return cands
            radius += 1
        return cands

    def clear(self) -> None:
        self._buckets = [{} for _ in range(self.n_tables)]
        self._row_keys.clear()
        self._next_key = 0
        self._Ps = []
        self.dim = 0


__all__ = ["OllamaEmbedder", "LocalHashEmbedder", "EmbedderRegistry",
           "SemanticIndexer", "MemoryMaintainer", "LSHIndex",
           "vec_to_blob", "blob_to_vec", "cosine"]
