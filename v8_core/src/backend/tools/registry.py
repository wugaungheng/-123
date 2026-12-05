"""工具注册表：管理所有可被模型调用的基础工具。"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import re
import uuid
from typing import Any, Callable
__all__ = ["ToolError", "BaseTool", "set_recent_user_text", "get_recent_user_text", "get_tool_profile", "ToolRegistry", "build_default_registry"]

logger = logging.getLogger("ire_agi.tools")

# [零静态准入名单 2026-11-05] 最近一次构建的注册表全局引用：供
# security.remote_guard / security.tool_behavior 在缺少显式 registry 入参时
# 仍能按真实注册信息推导工具行为属性（不引入任何工具名名单）。
_LAST_BUILT_REGISTRY: Any = None


def _p1_emit(node: str, kind: str, metrics=None, summary=None) -> None:
    """P1 全链路熵埋点入口（失败静默：埋点异常绝不打断工具调用）。

    埋点只记工具名 / 参数键名 / 成败 / 时延等统计特征，不落参数值与结果原文。
    """
    try:
        from ..core.entropy_bus import emit_event
        emit_event(node, kind, metrics, summary)
    except Exception:  # noqa: BLE001
        pass


class ToolError(Exception):
    """工具执行过程中的可预期错误。"""


def _verdict_status(status: str, result: Any) -> str:
    """依据工具返回体修正执行状态（只下调为 error，不上调）。

    工具「未抛异常」不等于「执行成功」：例如 gui_automation(action="create_folder")
    这类未知 action 会正常 return {'success': False, ...}，若只看有无异常就会把
    静默失败记成 ok，导致日志误读、上层误判完成、频控护栏失效、审计失真。

    判定规则（命中任意一条即 error）：
      - result.success is False / result.ok is False
      - result.exit_code 为 int 且非 0（进程型工具）
      - 未声明 success/ok、但 result.error 为非空字符串
    """
    if status != "ok" or not isinstance(result, dict):
        return status
    if result.get("success") is False or result.get("ok") is False:
        return "error"
    ec = result.get("exit_code")
    if isinstance(ec, int) and ec != 0:
        return "error"
    if "success" not in result and "ok" not in result:
        err = result.get("error")
        if isinstance(err, str) and err.strip():
            return "error"
    return status


# ---------------------------------------------------------------------------
# P1-2 兜底：为「无内置超时」的通用工具统一加默认超时包装。
# 判定：外部 IO / 子进程 / 长耗时类、且工具自身未实现 timeout 的通用工具放入集合；
# 本地立即返回类（calculator / date_calculator / file_read / file_write /
# data_analysis 等）与自带超时的工具（web_*/network/code_exec/verify_artifact/
# env_probe/browser_cdp/gpu_dynamic/system_info/search_files/registry 自身 等）不包装。
# ---------------------------------------------------------------------------
_DEFAULT_TOOL_TIMEOUT = 120.0  # 默认超时（秒）
_DEFAULT_TIMEOUT_TOOLS = frozenset({
    "subagent",            # 子代理执行可能长时间阻塞
    "image_generation",    # 外部生成进程，可能慢
    "gif_generation",      # 外部生成进程，可能慢
    "image_edit",          # 外部处理进程
    "embedded_plugin",     # 外部模型推理
    "automation",          # AutoGen 编排
    "desktop_control",     # UI 自动化，可能等待
    "gui_automation",      # UI 自动化，可能等待
    "ocr",                 # OCR 识别，可能慢
    "knowledge_self_repair",  # 知识库自修复
    "sandbox_simulation",  # 沙箱场景模拟
    "document_read",     # PDF/文档解析可能长耗时（pdfplumber 前 20 页）
    "pdf_render",        # PDF 页面渲染多页可能长耗时（pypdfium2 / pdfplumber）
    # P3-2 多模态输入闭环：视觉/音频为长耗时外部推理（Ollama VLM / whisper 转写）
    "vision_understand",   # 图像理解（Ollama qwen2.5vl，外部推理，可能慢）
    "audio_transcribe",    # 音频转写（faster-whisper，本地推理，可能慢）
})
_tool_executor: concurrent.futures.ThreadPoolExecutor | None = None


def _run_tool_with_timeout(tool: "BaseTool", args: dict[str, Any],
                           timeout: float) -> Any:
    """在共享线程池中执行工具并施加超时。

    超时后调用方立即收到 TimeoutError（不再阻塞上层）；线程本身无法强停，
    将留在后台线程继续运行（不泄漏句柄，共享固定规模线程池）。
    """
    global _tool_executor
    if _tool_executor is None:
        _tool_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="tool-timeout")
    future = _tool_executor.submit(tool.run, **args)
    try:
        return future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        raise TimeoutError(
            f"工具执行超时（> {timeout:.0f}s）") from None


class BaseTool:
    """工具基类：提供名称、描述、参数 schema 与执行方法。"""

    name: str = ""
    description: str = ""
    parameters: dict[str, Any] = {}

    def run(self, **kwargs: Any) -> Any:
        """执行工具逻辑，返回可 JSON 序列化的结果。"""
        raise NotImplementedError

    def schema(self) -> dict[str, Any]:
        """返回给模型的工具定义。"""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }


# 中文/口语化工具名 → 真实工具名别名表（模型偶发输出中文工具名时的兜底，
# 避免「未知工具: 读取文件」直接切断工具闭环）
_TOOL_ALIAS: dict[str, str] = {
    "读取文件": "file_read", "读文件": "file_read", "读取": "file_read",
    "查看文件": "file_read",
    "写入文件": "file_write", "写文件": "file_write", "保存文件": "file_write",
    "执行代码": "code_exec", "运行代码": "code_exec", "执行脚本": "code_exec",
    "运行脚本": "code_exec", "运行python": "code_exec",
    "搜索文件": "search_files", "查找文件": "search_files", "文件搜索": "search_files",
    "网页搜索": "web_search", "联网搜索": "web_search", "网络搜索": "web_search",
    "搜索网页": "web_search", "网上搜索": "web_search",
    "抓取网页": "web_fetch", "获取网页": "web_fetch", "网页抓取": "web_fetch",
    "读取网页": "web_fetch",
    # 搜索子系统：多引擎聚合/新闻/深度检索 中文名兜底
    "聚合搜索": "search_multi", "多引擎搜索": "search_multi",
    "多引擎检索": "search_multi", "全网搜索": "search_multi",
    "综合搜索": "search_multi", "搜索一下": "search_multi",
    "深度搜索": "search_deep", "深度检索": "search_deep",
    "深度研究": "search_deep", "深度调研": "search_deep",
    "详细搜索": "search_deep", "研究搜索": "search_deep",
    "新闻搜索": "search_news", "搜索新闻": "search_news",
    "获取新闻": "search_news", "新闻检索": "search_news",
    "打开网址": "open_url", "打开网页": "open_url", "打开链接": "open_url",
    # [20261017] 打开本地图片/文件/文件夹（区别于 open_url 的网络网址语义）
    "打开图片": "open_local_file", "打开文件": "open_local_file",
    "打开本地文件": "open_local_file", "打开地址": "open_local_file",
    "查看图片": "open_local_file", "打开照片": "open_local_file",
    "打开这张图": "open_local_file", "打开图像": "open_local_file",
    "打开本地图片": "open_local_file", "打开文件夹": "open_local_file",
    # 搜索子系统增量（2026-09-14）：download 工具中文兜底
    "下载": "download", "下载文件": "download", "保存下载": "download",
    "下载论文": "download", "下载代码": "download", "下载仓库": "download",
    "计算": "calculator", "计算器": "calculator",
    "系统信息": "system_info", "验证产物": "verify_artifact",
    # P3-2 多模态：视觉/音频工具中文名兜底
    "看图": "vision_understand", "识别图片": "vision_understand",
    "图片识别": "vision_understand", "图像理解": "vision_understand",
    "看图片": "vision_understand", "照片识别": "vision_understand",
    "语音转文字": "audio_transcribe", "转写音频": "audio_transcribe",
    "音频转写": "audio_transcribe", "听写": "audio_transcribe",
    "语音识别": "audio_transcribe",
    # [TOOL_NAME_FUZZY 2026-10-19] 协议层容错增量：补齐常用口语化/中文描述工具名
    # （根因：LLM 输出中文描述代替英文工具名被拒）。别名只做"名称→名称"映射，
    # 不改变任何工具执行语义。
    "读取文件内容": "file_read", "读一下文件": "file_read", "读这个文件": "file_read",
    "读一下": "file_read", "看一下": "file_read", "看下内容": "file_read", "帮我看一下": "file_read",
    "阅读文件": "file_read", "看文件": "file_read", "读文件内容": "file_read",
    "读取文本": "file_read", "帮我读取": "file_read", "帮我读": "file_read",
    "保存内容": "file_write", "写入内容": "file_write", "创建文件": "file_write",
    "新建文件": "file_write", "保存文本": "file_write", "把内容写入": "file_write",
    "写入代码": "file_write", "保存代码": "file_write",
    "执行python": "code_exec", "运行python": "code_exec", "跑代码": "code_exec",
    "跑脚本": "code_exec", "执行程序": "code_exec", "运行程序": "code_exec",
    "执行命令": "code_exec", "运行命令": "code_exec", "执行命令行": "code_exec",
    "帮我执行": "code_exec",
    "编辑代码": "code_self_edit", "修改代码": "code_self_edit", "代码替换": "code_self_edit",
    "精确替换": "code_self_edit", "改代码": "code_self_edit", "替换文本": "code_self_edit",
    "编辑文件内容": "code_self_edit", "修改文件内容": "code_self_edit",
    "读取文档": "document_read", "读文档": "document_read", "读取pdf": "document_read",
    "读pdf": "document_read", "阅读文档": "document_read", "读取word": "document_read",
    "查看pdf": "pdf_render", "渲染pdf": "pdf_render", "pdf预览": "pdf_render",
    "渲染页面": "pdf_render",
    "查找文件": "search_files", "检索文件": "search_files", "搜文件": "search_files",
    "找文件": "search_files", "搜索本地文件": "search_files",
    "本地搜索": "search_files", "查找本地文件": "search_files",
    "万能工具": "wgh_do", "复合工具": "wgh_do", "智能任务": "wgh_do",
    "任务编排": "wgh_do", "综合任务": "wgh_do", "wgh任务": "wgh_do",
    "武光衡任务": "wgh_do", "执行任务": "wgh_do",
    "整理文件": "wgh_organize", "文件整理": "wgh_organize", "归类文件": "wgh_organize",
    "整理目录": "wgh_organize", "归档文件": "wgh_organize",
    "生成报告": "wgh_report", "写报告": "wgh_report", "工作报告": "wgh_report",
    "生成汇报": "wgh_report", "报告生成": "wgh_report",
    "代码检查": "wgh_code_doctor", "代码体检": "wgh_code_doctor", "审查代码": "wgh_code_doctor",
    "代码审查": "wgh_code_doctor", "修复代码": "wgh_code_doctor",
    "核验产物": "verify_artifact", "验证文件": "verify_artifact", "检查产物": "verify_artifact",
    "产物核验": "verify_artifact", "核验文件": "verify_artifact", "验证结果": "verify_artifact",
    "打开本地": "open_local_file", "打开目录": "open_local_file", "打开文件夹": "open_local_file",
    "计算一下": "calculator", "算一下": "calculator", "数学计算": "calculator",
    "算数": "calculator",
    # 反向英文语义别名：模型偶发输出"语义反向/近义英文名"（read_file / exec_code），
    # 归一化包含匹配无法覆盖时由别名表直接命中。
    "read_file": "file_read", "write_file": "file_write", "create_file": "file_write",
    "save_file": "file_write", "exec_code": "code_exec", "run_code": "code_exec",
    "execute_code": "code_exec", "edit_code": "code_self_edit", "self_edit": "code_self_edit",
    "modify_code": "code_self_edit", "find_files": "search_files", "search_file": "search_files",
    "read_document": "document_read", "render_pdf": "pdf_render", "view_pdf": "pdf_render",
    "open_file": "open_local_file", "open_folder": "open_local_file", "calc": "calculator",
    # 口语化"查找"变体 → search_files（模型高频输出带语气词/重复字的描述）
    "查找一下": "search_files", "查找一下文件": "search_files", "找一下": "search_files",
    "找一下文件": "search_files", "帮我找": "search_files", "帮我找文件": "search_files",
    "帮我搜索": "search_files", "搜索一下文件": "search_files",
    "找找文件": "search_files", "找出文件": "search_files",
}


# ---------------------------------------------------------------------------
# TOOL_NAME_FUZZY（2026-10-19）：CALL_TOOL 工具名四层容错解析
#   根因（LLM batiai/gemma4-31b:iq4 工具协议输出不稳定）：模型把工具名输出为
#   中文描述/近义口语名（如 [CALL_TOOL:读取一下文件]）、带语气词，导致主链
#   "未知工具/格式错误"直接拒绝、同类失败重复 4-5 次无重试升级。
#   解析层级：①精确名 → ②别名表 → ③描述关键词（双向子串，取最长命中） →
#   ④归一化包含（raw 与真实工具名/别名互含，取最长命中）。命中即映射到真实
#   工具名；未命中返回 None，保持上层原有拒绝行为（零误伤原则：只映射、不改语义）。
# ---------------------------------------------------------------------------
_TOOL_NAME_HINTS: dict[str, tuple[str, ...]] = {
    "file_read": ("读取文件", "读取", "读文件", "看文件", "查看内容", "阅读",
                  "读一下", "看一下"),
    "file_write": ("写入文件", "写入", "写文件", "保存", "保存文件", "创建文件",
                  "新建", "落盘"),
    "code_exec": ("执行代码", "执行python", "运行代码", "跑代码", "跑脚本",
                  "运行脚本", "运行命令", "执行"),
    "code_self_edit": ("编辑代码", "修改代码", "代码替换", "精确替换", "替换文本",
                      "编辑文件", "修改文件"),
    "search_files": ("搜索文件", "查找文件", "检索文件", "搜文件", "找文件",
                    "本地搜索", "文件搜索"),
    "document_read": ("读取文档", "读文档", "读取pdf", "阅读文档", "文档解析"),
    "pdf_render": ("渲染pdf", "pdf预览", "查看pdf", "渲染页面", "pdf页面"),
    "open_local_file": ("打开本地", "打开图片", "打开照片", "打开文件夹", "打开目录"),
    "wgh_do": ("万能工具", "复合工具", "智能任务", "任务编排", "综合任务", "执行任务"),
    "wgh_organize": ("整理文件", "文件整理", "归类", "归档"),
    "wgh_report": ("生成报告", "写报告", "工作报告", "汇报"),
    "wgh_code_doctor": ("代码检查", "代码体检", "审查代码", "代码审查"),
    "verify_artifact": ("核验产物", "验证产物", "检查产物", "核验文件", "验证结果"),
    "calculator": ("计算", "算数", "数学计算"),
}


def _norm_tool_token(s: str) -> str:
    """归一化工具名/描述文本：小写、去标点与空白，便于包含匹配。"""
    return re.sub(r"[\s\-_./\\:：,，。;；()（）\"'`]+", "", str(s or "")).lower()


def _resolve_tool_name(raw: str, known: dict[str, Any]) -> str | None:
    """把模型输出的工具名（英文/中文/口语化描述）解析为真实工具名。

    known: registry._tools 映射（真实工具名 -> BaseTool）。
    四层匹配：①精确；②别名表；③描述关键词表（双向子串，取最长命中）；
    ④归一化包含（raw 与工具名/别名互含，取最长命中）。
    返回真实工具名；无法识别返回 None（交由上层按既有逻辑处理）。
    """
    if not raw:
        return None
    key = str(raw).strip()
    if not key:
        return None
    # ① 精确
    if key in known:
        return key
    # ② 别名
    alias = _TOOL_ALIAS.get(key)
    if alias and alias in known:
        return alias
    norm_raw = _norm_tool_token(key)
    if not norm_raw:
        return None
    # ③ 描述关键词（双向子串，取最长命中，避免短词先命中误配）
    best: tuple[int, str | None] = (0, None)
    for real_name, hints in _TOOL_NAME_HINTS.items():
        if real_name not in known:
            continue
        for h in hints:
            nh = _norm_tool_token(h)
            if nh and (nh in norm_raw or norm_raw in nh) and len(nh) > best[0]:
                best = (len(nh), real_name)
    if best[1]:
        return best[1]
    # ④ 归一化包含：raw 与真实工具名互含（如 "read_file" -> "file_read"）
    best = (0, None)
    for real_name in known:
        norm_real = _norm_tool_token(real_name)
        if norm_real and (norm_real in norm_raw or norm_raw in norm_real)\
                and len(norm_real) > best[0]:
            best = (len(norm_real), real_name)
    if best[1]:
        return best[1]
    # ④b 归一化包含：raw 与别名条目互含（取最长别名）
    best = (0, None)
    for alias_name, real_name in _TOOL_ALIAS.items():
        if real_name not in known:
            continue
        norm_alias = _norm_tool_token(alias_name)
        if norm_alias and (norm_alias in norm_raw or norm_raw in norm_alias)\
                and len(norm_alias) > best[0]:
            best = (len(norm_alias), real_name)
    return best[1]


# ---------------------------------------------------------------------------
# PROTOCOL_FIX（2026-10-19）：协议层必填参数校验 + 路径/模块幻觉执行前拦截
#   根因：① wgh_do 缺 goal、code_self_edit 缺 path 连续失败 5/3 次无重试升级；
#         ② file_read 幻觉路径 iRE-AGI_v8_code、code_exec 幻觉模块 iRE_AGI_v8
#            连续 2/3 次失败循环。
#   设计：缺参（4001）与幻觉（4002 路径 / 4003 模块）在校验通过前不进入真实
#   工具执行，统一以 error_code + 明确纠正提示返回，供主链/子链重试升级使用。
# ---------------------------------------------------------------------------
# 必填参数校验排除表：verify_artifact 有工具侧自愈闭环（模型侧闸门），
# 缺参时由工具自身给出更精细的修复指引，不走协议层缺参拦截。
_REQUIRED_CHECK_SKIP = frozenset({"verify_artifact"})

# 读类工具：绝对路径存在性校验（相对路径走 file_tools 既有 PROJECT_ROOT /
# active_task_dir 基准解析，不在协议层误判）
_READ_PATH_TOOLS = frozenset({"file_read", "document_read", "pdf_render",
                              "open_local_file"})
_MODULE_CHECK_TOOLS = frozenset({"code_exec"})
_FIND_ROOT_CANDIDATES = ("PROJECT_ROOT", "WORKSPACE_ROOT", "BASE_DIR")


def _check_required_params(tool: BaseTool, args: dict[str, Any]) -> list[str]:
    """返回缺失的必填参数名（按 schema required 校验，空列表 = 通过）。"""
    try:
        required = list(tool.parameters.get("required", []) or [])
    except Exception:  # noqa: BLE001
        return []
    if not required or tool.name in _REQUIRED_CHECK_SKIP:
        return []
    missing = []
    for k in required:
        v = args.get(k)
        if k not in args or v is None or\
                (isinstance(v, str) and not str(v).strip()):
            missing.append(k)
    return missing


def _project_root_candidate() -> str:
    """工程根候选：优先 backend.config 的 PROJECT_ROOT；失败用 os.getcwd()。"""
    try:
        from .. import config
        for _k in _FIND_ROOT_CANDIDATES:
            _v = getattr(config, _k, "")
            if isinstance(_v, str) and _v and os.path.isdir(_v):
                return _v
    except Exception:  # noqa: BLE001
        pass
    try:
        _cwd = os.getcwd()
        if _cwd and os.path.isdir(_cwd):
            return _cwd
    except Exception:  # noqa: BLE001
        pass
    return ""


def _module_exists_in_project(mod_name: str) -> bool:
    """工程内是否存在与 mod_name 同名的 .py / 包目录（精确名）。"""
    root = _project_root_candidate()
    if not root:
        return False
    rel = mod_name.replace(".", os.sep)
    for suffix in (".py", os.sep + "__init__.py"):
        if os.path.exists(os.path.join(root, rel + suffix)):
            return True
    return False


def _find_similar_module(mod_name: str) -> list[str]:
    """工程内是否存在与 mod_name token 高度相似的模块文件（.py），受限深度防拖慢。"""
    root = _project_root_candidate()
    if not root:
        return []
    tokens = set(re.split(r"[\W_]+", mod_name.lower()))
    if not tokens:
        return []
    cands: list[str] = []
    for base, dirs, files in os.walk(root):
        depth = base[len(root):].count(os.sep)
        if depth > 2:
            dirs[:] = []
            continue
        for f in files:
            if not f.endswith(".py"):
                continue
            name_tokens = set(re.split(r"[\W_]+", f[:-3].lower()))
            inter = tokens & name_tokens
            if inter and (len(inter) / max(len(tokens), 1) >= 0.5):
                cands.append(os.path.join(base, f))
        if len(cands) >= 5:
            break
    return cands


def _find_similar_path(orig: str) -> str | None:
    """工程根下找与 orig basename 相似的真实文件路径（受限深度防拖慢）。

    2026-10-22 FIX：原实现仅按归一化 token「包含匹配」全盘扫描（深度≤4），
    导致 rvi_scan_out.txt 请求不存在时误命中 sandbox_simulation/.../out.txt
    （"outtxt" ⊂ "rviscanouttxt"），给出与目标无关的相似路径，形成
    「沙箱模拟路径被拦截给相似真实路径」的断链误报。修复：
      1) 优先在 orig 的父目录（若存在）内搜索，命中置信最高；
      2) 工程根搜索改为 difflib 相似度（≥0.70）而非纯包含，短名强包含
         （out.txt ⊂ rvi_scan_out.txt，ratio≈0.36）与弱相似
         （rvi_scan_out.txt vs diag_out.txt，ratio≈0.667）均不再误命中；
      3) 仍保留定向包含匹配（目录级精确名 + 完整 basename 包含）。
    """
    root = _project_root_candidate()
    if not root:
        return None
    import difflib as _dfl

    parts = [p for p in str(orig).replace("\\", "/").split("/") if p]
    if not parts:
        return None
    base_name = parts[-1]
    norm_base = _norm_tool_token(base_name)
    if not norm_base:
        return None

    # FIX_20261022：目录上下文校验。仅按 basename 判相似会让
    # sandbox_simulation/.../FIO01/out.txt 命中任意目录下的 out.txt
    # （如 v8_cleanup_backup/workspace_sandbox/out.txt）。现要求候选
    # 目录链包含请求目录链中的「关键目录 token」（相对于工程根，排除
    # workspace_sandbox/temp 等通用容器），避免跨目录同名误报。
    orig_dir = os.path.dirname(os.path.abspath(str(orig)))
    root_prefix = root.replace("\\", "/").rstrip("/") + "/"
    _rel_dir = orig_dir.replace("\\", "/")
    if _rel_dir.startswith(root_prefix):
        _rel_dir = _rel_dir[len(root_prefix):]
    else:
        # 工程根之外：过滤系统/会话停用词后保留剩余关键段
        _STOP = {"c", "users", "administrator", "desktop", "appdata", "roaming",
                 "tencent", "marvis", "user", "workspace", "conv", "temp",
                 "workspacesandbox"}
        _rel_dir = "/".join(_seg for _seg in _rel_dir.split("/")
                            if _norm_tool_token(_seg) not in _STOP)
    _EXCLUDE_DIR_TOKENS = {"workspace_sandbox", "temp"}
    orig_dir_tokens = set()
    for _seg in _rel_dir.split("/"):
        _tk = _norm_tool_token(_seg)
        if _tk and _tk not in _EXCLUDE_DIR_TOKENS:
            orig_dir_tokens.add(_tk)

    def _dir_ok(cand_path: str) -> bool:
        """候选路径目录链是否与请求目录关键 token 有交集（均按工程根相对）。"""
        if not orig_dir_tokens:
            return True
        _cd = os.path.dirname(os.path.abspath(cand_path)).replace("\\", "/")
        if _cd.startswith(root_prefix):
            _cd = _cd[len(root_prefix):]
        else:
            _cd = os.path.dirname(cand_path).replace("\\", "/")
        cdir_norm = _norm_tool_token(_cd)
        return any(tok and tok in cdir_norm for tok in orig_dir_tokens)

    def _score(nf: str) -> float:
        """归一化 token 间相似度：0~1，越高越可信。"""
        if not nf:
            return 0.0
        if nf == norm_base:
            return 1.0
        if norm_base in nf or nf in norm_base:
            return 0.85
        return _dfl.SequenceMatcher(None, norm_base, nf).ratio()

    # 1) 父目录内搜索（若父目录存在）：任何 >=0.7 即返回
    parent_dir = os.path.dirname(os.path.abspath(str(orig)))
    if parent_dir and os.path.isdir(parent_dir):
        best, best_score = None, 0.0
        for base, dirs, files in os.walk(parent_dir):
            depth = base[len(parent_dir):].count(os.sep)
            if depth > 3:
                dirs[:] = []
                continue
            for f in files:
                _cand = os.path.join(base, f)
                if not _dir_ok(_cand):
                    continue
                sc = _score(_norm_tool_token(f))
                if sc > best_score:
                    best, best_score = _cand, sc
        if best and best_score >= 0.7:
            return best
        if best:
            return None  # 父目录存在但无高置信命中，不再跨目录猜测

    # 2) 工程根搜索：仅接受高置信（≥0.70）相似命中，避免短名/弱相似误判
    #    （rvi_scan_out.txt 与 diag_out.txt 仅 0.667 相似，属无关误报，不再给出）
    best, best_score = None, 0.0
    for base, dirs, files in os.walk(root):
        depth = base[len(root):].count(os.sep)
        if depth > 4:
            dirs[:] = []
            continue
        for f in files:
            _cand = os.path.join(base, f)
            if not _dir_ok(_cand):
                continue
            sc = _score(_norm_tool_token(f))
            if sc > best_score:
                best, best_score = _cand, sc
    if best and best_score >= 0.70:
        return best
    return None


def _top_level_imports(code: str) -> list[str]:
    """提取 code 中顶层 import/from 的模块名（best-effort，跳过注释/字符串行）。"""
    out: list[str] = []
    if not code:
        return out
    for line in code.splitlines():
        s = line.strip()
        if not s or s.startswith(("#", "//")) or s.startswith(("'", '"')):
            continue
        m = re.match(r"^(?:import|from)\s+([A-Za-z_][A-Za-z0-9_\.]*)", s)
        if m:
            out.append(m.group(1).split(".")[0])
    return out


def _contains_hallucination_marker(path: str) -> bool:
    """[HALLUCINATION_GUARD 2026-10-19] 相对路径幻觉 token 检测。

    历史失败形态：LLM 虚构工程根下不存在的目录名（如 iRE-AGI_v8_code），
    相对路径直接下发。命中已知幻觉 token（大小写/连字符/下划线归一化后
    匹配）即视为疑似幻觉路径。仅用于读类工具的相对路径形态，不拦截
    正常相对路径。
    """
    norm = re.sub(r"[^a-z0-9]", "", path.lower())
    for marker in ("ireagiv8code", "ireagi_v8code", "ire_agiv8", "ireagi_v8"):
        if marker in norm:
            return True
    return False


def _preflight_code_syntax(tool: "BaseTool",
                           args: dict[str, Any]) -> dict[str, Any] | None:
    """[TOOL-SLIM 2026-11-05] code_exec 执行前 AST 语法预检。

    实测 7950 条执行失败中约 813 条为语法错误（缩进/缺括号/中文标点），
    执行后才报错会白跑一次并污染统计；此处在执行前用 ast.parse 拦下，
    返回带行号与问题行的纠正提示。仅作用于 code_exec，其余工具直接放行。
    """
    try:
        if getattr(tool, "name", "") != "code_exec":
            return None
        code = args.get("code")
        if not isinstance(code, str) or not code.strip():
            return None
        import ast
        try:
            ast.parse(code)
        except SyntaxError as exc:
            lines = code.splitlines()
            bad = ""
            if exc.lineno and 0 < exc.lineno <= len(lines):
                bad = lines[exc.lineno - 1].strip()[:120]
            # [TRUNC-AWARE 2026-11-07] 区分"输出被截断"与"真语法错误"。
            # 实测 RSI 长代码被 max_tokens 截断后报 '[' / '(' was never closed，
            # 模型误判为缩进/括号问题并原样重试，白烧一轮 API。此处单列截断特征，
            # 直接给出"拆片段/先落盘再分步"的可执行改法。
            _msg = str(exc.msg or "")
            _tail = (code.rstrip()[-1:] or "")
            _trunc_like = (
                "never closed" in _msg
                or "unexpected EOF" in _msg
                or (_tail != "" and _tail not in ")]}:,;" and "invalid syntax" in _msg)
            )
            if _trunc_like:
                _hint = (
                    f"代码在第 {exc.lineno} 行中断（{_msg}）：本次生成被输出 token 上限截断，"
                    "代码不完整，不是缩进或逻辑错误。禁止原样重试同一段代码；"
                    "改法三选一：①把代码拆成每段不超过 120 行的多次 code_exec；"
                    "②先用 write_file 落盘再用 code_exec 执行该文件；"
                    "③删掉非必要注释与打印，只保留最小可运行片段。"
                )
                _err = f"代码因输出截断而未执行：第 {exc.lineno} 行 {_msg}；问题行：{bad or '(空)'}。{_hint}"
            else:
                _err = (f"代码语法错误，已拦截未执行：第 {exc.lineno} 行 "
                        f"{_msg}；问题行：{bad or '(空)'}。"
                        "修正缩进/括号/引号后重试。")
            return {
                "tool": tool.name,
                "arguments": args,
                "status": "error",
                "duration_ms": 0.0,
                "error_code": 4002,
                "result": {
                    "error": _err,
                    "syntax_error": True,
                    "truncated_output": bool(_trunc_like),
                    "lineno": exc.lineno,
                    "offset": exc.offset,
                },
            }
    except Exception:  # noqa: BLE001  preflight 自身异常一律放行
        logger.exception("code_exec 语法预检异常，放行执行")
    return None


def _preflight_check_hallucination(
    tool: BaseTool, args: dict[str, Any]
) -> dict[str, Any] | None:
    """执行前路径/模块幻觉校验。返回拒绝条目（error）或 None（放行）。

    - 读类工具：**绝对路径**解析后不存在 → 在工程根近似搜索同名/相似文件，
      找到给出纠正提示拒绝；找不到给出"禁止虚构路径"提示拒绝。相对路径不在此
      校验（file_tools 已有 PROJECT_ROOT / active_task_dir 双基准解析，避免误伤）。
    - code_exec：顶层 import 模块名 find_spec 失败、工程内无同名模块、但存在
      token 高度相似的模块文件时，判定"工程内模块拼写幻觉"（如 iRE_AGI_v8 →
      ire_agi_scheduler），拒绝并回传真实候选。
    """
    name = tool.name
    # ── 路径类（只读工具）──
    if name in _READ_PATH_TOOLS:
        path = args.get("path")
        if isinstance(path, str) and path.strip() and os.path.isabs(str(path)):
            p = str(path).strip()
            if not os.path.exists(p):
                cand = _find_similar_path(p)
                if cand:
                    return {
                        "tool": name, "arguments": {},
                        "result": {
                            "error": (f"路径不存在: {p}；已定位相似真实路径: "
                                      f"{cand}。请改用该真实路径（或先用 search_files "
                                      "定位）。若相似路径与目标无关，可能是目标产物"
                                      "尚未生成，请检查上游步骤而非虚构路径。"),
                            "hallucination_guard": True, "corrected": False,
                            "suggestion": cand,
                        },
                        "status": "error", "duration_ms": 0.0,
                        "error_code": 4002, "hallucination_blocked": True,
                    }
                return {
                    "tool": name, "arguments": {},
                    "result": {
                        "error": (f"路径不存在: {p}。请先用 search_files 定位真实"
                                  "路径后重试，禁止虚构/猜测路径。"),
                        "hallucination_guard": True, "corrected": False,
                    },
                    "status": "error", "duration_ms": 0.0,
                    "error_code": 4002, "hallucination_blocked": True,
                }
        # [HALLUCINATION_GUARD 2026-10-19 补充] 相对路径幻觉模式拦截：历史高频
        # 幻觉形态是相对路径（如 file_read path=iRE-AGI_v8_code/...，工程根实际
        # 无此目录）。相对路径本会由 file_tools 双基准解析后报"路径不存在"，
        # 此处对命中已知幻觉 token 的形态提前拒绝，回传"该路径在工程根不存在"
        # 的明确提示，避免模型在错误路径上反复重试。
        elif isinstance(path, str) and path.strip() and _contains_hallucination_marker(str(path)):
            p = str(path).strip()
            return {
                "tool": name, "arguments": {},
                "result": {
                    "error": (f"路径疑似幻觉: {p}（工程根不存在该目录）。请先使用 "
                              "search_files 定位真实文件路径后重试，禁止虚构路径。"),
                    "hallucination_guard": True, "corrected": False,
                },
                "status": "error", "duration_ms": 0.0,
                "error_code": 4002, "hallucination_blocked": True,
            }
    # ── 模块类（code_exec 顶层 import）──
    if name in _MODULE_CHECK_TOOLS:
        code = args.get("code")
        if isinstance(code, str) and code.strip():
            for mod_name in _top_level_imports(code):
                if not mod_name:
                    continue
                try:
                    import importlib.util as _ilu
                    if _ilu.find_spec(mod_name) is not None:
                        continue
                except Exception:  # noqa: BLE001
                    continue
                # 工程内同名模块（执行环境可能把工程根加入 sys.path）→ 放行
                if _module_exists_in_project(mod_name):
                    continue
                cands = _find_similar_module(mod_name)
                if cands:
                    return {
                        "tool": name, "arguments": {},
                        "result": {
                            "error": (f"模块 {mod_name} 不存在（import 校验失败），"
                                      "工程内相似模块: "
                                      f"{', '.join(cands[:5])}。请改用真实模块名，"
                                      "或先创建/安装该模块后再调用。"),
                            "hallucination_guard": True, "corrected": False,
                            "suggestions": cands[:5],
                        },
                        "status": "error", "duration_ms": 0.0,
                        "error_code": 4003, "hallucination_blocked": True,
                    }
                # [HALLUCINATION_GUARD 2026-10-19 补充] 无相似候选但模块名带
                # 工程特征 token（ire_agi / v8 等历史幻觉形态）→ 同样拒绝并
                # 回传"模块不存在"提示，避免 code_exec 层连续 ModuleNotFoundError
                # 无升级重试。普通第三方库模块不在此列（交由 code_exec 执行层
                # 报错，模型可 pip install 后重试）。
                if re.search(r"ire_agi|ireagi|iRE_AGI|_v8|v8", mod_name,
                             re.IGNORECASE):
                    return {
                        "tool": name, "arguments": {},
                        "result": {
                            "error": (f"模块 {mod_name} 不存在（import 校验失败，"
                                      "工程内无同名或相似模块，疑似拼写幻觉）。"
                                      "请确认模块真实名称（如 ire_agi_scheduler），"
                                      "禁止臆造模块名。"),
                            "hallucination_guard": True, "corrected": False,
                        },
                        "status": "error", "duration_ms": 0.0,
                        "error_code": 4003, "hallucination_blocked": True,
                    }
    return None


# 参数别名表：模型（尤其本地小模型）常按直觉给参数命名（搜索用 query、文件用
# file、代码用 script），与工具签名不一致时会被 _filter_tool_kwargs 静默剔除，
# 外部表现是「明明调了工具却报缺少参数」。此处按工具做参数名归一；源键不存在、
# 或目标键已有值时不动原参数，保持安全。
_ARG_ALIASES: dict[str, dict[str, str]] = {
    "search_files": {
        "query": "keyword", "q": "keyword", "kw": "keyword", "name": "keyword",
        "filename": "keyword", "file": "keyword", "keyword_or_glob": "keyword",
        "pattern": "glob", "path": "root", "dir": "root", "directory": "root",
        "folder": "root", "root_dir": "root", "base": "root",
    },
    "file_read": {"file": "path", "filepath": "path", "file_path": "path",
                  "filename": "path", "target": "path", "dir": "path"},
    "document_read": {"file": "path", "filepath": "path", "file_path": "path",
                      "filename": "path", "target": "path", "dir": "path",
                      "pdf": "path", "doc": "path"},
    "pdf_render": {"file": "path", "filepath": "path", "file_path": "path",
                   "filename": "path", "target": "path", "dir": "path",
                   "pdf": "path", "doc": "path", "image": "path",
                   "page": "pages", "page_number": "pages"},
    "file_write": {"file": "path", "filepath": "path", "file_path": "path",
                   "filename": "path", "text": "content", "data": "content",
                   "body": "content"},
    "code_exec": {"script": "code", "cmd": "code", "command": "code",
                  "source": "code"},
    "web_search": {"q": "query", "kw": "query", "keyword": "query",
                   "keywords": "query", "search_query": "query"},
    "web_fetch": {"link": "url", "address": "url", "uri": "url"},
    # 搜索子系统：多引擎/新闻/深度 参数归一（q/keyword/topic/question -> query）
    "search_multi": {"q": "query", "kw": "query", "keyword": "query",
                     "keywords": "query", "search_query": "query",
                     "question": "query", "topic": "query"},
    "search_news": {"q": "query", "kw": "query", "keyword": "query",
                    "topic": "query", "subject": "query", "category": "query"},
    "search_deep": {"q": "query", "kw": "query", "keyword": "query",
                    "question": "query", "topic": "query", "research": "query",
                    "research_question": "query"},
    # P3-2 多模态：模型常用称谓 -> 真实参数名归一
    "vision_understand": {"image_path": "image", "file_path": "image",
                          "file": "image", "path": "image", "img": "image",
                          "target": "image", "base64": "image_base64",
                          "b64": "image_base64", "screenshot": "use_screenshot",
                          "screen": "use_screenshot", "query": "prompt",
                          "question": "prompt", "instruction": "prompt"},
    "audio_transcribe": {"audio_path": "audio", "file_path": "audio",
                         "file": "audio", "path": "audio", "media": "audio",
                         "voice": "audio", "video": "audio",
                         "lang": "language"},
    # [20261017] open_local_file：模型常用称谓 -> path 归一
    "open_local_file": {"file": "path", "file_path": "path",
                        "filepath": "path", "filename": "path",
                        "image": "path", "img": "path", "target": "path",
                        "folder": "path", "dir": "path", "directory": "path",
                        "local_path": "path", "address": "path"},
}

# 路径类参数键：只有这些键的值会进 Windows 路径自愈，避免误改普通文本
_PATH_ARG_KEYS = {
    "path", "file", "filename", "file_path", "filepath", "root", "dir",
    "directory", "folder", "target", "dest", "destination", "src", "source",
    "output", "output_path", "save_path",
}

_DRIVE_RE = re.compile(r"^([A-Za-z]):(.*)$")

# ---------------------------------------------------------------------------
# [V8_FIX_20261029] 最近用户原话注入点（协议层缺参自动补全用）。
# 背景：wgh_do 缺 goal 的自动补全此前只挂在 cognitive_tools.execute_tool_calls
# 主循环（仅覆盖对话主链），认知工作流并行路径（env_probe 并行链）不经过主循环，
# 导致缺参拦截后无兜底、WGH 两连败后落入确定性 gif_generation 兜底（旧图顶包）。
# 修复：把补全下沉到协议层 ToolRegistry.call —— 只要调用经过 registry 即覆盖，
# 注入点由上层（cognitive_tools / cognitive_task）在每轮任务开始 / 收到用户消息时
# 写入。纯确认短句不作为补全来源（防语气词被当成任务目标）。
# ---------------------------------------------------------------------------
_RECENT_USER_TEXT = {"text": ""}


def set_recent_user_text(text: str) -> None:
    """注入最近一条用户原话（任务目标来源，供 wgh_do 缺参自动补全）。"""
    _RECENT_USER_TEXT["text"] = str(text or "")


def get_recent_user_text() -> str:
    return _RECENT_USER_TEXT.get("text", "")


_ACK_PATTERN = re.compile(
    r"^(好的?|嗯|恩|哈|哦|ok|OK|是|对|可以|行|继续|收到|知道了|谢谢|辛苦|"
    r"明白|好的收到|好嘞|好耶|没问题|嗯嗯|好哒)([。.!！~～]|$)+")


def _recent_user_goal() -> str:
    """从最近用户原话提取可作 task goal 的任务性文本；纯确认短句返回空串。"""
    t = str(get_recent_user_text() or "").strip()
    for suf in ("【来自手机消息】", "来自手机消息", "【来自手机】", "【来自手机消息】"):
        t = t.replace(suf, "").strip()
    if not t or len(t) < 8 or _ACK_PATTERN.match(t):
        return ""
    return t


def _apply_arg_aliases(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """按别名表归一参数名（含 search_files 的值语义转换）。

    search_files 特例：查询串里带 * ? [ 时按 glob 处理（keyword 会把通配符当
    字面量，导致「搜不到」）；ext=jpg 这类扩展名简写转成 glob=*.jpg。
    """
    if not isinstance(args, dict):
        return args
    table = _ARG_ALIASES.get(name)
    out = dict(args)
    if table:
        for src, dst in table.items():
            if src not in out or dst in out:
                continue
            val = out.pop(src)
            if name == "search_files" and dst == "keyword" and isinstance(val, str)\
                    and any(ch in val for ch in "*?["):
                dst = "glob"
                if "glob" in out:  # 目标键冲突，放弃转换、保留原键
                    out[src] = val
                    continue
            out[dst] = val
    if name == "search_files" and "glob" not in out and "keyword" not in out:
        for key in ("ext", "extension", "type", "suffix"):
            if key in out:
                v = str(out.pop(key)).strip().lstrip(".")
                if v:
                    out["glob"] = f"*.{v}"
                break
    return out


def _repair_win_path(p: str) -> str:
    """Windows 路径自愈：还原被 JSON 转义吞掉的反斜杠（best-effort）。

    本地模型输出 JSON 时易把 "C:\\Users\\x" 的反斜杠吞成 "C:Usersx"，
    表现为 file_read/search_files 报「文件不存在」。策略：
      1) 路径本身可用（存在）→ 原样返回，绝不改动；
      2) 非盘符开头 → 原样返回（相对路径、Linux 路径、URL 不处理）；
      3) 盘符开头且已不可用 → 按真实文件系统逐级贪心还原，每级取「最长的、
         真实存在的、与剩余串前缀匹配的条目」，直到还原完或无法继续。
    还原失败时原样返回，不制造更离谱的路径。
    """
    if not isinstance(p, str) or not p.strip():
        return p
    s = p.strip()
    if s.startswith("\\\\") or not _DRIVE_RE.match(s):
        return p
    if os.path.exists(s):
        return p
    m = _DRIVE_RE.match(s)
    drive = m.group(1).upper() + ":\\"
    rest = m.group(2).replace("/", "\\").lstrip("\\")
    if not rest or not os.path.isdir(drive):
        return p
    cur = drive
    remaining = rest
    while remaining:
        try:
            entries = os.listdir(cur)
        except OSError:
            return p
        best, best_is_dir = "", False
        low = remaining.lower()
        for entry in entries:
            if len(entry) > len(best) and low.startswith(entry.lower()):
                best = entry
                best_is_dir = os.path.isdir(os.path.join(cur, entry))
        if not best:
            # 已还原出可用的父目录：剩余部分可能是不存在的新文件名，直接拼上
            return os.path.join(cur, remaining) if cur != drive else p
        cur = os.path.join(cur, best)
        remaining = remaining[len(best):].lstrip("\\")
        if remaining and not best_is_dir:
            return p
    return cur if os.path.exists(cur) else p


def _normalize_path_args(args: dict[str, Any]) -> dict[str, Any]:
    """对路径类参数做 Windows 路径自愈（键已由别名层归一为真实参数名）。"""
    if not isinstance(args, dict):
        return args
    for k, v in list(args.items()):
        if k in _PATH_ARG_KEYS and isinstance(v, str):
            fixed = _repair_win_path(v)
            if fixed != v:
                logger.info("路径自愈: %r -> %r", v, fixed)
                args[k] = fixed
    return args


def _filter_tool_kwargs(fn: Callable[..., Any], kwargs: dict[str, Any]
                        ) -> tuple[dict[str, Any], list[str]]:
    """按工具 run 签名剔除未声明入参（缺陷修复 2026-09-11）。

    返回 (过滤后参数, 被剔除的键名列表)。工具签名带 **kwargs、或签名不可探测时
    不剔除，保持旧行为；本函数只做"准入集合过滤"，不改变任何已声明参数的取值。
    """
    import inspect as _i
    try:
        sig = _i.signature(fn)
    except (TypeError, ValueError):
        return dict(kwargs), []
    params = sig.parameters
    if any(p.kind is _i.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(kwargs), []
    dropped = sorted(k for k in kwargs if k not in params)
    return {k: v for k, v in kwargs.items() if k in params}, dropped


# [TOOL-SLIM 2026-11-05] 工具分档：A 核心常驻 / B 插件按需 / C 归档不暴露。
# 只影响 list_tools()（模型 schema 注入与前端展示），不改变 get()/call() 内部链路，
# 对既有内部调用零破坏；环境变量 V8_TOOL_PROFILE=full 一键恢复全量旧行为。
_TOOL_TIERS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "tool_tiers.json")
_PROFILE_CACHE: dict[str, Any] = {"sig": None, "tiers": None}


def _load_tool_tiers() -> dict[str, set[str]]:
    """读取分档清单（按 mtime/size 缓存；任何异常降级为全量暴露）。"""
    try:
        st = os.stat(_TOOL_TIERS_PATH)
        sig = (st.st_mtime, st.st_size)
        if _PROFILE_CACHE.get("sig") == sig and _PROFILE_CACHE.get("tiers"):
            return _PROFILE_CACHE["tiers"]
        with open(_TOOL_TIERS_PATH, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        tiers = {k: set(v) for k, v in raw.items()
                 if k in ("A", "B", "C") and isinstance(v, list)}
        _PROFILE_CACHE["sig"] = sig
        _PROFILE_CACHE["tiers"] = tiers
        return tiers
    except Exception:  # noqa: BLE001  fail-safe：宁可全量暴露，不可把工具集清空
        logger.exception("工具分档清单加载失败，降级为全量暴露")
        return {}


def get_tool_profile() -> str:
    """当前工具档位：core(默认) / plugin / full。非法值按 core。"""
    prof = str(os.environ.get("V8_TOOL_PROFILE", "core") or "core").strip().lower()
    return prof if prof in ("core", "plugin", "full") else "core"


def _profile_exposed_names() -> set[str] | None:
    """当前档位允许暴露的工具名集合；None 表示不限制（全量）。"""
    if get_tool_profile() == "full":
        return None
    tiers = _load_tool_tiers()
    if not tiers:
        return None
    names = set(tiers.get("A", set()))
    if get_tool_profile() == "plugin":
        names |= set(tiers.get("B", set()))
    return names


class ToolRegistry:
    """工具注册与调度的统一入口。"""

    def __init__(self) -> None:
        self._tools: dict[str, BaseTool] = {}
        self._call_log: list[dict[str, Any]] = []
        # [DYNAMIC-IFACE 2026-10-11] capability metadata table (name -> meta)
        self._metadata: dict[str, dict[str, Any]] = {}
        # 工具调用累计次数（单调递增，不受 _call_log 截断影响；供 GUI“工具执行历史”显示）
        self.execution_count: int = 0
        # 免疫层 preflight：工具真实执行前的统一安全闸（None = 不启用）
        self._preflight: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None

    def install_preflight(
        self, fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None
    ) -> None:
        """安装执行前安全闸。fn(tool_name, arguments) -> {"allow": bool, ...}；
        allow=False 时工具不会真正执行，返回免疫拒绝条目。"""
        self._preflight = fn

    def register(self, tool: BaseTool) -> None:
        """注册一个工具实例。"""
        if not tool.name:
            raise ValueError("工具必须定义 name")
        self._tools[tool.name] = tool
        logger.info("已注册工具: %s", tool.name)

    # ------------------------------------------------------------------
    # [DYNAMIC-IFACE 2026-10-11] 能力元数据挂载 / 动态注册管理（阶段一）
    # 元数据只用于动态发现/展示/风险兜底，不改变 schema 与调用链；
    # list_tools() 输出与改动前逐位一致。
    # ------------------------------------------------------------------
    def set_metadata(self, name: str, meta: dict[str, Any]) -> None:
        """为工具挂载/替换能力元数据。"""
        merged = dict(self._metadata.get(name) or {})
        merged.update(meta or {})
        merged["name"] = name
        merged["updated_at"] = __import__("time").strftime("%Y-%m-%d %H:%M:%S")
        self._metadata[name] = merged

    def get_metadata(self, name: str) -> dict[str, Any] | None:
        """读取工具元数据；未挂载返回 None（含别名归一）。"""
        meta = self._metadata.get(name)
        if meta is None:
            alias = _TOOL_ALIAS.get(name)
            if alias:
                meta = self._metadata.get(alias)
        return dict(meta) if meta else None

    def list_metadata(self) -> dict[str, dict[str, Any]]:
        """返回全部元数据副本（供动态能力发现聚合）。"""
        return {k: dict(v) for k, v in self._metadata.items()}

    def update_metadata(self, name: str, patch: dict[str, Any]) -> bool:
        """局部更新元数据（只改传入字段）。返回 False 表示无该工具。"""
        if name not in self._metadata:
            return False
        merged = dict(self._metadata[name])
        merged.update(patch or {})
        self.set_metadata(name, merged)
        return True

    def unregister(self, name: str) -> bool:
        """注销工具（返回 False 表示不存在）。元数据同步移除。"""
        if name not in self._tools:
            return False
        del self._tools[name]
        self._metadata.pop(name, None)
        logger.info("已注销工具: %s", name)
        return True

    def get(self, name: str) -> BaseTool | None:
        tool = self._tools.get(name)
        if tool is None:
            alias = _TOOL_ALIAS.get(name)
            if alias:
                tool = self._tools.get(alias)
        if tool is None:
            # [TOOL_NAME_FUZZY 2026-10-19] 四层容错：中文描述/口语化/带语气词的
            # 工具名映射到真实工具（精确 → 别名 → 描述关键词 → 归一化包含）。
            resolved = _resolve_tool_name(name, self._tools)
            if resolved:
                tool = self._tools.get(resolved)
        return tool

    def list_tools(self) -> list[dict[str, Any]]:
        """返回当前档位暴露的工具 schema 列表（供模型提示与前端展示）。

        [TOOL-SLIM 2026-11-05] 按 tool_tiers.json + V8_TOOL_PROFILE 过滤：
        core=A 档、plugin=A+B 档、full=全量。仅收窄暴露面，
        get()/call() 内部链路不受影响（内部调用仍可按名命中）。
        """
        exposed = _profile_exposed_names()
        if exposed is None:
            rows = [t.schema() for t in self._tools.values()]
        else:
            rows = [t.schema() for n, t in self._tools.items() if n in exposed]
        # [TOOL-SLIM 2026-11-05] enum 注入 + 参数收敛 + 描述瘦身（只改可见面）。
        # V8_SCHEMA_POLISH=0 可关闭，回到原始 schema。
        if str(os.environ.get("V8_SCHEMA_POLISH", "1")).strip() != "0":
            try:
                from .schema_polish import polish_all
                rows = polish_all(rows)
            except Exception:  # noqa: BLE001  fail-safe：异常时用原始 schema
                logger.exception("schema 后处理失败，回退原始 schema")
        return rows

    def list_all_tools(self) -> list[dict[str, Any]]:
        """无视分档返回注册表全部工具 schema（运维/内部统计用）。"""
        return [t.schema() for t in self._tools.values()]

    def call(self, name: str, arguments: dict[str, Any],
             request_id: str | None = None) -> dict[str, Any]:
        """执行工具并记录日志。若免疫层 preflight 拒绝则返回错误条目且不执行。

        [DYNAMIC-IFACE 2026-10-11] 新增 request_id 贯通与统一错误码映射：
        - request_id 由调用方传入（缺省自动生成），随 entry 返回供审计贯通；
        - error_code 按统一错误码表映射（0 成功 / 2001 超时 / 2002 内部异常 /
          3001 免疫层拒绝），entry 其余字段结构保持兼容（逐位兼容验收）。
        """
        tool = self.get(name)
        if tool is None:
            _cand = ", ".join(sorted(self._tools.keys())[:12]) or "(无)"
            raise ToolError(
                f"未知工具: {name}；可识别工具示例: {_cand}…"
                "（支持中文/口语化工具名自动映射）")
        req_id = request_id or uuid.uuid4().hex[:16]
        raw_args = arguments or {}
        # 免疫层内部保留字段（_ire_ 前缀，如 _ire_admin_review）仅用于 preflight
        # 决策（自评命中→强制管理员审批），剥离后不传递给真实工具/不落审计。
        clean_args = {k: v for k, v in raw_args.items()
                      if not str(k).startswith("_ire_")}
        # 参数名归一 + Windows 路径自愈（修复「调了工具却报缺参数/文件不存在」）：
        # 必须在 _filter_tool_kwargs 之前，否则 query 这类别名会被当作多余键剔除。
        clean_args = _apply_arg_aliases(name, clean_args)
        clean_args = _normalize_path_args(clean_args)
        # [PROTOCOL_FIX 2026-10-19] 协议层必填参数校验（4001）：模型输出缺必填
        # 参数（如 wgh_do 缺 goal、code_self_edit 缺 path）时，在真实执行前返回
        # 明确缺参错误与补全指引，替代"执行时报 TypeError / 参数被静默剔除"的
        # 模糊失败。别名归一后的键参与校验；verify_artifact 走工具侧自愈，排除。
        # [V8_FIX_20261029] wgh_do 缺 goal 特判：从最近用户原话自动补全后继续执行，
        # 覆盖认知工作流并行路径（env_probe 链不经过 cognitive_tools 主循环），
        # 阻断"缺参拦截 → WGH 两连败 → 确定性 gif_generation 兜底旧图顶包"链路。
        _autofill_wgh = False
        _missing = _check_required_params(tool, clean_args)
        if _missing and name == "wgh_do" and "goal" in _missing:
            _auto_goal = _recent_user_goal()
            if _auto_goal:
                _autofill_wgh = True
                clean_args["goal"] = _auto_goal
                _missing = _check_required_params(tool, clean_args)
                logger.warning(
                    "协议层 wgh_do 缺 goal，自动补全后继续执行: %s (len=%d)",
                    _auto_goal[:80], len(_auto_goal))
        if _missing:
            result = {
                "error": (f"缺少必填参数: {', '.join(_missing)}（工具 {name}）。"
                          "可从用户原话/对话上下文提取该参数后补全重试；"
                          "或使用等价参数名，如 goal/task/objective、path/file/target。"
                          f"已识别参数: {sorted(clean_args.keys()) or '无'}"),
                "missing_params": _missing,
                "protocol_missing_params": True,
            }
            entry = {
                "tool": name, "arguments": clean_args, "result": result,
                "status": "error", "duration_ms": 0.0,
                "request_id": req_id, "error_code": 4001,
            }
            entry["timestamp"] = __import__("time").strftime("%Y-%m-%d %H:%M:%S")
            self._call_log.append(entry)
            self.execution_count += 1
            logger.warning("协议层缺必填参数拦截 %s: missing=%s args=%s",
                           name, _missing, sorted(clean_args.keys()))
            return entry
        # [HALLUCINATION_GUARD 2026-10-19] 路径/模块幻觉执行前校验：读类工具绝对
        # 路径不存在 → 拒绝并回传纠正/定位提示（相对路径走 file_tools 既有基准
        # 解析，不误伤）；code_exec 顶层 import 疑似工程内模块拼写幻觉 → 拒绝并
        # 回传真实候选模块，从执行前掐断"FileNotFound / ModuleNotFound 失败循环"。
        _hallu = _preflight_check_hallucination(tool, clean_args)
        if _hallu is None:
            # [TOOL-SLIM 2026-11-05] code_exec 语法预检：执行前拦掉 4002 类语法错误
            _hallu = _preflight_code_syntax(tool, clean_args)
        if _hallu is not None:
            _hallu["request_id"] = req_id
            _hallu["timestamp"] = __import__("time").strftime("%Y-%m-%d %H:%M:%S")
            self._call_log.append(_hallu)
            self.execution_count += 1
            logger.warning("幻觉校验拦截 %s: %s", name,
                           str(_hallu.get("result", {}).get("error", ""))[:200])
            return _hallu
        # ---- 免疫层批准闸（原生免疫层接线点）----
        if self._preflight is not None:
            try:
                # [RISK_ADMIT_SET_FIX_20261013] 免疫层 preflight 使用别名归一后的真实
                # 工具名（tool.name）做风险判定：此前传原始 name，主链 LLM 偶发输出
                # 中文工具名（如「搜索文件」）时 risk_guard.classify_risk 无法命中
                # 英文准入集合集合 → 落 uncategorized_requires_explicit →
                # risk_deny_unclassified 拦截（11:44:39 连续 4 次实证）。改用真实名
                # 后中文别名自动映射到 search_files/file_read 等既有低危归类，
                # 只读工具正常放行；破坏性操作的中文别名（如「删除文件」→
                # file_delete）同样映射后仍被原红线段拦截，安全红线不削弱。
                verdict = self._preflight(tool.name, raw_args)
            except Exception as exc:  # noqa: BLE001  preflight 自身异常按 fail-safe 拒绝
                logger.exception("免疫 preflight 异常，fail-safe 拒绝 %s", name)
                verdict = {"allow": False, "decision": "deny",
                           "risk": "unknown", "basis": "preflight_error"}
            if not verdict.get("allow", False):
                reason = verdict.get("reason") or verdict.get("summary") or ""
                # [P2-2026-11-05 彻底去人工审核] 锁存状态显式化：pending 语义透传给上层，
                # 携带剩余秒数与指引；处置权在 emergency_brake 的 WGH 动态复判，不等待人工。
                pending = bool(verdict.get("pending", False))
                pending_txt = ""
                if pending:
                    remain = verdict.get("pending_remaining_sec", 0)
                    pending_txt = ("，任务已被安全机制暂停，等待 WGH 动态复判"
                                   f"（剩余约 {remain} 秒）；建议暂停『写脚本+运行』模式")
                result = {
                    "error": ("[免疫层] 工具调用被批准门拒绝"
                              f"（risk={verdict.get('risk', '?')}, "
                              f"decision={verdict.get('decision', 'deny')}"
                              + (f", {reason}" if reason else "") + pending_txt + ")"),
                    "immune": verdict,
                    "pending": pending,
                    "pending_remaining_sec": verdict.get("pending_remaining_sec", 0),
                }
                entry = {
                    "tool": name,
                    "arguments": clean_args,
                    "result": result,
                    "status": "error",
                    "duration_ms": 0.0,
                    "immune_blocked": True,
                    "request_id": req_id,    # [DYNAMIC-IFACE] 请求贯通标识
                    "error_code": 3001,      # [DYNAMIC-IFACE] 免疫层拒绝（统一错误码）
                }
                entry["timestamp"] = __import__("time").strftime("%Y-%m-%d %H:%M:%S")
                self._call_log.append(entry)
                self.execution_count += 1
                logger.info("工具 %s 被免疫层拒绝: %s", name, result["error"])
                # P1 埋点：免疫层拦截（按工具链异常计入执行侧熵）
                _p1_emit("tool.call", "error",
                         metrics={"ok": False, "immune_blocked": True},
                         summary={"tool": name, "risk": verdict.get("risk"),
                                  "decision": verdict.get("decision")})
                return entry
        # 入参过滤（缺陷修复 2026-09-11）：剔除工具签名未声明的键，避免 LLM 多传
        # 参数导致 tool.run(**args) 抛 TypeError 直接失败；被剔除键名记入调用日志。
        clean_args, _dropped = _filter_tool_kwargs(tool.run, clean_args)
        t0 = __import__("time").time()
        # P1 埋点：工具调用前（只记工具名与参数键名，不落参数值）
        _p1_emit("tool.call", "tool_in",
                 metrics={"arg_count": len(clean_args)},
                 summary={"tool": name, "arg_keys": list(clean_args.keys())})
        error_code = 0  # [DYNAMIC-IFACE] 统一错误码（0 成功）
        try:
            if name in _DEFAULT_TIMEOUT_TOOLS:
                result = _run_tool_with_timeout(tool, clean_args, _DEFAULT_TOOL_TIMEOUT)
            else:
                result = tool.run(**clean_args)
            status = "ok"
            # 未抛异常 ≠ 成功：按返回体显式失败标记下调 status（只下调不上调），
            # 修复「未知 action / 参数错配」静默失败被记 ok 的问题。
            status = _verdict_status(status, result)
        except TimeoutError as exc:
            result = {"error": str(exc), "status": "error", "timeout": True}
            status = "error"
            error_code = 2001  # [DYNAMIC-IFACE] 执行层：超时
            logger.exception("工具 %s 执行超时", name)
        except Exception as exc:  # noqa: BLE001
            result = {"error": str(exc), "status": "error"}
            status = "error"
            error_code = 2002  # [DYNAMIC-IFACE] 执行层：内部异常
            logger.exception("工具 %s 执行失败", name)
        # 未抛异常但返回体带显式失败标记 → 执行层错误（2002）
        if error_code == 0 and status == "error":
            error_code = 2002
        duration = __import__("time").time() - t0
        # P1 埋点：工具返回后（成败 + 时延；执行侧熵 E_b 由总线自动派生）
        _p1_emit("tool.call", "tool_out",
                 metrics={"ok": status == "ok",
                          "latency_ms": round(duration * 1000, 1)},
                 summary={"tool": name, "status": status})
        entry = {
            "tool": name,
            "arguments": clean_args,
            "result": result,
            "status": status,
            "duration_ms": round(duration * 1000, 1),
            "timestamp": __import__("time").strftime("%Y-%m-%d %H:%M:%S"),
            "request_id": req_id,       # [DYNAMIC-IFACE] 请求贯通标识
            "error_code": error_code,   # [DYNAMIC-IFACE] 统一错误码
        }
        # [WGH-AUDIT 2026-11-05] 裁决后验回写：把本次成败写回 WGH 经验判据窗口，
        # 供同一动作的后续调用来判（动态、无名单、无人工）。
        try:
            from ..security import wgh_adjudicator as _wja
            _wja.record_outcome(name, clean_args, status == "ok",
                                detail=(str(result)[:200] if status != "ok" else ""))
        except Exception:  # noqa: BLE001  后验记账失败不影响工具结果
            pass
        if _dropped:
            entry["dropped_args"] = _dropped
        if _autofill_wgh:
            # [V8_FIX_20261029] 记录协议层自动补全事实，供审计区分"真参执行"
            # 与"自动补全执行"（防误以为 WGH 首次就给出 goal）。
            entry["wgh_goal_autofilled"] = True
            if isinstance(entry.get("result"), dict):
                entry["result"]["wgh_goal_autofilled"] = True
        self._call_log.append(entry)
        self.execution_count += 1
        if len(self._call_log) > 200:  # 限制日志长度
            self._call_log = self._call_log[-200:]
        logger.info("工具调用 %s(%s) -> %s (%.0fms)",
                    name, json.dumps(arguments, ensure_ascii=False)[:120],
                    status, duration * 1000)
        return entry

    def get_call_log(self, limit: int = 50) -> list[dict[str, Any]]:
        """返回最近工具调用日志（倒序）。"""
        return list(reversed(self._call_log[-limit:]))


def _attach_builtin_metadata(registry: ToolRegistry) -> None:
    """为内置工具挂载能力元数据（动态发现/风险兜底用，不参与调用链）。

    [DYNAMIC-IFACE 2026-10-11 阶段一] 仅附加占位元数据（risk_level/readonly 置 None），
    由 DynamicCapabilityRegistry.seed_baseline 基于 risk_guard 静态集合做风险级推断；
    保证元数据挂载不改变 list_tools()/schema/调用行为（逐位兼容验收）。
    """
    for name in list(getattr(registry, "_tools", {}).keys()):
        registry.set_metadata(name, {
            "risk_level": None,   # 占位：seed 时按 risk_guard 静态集合推断
            "readonly": None,     # 占位：seed 时推断
            "timeout": 30.0,
            "owner": "builtin",
        })


def build_default_registry(app_ref=None) -> ToolRegistry:
    """构建包含基础工具的注册表。

    app_ref: 可选的宿主应用引用（GUI 主窗口）。传入后自动注册 subagent 工具，
    使主模型能够创建与调度子代理。None 时仅注册基础工具（headless 模式）。
    """
    from .calculator import CalculatorTool
    from .file_tools import FileReadTool, FileWriteTool
    # P0-4 自我迭代闭环（2026-09-23）：源码片段级精确替换工具
    from .self_edit import CodeSelfEditTool
    from .document_read import DocumentReadTool
    from .pdf_render import PdfRenderTool
    # 搜索子系统：多引擎聚合/新闻/深度检索工具
    from ..search_engine import SearchDeepTool, SearchMultiTool, SearchNewsTool
    from .code_exec import CodeExecTool
    from .system_info import SystemInfoTool
    from .network import NetworkRequestTool
    from .web import OpenUrlTool, WebSearchTool, WebFetchTool
    # [TOOL-SLIM 2026-11-05 方案甲] download / mcp_list / mcp_call 已注销（零调用），
    # 源码移至 backup\removed_tools_20261105\，回滚只需恢复 import 与注册项。
    from .watchdog import WatchdogTool
    from .image_gen import ImageGenerationTool
    from .gif_gen import GifGenerationTool
    from .image_edit import ImageEditTool
    from .verify_artifact import VerifyArtifactTool
    # [TOOL-SLIM 2026-11-05 方案甲] comfy_img_generation / gpu_dynamic 已注销（零调用）
    from .search_files import SearchFilesTool
    # P0-1 记忆召回修复：真实记忆检索工具（只读，见 risk_guard/approval_gate 低危）
    from .memory_search_tool import MemorySearchToolV2
    from .embodied_entropy import EmbodiedEntropyTool
    from .embedded_plugin import EmbeddedPluginTool
    from .env_probe import EnvProbeTool
    from .v7_compat import (DateCalculatorTool, DataAnalysisTool,
                            ConsciousnessEntropyTool, KnowledgeSelfRepairTool,
                            SandboxSimulationTool, DirectBrowserTool,
                            DesktopControlTool, OCRTool,
                            BrowserUseMCPTool, WSLExecutorTool,
                            GUIAutomationTool, ComputerUseTool)
    # [TOOL-SLIM 2026-11-05 方案甲] v7_compat 内 open_codex / automation / voice_input
    # 三个工具类不再导入与注册（类定义保留在源码中，回滚时恢复这三项 import 即可）。
    # P3-2 多模态输入闭环：视觉/音频工具（复用已放行后端）
    from .multimodal_tools import VisionUnderstandTool, AudioTranscribeTool
    # [20261017] 打开本地图片/文件/文件夹工具（Windows 默认程序，只打开不读写）
    from .local_open import OpenLocalFileTool
    # [WUGUANGHENG-WIRING] 武光衡「信息密度引力理论」：本地只读计算工具（纯 numpy，无联网）
    from .wuguangheng_tool import WuguanghengTheoryTool
    # B1（2026-11-01）：截断率窗口统计自动化工具（复用 trunc_repair_pairs 真实指标）
    from .trunc_rate_report_tool import TruncRateReportTool

    registry = ToolRegistry()
    for tool in (
        CalculatorTool(),
        FileReadTool(),
        FileWriteTool(),
        # P0-4 自我迭代：源码片段级精确替换（自动备份 + py_compile 校验 + 失败回滚）
        CodeSelfEditTool(),
        CodeExecTool(),
        SystemInfoTool(),
        NetworkRequestTool(),
        OpenUrlTool(),
        WebSearchTool(),
        WebFetchTool(),
        # [TOOL-SLIM 2026-11-05] 已注销： DownloadTool(),
        # [TOOL-SLIM 2026-11-05] 已注销： MCPListTool(),
        # [TOOL-SLIM 2026-11-05] 已注销： MCPCallTool(),
        ImageGenerationTool(),
        GifGenerationTool(),
        # [TOOL-SLIM 2026-11-05] 已注销： ComfyImgGenTool(),
        ImageEditTool(),
        VerifyArtifactTool(),
        WatchdogTool(),
        # [TOOL-SLIM 2026-11-05] 已注销： GPUDynamicTool(),
        SearchFilesTool(),
        EmbodiedEntropyTool(),
        DateCalculatorTool(),
        DataAnalysisTool(),
        ConsciousnessEntropyTool(app_ref),
        KnowledgeSelfRepairTool(),
        MemorySearchToolV2(),   # P0-1 记忆召回：真实记忆检索（写入→搜索→回读 闭环）
        SandboxSimulationTool(),
        # [TOOL-SLIM 2026-11-05] 已注销： OpenCodexTool(),
        DesktopControlTool(),
        # [TOOL-SLIM 2026-11-05] 已注销： AutomationTool(app_ref),
        OCRTool(),
        BrowserUseMCPTool(),
        # [TOOL-SLIM 2026-11-05] 已注销： VoiceInputTool(),
        WSLExecutorTool(),
        GUIAutomationTool(),
        ComputerUseTool(),
        EmbeddedPluginTool(),
        EnvProbeTool(),
        # P3-2 多模态输入闭环：注册后立即在 /api/tools 可见、可被工具链调用
        VisionUnderstandTool(),
        AudioTranscribeTool(),
        # [20261017] 打开本地图片/文件/文件夹：让「打开图片/打开地址」类请求有明确落点
        OpenLocalFileTool(),
        # PDF/文档识别：桌面 GUI 发文档走文本通道的只读读取工具
        DocumentReadTool(),
        # PDF 页面渲染：让 PDF 内在图片/扫描页可见并送视觉识别（只读+写项目内 temp 缓存）
        PdfRenderTool(),
        # 搜索子系统：多引擎聚合 / 新闻 RSS / 深度检索（只读联网，风险归类见 risk_guard）
        SearchMultiTool(),
        SearchNewsTool(),
        SearchDeepTool(app_ref),
        # [WUGUANGHENG-WIRING] 武光衡理论：注册后 /api/tools 可见，可被工具链与演化环节调用
        WuguanghengTheoryTool(),
        # B1（2026-11-01）：截断率窗口统计自动化（workflow 可调度 / 手动触发）
        TruncRateReportTool(),
    ):
        registry.register(tool)

    if app_ref is not None:
        from .subagent_tool import SubAgentTool
        registry.register(SubAgentTool(app_ref))

    # [WGH-SUPERTOOLS 2026-10-13] WGH 超级工具：零散小工具整合为高能力复合工具。
    # 注册进 registry 后主链（cognitive.py 经 self.tools.list_tools()）立即可见可调；
    # 不改变既有工具接口与行为（仅新增注册项）。风险归类见 risk_guard.classify_risk。
    # [WGH-GENERAL 2026-10-23] 新增 WGHSwitchTool（功能开关）与
    # WGHScriptTool（沙箱脚本管理），WGH 通用化对话指令经注册表亦可调用。
    # [WGH-NETWEAVE 2026-10-23] 新增 WGHNetWeaveTool（Handwired 逻辑编织）。
    from .wgh_super_tools import (WGHDoTool, WGHDocDoctorTool, WGHOrganizeTool,
                                  WGHReportTool, WGHScriptTool, WGHSwitchTool)
    # [TOOL-SLIM 2026-11-05 方案甲] WGHNetWeaveTool（wgh_net_weave）不再注册；
    # 类定义保留在 wgh_super_tools.py 中，回滚时恢复 import 与注册项即可。
    for _wgh_super in (WGHDoTool(registry), WGHReportTool(registry),
                       WGHDocDoctorTool(registry), WGHOrganizeTool(registry),
                       WGHSwitchTool(registry), WGHScriptTool(registry)):
        registry.register(_wgh_super)
    # [WGH-FAILOVER 2026-10-29] 通道切换决策器 + 自主修复补丁通道（零准入集合）。
    # 只挡系统级红线 + 快照看门狗 + 审计；供 WGH 闭环自主修复与跨通道切换使用。
    try:
        from ..evolution.wgh_failover import WGH_CHANNEL_TOOL_CLASSES
        for _failover_cls in WGH_CHANNEL_TOOL_CLASSES:
            _instance = _failover_cls()
            if hasattr(_instance, "run"):
                registry.register(_instance)
    except Exception:  # noqa: BLE001  fail-safe：不影响既有工具注册
        pass

    # [A-SELECTOR 2026-10-07] 意识熵驱动规律式选型器：默认关（FORMULA_SELECTOR_ENABLED=False），
    # 关闭时不注册、不 import 该模块，/api/tools 清单与默认工具链行为逐位不变。
    # 开启方式：config.FORMULA_SELECTOR_ENABLED = True（或运行期内存态置 True）后重建注册表。
    try:
        from .. import config as _sel_cfg
        if bool(getattr(_sel_cfg, "FORMULA_SELECTOR_ENABLED", False)):
            from .formula_selector import FormulaSelectorTool
            registry.register(FormulaSelectorTool())
    except Exception:  # noqa: BLE001
        # 任何异常都不得影响既有工具注册结果（fail-safe：等价于关闭）
        pass

    # [DYNAMIC-IFACE 2026-10-11] 挂载内置基线元数据（51 工具；不改 schema 与调用链）
    try:
        _attach_builtin_metadata(registry)
    except Exception:  # noqa: BLE001
        logger.exception("内置基线元数据挂载失败（不影响工具注册）")

    # [零静态准入名单 2026-11-05] 真实行为推导：把内置基线里 risk_level /
    # readonly 的 None 占位替换为按工具源码 AST 推导出的真实值（能力位、
    # 写盘作用域、执行作用域一并落元数据）。推导失败的工具保持 None，准入
    # 侧按 fail-closed 处理，不用任何静态名单兜底。
    try:
        from ..security import tool_behavior as _tb
        _derived = _tb.enrich_registry(registry)
        logger.info("工具行为推导完成：%d 个工具的 risk_level/readonly 已落真实值", _derived)
    except Exception:  # noqa: BLE001
        logger.exception("工具行为推导失败（不阻断注册；准入判定将对不可推导工具拒绝）")

    global _LAST_BUILT_REGISTRY
    _LAST_BUILT_REGISTRY = registry
    try:
        from ..security import remote_guard as _rg
        _rg.clear_admission_cache()
    except Exception:  # noqa: BLE001
        pass
    return registry
