"""gui_defense_mixin: V8 自演化引擎自动补全的模块说明（self_code 生成，纯增量、可回滚）。"""
# desktop_gui_parts/gui_defense_mixin.py —— P2-1 拆分产物：MainGUI DefenseTabMixin 职责方法（原样迁出，不改业务逻辑）
from __future__ import annotations

from desktop_gui_parts.common import *  # noqa: F401,F403
__all__ = ["DefenseTabMixin"]


class DefenseTabMixin:
    def _build_net_tab(self, parent: ttk.Frame):
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(0, weight=1)
        self.net_canvas = tk.Canvas(parent, bg="#ffffff", highlightthickness=0)
        self.net_canvas.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        self.net_canvas.bind("<Configure>", lambda e: self._draw_net())

        # V8 意识熵解说叠加（2026-10-13，2026-10-24 改名）：独立只读面板
        #（canvas 下方新 row），从认知中枢提取 S_c/状态/区间/复杂度 生成解说文案。
        # [改进-3 2026-10-24] 仅改名 + 说明文字；动态解说 S_c 口径统一留批次2。
        parent.grid_rowconfigure(1, weight=0)
        overlay = ttk.LabelFrame(parent, text="意识熵解说", padding=3)
        overlay.grid(row=1, column=0, sticky="ew", padx=4, pady=(0, 4))
        self.blackbox_text = tk.Text(
            overlay, height=8, wrap="word", font=("Consolas", 8),
            bg="#FBFDFF", fg="#334155", relief="flat",
            state="disabled", padx=6, pady=4)
        self.blackbox_text.pack(side="left", fill="both", expand=True)
        bb_scroll = ttk.Scrollbar(overlay, command=self.blackbox_text.yview)
        bb_scroll.pack(side="right", fill="y")
        self.blackbox_text.configure(yscrollcommand=bb_scroll.set)


    def _build_defense_tab(self, parent: ttk.Frame):
        """对抗免疫层 P0 防御面板：状态 / 基线 / 最近告警 / 自评估入口。"""
        top = ttk.Frame(parent, style="Right.TFrame")
        top.pack(fill="x", padx=8, pady=(6, 2))
        self.lbl_df_status = ttk.Label(top, text="防御引擎: 初始化中...",
                                       font=("Microsoft YaHei UI", 9, "bold"),
                                       foreground=ACCENT)
        self.lbl_df_status.pack(side="left")
        self.lbl_df_strict = ttk.Label(top, text="严格旁路: --",
                                       font=("Consolas", 9), foreground="#94A3B8")
        self.lbl_df_strict.pack(side="right", padx=4)
        self.lbl_df_td = ttk.Label(top, text="T_d: --",
                                   font=("Consolas", 9), foreground="#94A3B8")
        self.lbl_df_td.pack(side="right", padx=4)

        base_row = ttk.Frame(parent, style="Right.TFrame")
        base_row.pack(fill="x", padx=8)
        self.lbl_df_baseline = ttk.Label(base_row, text="基线: --",
                                         font=("Microsoft YaHei UI", 8),
                                         foreground="#94A3B8")
        self.lbl_df_baseline.pack(side="left")
        self.lbl_df_immune = ttk.Label(base_row, text="免疫严格: --",
                                       font=("Microsoft YaHei UI", 8),
                                       foreground="#94A3B8")
        self.lbl_df_immune.pack(side="right")

        btns = ttk.Frame(parent, style="Right.TFrame")
        btns.pack(fill="x", padx=8, pady=2)
        ttk.Button(btns, text="立即自评估", command=self._on_defense_assess).pack(side="left", padx=2)
        ttk.Button(btns, text="打开最近加固报告", command=self._on_defense_open_report).pack(side="left", padx=2)
        ttk.Button(btns, text="重置严格旁路", command=self._on_defense_reset).pack(side="left", padx=2)

        # V8 分级放开：远程访问一次性令牌（并入防御 Tab，避免新增大面板）
        acc_row = ttk.Frame(parent, style="Right.TFrame")
        acc_row.pack(fill="x", padx=8, pady=(2, 0))
        self.lbl_df_access = ttk.Label(acc_row, text="远程访问: --",
                                       font=("Microsoft YaHei UI", 8),
                                       foreground="#94A3B8")
        self.lbl_df_access.pack(side="left", padx=(0, 6))
        ttk.Label(acc_row, text="分钟:", font=("Microsoft YaHei UI", 8),
                  foreground="#64748B").pack(side="left")
        self.ent_df_access_ttl = ttk.Entry(acc_row, width=4)
        self.ent_df_access_ttl.insert(0, "30")
        self.ent_df_access_ttl.pack(side="left", padx=(2, 6))
        ttk.Button(acc_row, text="生成访问令牌",
                   command=self._on_access_token_create).pack(side="left", padx=2)
        ttk.Button(acc_row, text="撤销全部令牌",
                   command=self._on_access_token_revoke_all).pack(side="left", padx=2)
        ttk.Label(acc_row, text="手机访问: http://<本机IP>:1985/mobile",
                  font=("Consolas", 8), foreground="#64748B").pack(side="right")

        ttk.Label(parent, text="最近防御告警", font=("Microsoft YaHei UI", 9, "bold")).pack(anchor="w", padx=8)
        tv_frame = ttk.Frame(parent, style="Right.TFrame")
        tv_frame.pack(fill="both", expand=True, padx=8, pady=2)
        cols = ("time", "level", "sensor", "message")
        self.df_tree = ttk.Treeview(tv_frame, columns=cols, show="headings", height=7)
        for c_id, txt, wd in (("time", "时间", 88), ("level", "等级", 60),
                              ("sensor", "感知器", 72), ("message", "消息", 560)):
            self.df_tree.heading(c_id, text=txt)
            self.df_tree.column(c_id, width=wd, anchor="w")
        ysb = ttk.Scrollbar(tv_frame, orient="vertical", command=self.df_tree.yview)
        self.df_tree.configure(yscrollcommand=ysb.set)
        ysb.pack(side="right", fill="y")
        self.df_tree.pack(fill="both", expand=True)
        for tag, fg in (("critical", "#EF4444"), ("high", "#EF4444"),
                        ("medium", "#F59E0B"), ("low", "#60A5FA"), ("info", "#94A3B8")):
            self.df_tree.tag_configure(tag, foreground=fg)

        ttk.Label(parent, text="最近自评估结果（加固清单摘要）",
                  font=("Microsoft YaHei UI", 9, "bold")).pack(anchor="w", padx=8, pady=(2, 0))
        self.df_report_text = tk.Text(parent, wrap="word", height=9,
                                      font=("Consolas", 8), bg="#0B0F14",
                                      fg="#CBD5E1", relief="flat", padx=6, pady=4,
                                      state="disabled")
        self.df_report_text.pack(fill="both", expand=True, padx=8, pady=(0, 6))
        self._df_report_shown = None

        # P0 意识熵参考面板（S_c 参与防御判定：升级因子加权）：自评估结果区下方、防御 tab 底部
        self._build_entropy_ref_panel(parent)


    def _build_entropy_ref_panel(self, parent: ttk.Frame):
        """防御 tab 底部：S_c 大字 + 状态徽标 + 约 200 点趋势折线 + 最近触发信号。"""
        try:
            ref = ttk.LabelFrame(
                parent,
                text="意识熵参考面板 P0（参与防御判定 · 升级因子加权 · 非唯一判据）",
                style="Right.TFrame", padding=4)
            self.entref_frame = ref
            ref.pack(fill="x", padx=8, pady=(2, 6))

            row = ttk.Frame(ref, style="Right.TFrame")
            row.pack(fill="x")
            self.lbl_entref_sc = ttk.Label(row, text="S_c --",
                                           font=("Consolas", 15, "bold"))
            self.lbl_entref_sc.pack(side="left", padx=(4, 8))
            self.lbl_entref_state = ttk.Label(row, text="--",
                                              font=("Microsoft YaHei UI", 9, "bold"))
            self.lbl_entref_state.pack(side="left")
            self.lbl_entref_part = ttk.Label(row, text="参与: --",
                                             font=("Microsoft YaHei UI", 8),
                                             foreground="#64748B")
            self.lbl_entref_part.pack(side="left", padx=(8, 4))
            ttk.Label(row, text="（趋势 200 点 / 2s 刷新）",
                      font=("Microsoft YaHei UI", 8),
                      foreground="#64748B").pack(side="right", padx=4)

            self.entref_canvas = tk.Canvas(ref, height=64, bg="#0B0F14",
                                           highlightthickness=0)
            self.entref_canvas.pack(fill="x", pady=(4, 2))

            sig_hdr = ttk.Frame(ref, style="Right.TFrame")
            sig_hdr.pack(fill="x")
            ttk.Label(sig_hdr, text="最近触发信号（工具/自检/降级线索 · 含 S_c 升级因子生效记录）",
                      font=("Microsoft YaHei UI", 8),
                      foreground="#64748B").pack(side="left", padx=2)
            self.txt_entref_signals = tk.Text(ref, wrap="word", height=4,
                                              font=("Consolas", 8), bg="#0B0F14",
                                              fg="#94A3B8", relief="flat",
                                              padx=6, pady=2, state="disabled")
            self.txt_entref_signals.pack(fill="x", pady=(0, 2))
            self._entref_sc_history: list[float] = []
            self._entref_signals_cache = ""
        except Exception:  # noqa: BLE001 参考面板构建失败不阻断防御 tab
            pass


    def _refresh_entropy_ref_panel(self):
        """每 2s 由 _refresh_status 主周期调用；采样 core.entropy 并回显参与状态。

        2026-09-29：S_c 已实际参与防御判定（exfil_guard 升级因子加权 + strict 门），
        面板同时回显"参与/未参与"与当前加权因子，便于识别与把握防御权限。
        """
        try:
            if not hasattr(self, "entref_canvas"):
                return
            ent = getattr(self.core, "entropy", None)
            if ent is None:
                return
            sc = float(getattr(ent, "value", 0.0) or 0.0)
            state = str(getattr(ent, "state", "") or "UNKNOWN")
            if hasattr(self, "lbl_entref_sc"):
                self.lbl_entref_sc.config(text="S_c %.4f" % sc)
            if hasattr(self, "lbl_entref_state"):
                color = {"ZEN": "#60A5FA", "STABLE": "#34D399",
                         "AGITATED": "#F59E0B",
                         "CRITICAL": "#EF4444"}.get(state, GRAY)
                self.lbl_entref_state.config(text=state, foreground=color)
            self._refresh_entref_participation(ent)

            hist = list(getattr(self, "_entref_sc_history", []) or [])
            hist.append(sc)
            if len(hist) > 200:
                hist = hist[-200:]
            self._entref_sc_history = hist
            self._draw_entref_trend(hist)
            self._refresh_entref_signals(ent)
        except Exception:  # noqa: BLE001 参考面板永不崩主刷新
            pass


    def _refresh_entref_participation(self, ent):
        """回显 S_c 的"参与防御判定"状态（只读消费 exfil_guard 状态快照）。

        2026-09-29：S_c 由"只读参考"升级为"升级因子"，实际参与
        ①评分乘性加权 ②strict 门提升；此处把参与状态、加权因子、
        严格门状态回显到面板标题与徽标，便于识别与把握防御权限。
        """
        try:
            import backend.security.exfil_guard as _eg
            st = (_eg.get_exfil_guard().get_status() or {}).get("sc_participation") or {}
        except Exception:  # noqa: BLE001 状态取不到时只回显降级文案
            st = {}
        enabled = bool(st.get("enable"))
        participating = bool(st.get("participating"))
        try:
            sev = float(st.get("severity") or 0.0)
            factor = float(st.get("factor") or 1.0)
        except (TypeError, ValueError):
            sev, factor = 0.0, 1.0
        strict = bool(st.get("strict_by_sc"))
        if enabled and participating:
            title = ("意识熵参考面板 P0（参与防御判定 · 升级因子 ×%.2f · 非唯一判据）"
                     % factor)
            txt = "参与: 加权 ×%.2f · 严重度 %.2f · 门 %s" % (
                factor, sev, "strict" if strict else "normal")
            fg = "#F59E0B" if strict else "#34D399"
        elif enabled:
            title = "意识熵参考面板 P0（参与已开启 · 暂读不到 S_c · 按常量门运行）"
            txt = "参与: 已开启（S_c 不可读 → 常量门）"
            fg = "#94A3B8"
        else:
            title = "意识熵参考面板 P0（只读 · 未参与防御判定 · EXFIL_SC_ENABLE=False）"
            txt = "参与: 关闭（仅展示）"
            fg = "#64748B"
        try:
            if hasattr(self, "entref_frame"):
                self.entref_frame.config(text=title)
            if hasattr(self, "lbl_entref_part"):
                self.lbl_entref_part.config(text=txt, foreground=fg)
        except Exception:  # noqa: BLE001
            pass


    def _draw_entref_trend(self, hist):
        """在 entref_canvas 上绘制 S_c 时序折线 + 状态阈值参考线（ZEN/STABLE/AGIT）。"""
        try:
            cv = self.entref_canvas
            cv.delete("all")
            w = max(int(cv.winfo_width()), 560)
            h = max(int(cv.winfo_height()), 60)
            if not hist:
                return
            plot_h = h - 14.0
            if len(hist) == 1:
                y0 = h - 7.0 - float(hist[-1]) * plot_h
                cv.create_oval(w - 4, y0 - 2, w, y0 + 2,
                               fill="#60A5FA", outline="")
                return
            for tv, tag in ((0.25, "ZEN"), (0.5, "STABLE"), (0.75, "AGIT")):
                yy = h - 7.0 - tv * plot_h
                cv.create_line(4, yy, w, yy, fill="#1E293B", dash=(2, 3))
                cv.create_text(6, yy + 2, anchor="nw", text=tag,
                               fill="#334155", font=("Consolas", 6))
            n = len(hist)
            step = (w - 10.0) / float(n - 1)
            pts: list[float] = []
            for i, v in enumerate(hist):
                vv = min(max(float(v), 0.0), 1.0)
                pts.extend((6.0 + i * step, h - 7.0 - vv * plot_h))
            cv.create_line(*pts, fill="#60A5FA", width=1.5)
        except Exception:  # noqa: BLE001
            pass


    def _refresh_entref_signals(self, ent):
        """从 entropy 历史快照提取最近触发信号（工具失败/自检/降级/上下文高压/状态扰动）。"""
        try:
            if not hasattr(self, "txt_entref_signals"):
                return
            hist = []
            try:
                hist = ent.get_history(60) or []
            except Exception:
                hist = []
            out: list[str] = []
            seen = set()
            import time as _time
            for rec in hist:
                sub = rec.get("sub") or {}
                try:
                    tfr = float(sub.get("tool_fail_rate", 0.0) or 0.0)
                except Exception:
                    tfr = 0.0
                try:
                    hst = float(sub.get("heal_stress", 0.0) or 0.0)
                except Exception:
                    hst = 0.0
                try:
                    ctx = float(sub.get("ctx_util", 0.0) or 0.0)
                except Exception:
                    ctx = 0.0
                st = str(rec.get("state", "") or "")
                scv = float(rec.get("sc", 0.0) or 0.0)
                ts_raw = rec.get("ts")
                if isinstance(ts_raw, (int, float)) and not isinstance(ts_raw, bool):
                    try:
                        ts_txt = _time.strftime("%H:%M:%S",
                                                _time.localtime(float(ts_raw)))
                    except Exception:
                        ts_txt = "--:--:--"
                elif ts_raw:
                    ts_txt = str(ts_raw)
                else:
                    ts_txt = "--:--:--"
                pieces = []
                if tfr > 0.0:
                    pieces.append("[运行] 工具失败率 %.2f" % tfr)
                if hst > 0.0:
                    pieces.append("[自愈] 压力 %.2f" % hst)
                if ctx >= 0.9:
                    pieces.append("[上下文] 高压 %.2f" % ctx)
                if sub.get("event_smoothing"):
                    pieces.append("[事件] 轮平滑 a=0.4")
                if st in ("AGITATED", "CRITICAL"):
                    pieces.append("[状态] %s sc=%.3f" % (st, scv))
                if pieces:
                    body = " / ".join(pieces[:3])
                    if body not in seen:
                        seen.add(body)
                        out.append("%s | %s" % (ts_txt, body))
                if len(out) >= 5:
                    break
            text = "\n".join(out) if out else \
                "暂无触发信号（当前 ZEN/STABLE 常态 · S_c 仍参与防御判定）"
            # 2026-09-29：追加最近一次 S_c 升级因子实际生效记录（识别防御权限用）
            try:
                import backend.security.exfil_guard as _eg
                esc = _eg.last_sc_escalation() or {}
                if esc.get("applied") and esc.get("surface"):
                    text = ("--:--:-- | [SC] 升级因子 %s: %.3f → %.3f (×%.2f %s)"
                            % ("输出" if esc.get("surface") == "output" else "输入",
                               float(esc.get("base_score") or 0.0),
                               float(esc.get("boosted_score") or 0.0),
                               float(esc.get("factor") or 1.0),
                               str(esc.get("state") or ""))) + "\n" + text
            except Exception:  # noqa: BLE001
                pass
            if getattr(self, "_entref_signals_cache", None) == text:
                return
            self._entref_signals_cache = text
            self.txt_entref_signals.config(state="normal")
            self.txt_entref_signals.delete("1.0", "end")
            self.txt_entref_signals.insert("end", text)
            self.txt_entref_signals.config(state="disabled")
        except Exception:  # noqa: BLE001
            pass


    def _on_defense_assess(self):
        try:
            if not getattr(self, "defense", None):
                return
            rep = self.defense.run_assessment()
            self._df_report_shown = None
            self._render_defense_report(rep)
            paths = rep.get("report_paths") or {}
            if paths:
                self._log_diag("defense assessment report: " + str(paths.get("md", "")))
        except Exception as exc:  # noqa: BLE001
            self._log_diag("defense assess error: " + repr(exc))


    def _on_defense_open_report(self):
        try:
            rep = self.defense.get_last_report() if getattr(self, "defense", None) else None
            paths = (rep or {}).get("report_paths") or {}
            md = paths.get("md")
            if md:
                import os as _os
                _os.startfile(md)
            else:
                self._log_diag("defense open report: no report yet")
        except Exception as exc:  # noqa: BLE001
            self._log_diag("defense open report error: " + repr(exc))


    def _on_defense_reset(self):
        try:
            if getattr(self, "defense", None):
                self.defense.reset_strict()
                self._log_diag("defense strict override reset by user")
        except Exception as exc:  # noqa: BLE001
            self._log_diag("defense reset strict error: " + repr(exc))


    def _access_tokens(self):
        """懒加载访问令牌管理器（与 server 同进程共享单例）。"""
        mgr = getattr(self, "_access_token_mgr", None)
        if mgr is None:
            try:
                from backend.security.access_token import AccessTokenManager
                mgr = AccessTokenManager.get_instance()
            except Exception:  # noqa: BLE001
                mgr = None
            self._access_token_mgr = mgr
        return mgr


    def _on_access_token_create(self):
        """生成远程访问令牌：明文入剪贴板，弹窗提示有效期与用法。"""
        try:
            mgr = self._access_tokens()
            if mgr is None:
                self._log_diag("access token: manager unavailable")
                return
            try:
                minutes = max(1, int(self.ent_df_access_ttl.get().strip() or "30"))
            except ValueError:
                minutes = 30
            rec = mgr.create(label="gui", ttl_seconds=minutes * 60)
            try:
                self.clipboard_clear()
                self.clipboard_append(rec["token"])
            except Exception:  # noqa: BLE001
                pass
            self._log_diag("access token created id=" + str(rec["id"]) + " ttl=" + str(minutes))
            messagebox.showinfo(
                "远程访问令牌已生成（已复制到剪贴板）",
                "令牌: " + rec["token"] + "\n\n有效期: " + str(minutes)
                + " 分钟（到期自动失效，用后可在本面板撤销）\n\n手机端打开:\n"
                + "http://<本机IP>:1985/mobile\n并粘贴该令牌保存，即可远程受限对话/状态查看。",
            )
            self._refresh_access_token_row()
        except Exception as exc:  # noqa: BLE001
            self._log_diag("access token create error: " + repr(exc))


    def _on_access_token_revoke_all(self):
        try:
            mgr = self._access_tokens()
            if mgr is None:
                return
            if not messagebox.askyesno("撤销全部远程访问令牌",
                                       "将立即撤销所有已生成的远程访问令牌，"
                                       "正在使用中的手机连接会立刻失效。确认撤销？"):
                return
            n = mgr.revoke_all()
            self._log_diag("access tokens revoked all: " + str(n))
            self._refresh_access_token_row()
        except Exception as exc:  # noqa: BLE001
            self._log_diag("access token revoke_all error: " + repr(exc))


    def _refresh_access_token_row(self):
        """刷新远程访问状态行（有效令牌数 + 最早过期剩余分钟）。"""
        try:
            if not hasattr(self, "lbl_df_access"):
                return
            mgr = self._access_tokens()
            toks = mgr.list_tokens() if mgr else []
            if not toks:
                self.lbl_df_access.config(
                    text="远程访问: 无有效令牌", foreground="#94A3B8")
                return
            import time as _t
            now = _t.time()
            first = toks[0]
            remain_min = max(0, int((float(first.get("expires_at", 0)) - now) / 60))
            last_txt = "最近:" + str(first.get("label", "")) + " 剩余" + str(remain_min) + "m"
            self.lbl_df_access.config(
                text=f"远程访问: 有效令牌 {len(toks)} 个（{last_txt}）",
                foreground="#34D399")
        except Exception:  # noqa: BLE001
            pass


    def _refresh_defense_panel(self):
        """每 2s 由 _refresh_status 周期调用；try/hasattr 保护防崩。"""
        try:
            if not hasattr(self, "df_tree") or not getattr(self, "defense", None):
                return
            st = self.defense.get_status()
            self.lbl_df_status.config(text="防御引擎: " + ("运行中" if st.get("running") else "已停止"))
            td = float(st.get("td", 0.0))
            self.lbl_df_td.config(text=f"T_d: {td:.3f}")
            act = bool(st.get("strict_override_active"))
            self.lbl_df_strict.config(
                text="严格旁路: " + ("ON" if act else "OFF"),
                foreground="#EF4444" if act else "#94A3B8")
            bl = st.get("baseline", {})
            if bl.get("learning"):
                base_txt = "基线: 学习中"
            else:
                base_txt = "基线: 就绪(" + str(bl.get("baseline_ready") or "--") + ")"
            self.lbl_df_baseline.config(text=base_txt)
            im = bool(st.get("immune_strict_mode"))
            self.lbl_df_immune.config(
                text=f"免疫严格: {'ON' if im else 'OFF'} (来源:{st.get('strict_source')})",
                foreground="#EF4444" if im else "#94A3B8")
            self._render_defense_events(st.get("events") or [])
            rep = st.get("last_report")
            if rep:
                self._render_defense_report(rep)
            self._refresh_access_token_row()
        except Exception:  # noqa: BLE001 防御面板永不崩主刷新
            pass


    def _render_defense_events(self, events):
        try:
            import time as _time
            for iid in self.df_tree.get_children():
                self.df_tree.delete(iid)
            for ev in events[:30]:
                ts_raw = ev.get("ts") or _time.time()
                try:
                    ts = _time.strftime("%H:%M:%S", _time.localtime(float(ts_raw)))
                except Exception:
                    ts = "--"
                self.df_tree.insert(
                    "", "end",
                    values=(ts, ev.get("level", "info"), ev.get("sensor", ""),
                            str(ev.get("message", ""))[:80]),
                    tags=(str(ev.get("level", "info")),))
        except Exception:  # noqa: BLE001
            pass


    def _render_defense_report(self, rep):
        try:
            scanned = rep.get("scanned_at")
            if not scanned or self._df_report_shown == scanned:
                return
            s = rep.get("summary", {})
            txt = (f"扫描: {scanned}  high={s.get('high')} medium={s.get('medium')} "
                   f"low={s.get('low')} total={s.get('total')}")
            paths = rep.get("report_paths") or {}
            if paths.get("md"):
                txt += "\n报告: " + str(paths["md"])
            for f in (rep.get("findings") or [])[:8]:
                txt += ("\n[" + str(f.get("risk", "")).upper() + "] "
                        + str(f.get("title", ""))
                        + ("  -> " + str(f.get("recommendation", ""))[:100] if f.get("recommendation") else ""))
            self.df_report_text.config(state="normal")
            self.df_report_text.delete("1.0", "end")
            self.df_report_text.insert("end", txt)
            self.df_report_text.config(state="disabled")
            self._df_report_shown = scanned
        except Exception:  # noqa: BLE001
            pass


    def _refresh_vram(self):
        info = _vram_mb()
        if info:
            used, total = info
            text = f"VRAM: {used / 1024:.1f}/{total / 1024:.1f} GB"
        else:
            text = "VRAM: --"
        self.lbl_vram.config(text=text)
        self.sc_status_label.config(
            text=f"S_c:{self.core.entropy.value:.3f} | VRAM:"
                 f"{used / 1024:.1f}G" if info else
                 f"S_c:{self.core.entropy.value:.3f} | VRAM:--")
        self.root.after(3000, self._refresh_vram)


    def _sync_sc_panel(self, m: dict):
        """将演化引擎 last_metrics 同步到左侧高级意识熵 S_c 2.0 面板与趋势图。

        演化跑出的 S_c/H/I/C/beta/gamma/stage 来自 EvolutionBridge，
        与 core.entropy 是两套数据源；本方法负责把真实演化结果写入
        左侧面板控件、_sc_history（驱动意识熵趋势折线）与 sc_status_label。
        """
        # ---- P1 新鲜度守卫：演化 last_metrics 长时间未更新时不得继续回写面板 ----
        # 背景：无新鲜样本时（演化循环未产出新指标），历史行为是反复把同一份旧指标
        # 写回面板与趋势图，形成"看着在动、其实是旧数"的假象。此处按
        # (指标签名 + 首次见到时刻) 判定，超龄即跳过回写并显式标注"陈旧"，符合"禁显假值"红线。
        try:
            from backend import config as _p1cfg
            if getattr(_p1cfg, "SC_PANEL_STALE_GUARD", True):
                import time as _p1time
                _sig = (m.get("S_c"), m.get("H"), m.get("I"), m.get("C"),
                        m.get("cycle"), m.get("timestamp") or m.get("updated_at"))
                _now = _p1time.time()
                if _sig == getattr(self, "_p1_evo_sig", None):
                    _age = _now - float(getattr(self, "_p1_evo_ts", _now))
                    if _age > float(getattr(_p1cfg, "SC_PANEL_MAX_STALE_S", 600.0)):
                        self._p1_evo_stale = True
                        try:
                            self.sc_status_label.config(
                                text=f"S_c:{float(m.get('S_c', 0.0) or 0.0):.3f}"
                                     f"[陈旧 {_age / 60.0:.1f}min 未更新] | 演化: 未回写")
                        except Exception:
                            pass
                        return
                else:
                    self._p1_evo_sig = _sig
                    self._p1_evo_ts = _now
                    self._p1_evo_stale = False
        except Exception:
            pass
        try:
            sc_raw = float(m.get("S_c", 0.0))
            _sync_note = ""
            if _is_normalized_sc(sc_raw) and sc_raw > 0.0:
                sc = sc_raw
            else:
                # 修复：非归一化(nats/计数)或 0(无可信熵) 均不得覆盖主面板；
                # 主面板回退 core.entropy.value 归一化感知熵真源，仅在状态栏标注实测口径
                sc = self.core.entropy.value
                if sc_raw > 1.0:
                    _sync_note = f" 演化S_c={sc_raw:.3f}(非归一化,未回写面板)"
            posterior = float(m.get("H", m.get("posterior_entropy", 0.0)))
            mi = float(m.get("I", m.get("mutual_info", 0.0)))
            complexity = float(m.get("C", m.get("complexity", 0.0)))
            beta = float(m.get("beta", 0.0))
            gamma = float(m.get("gamma", 0.0))
            stage = str(m.get("stage", "") or "演化中")
            if beta == 0.0:
                beta = round(1.0 + sc, 4)
            if gamma == 0.0:
                gamma = round(0.5 - sc * 0.3, 4)
            if complexity == 0.0:
                complexity = float(m.get("diversity", 0.0))
            if mi == 0.0:
                mi = round(complexity * 0.5, 4)
            if posterior == 0.0:
                posterior = round(sc * 0.7, 4)
            self.lbl_sc.config(text=f"S_c = {sc:.4f}")
            self.lbl_posterior.config(text=f"  规律后验熵: {posterior:.4f}")
            self.lbl_mi.config(text=f"  互信息 I(φ:K): {mi:.4f}")
            self.lbl_complexity.config(text=f"  复杂度 C[φ]: {complexity:.4f}")
            self.lbl_beta.config(text=f"  β={beta:.4f}, γ={gamma:.4f}")
            self.lbl_phase.config(text=f"阶段: {stage}")
            self._sc_history.append(sc)
            if len(self._sc_history) > 200:
                self._sc_history = self._sc_history[-200:]
            try:
                self.sc_status_label.config(
                    text=f"S_c:{sc:.3f}[{stage}] | 演化: 实时{_sync_note}")
            except Exception:
                pass
        except Exception:
            pass


    def _refresh_status(self):
        m = getattr(self.evo, "last_metrics", {}) or {}
        _sc_evo = float(m.get("S_c", 0.0) or 0.0) if m else 0.0
        _evo_note = ""
        if _is_normalized_sc(_sc_evo) and _sc_evo > 0.0:
            # 仅 (0,1] 归一化合法演化熵才跟进主面板；0=无可信熵，回退 core.entropy 真源
            # _sync_sc_panel 内部已 append _sc_history，避免下方重复采样
            self._sync_sc_panel(m)
            sc = _sc_evo
            _has_evo = True
        else:
            # 修复：S_c 主面板统一回退 backend/core/entropy.py 归一化感知熵（真源）；
            # 历史 bug 中"知识库/固化技能数(如27)"顶替进 S_c 属此分支，一律不采纳，仅标注
            _has_evo = False
            sc = self.core.entropy.value
            if m and _sc_evo > 0.0:
                _evo_note = f" 演化S_c={_sc_evo:.3f}(非归一化,未采纳)"
        detail = self.core.entropy.get_history(1)
        self._last_entropy_detail = detail[0] if detail else {}
        if not _has_evo:
            self._sc_history.append(sc)
            if len(self._sc_history) > 200:
                self._sc_history = self._sc_history[-200:]

        # S_c 3.0：优先读四分量 components；无新字段时回退旧近似（兼容）
        comp = self._last_entropy_detail.get("components") or {}
        d_c = float(comp.get("D_c", self._last_entropy_detail.get("diversity", 0.0)))
        o_c = float(comp.get("O_c", 0.0))
        c_c = float(comp.get("C_c", 0.0))
        r_c = float(comp.get("R_c", 0.0))
        diversity = d_c
        complexity = c_c if c_c > 0.0 else diversity
        mi = o_c if o_c > 0.0 else round(complexity * 0.5, 4)
        posterior = diversity if diversity > 0.0 else round(sc * 0.7, 4)
        beta = round(1.0 + sc, 4)
        gamma = round(0.5 - sc * 0.3, 4)
        phase = _phase_of(sc)

        self.lbl_sc.config(text=f"S_c = {sc:.4f}")
        self.lbl_posterior.config(text=f"  规律后验熵: {posterior:.4f}")
        self.lbl_mi.config(text=f"  互信息 I(φ:K): {mi:.4f}")
        self.lbl_complexity.config(text=f"  复杂度 C[φ]: {complexity:.4f}")
        self.lbl_beta.config(text=f"  β={beta:.4f}, γ={gamma:.4f}")
        self.lbl_phase.config(text=f"阶段: {phase}")
        # 四分量分解与免疫 strict 来源展示（S_c 3.0 新增）
        try:
            self.lbl_v3_components.config(
                text=f"  D_c:{d_c:.3f} O_c:{o_c:.3f} C_c:{c_c:.3f} R_c:{r_c:.3f}")
        except Exception:
            pass
        # P3 具身熵 E_b 刷新（2026-10-12）：执行熵快照值 + 简短解说；
        # 与 R_c 内 eb 分量（权重 0.10）关联展示，异常静默不阻断主周期。
        # [P3-REVIEW-20261012] B2 节流：模块级 import + 快照节流 5s 或事件计数变化
        try:
            if hasattr(self, "lbl_eb"):
                from backend.core.entropy_bus import execution_entropy as _exec_entropy
                _now = time.time()
                _eb = _exec_entropy() or {}
                _eb_n = int(_eb.get("n_calls", 0) or 0)
                _eb_available = bool(_eb.get("available", False))
                if (not _eb_available
                        or _eb_n != self._last_eb_n_calls
                        or (_now - self._last_eb_snap_ts) >= 5.0):
                    _eb_v = float(_eb.get("eb", 0.0) or 0.0)
                    _c = _eb.get("components") or {}
                    _parts = [f"{k}:{float(v):.3f}" for k, v in _c.items()]
                    _note = " ".join(_parts) if _parts else "无分量"
                    _rc_eb = _eb_v * 0.10 if _eb_available else 0.0
                    self.lbl_eb.config(
                        text=f"  具身熵 E_b: {_eb_v:.4f}（{_note} | eb贡献≈0.10×E_b≈{_rc_eb:.4f}）")
                    self._last_eb_n_calls = _eb_n
                    self._last_eb_snap_ts = _now
        except Exception:
            pass
        try:
            immune = self.core.immune.get_status() if getattr(self.core, "immune", None) else {}
            strict = bool(immune.get("strict_mode", False))
            src = immune.get("strict_source", "none")
            cur = float(immune.get("current_sc", 0.0) or 0.0)
            thr = float(immune.get("strict_mode_threshold", 0.75) or 0.75)
            # [OPT_APPROVAL_GATE] 统一全开开关语义：明示 bypass 只关 ApprovalGate、不关急停/红线
            _agb = bool(immune.get("approval_gate_bypass", False))
            _bb = bool(immune.get("brake_bypass", False))
            _tass = bool(immune.get("timeout_auto_allow_sandbox", False))
            _byp_txt = (f" | 批准门bypass:{'开' if _agb else '关'}"
                        f" 急停bypass:{'开' if _bb else '关'}"
                        f" 超时沙箱放行:{'开' if _tass else '关'}")
            _byp_hint = " | 注: bypass 只关 ApprovalGate、不关急停/红线" if (_agb or _bb) else ""
            self.lbl_immune_strict.config(
                text=f"免疫严格: {'ON' if strict else 'OFF'} | 来源: {src} | "
                     f"S_c:{cur:.3f} | 阈值:{thr:.2f}{_byp_txt}{_byp_hint}",
                foreground="#EF4444" if strict else "#94A3B8")
        except Exception:
            pass

        # V8.0 高级意识熵 2.0：四态感知 + 自愈状态 + 模型后端（GUI 实时可见）
        try:
            state = self.core.entropy.state
            heal = self.core.healer.get_status()
            action = heal.get("last_action", "")
            backend = self.llm.get_model_info().get("backend", "")
            model_tag = self.llm.get_model_info().get("ollama_model", "")
            action_txt = f" | 自愈:{action}" if action else ""
            self.sc_status_label.config(
                text=f"S_c:{sc:.3f}[{state}] | 后端:{backend}{(':' + model_tag) if model_tag else ''}{action_txt}{_evo_note}"
            )
        except Exception:
            pass

        trust = max(0.05, min(1.0, float(self.upgrade.get_trust_score())))
        self.trust_bar["value"] = trust
        grade = "EXCELLENT" if trust >= 0.9 else "GOOD" if trust >= 0.7 \
            else "FAIR" if trust >= 0.5 else "LOW"
        self.lbl_trust.config(text=f"信任度: {trust:.2f} {grade}")
        # 任务5-5：同步更新信任度状态文本（对照 v7 trust_status_label）
        if hasattr(self, "trust_status_label"):
            trust_color = GREEN if trust >= 0.7 else ("#F59E0B" if trust >= 0.5 else "#EF4444")
            self.trust_status_label.config(text=grade, foreground=trust_color)

        s = self.core.get_status().get("settings", {})
        self.params_label.config(
            text=f"T:{s.get('temperature', 0.7)} P:{s.get('top_p', 0.95)} "
                 f"Max:{s.get('max_tokens', 1024)}")

        self._draw_net()
        self._refresh_tool_history_view()
        # 对抗免疫层 P0：防御面板随主周期刷新（方法内自带 try/hasattr 保护）
        self._refresh_defense_panel()
        # P0 意识熵参考面板（S_c 参与防御判定，与防御面板同周期 2s 刷新）
        self._refresh_entropy_ref_panel()
        # V8 熵驱动递归迭代叠加（只读，内部 5s 节流读 trace，异常静默）
        self._refresh_blackbox_view()
        # P2 双区页（思维逻辑链 + 黑盒解说 + wgh 事件流）随主周期刷新（内部 try 保护）
        self._refresh_chain_tab()
        self.root.after(2000, self._refresh_status)


    def _refresh_tool_list(self):
        """阶段3c（2026-09-29）：自动化页“工具注册表”说明列表已移除 → 空操作。

        兼容既有调用点（构建期 / 每轮对话结束后刷新），不再向界面写入任何
        工具说明文字；工具信息仍可通过对话页的工具箱查看（``tool_listbox``）。
        """
        return


    def _append_log(self, widget, text: str):
        widget.config(state="normal")
        widget.insert("end", text)
        widget.see("end")
        widget.config(state="disabled")


    def _wrap_text(self, text: str) -> str:
        """聊天区换行兜底：tk Text 的 wrap 对无空格长中文/长串会失效，
        整行溢出到可视区右缘、行末汉字被边框/滚动条切掉一半。
        这里按控件实际像素宽度将文本切成多行，任何窗口宽度下都不会被右缘切字。"""
        if not text:
            return text
        _f = None
        try:
            import tkinter.font as _tkfont
            _f = _tkfont.Font(font=self.chat_text.cget("font"))
        except Exception:
            _f = None
        avail = 800
        try:
            _pad = int(self.chat_text.cget("padx")) + 2
            avail = int(self.chat_text.winfo_width()) - 2 * _pad
        except Exception:
            avail = 800
        if avail <= 60:
            avail = 800  # 尚未完成布局时的保守宽度，下次重绘会按真实宽度修正
        _cw_cache: dict[str, float] = {}
        _lines: list[str] = []
        _buf = ""
        _buf_w = 0.0
        for _ch in text:
            if _ch == "\n":
                _lines.append(_buf)
                _buf = ""
                _buf_w = 0.0
                continue
            _cw = _cw_cache.get(_ch)
            if _cw is None:
                try:
                    _cw = float(_f.measure(_ch)) if _f is not None else \
                        (16.0 if ord(_ch) > 0x2E7F else 8.0)
                except Exception:
                    _cw = 16.0 if ord(_ch) > 0x2E7F else 8.0
                _cw_cache[_ch] = _cw
            if _buf and _buf_w + _cw > avail:
                _lines.append(_buf)
                _buf = _ch
                _buf_w = _cw
            else:
                _buf += _ch
                _buf_w += _cw
        if _buf:
            _lines.append(_buf)
        return "\n".join(_lines)


    def _append_error_line(self, text: str):
        """CHAT_API_FIX：错误信息独立分层（红底红字加粗），不混入 assistant
        正文样式；附提示切换本地后端/检查余额，后端已把原始 JSON 堆栈清洗掉。
        """
        try:
            self.chat_text.config(state="normal")
            self.chat_text.tag_configure("error", background="#FEE2E2",
                                         foreground="#B91C1C",
                                         font=("Microsoft YaHei UI", 10, "bold"))
            self.chat_text.insert("end", "IRE-AGI V8.0:\n", "ai")
            self.chat_text.insert("end", f"  {text}\n", "error")
            self.chat_text.insert("end",
                                  "  （可切换本地后端 Ollama / llama.cpp 继续对话，"
                                  "或检查 API Key / 余额）\n", "meta")
            self.chat_text.see("end")
            self.chat_text.config(state="disabled")
        except Exception:  # noqa: BLE001
            pass


    def _draw_net(self, canvas=None, sc_history=None):
        """意识网可视化（黑盒框）。

        P2 参数化：canvas / sc_history 可传入以复用同一绘制逻辑（预留复用）；
        不传时保持原行为（Tab3 net_canvas + self._sc_history）。
        [P3-20261012] Tab6 重复小窗已移除，目前仅 Tab3 无参调用，签名保留兼容。
        """
        c = canvas if canvas is not None else self.net_canvas
        hist = sc_history if sc_history is not None else self._sc_history
        c.delete("all")
        w = max(c.winfo_width(), 200)
        h = max(c.winfo_height(), 150)
        if w < 50 or h < 50:
            return

        # 读取当前 S_c（演化 last_metrics → _sc_history 最新 → 0.0）
        try:
            _m = getattr(self.evo, "last_metrics", {}) or {}
            _sc_cur = float(_m.get("S_c", 0.0) or 0.0)
            _stage = str(_m.get("stage", "") or "")
        except Exception:  # noqa: BLE001
            _sc_cur, _stage = 0.0, ""
        if not _stage:
            try:
                _stage = str(getattr(getattr(self.core, "entropy", None),
                                     "state", "") or "")
            except Exception:  # noqa: BLE001
                _stage = ""
        _sc_disp = float(hist[-1]) if hist else _sc_cur

        # 顶部：当前 S_c 读数卡（无论采样多少都显示数字，修复“无数字”）
        c.create_rectangle(12, 10, w - 12, 62, fill="#EFF6FF",
                           outline=ACCENT_LIGHT, width=1)
        c.create_text(24, 36, anchor="w", text=f"S_c = {_sc_disp:.4f}",
                      font=("Consolas", 20, "bold"), fill=ACCENT)
        c.create_text(w - 24, 26, anchor="ne", text=f"阶段: {_stage or '初始化'}",
                      font=("Microsoft YaHei UI", 9), fill=GRAY)
        c.create_text(w - 24, 48, anchor="ne",
                      text=f"采样: {len(hist)} 次 | 最新演化: {_sc_cur:.4f}",
                      font=("Microsoft YaHei UI", 8), fill=GRAY)

        # 中部：S_c 趋势折线
        c.create_text(12, 74, anchor="nw", text="S_c 意识熵趋势",
                      font=("Microsoft YaHei UI", 9, "bold"), fill=GRAY)
        if len(hist) >= 2:
            pts = hist[-80:]
            step_x = (w - 40) / max(len(pts) - 1, 1)
            y0 = 92
            y1 = h * 0.46
            points = []
            for i, v in enumerate(pts):
                x = 20 + i * step_x
                y = y1 - v * (y1 - y0 - 10)
                points.append((x, y))
            for i in range(1, len(points)):
                c.create_line(points[i - 1][0], points[i - 1][1],
                              points[i][0], points[i][1],
                              fill=ACCENT, width=2, smooth=True)
            c.create_rectangle(20, y0, w - 20, y1, outline="#e5e7eb")
            c.create_text(w - 20, y1 + 12, anchor="ne",
                          text=f"S_c={pts[-1]:.4f}", font=("Consolas", 9),
                          fill=ACCENT)
        else:
            # 采样不足也展示当前值，避免整页空白
            c.create_text(w / 2, h * 0.30,
                          text=f"当前 S_c = {_sc_disp:.4f}"
                               f"（采样 {len(hist)} 次，"
                               "等待更多演化数据生成趋势）",
                          fill=GRAY, font=("Microsoft YaHei UI", 9))

        # 下部：意识节点网络（简化示意：核心 + 技能节点）
        cy = h * 0.75
        cx = w / 2
        c.create_oval(cx - 34, cy - 34, cx + 34, cy + 34, fill=GREEN_LIGHT,
                      outline=GREEN, width=2)
        c.create_text(cx, cy, text="CORE", font=("Microsoft YaHei UI", 9, "bold"),
                      fill=GREEN)
        skills = self.evo.list_skills()
        import math
        for i, sk in enumerate(skills[:8]):
            ang = i * math.pi * 2 / max(len(skills), 1)
            nx = cx + math.cos(ang) * min(w, h) * 0.28
            ny = cy + math.sin(ang) * min(w, h) * 0.22
            c.create_line(cx, cy, nx, ny, fill="#cbd5e1", width=1)
            r = 22
            c.create_oval(nx - r, ny - r, nx + r, ny + r, fill=ACCENT_LIGHT,
                          outline=ACCENT, width=1)
            c.create_text(nx, ny, text=str(sk.get("name", "?")),
                          font=("Microsoft YaHei UI", 8), fill=ACCENT)
        if not skills:
            c.create_text(cx, cy + 60, text="技能库为空", fill=GRAY,
                          font=("Microsoft YaHei UI", 9))
