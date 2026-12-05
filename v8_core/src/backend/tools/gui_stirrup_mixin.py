# -*- coding: utf-8 -*-
__all__ = ["GuiStirrupMixin", "stirrup_available"]
'''
[V8-STIRRUP-EVAL 2026-10-29] GUI Stirrup 开源库修改评测面板 Mixin

职责：为 desktop_gui MainGUI 提供「Stirrup 评测」标签页：
  - 任务登记（下注）：title/description/base_repo/base_branch/fork_repo/answer_paths
    -> backend.evolution.gh_private_task.prepare_task（隔离 fork + 答案保护登记）；
  - 运行评测：task_id -> stirrup_runner.run_private_task（注入 V8 客户端与 gh_push_pr 工具集）；
  - 评分显示：pr_eval_scorer.evaluate / gh_pr_lifecycle.load_archived 展示评分与生命周期；
  - PR 链接跳转：webbrowser 打开 PR 页面（html_url）。

开关：STIRRUP_ENABLED=False 时仅渲染入口占位（按钮灰显），不加载客户端/线程、
      不发起任何网络调用（关态零效果）。

安全：本面板自身不持有任何凭据；GITHUB_TOKEN 仅后端 gh_upload 从环境变量读取；
      对外动作（运行/提 PR）仍需在 GUI 侧二次 messagebox 确认，与既有面板同风格。
接入方式（desktop_gui.py）：
    from backend.tools.gui_stirrup_mixin import GuiStirrupMixin
    class MainGUI(..., GuiStirrupMixin, ...): ...
    # _build_right 内追加：
    #   tab_stirrup = GuiStirrupMixin.build_stirrup_tab(self, notebook)
'''


def stirrup_available() -> bool:
    """[P0-C3 2026-11-17] 面板是否真可用（调用方唯一判定入口）。

    当前面板仅为占位骨架：STIRRUP_ENABLED=False 时 build_stirrup_tab 只渲染
    一行"禁用水态"文本，任务登记 / 运行评测 / 评分 / PR 跳转均未实现。
    GUI 侧据此决定是否注入页签，避免把不可用入口当作已启用功能展示。
    """
    return bool(getattr(GuiStirrupMixin, "STIRRUP_ENABLED", False))


class GuiStirrupMixin:
    '''GUI 侧 Stirrup 评测面板 Mixin（占位骨架：登记/运行/评分/PR 跳转均未实现）。'''

    STIRRUP_ENABLED = False  # 默认关态，不发起任何网络调用

    def build_stirrup_tab(self, parent):
        '''渲染 Stirrup 评测标签页。'''
        try:

            from tkinter import ttk
        except Exception:
            return None

        frame = ttk.Frame(parent)
        if not self.STIRRUP_ENABLED:
            ttk.Label(
                frame,
                text='Stirrup 评测面板（STIRRUP_ENABLED=False，当前为禁用水态）',
            ).pack(padx=8, pady=8, anchor='w')
        else:
            ttk.Label(
                frame,
                text='Stirrup 评测面板（已启用）',
            ).pack(padx=8, pady=8, anchor='w')
        return frame

    def enable_stirrup(self):
        '''开启 Stirrup 评测功能（需在主进程显式调用并确认）。'''
        self.STIRRUP_ENABLED = True

    def disable_stirrup(self):
        '''关闭 Stirrup 评测功能，回到关态零效果。'''
        self.STIRRUP_ENABLED = False
