# desktop_gui_parts/gui_chain_mixin.py —— P2-1 拆分产物：MainGUI ChainTabMixin 职责方法（原样迁出，不改业务逻辑）
from __future__ import annotations

from desktop_gui_parts.common import *  # noqa: F401,F403
__all__ = ["ChainTabMixin"]


class ChainTabMixin:
    def _build_chain_tab(self, parent: ttk.Frame):
        """Tab6「思维逻辑链」页（2026-10-13 精简整合）。

        已删除上方「思维逻辑链（thinking）」展示窗口（用户反馈鸡肋无用），
        保留并整合下方窗口：
          row0：系统状态与黑盒解说（状态条 + 熵条 + 黑盒解说文案，合并单框）
          row1：wgh 任务信号日志（logs/wgh_run_loop_audit.jsonl 尾部）
          row2：长时自动化任务面板（任务描述 + 启动/停止 + 实时任务日志）

        [P3-20261012] 移除上区右侧「意识熵黑盒可视化（放大）」重复小窗
        （chain_net_canvas，与 Tab3 net_canvas 内容重复）；Tab3「意识熵可视化」
        页保持不变，_draw_net 参数化签名保留向后兼容。
        """
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(0, weight=0)   # 系统状态与黑盒解说（固定紧凑）
        parent.grid_rowconfigure(1, weight=1)   # wgh 任务信号日志
        parent.grid_rowconfigure(2, weight=3)   # 长时自动化任务面板（核心交互区）

        # ---- 0) 系统状态与黑盒解说（原上区 status + 黑盒解说合并为单框）----
        box = ttk.LabelFrame(parent, text=" 系统状态与黑盒解说 ", padding=3)
        box.grid(row=0, column=0, sticky="ew", padx=4, pady=(4, 2))
        box.grid_columnconfigure(0, weight=1)
        status = ttk.Frame(box, style="Right.TFrame")
        status.grid(row=0, column=0, sticky="ew", padx=2, pady=(0, 2))
        self.chain_status_label = ttk.Label(status, text="S_c: -- | 状态: --",
                                            font=("Microsoft YaHei UI", 9, "bold"))
        self.chain_status_label.pack(side="left", padx=2)
        self.chain_critical_label = ttk.Label(status, text="",
                                              font=("Microsoft YaHei UI", 9, "bold"))
        self.chain_critical_label.pack(side="left", padx=2)
        self.chain_entropy_bar = ttk.Progressbar(status, orient="horizontal",
                                                 length=180, mode="determinate")
        self.chain_entropy_bar.pack(side="left", padx=6)
        self.chain_summary_label = tk.Label(box, text="（黑盒解说：等待熵数据）",
                                            font=("Microsoft YaHei UI", 9),
                                            fg="#475569", bg=BG, justify="left",
                                            anchor="w", wraplength=980)
        self.chain_summary_label.grid(row=1, column=0, sticky="ew",
                                      padx=2, pady=(0, 2))
        # ---- [P3-20261107] 六阶段事件源自动发现（只读状态条，后台线程刷新）----
        # [P3-LAYOUT-FIX-20261107] 原置于 box row=3，被好奇心 Text(height=10)
        # 挤出可视区导致主屏看不到；现上移至 row=2（好奇心 Text 顺延到 row=3）。
        self.chain_stage_label = tk.Label(
            box, text="（六阶段事件源：自动发现中…）",
            font=("Microsoft YaHei UI", 9), fg="#0F766E", bg=BG,
            justify="left", anchor="w", wraplength=980)
        self.chain_stage_label.grid(row=2, column=0, sticky="ew", padx=2, pady=(0, 2))

        # [V3-CURIOSITY-20261023] 新增好奇心探索解说：实时展示 WGH 在探索/改进什么。
        # [V3FIX-20261023] 好奇解说改可滚动只读 Text 区承载（替代 Label，长文可滚动）。
        cur_frame = ttk.Frame(box)
        cur_frame.grid(row=3, column=0, sticky="ew", padx=2, pady=(0, 2))
        cur_frame.grid_columnconfigure(0, weight=1)
        self.chain_curiosity_text = tk.Text(
            cur_frame, wrap="word", height=7,
            font=("Microsoft YaHei UI", 9),
            bg=BG, fg="#0F766E", relief="flat", bd=0,
            padx=4, pady=2, state="disabled")
        self.chain_curiosity_text.grid(row=0, column=0, sticky="nsew")
        cur_scroll = ttk.Scrollbar(cur_frame,
                                   command=self.chain_curiosity_text.yview)
        cur_scroll.grid(row=0, column=1, sticky="ns")
        self.chain_curiosity_text.configure(yscrollcommand=cur_scroll.set)

        # ---- 下区：wgh 任务信号日志 ----
        lower = ttk.LabelFrame(
            parent,
            text=" wgh 任务信号日志（logs/wgh_run_loop_audit.jsonl 尾部）",
            padding=3)
        lower.grid(row=1, column=0, sticky="nsew", padx=4, pady=(2, 4))
        lower.grid_rowconfigure(1, weight=1)   # 权重落在表格所在行，表格可纵向伸展
        lower.grid_columnconfigure(0, weight=1)
        cols = ("ts", "agent", "goal", "iter", "status", "artifact")
        self.wgh_event_tree = ttk.Treeview(lower, columns=cols, show="headings",
                                           height=6)
        for cid, ctext, cw in (("ts", "时间", 80), ("agent", "Agent", 140),
                               ("goal", "任务", 150), ("iter", "轮次", 48),
                               ("status", "状态", 72), ("artifact", "产物", 200)):
            self.wgh_event_tree.heading(cid, text=ctext)
            self.wgh_event_tree.column(cid, width=cw, anchor="w",
                                       stretch=(cid == "artifact"))
        self.wgh_event_tree.grid(row=1, column=0, sticky="nsew")
        wgh_scroll = ttk.Scrollbar(lower, command=self.wgh_event_tree.yview)
        wgh_scroll.grid(row=1, column=1, sticky="ns")
        self.wgh_event_tree.configure(yscrollcommand=wgh_scroll.set)
        self.wgh_event_tree.tag_configure("wgh_ok", background="#F0FDF4",
                                          foreground="#166534")
        self.wgh_event_tree.tag_configure("wgh_fail", background="#FEF2F2",
                                          foreground="#B91C1C")

        # ---- 第三区：长时自动化任务并行窗口（2026-10-13）----
        # 需求：思维链 Tab 内可独立并行运行长时任务，不阻塞对话窗口。
        # 后台线程直调 cognitive._run_long_task_workflow（长时自愈闭环），
        # 通过 progress_cb 实时回显轮次/失败反馈/核验结果；停止按钮置位
        # 共享取消事件 _TASK_CANCEL_EVT（与对话停止共用同一事件）。
        self.lt_panel = ttk.LabelFrame(
            parent, text=" 长时自动化任务（并行 · 自愈闭环：全部跑通+核验通过才算完成）",
            padding=3)
        self.lt_panel.grid(row=2, column=0, sticky="nsew", padx=4, pady=(2, 4))
        self.lt_panel.grid_columnconfigure(1, weight=1)
        self.lt_panel.grid_rowconfigure(3, weight=1)

        ttk.Label(self.lt_panel, text="任务描述：",
                  font=("Microsoft YaHei UI", 9)).grid(
            row=0, column=0, sticky="nw", padx=(2, 4), pady=(2, 2))
        self.lt_input_text = tk.Text(
            self.lt_panel, wrap="word", height=3,
            font=("Microsoft YaHei UI", 9), bg="#FFFFFF", fg="#1E293B",
            relief="solid", bd=1, padx=4, pady=2)
        self.lt_input_text.grid(row=0, column=1, columnspan=3, sticky="ew",
                                padx=2, pady=(2, 2))
        self.lt_input_text.insert(
            "1.0", "示例：把 D:\\work 下所有数据文件自动化跑通并核验通过（长时任务会自动迭代直到全部通过）")

        ctrl = ttk.Frame(self.lt_panel, style="Right.TFrame")
        ctrl.grid(row=1, column=0, columnspan=4, sticky="ew", padx=2, pady=2)
        self.lt_start_btn = ttk.Button(ctrl, text="启动长时任务",
                                       command=self._start_long_task)
        self.lt_start_btn.pack(side="left", padx=2)
        self.lt_stop_btn = ttk.Button(ctrl, text="停止", state="disabled",
                                      command=self._stop_long_task)
        self.lt_stop_btn.pack(side="left", padx=2)
        self.lt_status_var = tk.StringVar(value="空闲")
        ttk.Label(ctrl, textvariable=self.lt_status_var,
                  font=("Microsoft YaHei UI", 9, "bold"),
                  foreground="#475569").pack(side="left", padx=8)

        ttk.Label(self.lt_panel,
                  text="任务日志（实时回显轮次/失败反馈/核验结果）：",
                  font=("Microsoft YaHei UI", 9)).grid(
            row=2, column=0, columnspan=4, sticky="w", padx=(2, 4), pady=(2, 0))
        self.lt_log_text = tk.Text(
            self.lt_panel, wrap="word", height=10,
            font=("Microsoft YaHei UI", 9), bg="#0F172A", fg="#E2E8F0",
            relief="flat", padx=4, pady=2, state="disabled")
        self.lt_log_text.grid(row=3, column=0, columnspan=4, sticky="nsew",
                              padx=2, pady=(0, 2))
        lt_scroll = ttk.Scrollbar(self.lt_panel, command=self.lt_log_text.yview)
        lt_scroll.grid(row=3, column=4, sticky="ns")
        self.lt_log_text.configure(yscrollcommand=lt_scroll.set)

        # 长时任务运行状态：支持并行（每任务独立线程），任务编号自增
        self._lt_seq = 0
        self._lt_tasks: list[dict] = []
        self._refresh_chain_tab()


    def _lt_log(self, text: str) -> None:
        """长时任务日志追加（仅由主线程 / root.after 回调调用）。"""
        try:
            self._append_log(self.lt_log_text, text)
        except Exception:  # noqa: BLE001
            pass


    def _get_lt_task(self, task_id: int):
        for t in self._lt_tasks:
            if t.get("id") == task_id:
                return t
        return None


    def _update_lt_status(self) -> None:
        running = sum(1 for t in self._lt_tasks if t.get("running"))
        if running:
            self.lt_status_var.set(
                f"运行中任务数: {running} · 与对话并行，不阻塞主链")
            self.lt_stop_btn.config(state="normal")
        else:
            self.lt_status_var.set("空闲")
            self.lt_stop_btn.config(state="disabled")


    def _start_long_task(self) -> None:
        """启动长时自动化任务：独立 daemon 线程直调 cognitive 长时自愈闭环。

        与对话窗口并行不互斥（对话主链不受阻塞）；支持多任务并行（每任务
        独立线程，日志区按 [长时#N] 前缀区分）。新任务开始前复位共享取消
        事件，避免上次停止信号残留导致新任务立即被取消（与 5087/5824
        stop 修复同模式）。
        """
        desc = self.lt_input_text.get("1.0", "end-1c").strip()
        if not desc:
            messagebox.showinfo("长时任务", "请先输入任务描述。")
            return
        try:
            _api_server._TASK_CANCEL_EVT.clear()
        except Exception:  # noqa: BLE001
            pass
        self._lt_seq += 1
        task_id = self._lt_seq
        task = {"id": task_id, "thread": None, "running": True, "desc": desc}
        self._lt_tasks.append(task)
        self._lt_log(f"\n[长时#{task_id}] 启动: {desc[:80]}\n")
        self._update_lt_status()

        def _cb(evt: dict) -> None:
            """后台线程进度回调 → root.after 排入主线程安全回写 UI。"""
            try:
                self.root.after(0, lambda e=evt: self._lt_on_event(task_id, e))
            except Exception:  # noqa: BLE001
                pass

        def _worker(tid: int, desc: str) -> None:
            try:
                res = self.core._run_long_task_workflow(desc, progress_cb=_cb)
                done = bool(res and res.get("long_task_done"))
                attempts = (res or {}).get("long_task_attempts", "?")
                self.root.after(
                    0, lambda r=res, d=done, a=attempts:
                    self._lt_finish(tid, d, a, r))
            except Exception as exc:  # noqa: BLE001
                self.root.after(0, lambda e=exc: self._lt_finish(tid, False, "?", e))

        threading.Thread(target=_worker, args=(task_id, desc), daemon=True,
                         name=f"long-task-{task_id}").start()


    def _lt_on_event(self, task_id: int, evt: dict) -> None:
        """实时回显长时任务事件（主线程）：轮次 / 失败反馈 / 核验结果。"""
        try:
            if self._get_lt_task(task_id) is None:
                return
            etype = evt.get("type", "")
            att = evt.get("attempt", 0)
            if etype == "plan":
                self._lt_log(f"  [长时#{task_id}] 第{att}轮 规划: {evt.get('note', '')}\n")
            elif etype == "exec":
                self._lt_log(f"  [长时#{task_id}] 第{att}轮 执行: "
                             f"共 {evt.get('step_count', 0)} 个步骤\n")
            elif etype == "verify":
                self._lt_log(f"  [长时#{task_id}] 第{att}轮 自检核验…\n")
            elif etype == "round":
                sf = evt.get("step_fail", 0)
                vf = evt.get("verify_fail", 0)
                self._lt_log(
                    f"  [长时#{task_id}] 第{att}轮 结果: 步骤失败 {sf} 个"
                    f" / 核验未通过 {vf} 项\n")
                for sr in evt.get("step_results", [])[:6]:
                    self._lt_log(f"      - {str(sr)[:120]}\n")
                for vr in evt.get("verify_records", [])[:4]:
                    if not vr.get("ok"):
                        self._lt_log(f"      ! {vr.get('path', '')}: "
                                     f"{str(vr.get('verdict', ''))[:100]}\n")
            elif etype == "trunc":
                self._lt_log(f"  [长时#{task_id}] 检测到文本截断，自动补齐重生成\n")
            elif etype in ("done", "stop", "cap", "converge"):
                self._lt_log(f"  [长时#{task_id}] {evt.get('note', etype)}\n")
        except Exception:  # noqa: BLE001
            pass


    def _lt_finish(self, task_id: int, done: bool, attempts, res=None) -> None:
        """长时任务收尾（主线程回调）。"""
        t = self._get_lt_task(task_id)
        if t is not None:
            t["running"] = False
        try:
            if isinstance(res, BaseException):
                self._lt_log(f"[长时#{task_id}] 异常终止: {res}\n")
            elif done:
                self._lt_log(f"[长时#{task_id}] 完成: 全部跑通+核验通过"
                             f"（{attempts} 轮）\n")
            else:
                self._lt_log(f"[长时#{task_id}] 未完成·持续迭代中"
                             f"（{attempts} 轮），详见交接报告\n")
        except Exception:  # noqa: BLE001
            pass
        self._update_lt_status()


    def _stop_long_task(self) -> None:
        """停止所有运行中的长时任务：置位共享取消事件 _TASK_CANCEL_EVT。

        （与对话停止共用同一事件：长时任务在当前轮安全停止，不阻塞。）
        """
        try:
            _api_server._TASK_CANCEL_EVT.set()
            self._lt_log("[长时] 已发送停止信号（共享取消事件置位），"
                         "长时任务将在当前轮安全停止\n")
        except Exception as exc:  # noqa: BLE001
            self._lt_log(f"[长时] 停止信号发送失败: {exc}\n")


    def _refresh_chain_tab(self):
        """Tab6 页 2s 周期刷新：黑盒解说 / 状态条 / wgh 事件流。

        [THINK_COUNT_FIX-20261017] 取消 thinking 全文展示：黑盒解说仅显示
        「思维链 N 字符」数字字符计数（每轮独立，不跨任务累加）；thinking
        数据仍完整保留在 history 中（生成与存储不变），展示层不再渲染全文。
        """
        if not hasattr(self, "wgh_event_tree"):
            return
        # [P3-LAYOUT-FIX-20261107] 六阶段状态条刷新提到 try 之前：
        # 后续黑盒解说/心跳任一环节异常时，状态条也不会永久停在「自动发现中…」。
        try:
            self._refresh_stage_discovery()
        except Exception:  # noqa: BLE001
            pass
        try:
            # [THINK_COUNT_FIX-20261017] 取最近一条 assistant 的 thinking 仅用于
            # 字符计数（len(think)），不再回跳更早轮、不再渲染 thinking 全文。
            think = ""
            for _m in reversed(list(getattr(self.core, "history", []) or [])):
                if isinstance(_m, dict) and _m.get("role") == "assistant":
                    think = str(_m.get("thinking", "") or "").strip()
                    break

            # CHAIN_ROLL_FIX_20261013：执行期占位行实时字符递增（固定一句、
            # 数字原地滚动递增，禁止追加拼接）。定位一律用 busy_ph tag 起点 +
            # lineend 整行替换，杜绝静态行列索引漂移导致旧句残留/新句追加。
            if getattr(self, "_busy", False):
                _ph_rng = self.chat_text.tag_ranges("busy_ph")
                if _ph_rng:
                    try:
                        _ent = getattr(self, "_entropy_chars", None) or {}
                        # CHAIN_RESET_FIX_20261013：占位计数基数只取本轮输入长度，
                        # 不读 topic_total（跨任务滚动累计）→ 每轮独立滚动、不继承上轮。
                        _base = int(getattr(self, "_busy_ph_base", 0) or 0)
                        _cnt = int(getattr(self, "_busy_ph_chars", 0) or 0)
                        # 每次心跳至少 +1（数字逐位递增）；真实累计暴涨时跳到真实值
                        _cnt = max(_cnt + 1, _base)
                        self._busy_ph_chars = _cnt
                        _txt = f"思维链 {_cnt} 字符"
                        # tag_ranges 返回 Tcl_Obj，必须显式转 str 才能拼接索引表达式
                        _s = str(_ph_rng[0])
                        if self.chat_text.get(_s, _s + " lineend") != _txt:
                            self.chat_text.config(state="normal")
                            self.chat_text.delete(_s, _s + " lineend")
                            self.chat_text.insert(_s, _txt)
                            # 重新标记新占位句区间（含数字长度，行尾不含换行）
                            self.chat_text.tag_add(
                                "busy_ph", _s,
                                self.chat_text.index(f"{_s}+{len(_txt)}c"))
                            self.chat_text.config(state="disabled")
                    except Exception:  # noqa: BLE001
                        pass

            # 2) 黑盒数值与解说（entropy_lang 只读翻译层）
            try:
                _sc = float(self.core.entropy.value or 0.0)
            except Exception:  # noqa: BLE001
                _sc = 0.0
            _state = str(getattr(self.core.entropy, "state", "") or "")
            _regime = str(getattr(self.core.entropy, "regime", "") or "")
            _comp = (self._last_entropy_detail.get("components") or {})
            try:
                from backend.core.entropy_lang import (  # noqa: E402
                    translate_state as _ts, build_entropy_summary as _bes)
                self.chain_status_label.config(
                    text=f"S_c: {_sc:.4f} | {_state} | {_ts(_state)}")
                self.chain_entropy_bar["value"] = max(0.0, min(100.0, _sc * 100.0))
                if str(_state).upper() == "CRITICAL":
                    self.chain_critical_label.config(
                        text="⚠ CRITICAL：建议触发干预或降载", foreground="#EF4444")
                else:
                    self.chain_critical_label.config(text="", foreground=BG)
                _bes_txt = "黑盒解说：\n" + _bes(_sc, _state, _regime, _comp)
                # P5_FIX 2026-10-13: 思维链与黑盒解说同步——有 thinking 时
                # 追加思维链展示。
                # [THINK_COUNT_FIX-20261017] 取消 thinking 全文展示：仅显示
                # 数字字符计数（每轮独立，不跨任务累加）；thinking 数据仍
                # 完整保留在 history 中（生成与存储不变），展示层不再渲染全文。
                if think:
                    _bes_txt += f"\n\n思维链 {len(think)} 字符"
                self.chain_summary_label.config(text=_bes_txt)
            except Exception:  # noqa: BLE001 —— 翻译层故障不阻塞数值展示
                self.chain_status_label.config(text=f"S_c: {_sc:.4f} | {_state}")
            # [V3-CURIOSITY-20261023] 好奇心探索解说同步：读 state + 探索/写回日志，
            # 生成中文解说（数据源缺失或异常时静默降级，不阻塞主面板）。
            # [V3FIX-20261023] 解说写入可滚动只读 Text 区。
            try:
                from backend.core.curiosity_explain import (  # noqa: E402
                    build_curiosity_summary as _bcs)
                _c_text = _bcs()
                self.chain_curiosity_text.config(state="normal")
                self.chain_curiosity_text.delete("1.0", "end")
                self.chain_curiosity_text.insert("1.0", _c_text)
                self.chain_curiosity_text.see("1.0")
                self.chain_curiosity_text.config(state="disabled")
            except Exception:  # noqa: BLE001
                self.chain_curiosity_text.config(state="normal")
                self.chain_curiosity_text.delete("1.0", "end")
                self.chain_curiosity_text.insert(
                    "1.0", "（好奇心探索解说：读取失败，稍后自动重试）")
                self.chain_curiosity_text.config(state="disabled")
            # CHAT_API_FIX：具身熵字符计数随 2s 心跳刷新（流式渲染期间由
            # _typewriter_tick 每 tick 增量更新，此处兜底同步 WGH 标题/计数条）
            self._update_entropy_char_label()
            self._refresh_wgh_events()
        except Exception:  # noqa: BLE001 —— 读取失败降级提示，不阻塞主界面
            self.chain_curiosity_text.config(state="normal")
            self.chain_curiosity_text.delete("1.0", "end")
            self.chain_curiosity_text.insert("1.0", "（好奇心探索解说：读取失败，稍后自动重试）")
            self.chain_curiosity_text.config(state="disabled")


    def _refresh_stage_discovery(self):
        """[P3-20261107] 六阶段事件源自动发现：后台线程刷新，5s 一次，不阻塞 UI。

        事件源不写死路径：由 StageAutoDiscovery 扫描 memory/evolution、logs 等目录
        自动发现；阶段归属靠「阶段型字段自证 + 类型指纹词法」打分，未知类型自动
        留痕（logs/stage_unmapped_events.jsonl），新增事件源无需改代码即生效。
        """
        if not hasattr(self, "chain_stage_label"):
            return
        # [P3-UI-FIX-20261107] 线程只算文本、主线程写控件：原实现由后台线程
        # 调 self.after(0, _apply) 回写，跨线程操作 Tk 在校验严格时直接抛异常
        # 并被 except 静默吞掉，导致状态条永远停在占位文本（真机实测 0% 变化）。
        _cached = getattr(self, "_stage_text_cache", "")
        if _cached:
            try:
                if str(self.chain_stage_label.cget("text")) != _cached:
                    self.chain_stage_label.config(text=_cached)
            except Exception:  # noqa: BLE001
                pass
        now = time.time()
        if now < getattr(self, "_stage_next_at", 0.0):
            return
        if getattr(self, "_stage_busy", False):
            return
        self._stage_next_at = now + 5.0
        self._stage_busy = True

        def _work():
            try:
                from backend.core.stage_autodiscover import StageAutoDiscovery
                disc = getattr(self, "_stage_disc", None)
                if disc is None:
                    disc = StageAutoDiscovery()
                    self._stage_disc = disc
                snap = disc.snapshot(use_cache=False)
                line = disc.render_line(snap)
                # [P6-20261107] 活跃源显示已回填的主阶段标签（无阶段则不加缀，不猜）
                tops = "  ".join(
                    "%s:%s%s" % (str(p.get("path", "")).split("/")[-1],
                                 p.get("recent", 0),
                                 ("[" + str(p.get("stage")) + "]") if p.get("stage") else "")
                    for p in (snap.get("per_source") or [])[:4]
                )
                text = line + ("    活跃源 " + tops if tops else "")
            except Exception as exc:  # noqa: BLE001 —— 发现失败降级提示，不影响主界面
                text = "六阶段事件源：自动发现异常（%s），稍后重试" % type(exc).__name__
            finally:
                self._stage_busy = False
            # 只落缓存，控件写入一律由主线程在下一 tick 完成（线程安全）
            self._stage_text_cache = text
            self._stage_next_at = 0.0

        threading.Thread(target=_work, daemon=True).start()

    def _refresh_wgh_events(self):
        """读 wgh_run_loop_audit.jsonl 尾部 N 条事件渲染到下区（只读）。"""
        if not hasattr(self, "wgh_event_tree"):
            return
        tree = self.wgh_event_tree
        tree.delete(*tree.get_children())
        path = ENGINE_ROOT / "logs" / "wgh_run_loop_audit.jsonl"
        if not path.exists():
            tree.insert("", "end", values=("--", "--", "--",
                                           "WGH 审计日志暂缺（等待子智能体循环写入）", "--"))
            return
        rows: list[dict] = []
        try:
            from collections import deque
            with path.open("r", encoding="utf-8") as fh:
                tail = deque(fh, maxlen=self._WGH_EVENT_TAIL)
            _uniq: dict = {}
            for line in tail:
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if isinstance(obj, dict):
                    _key = (str(obj.get("ts", "")),
                            str(obj.get("iter", "")),
                            str(obj.get("agent", "")),
                            str(obj.get("goal", "")),
                            str(obj.get("artifact_id", "")))
                    _uniq[_key] = obj  # 保留同键最后一条（最新状态）
            rows = list(_uniq.values())
        except Exception:  # noqa: BLE001 —— 日志读取失败降级为占位行
            tree.insert("", "end", values=("--", "--", "--", "日志读取失败", "--"))
            return
        if not rows:
            _last_act = self._wgh_last_activity_text()
            tree.insert("", "end", values=("--", "--", "--", "--",
                                           ("无新任务（最近活动 %s）" % _last_act)
                                           if _last_act else
                                           "无活动任务（等待 WGH 新任务落盘）", "--"))
            return
        for o in reversed(rows):  # 最新在上
            ts = str(o.get("ts", ""))[11:19] or "--:--:--"
            agent = str(o.get("agent", "?"))[:16]
            goal = str(o.get("goal", "") or "")[:18]
            it = str(o.get("iter", "?"))
            ok = bool(o.get("success"))
            art = str(o.get("artifact_id", "")) or "--"
            if len(art) > 32:
                art = art[:29] + "..."
            tree.insert("", "end",
                        values=(ts, agent, goal, it,
                                "成功" if ok else "失败/停止", art),
                        tags=("wgh_ok" if ok else "wgh_fail"))


    def _wgh_last_activity_text(self) -> str:
        """[P2-WGH-20261024] 无审计行时读 subagent_state.json 最近活动时间。"""
        try:
            sf = ENGINE_ROOT / "data" / "subagent_state.json"
            if not sf.exists():
                return ""
            st = json.loads(sf.read_text(encoding="utf-8"))
            acts = st.get("agents") if isinstance(st, dict) else None
            if not isinstance(acts, dict):
                acts = st.get("agent_states") or {}
            best = ""
            for _a in (acts.values() if isinstance(acts, dict) else []):
                if not isinstance(_a, dict):
                    continue
                la = _a.get("last_activity") or ""
                if la and la > best:
                    best = la
            if not best:
                return ""
            return best[5:16].replace("T", " ")
        except Exception:  # noqa: BLE001
            return ""


    @staticmethod
    def _iter_trace_file() -> Path:
        return PROJECT_ROOT / "memory" / "evolution" / "entropy_iter_trace.jsonl"




    def _refresh_blackbox_view(self, force: bool = False) -> None:
        """刷新黑盒解说面板：S_c → 状态 → 区间 → 复杂度 → 解说文案。

        无数据时显示占位；读取异常静默保留上次内容；UI 异常静默不阻断主刷新循环。
        """
        try:
            if not getattr(self, "blackbox_text", None):
                return
            now = time.time()
            last = getattr(self, "_blackbox_last_refresh", None)
            if not force and last is not None \
                    and now - last < self._ENTROPY_ITER_TRACE_REFRESH_S:
                return
            self._blackbox_last_refresh = now

            sc = self.core.entropy.get_sc()
            sc_raw = sc.get("sc", None) if isinstance(sc, dict) else None
            if sc_raw is None:
                sc_raw = getattr(self.core, "entropy", None)
                sc_raw = sc_raw.get_current_sc() if sc_raw else None

            if sc_raw is None:
                text = "（黑盒解说：等待熵数据）"
            else:
                _sc = float(sc_raw)
                _state = "N/A"
                _regime = "N/A"
                _comp = {}
                try:
                    ed = getattr(self.core.entropy, "get_current_state", None)
                    if ed:
                        s = ed()
                        if isinstance(s, dict):
                            _state = s.get("state", "N/A")
                            _regime = s.get("regime", "N/A")
                            _comp = s.get("components", {})
                except Exception:
                    pass
                try:
                    from backend.core.entropy_lang import build_entropy_summary as _bes
                    text = "黑盒解说：\n" + _bes(_sc, _state, _regime, _comp)
                except Exception:
                    text = f"（黑盒解说：S_c={_sc:.4f} | {_state} | {_regime}）"

            self.blackbox_text.config(state="normal")
            self.blackbox_text.delete("1.0", "end")
            self.blackbox_text.insert("1.0", text)
            self.blackbox_text.config(state="disabled")
        except Exception:  # noqa: BLE001（UI 异常静默，不阻断主刷新循环）
            pass


    def _immune_gui_approver(self, action: dict, risk: str) -> str:
        """免疫层批准决策（GUI 弹窗）。

        在聊天 worker 线程中被批准门调用：回主线程弹出模态对话框，
        用户选择 允许一次 / 始终允许 / 拒绝。180 秒无响应按 deny 处理。
        返回契约: allow / allow_once / allow_forever / deny。
        """
        outcome: list[str] = []
        done = threading.Event()

        def _ask() -> None:
            try:
                top = tk.Toplevel(self.root)
                top.title("免疫层 · 操作批准" if risk != "critical" else "极危险操作 · 必须人工审批")
                top.attributes("-topmost", True)
                top.resizable(False, False)
                frm = ttk.Frame(top, padding=16)
                frm.pack(fill="both", expand=True)
                tool = str(action.get("tool") or "?")
                args = action.get("arguments") or {}
                bits = []
                for k in ("path", "file_path", "url", "command", "code",
                          "pkg", "package", "target", "tool"):
                    v = args.get(k) if isinstance(args, dict) else None
                    if isinstance(v, str) and v.strip():
                        bits.append(f"{k}={v[:160]}")
                summary = ", ".join(bits)[:500] or "(无参数摘要)"
                ttk.Label(frm, text=f"检测到 {risk.upper()} 风险操作",
                          font=("Microsoft YaHei UI", 13, "bold")).pack(anchor="w")
                ttk.Label(frm, text=f"工具: {tool}", wraplength=460).pack(anchor="w", pady=(10, 0))
                ttk.Label(frm, text=f"参数: {summary}", wraplength=460,
                          justify="left").pack(anchor="w", pady=(4, 0))
                ttk.Label(frm, text="是否批准该工具调用？", wraplength=460).pack(anchor="w", pady=(12, 0))
                if risk == "critical":
                    ttk.Label(frm, text="极危险操作：需人工明确批准；180 秒无响应将自动拒绝，不允许“始终允许”。",
                              foreground="#b00020", wraplength=460,
                              justify="left").pack(anchor="w", pady=(4, 0))
                btns = ttk.Frame(frm)
                btns.pack(anchor="e", pady=(12, 0))
                res: list[str] = ["deny"]
                ttk.Button(btns, text="拒绝",
                           command=lambda: (res.__setitem__(0, "deny"), top.destroy())).pack(side="left", padx=4)
                ttk.Button(btns, text="允许一次",
                           command=lambda: (res.__setitem__(0, "allow_once"), top.destroy())).pack(side="left", padx=4)
                if risk != "critical":
                    ttk.Button(btns, text="始终允许",
                               command=lambda: (res.__setitem__(0, "allow_forever"), top.destroy())).pack(side="left", padx=4)
                try:
                    top.grab_set()
                    self.root.wait_window(top)
                except Exception:  # noqa: BLE001
                    pass
                outcome.append(res[0])
            except Exception:  # noqa: BLE001
                outcome.append("deny")
            finally:
                done.set()

        try:
            self.root.after(0, _ask)
            done.wait(timeout=180)
        except Exception:  # noqa: BLE001
            pass
        return outcome[0] if outcome else "deny"


    def _start_integrity_guard(self) -> None:
        """主循环就绪后再启动守卫（首轮比对必须落在 mainloop 内，弹窗才可用）。"""
        guard = getattr(self, "_guard", None)
        if guard is None:
            return
        try:
            guard.start()
            self._log_diag("integrity guard started (deferred)")
        except Exception as _exc:  # noqa: BLE001
            self._log_diag("integrity guard deferred start error: " + repr(_exc))


    def _integrity_auto_absorb_log(self, changes: list) -> None:
        """[INTEGRITY_AUTO_ABSORB-2026-09-29] 方案A：自动放行审计。

        把本次被守卫检测到的外部改动（变更文件清单 + kind + 阶段）与
        auto_absorb 原因写入 logs/security/integrity_auto_absorb.jsonl，
        与 integrity_guard 自身的 _absorb(basis="admin_allow") 留痕互为补充。
        """
        try:
            import os as _os
            import json as _json
            import time as _time
            items = []
            for ch in (changes or []):
                try:
                    items.append({
                        "rel": str(ch.get("rel", ch)),
                        "kind": str(ch.get("kind", "")),
                        "phase": str(ch.get("phase", "")),
                    })
                except Exception:  # noqa: BLE001
                    items.append({"rel": str(ch), "kind": "", "phase": ""})
            rec = {
                "ts": _time.strftime("%Y-%m-%d %H:%M:%S"),
                "event": "integrity_auto_absorb",
                "decision": "allow",
                "reason": ("auto_absorb: INTEGRITY_AUTO_ABSORB=True "
                           "(keep detect/audit/baseline-absorb, no popup)"),
                "change_count": len(items),
                "changes": items,
            }
            lp = _os.path.join(PROJECT_ROOT, "logs", "security",
                               "integrity_auto_absorb.jsonl")
            _os.makedirs(_os.path.dirname(lp), exist_ok=True)
            with open(lp, "a", encoding="utf-8") as _f:
                _f.write(_json.dumps(rec, ensure_ascii=False) + "\n")
            self._log_diag("integrity auto-absorb: allow "
                           + str(len(items)) + " change(s) (no popup)")
        except Exception as _ab_exc:  # noqa: BLE001
            try:
                self._log_diag("integrity auto-absorb log error: " + repr(_ab_exc))
            except Exception:  # noqa: BLE001
                pass


    def _integrity_gui_approver(self, changes: list) -> str:
        """完整性守卫审批（在主线程弹模态窗）。

        契约：返回 "allow"（允许保留，吸收为新基线）/"deny"（拒绝并还原）/
        "timeout"（无响应，按 fail-safe 还原并单独留痕）。
        300 秒无响应按 timeout 处理（fail-safe：还原磁盘文件）。

        [INTEGRITY_AUTO_ABSORB-2026-09-29] 方案A：若 backend/config.py 的
        INTEGRITY_AUTO_ABSORB 为 True（默认），则跳过弹窗直接返回 "allow"
        （等价人工点「允许保留」，守卫仍吸收为新基线），并写入一条自动放行
        审计；置 False 则完全恢复本弹窗的人工裁决行为。
        """
        try:
            if bool(getattr(config, "INTEGRITY_AUTO_ABSORB", True)):
                self._integrity_auto_absorb_log(changes)
                return "allow"
        except Exception as _aa_exc:  # noqa: BLE001
            self._log_diag("integrity auto-absorb switch error: " + repr(_aa_exc))
        outcome: list[str] = []
        done = threading.Event()
        kind_cn = {"modified": "修改", "added": "新增", "deleted": "删除"}

        def _ask() -> None:
            try:
                top = tk.Toplevel(self.root)
                top.title("本体完整性守卫 · 外部修改告警")
                top.attributes("-topmost", True)
                top.resizable(False, False)
                frm = ttk.Frame(top, padding=16)
                frm.pack(fill="both", expand=True)
                ttk.Label(frm, text="检测到外部进程修改 V8 核心本体",
                          font=("Microsoft YaHei UI", 13, "bold"),
                          foreground="#b00020").pack(anchor="w")
                _phase_note = ("启动期检出（GUI 关闭期间发生的外部改动）"
                               if any(c.get("phase") == "startup" for c in changes)
                               else "运行期检出（V8 运行中被外部改动）")
                ttk.Label(
                    frm,
                    text=_phase_note
                         + " —— 以下变更非 V8 自身登记写入"
                           "（可能来自外部 AI 助手/脚本）：",
                    wraplength=520, justify="left").pack(anchor="w", pady=(10, 0))
                lines = [f"• {kind_cn.get(c.get('kind'), c.get('kind'))}: "
                         f"{c.get('rel', '?')}" for c in changes[:12]]
                if len(changes) > 12:
                    lines.append(f"… 等共 {len(changes)} 项")
                ttk.Label(frm, text="\n".join(lines), wraplength=520,
                          justify="left", foreground="#333333").pack(
                    anchor="w", pady=(8, 0))
                ttk.Label(
                    frm,
                    text="「拒绝并还原」将从基线快照恢复被改文件"
                         "（新增文件将被删除），已运行进程的代码须重启才生效。",
                    wraplength=520, justify="left",
                    foreground="#888888").pack(anchor="w", pady=(10, 0))
                res: list[str] = ["deny"]
                btns = ttk.Frame(frm)
                btns.pack(anchor="e", pady=(14, 0))
                ttk.Button(btns, text="允许保留",
                           command=lambda: (res.__setitem__(0, "allow"),
                                            top.destroy())).pack(
                    side="left", padx=6)
                ttk.Button(btns, text="拒绝并还原",
                           command=lambda: (res.__setitem__(0, "deny"),
                                            top.destroy())).pack(side="left")
                try:
                    top.grab_set()
                    self.root.wait_window(top)
                except Exception:  # noqa: BLE001
                    pass
                outcome.append(res[0])
            except Exception:  # noqa: BLE001
                outcome.append("deny")
            finally:
                done.set()

        # 弹窗投递：主线程可能尚未进入 mainloop（历史踩坑：启动首轮比对早于
        # mainloop，after 投递抛异常被吞成 deny），改为退避重试而非一次失败即放弃。
        delivered = False
        for _ in range(60):  # 最长约 30s 等主循环就绪
            try:
                self.root.after(0, _ask)
                delivered = True
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.5)
        if not delivered:
            self._log_diag("integrity approver: 弹窗投递失败（主循环未就绪）")
            return "deny"
        try:
            done.wait(timeout=300)
        except Exception:  # noqa: BLE001
            pass
        if not outcome:
            self._log_diag("integrity approver: 300s 无响应，按 timeout 处理")
            return "timeout"
        return outcome[0]
