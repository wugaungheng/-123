"""gui_auto_mixin: self_code 生成的模块说明（V8 self_code 直改演示，非核心链路）。"""
# desktop_gui_parts/gui_auto_mixin.py —— P2-1 拆分产物：MainGUI AutoTabMixin 职责方法（原样迁出，不改业务逻辑）
from __future__ import annotations

from desktop_gui_parts.common import *  # noqa: F401,F403
__all__ = ["AutoTabMixin"]


class AutoTabMixin:
    def _build_auto_tab(self, parent: ttk.Frame):
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(3, weight=1)

        # 操作按钮行
        btn_row = ttk.Frame(parent, style="Right.TFrame")
        btn_row.grid(row=0, column=0, sticky="ew", padx=4, pady=(4, 2))
        ttk.Button(btn_row, text="生成好奇心任务",
                   command=self._on_gen_goals).pack(side="left", padx=2)
        self.self_diag_btn = ttk.Button(btn_row, text="自我诊断",
                                        command=self._on_self_diagnose)
        self.self_diag_btn.pack(side="left", padx=2)
        ttk.Button(btn_row, text="运行演化循环",
                   command=self._on_orch_cycle).pack(side="left", padx=2)

        # 阶段3c（2026-09-29）：移除“工具注册表”说明列表（calculator / file_read /
        # file_write / code_self_edit / code_exec 等成排说明文字）与“好奇心目标列表
        # （点击上方按钮生成）”占位文案（用户反馈排版潦草）。目标列表本身功能保留，
        # 改为带标题的分组框，未生成目标时为空、不再显示任何占位文字。
        goal_frame = ttk.LabelFrame(parent, text=" 好奇心目标 ", padding=3)
        goal_frame.grid(row=1, column=0, sticky="ew", padx=4, pady=(2, 2))
        self.goal_list = tk.Listbox(goal_frame, font=("Microsoft YaHei UI", 10),
                                    bg="#ffffff", relief="flat", height=4)
        self.goal_list.pack(fill="x")

        # 工具执行历史（对照 V7 自动化页“工具执行历史: N 次”）
        hist_frame = ttk.LabelFrame(parent, text="工具执行历史", padding=3)
        hist_frame.grid(row=2, column=0, sticky="ew", padx=4, pady=(2, 0))
        self.lbl_tool_history = ttk.Label(hist_frame,
                                          text="工具执行历史: 0 次",
                                          font=("Microsoft YaHei UI", 9))
        self.lbl_tool_history.pack(anchor="w")
        self.tool_history_list = tk.Listbox(hist_frame, height=3,
                                            font=("Consolas", 8),
                                            bg="#ffffff", relief="flat")
        self.tool_history_list.pack(fill="x")

        # 运行日志
        self.tool_log = scrolledtext.ScrolledText(
            parent, wrap="word", font=("Consolas", 10),
            bg="#ffffff", fg=FG, relief="flat", state="disabled")
        self.tool_log.grid(row=3, column=0, sticky="nsew", padx=4, pady=(0, 4))


    def _refresh_tool_history_view(self):
        """刷新“🤖 自动化”页工具执行历史（对照 V7 自动化页“工具执行历史: N 次”）。"""
        if not hasattr(self, "lbl_tool_history"):
            return
        try:
            count = int(getattr(self.core.tools, "execution_count", 0) or 0)
            self.lbl_tool_history.config(text=f"工具执行历史: {count} 次")
            self.tool_history_list.delete(0, "end")
            recent = self.core.tools.get_call_log(limit=10)
            if not recent:
                self.tool_history_list.insert("end", "  （暂无工具调用）")
                return
            for e in recent:
                ts = str(e.get("timestamp", ""))[11:19] or "--:--:--"
                tool = e.get("tool", "?")
                status = "成功" if e.get("status") == "ok" else "失败"
                self.tool_history_list.insert(
                    "end", f"  [{ts}] {tool} {status}")
        except Exception:
            pass


    def _on_gen_goals(self):
        # P0.5：不再用 max(S_c, 0.1) 假值兜底，读多少就是多少（禁显假值）
        sc = float(self.core.entropy.value)
        covered = [s.get("name", "") for s in self.evo.list_skills()] or ["cs_ai"]
        goals = self.curiosity.generate_goals(
            sc_value=sc, covered_domains=covered)
        self.goal_list.delete(0, "end")
        if not goals:
            self.goal_list.insert("end", "暂无新目标，可提高好奇心级别")
            return
        for g in goals:
            desc, dom, prio = self._curiosity_goal_fields(g)
            self.goal_list.insert("end", f"[{prio}] {desc}")
            # V7 对齐：探索目标同时投入演化执行队列（由自主演化循环第2步消费）
            self.pending_external_tasks.append({
                "domain": "evolution",
                "description": f"[好奇心] {desc}",
                "tool": "code_exec",
                "params": {"code": self._curiosity_goal_code(dom, desc)},
                "source": "curiosity_manual",
            })
        self._append_log(self.tool_log,
                         f"[好奇心引擎] 生成 {len(goals)} 个探索目标"
                         f"（S_c={sc:.3f}，已覆盖 {len(covered)} 域）\n")


    def _on_self_diagnose(self):
        """手动开启/停止循环硬件自我诊断（对照 V7 自我循环诊断）。

        点击「自我诊断」开启后台循环，每 5 秒真实读取系统硬件
        （CPU/GPU/内存/磁盘）+ 框架状态，并输出诊断结论；
        再次点击停止，默认不自动运行。
        """
        if getattr(self, "_self_diag_running", False):
            self._self_diag_running = False
            self.self_diag_btn.configure(text="自我诊断")
            self._append_log(self.tool_log, "\n[自我诊断] 循环诊断已停止\n")
            return
        self._self_diag_running = True
        self.self_diag_btn.configure(text="停止自我诊断")
        self._append_log(self.tool_log,
                         "\n[自我诊断] 循环诊断已开启（手动），每 5 秒检测系统硬件与框架状态\n")
        threading.Thread(target=self._run_self_diagnosis_loop,
                         daemon=True).start()


    def _run_self_diagnosis_loop(self):
        """循环诊断线程：真实读取系统硬件 + 框架状态，输出诊断结论。"""
        import time
        import shutil
        import psutil
        try:
            from backend.config import SKILLS_DIR
        except Exception:
            SKILLS_DIR = None
        round_no = 0
        while getattr(self, "_self_diag_running", False):
            round_no += 1
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            lines = [f"\n{'='*52}",
                     f"[自我诊断 #{round_no}] {ts}",
                     f"{'='*52}"]
            # 1) 系统硬件（真实读取，禁止编造）
            gpu_info = {}
            try:
                entry = self.core.tools.call("system_info", {})
                res = entry.get("result", {}) if entry.get("status") != "error" else {}
                lines.append(f"[硬件] OS: {res.get('os', '未知')}")
                lines.append(f"[硬件] CPU: {res.get('processor', '未知')} x "
                             f"{res.get('cpu_count', '?')} 核")
                gpu = res.get("gpu") or {}
                if gpu:
                    lines.append(f"[硬件] GPU: {gpu.get('name', '?')} 显存 "
                                 f"{gpu.get('memory_used_mb', '?')}/"
                                 f"{gpu.get('memory_total_mb', '?')} MB")
                else:
                    lines.append("[硬件] GPU: 未检测到（nvidia-smi 不可用）")
            except Exception as exc:  # noqa: BLE001
                lines.append(f"[硬件] 读取失败: {exc}")
            # 2) GPU 动态（利用率 / 温度）
            try:
                g = self.core.tools.call("gpu_dynamic", {"action": "status"})
                gpu_info = (g.get("result") or {}).get("gpu") or {}
                if gpu_info:
                    lines.append(f"[GPU] 利用率 {gpu_info.get('utilization', '?')}%  "
                                 f"温度 {gpu_info.get('temperature', '?')}°C")
            except Exception as exc:  # noqa: BLE001
                lines.append(f"[GPU] 动态读取失败: {exc}")
            # 3) 内存与磁盘
            try:
                vm = psutil.virtual_memory()
                lines.append(f"[内存] 总量 {vm.total // (1024**3)} GB  "
                             f"已用 {vm.percent}%  "
                             f"可用 {vm.available // (1024**3)} GB")
            except Exception:
                pass
            try:
                du = shutil.disk_usage("C:\\")
                lines.append(f"[磁盘] C: 总量 {du.total // (1024**3)} GB  "
                             f"剩余 {du.free // (1024**3)} GB")
            except Exception:
                pass
            # 4) 框架状态
            try:
                m = self.evo.last_metrics or {}
                sc = float(m.get("S_c", 0.0) or 0.0)
                skill_n = len(list(SKILLS_DIR.glob("*.json"))) if SKILLS_DIR and SKILLS_DIR.exists() else 0
                lines.append(f"[框架] S_c={sc:.4f}  技能库={skill_n} 个")
            except Exception:
                pass
            # 5) 诊断结论
            verdicts = []
            if gpu_info:
                if gpu_info.get("temperature", 0) > 85:
                    verdicts.append(f"警告：GPU 温度 {gpu_info['temperature']}°C 偏高")
                elif gpu_info.get("utilization", 0) > 95:
                    verdicts.append("提示：GPU 利用率持续高位")
                mem_used_mb = gpu_info.get("memory_used_mb", 0)
                mem_total_mb = gpu_info.get("memory_total_mb", 1) or 1
                if mem_used_mb / mem_total_mb > 0.9:
                    verdicts.append(f"警告：显存占用 {mem_used_mb}/{mem_total_mb} MB 接近满载")
            try:
                du = shutil.disk_usage("C:\\")
                free_gb = du.free // (1024**3)
                if free_gb < 20:
                    verdicts.append(f"警告：C 盘剩余 {free_gb} GB 不足")
            except Exception:
                pass
            try:
                vm = psutil.virtual_memory()
                if vm.percent > 90:
                    verdicts.append(f"警告：内存占用 {vm.percent}% 偏高")
            except Exception:
                pass
            lines.append("[结论] " + ("；".join(verdicts) if verdicts else "硬件状态正常"))
            # 6) 诊断 + 自愈联动：检测到异常自动执行低风险可逆修复
            try:
                repairs = self._run_diag_repairs(gpu_info)
                if repairs:
                    lines.append("[自愈] " + "；".join(repairs))
                else:
                    lines.append("[自愈] 未发现需要修复的异常")
            except Exception as exc:  # noqa: BLE001
                lines.append(f"[自愈] 执行异常: {exc}")
            msg = "\n".join(lines) + "\n"
            self.root.after(0, lambda m=msg: self._append_log(self.tool_log, m))
            for _ in range(10):
                if not getattr(self, "_self_diag_running", False):
                    break
                time.sleep(0.5)


    def _run_diag_repairs(self, gpu_info: dict) -> list:
        """诊断 + 自愈联动：对检测到的异常执行低风险可逆修复，返回动作描述列表。

        安全边界：只做可逆/只读级修复；不自动杀进程、不自动删除用户文件。
        """
        import psutil
        import shutil
        actions = []
        # 1) 框架卡死自愈：发送键仍处于"停止"态（生成中/卡死）且超时 120 秒则强制复位。
        #    修复停止键：不再依赖 _busy 标志（异常分支曾提前复位 _busy 绕过自愈），
        #    改为直接检查按钮状态 —— 按钮仍显示"停止"即生成流程未正常收尾。
        _btn_text = ""
        try:
            if getattr(self, "send_btn", None) is not None:
                _btn_text = str(self.send_btn.cget("text") or "")
        except Exception:  # noqa: BLE001
            pass
        if _btn_text == "停止":
            busy_since = getattr(self, "_busy_since", 0.0) or 0.0
            if busy_since and (time.time() - busy_since) > 120:
                self._busy = False
                self._busy_since = 0.0
                self._sync_send_btn(False)  # 单键双态：卡死自愈复位后停止键恢复"发送"
                # CHAIN_RESET_FIX2：卡死自愈复位时同步清掉 busy_ph 占位并归零计数，
                # 避免"输入中 N字符"残留在聊天区、被下一轮误读为跨轮累计。
                try:
                    self.root.after(0, self._clear_busy_placeholder)
                except Exception:  # noqa: BLE001
                    pass
                actions.append("检测到发送键长时间停留「停止」态(>120s)，已自动复位，界面恢复可操作")
                actions.append("已清理执行期占位（输入中 N字符）并归零字符计数")
        # 2) 上下文配置自检：过小易截断、过大在 26B 级模型上会吃满显存/内存卡死
        try:
            from backend import config as _cfg
            ctx = int(getattr(_cfg, "OLLAMA_NUM_CTX", 0) or 0)
            if ctx and ctx < 8192:
                actions.append(f"上下文窗口仅 {ctx}，偏小易触发截断，建议调大到 12288~16384")
            elif ctx and ctx > 16384:
                actions.append(f"上下文窗口 {ctx} 较大，26B 级模型下会显著增加显存/内存占用，若卡顿建议降至 12288")
        except Exception:
            pass
        # 3) 显存接近满载：只提示，不做杀进程等高危动作
        try:
            used = int(gpu_info.get("memory_used_mb", 0) or 0)
            total = int(gpu_info.get("memory_total_mb", 1) or 1)
            if total > 0 and used / total > 0.9:
                actions.append(f"显存 {used}/{total}MB 接近满载，建议关闭无关应用或重启 GUI 释放（未自动处理）")
        except Exception:
            pass
        # 4) 内存偏高：只提示
        try:
            vm = psutil.virtual_memory()
            if vm.percent > 90:
                actions.append(f"内存占用 {vm.percent}% 偏高，建议关闭无关程序（未自动清理）")
        except Exception:
            pass
        # 5) C 盘空间不足：只提示可清理项
        try:
            du = shutil.disk_usage("C:\\")
            if du.free // (1024**3) < 20:
                actions.append(f"C 盘剩余 {du.free // (1024**3)} GB 不足，建议清理临时文件（未自动删除）")
        except Exception:
            pass
        # 6) 工具注册表自愈：注册表为空则触发重新加载
        try:
            if self.core and getattr(self.core, "tools", None):
                if not self.core.tools.list_tools():
                    self.core.tools.reload()
                    actions.append("检测到工具注册表为空，已触发重新加载")
        except Exception:
            pass
        return actions


    def _on_orch_cycle(self):
        # P0.5：不再用 max(S_c, 0.1) 假值兜底，读多少就是多少（禁显假值）
        sc = float(self.core.entropy.value)
        self._append_log(self.tool_log, "演化编排循环运行中…\n")
        try:
            st = self.orchestrator.run_cycle(sc_value=sc, experiences=[])
            agents = st.get("agents_activated", [])
            self._append_log(self.tool_log,
                             f"[演化编排] 周期#{st.get('cycle')} "
                             f"阶段={st.get('stage')} "
                             f"发现={st.get('discoveries', 0)} "
                             f"任务={st.get('tasks_generated', 0)} "
                             f"异常={st.get('anomalies', 0)} "
                             f"启用智能体={agents}\n")
        except Exception as exc:  # noqa: BLE001
            self._append_log(self.tool_log, f"[演化编排失败] {exc}\n")


    def _refresh_tool_listbox(self):
        try:
            tools = self.core.tools.list_tools()
            self.tool_listbox.delete(0, "end")
            for t in tools:
                self.tool_listbox.insert("end", f"  {t['name']}: {t['description'][:12]}")
        except Exception:
            self.tool_listbox.delete(0, "end")
            self.tool_listbox.insert("end", "  工具注册表暂不可用")


    def _execute_selected_tool(self):
        sel = self.tool_listbox.curselection()
        if not sel:
            messagebox.showinfo("提示", "请先在工具箱中选择一个工具。")
            return
        name = self.tool_listbox.get(sel[0]).strip().split(":")[0].strip()
        raw = self.tool_input.get("1.0", "end").strip()
        args = {}
        if raw:
            try:
                args = json.loads(raw)
            except Exception:
                args = {"query": raw}
        try:
            entry = self.core.tools.call(name, args)
            res = entry.get("result", {})
            if entry.get("status") == "error":
                raise RuntimeError(str(res))
            self.tool_result_label.config(text=f"[工具] {name} -> {res}")
            self._append_log(self.evo_log, f"[工具] {name} -> {res}\n")
        except Exception as exc:
            self.tool_result_label.config(text=f"[工具失败] {exc}")


    def _ocr_from_gui(self):
        """左侧工具栏「📷 识别图片文字」：选择图片，后台 OCR 提取文字并回显。

        文档类（PDF/文本）无图可 OCR，放开类型过滤后改走 document_read 文本通道。
        """
        path = filedialog.askopenfilename(
            title="选择要识别的图片或文档",
            filetypes=[("支持文件", "*.png *.jpg *.jpeg *.bmp *.gif *.webp *.tif *.tiff "
                                  "*.pdf *.txt *.md *.csv *.json")])
        if not path:
            return
        if str(path).lower().endswith(_DOC_UPLOAD_EXTS):
            self._on_upload_document(path)
            return
        self._append_chat("user", f"[图片OCR] {os.path.basename(path)}")
        self._append_chat("ai", "正在识别图片文字…")
        threading.Thread(target=self._ocr_worker, args=(path,), daemon=True).start()


    def _refresh_plugin_listbox(self):
        """真实列出已加载插件，并将已接入的工具型外部插件（ToolRegistry 方式）一并展示。"""
        self.plugin_listbox.delete(0, "end")
        self._plugin_rows = []
        try:
            plugins = self.plugin_manager.list_plugins()
        except Exception as exc:
            self.plugin_listbox.insert("end", f"  插件系统不可用: {exc}")
            return
        for p in plugins:
            self._plugin_rows.append(("pm", p["name"]))
            self.plugin_listbox.insert(
                "end", f"  {p['name']}: {str(p['description'])[:16]}")
        try:
            tool_names = {t["name"]: t.get("description", "")
                          for t in self.core.tools.list_tools()}
        except Exception:
            tool_names = {}
        ext_rows = [("embodied_entropy", "具身智能感知熵监测（Shannon 熵/滑窗）"),
                    ("embedded_plugin", "嵌入式智能体插件（read/write/exec 沙箱）")]
        ext_rows = [(nm, desc) for nm, desc in ext_rows if nm in tool_names]
        if ext_rows:
            self._plugin_rows.append(("sep", ""))
            self.plugin_listbox.insert("end", "  ── 工具型外部插件 ──")
            for nm, desc in ext_rows:
                self._plugin_rows.append(("tool", nm))
                self.plugin_listbox.insert("end", f"  {nm}: {desc[:16]}")
        if not self._plugin_rows:
            self.plugin_listbox.insert("end", "  （无已加载插件）")


    def refresh_capability_panel(self) -> None:
        """[P2-DYNSYNC-20261024] 能力/插件变化事件回调：重拉工具/插件/历史列表。"""
        try:
            if hasattr(self, "tool_listbox"):
                self._refresh_tool_listbox()
            if hasattr(self, "plugin_listbox"):
                self._refresh_plugin_listbox()
            if hasattr(self, "tool_history_list"):
                self._refresh_tool_history_view()
        except Exception:  # noqa: BLE001 —— 刷新失败静默（下一周期重试）
            pass


    def _start_capability_panel_refresh(self) -> None:
        """[P2-DYNSYNC-20261024] 工具/插件列表周期轮询（6s），与事件驱动互备。"""
        if getattr(self, "_cap_panel_refresh_started", False):
            return
        self._cap_panel_refresh_started = True
        try:
            self.root.after(6000, self._capability_panel_tick)
        except Exception:  # noqa: BLE001
            pass


    def _capability_panel_tick(self) -> None:
        """[P2-DYNSYNC-20261024] 6s 周期刷新能力面板；窗口销毁后定时器失效属正常。"""
        try:
            self.refresh_capability_panel()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.root.after(6000, self._capability_panel_tick)
        except Exception:  # noqa: BLE001
            pass


    def _plugin_action(self):
        """选中插件执行 status 操作；工具型外部插件输出接入信息与调用引导。"""
        sel = self.plugin_listbox.curselection()
        if not sel:
            messagebox.showinfo("提示", "请先在插件列表中选择一个插件。")
            return
        rows = getattr(self, "_plugin_rows", None)
        if not rows or sel[0] >= len(rows):
            messagebox.showerror("插件系统", "插件列表状态异常，请稍后重试。")
            return
        kind, plugin_name = rows[sel[0]]
        if kind == "sep":
            return
        if kind == "tool":
            # 工具型外部插件走 ToolRegistry：展示注册信息与参数示例，具体执行在下方工具箱完成
            text = (f"[外部工具插件: {plugin_name}]\n已注册并接入 IRE-AGI 主对话，"
                    "可在下方「工具箱」选中该工具并填入 JSON 参数后执行；"
                    "也可直接在聊天框用自然语言调用（如：帮我计算感知序列熵）。")
            self._append_chat("ai", text)
            self._append_log(self.evo_log, text + "\n")
            return
        try:
            result = self.plugin_manager.execute(plugin_name, "status")
        except Exception as exc:
            self._append_log(self.evo_log, f"[插件失败] {plugin_name}: {exc}\n")
            return
        text = f"[Plugin: {plugin_name}]\n{result.get('result', str(result))}"
        self._append_chat("ai", text)
        self._append_log(self.evo_log, text + "\n")


    def _load_plugin(self):
        """从 .py 文件热加载第三方插件（兼容未实现抽象方法的插件）。"""
        path = filedialog.askopenfilename(
            title="选择插件文件(.py)", filetypes=[("Python 插件", "*.py")])
        if not path:
            return
        try:
            ok = self.plugin_manager.load_from_file(path)
        except Exception as exc:
            messagebox.showerror("插件系统", f"加载插件失败: {exc}")
            return
        if ok:
            names = list(self.plugin_manager.plugins.keys())
            self._refresh_plugin_listbox()
            text = f"[插件系统] 热加载成功，当前 {len(names)} 个插件: {', '.join(names)}"
            self._append_chat("ai", text)
            self._append_log(self.evo_log, text + "\n")
        else:
            messagebox.showerror("插件系统", "加载插件失败：文件中未找到有效的 PluginBase 子类。")


    def _show_memory_stats(self):
        """记忆统计（对照 v7 get_memory_stats 风格，从 V8 持久化存储实际读取多维度数据）。"""
        def _json_len(fp: Path) -> int:
            try:
                if not fp.exists():
                    return -1
                data = json.loads(fp.read_text(encoding="utf-8"))
                return len(data) if isinstance(data, (list, dict)) else 0
            except Exception:
                return -1

        def _jsonl_len(fp: Path) -> int:
            try:
                if not fp.exists():
                    return -1
                with fp.open("r", encoding="utf-8") as fh:
                    return sum(1 for ln in fh if ln.strip())
            except Exception:
                return -1

        def _fmt(v: int) -> str:
            return "不可读/不存在" if v < 0 else str(v)

        history_now = len(self.core.history)
        chat_file = config.CHAT_HISTORY_FILE
        history_persist = _jsonl_len(chat_file) if chat_file.exists() else 0

        try:
            kg_stats = self.knowledge_graph.stats()
            kg_txt = f"实体 {kg_stats['entities']} / 关系 {kg_stats['relations']}"
        except Exception as exc:
            kg_txt = f"不可用: {exc}"

        try:
            skills = self.core.get_skill_list()
            skills_mem = len(skills)
        except Exception:
            skills_mem = -1

        lines = [
            "===== 持久化记忆统计 =====",
            f"当前会话记忆: {history_now} 条",
            f"持久化对话（data/chat_history.jsonl）: {_fmt(history_persist)} 条",
            f"知识图谱（memory/knowledge_graph.db）: {kg_txt}",
            f"技能库（核心 skills）: {_fmt(skills_mem)} 个",
            f"技能库文件（memory/skills_library.json）: {_fmt(_json_len(PROJECT_ROOT / 'memory' / 'skills_library.json'))} 个",
            f"经验库（memory/evolution/experiences.json）: {_fmt(_json_len(PROJECT_ROOT / 'memory' / 'evolution' / 'experiences.json'))} 条",
            f"教训（memory/evolution/lessons.json）: {_fmt(_json_len(PROJECT_ROOT / 'memory' / 'evolution' / 'lessons.json'))} 条",
            f"失败经验（memory/failure_experience.jsonl）: {_fmt(_jsonl_len(PROJECT_ROOT / 'memory' / 'failure_experience.jsonl'))} 条",
            f"演化洞察（memory/evolution_insight.jsonl）: {_fmt(_jsonl_len(PROJECT_ROOT / 'memory' / 'evolution_insight.jsonl'))} 条",
            f"知识事实（backend/evolution/knowledge_facts.json）: {_fmt(_json_len(PROJECT_ROOT / 'backend' / 'evolution' / 'knowledge_facts.json'))} 条",
            "",
            "缺失维度说明：memory/ire_agi_memory.json 仅含 history 字段，",
            "无经验/技能/持久化记忆细分维度（V8 以 knowledge_graph.db + 上述 json 存储）。",
        ]
        messagebox.showinfo("记忆统计", "\n".join(lines))


    def _refresh_auto_listbox(self):
        """真实列出 automation 已注册工作流（含名称/steps 数/描述）。"""
        self.auto_listbox.delete(0, "end")
        try:
            wfs = self.automation.workflows
            if not wfs:
                self.auto_listbox.insert("end", "  （无已注册工作流）")
                return
            for name, wf in wfs.items():
                n_steps = len(wf.steps) if hasattr(wf, "steps") else "?"
                desc = str(getattr(wf, "description", "") or "")[:12]
                self.auto_listbox.insert("end", f"  {name} [{n_steps}步] {desc}")
        except Exception as exc:
            self.auto_listbox.delete(0, "end")
            self.auto_listbox.insert("end", f"  自动化引擎不可用: {exc}")


    def _run_workflow(self):
        """执行选中工作流（后台线程执行 + 状态回显，长时间工作流不冻结界面）。

        2026-09-11 长工作流修复：原实现在 Tk 主线程同步调用 execute_workflow，
        长工作流（写脚本/跑仿真/生图/验证）会把整个 GUI 卡死且无进度。现改为
        daemon 线程执行，主线程每 1.5s 刷新耗时状态；引擎侧 run 台账照常落库，
        执行中关掉 GUI 也不会丢进度（下次启动由 resume_pending 续跑）。
        """
        sel = self.auto_listbox.curselection()
        if not sel:
            messagebox.showinfo("提示", "请先在工作流列表中选择一个工作流。")
            return
        if getattr(self, "_wf_running", False):
            messagebox.showinfo("提示", "已有工作流在执行中，请等待完成（状态见自动化面板）。")
            return
        try:
            names = list(self.automation.workflows.keys())
            wf_name = names[sel[0]]
            wf = self.automation.workflows.get(wf_name)
            n_steps = len(wf.steps) if wf is not None and hasattr(wf, "steps") else "?"
        except Exception as exc:
            messagebox.showerror("自动化引擎", f"读取工作流列表失败: {exc}")
            return

        self._wf_running = True
        self._wf_start_ts = time.time()
        try:
            self.auto_run_btn.config(state="disabled")
        except Exception:  # noqa: BLE001
            pass
        self.auto_status.set(f"运行中: {wf_name}（共 {n_steps} 步，已耗时 0s）")
        self._append_log(self.tool_log, f"[自动化] 开始执行工作流: {wf_name}（后台线程执行）\n")

        def _worker():
            try:
                res = self.automation.execute_workflow(wf_name)
            except Exception as exc:  # noqa: BLE001
                self.root.after(0, lambda e=exc: self._wf_done(wf_name, None, e))
                return
            self.root.after(0, lambda: self._wf_done(wf_name, res, None))

        threading.Thread(target=_worker, daemon=True,
                         name=f"workflow-{wf_name}").start()
        self._wf_tick(wf_name, n_steps)


    def _wf_tick(self, wf_name: str, n_steps) -> None:
        """工作流执行期间的进度节拍（1.5s），只读耗时，执行完自动停跳。"""
        if not getattr(self, "_wf_running", False):
            return
        elapsed = int(time.time() - getattr(self, "_wf_start_ts", time.time()))
        self.auto_status.set(f"运行中: {wf_name}（共 {n_steps} 步，已耗时 {elapsed}s）")
        self.root.after(1500, lambda: self._wf_tick(wf_name, n_steps))


    def _wf_done(self, wf_name: str, res, exc) -> None:
        """工作流收尾（主线程回调）：恢复按钮、回显状态与逐步骤结果。"""
        self._wf_running = False
        try:
            self.auto_run_btn.config(state="normal")
        except Exception:  # noqa: BLE001
            pass
        elapsed = int(time.time() - getattr(self, "_wf_start_ts", time.time()))
        if exc is not None:
            self.auto_status.set(f"失败: {wf_name}（{elapsed}s）")
            self._append_log(self.tool_log, f"[自动化失败] {wf_name}: {exc}\n")
            return
        if not res or not res.get("success"):
            err = (res or {}).get("error", res)
            self.auto_status.set(f"失败: {wf_name}（{elapsed}s）")
            self._append_log(self.tool_log, f"[自动化失败] {wf_name}: {err}\n")
            return
        result = res.get("result", {})
        steps = result.get("steps", []) if isinstance(result, dict) else []
        lines = [f"[自动化] 工作流 '{wf_name}' 执行完成，共 {len(steps)} 步，耗时 {elapsed}s"]
        for s in steps:
            if isinstance(s, dict):
                lines.append(f"  步骤{s.get('step', '?')}: {s.get('tool', '?')} -> {s.get('status', '?')}")
            else:
                lines.append(f"  {s}")
        text = "\n".join(lines)
        self.auto_status.set(f"完成: {wf_name}（{len(steps)} 步，{elapsed}s）")
        self._append_log(self.tool_log, text + "\n")
        self._append_chat("ai", text)


    def _refresh_agent_listbox(self):
        self.agent_listbox.delete(0, "end")
        try:
            agents = self.subagent_manager.list_agents()
            if not agents:
                self.agent_listbox.insert("end", "  （暂无智能体，可在对话中发送")
                self.agent_listbox.insert("end", "    「启动智能体…」创建）")
            else:
                for a in agents[:20]:
                    self.agent_listbox.insert(
                        "end", f"  {a['name']} [{a['status']}] {a['description'][:8]}")
        except Exception as exc:
            self.agent_listbox.insert("end", f"  智能体刷新失败: {exc}")



    def _update_subagent_status(self, status: str = "空闲"):
        """智能体运行状态回调（由 SubAgentManager 在任务开始/结束时调用）。"""
        try:
            self.subagent_status.set(status)
            self._refresh_agent_listbox()
        except Exception:
            pass


    def _wgh_console_refresh(self):
        """控制台刷新：六角色能力清单 + 最近 artifacts + 待办目标数。"""
        try:
            agents = self.subagent_manager.list_agents()
            self.agent_listbox.delete(0, "end")
            if not agents:
                self.agent_listbox.insert("end", "  （暂无智能体，可对话创建或一键自主循环）")
            else:
                for a in agents[:20]:
                    self.agent_listbox.insert(
                        "end", f"  {a['name']} [{a['status']}] {a['description'][:10]}")
            # 待办目标数（M3 目标队列）
            try:
                n = self.subagent_manager.pending_goal_count()
                self.wgh_pending_goals_var.set(f"待办目标: {n}")
            except Exception as _g:
                self.wgh_pending_goals_var.set(f"待办目标: - ({_g})")
            # 最近 artifacts（F4 产物全生命周期可见）
            arts = []
            try:
                from backend.training import wgh_artifact as _WA
                arts = _WA.list_artifacts() or []
                arts.sort(key=lambda a: str(a.get("created_at", "")), reverse=True)
            except Exception as _a:
                arts = []
            self.wgh_artifacts_listbox.delete(0, "end")
            if not arts:
                self.wgh_artifacts_listbox.insert("end", "  （暂无 WGH 产物）")
            else:
                for a in arts[:10]:
                    self.wgh_artifacts_listbox.insert(
                        "end", f"  {a.get('artifact_id', '?')} [{a.get('status', '?')}]")
        except Exception as exc:
            self.subagent_status.set(f"控制台刷新失败: {exc}")


    def _wgh_promote_drafts(self):
        """产物状态流转：draft -> gate(approved) -> deploy(deployed) 批量推进。"""
        try:
            self.subagent_status.set("推进Draft产物中…")
            from backend.training import wgh_artifact as _WA
            arts = _WA.list_artifacts(status="draft") or []
            arts = arts[:8]
            if not arts:
                self.subagent_status.set("无 draft 产物可推进")
                self._wgh_console_refresh()
                return

            def _worker():
                done = 0
                for art in arts:
                    try:
                        r = self.subagent_manager._promote_artifact_auto(
                            str(art.get("origin", "wgh-sub-file") or "wgh-sub-file"),
                            art.get("artifact_id", ""), art)
                        if r.get("stage") in ("deployed", "approved"):
                            done += 1
                    except Exception:
                        pass
                try:
                    self.root.after(0, lambda: self.subagent_status.set(
                        f"推进完成: {done}/{len(arts)} 个产物已流转"))
                    self.root.after(0, self._wgh_console_refresh)
                except Exception:
                    pass

            threading.Thread(target=_worker, daemon=True,
                             name="wgh-promote-drafts").start()
        except Exception as exc:
            self.subagent_status.set(f"推进失败: {exc}")


    def _wgh_run_autoloop(self):
        """一键自主循环：经 run_loop 生产接线（主系统侧自主演化开关），
        LLM 未就绪时自动降级离线演练，产物自动走 F4 生命周期。"""
        try:
            self.subagent_status.set("自主循环启动中…")
            goal = {"type": "create",
                    "target": "WGH控制台一键自主循环",
                    "description": "WGH 控制台触发：自主演化与产物迭代（迭代/长测类任务）",
                    "origin": "desktop_gui", "source": "external"}

            def _worker():
                try:
                    res = self.subagent_manager.run_loop(
                        agent_role="file", goal=goal, max_iter=3,
                        guard=False,  # 主系统侧：读 WGH_MAIN_SIDE_LOOP_ENABLED
                        offline=False)
                    its = res.get("iterations", 0)
                    arts = res.get("artifacts", [])
                    txt = (f"自主循环完成 iterations={its} "
                           f"artifacts={len(arts)} halted={res.get('halted_by', '')}")
                    try:
                        self.root.after(0, lambda: self.subagent_status.set(txt))
                        self.root.after(0, self._wgh_console_refresh)
                    except Exception:
                        pass
                except Exception as exc:
                    try:
                        self.root.after(0, lambda: self.subagent_status.set(
                            f"自主循环失败: {str(exc)[:80]}"))
                    except Exception:
                        pass

            threading.Thread(target=_worker, daemon=True,
                             name="wgh-gui-autoloop").start()
        except Exception as exc:
            self.subagent_status.set(f"自主循环启动失败: {exc}")


    def _wgh_smoke_once(self) -> dict:
        """[M5] 运行 wgh_subsystem_smoke_test（子进程隔离），结果写 logs/wgh_smoke_latest.json。"""
        out = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "passed": 0, "total": 0, "ok": False}
        import re  # CHAIN_RESET_FIX2: fix [WGH M5] smoke run error: name 're' is not defined
        try:
            py = sys.executable or "python"
            proc = subprocess.run(
                [py, str(config.PROJECT_ROOT / "wgh_subsystem_smoke_test.py"), "--verbose"],
                capture_output=True, text=True, timeout=1200, cwd=str(config.PROJECT_ROOT),
                encoding="utf-8", errors="replace")
            text = proc.stdout or ""
            m = re.search(r"结果:\s*(\d+)\s*/\s*(\d+)\s*通过", text)
            if m:
                out["passed"] = int(m.group(1))
                out["total"] = int(m.group(2))
                out["ok"] = out["passed"] == out["total"]
            log_dir = config.PROJECT_ROOT / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = log_dir / f"wgh_smoke_{time.strftime('%Y%m%d_%H%M%S')}.log"
            log_path.write_text((proc.stdout or "") + "\n---stderr---\n" + (proc.stderr or ""),
                                encoding="utf-8")
            out["log_path"] = str(log_path)
            latest = config.PROJECT_ROOT / "logs" / "wgh_smoke_latest.json"
            latest.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
            self._log_diag(f"[WGH M5] smoke {out['passed']}/{out['total']} -> {latest}")
        except Exception as exc:
            out["error"] = str(exc)[:200]
            self._log_diag(f"[WGH M5] smoke run error: {exc}")
        return out


    def _start_wgh_daily_thread(self):
        """[M5 + F3/F5] GUI 后台：启动即跑 smoke T1-T13 + 每日例行（WIE 日常化 / 蒸馏消费）；
        此后每 24h 循环一次。全部异常捕获，不阻塞 GUI。"""
        def _loop():
            try:
                self._wgh_smoke_once()
            except Exception as _e:
                self._log_diag(f"[WGH daily] smoke error: {_e}")
            try:
                from backend.training import wgh_daily
                summary = wgh_daily.run_wgh_daily()
                self._log_diag("[WGH daily] " + json.dumps(summary, ensure_ascii=False)[:300])
            except Exception as _e:
                self._log_diag(f"[WGH daily] routine error: {_e}")
            while True:
                time.sleep(86400)
                try:
                    self._wgh_smoke_once()
                except Exception:
                    pass
                try:
                    from backend.training import wgh_daily
                    summary = wgh_daily.run_wgh_daily()
                    self._log_diag("[WGH daily] " + json.dumps(summary, ensure_ascii=False)[:300])
                except Exception:
                    pass

        threading.Thread(target=_loop, daemon=True, name="wgh-daily").start()
        self._log_diag("[WGH M5] wgh daily thread started (smoke + WIE/distill routine)")


    def run_well_experiment(self):
        self._append_log(self.evo_log, "\n===== 思想实验：井中观天 v2 =====\n")
        try:
            report = self.suspicion.get_self_report()
            for line in report.splitlines():
                self._append_log(self.evo_log, "  " + line + "\n")
        except Exception as exc:
            self._append_log(self.evo_log, f"  [失败] {exc}\n")


    def run_sc_demo(self):
        sc = self.core.entropy.value
        detail = self.core.entropy.get_history(1)
        d = detail[0] if detail else {}
        comp = d.get("components") or {}
        d_c = float(comp.get("D_c", d.get("posterior_entropy", sc * 0.7)))
        o_c = float(comp.get("O_c", d.get("mutual_info", sc * 0.35)))
        c_c = float(comp.get("C_c", d.get("complexity", sc * 0.5)))
        r_c = float(comp.get("R_c", 0.0))
        state = d.get("state", self.core.entropy.state)
        trend = d.get("trend", "flat")
        self._append_log(self.evo_log,
                         f"\n===== 意识熵 S_c 3.0 演示 =====\n  S_c = {sc:.4f}\n"
                         f"  状态 = {state} | 趋势 = {trend}\n"
                         f"  认知多样性 D_c = {d_c:.4f}\n"
                         f"  有序性 O_c     = {o_c:.4f}\n"
                         f"  复杂度 C_c     = {c_c:.4f}\n"
                         f"  运行态 R_c     = {r_c:.4f}\n")


    def run_collapse_demo(self):
        import random
        sc = self.core.entropy.value
        delta = random.uniform(-0.05, 0.05)
        self._append_log(self.evo_log,
                         f"\n===== 波函数坍缩 =====\n  观测前 S_c = {sc:.4f}\n"
                         f"  坍缩扰动 Δ = {delta:+.4f}\n  观测后 S_c = {sc + delta:.4f}\n")


    def _update_pattern_text(self):
        self.pattern_text.delete("1.0", "end")
        skills = self.evo.list_skills()
        if not skills:
            self.pattern_text.insert("end", "# 规律库为空\n")
            return
        for sk in skills:
            name = sk.get("name", "?")
            desc = sk.get("description", sk.get("purpose", ""))
            self.pattern_text.insert("end", f"· {name}: {desc}\n")


    def _refresh_skill_status(self):
        """刷新自我演化面板的技能库计数（技能可见性）。"""
        try:
            skills = self.evo.list_skills()
            count = len(skills)
            self.lbl_skill_count.config(text=f"技能库: {count} 个技能")
            self._update_pattern_text()
        except Exception as exc:  # noqa: BLE001
            self.lbl_skill_count.config(text=f"技能库读取失败: {exc}")


    def _open_dir(self, path):
        """打开本地目录（物理日志/技能库/产物查看入口）。"""
        try:
            p = Path(path)
            if p.is_file():
                p = p.parent
            if not p.exists():
                messagebox.showinfo("目录不存在", f"目录不存在：{p}")
                return
            os.startfile(str(p))  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("打开失败", str(exc))
