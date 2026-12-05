"""Flask API 服务：承载聊天、状态、技能与设置接口。"""

from __future__ import annotations

import base64
import io
import json
import logging
import logging.handlers
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Dict

from flask import Flask, Response, g, jsonify, redirect, request, send_file, send_from_directory
from flask_cors import CORS

from .. import config
from ..core import CognitiveCore
from ..llm import LocalLLM
from ..tools import build_default_registry
from ..security import remote_guard
from ..security.access_token import AccessTokenManager

# ── [V8-VARIANT e29912579_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29912579_probe_60
    import time as _v8_time_e29912579_probe_60
    _V8_T0_e29912579_probe_60 = _v8_time_e29912579_probe_60.monotonic()
    _V8_BUDGET_e29912579_probe_60 = 60.0

    def _v8_report_e29912579_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29912579_probe_60.monotonic() - _V8_T0_e29912579_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29912579_probe_60) and _used > _V8_BUDGET_e29912579_probe_60
        print("[V8-VARIANT e29912579_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29912579_probe_60, _over), flush=True)

    _v8_atexit_e29912579_probe_60.register(_v8_report_e29912579_probe_60)
except Exception:  # noqa: BLE001
    pass

__all__ = ["create_app", "main"]

logger = logging.getLogger("ire_agi.api")


def _api_chat_postprocess(core_obj: Any, result: Any) -> Dict[str, Any]:
    """[F1-FIX 2026-11-04] Web / 移动端对话闭环后处理：经验沉淀 + 熵回填 + 知识回流。

    背景：改写前 /api/chat 只把 core.chat 的返回值直通给前端，既不写
    experiences.json，也不回填 sc_value / sc_outcome，闭环仅在桌面 GUI
    （desktop_gui_parts/gui_chat_mixin.py 任务2）成立 —— 手机端用户等于
    零沉淀、零熵归因。

    本函数把 GUI 那套后处理对齐到 HTTP 链路，并补两处 GUI 没有的写盘保障：
      1) 显式 add_experience 拿到 exp_id（GUI 依赖 post_execution_process
         内部 upsert：命中同名旧条目时就地更新、条目数不增）；
      2) 写入后立刻 post_execution_process(exp_id, sc_value=熵)，由
         _backfill_outcome_fields 按 exp_id 精确回填 sc_outcome /
         entropy_regime / decision_source（知识回流走 plasticity 结晶）。

    绝不抛出：任何异常降级为 {"ok": False, "reason": ...}，
    失败不得影响对话主链路（与 GUI 侧 try/except pass 同策略）。
    """
    out: Dict[str, Any] = {"ok": False}
    try:
        if not isinstance(result, dict):
            return {"ok": False, "reason": "non_dict_result"}
        _ok = bool(result.get("ok", True))
        _logs = result.get("tool_logs") or []
        _tool = "llm"
        if isinstance(_logs, list) and _logs and isinstance(_logs[0], dict):
            _tool = str(_logs[0].get("tool") or "llm")
        _err = str(result.get("error") or "")[:200]
        # 任务名带秒级后缀：经验去重键为 task|domain|result|日期（天粒度），
        # 恒定任务名会让同一自然日只沉淀一条（GUI 现状）。Web 端每次对话
        # 都应独立成条，故用秒级后缀区分，与 GUI 的统计口径互不干扰。
        _exp: Dict[str, Any] = {
            "task": f"chat_task_web:{time.strftime('%H%M%S')}",
            "task_description": str(result.get("reply") or "")[:80],
            "domain": "conversation",
            "tool_used": _tool,
            "success": _ok,
            "duration": 1.0,
            "final_result": "成功" if _ok else (_err or "失败"),
            "source": "web_chat",
            "source_channel": "web_chat",
            "decision_source": "server.api_chat",
        }
        from ..evolution.experience_memory import ExperienceMemory
        _em = ExperienceMemory(verbose=False)
        _added = _em.add_experience(_exp, source="web_chat")
        out["add"] = _added
        if isinstance(_added, dict) and _added.get("exp_id"):
            _exp["exp_id"] = str(_added["exp_id"])
        _sc_now = 0.0
        try:
            _sc_now = float(
                getattr(getattr(core_obj, "entropy", None), "value", 0.0) or 0.0)
        except (TypeError, ValueError):
            _sc_now = 0.0
        from ..agents.agi_core import get_upgrade_manager
        _post = get_upgrade_manager().post_execution_process(
            _exp, sc_value=_sc_now, decision_source="server.api_chat")
        out.update({"ok": True, "sc_value": _sc_now, "post": _post})
    except Exception as exc:  # noqa: BLE001
        out = {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
        logger.debug("api_chat 后处理失败", exc_info=True)
    return out

def _json_safe(value: Any, _depth: int = 0) -> Any:
    """递归清洗无法 JSON 序列化的对象（如 PIL Image）为安全表示，防 /api/status 500。"""
    if _depth > 8:
        return "<deep>"
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v, _depth + 1) for v in value]
    if hasattr(value, "mode") and hasattr(value, "size") and type(value).__name__ == "Image":
        return f"<PIL.Image mode={value.mode} size={value.size}>"
    try:
        return f"<{type(value).__name__}>"
    except Exception:  # noqa: BLE001
        return "<unserializable>"

# 本地语音识别模型（faster-whisper）懒加载单例。
_asr_model = None
_asr_model_lock = threading.Lock()
# 用户任务级取消事件（线程安全）：/api/chat 请求开始时 clear、结束时 finally 复位；
# POST /api/chat/stop 置位；cognitive 各循环检查点 / code_exec 子进程轮询该事件，
# 一旦置位即停止当前任务（不再发起新一轮生成/执行，并 terminate 子进程）。
_TASK_CANCEL_EVT = threading.Event()


def _get_asr_model():
    """懒加载 faster-whisper small（本地离线，CPU int8，不占显存）。"""
    global _asr_model
    if _asr_model is None:
        with _asr_model_lock:
            if _asr_model is None:
                from faster_whisper import WhisperModel
                model_dir = config.MODELS_DIR / "faster-whisper-small"
                if not model_dir.exists():
                    raise FileNotFoundError(
                        f"未找到语音识别模型: {model_dir}，请先下载 faster-whisper-small")
                _asr_model = WhisperModel(
                    str(model_dir), device="cpu", compute_type="int8")
                logger.info("ASR 模型加载完成: faster-whisper-small (CPU int8)")
    return _asr_model


def _local_host_ips() -> set[str]:
    """本机所有网卡绑定的 IP（回环 + 本机局域网/虚拟网卡地址）。

    2026-09-12（来源判定脱敏修正）：电脑端通过本机局域网 IP 访问自身 API
    时，remote_addr 会呈现为本机网卡地址而非 127.0.0.1。这类来源与回环
    同属「本机直连」，不应降级为远程受限会话——此前只认回环地址，导致
    同一台电脑的直连请求被误判为外部来源、桌面类工具被整类拒绝。
    """
    hosts = {"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"}
    if not getattr(config, "TRUST_LOCAL_NIC_IPS", True):
        return hosts
    import socket as _socket
    try:
        for info in _socket.getaddrinfo(_socket.gethostname(), None):
            addr = (info[4] or [""])[0]
            if addr:
                hosts.add(str(addr).strip().lower())
    except Exception:  # noqa: BLE001 —— 主机名解析失败不阻断请求
        pass
    try:
        # 兜底：探测本机默认出口网卡地址（UDP connect 不发包）
        _s = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
        try:
            _s.connect(("8.8.8.8", 80))
            hosts.add(_s.getsockname()[0].strip().lower())
        finally:
            _s.close()
    except Exception:  # noqa: BLE001
        pass
    return hosts


def _is_loopback_request() -> bool:
    """当前请求是否来自本机直连（回环地址，或本机网卡 IP）。

    只有「非本机来源（外部网络）」才按远程受限会话处理。
    """
    addr = (request.remote_addr or "").strip().lower()
    if not addr:
        return False
    # 验收辅助（默认空，行为零改变）：显式把这些源 IP 判为“外部来源”，
    # 便于在本机复现真机远程受限链路（WSL/NAT 会把源地址 SNAT 成本机局域网 IP）。
    try:
        _forced = {
            str(x).strip().lower()
            for x in (getattr(config, "REMOTE_TEST_FORCE_EXTERNAL_IPS", ()) or ())
        }
        if addr in _forced:
            return False
    except Exception:  # noqa: BLE001
        pass
    return addr in _local_host_ips()


def _local_only():
    """管理端点来源防护：非本机回环来源一律 403（远程仅可受限对话/上传/只读）。

    返回 None 表示放行；否则为 (jsonify(...), code) 可直接 return。
    """
    if _is_loopback_request():
        return None
    return jsonify({"error": "该操作仅限本机桌面端执行（远程受限）"}), 403


# ---------------------------------------------------------------------------
# [DYNAMIC-IFACE 2026-10-11] 动态能力注册表层（阶段一）
# 懒初始化 + 单线程锁；初始化/插件加载失败一律降级（_dynamic_registry() 返回
# None，静态面 /api/tools 与 /api/chat 主链零影响）。
# ---------------------------------------------------------------------------
_dyn_lock = threading.Lock()
_dyn_registry: Any = None


def _dynamic_registry() -> Any:
    """返回动态能力注册表单例；未启用或初始化失败返回 None（动态面降级）。"""
    return _dyn_registry


def _cap_error(code: int, message: str, request_id: str,
               details: dict[str, Any] | None = None) -> Any:
    """统一错误 envelope（错误码表：1001/1002/1003 协议层，2001-2004 执行层，3001-3002 安全层）。"""
    return jsonify({
        "version": 1,
        "request_id": request_id,
        "ok": False,
        "status": "error",
        "error": {"code": code, "message": message, "details": details or {}},
        "result": None,
        "meta": {},
    }), 400 if code in (1001, 1002, 1003) else 200


def _remote_usage_count() -> int:
    """远程审计日志行数（供状态/清单展示；文件缺失返回 0）。"""
    try:
        p = remote_guard.usage_path()
        if not p.exists():
            return 0
        with open(p, "r", encoding="utf-8") as fh:
            return sum(1 for _ in fh)
    except Exception:  # noqa: BLE001
        return 0


def _dynsync_snapshot() -> dict[str, Any]:
    """dynsync 常驻守护运行状态（last_run_at / run_count / last_report）。"""
    try:
        from ..tools import dynsync_service as _ds
        return {
            "last_run_at": _ds.last_run_at(),
            "run_count": _ds.run_count(),
            "last_changed": bool((_ds.last_report() or {}).get("changed")),
            "last_report": _ds.last_report(),
        }
    except Exception:  # noqa: BLE001
        return {"last_run_at": "", "run_count": 0,
                "last_changed": False, "last_report": {}}


# ---------------------------------------------------------------------------
# V8 移动端上传附件 · 本地真实识别（图片 VLM/OCR；文本/文档按真实内容读取）
# ---------------------------------------------------------------------------
def _safe_upload_path(name: str):
    """仅允许 UPLOAD_DIR 内真实存在的文件（防路径穿越/任意文件读取）。"""
    if not name:
        return None
    base = Path(name.replace("\\", "/")).name
    dest = (config.UPLOAD_DIR / base).resolve()
    root = config.UPLOAD_DIR.resolve()
    if root not in dest.parents and dest != root:
        return None
    if not dest.is_file():
        return None
    return dest


def _vision_num_ctx() -> int:
    """视觉链路 num_ctx（P1-1，2026-09-21）：原硬编码 4096 外提为配置项 + 上限约束。

    读取 ``config.VISION_NUM_CTX``（默认 8192），按 ``config.VISION_NUM_CTX_CAP``
    夹取，越界不静默；配置缺失回退 8192。
    """
    v, cap = 8192, 8192
    try:
        from backend import config as _cfg
        v = int(getattr(_cfg, "VISION_NUM_CTX", 8192) or 8192)
        cap = int(getattr(_cfg, "VISION_NUM_CTX_CAP", 8192) or 8192)
    except Exception:  # noqa: BLE001
        v, cap = 8192, 8192
    if cap > 0 and v > cap:
        logger.warning("VISION_NUM_CTX=%s 超过上限 %s，按上限夹取", v, cap)
        v = cap
    return max(512, v)


def _vision_truncated(data: dict) -> bool:
    """视觉返回是否被截断（P1-1）：done_reason/stop_reason=length 或 truncated 标志。"""
    try:
        if not isinstance(data, dict):
            return False
        for k in ("done_reason", "stop_reason", "finish_reason"):
            if str(data.get(k, "") or "").lower() == "length":
                return True
        if bool(data.get("truncated")):
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _vlm_describe_image(img_path: Path) -> str | None:
    """Ollama 本地多模态 qwen2.5vl 识别图片（纯本地，无云端调用）。"""
    import urllib.request
    try:
        b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
        payload = {
            "model": "qwen2.5vl:latest",
            "stream": False,
            "options": {"num_ctx": _vision_num_ctx()},
            "messages": [{
                "role": "user",
                "content": ("请用中文识别这张图片：1) 用1-3句话简要描述画面内容；"
                            "2) 若图中含文字/数字/代码/表格，请完整转录；"
                            "3) 若图片无法看清或无法识别，请明确说明，不要猜测。"),
                "images": [b64],
            }],
        }
        req = urllib.request.Request(
            "http://127.0.0.1:11434/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = str(data.get("message", {}).get("content", "") or "").strip()
        return text or None
    except Exception as exc:  # noqa: BLE001
        logger.warning("VLM(qwen2.5vl) 图片识别失败: %s", exc)
        return None


def _ocr_describe_image(img_path: Path) -> str | None:
    """OCR 降级通道：pytesseract 中文+英文。失败返回 None。"""
    try:
        from PIL import Image
        import pytesseract
        text = pytesseract.image_to_string(
            Image.open(img_path), lang="chi_sim+eng").strip()
        return text or None
    except Exception as exc:  # noqa: BLE001
        logger.warning("OCR 图片识别失败: %s", exc)
        return None


def _smart_decode_text(data: bytes) -> tuple[str, bool]:
    """智能解码文本字节：UTF-8 → GB18030 → latin-1(repalce) 三级兜底。

    P3-3：原实现单一 utf-8 errors='replace'，对 GBK/GB2312 编码的 txt 会造成
    中文乱码。改为先严格试 UTF-8 与 GB18030（GB18030 覆盖 GBK/GB2312），
    均失败才走 latin-1 保底。返回 (文本, 是否严格解码成功)。
    """
    if not data:
        return "", False
    if data.startswith(b"\xef\xbb\xbf"):
        try:
            return data[3:].decode("utf-8"), True
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8", "gb18030"):
        try:
            return data.decode(enc), True
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace"), False


def _read_document_text(doc_path: Path) -> str:
    """按扩展名读取文本/文档真实内容（截断保护，防超长上下文）。

    P3-3 修稳：文本类智能编码（GBK 不再乱码）；文档类解析完成但无可用文本
    （空表/无段落/扫描版 PDF）统一升级为「解析失败」显式原因，交由上层
    _describe_attachment 返回 ok=False，严禁以空文本冒充识别成功。
    """
    ext = doc_path.suffix.lower()
    text_types = {".txt", ".md", ".json", ".yaml", ".yml", ".csv", ".tsv",
                  ".log", ".ini", ".py", ".sh", ".ps1", ".html", ".xml",
                  ".js", ".css", ".ts"}
    if ext in text_types:
        data = doc_path.read_bytes()
        text, _strict = _smart_decode_text(data)
        if len(text) > 20000:
            text = text[:20000] + "\n…[内容过长已截断前20000字符]"
        return text
    try:
        if ext == ".docx":
            from docx import Document  # python-docx
            paras = [p.text for p in Document(str(doc_path)).paragraphs if p.text.strip()]
            if not paras:
                raise RuntimeError("docx 文档无正文段落")
            return "\n".join(paras)
        if ext == ".pdf":
            from pdfplumber import open as pdf_open  # noqa: N813
            parts = []
            with pdf_open(str(doc_path)) as pdf:
                for i, page in enumerate(pdf.pages[:10]):
                    parts.append(f"[第{i + 1}页]\n" + (page.extract_text() or ""))
            text = "\n".join(parts)
            if not text.strip():
                raise RuntimeError("pdf 无可用文本，可能为扫描版或加密文档")
            return text
        if ext in (".xlsx", ".xlsm"):
            import io as _io
            import csv as _csv
            from openpyxl import load_workbook
            buf = _io.StringIO()
            wb = load_workbook(str(doc_path), read_only=True, data_only=True)
            for ws in wb.worksheets[:3]:
                buf.write(f"[sheet:{ws.title}]\n")
                w = _csv.writer(buf)
                for row in ws.iter_rows(values_only=True):
                    w.writerow(["" if c is None else str(c) for c in row])
            wb.close()
            text = buf.getvalue()[:20000]
            if not text.strip():
                raise RuntimeError("xlsx 为空表，无内容可提取")
            return text
        if ext == ".pptx":
            from pptx import Presentation
            parts = []
            prs = Presentation(str(doc_path))
            for i, slide in enumerate(prs.slides[:15]):
                texts = []
                for shp in slide.shapes:
                    if getattr(shp, "has_text_frame", False) and shp.text_frame.text.strip():
                        texts.append(shp.text_frame.text.strip())
                if texts:
                    parts.append(f"[第{i + 1}页]\n" + "\n".join(texts))
            if not parts:
                raise RuntimeError("pptx 无文本内容")
            return "\n".join(parts)
    except ImportError as exc:
        raise RuntimeError(f"文档解析失败【解析库缺失】：{exc}") from exc
    except Exception as exc:  # noqa: BLE001
        # 损坏文件/非法结构走到这里：统一为显式【解析失败】，且必须携带真实原因
        raise RuntimeError(f"文档解析失败：【{exc}】") from exc
    return f"暂不支持解析 {ext} 类型文档"


def _describe_attachment(name: str) -> dict[str, Any]:
    """识别单个上传附件：返回结构化真实结果，失败必须显式 error（禁止编造）。"""
    doc = _safe_upload_path(name)
    if doc is None:
        return {"name": name, "kind": "unknown", "ok": False,
                "error": "附件不存在或路径非法（仅允许读取上传目录内文件）"}
    size = doc.stat().st_size
    if size <= 0:
        return {"name": name, "kind": "file", "ok": False,
                "error": "附件为空文件（0 字节），无内容可识别"}
    ext = doc.suffix.lower()
    if ext in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"):
        if size > 15 * 1024 * 1024:
            return {"name": name, "kind": "image", "ok": False,
                    "error": "图片超过 15MB，识别失败"}
        # 欠项四遗留项1（2026-11-06）：聊天带图/附件是高频真实感知入口，
        # 此处落一条感知事件（source=chat_attachment），阶段字段如实记录
        # 实际走的是 VLM 主通道还是 OCR 降级通道；成败也如实记录，不美化。
        _t0 = time.perf_counter()
        _stage = "vlm"
        text = _vlm_describe_image(doc)
        if not text:
            _stage = "ocr_fallback"
            text = _ocr_describe_image(doc)
        try:
            from backend.core import perception_log
            perception_log.log_call(
                "chat_attachment", _stage, ok=bool(text), t0=_t0,
                size_bytes=size,
                image_ext=ext,
                text_len=len(text or ""),
                error=(None if text else "vlm_and_ocr_unavailable"))
        except Exception:  # noqa: BLE001
            pass
        if text:
            return {"name": name, "kind": "image", "ok": True, "text": text}
        return {"name": name, "kind": "image", "ok": False,
                "error": "图片识别失败：本地 VLM/OCR 均不可用或无法识别，"
                         "请勿猜测图片内容"}
    try:
        text = _read_document_text(doc)
        return {"name": name, "kind": "file", "ok": True, "text": text}
    except Exception as exc:  # noqa: BLE001
        return {"name": name, "kind": "file", "ok": False,
                "error": f"文件读取失败: {exc}"}


def _attach_context_block(message: str, attachments: list[dict[str, Any]]) -> str:
    """将上传附件识别结果拼接为真实内容上下文注入消息（供模型基于真实验证回答）。"""
    if not attachments:
        return message
    lines: list[str] = []
    for i, att in enumerate(attachments, start=1):
        nm = str(att.get("name", "")).strip() if att.get("name") else (
            f"attachment_{i}")
        kind = "图片" if att.get("kind") == "image" else "文本/文档"
        if att.get("ok"):
            lines.append(
                f"- 附件{i}：{nm}（{kind}）——识别/读取结果如下：\n"
                f"{str(att.get('text') or '')[:20000]}")
        else:
            lines.append(
                f"- 附件{i}：{nm}（{kind}）——【识别失败】{att.get('error') or '未知错误'}。"
                "严禁猜测该附件内容，请如实告知用户识别失败及原因。")
    block = ("\n\n[用户上传附件·真实内容识别]\n"
             "以下内容由系统对用户发送的附件做本地真实识别/读取获得。"
             "你回答时必须严格基于上述真实内容，禁止编造附件中不存在的信息。\n"
             + "\n".join(lines) +
             "\n[上传附件识别结束]\n")
    if message:
        return message + block
    return "请识别我刚刚上传的附件内容，并基于其中真实信息用中文回答。" + block


# ---------------------------------------------------------------------------
# V8 分级放开 · 远程访问令牌（Access Token）HTTP 辅助
# ---------------------------------------------------------------------------
def _extract_token() -> str:
    """从 Header(X-Access-Token) / query(?token=) / JSON body(token) 取令牌。"""
    tok = (request.headers.get("X-Access-Token") or "").strip()
    if tok:
        return tok
    tok = (request.args.get("token") or "").strip()
    if tok:
        return tok
    if request.method in ("POST", "PUT", "DELETE", "PATCH"):
        try:
            data = request.get_json(silent=True) or {}
            tok = str(data.get("token") or "").strip()
        except Exception:  # noqa: BLE001
            tok = ""
    return tok


def _http_audit(event: dict[str, Any]) -> None:
    """HTTP 层审计（与 remote_guard 共享 data/remote_usage.jsonl）。"""
    rec = dict(event)
    rec.setdefault("time", time.strftime("%Y-%m-%d %H:%M:%S"))
    remote_guard.log_usage(rec)


def _defense_view() -> dict[str, Any]:
    """防御状态 + 最近自评估报告摘要（只读查看，用于 /api/defense_status）。"""
    try:
        from backend.defense.orchestrator import DefenseOrchestrator
        orch = DefenseOrchestrator.get_instance(core=None)
        st = orch.get_status()
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "defense_unavailable"}
    out = {
        "ok": True,
        "running": bool(st.get("running")),
        "td": st.get("td", 0.0),
        "strict_override_active": bool(st.get("strict_override_active")),
        "immune_strict_mode": bool(st.get("immune_strict_mode")),
        "strict_source": st.get("strict_source"),
        "baseline": {
            "learning": bool((st.get("baseline") or {}).get("learning")),
            "baseline_ready": (st.get("baseline") or {}).get("baseline_ready"),
        },
        "last_high_at": st.get("last_high_at"),
        "recent_events": (st.get("events") or [])[:10],
    }
    rep = st.get("last_report") or {}
    if rep.get("scanned_at"):
        out["last_report"] = {
            "scanned_at": rep.get("scanned_at"),
            "summary": rep.get("summary", {}),
        }
    return out


# ---------------------------------------------------------------------------
# P1-3 · /api/healthz 就绪探针实现（2026-09-12）
# 四探针：进程存活(process) / 模型后端 Ollama(model) / 记忆层 SQLite(memory) /
# 工具链注册表(registry)。探针只读、无写副作用、不加载大模型。
# ---------------------------------------------------------------------------
def _probe_ollama() -> str:
    """探针一：模型后端（Ollama）可达性。

    短超时(2s)只读 GET /api/tags，不触发模型加载/绑定。若未来切换
    LLM_BACKEND=llamacpp，此处应按 config.LLM_BACKEND 分支探测实际后端。
    """
    try:
        import urllib.request
        base = getattr(config, "OLLAMA_BASE_URL", "http://127.0.0.1:11434")
        req = urllib.request.Request(base.rstrip("/") + "/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=2) as resp:
            return "ok" if resp.status == 200 else "error"
    except Exception:  # noqa: BLE001
        return "error"


def _probe_sqlite() -> str:
    """探针二：记忆层 SQLite 可读写。

    真实记忆库（memory/knowledge_graph.db）以只读模式做 quick_check + SELECT 1，
    验证可读；写路径用内存库 CREATE/INSERT/SELECT 验证引擎可写——探针自身
    不对生产库写库，避免健康检查自写数据造成污染/膨胀（探针无写副作用）。
    """
    import sqlite3
    try:
        db = config.PROJECT_ROOT / "memory" / "knowledge_graph.db"
        if db.exists():
            # 只读校验：普通连接 + 仅执行只读语句（SELECT/PRAGMA），
            # 避免 file: URI 在 Windows 反斜杠路径下解析异常。
            with sqlite3.connect(str(db), timeout=2) as c:
                # quick_check 返回多行（每表一行），必须 fetchall 消费完，
                # 否则后续 execute 报 "can only execute one statement at a time"。
                c.execute("PRAGMA quick_check(1)").fetchall()
                c.execute("SELECT 1").fetchone()
        with sqlite3.connect(":memory:") as c:
            c.execute("CREATE TABLE t(a)")
            c.execute("INSERT INTO t VALUES (1)")
            c.execute("SELECT COUNT(*) FROM t").fetchone()
        return "ok"
    except Exception as _sql_exc:  # noqa: BLE001
        logger.warning("healthz memory probe failed: %r", _sql_exc)
        return "error"


def _probe_registry(core: CognitiveCore) -> str:
    """探针三：工具链注册表可实例化。

    优先复用 create_app 已构建的 core.tools（已实例化即视为可用）；
    缺失时回退 build_default_registry() 重建并校验非空。仅做可用性判定。
    """
    try:
        reg = getattr(core, "tools", None) or build_default_registry()
        return "ok" if len(getattr(reg, "_tools", {}) or {}) > 0 else "error"
    except Exception:  # noqa: BLE001
        return "error"


def _init_logging() -> None:
    """初始化日志（控制台 + app.log 按大小滚动 + error.log 独立 ERROR/CRITICAL 通道）。

    P1-3 改造（2026-09-12）：原 FileHandler 单文件无限增长改为 RotatingFileHandler，
    单文件上限约 10MB、保留 LOG_BACKUP_COUNT 份备份；ERROR/CRITICAL 额外独立落到
    error.log（同样滚动，保留 ERROR_LOG_BACKUP_COUNT 份），便于定向排障。
    日志字段格式保持不变（asctime/levelname/name/message），与既有日志消费方兼容。
    """
    config.ensure_dirs()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    try:
        handlers.append(logging.handlers.RotatingFileHandler(
            config.LOG_FILE,
            maxBytes=config.LOG_MAX_BYTES,
            backupCount=config.LOG_BACKUP_COUNT,
            encoding="utf-8",
        ))
    except OSError:
        pass
    try:
        err_handler = logging.handlers.RotatingFileHandler(
            config.ERROR_LOG_FILE,
            maxBytes=config.ERROR_LOG_MAX_BYTES,
            backupCount=config.ERROR_LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        err_handler.setLevel(logging.ERROR)  # 仅 ERROR/CRITICAL 进 error.log
        err_handler.setFormatter(fmt)
        handlers.append(err_handler)
    except OSError:
        pass
    logging.basicConfig(
        level=getattr(logging, config.LOG_LEVEL.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )


class _HeadlessHostRef:
    """[P1FIX_20261005] 无 GUI（headless）场景的最小宿主引用。

    缺陷④：registry.build_default_registry(app_ref) 仅当 app_ref 非 None 时才注册
    SubAgentTool（见 backend/tools/registry.py 末段），desktop_gui 传 GUI 宿主
    （工具数 52），而 backend/api/server.py 原本裸调 build_default_registry()
    （app_ref=None），headless 下静默缺失该注册（工具数 51）。本类提供注册表所需
    的最小宿主契约，与 desktop_gui 的构造顺序一致：
      - subagent_manager：SubAgentManager(self)，GUI 回调处均有 getattr/hasattr 保护；
      - subagent_bus    ：SubAgentBus()，供子代理之间通信/委托；
      - tools           ：注册表引用，由 create_app 构建后回填。
    构建失败时调用方降级为改造前行为（不注册 subagent 工具），不抛异常。
    """

    def __init__(self) -> None:
        self.tools: Any = None
        from ..agents.subagent_manager import SubAgentBus, SubAgentManager

        self.subagent_bus = SubAgentBus()
        self.subagent_manager = SubAgentManager(self)


def _backfill_usage(result: Any) -> None:
    """[P1FIX_20261005] 用最近一次真实 Ollama 计数回填响应中恒为 0 的 token 字段。

    缺陷⑤：cognitive 若干分支（长文闭环 / 任务闭环等）返回 "prompt_tokens"、
    "completion_tokens"、"tokens_per_second" 硬编码 0；LLM 层（backend/llm.py）
    已从 Ollama 取到 prompt_eval_count / eval_count。口径：仅当响应**已含该字段且
    值为 0** 时回填（绝不覆盖非零真实值，也不新增字段）；快照过期（>120s）或无
    快照则不改动。任何异常一律吞掉，不影响对话主链路。
    """
    if not isinstance(result, dict):
        return
    try:
        from .. import llm as _llm_mod

        snap = _llm_mod.last_usage(max_age_s=120.0)
    except Exception:  # noqa: BLE001
        logger.debug("usage 回填：读取快照失败", exc_info=True)
        return
    if not snap:
        return
    filled: list = []
    for key in ("prompt_tokens", "completion_tokens", "tokens_per_second"):
        if key not in result:
            continue
        try:
            cur = float(result.get(key) or 0)
        except (TypeError, ValueError):
            cur = 0.0
        if cur == 0 and snap.get(key):
            result[key] = snap[key]
            filled.append(key)
    if filled:
        logger.info("token 统计回填 %s: prompt=%s completion=%s tps=%s",
                    ",".join(filled), result.get("prompt_tokens"),
                    result.get("completion_tokens"), result.get("tokens_per_second"))


# P1（2026-10-25）：phone_frame 轻量筛帧模块级状态（嵌套函数用 global 引用，
# 必须定义在 create_app 之外，否则 global 找不到模块级名会 NameError 导致筛帧失效）。
_phone_frame_last_gray: list[float] | None = None
_phone_frame_last_brightness: float | None = None
# P1（2026-10-26）：相邻推帧到达间隔（ms）作为 E_b 抖动源——推帧频率变化
# 直接反映在 jitter 分量上，使 E_b 随推帧频率可观测；首个请求无参照则记 0。
_phone_frame_last_ts: float | None = None
_phone_frame_interval_ms: float = 0.0


def create_app(
    llm: LocalLLM | None = None,
    core: CognitiveCore | None = None,
    preload_model: bool = True,
) -> Flask:
    """构造 Flask 应用。

    preload_model=True 时在后台线程加载模型（不阻塞 API 启动），
    前端可通过 /api/status 轮询加载状态。
    """
    _init_logging()

    if llm is None:
        llm = LocalLLM()
    if core is None:
        # [P1FIX_20261005] headless 宿主引用：无 GUI 场景补齐 app_ref 相关注册，
        # 恢复 subagent 工具（工具数 51 -> 52，与 desktop_gui 入口对齐）。
        host_ref = None
        try:
            host_ref = _HeadlessHostRef()
        except Exception as exc:  # noqa: BLE001 —— 宿主契约不满足时降级为改造前行为
            logger.warning("headless 宿主引用构建失败，subagent 相关注册缺失: %s", exc)
        core = CognitiveCore(llm, build_default_registry(host_ref))
        if host_ref is not None:
            # 回填注册表引用：app_ref.tools 被取用处的保护式访问需要该属性存在
            host_ref.tools = core.tools
        # 注入用户停止开关：cognitive 各长任务循环通过 cancel_event 感知取消
        core.cancel_event = _TASK_CANCEL_EVT

    # [DYNAMIC-IFACE 2026-10-11] 动态能力注册表层初始化（阶段一）
    # seed 内置基线 + 插件面（默认空目录）→ 落盘；失败一律降级静态面。
    global _dyn_registry
    if getattr(config, "DYNAMIC_REGISTRY_ENABLED", True) and _dyn_registry is None:
        with _dyn_lock:
            if _dyn_registry is None:
                try:
                    from ..tools.dynamic_registry import DynamicCapabilityRegistry
                    _reg = DynamicCapabilityRegistry(project_root=config.PROJECT_ROOT)
                    _reg.load()
                    _reg.seed_baseline(core.tools)
                    _reg.load_plugins(project_root=config.PROJECT_ROOT)
                    _reg.save()
                    _dyn_registry = _reg
                    logger.info("[DYNAMIC-IFACE] 动态能力注册表就绪: %d 能力", len(_reg.list()))
                except Exception as exc:  # noqa: BLE001 —— 动态层失败不阻断服务
                    logger.exception("[DYNAMIC-IFACE] 动态层初始化失败，降级静态面: %s", exc)
                    _dyn_registry = None

    app = Flask(__name__, static_folder=str(config.FRONTEND_DIR), static_url_path="")
    CORS(app)

    # [P1-1 2026-11-06] 观测四本账端点（/api/obs/snapshot 与 /api/obs/stream）：
    # 只读聚合 sc_live / 决策事件 / RSI / 变体评估，供 GUI 与手机端看"机制是否真在跑"。
    # 注册失败只降级不阻塞启动；远程仍走本函数内的令牌门，不绕过安全校验。
    try:
        from backend.api.obs_stream import register_obs_routes as _register_obs_routes
        _register_obs_routes(app)
    except Exception as _obs_e:  # noqa: BLE001
        try:
            app.logger.warning("obs_stream 注册失败: %s", _obs_e)
        except Exception:  # noqa: BLE001
            pass

    # V8 分级放开：远程访问令牌单例（与 desktop_gui 同进程共享；
    # 独立运行 server.py 时自动从 data/security/access_tokens.json 恢复）。
    tokens = AccessTokenManager.get_instance()

    @app.before_request
    def _remote_access_gate() -> Any:  # noqa: ANN202
        """分级放开 HTTP 门：本机回环全放行；远程 API 一律要求有效令牌。

        仅静态页面 / 上传资源预览 / OPTIONS / 精简基础状态可无令牌访问；
        其余 /api/* 由令牌放行后仍受 remote_guard 工具允许清单约束。
        """
        if _is_loopback_request():
            return None
        path = request.path
        # 页面与移动端静态资源（HTML/CSS/JS/图标/manifest）只读放行：
        # 远程手机必须能加载 /mobile/* 资源才能渲染移动控制台；
        # /api/* 仍一律要求有效令牌（下方统一校验）。
        if path in ("/", "/mobile", "/mobile/", "/dashboard", "/dashboard/"):
            return None
        if path.startswith("/mobile/") and request.method in ("GET", "HEAD"):
            return None
        if path.startswith("/uploads/"):
            return None
        if request.method == "OPTIONS":
            return None
        token = _extract_token()
        verdict = tokens.validate(token)
        client_ip = request.remote_addr or "unknown"
        # 移动端精简状态：无令牌可读灯塔字段；携带有效令牌时升级为完整聚合。
        if path == "/api/mobile_status" and request.method == "GET":
            if verdict.get("ok"):
                g.access_token_id = verdict.get("token_id")
                g.access_expires_at = verdict.get("expires_at")
            return None
        # P1-3 就绪探针 /api/healthz：无令牌的远程探测仅返回最小整体状态
        # （不包含 checks 明细/路径/IP/版本/内部配置），供负载均衡/监控无凭证探测，
        # 同时保持本系统对外"运行中/降级/不可用"的可观测语义；携带有效令牌
        # （本机回环本就全放行）时路由内返回完整四探针 checks。本路由只读、无写
        # 副作用，例外令牌门不会放大现有远程攻击面（与 /api/mobile_status 同款例外）。
        if path == "/api/healthz" and request.method == "GET":
            if verdict.get("ok"):
                g.access_token_id = verdict.get("token_id")
                g.access_expires_at = verdict.get("expires_at")
            else:
                g.healthz_minimal = True  # 远程无令牌：仅最小状态
            return None
        if not verdict.get("ok"):
            _http_audit({
                "event": "http_access_denied",
                "ip": client_ip,
                "method": request.method,
                "endpoint": path,
                "reason": verdict.get("reason", "invalid"),
                "token_present": bool(token),
            })
            return jsonify({
                "error": "远程访问需要有效的一次性访问令牌"
                         "（请在桌面端防御面板生成；或访问 /mobile/?token=... 自动保存）",
                "access_denied": True,
                "reason": verdict.get("reason", "invalid"),
            }), 403
        g.access_token_id = verdict.get("token_id")
        g.access_expires_at = verdict.get("expires_at")
        _http_audit({
            "event": "http_access_allowed",
            "ip": client_ip,
            "method": request.method,
            "endpoint": path,
            "token_id": g.access_token_id,
        })
        return None

    # 模型预加载（后台线程）
    # P2 修复（2026-09-25）：冷启动自动加载模型。
    # 此前仅 preload_model=True 才加载，而 GUI 侧 create_app(preload_model=False)
    # （本意"避免二次加载"）使冷启动后无人加载模型 → /api/chat 恒 503，必须外部
    # 注入 load_model 才可用。现改为"未加载则后台加载"：已加载时照旧跳过（不重复
    # 加载），仍不阻塞 API 启动，前端可继续轮询 /api/status 看加载态。
    # 可用 config.MODEL_AUTO_LOAD_ON_STARTUP=False 关闭该行为。
    _auto_load = bool(getattr(config, "MODEL_AUTO_LOAD_ON_STARTUP", True))
    _need_load = bool(preload_model) or (
        _auto_load and not bool(getattr(llm, "is_loaded", False)))
    if _need_load:
        def _load() -> None:
            ok = llm.load()
            logger.info("后台模型加载完成: %s", ok)

        threading.Thread(target=_load, daemon=True).start()

    # P3（2026-10-26）：手机视觉帧数据过期清理（默认 24h）。
    # 后台守护线程周期扫描 UPLOAD_DIR 下 phone_frame_*.jpg，删除超过
    # PHONE_FRAME_TTL_HOURS 未修改的帧文件，防止隐私帧无限留存。
    def _phone_frame_cleanup_worker() -> None:
        _interval = float(getattr(config, "PHONE_FRAME_CLEANUP_INTERVAL_SEC", 3600))
        _ttl_sec = float(getattr(config, "PHONE_FRAME_TTL_HOURS", 24)) * 3600.0
        while True:
            try:
                if config.UPLOAD_DIR.exists():
                    _cutoff = time.time() - _ttl_sec
                    _removed = 0
                    for _f in config.UPLOAD_DIR.glob("phone_frame_*.jpg"):
                        try:
                            if _f.stat().st_mtime < _cutoff:
                                _f.unlink()
                                _removed += 1
                        except Exception:  # noqa: BLE001
                            continue
                    if _removed:
                        _http_audit({
                            "event": "phone_frame_cleanup",
                            "removed": _removed,
                            "ttl_hours": _ttl_sec / 3600.0,
                        })
                        logger.info("P3 帧清理：删除 %d 个过期帧文件（>%gh）",
                                    _removed, _ttl_sec / 3600.0)
            except Exception:  # noqa: BLE001
                logger.debug("phone_frame cleanup 异常", exc_info=True)
            time.sleep(_interval)

    threading.Thread(target=_phone_frame_cleanup_worker,
                     name="phone-frame-cleanup", daemon=True).start()

    # ------------------------------------------------------------------
    # 页面路由
    # ------------------------------------------------------------------
    @app.route("/")
    @app.route("/dashboard")
    @app.route("/dashboard/")
    def index() -> Any:
        """桌面/移动端统一的响应式仪表盘（P3-1 前端重写，单一代码基座）。

        原"手机 UA 重定向到 /mobile/"逻辑已移除：新前端为响应式布局，手机访问
        根路径直接得到自适应仪表盘；旧 /mobile/ 独立 PWA 仍保留路由可访问
        （向后兼容，不移动不删除任何文件）。
        """
        return send_from_directory(str(config.FRONTEND_DIR), "index.html")

    # 移动端 PWA 入口（静态资源 /mobile/* 由 static_folder 直接托管）
    @app.route("/mobile")
    def mobile_index_redirect() -> Any:
        """无尾斜杠 /mobile 301 重定向到 /mobile/。

        修复：index.html 资源引用已改为绝对路径（/mobile/app.js 等），此处
        重定向作为双保险，确保浏览器最终 URL 带尾斜杠，避免历史相对路径
        ./app.js 被解析为根目录 /app.js（桌面端脚本）的缺陷。
        """
        return redirect("/mobile/", code=301)

    @app.route("/mobile/")
    def mobile_index() -> Any:
        return send_from_directory(
            str(config.FRONTEND_DIR / "mobile"), "index.html")

    # 移动端/外部分享上传：手机相册、文件等落盘到 UPLOAD_DIR
    @app.post("/api/upload")
    def api_upload() -> Any:
        files = request.files.getlist("files") or (
            [request.files["file"]] if request.files.get("file") else [])
        if not files:
            return jsonify({"ok": False, "error": "未收到文件字段 files/file"}), 400
        config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        saved: list[dict[str, Any]] = []
        for f in files:
            if not f or not f.filename:
                continue
            raw = Path(f.filename.replace("\\", "/")).name
            stem = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._-]", "_", raw) or "file"
            name = f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}_{stem}"
            dest = config.UPLOAD_DIR / name
            try:
                f.save(dest)
                saved.append({
                    "name": name,
                    "original": raw,
                    "path": str(dest),
                    "url": f"/uploads/{name}",
                    "size": dest.stat().st_size if dest.exists() else 0,
                })
            except Exception as exc:  # noqa: BLE001
                logger.warning("upload save failed: %s", exc)
                return jsonify({"ok": False, "error": f"保存失败: {exc}"}), 500
        if not saved:
            return jsonify({"ok": False, "error": "没有成功保存的文件"}), 400
        return jsonify({"ok": True, "files": saved})

    # 上传文件静态访问（同源可预览图片）
    @app.get("/uploads/<path:name>")
    def api_uploads(name: str) -> Any:
        return send_from_directory(str(config.UPLOAD_DIR), name)

    # ------------------------------------------------------------------
    # P0 手机摄像头视觉基础闭环（2026-10-25）
    # POST /api/phone_frame：手机 PWA 拍照推帧 → vision_describe → 描述回显
    # P3（2026-10-26）：端点内强制令牌鉴权（不再例外回环）；服务端视觉接收
    # 总开关（隐私开关）关闭时直接拒绝；帧数据 24h 过期清理。
    # ------------------------------------------------------------------
    _PHONE_FRAME_B64_MAX = 25 * 1024 * 1024  # base64 文本上限（约 18MB 原始图）

    # P3（2026-10-26）：服务端视觉接收运行期开关（隐私开关）。初始值取
    # config.PHONE_FRAME_RECV_ENABLED，可经 POST /api/privacy/vision 切换。
    _vision_recv_enabled = bool(getattr(config, "PHONE_FRAME_RECV_ENABLED", True))

    # P1（2026-10-25）：服务端兜底轻量筛帧（降采样灰度帧差 + 亮度变化），
    # 过滤无效帧再进大模型，避免推流积压。与手机端本地筛帧互为双保险。
    _PHONE_FRAME_GRAY_SIZE = (32, 24)
    _PHONE_FRAME_DIFF_THRESHOLD = 12.0   # 降采样灰度平均绝对差阈值
    _PHONE_FRAME_BRIGHT_DELTA = 3.0      # 平均亮度变化阈值
    _phone_frame_frame_lock = threading.Lock()

    def _phone_frame_is_static(raw: bytes) -> tuple[bool, float, float]:
        """降采样 32x24 灰度帧差检测：返回 (是否静止帧, 灰度差, 亮度差)。

        首帧无参照时返回 (False, 0, 0) 不拦截；异常时同样不拦截（降级到不筛）。
        """
        global _phone_frame_last_gray, _phone_frame_last_brightness
        try:
            from PIL import Image as _PILImage2
            img = _PILImage2.open(io.BytesIO(raw)).convert("L")
            img = img.resize(_PHONE_FRAME_GRAY_SIZE, _PILImage2.BILINEAR)
            px = list(img.getdata())
            mean_b = sum(px) / len(px)
            with _phone_frame_frame_lock:
                last_gray = _phone_frame_last_gray
                last_b = _phone_frame_last_brightness
                _phone_frame_last_gray = px
                _phone_frame_last_brightness = mean_b
            if last_gray is None:
                return False, 0.0, 0.0
            diff = sum(abs(a - b) for a, b in zip(px, last_gray)) / len(px)
            bdiff = abs(mean_b - (last_b or mean_b))
            static = (diff < _PHONE_FRAME_DIFF_THRESHOLD
                      and bdiff < _PHONE_FRAME_BRIGHT_DELTA)
            return static, diff, bdiff
        except Exception:  # noqa: BLE001
            return False, 0.0, 0.0

    # P1（2026-10-25）：entropy_bus 贯通——phone_frame 感知事件写入
    # NODE_EMBODIED 事件流，自动派生执行侧熵 E_b；import 失败时降级为空调用。
    try:
        from ..core.entropy_bus import (emit_event as _emit_entropy_event,
                                        execution_entropy as _exec_entropy_snapshot,
                                        NODE_EMBODIED as _NODE_EMBODIED,
                                        KIND_END as _KIND_END)
    except Exception:  # noqa: BLE001
        _emit_entropy_event = None
        _exec_entropy_snapshot = None
        _NODE_EMBODIED = "embodied.exec"
        _KIND_END = "end"

    def _perception_log_event(ev: dict[str, Any]) -> None:
        """感知事件最小埋点：统一委派 backend/core/perception_log.py（单一事实源）。

        欠项四遗留项1（2026-11-06）：原实现自带一份 json.dumps 写盘逻辑，与新增的
        VLM/OCR/ASR/附件等感知入口各写各的，schema 易分叉。现全部收敛到
        perception_log.log_event —— 一处定义 schema、一处管回滚开关
        （V8_PERCEPTION_LOG_ENABLED），phone_frame 的既有字段（含 ms）原样保留。
        埋点失败只降级日志，不影响感知主链路，也不伪造任何事件。
        """
        try:
            from backend.core import perception_log
            payload = dict(ev or {})
            perception_log.log_event(
                str(payload.get("source") or "phone_frame"),
                str(payload.get("stage") or "unknown"),
                ok=payload.get("ok"),
                skipped=payload.get("skipped"),
                elapsed_ms=payload.get("elapsed_ms", payload.get("ms")),
                path=config.DATA_DIR / "perception_events.jsonl",
                **payload)
        except Exception as exc:  # noqa: BLE001
            logger.debug("perception event 落盘失败: %s", exc)

    @app.post("/api/phone_frame")
    def api_phone_frame() -> Any:
        """手机摄像头推帧：base64 帧 → 落盘 UPLOAD_DIR → vision_describe 描述。

        请求体 JSON：{"image_base64": "<dataURI|纯base64>", "prompt"?: "..."}
        返回 {ok, attach_name, url, description, engine, model, elapsed_ms,
        width, height, error?}。attach_name 可直接作为 /api/chat attachments
        附件名，复用既有附件识别注入链路，让主模型基于画面继续对话。
        P2（2026-10-26）：多设备接入——请求体可选 device_id / session_id；帧 ID =
        attach_name（时间戳+随机串）；感知事件与熵流按设备/会话归属。
        P3（2026-10-26）：本端点强制令牌鉴权（无/错令牌 403，回环不再例外）；
        隐私开关关闭时拒绝接收（403 vision_disabled）。
        """
        # P3（2026-10-26）：强制令牌鉴权 gate（独立于 _remote_access_gate 的回环
        # 例外——推帧是隐私敏感通道，本机回环也必须携带有效令牌）。
        _pf_token = _extract_token()
        _pf_verdict = tokens.validate(_pf_token)
        if not _pf_verdict.get("ok"):
            _http_audit({
                "event": "phone_frame_denied",
                "ip": request.remote_addr or "unknown",
                "reason": _pf_verdict.get("reason", "invalid"),
                "token_present": bool(_pf_token),
            })
            return jsonify({
                "ok": False,
                "error": "phone_frame 需要有效访问令牌（X-Access-Token）",
                "access_denied": True,
                "reason": _pf_verdict.get("reason", "invalid"),
            }), 403
        g.access_token_id = _pf_verdict.get("token_id")
        g.access_expires_at = _pf_verdict.get("expires_at")
        # P3（2026-10-26）：服务端视觉接收隐私开关——关闭即断流。
        nonlocal _vision_recv_enabled
        if not _vision_recv_enabled:
            _http_audit({
                "event": "phone_frame_privacy_blocked",
                "ip": request.remote_addr or "unknown",
                "token_id": g.access_token_id,
            })
            return jsonify({
                "ok": False, "error": "服务端视觉接收已关闭（隐私开关）",
                "vision_disabled": True,
            }), 403
        data = request.get_json(silent=True) or {}
        # P2（2026-10-26）：设备/会话归属。device_id 缺省 "default"；session_id
        # 缺省沿用 device_id（同一设备推帧与文本问答自然归属同一会话）。
        device_id = str(data.get("device_id") or "").strip()[:64] or "default"
        session_id = str(data.get("session_id") or "").strip()[:128] or device_id
        b64 = str(data.get("image_base64") or data.get("image") or "").strip()
        if not b64:
            return jsonify({"ok": False, "error": "缺少 image_base64 字段"}), 400
        if len(b64) > _PHONE_FRAME_B64_MAX:
            return jsonify({"ok": False,
                            "error": "图片过大（base64 超过 25MB），请压缩后重试"}), 413
        prompt = str(data.get("prompt") or "").strip() or None
        t0 = time.time()
        # 打断修复（2026-10-26）：可观测性——响应携带对话处理中状态，前端据此降频推帧
        _chat_busy = bool(getattr(core, "task_in_progress", False)
                          or getattr(core, "busy", False))
        # P1（2026-10-26）：记录相邻推帧间隔，作为 E_b 抖动源（feed_tool latency）
        global _phone_frame_last_ts, _phone_frame_interval_ms
        _phone_frame_interval_ms = max(
            0.0, (t0 - _phone_frame_last_ts) * 1000.0
            if _phone_frame_last_ts is not None else 0.0)
        _phone_frame_last_ts = t0
        attach_name = ""
        w = h = 0
        try:
            if b64.startswith("data:"):  # 兼容 data URI 前缀
                b64 = b64.split(",", 1)[-1]
            raw = base64.b64decode(b64, validate=False)
            from PIL import Image as _PILImage
            img = _PILImage.open(io.BytesIO(raw))
            img.load()
            if img.mode != "RGB":
                img = img.convert("RGB")
            config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
            attach_name = (f"phone_frame_{time.strftime('%Y%m%d_%H%M%S')}_"
                           f"{uuid.uuid4().hex[:6]}.jpg")
            img.save(config.UPLOAD_DIR / attach_name, "JPEG", quality=82,
                     optimize=True)
            w, h = img.size
        except Exception as exc:  # noqa: BLE001
            _perception_log_event({
                "ts": time.time(), "source": "phone_frame", "ok": False,
                "stage": "decode_save", "error": str(exc)[:300],
                "elapsed_ms": int((time.time() - t0) * 1000),
            })
            return jsonify({"ok": False, "error": f"帧解码/保存失败: {exc}",
                            "attach_name": attach_name or None}), 400
        # P1（2026-10-25）：轻量筛帧——帧差/亮度变化均低于阈值时判定为静止
        # 无效帧，跳过 vision_describe（不发大模型），避免推流积压。
        _static, _fdiff, _bdiff = _phone_frame_is_static(raw)
        _elapsed_ms = int((time.time() - t0) * 1000)
        if _static:
            _perception_log_event({
                "ts": time.time(), "source": "phone_frame", "ok": False,
                "skipped": True, "stage": "static_filter",
                "frame_diff": round(_fdiff, 2),
                "bright_delta": round(_bdiff, 2),
                "attach_name": attach_name, "width": w, "height": h,
                "device_id": device_id, "session_id": session_id,
                "elapsed_ms": _elapsed_ms,
                "token_id": getattr(g, "access_token_id", None),
                "remote": not _is_loopback_request(),
            })
            if _emit_entropy_event is not None:
                _emit_entropy_event(
                    _NODE_EMBODIED, _KIND_END,
                    metrics={"ok": False, "skipped": True,
                             "latency_ms": round(_phone_frame_interval_ms, 1),
                             "frame_diff": round(_fdiff, 2),
                             "bright_delta": round(_bdiff, 2),
                             "w": w, "h": h,
                             "device_id": device_id},
                    summary={"tool": "phone_frame", "source": "phone_frame",
                             "attach_name": attach_name,
                             "device_id": device_id,
                             "stage": "static_filter",
                             "description_trunc": "(静止帧已轻量筛帧过滤)"},
                    session_id=session_id)
            return jsonify({
                "ok": True, "skipped": True, "attach_name": attach_name,
                "url": f"/uploads/{attach_name}",
                "frame_id": attach_name,
                "chat_busy": _chat_busy,
                "device_id": device_id, "session_id": session_id,
                "description": None,
                "engine": "", "model": "",
                "elapsed_ms": _elapsed_ms,
                "width": w, "height": h,
                "error": None,
                "hint": "静止帧已轻量筛帧过滤，未调用大模型（服务端兜底）",
            })
        # 统一视觉入口：直接复用 backend/multimodal/engine.vision_describe
        # （base64 入参签名已确认：vision_describe(image_base64=...)），不重复造轮子。
        try:
            from ..multimodal.engine import vision_describe as _vd
        except Exception:  # noqa: BLE001
            _vd = None
        out = _vd(image_base64=base64.b64encode(raw).decode("ascii"),
                  prompt=prompt) if _vd is not None else None
        ok = bool(out and out.get("success"))
        description = (out or {}).get("result", {}).get("text", "") if ok else ""
        error = ("" if ok else str((out or {}).get("result", {}).get("error")
                                   or "视觉识别失败"))
        _perception_log_event({
            "ts": time.time(), "source": "phone_frame", "ok": ok,
            "attach_name": attach_name,
            "engine": (out or {}).get("engine", ""),
            "model": (out or {}).get("result", {}).get("model", ""),
            "width": w, "height": h,
            "device_id": device_id, "session_id": session_id,
            "elapsed_ms": _elapsed_ms,
            "description_trunc": (description or "")[:200],
            "error": error[:300] if error else "",
            "token_id": getattr(g, "access_token_id", None),
            "remote": not _is_loopback_request(),
        })
        # P1：感知事件写入 entropy_bus（NODE_EMBODIED → 自动派生 E_b → 汇入 R_c）
        if _emit_entropy_event is not None:
            _emit_entropy_event(
                _NODE_EMBODIED, _KIND_END,
                metrics={"ok": ok, "latency_ms": round(_phone_frame_interval_ms, 1),
                         "w": w, "h": h, "device_id": device_id},
                summary={"tool": "phone_frame", "source": "phone_frame",
                         "attach_name": attach_name,
                         "device_id": device_id,
                         "engine": (out or {}).get("engine", ""),
                         "model": (out or {}).get("result", {}).get("model", ""),
                         "description_trunc": (description or "")[:200]},
                session_id=session_id)
            try:
                _esnap = _exec_entropy_snapshot() if _exec_entropy_snapshot else {}
                if _esnap and _esnap.get("available"):
                    core.entropy.feed_embodied_entropy(
                        float(_esnap.get("eb", 0.0)),
                        components=_esnap.get("components"))
            except Exception:  # noqa: BLE001
                pass
        return jsonify({
            "ok": ok, "attach_name": attach_name,
            "url": f"/uploads/{attach_name}",
            "frame_id": attach_name,
            "chat_busy": _chat_busy,
            "device_id": device_id, "session_id": session_id,
            "description": description or None,
            "engine": (out or {}).get("engine", ""),
            "model": (out or {}).get("result", {}).get("model", ""),
            "elapsed_ms": _elapsed_ms,
            "width": w, "height": h,
            "error": error or None,
            "hint": "将 attach_name 作为 /api/chat attachments 附件名，"
                    "主模型可基于画面继续对话",
        })

    # ------------------------------------------------------------------
    # P1（2026-10-25）：最近感知事件（GUI 视觉感知时间线数据源）
    # ------------------------------------------------------------------
    @app.get("/api/perception/recent")
    def api_perception_recent() -> Any:
        """返回 perception_events.jsonl 尾部成功感知事件（只读）。

        limit 默认 10、上限 50；device_id 可选，传入时仅返回该设备的感知事件
        （P2 多设备接入：2 台手机并发推帧，回复按会话正确归属）。
        返回 ok=True 且未 skipped 的事件，倒序（最新在前）。
        """
        try:
            limit = max(1, min(50, int(request.args.get("limit", 10))))
        except (TypeError, ValueError):
            limit = 10
        device_filter = str(request.args.get("device_id") or "").strip()[:64]
        rows: list[dict[str, Any]] = []
        p = config.DATA_DIR / "perception_events.jsonl"
        try:
            with p.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rows.append(json.loads(line))
                    except Exception:  # noqa: BLE001
                        continue
        except FileNotFoundError:
            rows = []
        except Exception as exc:  # noqa: BLE001
            logger.debug("perception recent 读取失败: %s", exc)
        ok_rows = [r for r in rows if r.get("ok") and not r.get("skipped")]
        if device_filter:
            ok_rows = [r for r in ok_rows if r.get("device_id") == device_filter]
        ok_rows = ok_rows[-limit:]
        ok_rows.reverse()
        return jsonify({
            "ok": True, "count": len(ok_rows),
            "total": len(rows), "device_id": device_filter or None,
            "events": ok_rows,
        })

    # ------------------------------------------------------------------
    # P3（2026-10-26）：隐私开关——服务端视觉接收控制
    # GET 返回当前状态；POST {"enabled": bool} 切换（关闭即断流，不再接收帧）。
    # ------------------------------------------------------------------
    @app.get("/api/privacy/vision")
    def api_privacy_vision_get() -> Any:
        nonlocal _vision_recv_enabled
        return jsonify({
            "ok": True,
            "enabled": bool(_vision_recv_enabled),
            "phone_frame_ttl_hours": int(getattr(config, "PHONE_FRAME_TTL_HOURS", 24)),
            "cleanup_interval_sec": int(getattr(
                config, "PHONE_FRAME_CLEANUP_INTERVAL_SEC", 3600)),
        })

    @app.post("/api/privacy/vision")
    def api_privacy_vision_set() -> Any:
        data = request.get_json(silent=True) or {}
        enabled = bool(data.get("enabled"))
        nonlocal _vision_recv_enabled
        _vision_recv_enabled = enabled
        _http_audit({
            "event": "vision_recv_switch",
            "enabled": enabled,
            "ip": request.remote_addr or "unknown",
            "token_id": getattr(g, "access_token_id", None),
        })
        logger.info("P3 隐私开关：服务端视觉接收 -> %s", "开" if enabled else "关")
        return jsonify({
            "ok": True, "enabled": bool(_vision_recv_enabled),
            "message": "服务端视觉接收已开启" if enabled else "服务端视觉接收已关闭（不再接收帧）",
        })

    # ------------------------------------------------------------------
    # 移动端聚合状态：一次拉取，减少手机轮询压力
    # ------------------------------------------------------------------
    @app.get("/api/mobile_status")
    def api_mobile_status() -> Any:
        """返回移动端精简聚合状态。

        无令牌的远程访问（分级放开默认拒绝）只返回灯塔字段（模型概要 /
        S_c / 熵状态 / 免疫开关），不暴露工具日志、技能清单、参数配置；
        本机回环或携带有效令牌的远程请求返回完整聚合状态。
        """
        st = core.get_status()
        if not getattr(g, "access_token_id", None):
            raw_model = st.get("model") or {}
            model_summary = {"name": "ire-agi-v8"}
            if isinstance(raw_model, dict):
                nm = raw_model.get("name") or raw_model.get("model") or "ire-agi-v8"
                model_summary = {"name": nm}
            elif isinstance(raw_model, str) and raw_model:
                model_summary = {"name": raw_model[:60]}
            immune = st.get("immune") or {}
            return jsonify({
                "ts": time.time(),
                "model": model_summary,
                "sc": st.get("sc", 0.0),
                "entropy_state": st.get("entropy_state", "UNKNOWN"),
                "history_len": st.get("history_len", 0),
                "immune": {
                    "enabled": bool(immune.get("enabled", False)),
                    "approval_gate": bool(immune.get("approval_gate", False)),
                },
                "token_required": True,
                "version": "v8-mobile-1",
            })
        try:
            hist = core.entropy.get_history(24)
        except Exception:  # noqa: BLE001
            hist = []
        _dyn = _dynamic_registry()
        _cap_ver = 0
        _cap_updated_at = ""
        _cap_count = 0
        if _dyn is not None:
            _snap = _dyn.snapshot()
            _cap_ver = int(_snap.get("version", 1))
            _cap_updated_at = _snap.get("updated_at", "")
            _cap_count = int(_snap.get("count", 0))
        _ds = _dynsync_snapshot()
        return jsonify({
            "ts": time.time(),
            "server_ts": time.time(),
            "model": st.get("model", {}),
            "sc": st.get("sc", 0.0),
            "entropy_state": st.get("entropy_state", "UNKNOWN"),
            "entropy_history": hist,
            "tool_logs": _json_safe(st.get("tool_logs", [])),
            "healer": st.get("healer", {}),
            "skills": st.get("skills", []),
            "patterns": (st.get("patterns") or [])[:8],
            "settings": st.get("settings", {}),
            "history_len": st.get("history_len", 0),
            "immune": st.get("immune", {}),
            "token_expires_at": getattr(g, "access_expires_at", None),
            # [P0-DYNSYNC 2026-10-25] 能力清单指纹 + dynsync 常驻状态 + 远程审计计数
            "capability_version": _cap_ver,
            "capability_updated_at": _cap_updated_at,
            "capability_count": _cap_count,
            "dynsync_last_at": _ds.get("last_run_at", ""),
            "dynsync_run_count": _ds.get("run_count", 0),
            "dynsync_last_changed": bool(_ds.get("last_changed", False)),
            "remote_usage_count": _remote_usage_count(),
            "version": "v8-mobile-1",
        })

    # ------------------------------------------------------------------
    # P1-3 就绪探针：进程/模型后端/记忆层/工具链注册表 四探针
    # ------------------------------------------------------------------
    @app.get("/api/healthz")
    def api_healthz() -> Any:
        """就绪探针（P1-3，2026-09-12）。

        返回结构化 JSON：{"status":"ok|degraded|down","checks":{process,model,memory,registry}}。
        - ok：四探针全部通过；degraded：部分探针异常但服务仍可响应；
          down：所有探针异常（HTTP 503，供负载均衡/监控摘流）。
        - 安全设计：无令牌的远程探测（_remote_access_gate 例外时置 g.healthz_minimal）
          仅返回整体 status，不返回任何 checks 明细/内部路径/IP/版本；
          本机回环或携带有效令牌时返回完整 checks（checks 内也不含敏感信息）。
        - 仅执行只读/低开销探测：Ollama 2s 短超时、SQLite 只读+内存写校验、
          registry 复用 core.tools 判活，全程不加载大模型、无写副作用。
        """
        checks: dict[str, Any] = {
            "process": "ok",       # 探针一·进程存活：能到达本路由即存活
            "model": _probe_ollama(),      # 探针二·模型后端(Ollama)可达
            "memory": _probe_sqlite(),     # 探针三·记忆层 SQLite 可读写
            "registry": _probe_registry(core),  # 探针四·工具链注册表可实例化
        }
        degraded = [k for k, v in checks.items() if v != "ok"]
        status = "ok"
        if degraded:
            status = "degraded" if len(degraded) < len(checks) else "down"
        code = 200 if status != "down" else 503
        if getattr(g, "healthz_minimal", False):
            return jsonify({"status": status}), code
        return jsonify({"status": status, "checks": checks}), code

    # ------------------------------------------------------------------
    # 桌面截图：手机端实时预览桌面画面
    # ------------------------------------------------------------------
    @app.get("/api/screenshot")
    def api_screenshot() -> Any:
        """抓取桌面全屏并返回 JPEG(base64)，w 参数控制宽度（默认 1280）。"""
        try:
            from PIL import ImageGrab
            img = ImageGrab.grab(all_screens=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("screenshot grab failed: %s", exc)
            return jsonify({
                "ok": False,
                "error": "screenshot_unavailable: 当前会话无法截取桌面",
            }), 500
        try:
            max_w = int(request.args.get("w", "1280") or 1280)
            if img.width > max_w:
                img = img.resize((max_w, int(img.height * max_w / img.width)))
            buf = io.BytesIO()
            img.convert("RGB").save(buf, "JPEG", quality=60)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            return jsonify({
                "ok": True,
                "image": "data:image/jpeg;base64," + b64,
                "ts": time.time(),
                "width": img.width,
                "height": img.height,
            })
        except Exception as exc:  # noqa: BLE001
            logger.warning("screenshot encode failed: %s", exc)
            return jsonify({"ok": False, "error": str(exc)}), 500

    # ------------------------------------------------------------------
    # 桌面实时画面 · MJPEG 直播流（移动端直连，替代 3s 轮询截图）
    # 客户端 <img src> 直接播放 multipart/x-mixed-replace；
    # 客户端断开（generator close）即自动停采，避免空转占 CPU。
    # ------------------------------------------------------------------
    _mjpeg_streams = {"active": 0, "lock": threading.Lock(), "max": 3}

    @app.get("/api/screenshot/mjpeg")
    def api_screenshot_mjpeg() -> Any:
        """MJPEG 实时桌面流。w/fps/q 控制宽度/帧率/质量；
        远程访问沿用统一令牌 gate（query ?token= 或 Header 均可）。"""
        try:
            from PIL import ImageGrab
        except Exception:  # noqa: BLE001
            return jsonify({"ok": False, "error": "PIL 不可用"}), 500
        with _mjpeg_streams["lock"]:
            if _mjpeg_streams["active"] >= _mjpeg_streams["max"]:
                return jsonify({
                    "ok": False,
                    "error": "直播流并发数已达上限（3），请关闭其他预览后重试",
                }), 429
            _mjpeg_streams["active"] += 1

        max_w = int(request.args.get("w", "1000") or 1000)
        max_w = max(320, min(max_w, 1920))
        fps = int(request.args.get("fps", "4") or 4)
        fps = max(1, min(fps, 8))
        quality = int(request.args.get("q", "58") or 58)
        quality = max(40, min(quality, 85))
        min_interval = 1.0 / fps

        def gen() -> Any:
            last = 0.0
            try:
                while True:
                    now = time.time()
                    wait = min_interval - (now - last)
                    if wait > 0:
                        time.sleep(wait)
                    last = time.time()
                    img = ImageGrab.grab(all_screens=True)
                    if img.width > max_w:
                        img = img.resize(
                            (max_w, int(img.height * max_w / img.width)))
                    buf = io.BytesIO()
                    img.convert("RGB").save(buf, "JPEG", quality=quality)
                    frame = buf.getvalue()
                    yield (b"--frame\r\n"
                           b"Content-Type: image/jpeg\r\n"
                           b"Content-Length: " + str(len(frame)).encode("ascii") +
                           b"\r\n\r\n" + frame + b"\r\n")
            except GeneratorExit:
                pass
            except Exception:  # noqa: BLE001
                # 会话锁定/断开等瞬时异常：容忍后继续尝试下一帧
                time.sleep(0.5)
            finally:
                with _mjpeg_streams["lock"]:
                    _mjpeg_streams["active"] = max(
                        0, _mjpeg_streams["active"] - 1)

        return Response(
            gen(),
            mimetype="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    # ------------------------------------------------------------------
    # API 路由
    # ------------------------------------------------------------------
    @app.post("/api/asr")
    def api_asr() -> Any:
        """移动端语音输入：接收录音文件（webm/opus/mp4 等），本地转写返回文本。

        远程隔离说明：仅将语音转为文本回填输入框，不执行工具、
        不访问受限资源；后续发送仍走 /api/chat 的远程受限会话。
        """
        f = request.files.get("audio") or request.files.get("file")
        if f is None:
            return jsonify({"ok": False, "error": "缺少音频字段 audio"}), 400
        try:
            suffix = Path(f.filename or "").suffix or ".webm"
            tmp = config.DATA_DIR / f"_asr_tmp_{uuid.uuid4().hex}{suffix}"
            tmp.parent.mkdir(parents=True, exist_ok=True)
            try:
                f.save(tmp)
                model = _get_asr_model()
                # 识别质量修复（2026-10-26）：转写参数全面加固——
                #   temperature=0.0           贪心解码，避免随机采样引入幻觉词；
                #   condition_on_previous_text=False  不依赖上一段上下文，短句/单句口语更稳；
                #   compression_ratio_threshold=2.4 / log_prob_threshold=-1.0 / no_speech_threshold=0.6
                #                              三重门过滤重复/低置信/纯噪声段；
                #   vad_parameters(min_silence_duration_ms=300)  服务端二次切分，裁掉句中长静音；
                #   initial_prompt 明确"只听写用户原话"，减少模型自作主张补充解释。
                segments, info = model.transcribe(
                    str(tmp), language="zh", vad_filter=True,
                    beam_size=5, temperature=0.0,
                    condition_on_previous_text=False,
                    compression_ratio_threshold=2.4,
                    log_prob_threshold=-1.0,
                    no_speech_threshold=0.6,
                    vad_parameters={"min_silence_duration_ms": 300},
                    initial_prompt="以下是一段中文语音，请只听写用户说的话，不要添加任何解释或补充。")
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            text = "".join(s.text for s in segments).strip()
            if not text:
                return jsonify({"ok": False, "error": "未识别到有效语音"}), 422
            return jsonify({
                "ok": True,
                "text": text,
                "language": getattr(info, "language", "zh"),
            })
        except FileNotFoundError as exc:
            logger.warning("asr model missing: %s", exc)
            return jsonify({"ok": False, "error": str(exc)}), 503
        except Exception as exc:  # noqa: BLE001
            logger.exception("asr 处理失败")
            return jsonify({"ok": False, "error": f"语音识别失败: {exc}"}), 500

    @app.post("/api/tts")
    def api_tts() -> Any:
        """移动端语音输出：接收 {text}，返回本地 edge-tts 合成 MP3。

        复用 backend.tools.tts_engine.synthesize_mp3（与桌面端播报同源，
        文本统一经 clean_speech_text 去 Markdown 符号）；不触发本机扬声器，
        移动端浏览器拿到 MP3 字节自行播放。纯本地合成，不执行工具、
        不访问受限资源。
        """
        payload = request.get_json(silent=True) or {}
        text = str(payload.get("text") or "").strip()
        if not text:
            return jsonify({"ok": False, "error": "缺少文本 text"}), 400
        try:
            from ..tools.tts_engine import synthesize_mp3
        except Exception as exc:  # noqa: BLE001
            logger.exception("tts engine import 失败")
            return jsonify({"ok": False, "error": f"TTS 引擎不可用: {exc}"}), 500
        try:
            data = synthesize_mp3(text)
        except Exception as exc:  # noqa: BLE001
            logger.exception("tts 合成失败")
            return jsonify({"ok": False, "error": f"语音合成失败: {exc}"}), 500
        if not data:
            return jsonify({"ok": False, "error": "无有效播报文本"}), 422
        return send_file(
            io.BytesIO(data), mimetype="audio/mpeg",
            as_attachment=False, download_name="tts.mp3", max_age=0)

    @app.post("/api/chat")
    def api_chat() -> Any:
        """处理一条聊天消息（支持上传附件真实识别后注入上下文）。"""
        data = request.get_json(silent=True) or {}
        message = (data.get("message") or "").strip()
        attachments = data.get("attachments") or []
        if isinstance(attachments, list):
            # 只取 name（服务端仅允许读取 UPLOAD_DIR 内文件，杜绝任意路径）
            att_names = []
            for att in attachments:
                if isinstance(att, dict) and att.get("name"):
                    att_names.append(str(att["name"]))
                elif isinstance(att, str):
                    att_names.append(att)
            attachments = att_names
        if not message and not attachments:
            return jsonify({"error": "消息或附件不能为空"}), 400
        if not llm.is_loaded:
            return jsonify({"error": "模型尚未加载完成，请稍候",
                            "loading": True}), 503
        # 请求开始：复位上一任务的取消标志，允许用户对本任务发起停止
        _TASK_CANCEL_EVT.clear()
        # P2-2（2026-09-19）会话归属：请求体可选 session_id 写入 entropy_bus 线程
        # 局部会话载体（复用既有 set_session/get_session，不新增全局状态）；cognitive
        # 侧在记忆沉淀时读取并透传到 memory_entries.session_id。开关关闭或未携带时
        # 置空，行为与改前完全一致。
        _p2_2_on = bool(getattr(config, "MEMORY_P2_2_ENABLED", True))
        try:
            from ..core.entropy_bus import set_session as _set_session
        except Exception:  # noqa: BLE001 —— 载体不可用时退化为无会话归属
            _set_session = None
        if _p2_2_on and _set_session is not None:
            _sid = str(data.get("session_id") or "").strip()
            _cap = int(getattr(config, "MEMORY_SESSION_ID_MAX_LEN", 128) or 128)
            _set_session(_sid[:max(1, _cap)] if _sid else "")
        # 阶段3b（2026-09-29）多话题：话题开关与话题 id 运行期动态读取（config 覆盖
        # 即时生效，无需重启）。开关关闭时恒不传 session_id → 调用形态与改造前一致。
        _multi_topic_on = bool(getattr(config, "MULTI_TOPIC_ENABLED", False))
        _topic_sid = str(data.get("session_id") or "").strip() if _multi_topic_on else ""
        try:
            final_message = message
            if attachments:
                descs = [_describe_attachment(n) for n in attachments]
                final_message = _attach_context_block(message, descs)
                logger.info("chat 附件上下文注入 %d 个（成功 %d）",
                            len(descs), sum(1 for d in descs if d.get("ok")))
            # 移动端简短模式（2026-10-26 延时优化）：手机端快速对话要求短回复，
            # 缩短 LLM 生成时间（31B 稳态约 42 tok/s，回复越短响应越快）。
            # 约束以独立提示行附加，模型遵循后回复显著变短；可一键回退（去掉本段）。
            _brief = bool(data.get("brief") or data.get("short"))
            if _brief and final_message:
                final_message = final_message.rstrip() + (
                    "\n\n[移动端语音交互] 请用 2-3 句简短口语直接回答，先给结论，"
                    "不要展开论述、不要列清单和表格，总字数控制在 60 字以内。")
            if not _is_loopback_request():
                # 非本机来源（外部网络）：进入远程受限会话（Remote Guard），落审计。
                # 说明：本机网卡 IP 属于「本机直连」，不走此分支，不降权。
                client_ip = request.remote_addr or "unknown"
                remote_guard.log_usage({
                    "event": "chat_remote",
                    "ip": client_ip,
                    "message": message if len(message) <= 200 else message[:200] + "…",
                    "attachments": len(attachments),
                })
                result = core.chat_remote(final_message)
                remote_guard.log_usage({
                    "event": "chat_remote_reply",
                    "ip": client_ip,
                    "ok": bool(result.get("ok", True)),
                    "error": (str(result.get("error"))[:200]
                              if result.get("error") else ""),
                })
            else:
                # 本机回环：本地全功能会话
                # 阶段3b（2026-09-29）：多话题开启时把本请求携带的话题 id 透传给
                # core.chat（历史落入该话题的独立分文件桶）；开关关闭时不传该参数，
                # 保持与改造前完全一致的调用形态。
                if _multi_topic_on:
                    result = core.chat(final_message, session_id=_topic_sid)
                else:
                    result = core.chat(final_message)
            # 2026-09-11 修复 BUG-3：在响应出口统一回填工具成败到自愈管理器。
            # cognitive 的 record_tool 只覆盖交互式路径，任务闭环与直连工具
            # 均未登记 → healer.tool_calls 长期为 0、R_c 被架空。此处按响应
            # 携带的 tool_logs 补齐，恢复 R_c / heal_stress 的真实压力信号。
            try:
                if isinstance(result, dict):
                    core.healer.ingest_tool_logs(result.get("tool_logs") or [])
            except Exception:  # noqa: BLE001 —— 观测回填失败不得影响对话主链路
                logger.debug("tool_logs 回填失败", exc_info=True)
            if _TASK_CANCEL_EVT.is_set():
                # 任务执行期间用户发起了停止：返回 cancelled（而非 500 错误）
                return jsonify({"cancelled": True,
                                "reply": "任务已由用户手动停止"})
            # [P1FIX_20261005] token 统计回填：直通分支 usage 恒 0 时用真实计数补齐（缺陷⑤）
            _backfill_usage(result)
            # [F1-FIX 2026-11-04] 对话闭环补齐：Web/移动端同样做经验沉淀 +
            # 熵回填（与 GUI gui_chat_mixin.py 任务2 同一套后处理）。
            # 失败只降级、不阻断对话；结果同时回写进响应，便于前端/巡检观测。
            _f1_post = _api_chat_postprocess(core, result)
            if isinstance(result, dict):
                result["post_process"] = _f1_post
            return jsonify(result)
        except Exception as exc:  # noqa: BLE001
            logger.exception("chat 处理失败")
            return jsonify({"error": f"处理失败: {exc}"}), 500
        finally:
            # 请求结束：复位取消标志，不影响后续新任务
            _TASK_CANCEL_EVT.clear()
            # P2-2：复位线程局部会话载体，避免线程复用把本请求的会话归属
            # 带到下一个请求（关闭开关时不触碰载体，等同改前行为）
            if _p2_2_on and _set_session is not None:
                try:
                    _set_session("")
                except Exception:  # noqa: BLE001
                    pass

    @app.post("/api/chat/stop")
    def api_chat_stop() -> Any:
        """用户级停止开关：置位取消事件，正在执行的 /api/chat 任务在下一检查点退出。

        配合 cognitive 各循环检查点与 code_exec 子进程终止，慢任务数秒内即可停住。
        """
        _TASK_CANCEL_EVT.set()
        logger.info("用户请求停止当前任务（cancel 事件已置位）")
        return jsonify({"ok": True, "message": "停止信号已发送"})

    @app.get("/api/status")
    def api_status() -> Any:
        """返回系统状态（含 autopilot 允许清单关停态）。"""
        body = core.get_status()
        try:
            from backend.security.audit_autopilot import status as _ap_status
            body["autopilot_admit_set"] = _ap_status()
        except Exception as exc:  # noqa: BLE001
            body["autopilot_admit_set"] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
        # [BATCH2 2026-11-15] 意识熵口径仲裁：live/真认知帧/快照三级仲裁，旧快照显式标 stale
        try:
            from backend.api.v8_health_endpoints import merge_entropy_arbitration
            merge_entropy_arbitration(body)
        except Exception as exc:  # noqa: BLE001
            body["entropy_unified"] = {"authority": "none",
                                       "error": f"{type(exc).__name__}: {exc}"[:200]}
        return jsonify(body)

    @app.get("/api/tools")
    def api_tools() -> Any:
        """返回可用工具列表。"""
        return jsonify({"tools": core.tools.list_tools()})

    @app.get("/api/capabilities")
    def api_capabilities() -> Any:
        """P2（2026-09-19）端能力探测：移动端据此把不可用写操作置灰并提示。

        [DYNAMIC-IFACE 2026-10-11 阶段一] 改为动态生成：聚合 DynamicCapabilityRegistry
        能力清单（含分组/风险/只读/启用元数据），保留 is_local/features 兼容字段
        （mobile 置灰逻辑不变）；支持 ?group= / ?keyword= / ?enabled= 过滤。
        纯只读、无副作用；不返回路径/令牌等敏感信息。
        判据与 _local_only() 完全一致，保证"探测结果"与"实际放行"不会漂移。
        """
        local = bool(_is_loopback_request())
        dyn = _dynamic_registry()
        raw: list[dict[str, Any]] = []
        if dyn is not None:
            raw = [dict(c) for c in dyn.list()]
        group = (request.args.get("group") or "").strip()
        keyword = (request.args.get("keyword") or "").strip().lower()
        enabled = (request.args.get("enabled") or "").strip()
        if group:
            raw = [c for c in raw if c.get("group") == group]
        if keyword:
            raw = [c for c in raw
                   if keyword in str(c.get("name", "")).lower()
                   or keyword in str(c.get("description", "")).lower()]
        if enabled in ("true", "false"):
            want = enabled == "true"
            raw = [c for c in raw if bool(c.get("enabled", True)) is want]
        items = [{
            "name": c.get("name", ""),
            "version": c.get("version", "1"),
            "group": c.get("group", "tools"),
            "description": c.get("description", ""),
            "parameters": c.get("parameters") or {},
            "risk_level": c.get("risk_level", "low"),
            "readonly": bool(c.get("readonly", False)),
            "enabled": bool(c.get("enabled", True)),
            "updated_at": c.get("updated_at", ""),
            # [P0-DYNSYNC 2026-10-25] 远程允许清单标记：手机端据此置灰/放行调用按钮
            "remote_invokable": bool(remote_guard.is_remote_invokable(c.get("name", ""))),
        } for c in raw]
        return jsonify({
            "is_local": local,
            "write_ops_allowed": local,
            "reason": "" if local else "仅桌面端可操作",
            "features": {
                "skills_write": local,
                "settings_write": local,
                "reset": local,
                "upload": True,
                "chat": True,
            },
            "dynamic": dyn is not None,
            "version": 1,
            "updated_at": (dyn.updated_at() if dyn is not None else ""),
            "count": len(items),
            "groups": sorted({c.get("group", "tools") for c in items}),
            "remote_usage_count": _remote_usage_count(),
            "dynsync": _dynsync_snapshot(),
            "items": items,
        })

    @app.get("/api/capabilities/poll")
    def api_capabilities_poll() -> Any:
        """[P0-DYNSYNC 2026-10-25] 轻量增量探针（能力清单/状态定时增量）。

        远程需有效令牌（before_request 统一校验）；手机端轮询据此判断
        version/updated_at 指纹是否变化，变化才全量重拉 /api/capabilities。
        纯只读、无副作用；items 仅含增量比对所需字段，不泄露路径/令牌。
        """
        dyn = _dynamic_registry()
        if dyn is None:
            return jsonify({
                "version": 0, "updated_at": "", "count": 0,
                "items": [], "remote_usage_count": _remote_usage_count(),
                "dynsync": _dynsync_snapshot(),
            })
        snap = dyn.snapshot()
        items = [{
            "name": c.get("name", ""),
            "version": c.get("version", "1"),
            "group": c.get("group", "tools"),
            "readonly": bool(c.get("readonly", False)),
            "enabled": bool(c.get("enabled", True)),
            "remote_invokable": bool(remote_guard.is_remote_invokable(c.get("name", ""))),
            "updated_at": c.get("updated_at", ""),
        } for c in snap.get("items", [])]
        return jsonify({
            "version": int(snap.get("version", 1)),
            "updated_at": snap.get("updated_at", ""),
            "count": int(snap.get("count", 0)),
            "items": items,
            "remote_usage_count": _remote_usage_count(),
            "dynsync": _dynsync_snapshot(),
        })

    @app.get("/api/capabilities/events")
    def api_capabilities_events() -> Any:
        """[DYNAMIC-IFACE] 注册表变更事件流（SSE，阶段一快照轮询版）。

        [P0-DYNSYNC 2026-10-25] 远程放开：持有有效令牌的远程来源可订阅，
        无令牌远程仍 403；开关 CAPABILITIES_SSE_ENABLED=False 时返回 404。
        """
        if not getattr(config, "CAPABILITIES_SSE_ENABLED", True):
            return jsonify({"error": "SSE 未启用"}), 404
        if not _is_loopback_request() and not getattr(g, "access_token_id", None):
            return jsonify({"error": "SSE 订阅需要有效访问令牌（远程受限）"}), 403
        if not _is_loopback_request():
            remote_guard.log_usage({
                "event": "capabilities_sse_subscribe",
                "endpoint": "/api/capabilities/events",
                "token_id": getattr(g, "access_token_id", None),
            })
        dyn = _dynamic_registry()
        if dyn is None:
            return jsonify({"error": "动态注册表未启用"}), 404

        def _stream():
            last_snapshot = None
            try:
                while True:
                    snap = dyn.snapshot()
                    if snap != last_snapshot:
                        last_snapshot = snap
                        payload = {"event": "registry_snapshot", "data": snap}
                        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    time.sleep(2.0)
            except GeneratorExit:
                return

        return Response(_stream(), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache",
                                 "X-Accel-Buffering": "no"})

    @app.post("/api/capabilities/invoke")
    def api_capabilities_invoke() -> Any:
        """[DYNAMIC-IFACE] 通用能力调用端点（统一 envelope + 统一错误码）。

        安全：与 cognitive 内部调用共用 registry.call（preflight 免疫闸不绕过）；
        仅注册表内 enabled 且 group=tools 的能力可经此端点执行（上传/会话类不开）。
        请求/响应均带 request_id，执行 entry 落审计。
        [P0-DYNSYNC 2026-10-25] 远程放开：持有有效令牌的远程来源仅允许
        remote_guard.remote_admission 动态判定的可远程调用能力（只读/受限作用域），
        其余写/系统能力保持拒绝并落审计（前后端边界一致化）。
        """
        data = request.get_json(silent=True) or {}
        request_id = str(data.get("request_id") or uuid.uuid4().hex[:16])
        capability = str(data.get("capability") or "").strip()
        arguments = data.get("arguments") or {}
        if not capability:
            return _cap_error(1003, "缺少 capability", request_id)
        if not isinstance(arguments, dict):
            return _cap_error(1003, "arguments 必须为 JSON 对象", request_id)
        dyn = _dynamic_registry()
        if dyn is None:
            return _cap_error(2004, "动态注册表未启用", request_id)
        cap = dyn.get(capability)
        if cap is None:
            return _cap_error(1001, f"未知能力: {capability}", request_id)
        if not bool(cap.get("enabled", True)):
            return _cap_error(2003, f"能力已禁用: {capability}", request_id)
        if cap.get("group") not in (None, "tools"):
            return _cap_error(2003, "仅工具类能力可经通用调用端点执行", request_id)
        is_local = _is_loopback_request()
        if not is_local:
            # [P0-DYNSYNC 2026-10-25] 远程只读放开：允许清单能力经 remote_context
            # 受限执行（preflight 远程裁决链不变），非允许清单拒绝并落审计。
            # [P0-1 2026-11-06] 远程判定必须带参数：原先仅 is_remote_invokable(capability)
            # 不带 arguments，network_request 传内网地址（如 http://192.168.1.1/admin）
            # 会被判 allow 并真实执行。改为 remote_admission(capability, arguments, registry)
            # 走带参裁决（行为推导 + URL 私网/元数据校验），deny 直接返回真实 reason。
            _verdict = remote_guard.remote_admission(
                capability, arguments or {}, getattr(core, "tools", None))
            if not _verdict.get("allow", False):
                _reason = (_verdict.get("reason") or _verdict.get("basis")
                           or "未通过远程准入判定")
                remote_guard.log_usage({
                    "event": "capabilities_invoke_denied",
                    "capability": capability,
                    "remote_blocked": True,
                    "basis": _verdict.get("basis"),
                    "reason": _reason,
                    "request_id": request_id,
                    "args": arguments,
                })
                return _cap_error(
                    3002,
                    f"远程受限：能力 {capability} 被拒绝（{_reason}）",
                    request_id)
            remote_guard.log_usage({
                "event": "capabilities_invoke",
                "capability": capability,
                "decision": "allow",
                "basis": _verdict.get("basis") or "remote_guard_admission",
                "request_id": request_id,
                "args": arguments,
            })
            try:
                with remote_guard.remote_context():
                    entry = core.tools.call(capability, arguments, request_id=request_id)
            except Exception as exc:  # noqa: BLE001
                return _cap_error(2002, f"执行异常: {exc}", request_id)
        else:
            try:
                entry = core.tools.call(capability, arguments, request_id=request_id)
            except Exception as exc:  # noqa: BLE001
                return _cap_error(2002, f"执行异常: {exc}", request_id)
        if entry.get("status") == "error":
            ec = int(entry.get("error_code") or 2002)
            msg = str(entry.get("result", {}).get("error") or "执行失败")
            return _cap_error(ec, msg, request_id, details={"tool_entry": entry})
        return jsonify({
            "version": 1,
            "request_id": request_id,
            "ok": True,
            "status": "ok",
            "error": {"code": 0, "message": "", "details": {}},
            "result": entry.get("result"),
            "meta": {
                "latency_ms": entry.get("duration_ms"),
                "tool_status": entry.get("status"),
                "immune": entry.get("immune_blocked"),
                "dropped_args": entry.get("dropped_args"),
            },
        })

    @app.post("/api/emergence/trigger")
    def api_emergence_trigger() -> Any:
        """[EMERGENCE-P1 2026-10-26] 手动触发一次动态涌现闭环（最小版状态机）。

        Body(可选): {"candidates": [...], "reason": "..."}
        - candidates: 合法候选列表（复用/变异算子，上限 EMERGENCE_CANDIDATE_LIMIT=3），
          省略时引擎使用内置复用候选；
        - reason: 触发原因标识（默认 manual）。
        返回：状态机轨迹（IDLE→TRIGGERED→GENERATE→EVALUATE→SELECT→DEPLOY→
        VERIFY→LEARN→SETTLED，或 DISCARD/回滚）、部署结果、熵健康门、deploy_log id。
        """
        _local = _local_only()
        if _local is not None:
            return _local
        data = request.get_json(silent=True) or {}
        candidates = data.get("candidates") or []
        reason = str(data.get("reason") or "manual")
        if not getattr(config, "EMERGENCE_ENABLED", False):
            return jsonify({
                "version": 1, "ok": False, "status": "disabled",
                "error": {"code": 2003, "message": "emergence disabled by config",
                          "details": {}},
                "result": {"reason": "EMERGENCE_ENABLED=False"},
            }), 200
        from ..evolution.emergence_engine import EmergenceEngine
        engine = EmergenceEngine(project_root=config.PROJECT_ROOT, core=core,
                                 dynamic_registry=_dynamic_registry(),
                                 config_mod=config)
        result = engine.run_emergence_once(candidates=candidates, reason=reason)
        request_id = None
        for _t in (result.get("state_trace") or []):
            _snap = _t.get("snapshot") or {}
            if _snap.get("request_id"):
                request_id = _snap["request_id"]
                break
        return jsonify({
            "version": 1,
            "request_id": request_id,
            "ok": result.get("ok", False),
            "status": result.get("status", "idle"),
            "error": {"code": 0, "message": "", "details": {}},
            "result": result,
        }), 200

    @app.get("/api/confirm/pending")
    def api_confirm_pending() -> Any:
        """[P2-2026-11-05 彻底去人工审核] 人工待确认队列已下线。

        保留端点仅为 GUI / 旧客户端兼容：恒返回空队列，绝不产生挂起确认。
        medium 动作处置权已移交 risk_guard._wgh_dynamic_adjudicate（动态裁决）。
        """
        return jsonify({
            "version": 1,
            "ok": True,
            "status": "ok",
            "error": {"code": 0, "message": "", "details": {}},
            "result": {"pending": [], "human_review": "removed",
                       "policy": "wgh_dynamic_adjudication"},
        })

    @app.post("/api/confirm")
    def api_confirm() -> Any:
        """[P2-2026-11-05 彻底去人工审核] 人工 approve / deny 通道已物理下线。

        AGI 目标下不存在人工审批环节：一律返回 410，请求改由 WGH 动态裁决自动处置。
        """
        return jsonify({
            "version": 1,
            "ok": False,
            "status": "gone",
            "error": {"code": 410,
                      "message": "人工确认通道已下线：medium 动作由 WGH 动态裁决自动处置",
                      "details": {"policy": "wgh_dynamic_adjudication"}},
            "result": {},
        }), 410

    @app.get("/api/capabilities/<name>")
    def api_capability_detail(name: str) -> Any:
        """[DYNAMIC-IFACE] 单能力详情（动态注册表）。"""
        dyn = _dynamic_registry()
        if dyn is None:
            return jsonify({"error": "动态注册表未启用"}), 404
        cap = dyn.get(name)
        if cap is None:
            return jsonify({"error": "未知能力"}), 404
        return jsonify(dict(cap))

    @app.get("/api/skills")
    def api_skills() -> Any:
        return jsonify({"skills": core.get_skill_list()})

    @app.post("/api/skills")
    def api_skills_create() -> Any:
        _local = _local_only()
        if _local is not None:
            return _local
        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()
        desc = (data.get("description") or "").strip()
        prompt = (data.get("prompt") or "").strip()
        if not name:
            return jsonify({"error": "技能名称不能为空"}), 400
        try:
            skill = core.save_skill(name, desc, prompt)
            return jsonify({"skill": skill.to_dict()}), 201
        except OSError as exc:
            return jsonify({"error": f"保存失败: {exc}"}), 500

    @app.delete("/api/skills/<name>")
    def api_skills_delete(name: str) -> Any:
        _local = _local_only()
        if _local is not None:
            return _local
        ok = core.delete_skill(name)
        if not ok:
            return jsonify({"error": "技能不存在"}), 404
        return jsonify({"ok": True})

    @app.post("/api/settings")
    def api_settings() -> Any:
        _local = _local_only()
        if _local is not None:
            return _local
        data = request.get_json(silent=True) or {}
        settings = core.update_settings(**data)
        return jsonify({"settings": settings})

    @app.get("/api/switches")
    def api_switches() -> Any:
        """P1 修复（2026-09-25）：回报三开关"进程内实时值"，用于热切换生效核验。

        只读、无副作用；值为当前进程 backend.config 的真实取值（非源码文件值），
        并附带 cognitive 侧的门控回执（enabled/applied/basis）。
        """
        try:
            from ..core import switch_control as _sw
            snap = _sw.status()
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}), 500
        # [P0-C2 2026-11-16] RSI 总开关三分裂可见化：此前 /api/switches 完全不
        # 暴露 rsi_master_switch 状态，三套开关（rsi_master_switch.json /
        # rsi_switch.json / desktop_gui.rsi_switch.json）是否分裂对上游不可见。
        # 此处仅只读回传权威源 describe()，不新增任何写入口、不改 _mirror 的
        # 镜像行为（先暴露、再归一），也不参与任何阻断判定。
        try:
            from ..evolution import rsi_master_switch as _rsi
            rsi_on = {"is_on": bool(_rsi.is_on()), "describe": _rsi.describe()}
        except Exception as exc:  # noqa: BLE001
            rsi_on = {"is_on": None, "error": f"{type(exc).__name__}: {exc}"}
        # [OBS 2026-11-17] 只读暴露「登记意图已写盘、基线尚未吸收」的待吸收计数，
        # 供运维判断跨进程降级吸收后守卫是否已追平；不改任何开关语义。
        try:
            baseline_pending = _baseline_pending_brief()
        except Exception as exc:  # noqa: BLE001
            baseline_pending = {"count": None,
                                "error": f"{type(exc).__name__}: {exc}"}
        return jsonify({
            "ok": True, **snap,
            "rsi_on": rsi_on,
            "baseline_pending": baseline_pending,
            "cognitive": {
                "live_decision": getattr(core, "live_decision", None),
                "theory2_prompt": getattr(core, "theory2_prompt", None),
            },
        })

    @app.post("/api/switches/hot_apply")
    def api_switches_hot_apply() -> Any:
        """P1 修复（2026-09-25）：运行期热切换（仅本机 + 显式确认 + 审计）。

        body: {"confirm": true, "switches": {"SC_THEORY2_PROMPT_ENABLED": true, ...}}
              或 {"confirm": true, "all_on": true}（允许清单内开关一并置 True）
        允许清单仅剩两个 *_ENABLED 开关（SC_THEORY2_PROMPT_ENABLED /
        INFO_EQ_CAPABILITY_ENABLED）；SC_LIVE_DECISION_ENABLED 与
        SC_LIVE_DECISION_DEGRADE 已于 2026-11-06 下线，行为档位改由 S_c 熵值
        直装，不再提供任何人工档位入口，传入即判为 unknown 键被拒。
        写入即生效（下一步 getattr 读到新值），置回 False 立即回到默认关闭态；
        每次改写落 memory/evolution/switch_apply.jsonl。
        """
        _local = _local_only()
        if _local is not None:
            return _local
        data = request.get_json(silent=True) or {}
        switches = data.get("switches")
        if not isinstance(switches, dict) and bool(data.get("all_on")):
            try:
                from ..core import switch_control as _sw
                switches = {str(k): True for k in _sw.SWITCH_KEYS}
            except Exception as exc:  # noqa: BLE001
                return jsonify({"ok": False,
                                "error": f"{type(exc).__name__}: {exc}"}), 500
        try:
            from ..core import switch_control as _sw
            out = _sw.apply(switches or {},
                            confirm=bool(data.get("confirm")),
                            actor=str(data.get("actor") or "api"))
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}), 500
        if not out.get("ok"):
            return jsonify(out), 400
        out["cognitive"] = {
            "live_decision": getattr(core, "live_decision", None),
            "theory2_prompt": getattr(core, "theory2_prompt", None),
        }
        return jsonify(out)

    @app.post("/api/reset")
    def api_reset() -> Any:
        _local = _local_only()
        if _local is not None:
            return _local
        core.reset_conversation()
        return jsonify({"ok": True})

    @app.get("/api/entropy")
    def api_entropy() -> Any:
        body = {
            "sc": core.entropy.value,
            "state": core.entropy.state,
            "history": core.entropy.get_history(50),
            "healer": core.healer.get_status(),
            "model": llm.get_model_info(),
            "adaptive": core.healer.adaptive_settings(
                core.entropy.value, base=core._settings
            ),
        }
        try:
            from backend.core.sc_token_entropy import live_freshness
            body["freshness"] = live_freshness()
        except Exception as exc:  # noqa: BLE001
            body["freshness"] = {"available": False,
                                 "reason": "error:" + type(exc).__name__}
        return jsonify(body)

    # ------------------------------------------------------------------
    # 自我状态感知（2026-11-16）：三熵的「自觉」出口
    # ------------------------------------------------------------------
    @app.get("/api/self_state")
    def api_self_state() -> Any:
        """读取系统对自身三熵状态的感知 + 跨场景泛化建议。"""
        try:
            from backend.core.self_state import self_report

            return jsonify(self_report())
        except Exception as exc:  # noqa: BLE001
            logger.warning("self_state 读取失败: %s", exc)
            return jsonify({"ok": False, "error": str(exc)}), 500

    # ------------------------------------------------------------------
    # V8 第 6 项（2026-10-12）思维模式与思考链
    # ------------------------------------------------------------------
    @app.get("/api/think_mode")
    def api_think_mode_get() -> Any:
        """读取当前思维模式与关联意识熵状态（S_c / E_b，口径与桌面端一致）。"""
        try:
            return jsonify(core.get_think_mode())
        except Exception as exc:  # noqa: BLE001
            logger.warning("think_mode 读取失败: %s", exc)
            return jsonify({"ok": False, "error": str(exc)}), 500

    @app.post("/api/think_mode")
    def api_think_mode_set() -> Any:
        """切换思维模式。

        body: {mode: deep|fast|intuition|reflection}；非法输入回退当前模式。
        只记录模式状态，不改变既有生成主流程；响应附带当前 S_c / E_b 快照。
        """
        data = request.get_json(silent=True) or {}
        mode = str(data.get("mode") or "").strip()
        try:
            return jsonify({"ok": True, **core.set_think_mode(mode)})
        except Exception as exc:  # noqa: BLE001
            logger.warning("think_mode 切换失败: %s", exc)
            return jsonify({"ok": False, "error": str(exc)}), 500

    @app.get("/api/thought_chain")
    def api_thought_chain() -> Any:
        """拉取思考链：返回最近缓存的 thinking（含步骤数组 / 模式 / 熵快照）。

        query: ?session_id=xxx 时返回该会话最新一条；缺省返回全局最新一条。
        """
        session_id = str(request.args.get("session_id") or "").strip()
        try:
            return jsonify(core.get_thought_chain(session_id))
        except Exception as exc:  # noqa: BLE001
            logger.warning("thought_chain 读取失败: %s", exc)
            return jsonify({"ok": False, "error": str(exc)}), 500

    @app.get("/api/healing")
    def api_healing() -> Any:
        return jsonify(core.healer.get_status())

    @app.get("/api/remote_usage")
    def api_remote_usage() -> Any:
        """返回远程使用/拦截审计记录（仅本机可查，最近 200 条）。"""
        _local = _local_only()
        if _local is not None:
            return _local
        try:
            path = remote_guard.usage_path()
            records: list[dict[str, Any]] = []
            if path.exists():
                with path.open("r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            records.append(json.loads(line))
                        except ValueError:
                            continue
            return jsonify({"ok": True, "count": len(records),
                            "records": records[-200:]})
        except Exception as exc:  # noqa: BLE001
            logger.warning("remote_usage 读取失败: %s", exc)
            return jsonify({"ok": False, "error": str(exc)}), 500

    # ------------------------------------------------------------------
    # V8 分级放开 · 一次性访问令牌（仅本机可创建/撤销/查看）
    # ------------------------------------------------------------------
    @app.post("/api/access_token")
    def api_access_token_create() -> Any:
        """创建远程访问令牌。仅本机可用；返回明文一次。

        body: {label?: str, ttl?: int(秒)}；ttl 缺省为 30 分钟，最小 5 秒。
        """
        _local = _local_only()
        if _local is not None:
            return _local
        data = request.get_json(silent=True) or {}
        label = str(data.get("label") or "gui")
        ttl_raw = data.get("ttl")
        ttl: int | None = None
        if ttl_raw is not None:
            try:
                ttl = max(1, int(ttl_raw))
            except (TypeError, ValueError):
                ttl = None
        rec = tokens.create(label=label, ttl_seconds=ttl)
        return jsonify(rec), 201

    @app.get("/api/access_tokens")
    def api_access_tokens_list() -> Any:
        """列出当前有效令牌（脱敏）。仅本机。"""
        _local = _local_only()
        if _local is not None:
            return _local
        return jsonify({
            "ok": True,
            "active_count": tokens.active_count(),
            "default_ttl_seconds": 30 * 60,
            "tokens": tokens.list_tokens(),
        })

    @app.post("/api/access_token/revoke")
    def api_access_token_revoke() -> Any:
        """撤销令牌：body {token} / {id}；或 {revoke_all: true} 全部撤销。"""
        _local = _local_only()
        if _local is not None:
            return _local
        data = request.get_json(silent=True) or {}
        if data.get("revoke_all"):
            n = tokens.revoke_all()
            return jsonify({"ok": True, "revoked": n, "revoke_all": True})
        key = str(data.get("token") or data.get("id") or "").strip()
        if not key:
            return jsonify({"ok": False, "error": "缺少 token/id 参数"}), 400
        ok = tokens.revoke(key)
        if not ok:
            return jsonify({"ok": False, "error": "令牌不存在或已失效"}), 404
        return jsonify({"ok": True, "revoked": True})

    # ------------------------------------------------------------------
    # V8 分级放开 · 防御状态/自评估报告查看（只读低危，远程需令牌）
    # ------------------------------------------------------------------
    @app.get("/api/defense_status")
    def api_defense_status() -> Any:
        """防御状态 + 最近自评估报告摘要。远程访问需有效令牌。"""
        return jsonify(_defense_view())

    # ------------------------------------------------------------------
    # P3-1 可视化仪表盘：任务树 / 工具调用轨迹 / 演化状态 / 资源占用 / 事件流
    # 纯只读路由，与既有路由无冲突；远程访问沿用令牌门（安全机制未绕过）。
    # ------------------------------------------------------------------
    @app.get("/api/dashboard/overview")
    def api_dashboard_overview() -> Any:
        """前端仪表盘一键聚合（桌面端 + 移动端共用）。

        返回：model / sc / entropy_state / history_len / task(任务树+状态汇总) /
        checkpoints / evolution / resources / tool_logs。
        """
        st = core.get_status()
        return jsonify({
            "ts": time.time(),
            "model": st.get("model", {}),
            "sc": st.get("sc", 0.0),
            "entropy_state": st.get("entropy_state", "UNKNOWN"),
            "history_len": st.get("history_len", 0),
            "task": _task_tree_payload(core),
            "checkpoints": _checkpoints_payload(core, limit=20),
            "evolution": _evolution_payload(),
            "resources": _resources_payload(core),
            "tool_logs": _json_safe(st.get("tool_logs", [])),
            "version": "v8-dashboard-1",
        }), 200

    @app.get("/api/dashboard/task-tree")
    def api_dashboard_task_tree() -> Any:
        """任务树详情；不传 task_id 返回最新任务树，可传 task_id 查指定树。"""
        tid = request.args.get("task_id") or None
        return jsonify(_task_tree_payload(core, task_id=tid)), 200

    @app.get("/api/dashboard/checkpoints")
    def api_dashboard_checkpoints() -> Any:
        """任务 checkpoint 历史列表。"""
        limit = int(request.args.get("limit", "20") or 20)
        return jsonify({"ts": time.time(),
                        "checkpoints": _checkpoints_payload(core, limit=limit)}), 200

    @app.get("/api/dashboard/evolution")
    def api_dashboard_evolution() -> Any:
        """演化状态：signals(S_c/stage/regime/cycles) + 迭代记录 + 部署 + 教训库。"""
        return jsonify(_evolution_payload()), 200

    @app.get("/api/dashboard/resources")
    def api_dashboard_resources() -> Any:
        """资源占用 + 执行侧熵 + 记忆规模。"""
        return jsonify(_resources_payload(core)), 200

    @app.get("/api/dashboard/events")
    def api_dashboard_events() -> Any:
        """事件流 JSON 轮询视图（前端每 2~3s 轮询）。

        ?since=<unix_ts> 只返回该时间之后的新事件；since=0 返回最新历史。
        单条事件：{ts, iso, session_id, node, kind, metrics, summary}。
        """
        since = float(request.args.get("since", "0") or 0)
        limit = int(request.args.get("limit", "100") or 100)
        return jsonify(_events_payload(core, since=since,
                                       limit=min(limit, 500))), 200

    @app.get("/api/dashboard/events/stream")
    def api_dashboard_events_stream() -> Any:
        """SSE 事件流（长连接）：新事件即时推送 + 每 15s 心跳。

        事件格式：event: dashboard / data: <单条事件 JSON>。
        客户端断开（GeneratorExit）即自动停止推送，不占后台线程。
        """
        last = float(request.args.get("since", "0") or 0)

        def _gen() -> Any:
            nonlocal last
            from backend.core.entropy_bus import get_entropy_bus
            bus = get_entropy_bus()
            ticks = 0
            while True:
                try:
                    rec = bus.recent(limit=200)
                    for e in reversed(rec):  # fairly recent -> new
                        try:
                            ts = float(e.get("ts", 0))
                        except (TypeError, ValueError):  # noqa: BLE001
                            ts = 0.0
                        if ts > last:
                            last = ts
                            yield ("event: dashboard\ndata: "
                                   + json.dumps(e, ensure_ascii=False) + "\n\n")
                    ticks += 1
                    if ticks % 15 == 0:
                        yield "event: ping\ndata: {}\n\n"
                    time.sleep(1.0)
                except GeneratorExit:
                    return
                except Exception:  # noqa: BLE001 —— 单次推送异常不终止流
                    try:
                        yield "event: error\ndata: {}\n\n"
                    except Exception:  # noqa: BLE001
                        return
                    time.sleep(2.0)

        return Response(_gen(), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache",
                                 "X-Accel-Buffering": "no"})

    # 远程隔离层接线：包装 registry preflight（保留免疫层原批准闸）。
    # 之后 /api/chat 的非本机来源请求会自动按远程允许清单受限执行。
    remote_guard.install(core.tools)

    # 对抗免疫层 P0：防御感知编排（幂等单例；GUI 已启动时此处无副作用）。
    try:
        from backend.defense.orchestrator import DefenseOrchestrator
        DefenseOrchestrator.get_instance(core=core).start()
    except Exception as _df_exc:  # noqa: BLE001
        logger.warning("defense orchestrator start error: %s", _df_exc)

    # P2-4 启动对账（2026-09-20）：磁盘技能库 → 图谱 skill 实体 全量补齐（幂等）。
    # 双开关：MEMORY_P2_4_ENABLED 与 MEMORY_P2_4_BOOTSTRAP_ENABLED 任一为 False
    # 则完全不执行，行为与改造前一致（等价一键回滚）。失败仅记日志，不影响启动。
    if bool(getattr(config, "MEMORY_P2_4_ENABLED", False)) and\
            bool(getattr(config, "MEMORY_P2_4_BOOTSTRAP_ENABLED", False)):
        try:
            from backend.memory.skill_graph_sync import sync_all as _p2_4_sync_all
            _p2_4_stats = _p2_4_sync_all(getattr(core, "kg", None))
            logger.info("P2-4 技能入图谱启动对账完成: %s", _p2_4_stats)
        except Exception as _p2_4_exc:  # noqa: BLE001
            logger.warning("P2-4 技能入图谱启动对账跳过: %s", _p2_4_exc)

    # 外区经验回流启动对账（2026-11-13）：技能门面表 + 经验模式表 + 落盘钩子（幂等）。
    # 开关：config.EXPERIENCE_BACKFLOW_ENABLED / data/experience_backflow.json {"enabled": false}。
    # 失败仅记日志，不影响启动。
    try:
        from backend.memory import experience_backflow as _backflow
        _bf_stats = _backflow.boot()
        logger.info("经验回流启动对账完成: %s", _bf_stats)
    except Exception as _bf_exc:  # noqa: BLE001
        logger.warning("经验回流启动对账跳过: %s", _bf_exc)

    # P5.1 评测加固启动对账（2026-09-20）：加固题集存在性 + 题量 + derived_from 现状。
    # 纯只读检查（不写库、不改文件）；开关关闭或题集缺失时仅记日志，不影响启动。
    if bool(getattr(config, "MEMORY_EVAL_HARDENED_SET_ENABLED", False)):
        try:
            from backend.memory.memory_eval import EVAL_DIR as _p5_1_eval_dir

            def _p5_1_count(_p):
                try:
                    with open(_p, "r", encoding="utf-8") as _f:
                        return sum(1 for _ln in _f if _ln.strip())
                except Exception:  # noqa: BLE001
                    return -1

            _p5_1_lm = os.path.join(_p5_1_eval_dir, os.path.basename(str(getattr(
                config, "MEMORY_EVAL_LONGMEM_SET_HARDENED", "longmemeval_45.jsonl"))))
            _p5_1_ct = os.path.join(_p5_1_eval_dir, os.path.basename(str(getattr(
                config, "MEMORY_EVAL_CONTINUITY_SET_HARDENED", "continuity_40.jsonl"))))
            _p5_1_derived = -1
            try:
                _kgc = getattr(core, "kg", None)
                _conn_c = getattr(_kgc, "_conn", None) or getattr(_kgc, "conn", None)
                if _conn_c is not None:
                    _p5_1_derived = int(_conn_c.execute(
                        "SELECT COUNT(*) FROM relations WHERE relation_type='derived_from'"
                    ).fetchone()[0])
            except Exception:  # noqa: BLE001
                _p5_1_derived = -1
            logger.info("P5.1 评测加固对账: longmemeval=%d 题 / continuity=%d 题 / "
                        "derived_from 边=%s",
                        _p5_1_count(_p5_1_lm), _p5_1_count(_p5_1_ct), _p5_1_derived)
        except Exception as _p5_1_exc:  # noqa: BLE001
            logger.warning("P5.1 评测加固对账跳过: %s", _p5_1_exc)

    # ------------------------------------------------------------------
    # [AGI-REVIEW-P2-04 2026-09-27] 看门狗常驻接线（启动即接线）
    #   背景：P1-03 已把 HEALTH_WATCHDOG_ACTION 切成 "restart"，但全工程没有调用点，
    #         restart 自愈不随实例启动生效（无 WATCHDOG_DAEMON_START）。
    #   做法：API 启动时在后台线程里幂等地 ensure 守护进程 + 监督循环；无论实例由
    #         run_gui.bat 还是 pythonw desktop_gui.py 拉起，只要 API 起来就会接线。
    #   安全：开关 HEALTH_WATCHDOG_AUTOSTART_DAEMON 可一键关停；异常一律吞掉并降级
    #         为告警，绝不影响 API/GUI 启动；本文件非 A 类受保护文件。
    # ------------------------------------------------------------------
    try:
        import threading as _p204_threading

        def _p204_autostart_watchdog() -> None:
            try:
                from backend.evolution import watchdog_supervisor as _p204_ws
                _res = _p204_ws.ensure_all("api_startup")
                logger.info("P2-04 看门狗常驻接线: %s",
                            json.dumps(_res, ensure_ascii=False))
            except Exception as _p204_exc:  # noqa: BLE001
                logger.warning("P2-04 看门狗常驻接线跳过: %s", _p204_exc)

        _p204_threading.Thread(target=_p204_autostart_watchdog,
                               name="p204-watchdog-autostart",
                               daemon=True).start()
    except Exception as _p204_outer:  # noqa: BLE001
        logger.warning("P2-04 看门狗接线线程启动失败: %s", _p204_outer)

    # [BATCH2 2026-11-15] 只读健康端点：rsi/status、rsi/metrics、v8_sandbox/status、l4/status
    try:
        from backend.api.v8_health_endpoints import register_health_routes
        register_health_routes(app, core)
    except Exception as _exc:  # noqa: BLE001
        logging.getLogger(__name__).warning("health routes register failed: %s", _exc)

    return app


# ---------------------------------------------------------------------------
# P3-1 前端仪表盘数据装配（只读辅助，异常一律兜底降级、不阻断主链路）
# ---------------------------------------------------------------------------
def _read_json_file(path: Path | str, default: Any = None) -> Any:
    """只读 JSON 文件；不存在或解析失败返回 default。"""
    try:
        p = Path(path)
        if not p.is_file():
            return default
        with p.open("r", encoding="utf-8") as _f:
            return json.load(_f)
    except Exception:  # noqa: BLE001
        return default


def _read_jsonl_tail(path: Path | str, limit: int = 200) -> list[dict[str, Any]]:
    """读取 jsonl 文件尾部 N 行（历史事件 / 迭代轨迹）。"""
    out: list[dict[str, Any]] = []
    try:
        p = Path(path)
        if not p.is_file():
            return out
        with p.open("r", encoding="utf-8") as _f:
            buf: deque = deque(_f, maxlen=max(1, int(limit)))
        for line in buf:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(item, dict):
                out.append(item)
    except Exception:  # noqa: BLE001
        pass
    return out


def _obs_ts_epoch(value: Any) -> Any:
    """[OBS 2026-11-17] 宽松解析纪元秒（int/float/ISO 字符串）。"""
    try:
        if isinstance(value, (int, float)):
            return float(value)
        text = str(value or "").strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        from datetime import datetime as _dtm
        return _dtm.fromisoformat(text).timestamp()
    except Exception:  # noqa: BLE001
        return None


def _baseline_pending_brief(limit: int = 400) -> Any:
    """[OBS 2026-11-17] 只读：统计「已登记 self_write_intent 但基线尚未吸收」条目。

    背景：跨进程场景下 wgh_deploy 的吸收会降级为 via=intent_ledger（真值写盘
    但不进基线），基线要到守卫下一 tick 才追平；该待吸收态此前对上游完全不可见。
    此处仅在有效窗口（now <= ts + ttl）内，比对台账 rels 的磁盘文件与
    immune/integrity_baseline 同名文件是否字节一致，输出待吸收清单。
    严格只读：不触发吸收、不写任何文件、不参与阻断判定与开关计算。
    """
    out: Any = {"count": 0, "rels": [], "scanned_intents": 0,
                "baseline_present": False, "note": ""}
    try:
        import hashlib as _hs

        root = config.PROJECT_ROOT
        base_dir = root / "immune" / "integrity_baseline"
        out["baseline_present"] = bool(base_dir.exists())
        intents = root / "memory" / "evolution" / "lineage_guard_intents.jsonl"
        if not intents.exists():
            out["note"] = "intent 台账不存在"
            return out
        lines = intents.read_text(encoding="utf-8", errors="replace").splitlines()
        now = time.time()
        pending: dict[str, str] = {}
        scanned = 0
        for raw in lines[-limit:]:
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(rec, dict) or rec.get("kind") != "self_write_intent":
                continue
            ts = _obs_ts_epoch(rec.get("ts"))
            try:
                ttl = float(rec.get("ttl"))
            except Exception:  # noqa: BLE001
                ttl = 0.0
            if not ts or ttl <= 0 or now > ts + ttl:
                continue
            scanned += 1
            for rel in rec.get("rels") or []:
                rel_s = str(rel).replace("\\", "/").strip("/")
                if not rel_s or rel_s in pending:
                    continue
                src = root / rel_s
                bak = base_dir / rel_s
                if not src.is_file():
                    continue
                if bak.is_file() and _hs.sha256(src.read_bytes()).hexdigest() == \
                        _hs.sha256(bak.read_bytes()).hexdigest():
                    continue
                pending[rel_s] = "baseline_missing" if not bak.is_file() else "sha_mismatch"
        out["scanned_intents"] = scanned
        out["count"] = len(pending)
        out["rels"] = [{"rel": k, "why": v} for k, v in sorted(pending.items())]
        if scanned == 0:
            out["note"] = "窗口内无有效 self_write_intent"
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


def _evolution_files() -> dict[str, Path]:
    """演化状态相关文件路径（路径可不存在，由读取方判空）。"""
    evo = config.PROJECT_ROOT / "backend" / "evolution"
    mem = config.PROJECT_ROOT / "memory" / "evolution"
    return {
        "state": mem / "evolution_state.json",
        "iter_log": evo / "self_iteration_log.json",
        "deploy_log": evo / "deploy_log.json",
        "lessons": mem / "lessons.json",
        "config_overrides": mem / "config_overrides.json",
        "failure_rules": mem / "failure_rules.json",
        "trace": mem / "entropy_iter_trace.jsonl",
        "events": mem / "entropy_events.jsonl",
    }


def _checkpoint_db_path(core: CognitiveCore) -> str:
    """任务树 Checkpoint 数据库路径（core 实例优先，兜底默认项目位置）。"""
    try:
        ckpt = getattr(core, "_task_ckpt", None)
        if ckpt is not None and getattr(ckpt, "db_path", ""):
            return str(ckpt.db_path)
    except Exception:  # noqa: BLE001
        pass
    return str(config.PROJECT_ROOT / "temp" / "task_planner_checkpoints.db")


def _task_tree_payload(core: CognitiveCore,
                       task_id: str | None = None) -> dict[str, Any]:
    """读取最近一次任务树快照（Checkpoint 持久化，只读）。

    返回结构：{task_id, tree(完整快照对象), status, meta, status_summary,
    updated_at, available}。无任务时 available=False。
    """
    payload: dict[str, Any] = {
        "task_id": task_id, "tree": None, "status": None, "meta": {},
        "status_summary": {}, "updated_at": None, "available": False,
    }
    db = _checkpoint_db_path(core)
    if not os.path.isfile(db):
        payload["detail"] = "no_checkpoint"
        return payload
    try:
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        try:
            if task_id:
                rows = conn.execute(
                    "SELECT task_id FROM task_checkpoints WHERE task_id=? LIMIT 1",
                    (task_id,)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT task_id FROM task_checkpoints "
                    "ORDER BY updated_at DESC LIMIT 1").fetchall()
            if not rows:
                payload["detail"] = "no_task_yet"
                return payload
            tid = rows[0]["task_id"]
            row = conn.execute(
                "SELECT tree_json, status, meta_json, updated_at "
                "FROM task_checkpoints WHERE task_id=?", (tid,)).fetchone()
        finally:
            conn.close()
        if not row:
            payload["detail"] = "no_task_yet"
            return payload
        data = json.loads(row["tree_json"])
        payload.update({
            "task_id": tid,
            "tree": data.get("tree"),
            "status": row["status"],
            "meta": json.loads(row["meta_json"] or "{}"),
            "status_summary": data.get("status_summary") or {},
            "updated_at": row["updated_at"],
            "available": True,
        })
    except Exception as exc:  # noqa: BLE001 —— 读取失败不阻断主链路
        payload["detail"] = f"read_error:{exc.__class__.__name__}"
    return payload


def _checkpoints_payload(core: CognitiveCore, limit: int = 20) -> list[dict[str, Any]]:
    """任务 checkpoint 列表（task_id / status / updated_at）。"""
    try:
        ckpt = getattr(core, "_task_ckpt", None)
        if ckpt is not None:
            return [dict(r) for r in ckpt.list(limit=int(limit))]
        db = _checkpoint_db_path(core)
        if not os.path.isfile(db):
            return []
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(
                "SELECT task_id, status, updated_at FROM task_checkpoints "
                "ORDER BY updated_at DESC LIMIT ?", (int(limit),)).fetchall()]
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return []


def _closure_success_rate(deploy_log: Any) -> tuple[Optional[float], str]:
    """P1-7：真实成功率（优先部署后回归探针的实测结果，杜绝"假 PASS"）。

    背景：deploy_log 28 条全 PASS 与 capability_matrix.self_evolution
    success_rate=0.0 互相矛盾。修复后优先级：
      1) deploy_log 中带 regression 字段的条目 → 按 regression.ok 比例统计（实测真源）
      2) deploy_log 中带 verdict 的条目 → 按 verdict=="PASS" 比例统计（部署台账口径，
         与"deploy_log 全 PASS"同源，历史条目无 regression 时以此为准）
      3) 兜底 capability_matrix.self_evolution.success_rate（另一维度，来源标注）
    返回 (rate|None, source)。各口径原始值另见 _success_rate_components()。
    """
    entries = deploy_log if isinstance(deploy_log, list) else []
    reg = [e for e in entries
           if isinstance(e, dict) and isinstance(e.get("regression"), dict)]
    if reg:
        ok = sum(1 for e in reg if bool((e.get("regression") or {}).get("ok")))
        return round(ok / len(reg), 4), f"deploy_regression({ok}/{len(reg)})"
    verdicts = [e for e in entries if isinstance(e, dict) and e.get("verdict")]
    if verdicts:
        ok = sum(1 for e in verdicts if str(e.get("verdict")).upper() == "PASS")
        return round(ok / len(verdicts), 4), f"deploy_verdict({ok}/{len(verdicts)})"
    try:
        p = config.PROJECT_ROOT / "memory" / "evolution" / "capability_matrix.json"
        data = _read_json_file(str(p), {}) or {}
        cs = ((data.get("matrix") or {}).get("self_evolution") or {})
        if cs and cs.get("experience_count"):
            return round(float(cs.get("success_rate", 0.0)), 4), (
                "capability_matrix.self_evolution"
                f"(n={cs.get('experience_count')})")
    except Exception:  # noqa: BLE001
        pass
    return None, "unavailable"


def _success_rate_components(deploy_log: Any) -> dict[str, Any]:
    """P1-7：并列暴露各口径的真实值与样本数，使度量不再"来源不明的自相矛盾"。"""
    entries = deploy_log if isinstance(deploy_log, list) else []
    comp: dict[str, Any] = {}
    reg = [e for e in entries
           if isinstance(e, dict) and isinstance(e.get("regression"), dict)]
    if reg:
        ok = sum(1 for e in reg if bool((e.get("regression") or {}).get("ok")))
        comp["deploy_regression"] = {"ok": ok, "n": len(reg),
                                     "role": "primary_real_measured"}
    vd = [e for e in entries if isinstance(e, dict) and e.get("verdict")]
    if vd:
        ok = sum(1 for e in vd if str(e.get("verdict")).upper() == "PASS")
        comp["deploy_verdict"] = {"ok": ok, "n": len(vd), "role": "ledger_fallback"}
    try:
        p = config.PROJECT_ROOT / "memory" / "evolution" / "capability_matrix.json"
        data = _read_json_file(str(p), {}) or {}
        cs = ((data.get("matrix") or {}).get("self_evolution") or {})
        if cs:
            comp["capability_matrix_self_evolution"] = {
                "rate": cs.get("success_rate"),
                "n": cs.get("experience_count"),
                "role": "other_dimension",
                "note": "self_evolution 域历史经验统计，口径不同于部署台账"}
    except Exception:  # noqa: BLE001
        pass
    return comp


def _evolution_payload() -> dict[str, Any]:
    """演化状态聚合。

    优先用 SelfIterationEngine.status()（只读）获取完整 signals；
    引擎不可用时降级直读 JSON 文件（evolution_state / self_iteration_log /
    deploy_log / lessons / config_overrides / failure_rules）。
    """
    out: dict[str, Any] = {
        "available": False, "signals": None, "iterations": 0,
        "last_iteration_ts": None, "deploys": 0, "exploratory_pass": 0,
        "enabled": False, "iter_log": [], "deploy_log": [], "trace": [],
        "lessons": {"open": 0, "total": 0, "by_mode": {}},
        "state": None, "config_overrides": {}, "failure_rules": {"rules": []},
    }
    try:
        from backend.evolution.self_iteration import SelfIterationEngine
        eng = SelfIterationEngine(verbose=False)
        st = eng.status()
        out["available"] = True
        out["enabled"] = bool(st.get("enabled"))
        out["iterations"] = int(st.get("iterations", 0))
        out["last_iteration_ts"] = st.get("last_iteration_ts")
        out["deploys"] = int(st.get("deploys", 0))
        out["exploratory_pass"] = int(st.get("exploratory_pass", 0))
        out["signals"] = st.get("signals")
    except Exception:  # noqa: BLE001 —— 引擎不可用则降级读文件
        pass
    files = _evolution_files()
    iter_log = _read_json_file(files["iter_log"], {}) or {}
    deploy_log = _read_json_file(files["deploy_log"], {}) or {}
    lessons = _read_json_file(files["lessons"], {}) or {}
    state = _read_json_file(files["state"], None)
    if out["signals"] is None:
        sc_hist = (state or {}).get("sc_history") or []
        # P1-7：成功率取真实回归口径（不再硬编码 None），并标注来源
        _sr, _sr_src = _closure_success_rate(deploy_log)
        out["signals"] = {
            "stage": (state or {}).get("stage", "unknown"),
            "regime": (state or {}).get("regime", "operational"),
            "latest_sc": float(sc_hist[-1]) if sc_hist else 0.0,
            "sc_trend": 0.0,
            "low_sc_streak": 0,
            "total_cycles": int((state or {}).get("total_cycles", 0)),
            "tasks_generated": int((state or {}).get("tasks_generated", 0)),
            "tasks_completed": int((state or {}).get("tasks_completed", 0)),
            "success_rate": _sr,
            "success_rate_source": _sr_src,
            "last_iteration_ts": iter_log.get("last_ts"),
            "cycles_since_last_iter": 0,
            "failure": {"open": 0, "total": 0, "by_mode": {}},
            "collected_at": time.time(),
        }
    elif isinstance(out["signals"], dict) and\
            out["signals"].get("success_rate") is None and\
            bool(getattr(config, "EVOLUTION_CLOSURE_ENABLED", True)):
        # P1-7（2026-09-19 真机复验补口）：引擎可用时其 signals.success_rate 仍
        # 恒为空（引擎侧不读部署回归结果），导致"deploy_log 全 PASS + 成功率空"
        # 的自相矛盾。此处按与降级分支同一真实口径补值并标注来源；关闭开关时
        # 不触碰引擎返回值，完全回旧行为。
        _sr, _sr_src = _closure_success_rate(deploy_log)
        out["signals"]["success_rate"] = _sr
        out["signals"]["success_rate_source"] = _sr_src
    # P1-7：各口径真实值并列暴露 + 计数口径说明（消除"来源不明的自相矛盾"）
    if bool(getattr(config, "EVOLUTION_CLOSURE_ENABLED", True)) and\
            isinstance(out.get("signals"), dict):
        out["signals"]["success_rate_components"] = _success_rate_components(deploy_log)
        if not out["signals"].get("tasks_generated") and\
                out["signals"].get("tasks_completed"):
            out["signals"]["metrics_note"] = (
                "tasks_generated 历史值为 0（演化记账自 2026-09-19 闭环批次起由"
                "部署回归回写）；success_rate 以 deploy_log 台账口径为准，详见 "
                "success_rate_components")
    out["iter_log"] = list((iter_log.get("iterations") or [])[-10:])
    _dl = deploy_log if isinstance(deploy_log, list) else\
        (deploy_log.get("deploys") or [])
    out["deploy_log"] = list(_dl[-10:])
    out["state"] = state
    out["config_overrides"] = _read_json_file(files["config_overrides"], {}) or {}
    out["failure_rules"] = _read_json_file(files["failure_rules"], {}) or {}
    out["trace"] = _read_jsonl_tail(files["trace"], limit=50)
    ll = lessons.get("lessons") or []
    open_l = [x for x in ll if x.get("status") == "open"]
    by_mode: dict[str, int] = {}
    for x in open_l:
        m = str(x.get("failure_mode") or "unknown")
        by_mode[m] = by_mode.get(m, 0) + 1
    out["lessons"] = {"open": len(open_l), "total": len(ll), "by_mode": by_mode}
    return out


def _resources_payload(core: CognitiveCore) -> dict[str, Any]:
    """资源占用 + 执行侧熵 + 记忆规模概览（全部只读、异常兜底）。"""
    out: dict[str, Any] = {
        "runtime": None, "execution_entropy": None, "memory": None,
        "history_len": 0,
    }
    try:
        out["runtime"] = core.healer.collect_runtime_metrics()
    except Exception:  # noqa: BLE001
        out["runtime"] = {}
    try:
        from backend.core.entropy_bus import execution_entropy as _exec_entropy
        out["execution_entropy"] = _exec_entropy()
    except Exception:  # noqa: BLE001
        out["execution_entropy"] = {}
    try:
        out["memory"] = core.kg.stats()
    except Exception:  # noqa: BLE001
        out["memory"] = {}
    try:
        out["history_len"] = int(core.get_status().get("history_len", 0))
    except Exception:  # noqa: BLE001
        pass
    return out


def _events_payload(core: CognitiveCore, since: float = 0.0,
                    limit: int = 100) -> dict[str, Any]:
    """事件流 JSON 轮询视图：内存环 + jsonl 历史按 since 过滤。

    - since=0：返回最新 limit 条（含历史回放，工具调用轨迹/演化事件）；
    - since>0：返回 ts 严格大于 since 的新事件。
    单条事件结构：{ts, iso, session_id, node, kind, metrics, summary}。
    """
    events: list[dict[str, Any]] = []
    try:
        from backend.core.entropy_bus import get_entropy_bus
        recent = get_entropy_bus().recent(limit=int(limit))
        events.extend(reversed(recent))          # ring 最新在首，反转成正序
    except Exception:  # noqa: BLE001
        pass
    if since <= 0:
        tail = _read_jsonl_tail(_evolution_files()["events"], limit=int(limit))
        if tail:
            seen_keys = {_ev_key(e) for e in events}
            for e in tail:
                if e.get("ts") is not None and _ev_key(e) not in seen_keys:
                    events.append(e)
            events.sort(key=lambda e: float(e.get("ts", 0)))
            events = events[-int(limit):]
    else:
        events = [e for e in events if float(e.get("ts", 0)) > since]
    return {"ts": time.time(), "since": float(since), "events": events}


def _ev_key(e: dict[str, Any]) -> str:
    """事件去重键：按 (ts, node, kind) 粗对齐，避免内存环与 jsonl 重复。"""
    return f"{e.get('ts')}:{e.get('node')}:{e.get('kind')}"


def main() -> None:
    """命令行入口。"""
    app = create_app()
    scheme = "http"
    ssl_ctx = None
    cert = config.DATA_DIR / "certs" / "server.crt"
    keyf = config.DATA_DIR / "certs" / "server.key"
    allow_http = (config.DATA_DIR / "allow_http.flag").exists()
    if (not allow_http) and cert.exists() and keyf.exists():
        ssl_ctx = (str(cert), str(keyf))
        scheme = "https"
    logger.info("IRE-AGI V8.0 API 启动于 %s://%s:%d", scheme, config.HOST, config.PORT)
    app.run(host=config.HOST, port=config.PORT, debug=False, threaded=True,
            ssl_context=ssl_ctx)


if __name__ == "__main__":
    main()
