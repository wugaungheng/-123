# -*- coding: utf-8 -*-
"""文本计量与占位内容识别（2026-09-16 缺陷3 长文不达标修复）。

被两处复用，保证"字数口径"唯一：
- backend/tools/verify_artifact.py 的 type=file 核验（min_chars / forbid_placeholder）；
- backend/core/longform_writer.py 的分段生成累计与达标判定。

口径定义（与用户口语"多少字"一致）：
- 中文字数 = CJK 汉字/中文标点外的汉字字符数（[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]）；
- 西文词数 = 连续英文字母串或数字串按 1 词计；
- count = 中文字数 + 西文词数（长文达标判定用它）。
"""

from __future__ import annotations

import os
import re
__all__ = ["find_unrendered_placeholders", "effective_text_chars", "unrendered_placeholder_reason", "instruction_stub_reason", "content_truth_reason", "count_text", "detect_placeholder"]

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_WORD_RE = re.compile(r"[A-Za-z]+|\d+")

# 占位/省略特征（模型用大纲占位冒充正文的真实证据形态）
_PLACEHOLDER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("字数占位", re.compile(r"[（(【\[]\s*(?:正文|全文|以下|后续|内容)?\s*(?:约|共|计)?\s*\d{2,6}\s*字[^)）】\]]{0,24}[)）】\]]")),
    ("字数占位", re.compile(r"(?:正文|全文|以下|后续|内容)\s*(?:约|共|计)\s*\d{2,6}\s*字")),
    ("省略标记", re.compile(r"此处省略|以下省略|略去|省略\s*\d+\s*字|篇幅所限|受限于篇幅|限于篇幅|篇幅限制")),
    ("省略号占位", re.compile(r"(?:\.{12,}|…{4,})")),
    ("待补占位", re.compile(r"待补充|待续写|todo[:：]?\s*$|（\s*后续内容|（\s*下文略")),
)


# ---------------------------------------------------------------------------
# D3 修复（2026-09-23）：未渲染占位符 / 指令残句识别（单一判定口径，两处复用）
#
# 取证场景：output/p4_desk_report_4.md 仅 49 字节，正文是
# 「桌面内容概括：{{vision_understand_result}}」——模型把**未渲染的模板槽位**
# 直接落盘，而核验只查「存在 + 非空」即判通过 → 核验判定与真实产物不一致。
#
# 判定精度原则（避免误伤"合法代码/模板文本里的 {{ }}"，例如：
#   - Python/JS 里 str.format 的转义、Vue/JSX 模板、Jinja/Mustache 模板文件；
#   - 教程/文档里作为**语法示例**出现的 {{ }}）：
#     仅当占位符构成"文件实质内容"时才判命中：
#       ① 去掉占位符后的有效正文字数 < placeholder_only_max_effective_chars（默认 30）
#          → placeholder_only（D3 样本：剩「桌面内容概括」6 字）；
#       ② 不同占位符 >= 5 个 → placeholder_many（模板堆积，未渲染）；
#       ③ 不同占位符 >= 2 个且有效正文 < 200 字 → placeholder_multi_thin；
#     其余情况（长正文里的示例/语法讲解/代码转义）一律放行。
# ---------------------------------------------------------------------------
_UNRENDERED_PLACEHOLDER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("双花括号槽位", re.compile(r"\{\{\s*[A-Za-z_][\w.\- ]{0,60}?\s*\}\}")),
    ("模板表达式槽位", re.compile(r"\$\{\s*[A-Za-z_][\w.\- ]{0,60}?\s*\}")),
    ("模板标签槽位", re.compile(r"<[%?](?:=)?\s*[A-Za-z_][\w.\-]{0,60}\s*[%?]>")),
    ("双方括号槽位", re.compile(r"\[\[\s*[A-Za-z_][\w.\- ]{0,60}?\s*\]\]")),
    # FIX2（2026-09-25）：自然语言“系统填充 / 此处生成”型占位（评测实测取证）
    # ① MTC07 落盘 content.txt =「读取到的内容将在此处由系统自动填充」；
    # ② LTX06-08 落盘 =「（此处由模型生成不少于600字的详细中文说明…）」。
    # 旧口径只拦 {{槽位}} / 字数占位，上述两类指令残句直接落盘、判定为“已交付”。
    ("系统填充占位", re.compile(r"(?:将)?(?:在)?(?:此|该)处\s*(?:由\s*(?:系统|模型|LLM|AI|程序)\s*)?(?:自动)?\s*(?:填充|补全|生成|输出|写入)")),
    ("系统填充占位", re.compile(r"由\s*(?:系统|模型|LLM|AI|程序)\s*(?:自动)?\s*(?:填充|补全|生成|写入)")),
)

# 代码/模板类载体：这些扩展名里 {{ }} / ${} 属合法语法，占位符护栏一律不介入
PLACEHOLDER_EXCEPTED_EXTS: tuple[str, ...] = (
    ".py", ".pyw", ".pyi", ".ipynb", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx",
    ".vue", ".svelte", ".astro", ".html", ".htm", ".xhtml",
    ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
    ".sh", ".bash", ".zsh", ".ps1", ".bat", ".cmd", ".sql", ".xml", ".svg",
    ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".java", ".kt", ".go", ".rs",
    ".php", ".rb", ".swift", ".scala", ".lua", ".pl", ".r", ".jl", ".dart",
    ".j2", ".jinja", ".jinja2", ".tmpl", ".tpl", ".mustache", ".hbs", ".ejs",
    ".css", ".scss", ".less", ".map", ".lock", ".env", ".properties",
)

# 有效正文判定时忽略的装饰性字符（标签、标点、Markdown 符号）
_EFFECTIVE_NOISE_RE = re.compile(r"[\s:：,，.。、;；!！?？\-—_=+*#>|~^`'\"“”‘’()（）\[\]【】{}<>《》「」『』/\\]+")
# 指令残句特征（写文件时把"任务指令尾巴"当正文落盘）
_INSTRUCTION_STUB_RE = re.compile(
    r"(写完为止|为止|分章节写完|分章节|不要停|停在等待|等待态|请继续|继续推进|"
    r"剩余部分|未核验|交付审计|核验证据|自动续跑|兜底提示|预算耗尽|接续写|"
    r"按上述要求|照此继续|继续写下去)")
# 句末标点：有句末标点的短句更可能是人类正常笔记，不作为残句拦截
_SENTENCE_END_RE = re.compile(r"[。！？.!?…”」』]\s*$")


def find_unrendered_placeholders(text: str) -> list[str]:
    """返回文本中出现的未渲染占位符原文（去重、保序）。"""
    s = text or ""
    if not s:
        return []
    out: list[str] = []
    for _name, pat in _UNRENDERED_PLACEHOLDER_PATTERNS:
        for m in pat.finditer(s):
            tok = m.group(0)
            if tok not in out:
                out.append(tok)
    return out


def effective_text_chars(text: str) -> int:
    """去掉未渲染占位符与装饰性字符后的"有效正文字数"（中文按字、西文按词）。"""
    s = text or ""
    for _name, pat in _UNRENDERED_PLACEHOLDER_PATTERNS:
        s = pat.sub(" ", s)
    s = _EFFECTIVE_NOISE_RE.sub("", s)
    return count_text(s)["count"]


def unrendered_placeholder_reason(
        text: str, *, only_max_effective: int = 30,
        multi_max_effective: int = 200, many_distinct: int = 5) -> str:
    """未渲染占位符判定；命中返回原因，否则空串（高精度，宁可漏判不可误伤）。"""
    s = text or ""
    if not s.strip():
        return ""
    toks = find_unrendered_placeholders(s)
    if not toks:
        return ""
    eff = effective_text_chars(s)
    if eff < int(only_max_effective):
        return f"placeholder_only:{toks[0]}（有效正文仅 {eff} 字）"
    distinct = len(toks)
    if distinct >= int(many_distinct):
        return f"placeholder_many:{toks[0]} 等 {distinct} 个槽位未渲染"
    if distinct >= 2 and eff < int(multi_max_effective):
        return f"placeholder_multi_thin:{toks[0]} 等 {distinct} 个槽位，有效正文仅 {eff} 字"
    return ""


def instruction_stub_reason(text: str, *, max_chars: int = 120,
                            max_line_chars: int = 60,
                            max_lines: int = 3) -> str:
    """指令残句判定：极短、无文档结构、命中指令尾词且无句末标点 → 判为残句。

    取证场景：output/longform_3.md 全文仅 21 字节「分章节写完为止」。
    """
    s = (text or "").strip()
    if not s or len(s) > int(max_chars):
        return ""
    if re.search(r"(?m)^\s{0,3}#{1,6}\s+\S", s):      # 有 Markdown 标题结构 → 像文档
        return ""
    lines = [ln for ln in s.splitlines() if ln.strip()]
    if len(lines) > int(max_lines):
        return ""
    if max((len(ln) for ln in lines), default=0) > int(max_line_chars):
        return ""
    if _SENTENCE_END_RE.search(s):                    # 有句末标点 → 人类正常短句
        return ""
    m = _INSTRUCTION_STUB_RE.search(s)
    if not m:
        return ""
    return f"instruction_stub:{m.group(0)}"


def content_truth_reason(text: str, path: str = "") -> str:
    """交付物内容真实性判定（D3 统一口径）：未渲染占位符 / 指令残句。

    代码与模板类载体（PLACEHOLDER_EXCEPTED_EXTS）跳过占位符判定（{{ }} 属合法语法），
    但**始终**做指令残句判定（与载体无关：把任务残句当内容落盘在任何载体都是伪交付）。
    返回空串表示通过。
    """
    ext = os.path.splitext(str(path or ""))[1].lower()
    if ext not in PLACEHOLDER_EXCEPTED_EXTS:
        r = unrendered_placeholder_reason(text)
        if r:
            return r
    return instruction_stub_reason(text)


def count_text(text: str) -> dict[str, int]:
    """统计文本字数，返回 {cjk, words, total, count}。"""
    s = text or ""
    cjk = len(_CJK_RE.findall(s))
    words = len(_WORD_RE.findall(s))
    return {"cjk": cjk, "words": words, "total": len(s), "count": cjk + words}


def detect_placeholder(text: str) -> str:
    """检测文本是否为"大纲占位/省略"式内容，命中返回原因，否则返回空串。"""
    s = text or ""
    if not s.strip():
        return "空内容"
    for reason, pat in _PLACEHOLDER_PATTERNS:
        m = pat.search(s)
        if m:
            return f"{reason}: {m.group(0)[:40]}"
    return ""
