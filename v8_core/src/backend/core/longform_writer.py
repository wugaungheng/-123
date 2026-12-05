# -*- coding: utf-8 -*-
"""长文生成达标管线（2026-09-16，缺陷3「长文只写 2000 多字 / 落盘大纲占位」根因修复）。

真实运行验收证据（新实例 PID 30280，2026-09-15 23:26 启动）：
- 要求"约 5000 字"，最终落盘 temp\\ai_2026_article.md 仅 577 字节 / 235 字符，
  正文是"（正文约5000字…）"式大纲占位，并非被截断；
- 中间草稿 ai_trends_2026.md 2487 中文字、article_2026_ai_trends.md 2498 中文字，
  同样不足目标；
- app.log 23:35:29「API 生成完成: deepseek-chat | 2048 tokens, finish=length」与
  core/self_healing.adaptive_settings 中"AGITATED 状态把 max_tokens 压到 2048"
  完全对应（验收时 S_c=0.5669/AGITATED）：高熵态下单次输出预算被压到 2048 token
  （≈1000 中文字），模型只能给大纲/占位；而 _heal_truncated_reply 只在 finish=length
  或形貌残缺时介入，对 finish=stop 的大纲占位零触发；
- verify_artifact 只校验"存在 + 非空"，导致 577 字节占位文件被判 all_passed=true。

本模块用**硬性分段生成**确定性完成长文（不依赖单次生成能否写完整篇）：
1. 解析目标字数 / 输出路径（纯函数，可单测）；
2. 生成章节大纲（失败回落通用分段标题）；
3. 逐段真实生成并**追加落盘**，单段预算按目标字数换算（min_tokens 抬升，
   不再被高熵自适应压缩到 2048）；
4. 逐段做占位/省略检测 → 命中即丢弃重生成；单段被顶断（finish=length）→ 接着写补齐；
5. 全文累计字数未达标 → 继续补写新段落，直到达标或触达安全阀（段数/时长）；
6. 收尾调用 verify_artifact(type=file, min_chars=目标字数, forbid_placeholder=True)
   做客观核验，把真实字数与占位检测结果写进返回值 / 交接报告。

禁止行为：不写死正文、不绕过真实 LLM 生成、不用固定字符串伪造续写。
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from typing import Any, Optional

from .. import config
from ..tools.text_metrics import count_text, detect_placeholder, unrendered_placeholder_reason
__all__ = ["parse_goal_chars", "parse_longform_request", "resolve_output_path", "plan_segments", "LongformWriter", "run_longform"]

logger = logging.getLogger("ire_agi.longform")

# ---------------- 意图解析（纯函数） ----------------

_GOAL_RE = re.compile(r"(\d{3,6})\s*(?:字|字符|words?)", re.IGNORECASE)
_WAN_RE = re.compile(r"([0-9]+|[一二三四五六七八九十两])\s*万字")
_CN_DIGIT = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6,
             "七": 7, "八": 8, "九": 9, "十": 10}
_WRITE_VERB_RE = re.compile(r"写|撰写|创作|生成|输出|起草|拟一份|拟一篇|来一篇|来一份|整理成|做成|扩写|续写")
_LONG_NOUN_RE = re.compile(r"文章|长文|长篇|报告|论文|方案|文稿|稿件|白皮书|手册|指南|小说|故事|调研|综述|总结")
_OUTLINE_ONLY_RE = re.compile(r"大纲|提纲|框架|目录|思路|要点|结构就行|只要结构")
_PATH_RE = re.compile(
    r"[A-Za-z]:[\\/][^\s\"'<>|,;，。；、]*?\.(?:md|txt|html?|rst|tex)"
    r"|(?:temp|temp_?output|outputs?|docs?|documents|reports?|workspace|runtime|assets)"
    r"[\\/][^\s\"'<>|,;，。；、]*?\.(?:md|txt|html?|rst|tex)",
    re.IGNORECASE,
)
# 任意带扩展名的路径：用于识别"用户要求写到代码/二进制文件"→ 长文管线不收编（交回原链路）
_ANY_PATH_RE = re.compile(
    r"[A-Za-z]:[\\/][^\s\"'<>|,;，。；、]*\.[A-Za-z0-9]{1,6}"
    r"|[\w\u4e00-\u9fff\-]{1,60}\.(?:py|js|json|csv|xlsx|docx|pptx|pdf|exe|zip"
    r"|png|jpe?g|gif|bmp|webp|sh|bat|cmd|ps1|html?)",
    re.IGNORECASE,
)
# 需要拒收的输出路径：代码/二进制等非文本载体
_NON_TEXT_EXT = (".py", ".js", ".exe", ".png", ".jpg", ".jpeg", ".gif", ".zip", ".xlsx", ".docx", ".pptx", ".pdf")
# 编程/脚本类载体词：命中且无"文章类"名词时，说明用户要的是代码不是长文。
# 真实验收里「帮我写一个 python 脚本，读取 5000 字的配置文件」仅凭"写 + 5000 字"
# 就会被误路由进长文管线（主题会变成"python 脚本 读取 的配置文件"），必须拦掉。
_CODE_TASK_RE = re.compile(
    r"python|java|javascript|typescript|golang|rust|c\+\+|c#|php|ruby|bash|shell|powershell|"
    r"脚本|代码|函数|程序|模块|接口|爬虫|正则|表达式|配置文件|单元测试|命令行|类库|sdk|api",
    re.IGNORECASE)
# 文章类名词：出现即认为用户确实在要一篇（长）文章，代码词不构成拒收理由
_ARTICLE_NOUN_RE = re.compile(
    r"文章|长文|长篇|文稿|稿件|文案|报告|论文|白皮书|手册|指南|方案|综述|调研|总结|纪要"
    r"|策划|教程|讲义|讲稿|课程|说明文|介绍")


def parse_goal_chars(text: str) -> int:
    """解析用户要求的目标字数；解析不到返回 0。"""
    s = text or ""
    m = _WAN_RE.search(s)
    if m:
        raw = m.group(1)
        n = int(raw) if raw.isdigit() else _CN_DIGIT.get(raw, 1)
        return int(n) * 10000
    if re.search(r"万字|一万字", s):
        # 只说"万字"未给数量词：按一万字处理（用户原话即"要求万字/5000字"）
        return 10000
    m = _GOAL_RE.search(s)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return 0
    if re.search(r"长文|长篇|万字", s):
        return int(getattr(config, "LONGFORM_DEFAULT_GOAL_CHARS", 5000) or 5000)
    return 0


def _slugify(text: str, max_len: int = 24) -> str:
    """从主题文本生成安全文件名片段（保留中文）。"""
    s = re.sub(r"[\\/:*?\"<>|\s]+", "_", (text or "").strip())
    s = re.sub(r"_+", "_", s).strip("_")
    return (s[:max_len] or "longform")


def parse_longform_request(text: str, default_dir: str) -> Optional[dict[str, Any]]:
    """识别"写 N 字长文"类请求。

    命中条件：含写作动词 + （目标字数 ≥ LONGFORM_MIN_GOAL_CHARS 或 含长文/长篇/万字）。
    未命中返回 None（保持普通对话/任务闭环原有路由，零回归）。
    """
    s = (text or "").strip()
    if not s or not _WRITE_VERB_RE.search(s):
        return None
    if _OUTLINE_ONLY_RE.search(s):
        return None  # 用户只要大纲/提纲，不走长文正文管线
    goal = parse_goal_chars(s)
    min_goal = int(getattr(config, "LONGFORM_MIN_GOAL_CHARS", 1000) or 1000)
    if goal < min_goal:
        return None
    # 代码/脚本类任务（无文章类名词）→ 不是长文写作，交回原链路（如"写个 python 脚本"）
    if _CODE_TASK_RE.search(s) and not _ARTICLE_NOUN_RE.search(s):
        return None
    # 用户显式要求写到代码/数据/二进制文件 → 不是长文写作场景，交回原链路
    for _ap in _ANY_PATH_RE.findall(s):
        _ext = os.path.splitext(_ap)[1].lower()
        if _ext in _NON_TEXT_EXT or _ext in (".json", ".csv", ".tsv", ".db", ".bin", ".svg"):
            return None
    # 输出路径：用户显式给出优先；否则落到项目 temp 目录
    m = _PATH_RE.search(s)
    if m:
        raw_path = m.group(0)
    else:
        raw_path = ""
    if raw_path and raw_path.lower().endswith(_NON_TEXT_EXT):
        return None
    # D3-O1 修复：字面路径解析（相对 "output/x.md" 不再落到 temp\output\x.md）
    _resolved = resolve_output_path(raw_path, s, default_dir)
    out = _resolved["path"]
    return {
        "goal_chars": int(goal),
        "topic": _topic_from(s),
        "output_path": out,
        "output_path_source": _resolved.get("source", ""),
        "raw": s,
    }


# ---------------------------------------------------------------------------
# D3-O1 修复（2026-09-23）：输出路径解析 —— 尊重任务字面路径
#
# 旧行为：用户显式给出的**相对路径**一律拼到 default_dir（=PROJECT_ROOT/temp）下，
# 于是任务写「写入 output/longform_4.md」实际落到 temp\output\longform_4.md
# （P1–P4 一致复现）。本函数把"字面路径"解析为绝对落盘路径，规则：
#   ① 绝对路径 → 原样使用（用户显式指定，行为不变）；
#   ② 相对路径且首段是工程一级目录（或在工程根真实存在的同名目录）
#      → 以 PROJECT_ROOT 为基准，落盘位置与任务字面路径一致；
#   ③ 相对路径但首段目录不存在 → 回退 default_dir（旧行为，不凭空造目录层级）；
#   ④ 无显式文件名、但任务给了"写到 X 目录"提示 → PROJECT_ROOT/X/<slug>_<ts>.md；
#   ⑤ 其余 → default_dir/<slug>_<ts>.md（旧行为）。
# ---------------------------------------------------------------------------
_DIR_HINT_RE = re.compile(
    r"(?:写入|写到|保存到?|存到?|输出到?|落到?|放到|放在|生成到|写进)"
    r"\s*[「\"'《]?([A-Za-z0-9_\-./\\\u4e00-\u9fff]{1,40}?)[」\"'》]?\s*"
    r"(?:目录|文件夹中?|下|里|内)")
# 工程一级目录允许清单（相对路径首段命中其一即认作"工程根下的字面路径"）
_KNOWN_ROOT_DIRS = ("output", "outputs", "temp", "logs", "runtime", "data", "docs",
                    "documents", "reports", "backup", "workspace", "dist", "assets")


def _root_dir() -> str:
    return str(getattr(config, "PROJECT_ROOT", ".") or ".")


def _first_segment(raw_path: str) -> str:
    s = str(raw_path or "").replace("\\", "/").strip().strip("/")
    return s.split("/")[0] if s else ""


def _segment_is_root_dir(seg: str) -> bool:
    s = (seg or "").strip()
    if not s:
        return False
    if s.lower() in {d.lower() for d in _KNOWN_ROOT_DIRS}:
        return True
    try:
        return os.path.isdir(os.path.join(_root_dir(), s))
    except Exception:  # noqa: BLE001
        return False


def resolve_output_path(raw_path: str, text: str, default_dir: str) -> dict[str, str]:
    """解析输出落盘路径；返回 {"path", "source"}。"""
    root = _root_dir()
    raw = str(raw_path or "").strip()
    if raw:
        out = raw.replace("/", os.sep)
        if os.path.isabs(out):
            return {"path": os.path.normpath(out), "source": "explicit_abs"}
        _first = _first_segment(raw)
        if os.sep in out and _segment_is_root_dir(_first):
            cand = os.path.normpath(os.path.join(root, out))
            # 防御：解析结果必须仍在工程内（不允许借相对路径跳出工程）
            try:
                if os.path.commonpath([os.path.abspath(cand), os.path.abspath(root)]) \
                        == os.path.abspath(root):
                    return {"path": cand, "source": "root_relative"}
            except Exception:  # noqa: BLE001
                pass
        return {"path": os.path.normpath(os.path.join(default_dir, out)),
                "source": "default_relative"}
    # 无显式文件名：看有没有"写到 X 目录"的目录提示
    try:
        m = _DIR_HINT_RE.search(text or "")
    except Exception:  # noqa: BLE001
        m = None
    if m:
        _d = str(m.group(1) or "").strip().strip("/\\")
        if _d and _segment_is_root_dir(_first_segment(_d)) and os.sep not in _d \
                and "/" not in _d:
            return {"path": os.path.join(root, _d, _auto_name(text)),
                    "source": "dir_hint"}
    return {"path": os.path.join(default_dir, _auto_name(text)), "source": "default_dir"}


def _auto_name(text: str) -> str:
    return f"{_slugify(_topic_from(text))}_{time.strftime('%Y%m%d_%H%M%S')}.md"


# 标题残句清理（D3-O3）：长文标题混入任务残句/指令尾词
# 真实验收证据：temp\继续_论文任务_…_20260923_195240.md 的 H1 为
#   "# 继续 论文任务 这张图的曲线形状在“模仿”星系旋转曲线 但纵轴量级彻底崩溃…现我需要你 整理好相"
# —— 既有"继续/论文任务"这类任务残句前缀，又有被截断的"现我需要你 整理好相"尾句。
_TITLE_NOISE_RE = re.compile(
    r"(分章节写完为止|写完为止|不要停|停在等待|等待态|请继续|继续推进|"
    r"继续论文任务|继续任务|论文任务|剩余部分|未核验|交付审计|核验证据|"
    r"自动续跑|兜底提示|预算耗尽|接续写|按上述要求|照此继续|继续写下去|"
    r"然后|接着|并且?|同时|另外|写入|保存到?|输出到?|生成到|放到|放在|存到?|写到)")
# 整句级噪声：命中即视为"元话语/指令句"，整句丢弃（而不是只删词留下后缀）
_TITLE_CLAUSE_NOISE_RE = re.compile(
    r"我需要你|需要你|现在我需要|请你|麻烦你|帮我|给我|整理好|处理好|做好|做一下|"
    r"完成它|继续|接续")
_TITLE_LEAD_RE = re.compile(r"^(?:现在|接下来|然后|接着|请你?|麻烦|帮我|给我|先|再|继续)+")
# 中段元话语截断点（保留其前面的正文描述）
_TITLE_CUT_RE = re.compile(r"(?:现在|现)?\s*我?\s*需要你|请你|麻烦你|帮我|给我|整理好相关")
# 文件名/标题尾部的时间戳残渣（如 _20260923_195240）
_TS_TAIL_RE = re.compile(r"[_\-\s]*20\d{6}([_\-\s]?\d{2,6})?\s*$")
# 句首残留虚词（"1500字的桌面整理报告" 剥掉数字后剩 "的桌面整理报告"）
_TITLE_LEAD_PARTICLE_RE = re.compile(r"^(?:的|了|地|得)+")
# 书名号内标题（"主题是《桌面文件归档的三个原则》" → 取书名号内）
_TITLE_BOOK_INNER_RE = re.compile(r"[《【]([^》】\n]{2,60})[》】]")
# 标题标签前缀（"说明文/文章/主题是/题目是/一篇" 等描述词，非标题实体）
_TITLE_LABEL_PREFIX_RE = re.compile(
    r"^(?:一篇|一个|一段|一则|一份|说明文|议论文|记叙文|散文|作文|文章|文档|"
    r"主题|题目|标题|名为|题为)(?:是|叫|为|:|：|的|\s)*")
# 代码围栏块：段正文里的 ``` 代码示例中 {{ }} 属合法语法，占位判定需先屏蔽
_CODE_FENCE_RE = re.compile(r"```.*?```", re.S)


def _mask_code_fences(s: str) -> str:
    """把 Markdown 代码围栏块替换为等长空白，做占位判定时例外代码示例。"""
    return _CODE_FENCE_RE.sub(lambda m: " " * len(m.group(0)), s or "")


def _segment_placeholder_reason(text: str) -> str:
    """段级占位判定（D3 补口）：老口径 detect_placeholder + 未渲染槽位 {{...}}。

    真实缺陷：模型把 `{{vision_understand_result}}` 当正文返回时，仅用 detect_placeholder
    检测不到 → 静默落盘；此处补上 text_metrics 的统一槽位判定（长正文里的单个示例变量
    仍放行，只有"占位符即实质内容"才判命中）。
    """
    r = detect_placeholder(text)
    if r:
        return r
    return unrendered_placeholder_reason(_mask_code_fences(text))


def _clean_topic(s: str, max_len: int = 60) -> str:
    """清洗主题/标题：剥离指令尾词与残句，避免标题被任务残句污染。"""
    t = str(s or "").strip()
    if not t:
        return ""
    # 防御：标题里不该出现落盘路径（真实验收曾在标题/文件名里混入 output/xxx.md）
    t = _PATH_RE.sub(" ", t)
    # 仅当整串就是《…》/"…"包裹的标题时才取引号内内容；否则只去引号字符
    # （旧逻辑会把强调引号 "模仿" 当成整篇标题，导致标题退化成两个字）
    m = re.fullmatch(r"\s*[《【\"“]([^》】\"”\n]{2,40})[》】\"”]\s*", t)
    if m:
        t = m.group(1)
    else:
        # D3-O3 强化：句中出现《…》时优先取书名号内内容（真实场景："写一篇1200字的说明文，
        # 主题是《桌面文件归档的三个原则》" 应得 "桌面文件归档的三个原则"）
        _bm = _TITLE_BOOK_INNER_RE.search(t)
        if _bm and len(_bm.group(1).strip()) >= 3:
            t = _bm.group(1).strip()
        else:
            t = re.sub(r"[《》【】\"“”]", "", t)
    # 整句丢弃"元话语/指令句"（多句时才丢，避免把唯一内容丢空）
    parts = [p.strip() for p in re.split(r"[。！？；;!?\n]+", t) if p.strip()]
    if len(parts) > 1:
        kept = [p for p in parts if not _TITLE_CLAUSE_NOISE_RE.search(p)]
        if kept:
            t = " ".join(kept)
    # 中段出现"…现我需要你整理好…"这类元话语指令 → 从该处截断，只保留前面的正文描述
    # （仅截断中段：起始处的"请/帮我/给我"属正常请求前缀，交给句首剥离处理）
    for _cm in _TITLE_CUT_RE.finditer(t):
        if _cm.start() >= 2:
            t = t[:_cm.start()]
            break
    t = _TITLE_NOISE_RE.sub(" ", t)
    t = _TS_TAIL_RE.sub(" ", t)
    # 反复剥离句首残留动词/元话语
    for _ in range(6):
        nxt = _TITLE_LEAD_RE.sub("", t, count=1)
        if nxt == t:
            break
        t = nxt
    t = t.replace("_", " ")
    t = re.sub(r"[，。,.、；;：:！!？?\s]+", " ", t).strip()
    # 收敛被截断的尾巴（如"…现 我 你 整理好相"→去掉悬空单字/连接词）
    t = re.sub(r"(\s+(?:的|了|和|与|及|并|就|都|现|我|你|它|他|她|需|要))+$", " ", t).strip()
    t = re.sub(r"[\s\-—~]+$", "", t).strip()
    # D3-O3 强化：剥掉句首残留虚词（"1500字的桌面整理报告"→"的桌面整理报告"→"桌面整理报告"）
    for _ in range(3):
        nxt = _TITLE_LEAD_PARTICLE_RE.sub("", t, count=1).lstrip(" ，,、：:；;")
        if nxt == t:
            break
        t = nxt
    # D3-O3 强化：剥掉标题标签前缀（"说明文 主题是桌面文件归档的三个原则"→"桌面文件归档的三个原则"）
    for _ in range(4):
        nxt = _TITLE_LABEL_PREFIX_RE.sub("", t, count=1).lstrip(" ，,、：:；;")
        if nxt == t:
            break
        t = nxt
    return t[:max_len].strip()


def _topic_from(text: str) -> str:
    """从请求中提取主题描述（去掉动词/字数/路径等噪声）。"""
    s = text or ""
    s = _PATH_RE.sub(" ", s)
    s = re.sub(r"(?:保存|存|写到|放在|输出到|生成到)\s*(?:到|至)?\s*", " ", s)
    s = re.sub(r"(?:约|大约|不少于|至少|要求)\s*\d{3,6}\s*(?:字|字符)", " ", s)
    s = re.sub(r"\d{3,6}\s*(?:字|字符)", " ", s)
    s = re.sub(r"(?:帮我|请|麻烦|给我|来|写|撰写|创作|生成|输出|起草|一篇|一份|一个)", " ", s)
    s = re.sub(r"[，。,.、；;：:\s]+", " ", s).strip()
    # 剥离"的/关于/讲讲"式前缀与"的文章/长文/正文"式后缀（真实验收里曾生成
    # "的关于2026年人工智能发展趋势的文章_时间戳.md" 这类冗余文件名）
    s = re.sub(r"^(?:的|关于|有关于|讲讲|说说|谈谈|聊聊|讲|谈|聊)+", "", s).strip()
    s = re.sub(r"(?:的)?(?:文章|长文|长篇|文稿|稿件|正文|内容|文字|报告|论文|白皮书"
               r"|手册|指南|方案|综述|调研|总结)$", "", s).strip()
    # D3-O3 修复：标题/主题再清洗（剥离指令尾词与任务残句，如"…分章节写完为止"）
    return _clean_topic(s) or "长文"


def plan_segments(goal_chars: int, seg_chars: int) -> int:
    """按单段目标字数计算需要的段数（至少 1 段）。"""
    seg = max(int(seg_chars or 1), 200)
    return max(1, int(math.ceil(max(int(goal_chars), 1) / seg)))


# ---------------- 分段生成管线 ----------------

_WRITER_SYSTEM = (
    "你是一名严谨的中文长文写作专家。写作要求：\n"
    "1. 直接输出正文本身，禁止输出任何寒暄、说明、元信息或对写作过程的解释；\n"
    "2. 严禁输出「（正文约N字）」「此处省略」「篇幅所限」等占位或省略标记，"
    "严禁只给章节标题/大纲敷衍了事；\n"
    "3. 内容要具体、有信息量（事实、数据、机制、案例、对比、影响），不要空话套话；\n"
    "4. 严格按系统给定的部分范围写作，不越界写其它部分，不重复已写内容。"
)


def _extract_json_array(text: str) -> list:
    s = text or ""
    start = s.find("[")
    end = s.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(s[start:end + 1])
    except Exception:  # noqa: BLE001
        return []
    return data if isinstance(data, list) else []


class LongformWriter:
    """硬性分段生成长文的执行器；host 为 CognitiveCore 实例（需 _generate_with_healing / tools）。"""

    def __init__(self, host: Any) -> None:
        self.host = host

    # ---- 对外主入口 ----
    def run(self, req: dict[str, Any]) -> dict[str, Any]:
        goal = int(req.get("goal_chars") or 0)
        # D3-O3 修复：标题净化（避免"…分章节写完为止"这类任务残句混进文章标题）
        topic = _clean_topic(str(req.get("topic") or "长文")) or "长文"
        path = str(req.get("output_path") or "")
        seg_chars = int(getattr(config, "LONGFORM_SEG_CHARS", 800) or 800)
        overspan = float(getattr(config, "LONGFORM_OVERSPAN_RATIO", 1.06) or 1.06)
        gen_goal = int(goal * overspan)
        max_rounds = int(getattr(config, "LONGFORM_MAX_ROUNDS", 60) or 60)
        max_seconds = float(getattr(config, "LONGFORM_MAX_SECONDS", 1800) or 1800)
        ph_retry = int(getattr(config, "LONGFORM_PLACEHOLDER_RETRY", 2) or 2)

        t0 = time.time()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        backup_path = self._backup_existing(path)
        # 供 artifact_verify 策略识别"本轮长文产物"：核验必须带字数下限 + 占位拒绝
        try:
            setattr(self.host, "_longform_goal_chars", goal)
            setattr(self.host, "_longform_paths", {path})
        except Exception:  # noqa: BLE001
            pass

        outline = self._generate_outline(topic, gen_goal, seg_chars, max_rounds)
        # 传给模型看的"共约 N 部分"用计划段数（不是安全阀上限），否则模型会按 60 段
        # 摊薄每段篇幅（真实验收里每段仅 200~400 字即为该诱因之一）
        plan_total = min(plan_segments(gen_goal, seg_chars), max_rounds)
        self._open_file(path, topic)

        stats = {"segments": 0, "rounds": 0, "placeholder_retries": 0,
                 "truncation_resumes": 0, "short_resumes": 0, "skipped": 0}
        written = ""
        idx = 0
        title = outline[0] if outline else "第一部分"
        no_progress = 0
        while (count_text(written)["count"] < gen_goal
               and stats["segments"] < max_rounds
               and (time.time() - t0) < max_seconds):
            if self._cancelled():
                logger.info("长文管线收到用户停止信号，提前收尾")
                break
            i = stats["segments"] + 1
            if idx < len(outline):
                title = outline[idx]
            else:
                title = f"第{i}部分（续写）"
            idx += 1
            target_chars = min(seg_chars, max(200, gen_goal - count_text(written)["count"]))
            body, info = self._write_segment(
                topic=topic, path=path, title=title, index=i, total=plan_total,
                target_chars=target_chars, written=written, ph_retry=ph_retry)
            stats["placeholder_retries"] += info.get("placeholder_retries", 0)
            stats["truncation_resumes"] += info.get("truncation_resumes", 0)
            stats["short_resumes"] += info.get("short_resumes", 0)
            stats["segments"] += 1
            stats["rounds"] += 1
            if not body:
                stats["skipped"] += 1
                no_progress += 1
                if no_progress >= 3:
                    logger.warning("长文管线连续 %d 段无产出，触发安全阀停止", no_progress)
                    break
                continue
            no_progress = 0
            written += body
            logger.info("长文分段进度：第 %d 段《%s》+%d 字，累计 %d 字 / 目标 %d 字",
                        i, title, count_text(body)["count"],
                        count_text(written)["count"], goal)

        m = count_text(written)
        verify = self._verify(path, goal)
        ok = bool(verify.get("ok")) and m["count"] >= goal
        return {
            "ok": ok,
            "path": path,
            "goal_chars": goal,
            "chars": m["count"],
            "cjk": m["cjk"],
            "words": m["words"],
            "total_chars": m["total"],
            "rounds": stats["rounds"],
            "segments": stats["segments"],
            "placeholder_retries": stats["placeholder_retries"],
            "truncation_resumes": stats["truncation_resumes"],
            "short_resumes": stats["short_resumes"],
            "skipped_segments": stats["skipped"],
            "elapsed_s": round(time.time() - t0, 1),
            "verify": verify,
            "backup_path": backup_path,
            "title": topic,
        }

    # ---- 内部实现 ----
    def _cancelled(self) -> bool:
        evt = getattr(self.host, "cancel_event", None)
        try:
            return bool(evt is not None and evt.is_set())
        except Exception:  # noqa: BLE001
            return False

    def _backup_existing(self, path: str) -> str:
        """目标文件已存在时，先留一份 .bak_时间戳 备份再覆盖（可逆优先）。"""
        try:
            if path and os.path.isfile(path) and os.path.getsize(path) > 0:
                bak = f"{path}.bak_{time.strftime('%Y%m%d_%H%M%S')}"
                with open(path, "rb") as src, open(bak, "wb") as dst:
                    dst.write(src.read())
                logger.info("长文目标已存在，已备份原文件: %s", bak)
                return bak
        except Exception as exc:  # noqa: BLE001
            logger.warning("长文目标备份失败（继续覆盖）: %s", exc)
        return ""

    def _call_llm(self, prompt: str, min_tokens: int) -> tuple[str, str]:
        """真实调用 LLM；min_tokens 抬高输出预算（避免被高熵自适应压到 2048）。"""
        res = self.host._generate_with_healing(  # noqa: SLF001 —— 复用主链生成+失败自愈
            prompt=prompt,
            system_prompt=_WRITER_SYSTEM,
            history=[],
            get_logprobs=False,
            token_boost=1.0,
            min_tokens=int(min_tokens),
        )
        text = str(getattr(res, "text", "") or "").strip()
        finish = str(getattr(res, "finish_reason", "") or "")
        return text, finish

    def _seg_token_budget(self, target_chars: int) -> int:
        per_char = float(getattr(config, "LONGFORM_TOKENS_PER_CHAR", 2) or 2)
        cap = int(getattr(config, "LONGFORM_SEG_TOKEN_CAP", 8192) or 8192)
        return int(min(cap, target_chars * per_char + 512))

    def _generate_outline(self, topic: str, gen_goal: int, seg_chars: int,
                          max_rounds: int) -> list[str]:
        n = min(plan_segments(gen_goal, seg_chars), max_rounds)
        prompt = (
            f"请为文章《{topic}》设计 {n} 个递进式的章节标题，覆盖该主题的主要方面。\n"
            f"只输出一个 JSON 数组，形如 [\"标题1\", \"标题2\", ...]，共 {n} 项，"
            "每项不超过 18 个汉字，不要输出任何其它文字。"
        )
        try:
            text, _fin = self._call_llm(prompt, 1024)
            _raw = [str(t).strip() for t in _extract_json_array(text)]
            # D3-O3 修复：大纲标题同样净化，剔除纯指令残句/空标题
            titles = [_clean_topic(t, 24) for t in _raw]
            titles = [t for t in titles if len(t) >= 2]
            if len(titles) >= max(2, n // 3):
                return titles[:max_rounds]
        except Exception as exc:  # noqa: BLE001
            logger.warning("长文大纲生成失败，回落通用分段标题: %s", exc)
        return [f"第{i}部分" for i in range(1, n + 1)]

    def _open_file(self, path: str, topic: str) -> None:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(f"# {_clean_topic(topic) or '长文'}\n")

    def _append(self, path: str, title: str, body: str) -> bool:
        _t = _clean_topic(str(title or "").lstrip("#").strip(), 30) or "正文"
        # D3 补口：段正文落盘前的最后一道内容真实性闸门（长文走的是直写磁盘，
        # 不经过 ToolRegistry.call，故这里必须就地判一次，避免占位符静默落盘）
        _ph = _segment_placeholder_reason(body)
        if _ph:
            logger.warning("长文段落命中未渲染占位/省略内容，已阻止落盘：%s", _ph)
            return False
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"\n\n## {_t}\n\n{body.strip()}\n")
        return True

    def _write_segment(self, topic: str, path: str, title: str, index: int, total: int,
                       target_chars: int, written: str, ph_retry: int) -> tuple[str, dict[str, int]]:
        """生成单个段落并落盘；占位/顶断/提前收尾分别重生成与补齐。"""
        info = {"placeholder_retries": 0, "truncation_resumes": 0, "short_resumes": 0}
        tail = written[-400:] if written else ""
        for attempt in range(ph_retry + 1):
            prompt = self._segment_prompt(topic, title, index, total, target_chars, tail, attempt)
            text, finish = self._call_llm(prompt, self._seg_token_budget(target_chars))
            if not text:
                continue
            ph = _segment_placeholder_reason(text)
            if ph:
                info["placeholder_retries"] += 1
                logger.warning("长文第 %d 段命中占位内容（%s），丢弃重生成（第 %d 次）",
                               index, ph, attempt + 1)
                continue
            # 内容不足目标 90% → 补齐（两类都补，这正是"只写 2000 多字"的直接成因）：
            #   a) finish=length 顶断 → 从断点接着写；
            #   b) finish=stop 但模型提前收尾（根因 A：模型主动省略）→ 明确告知字数差距后补写。
            resume = 0
            while count_text(text)["count"] < int(target_chars * 0.9) and resume < 2:
                got = count_text(text)["count"]
                hard = finish.lower() in ("length", "max_tokens", "max_output_tokens")
                cont_prompt = self._continue_prompt(
                    topic, title, index, target_chars, got, text, hard)
                more, finish = self._call_llm(
                    cont_prompt, self._seg_token_budget(max(200, target_chars - got)))
                if not more or _segment_placeholder_reason(more):
                    break
                _before = count_text(text)["count"]
                text = text + "\n" + more
                if count_text(text)["count"] <= _before:
                    break  # 无实际增量，避免空转
                resume += 1
                if hard:
                    info["truncation_resumes"] += 1
                else:
                    info["short_resumes"] += 1
            if not self._append(path, title, text):
                info["placeholder_retries"] += 1
                continue
            return text, info
        return "", info

    @staticmethod
    def _continue_prompt(topic: str, title: str, index: int, target_chars: int,
                         got: int, text: str, hard_truncation: bool) -> str:
        """补齐提示词：区分"被顶断"与"提前结束但内容过简"两种成因。"""
        head = f"以下是文章《{topic}》第 {index} 部分《{title}》已写出的内容结尾：\n\n{text[-300:]}\n\n"
        if hard_truncation:
            return (head + f"上面这段在第 {index} 部分中途被输出长度上限截断了，"
                    f"当前仅 {got} 字（本部分目标约 {target_chars} 字）。"
                    "请直接从断点继续接着写，只输出接着写的内容本身，不要重复已有内容，"
                    "不要任何解释或占位标记。")
        return (head + f"这段文字是第 {index} 部分的正文，但只写出了 {got} 字，"
                f"远少于本部分要求的约 {target_chars} 字（属于提前收尾、内容过于简略）。\n"
                f"请沿着上面的结尾继续把这一部分写足写实，补到约 {target_chars} 字："
                "补充具体细节（机制、事实、数据、案例、对比、影响），"
                "只输出接着写的内容本身，不要重复已有内容，不要输出大纲式罗列、"
                "不要出现「省略」「约N字」等占位描述或写作说明。")

    @staticmethod
    def _segment_prompt(topic: str, title: str, index: int, total: int,
                        target_chars: int, tail: str, attempt: int) -> str:
        extra = ("\n注意：上一次输出被判定为占位/省略内容，这次必须输出完整的实质正文，"
                 "严禁任何省略标记。" if attempt else "")
        ctx = (f"\n\n【前文结尾（仅供衔接，禁止重复）】\n{tail}" if tail else "")
        return (
            f"正在写作文章《{topic}》的第 {index} 部分（共约 {total} 部分）。\n"
            f"本部分标题：{title}\n"
            f"本部分目标：约 {target_chars} 字中文正文（不少于 {int(target_chars * 0.85)} 字）。\n"
            "硬性要求：只写本部分正文；内容具体充实（机制、事实、数据、案例、影响分析）；"
            "不得输出大纲式罗列、不得出现「省略」「约N字」等占位描述、不得输出写作说明。"
            f"{extra}{ctx}"
        )

    def _verify(self, path: str, goal: int) -> dict[str, Any]:
        """客观核验落盘产物（真实字数 + 占位检测）。"""
        try:
            v = self.host.tools.call("verify_artifact", {
                "type": "file", "path": path,
                "min_chars": int(goal), "forbid_placeholder": True,
            })
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        return v.get("result", {}) if isinstance(v.get("result"), dict) else v


def run_longform(host: Any, req: dict[str, Any]) -> dict[str, Any]:
    """便捷入口：按解析结果执行长文管线。"""
    return LongformWriter(host).run(req)
