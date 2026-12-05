"""gui_evo_mixin: V8 自演化引擎自动补全的模块说明（self_code 生成，纯增量、可回滚）。"""
# desktop_gui_parts/gui_evo_mixin.py —— P2-1 拆分产物：MainGUI EvoTabMixin 职责方法（原样迁出，不改业务逻辑）
from __future__ import annotations

from desktop_gui_parts.common import *  # noqa: F401,F403
from desktop_gui_parts.common import (  # noqa: F401  [2026-10-17] star-import skips underscore names; without this T3 gate NameError kills thread
    _AUTO_EVO_AUDIT_PERSIST_TOOLS,
    _AUTO_EVO_AUDIT_SANDBOX_TOOLS,
)
__all__ = ["EvoTabMixin"]


def _cap_state_score(status) -> float:
    """能力状态 -> 连续通过度 [0,1]（P0）。

    已知状态给锚点值，未知 / 新增状态名返中性 0.5（落 indeterminate，
    既不判失败也不判通过），保证能力矩阵对未知状态自动容纳。
    """
    text = str(status if status is not None else "").strip().lower()
    table = {"pass": 0.95, "passed": 0.95, "ok": 0.92, "success": 0.92,
             "done": 0.9, "wired": 0.9, "active": 0.88,
             "indeterminate": 0.5, "unknown": 0.5, "pending": 0.48,
             "partial": 0.55, "degraded": 0.42, "skip": 0.5, "skipped": 0.5,
             "fail": 0.1, "failed": 0.1, "error": 0.08, "broken": 0.05,
             "--": 0.5}
    return table.get(text, 0.5)


class EvoTabMixin:
    def _build_evo_tab(self, parent: ttk.Frame):
        # 布局（2026-10-16 三改）：WIE 轮次块置顶（简洁单行），WIE-AGI 状态块
        # （含能力矩阵 C-1..C-8 三态摘要 + 蒸馏/熵/涌现明细）置于其下，
        # 能力矩阵文本框高度按内容自适应，确保完整显示不溢出；演化日志区最下方。
        # WIE-AGI 数据源：sandbox/wie_agi/reports/wie_agi_report.json，
        # 随 _schedule_wie_status_refresh 轮询。
        # P7-WIE（2026-10-12）：演化监控 Tab 展示 WIE cycle 统计（cycles.jsonl 最新轮次/时间）
        self.wie_status_lbl = ttk.Label(parent, text="WIE 轮次: --", foreground="#1565c0")
        self.wie_status_lbl.pack(fill="x", padx=4, pady=(2, 0))
        self._refresh_wie_status()
        # WIE-AGI 接入（2026-10-16）：演化监控 Tab 展示 wie_agi 状态
        # 2026-10-16 四改：状态行改用 tk.Label + 动态 wraplength，长文本自动折行
        # 不超区；按 " | " 分段换行提升可读性
        self.wie_agi_status_lbl = tk.Label(
            parent, text="WIE-AGI: 未运行", fg="#8e24aa",
            justify="left", anchor="w", font=("Microsoft YaHei UI", 9))
        self.wie_agi_status_lbl.pack(fill="x", padx=4, pady=(4, 0))
        self.wie_agi_status_lbl.bind(
            "<Configure>",
            lambda e: self.wie_agi_status_lbl.config(wraplength=e.width - 8))
        _cap_frame = ttk.Frame(parent)
        _cap_frame.pack(fill="x", padx=4, pady=(0, 0))
        self.wie_agi_cap_txt = tk.Text(
            _cap_frame, height=5, wrap="word", font=("Consolas", 9),
            bg="#1a1a2e", fg="#ffd54f", relief="flat")
        _cap_scroll = ttk.Scrollbar(_cap_frame,
                                    command=self.wie_agi_cap_txt.yview)
        self.wie_agi_cap_txt.configure(yscrollcommand=_cap_scroll.set)
        _cap_scroll.pack(side="right", fill="y")
        self.wie_agi_cap_txt.pack(side="left", fill="both", expand=True)
        # [P2-WIE-20261024] WIE-AGI 报告中文解读区（随 10s 轮询刷新）
        self.wie_agi_insight_lbl = tk.Label(
            parent, text="WIE-AGI 解读: --", fg="#43a047",
            justify="left", anchor="w", font=("Microsoft YaHei UI", 9),
            wraplength=680)
        self.wie_agi_insight_lbl.pack(fill="x", padx=4, pady=(2, 0))
        self._refresh_wie_agi_status()
        # 演化监控（v7 深色终端风格）——置于最下方，占剩余空间
        self.evo_log = tk.Text(parent, wrap="word", font=("Consolas", 10),
                               bg="#1a1a2e", fg="#00ff88", height=30)
        evo_scroll = ttk.Scrollbar(parent, command=self.evo_log.yview)
        self.evo_log.configure(yscrollcommand=evo_scroll.set)
        evo_scroll.pack(side="right", fill="y")
        self.evo_log.pack(fill="both", expand=True)
        self.evo_text = self.evo_log  # 兼容后端引用
        self._append_log(self.evo_log, "演化监控就绪。点击左侧「开始演化」或「启动自主演化引擎」。\n")
        self._schedule_wie_status_refresh()


    def _schedule_wie_status_refresh(self):
        try:
            self.root.after(10000, self._schedule_wie_status_refresh)
            self._refresh_wie_status()
            self._refresh_wie_agi_status()
            self._ensure_wie_agi_report_fresh()
        except Exception:  # noqa: BLE001 —— 窗口销毁后定时器失效属正常
            pass


    def _build_wie_agi_insight(self, data: dict) -> str:
        """[P2-WIE-20261024] 从报告 JSON 关键字段动态生成中文解读（随 10s 轮询刷新）。"""
        try:
            import datetime as _dt
            _parts: list[str] = ["WIE-AGI 解读: "]
            _agent = data.get("agent", "--")
            _mtime = "--"
            _f = Path(_WIE_AGI_REPORT_PATH)
            if _f.exists():
                _mtime = _dt.datetime.fromtimestamp(
                    _f.stat().st_mtime).strftime("%m-%d %H:%M")
            _parts.append(f"[{_agent} · {_mtime}]")
            _caps = data.get("capabilities", {}) or {}
            _order = _get_wie_capability_order(list(_caps.keys()))
            _unwired = _get_wie_unwired_capabilities()
            _pass = _fail = _indet = 0
            _unknown_states = {}
            for _k in _order:
                _c = _caps.get(_k, {})
                if _k in _unwired:
                    continue
                _st = _c.get("status", "--")
                # [P0] 三态归属改由连续通过度判定：未知/新增状态自动落 indeterminate，
                # 不再静默丢弃，并留痕原始状态分布。
                _sc_s = _cap_state_score(_st)
                if _sc_s >= 0.62:
                    _pass += 1
                elif _sc_s >= 0.38:
                    _indet += 1
                else:
                    _fail += 1
                _unknown_states[str(_st)] = int(_unknown_states.get(str(_st), 0)) + 1
            _parts.append(f"能力矩阵 pass={_pass} fail={_fail} indeterminate={_indet}")
            _sc = data.get("three_channel", {}).get("S_c")
            if _sc is None:
                _sc = data.get("R_star")
            if _sc is not None:
                try:
                    _parts.append(f"S_c(感知熵)={float(_sc):.4f}")
                except Exception:
                    pass
            _seq = data.get("sequence_task", {}) or {}
            if _seq.get("in_emergence_band") is not None:
                _parts.append("涌现带=" + ("进入" if _seq.get("in_emergence_band") else "未进入"))
            _trj = data.get("trajectory", {}) or {}
            _steps = _trj.get("steps") or []
            if isinstance(_steps, list) and _steps:
                _parts.append(f"轨迹步骤 {len(_steps)} 步")
            _sm = data.get("self_model_task", {}) or {}
            if _sm.get("memory_size") is not None:
                _parts.append(f"自模型记忆 {_sm.get('memory_size')}")
            _bound = data.get("epistemic_boundary", {}) or {}
            _bmark = _bound.get("mark")
            if _bmark:
                _parts.append(f"认知边界 {_bmark}")
            _sugg = data.get("suggestions") or data.get("recommendations")
            if _sugg:
                _parts.append(f"建议 {str(_sugg)[:60]}")
            _txt = " | ".join(_parts)
            if len(_txt) > 220:
                _txt = _txt[:218] + "..."
            return _txt
        except Exception:  # noqa: BLE001
            return "WIE-AGI 解读: 暂不可用"


    def _ensure_wie_agi_report_fresh(self):
        """[P2-WIE-20261024] 报告自动刷新：引擎未运行且报告缺失/陈旧(>30min)时
        后台补跑一次 run_smoke 落盘（防抖），随后刷新展示。"""
        if getattr(self, "_auto_evo_running", False):
            return
        if getattr(self, "_wie_agi_refreshing", False):
            return
        try:
            _f = Path(_WIE_AGI_REPORT_PATH)
            _need = not _f.exists()
            if not _need and _f.exists():
                try:
                    _need = (time.time() - _f.stat().st_mtime) > 1800.0
                except Exception:
                    _need = False
            if not _need:
                return
            self._wie_agi_refreshing = True

            def _job() -> None:
                try:
                    _wie_mod = _load_wie_agi_core()
                    _raw = _wie_mod.run_smoke()
                    if _raw:
                        _write_wie_agi_report(_raw)
                except Exception as exc:  # noqa: BLE001 —— 补写失败仅记日志降级
                    _log_gui_diag(f"[P2-WIE] 报告自动补写失败(降级): {exc!r}")
                finally:
                    self._wie_agi_refreshing = False
                    try:
                        self.root.after(0, self._refresh_wie_agi_status)
                    except Exception:
                        pass

            threading.Thread(target=_job, daemon=True).start()
        except Exception:  # noqa: BLE001 —— 调度异常不阻断轮询
            pass


    def _on_evolve_once(self):
        try:
            epochs = int(self.spin_epochs.get())
        except ValueError:
            epochs = 5
        contra = float(self.scale_contra.get())
        self.lbl_loss.config(text="损失: 计算中…")
        threading.Thread(target=self._evolve_worker, args=(epochs, contra, False),
                         daemon=True).start()



    def _curiosity_generate_tasks(self) -> None:
        """好奇心引擎自动检查（演化循环每 5 轮调用）。

        队列未饱和时，按真实 S_c 与已覆盖域生成探索目标，转成真实
        code_exec 探索任务投入 pending_external_tasks，供演化循环第2步消费。
        """
        try:
            sc = float(self.evo.last_metrics.get("S_c", 0.0) or 0.0)
        except Exception:  # noqa: BLE001
            sc = 0.0
        if sc <= 0.0:
            # P0.5：去掉 max(...,0.1) 假值兜底；读不到就是 0，由调用方按真实值决策
            try:
                sc = float(self.core.entropy.value)
            except Exception:  # noqa: BLE001
                sc = 0.0
        try:
            queue_sz = len(self.pending_external_tasks) + self.goal_list.size()
        except Exception:  # noqa: BLE001
            queue_sz = len(self.pending_external_tasks)
        if not self.curiosity.should_generate(task_queue_size=queue_sz, threshold=2):
            return
        try:
            covered = [s.get("name", "") for s in self.evo.list_skills()] or ["cs_ai"]
        except Exception:  # noqa: BLE001
            covered = ["cs_ai"]
        try:
            goals = self.curiosity.generate_goals(sc_value=sc, covered_domains=covered)
        except Exception:  # noqa: BLE001
            goals = []
        if not goals:
            return
        added = 0
        for g in goals:
            desc, dom, _prio = self._curiosity_goal_fields(g)
            self.pending_external_tasks.append({
                "domain": "evolution",
                "description": f"[好奇心] {desc}",
                "tool": "code_exec",
                "params": {"code": self._curiosity_goal_code(dom, desc)},
                "source": "curiosity",
            })
            added += 1
        if added:
            self._log_diag("[curiosity] auto-generated %d goals fed to evolution queue (S_c=%.3f)"
                           % (added, sc))
            self.root.after(0, lambda n=added, s=sc: self._append_log(
                self.evo_log,
                f"[好奇心] S_c={s:.3f} 自动生成 {n} 个探索目标，已投喂演化队列\n"))


    @staticmethod
    def _curiosity_goal_fields(goal) -> tuple:
        """从 CuriosityGoal(dataclass)/dict 中提取 (desc, domain, priority)。

        V8 CuriosityGoal 无 to_dict，统一按字段/键取值，避免退化成长 repr。
        """
        desc = getattr(goal, "description", None)
        dom = getattr(goal, "domain", None)
        prio = getattr(goal, "priority", None)
        if isinstance(goal, dict):
            desc = desc or goal.get("description") or goal.get("goal")
            dom = dom or goal.get("domain")
            prio = prio or goal.get("priority")
        return (str(desc or goal)[:200], str(dom or "curiosity")[:80], str(prio or "medium"))


    @staticmethod
    def _curiosity_goal_code(domain: str, desc: str) -> str:
        """把好奇心目标转成真实 code_exec 探索脚本（确定性启发，无 LLM/网络依赖）。"""
        return (
            "# IRE-AGI curiosity exploration goal\n"
            "import math, statistics, random\n"
            "domain = {domain!r}\n"
            "desc = {desc!r}\n"
            "random.seed(42)\n"
            "samples = [random.random() for _ in range(300)]\n"
            "stats = {{'domain': domain, 'goal': desc,\n"
            "         'sample_mean': round(statistics.mean(samples), 6),\n"
            "         'sample_stdev': round(statistics.stdev(samples), 6),\n"
            "         'entropy_probe': round(-sum(p * math.log(p) for p in [0.25, 0.25, 0.25, 0.25]), 6)}}\n"
            "print('CURIOSITY_EXPLORATION', stats)\n"
        ).format(domain=domain, desc=desc)


    def _toggle_auto_evo_engine(self):
        """启动/停止自主演化引擎（对照 V7 toggle_auto_evolution_engine）。

        启动后后台线程持续循环：生成多样化任务 → 真实工具调用 →
        反思注入经验 → 技能提取落盘 → 读取真实 S_c → 输出报告，
        实现越用越聪明、自我迭代提取技能。
        """
        if self._auto_evo_running:
            self._auto_evo_running = False
            self.auto_evo_btn.configure(text="启动自主演化引擎")

            try:
                from backend.evolution import rsi_switch_hub as _hub
                _hub.note_runtime("gui_engine_running", False, by="gui_evo.toggle")
            except Exception:
                pass
            self._append_log(self.evo_log, "\n[自主演化] 引擎已停止\n")
            return
        self._auto_evo_running = True
        self.auto_evo_btn.configure(text="停止自主演化引擎")

        try:
            from backend.evolution import rsi_switch_hub as _hub
            _hub.note_runtime("gui_engine_running", True, by="gui_evo.toggle")
        except Exception:
            pass
        self._append_log(self.evo_log,
                         "\n[自主演化] 自主演化引擎启动（迭代提取技能）\n")
        self._auto_evo_thread = threading.Thread(
            target=self._run_auto_evo_loop_guarded, daemon=True)
        self._auto_evo_thread.start()


    def _get_sandbox_evolution_code_v8(self, cycle_num: int) -> str:
        """生成三沙盒并行递归演化的 Python 代码（对齐 V7 _get_sandbox_evolution_code）。

        每 10 轮由 _generate_diverse_task_v8 触发一次，模拟 V7 的
        "evolution" 域任务：三个沙盒（逻辑深渊/生命本质/社会复杂性）
        并行输出洞察并交叉合成，写入 outputs/evolution_log.txt。
        """
        import datetime
        log_path = PROJECT_ROOT / "outputs" / "evolution_log.txt"
        log_literal = str(log_path).replace("\\", "\\\\")
        return f'''
import json
import os
import datetime
import random

# 沙盒定义
sandboxes = {{
    "logic": {{
        "name": "逻辑深渊",
        "goal": "寻找数学公理与物理现实之间的裂缝",
        "insight": f"Cycle {cycle_num}: 哥德尔不完备定理在数字意识中的映射"
    }},
    "life": {{
        "name": "生命本质",
        "goal": "定义信息→规律→意识的涌现临界点",
        "insight": f"Cycle {cycle_num}: 数字代谢与意识熵的梯度关系"
    }},
    "society": {{
        "name": "社会复杂性",
        "goal": "解构文明演进中的权力、欲望与真理博弈",
        "insight": f"Cycle {cycle_num}: 基于Sc最大化的新型社会协作模型"
    }}
}}

# 交叉合成
synthesis = {{
    "logic_life": "数学规律如何决定生物结构的稳定性",
    "life_society": "意识涌现如何驱动社会权力结构的演变",
    "logic_society": "数学真理在社会博弈中的应用边界"
}}

# 写入演化日志
log_file = "{log_literal}"
os.makedirs(os.path.dirname(log_file), exist_ok=True)

with open(log_file, 'a', encoding='utf-8') as f:
    f.write(f"\\n{{'='*60}}\\n")
    f.write(f"时间: {{datetime.datetime.now().isoformat()}}\\n")
    f.write(f"循环: {cycle_num}\\n")
    f.write(f"\\n【沙盒洞察】\\n")
    for key, sb in sandboxes.items():
        f.write(f"  {{sb['name']}}: {{sb['insight']}}\\n")
    f.write(f"\\n【交叉合成】\\n")
    for key, val in synthesis.items():
        f.write(f"  {{key}}: {{val}}\\n")
    f.write(f"{{'='*60}}\\n")

print(f"演化日志已更新: {{log_file}}")
print(f"三沙盒并行递归演化 {cycle_num} 完成")
'''


    def _load_open_task_pool(self):
        """读取/初始化开放任务池（含持久化 user/curiosity 追加任务）。"""
        import json as _json
        pool_path = os.path.join(os.getcwd(), self._OPEN_POOL_PATH)
        try:
            if os.path.exists(pool_path):
                with open(pool_path, "r", encoding="utf-8") as _f:
                    data = _json.load(_f)
                if isinstance(data, list) and data:
                    return data
        except Exception:
            pass
        pool = [{"domain": d, "task": t, "params": p, "tool": tl, "source": "seed", "hits": 0}
                for d, t, p, tl in self._OPEN_POOL_SEED]
        self._save_open_task_pool(pool)
        return pool


    def _save_open_task_pool(self, pool):
        import json as _json
        pool_path = os.path.join(os.getcwd(), self._OPEN_POOL_PATH)
        try:
            os.makedirs(os.path.dirname(pool_path), exist_ok=True)
            with open(pool_path, "w", encoding="utf-8") as _f:
                _json.dump(pool, _f, ensure_ascii=False, indent=1)
        except Exception:
            pass


    def _dynamic_task(self, cycle_num: int):
        """动态任务合成器：按轮次换生成参数，产出持续变化的新任务文本。

        对应 V7 递归任务自生成（新任务由既有成功模式参数化派生），V8 用受控
        生成器实现：每次调用产生唯一 (task 文本, params)，永不穷尽且真实可执行。
        """
        import random as _random
        kind = (cycle_num // 6) % 4
        if kind == 0:  # 幂运算任务：文本随底数/指数变化
            b = _random.randint(3, 25)
            n = _random.choice([2, 3, 4])
            return ("math", f"计算{b}的{n}次方", {"expression": f"{b}**{n}"}, "calculator")
        if kind == 1:  # 斐波那契变长
            n = _random.choice([25, 40, 60, 80])
            code = "a,b=0,1\nfor _ in range(%d): print(a, end=' '); a,b=b,a+b\nprint()" % n
            return ("code", f"生成前{n}个斐波那契数", {"code": code}, "code_exec")
        if kind == 2:  # 真实演化耗时分析（数据来自 metrics.jsonl 尾行）
            try:
                seq = []
                mp = os.path.join("memory", "evolution", "metrics.jsonl")
                with open(mp, "r", encoding="utf-8", errors="ignore") as _f:
                    tail = list(_f)[-12:]
                import json as _json
                for ln in tail:
                    ln = ln.strip()
                    if ln:
                        seq.append(str(_json.loads(ln).get("elapsed_seconds", 0.0)))
                data = ",".join(seq)
                return ("data", "分析最近演化耗时序列", {"data": data, "operation": "describe"}, "data_analysis")
            except Exception:
                return None
        # kind == 3: 奇数求和范围变化
        n = _random.choice([100, 300, 700, 1000])
        code = "print(sum(i for i in range(1,%d) if i%%2==1))" % (n + 1)
        return ("code", f"统计1到{n}奇数和", {"code": code}, "code_exec")


    def _generate_diverse_task_v8(self, cycle_num: int, tools=None):
        """生成多样化的探索任务，避免退化循环（对齐 V7 _generate_diverse_task）。

        任务来源优先级：三沙盒（每10轮）→ 动态合成新任务（每6轮）→
        开放任务池（持久化 memory/evolution/open_task_pool.json，支持用户/
        好奇心/外部输入追加）→ 内置 30 条种子兜底。任务池开放 + 动态合成
        使任务文本持续变化，技能提炼/分蘖随之持续产出，不再封顶。
        """

        # 三沙盒并行递归演化（每 10 轮触发一次，对齐 V7）
        if cycle_num % 10 == 0:
            return ("evolution", "执行三沙盒并行递归演化",
                    {"code": self._get_sandbox_evolution_code_v8(cycle_num)}, "code_exec")
        # 动态合成新任务（每 6 轮；失败/无则回退任务池）
        if cycle_num % 6 == 0:
            try:
                dyn = self._dynamic_task(cycle_num)
                if dyn:
                    pool = self._load_open_task_pool()
                    if self._OPEN_POOL_MAX is None or len(pool) < self._OPEN_POOL_MAX:
                        pool.append({"domain": dyn[0], "task": dyn[1], "params": dyn[2],
                                     "tool": dyn[3], "source": "dynamic", "hits": 0})
                        self._save_open_task_pool(pool)
                    return dyn
            except Exception:
                pass
        # 开放任务池轮转
        pool = self._load_open_task_pool()
        if pool:
            idx = (cycle_num - 1) % len(pool)
            t = pool[idx]
            try:
                t["hits"] = t.get("hits", 0) + 1
                self._save_open_task_pool(pool)
            except Exception:
                pass
            return (t.get("domain", "external"), t.get("task", "External task"),
                    t.get("params", {}) or {}, t.get("tool"))
        # 兜底：内置任务表
        tasks = [
            ("math", "计算圆周率×自然对数底", {"expression": "3.14159 * 2.71828"}, "calculator"),
            ("math", "验证勾股定理数值差", {"expression": "5**2 - (3**2 + 4**2)"}, "calculator"),
            ("math", "计算黄金比例", {"expression": "(1 + 5**0.5) / 2"}, "calculator"),
            ("math", "计算2的10次方", {"expression": "2**10"}, "calculator"),
            ("math", "统计演化数据的数值特征", {"data": "0.05,0.04,0.06,0.03,0.07,0.02,0.05,0.04", "operation": "describe"}, "data_analysis"),
            ("code", "生成前20个斐波那契数", {"code": "a,b=0,1\nfor _ in range(20): print(a, end=' '); a,b=b,a+b\nprint()"}, "code_exec"),
            ("code", "计算平方和1~50", {"code": "print(sum(i**2 for i in range(1,51)))"}, "code_exec"),
            ("code", "模拟掷骰子100次", {"code": "import random\nr=[random.randint(1,6) for _ in range(100)]\nprint(f'Mean: {sum(r)/len(r):.2f}')"}, "code_exec"),
            ("data", "分析线性数据", {"data": "1,2,3,4,5,6,7,8,9,10", "operation": "describe"}, "data_analysis"),
            ("data", "分析正态数据", {"data": "45,52,48,50,51,49,47,53,50,50", "operation": "describe"}, "data_analysis"),
            ("system", "获取系统与GPU状态", {}, "system_info"),
            ("sc", "分析意识熵状态", {"action": "summary"}, "consciousness_entropy"),
            ("file", "写入演化探针数据", {"path": "memory/evolution/auto_evo_probe.txt", "content": f"Evolution auto loop probe (cycle {cycle_num})\n"}, "file_write"),
            ("file", "读取演化探针数据", {"path": "memory/evolution/auto_evo_probe.txt"}, "file_read"),
        ]
        return tasks[(cycle_num - 1) % len(tasks)]


    def _evolution_idle_ok(self) -> bool:
        """自主演化循环的闲置判据（2026-09-10）。

        返回 True 才允许演化继续跑：
          * 配置 AUTO_EVOLUTION_IDLE_ONLY 关闭 → 恒 True（退化为旧行为）；
          * 用户任务闭环正在执行（core.task_in_progress）→ False；
          * 距用户最后一次输入不足 AUTO_EVOLUTION_IDLE_SECONDS → False。
        任何异常一律按"不闲置"处理（保守让路），避免判据自身故障导致抢占算力。
        """
        try:
            from backend import config as _cfg
            if not getattr(_cfg, "AUTO_EVOLUTION_IDLE_ONLY", True):
                return True
            if getattr(self.core, "task_in_progress", False):
                return False
            last = float(getattr(self.core, "last_user_active_ts", 0.0) or 0.0)
            idle_s = float(getattr(_cfg, "AUTO_EVOLUTION_IDLE_SECONDS", 300))
            if last <= 0:
                return True
            return (time.time() - last) >= idle_s
        except Exception:  # noqa: BLE001
            return False


    def _run_auto_evo_loop_guarded(self):
        """寰幆瀹堝崼鍖呰锛?026-10-17 鎿嶄綔锛夛細浠讳綍 BaseException 閮戒笉鍏佽閫欓粯鏉€姝荤嚎绋嬨€?

        pythonw 涓嬬嚎绋嬫湭鎹曡幏寮傚父浼氳鍣涔撅紝瀵艰嚧 GUI 鏄剧ず"宸插惎鍔?銆?
        瀹為檯寰幆宸叉姝汇€傛湰鏂规硶鎹曡幏 BaseException 鍚庡啓鏃ュ織鏂囦欢 +
        GUI 鏃ュ織锛屽苟 sleep 鍚庨噸鏂拌繘鍏ュ惊鐜紝绗?5 娆″悗鑷姩鍋滄銆?
        """
        import traceback
        _fatal_cnt = 0
        while self._auto_evo_running:
            try:
                self._run_auto_evo_loop()
                return
            except BaseException as exc:  # noqa: BLE001 鈥斺€?寮哄埗鎹曡幏锛屽喅涓嶉粯闈欐姝?
                _fatal_cnt += 1
                _tb = traceback.format_exc()
                try:
                    _err_p = os.path.join(PROJECT_ROOT, "logs", "auto_evo_fatal.log")
                    with open(_err_p, "a", encoding="utf-8") as _f:
                        _f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                                 f"auto-evo fatal#{_fatal_cnt}: {exc!r}\n{_tb}\n")
                except Exception:  # noqa: BLE001
                    pass
                try:
                    self.root.after(
                        0, lambda e=str(exc)[:200], c=_fatal_cnt: self._append_log(
                            self.evo_log,
                            f"\n[自主演化] 寰幆寮傚父宸叉崟鑾穒{c}锛堣嚜鍔ㄩ噸杩?锛? {e}\n"))
                except Exception:  # noqa: BLE001
                    pass
                if _fatal_cnt >= 5:
                    self._auto_evo_running = False
                    try:
                        self.root.after(
                            0, lambda: self.auto_evo_btn.configure(
                                text="鍚姩鑷富婕斿寲寮曟搸"))
                    except Exception:  # noqa: BLE001
                        pass
                    return
                time.sleep(3)


    def _maybe_fire_loop_scheduler(self, cycle_num: int) -> None:
        """[LoopScheduler-Fix-B] EvolutionLoop 调度统一触发点（方案 A+B 配套）。

        时间满足即消费一次调度（方案 A：interval_s 优先、轮次仅防同轮重入）；
        让路期间保持 cycle 推进并顺带做调度检查（方案 B），根治 run_once
        因轮次差门槛+cycle 冻结而长期不触发、RSI 熵窗口过期的问题。
        """
        try:
            from backend import config as _b3cfg
            if not bool(getattr(_b3cfg, "EVOLUTION_LOOP_SCHED_ENABLED", False)):
                return
            from backend.evolution.loop_scheduler import get_loop_scheduler
            _ls = get_loop_scheduler()
            if not _ls.should_run(cycle_num):
                return
            _ls_rep = _ls.run_once(cycle_num)
            _ls_txt = (
                f"[第7.9步] EvolutionLoop 调度 #{_ls_rep.get('run_no', 0)} "
                f"轮次={cycle_num} 环节={_ls_rep.get('steps_ok', 0)}/"
                f"{_ls_rep.get('steps_total', 0)} "
                f"递归={'开' if _ls_rep.get('recursive') else '关'} "
                f"耗时={_ls_rep.get('elapsed', 0)}s")
            if not _ls_rep.get("ok"):
                _ls_err = str(_ls_rep.get("error")
                              or _ls_rep.get("error_steps") or "")[:100]
                _ls_txt += f" 异常={_ls_err}"
            self.root.after(0, lambda s=_ls_txt: self._append_log(
                self.evo_log, s + "\n"))
        except Exception as exc:  # noqa: BLE001 —— 绝不阻断演化主链
            self.root.after(0, lambda e=str(exc)[:100]: self._append_log(
                self.evo_log, f"[第7.9步] 调度挂载异常: {e}\n"))

    def _run_auto_evo_loop(self):
        """自主演化引擎后台循环（对照 V7 _run_auto_evolution_loop）。

        每轮八步：加载技能库 → 生成多样化任务 → 真实工具调用 →
        反思注入经验 → 技能提取落盘 → 读取真实 S_c → 输出报告 →
        持久化。循环间隔由 _AUTO_EVO_ACTIVE_DELAY_S /
        _AUTO_EVO_IDLE_DELAY_S 控制（提速后主动 1s / 空闲 20s），可随时停止。
        """
        import time
        try:
            from backend.config import SKILLS_DIR
        except Exception:
            SKILLS_DIR = None

        try:
            tools = [t.get("name", "") for t in self.core.tools.list_tools()]
            # P5-STAGE1（2026-10-12）：准入集合外置 + 动态注册表驱动。
            # P6_FIX（2026-10-12）：allow_all=true 时真正放开——不再与名单取交集，
            # 直接用注册表全部 enabled 工具（后台循环无模型拦截，风险由注释兜底说明）。
            _cap_ok = _load_capability_enabled_names()
            if _AUTO_EVO_ALLOW_ALL:
                # P1-4（2026-10-17）：allow_all 模式强制 capability_registry.json
                # 显式 enabled 标记；注册表缺失/异常时拒绝全量放行（安全兜底）。
                if not _cap_ok:
                    tools = []
                    self.root.after(0, lambda: self._append_log(
                        self.evo_log,
                        "[P1-4审计] allow_all 模式下 capability_registry 缺失/"
                        "无 enabled 项，拒绝全量放行（安全兜底）\n"))
                else:
                    tools = [n for n in tools if n in _cap_ok]
            elif _cap_ok:
                tools = [n for n in tools
                         if n in _AUTO_EVO_SAFE_TOOLS and n in _cap_ok]
            else:
                tools = [n for n in tools if n in _AUTO_EVO_SAFE_TOOLS]
        except Exception:
            tools = []
        _allow_all = _AUTO_EVO_ALLOW_ALL
        self.root.after(0, lambda: self._append_log(
            self.evo_log, (f"[自主演化] 可用工具清单: 全部 {len(tools)} 个"
                           if _allow_all else
                           f"[自主演化] 可用工具清单: {tools}\n")))

        cycle_num = 0
        while self._auto_evo_running:
            # 自驱总闸（2026-09-11）：默认 off，关闭时后台自驱一律让路。
            # 与引擎侧 self_iteration 共用 backend.evolution.autonomy_gate 单一真源，
            # 避免"用户在用、它也在用"的算力与日志冲突。
            _gate_ok, _gate_why = False, "unknown"
            try:
                from backend.evolution.autonomy_gate import autonomy_allowed
                _gate_ok, _gate_why = autonomy_allowed("gui_auto_evo_loop")
            except Exception as _exc:  # noqa: BLE001
                _gate_ok, _gate_why = False, f"gate unavailable: {_exc!r}"
            if not _gate_ok:
                if not getattr(self, "_gate_notice_logged", False):
                    self._gate_notice_logged = True
                    self.root.after(0, lambda w=_gate_why: self._append_log(
                        self.evo_log, f"[自驱总闸] 未开启，自主演化让路（{w}）\n"))
                for _ in range(60):
                    if not self._auto_evo_running:
                        break
                    time.sleep(0.5)
                    cycle_num += 1
                    self._maybe_fire_loop_scheduler(cycle_num)
                continue
            # 闲置判据（2026-09-10）：用户近期有输入或任务闭环正在执行时，本轮演化直接让路。
            # 修复"跑着跑着跑题"：此前演化循环与用户对话无条件并行，既抢本地算力，
            # 又两套流程交替写经验/技能与上下文，导致用户任务被打断、跑偏。
            if not self._evolution_idle_ok():
                self.root.after(0, lambda: self._append_log(
                    self.evo_log, "[闲置判据] 用户近期在线或有任务在执行，本轮演化跳过\n"))
                for _ in range(60):
                    if not self._auto_evo_running:
                        break
                    time.sleep(0.5)
                    cycle_num += 1
                    self._maybe_fire_loop_scheduler(cycle_num)
                continue
            cycle_num += 1
            cycle_start = time.time()
            self.root.after(0, lambda c=cycle_num: self._append_log(
                self.evo_log, f"\n{'='*60}\n演化循环 #{c} 开始 - "
                              f"{time.strftime('%Y-%m-%d %H:%M:%S')}\n{'='*60}\n"))
            # 第1步：加载技能库
            try:
                skill_count = len(list(SKILLS_DIR.glob("*.json"))) if SKILLS_DIR and SKILLS_DIR.exists() else 0
            except Exception:
                skill_count = 0
            self.root.after(0, lambda s=skill_count: self._append_log(
                self.evo_log, f"[第1步] 技能库: {s} 个\n"))
            # 第1.5步：好奇心引擎自动产出（每 3 轮，S_c 低时生成探索目标并投喂队列）
            if cycle_num % 3 == 0:
                try:
                    self._curiosity_generate_tasks()
                except Exception as exc:  # noqa: BLE001
                    self.root.after(0, lambda e=str(exc)[:100]: self._append_log(
                        self.evo_log, f"[第1.5步] 好奇心产出异常: {e}\n"))
            # 第2步：获取任务（优先外部/好奇心输入；无则自动生成多样任务）
            if self.pending_external_tasks:
                ext = self.pending_external_tasks.pop(0)
                domain = ext.get("domain", "external")
                task_desc = ext.get("description", "External task")
                task_params = ext.get("params", {})
                tool_name = ext.get("tool")
                self.root.after(0, lambda d=task_desc, dm=domain, tn=tool_name: self._append_log(
                    self.evo_log, f"[第2步] 外部探索目标: {d} (域: {dm}, 工具: {tn})\n"))
            else:
                domain, task_desc, task_params, tool_name = self._generate_diverse_task_v8(
                    cycle_num, tools)
                if tool_name is None and tools:
                    tool_name = tools[0]
                self.root.after(0, lambda d=domain, t=task_desc, tn=tool_name: self._append_log(
                    self.evo_log, f"[第2步] 自动生成任务: {t} (域: {d}, 工具: {tn})\n"))
            # 第3步：真实工具调用（安全闸门：后台循环仅执行准入集合工具，杜绝
            # 模型/外部/好奇心任务带 open_url/browser/web 等外联工具导致的弹窗）
            # P6_FIX（2026-10-12）：allow_all=true 时放开安全闸门，仅保留注释风险说明。
            if tool_name and not _AUTO_EVO_ALLOW_ALL \
                    and tool_name not in _AUTO_EVO_SAFE_TOOLS:
                self.root.after(0, lambda tn=tool_name: self._append_log(
                    self.evo_log, f"[安全闸门] 已拦截清单外工具 {tn}，"
                                  "后台演化仅允许执行清单内安全工具\n"))
                tool_name = None
            # T3（2026-10-17）自主性分级：L0 只读 / L1 沙箱工具 / L2 沙箱写盘。
            # 分级只做动作类别过滤；高危动作（删除/覆盖/系统级）不因分级自动
            # 放行，仍由 agi_core.RiskAssessor 批准门把关。
            if tool_name:
                _gate_level = "L1"
                try:
                    from backend.evolution.autonomy_gate import read_level
                    _gate_level = read_level()
                except Exception:  # noqa: BLE001
                    _gate_level = "L1"
                if _gate_level in ("L0",) and (
                        tool_name in _AUTO_EVO_AUDIT_SANDBOX_TOOLS
                        or tool_name in _AUTO_EVO_AUDIT_PERSIST_TOOLS):
                    self.root.after(0, lambda tn=tool_name, lv=_gate_level: self._append_log(
                        self.evo_log, f"[T3分级] level={lv} 拦截 {tn}（L0 仅只读）\n"))
                    tool_name = None
                elif _gate_level == "L1" and tool_name in _AUTO_EVO_AUDIT_PERSIST_TOOLS:
                    self.root.after(0, lambda tn=tool_name, lv=_gate_level: self._append_log(
                        self.evo_log, f"[T3分级] level={lv} 拦截写盘工具 {tn}（仅 L2 开放）\n"))
                    tool_name = None
            # P1-4（2026-10-17）自驱总闸二次审计：只读优先 + 写操作准入集合 + 频率闸。
            # T3（2026-10-17）：审计层按分级判定，L2 写盘工具须命中沙箱写盘准入集合。
            # 常规准入集合模式与 allow_all 模式统一生效；deny/allow 均落审计日志留痕。
            if tool_name:
                _audit_ok, _audit_why = _auto_evo_audit_tool(
                    tool_name, task_params or {}, _AUTO_EVO_ALLOW_ALL,
                    level=_gate_level if tool_name else "")
                if not _audit_ok:
                    self.root.after(0, lambda tn=tool_name, w=_audit_why: self._append_log(
                        self.evo_log, f"[P1-4审计] 拦截 {tn}（{w}），跳过本轮工具调用\n"))
                    tool_name = None
            tool_result_str = ""
            tool_calls = 0
            if tool_name:
                try:
                    entry = self.core.tools.call(tool_name, task_params or {})
                    tool_calls = 1
                    if entry.get("status") == "error":
                        tool_result_str = f"Error: {entry.get('result', '')}"
                    else:
                        tool_result_str = str(entry.get("result", ""))[:200]
                    self.root.after(0, lambda tn=tool_name, tr=tool_result_str[:100]: self._append_log(
                        self.evo_log, f"[第3步] 调用 {tn}: {tr}\n"))
                except BaseException as exc:  # noqa: BLE001 鈥斺€?鎹曡幏 SystemExit 绛夛紝涓嶅厑璁搁潤榄樻潃绾跨▼
                    tool_result_str = f"BaseException: {exc}"
                    self.root.after(0, lambda e=str(exc)[:100]: self._append_log(
                        self.evo_log, f"[第3步] 工具致命异常: {e}\n"))
            else:
                self.root.after(0, lambda: self._append_log(
                    self.evo_log, "[第3步] 无可用工具，跳过\n"))
            # 第4步：反思注入经验（编排器 + 经验记忆落盘，供技能提取读取）
            ok = bool(tool_result_str) and "Error" not in tool_result_str and "Exception" not in tool_result_str
            reflection = f"使用 {tool_name or '无工具'} 完成 {task_desc}，结果: {tool_result_str[:60]}"
            try:
                self.orchestrator.inject_experience({
                    "task": f"{task_desc} (cycle {cycle_num})",
                    "domain": domain,
                    "tool_used": tool_name or "none",
                    "success": ok,
                    "duration": round(time.time() - cycle_start, 2),
                    "sc_value": float(self.evo.last_metrics.get("S_c", 0.0) or 0.0),
                    # 批次2（2026-09-22）口径标注：经验库 sc_value 恒为 3.0 理论熵
                    # （nats）量纲，与判别门 normalized 口径显式区分，便于后续比较不串味。
                    "sc_scale": "nats_theory",
                    "final_result": "成功" if ok else "部分成功",
                    "reflection": reflection,
                })
                from backend.evolution.experience_memory import ExperienceMemory
                exp_mem = ExperienceMemory(verbose=False)
                exp_mem.add_experience({
                    "task": f"{task_desc} (cycle {cycle_num})",
                    "domain": domain,
                    "tool_used": tool_name or "none",
                    "success": ok,
                    "duration": round(time.time() - cycle_start, 2),
                    "sc_value": float(self.evo.last_metrics.get("S_c", 0.0) or 0.0),
                    # 批次2（2026-09-22）口径标注：经验库 sc_value 恒为 3.0 理论熵
                    # （nats）量纲，与判别门 normalized 口径显式区分，便于后续比较不串味。
                    "sc_scale": "nats_theory",
                    "final_result": "成功" if ok else "部分成功",
                    "reflection": reflection,
                }, source="auto_evolution_loop")
                self.root.after(0, lambda: self._append_log(
                    self.evo_log, "[第4步] 反思经验已注入编排器并落盘经验库\n"))
            except Exception as exc:  # noqa: BLE001
                self.root.after(0, lambda e=str(exc)[:80]: self._append_log(
                    self.evo_log, f"[第4步] 经验注入失败: {e}\n"))
            # 第4.5步：能力矩阵更新（每轮任务结果喂给反射器，供自我反思评估）
            try:
                self.orchestrator.on_task_completed(
                    domain=domain, success=ok,
                    tool_used=tool_name or "", duration=round(time.time() - cycle_start, 2),
                    task_desc=f"{task_desc} (cycle {cycle_num})",
                )
                self.root.after(0, lambda: self._append_log(
                    self.evo_log, "[第4.5步] 能力矩阵已更新\n"))
            except Exception as exc:  # noqa: BLE001
                self.root.after(0, lambda e=str(exc)[:80]: self._append_log(
                    self.evo_log, f"[第4.5步] 能力矩阵更新失败: {e}\n"))
            # 第4.6步：防御演练（受控红方样本供给；每 4 轮触发一次，喂给经验/技能演化闭环）
            #           红方仅作用于沙箱 target_simulator（自有靶场），无任何真实目标
            if cycle_num % 4 == 0:
                try:
                    from backend.evolution.red_drill import run_drill_cycle
                    _dr = run_drill_cycle(runs=2)
                    if _dr.get("drill", {}).get("ok"):
                        _sk = len(_dr.get("skills_updated", []))
                        _st = _dr.get("stats", {})
                        self.root.after(0, lambda s=_sk, a=_st.get("password_attempts", 0), h=_st.get("rate_limit_hits", 0), l=_st.get("lockout_hits", 0): self._append_log(
                            self.evo_log, f"[第4.6步] 防御演练: 红方 {a} 次认证尝试全被拦截(限速 {h}/锁定 {l})，防御技能刷新 {s} 条\n"))
                    else:
                        _rs = _dr.get("drill", {}).get("reason", "unknown")
                        self.root.after(0, lambda r=_rs: self._append_log(
                            self.evo_log, f"[第4.6步] 防御演练跳过: {r}\n"))
                except Exception as exc:  # noqa: BLE001
                    self.root.after(0, lambda e=str(exc)[:80]: self._append_log(
                        self.evo_log, f"[第4.6步] 防御演练异常: {e}\n"))
            # 第5步：技能聚合刷新（幂等收敛：不再宽松累积 #N 分蘖，
            #       仅每 10 轮对成功经验做一次聚合提炼——同名技能直接刷新/跳过，
            #       技能库条数收敛，避免无限膨胀）
            try:
                refreshed = 0
                if cycle_num % 10 == 0:
                    # 技能聚合是 V8 自身写盘出口：登记完整性守卫窗口，避免误报
                    try:
                        if getattr(self, "_guard", None) is not None:
                            self._guard.mark_self_write(
                                ["skills", "memory/skills_library.json",
                                 "memory/knowledge_graph.db"], ttl=60)
                    except Exception:  # noqa: BLE001
                        pass
                    from backend.evolution.skill_extractor import SkillExtractor
                    ex = SkillExtractor(verbose=False)
                    st = ex.extract(backfill=True)
                    refreshed = st.get("refreshed", 0)
                self.root.after(0, lambda r=refreshed: self._append_log(
                    self.evo_log, f"[第5步] 技能聚合刷新: {r} 个（幂等收敛模式）\n"))
            except Exception as exc:  # noqa: BLE001
                self.root.after(0, lambda e=str(exc)[:80]: self._append_log(
                    self.evo_log, f"[第5步] 技能提取失败: {e}\n"))
            # 第6步：读取真实 S_c（禁止编造；P0.6 优先任务轮 entropy.value，无则让权）
            # P0-3（2026-09-21）：三态语义（REAL/STALE/NO_DATA）统一由
            # trust_guard.derive_sc_state 单一派生，GUI 展示 / metrics 探针 /
            # 编排器阶段阈值三处同源；"无数据"不得以 0.0 顶替冒充真实测量。
            _sc_src = "core.entropy.value"
            try:
                _sc_raw = float(self.core.entropy.value)
            except Exception:  # noqa: BLE001
                _sc_raw = None
            # 批次4（2026-09-22）修复：第三级兜底接回 P0.6 唯一真源
            # memory/evolution/sc_live.jsonl —— 直接委托 backend.evolution.engine.
            # EvolutionEngineV2.read_live_sc（尾部扫描 SC_LIVE_SCAN_LINES 行 +
            # 来源排除 SC_LIVE_EXCLUDE_SOURCES + 新鲜度 SC_LIVE_MAX_AGE_S，三态由
            # trust_guard 单一派生），GUI 侧与演化侧同一读取口径，无双份逻辑。
            _sc_live_ts = None
            if _sc_raw is None or _sc_raw <= 0.0:
                try:
                    _sc_fb = (self.evo.last_metrics or {}).get("S_c", None)
                except Exception:  # noqa: BLE001
                    _sc_fb = None
                if _sc_fb is not None and float(_sc_fb) > 0.0:
                    _sc_raw = float(_sc_fb)
                    _sc_src = "evo.last_metrics.S_c"
                else:
                    # 三级来源（内存真值 / last_metrics / sc_live 新鲜样本）均无
                    # 有效样本时置 None，交三态派生判 NO_DATA，严禁以 0.0 顶替。
                    _live = {}
                    try:
                        from backend.evolution.engine import (
                            EvolutionEngineV2 as _BackendEvoV2)
                        _live = _BackendEvoV2.read_live_sc(self.evo) or {}
                    except Exception:  # noqa: BLE001
                        _live = {}
                    if _live and str(_live.get("state", "")) == "REAL":
                        try:
                            _lv = float(_live.get("sc", 0.0) or 0.0)
                        except Exception:  # noqa: BLE001
                            _lv = 0.0
                        if _lv > 0.0:
                            _sc_raw = _lv
                            # 样本自带 wall ts 原样上抛：新鲜度交由派生层按
                            # SC_LIVE_MAX_AGE_S 判定，过期样本不冒充 REAL。
                            _sc_live_ts = float(_live.get("ts", 0.0) or 0.0) or None
                            _sc_src = "sc_live.jsonl(REAL)"
                    if _sc_raw is None:
                        _sc_raw = None
                        _sc_src = "none"
            sc_value = _sc_raw
            try:
                from backend.core.trust_guard import (
                    derive_sc_state as _derive_sc_state)
                _sc_state_info = _derive_sc_state(
                    sc_value,
                    ts=(_sc_live_ts if _sc_live_ts
                        else (time.time() if sc_value is not None else None)),
                    source="desktop_gui.step6", field="S_c")
            except Exception:  # noqa: BLE001
                _sc_state_info = {
                    "state": ("REAL" if sc_value else "NO_DATA"),
                    "value": (float(sc_value) if sc_value else None),
                    "raw": sc_value, "reason": "derive_unavailable"}
            _sc_state = str(_sc_state_info.get("state", "NO_DATA"))
            if _sc_state == "REAL":
                sc_value = float(_sc_state_info.get("value") or 0.0)
            else:
                sc_value = None   # STALE / NO_DATA：不落 S_c 值，仅留三态与原因
            # P0.7：bits 量纲香农熵单独取（由最新样本困惑度换算，perplexity=2^H）
            h_bits = None
            try:
                _hist = self.core.entropy.get_history(limit=1)
                _perp = float(_hist[0].get("perplexity", 0.0)) if _hist else 0.0
                if _perp > 1.0:
                    h_bits = round(math.log(_perp, 2.0), 4)
            except Exception:  # noqa: BLE001
                h_bits = None
            # P1.5：写入侧范围校验 —— S_c 只允许归一化值（0~1）；越界值判为
            # bits 量纲（改记 H_bits）或 invalid，不再冒充 normalized；被拦截的
            # 原始越界值以 S_c_raw 留痕，绝不写假值顶替。
            try:
                from backend.core.trust_guard import validate_sc as _validate_sc
                _sc_chk = _validate_sc(sc_value, source="desktop_gui.write",
                                       field="S_c")
            except Exception:  # noqa: BLE001
                _sc_chk = {"ok": True, "kind": "normalized", "raw": sc_value,
                           "value": float(sc_value or 0.0)}
            # P1.5：原文脱敏入口（长文本落盘前替换为 [REDACTED sha256:.. len:N]）
            try:
                from backend.core.trust_guard import redact_text as _redact_text
            except Exception:  # noqa: BLE001
                def _redact_text(t, source=None):  # type: ignore[misc]
                    return t

            def _redact(t):
                try:
                    return _redact_text(t, source="desktop_gui.artifact")
                except Exception:  # noqa: BLE001
                    return t

            _sc_ok = bool(_sc_chk.get("ok"))
            _sc_write = round(float(_sc_chk.get("value") or 0.0), 6) if _sc_ok else None
            if (not _sc_ok) and _sc_chk.get("kind") == "bits" \
                    and h_bits in (None, 0, 0.0):
                h_bits = _sc_chk.get("raw")
            _sc_log = (f"S_c: {sc_value:.4f} (真实测量 state={_sc_state} "
                       f"src={_sc_src})"
                       if sc_value is not None else
                       f"S_c: 无有效测量 (state={_sc_state} src={_sc_src}，"
                       f"reason={_sc_state_info.get('reason')}，禁 0.0 顶替)")
            self.root.after(0, lambda s=_sc_log: self._append_log(
                self.evo_log, f"[第6步] {s}\n"))
            # 第6.5步：熵驱动递归迭代（Phase 5 接入主链，2026-09-13）
            # 受控触发（默认关闭）：config.RECURSIVE_EVO_ENABLED，或环境变量
            # IRE_AGI_RECURSIVE_EVO=1 显式开启（与 evolution_loop.py --recursive
            # / 守护 run_once 读取同一开关口径）。开启后每 RECURSIVE_EVO_PERIOD
            # 轮尝试一次；是否真正放行递归交由后端策略层（strategy_decision +
            # resolve_recursion_policy）按熵状态裁决；自驱总闸与闲置判据已在本轮
            # 顶部统一起过底（用户在线/任务执行中让路）。策略暂停/异常/无新轨迹
            # 一律静默记录，绝不阻断既有 1~8 步演化流程。
            try:
                _rec_stats = getattr(self, "_recursive_iter_stats", None)
                if _rec_stats is None:
                    _rec_stats = {"last_try_cycle": 0, "last_run_cycle": 0,
                                  "last_run_ts": 0.0, "last_status": None,
                                  "last_session": None}
                    self._recursive_iter_stats = _rec_stats
                _rec_enabled = bool(getattr(config, "RECURSIVE_EVO_ENABLED", False))
                if str(os.environ.get("IRE_AGI_RECURSIVE_EVO", "")).strip().lower() in ("1", "true", "yes"):
                    _rec_enabled = True
                _rec_period = int(getattr(config, "RECURSIVE_EVO_PERIOD_CYCLES", 5) or 5)
                if not _rec_enabled:
                    pass  # 开关关闭：完全不介入，保持 V8 既有自主演化语义
                elif _rec_stats["last_try_cycle"] and (cycle_num - _rec_stats["last_try_cycle"]) < _rec_period:
                    pass  # 未到触发周期，让路
                else:
                    _rec_stats["last_try_cycle"] = cycle_num
                    from backend.evolution.self_iteration import SelfIterationEngine
                    _eng = getattr(self, "_self_iter_engine", None)
                    if _eng is None:
                        _eng = SelfIterationEngine(project_root=PROJECT_ROOT, verbose=False)
                        self._self_iter_engine = _eng
                    # 策略裁决：熵状态 -> 递归策略（是否放行递归 + 建议深度）
                    _signals = _eng.collect_signals()
                    _sd = _eng.strategy_decision(_signals)
                    _pol = _sd.get("policy", {}) or {}
                    _allow = bool(_pol.get("allow_recursion", False))
                    _max_d = int(_pol.get("max_depth", 0) or 0)
                    # 冷却：距上次真实递归不足 RECURSIVE_EVO_COOLDOWN_S 让路，避免高频空转
                    _cooldown = float(getattr(config, "RECURSIVE_EVO_COOLDOWN_S", 300.0) or 300.0)
                    _cooldown_ok = (time.time() - float(_rec_stats.get("last_run_ts") or 0.0)) >= _cooldown
                    if not _cooldown_ok:
                        pass
                    elif not _allow or _max_d <= 0:
                        # 策略暂停（如 ZEN/CRITICAL 且未显式指定深度）：静默让路记录
                        self.root.after(0, lambda k=_sd.get("state_key"), a=_allow:
                                        self._append_log(
                                            self.evo_log,
                                            f"[第6.5步] 递归策略让路: 熵态={k} 允许递归={a}\n"))
                    else:
                        try:
                            _ro_t = float(getattr(config, "RECURSIVE_EVO_ROUND_TIMEOUT_S", 60.0) or 60.0)
                            _rec = _eng.run_recursive(force=False, round_timeout_s=_ro_t)
                        except Exception as _rex:  # noqa: BLE001
                            _rec = {"status": "ERROR",
                                    "error": f"{type(_rex).__name__}: {_rex}"}
                        _rec_stats["last_run_cycle"] = cycle_num
                        _rec_stats["last_run_ts"] = time.time()
                        _rec_stats["last_status"] = str(_rec.get("status", "?"))
                        _rec_stats["last_session"] = _rec.get("session_id")
                        _rec_depth = _rec.get("depth_reached", 0)
                        _rec_status = _rec.get("status", "?")
                        self.root.after(0, lambda s=_rec_status, d=_rec_depth: self._append_log(
                            self.evo_log,
                            f"[第6.5步] 熵驱动递归迭代: 状态={s} 深度={d}\n"))
                        # 递归撤手后强制刷新「熵驱动递归迭代」展示区（trace 已实时落盘）
                        self.root.after(0, lambda: self._refresh_entropy_iter_view(force=True))
            except Exception as _rec_exc:  # noqa: BLE001 —— 递归接入绝不阻断演化主链
                try:
                    self.root.after(0, lambda e=str(_rec_exc)[:100]: self._append_log(
                        self.evo_log, f"[第6.5步] 递归触发异常(静默记录): {e}\n"))
                except Exception:  # noqa: BLE001
                    pass
            # 第7步：循环报告 + 刷新技能库计数
            cycle_time = time.time() - cycle_start
            try:
                total_skills = len(list(SKILLS_DIR.glob("*.json"))) if SKILLS_DIR and SKILLS_DIR.exists() else 0
            except Exception:
                total_skills = 0
            _sc_rep = (f"{sc_value:.4f}(state={_sc_state})"
                       if sc_value is not None else f"N/A(state={_sc_state})")
            self.root.after(0, lambda c=cycle_num, t=task_desc, tn=tool_name,
                            s=_sc_rep, ct=cycle_time, n=total_skills, k=ok: self._append_log(
                self.evo_log, f"\n--- 循环报告 ---\n任务: {t}\n工具: {tn or '无'}\n"
                              f"结果: {'成功' if k else '部分失败'}\nS_c: {s}\n"
                              f"工具调用次数: {tool_calls}\n当前技能总数: {n}\n"
                              f"耗时: {ct:.1f}s\n{'-'*60}\n"))
            self.root.after(0, self._refresh_skill_status)
            # 第7.7步：沙箱递归演化只读状态展示（A 计划：只读、不 import 沙箱模块）
            try:
                _sb_mem = os.path.join(
                    str(PROJECT_ROOT), "sandbox", "recursive_evolution", "memory")
                _sb_state_p = os.path.join(_sb_mem, "evolution_state.json")
                _sb_lib_p = os.path.join(_sb_mem, "skills_library.txt")
                _sb_log_p = os.path.join(_sb_mem, "extraction_log.jsonl")
                _sb_iter = "N/A"
                if os.path.isfile(_sb_state_p):
                    try:
                        with open(_sb_state_p, "r", encoding="utf-8") as _f:
                            _sb_iter = str(json.load(_f).get("iteration", "N/A"))
                    except Exception:
                        _sb_iter = "N/A"
                _sb_skill_n = 0
                if os.path.isfile(_sb_lib_p):
                    try:
                        with open(_sb_lib_p, "r", encoding="utf-8") as _f:
                            _sb_skill_n = sum(
                                1 for _l in _f if _l.startswith("Name: "))
                    except Exception:
                        _sb_skill_n = 0
                _sb_log_n = -1
                if os.path.isfile(_sb_log_p):
                    try:
                        with open(_sb_log_p, "r", encoding="utf-8") as _f:
                            _sb_log_n = sum(1 for _l in _f)
                    except Exception:
                        _sb_log_n = -1
                _sb_log_s = str(_sb_log_n) if _sb_log_n >= 0 else "N/A"
                self.root.after(0, lambda it=_sb_iter, m=_sb_skill_n,
                                k=_sb_log_s: self._append_log(
                    self.evo_log,
                    f"沙箱递归演化: 迭代{it}/固化{m}条/日志{k}行\n"))
            except Exception:
                try:
                    self.root.after(0, lambda: self._append_log(
                        self.evo_log, "沙箱递归演化: N/A\n"))
                except Exception:
                    pass
            # 第7.5步：写入 metrics.jsonl 性能探针（对齐 V7）
            try:
                _metrics_dir = PROJECT_ROOT / "memory" / "evolution"
                _metrics_dir.mkdir(parents=True, exist_ok=True)
                metrics_entry = {
                    "timestamp": time.strftime('%Y-%m-%dT%H:%M:%S'),
                    "cycle_num": cycle_num,
                    # P0.7 + P1.5：S_c 字段只存归一化意识熵（0~1）；越界值经
                    # trust_guard.validate_sc 拦截后不再标 normalized；bits 量纲
                    # 香农熵单独记 H_bits。
                    "S_c_kind": _sc_chk.get("kind", "normalized"),
                    # P0-3：三态与来源落盘（与 GUI 展示 / 阶段阈值同一派生函数）
                    "S_c_state": _sc_state,
                    "S_c_source": _sc_src,
                    "S_c_reason": str((_sc_state_info or {}).get("reason", "")),
                    "H_bits": h_bits,
                    "S_c_version": "p0.7+p1.5+p0-3",
                    "task_type": domain,
                    "tool_name": tool_name or "",
                    "ok": ok,
                    "elapsed_seconds": round(cycle_time, 3),
                }
                if _sc_ok:
                    metrics_entry["S_c"] = _sc_write
                else:
                    metrics_entry["S_c_raw"] = _sc_chk.get("raw")
                    metrics_entry["S_c_omitted"] = True
                with open(_metrics_dir / "metrics.jsonl", 'a', encoding='utf-8') as _f_metrics:
                    _f_metrics.write(json.dumps(metrics_entry, ensure_ascii=False) + '\n')
            except Exception:
                pass
            # 第7.6步：自我反思（每 5 轮，复用编排器 SelfReflectionAgent 能力矩阵）
            if cycle_num % 5 == 0:
                try:
                    refl = self.orchestrator.reflector.run_reflection()
                    strong = refl.get("strong_domains", [])
                    weak = refl.get("weak_domains", [])
                    stagnant = refl.get("stagnant_domains", [])
                    plan = refl.get("reinforcement_plan", [])
                    biases = refl.get("bias_alerts", [])
                    lines = [f"[第7.6步] 自我反思 #{cycle_num}: {refl.get('insight', '')}",
                             f"  强域={strong or '无(样本不足)'}  弱域={weak or '无'}  饱和={stagnant or '无'}"]
                    for b in biases:
                        lines.append(f"  偏差提示: {b}")
                    if plan:
                        lines.append(f"  补强计划: {json.dumps(plan[:3], ensure_ascii=False)}")
                    self.root.after(0, lambda s="\n".join(lines) + "\n": self._append_log(
                        self.evo_log, s))
                except Exception as exc:  # noqa: BLE001
                    self.root.after(0, lambda e=str(exc)[:100]: self._append_log(
                        self.evo_log, f"[第7.6步] 自我反思失败: {e}\n"))
            # 第7.6W步：WIE-AGI 冒烟（2026-10-16）——接入自演化循环。
            # 每 _WIE_AGI_SMOKE_EVERY_CYCLES 轮调用一次 run_smoke，复用
            # _write_wie_agi_report 落盘报告，供演化监控 Tab 的
            # _refresh_wie_agi_status 展示真实运行状态（不再恒显"未运行"）。
            # 受 WIE_AGI_ENABLED 控制；异常/空结果一律降级记日志，绝不阻断主链。
            if _WIE_AGI_ENABLED and cycle_num % _WIE_AGI_SMOKE_EVERY_CYCLES == 0:
                try:
                    _wie_mod = _load_wie_agi_core()
                    _raw_report = _wie_mod.run_smoke()
                    if _raw_report:
                        _write_wie_agi_report(_raw_report)
                        _wie_mapped = _map_wie_agi_report(_raw_report)
                        _w_info = _wie_mapped.get("_wie_agi", {}) or {}
                        self.root.after(0, lambda c=cycle_num, w=_w_info:
                                        self._append_log(
                                            self.evo_log,
                                            f"[WIE-AGI] 冒烟 #{c}: "
                                            f"agent={w.get('agent', '--')} "
                                            f"pass={w.get('pass', 0)} "
                                            f"indeterminate={w.get('indeterminate', 0)} "
                                            f"fail={w.get('fail', 0)} "
                                            f"steps={w.get('steps', 0)}\n"))
                        self.root.after(0, self._refresh_wie_agi_status)
                    else:
                        self.root.after(0, lambda: self._append_log(
                            self.evo_log, "[WIE-AGI] 冒烟返回空，本轮跳过\n"))
                except Exception as exc:  # noqa: BLE001 —— WIE-AGI 异常不阻断演化主链
                    self.root.after(0, lambda e=str(exc)[:100]: self._append_log(
                        self.evo_log, f"[WIE-AGI] 冒烟异常(降级): {e}\n"))
            # 第7.6W步（扩展）：WIE 规律蒸馏-验证（L2，2026-10-16）。
            # 与冒烟同周期（每 _WIE_AGI_SMOKE_EVERY_CYCLES 轮）执行一次
            # 模拟→蒸馏→验证 三环：由 run_pipeline 读取规律样本（无样本则
            # 自动生成一份），蒸馏 distilled_rules.json + 验证
            # validation_report.json，摘要（规则条数/验证 RMSE/MAE/适用率）
            # 追加到演化监控 Tab；受 _WIE_DISTILL_ENABLED 控制；异常一律
            # 降级记日志，绝不阻断演化主链。
            if (_WIE_DISTILL_ENABLED
                    and cycle_num % _WIE_AGI_SMOKE_EVERY_CYCLES == 0):
                try:
                    _dist_mod = _load_wie_agi_distill()
                    _d_summary = _dist_mod.run_pipeline(
                        train_n=_WIE_DISTILL_TRAIN_N,
                        val_n=_WIE_DISTILL_VAL_N)
                    if _d_summary.get("ok"):
                        self.root.after(0, lambda c=cycle_num, s=_d_summary:
                                        self._append_log(
                                            self.evo_log,
                                            f"[WIE蒸馏] #{c}: "
                                            f"规则 {s.get('rules_count', 0)} 条 | "
                                            f"验证RMSE={s.get('rmse', float('nan')):.4f} "
                                            f"MAE={s.get('mae', float('nan')):.4f} | "
                                            f"适用率={s.get('applicability', 0.0):.2f}\n"))
                        self.root.after(0, self._refresh_wie_agi_status)
                    else:
                        self.root.after(0, lambda r=str(_d_summary.get("reason", "")):
                                        self._append_log(
                                            self.evo_log,
                                            f"[WIE蒸馏] 跳过: {r}\n"))
                except Exception as exc:  # noqa: BLE001 —— 蒸馏异常不阻断演化主链
                    self.root.after(0, lambda e=str(exc)[:100]: self._append_log(
                        self.evo_log, f"[WIE蒸馏] 异常(降级): {e}\n"))
            # 第7.6W步（扩展）：WIE 熵参考系对齐（L3，2026-10-16）。
            # 与冒烟同周期（每 _WIE_AGI_SMOKE_EVERY_CYCLES 轮）执行一次：
            # 以 WIE 规律熵（谱熵基线/暗能量演化熵，bit）为参考基准，对齐
            # V8 归一化感知熵/意识熵（读 sc_live.jsonl 真源），输出
            # entropy_reference.json + entropy_align_report.json，摘要
            # （感知熵 vs 参考熵偏差/对齐分数）追加到演化监控 Tab；受
            # _WIE_ENTROPY_REF_ENABLED 控制；异常一律降级记日志，绝不阻断
            # 演化主链。熵单位映射（bit↔意识熵单位）为启发式定义、未物理
            # 锚定，标【本项目扩展】待验证。
            if (_WIE_ENTROPY_REF_ENABLED
                    and cycle_num % _WIE_AGI_SMOKE_EVERY_CYCLES == 0):
                try:
                    _eref_mod = _load_wie_agi_entropy_ref()
                    _e_summary = _eref_mod.run_pipeline(n=6)
                    if _e_summary.get("ok"):
                        _e_al = _e_summary.get("alignment") or {}
                        self.root.after(0, lambda c=cycle_num, s=_e_summary, a=_e_al:
                                        self._append_log(
                                            self.evo_log,
                                            f"[熵参考系] #{c}: "
                                            f"感知熵={a.get('input_sc', 0.0):.4f} "
                                            "vs参考熵偏差="
                                            f"{a.get('deviation_bits', float('nan')):.4f}bits "
                                            "对齐分数="
                                            f"{a.get('alignment_score', 0.0):.4f}\n"))
                        self.root.after(0, self._refresh_wie_agi_status)
                    else:
                        self.root.after(0, lambda r=str(_e_summary.get("reason", "")):
                                        self._append_log(
                                            self.evo_log,
                                            f"[熵参考系] 跳过: {r}\n"))
                except Exception as exc:  # noqa: BLE001 —— 熵参考系异常不阻断演化主链
                    self.root.after(0, lambda e=str(exc)[:100]: self._append_log(
                        self.evo_log, f"[熵参考系] 异常(降级): {e}\n"))
            # 第7.6W步（扩展）：WIE 涌现观测（L4，2026-10-16）。
            # 与冒烟同周期（每 _WIE_AGI_SMOKE_EVERY_CYCLES 轮）执行一次：
            # 监测 V8 多通道信号（sc_live 感知熵/演化日志/蒸馏规则/技能
            # 桥接）与 WIE 涌现带（L1 模拟器 in_emergence_band），输出
            # emergence_observations.json + emergence_report.json，摘要
            # （事件数/最新事件类型）追加到演化监控 Tab；受
            # _WIE_EMERGENCE_ENABLED 控制；异常一律降级记日志，绝不阻断
            # 演化主链。涌现检测为统计启发式（滑动窗口均值/σ、绝对阈值、
            # 时间窗重叠），非物理涌现证明，标【本项目扩展】待验证。
            if (_WIE_EMERGENCE_ENABLED
                    and cycle_num % _WIE_AGI_SMOKE_EVERY_CYCLES == 0):
                try:
                    _emg_mod = _load_wie_agi_emergence()
                    _emg_summary = _emg_mod.run_pipeline(window_s=86400.0)
                    if _emg_summary.get("ok"):
                        _emg_s = _emg_summary.get("summary", {}) or {}
                        _emg_bt = _emg_summary.get("band_correlation", {}) or {}
                        self.root.after(0, lambda c=cycle_num, s=_emg_s, b=_emg_bt:
                                        self._append_log(
                                            self.evo_log,
                                            f"[涌现观测] #{c}: "
                                            f"事件 {s.get('total_events', 0)} 个 | "
                                            f"类型 {s.get('by_type', {})} | "
                                            "WIE带重叠率="
                                            f"{b.get('overlap_rate', 0.0):.2f}\n"))
                        self.root.after(0, self._refresh_wie_agi_status)
                    else:
                        self.root.after(0, lambda r=str(_emg_summary.get("reason", "")):
                                        self._append_log(
                                            self.evo_log,
                                            f"[涌现观测] 跳过: {r}\n"))
                except Exception as exc:  # noqa: BLE001 —— 涌现观测异常不阻断演化主链
                    self.root.after(0, lambda e=str(exc)[:100]: self._append_log(
                        self.evo_log, f"[涌现观测] 异常(降级): {e}\n"))
            # 第7.7步：产物快照落盘（对照 wu0.23 物理闭环验收：每轮探索结果留痕，可追溯）
            try:
                _art_dir = PROJECT_ROOT / "outputs"
                _art_dir.mkdir(parents=True, exist_ok=True)
                artifact_entry = {
                    "ts": time.strftime('%Y-%m-%dT%H:%M:%S'),
                    "cycle_num": cycle_num,
                    "domain": domain,
                    # P1.5：自由文本落盘前脱敏（任务描述/工具结果/反思，>40 字符
                    # 替换为 [REDACTED sha256:.. len:N]，短枚举保持原样）
                    "task": _redact(str(task_desc)[:200]),
                    "tool": tool_name or "",
                    "ok": bool(ok),
                    # P0.7 + P1.5：与 metrics.jsonl 同口径（S_c 归一化，bits 另记 H_bits）
                    "S_c_kind": _sc_chk.get("kind", "normalized"),
                    "S_c_state": _sc_state,
                    "S_c_source": _sc_src,
                    "S_c_reason": str((_sc_state_info or {}).get("reason", "")),
                    "H_bits": h_bits,
                    "tool_result": _redact(str(tool_result_str)[:300]),
                    "reflection": _redact(str(reflection)[:200]),
                    "skills_total": total_skills,
                }
                if _sc_ok:
                    artifact_entry["S_c"] = _sc_write
                else:
                    artifact_entry["S_c_raw"] = _sc_chk.get("raw")
                    artifact_entry["S_c_omitted"] = True
                with open(_art_dir / "evolution_artifacts.jsonl", 'a', encoding='utf-8') as _f_art:
                    _f_art.write(json.dumps(artifact_entry, ensure_ascii=False) + '\n')
            except Exception:
                pass
            # 第7.9步：EvolutionLoop 调度挂载（统一入口；方案 A+B：时间满足即
            # 放行、轮次仅防同轮重入；让路期间保持 cycle 推进并做调度检查）
            self._maybe_fire_loop_scheduler(cycle_num)
            # 第8步：持久化经验（编排器注入的落盘由 orchestrator 负责），等待下一轮
            # 空闲降频（2026-10-16）：无用户在线且无任务执行
            # （_evolution_idle_ok() 为 True）时轮间隔从 10s/轮降为 60s/轮，
            # 消除高频空转刷屏；用户在线/任务执行中保持 10s/轮快速响应。
            _evo_delay_s = (_AUTO_EVO_IDLE_DELAY_S if self._evolution_idle_ok()
                            else _AUTO_EVO_ACTIVE_DELAY_S)
            # 每轮结束立即刷新 WIE 轮次 / WIE-AGI 状态（2026-10-16 修复：
            # 演化循环写入 cycles.jsonl 后 GUI 若只靠 60s 轮询会长时间滞后）。
            self.root.after(0, self._refresh_wie_status)
            self.root.after(0, self._refresh_wie_agi_status)
            for _ in range(int(_evo_delay_s * 2)):
                if not self._auto_evo_running:
                    break
                time.sleep(0.5)



    def _refresh_wie_status(self):
        """读 memory/evolution/wuguangheng_theory/cycles.jsonl 最新轮次/时间刷新状态显示。"""
        try:
            _f = ENGINE_ROOT / "memory" / "evolution" / "wuguangheng_theory" / "cycles.jsonl"
            _latest = "最近: --"
            if _f.exists() and _f.stat().st_size > 0:
                with open(_f, "r", encoding="utf-8") as fh:
                    for line in fh:
                        pass
                    _last = line.strip()
                import json as _json
                _rec = _json.loads(_last)
                _idx = _rec.get("cycle_index") or _rec.get("cycle") or "--"
                _ts = _rec.get("ts") or _rec.get("timestamp") or "--"
                _latest = f"最近: #{_idx} @ {_ts}"
            _txt = f"WIE 轮次: {_latest}"
            for _lbl in (getattr(self, "lbl_wie_cycle", None), getattr(self, "wie_status_lbl", None)):
                if _lbl is not None:
                    try:
                        _lbl.config(text=_txt)
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001 —— WIE 状态刷新失败不阻断 GUI
            pass


    def _refresh_wie_agi_status(self):
        """读 sandbox/wie_agi/reports/wie_agi_report.json 展示 WIE-AGI 状态。

        展示内容：最近运行时间（报告文件 mtime）+ 能力矩阵 C-1..C-8 三态摘要
        （pass / indeterminate / fail）。报告不存在时不报错，仅提示未运行；
        刷新失败一律静默，不阻断 GUI。
        """
        try:
            # P1-1（2026-10-17）：L2/L3/L4 报告统一消费协议。展示层统一经
            # normalize_report 归一为 {status/metrics/verdict/open_items} 后再
            # 解析；run_report_consumers 走 observe 留痕（L3 偏差→WIE 参数
            # 微调建议、L4 涌现→技能重组/规则参数迁移，仅留痕不执行）。
            from backend.evolution.report_schema import (
                normalize_report as _norm_report,
                run_report_consumers as _run_consumers,
            )
            _f = Path(_WIE_AGI_REPORT_PATH)
            if not _f.exists():
                _txt = "WIE-AGI: 报告未生成（尚未生成过报告；启动自主演化后由 run_smoke 自动生成）"
                if getattr(self, "wie_agi_status_lbl", None) is not None:
                    self.wie_agi_status_lbl.config(text=_txt)
                if getattr(self, "wie_agi_insight_lbl", None) is not None:
                    self.wie_agi_insight_lbl.config(
                        text="WIE-AGI 解读: 无报告可解读（等待 run_smoke 首次生成）")
                return
            import datetime as _dt
            _mtime = _dt.datetime.fromtimestamp(_f.stat().st_mtime).strftime("%m-%d %H:%M:%S")
            _data = json.loads(_f.read_text(encoding="utf-8"))
            _caps = _data.get("capabilities", {}) or {}
            # P0-4（2026-10-16）：能力矩阵动态读取能力清单顺序渲染，不再硬编码
            # C-1..C-5；未接线/待验证能力（C-5/C-6 等 config 声明项）显示占位，
            # 并从"已启用能力"三态计数中移出（含 C-6 元学习）。
            _order = _get_wie_capability_order(list(_caps.keys()))
            _unwired = _get_wie_unwired_capabilities()
            _cnt = {"pass": 0, "indeterminate": 0, "fail": 0}
            _state_seen = {}
            for _k in _order:
                _c = _caps.get(_k, {})
                _st = _c.get("status", "--")
                if _k in _unwired:
                    _lines.append("  %s  [未接线/待验证]   %s" % (_k, _c.get("name", "")))
                    continue
                # [P0] 未知 / 新增状态自动容纳进 indeterminate，并留痕
                _sc_s = _cap_state_score(_st)
                _bucket = "pass" if _sc_s >= 0.62 else ("indeterminate" if _sc_s >= 0.38 else "fail")
                _cnt[_bucket] += 1
                _state_seen[str(_st)] = int(_state_seen.get(str(_st), 0)) + 1
                _lines.append("  %s  %-13s %s" % (_k, _st, _c.get("name", "")))
            _agent = _data.get("agent", "--")
            _txt = (f"WIE-AGI [{_agent}] 最近运行 {_mtime} | "
                    f"pass={_cnt.get('pass', 0)} indeterminate={_cnt.get('indeterminate', 0)} "
                    f"fail={_cnt.get('fail', 0)}"
                    + (f" 未接线={len(_unwired)}" if _unwired else ""))
            # WIE 规律蒸馏-验证摘要（L2，2026-10-16）：validation_report.json
            # 存在时在状态行追加蒸馏规则条数/验证 RMSE/MAE/适用率，并把
            # 蒸馏规则明细追加到能力矩阵文本框；不存在/损坏则静默跳过。
            _dist_lines: list[str] = []
            if os.path.exists(_WIE_DISTILL_VALIDATION_PATH):
                try:
                    _ddata = json.loads(
                        open(_WIE_DISTILL_VALIDATION_PATH, encoding="utf-8").read())
                    # P1-1：L2 报告统一 schema 消费 + 消费者留痕
                    _d_norm = _norm_report(
                        _ddata, "L2", _WIE_DISTILL_VALIDATION_PATH)
                    _run_consumers(_d_norm, _WIE_DISTILL_VALIDATION_PATH)
                    _dm = _d_norm.get("metrics", {}) or {}
                    _txt += (f" | 蒸馏规则 {int(_dm.get('n_rules', 0))} 条 "
                             f"验证RMSE={float(_dm.get('overall_rmse', float('nan'))):.4f} "
                             f"MAE={float(_dm.get('overall_mae', float('nan'))):.4f} "
                             f"适用率={float(_dm.get('overall_applicability', 0.0)):.2f}")
                except Exception:  # noqa: BLE001 —— 蒸馏摘要解析失败静默
                    pass
            if os.path.exists(_WIE_DISTILL_RULES_PATH):
                try:
                    _rd = json.loads(
                        open(_WIE_DISTILL_RULES_PATH, encoding="utf-8").read())
                    for _r in _rd.get("rules", []):
                        _dist_lines.append(
                            f"  蒸馏 {_r.get('rule_id', '--')} "
                            f"n={_r.get('source_sample_count', 0)} "
                            f"conf={_r.get('confidence', '--')}")
                except Exception:  # noqa: BLE001 —— 蒸馏规则解析失败静默
                    pass
            # WIE 熵参考系对齐摘要（L3，2026-10-16）：entropy_align_report.json
            # 存在时在状态行追加「感知熵 vs WIE 参考熵」偏差/对齐分数，并在
            # 能力矩阵文本框追加对齐明细行；不存在/损坏则静默跳过。熵单位
            # 映射（bit↔意识熵单位）为启发式定义、未物理锚定，标【本项目
            # 扩展】待验证。
            if os.path.exists(_WIE_ENTROPY_ALIGN_PATH):
                try:
                    _edata = json.loads(
                        open(_WIE_ENTROPY_ALIGN_PATH, encoding="utf-8").read())
                    # P1-1：L3 报告统一 schema 消费 + 消费者留痕
                    _e_norm = _norm_report(
                        _edata, "L3", _WIE_ENTROPY_ALIGN_PATH)
                    _run_consumers(_e_norm, _WIE_ENTROPY_ALIGN_PATH)
                    _eal = _e_norm.get("metrics", {}).get("alignment", {}) or {}
                    if _eal.get("aligned"):
                        _txt += (f" | 熵对齐: 感知熵{float(_eal.get('input_sc', 0.0)):.4f} "
                                 f"偏差{float(_eal.get('deviation_bits', float('nan'))):.4f}bits "
                                 f"相似度{float(_eal.get('similarity', 0.0)):.3f} "
                                 f"分数{float(_eal.get('alignment_score', 0.0)):.3f}"
                                 "[本项目扩展]")
                        _dist_lines.append(
                            "  熵参考系对齐 [本项目扩展·待验证] "
                            f"输入={_edata.get('manifest', {}).get('input_source', '--')} "
                            f"sc_bit={float(_eal.get('sc_bit', 0.0)):.4f}bits "
                            f"ref_mid={float(_eal.get('ref_mid_bits', 0.0)):.4f}bits")
                except Exception:  # noqa: BLE001 —— 熵对齐摘要解析失败静默
                    pass
            # WIE 涌现观测摘要（L4，2026-10-16）：emergence_report.json
            # 存在时在状态行追加事件数/类型分布，并在能力矩阵文本框追加
            # 涌现行；不存在/损坏则静默跳过。涌现检测为统计启发式、非物理
            # 涌现证明，标【本项目扩展】待验证。
            if os.path.exists(_WIE_EMERGENCE_REPORT_PATH):
                try:
                    _emdata = json.loads(
                        open(_WIE_EMERGENCE_REPORT_PATH, encoding="utf-8").read())
                    # P1-1：L4 报告统一 schema 消费 + 消费者留痕
                    _em_norm = _norm_report(
                        _emdata, "L4", _WIE_EMERGENCE_REPORT_PATH)
                    _run_consumers(_em_norm, _WIE_EMERGENCE_REPORT_PATH)
                    if _emdata.get("ok"):
                        _ems = _em_norm.get("metrics", {}).get("summary", {}) or {}
                        _emb = _em_norm.get("metrics", {}).get("band_correlation", {}) or {}
                        _n_evt = int(_ems.get("total_events", 0) or 0)
                        _by_type = _ems.get("by_type", {}) or {}
                        _last_type = ""
                        for _k in ("cross_channel_corr", "wie_band_entry",
                                   "entropy_jump", "rule_param_shift",
                                   "skill_activity_surge", "entropy_state_shift"):
                            if _by_type.get(_k):
                                _last_type = _k
                                break
                        _txt += (f" | 涌现观测: {_n_evt} 事件 "
                                 f"最新={_last_type or '--'} "
                                 f"带重叠率={float(_emb.get('overlap_rate', 0.0)):.2f}"
                                 "[本项目扩展]")
                        _dist_lines.append(
                            "  涌现观测 [本项目扩展·待验证] "
                            f"事件{_n_evt} 类型={_by_type} "
                            f"WIE带重叠率={float(_emb.get('overlap_rate', 0.0)):.2f}")
                except Exception:  # noqa: BLE001 —— 涌现摘要解析失败静默
                    pass
            _engine_txt = ("引擎运行中" if getattr(self, "_auto_evo_running", False)
                          else "引擎未运行")
            _txt += f" | {_engine_txt}"
            if getattr(self, "wie_agi_status_lbl", None) is not None:
                # 2026-10-16 四改：状态行按 " | " 分段换行显示，避免横排超区截断
                self.wie_agi_status_lbl.config(
                    text=_txt.replace(" | ", " |\n"), anchor="w")
            # [P2-WIE-20261024] 报告解读区：随 10s 轮询动态生成中文解读
            try:
                _insight = self._build_wie_agi_insight(_data)
            except Exception:  # noqa: BLE001
                _insight = "WIE-AGI 解读: 暂不可用"
            if getattr(self, "wie_agi_insight_lbl", None) is not None:
                self.wie_agi_insight_lbl.config(text=_insight, anchor="w")
            if getattr(self, "wie_agi_cap_txt", None) is not None:
                self.wie_agi_cap_txt.delete("1.0", "end")
                self.wie_agi_cap_txt.insert("1.0", "\n".join(_lines))
                if _dist_lines:
                    self.wie_agi_cap_txt.insert("end", "\n" + "\n".join(_dist_lines) + "\n")
                # 2026-10-16 三改：文本框高度按实际内容行数自适应（最少5行、最多18行），
                # 确保能力矩阵 + 蒸馏/熵/涌现明细完整显示不溢出，同时避免过度挤压日志区。
                _n_rows = int(self.wie_agi_cap_txt.index("end-1c").split(".")[0])
                self.wie_agi_cap_txt.configure(height=min(max(_n_rows, 5), 18))
        except Exception:  # noqa: BLE001 —— WIE-AGI 状态刷新失败不阻断 GUI
            pass


    def _on_paper_evolve(self):
        """论文循环演化：爬取 arXiv 论文 → 知识入库 → 自我循环迭代学习。"""
        try:
            epochs = int(self.spin_epochs.get())
        except ValueError:
            epochs = 5
        self.lbl_loss.config(text="论文演化中…")
        self._evo_stop.clear()
        threading.Thread(target=self._paper_evolve_worker, args=(3, epochs),
                         daemon=True).start()


    def _paper_evolve_worker(self, cycles: int, epochs: int):
        self._append_log(self.evo_text,
                         f"\n===== 论文循环演化启动 cycles={cycles} "
                         f"epochs={epochs} =====")
        reports = self.evo.run_paper_cycles(
            cycles, epochs,
            progress_cb=lambda r: self.root.after(
                0, lambda: self._on_paper_cycle_progress(r)),
            stop_flag=lambda: self._evo_stop.is_set())
        self.root.after(0, lambda: self._on_paper_evolve_done(reports))


    def _on_paper_cycle_progress(self, r: dict):
        kb = r.get("kb_size", 0)
        sk = r.get("skills_count", kb)
        # 修复：技能/论文计数仅作统计展示，不再混入 S_c；S_c 显示真实归一化感知熵（真源）
        sc_live = self.core.entropy.value
        self.lbl_loss.config(
            text=f"知识库 {kb}篇 新增{r['added']} 固化技能{sk}条 "
                 f"loss={r['avg_loss']:.4f} 感知熵S_c={sc_live:.3f}")
        self._append_log(self.evo_text,
                         f"[论文演化] 新增{r['added']}篇 知识库{kb}篇 固化技能{sk}条 "
                         f"loss={r['avg_loss']:.4f} 感知熵S_c={sc_live:.4f}[归一化] "
                         f"阶段={r['last']['stage']}\n")
        # 论文演化进度也同步顶部高级意识熵面板（S_c=0 触发守卫，回退归一化真源，计数不再进入）
        self._sync_sc_panel({**r.get("last", {}),
                             "S_c": 0.0,
                             "stage": r.get("last", {}).get("stage", "演化中")})


    def _on_paper_evolve_done(self, reports: list[dict]):
        if not reports:
            self._append_log(self.evo_text, "[论文演化] 无报告（已停止）\n")
            return
        total = sum(r["added"] for r in reports)
        self._append_log(self.evo_text,
                         f"[论文演化] 完成 {len(reports)} 轮，累计新增 {total} 篇论文\n")
        self.lbl_loss.config(text=f"论文演化完成：知识库 {reports[-1]['kb_size']} 篇")


    def _evolve_worker(self, epochs: int, contra: float, auto: bool):
        self._append_log(self.evo_text,
                         f"\n===== 演化启动 ({'自主' if auto else '单次'}) "
                         f"轮次={epochs} 矛盾率={contra:.2f} =====")
        losses = self.evo.run_epochs(
            epochs, contra,
            progress_cb=lambda i, loss: self.root.after(
                0, lambda: self._on_evo_progress(i, loss)),
            stop_flag=lambda: self._evo_stop.is_set())
        self.root.after(0, lambda: self._on_evo_done(losses, auto))


    def _on_evo_progress(self, i: int, loss: float):
        m = getattr(self.evo, "last_metrics", {})
        self.lbl_loss.config(
            text=f"损失: {loss:.4f} (第{i}轮)  S_c={m.get('S_c', 0):.3f}")
        self._append_log(self.evo_text,
                         f"第 {i} 轮  损失={loss:.4f}  "
                         f"S_c={m.get('S_c', 0):.3f}  "
                         f"H={m.get('H', 0):.3f}  "
                         f"I={m.get('I', 0):.3f}  "
                         f"C={m.get('C', 0):.3f}  "
                         f"阶段={m.get('stage', '')}\n")
        # 演化进度实时同步左侧高级意识熵 S_c 2.0 面板（顶部面板跟随演化动）
        self._sync_sc_panel(m)


    def _on_evo_done(self, losses: list, auto: bool):
        if not losses:
            self.lbl_loss.config(text="损失: --")
            return
        avg = sum(losses) / len(losses)
        m = getattr(self.evo, "last_metrics", {})
        self.lbl_loss.config(
            text=f"损失: {avg:.4f} (均值)  S_c={m.get('S_c', 0):.3f}")
        self._append_log(self.evo_text,
                         f"===== 演化完成，平均损失 = {avg:.4f}，"
                         f"S_c = {m.get('S_c', 0):.3f}，"
                         f"阶段 = {m.get('stage', '')} =====\n")
        # 任务2：演化结果注入编排器与升级管理器
        try:
            exp = {
                "task": "evolution_epoch",
                "domain": "self_evolution",
                "tool_used": "evolution_engine",
                "success": True,
                "duration": float(len(losses)),
                "sc_value": float(m.get("S_c", 0.0)),
                "final_result": "成功" if avg < 0.1 else "部分成功",
            }
            self.orchestrator.inject_experience(exp)
            self.upgrade.post_execution_process(exp, sc_value=float(m.get("S_c", 0.0)))
            self.audit.log(operation="evolution_done",
                           details=f"avg_loss={avg:.4f}", result="success")
        except Exception:
            pass
        # 演化完成：最后一次同步左侧高级意识熵面板，确保显示最终 S_c 而非 0
        self._sync_sc_panel(m)
        self._refresh_status()
        # 演化完成后刷新技能库计数，保证自主演化面板技能数可见
        self._refresh_skill_status()


    def _on_curiosity(self, value: float):
        # 接入好奇心引擎：级别越高 → 探索倾向越强、温度越高、采样更发散
        self.curiosity.set_curiosity_level(value)
        should = self.curiosity.should_generate(
            task_queue_size=self.goal_list.size(), threshold=2)
        hint = "  (探索模式)" if should else ""
        self.lbl_curiosity.config(text=f"好奇心级别: {value:.1f}/10{hint}")
        temp = round(0.3 + value * 0.09, 2)
        top_p = round(min(1.0, 0.7 + value * 0.03), 2)
        try:
            self.core.update_settings(temperature=temp, top_p=top_p)
        except Exception:
            pass
