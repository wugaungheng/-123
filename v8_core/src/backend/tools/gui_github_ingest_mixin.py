# -*- coding: utf-8 -*-
"""
[V8-GITHUB-INGEST-STEP2 2026-10-29] GUI GitHub 合规代码接入面板 Mixin

职责：为 desktop_gui MainGUI 提供「GitHub 合规代码接入」标签页：
  - 搜索公开仓库（关键词 → 仓库名/stars/license/描述）；
  - 自动全流程：搜索 → 自动克隆到隔离目录 + 写入 code_hub 索引（零授权批准门）；
  - 开关显示：GITHUB_INGEST_ENABLED（True=已启用，面板可操作；
    False 时面板仅为入口占位，按钮灰显，不加载线程、不发起任何网络调用）；
  - 索引展示：code_hub_index 当前条目列表；
  - 审计入口：查看 logs/github_ingest_audit.log 尾部。
通用框架零准入集合：license 仅展示不拦截；无 license 准入集合预览/授权批准门；
      仅保留系统级红线 + 审计 + 速率控制。

接入方式（desktop_gui.py）：
    from backend.tools.gui_github_ingest_mixin import GuiGithubIngestMixin
    class MainGUI(..., GuiGithubIngestMixin, ...):
        ...
    # _build_right 内追加：
    tab_gh = ttk.Frame(notebook, style="Right.TFrame")
    notebook.add(tab_gh, text="📦 GitHub 收录")
    self._build_github_ingest_tab(tab_gh)

安全约束：
- 关闭态零网络：GITHUB_INGEST_ENABLED=False 时只渲染面板入口，不创建客户端/线程；
- 外部代码仅落隔离目录 backend/evolution/code_hub/，不经本面板进入运行路径；
- 审计：模块自审计 + GUI 动作追加审计行（append-only）；速率控制沿用匿名配额。
"""
from __future__ import annotations


import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any, List, Optional
__all__ = ["GuiGithubIngestMixin"]

try:
    from backend import config as _gh_cfg
except Exception:  # pragma: no cover - 直接 import 失败时使用最小配置
    _gh_cfg = None

_GUI_AUDIT_LOG = None  # lazy: 读 config.GITHUB_INGEST_AUDIT_LOG


def _cfg(name: str, default=None):
    try:
        if _gh_cfg is not None:
            return getattr(_gh_cfg, name, default)
    except Exception:  # noqa: BLE001
        pass
    try:
        import config as _c  # noqa: PLC0415
        return getattr(_c, name, default)
    except Exception:  # noqa: BLE001
        return default


def _ingest_enabled() -> bool:
    return bool(_cfg("GITHUB_INGEST_ENABLED", False))


def _audit(action: str, repo: str = "", result: str = "ok", extra: Optional[dict] = None) -> None:
    """追加 GUI 侧审计行（append-only，与服务端审计同文件）。"""
    try:
        log_path = _cfg("GITHUB_INGEST_AUDIT_LOG")
        if not log_path:
            log_path = Path("logs") / "github_ingest_audit.log"
        p = Path(log_path)
        if not p.is_absolute():
            root = _cfg("PROJECT_ROOT", Path.cwd())
            p = Path(root) / p
        p.parent.mkdir(parents=True, exist_ok=True)
        import datetime as _dt
        ts = _dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        parts = [ts, "gui", action, repo, result]
        if extra:
            parts.append(repr(extra))
        with open(p, "a", encoding="utf-8") as f:
            f.write(" | ".join(parts) + "\n")
    except Exception:  # noqa: BLE001 - 审计失败不阻断面板
        pass


class GuiGithubIngestMixin:
    """GitHub 合规代码接入面板 Mixin（无入侵挂接到 MainGUI）。"""

    _gh_ingest_tab: Optional[ttk.Frame] = None
    _gh_ingest_client: Any = None
    _gh_ingest_lock = threading.Lock()

    # ------------------------------------------------------------------
    # 面板构建（desktop_gui `_build_right` 调 _build_github_ingest_tab）
    # ------------------------------------------------------------------
    def _build_github_ingest_tab(self, parent: ttk.Frame) -> None:
        self._gh_ingest_tab = parent
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(3, weight=1)
        parent.grid_rowconfigure(5, weight=1)

        enabled = _ingest_enabled()
        status_txt = "已启用 · 全自动（零准入集合）" if enabled else "未启用（GITHUB_INGEST_ENABLED=False）"
        self._gh_status_label = tk.Label(
            parent,
            text=("GitHub 收录 | 状态: " + status_txt
                  + " | 自动搜索 → 克隆 → 索引入库"),
            font=("Microsoft YaHei UI", 9, "bold"),
            fg="#065F46" if enabled else "#B45309", bg="#F0FDF4" if enabled else "#FFFBEB",
            justify="left", anchor="w")
        self._gh_status_label.grid(row=0, column=0, sticky="ew", padx=4, pady=(4, 2))

        # 搜索区
        search_box = ttk.LabelFrame(parent, text=" 搜索公开仓库（零准入集合） ", padding=4)
        search_box.grid(row=1, column=0, sticky="ew", padx=4, pady=2)
        search_box.grid_columnconfigure(0, weight=1)
        self._gh_keyword = tk.StringVar()
        ent = ttk.Entry(search_box, textvariable=self._gh_keyword)
        ent.grid(row=0, column=0, sticky="ew", padx=(0, 6), pady=2)
        self._gh_search_btn = ttk.Button(search_box, text="搜索",
                                         command=self._gh_search, state=("normal" if enabled else "disabled"))
        self._gh_search_btn.grid(row=0, column=1, padx=2, pady=2)
        self._gh_search_hint = tk.Label(search_box, text=(
            "全自动：搜索 → 选中 → 自动克隆+索引入库（仅受审计与速率控制）" if enabled
            else "开关关闭，禁止发起网络请求（仅提供面板入口）"),
            font=("Microsoft YaHei UI", 8), fg="#6B7280", anchor="w")
        self._gh_search_hint.grid(row=1, column=0, columnspan=2, sticky="ew", padx=2)

        # 搜索结果表
        res_box = ttk.LabelFrame(parent, text=" 搜索结果（双击查看描述 / 选中后入库） ", padding=3)
        res_box.grid(row=2, column=0, sticky="nsew", padx=4, pady=2)
        res_box.grid_rowconfigure(0, weight=1)
        res_box.grid_columnconfigure(0, weight=1)
        cols = ("repo", "stars", "license", "desc")
        self._gh_result_tree = ttk.Treeview(res_box, columns=cols, show="headings", height=7)
        self._gh_result_tree.heading("repo", text="仓库（owner/repo）")
        self._gh_result_tree.heading("stars", text="Stars")
        self._gh_result_tree.heading("license", text="License")
        self._gh_result_tree.heading("desc", text="描述")
        self._gh_result_tree.column("repo", width=220)
        self._gh_result_tree.column("stars", width=60, anchor="center")
        self._gh_result_tree.column("license", width=100, anchor="center")
        self._gh_result_tree.column("desc", width=340)
        self._gh_result_tree.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(res_box, orient="vertical", command=self._gh_result_tree.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self._gh_result_tree.configure(yscrollcommand=sb.set)

        # 入库/刷新操作行
        op_box = ttk.Frame(parent)
        op_box.grid(row=3, column=0, sticky="ew", padx=4, pady=2)
        self._gh_ingest_btn = ttk.Button(op_box, text="入库选中仓库（自动克隆+索引）",
                                         command=self._gh_ingest_selected,
                                         state=("normal" if enabled else "disabled"))
        self._gh_ingest_btn.pack(side="left", padx=2)
        self._gh_refresh_index_btn = ttk.Button(op_box, text="刷新索引",
                                                command=self._gh_refresh_index)
        self._gh_refresh_index_btn.pack(side="left", padx=2)
        self._gh_view_audit_btn = ttk.Button(op_box, text="查看审计日志",
                                             command=self._gh_view_audit)
        self._gh_view_audit_btn.pack(side="left", padx=2)
        self._gh_ingest_msg = tk.Label(op_box, text="", font=("Microsoft YaHei UI", 8),
                                       fg="#B45309", anchor="w")
        self._gh_ingest_msg.pack(side="left", fill="x", expand=True, padx=6)

        # 本地 code_hub 索引展示（只读）
        idx_box = ttk.LabelFrame(parent, text=" 本地 code_hub 索引（隔离目录条目，非运行路径） ", padding=3)
        idx_box.grid(row=4, column=0, sticky="nsew", padx=4, pady=2)
        idx_box.grid_rowconfigure(0, weight=1)
        idx_box.grid_columnconfigure(0, weight=1)
        idx_cols = ("repo", "stars", "license")
        self._gh_index_tree = ttk.Treeview(idx_box, columns=idx_cols, show="headings", height=5)
        self._gh_index_tree.heading("repo", text="仓库名")
        self._gh_index_tree.heading("stars", text="Stars")
        self._gh_index_tree.heading("license", text="License")
        self._gh_index_tree.column("repo", width=220)
        self._gh_index_tree.column("stars", width=70, anchor="center")
        self._gh_index_tree.column("license", width=120, anchor="center")
        self._gh_index_tree.grid(row=0, column=0, sticky="nsew")
        sb2 = ttk.Scrollbar(idx_box, orient="vertical", command=self._gh_index_tree.yview)
        sb2.grid(row=0, column=1, sticky="ns")
        self._gh_index_tree.configure(yscrollcommand=sb2.set)

        # 索引条目数状态行
        self._gh_index_count = tk.Label(parent,
                                        text="code_hub 索引条目: 读取中…（开关关闭时仅显示入口）",
                                        font=("Microsoft YaHei UI", 8), fg="#6B7280", anchor="w")
        self._gh_index_count.grid(row=5, column=0, sticky="ew", padx=4, pady=(0, 4))

        # 关闭态：仅展示，不建客户端/线程
        if not enabled:
            self._gh_ingest_msg.configure(text="GITHUB_INGEST_ENABLED=False：面板为入口占位，不发起任何网络调用。")
            self._gh_refresh_index()
            return

        try:
            from backend.evolution.github_code_ingest import GitHubIngestClient
            self._gh_ingest_client = GitHubIngestClient()
        except Exception as exc:  # noqa: BLE001
            self._gh_ingest_msg.configure(text="客户端初始化失败: " + repr(exc))
        self._gh_refresh_index()

    # ------------------------------------------------------------------
    # 搜索（对外动作；确认后网络调用）
    # ------------------------------------------------------------------
    def _gh_search(self) -> None:
        keyword = (self._gh_keyword.get() or "").strip()
        if not keyword:
            self._gh_set_msg("请输入搜索关键词。")
            return
        if not _ingest_enabled():
            self._gh_set_msg("开关关闭，已短路，未发起网络请求。")
            return
        if self._gh_ingest_client is None:
            self._gh_set_msg("客户端不可用，请检查初始化。")
            return
        if getattr(self._gh_ingest_client, "_rate", None) is not None\
           and not self._gh_ingest_client._rate.allow():
            self._gh_set_msg("匿名速率配额用尽，请稍后再试。")
            return
        self._gh_set_msg("搜索中…（全自动）")
        threading.Thread(target=self._gh_search_worker, args=(keyword,), daemon=True).start()

    def _gh_search_worker(self, keyword: str) -> None:
        try:
            rows = self._gh_ingest_client.search_repositories(keyword)
            if not rows and not _ingest_enabled():
                self._gh_after_gui(lambda: self._gh_set_msg("开关关闭，搜索返回空（零网络）。"))
                return
            self._audit_ok("gui_search", repo=keyword)
            def _fill() -> None:
                self._gh_result_tree.delete(*self._gh_result_tree.get_children())
                for r in rows:
                    lic = str(r.get("license") or "unknown")
                    if not r.get("license_allowed"):
                        lic += "（展示）"
                    self._gh_result_tree.insert(
                        "", "end",
                        values=(r.get("full_name"), r.get("stars"),
                                lic, str(r.get("description") or "")[:80]))
                self._gh_set_msg("搜索完成，命中 %d 条（license 仅展示，零准入集合）。" % len(rows))
            self._gh_after_gui(_fill)
        except Exception as exc:  # noqa: BLE001
            self._gh_after_gui(lambda: self._gh_set_msg("搜索失败: " + repr(exc)))

    # ------------------------------------------------------------------
    # 入库（自动克隆 + 索引，零授权批准门）
    # ------------------------------------------------------------------
    def _gh_ingest_selected(self) -> None:
        if not _ingest_enabled():
            self._gh_set_msg("开关关闭，未发起入库。")
            return
        sel = self._gh_result_tree.selection()
        if not sel:
            self._gh_set_msg("请先在搜索结果中选择要入库的条目。")
            return
        vals = self._gh_result_tree.item(sel[0], "values")
        full_name = str(vals[0])
        if self._gh_ingest_client is None:
            self._gh_set_msg("客户端不可用。")
            return
        self._gh_set_msg("入库中…（自动克隆+索引）")
        threading.Thread(target=self._gh_ingest_worker, args=(full_name,), daemon=True).start()

    def _gh_ingest_worker(self, full_name: str) -> None:
        try:
            fetch = self._gh_ingest_client.fetch_to_isolated_dir(full_name)
            if not fetch.get("ok"):
                self._gh_after_gui(lambda: self._gh_set_msg(
                    "入库失败: " + str(fetch.get("message") or fetch)))
                return
            from backend.evolution.code_hub_index import CodeHubIndex
            with CodeHubIndex() as idx:
                lic, desc, stars, lang, url = None, None, None, None, None
                # 从搜索结果取元数据；若不在结果里则空，仅登记目录
                for it in self._gh_result_tree.get_children():
                    v = self._gh_result_tree.item(it, "values")
                    if str(v[0]) == full_name:
                        lic_raw = str(v[2]).replace("（展示）", "")
                        lic = lic_raw
                        try:
                            stars = int(str(v[1]))
                        except Exception:  # noqa: BLE001
                            stars = None
                        desc = str(v[3]) or None
                        break
                idx.add_repo(full_name, license=lic, description=desc,
                             stars=stars, language=lang,
                             source_url=f"https://github.com/{full_name}")
            self._audit_ok("gui_ingest", repo=full_name)

            def _done() -> None:
                self._gh_set_msg("入库完成: %s（隔离目录）" % full_name)
                self._gh_refresh_index()
            self._gh_after_gui(_done)
        except Exception as exc:  # noqa: BLE001
            self._gh_after_gui(lambda: self._gh_set_msg("入库异常: " + repr(exc)))

    # ------------------------------------------------------------------
    # 索引展示 / 审计查看
    # ------------------------------------------------------------------
    def _gh_refresh_index(self) -> None:
        try:
            from backend.evolution.code_hub_index import CodeHubIndex
            with CodeHubIndex() as idx:
                rows = idx.list_all(limit=200)
                count = idx.count()
        except Exception as exc:  # noqa: BLE001
            self._gh_cfg_msg("索引读取失败: " + repr(exc))
            return
        self._gh_index_tree.delete(*self._gh_index_tree.get_children())
        for r in rows:
            self._gh_index_tree.insert(
                "", "end",
                values=(r.get("full_name"), r.get("stars"), r.get("license")))
        self._gh_cfg_msg("code_hub 索引条目: %d（开关关闭时仅展示，不涉及网络）" % count)

    def _gh_view_audit(self) -> None:
        try:
            log_path = _cfg("GITHUB_INGEST_AUDIT_LOG")
            p = Path(log_path) if log_path else Path("logs/github_ingest_audit.log")
            if not p.is_absolute():
                root = _cfg("PROJECT_ROOT", Path.cwd())
                p = Path(root) / p
            if not p.exists():
                self._gh_set_msg("审计日志不存在: %s" % p)
                return
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
            win = tk.Toplevel(self._gh_ingest_tab.winfo_toplevel())
            win.title("GitHub 入库审计日志（尾部 80 行）")
            win.geometry("860x480")
            txt = tk.Text(win, font=("Consolas", 9), wrap="none")
            txt.pack(fill="both", expand=True, padx=4, pady=4)
            scr = ttk.Scrollbar(win, orient="vertical", command=txt.yview)
            scr.pack(side="right", fill="y")
            txt.configure(yscrollcommand=scr.set)
            txt.insert("1.0", "\n".join(lines))
            txt.configure(state="disabled")
        except Exception as exc:  # noqa: BLE001
            self._gh_set_msg("审计查看失败: " + repr(exc))

    # ------------------------------------------------------------------
    # 工具方法
    # ------------------------------------------------------------------
    def _gh_set_msg(self, msg: str) -> None:
        try:
            self._gh_ingest_msg.configure(text=msg)
        except Exception:  # noqa: BLE001
            pass

    def _gh_cfg_msg(self, msg: str) -> None:
        try:
            self._gh_index_count.configure(text=msg)
        except Exception:  # noqa: BLE001
            pass

    def _gh_after_gui(self, fn) -> None:
        try:
            self._gh_ingest_tab.after(0, fn)
        except Exception:  # noqa: BLE001
            fn()

    def _audit_ok(self, action: str, repo: str = "") -> None:
        _audit(action, repo=repo, result="ok")

    @staticmethod
    def _gh_client_enabled() -> bool:
        return _ingest_enabled()