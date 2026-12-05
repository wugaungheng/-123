"""IRE-AGI V8 桌面端 GUI（薄壳）。

P2-1（2026-10-17）：本文件按职责拆分——模块级常量/工具函数与 EvolutionEngineV2 迁至
desktop_gui_parts/common.py；MainGUI 按 Tab/职责抽为 6 个 mixin（Chat/Evo/Auto/Defense/Chain/Misc）。
本文件保留薄壳：import 兼容、MainGUI 类定义、核心方法（构造/布局/模型管理/API Key 管理/下载）
与入口 main 区。对外符号与 import 路径不变，依赖方不受影响。
"""

from __future__ import annotations

from desktop_gui_parts.common import *  # noqa: F401,F403
from desktop_gui_parts.gui_chat_mixin import ChatTabMixin
from desktop_gui_parts.gui_evo_mixin import EvoTabMixin
from desktop_gui_parts.gui_auto_mixin import AutoTabMixin
from desktop_gui_parts.gui_defense_mixin import DefenseTabMixin
from desktop_gui_parts.gui_chain_mixin import ChainTabMixin
from desktop_gui_parts.gui_rsi_vis_mixin import RsiVisMixin  # P6-HUD 主屏 RSI 黑盒可视化
from desktop_gui_parts.gui_sandbox_monitor import SandboxMonitorMixin  # V8 沙箱只读监控（2026-10-22）
# [V8-TRACE-REBUILD-20261025] SandboxTraceMixin 实现内联本文件（desktop_gui_parts 目录受写入保护，见下方类定义）
from desktop_gui_parts.gui_misc_mixin import MiscMixin
from backend.tools.gui_capability_refresh_mixin import GuiCapabilityRefreshMixin  # P2-DYNSYNC 能力面板动态化（2026-10-24）
from backend.tools.gui_github_ingest_mixin import GuiGithubIngestMixin  # V8-GITHUB-INGEST-STEP2（2026-10-29）
from backend.tools.gui_stirrup_mixin import (  # V8-STIRRUP-EVAL（2026-10-29）阶段1.5 Stirrup 评测面板
    GuiStirrupMixin, stirrup_available)


# ======================================================================
# [P1/P2-TTS-20261025] 文字语音播报 + 语音对话闭环（内联主程序）
# 背景：desktop_gui_parts 目录受写入保护（新增/修改文件不落盘），本 Mixin 与
# SandboxTraceMixin 同先例内联于 desktop_gui.py，置于继承链最前以覆盖
# ChatTabMixin / MiscMixin 的钩子：
#   _finish_chat          助手回复完成后自动 TTS 播报（仅完整回复；历史回放/打字机不播）
#   _voice_result         录音转写成功且"自动发送"开启 → 自动触发发送（说话→回复→播报闭环）
#   _toggle_voice_input   开始/停止录音前先 stop() 打断正在播报的语音（human-in-loop）
#   _build_chat_tab       状态栏右侧加 播报开关/自动发送开关/状态文本 + Ctrl+Shift+T
# 引擎：backend/tools/tts_engine.py（单播报线程+队列；edge-tts 主力，SAPI5 兜底）。
class TtsSpeakMixin:
    """TTS 播报与语音对话闭环（内联主程序）。"""

    # ---- 惰性初始化（MainGUI.__init__ 不调用 super().__init__，故不用 __init__ 钩子） ----
    def _tts_ensure_vars(self):
        if getattr(self, "_tts_vars_ready", False):
            return
        self._tts = None
        self._tts_enabled_var = tk.BooleanVar(self.root, value=bool(getattr(config, "TTS_ENABLE", True)))
        self._voice_auto_send_var = tk.BooleanVar(self.root, value=bool(getattr(config, "VOICE_LOOP_ENABLE", True)))
        self._voice_loop_var = tk.BooleanVar(self.root, value=False)
        self._voice_loop_on = False
        self._voice_loop_wake = None
        self._voice_loop_thread = None
        self._tts_status_var = tk.StringVar(self.root, value="🔊 就绪")
        self._tts_vars_ready = True

    def _tts_engine(self):
        """懒加载 TTS 引擎（首次 speak / 开关操作时创建并启动）。"""
        self._tts_ensure_vars()
        if self._tts is None:
            try:
                from backend.tools.tts_engine import TTSEngine
                self._tts = TTSEngine(on_state=self._tts_on_state)
                self._tts.set_enabled(self._tts_enabled_var.get())
                self._tts.start()
                self._tts_status_var.set("🔊 就绪")
            except Exception as e:  # noqa: BLE001
                self._log_diag("tts engine init error: " + repr(e))
                self._tts_status_var.set("🔊 引擎错误")
        return self._tts

    def _tts_on_state(self, state):
        """后台线程状态回调 → 主线程更新状态栏（跨线程安全）。"""
        try:
            self.root.after(0, lambda: self._tts_status_var.set(str(state)))
        except Exception:  # noqa: BLE001
            pass

    def _toggle_tts_enabled(self):
        """播报开关（按钮 / Ctrl+Shift+T）。

        2026-10-29 修复：Tk Checkbutton 真实点击时先翻转 variable 再回调
        command，原实现 `not self._tts_enabled_var.get()` 会把翻转后的值再取
        反，导致"点关闭=重新开启"，开关永远无效。现改为以引擎当前状态取反，
        不依赖回调时序：点击一次关闭、再点开启，行为稳定。
        """
        eng = self._tts_engine()
        if eng is None:
            return
        eng.set_enabled(not eng.is_enabled())
        self._tts_enabled_var.set(eng.is_enabled())

    def _busy_ph_tick(self):
        """CUT_THINK_CHAIN_20261029：剪掉思维链占位滚动（覆盖 gui_chat_mixin）。

        原实现每 10s 把占位行更新为「思维链 N 字符 · 模型思考中，已等待 X 秒」，
        用户在界面上看不到思维链正文、只见计数不停往下跑。现改为：心跳只执行
        一次，把占位行静态化为「思考中…」，不再安排后续滚动；thinking 数据仍
        完整保留在消息记录里，任务收尾由 _finish_chat 统一清理占位。
        """
        self._busy_ph_job = None
        if not getattr(self, "_busy", False):
            return
        try:
            _ps = getattr(self, "_busy_ph_start", None)
            _pe = getattr(self, "_busy_ph_end", None)
            if not _ps or not _pe:
                # 占位尚未建立（异常兜底路径），也绝不再起心跳滚动
                return
            self.chat_text.config(state="normal")
            self.chat_text.delete(_ps, _pe)
            self.chat_text.insert(_ps, "思考中…\n", "ai")
            self.chat_text.tag_add("busy_ph", _ps, self.chat_text.index(_ps + " lineend"))
            self._busy_ph_end = self.chat_text.index(_ps + " lineend")
            self.chat_text.see("end")
            self.chat_text.config(state="disabled")
        except Exception:  # noqa: BLE001
            return
        # 不排下一轮心跳：占位行静止，等待 _finish_chat 清理

    def _build_chat_tab(self, parent: ttk.Frame):
        super()._build_chat_tab(parent)
        self._tts_ensure_vars()
        try:
            _bar = getattr(self, "status_bar", None)
            if _bar is not None:
                _ctrl = ttk.Frame(_bar, style="Right.TFrame")
                _ctrl.pack(side="right")
                ttk.Checkbutton(_ctrl, text="🔊 播报", variable=self._tts_enabled_var,
                                command=self._toggle_tts_enabled).pack(side="left")
                ttk.Checkbutton(_ctrl, text="🎤 自动发", variable=self._voice_auto_send_var).pack(side="left")
                ttk.Checkbutton(_ctrl, text="🎤 连续", variable=self._voice_loop_var,
                                command=self._toggle_voice_loop).pack(side="left")
                ttk.Label(_ctrl, textvariable=self._tts_status_var,
                          font=("Segoe UI", 8), foreground=ACCENT).pack(side="left", padx=(4, 2))
            self.root.bind("<Control-Shift-T>", lambda e: self._toggle_tts_enabled())
        except Exception as e:  # noqa: BLE001
            self._log_diag("tts status bar error: " + repr(e))

    def _finish_chat(self, reply: str, tool_logs: list, exc, meta=None):
        super()._finish_chat(reply, tool_logs, exc, meta)
        # 播报条件：正常完成（无异常）+ 开关开启 + 内容非空；取消/失败不播
        if exc is None and reply and str(reply).strip() and self._tts_enabled_var.get():
            try:
                self._tts_engine().speak(reply)
            except Exception as e:  # noqa: BLE001
                self._log_diag("tts speak error: " + repr(e))

    def _voice_result(self, ok: bool, text: str):
        self._tts_ensure_vars()
        super()._voice_result(ok, text)
        # 语音对话闭环：识别成功 + 自动发送开关开启 + 内容非空 → 自动触发发送
        if ok and text and str(text).strip() and self._voice_auto_send_var.get():
            try:
                self.root.after(0, self._on_send)
            except Exception as e:  # noqa: BLE001
                self._log_diag("voice auto send error: " + repr(e))

    def _toggle_voice_input(self):
        # 尊重 human-in-loop：录音相关操作前先打断正在播报的语音
        if getattr(self, "_tts", None) is not None:
            try:
                self._tts.stop()
            except Exception:  # noqa: BLE001
                pass
        # 手动录音与连续聆听互斥（2026-10-26 桌面同步）：先关闭连续聆听
        if getattr(self, "_voice_loop_on", False):
            self._voice_loop_on = False
            try:
                if self._voice_loop_wake is not None:
                    self._voice_loop_wake.set()
            except Exception:  # noqa: BLE001
                pass
            try:
                self._voice_loop_var.set(False)
            except Exception:  # noqa: BLE001
                pass
        super()._toggle_voice_input()

    # =====================================================================
    # 连续聆听（VAD 自动语音识别）—— 2026-10-26 桌面端同步手机端连续语音能力
    # 后台线程 pyaudio 16k 立体声；RMS 双阈值（起音 0.05 / 保持 0.025），
    # 静音 1.0s 结束一段 → 后台转写（增强参数）→ _voice_result 自动发送闭环。
    # 内联原因：desktop_gui_parts 目录受写入保护（修改不落盘），同 SandboxTraceMixin。
    # =====================================================================
    def _toggle_voice_loop(self):
        """连续聆听开关：开启=VAD 自动聆听；关闭=停止线程并丢弃未完成段"""
        if self._voice_loop_on:
            self._voice_loop_on = False
            try:
                self._voice_loop_var.set(False)
            except Exception:  # noqa: BLE001
                pass
            try:
                if self._voice_loop_wake is not None:
                    self._voice_loop_wake.set()
            except Exception:  # noqa: BLE001
                pass
            self._append_sys("连续聆听已关闭")
            return
        # 开启前先打断正在播报的语音（human-in-loop）
        if getattr(self, "_tts", None) is not None:
            try:
                self._tts.stop()
            except Exception:  # noqa: BLE001
                pass
        # 与手动录音互斥：手动 🎤 录音中先停
        if getattr(self, "_recording", False):
            self._recording = False
        self._voice_loop_on = True
        self._voice_loop_var.set(True)
        self._voice_loop_wake = threading.Event()
        self._voice_loop_frames = []
        t = threading.Thread(target=self._voice_loop_worker, daemon=True)
        self._voice_loop_thread = t
        t.start()
        self._append_sys("连续聆听已开启：请说话（静音 1s 自动识别发送）")

    def _voice_loop_worker(self):
        """后台线程：VAD 连续聆听循环（pyaudio 16k 立体声，RMS 双阈值）"""
        import pyaudio
        import struct
        p = None
        stream = None
        try:
            p = pyaudio.PyAudio()
            try:
                stream = p.open(format=pyaudio.paInt16, channels=2, rate=16000,
                                input=True, frames_per_buffer=1024,
                                input_device_index=None)
            except Exception:  # noqa: BLE001
                dev_idx = self._find_input_device(p)
                if dev_idx is None:
                    raise RuntimeError("未找到可用麦克风输入设备")
                stream = p.open(format=pyaudio.paInt16, channels=2, rate=16000,
                                input=True, frames_per_buffer=1024,
                                input_device_index=dev_idx)
            VAD_START = 0.05    # 起音阈值（明确开口，防噪声/呼吸误触发）
            VAD_KEEP = 0.025    # 保持阈值（已起音后允许的轻微波动）
            SPEECH_SEC = 0.20   # 起音持续 0.2s 判定为开口（减少句首丢失）
            SILENCE_SEC = 1.00  # 静音持续 1.0s 结束一段
            speech_start = None
            silence_start = None
            frames = []
            while self._voice_loop_on:
                try:
                    chunk = stream.read(1024, exception_on_overflow=False)
                except Exception:  # noqa: BLE001
                    self._voice_loop_wake.wait(0.05)
                    continue
                if not chunk or len(chunk) < 2048:
                    continue
                smp = struct.unpack(f"<{len(chunk)//2}h", chunk)
                ssum = 0.0
                for s in smp:
                    ssum += (s / 32768.0) ** 2
                rms = (ssum / len(smp)) ** 0.5
                if frames:
                    # 录音保持阶段：低于保持阈值开始静音计时
                    if rms >= VAD_KEEP:
                        silence_start = None
                    else:
                        if silence_start is None:
                            silence_start = time.time()
                        elif (time.time() - silence_start) >= SILENCE_SEC:
                            seg = list(frames)
                            frames = []
                            speech_start = None
                            silence_start = None
                            if seg:
                                self.root.after(
                                    0, lambda: self._append_sys("连续聆听：识别中…"))
                                threading.Thread(
                                    target=self._voice_loop_transcribe,
                                    args=(seg,), daemon=True).start()
                else:
                    # 待命阶段：仅起音高阈值才认定开口（噪声/呼吸不再误触发）
                    if rms >= VAD_START:
                        if speech_start is None:
                            speech_start = time.time()
                        elif (time.time() - speech_start) >= SPEECH_SEC:
                            # 起音 → 打断 TTS 播报（互斥，防回声）并开始收集
                            if getattr(self, "_tts", None) is not None:
                                try:
                                    self._tts.stop()
                                except Exception:  # noqa: BLE001
                                    pass
                            frames = [chunk]
                            speech_start = None
                            silence_start = None
                            self.root.after(
                                0, lambda: self._append_sys("连续聆听：聆听中…（静音 1s 自动识别）"))
                    else:
                        speech_start = None
                self._voice_loop_wake.wait(0.02)
        except Exception as e:  # noqa: BLE001
            self._voice_loop_on = False
            try:
                self._voice_loop_var.set(False)
            except Exception:  # noqa: BLE001
                pass
            try:
                self.root.after(0, lambda: self._append_sys(f"连续聆听异常: {e}"))
            except Exception:  # noqa: BLE001
                pass
        finally:
            try:
                if stream:
                    stream.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                if p:
                    p.terminate()
            except Exception:  # noqa: BLE001
                pass
            self._voice_loop_on = False
            try:
                self._voice_loop_var.set(False)
            except Exception:  # noqa: BLE001
                pass

    def _voice_loop_transcribe(self, frames):
        """后台：连续聆听段转写（复用增益 + faster-whisper 增强参数）"""
        try:
            text = self._transcribe_pcm_frames(frames)
        except Exception as e:  # noqa: BLE001
            self.root.after(0, lambda: self._voice_result(False, f"语音识别失败: {e}"))
            return
        self.root.after(0, lambda: self._voice_result(True, text))

    def _transcribe_pcm_frames(self, frames):
        """后台：16k int16 帧列表 → 立体声转单声道+增益 → faster-whisper 转写。

        识别质量修复（2026-10-26）：转写参数与后端 /api/asr 同步加固——
        temperature=0.0 / condition_on_previous_text=False /
        compression_ratio_threshold=2.4 / log_prob_threshold=-1.0 /
        no_speech_threshold=0.6 / vad_parameters(min_silence_duration_ms=300)。
        """
        import struct
        all_data = b"".join(frames)
        if len(all_data) < 3200:
            return ""
        # 立体声 → 单声道 + 增益补偿（Windows 麦克风电平偏低）
        samples = struct.unpack(f"<{len(all_data)//2}h", all_data)
        mono = []
        gain = 15
        for i in range(0, len(samples) - 1, 2):
            s = (samples[i] + samples[i + 1]) // 2
            s = min(max(s * gain, -32768), 32767)
            mono.append(s)
        pcm = struct.pack(f"<{len(mono)}h", *mono)
        import numpy as np
        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        model = self._get_voice_model()
        segments, _info = model.transcribe(
            audio, language="zh", beam_size=5, vad_filter=True,
            temperature=0.0, condition_on_previous_text=False,
            compression_ratio_threshold=2.4,
            log_prob_threshold=-1.0,
            no_speech_threshold=0.6,
            vad_parameters={"min_silence_duration_ms": 300},
            initial_prompt="以下是一段中文语音，请只听写用户说的话，不要添加任何解释或补充。")
        return "".join(seg.text for seg in segments).strip()


# ======================================================================
# [V8-TRACE-REBUILD-20261025] RSI 沙箱可追溯面板（重建）
# 方案已确认：基于真实数据只读面板，不写数据。desktop_gui_parts 目录受写入
# 保护（新增/修改文件不落盘），故实现内联本主程序文件。
# 数据源（全部真实文件，缺失时显示占位，不编造）：
#   memory/evolution/entropy_iter_trace.jsonl        —— 迭代痕迹
#   memory/evolution/sc_trace.jsonl                  —— 认知熵轨迹
#   sandbox/v8_code_sandbox/proposal_apply.jsonl     —— 提案应用记录
# 5s 周期刷新（root.after 自续），刷新只读不干扰数据源。
class SandboxTraceMixin:
    """RSI 沙箱可追溯（独立 Tab，5s 周期刷新，只读展示真实 trace 数据）。"""

    _TRACE_REFRESH_MS = 5000
    _TRACE_TAIL = 40

    @staticmethod
    def _trace_engine_root():
        """健壮定位工程根：兼容 desktop_gui_parts/ 子模块、内联主程序、pyc 直载。"""
        f = Path(__file__).resolve()
        if f.name.endswith(".pyc") and f.parent.name == "__pycache__":
            f = f.parent.parent  # __pycache__ -> 所在模块目录
            if f.name == "desktop_gui_parts":
                f = f.parent
            return f
        if f.parent.name == "desktop_gui_parts":
            return f.parent.parent
        return f.parent

    def _trace_read_tail(self, rel, n):
        """读取工程根下 rel 指向的 jsonl 尾部 n 条 dict；文件缺失/解析失败返回 []。"""
        import json
        p = self._trace_engine_root() / rel
        if not p.exists():
            return []
        try:
            lines = [l for l in p.read_text(encoding="utf-8", errors="ignore").splitlines() if l.strip()]
        except Exception:  # noqa: BLE001
            return []
        out = []
        for ln in lines[-n:]:
            try:
                o = json.loads(ln)
                if isinstance(o, dict):
                    out.append(o)
            except Exception:  # noqa: BLE001
                continue
        return out

    # ---- 格式化（真实字段，缺字段显示 ?，不编造） ----
    @staticmethod
    def _fmt_ts(raw):
        """ISO 字符串或 Unix 浮点 -> 'MM-DD HH:MM:SS'；失败返回原样截断。"""
        import time as _time
        if raw is None:
            return "?"
        s = str(raw).strip()
        if not s:
            return "?"
        try:
            if isinstance(raw, (int, float)):
                return _time.strftime("%m-%d %H:%M:%S", _time.localtime(float(raw)))
            if "T" in s and len(s) >= 19:
                return s[5:19].replace("T", " ")
            if len(s) >= 16 and s[4] == "-":
                return s[5:16]
            return s[:19]
        except Exception:  # noqa: BLE001
            return s[:19]

    @staticmethod
    def _fmt_iter(o):
        ts = SandboxTraceMixin._fmt_ts(o.get("ts"))
        state_key = o.get("state_key") or "?"
        sc_b = o.get("sc_before")
        sc_a = o.get("sc_after")
        if isinstance(sc_b, (int, float)) and isinstance(sc_a, (int, float)):
            sc_s = f"{sc_b:.4f}->{sc_a:.4f}"
        elif isinstance(sc_b, (int, float)):
            sc_s = f"{sc_b:.4f}->?"
        else:
            sc_s = "?"
        reason = o.get("reason") or "?"
        decision = o.get("decision") or o.get("verdict") or o.get("round_status") or "?"
        patches = o.get("deployed_patch_ids")
        dep = f" | patches={len(patches)}" if isinstance(patches, list) else ""
        return f"{ts} | {state_key} | sc {sc_s} | {reason} | decision={decision}{dep}"

    @staticmethod
    def _fmt_sc(o):
        raw_ts = o.get("ts") if o.get("ts") is not None else o.get("time")
        ts = SandboxTraceMixin._fmt_ts(raw_ts)
        stage = o.get("stage") or "?"
        epoch = o.get("epoch") if o.get("epoch") is not None else "?"
        sc = o.get("S_c") if o.get("S_c") is not None else o.get("sc")
        sc_s = f"{sc:.4f}" if isinstance(sc, (int, float)) else str(sc or "?")
        src = o.get("source") or o.get("channel") or o.get("state") or ""
        return f"{ts} | stage={stage} epoch={epoch} | S_c={sc_s}" + (f" | {src}" if src else "")

    @staticmethod
    def _fmt_prop(o):
        ts = SandboxTraceMixin._fmt_ts(o.get("ts"))
        pid = o.get("patch_id") or "?"
        target = o.get("target") or "?"
        decision = o.get("decision") if o.get("decision") is not None else "?"
        applied = o.get("applied")
        applied_s = "applied" if applied else ("denied" if applied is False else "?")
        extra = o.get("basis") or o.get("error") or ""
        return f"{ts} | {pid} | {target} | {decision}/{applied_s}" + (f" | {extra}" if extra else "")

    def _render_trace(self, text_widget, rows, fmt, empty_hint):
        """把 rows 渲染进只读 Text；空列表显示真实占位。"""
        text_widget.configure(state="normal")
        text_widget.delete("1.0", "end")
        if not rows:
            text_widget.insert("end", empty_hint + "\n")
        else:
            for r in rows:
                line = fmt(r)
                text_widget.insert("end", line + "\n")
        text_widget.configure(state="disabled")

    # ---- 构建面板 ----
    def _build_sandbox_trace_tab(self, parent):
        """Tab「RSI 沙箱可追溯」：迭代痕迹 / 认知熵轨迹 / 提案应用记录（只读）。"""
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_columnconfigure(1, weight=1)
        parent.grid_rowconfigure(1, weight=1)
        parent.grid_rowconfigure(2, weight=1)

        self.trace_status_label = tk.Label(
            parent, text="追溯数据: 只读轮询中（5s）…", font=("Microsoft YaHei UI", 9, "bold"),
            fg="#B45309", bg=BG, justify="left", anchor="w")
        self.trace_status_label.grid(row=0, column=0, columnspan=2, sticky="ew", padx=4, pady=(4, 2))

        # 左：迭代痕迹（entropy_iter_trace.jsonl）
        box1 = ttk.LabelFrame(parent, text=" 迭代痕迹（entropy_iter_trace.jsonl 尾部） ", padding=3)
        box1.grid(row=1, column=0, sticky="nsew", padx=(4, 2), pady=(2, 4))
        box1.grid_rowconfigure(0, weight=1)
        box1.grid_columnconfigure(0, weight=1)
        self.trace_iter_text = tk.Text(box1, height=9, font=("Microsoft YaHei UI", 8),
                                       fg="#1E293B", bg=BG, relief="flat", state="disabled",
                                       wrap="char", padx=4, pady=2)
        self.trace_iter_text.grid(row=0, column=0, sticky="nsew")
        s1 = ttk.Scrollbar(box1, command=self.trace_iter_text.yview)
        s1.grid(row=0, column=1, sticky="ns")
        self.trace_iter_text.configure(yscrollcommand=s1.set)

        # 右：认知熵轨迹（sc_trace.jsonl）
        box2 = ttk.LabelFrame(parent, text=" 认知熵轨迹（sc_trace.jsonl 尾部） ", padding=3)
        box2.grid(row=1, column=1, sticky="nsew", padx=(2, 4), pady=(2, 4))
        box2.grid_rowconfigure(0, weight=1)
        box2.grid_columnconfigure(0, weight=1)
        self.trace_sc_text = tk.Text(box2, height=9, font=("Microsoft YaHei UI", 8),
                                     fg="#1E293B", bg=BG, relief="flat", state="disabled",
                                     wrap="char", padx=4, pady=2)
        self.trace_sc_text.grid(row=0, column=0, sticky="nsew")
        s2 = ttk.Scrollbar(box2, command=self.trace_sc_text.yview)
        s2.grid(row=0, column=1, sticky="ns")
        self.trace_sc_text.configure(yscrollcommand=s2.set)

        # 下：提案应用记录（proposal_apply.jsonl，跨两列）
        box3 = ttk.LabelFrame(parent, text=" 提案应用记录（proposal_apply.jsonl 尾部） ", padding=3)
        box3.grid(row=2, column=0, columnspan=2, sticky="nsew", padx=4, pady=(2, 4))
        box3.grid_rowconfigure(0, weight=1)
        box3.grid_columnconfigure(0, weight=1)
        self.trace_prop_text = tk.Text(box3, height=7, font=("Microsoft YaHei UI", 8),
                                       fg="#1E293B", bg=BG, relief="flat", state="disabled",
                                       wrap="char", padx=4, pady=2)
        self.trace_prop_text.grid(row=0, column=0, sticky="nsew")
        s3 = ttk.Scrollbar(box3, command=self.trace_prop_text.yview)
        s3.grid(row=0, column=1, sticky="ns")
        self.trace_prop_text.configure(yscrollcommand=s3.set)

        # 首次刷新 + 周期轮询（5s，自续 after，不依赖其它 Tab）
        self._refresh_sandbox_trace_once()
        self.root.after(self._TRACE_REFRESH_MS, self._sandbox_trace_tick)

    def _sandbox_trace_tick(self):
        try:
            self._refresh_sandbox_trace_once()
        except Exception:  # noqa: BLE001 —— 只读监控失败静默，不影响主界面
            pass
        try:
            self.root.after(self._TRACE_REFRESH_MS, self._sandbox_trace_tick)
        except Exception:  # noqa: BLE001
            pass

    def _refresh_sandbox_trace_once(self):
        """读三个真实数据源尾部并渲染；缺失数据源显示占位（不编造）。"""
        iter_rows = self._trace_read_tail("memory/evolution/entropy_iter_trace.jsonl", self._TRACE_TAIL)
        sc_rows = self._trace_read_tail("memory/evolution/sc_trace.jsonl", 20)
        prop_rows = self._trace_read_tail("sandbox/v8_code_sandbox/proposal_apply.jsonl", 20)

        self._render_trace(self.trace_iter_text, iter_rows, self._fmt_iter,
                           "（暂无可追溯记录：entropy_iter_trace.jsonl 缺失或为空，等待数据写入）")
        self._render_trace(self.trace_sc_text, sc_rows, self._fmt_sc,
                           "（暂无可追溯记录：sc_trace.jsonl 缺失或为空，等待数据写入）")
        self._render_trace(self.trace_prop_text, prop_rows, self._fmt_prop,
                           "（暂无可追溯记录：proposal_apply.jsonl 缺失或为空，等待数据写入）")

        self.trace_status_label.configure(
            text=f"追溯数据: 只读轮询中（5s）| iter={len(iter_rows)} | sc={len(sc_rows)} | prop={len(prop_rows)}")


class MainGUI(TtsSpeakMixin, ChatTabMixin, EvoTabMixin, AutoTabMixin, DefenseTabMixin,
              ChainTabMixin, RsiVisMixin, SandboxMonitorMixin, SandboxTraceMixin, GuiCapabilityRefreshMixin, MiscMixin,
              GuiGithubIngestMixin, GuiStirrupMixin):
    """GUI 主程序薄壳（P2-1）：核心方法 + 类属性，Tab/职责方法由各 mixin 提供。"""

    def __init__(self, root: tk.Tk):
        self.root = root
        # ── [P0-2/WGH] 启动自检：打印实际生效的 WGH 闸门开关值，避免静默 fallback。
        #    pythonw 无控制台时走 _log_diag（diag 日志落盘）+ logging，确保可查证。
        try:
            _wgh_main = bool(getattr(config, "WGH_MAIN_SIDE_LOOP_ENABLED", False))
            _wgh_sub = bool(getattr(config, "WGH_SUBSYSTEM_LOOP_ENABLED", False))
            _wgh_sched = bool(getattr(config, "WGH_SCHEDULER_ENABLED", True))
            _wgh_selfcheck = (f"[WGH-SELFCHECK] WGH_MAIN_SIDE_LOOP_ENABLED={_wgh_main} "
                              f"WGH_SUBSYSTEM_LOOP_ENABLED={_wgh_sub} "
                              f"WGH_SCHEDULER_ENABLED={_wgh_sched}")
            print(_wgh_selfcheck)
            self._log_diag(_wgh_selfcheck)
            try:
                import logging as _lg
                _lg.getLogger("wgh.gate").info("%s", _wgh_selfcheck)
            except Exception:  # noqa: BLE001
                pass
        except Exception as _wgh_exc:  # noqa: BLE001
            self._log_diag("WGH selfcheck error: " + repr(_wgh_exc))
        # ── [P3-CROSS-SESSION-LADDER] GUI 启动注入：自动加载历史成功写回清单与
        #    能力清单（新增技能/元学习参数/回流记忆），生成演化上下文供探索模块
        #    继承；仅打印+内存持有，失败不阻断 GUI 启动。 ──
        self.evolution_context: str = ""
        try:
            from backend.tools.evolution_ladder import boot_injection
            _boot = boot_injection(trigger="gui_boot", dry_run=False)
            self.evolution_context = _boot["injected_context"]
            print("[P3-LADDER] GUI 启动注入完成: 当前阶梯 "
                  + str(_boot["ladder"]["current_level_key"])
                  + " (level=" + str(_boot["ladder"]["current_level"]) + ")")
        except Exception as _lad_exc:  # noqa: BLE001
            self._log_diag("P3 ladder boot inject error: " + repr(_lad_exc))
        # ── 修复停止键（线程调度根治）：主线程注册 ChatFinish 事件回调。
        #    _chat_worker 工作线程禁止直接 root.after 调度收尾（线程不安全，
        #    取消/异常路径回调可能丢失导致 _finish_chat 不执行、按钮不复位）；
        #    统一 event_generate 投递事件、由主线程 bind 回调执行 _finish_chat。
        try:
            self.root.bind("<<ChatFinish>>", self._on_chat_finish_event)
        except Exception as _bexc:  # noqa: BLE001
            self._log_diag("stopkey fix: bind ChatFinish error: " + repr(_bexc))
        self.llm = LocalLLM()
        # 任务3：子代理系统必须早于 registry 初始化，subagent 工具需要 app_ref
        self.subagent_manager = SubAgentManager(self)
        self.subagent_bus = SubAgentBus()
        self.core = CognitiveCore(self.llm, build_default_registry(self))
        # ── 修复停止键：GUI 进程内直调 core.chat 不走 HTTP，故把取消事件显式注入核心。
        #    与 server.py /api/chat/stop 共用同一个 _TASK_CANCEL_EVT（而非 GUI 本地 self._cancel），
        #    使 cognitive 侧所有 cancel_event.is_set() 检查点通电：
        #    LLM 生成重试检查(L4408/L4433)、物理实验 _stop_requested()、code_exec 全局取消事件挂载。
        try:
            self.core.cancel_event = _api_server._TASK_CANCEL_EVT
            self._log_diag(
                f"stopkey fix: core.cancel_event => _TASK_CANCEL_EVT "
                f"id={id(self.core.cancel_event)})")
        except Exception as _ce_exc:  # noqa: BLE001
            self._log_diag("stopkey fix: cancel_event inject error: " + repr(_ce_exc))
        # ── 修复停止键（API 后端）：同一共享取消事件注入 LocalLLM，
        #    使 _stream_api（SSE 循环）/ _generate_api（分块读取）可被中断。
        try:
            self.llm.set_cancel_event(_api_server._TASK_CANCEL_EVT)
            self._log_diag(
                f"stopkey fix: llm.cancel_event => _TASK_CANCEL_EVT "
                f"id={id(self.llm.cancel_event)})")
        except Exception as _le_exc:  # noqa: BLE001
            self._log_diag("stopkey fix: llm cancel_event inject error: " + repr(_le_exc))
        # ── 原生免疫层：动态裁决接线（原 GUI 批准弹窗已物理下线，approver 为纯逻辑回调）──
        try:
            if getattr(self.core, "immune", None) is not None:
                self.core.immune.set_approver(self._immune_gui_approver)
        except Exception:  # noqa: BLE001
            pass
        # ── 行为级紧急制动：自我监测（进程爆发繁殖 / 危险动作 / 键鼠扰动风暴 /
        #    递归自执行），命中即挂起失控进程 + 写 STOP_AUTOMATION 旗标 +
        #    WGH 动态复判自动恢复或继续锁存，无人工介入 ──
        try:
            from backend.security.emergency_brake import install_on_registry
            self._brake = install_on_registry(self.core.tools, PROJECT_ROOT)
            self._log_diag("emergency brake started (enabled="
                           + str(self._brake.status().get("enabled")) + ")")
        except Exception as _bk_exc:  # noqa: BLE001
            self._brake = None
            self._log_diag("emergency brake start error: " + repr(_bk_exc))
        # ── 本体完整性守卫：外部进程修改核心本体（源码/技能库/知识图谱/安全配置）
        #    第一时间自动吸收为新基线并写审计（原人工弹窗已下线）──
        try:
            from backend.security.integrity_guard import IntegrityGuard
            self._guard = IntegrityGuard(PROJECT_ROOT)
            self._guard.set_approver(self._integrity_gui_approver)
            # 2026-09-11 修复：首轮轮询必须等主循环就绪后再跑。此前在 __init__
            # 内直接 start()，守卫线程常抢在主线程进入 mainloop 前完成首轮比对，
            # approver 回调抛异常时的兜底（原 root.after 投递逻辑已删除），
            # 表现为"启动期外部改动无弹窗、直接静默还原"。
            self.root.after(3000, self._start_integrity_guard)
            self._log_diag("integrity guard armed (deferred 3s, enabled="
                           + str(self._guard.enabled) + ")")
        except Exception as _ig_exc:  # noqa: BLE001
            self._guard = None
            self._log_diag("integrity guard start error: " + repr(_ig_exc))
        # [RSI-AUTOLOOP-CLOSEDLOOP 2026-11-14] 启动即拉起 24h 常驻演化循环。
        # 原实现只在「打开 RSI 面板 / 手点跑一轮」时才 boot autoloop，用户看到的就是「跑一轮就停」。
        try:
            self.root.after(4000, self._rsi_autoloop_boot)
            self.root.after(9000, self._rsi_autoloop_watchdog)
        except Exception:  # noqa: BLE001
            pass
        self.evo = EvolutionEngineV2(config.SKILLS_DIR)

        # 任务2：v7 核心能力桥接（与演化监控共用底层引擎，保持前后端分层）
        self.entropy = self.core.entropy
        self.tools = self.core.tools
        self.history = self.core.history
        self.curiosity = CuriosityEngine()
        self.orchestrator = EvolutionOrchestrator()
        self.upgrade = AGIUpgradeManager()
        self.audit = AuditSystem()
        self.self_audit = AGISelfAudit()
        self.self_audit.set_audit_system(self.audit)
        self.suspicion = SuspicionEngine(self)

        # 任务4：v7 能力补齐 —— 工具嵌入 / 系统心跳 / 知识图谱 / 事件监控 / 自动化 / MCTS
        from backend.tools.embedding import ToolEmbeddingManager
        from backend.core.heartbeat import SysConHeartbeat
        from backend.memory.knowledge_graph import KnowledgeGraph
        from backend.core.event_monitor import EventMonitor
        from backend.tools.workflow import AutomationEngine
        from backend.tools.mcts import MCTSPlanner

        self.tool_embedding = ToolEmbeddingManager()
        try:
            self.tool_embedding.initialize_embeddings(
                [t["name"] for t in self.tools.list_tools()])
        except Exception:
            pass
        self.heartbeat = SysConHeartbeat()
        self.heartbeat.start_background_thread(interval=5.0)
        self.knowledge_graph = KnowledgeGraph()
        self.event_monitor = EventMonitor()
        self.automation = AutomationEngine(self)
        # [P3-⑪ 2026-10-07] WGE 独立调度接线：开关开启时注册定期工作流；
        # 开关关闭（WUGUANGHENG_SCHEDULE_ENABLED=False）时不写 workflows.json、
        # 不注册任何调度项，与接线前行为完全一致（一键回滚）。
        try:
            from backend.evolution.wuguangheng_cycle import install_schedule as _wge_install
            _wge_res = _wge_install(
                self.automation,
                int(getattr(config, "WUGUANGHENG_SCHEDULE_INTERVAL", 86400)))
            self._log_diag("wge schedule install: " + repr(_wge_res)[:220])
        except Exception as _wge_exc:  # noqa: BLE001 接线失败不影响 GUI 启动
            self._log_diag("wge schedule install error: " + repr(_wge_exc))
        self.mcts = MCTSPlanner()

        # 任务5：v7 插件系统接线 —— 真实列出 + 执行插件操作
        self.plugin_manager = PluginManager()
        self.plugin_manager.set_context({"app": self, "core": self.core})
        for _pcls in (AutoTrainingPlugin, DataPipelinePlugin, ConsciousnessMonitorPlugin):
            self.plugin_manager.register(_pcls())

        self._cancel = threading.Event()
        self._evo_stop = threading.Event()
        self._auto_evo_running = False
        self._auto_evo_thread = None
        # V7 对齐：好奇心/外部目标队列，自主演化循环第2步优先消费
        self.pending_external_tasks: list[dict] = []
        self._sc_history: list[float] = []
        self._last_entropy_detail: dict = {}
        self._last_sent = ""
        self._busy = False

        root.title("IRE-AGI v8.0 - 高级意识熵 3.0 (武光衡理论)")
        root.geometry("1200x760")
        root.minsize(900, 600)
        root.configure(bg=BG)

        self._build_style()
        self._build_layout()
        # 2026-10-10：启动即刷新「模型（手动加载）」下拉，纳入本地 *.gguf 模型
        # （Ollama 候选 + config 候选 + 本地模型，点选即加载）
        self._refresh_model_combo()
        # 2026-09-03：改为手动加载 LLM（与 V7 一致），启动不再自动绑定模型；
        # 用户在左侧「LLM 引擎」面板下拉选择模型后点「加载 LLM」触发。
        self._refresh_vram()
        self._refresh_status()
        self._bind_keys()
        # 任务6：v7 能力打通 —— MCP 自动启动 + Flask API server 接线（复用 llm/core）
        self._start_background_services()
        # [P2-DYNSYNC-20261024] 能力面板动态化：订阅 capability.refresh 事件 + 周期轮询
        try:
            self.subscribe_capability_refresh()
            self._start_capability_panel_refresh()
            self._log_diag("capability refresh mixin wired (subscribe + 6s tick)")
        except Exception as _cap_exc:  # noqa: BLE001 接线失败不影响 GUI 启动
            self._log_diag("capability refresh wiring error: " + repr(_cap_exc))
        # 阶段3b（2026-09-29）：话题栏在 _build_layout 中构建。栏已就绪（多话题开启）
        # 时：同步话题索引 → 恢复上次话题（切核心桶）→ 渲染该话题历史；
        # 开关关闭时 self.topic_bar 为 None → 完全走原有 legacy 单文件渲染路径，
        # 界面与行为与改造前逐位一致。
        if getattr(self, "topic_bar", None) is not None:
            self._init_topics_on_startup()
        elif self.core.history:
            self.root.after(100, self._load_history_to_chat)

    # 任务6：v7 能力打通 —— 后台服务自动接线（MCP 自动启动 + Flask API daemon）
    def _start_background_services(self) -> None:
        """GUI 初始化完成后自动拉起 browser-use MCP 与 Flask API server。

        - MCP：调用 mcp_client.auto_start_mcp_services（检测 127.0.0.1:8383，
          不可达时先唤醒 WSL Ubuntu（systemd 自启 browser-use 服务，
          端口随之可达），仍不可达再回退无窗口拉起 uv server），
          放 daemon 线程避免阻塞 GUI 初始化。
        - API：以 daemon 线程启动 backend.api.create_app，复用 self.llm /
          self.core，preload_model=False 避免二次加载模型；默认端口被占用时
          自动探测空闲端口并打印实际地址。
        """
        # 1) MCP 自动启动（参考 V7 在工具注册完毕后调用）
        # 0) 对抗免疫层 P0：防御感知编排（幂等单例，随 GUI 启动）
        try:
            from backend.defense.orchestrator import DefenseOrchestrator
            self.defense = DefenseOrchestrator.get_instance(core=self.core)
            self.defense.start()
        except Exception as _df_exc:  # noqa: BLE001
            self.defense = None
            self._log_diag("defense start error: " + repr(_df_exc))

        # P1-4 启动自愈：探测 Ollama 后端并自拉起（后台 daemon 线程）。
        # 仅针对 Ollama 后端路径；失败/跳过只告警（日志 + 状态栏），
        # 不阻塞 GUI 启动，也不改变端口绑定与既有行为。
        try:
            from backend.startup_self_heal import ensure_ollama_ready

            def _ollama_self_heal() -> None:
                try:
                    heal = ensure_ollama_ready()
                    message = heal.get("message", "自愈流程完成（无消息）")
                    self._log_diag("[启动自愈] " + message)
                    print("[启动自愈] " + message)
                    try:
                        self.root.after(0, lambda m=message: self._set_heal_status(m))
                    except Exception:  # noqa: BLE001
                        pass
                except Exception as _heal_exc:  # noqa: BLE001
                    self._log_diag("[启动自愈] 自愈检测异常（不影响启动）: "
                                   + repr(_heal_exc))

            threading.Thread(target=_ollama_self_heal, daemon=True,
                             name="ollama-self-heal").start()
        except Exception as _sh_exc:  # noqa: BLE001
            self._log_diag("[启动自愈] 自愈启动器初始化异常（不影响启动）: "
                           + repr(_sh_exc))

        try:
            threading.Thread(
                target=auto_start_mcp_services, daemon=True,
                name="mcp-auto-start").start()
        except Exception as exc:  # noqa: BLE001
            self._log_diag("mcp auto start error: " + repr(exc))

        # 2) Flask API server（复用 GUI 实例，避免双实例双加载）
        try:
            host = getattr(config, "HOST", "127.0.0.1")
            preferred = int(getattr(config, "PORT", 8738))
            api_port = self._find_free_port(host, preferred)
            app = create_app(llm=self.llm, core=self.core, preload_model=False)

            cert = config.DATA_DIR / "certs" / "server.crt"
            keyf = config.DATA_DIR / "certs" / "server.key"
            ssl_ctx = None
            scheme = "http"
            allow_http = (config.DATA_DIR / "allow_http.flag").exists()
            if (not allow_http) and cert.exists() and keyf.exists():
                ssl_ctx = (str(cert), str(keyf))
                scheme = "https"

            def _serve_api() -> None:
                try:
                    app.run(host=host, port=api_port, debug=False,
                            threaded=True, use_reloader=False,
                            ssl_context=ssl_ctx)
                except Exception as exc:  # noqa: BLE001
                    self._log_diag("api server run error: " + repr(exc))

            threading.Thread(target=_serve_api, daemon=True,
                             name="ire-api-server").start()
            print(f"[API Server] GUI 集成 API 启动于 {scheme}://{host}:{api_port}"
                  "（复用 GUI llm/core，模型后台加载中）")
        except Exception as exc:  # noqa: BLE001
            self._log_diag("api server start error: " + repr(exc))

        # 3) AutomationEngine 调度线程：GUI 启动即恢复持久化 schedules，
        #    到期自动执行工作流（对齐 V7 init_gui 自动启动 run_scheduled）
        try:
            if self.automation.schedules:
                def _auto_sched_loop() -> None:
                    while True:
                        try:
                            self.automation.run_scheduled()
                        except Exception:  # noqa: BLE001
                            pass
                        time.sleep(5)

                threading.Thread(target=_auto_sched_loop, daemon=True,
                                 name="automation-scheduler").start()
                self._log_diag("automation scheduler started (%d schedules)"
                               % len(self.automation.schedules))
        except Exception as exc:  # noqa: BLE001
            self._log_diag("automation scheduler start error: " + repr(exc))

        # 4) 自主演化引擎：GUI 启动自动拉起（勾选开关可关，V7 自动演化体验对齐）
        try:
            self._start_auto_evolution_if_enabled()
        except Exception as exc:  # noqa: BLE001
            self._log_diag("auto evolution autostart error: " + repr(exc))

        # 5) [WGH V8 全面落地 · M5 + F3/F5] WGH 后台每日自检与日常化例行：
        #    smoke T1-T13 + WIE 训练管道 + 蒸馏消费闭环（GUI 启动即后台线程，
        #    结果写 logs/wgh_smoke_latest.json；由 WGH_SMOKE_DAILY_ENABLED 控制）。
        try:
            if getattr(config, "WGH_SMOKE_DAILY_ENABLED", True):
                self._start_wgh_daily_thread()
        except Exception as exc:  # noqa: BLE001
            self._log_diag("wgh daily thread start error: " + repr(exc))

        # 5b) [WGH V8 · 阶段0-B] WGH 常驻目标调度器：会话持久化 + 子任务链 +
        #     自生成队列 + 深链防失控（WGH_SCHEDULER_ENABLED 默认开；新增开关控制）。
        #     消费 data/wgh_goal_queue.jsonl，状态写入 data/wgh_session_state.json，
        #     跨轮（进程重启）从 session_state 恢复上下文继续持续深度辅助。
        try:
            if getattr(config, "WGH_SCHEDULER_ENABLED", True):
                from backend.agents.wgh_goal_generator import WghScheduler

                def _wgh_sched_executor(rec):
                    g = rec.get("goal") or {}
                    if not isinstance(g, dict):
                        g = {"target": str(g)[:120], "description": str(g)[:120]}
                    try:
                        return self.subagent_manager.run_loop(
                            agent_role=str(rec.get("domain") or "file"),
                            goal=g, max_iter=3, guard=False, persist_goal=True)
                    except Exception as exc:  # noqa: BLE001
                        self._log_diag("wgh scheduler run_loop error: " + repr(exc))
                        return {"success": False, "error": str(exc)[:200]}

                self._wgh_scheduler = WghScheduler(
                    executor=_wgh_sched_executor)

                def _wgh_sched_loop() -> None:
                    while True:
                        try:
                            self._wgh_scheduler.run_once()
                        except Exception as exc:  # noqa: BLE001
                            self._log_diag("wgh scheduler tick error: " + repr(exc))
                            time.sleep(5)
                        time.sleep(getattr(config, "WGH_CONSUME_INTERVAL", 30))

                threading.Thread(target=_wgh_sched_loop, daemon=True,
                                 name="wgh-scheduler").start()
                self._log_diag("[wgh-scheduler] 常驻调度器已启动")
        except Exception as exc:  # noqa: BLE001
            self._log_diag("wgh scheduler autostart error: " + repr(exc))

        # 6) [P6-2026-10-22 · 阶段四改造③] RSI 随启：V8 主系统启动时同步启动 RSI
        #    （rsi_guard 三件套 + 工具注册 + 后台状态留痕 logs/rsi_boot_latest.json）。
        try:
            self._start_rsi_guard_if_enabled()
        except Exception as exc:  # noqa: BLE001
            self._log_diag("rsi guard autostart error: " + repr(exc))

        # 7) [P0-DYNSYNC 2026-10-25] dynsync 动态同步守护线程常驻：
        #    周期调 watch_once()（skill 热加载 + agent state 热同步 + manifest
        #    双向同步），异常自动重试；手机端经 /api/mobile_status 的
        #    dynsync_last_at / dynsync_run_count 感知同步活体状态。
        try:
            if getattr(config, "DYNSYNC_WATCH_ENABLED", True):
                from backend.tools import dynsync_service as _dsync
                _dync_interval = max(5, int(getattr(
                    config, "DYNSYNC_WATCH_INTERVAL", 15)))

                def _dynsync_watch_loop() -> None:
                    while True:
                        try:
                            _r = _dsync.watch_once()
                            if _r.get("changed"):
                                self._log_diag("[dynsync] watch_once 变更: "
                                               + str(_r)[:300])
                        except Exception as _dync_exc:  # noqa: BLE001
                            self._log_diag("[dynsync] watch_once 异常（自动重试）: "
                                           + repr(_dync_exc))
                        time.sleep(_dync_interval)

                threading.Thread(target=_dynsync_watch_loop, daemon=True,
                                 name="dynsync-watcher").start()
                self._log_diag("[dynsync] 常驻守护已启动（interval=%ds）"
                               % _dync_interval)
        except Exception as _dync_err:  # noqa: BLE001
            self._log_diag("[dynsync] 常驻守护启动异常: " + repr(_dync_err))

    def _start_rsi_guard_if_enabled(self) -> None:
        """[P6-2026-10-22 · 阶段四改造③] RSI 随启：V8 主系统启动时同步启动 RSI。

        幂等挂接 rsi_guard 三件套（deploy_patch / collect_signals / run_recursive）、
        注册 RSI 审计/状态工具，并启动后台状态留痕线程（logs/rsi_boot_latest.json）。
        RSI_GUARD_ENABLED=False 时跳过；任何异常均不影响主系统启动。
        """
        if not getattr(config, "RSI_GUARD_ENABLED", True):
            self._log_diag("[RSI] RSI_GUARD_ENABLED=False，跳过随启")
            return
        try:
            import threading as _th
            import time as _time
            from backend.evolution import rsi_guard
            from backend.evolution import self_iteration
            from backend.tools import registry as _reg
            inst = rsi_guard.install(self_iteration)
            hook = rsi_guard.install_registry_hook(_reg)
            st = rsi_guard.status()
            _inst_ok = inst.get("installed", inst) if isinstance(inst, dict) else inst
            self._log_diag(f"[RSI] 随启挂接完成 install={_inst_ok} hook={hook} status_ok={bool(st)}")

            def _rsi_status_loop():
                import json as _json
                from pathlib import Path as _P
                root = _P(getattr(config, "PROJECT_ROOT", "."))
                target = root / "logs" / "rsi_boot_latest.json"
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                except Exception:  # noqa: BLE001
                    pass
                while True:
                    try:
                        s = rsi_guard.status()
                        s["ts"] = _time.strftime("%Y-%m-%d %H:%M:%S")
                        target.write_text(_json.dumps(s, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
                    except Exception:  # noqa: BLE001
                        pass
                    _time.sleep(60)

            _th.Thread(target=_rsi_status_loop, daemon=True,
                       name="rsi-guard-status").start()
            self._log_diag("[RSI] RSI 状态留痕线程已启动（logs/rsi_boot_latest.json）")
        except Exception as exc:  # noqa: BLE001
            self._log_diag("[RSI] 随启异常（不影响主系统启动）: " + repr(exc))

    def _start_auto_evolution_if_enabled(self) -> None:
        """GUI 启动时若勾选「自动运行自主演化」，自动拉起演化引擎。

        等价于手动点击「启动自主演化引擎」的启动分支，不改变按钮状态。
        """
        if not getattr(self, "auto_start_evo_var", None) or not self.auto_start_evo_var.get():
            return
        if self._auto_evo_running:
            return
        self._auto_evo_running = True
        self.auto_evo_btn.configure(text="停止自主演化引擎")
        self._append_log(self.evo_log,
                         "\n[自主演化] 启动时自动运行已开启，自主演化引擎自动启动\n")
        self._auto_evo_thread = threading.Thread(
            target=self._run_auto_evo_loop_guarded, daemon=True,
            name="auto-evo-autostart")
        self._auto_evo_thread.start()

    @staticmethod
    def _find_free_port(host: str, preferred: int, tries: int = 50) -> int:
        """优先使用 preferred 端口；被占用则向后探测最近的空闲端口。"""
        import socket
        for p in range(preferred, preferred + tries):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                s.bind((host, p))
                s.close()
                return p
            except OSError:
                s.close()
                continue
        return preferred

    def _load_model(self):
        # 任务5-6：防重复加载保护（V8 已有 _load_model，手动按钮复用并避免重复加载）
        if self.llm.is_loaded:
            self.root.after(0, lambda: self.lbl_model_state.config(
                text="状态: 已就绪（%s）" % self.llm.ollama_model,
                foreground=GREEN))
            return
        self._log_diag("load_model start path=" + str(self.llm.model_path))
        self.root.after(0, lambda: self.lbl_model_state.config(
            text="状态: 模型加载中…"))
        ok = self.llm.load()
        self._log_diag("load_model ok=" + str(ok) + " err=" + repr(self.llm.load_error))
        self.root.after(0, lambda: self.lbl_model_state.config(
            text="状态: 已就绪（%s）" % self.llm.ollama_model
            if ok else "状态: 模型加载失败：%s" % (self.llm.load_error or "请检查 models/ 目录"),
            foreground=GREEN if ok else RED))

    # 2026-09-03：手动加载 LLM（V7 风格：下拉选模型 -> 点加载）。真实切换+预热，后台线程避免卡 UI。
    def _on_manual_load(self):
        # API 模式下「加载 LLM」= 重新接入云端 API
        if getattr(self, "use_api_var", None) is not None and self.use_api_var.get():
            self._on_toggle_api()
            return
        model = (self.model_var.get() or "").strip()
        if not model:
            self.root.after(0, lambda: self.lbl_model_state.config(
                text="状态: 请先选择模型", foreground="#F59E0B"))
            return

        # 2026-10-10：本地 GGUF 模型（模型管理下载/删除联动）走 llama.cpp 加载
        local_path = _model_mgr.local_model_path(model)
        if local_path is not None:
            if self.llm.is_loaded:
                self.llm.unload()
            self.llm.backend = "llamacpp"
            self.llm.model_path = str(local_path)
            self.llm.ollama_model = local_path.name
            self.root.after(0, lambda: self.lbl_model_state.config(
                text="状态: 正在加载本地模型 %s…（首载大模型需数分钟）" % local_path.name,
                foreground="#F59E0B"))

            def _local_worker():
                ok = self.llm.load()
                self._log_diag("manual_load_local path=%s ok=%s err=%r"
                               % (str(local_path), ok, self.llm.load_error))
                self.root.after(0, lambda: self.lbl_model_state.config(
                    text="状态: 已就绪（%s）" % self.llm.ollama_model
                    if ok else "状态: 加载失败：%s" % (self.llm.load_error or "未知错误"),
                    foreground=GREEN if ok else RED))
                self._refresh_vram()
                self._refresh_status()

            threading.Thread(target=_local_worker, daemon=True,
                             name="manual-llm-load-local").start()
            return

        if self.llm.is_loaded and self.llm.ollama_model == model:
            self.root.after(0, lambda: self.lbl_model_state.config(
                text="状态: 已就绪（%s）" % self.llm.ollama_model, foreground=GREEN))
            return
        self.root.after(0, lambda: self.lbl_model_state.config(
            text="状态: 正在加载 %s…（首载大模型需数分钟）" % model, foreground="#F59E0B"))

        def _worker():
            ok = self.llm.switch_ollama_model(model)
            self._log_diag("manual_load model=%s ok=%s err=%r" % (model, ok, self.llm.load_error))
            self.root.after(0, lambda: self.lbl_model_state.config(
                text="状态: 已就绪（%s）" % self.llm.ollama_model
                if ok else "状态: 加载失败：%s" % (self.llm.load_error or "未知错误"),
                foreground=GREEN if ok else RED))
            self._refresh_vram()
            self._refresh_status()

        threading.Thread(target=_worker, daemon=True, name="manual-llm-load").start()

    # ------------------------------------------------------------------
    # API 调用 / 本地模型 切换（2026-09-10 新增：后端由用户自主选择）
    # ------------------------------------------------------------------
    def _set_api_state(self, text, color=GRAY):
        try:
            self.lbl_api_state.config(text=text, foreground=color)
        except Exception:  # noqa: BLE001
            pass

    def _sync_backend_widgets(self):
        """API 模式下锁定本地模型控件，避免误点导致后端来回切换。"""
        api_on = bool(getattr(self, "use_api_var", None) is not None
                      and self.use_api_var.get())
        try:
            self.model_combo.config(state="disabled" if api_on else "readonly")
        except Exception:  # noqa: BLE001
            pass
        for w in (getattr(self, "btn_load_llm", None),
                  getattr(self, "btn_unload_llm", None)):
            try:
                w.config(state="disabled" if api_on else "normal")
            except Exception:  # noqa: BLE001
                pass
        if api_on and getattr(self.llm, "api_available", False):
            self._set_api_state("API 状态: 已启用（%s）" % getattr(self.llm, "api_model", ""),
                                GREEN)

    def _on_toggle_api(self):
        """勾选/取消「启用 API 调用」：后台线程切换后端，完成后回主线程刷新 UI。"""
        use_api = bool(self.use_api_var.get())
        if use_api and not getattr(self.llm, "api_enabled", False):
            self.use_api_var.set(False)
            self._set_api_state("API 状态: 已在 config 中关闭（API_ENABLED=False）", "#F59E0B")
            return
        self._set_api_state(
            "API 状态: 正在接入…" if use_api else "API 状态: 正在切回本地模型…", "#F59E0B")
        try:
            self.chk_use_api.config(state="disabled")
        except Exception:  # noqa: BLE001
            pass

        def _worker():
            if use_api:
                ok = self.llm.switch_to_api()
                msg = ("API 状态: 已接入（%s）" % self.llm.api_model) if ok else \
                    ("API 状态: 接入失败 - %s" % (self.llm.load_error or "未知错误"))
            else:
                ok = self.llm.switch_to_local()
                msg = ("API 状态: 已切回本地模型（%s）" % self.llm.ollama_model) if ok else \
                    ("API 状态: 切回本地失败 - %s" % (self.llm.load_error or "未知错误"))
            color = GREEN if ok else "#EF4444"
            self._log_diag("toggle_api use_api=%s ok=%s err=%r"
                           % (use_api, ok, self.llm.load_error))

            def _apply():
                try:
                    self.chk_use_api.config(state="normal")
                    self.use_api_var.set(True if (use_api and ok) else False)
                except Exception:  # noqa: BLE001
                    pass
                self._set_api_state(msg, color)
                self._sync_backend_widgets()
                self._refresh_status()
                self._refresh_vram()
                if ok:
                    # 改造1：切换成功后热同步技能库（失败静默降级，不影响切换）
                    try:
                        if getattr(self, "core", None) is not None:
                            self.core.load_skills()
                            _n = len(getattr(self.core, "skills", {}) or {})
                            self._set_api_state(
                                msg + ("；技能库已同步（%d 条）" % _n), color)
                    except Exception:
                        pass

            self.root.after(0, _apply)

        threading.Thread(target=_worker, daemon=True, name="toggle-api").start()

    def _on_save_api_key(self):
        """把输入框中的密钥写入本机 data/llm_api_key.txt（保存后清空输入框）。"""
        key = (self.api_key_var.get() or "").strip()
        if not key:
            self._set_api_state("API 状态: 未填写密钥（未保存）", "#F59E0B")
            return
        ok = self.llm.set_api_key(key)
        try:
            self.api_key_var.set("")
        except Exception:  # noqa: BLE001
            pass
        self._log_diag("save_api_key ok=%s len=%d" % (ok, len(key)))
        if ok and self.llm.has_api_key():
            self._set_api_state("API 状态: 密钥已保存", GREEN)
        else:
            self._set_api_state("API 状态: 密钥保存失败", "#EF4444")

    # --- 密钥输入框的复制/粘贴支持（2026-09-10 改：可复制粘贴） ---
    def _build_api_key_menu(self):
        """给密钥输入框挂右键菜单（剪切/复制/粘贴/全选）。"""
        try:
            menu = tk.Menu(self.ent_api_key, tearoff=0)
            menu.add_command(label="剪切", command=lambda: self.ent_api_key.event_generate("<<Cut>>"))
            menu.add_command(label="复制", command=lambda: self.ent_api_key.event_generate("<<Copy>>"))
            menu.add_command(label="粘贴", command=self._paste_api_key)
            menu.add_separator()
            menu.add_command(
                label="全选",
                command=lambda: (self.ent_api_key.focus_set(),
                                 self.ent_api_key.selection_range(0, "end")))
            self._api_key_menu = menu
            self.ent_api_key.bind(
                "<Button-3>",
                lambda e: (self.ent_api_key.focus_set(),
                           menu.tk_popup(e.x_root, e.y_root)))
        except Exception as exc:  # noqa: BLE001
            self._log_diag("build_api_key_menu failed: %r" % (exc,))

    def _paste_api_key(self):
        """从剪贴板把密钥粘进输入框（按钮 / Shift+Insert / 右键菜单共用）。"""
        try:
            txt = (self.root.clipboard_get() or "").strip()
        except Exception:  # noqa: BLE001
            txt = ""
        if txt:
            self.api_key_var.set(txt)
            self._log_diag("paste_api_key len=%d" % len(txt))
            self._set_api_state("API 状态: 已粘贴（%d 字符），请点『保存密钥』" % len(txt),
                                "#F59E0B")
        else:
            self._set_api_state("API 状态: 剪贴板为空或不可读，可试 Ctrl+V / Shift+Insert",
                                "#F59E0B")
        return "break"

    def _copy_api_key(self):
        """复制输入框内容；输入框为空时复制已保存的密钥。"""
        txt = (self.api_key_var.get() or "").strip()
        if not txt:
            try:
                txt = (self.llm._api_key() or "").strip()
            except Exception:  # noqa: BLE001
                txt = ""
        if not txt:
            self._set_api_state("API 状态: 没有可复制的密钥", "#F59E0B")
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(txt)
            self._set_api_state("API 状态: 已复制 %d 字符到剪贴板" % len(txt), GREEN)
        except Exception as exc:  # noqa: BLE001
            self._set_api_state("API 状态: 复制失败 - %s" % exc, "#EF4444")

    def _toggle_api_key_show(self):
        """明文/掩码切换。"""
        try:
            self.ent_api_key.config(show="" if self.var_show_key.get() else "*")
        except Exception:  # noqa: BLE001
            pass


    def _on_manual_unload(self):
        if self.llm.is_loaded or self.llm.ollama_available:
            self.llm.unload()
        self.root.after(0, lambda: self.lbl_model_state.config(
            text="状态: 已卸载（可重新选择模型后加载）", foreground=GRAY))
        self._refresh_vram()
        self._refresh_status()

    # ------------------------------------------------------------------
    # 2026-10-10：本地模型管理 —— 下载 / 删除 / 下拉联动
    # （后端逻辑在 backend/model_manager.py，GUI 仅接线）
    # ------------------------------------------------------------------
    def _refresh_model_combo(self):
        """刷新「模型（手动加载）」下拉：Ollama 已装 + config 候选 + 本地 *.gguf。"""
        try:
            values = _model_mgr.refresh_model_candidates(
                available_models_fn=lambda: list(self.llm.available_models() or []),
                base_candidates=list(getattr(config, "OLLAMA_MODEL_CANDIDATES", [])))
        except Exception:  # noqa: BLE001
            values = list(getattr(config, "OLLAMA_MODEL_CANDIDATES", []))
        try:
            self.model_combo.config(values=values)
        except Exception:  # noqa: BLE001
            pass

    def _on_download_model(self):
        """下载本地模型：支持 ①模型名搜索（HF API + hf-mirror 降级）②org/repo ③.gguf 直链。"""
        source = simpledialog.askstring(
            "下载本地模型",
            "输入模型名称（如 qwen2.5vl，将搜索 HuggingFace）、\n"
            "模型 ID（如 TheBloke/Mistral-7B-GGUF）或 .gguf 直链 URL：\n\n"
            "下载目录：本地 models 目录（当前物理盘 %s）"
            % _model_mgr.physical_drive_of(_model_mgr.local_model_dir()),
            parent=self.root)
        if not source:
            return
        source = source.strip()
        low = source.lower()
        # ① 直链 URL 或 org/repo（含 /，且首段不含点）→ 走旧逻辑直接解析下载
        if low.startswith(("http://", "https://")) or (
                "/" in source and "." not in source.split("/", 1)[0]):
            self._open_download_window(source)
            return
        # ② 纯名称（兼容 qwen2.5vl:latest 这类带 tag 输入）→ 搜索候选
        if ":" in source and "/" not in source:
            source = source.split(":", 1)[0].strip()
        if not source:
            self.lbl_model_mgr.config(text="状态: 下载来源为空", foreground=RED)
            return
        self.lbl_model_mgr.config(text="状态: 正在搜索 HuggingFace：%s …" % source,
                                  foreground="#F59E0B")

        def _worker():
            try:
                results = _model_mgr.search_hf_models(source)
                self.root.after(0, lambda r=results: self._on_search_results(source, r))
            except Exception as exc:  # noqa: BLE001
                self.root.after(0, lambda e=exc: self.lbl_model_mgr.config(
                    text="状态: 搜索失败：%s" % e, foreground=RED))

        threading.Thread(target=_worker, daemon=True, name="model-search").start()

    def _on_search_results(self, keyword, results):
        """搜索结果回主线程：无结果提示，有结果弹候选选择窗口。"""
        if not results:
            self.lbl_model_mgr.config(
                text="状态: 搜索「%s」无结果，请更换关键词或直接输入 org/repo"
                     % keyword, foreground="#F59E0B")
            return
        items = ["【%s】  下载 %s  ♥%s" % (
            r["id"], r["downloads"], r["likes"]) for r in results[:15]]
        self._show_list_picker(
            "选择要下载的模型",
            "搜索「%s」共 %d 个候选（按下载量排序），请选择模型仓库："
            % (keyword, len(results)),
            items,
            lambda idx: self._on_repo_chosen(results[idx]["id"]))

    def _on_repo_chosen(self, repo_id):
        """选定仓库后解析其 .gguf 文件列表（直连失败自动降级镜像）。"""
        self.lbl_model_mgr.config(text="状态: 正在解析 %s 的 .gguf 文件…" % repo_id,
                                  foreground="#F59E0B")

        def _worker():
            try:
                ggufs = _model_mgr.list_repo_ggufs(repo_id)
                self.root.after(0, lambda g=ggufs: self._on_ggufs_ready(repo_id, g))
            except Exception as exc:  # noqa: BLE001
                self.root.after(0, lambda e=exc: self.lbl_model_mgr.config(
                    text="状态: 解析失败：%s" % e, foreground=RED))

        threading.Thread(target=_worker, daemon=True, name="model-repo-parse").start()

    def _on_ggufs_ready(self, repo_id, ggufs):
        """.gguf 列表就绪：弹选择窗口，推荐项（优先 fp16/q8/q4）默认选中。"""
        if not ggufs:
            self.lbl_model_mgr.config(text="状态: %s 无 .gguf 文件" % repo_id,
                                      foreground=RED)
            return
        items = ["%s（%s）" % (g["filename"], g["size_human"]) for g in ggufs]
        pref = _model_mgr.pick_preferred_gguf(ggufs)
        pref_idx = next((i for i, g in enumerate(ggufs)
                         if g["filename"] == pref["filename"]), 0)
        self._show_list_picker(
            "选择 .gguf 文件",
            "%s 仓库共 %d 个 .gguf，推荐项（优先 fp16/q8/q4）已默认选中："
            % (repo_id, len(ggufs)),
            items,
            lambda idx: self._open_download_window("%s/%s" % (repo_id, ggufs[idx]["filename"])),
            preferred=pref_idx)

    def _show_list_picker(self, title, prompt, items, on_select, preferred=0):
        """通用单选框：Listbox 展示 items，确定后回调 on_select(index)。"""
        top = tk.Toplevel(self.root)
        top.title(title)
        top.geometry("720x440")
        top.transient(self.root)
        top.grab_set()
        ttk.Label(top, text=prompt, wraplength=680).pack(anchor="w", padx=8, pady=(8, 4))
        frame = ttk.Frame(top)
        frame.pack(fill="both", expand=True, padx=8)
        scroll = tk.Scrollbar(frame)
        scroll.pack(side="right", fill="y")
        lb = tk.Listbox(frame, yscrollcommand=scroll.set, font=("Consolas", 10),
                        selectmode="single")
        lb.pack(side="left", fill="both", expand=True)
        scroll.config(command=lb.yview)
        for it in items:
            lb.insert("end", it)
        try:
            lb.selection_set(preferred)
            lb.see(preferred)
            lb.activate(preferred)
        except Exception:  # noqa: BLE001
            pass

        def _ok():
            sel = lb.curselection()
            if not sel:
                messagebox.showwarning(title, "请先选择一项。", parent=top)
                return
            idx = sel[0]
            top.destroy()
            on_select(idx)

        row = ttk.Frame(top)
        row.pack(fill="x", padx=8, pady=8)
        ttk.Button(row, text="确定", command=_ok).pack(side="left")
        ttk.Button(row, text="取消", command=top.destroy).pack(side="left", padx=8)

    def _open_download_window(self, source):
        """下载模型专用窗口：过程可视化（进度条）+『开始下载』+『随时取消』。"""
        win = getattr(self, "_dl_win", None)
        if win is not None and win.winfo_exists():
            win.lift()
            return
        try:
            info = _model_mgr.resolve_download_target(source)
        except Exception as exc:  # noqa: BLE001
            self.lbl_model_mgr.config(text="状态: 下载来源解析失败：%s" % exc,
                                      foreground=RED)
            return

        top = tk.Toplevel(self.root)
        top.title("下载本地模型")
        top.geometry("600x270")
        top.transient(self.root)
        top.resizable(False, False)
        self._dl_win = top
        self._dl_source = source
        self._dl_cancel = threading.Event()
        self._dl_thread = None

        pad = 10
        ttk.Label(top, text="来源：%s" % source, wraplength=570).pack(
            anchor="w", padx=pad, pady=(pad, 2))
        ttk.Label(top, text="文件：%s（%s）" % (
            info["filename"],
            _model_mgr._fmt_size(info["size_hint"]))).pack(anchor="w", padx=pad)
        ttk.Label(top, text="保存至：%s（物理盘 %s）" % (
            _model_mgr.local_model_dir(),
            _model_mgr.physical_drive_of(_model_mgr.local_model_dir()))).pack(
            anchor="w", padx=pad)

        self._dl_state_var = tk.StringVar(value="准备就绪：点击『开始下载』")
        ttk.Label(top, textvariable=self._dl_state_var, foreground="#F59E0B").pack(
            anchor="w", padx=pad, pady=(4, 0))
        self._dl_progress = ttk.Progressbar(top, maximum=100, value=0, length=570)
        self._dl_progress.pack(fill="x", padx=pad, pady=(6, 0))
        self._dl_pct_var = tk.StringVar(value="0%")
        ttk.Label(top, textvariable=self._dl_pct_var).pack(anchor="e", padx=pad)

        row = ttk.Frame(top)
        row.pack(fill="x", padx=pad, pady=(8, pad))
        self._dl_btn_start = ttk.Button(row, text="开始下载", command=self._dl_start)
        self._dl_btn_start.pack(side="left")
        self._dl_btn_cancel = ttk.Button(
            row, text="取消下载", command=self._dl_cancel_click, state="disabled")
        self._dl_btn_cancel.pack(side="left", padx=8)
        ttk.Button(row, text="关闭", command=self._dl_close).pack(side="right")
        top.protocol("WM_DELETE_WINDOW", self._dl_close)

    def _dl_start(self):
        """『开始下载』：启动后台线程，进度回调实时刷新进度条；可随时取消。"""
        if getattr(self, "_dl_thread", None) and self._dl_thread.is_alive():
            return
        self._dl_cancel = threading.Event()
        self._dl_btn_start.config(state="disabled")
        self._dl_btn_cancel.config(state="normal")
        self._dl_state_var.set("状态: 正在下载…（可随时点击『取消下载』）")
        self._dl_progress.config(value=0)
        self._dl_pct_var.set("0%")
        self.lbl_model_mgr.config(text="状态: 正在下载 %s …" % self._dl_source,
                                  foreground="#F59E0B")

        def _worker():
            try:
                def _prog(done, total, pct):
                    self.root.after(0, lambda: self._dl_prog_ui(done, total, pct))

                path, size = _model_mgr.download_model(
                    self._dl_source, progress_cb=_prog,
                    cancel_event=self._dl_cancel)
                self.root.after(0, lambda p=path, s=size: self._dl_done(p, s))
            except _model_mgr.DownloadCancelledError:
                self.root.after(0, self._dl_cancelled)
            except Exception as exc:  # noqa: BLE001
                self.root.after(0, lambda e=exc: self._dl_fail(e))

        self._dl_thread = threading.Thread(target=_worker, daemon=True,
                                           name="model-download-ui")
        self._dl_thread.start()

    def _dl_prog_ui(self, done, total, pct):
        """下载进度回主线程：更新进度条与百分比文字。"""
        if not getattr(self, "_dl_win", None) or not self._dl_win.winfo_exists():
            return
        self._dl_progress.config(value=pct)
        self._dl_pct_var.set("%d%%  %s / %s" % (
            pct, _model_mgr._fmt_size(done),
            _model_mgr._fmt_size(total) if total else "未知"))
        self.lbl_model_mgr.config(
            text="状态: 下载中 %s / %s（%d%%）" % (
                _model_mgr._fmt_size(done),
                _model_mgr._fmt_size(total) if total else "未知", pct),
            foreground="#F59E0B")

    def _dl_cancel_click(self):
        """『取消下载』：置取消事件，后端每个分块边界中断并清理 .part。"""
        self._dl_cancel.set()
        self._dl_btn_cancel.config(state="disabled")
        self._dl_state_var.set("状态: 正在取消…（清理未完成文件）")

    def _dl_cancelled(self):
        """下载线程捕获取消：恢复窗口为可重新下载状态。"""
        if not getattr(self, "_dl_win", None) or not self._dl_win.winfo_exists():
            return
        self._dl_state_var.set("状态: 已取消（未完成文件已清理）")
        self._dl_pct_var.set("已取消")
        self._dl_btn_start.config(state="normal", text="重新下载")
        self._dl_btn_cancel.config(state="disabled")
        self.lbl_model_mgr.config(text="状态: 下载已取消", foreground="#F59E0B")

    def _dl_done(self, path, size):
        """下载成功：进度条满格、刷新下拉并选中新模型。"""
        if not getattr(self, "_dl_win", None) or not self._dl_win.winfo_exists():
            return
        self._dl_progress.config(value=100)
        self._dl_pct_var.set("100%  %s" % _model_mgr._fmt_size(size))
        self._dl_state_var.set("状态: 下载完成：%s" % os.path.basename(path))
        self._dl_btn_start.config(state="disabled", text="已下载")
        self._dl_btn_cancel.config(state="disabled")
        self._on_model_downloaded(path, size)

    def _dl_fail(self, exc):
        """下载失败：窗口允许重试，主状态栏显示错误。"""
        if not getattr(self, "_dl_win", None) or not self._dl_win.winfo_exists():
            return
        self._dl_state_var.set("状态: 下载失败：%s" % exc)
        self._dl_btn_start.config(state="normal", text="重试下载")
        self._dl_btn_cancel.config(state="disabled")
        self.lbl_model_mgr.config(text="状态: 下载失败：%s" % exc, foreground=RED)

    def _dl_close(self):
        """关闭下载窗口：下载中先征询是否取消。"""
        if getattr(self, "_dl_thread", None) and self._dl_thread.is_alive():
            if not messagebox.askyesno(
                    "下载进行中",
                    "模型正在下载，关闭窗口将取消下载。\n确定取消并关闭？",
                    parent=self._dl_win):
                return
            self._dl_cancel.set()
        try:
            self._dl_win.destroy()
        except Exception:  # noqa: BLE001
            pass
        self._dl_win = None

    def _on_model_downloaded(self, path, size):
        self.lbl_model_mgr.config(
            text="状态: 已下载 %s（%s），下拉列表已刷新" % (
                os.path.basename(path), _model_mgr._fmt_size(size)),
            foreground=GREEN)
        self._refresh_model_combo()
        try:
            self.model_var.set(os.path.basename(path))
        except Exception:  # noqa: BLE001
            pass

    def _on_delete_model(self):
        """删除本地模型：弹出勾选列表（含大小），确认后优先移入回收站并刷新下拉。"""
        models = _model_mgr.list_local_models()
        if not models:
            messagebox.showinfo("删除本地模型", "本地 models 目录暂无 .gguf 模型文件。",
                                parent=self.root)
            return
        loaded_local = None
        try:
            lp = getattr(self.llm, "model_path", "") or ""
            if lp and os.path.basename(lp).lower().endswith(".gguf") and self.llm.is_loaded:
                loaded_local = os.path.basename(lp)
        except Exception:  # noqa: BLE001
            pass

        top = tk.Toplevel(self.root)
        top.title("删除本地模型")
        top.geometry("480x380")
        top.transient(self.root)
        top.grab_set()
        ttk.Label(top, text="勾选要删除的本地模型（优先移入回收站）：").pack(
            anchor="w", padx=8, pady=(8, 2))
        box = ttk.Frame(top)
        box.pack(fill="both", expand=True, padx=8)
        canvas = tk.Canvas(box, highlightthickness=0)
        inner = ttk.Frame(canvas)
        vsb = ttk.Scrollbar(box, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda e: canvas.configure(scrollregion=canvas.bbox("all")))

        vars_ = []
        for m in models:
            disp = m.get("rel_path") or m["name"]
            text = "%s（%s）" % (disp, m["size_human"])
            if loaded_local == m["name"]:
                text += "  [加载中，需先卸载才能删除]"
            var = tk.BooleanVar(value=False)
            vars_.append(var)
            ttk.Checkbutton(
                inner, text=text, variable=var, state="normal",
            ).pack(anchor="w", padx=4, pady=1)

        def _do_delete():
            sel = [m for m, v in zip(models, vars_) if v.get()]
            if not sel:
                messagebox.showwarning("删除本地模型", "请先勾选要删除的模型。", parent=top)
                return
            # 勾选了当前加载中的本地模型：先提示卸载，用户确认后才可删除
            if loaded_local and any(m["name"] == loaded_local for m in sel):
                if not messagebox.askyesno(
                        "需先卸载 LLM",
                        "模型 %s 当前正在加载中，需先卸载 LLM 才能删除。\n\n"
                        "是否卸载 LLM 并继续删除？" % loaded_local,
                        parent=top):
                    return
                self.llm.unload()
                self.root.after(0, lambda: self.lbl_model_state.config(
                    text="状态: 已卸载（可重新选择模型后加载）", foreground=GRAY))
            names = "\n".join("• %s（%s）" % (m["name"], m["size_human"]) for m in sel)
            if not messagebox.askyesno(
                    "确认删除",
                    "将删除以下 %d 个本地模型（优先移入回收站）：\n\n%s" % (len(sel), names),
                    parent=top):
                return
            top.destroy()

            def _worker():
                ok_count = 0
                fails = []
                for m in sel:
                    r = _model_mgr.delete_local_model(m["path"])
                    if r["ok"]:
                        ok_count += 1
                    else:
                        fails.append("%s: %s" % (m["name"], r["error"]))
                self.root.after(0, lambda fl=fails, oc=ok_count: self._on_delete_done(
                    len(sel), oc, fl))

            threading.Thread(target=_worker, daemon=True, name="model-delete").start()

        btn_row = ttk.Frame(top)
        btn_row.pack(fill="x", padx=8, pady=(4, 8))
        ttk.Button(btn_row, text="删除选中", command=_do_delete).pack(side="left")
        ttk.Button(btn_row, text="取消", command=top.destroy).pack(side="left", padx=8)

    def _on_delete_done(self, total, ok_count, fails):
        self._refresh_model_combo()
        if ok_count == total:
            self.lbl_model_mgr.config(
                text="状态: 已删除 %d 个本地模型（回收站），下拉列表已刷新" % total,
                foreground=GREEN)
        else:
            lines = "\n".join("• " + f for f in fails[:8])
            self.lbl_model_mgr.config(
                text="状态: 已删除 %d / %d；失败：%s" % (ok_count, total, lines),
                foreground=RED)
            if fails:
                messagebox.showwarning(
                    "删除结果",
                    "以下模型未能移入回收站（可能超出回收站配额）：\n\n%s\n\n"
                    "请手动 Shift+Delete 永久删除。" % lines,
                    parent=self.root)

    # ------------------------------------------------------------------
    # 样式与布局
    # ------------------------------------------------------------------
    def _build_style(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TFrame", background=BG)
        style.configure("Left.TFrame", background="#ffffff")
        style.configure("Right.TFrame", background="#ffffff")
        style.configure("TLabel", background=BG, foreground=FG, font=("Microsoft YaHei UI", 9))
        style.configure("Sc.TLabel", background="#ffffff", foreground="#2196F3",
                        font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Stage.TLabel", background="#ffffff", foreground="#FF9800",
                        font=("Microsoft YaHei UI", 10))
        style.configure("Title.TLabel", background="#ffffff", foreground=FG,
                        font=("Microsoft YaHei UI", 13, "bold"))
        style.configure("Sub.TLabel", background="#ffffff", foreground=GRAY,
                        font=("Microsoft YaHei UI", 9))
        style.configure("Param.TLabel", background="#ffffff", foreground=FG,
                        font=("Microsoft YaHei UI", 9))
        style.configure("ParamValue.TLabel", background="#ffffff", foreground=ACCENT,
                        font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("Section.TLabel", background="#ffffff", foreground=FG,
                        font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Status.TLabel", background="#ffffff", foreground=GRAY,
                        font=("Microsoft YaHei UI", 9))
        style.configure("Green.TLabel", background="#ffffff", foreground=GREEN,
                        font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("Accent.TButton", font=("Microsoft YaHei UI", 9),
                        background=ACCENT_LIGHT, foreground=ACCENT)
        style.configure("Green.TButton", font=("Microsoft YaHei UI", 9),
                        background=GREEN_LIGHT, foreground=GREEN)
        style.configure("Danger.TButton", font=("Microsoft YaHei UI", 9),
                        background=RED_LIGHT, foreground=RED)
        style.configure("TNotebook", background=BG)
        style.configure("TNotebook.Tab", font=("Microsoft YaHei UI", 9), padding=(12, 5))
        style.configure("TProgressbar", troughcolor="#e5e7eb", background=GREEN,
                        thickness=12)
        style.configure("Horizontal.TScale", background="#ffffff")

    def _build_layout(self):
        main = ttk.Frame(self.root, style="TFrame", padding=3)
        main.pack(fill="both", expand=True)

        # 左侧控制台（v7 布局：可滚动面板，宽 320，文字左对齐避免被右缘裁切）
        left_panel = ttk.Frame(main, style="Left.TFrame", width=320)
        left_panel.pack(side="left", fill="y", padx=(0, 3))
        left_panel.pack_propagate(False)

        # 右侧面板
        right_panel = ttk.Frame(main, style="Right.TFrame")
        right_panel.pack(side="left", fill="both", expand=True)

        self._build_left(left_panel)
        self._build_right(right_panel)

    def _build_left(self, parent: ttk.Frame):
        # v7 布局：Canvas + 滚动条承载全部左侧面板
        canvas = tk.Canvas(parent, bg="#ffffff", highlightthickness=0)
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        scrollable = ttk.Frame(canvas, style="Left.TFrame")
        scrollable.bind("<Configure>",
                        lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        # [FIX-LAYOUT-20261012] 遮挡根因修复：create_window 未指定宽度时，Tk 采用
        # scrollable 的请求宽度（由最宽子控件决定，如 tool_input 为 tk.Text 默认
        # 80 字符 ≈744px，远超左栏 320px）；Canvas 的 window item 不裁剪边界，
        # 溢出部分会直接绘制到右侧面板区域，造成左右分栏内容互相覆盖。这里将
        # 滚动内容宽度同步为 canvas 可视宽度，fill="x" 控件被正确压缩在左栏内。
        _left_win = canvas.create_window((0, 0), window=scrollable, anchor="nw")
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(_left_win, width=e.width))
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        scrollable.grid_columnconfigure(0, weight=1)

        # 标题（对照 v7：IRE-AGI v8.0 + 高级意识熵 3.0 · 武光衡理论；左对齐防止被右缘裁切）
        ttk.Label(scrollable, text="IRE-AGI v8.0", style="Title.TLabel").pack(pady=(10, 0), anchor="w")
        ttk.Label(scrollable, text="高级意识熵 3.0 · 武光衡理论",
                  font=("Microsoft YaHei UI", 9)).pack(anchor="w")
        ttk.Separator(scrollable).pack(fill="x", pady=5, padx=10)

        # 高级意识熵 S_c 3.0（四分量：D_c 认知多样性 / O_c 有序性 / C_c 复杂度 / R_c 运行态）
        sc_frame = ttk.LabelFrame(scrollable, text="高级意识熵 S_c 3.0", padding=5)
        sc_frame.pack(fill="x", pady=3, padx=6)
        self.lbl_sc = ttk.Label(sc_frame, text="S_c = 0.0000", style="Sc.TLabel")
        self.lbl_sc.pack(anchor="w")
        self.lbl_posterior = ttk.Label(sc_frame, text="  规律后验熵: 0.0000")
        self.lbl_posterior.pack(anchor="w")
        self.lbl_mi = ttk.Label(sc_frame, text="  互信息 I(φ:K): 0.0000")
        self.lbl_mi.pack(anchor="w")
        self.lbl_complexity = ttk.Label(sc_frame, text="  复杂度 C[φ]: 0.0000")
        self.lbl_complexity.pack(anchor="w")
        self.lbl_beta = ttk.Label(sc_frame, text="  β=1.4427, γ=0.4427")
        self.lbl_beta.pack(anchor="w")
        self.lbl_phase = ttk.Label(sc_frame, text="阶段: 初始化", style="Stage.TLabel")
        self.lbl_phase.pack(anchor="w")
        # S_c 3.0：四分量分解显示（D_c/O_c/C_c/R_c）
        self.lbl_v3_components = ttk.Label(
            sc_frame, text="  D_c: --  O_c: --  C_c: --  R_c: --",
            font=("Consolas", 8))
        self.lbl_v3_components.pack(anchor="w")
        # P3 具身熵 E_b 展示（2026-10-12）：值 + 简短解说；数据源
        # entropy_bus.execution_entropy() 快照（工具序列熵/时延抖动/重试率/
        # 降级率/资源占用），并标注 R_c 内 eb 权重 0.10 已汇入运行态熵。
        self.lbl_eb = ttk.Label(
            sc_frame, text="  具身熵 E_b: --（数据不足）",
            font=("Consolas", 8), foreground="#8B5CF6")
        self.lbl_eb.pack(anchor="w")
        # 免疫层 strict 联动面板（current_sc / threshold / strict 来源）
        self.lbl_immune_strict = ttk.Label(
            sc_frame, text="免疫严格: --",
            font=("Microsoft YaHei UI", 8), foreground="#94A3B8")
        self.lbl_immune_strict.pack(anchor="w")

        # 信任度
        trust_frame = ttk.Frame(sc_frame)
        trust_frame.pack(fill="x", pady=(5, 0))
        ttk.Label(trust_frame, text="信任度:", font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
        self.lbl_trust = ttk.Label(trust_frame, text="0.95",
                                   font=("Microsoft YaHei UI", 10, "bold"), foreground=GREEN)
        self.lbl_trust.pack(side="left", padx=5)
        # 任务5-5：信任度状态文本（对照 v7 L10644-10653 trust_status_label，EXCELLENT/GOOD/FAIR/LOW）
        self.trust_status_label = ttk.Label(trust_frame, text="EXCELLENT",
                                            font=("Microsoft YaHei UI", 8, "bold"),
                                            foreground=GREEN)
        self.trust_status_label.pack(side="left", padx=4)
        self.trust_bar = ttk.Progressbar(sc_frame, length=280, mode="determinate")
        self.trust_bar.pack(fill="x", pady=(3, 0))
        self.trust_bar["value"] = 95

        # VRAM
        self.lbl_vram = ttk.Label(sc_frame, text="VRAM: -- GB")
        self.lbl_vram.pack(anchor="w")

        # LLM 引擎（2026-09-03：恢复 V7 式手动加载 —— 下拉选模型 + 手动加载/卸载）
        llm_frame = ttk.LabelFrame(scrollable, text="LLM 引擎", padding=5)
        llm_frame.pack(fill="x", pady=3, padx=6)
        ttk.Label(llm_frame, text="模型（手动加载）:").pack(anchor="w")
        try:
            _models = self.llm.available_models() or list(
                getattr(config, "OLLAMA_MODEL_CANDIDATES", ["gemma4:31b"]))
        except Exception:  # noqa: BLE001
            _models = list(getattr(config, "OLLAMA_MODEL_CANDIDATES", ["gemma4:31b"]))
        self.model_var = tk.StringVar(value=self.llm.ollama_model or "gemma4:31b")
        self.model_combo = ttk.Combobox(llm_frame, textvariable=self.model_var,
                                        values=_models, state="readonly",
                                        font=("Microsoft YaHei UI", 9))
        self.model_combo.pack(fill="x", pady=(0, 3))
        self.lbl_model_state = ttk.Label(llm_frame,
                                         text="状态: 未加载（请选择模型后点击加载 LLM）",
                                         foreground=GRAY)
        self.lbl_model_state.pack(anchor="w", pady=(0, 2))
        # 任务5-6：LLM 手动加载按钮（对照 v7 L10665-10666 _load_llm，走手动切换并真实预热）
        self.btn_load_llm = ttk.Button(llm_frame, text="加载 LLM", command=self._on_manual_load)
        self.btn_load_llm.pack(fill="x", pady=2)
        self.btn_unload_llm = ttk.Button(llm_frame, text="卸载 LLM", command=self._on_manual_unload)
        self.btn_unload_llm.pack(fill="x", pady=2)

        # 2026-10-10：本地模型管理 —— 下载 / 删除（后端逻辑在 backend/model_manager.py）
        self.btn_download_model = ttk.Button(llm_frame, text="下载模型",
                                             command=self._on_download_model)
        self.btn_download_model.pack(fill="x", pady=2)
        self.btn_delete_model = ttk.Button(llm_frame, text="删除模型",
                                           command=self._on_delete_model)
        self.btn_delete_model.pack(fill="x", pady=2)
        self.lbl_model_mgr = ttk.Label(llm_frame, text="模型管理: 就绪（本地 models 目录）",
                                       foreground=GRAY)
        self.lbl_model_mgr.pack(anchor="w", pady=(0, 2))

        # 2026-09-10：新增「API 调用 / 本地模型」二选一开关（用户自行决定后端）
        ttk.Separator(llm_frame, orient="horizontal").pack(fill="x", pady=4)
        self.use_api_var = tk.BooleanVar(value=(getattr(self.llm, "backend", "") == "api"))
        self.chk_use_api = ttk.Checkbutton(
            llm_frame, text="启用 API 调用（DeepSeek 云端）",
            variable=self.use_api_var, command=self._on_toggle_api)
        self.chk_use_api.pack(anchor="w", pady=1)
        ttk.Label(llm_frame, text="API 密钥（DeepSeek）:").pack(anchor="w")
        self.api_key_var = tk.StringVar(value="")
        # 2026-09-10 改：默认可复制粘贴（默认明文显示，可勾选「隐藏」掩码）
        self.ent_api_key = ttk.Entry(llm_frame, textvariable=self.api_key_var,
                                     font=("Microsoft YaHei UI", 9))
        self.ent_api_key.pack(fill="x", pady=(0, 2))
        self._build_api_key_menu()
        # 远程桌面/手机远程常用 Shift+Insert 粘贴
        self.ent_api_key.bind("<Shift-Insert>", lambda e: self._paste_api_key())

        key_row = ttk.Frame(llm_frame)
        key_row.pack(fill="x", pady=(0, 2))
        self.btn_api_key_paste = ttk.Button(key_row, text="粘贴", width=6,
                                            command=self._paste_api_key)
        self.btn_api_key_paste.pack(side="left", padx=(0, 2))
        self.btn_api_key_copy = ttk.Button(key_row, text="复制", width=6,
                                           command=self._copy_api_key)
        self.btn_api_key_copy.pack(side="left", padx=2)
        self.btn_api_key_clear = ttk.Button(key_row, text="清空", width=6,
                                            command=lambda: self.api_key_var.set(""))
        self.btn_api_key_clear.pack(side="left", padx=2)
        self.var_show_key = tk.BooleanVar(value=True)
        self.chk_show_key = ttk.Checkbutton(key_row, text="明文显示",
                                            variable=self.var_show_key,
                                            command=self._toggle_api_key_show)
        self.chk_show_key.pack(side="left", padx=4)

        self.btn_api_key = ttk.Button(llm_frame, text="保存密钥", command=self._on_save_api_key)
        self.btn_api_key.pack(fill="x", pady=2)
        self.lbl_api_state = ttk.Label(
            llm_frame,
            text="API 状态: " + ("已配置密钥" if self.llm.has_api_key() else "未配置密钥"),
            foreground=GREEN if self.llm.has_api_key() else GRAY)
        self.lbl_api_state.pack(anchor="w", pady=(0, 2))
        self._sync_backend_widgets()

        # 自我演化 v2
        evo_frame = ttk.LabelFrame(scrollable, text="自我演化 v2", padding=5)
        evo_frame.pack(fill="x", pady=3, padx=6)
        ttk.Label(evo_frame, text="训练轮次:").pack(anchor="w")
        self.spin_epochs = tk.Spinbox(evo_frame, from_=1, to=100, width=8,
                                      font=("Microsoft YaHei UI", 9))
        self.spin_epochs.delete(0, "end")
        self.spin_epochs.insert(0, "5")
        self.spin_epochs.pack(anchor="w")
        ttk.Label(evo_frame, text="矛盾率:").pack(anchor="w")
        self.scale_contra = tk.Scale(evo_frame, from_=0.0, to=1.0, resolution=0.01,
                                     orient="horizontal", showvalue=True,
                                     font=("Microsoft YaHei UI", 9),
                                     bg="#ffffff", highlightthickness=0)
        self.scale_contra.set(0.3)
        self.scale_contra.pack(fill="x")
        ttk.Button(evo_frame, text="开始演化", command=self._on_evolve_once).pack(fill="x", pady=2)
        self.auto_evo_btn = ttk.Button(evo_frame, text="启动自主演化引擎",
                                       command=self._toggle_auto_evo_engine)
        self.auto_evo_btn.pack(fill="x", pady=2)
        # GUI 启动时自动运行自主演化引擎（2026-10-16 四改：默认开，修复重启后
        # 演化链路不自激活、用户反馈"上面窗口没启动"；仍可随时取消勾选）
        self.auto_start_evo_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(evo_frame, text="GUI 启动时自动运行自主演化",
                        variable=self.auto_start_evo_var).pack(anchor="w", pady=1)
        ttk.Button(evo_frame, text="论文循环演化", command=self._on_paper_evolve).pack(fill="x", pady=2)
        self.lbl_loss = ttk.Label(evo_frame, text="损失: --")
        self.lbl_loss.pack(anchor="w")
        # 技能库可见性：自主演化面板内直接展示技能数量，避免用户误以为无技能
        self.lbl_skill_count = ttk.Label(evo_frame, text="技能库: --", foreground="#2e7d32")
        self.lbl_skill_count.pack(anchor="w")
        ttk.Button(evo_frame, text="刷新技能库", command=self._refresh_skill_status).pack(fill="x", pady=2)

        # AGI v8.0 好奇心引擎
        curiosity_frame = ttk.LabelFrame(scrollable, text="AGI v8.0 好奇心引擎", padding=5)
        curiosity_frame.pack(fill="x", pady=3, padx=6)
        self.scale_curiosity = tk.Scale(curiosity_frame, from_=0, to=10, resolution=0.5,
                                        orient="horizontal", showvalue=False,
                                        font=("Microsoft YaHei UI", 9),
                                        bg="#ffffff", highlightthickness=0,
                                        command=lambda v: self._on_curiosity(float(v)))
        self.scale_curiosity.set(5.0)
        self.scale_curiosity.pack(fill="x")
        self.lbl_curiosity = ttk.Label(curiosity_frame, text="好奇心级别: 5.0/10",
                                       font=("Microsoft YaHei UI", 9))
        self.lbl_curiosity.pack(anchor="w")

        # 工具箱
        tool_frame = ttk.LabelFrame(scrollable, text="工具箱", padding=5)
        tool_frame.pack(fill="x", pady=3, padx=6)
        tool_lb_row = ttk.Frame(tool_frame)
        tool_lb_row.pack(fill="x")
        self.tool_listbox = tk.Listbox(tool_lb_row, height=6, font=("Consolas", 8))
        self.tool_listbox.pack(side="left", fill="x", expand=True)
        tool_sb = ttk.Scrollbar(tool_lb_row, orient="vertical",
                                command=self.tool_listbox.yview)
        tool_sb.pack(side="right", fill="y")
        self.tool_listbox.config(yscrollcommand=tool_sb.set)
        self.tool_listbox.bind(
            "<MouseWheel>",
            lambda e: self.tool_listbox.yview_scroll(int(-e.delta / 120), "units"))
        ttk.Label(tool_frame, text="工具参数:").pack(anchor="w")
        self.tool_input = tk.Text(tool_frame, height=2, font=("Consolas", 9))
        self.tool_input.pack(fill="x")
        ttk.Button(tool_frame, text="执行工具", command=self._execute_selected_tool).pack(fill="x", pady=2)
        ttk.Button(tool_frame, text="📷 识别图片文字", command=self._ocr_from_gui).pack(fill="x", pady=2)

        # 插件系统
        plug_frame = ttk.LabelFrame(scrollable, text="插件系统", padding=5)
        plug_frame.pack(fill="x", pady=3, padx=6)
        self.plugin_listbox = tk.Listbox(plug_frame, height=6, font=("Consolas", 8))
        self.plugin_listbox.pack(fill="x")
        self.plugin_listbox.bind(
            "<MouseWheel>",
            lambda e: self.plugin_listbox.yview_scroll(int(-e.delta / 120), "units"))
        ttk.Button(plug_frame, text="插件操作", command=self._plugin_action).pack(fill="x", pady=2)
        ttk.Button(plug_frame, text="加载插件(.py)", command=self._load_plugin).pack(fill="x", pady=2)

        # 持久化记忆
        memory_frame = ttk.LabelFrame(scrollable, text="持久化记忆", padding=5)
        memory_frame.pack(fill="x", pady=3, padx=6)
        ttk.Button(memory_frame, text="显示记忆统计", command=self._show_memory_stats).pack(fill="x", pady=1)
        ttk.Button(memory_frame, text="加载历史对话", command=self._load_history_to_chat).pack(fill="x", pady=1)
        ttk.Button(memory_frame, text="清空记忆", command=self._clear_memory).pack(fill="x", pady=1)

        # 自动化引擎
        auto_frame = ttk.LabelFrame(scrollable, text="自动化引擎", padding=5)
        auto_frame.pack(fill="x", pady=3, padx=6)
        self.auto_listbox = tk.Listbox(auto_frame, height=4, font=("Consolas", 8))
        self.auto_listbox.pack(fill="x")
        # 长时间工作流：运行状态实时回显（后台线程执行，界面不冻结）
        self.auto_status = tk.StringVar(value="空闲")
        tk.Label(auto_frame, textvariable=self.auto_status,
                 font=("Microsoft YaHei UI", 9), fg=ACCENT, anchor="w",
                 wraplength=220, justify="left").pack(fill="x", pady=(2, 0))
        self.auto_run_btn = ttk.Button(auto_frame, text="运行工作流", command=self._run_workflow)
        self.auto_run_btn.pack(fill="x", pady=2)
        ttk.Button(auto_frame, text="打开执行日志", command=lambda: self._open_dir(config.LOGS_DIR)).pack(fill="x", pady=2)

        # 子代理系统（武光衡(WGH)智能体系列）[WGH V8 全面落地 · F4+M4] 完整控制台
        # 六角色能力清单 + 最近 artifacts + 产物状态流转按钮 + 一键自主循环 + 待办目标数
        agent_frame = ttk.LabelFrame(scrollable, text="武光衡(WGH)智能体系统控制台", padding=5)
        agent_frame.pack(fill="x", pady=3, padx=6)
        self.agent_listbox = tk.Listbox(agent_frame, height=6, font=("Consolas", 8))
        self.agent_listbox.pack(fill="x")
        self.subagent_status = tk.StringVar(value="空闲")
        self.agent_status_label = tk.Label(agent_frame, textvariable=self.subagent_status,
                                           font=("Microsoft YaHei UI", 9), fg=ACCENT, anchor="w")
        self.agent_status_label.pack(fill="x", pady=(2, 0))
        self.wgh_pending_goals_var = tk.StringVar(value="待办目标: -")
        self.wgh_pending_goals_label = tk.Label(agent_frame, textvariable=self.wgh_pending_goals_var,
                                                font=("Microsoft YaHei UI", 9), fg="#f0b36a", anchor="w")
        self.wgh_pending_goals_label.pack(fill="x")
        self.wgh_artifacts_listbox = tk.Listbox(agent_frame, height=4, font=("Consolas", 8))
        self.wgh_artifacts_listbox.pack(fill="x", pady=(3, 0))
        ttk.Button(agent_frame, text="刷新控制台", command=self._wgh_console_refresh).pack(fill="x", pady=2)
        wgh_btns = ttk.Frame(agent_frame)
        wgh_btns.pack(fill="x")
        ttk.Button(wgh_btns, text="推进Draft产物", command=self._wgh_promote_drafts).pack(
            side="left", fill="x", expand=True, padx=(0, 1))
        ttk.Button(wgh_btns, text="一键自主循环", command=self._wgh_run_autoloop).pack(
            side="left", fill="x", expand=True, padx=(1, 0))
        ttk.Button(agent_frame, text="打开产物目录",
                   command=lambda: self._open_dir(config.PROJECT_ROOT / "sandbox" / "wgh_artifacts")).pack(fill="x", pady=2)

        # 思想实验
        exp_frame = ttk.LabelFrame(scrollable, text="思想实验", padding=5)
        exp_frame.pack(fill="x", pady=3, padx=6)
        ttk.Button(exp_frame, text="井中观天 v2", command=self.run_well_experiment).pack(fill="x", pady=1)
        ttk.Button(exp_frame, text="意识熵 S_c 演示", command=self.run_sc_demo).pack(fill="x", pady=1)
        ttk.Button(exp_frame, text="波函数坍缩", command=self.run_collapse_demo).pack(fill="x", pady=1)

        # 规律库
        pat_frame = ttk.LabelFrame(scrollable, text="规律库", padding=5)
        pat_frame.pack(fill="both", expand=True, pady=3, padx=6)
        # 物理产物查看入口：日志 / 技能库 / 生成图片一键打开
        pat_btns = ttk.Frame(pat_frame)
        pat_btns.pack(fill="x", pady=(0, 2))
        ttk.Button(pat_btns, text="打开技能库",
                   command=lambda: self._open_dir(config.SKILLS_DIR)).pack(
            side="left", fill="x", expand=True, padx=1)
        ttk.Button(pat_btns, text="打开日志",
                   command=lambda: self._open_dir(config.LOGS_DIR)).pack(
            side="left", fill="x", expand=True, padx=1)
        ttk.Button(pat_btns, text="打开产物",
                   command=lambda: self._open_dir(
                       os.path.join(config.PROJECT_ROOT, "temp", "generated"))).pack(
            side="left", fill="x", expand=True, padx=1)
        self.pattern_text = tk.Text(pat_frame, height=8, width=38, font=("Consolas", 8),
                                    bg="#1a1a2e", fg="#e0e0e0", wrap="word")
        self.pattern_text.pack(fill="both", expand=True)

        self._refresh_tool_listbox()
        self._refresh_plugin_listbox()
        self._refresh_auto_listbox()
        self._refresh_agent_listbox()
        self._update_pattern_text()
        self._refresh_skill_status()

    def _build_right(self, parent: ttk.Frame):
        # 右侧 Notebook：四标签页（对照 v7 标签名）
        notebook = ttk.Notebook(parent)
        notebook.pack(fill="both", expand=True, padx=(0, 6), pady=6)

        # Tab 1: 对话 + 工具
        tab_chat = ttk.Frame(notebook, style="Right.TFrame")
        notebook.add(tab_chat, text="💬 对话 + 工具")
        self._build_chat_tab(tab_chat)

        # Tab 2: 演化监控
        tab_evo = ttk.Frame(notebook, style="Right.TFrame")
        notebook.add(tab_evo, text="📈 演化监控")
        self._build_evo_tab(tab_evo)

        # Tab 3: 意识熵可视化
        tab_net = ttk.Frame(notebook, style="Right.TFrame")
        notebook.add(tab_net, text="🧠 意识熵可视化")
        self._build_net_tab(tab_net)

        # Tab 4: 自动化
        tab_auto = ttk.Frame(notebook, style="Right.TFrame")
        notebook.add(tab_auto, text="🤖 自动化")
        self._build_auto_tab(tab_auto)

        # Tab 5: 防御（对抗免疫层 P0）
        tab_defense = ttk.Frame(notebook, style="Right.TFrame")
        notebook.add(tab_defense, text="🛡️ 防御")
        self._build_defense_tab(tab_defense)

        # Tab 6: 思维逻辑链双区显示（P2 改造三：上区=思维逻辑链+黑盒可视化放大，
        # 下区=wgh 任务信号日志）
        tab_chain = ttk.Frame(notebook, style="Right.TFrame")
        notebook.add(tab_chain, text="🧬 思维逻辑链")
        self._build_chain_tab(tab_chain)

        # Tab 7: V8 沙箱只读监控（2026-10-22，纯展示不控制循环）
        tab_sandbox = ttk.Frame(notebook, style="Right.TFrame")
        notebook.add(tab_sandbox, text="⛶ 沙箱监控")
        self._build_sandbox_monitor_tab(tab_sandbox)

        # Tab 8: RSI 沙箱可追溯（[V8-TRACE-REBUILD-20261025] 基于真实数据只读重建，
        # 恢复 2026-10-23 TRACE-FIX 丢失的面板；数据源缺失时显示占位，不写数据）
        tab_trace = ttk.Frame(notebook, style="Right.TFrame")
        notebook.add(tab_trace, text="📜 RSI 沙箱可追溯")
        self._build_sandbox_trace_tab(tab_trace)

        # [V8-GITHUB-INGEST-STEP2 2026-10-29] Tab 9：GitHub 代码收录（零允许清单全自动）
        # 默认 GITHUB_INGEST_ENABLED=True 已启用；关闭态仅渲染入口占位（按钮灰显），不发网络。
        tab_gh = ttk.Frame(notebook, style="Right.TFrame")
        notebook.add(tab_gh, text="📦 GitHub 收录")
        self._build_github_ingest_tab(tab_gh)

        # [P0-C3 2026-11-17] 诚实降级：本面板当前仅为占位骨架（登记/运行/评分/PR
        # 跳转均未实现），改为按 stirrup_available() 决定是否注入页签；关态不再向
        # 用户展示一个不可用的"评测"入口。此前此处注释称"默认已启用"，与
        # GuiStirrupMixin.STIRRUP_ENABLED=False 的实际取值矛盾，一并更正。
        # 功能实现完成并把 STIRRUP_ENABLED 置 True 后页签自动出现，无需再改本文件。
        if stirrup_available():
            tab_stirrup = ttk.Frame(notebook, style="Right.TFrame")
            notebook.add(tab_stirrup, text="🧪 Stirrup 评测")
            self.build_stirrup_tab(tab_stirrup)


    # ==================================================================
    # 阶段3b（2026-09-29）：多话题（对话话题）入口
    # 设计要点：开关/上限/默认话题全部运行期动态读取（config 覆盖即时生效）；
    # 话题关闭时话题栏不构建、core.chat 调用退回单参形态（改造前行为）。
    # ==================================================================
















    # ------------------------------------------------------------------
    # 自动化操作（任务2：好奇心目标 / 自我诊断 / 演化循环）
    # ------------------------------------------------------------------






    # ------------------------------------------------------------------
    # 数据刷新
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # v7 面板功能（工具箱 / 插件 / 记忆 / 自动化 / 子代理 / 思想实验 / 规律库）
    # ------------------------------------------------------------------





















    # ------------------------------------------------------------------
    # [WGH V8 全面落地 · F4+M4 + M5 + F3/F5] WGH 控制台 / 后台每日例行
    # ------------------------------------------------------------------











    # v7 聊天区辅助






    # ------------------------------------------------------------------
    # P0 意识熵参考面板（2026-09-29 起：S_c 参与防御判定 · 升级因子加权，非唯一判据）
    # 数据源：core.entropy（任务轮真实 S_c，独立于演化引擎 last_metrics）
    # 参与链路：exfil_guard.compute_sc_escalation（评分乘性加权）+
    #           exfil_guard.is_strict_mode（strict 门提升）；由 EXFIL_SC_ENABLE 控制
    # ------------------------------------------------------------------








    # ------------------------------------------------------ 远程访问令牌(GUI)

















    # ------------------------------------------------------------------
    # 意识网可视化
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # P2 双区页：思维逻辑链 + 意识熵黑盒解说 + wgh 任务信号日志（只读展示）
    # ------------------------------------------------------------------
    _WGH_EVENT_TAIL = 30  # wgh 日志尾部展示条数


    # ------------------------------------------------------------------
    # 长时自动化任务并行窗口（2026-10-13）
    # ------------------------------------------------------------------









    # ------------------------------------------------------------------
    # V8 熵驱动递归迭代叠加（只读展示，不实例化 SelfIterationEngine）
    # ------------------------------------------------------------------
    _ENTROPY_ITER_TRACE_REFRESH_S = 5.0   # trace 文件读取节流（与主刷新 2s 错峰，更缓）





    # ------------------------------------------------------------------
    # 对话逻辑
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # 本体完整性守卫自动吸收（守卫线程发现外部修改时不再弹窗）
    # ------------------------------------------------------------------












    # =====================================================================
    # 语音输入：点击 🎤 开始录音（后台线程 pyaudio），再次点击停止并转写
    # =====================================================================





















    # ------------------------------------------------------------------
    # 动图播放（GIF / 动画 WebP）：Label.configure 逐帧换图，不改动文本结构
    # ------------------------------------------------------------------






    # ------------------------------------------------------------------
    # 自我演化逻辑
    # ------------------------------------------------------------------







    # 开放任务池种子（原 14 条 + 新域/新变体，写入 memory/evolution/open_task_pool.json）
    _OPEN_POOL_SEED = [
        # math/calculator 原模板
        ("math", "计算圆周率×自然对数底", {"expression": "3.14159 * 2.71828"}, "calculator"),
        ("math", "验证勾股定理数值差", {"expression": "5**2 - (3**2 + 4**2)"}, "calculator"),
        ("math", "计算黄金比例", {"expression": "(1 + 5**0.5) / 2"}, "calculator"),
        ("math", "计算2的10次方", {"expression": "2**10"}, "calculator"),
        # math 扩展（真实可执行）
        ("math", "验证平方差恒等式", {"expression": "(25**2 - 16**2) - (25 - 16) * (25 + 16)"}, "calculator"),
        ("math", "计算6的阶乘", {"expression": "6*5*4*3*2*1"}, "calculator"),
        ("math", "计算平均增长率", {"expression": "(1.12*1.08*1.15)**(1/3) - 1"}, "calculator"),
        ("math", "计算三数调和平均数", {"expression": "3 / (1/4 + 1/6 + 1/8)"}, "calculator"),
        ("math", "验证等差数列求和公式", {"expression": "sum(range(1, 101)) - 100*101/2"}, "calculator"),
        # code/code_exec 原模板
        ("code", "生成前20个斐波那契数", {"code": "a,b=0,1\nfor _ in range(20): print(a, end=' '); a,b=b,a+b\nprint()"}, "code_exec"),
        ("code", "计算平方和1~50", {"code": "print(sum(i**2 for i in range(1,51)))"}, "code_exec"),
        ("code", "模拟掷骰子100次", {"code": "import random\nr=[random.randint(1,6) for _ in range(100)]\nprint(f'Mean: {sum(r)/len(r):.2f}')"}, "code_exec"),
        # code 扩展
        ("code", "输出1到100内质数个数", {"code": "print(sum(1 for i in range(2,101) if all(i%j for j in range(2,int(i**0.5)+1))))"}, "code_exec"),
        ("code", "验证随机均值接近0.5", {"code": "import random\nv=[random.random() for _ in range(200)]\nprint(abs(sum(v)/200-0.5)<0.1)"}, "code_exec"),
        ("code", "模拟抛硬币500次正面比例", {"code": "import random\nv=[random.choice(['H','T']) for _ in range(500)]\nprint(v.count('H')/500)"}, "code_exec"),
        ("code", "生成前10个水仙花数", {"code": "n=0\nfor i in range(100,100000):\n s=sum(int(d)**len(str(i)) for d in str(i))\n if s==i:\n  print(i,end=' '); n+=1\n  if n>=10: break\nprint()"}, "code_exec"),
        # data/data_analysis 原模板
        ("data", "统计演化数据的数值特征", {"data": "0.05,0.04,0.06,0.03,0.07,0.02,0.05,0.04", "operation": "describe"}, "data_analysis"),
        ("data", "分析线性数据", {"data": "1,2,3,4,5,6,7,8,9,10", "operation": "describe"}, "data_analysis"),
        ("data", "分析正态数据", {"data": "45,52,48,50,51,49,47,53,50,50", "operation": "describe"}, "data_analysis"),
        # data 扩展
        ("data", "分析演化耗时序列", {"data": "0.05,0.04,0.06,0.03,0.07,0.02,0.05,0.04,0.06,0.03", "operation": "describe"}, "data_analysis"),
        ("data", "分析均匀数据稳定性", {"data": "5,7,6,8,7,9,8,6,7,7,5,6", "operation": "describe"}, "data_analysis"),
        ("data", "分析偏态数据分布", {"data": "1,2,2,3,3,3,4,4,4,4,5,5,5,6,7,9,12", "operation": "describe"}, "data_analysis"),
        # system / sc / file 原模板
        ("system", "获取系统与GPU状态", {}, "system_info"),
        ("sc", "分析意识熵状态", {"action": "summary"}, "consciousness_entropy"),
        ("file", "写入演化探针数据", {"path": "memory/evolution/auto_evo_probe.txt", "content": "Evolution auto loop probe (V8 open pool task)\n"}, "file_write"),
        ("file", "读取演化探针数据", {"path": "memory/evolution/auto_evo_probe.txt"}, "file_read"),
        # file 扩展（读取真实演化状态文件）
        ("file", "读取能力矩阵状态", {"path": "memory/evolution/capability_matrix.json"}, "file_read"),
        ("file", "读取演化元策略快照", {"path": "memory/evolution/meta_strategy.json"}, "file_read"),
        ("file", "读取经验索引头", {"path": "memory/evolution/experience_index.json"}, "file_read"),
        # 新 (域, 工具) 组合：形成新聚类 → 提炼层首次结晶新技能（增长来源之二）
        ("data", "用代码计算数据集标准差", {"code": "import random, statistics\nv=[random.gauss(50,8) for _ in range(120)]\nprint(round(statistics.stdev(v),4))"}, "code_exec"),
        ("system", "用代码统计CPU核心数与内存量", {"code": "import os\nprint('cores', os.cpu_count())"}, "code_exec"),
        ("sc", "用代码计算意识熵代理指标", {"code": "import math\nS=1.0;I=0.31;b=1.618\nprint(round((I/b)*math.log(1+S),6))"}, "code_exec"),
        ("code", "检查技能库条目规模", {"path": "memory/skills_library.json"}, "file_read"),
        ("math", "将计算结果写入探针文件", {"path": "memory/evolution/math_probe.txt", "content": "Math probe by code result writer\n"}, "file_write"),
        ("evolution", "读取演化指标行数", {"path": "memory/evolution/metrics.jsonl"}, "file_read"),
    ]
    _OPEN_POOL_PATH = os.path.join("memory", "evolution", "open_task_pool.json")
    # V7 克隆（v20260907）：开放任务池不设封顶——对齐 V7 无界域枚举，
    # 任务池持续接收 dynamic/用户/好奇心注入任务，技能随新任务文本持续增长。
    _OPEN_POOL_MAX = None

















    # ------------------------------------------------------------------
    # 好奇心引擎
    # ------------------------------------------------------------------

    def _bind_keys(self):
        self.root.bind("<Control-l>", lambda e: self._on_edit())

    # ------------------------------------------------------------------
    # 关闭清理
    # ------------------------------------------------------------------
    def on_close(self):
        self._evo_stop.set()
        self.root.destroy()



# --------------------------------------------------------------------------
# [FIX-GUI-SINGLE-INSTANCE-2026-09-29] 单实例互斥（Windows 命名 Mutex）
# 背景：原 main() 无任何互斥，1985 端口被占时 _find_free_port 会静默顺延到 1986
#       并照常弹窗；叠加看门狗追加式重启，导致"每次启动出现两个 GUI 窗口"。
# 口径：命中已有实例时，先把已有主窗提到前台，然后**直接退出**本次启动，
#       不再顺延端口另开窗口。开关走 config.GUI_SINGLE_INSTANCE_ENABLED
#       （默认 True；置 False 即退回旧行为，可多开）。
# 容错：非 Windows / ctypes 异常一律优雅降级为原行为，不阻塞启动。
# --------------------------------------------------------------------------
_GUI_SINGLE_INSTANCE_MUTEX = "Local\\IRE_AGI_V8_DesktopGUI_SingleInstance"
_GUI_WINDOW_TITLE_MARKER = "IRE-AGI v8.0"


def _single_instance_enabled() -> bool:
    """读取单实例开关（config 异常时默认 True，与看门狗 _cfg 同风格）。"""
    try:
        return bool(getattr(config, "GUI_SINGLE_INSTANCE_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


def _acquire_single_instance_mutex():
    """创建/打开命名 Mutex，返回 (handle, already_running)。

    already_running=True 表示已有进程持有同名 Mutex（即已有 GUI 实例在运行）。
    """
    if os.name != "nt":
        return None, False
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL,
                                          wintypes.LPCWSTR]
        handle = kernel32.CreateMutexW(None, True, _GUI_SINGLE_INSTANCE_MUTEX)
        err = int(ctypes.get_last_error())
        if not handle:
            return None, False
        return handle, bool(err == 183)      # ERROR_ALREADY_EXISTS
    except Exception:  # noqa: BLE001
        return None, False


def _release_single_instance_mutex(handle) -> None:
    """显式释放互斥句柄（进程退出时系统亦会自动回收）。"""
    if handle is None or os.name != "nt":
        return
    try:
        import ctypes
        ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(handle)
    except Exception:  # noqa: BLE001
        pass


def _activate_existing_window() -> bool:
    """把已在运行的 GUI 主窗提到前台（失败静默返回 False，不影响退出）。"""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
    except Exception:  # noqa: BLE001
        return False
    found = []

    def _cb(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            n = int(user32.GetWindowTextLengthW(hwnd))
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            if str(buf.value or "").startswith(_GUI_WINDOW_TITLE_MARKER):
                found.append(hwnd)
        except Exception:  # noqa: BLE001
            pass
        return True

    try:
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND,
                                         wintypes.LPARAM)
        user32.EnumWindows(WNDENUMPROC(_cb), 0)
    except Exception:  # noqa: BLE001
        return False
    if not found:
        return False
    try:
        hwnd = found[0]
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)       # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:  # noqa: BLE001
        return False


def main():
    # [FIX-GUI-SINGLE-INSTANCE-2026-09-29] 单实例互斥：命中已有实例 → 激活已有窗口后
    # 直接退出，不再顺延端口另开窗口（开关 config.GUI_SINGLE_INSTANCE_ENABLED）。
    _mutex_handle = None
    if _single_instance_enabled():
        _mutex_handle, _already_running = _acquire_single_instance_mutex()
        if _already_running:
            _activate_existing_window()
            print("[IRE-AGI] 检测到已有 GUI 实例在运行，已激活其窗口并退出本次启动。")
            return
    # 高 DPI 适配：先声明系统 DPI 感知，再按实际缩放调整 tk 坐标比例，
    # 避免 Windows 125%/150% 缩放下文字物理变大而面板宽度未等比放大导致文字被裁切
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    try:
        from ctypes import windll
        try:
            dpi = windll.user32.GetDpiForWindow(root.winfo_id())
            if dpi and dpi != 96:
                root.tk.call('tk', 'scaling', dpi / 72.0)
        except Exception:
            pass
    except Exception:
        pass
    gui = MainGUI(root)
    root.protocol("WM_DELETE_WINDOW", gui.on_close)
    try:
        root.mainloop()
    finally:
        # [FIX-GUI-SINGLE-INSTANCE-2026-09-29] 退出即释放单实例互斥
        _release_single_instance_mutex(_mutex_handle)


if __name__ == "__main__":
    main()

