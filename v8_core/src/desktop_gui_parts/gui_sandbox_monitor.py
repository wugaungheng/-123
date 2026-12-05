"""gui_sandbox_monitor: V8 自演化引擎自动补全的模块说明（self_code 生成，纯增量、可回滚）。"""
# desktop_gui_parts/gui_sandbox_monitor.py —— V8 沙箱架构落地（2026-10-22）
# MainGUI SandboxMonitorMixin：沙箱运行状态监控视图。
# 只读 sandbox/v8_code_sandbox 下 sandbox_run.jsonl / loop_state.json，
# 复用 backend/api/v8_sandbox_status.build_v8_sandbox_status（与 Flask
# /api/v8_sandbox/status 同一口径）；并提供沙箱循环守护启停开关
# （调用 run_sandbox_daemon.py --start/--stop/--status，pythonw 后台）。
from __future__ import annotations

from desktop_gui_parts.common import *  # noqa: F401,F403
__all__ = ["SandboxMonitorMixin"]


class SandboxMonitorMixin:
    """沙箱运行状态监控（独立 Tab，2s 周期刷新，含循环守护启停控制）。"""

    _SANDBOX_REFRESH_MS = 2000
    _SANDBOX_RECENT_TAIL = 8

    def _build_sandbox_monitor_tab(self, parent: ttk.Frame):
        """Tab「沙箱监控」：epoch 进度 / 成功失败 / S_c 信号 / 最后运行时间 / 最近记录。"""
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=1)

        # ---- 状态总览 ----
        box = ttk.LabelFrame(parent, text=" 沙箱循环状态（只读） ", padding=4)
        box.grid(row=0, column=0, sticky="ew", padx=4, pady=(4, 2))
        box.grid_columnconfigure(1, weight=1)
        self.sbox_status_label = ttk.Label(
            box, text="状态: -- | epoch: -- | 暂停: --",
            font=("Microsoft YaHei UI", 9, "bold"))
        self.sbox_status_label.grid(row=0, column=0, columnspan=3,
                                    sticky="w", padx=2, pady=2)
        self.sbox_notice_label = tk.Label(
            box, text="自我递归迭代提示: --",
            font=("Microsoft YaHei UI", 9, "bold"), fg="#B45309",
            bg=BG, justify="left", anchor="w", wraplength=1000)
        self.sbox_notice_label.grid(row=1, column=0, columnspan=3,
                                    sticky="ew", padx=2, pady=(0, 2))
        self.sbox_epoch_bar = ttk.Progressbar(box, orient="horizontal",
                                              length=240, mode="determinate")
        self.sbox_epoch_bar.grid(row=2, column=0, columnspan=3,
                                 sticky="ew", padx=2, pady=2)
        self.sbox_detail_label = tk.Label(
            box, text="runs: -- | ok: -- | fail: -- | S_c: -- | 最后运行: --",
            font=("Microsoft YaHei UI", 9), fg="#475569", bg=BG, justify="left",
            anchor="w", wraplength=1000)
        self.sbox_detail_label.grid(row=3, column=0, columnspan=3,
                                    sticky="ew", padx=2, pady=(0, 2))
        # ---- 沙箱循环守护：启停开关 + 运行状态（调用 run_sandbox_daemon.py）----
        self.sbox_daemon_label = tk.Label(
            box, text="沙箱循环: --",
            font=("Microsoft YaHei UI", 9), fg="#475569", bg=BG,
            justify="left", anchor="w", wraplength=760)
        self.sbox_daemon_label.grid(row=4, column=0, columnspan=2,
                                    sticky="ew", padx=2, pady=(0, 2))
        self.sbox_daemon_btn = ttk.Button(
            box, text="启动沙箱循环", width=14,
            command=self._toggle_sandbox_daemon)
        self.sbox_daemon_btn.grid(row=4, column=2, sticky="e", padx=2,
                                  pady=(0, 2))

        # ---- 最近运行记录（只读树表）----
        lower = ttk.LabelFrame(
            parent, text=" 最近运行记录（sandbox_run.jsonl 尾部） ", padding=3)
        lower.grid(row=1, column=0, sticky="nsew", padx=4, pady=(2, 4))
        lower.grid_rowconfigure(1, weight=1)
        lower.grid_columnconfigure(0, weight=1)
        cols = ("ts", "cmd", "exit", "epoch", "sc", "err")
        self.sbox_event_tree = ttk.Treeview(lower, columns=cols, show="headings",
                                            height=10)
        for cid, ctext, cw in (("ts", "时间", 70), ("cmd", "命令", 220),
                               ("exit", "退出码", 52), ("epoch", "轮次", 52),
                               ("sc", "S_c", 60), ("err", "错误/说明", 320)):
            self.sbox_event_tree.heading(cid, text=ctext)
            self.sbox_event_tree.column(cid, width=cw, anchor="w")
        self.sbox_event_tree.tag_configure("ok", foreground="#16A34A")
        self.sbox_event_tree.tag_configure("fail", foreground="#DC2626")
        self.sbox_event_tree.grid(row=1, column=0, sticky="nsew", padx=2, pady=2)
        scroll = ttk.Scrollbar(lower, command=self.sbox_event_tree.yview)
        scroll.grid(row=1, column=1, sticky="ns")
        self.sbox_event_tree.configure(yscrollcommand=scroll.set)

        # ---- 2s 周期刷新（自续 after，不依赖其它 Tab）----
        self._refresh_sandbox_monitor_once()
        self.root.after(self._SANDBOX_REFRESH_MS, self._sandbox_monitor_tick)

    def _sandbox_monitor_tick(self):
        try:
            self._refresh_sandbox_monitor_once()
        except Exception:  # noqa: BLE001 —— 只读监控失败静默，不影响主界面
            pass
        try:
            self.root.after(self._SANDBOX_REFRESH_MS, self._sandbox_monitor_tick)
        except Exception:  # noqa: BLE001
            pass

    # ---- 沙箱循环守护启停（调用 run_sandbox_daemon.py --start/--stop/--status）----
    def _resolve_daemon_script() -> Path:
        """健壮定位 run_sandbox_daemon.py：兼容 pyc 直载（__file__ 指向
        __pycache__/*.pyc）与常规 import；回退 sys.argv[0] / cwd。"""
        import sys as _sys
        def _root_from(f: Path) -> Path:
            f = Path(f).resolve()
            # 常规: desktop_gui_parts/gui_sandbox_monitor.py -> parent.parent = 项目根
            # pyc:  desktop_gui_parts/__pycache__/gui_sandbox_monitor.cpython-311.pyc
            #       需再上溯一级才是项目根
            if f.name.endswith(".pyc") and f.parent.name == "__pycache__":
                return f.parent.parent.parent
            return f.parent.parent
        cands = [
            _root_from(Path(__file__)) / "sandbox" / "v8_code_sandbox" / "run_sandbox_daemon.py",
            _root_from(Path(_sys.argv[0])) / "sandbox" / "v8_code_sandbox" / "run_sandbox_daemon.py",
            Path(_sys.argv[0]).resolve().parent / "sandbox" / "v8_code_sandbox" / "run_sandbox_daemon.py",
            Path.cwd() / "sandbox" / "v8_code_sandbox" / "run_sandbox_daemon.py",
        ]
        for c in cands:
            if c.is_file():
                return c
        return cands[0]

    _DAEMON_SCRIPT = _resolve_daemon_script()

    def _daemon_python_exe(self) -> str:
        """优先 GUI 同 venv 的 python.exe（pythonw 无 stdout，状态轮询需可捕获输出）。"""
        try:
            exe = Path(sys.executable).resolve()
            cand = exe.parent / "python.exe"
            if cand.exists():
                return str(cand)
        except Exception:  # noqa: BLE001
            pass
        return "python"

    def _sandbox_daemon_status(self) -> dict:
        """轮询 run_sandbox_daemon.py --status；失败回退 PID 文件 + 进程存活轻量判断。

        快速路径：PID 文件缺失或进程已死时直接返回已停止（不启动子进程）。
        循环运行中才调用 --status 获取权威状态（daemon_pid / daemon_alive / paused）。
        """
        pid = None
        pid_file = self._DAEMON_SCRIPT.parent / "v8_sandbox_loop.pid"
        try:
            if pid_file.exists():
                pid = int(pid_file.read_text(encoding="utf-8").strip() or "0") or None
        except Exception:  # noqa: BLE001
            pid = None
        alive = False
        if pid:
            try:
                import psutil as _ps
                alive = (_ps.pid_exists(pid)
                         and _ps.Process(pid).status() != _ps.STATUS_ZOMBIE)
            except Exception:  # noqa: BLE001 —— psutil 不可用时回退 os.kill 探测
                try:
                    os.kill(pid, 0)
                    alive = True
                except Exception:  # noqa: BLE001
                    alive = False
        if not alive:
            return {"daemon_pid": pid, "daemon_alive": False, "paused": False}
        try:
            kwargs = {}
            if hasattr(subprocess, "CREATE_NO_WINDOW"):
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            _r = subprocess.run(
                [self._daemon_python_exe(), str(self._DAEMON_SCRIPT), "--status"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=6, **kwargs)
            # [FIX-ENC-20261118] text=True 默认用 cp936 解码 UTF-8 输出，遇非法字节
            # 会让 _readerthread 崩溃、stdout 变 None；显式 utf-8 + errors=replace + 判空
            out = (_r.stdout or "").strip()
            if out:
                st = json.loads(out)
                if isinstance(st, dict):
                    return st
        except Exception:  # noqa: BLE001 —— 状态读取失败降级为 PID/存活轻量结果
            pass
        return {"daemon_pid": pid, "daemon_alive": True, "paused": False}

    def _toggle_sandbox_daemon(self):
        """点击开关：运行中→停止，已停止→启动（后台线程执行，不卡 GUI 主线程）。"""
        if getattr(self, "_daemon_op_running", False):
            return
        self._daemon_op_running = True
        self.sbox_daemon_btn.config(state="disabled")

        def _work():
            result_msg = ""
            try:
                st = self._sandbox_daemon_status()
                action = "--stop" if st.get("daemon_alive") else "--start"
                kwargs = {}
                if hasattr(subprocess, "CREATE_NO_WINDOW"):
                    kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
                r = subprocess.run(
                    [self._daemon_python_exe(), str(self._DAEMON_SCRIPT), action],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=20, **kwargs)
                # [FIX-ENC-20261118] 同上：stdout/stderr 可能为 None
                tail = ((r.stdout or "").strip() or (r.stderr or "").strip() or "")[-500:]
                if r.returncode == 0:
                    result_msg = (f"沙箱循环已{'停止' if action == '--stop' else '启动'}，"
                                  "按钮旁状态将自动刷新")
                else:
                    result_msg = f"操作失败(rc={r.returncode}): {tail}"
            except Exception as exc:  # noqa: BLE001
                result_msg = f"操作异常: {type(exc).__name__}: {exc}"
            finally:
                self._daemon_op_running = False
                try:
                    self.root.after(0, self._after_daemon_op, result_msg)
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(target=_work, daemon=True).start()

    def _after_daemon_op(self, msg: str):
        """后台启停结束后回到主线程：恢复按钮 + 立即刷新状态 + 提示结果。"""
        try:
            self.sbox_daemon_btn.config(state="normal")
            self._refresh_sandbox_monitor_once()
        except Exception:  # noqa: BLE001
            pass
        try:
            if msg:
                messagebox.showinfo("沙箱循环控制", msg)
        except Exception:  # noqa: BLE001
            pass

    def _refresh_sandbox_monitor_once(self):
        """读取沙箱状态并更新只读视图（与 /api/v8_sandbox/status 同口径）。"""
        if not hasattr(self, "sbox_status_label"):
            return
        try:
            from backend.api.v8_sandbox_status import build_v8_sandbox_status
            data = build_v8_sandbox_status(max_recent=self._SANDBOX_RECENT_TAIL)
        except Exception:  # noqa: BLE001
            data = {"ok": False, "loop": {}, "runs": {}, "recent": [],
                    "sc_signal": None, "last_run": None}
        loop = data.get("loop") or {}
        runs = data.get("runs") or {}
        sc = (data.get("sc_signal") or {}).get("sc")
        last_ts = (data.get("last_run") or {}).get("ts") or "--"

        epoch = int(loop.get("epoch_count", 0) or 0)
        paused = bool(loop.get("paused", False))
        self.sbox_status_label.config(
            text=f"状态: {'暂停(Paused)' if paused else '运行/空闲'} | "
                 f"epoch: {epoch} | 最后决策: {loop.get('last_decision') or '--'}")
        self.sbox_epoch_bar["maximum"] = max(1, epoch)
        self.sbox_epoch_bar["value"] = epoch
        self.sbox_detail_label.config(
            text=f"runs: {runs.get('total', 0)} | ok: {runs.get('ok', 0)} | "
                 f"fail: {runs.get('fail', 0)} | S_c: "
                 f"{sc if sc is not None else '--'} | 最后运行: {last_ts}")

        # ---- 自我递归迭代更新提示（GUI 可见）----
        # [改进-5 2026-10-24] 在线同步口径：优先读 hot_reload_state.json
        # 显示"在线同步已生效（generation + 时间）"或具体失败原因；
        # 不再显示"需重启才生效"固定文案。
        notice = data.get("notice") or {}
        loop_notice = loop.get("last_notice")
        _hr = {}
        try:
            import json as _json
            _hr_p = os.path.join(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))),
                "memory", "evolution", "hot_reload_state.json")
            if os.path.isfile(_hr_p):
                with io.open(_hr_p, "r", encoding="utf-8") as _f:
                    _hr = _json.load(_f)
        except Exception:  # noqa: BLE001
            _hr = {}
        if (_hr.get("ok") or _hr.get("generation") is not None):
            _gen = _hr.get("generation", "?")
            _ts = str(_hr.get("updated_at", ""))[11:19] or "--:--:--"
            _patch = _hr.get("last_patch_id") or _hr.get("patch_id") or ""
            _notice_txt = (f"在线同步已生效（generation={_gen} @ {_ts}）"
                           + (f" | patch={_patch}" if _patch else ""))
        elif _hr.get("error"):
            _notice_txt = f"在线同步失败: {str(_hr.get('error'))[:60]}"
        elif notice.get("notice"):
            _notice_txt = (f"{notice.get('notice')} "
                           f"(patch={notice.get('patch_id')} @ "
                           f"{str(notice.get('ts'))[11:19] or notice.get('ts')})")
        elif loop_notice:
            _notice_txt = f"{loop_notice}（已登记 loop_state，在线同步生效中）"
        else:
            _notice_txt = "--"
        if hasattr(self, "sbox_notice_label"):
            self.sbox_notice_label.config(text=f"自我递归迭代提示: {_notice_txt}")

        tree = self.sbox_event_tree
        tree.delete(*tree.get_children())
        recs = data.get("recent") or []
        if not recs:
            tree.insert("", "end", values=("--", "--", "--", "--", "--",
                                           "暂无运行记录"))
            return
        for rec in reversed(recs):  # 最新在上
            ts = str(rec.get("ts", ""))[11:19] or "--:--:--"
            cmd = str(rec.get("cmd", "?"))[:34]
            exit_code = rec.get("exit_code")
            m = rec.get("metrics") or {}
            sc_v = (m.get("sc") if isinstance(m, dict) else None)
            err = str(rec.get("error") or "")[:36] or "--"
            epoch_v = str(rec.get("epoch", "--")) if rec.get("epoch") is not None else "--"
            tree.insert("", "end",
                        values=(ts, cmd, str(exit_code), str(epoch_v),
                                f"{sc_v:.4f}" if isinstance(sc_v, (int, float))
                                else "--", err),
                        tags=("ok" if exit_code == 0 else "fail"))

        # ---- 沙箱循环守护状态：轮询 run_sandbox_daemon.py --status 动态更新 ----
        if hasattr(self, "sbox_daemon_label"):
            d = self._sandbox_daemon_status()
            try:
                from backend.evolution.autonomy_gate import read_level as _rl
                _lvl = str(_rl()).upper()
            except Exception:  # noqa: BLE001
                _lvl = "?"
            if d.get("daemon_alive"):
                txt = (f"沙箱循环: 运行中 PID={d.get('daemon_pid')}"
                       + ("（暂停中）" if d.get("paused") else "")
                       + f" · RSI={_lvl}")
                fg = "#16A34A"
            else:
                txt = f"沙箱循环: 已停止 · RSI={_lvl}"
                if _lvl == "L0":
                    txt += "（RSI=L0 仅只读，启动会被拒绝，请先打开对话屏 RSI 开关）"
                    fg = "#B45309"
                else:
                    fg = "#DC2626"
            self.sbox_daemon_label.config(text=txt, fg=fg)
            if hasattr(self, "sbox_daemon_btn"):
                self.sbox_daemon_btn.config(
                    text="停止沙箱循环" if d.get("daemon_alive") else "启动沙箱循环")
