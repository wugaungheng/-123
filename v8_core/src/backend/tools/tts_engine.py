# -*- coding: utf-8 -*-
"""TTS 语音播报引擎（2026-10-25 P1/P2 落地：文字语音播报 + 语音对话闭环）。

架构：单播报线程 + 队列 + 打断标志，speak() 仅入队，播放线程串行消费。
- 主引擎 edge-tts（在线合成 MP3，中文自然度最高；bing 端点实测可达）
- 兜底 SAPI5（Windows 内置，pywin32 直调，完全离线；edge-tts 失败自动降级）
- 新 speak() 自动打断上一句（清队列 + 置打断标志，播放循环轮询退出）
- 合成 / 解码 / 播放全部在后台线程，绝不阻塞 GUI 主线程
- 状态经 on_state 回调通知（GUI 侧需自行用 root.after 转主线程）

模块级单例：``from backend.tools.tts_engine import tts_engine``。
"""
from __future__ import annotations

import os
import queue
import re
import threading
import time
from pathlib import Path
__all__ = ["clean_speech_text", "TTSEngine", "synthesize_mp3"]

try:  # 兼容工程两种导入路径
    from backend import config
except Exception:  # noqa: BLE001
    try:
        import config
    except Exception:  # noqa: BLE001
        config = None


def _cfg(name, default):
    try:
        if config is not None:
            return getattr(config, name, default)
    except Exception:  # noqa: BLE001
        pass
    return default


def _engine_root() -> Path:
    """定位工程根（backend/tools/tts_engine.py -> root）。"""
    return Path(__file__).resolve().parent.parent.parent


def _default_log_path() -> str:
    root = _engine_root()
    tmp = root / "temp"
    try:
        tmp.mkdir(parents=True, exist_ok=True)
    except Exception:  # noqa: BLE001
        tmp = root
    return str(tmp / "tts_engine.log")


# ----------------------------------------------------------------------
# 播报文本清洗（2026-10-25 新增：统一去除 Markdown 等非听觉符号）
# 独立可复用函数：GUI / 验证脚本 / 其他播报路径均可直接 import。
# 覆盖：**加粗**、*斜体*、_下划线_、# 标题、`行内代码`、[文本](链接)、
# ```代码块```、删除线 ~~x~~、分隔线（---/***/___）、列表标记、HTML 标签、
# 表格竖线等。策略：先按行处理标题/分隔线/列表等结构，再行内替换样式符号，
# 最后删除/替换残留符号并压缩空白，确保 TTS 只念有效文字、不读星号等符号。
_MD_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_MD_HTML_TAG_RE = re.compile(r"<[^<>]+>")
_MD_HEADING_RE = re.compile(r"^[ \t]*#{1,6}[ \t]*")
_MD_RULE_RE = re.compile(r"^[ \t]*(?:(?:[-*_])[ \t]*){3,}$")     # --- / *** / ___
_MD_LIST_RE = re.compile(r"^[ \t]*(?:[-*+•]|\d{1,3}[.)])[ \t]+")  # - / * / 1. 等列表标记
_MD_LINK_RE = re.compile(r"\[([^\[\]]+)\]\([^)]*\)")
_MD_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_MD_UNDER_BOLD_RE = re.compile(r"__([^_]+)__")
_MD_STRIKE_RE = re.compile(r"~~([^~]+)~~")
_MD_ITALIC_RE = re.compile(r"\*([^*]+)\*")
_MD_UNDER_ITALIC_RE = re.compile(r"_([^_]+)_")
_MD_INLINE_CODE_RE = re.compile(r"`([^`]*)`")


def clean_speech_text(text: str, max_len: int | None = None) -> str:
    """清洗播报文本：去除 Markdown/非听觉符号，仅保留有效文字。

    符号覆盖：**加粗**、*斜体*、_下划线_、# 标题、`行内代码`、[文本](链接)、
    ```代码块```、删除线 ~~x~~、分隔线、列表标记、HTML 标签、表格竖线等；
    行内代码与链接保留文字内容（去符号），标题/分隔线/列表标记按行剥除，
    残留孤立符号（* ` # ~ 等）删除、下划线替换为空格（避免 MCP_Server 粘连），
    最后压缩空白并截断（TTS_MAX_TEXT）。返回空串表示无可播报内容。
    """
    if not text:
        return ""
    s = str(text)

    # ---- 行级结构清洗（依赖换行）----
    # 代码围栏块整体移除（含语言标注与多行内容，避免把代码念出来）
    s = _MD_CODE_FENCE_RE.sub(" ", s)
    out_lines = []
    for raw in s.splitlines():
        line = raw.strip()
        if not line:
            continue
        if _MD_RULE_RE.match(line):
            continue                              # 分隔线整行丢弃
        if _MD_HTML_TAG_RE.search(line):
            line = _MD_HTML_TAG_RE.sub(" ", line)
        line = _MD_HEADING_RE.sub("", line)        # 标题 # 号剥除，保留标题文字
        line = _MD_LIST_RE.sub("", line)           # 列表标记剥除，保留文本
        line = line.strip()
        if line:
            out_lines.append(line)
    s = " ".join(out_lines).strip() if out_lines else s.strip()

    # ---- 行内样式符号 ----
    s = _MD_LINK_RE.sub(r"\1", s)                  # [文本](链接) → 文本
    s = _MD_BOLD_RE.sub(r"\1", s)                  # **加粗** → 加粗
    s = _MD_UNDER_BOLD_RE.sub(r"\1", s)            # __加粗__ → 加粗（先于斜体）
    s = _MD_STRIKE_RE.sub(r"\1", s)                # ~~删除~~ → 删除
    s = _MD_ITALIC_RE.sub(r"\1", s)                # *斜体* → 斜体
    s = _MD_UNDER_ITALIC_RE.sub(r"\1", s)          # _斜体_ → 斜体
    s = _MD_INLINE_CODE_RE.sub(r"\1", s)           # `code` → code（保留内容）

    # ---- 残留符号兜底 ----
    s = s.replace("|", " ")                        # 表格竖线
    s = s.replace("`", "").replace("*", "").replace("#", "").replace("~", "")
    s = s.replace("_", " ")                        # 残留下划线 → 空格，避免粘连
    s = re.sub(r"\s+", " ", s).strip()             # 压缩空白
    if not s:
        return ""
    if max_len is None:
        max_len = int(_cfg("TTS_MAX_TEXT", 2000))
    if len(s) > max_len:
        s = s[:max_len]
    return s.strip()


class TTSEngine:
    """单播报线程 + 队列的 TTS 引擎；edge-tts 主力，SAPI5 自动降级。"""

    def __init__(self, log_path: str | None = None, on_state=None):
        self._q: "queue.Queue[str]" = queue.Queue()
        self._stop_evt = threading.Event()          # 打断标志（播放循环轮询）
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._enabled = bool(_cfg("TTS_ENABLE", True))
        self._volume = int(_cfg("TTS_VOLUME", 80))
        self._rate = _cfg("TTS_RATE", "+0%")
        self._speaking = False
        self._on_state = on_state                    # callable(state_str) 后台线程回调
        self._log_path = log_path or _default_log_path()
        self._log_lock = threading.Lock()

    # ------------------------------------------------------------------ API
    def start(self) -> "TTSEngine":
        """幂等启动播报线程。"""
        with self._lock:
            if self._thread and self._thread.is_alive():
                return self
            self._stop_evt.clear()
            self._thread = threading.Thread(target=self._run, daemon=True,
                                            name="tts-player")
            self._thread.start()
        return self

    def speak(self, text: str) -> bool:
        """异步入队播报；自动打断上一句。text 为空 / 总开关关闭时忽略。"""
        if not self._enabled:
            return False
        clean = self._clean_text(text)
        if not clean:
            return False
        self.start()
        self._interrupt()                       # 新播报打断旧播报
        self._q.put(clean)
        self._log("SPEAK_ENQ", f"engine={self._engine_name()} len={len(clean)}")
        self._state(f"播报中 · {self._engine_name()}")
        return True

    def stop(self) -> None:
        """打断当前播放并清空排队文本（录音开始前调用，尊重 human-in-loop）。"""
        self._interrupt()
        self._state("已停止播报")

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        self._log("ENABLED", str(self._enabled))
        self._state("播报已开启" if self._enabled else "播报已关闭")

    def is_enabled(self) -> bool:
        return self._enabled

    def is_speaking(self) -> bool:
        return self._speaking

    def set_volume(self, volume: int) -> None:
        self._volume = max(0, min(100, int(volume)))

    def set_rate(self, rate: str) -> None:
        self._rate = rate

    def shutdown(self) -> None:
        """关闭时调用：打断并停止线程。"""
        self._interrupt()
        self._log("SHUTDOWN", "")

    # -------------------------------------------------------------- 内部
    def _engine_name(self) -> str:
        return str(_cfg("TTS_ENGINE", "edge-tts"))

    def _fallback_sapi(self) -> bool:
        return bool(_cfg("TTS_FALLBACK_SAPI", True))

    def _interrupt(self) -> None:
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                break
        self._stop_evt.set()

    def _state(self, msg: str) -> None:
        cb = self._on_state
        if cb is None:
            return
        try:
            cb(msg)
        except Exception:  # noqa: BLE001
            pass

    def _log(self, tag: str, msg: str) -> None:
        try:
            with self._log_lock:
                with open(self._log_path, "a", encoding="utf-8") as f:
                    f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{tag}] {msg}\n")
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _clean_text(text: str) -> str:
        """兼容旧接口：委托模块级 clean_speech_text（统一清洗所有播报路径）。"""
        return clean_speech_text(text)

    def _run(self) -> None:
        while True:
            try:
                text = self._q.get(timeout=0.5)
            except queue.Empty:
                # 队列空闲时清除残留打断标志，保证下一句正常播放
                if self._stop_evt.is_set():
                    self._stop_evt.clear()
                continue
            self._stop_evt.clear()
            self._speaking = True
            try:
                played = self._play(text)
            finally:
                self._speaking = False
            if played == "interrupted":
                self._log("SPEAK_INTERRUPTED", "")
                self._state("播报已打断")
            elif played == "done":
                self._log("SPEAK_DONE", "")
                self._state("播报完成")
            else:
                self._log("SPEAK_FAILED", str(played))
                self._state("播报失败")

    def _play(self, text: str) -> str:
        """按配置选择引擎播放；edge-tts 失败自动降级 SAPI5。返回状态。"""
        engine = self._engine_name()
        if engine == "edge-tts":
            st = self._play_edge(text)
            if st == "ok":
                return "done"
            if st == "interrupted":
                return "interrupted"
            # 合成/播放失败 → SAPI5 兜底
            if self._fallback_sapi():
                self._log("FALLBACK_SAPI", f"edge-tts 失败({st})，降级 SAPI5")
                self._state("SAPI5 兜底播报")
                return "done" if self._play_sapi(text) == "ok" else "failed"
            self._state("播报失败（edge-tts 不可用且未启用兜底）")
            return "failed"
        # 直接 SAPI5
        return "done" if self._play_sapi(text) == "ok" else "failed"

    # ---- edge-tts：合成 MP3 -> av 解码 PCM -> pyaudio 播放 ----
    def _play_edge(self, text: str) -> str:
        import asyncio
        import tempfile

        tmp = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False)
        mp3_path = tmp.name
        tmp.close()
        try:
            # 合成（可被打断：合成前检查一次；合成期间无法中断，合成完丢弃即可）
            if self._stop_evt.is_set():
                return "interrupted"
            try:
                import edge_tts
                voice = str(_cfg("TTS_VOICE", "zh-CN-XiaoxiaoNeural"))
                rate = str(self._rate or "+0%")
                comm = edge_tts.Communicate(text, voice=voice, rate=rate)

                async def _save():
                    await comm.save(mp3_path)

                asyncio.run(_save())
            except Exception as e:  # noqa: BLE001
                self._log("EDGE_SYNTH_FAIL", repr(e))
                return "synth_fail"
            if self._stop_evt.is_set():
                return "interrupted"
            return self._play_mp3_file(mp3_path)
        finally:
            try:
                os.unlink(mp3_path)
            except Exception:  # noqa: BLE001
                pass

    def _play_mp3_file(self, mp3_path: str) -> str:
        """av 解码 mp3 -> int16 PCM 分块 -> pyaudio 输出；支持轮询打断。"""
        import numpy as np
        import av
        import pyaudio

        try:
            container = av.open(mp3_path)
            astream = container.streams.audio[0]
            sr = astream.codec_context.sample_rate or 24000
            chunks = []
            for frame in container.decode(audio=0):
                if self._stop_evt.is_set():
                    container.close()
                    return "interrupted"
                arr = frame.to_ndarray()
                if arr.ndim > 1:
                    arr = arr.mean(axis=0)
                arr = np.asarray(arr, dtype=np.float32)
                # 归一化到 [-1, 1]（s16 需缩放；fltp 已归一）
                fmt_name = (frame.format.name or "")
                if fmt_name.startswith("s16"):
                    arr = arr / 32768.0
                elif fmt_name.startswith("u8"):
                    arr = (arr - 128.0) / 128.0
                chunks.append(arr)
            container.close()
            if not chunks:
                return "decode_fail"
            pcm = np.concatenate(chunks)
        except Exception as e:  # noqa: BLE001
            self._log("EDGE_DECODE_FAIL", repr(e))
            return "decode_fail"

        # 音量增益（TTS_VOLUME 0-100 -> 0.0-1.0）
        gain = max(0.0, min(1.0, self._volume / 100.0))
        i16 = (pcm * 32767.0 * gain).astype(np.int16)
        chunk_n = max(1, int(sr * 0.5))          # 0.5s/块，保证打断粒度
        try:
            p = pyaudio.PyAudio()
            stream = None
            try:
                stream = p.open(format=pyaudio.paInt16, channels=1, rate=sr,
                                output=True, frames_per_buffer=chunk_n)
                for i in range(0, len(i16), chunk_n):
                    if self._stop_evt.is_set():
                        return "interrupted"
                    stream.write(i16[i:i + chunk_n].tobytes())
                return "ok"
            finally:
                try:
                    if stream:
                        stream.stop_stream()
                        stream.close()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    p.terminate()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001
            self._log("EDGE_PLAY_FAIL", repr(e))
            return "play_fail"

    # ---- SAPI5：win32com 直调（异步 Speak + 轮询打断） ----
    def _play_sapi(self, text: str) -> str:
        try:
            import win32com.client
            sp = win32com.client.Dispatch("SAPI.SpVoice")
            sp.Volume = max(0, min(100, self._volume))
            # 语速：edge-tts 风格 "+20%" 解析为整数（SAPI Rate -10..10）
            try:
                rate = int(re.sub(r"[^+\-0-9]", "", str(self._rate))) if "%" in str(self._rate) else 0
                sp.Rate = max(-10, min(10, rate // 10))
            except Exception:  # noqa: BLE001
                sp.Rate = 0
            # 优先选择中文音色（Huihui / Yaoyao），找不到用默认
            try:
                for v in sp.GetVoices():
                    if "Huihui" in v.GetDescription() or "Yaoyao" in v.GetDescription() \
                            or "Microsoft Huihui" in v.GetDescription():
                        sp.Voice = v
                        break
            except Exception:  # noqa: BLE001
                pass
            sp.Speak(text, 1)  # SVSFlagsAsync：异步开始，主循环轮询可打断
            while True:
                try:
                    running = int(sp.Status.RunningState)
                except Exception:  # noqa: BLE001
                    break
                if running != 2:  # 2=is speaking；离开即结束（1=done/0=idle）
                    break
                if self._stop_evt.is_set():
                    try:
                        sp.Speak("", 2)  # SVSFPurgeSpeaking：清空当前语音
                    except Exception:  # noqa: BLE001
                        pass
                    return "interrupted"
                time.sleep(0.05)
            return "ok"
        except Exception as e:  # noqa: BLE001
            self._log("SAPI_FAIL", repr(e))
            return "sapi_fail"


# 模块级单例（GUI / 验证脚本共用）
tts_engine = TTSEngine()


# ----------------------------------------------------------------------
# 合成 MP3 字节（2026-10-25 新增：供 API/移动端播报复用）
# 与 speak() 播放链路共用 clean_speech_text 清洗；返回 MP3 字节流，
# 不触发本机扬声器（移动端浏览器自行播放）。合成失败抛出异常由调用方降级。
def synthesize_mp3(text: str, voice: str | None = None,
                   rate: str | None = None) -> bytes:
    """清洗文本并用 edge-tts 合成 MP3，返回字节流（空文本返回 b""）。"""
    clean = clean_speech_text(text)
    if not clean:
        return b""
    import asyncio
    import tempfile

    try:
        import edge_tts
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"edge-tts 不可用: {e}") from e

    voice = voice or str(_cfg("TTS_VOICE", "zh-CN-XiaoxiaoNeural"))
    rate = rate or str(_cfg("TTS_RATE", "+0%"))
    comm = edge_tts.Communicate(clean, voice=voice, rate=rate)

    tmp = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False)
    mp3_path = tmp.name
    tmp.close()
    try:
        async def _save():
            await comm.save(mp3_path)

        asyncio.run(_save())
        with open(mp3_path, "rb") as f:
            return f.read()
    finally:
        try:
            os.unlink(mp3_path)
        except OSError:
            pass
