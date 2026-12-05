"""weight_learner: self_code 生成的模块说明（V8 self_code 直改演示，非核心链路）。"""

__all__ = ["EngineWeightLearner"]

class EngineWeightLearner:
    def __init__(self, n_engines=3, lr=0.1):
        self.n = n_engines
        self.lr = lr
        self.weights = [1.0 / n_engines] * n_engines
        self.c_hat = 0.0
        self.t = 0

    def update(self, rewards):
        self.t += 1
        decay = 1.0 / self.t
        for i, r in enumerate(rewards):
            self.weights[i] += self.lr * decay * (r - self.weights[i])
        s = sum(self.weights) or 1.0
        self.weights = [w / s for w in self.weights]
        return self.weights
