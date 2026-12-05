"""MCTS 规律探索：基于规律空间分数生成候选路径并择优。

从 v7 _mcts_generate_candidates/_mcts_score_path/get_law_scores 迁移。
"""

from __future__ import annotations


from typing import Any, Callable, Optional
__all__ = ["MCTSPlanner"]


class MCTSPlanner:
    """蒙特卡洛树搜索规律规划器：在候选工具/步骤路径中搜索最优序列。"""

    def __init__(self, max_depth: int = 5, n_simulations: int = 10,
                 exploration_weight: float = 1.0):
        self.max_depth = max_depth
        self.n_simulations = n_simulations
        self.exploration_weight = exploration_weight

    def generate_candidates(self, actions: list, depth: Optional[int] = None) -> list[list]:
        """生成候选路径：对每个动作递归扩展直到最大深度。"""
        depth = self.max_depth if depth is None else depth
        candidates: list[list] = []
        if depth <= 0:
            return [[]]
        for act in actions:
            for tail in self.generate_candidates(actions, depth - 1):
                candidates.append([act] + tail)
        return candidates

    def score_path(self, path: list, scorer: Callable, context: Optional[dict] = None) -> float:
        """评估路径奖励：逐动作打分并衰减累计。"""
        total = 0.0
        discount = 1.0
        for act in path:
            try:
                score = scorer(act, context or {})
            except Exception:
                score = 0.0
            total += discount * score
            discount *= 0.9
        return total

    def plan(self, actions: list, scorer: Callable, context: Optional[dict] = None,
             top_k: int = 3) -> list[dict]:
        """搜索最优路径，返回按奖励排序的候选列表。"""
        candidates = self.generate_candidates(actions, min(self.max_depth, 3))
        scored = []
        for path in candidates:
            if not path:
                continue
            reward = self.score_path(path, scorer, context)
            scored.append({"path": path, "reward": round(reward, 4)})
        scored.sort(key=lambda x: x["reward"], reverse=True)
        return scored[:top_k]

