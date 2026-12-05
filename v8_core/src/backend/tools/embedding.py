"""工具嵌入管理：将每个工具表示为可学习的嵌入向量（规律指纹）。

从 v7 ToolEmbeddingManager 完整迁移：Gibbs 后验工具嵌入、信息场编码、
规律熵、波函数坍缩选择、结果驱动更新。
"""

from __future__ import annotations

import hashlib
import math
from datetime import datetime
from typing import Optional

import numpy as np
__all__ = ["ToolEmbeddingManager"]


class ToolEmbeddingManager:
    """工具规律化：将每个工具表示为可学习的嵌入向量（规律指纹）"""

    def __init__(self, embedding_dim: int = 256, sigma: float = 1.0):
        self.embedding_dim = embedding_dim
        self.sigma = sigma
        self.tool_embeddings: dict[str, np.ndarray] = {}
        self.tool_history: dict[str, list] = {}
        self._initialized = False
        self._last_phi = None
        self._last_rho = None

    def initialize_embeddings(self, tool_names: list) -> None:
        import torch
        for name in tool_names:
            self.tool_embeddings[name] = torch.randn(self.embedding_dim) * 0.02
            self.tool_history[name] = []
        self._initialized = True

    def encode_query(self, query: str):
        """将查询文本编码为信息场向量 phi"""
        import torch
        hash_val = int(hashlib.md5(query.encode()).hexdigest(), 16)
        np.random.seed(hash_val % 2 ** 32)
        vec = np.random.randn(self.embedding_dim) * 0.1
        np.random.seed()
        return torch.tensor(vec, dtype=torch.float32)

    def compute_rho(self, phi) -> dict:
        """计算 Gibbs 后验概率 rho(tool|phi)。phi 可为查询向量或工具名字符串。"""
        if not self._initialized:
            return {}
        import torch
        if isinstance(phi, str):
            phi = self.encode_query(phi)
        scores = {}
        for name, emb in self.tool_embeddings.items():
            diff = phi - emb.to(phi.device)
            scores[name] = torch.exp(-torch.norm(diff) ** 2 / (2 * self.sigma ** 2))
        total = sum(scores.values())
        if total > 0:
            rho = {name: (scores[name] / total).item() for name in scores}
        else:
            rho = {name: 1.0 / len(scores) for name in scores}
        self._last_phi = phi
        self._last_rho = rho
        return rho

    def compute_entropy(self, rho: dict) -> float:
        entropy = 0.0
        for p in rho.values():
            if p > 0:
                entropy -= p * math.log(p)
        return entropy

    def collapse(self, rho: dict, threshold: float = 0.4) -> Optional[str]:
        if not rho:
            return None
        max_name = max(rho, key=rho.get)
        max_prob = rho[max_name]
        if max_prob > threshold:
            return max_name
        return None

    def update_embedding(self, tool_name: str, phi, result_score: float, lr: float = 0.01) -> None:
        if tool_name not in self.tool_embeddings:
            return
        import torch
        emb = self.tool_embeddings[tool_name]
        diff = phi - emb
        if result_score > 0.5:
            emb = emb + lr * diff
        else:
            emb = emb - lr * diff
        emb = emb / (torch.norm(emb) + 1e-10)
        self.tool_embeddings[tool_name] = emb
        self.tool_history[tool_name].append({
            "phi": emb.detach().cpu().numpy().tolist(),
            "result_score": result_score,
            "timestamp": datetime.now().isoformat(),
        })
        if len(self.tool_history[tool_name]) > 100:
            self.tool_history[tool_name] = self.tool_history[tool_name][-100:]


