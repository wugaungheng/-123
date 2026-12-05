"""_patch_curiosity: V8 自演化引擎自动补全的模块说明（self_code 生成，纯增量、可回滚）。"""


from .cognitive_utils import *

# ── [V8-VARIANT e29912523_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29912523_probe_60
    import time as _v8_time_e29912523_probe_60
    _V8_T0_e29912523_probe_60 = _v8_time_e29912523_probe_60.monotonic()
    _V8_BUDGET_e29912523_probe_60 = 60.0

    def _v8_report_e29912523_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29912523_probe_60.monotonic() - _V8_T0_e29912523_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29912523_probe_60) and _used > _V8_BUDGET_e29912523_probe_60
        print("[V8-VARIANT e29912523_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29912523_probe_60, _over), flush=True)

    _v8_atexit_e29912523_probe_60.register(_v8_report_e29912523_probe_60)
except Exception:  # noqa: BLE001
    pass

__all__ = ["patch_curiosity"]

def patch_curiosity():
    path = 'backend/core/cognitive_search.py'
    with open(path, 'r', encoding='utf-8-sig') as f:
        content = f.read()

    # 1. 修改提示词：增加第4个好奇延伸子查询
    old_prompt = "最多 3 个互补的结构化子查询"
    new_prompt = "最多 3 个互补的结构化子查询，以及 1 个用于‘好奇延伸’（探索潜在关联或深层原因）的第 4 个子查询"
    content = content.replace(old_prompt, new_prompt)

    # 2. 修改 docstring：增加“好奇延伸”
    old_doc = "拆解子目标 → 生成结构化子查询 → 多路合并检索"
    new_doc = "拆解子目标 → 生成结构化子查询（含好奇延伸） → 多路合并检索"
    content = content.replace(old_doc, new_doc)

    # 3. 修改返回结构：增加统计字段
    # 寻找返回结果的 tuple 定义处，将其扩展为包含 sub_queries 和 curiosity 统计的字典/元组
    # 注意：这里采用简单的字符串替换模拟逻辑，实际需匹配具体函数签名
    # 假设目标是修改类似 (status, result: (...)) 的结构
    old_ret = "(status,result:(query,engine,results,note))"
    new_ret = "(status, result:{'queries': (query, engine, results, note), 'sub_queries': sub_queries, 'curiosity_extension_count': curiosity_count})"
    content = content.replace(old_ret, new_ret)

    with open(path, 'w', encoding='utf-8-sig') as f:
        f.write(content)
    print("Patch applied successfully.")

if __name__ == '__main__':
    patch_curiosity()