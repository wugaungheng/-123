"""P3-2 多模态输入闭环 —— 主链工具（vision_understand / audio_transcribe）。

两个工具只做「只读」推理，经 backend/multimodal/engine 统一引擎层执行：
- vision_understand：复用已放行的 Ollama qwen2.5vl 视觉，支持本地图片路径 /
  base64 / 桌面截图三输入；
- audio_transcribe：复用 server.py faster-whisper 懒加载单例，离线转写音频。

返回体统一 {"success": bool, "result": {...}}（registry 据此把 success=False
记为 error，保证「未抛异常 ≠ 成功」的审计语义一致）。
"""

from __future__ import annotations

from typing import Any

from .registry import BaseTool
__all__ = ["VisionUnderstandTool", "AudioTranscribeTool"]


def _engine_snapshot_short() -> dict[str, Any]:
    """返回简要引擎快照（供工具描述旁路展示；失败降级为空字典）。"""
    try:
        from ..multimodal import engine_snapshot
        return engine_snapshot()
    except Exception:  # noqa: BLE001
        return {}


class VisionUnderstandTool(BaseTool):
    """图像理解工具：对图片生成中文描述（本地 Ollama qwen2.5vl，纯只读）。"""

    name = "vision_understand"
    description = (
        "对一张图片进行多模态视觉理解（本地 Ollama qwen2.5vl，纯本地、零外发，"
        "只读不写）。可接收：① image 传入本地图片绝对路径；② image_base64 传入 "
        "base64 编码（可带 data: 前缀）；③ use_screenshot 传 true 则抓取当前桌面"
        "全屏。输出为中文画面描述，并尽力转录图中文字/数字/代码/表格；图片无法"
        "看清时明确说明，不猜测。适用于用户发来截图、照片、报表图、GUI 界面图等"
        "需要「看图说话」的场景。优先级：本地直接调用的图片工具（file_read 等）"
        "无法理解图片内容，本工具是唯一视觉入口。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "image": {"type": "string",
                      "description": "本地图片绝对路径（jpg/png/webp/bmp/gif）。"
                                     "也支持复用 /api/screenshot 或截图工具产出的图片路径。"},
            "image_base64": {"type": "string",
                             "description": "图片 base64 编码（可带 data:image/...;base64, 前缀）。"},
            "use_screenshot": {"type": "boolean",
                               "description": "true 时抓取当前桌面全屏作为输入（无需 image 参数）。"},
            "prompt": {"type": "string",
                       "description": "可选：自定义识别指令（默认中文描述+转录图中文字）。"},
        },
        "required": [],
    }

    def run(self, *, image: str | None = None, image_base64: str | None = None,
            use_screenshot: bool = False, prompt: str | None = None,
            **_: Any) -> dict[str, Any]:
        # [20261030] 占位符/不存在路径预检：模型常传"图片文件路径"等假值导致0ms静默失败
        if image and not os.path.exists(image):
            return {
                "success": False,
                "result": {
                    "error": ("传入的图片路径不存在或非真实路径: %s。请先调用 image_generation / "
                              "gif_generation 等生成工具取得真实产物绝对路径，或用 use_screenshot=true "
                              "抓取当前屏幕后再调用本工具。" % str(image)[:200]),
                    "text": "", "engine": "precheck",
                },
                "engine": "precheck",
            }
        from ..multimodal import vision_describe
        out = vision_describe(image_path=image, image_base64=image_base64,
                              use_screenshot=bool(use_screenshot), prompt=prompt)
        succeed = bool(out.get("success"))
        res = dict(out.get("result") or {})
        # 面向认知主链的友好返回：文本在 result.text，失败原因在 result.error
        return {"success": succeed, "result": res,
                "engine": out.get("engine")}


class AudioTranscribeTool(BaseTool):
    """音频转写工具：对本地音频文件离线转写为文本（faster-whisper，只读）。"""

    name = "audio_transcribe"
    description = (
        "对一段本地音频文件进行语音转写（faster-whisper-small，本地离线、CPU "
        "int8、不占显存，只读不写）。参数 audio 传音频文件绝对路径（wav/mp3/"
        "m4a/flac/ogg/opus 等）；language 可指定语言（zh=中文/auto=自动检测，"
        "默认中文）。输出为转写文本与分段（含起止时间）。适用于语音消息、会议"
        "录音、语音笔记、视频伴音等「把声音变成文字」的场景。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "audio": {"type": "string",
                      "description": "本地音频文件绝对路径（wav/mp3/m4a/flac/ogg/opus 等）。"},
            "language": {"type": "string",
                         "description": "转写语言：zh=中文（默认）/auto=自动检测。"},
        },
        "required": ["audio"],
    }

    def run(self, *, audio: str, language: str | None = None,
            **_: Any) -> dict[str, Any]:
        from ..multimodal import audio_transcribe
        out = audio_transcribe(audio_path=audio, language=language or None)
        succeed = bool(out.get("success"))
        res = dict(out.get("result") or {})
        return {"success": succeed, "result": res,
                "engine": out.get("engine")}
