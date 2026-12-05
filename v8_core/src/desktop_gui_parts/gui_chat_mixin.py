"""gui_chat_mixin: V8 自演化引擎自动补全的模块说明（self_code 生成，纯增量、可回滚）。"""
# desktop_gui_parts/gui_chat_mixin.py —— P2-1 拆分产物：MainGUI ChatTabMixin 职责方法（原样迁出，不改业务逻辑）
from __future__ import annotations

from desktop_gui_parts.common import *  # noqa: F401,F403
__all__ = ["ChatTabMixin"]


class ChatTabMixin:
    def _build_chat_tab(self, parent: ttk.Frame):
        # 阶段3b（2026-09-29）：多话题开启时才构建话题栏（当前话题 + 列表 + 新建/
        # 重命名）。开关关闭时一个控件都不添加，聊天页与改造前完全一致。
        self.topic_bar = None
        self.topic_combo = None
        self.topic_label = None
        self.topic_new_btn = None
        self.topic_rename_btn = None
        self._topic_combo_map = {}
        self._current_topic_sid = ""
        # [P3-REVIEW-20261012] B2 E_b 刷新节流：模块级 import，快照节流 5s 或事件计数变化
        self._last_eb_snap_ts = 0.0
        self._last_eb_n_calls = -1
        if self._multi_topic_active():
            self._build_topic_bar(parent)

        # 聊天记录显示区（v7 浅色背景 + 右键菜单）
        # [P6-HUD-20261107] RSI black-box live HUD inside main chat screen (not a separate tab)
        try:
            self._build_rsi_hud(parent)
        except Exception:
            pass
        self.chat_text = tk.Text(parent, wrap="word", font=("Microsoft YaHei UI", 10),
                                 bg="#f8f9fa", fg=FG, height=20, relief="flat",
                                 padx=12, pady=12, state="disabled")
        chat_scroll = ttk.Scrollbar(parent, command=self.chat_text.yview)
        self.chat_text.configure(yscrollcommand=chat_scroll.set)
        chat_scroll.pack(side="right", fill="y")
        self.chat_text.pack(fill="both", expand=True)

        # 右键菜单：聊天记录区
        self._chat_menu = tk.Menu(self.chat_text, tearoff=0)
        self._chat_menu.add_command(label="复制选中", command=lambda: self._copy_sel(self.chat_text))
        self._chat_menu.add_command(label="全选", command=lambda: self.chat_text.tag_add("sel", "1.0", "end"))
        self._chat_menu.add_separator()
        self._chat_menu.add_command(label="导出对话", command=self._export_chat)
        self.chat_text.bind("<Button-3>", self._show_chat_menu)
        self.chat_text.bind("<Control-a>", lambda e: (self.chat_text.tag_add("sel", "1.0", "end"), "break"))
        self.chat_text.bind("<Control-A>", lambda e: (self.chat_text.tag_add("sel", "1.0", "end"), "break"))

        # 工具结果提示
        self.tool_result_label = ttk.Label(parent, text="", font=("Consolas", 9), foreground=ACCENT)

        # 底部紧凑栏（v7：状态栏 + 输入行 + ▶📎🎤）
        bottom_area = ttk.Frame(parent, style="Right.TFrame")
        bottom_area.pack(fill="x", side="bottom")

        # Row 1: 状态栏
        self.status_bar = ttk.Frame(bottom_area, style="Right.TFrame")
        self.status_bar.pack(fill="x")
        self.sc_status_label = ttk.Label(self.status_bar, text="S_c: -- | VRAM: --GB",
                                         font=("Segoe UI", 8))
        self.sc_status_label.pack(side="left", padx=5)
        self.params_label = ttk.Label(self.status_bar, text="T:0.7 | P:0.9 | Max:2048",
                                      font=("Segoe UI", 8))
        self.params_label.pack(side="right", padx=5)

        # Row 2: 输入行 [输入框][▶][📎][🎤]
        input_line = ttk.Frame(bottom_area, style="Right.TFrame")
        input_line.pack(fill="x", pady=2)
        self.chat_input = tk.Text(input_line, height=4, font=("Microsoft YaHei UI", 10),
                                  wrap="word", borderwidth=1, relief="solid")
        self.chat_input.pack(side="left", fill="both", expand=True)
        self.chat_input.bind("<Shift-Return>", lambda e: None)
        self.chat_input.bind("<Return>", self._on_input_return)
        self.chat_input.bind("<Control-a>", lambda e: (self.chat_input.tag_add("sel", "1.0", "end"), "break"))
        # CORE_OVERHAUL_20261013：输入框实时字符统计（输入中 N 字符）
        self.chat_input.bind("<KeyRelease>", self._on_input_chars)

        self._input_menu = tk.Menu(self.chat_input, tearoff=0)
        self._input_menu.add_command(label="粘贴", command=lambda: self._paste_to(self.chat_input))
        self._input_menu.add_command(label="全选", command=lambda: self.chat_input.tag_add("sel", "1.0", "end"))
        self.chat_input.bind("<Button-3>", lambda e: self._input_menu.post(e.x_root, e.y_root))
        self.chat_input.bind("<Control-v>", lambda e: (self._paste_to(self.chat_input), "break"))
        self.chat_input.bind("<Control-V>", lambda e: (self._paste_to(self.chat_input), "break"))

        # 右侧垂直按钮 [▶][📎][🎤]（▶发送 / 📎图片识别 / 🎤语音输入）
        btn_vframe = ttk.Frame(input_line, style="Right.TFrame")
        btn_vframe.pack(side="right", fill="y", padx=(2, 0))
        # 单键双态：空闲"发送"→ _on_send；任务运行中"停止"（红底）→ _on_cancel
        self.send_btn = ttk.Button(btn_vframe, text="发送", width=5,
                                   style="Accent.TButton",
                                   command=self._on_send_or_cancel)
        self.send_btn.pack(side="top", pady=0)
        self.upload_btn = ttk.Button(btn_vframe, text="📎", width=3, command=self._on_upload_image)
        self.upload_btn.pack(side="top", pady=0)
        self._mic_btn = ttk.Button(btn_vframe, text="🎤", width=3, command=self._toggle_voice_input)
        self._mic_btn.pack(side="top", pady=0)
        self._recording = False
        # 语音输入（faster-whisper 本地转写）运行状态
        self._voice_p = None
        self._voice_stream = None
        self._voice_thread = None
        self._voice_frames = []
        self._voice_err = None
        self._voice_model = None
        self._voice_busy = False
        # CONNECT_TIMEOUT_FIX-20261019：等待期占位进度刷新心跳句柄。
        # 思考型主模型单次生成 150-200s+，静止占位易被误判为"一直连接/连接不上"。
        self._busy_ph_job = None


    def _multi_topic_active(self) -> bool:
        """话题入口是否启用（运行期读开关；元数据模块不可用则视为关闭）。"""
        if _topic_store is None:
            return False
        try:
            return bool(_topic_store.multi_topic_enabled())
        except Exception:  # noqa: BLE001
            return False


    def _topic_session_arg(self):
        """本轮对话透传给 core.chat 的 session_id（开关关闭 → None）。

        返回 None 时调用方必须使用 ``self.core.chat(msg)`` 单参形态，保证
        MULTI_TOPIC_ENABLED=False 时与改造前逐位一致。
        """
        if not self._multi_topic_active():
            return None
        _sid = str(getattr(self, "_current_topic_sid", "") or "").strip()
        return _sid or None


    def _build_topic_bar(self, parent: ttk.Frame):
        """构建话题栏：当前话题 + 话题切换下拉 + 新建/重命名/删除。"""
        self.topic_bar = ttk.LabelFrame(parent, text=" 对话话题 ", padding=(6, 2))
        self.topic_bar.pack(fill="x", side="top", pady=(0, 4))
        row = ttk.Frame(self.topic_bar)
        row.pack(fill="x")
        ttk.Label(row, text="当前话题：").pack(side="left")
        self.topic_label = ttk.Label(row, text="--",
                                     font=("Microsoft YaHei UI", 9, "bold"))
        self.topic_label.pack(side="left")
        self.topic_new_btn = ttk.Button(row, text="＋ 新建话题", width=11,
                                        command=self._on_topic_new)
        self.topic_new_btn.pack(side="right", padx=(4, 0))
        self.topic_rename_btn = ttk.Button(row, text="重命名", width=7,
                                           command=self._on_topic_rename)
        self.topic_rename_btn.pack(side="right", padx=(4, 0))
        self.topic_delete_btn = ttk.Button(row, text="删除话题", width=9,
                                           command=self._on_topic_delete)
        self.topic_delete_btn.pack(side="right", padx=(4, 0))
        row2 = ttk.Frame(self.topic_bar)
        row2.pack(fill="x", pady=(2, 0))
        ttk.Label(row2, text="切换：").pack(side="left")
        self.topic_combo = ttk.Combobox(row2, state="readonly", width=40)
        self.topic_combo.pack(side="left", fill="x", expand=True, padx=(2, 0))
        self.topic_combo.bind("<<ComboboxSelected>>", self._on_topic_selected)


    def _init_topics_on_startup(self):
        """启动引导：同步索引 → 恢复有内容的上次话题 → 切核心桶 → 重绘该话题历史。

        P0-1 修复：重启后若上次话题为空（无任何对话记录），自动回退到最近使用且
        有历史内容的话题（优先默认话题 global），避免 history_len 归零造成的掉线感。
        """
        try:
            _cur = _topic_store.get_current()
            _def = _topic_store.default_sid()
            # ---- P0-1: 会话恢复增强 ----
            try:
                if _topic_store.topic_message_count(_cur) <= 0 and _cur != _def:
                    _best = None
                    # list_topics 默认话题置顶 + 其余按最近使用倒序
                    for _t in _topic_store.list_topics():
                        _sid = str(_t.get("id") or "")
                        if not _sid or _sid == _cur:
                            continue
                        if _sid == _def:
                            _best = _sid
                            break
                        if _topic_store.topic_message_count(_sid) > 0:
                            _best = _sid
                            break
                    if _best:
                        _cur = _best
                        _topic_store.set_current(_cur)
                        self._log_diag("topic restore: current empty, fallback to " + str(_best))
            except Exception as _exc2:  # noqa: BLE001
                self._log_diag("topic restore scan error: " + repr(_exc2))
            # ---- end P0-1 ----
            _t = _topic_store.ensure_topic(_cur, "默认话题" if _cur == _def else None)
            self._current_topic_sid = str(_t.get("id") or _cur)
            self._switch_core_session(self._current_topic_sid)
        except Exception as _exc:  # noqa: BLE001
            self._log_diag("topic init error: " + repr(_exc))
            self._current_topic_sid = ""
        self._refresh_topic_bar()
        # 与 legacy 起始渲染一致：延迟一帧，避免阻塞窗口首屏
        try:
            self.root.after(100, self._render_history)
        except Exception:  # noqa: BLE001
            self._render_history()


    def _switch_core_session(self, sid: str) -> bool:
        """切换认知核心当前话题（仅多话题开启时；失败不抛异常）。"""
        try:
            if not self._multi_topic_active() or not sid:
                return False
            if str(self.core.get_current_session() or "") == str(sid):
                return True
            return bool(self.core.switch_session(sid))
        except Exception as _exc:  # noqa: BLE001
            self._log_diag("switch_session error: " + repr(_exc))
            return False


    def _refresh_topic_bar(self):
        """按索引刷新下拉列表与当前话题显示（话题栏未构建 → 空操作）。"""
        if getattr(self, "topic_combo", None) is None:
            return
        _items = []
        try:
            _items = _topic_store.list_topics()
        except Exception as _exc:  # noqa: BLE001
            self._log_diag("topic list error: " + repr(_exc))
        _cur = str(getattr(self, "_current_topic_sid", "") or "")
        _values, _map = [], {}
        for _t in _items:
            try:
                _n = _topic_store.topic_message_count(_t.get("id"))
            except Exception:  # noqa: BLE001
                _n = 0
            _title = f"{_t.get('title') or _t.get('id')}（{_n} 条）"
            if _title in _map:  # 同名话题：加 id 后缀保证可区分
                _title = f"{_title} [{_t.get('id')}]"
            _values.append(_title)
            _map[_title] = _t.get("id")
        self._topic_combo_map = _map
        try:
            self.topic_combo["values"] = _values
        except Exception:  # noqa: BLE001
            pass
        _cur_title = ""
        for _title, _sid in _map.items():
            if _sid == _cur:
                _cur_title = _title
                break
        if _cur_title:
            try:
                self.topic_combo.set(_cur_title)
            except Exception:  # noqa: BLE001
                pass
        if self.topic_label is not None:
            try:
                self.topic_label.config(text=_cur_title or (_cur or "--"))
            except Exception:  # noqa: BLE001
                pass


    def _on_topic_selected(self, _evt=None):
        """下拉选择话题 → 切换（对话进行中拒绝切换，避免回复落错话题）。"""
        try:
            _title = self.topic_combo.get()
        except Exception:  # noqa: BLE001
            return
        _sid = (getattr(self, "_topic_combo_map", {}) or {}).get(_title)
        if not _sid or _sid == getattr(self, "_current_topic_sid", ""):
            return
        self._switch_topic(_sid, reason="switch")


    def _on_topic_new(self):
        """新建话题：询问标题（可取消）→ 登记索引 → 切换到新话题。"""
        if not self._multi_topic_active():
            return
        try:
            _n = len(_topic_store.list_topics()) + 1
        except Exception:  # noqa: BLE001
            _n = 1
        _title = ""
        try:
            _title = simpledialog.askstring("新建话题",
                                            f"请输入话题标题（默认：话题 {_n}）：",
                                            initialvalue=f"话题 {_n}",
                                            parent=self.root) or ""
        except Exception:  # noqa: BLE001
            _title = ""
        _t = None
        try:
            _t = _topic_store.create_topic(_title or f"话题 {_n}")
        except Exception as _exc:  # noqa: BLE001
            self._log_diag("create_topic error: " + repr(_exc))
        if not _t:
            self._append_chat("ai", "（话题数量已达上限，未能新建；"
                                    "可在 config.py 调整 MULTI_TOPIC_MAX_TOPICS）")
            return
        self._switch_topic(_t.get("id"), reason="new", title=_t.get("title"))


    def _on_topic_rename(self):
        """重命名当前话题。"""
        if not self._multi_topic_active():
            return
        _sid = str(getattr(self, "_current_topic_sid", "") or "")
        if not _sid:
            return
        _old = ""
        try:
            for _t in _topic_store.list_topics():
                if _t.get("id") == _sid:
                    _old = str(_t.get("title") or "")
                    break
        except Exception:  # noqa: BLE001
            _old = ""
        try:
            _title = simpledialog.askstring("重命名话题", "请输入新的话题标题：",
                                            initialvalue=_old, parent=self.root) or ""
        except Exception:  # noqa: BLE001
            _title = ""
        if not _title.strip():
            return
        try:
            _topic_store.rename_topic(_sid, _title)
        except Exception as _exc:  # noqa: BLE001
            self._log_diag("rename_topic error: " + repr(_exc))
        self._refresh_topic_bar()


    def _on_topic_delete(self):
        """阶段3c（2026-09-29）：删除当前话题。

        流程：二次确认（列出话题标题 / 对话条数 / 归档去向）→ 删元数据与归档历史
        （``topic_store.delete_topic``）→ 清核心内存桶（``core.forget_session``，
        防落盘复活）→ 若删的是当前话题则切到下一个话题并重绘。

        安全口径：①默认话题不可删（``deletable`` 拦截并提示）；②必须确认才删；
        ③对话进行中拒绝删除；④历史文件只**归档**到 ``_deleted/`` 子目录，
        不做物理删除，删除结果一律在对话流里回显。
        """
        if not self._multi_topic_active():
            return
        if getattr(self, "_busy", False):
            self._append_chat("ai", "（对话进行中，暂不能删除话题；请等本轮结束）")
            return
        _sid = str(getattr(self, "_current_topic_sid", "") or "")
        if not _sid:
            return
        try:
            _chk = _topic_store.deletable(_sid)
        except Exception as _exc:  # noqa: BLE001
            self._log_diag("topic deletable error: " + repr(_exc))
            return
        if not _chk.get("ok"):
            try:
                messagebox.showinfo("删除话题",
                                    f"当前话题不可删除：{_chk.get('reason') or '未知原因'}",
                                    parent=self.root)
            except Exception:  # noqa: BLE001
                pass
            return
        _title = str(_chk.get("title") or _sid)
        try:
            _n = int(_topic_store.topic_message_count(_sid))
        except Exception:  # noqa: BLE001
            _n = 0
        try:
            _arch = str(_topic_store.deleted_dir())
        except Exception:  # noqa: BLE001
            _arch = "话题历史目录下的 _deleted 子目录"
        try:
            _ok = bool(messagebox.askyesno(
                "删除话题",
                f"确认删除话题「{_title}」？\n\n"
                f"· 该话题的 {_n} 条对话记录将从话题栏与对话界面移除；\n"
                f"· 历史文件会被归档到：\n{_arch}\n（归档而非物理删除，可在磁盘人工找回）\n"
                "· 删除后无法在界面恢复，且不影响其它话题。",
                parent=self.root, default="no"))
        except Exception:  # noqa: BLE001
            _ok = False
        if not _ok:
            self._append_chat("ai", f"（已取消删除话题「{_title}」）")
            return
        _res = {}
        try:
            _res = _topic_store.delete_topic(_sid)
        except Exception as _exc:  # noqa: BLE001
            self._log_diag("delete_topic error: " + repr(_exc))
        if not _res.get("ok"):
            self._append_chat("ai",
                              f"（删除话题失败：{_res.get('reason') or '未知原因'}）")
            self._refresh_topic_bar()
            return
        # 同步清理核心内存桶：否则该话题桶仍会在切话题/超限释放时被写回磁盘
        try:
            self.core.forget_session(_sid)
        except Exception as _exc:  # noqa: BLE001
            self._log_diag("forget_session error: " + repr(_exc))
        _next = str(_res.get("next_id") or "")
        _notice = (f"（话题「{_title}」已删除，{_res.get('message_count', _n)} 条"
                   "记录已归档）")
        if _next and _next != _sid:
            self._switch_topic(_next, reason="delete",
                               notice=_notice + f"，已切换到「{_next}」）")
        else:
            self._refresh_topic_bar()
            self._render_history()
            self._append_chat("ai", _notice)


    def _switch_topic(self, sid: str, *, reason: str = "switch", title=None,
                      notice: str = ""):
        """切换话题：核心切桶 → 元数据落盘 → 重绘历史 → 刷新话题栏。"""
        if getattr(self, "_busy", False):
            self._append_chat("ai", "（对话进行中，暂不能切换话题；请等本轮结束）")
            self._refresh_topic_bar()
            return
        _sid = str(sid or "").strip()
        if not _sid:
            return
        if getattr(self, "_current_topic_sid", "") == _sid:
            self._refresh_topic_bar()
            return
        if not self._switch_core_session(_sid):
            self._append_chat("ai", "（切换话题失败：多话题能力不可用，已保留原话题）")
            self._refresh_topic_bar()
            return
        self._current_topic_sid = _sid
        try:
            _topic_store.ensure_topic(_sid, title)
            _topic_store.set_current(_sid)
        except Exception as _exc:  # noqa: BLE001
            self._log_diag("topic persist error: " + repr(_exc))
        self._refresh_topic_bar()
        self._render_history()
        # notice 为空 → 沿用默认提示；删除话题等场景由调用方传入定制文案
        self._append_chat("ai", notice or (f"（已切换到话题「{title or _sid}」，"
                                          "该话题的对话独立存储）"))


    def _touch_current_topic(self):
        """刷新当前话题最近使用时间（工作线程调用；异常忽略，不影响对话）。"""
        try:
            if not self._multi_topic_active():
                return
            _sid = str(getattr(self, "_current_topic_sid", "") or "")
            if _sid:
                _topic_store.touch_topic(_sid)
        except Exception:  # noqa: BLE001
            pass


    # ------------------------------------------------------------------
    # [改进-1 2026-10-24] 聊天日志时间戳 + 分级着色（纯展示层，不删内容）
    # 级别：info(信息)/ok(成功)/err(错误)/sys(系统)；错误红色高亮。
    # 所有聊天渲染入口共用 _msg_meta 生成 "[HH:MM:SS] [级别] " 前缀与着色 tag。
    _CHAT_LEVEL_COLORS = {
        "info": "#1E88E5",   # 蓝：信息
        "ok":   "#2E7D32",   # 绿：成功
        "err":  "#C62828",   # 红：错误（高亮）
        "sys":  "#6A1B9A",   # 紫：系统
    }
    _CHAT_LEVEL_LABELS = {"info": "信息", "ok": "成功", "err": "错误", "sys": "系统"}

    def _msg_meta(self, level: str = "info"):
        """返回 (前缀文本, 着色tag)；level 非法时回退 info。"""
        import time as _time
        lv = level if level in self._CHAT_LEVEL_COLORS else "info"
        ts = _time.strftime("%H:%M:%S")
        return f"[{ts}] [{self._CHAT_LEVEL_LABELS[lv]}] ", f"lv_{lv}"

    def _setup_chat_level_tags(self):
        """注册分级着色 tag（幂等，重复调用安全）。"""
        for lv, color in self._CHAT_LEVEL_COLORS.items():
            self.chat_text.tag_configure(f"lv_{lv}", foreground=color,
                                         font=("Microsoft YaHei UI", 8))


    def _render_history(self):
        """将 core.history 完整重绘到聊天区（历史 + 本轮）。"""
        self.chat_text.config(state="normal")
        self.chat_text.delete("1.0", "end")
        self._setup_chat_level_tags()
        self.chat_text.tag_configure("user", foreground=ACCENT,
                                     font=("Microsoft YaHei UI", 10, "bold"))
        self.chat_text.tag_configure("ai", foreground=FG,
                                     font=("Microsoft YaHei UI", 10))
        self.chat_text.tag_configure("toolname", foreground=GRAY,
                                     font=("Microsoft YaHei UI", 9))
        self.chat_text.tag_configure("meta", foreground="#707070",
                                     font=("Microsoft YaHei UI", 8))
        for m in self.core.history:
            tag = "user" if m.get("role") == "user" else "ai"
            # [改进-1 2026-10-24] 时间戳 + 分级着色（错误红色高亮，其余按角色分级）
            _lvl = m.get("level") or ("sys" if tag == "user" else "info")
            if _lvl in ("err", "error"):
                _lvl = "err"
            elif _lvl == "ok":
                _lvl = "ok"
            else:
                _lvl = "info"
            _pfx, _lv_tag = self._msg_meta(_lvl)
            self.chat_text.insert("end", _pfx, _lv_tag)
            self.chat_text.insert("end", f"{'你' if tag == 'user' else 'IRE-AGI V8.0'}:\n", tag)
            for tn in (m.get("tool_names") or []):
                self.chat_text.insert("end", f"  {tn}\n", "toolname")
            # [P4_FIX-20261012] 修复3：思维链在正文之前渲染（先思维链后结果）。
            # [THINK_COUNT_FIX-20261017] 取消 thinking 文本展示：仅显示单行
            # 数字字符计数（每轮独立，不跨任务累加）；thinking 全文仍完整
            # 保留在 history 中供存储/导出/内部使用，展示层不再渲染。
            if tag == "ai" and m.get("thinking"):
                _think_txt = str(m.get("thinking", "") or "").strip()
                if _think_txt:
                    self.chat_text.insert(
                        "end", f"  ◆ 思维链 {len(_think_txt)} 字符\n", "meta")
            self.chat_text.insert("end", self._wrap_text(str(m.get("content", ""))) + "\n")
            _meta_line = m.get("meta_line")
            if _meta_line:
                self.chat_text.insert("end", f"  {_meta_line}\n", "meta")
            self.chat_text.insert("end", "\n")
        self.chat_text.see("end")
        self.chat_text.config(state="disabled")


    def _insert_history_msg(self, m: dict):
        """CHAT_FLOW_OPT：按 _render_history 同款样式插入单条历史消息。"""
        self._setup_chat_level_tags()
        tag = "user" if m.get("role") == "user" else "ai"
        # [改进-1 2026-10-24] 时间戳 + 分级着色（与 _render_history 同口径）
        _lvl = m.get("level") or ("sys" if tag == "user" else "info")
        if _lvl in ("err", "error"):
            _lvl = "err"
        elif _lvl == "ok":
            _lvl = "ok"
        else:
            _lvl = "info"
        _pfx, _lv_tag = self._msg_meta(_lvl)
        self.chat_text.insert("end", _pfx, _lv_tag)
        self.chat_text.insert("end", f"{'你' if tag == 'user' else 'IRE-AGI V8.0'}:\n", tag)
        for tn in (m.get("tool_names") or []):
            self.chat_text.insert("end", f"  {tn}\n", "toolname")
        # [P4_FIX-20261012] 修复3：思维链在正文之前渲染（先思维链后结果）。
        # [THINK_COUNT_FIX-20261017] 取消 thinking 文本展示：仅显示数字计数。
        if tag == "ai" and m.get("thinking"):
            _think_txt = str(m.get("thinking", "") or "").strip()
            if _think_txt:
                self.chat_text.insert(
                    "end", f"  ◆ 思维链 {len(_think_txt)} 字符\n", "meta")
        self.chat_text.insert("end", self._wrap_text(str(m.get("content", ""))) + "\n")
        _meta_line = m.get("meta_line")
        if _meta_line:
            self.chat_text.insert("end", f"  {_meta_line}\n", "meta")
        self.chat_text.insert("end", "\n")


    def _render_history_streaming(self, cps: int = 260):
        """CHAT_FLOW_OPT：打字机流式渲染聊天区（问题2 修复）。

        旧消息一次性绘制（含各自 thinking 仅数字计数），最新一条 assistant
        消息的思维链以「◆ 思维链 N 字符」单行渲染（THINK_COUNT_FIX-20261017，
        不再逐字追加全文），完成后自动接正文，最后追加 meta 行。纯 GUI 端
        实现，不改 /api/chat 返回结构，接口保持兼容；cps≈字符/秒
        （P1-2 起按 cps 计算批次字符数，间隔=batch*1000/cps ms）。
        """
        self._cancel_typewriter()
        # CHAIN_RESET_FIX_20261013：渲染入口幂等清理占位 tag（无论经 _finish_chat
        # 还是直接调用），确保"输入中 N字符"占位不会残留在聊天区或吞掉答案。
        try:
            self.chat_text.tag_delete("busy_ph")
        except Exception:  # noqa: BLE001
            pass
        try:
            self.chat_text.config(state="normal")
            self.chat_text.delete("1.0", "end")
        except Exception:  # noqa: BLE001
            return
        self._ttype = {"pending": [], "pos": 0, "cursor": 0,
                       "job": None, "running": False,
                       "chars": 0}  # CHAT_API_FIX：本轮打字机已渲染字符计数
        hist = list(getattr(self.core, "history", []) or [])
        if not hist:
            self.chat_text.config(state="disabled")
            return
        # 旧消息（不含最后一条）一次性渲染，避免整屏闪烁
        for m in hist[:-1]:
            self._insert_history_msg(m)
        last = hist[-1]
        tag = "user" if last.get("role") == "user" else "ai"
        if tag == "user":
            self._insert_history_msg(last)
            self.chat_text.see("end")
            self.chat_text.config(state="disabled")
            return
        # 最新 assistant：标题与工具行即时插入，思维链计数行/正文追加
        #（THINK_COUNT_FIX-20261017：thinking 全文不再逐字渲染，仅计数行）
        # [改进-1 2026-10-24] 流式最新消息头加时间戳（默认"信息"级）
        _pfx, _lv_tag = self._msg_meta("info")
        self.chat_text.insert("end", _pfx, _lv_tag)
        self.chat_text.insert("end", "IRE-AGI V8.0:\n", "ai")
        for tn in (last.get("tool_names") or []):
            self.chat_text.insert("end", f"  {tn}\n", "toolname")
        thinking = str(last.get("thinking", "") or "").strip()
        content = str(last.get("content", "") or "")
        meta_line = str(last.get("meta_line", "") or "")
        pending: list[tuple[str, str]] = []   # (tag, text)
        # [THINK_COUNT_FIX-20261017] 取消 thinking 逐字流式展示：不再把
        # thinking 全文放入 pending 逐字符渲染，改为仅渲染一行数字字符计数
        #（随打字机节奏一次性出现，非逐字滚动）；thinking 数据仍完整保留
        # 在 history 中（生成与存储不变），只改 GUI 展示层。
        if thinking:
            pending.append(("meta", f"  ◆ 思维链 {len(thinking)} 字符\n"))
        pending.append(("ai", self._wrap_text(content) + "\n"))
        if meta_line:
            pending.append(("meta", f"  {meta_line}\n"))
        pending.append(("ai", "\n"))
        self._ttype["pending"] = pending
        self._ttype["pos"] = 0
        self._ttype["cursor"] = 0
        _interval_ms = max(4, int(2000.0 / max(cps, 1)))
        # P1-2 批次刷新（2026-10-14）：打字机逐字刷新卡顿优化。
        # 旧实现每 tick 仅 2 字符 + 4ms 间隔，一条长回复要调度数千次 after +
        # insert + see("end")，Tk 大文本下滚动开销导致 GUI 明显卡顿。
        # 改为按 cps 计算批次字符数与间隔：保持总体渲染速率≈cps（打字机
        # 视觉仍在），但调度/insert/see 次数下降一个数量级。
        _batch = max(8, min(64, int(max(cps, 1) / 8)))
        _interval_ms = max(12, int(_batch * 1000.0 / max(cps, 1)))
        self._ttype["batch"] = _batch
        self._ttype["interval"] = _interval_ms
        self._ttype["job"] = self.root.after(_interval_ms, self._typewriter_tick)
        self._ttype["running"] = True


    def _typewriter_tick(self):
        """CHAT_FLOW_OPT：打字机调度器（主线程 after 逐 tick 追加 2 字符）。"""
        st = getattr(self, "_ttype", None)
        if not st or not st.get("running"):
            return
        # CHAT_API_FIX：打字机间隔随 cps 参数生效（逐字符效果真实可见）
        _iv = max(2, int(st.get("interval") or 4))
        st["job"] = None
        pending = st["pending"]
        pos = st.get("pos", 0)
        if pos >= len(pending):
            try:
                self.chat_text.see("end")
                self.chat_text.config(state="disabled")
            except Exception:  # noqa: BLE001
                pass
            # CHAIN_RESET_FIX_20261013：打字机渲染完成 → 记录 diag，便于运行时核验
            # 答案已真实写入聊天文本区（而非工具/日志区）。
            try:
                _dbg = getattr(self, "_log_diag", None)
                if _dbg is not None:
                    _dbg(f"render_streaming done chars={st.get('chars', 0)}")
            except Exception:  # noqa: BLE001
                pass
            st["running"] = False
            return
        tag, text = pending[pos]
        cur = st.get("cursor", 0)
        _rem = text[cur:]
        if not _rem:
            pos += 1
            st["pos"] = pos
            st["cursor"] = 0
            st["job"] = self.root.after(_iv, self._typewriter_tick)
            return
        _take = _rem[:st.get("batch", 32)]  # P1-2 批次刷新：每 tick 追加一批字符而非 2 字符
        if "\n" in _take:
            _take = _rem.split("\n", 1)[0] + "\n"
        try:
            self.chat_text.config(state="normal")
            self.chat_text.insert("end", _take, tag)
            self.chat_text.see("end")
            self.chat_text.config(state="disabled")
        except Exception:  # noqa: BLE001
            pass
        cur += len(_take)
        # CHAT_API_FIX：实时字符计数（thinking+正文真实渲染文本，禁止估算）
        st["chars"] = st.get("chars", 0) + len(_take)
        if getattr(self, "_entropy_chars", None) is not None:
            self._entropy_chars["current"] = st["chars"]
            self._update_entropy_char_label()
        # CHAIN_RESET_FIX_20261013：按 pending 元素消费推进——仅当当前元素
        # 全部消费完（cur >= len(text)）才 pos+1；修复"遇到换行即 pos+1 导致
        # 多行正文第二行起被丢弃"的缺陷2 根因。
        if cur >= len(text):
            pos += 1
            st["pos"] = pos
            st["cursor"] = 0
        else:
            st["cursor"] = cur
        st["job"] = self.root.after(_iv, self._typewriter_tick)


    def _cancel_typewriter(self):
        """CHAT_FLOW_OPT：取消进行中的打字机任务（防新消息/重绘竞态）。"""
        st = getattr(self, "_ttype", None)
        if st and st.get("job"):
            try:
                self.root.after_cancel(st["job"])
            except Exception:  # noqa: BLE001
                pass
        self._ttype = {"pending": [], "pos": 0, "cursor": 0,
                       "job": None, "running": False}


    def _load_history_to_chat(self):
        """从持久化历史会话文件（data/chat_history.jsonl）加载最近 N 条插入聊天区。

        对照 v7 L9782 附近 _load_history_to_chat（从 self.memory["history"] 取最近 20 条）。
        """
        fp = config.CHAT_HISTORY_FILE
        if not fp.exists():
            self._append_log(self.evo_log, "[历史] 未找到历史会话文件 data/chat_history.jsonl\n")
            return
        rows: list[dict] = []
        try:
            with fp.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(msg, dict) and msg.get("role") in ("user", "assistant"):
                        rows.append(msg)
        except OSError as exc:
            self._append_log(self.evo_log, f"[历史] 读取失败: {exc}\n")
            return
        if not rows:
            self._append_log(self.evo_log, "[历史] 历史会话文件为空\n")
            return
        recent = rows[-20:]
        self.chat_text.config(state="normal")
        self.chat_text.tag_configure("user", foreground=ACCENT,
                                     font=("Microsoft YaHei UI", 10, "bold"))
        self.chat_text.tag_configure("ai", foreground=FG,
                                     font=("Microsoft YaHei UI", 10))
        self.chat_text.tag_configure("toolname", foreground=GRAY,
                                     font=("Microsoft YaHei UI", 9))
        self.chat_text.tag_configure("meta", foreground="#707070",
                                     font=("Microsoft YaHei UI", 8))
        self.chat_text.insert(
            "end", f"===== 历史会话加载（共 {len(rows)} 条，展示最近 {len(recent)} 条）=====\n")
        for m in recent:
            tag = "user" if m.get("role") == "user" else "ai"
            self.chat_text.insert("end", f"{'你' if tag == 'user' else 'IRE-AGI V8.0'}:\n", tag)
            for tn in (m.get("tool_names") or []):
                self.chat_text.insert("end", f"  {tn}\n", "toolname")
            # [P4_FIX-20261012] 修复2：历史加载也渲染 thinking（先思维链后结果）。
            # [THINK_COUNT_FIX-20261017] 取消 thinking 文本展示：仅显示数字计数。
            if tag == "ai" and m.get("thinking"):
                _think_txt = str(m.get("thinking", "") or "").strip()
                if _think_txt:
                    self.chat_text.insert(
                        "end", f"  ◆ 思维链 {len(_think_txt)} 字符\n", "meta")
            self.chat_text.insert("end", self._wrap_text(str(m.get("content", ""))) + "\n")
            _meta_line = m.get("meta_line")
            if _meta_line:
                self.chat_text.insert("end", f"  {_meta_line}\n", "meta")
            self.chat_text.insert("end", "\n")
        self.chat_text.see("end")
        self.chat_text.config(state="disabled")
        self._append_log(self.evo_log, f"[历史] 已加载 {len(recent)} 条历史会话到聊天区\n")


    def _clear_memory(self):
        if messagebox.askyesno("清空记忆", "确定清空当前会话记忆吗？此操作不可撤销。"):
            self.core.reset_conversation()
            self.chat_text.config(state="normal")
            self.chat_text.delete("1.0", "end")
            self.chat_text.config(state="disabled")
            self._append_log(self.evo_log, "[记忆] 已清空当前会话记忆\n")


    def _on_input_return(self, event=None):
        self._on_send()
        return "break"


    def _copy_sel(self, widget):
        try:
            widget.event_generate("<<Copy>>")
        except Exception:
            pass


    def _show_chat_menu(self, event):
        try:
            self._chat_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._chat_menu.grab_release()


    def _export_chat(self):
        try:
            path = filedialog.asksaveasfilename(
                defaultextension=".txt", filetypes=[("Text", "*.txt")],
                initialfile="ire_agi_chat_export.txt")
            if not path:
                return
            _full = self.chat_text.get("1.0", "end")
            # CHAIN_ROLL_FIX：落盘前剔除执行期占位行（"思维链 N 字符"）与
            # 占位标记行（IRE-AGI V8.0:），避免界面临时态污染导出文件。
            _rng = self.chat_text.tag_ranges("busy_ph")
            if _rng:
                _s = str(_rng[0])
                _ph_line = self.chat_text.get(_s, _s + " lineend")
                if _ph_line:
                    _full = _full.replace(_ph_line + "\n", "", 1)
            try:
                import re as _re_export
                _full = _re_export.sub(r"^IRE-AGI V8\.0:\n", "", _full, flags=_re_export.M)
            except Exception:  # noqa: BLE001
                pass
            with open(path, "w", encoding="utf-8") as f:
                f.write(_full)
            messagebox.showinfo("导出", f"对话已导出到 {path}")
        except Exception as exc:
            messagebox.showerror("导出失败", str(exc))


    def _paste_to(self, widget):
        """粘贴增强：剪贴板含图片（位图）或图片文件时，直接走发图看图链路；否则保持文本粘贴。

        修复：此前仅 clipboard_get() 取文本，复制图片/文件时得到的是路径“地址码”。
        """
        try:
            from PIL import ImageGrab
            from PIL import Image as _PILImage
            clip = ImageGrab.grabclipboard()
        except Exception:
            clip = None
        try:
            if isinstance(clip, _PILImage.Image):
                import time as _time
                import tempfile
                d = os.path.join(tempfile.gettempdir(), "ire_agi_paste")
                os.makedirs(d, exist_ok=True)
                p = os.path.join(d, f"paste_{int(_time.time() * 1000)}.png")
                clip.save(p, "PNG")
                self._on_upload_image(path=p)
                return
            if isinstance(clip, list) and clip:
                exts = (".png", ".jpg", ".jpeg", ".gif", ".bmp",
                        ".webp", ".tif", ".tiff") + _DOC_UPLOAD_EXTS
                imgf = next(
                    (str(s) for s in clip
                     if str(s).lower().endswith(exts) and os.path.isfile(str(s))),
                    None)
                if imgf:
                    self._on_upload_image(path=imgf)
                    return
        except Exception:
            pass
        # 兜底：剪贴板文本本身就是图片文件路径（个别软件只提供文本格式）
        try:
            txt = widget.clipboard_get()
        except Exception:
            return
        exts = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff") + _DOC_UPLOAD_EXTS
        stripped = (txt or "").strip()
        if stripped.lower().endswith(exts) and os.path.isfile(stripped):
            self._on_upload_image(path=stripped)
            return
        try:
            widget.insert("insert", txt)
        except Exception:
            pass


    def _append_chat(self, role: str, text: str, level: str = "info"):
        self.chat_text.config(state="normal")
        tag = "user" if role == "user" else "ai"
        self._setup_chat_level_tags()
        # [改进-1 2026-10-24] 时间戳 + 分级着色（level 支持 info/ok/err/sys）
        if level in ("err", "error"):
            _lvl = "err"
        elif level == "ok":
            _lvl = "ok"
        else:
            _lvl = level if level in self._CHAT_LEVEL_COLORS else "info"
        _pfx, _lv_tag = self._msg_meta(_lvl)
        self.chat_text.insert("end", _pfx, _lv_tag)
        self.chat_text.tag_configure("user", foreground=ACCENT,
                                     font=("Microsoft YaHei UI", 10, "bold"))
        self.chat_text.tag_configure("ai", foreground=FG,
                                     font=("Microsoft YaHei UI", 10))
        self.chat_text.insert("end", f"{'你' if role == 'user' else 'IRE-AGI V8.0'}:\n",
                              tag)
        self.chat_text.insert("end", self._wrap_text(text) + "\n\n")
        self.chat_text.see("end")
        self.chat_text.config(state="disabled")


    def _on_input_chars(self, _event=None):
        """CORE_OVERHAUL_20261013：聊天输入框实时字符统计（输入中 N 字符）。

        基于 entropy_calculator.calc_char_stats 统一口径：取 Text 控件真实
        内容（Unicode 码点计数），与生成字符/话题累计同一纯函数，禁止估算。
        """
        try:
            if getattr(self, "_entropy_chars", None) is None:
                self._entropy_chars = {"current": 0, "topic_total": 0, "input": 0}
            _txt = ""
            try:
                _txt = self.chat_input.get("1.0", "end-1c")
            except Exception:  # noqa: BLE001
                _txt = ""
            _stats = calc_char_stats(user_text=_txt)
            self._entropy_chars["input"] = int(_stats["input_chars"])
            self._update_entropy_char_label()
        except Exception:  # noqa: BLE001
            pass


    def _update_entropy_char_label(self):
        """CORE_OVERHAUL_20261013：具身熵字符计数统一口径实时刷新。

        「输入中 X 字符 | 已生成 Y 字符 | 话题累计 Z 字符」全部来自
        entropy_calculator.calc_char_stats（真实文本长度，禁止估算）；
        WGH 可视化窗口面板标题同步同一计数，保证聊天区与 WGH 窗口一致。
        """
        try:
            if not getattr(self, "_entropy_chars", None):
                self._entropy_chars = {"current": 0, "topic_total": 0, "input": 0}
            cur = int(self._entropy_chars.get("current") or 0)
            tot = int(self._entropy_chars.get("topic_total") or 0)
            inp = int(self._entropy_chars.get("input") or 0)
            _txt = (f"具身熵字符计数 · 输入中 {inp} 字符 | "
                    f"已生成 {cur} 字符 | 话题累计 {tot} 字符")
            _lbl = getattr(self, "entropy_char_label", None)
            if _lbl is not None:
                _lbl.config(text=_txt)
            _fr = getattr(self, "wgh_lower_frame", None)
            if _fr is not None:
                _tail = getattr(self, "_WGH_EVENT_TAIL", 30)
                _fr.config(text=f" wgh 任务信号日志（尾部 {_tail} 条）| "
                                f"输入中 {inp} 字符 · 已生成 {cur} 字符 · "
                                f"话题累计 {tot} 字符 ")
        except Exception:  # noqa: BLE001
            pass


    def _sync_send_btn(self, busy: bool | None = None):
        """单键双态：空闲"发送"（Accent 蓝底）↔ 任务运行中"停止"（Danger 红底）。

        供聊天链路在 busy 置位/复位处调用，始终保持按钮状态与任务状态一致。
        """
        if busy is None:
            busy = bool(getattr(self, "_busy", False))
        try:
            if getattr(self, "send_btn", None) is None:
                return
            if busy:
                self.send_btn.configure(text="停止", style="Danger.TButton")
            else:
                self.send_btn.configure(text="发送", style="Accent.TButton")
        except Exception:  # noqa: BLE001  按钮未就绪时静默跳过，不影响主流程
            pass


    def _on_send_or_cancel(self):
        """▶ 单键双态入口：任务运行中点击=停止（复用 _on_cancel）；空闲点击=发送。"""
        if getattr(self, "_busy", False):
            self._on_cancel()
        else:
            self._on_send()


    def _on_send(self):
        msg = self.chat_input.get("1.0", "end").strip()
        if not msg:
            return
        # 2026-09-03：手动加载模式 —— 未加载模型时禁止发送，避免静默拉回默认模型
        if not self.llm.is_loaded:
            messagebox.showwarning("模型未加载",
                                   "请在左侧「LLM 引擎」选择模型后点击「加载 LLM」。")
            return
        if getattr(self, "_busy", False):
            messagebox.showinfo("提示", "正在生成回复，请先等待或点击取消。")
            return
        self.chat_input.delete("1.0", "end")
        # 若用户刚上传过图片尚未消费，把落盘路径附入本轮消息，让主模型能感知真实输入图，
        # 按图溯源时先 ocr/视觉（失败即终止）再用 search_files，禁止编造路径。
        attach = ""
        if getattr(self, "_last_uploaded_image", None):
            attach = (f"\n[附图参考] 用户最近上传的图片已落盘: {self._last_uploaded_image}。"
                      "如需按图溯源脚本/文件，请先调用 ocr/视觉读取该真实图片"
                      "（识别失败即如实说明，不要编造），再用 search_files 按图中特征检索；"
                      "输出路径前必须验证存在。\n")
            self._last_uploaded_image = None  # 已消费，避免后续消息重复携带
        self._last_sent = msg
        full_msg = msg + attach
        self._append_chat("user", msg)
        # P1.5 修复（session.turn 双源重复）：GUI 侧不再自行 emit session.turn，
        # 改为把本轮特征写入轮次元数据（source=gui / has_attach / input_len），
        # 由 core.chat() 单一发射源合并发出 —— 一轮对话只计一对 start/end。
        try:
            from backend.core.entropy_bus import set_session, set_turn_meta
            if not getattr(self, "_p1_session_id", ""):
                self._p1_session_id = f"gui_{os.getpid()}_{int(time.time())}"
            set_session(self._p1_session_id)
            set_turn_meta(source="gui", has_attach=bool(attach),
                          input_len=len(msg))
            self._p1_turn_t0 = time.time()
        except Exception:  # noqa: BLE001
            pass
        self._busy = True
        self._busy_since = time.time()
        self._cancel.clear()
        try:
            _api_server._TASK_CANCEL_EVT.clear()  # 修复停止键：新任务开始前复位共享取消事件
        except Exception:  # noqa: BLE001
            pass
        self._sync_send_btn(True)  # 单键双态：发送键 → "停止"
        self._cancel_typewriter()
        # CHAIN_ROLL_FIX_20261013：任务执行期占位行（"思维链 N 字符"原地滚动）。
        # 占位区间用 Tk tag（busy_ph）标记而非静态行列索引——静态索引会随
        # delete/insert 漂移失效，导致旧句删不掉、新句不断追加成超长串（缺陷根因）。
        # THINK_COUNT_FIX-20261017：占位文案统一为「思维链 N 字符」计数。
        try:
            self.chat_text.config(state="normal")
            self.chat_text.insert("end", "IRE-AGI V8.0:\n", "ai")
            _ph_start = self.chat_text.index("end-1c")
            self.chat_text.insert("end", "思维链 0 字符\n", "ai")
            _ph_end = self.chat_text.index("end-1c")
            self.chat_text.insert("end", "\n")
            self.chat_text.see("end")
            self.chat_text.config(state="disabled")
            self._busy_ph_start = _ph_start
            self._busy_ph_end = _ph_end
            # CHAIN_ROLL_FIX：用 tag 标记占位区间，心跳按 tag 定位、永不漂移
            self.chat_text.tag_delete("busy_ph")
            self.chat_text.tag_add("busy_ph", _ph_start, _ph_end)
            # CORE_OVERHAUL_20261013：执行期占位行实时字符递增计数基准
            # CHAIN_RESET_FIX_20261013：每轮独立计数——本轮基数=用户输入长度，
            # 不再继承上一轮 topic_total 累计（缺陷1 修复）。
            self._busy_ph_chars = len(msg)
            self._busy_ph_base = len(msg)
        except Exception:  # noqa: BLE001
            self._append_chat("ai", "思维链 0 字符")
            # CHAIN_RESET_FIX2: 异常兜底仍重置本轮基数，杜绝继承上一轮累计
            self._busy_ph_chars = len(msg)
            self._busy_ph_base = len(msg)
        # CONNECT_TIMEOUT_FIX-20261019：等待期占位进度刷新（10s 心跳，主线程）。
        # 思考型主模型单次生成可达 150-200s+，若占位静止在"思维链 0 字符"，
        # 用户会误判为"一直连接/连接不上"。先取消旧心跳，再启新心跳。
        _job = getattr(self, "_busy_ph_job", None)
        if _job:
            try:
                self.root.after_cancel(_job)
            except Exception:  # noqa: BLE001
                pass
            self._busy_ph_job = None
        self._busy_ph_job = self.root.after(10000, self._busy_ph_tick)
        threading.Thread(target=self._chat_worker, args=(full_msg,), daemon=True).start()


    def _busy_ph_tick(self):
        """CONNECT_TIMEOUT_FIX-20261019：等待期占位进度刷新（主线程定时器）。

        思考型主模型（gemma4-31b）单次生成实测 150-200s+，若占位一直静止在
        "思维链 0 字符"，用户会误判为"一直连接/连接不上"。每 10s 把占位行更新
        为"思维链 N 字符 · 模型思考中，已等待 X 秒"，>120s 追加耐心提示。
        结束后由 _finish_chat 取消心跳。
        """
        self._busy_ph_job = None
        if not getattr(self, "_busy", False):
            return
        try:
            _start = float(getattr(self, "_busy_since", 0) or 0)
            _waited = int(time.time() - _start) if _start else 0
            _hint = f" · 模型思考中，已等待 {_waited} 秒"
            if _waited > 120:
                _hint += "（主模型推理较慢，可耐心等待或点「停止」）"
            _chars = int(getattr(self, "_busy_ph_chars", 0) or 0)
            _text = f"思维链 {_chars} 字符{_hint}\n"
            _ps = getattr(self, "_busy_ph_start", None)
            _pe = getattr(self, "_busy_ph_end", None)
            if not _ps or not _pe:
                return
            self.chat_text.config(state="normal")
            self.chat_text.delete(_ps, _pe)
            self.chat_text.insert(_ps, _text, "ai")
            self.chat_text.tag_add("busy_ph", _ps, self.chat_text.index(_ps + " lineend"))
            self._busy_ph_end = self.chat_text.index(_ps + " lineend")
            self.chat_text.see("end")
            self.chat_text.config(state="disabled")
        except Exception:  # noqa: BLE001
            return
        self._busy_ph_job = self.root.after(10000, self._busy_ph_tick)

    def _post_chat_finish(self, reply: str, tool_logs: list, exc: Exception | None,
                          meta: dict | None = None):
        """修复停止键：工作线程侧收尾唯一入口。

        把收尾参数暂存后 event_generate("<<ChatFinish>>", when="tail") 投递
        主线程事件队列，由主线程 bind 回调 _on_chat_finish_event 执行
        _finish_chat —— 杜绝工作线程直接 root.after 跨线程调度的竞态丢失。
        Tk 未就绪等极端情况下回退 root.after，保证按钮必然复位。
        """
        self._chat_finish_payload = (reply, tool_logs, exc, meta)
        try:
            self.root.event_generate("<<ChatFinish>>", when="tail")
        except Exception:  # noqa: BLE001
            self._log_diag("chat_finish: event_generate fallback after")
            self._chat_finish_payload = None
            self.root.after(0, lambda: self._finish_chat(reply, tool_logs, exc, meta))


    def _on_chat_finish_event(self, _event=None):
        """主线程回调：读取工作线程投递的收尾参数并执行 _finish_chat。"""
        payload = getattr(self, "_chat_finish_payload", None)
        if payload is None:
            return
        self._chat_finish_payload = None
        reply, tool_logs, exc, meta = payload
        self._finish_chat(reply, tool_logs, exc, meta)


    def _chat_worker(self, msg: str):
        self._log_diag("chat_worker start msg=" + repr(msg))
        # 阶段3b（2026-09-29）：多话题开启时把"发送瞬间的当前话题 id"透传给
        # core.chat（历史落入该话题独立分文件桶）；开关关闭时 _topic_session_arg()
        # 返回 None → 走下方单参形态，调用形态与改造前逐位一致。
        _topic_sid = self._topic_session_arg()
        if _topic_sid:
            self._log_diag("chat_worker topic sid=" + repr(_topic_sid))
        try:
            if _topic_sid:
                result = self.core.chat(msg, session_id=_topic_sid)
            else:
                result = self.core.chat(msg)
            # 话题最近使用时间落盘（失败不影响对话）
            self._touch_current_topic()
            # P1.5 修复（session.turn 双源重复）：GUI 侧不再 emit 轮次结束事件，
            # 由 core.chat() 统一发出；此处仅记录 GUI 侧时延并清除本轮元数据。
            try:
                from backend.core.entropy_bus import clear_turn_meta
                self._p1_last_latency_ms = round((time.time() - float(
                    getattr(self, "_p1_turn_t0", time.time()))) * 1000, 1)
                clear_turn_meta()
            except Exception:  # noqa: BLE001
                pass
            self._log_diag("chat_worker ok reply=" + repr(result.get("reply", ""))[:200])
            reply = result.get("reply", "")
            tool_logs = result.get("tool_logs") or []
            # 物理/科学实验闭环产物自动打开展示（auto_open 由 core 层核验通过后回填）
            auto_open = result.get("auto_open") or ""
            if auto_open and os.path.isfile(auto_open):
                self._log_diag("chat_worker auto_open=" + auto_open)
                self.root.after(1500, lambda p=auto_open: self._open_image_file(p))
            # 修复停止键：禁止工作线程直接 root.after 调度 _finish_chat（线程不安全，
            # 取消/异常路径回调丢失即按钮不复位）；统一走事件通道由主线程收尾。
            self._post_chat_finish(reply, tool_logs, None, result)
        except Exception as exc:  # noqa: BLE001
            import traceback as _tb
            # 修复停止键：不再提前复位 _busy（提前复位会绕过 120s 自愈，
            # 且让按钮失去恢复依据）；_busy 与按钮由主线程 _finish_chat 内
            # 同源同刻复位，保证成功/取消/异常三条路径行为一致。
            self._log_diag("chat_worker EXC=" + repr(exc) + "\n" + _tb.format_exc())
            self._post_chat_finish("", [], exc)


    def _finish_chat(self, reply: str, tool_logs: list, exc: Exception | None,
                     meta: dict | None = None):
        self._log_diag("finish_chat exc=" + repr(exc) + " reply=" + repr(reply)[:200])
        # ── 修复停止键（API 后端）：进入收尾前检查取消事件是否已置位。
        #    若用户已按停止（即使生成恰好完成/异常返回），丢弃完整回复，
        #    统一按“已停止”口径收尾，不展示完整结果。
        try:
            _cancel_signal = bool(_api_server._TASK_CANCEL_EVT.is_set())
        except Exception:  # noqa: BLE001
            _cancel_signal = False
        if _cancel_signal:
            reply = ""
            if exc is None:
                exc = RuntimeError("生成已由用户停止")
        self._busy = False
        self._sync_send_btn(False)  # 单键双态：任务结束，停止键 → "发送"
        # ── 修复停止键：任务真正结束（正常/取消/异常路径）后复位共享取消事件，
        #    供下一轮任务正常启动；否则事件残留 set 会导致下一轮立即被取消。
        try:
            _api_server._TASK_CANCEL_EVT.clear()
        except Exception:  # noqa: BLE001
            pass
        # 将本轮工具/智能体调用名称回写到 history 最后一条 assistant 消息，
        # 供 _render_history 以 V7 风格显示（"[Agent] 调用工具/智能体: xxx"）。
        try:
            if tool_logs and self.core.history and \
                    self.core.history[-1].get("role") == "assistant":
                names = []
                for t in tool_logs[:6]:
                    tool = str(t.get("tool", ""))
                    args = t.get("arguments") or {}
                    # CHAT_API_FIX：工具/插件调用统一 "[工具]" 前缀分层展示，
                    # 不再混入 assistant 正文样式（浅灰 toolname 标签渲染）
                    if tool == "subagent" and args.get("agent_name"):
                        names.append(f"[工具] 智能体: {args.get('agent_name')}")
                    elif tool == "embedded_plugin":
                        names.append("[工具] 嵌入式插件")
                    elif tool and tool != "subagent":
                        names.append(f"[工具] {tool}")
                if names:
                    self.core.history[-1]["tool_names"] = names
        except Exception:
            pass
        # 意识熵状态行（S_c · 耗时 · 速度）：把本轮真实指标写入 history 最后一条
        # assistant，供 _render_history 以手机端同款 meta 小字展示（桌面端补齐）。
        try:
            if meta and self.core.history and \
                    self.core.history[-1].get("role") == "assistant":
                _sc = meta.get("sc")
                if _sc is not None:
                    _line = f"S_c {float(_sc):.4f}"
                    _state = meta.get("entropy_state") or ""
                    if _state:
                        _line += f" {_state}"
                    _parts = []
                    _dur = meta.get("duration_s")
                    if _dur is not None:
                        _parts.append(f"{float(_dur):.2f}s")
                    _tps = meta.get("tokens_per_second")
                    if _tps is not None:
                        _parts.append(f"{float(_tps):.1f} t/s")
                    if _parts:
                        _line += " · " + " · ".join(_parts)
                    self.core.history[-1]["meta_line"] = _line
        except Exception:
            pass
        # 完整重绘历史（core.chat 已把本轮 user/assistant 写入 history，
        # 因此界面不再只显示最新一轮，避免覆盖前面的对话）
        # CHAT_FLOW_OPT：改为打字机流式渲染——旧消息一次性绘制，本轮
        # assistant 的思维链仅数字计数行 + 正文逐字符追加（THINK_COUNT_FIX
        # -20261017：thinking 全文不再逐字展示），展示“正在干活”的实时效果。
        # CONNECT_TIMEOUT_FIX-20261019：收尾取消等待期占位心跳，避免泄漏到下一轮
        _job = getattr(self, "_busy_ph_job", None)
        if _job:
            try:
                self.root.after_cancel(_job)
            except Exception:  # noqa: BLE001
                pass
            self._busy_ph_job = None
        # CHAIN_ROLL_FIX：渲染前清理占位 tag，避免残留标记污染后续心跳
        self.chat_text.tag_delete("busy_ph")
        self._busy_ph_start = None
        self._busy_ph_end = None
        # CHAIN_RESET_FIX_20261013：任务结束归零本轮计数（含输入基数），
        # 下一轮从新输入长度重新滚动，杜绝跨任务累加。
        self._busy_ph_chars = 0
        self._busy_ph_base = 0
        # ── TOOL_PARAM_FIX（2026-10-13）：GUI 侧误显防御 ──
        # 未成功执行的 tool_call 不得原样回显为"已写入"：若本轮无成功工具条目
        # 且正文仍含 <tool_call> 原文（后端清理未覆盖的极端形态），在渲染前
        # 剥离残留并显示真实失败状态，杜绝"显示已写、实际没写"。
        try:
            if (not tool_logs) and reply and \
                    ("<tool_call" in reply or "<工具调用" in reply):
                import re as _re_gui
                reply = _re_gui.sub(r"<tool_call>.*?</tool_call>", "", reply,
                                    flags=_re_gui.DOTALL)
                reply = _re_gui.sub(r"<工具调用>.*?</工具调用>", "", reply,
                                    flags=_re_gui.DOTALL)
                reply = _re_gui.sub(r"<tool_call>.*$", "", reply,
                                    flags=_re_gui.DOTALL)
                reply = _re_gui.sub(r"<工具调用>.*$", "", reply,
                                    flags=_re_gui.DOTALL)
                reply = reply.strip() or "（工具调用未执行：参数不完整，未写入任何文件。）"
                self._log_diag("TOOL_PARAM_FIX GUI 防御：已剥离未执行 tool_call 残留")
        except Exception:  # noqa: BLE001 —— 防御失败不阻塞收尾
            pass
        self._render_history_streaming()
        if exc:
            # 修复停止键（API 后端）：区分“用户取消”与“真实失败”——取消时
            # 展示“已停止”而非把 RuntimeError 原文当错误刷屏。
            _exc_s = str(exc)
            if "生成已由用户停止" in _exc_s or "已取消" in _exc_s \
                    or "cancelled" in _exc_s.lower():
                self._append_chat("ai", "[已停止] 后台任务已按您的要求停止。")
            else:
                # CHAT_API_FIX：错误独立分层（error 标签红底白字），
                # 不混入 assistant 正文；后端已把 402 JSON 堆栈清洗为清晰提示
                self._append_error_line(f"[错误] {_exc_s}")
            return
        # CORE_OVERHAUL_20261013：具身熵话题累计字符（统一口径，输入+生成）。
        # 输入=history 中 user 消息 content；生成=assistant 消息 thinking+content；
        # 全部来自 calc_char_stats 纯函数，禁止估算。本轮完成后 current / input
        # 归零，topic_total 滚动累计（含本轮输入）。
        try:
            if getattr(self, "_entropy_chars", None) is not None:
                _stats = calc_char_stats(
                    history=list(getattr(self.core, "history", []) or []))
                self._entropy_chars["topic_total"] = int(
                    _stats["topic_total_chars"])
                self._entropy_chars["current"] = 0
                self._entropy_chars["input"] = 0
                self._update_entropy_char_label()
        except Exception:  # noqa: BLE001
            pass
        if tool_logs:
            for t in tool_logs[:6]:
                _st = str(t.get("status", "ok"))
                _extra = ""
                if t.get("param_incomplete_guard"):
                    # TOOL_PARAM_FIX：参数不完整被拦截的写盘调用，明确显示失败
                    _st = "error"
                    _extra = "  [写入失败：参数不完整，未写入任何文件]"
                elif _st == "error":
                    _res = t.get("result") or {}
                    if isinstance(_res, dict) and _res.get("error"):
                        _extra = f"  [{_res['error']}]"
                self._append_log(self.tool_log,
                                 f"[{_st}] "
                                 f"{t.get('tool', '?')} {json.dumps(t.get('arguments', {}), ensure_ascii=False)}{_extra}\n")
        self._refresh_tool_list()
        # 任务2：把本轮对话经验喂给升级管理器与演化编排器
        try:
            exp = {
                "task": "chat_task",
                "domain": "conversation",
                "tool_used": (tool_logs[0].get("tool", "llm")
                              if tool_logs else "llm"),
                "success": not exc,
                "duration": 1,
                "final_result": "成功" if not exc else "失败",
            }
            self.upgrade.post_execution_process(
                exp, sc_value=float(self.core.entropy.value))
        except Exception:
            pass
        self._refresh_status()


    def _append_sys(self, text: str):
        """聊天区插入灰色系统提示（语音状态等）"""
        self.chat_text.config(state="normal")
        if not getattr(self, "_sys_tag_ok", False):
            self.chat_text.tag_configure("sys", foreground="#808080")
            self._sys_tag_ok = True
        self.chat_text.insert("end", f"\n{self._wrap_text(text)}\n", "sys")
        self.chat_text.see("end")
        self.chat_text.config(state="disabled")


    def _on_cancel(self):
        # ── 修复停止键：不仅置位 GUI 本地事件，更要置位与 server.py /api/chat/stop 共用的
        #    共享取消事件，让取消信号真正传播进核心（cognitive 生成重试检查 / 物理实验
        #    _stop_requested() / code_exec 全局取消事件），后台推理与子进程在数秒内中断。
        self._cancel.set()
        # CHAIN_RESET_FIX2: 停止时立即清掉 busy_ph 占位并归零计数。
        # 此前占位只在 _finish_chat 清理；若后台线程不响应取消/卡死，占位行
        # "输入中 N字符"会残留，下一轮新占位出现时旧数字仍挂着（跨轮累加观感）。
        self._clear_busy_placeholder()
        try:
            _api_server._TASK_CANCEL_EVT.set()
            self._log_diag("stop: shared _TASK_CANCEL_EVT.set()")
        except Exception:  # noqa: BLE001
            pass
        # ── 复位时机修正：不再立即 _busy=False / 恢复"发送"按钮，避免停止未生效前
        #    发送键已恢复导致并发双跑；由任务真正结束路径（_finish_chat）统一复位。
        self._append_chat("ai", "[已取消] 正在停止后台任务…")



    def _on_upload_image(self, path: str | None = None):
        """📎 发图看图：选图后调用本地 Ollama qwen2.5vl 视觉模型理解图片并回显聊天区。

        path 为空时弹出文件选择框；剪贴板粘贴等外部入口可传入路径复用本链路。
        图片会持久化落盘为 temp/latest_image.png，供 OCR/搜索链路读取真实输入图
        （修复：此前上传图仅走 VLM base64 不落盘，导致"发图问脚本地址"时 OCR 无图可读、
        模型只能编造路径）。
        """
        if not path:
            path = filedialog.askopenfilename(
                title="选择要发送的图片或文档",
                filetypes=[("支持文件",
                            "*.png *.jpg *.jpeg *.bmp *.gif *.webp *.tif *.tiff "
                            "*.pdf *.txt *.md *.csv *.json")])
            if not path:
                return
        # ---- 文档双通道：PDF/文本类走 document_read 文本注入，不落盘 latest_image、不送 VLM ----
        if str(path).lower().endswith(_DOC_UPLOAD_EXTS):
            self._on_upload_document(path)
            return
        # ---- 图片持久化：复制到 temp/latest_image.png，供后续 OCR/检索闭环读取 ----
        latest_img = None
        try:
            import shutil
            temp_dir = os.path.join(PROJECT_ROOT, "temp")
            os.makedirs(temp_dir, exist_ok=True)
            latest_img = os.path.join(temp_dir, "latest_image.png")
            shutil.copy2(path, latest_img)
            self._last_uploaded_image = latest_img
        except Exception:
            latest_img = None
        self._append_chat("user", f"[图片] {os.path.basename(path)}\n")
        if latest_img:
            self._append_chat("user",
                              f"[图片已落盘] {latest_img}（如需识别或溯源这张图，"
                              "请调用 ocr/视觉或 search_files 读取该真实文件，禁止编造路径）\n")
        # 内嵌缩略图：以可点击 Label 嵌入聊天区（GIF/WebP 动图由后台逐帧刷新）
        thumb = self._load_thumb(path)
        self.chat_text.config(state="normal")
        if thumb is not None:
            lbl = tk.Label(self.chat_text, image=thumb, bd=0, bg=BG,
                           cursor="hand2")
            lbl.bind("<Button-1>",
                     lambda e, p=path: self._open_image_file(p))
            self.chat_text.window_create("end", window=lbl)
            self.chat_text.insert("end", "\n\n")
            if not hasattr(self, "_chat_images"):
                self._chat_images = []
            self._chat_images.append(lbl)  # 防 GC 导致图片消失
            self._maybe_play_animation(path, lbl)
        else:
            self.chat_text.insert("end", f"路径: {path}\n\n")
        self.chat_text.see("end")
        self.chat_text.config(state="disabled")
        self._append_chat("ai", "正在调用本地视觉模型看图…")
        threading.Thread(target=self._vision_worker, args=(path,), daemon=True).start()


    def _on_upload_document(self, path: str):
        """文档入口：PDF/文本类调后端 document_read 提取文本并注入聊天主链（不走 VLM）。

        UI 主线程内调用；解析在 _document_worker 后台线程完成（避免卡 GUI），
        成功后解析文本作为附件 user 消息送入 core.chat 主链，让模型能读到正文。
        """
        self._append_chat("user", f"[文档] {os.path.basename(path)}\n")
        self._append_chat("ai", "正在解析文档文本…")
        threading.Thread(target=self._document_worker, args=(path,), daemon=True).start()


    def _document_worker(self, path: str):
        """文档读取工作线程：调 backend document_read 提取文本；另调 pdf_render 把
        PDF 页面渲染成 PNG 并内嵌聊天区（可见）+ 送 _vision_worker 视觉识别（识别结果回填）。
        扫描版 PDF（found=false）整页渲染→识别，补齐「PDF 内图片可见且可识别」闭环；
        渲染/识别任何异常都不影响已注入的文本链（不破坏上一轮 PDF 文本识别）。
        """
        try:
            entry = self.core.tools.call("document_read", {"path": path})
            info = entry.get("result") or {}
            is_pdf = str(path).lower().endswith(".pdf")
            if entry.get("status") != "ok" or not info.get("found"):
                # ---- 扫描版 / 无文本 PDF：页面渲染 → 可见 → 送视觉识别 ----
                if is_pdf:
                    self._render_and_show_pdf(path, from_scan=True)
                    return
                err = info.get("error") or str(entry.get("error") or "文档解析失败")
                self.root.after(0, lambda e=err: self._append_chat("ai",
                                                                   f"文档读取失败：{e}"))
                return
            text = info.get("text", "")
            pages = info.get("pages", 1)
            chars = info.get("chars", len(text))
            suffix = "\n…（内容过长已截断）" if info.get("truncated") else ""
            msg = (f"[附件: {os.path.basename(path)} 已解析"
                   f"（{pages} 页 / {chars} 字符），正文如下]\n{text}{suffix}")
            self.root.after(0, lambda m=msg: (self._append_chat("user", m),
                                              self._dispatch_chat(m)))
            # ---- 有文本 PDF 也渲染前若干页：让 PDF 内图片可见并送视觉识别 ----
            if is_pdf:
                self._render_and_show_pdf(path, from_scan=False)
        except Exception as exc:  # noqa: BLE001
            import traceback as _tb
            self._log_diag("document_worker EXC=" + repr(exc) + "\n" + _tb.format_exc())
            self.root.after(0, lambda e=exc: self._append_chat("ai",
                                                               f"文档读取失败：{e}"))


    def _render_and_show_pdf(self, path: str, from_scan: bool):
        """调后端 pdf_render 渲染页面 → 聊天区内嵌页图缩略图 → 每页送 _vision_worker。
        全程 try/except 隔离：渲染/识别失败只提示，不影响文档文本主链。
        """
        try:
            if from_scan:
                args = {"path": path, "pages": "all",
                        "max_pages": _PDF_RENDER_SCAN_MAX}
            else:
                args = {"path": path, "pages": ", ".join(
                    str(i) for i in range(1, _PDF_RENDER_PREVIEW_PAGES + 1))}
            r = self.core.tools.call("pdf_render", args)
            ri = r.get("result") or {}
            if r.get("status") != "ok" or not ri.get("rendered"):
                err = ri.get("error") or str(r.get("error") or "PDF 页面渲染失败")
                self.root.after(0, lambda e=err: self._append_chat(
                    "ai", f"PDF 页面图渲染失败：{e}"))
                return
            rendered = ri["rendered"]
            self.root.after(0, lambda rd=rendered, p=path:
                            self._embed_pdf_pages(p, rd))
            self._feed_pages_to_vision(rendered)
            if from_scan:
                n = len(rendered)
                self.root.after(0, lambda n=n: self._append_chat(
                    "ai", (f"（扫描版 PDF：文本层为空，已渲染 {n} 页页面图并送本地"
                            "视觉模型识别，识别结果见上图各页图下方）")))
        except Exception as exc:  # noqa: BLE001
            import traceback as _tb
            self._log_diag("pdf_render EXC=" + repr(exc) + "\n" + _tb.format_exc())
            self.root.after(0, lambda e=exc: self._append_chat(
                "ai", f"PDF 页面图渲染失败：{e}"))


    def _feed_pages_to_vision(self, rendered):
        """把渲染出的页面图逐张送既有视觉识别链路（_vision_worker / qwen2.5vl），
        识别结果由 _append_vision_result 回填聊天区（含“打开原图”点击链接）。"""
        for item in rendered or []:
            img = item.get("image")
            if img:
                try:
                    threading.Thread(target=self._vision_worker,
                                     args=(img,), daemon=True).start()
                except Exception:  # noqa: BLE001
                    continue


    def _embed_pdf_pages(self, pdf_path: str, rendered):
        """主线程内把渲染出的页面图以缩略图（可点击打开原图）内嵌进聊天区，
        用户能真正“看到” PDF 里的图片而非隐藏。"""
        self.chat_text.config(state="normal")
        for item in rendered or []:
            p = item.get("image")
            pg = item.get("page", "?")
            if not p:
                continue
            self.chat_text.insert("end", f"[PDF 第{pg}页页面图]\n", "user")
            thumb = self._load_thumb(p)
            if thumb is not None:
                lbl = tk.Label(self.chat_text, image=thumb, bd=0, bg=BG,
                               cursor="hand2")
                lbl.bind("<Button-1>",
                         lambda e, pp=p: self._open_image_file(pp))
                self.chat_text.window_create("end", window=lbl)
                self.chat_text.insert("end", "\n\n")
            else:
                self.chat_text.insert("end", f"路径: {p}\n\n")
        self.chat_text.see("end")
        self.chat_text.config(state="disabled")


    def _dispatch_chat(self, msg: str):
        """与 _on_send 一致的主链投递：写轮次元数据、置 busy、占位思考中并起线程调 core.chat。

        必须在主线程中调用（内部直接 append_chat 与起线程）。文档解析成功后由
        _document_worker 通过 root.after 转入本方法，保证 GUI 更新不跨线程。
        """
        if getattr(self, "_busy", False):
            self._append_chat("ai", "（上一条回复尚未结束，文档已就绪，请稍后查看）")
            return
        try:
            from backend.core.entropy_bus import set_session, set_turn_meta
            if not getattr(self, "_p1_session_id", ""):
                self._p1_session_id = f"gui_{os.getpid()}_{int(time.time())}"
            set_session(self._p1_session_id)
            set_turn_meta(source="gui", has_attach=True, input_len=len(msg))
            self._p1_turn_t0 = time.time()
        except Exception:  # noqa: BLE001
            pass
        self._busy = True
        self._busy_since = time.time()
        self._cancel.clear()
        try:
            _api_server._TASK_CANCEL_EVT.clear()  # 修复停止键：文档任务开始前复位共享取消事件
        except Exception:  # noqa: BLE001
            pass
        self._sync_send_btn(True)  # 单键双态：文档自动发送同样置为"停止"
        # CHAIN_RESET_FIX2: 文档投递与 _on_send 对齐——建立 busy_ph 占位并重置本轮
        # 基数，消除两路径不对称（此前文档路径无占位 tag、基数不初始化）。
        # THINK_COUNT_FIX-20261017：占位文案统一为「思维链 N 字符」计数。
        try:
            self.chat_text.config(state="normal")
            self.chat_text.insert("end", "IRE-AGI V8.0:\n", "ai")
            _ph_start = self.chat_text.index("end-1c")
            self.chat_text.insert("end", "思维链 0 字符\n", "ai")
            _ph_end = self.chat_text.index("end-1c")
            self.chat_text.insert("end", "\n")
            self.chat_text.see("end")
            self.chat_text.config(state="disabled")
            self._busy_ph_start = _ph_start
            self._busy_ph_end = _ph_end
            self.chat_text.tag_delete("busy_ph")
            self.chat_text.tag_add("busy_ph", _ph_start, _ph_end)
            self._busy_ph_chars = len(msg)
            self._busy_ph_base = len(msg)
        except Exception:  # noqa: BLE001
            self._append_chat("ai", "思维链 0 字符")
            self._busy_ph_chars = len(msg)
            self._busy_ph_base = len(msg)
        threading.Thread(target=self._chat_worker, args=(msg,), daemon=True).start()


    def _load_thumb(self, path: str, max_w: int = 260):
        """生成聊天区内嵌缩略图；PIL 不可用或加载失败时返回 None。"""
        try:
            from PIL import Image, ImageTk
            img = Image.open(path)
            img = img.convert("RGBA")  # 兼容 GIF/调色板等模式，取首帧显示
            img.thumbnail((max_w, max_w))
            photo = ImageTk.PhotoImage(img)
            if not hasattr(self, "_chat_images"):
                self._chat_images = []
            self._chat_images.append(photo)  # 保持引用，防止被 GC 后图片消失
            return photo
        except Exception:
            return None


    def _vision_worker(self, path: str):
        """VLM 看图工作线程：base64 图片 POST Ollama qwen2.5vl，结果回填聊天区。"""
        try:
            import base64
            import json as _json
            import urllib.request
            with open(path, "rb") as fh:
                b64 = base64.b64encode(fh.read()).decode("utf-8")
            payload = {
                "model": "qwen2.5vl:latest",
                "prompt": "请仔细查看这张图片，用中文详细描述图片内容（主体、场景、"
                          "颜色、人物/物体关系等）；如果图中包含文字，请一并转录。",
                "images": [b64],
                "stream": False,
            }
            req = urllib.request.Request(
                "http://127.0.0.1:11434/api/generate",
                data=_json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=300) as resp:
                data = _json.loads(resp.read().decode("utf-8"))
            desc = (data.get("response") or "").strip() or "（模型未返回内容）"
        except Exception as e:
            desc = f"视觉模型调用失败: {e}"
        self.root.after(0, lambda: self._append_vision_result(path, desc))


    def _append_vision_result(self, path: str, desc: str):
        """回显视觉理解结果，并附可点击的“打开原图”链接。"""
        import uuid
        self.chat_text.config(state="normal")
        # [改进-1 2026-10-24] 视觉结果回显统一加时间戳（信息级）
        _pfx, _lv_tag = self._msg_meta("info")
        self.chat_text.insert("end", _pfx, _lv_tag)
        self.chat_text.insert("end", "IRE-AGI V8.0:\n", "ai")
        self.chat_text.insert("end", f"图片理解：\n{self._wrap_text(desc)}\n")
        start = self.chat_text.index("end-1c")
        self.chat_text.insert("end", "[点击打开原图]\n\n")
        end = self.chat_text.index("end-1c")
        tag = "imgopen_" + uuid.uuid4().hex[:12]
        self.chat_text.tag_add(tag, start, end)
        self.chat_text.tag_configure(tag, foreground=ACCENT, underline=True)
        self.chat_text.tag_bind(tag, "<Button-1>",
                                lambda e, p=path: self._open_image_file(p))
        self.chat_text.see("end")
        self.chat_text.config(state="disabled")


    def _open_image_file(self, path: str):
        """点击“打开原图”链接：用系统默认图片查看器打开原图。"""
        try:
            os.startfile(path)  # type: ignore[attr-defined]
        except Exception as exc:
            messagebox.showinfo("打开图片", f"无法打开图片: {exc}")


    def _maybe_play_animation(self, path: str, lbl):
        """若是多帧动图，异步读取帧序列后交回主线程播放。"""
        ext = os.path.splitext(path)[1].lower()
        if ext not in (".gif", ".webp"):
            return
        threading.Thread(target=self._read_frames_worker,
                         args=(path, lbl), daemon=True).start()


    def _read_frames_worker(self, path: str, lbl):
        """后台线程：读取动图各帧 RGBA 与帧延迟（不触碰 Tk 对象）。"""
        try:
            from PIL import Image
            im = Image.open(path)
            n = getattr(im, "n_frames", 1)
            if n <= 1:
                return
            frames, delays = [], []
            for i in range(min(n, 64)):              # 单张最多播放 64 帧
                im.seek(i)
                fr = im.convert("RGBA")
                fr.thumbnail((240, 240))
                frames.append(fr)
                d = int(im.info.get("duration", 100) or 100)
                delays.append(max(30, min(d, 500)))
            if len(frames) < 2:
                return
            self.root.after(0, lambda: self._start_gif_player(
                lbl, frames, delays))
        except Exception:
            pass


    def _start_gif_player(self, lbl, frames, delays):
        """主线程：PIL 帧转 PhotoImage 并注册播放器。"""
        try:
            from PIL import ImageTk
            photos = [ImageTk.PhotoImage(f) for f in frames]
        except Exception:
            return
        if not hasattr(self, "_gif_players"):
            self._gif_players = {}
        # 播放器上限保护：超过 12 个动图时停掉最早的一个
        if len(self._gif_players) >= 12:
            oldest = next(iter(self._gif_players))
            old = self._gif_players.pop(oldest, None)
            if old and old.get("after"):
                try:
                    self.root.after_cancel(old["after"])
                except Exception:
                    pass
        key = f"gif_{id(lbl)}"
        self._gif_players[key] = {"lbl": lbl, "photos": photos,
                                  "delays": delays, "idx": 0, "after": None}
        self._gif_tick(key)


    def _gif_tick(self, key: str):
        """播放一帧：Label 换图并调度下一帧。"""
        info = self._gif_players.get(key)
        if not info:
            return
        try:
            lbl = info["lbl"]
            if not lbl.winfo_exists():
                self._gif_players.pop(key, None)
                return
            lbl.configure(image=info["photos"][info["idx"]])
        except Exception:
            self._gif_players.pop(key, None)
            return
        info["idx"] = (info["idx"] + 1) % len(info["photos"])
        delay = info["delays"][info["idx"] % len(info["delays"])]
        try:
            info["after"] = self.root.after(
                delay, lambda: self._gif_tick(key))
        except Exception:
            self._gif_players.pop(key, None)


    def _ocr_worker(self, path: str):
        """OCR 工作线程：调用 OCRTool 识别，结果回填聊天区。"""
        try:
            from backend.tools.v7_compat import OCRTool
            result = OCRTool().run(image_path=path, language="chi_sim+eng")
            text = result.get("result", "（无结果）")
        except Exception as e:
            text = f"OCR 调用失败: {e}"
        self.root.after(0, lambda: self._append_chat(
            "ai", "识别结果：\n" + text))


    def _on_edit(self):
        """编辑/清空当前输入框。"""
        self.chat_input.delete("1.0", "end")
        self.chat_input.focus_set()
