"""gui_misc_mixin: V8 自演化引擎自动补全的模块说明（self_code 生成，纯增量、可回滚）。"""
# desktop_gui_parts/gui_misc_mixin.py —— P2-1 拆分产物：MainGUI MiscMixin 职责方法（原样迁出，不改业务逻辑）
from __future__ import annotations

from desktop_gui_parts.common import *  # noqa: F401,F403
__all__ = ["MiscMixin"]


class MiscMixin:
    def _log_diag(self, text: str) -> None:
        try:
            with open(os.path.join(PROJECT_ROOT, "logs", "gui_diag.log"), "a",
                      encoding="utf-8") as f:
                f.write(f"{time.strftime('%H:%M:%S')} {text}\n")
        except Exception:
            pass


    def _set_heal_status(self, message: str) -> None:
        """P1-4 启动自愈结果回显到状态栏（主线程内调用，尽力而为不抛错）。

        status=>ok/healed   绿色 · Ollama 服务已就绪/已自愈
        status=>warning     红色 · Ollama 仍不可达（仅告警，GUI 已继续启动）
        status=>skipped     灰色 · 已跳过（非 Ollama 后端或开关关闭）
        """
        try:
            base = getattr(self, "sc_status_label", None)
            if base is None:
                return
            m = str(message or "")
            if "跳过" in m:
                color = GRAY
                hint = "Ollama 自愈: 跳过"
            elif "仍不可达" in m or "仍未就绪" in m or "无法自动拉起" in m:
                color = RED
                hint = "Ollama 自愈: 失败，请手动启动 Ollama"
            else:
                color = GREEN
                hint = "Ollama 自愈: 已就绪"
            cur = base.cget("text")
            if "VRAM" in cur:
                base.config(text=cur.split("| VRAM")[0] + "| VRAM-- | "
                            + hint, foreground=color)
            else:
                base.config(text=cur + " | " + hint, foreground=color)
        except Exception:  # noqa: BLE001
            pass


    def _find_input_device(self, pa):
        """枚举第一个可用麦克风设备索引（不硬编码，规避设备漂移）"""
        for i in range(pa.get_device_count()):
            try:
                if pa.get_device_info_by_index(i).get("maxInputChannels", 0) > 0:
                    return i
            except Exception:
                continue
        return None


    def _toggle_voice_input(self):
        """🎤 三态：生成中=取消；空闲=开始录音；录音中=停止并识别"""
        if self._voice_busy:
            return  # 正在转写，忽略重复点击
        if self._recording:
            # 第二击：停止录音 → 后台转写
            self._recording = False
            self._voice_busy = True
            self._mic_btn.config(text="⏳", state="disabled")
            self._append_sys("正在识别语音...")
            threading.Thread(target=self._voice_finish_and_transcribe,
                             daemon=True).start()
            return
        if self._busy:
            # 生成进行中：保留原取消语义
            self._on_cancel()
            return
        # 第一击：开始后台录音
        try:
            self._voice_err = None
            self._voice_frames = []
            self._recording = True
            self._voice_thread = threading.Thread(
                target=self._voice_record_worker, daemon=True)
            self._voice_thread.start()
        except Exception as e:
            self._recording = False
            self._append_sys(f"语音启动失败: {e}")
            return
        self._mic_btn.config(text="⏹")
        self._append_sys("正在录音... 再次点击 🎤 停止并识别")


    def _voice_record_worker(self):
        """后台线程：raw pyaudio 持续录音（立体声→后处理转单声道+增益）"""
        import pyaudio
        p = None
        stream = None
        try:
            p = pyaudio.PyAudio()
            try:
                # 优先系统默认输入设备
                stream = p.open(format=pyaudio.paInt16, channels=2, rate=16000,
                                input=True, frames_per_buffer=1024,
                                input_device_index=None)
            except Exception:
                dev_idx = self._find_input_device(p)
                if dev_idx is None:
                    raise RuntimeError("未找到可用麦克风输入设备")
                stream = p.open(format=pyaudio.paInt16, channels=2, rate=16000,
                                input=True, frames_per_buffer=1024,
                                input_device_index=dev_idx)
            frames = []
            while self._recording:
                data = stream.read(1024, exception_on_overflow=False)
                frames.append(data)
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass
            self._voice_frames = frames
        except Exception as e:
            self._recording = False
            self._voice_frames = []
            self._voice_err = str(e)
        finally:
            try:
                if stream:
                    stream.close()
            except Exception:
                pass
            try:
                if p:
                    p.terminate()
            except Exception:
                pass


    def _voice_finish_and_transcribe(self):
        """后台：收尾录音 → PCM 单声道+增益 → faster-whisper 转写 → 回主线程"""
        import struct
        frames = list(self._voice_frames)
        err = self._voice_err
        if self._voice_thread and self._voice_thread.is_alive():
            self._voice_thread.join(timeout=4)
        if err:
            self.root.after(0, lambda: self._voice_result(False, f"录音失败: {err}"))
            return
        if not frames:
            self.root.after(0, lambda: self._voice_result(False, "未采集到录音数据"))
            return
        all_data = b"".join(frames)
        if len(all_data) < 3200:
            self.root.after(0, lambda: self._voice_result(False, "录音太短或为空，请再说一次"))
            return
        # 立体声 → 单声道 + 增益补偿（Windows 麦克风电平偏低）
        samples = struct.unpack(f"<{len(all_data)//2}h", all_data)
        mono = []
        gain = 15
        for i in range(0, len(samples) - 1, 2):
            s = (samples[i] + samples[i + 1]) // 2
            s = min(max(s * gain, -32768), 32767)
            mono.append(s)
        pcm = struct.pack(f"<{len(mono)}h", *mono)
        try:
            import numpy as np
            audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
            model = self._get_voice_model()
            segments, _info = model.transcribe(
                audio, language="zh", beam_size=5, vad_filter=True)
            text = "".join(seg.text for seg in segments).strip()
        except Exception as e:
            self.root.after(0, lambda: self._voice_result(False, f"语音识别失败: {e}"))
            return
        if not text:
            self.root.after(0, lambda: self._voice_result(False, "未识别到有效语音"))
            return
        self.root.after(0, lambda: self._voice_result(True, text))


    def _get_voice_model(self):
        """懒加载 faster-whisper small 模型（hf-mirror 兜底，优先 CUDA）"""
        if self._voice_model is None:
            import os
            os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
            # Windows: ctranslate2 加载 cuBLAS/cuDNN DLL 需将其目录加入 PATH
            try:
                import site as _site
                _dll_dirs = []
                for _sp in _site.getsitepackages():
                    _nv = os.path.join(_sp, "nvidia")
                    if os.path.isdir(_nv):
                        for _name in os.listdir(_nv):
                            _b = os.path.join(_nv, _name, "bin")
                            if os.path.isdir(_b):
                                _dll_dirs.append(_b)
                    _ll = os.path.join(_sp, "llama_cpp", "lib")
                    if os.path.isdir(_ll):
                        _dll_dirs.append(_ll)
                if _dll_dirs:
                    os.environ["PATH"] = ";".join(_dll_dirs) + ";" + os.environ.get("PATH", "")
            except Exception:
                pass
            from faster_whisper import WhisperModel
            try:
                import ctranslate2
                if ctranslate2.get_cuda_device_count() > 0:
                    self._voice_model = WhisperModel(
                        "small", device="cuda", compute_type="float16")
                else:
                    self._voice_model = WhisperModel(
                        "small", device="cpu", compute_type="int8")
            except Exception:
                self._voice_model = WhisperModel(
                    "small", device="cpu", compute_type="int8")
        return self._voice_model


    def _voice_result(self, ok: bool, text: str):
        """主线程回调：恢复按钮并呈现识别结果"""
        self._voice_busy = False
        self._mic_btn.config(text="🎤", state="normal")
        if ok:
            self.chat_input.delete("1.0", "end")
            self.chat_input.insert("1.0", text)
            self._append_sys(f"语音识别: {text}")
        else:
            self._append_sys(f"语音错误: {text}")


    def _clear_busy_placeholder(self) -> None:
        """CHAIN_RESET_FIX2: 清理 busy_ph 占位行并归零计数（停止/自愈/异常兜底共用）。

        占位区间由 tag 标记；删除标记 + 删除文本行 + 归零基数，确保"输入中 N字符"
        不会跨轮残留或接续累计。必须主线程调用（内部直接操作 Tk Text）。
        """
        try:
            if not hasattr(self, "chat_text"):
                return
            rng = self.chat_text.tag_ranges("busy_ph")
            if rng:
                _s = str(rng[0])
                self.chat_text.config(state="normal")
                self.chat_text.delete(_s, _s + " lineend")
                self.chat_text.tag_delete("busy_ph")
                self.chat_text.config(state="disabled")
            else:
                self.chat_text.tag_delete("busy_ph")
            self._busy_ph_chars = 0
            self._busy_ph_base = 0
            self._log_diag("CHAIN_RESET_FIX2: busy placeholder cleared")
        except Exception:  # noqa: BLE001
            pass
