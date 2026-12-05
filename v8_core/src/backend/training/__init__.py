"""backend.training：V8 自动微调闭环子包。

闭环链路：数据采集 -> 数据清洗 -> llama-finetune LoRA 微调 -> llama-gguf 合并
          -> 沙箱回归验证 -> 热替换模型 -> 状态记录。
"""
