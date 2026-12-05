# cognitive_search.py —— P2-1 拆分产物（由 backend/core/cognitive.py 的 CognitiveCore 原样迁出方法体，
# 不改变业务逻辑；类属性与 __init__ 等仍留在薄壳核心类中）。
from __future__ import annotations

from .cognitive_utils import *  # noqa: F401,F403
__all__ = ["CognitiveSearchMixin"]


class CognitiveSearchMixin:
    def _try_web_direct(self, text: str) -> Optional[str]:
        """检测网址与搜索意图，强制走 open_url / web_search / web_fetch 工具。"""
        # 本轮直通层真实工具日志先清空，后续成功/失败调用均回填，
        # chat() 直通分支据此返回 tool_logs，前端可展示“调用工具”过程
        self._last_direct_tool_log = []
        if not text:
            return None
        url_m = re.search(r"(?:https?://|www\.)[^\s，。；、\"'）】]+", text, re.IGNORECASE)
        if url_m:
            # 写代码/脚本类任务（如“写爬虫脚本抓取URL”）不直通，交由 LLM 自主规划
            if re.search(r"(脚本|代码|程序|函数|类\b)", text):
                return None
            url = url_m.group(0).rstrip(".,;:!?）】")
            # 仅当用户显式要求"用浏览器打开"时才真的弹出浏览器窗口；
            # 其余 URL 意图一律走 web_fetch 抓正文——弹窗没有后续抓取/总结链路，
            # 对任务闭环毫无产出，属无效动作（2026-09 回归修复）。
            explicit_browser = re.search(
                r"(用浏览器|在浏览器|浏览器(?:里|中)?打开|打开浏览器|弹(?:出)?浏览器|browser)",
                text, re.IGNORECASE,
            )
            if not explicit_browser:
                try:
                    entry = self.tools.call("web_fetch", {"url": url})
                except Exception as exc:  # noqa: BLE001
                    logger.warning("强制抓取失败: %s", exc)
                    return None
                if not isinstance(entry, dict) or entry.get("status") != "ok":
                    logger.warning("强制抓取未成功: %s", entry)
                    return None
                self._last_direct_tool_log = [entry]
                result = entry.get("result") or {}
                content = str(result.get("content", "")).strip()
                if not content:
                    return None
                title = result.get("title", "")
                head = f"网页标题：{title}\n" if title else ""
                return f"{head}网页内容：\n{content}"
            try:
                entry = self.tools.call("open_url", {"url": url})
            except Exception as exc:  # noqa: BLE001
                logger.warning("强制打开网址失败: %s", exc)
                return None
            if not isinstance(entry, dict) or entry.get("status") != "ok":
                logger.warning("强制打开网址未成功: %s", entry)
                return None
            self._last_direct_tool_log = [entry]
            result = entry.get("result") or {}
            opened = result.get("url") or url
            return f"已打开网址：{opened}"
        # 续问抓取上轮搜索结果首条：用户已获取搜索结果，要求“抓取第一条/排名第一的正文”。
        # 此时不应把“搜索数据”里的“搜索”误当新搜索意图再次发起 web_search（答非所问），
        # 而应从对话历史上轮搜索结果块中提取第 1 条 URL 直接 web_fetch。
        # 但若文本包含显式新搜索指令（请用 web_search 搜索“…/先搜索/帮我搜索…），
        # 则属于“先搜索新话题再抓首条”的完整流程，仍走下方新搜索逻辑。
        if (re.search(r"(web_fetch|抓取|读取|打开|访问).{0,40}?(搜索结果|排名第\s*[一二1１]|"
                      r"第一条|首条|上面的|刚才|已获取|已经获取|第一\s*[条篇]|你搜索(?:到|出)?的)",
                      text, re.IGNORECASE)
                and not re.search(r"(?:请|用|先|帮我)\s*(?:web_search|搜索|搜一下|搜一搜|查一下|找一下)|"
                                  r"搜索\s*[“\"『「]", text, re.IGNORECASE)):
            fetch_url = self._find_last_search_first_url()
            if fetch_url:
                try:
                    entry = self.tools.call("web_fetch", {"url": fetch_url})
                except Exception as exc:  # noqa: BLE001
                    logger.warning("续问抓取失败: %s", exc)
                    return (f"抓取失败（{exc}）。请把文章网址直接发给我，我再试一次，"
                            "不会编造网页内容。")
                if not isinstance(entry, dict) or entry.get("status") != "ok":
                    logger.warning("续问抓取未成功: %s", entry)
                    return (f"抓取未成功：{str(entry)[:200]}。请把文章网址直接发给我，"
                            "我再试一次，不会编造网页内容。")
                self._last_direct_tool_log = [entry]
                result = entry.get("result") or {}
                content = str(result.get("content", "")).strip()
                if not content:
                    return f"该网页（{fetch_url}）没有抓到正文内容。"
                title = result.get("title", "")
                site = re.sub(r"^https?://([^/]+).*$", r"\1", fetch_url, flags=re.IGNORECASE)
                head = content[:800]
                reply = "已抓取你搜索结果中排名第一的文章正文开头段落：\n"
                reply += f"【网站】{site}\n"
                if title:
                    reply += f"【标题】{title}\n"
                reply += f"【正文开头】\n{head}"
                return reply
            # 没有可回溯的搜索结果上下文：既不再搜（避免答非所问），也不编造内容
            return ("我这边没有上一轮可回溯的搜索结果链接。请把要抓取文章的网址直接发给我，"
                    "我会立即抓取其正文；或者让我重新搜索后，我再抓取排名第一的正文。")

        # 意识熵理论训练协议/理论问答例外：含理论专有名词时不强制联网搜索，
        # 避免训练协议题目被“价格/新闻/攻略”等词误劫持为搜索
        if re.search(r"(意识熵|S_c|规律库|meta_rules|上位规律|武光衡)", text, re.IGNORECASE):
            return None
        # 搜索意图否定过滤：用户已禁止搜索/联网/外部资料/工具时，
        # 即便句子含“搜索/查/找”字眼（如“禁止调用任何搜索工具”）也不得强制联网，
        # 放行给主对话 LLM（纯文本护栏会兜底处理）处理。
        _neg_search_re = re.compile(
            r"(禁止|不要|不用|别|无需|停止|请勿|不许|勿|不得|严禁|不能|无法|别再)"
            r"[^。！？；;，]{0,10}?"
            r"(搜索|搜一下|搜搜|联网|上网|网络|查资料|外部资料|引用外部)",
            re.IGNORECASE,
        )
        if _neg_search_re.search(text):
            return None
        # ── 搜索意图感知层（V8.4：替代“关键词命中即搜索”的粗暴判定）──
        # 原则：只有用户显式表达“现在去查外部资料/最新资讯”时才强制联网；
        # 普通问答、分析追问、引用上文内容、复述/输出指令一律放行给主对话 LLM，
        # 由 LLM 结合上下文作答，避免“不经过思考就乱搜乱发”（2026-09 回归：
        # 用户要求分段输出时，把“搜索失败，未找到…”整句当搜索词，搜出
        # “失败(汉语词语)_百度百科”等词典内容直接贴出）。
        # 1) 任务/复述型指令例外：要求按格式输出文案、分段/补全刚才的话时，
        #    引号内文字是“待输出的内容”而非检索词，绝不可当搜索词。
        if re.search(
            r"(请严格|严格按|按这个|按以下|第一句|第二句|第三句|不要多写|只输出|请直接(?:回复|回答)|"
            r"请把刚才|刚才没说完|补全|分段输出|帮我输出|复述|重复一遍|念一遍|朗读|把刚才那|把上一句)",
            text,
        ):
            return None
        # 2) 上下文引用例外：引用上一轮搜索/抓取/聊天内容继续提问或分析时，
        #    搜索结果正文已在对话上下文里，应让 LLM 结合已有材料作答；
        #    除非句子本身携带“请/再/帮我/重新去搜索一个新话题”的显式新检索指令。
        if (re.search(
                r"(刚才|上一轮|上轮|上一条|前面|上面|之前|刚才抓取|刚才搜索|你搜索(?:到|出)?|"
                r"你抓取|你查到|你得到|上面提到|我们刚|你刚刚|刚才那些|刚才那个|你刚才|"
                r"根据你|基于你|按你)", text)
                and not re.search(
                    r"(?:请|帮我|再|重新|用|先|立刻|马上)\s*(?:用\s*)?(?:web_search|网络|联网)?\s*"
                    r"(搜索|搜|搜一下|查|查一下|查查|找|找一下|百度)|"
                    r"(?:搜索|搜一下|查找)\s*[“\"『「]",
                    text, re.IGNORECASE)):
            return None
        # 3) 强检索意图：命中明确“搜索/查询/查找”类动词或明确资讯词（最新消息/热榜/
        #    热搜/查新闻/查天气等）才强制联网。原宽泛词表里的“为什么/什么情况/怎么回事/
        #    发生了什么/怎么了/哪里/在哪/攻略/教程/价格/报价/排名/新闻/资讯”等疑问词与
        #    领域词在普通对话、分析追问、引用复述中高频出现，一律不再作为联网触发依据。
        _web_trigger = (
            re.search(
                r"(?:搜索|搜一下|搜搜|搜一搜|查一下|帮我查|查查|查找|百度一下|查资料|找资料|"
                r"帮我找|找找|找一下|查一查|搜搜看|查查看|查新闻|查天气|搜新闻|查报|"
                r"帮我搜|请搜|去搜|上网查|网上查|网上找|查查看|最新消息|热榜|热搜|"
                r"搜一下|搜搜|帮我查一下|给我搜|查新闻|查天气)",
                text,
            )
            or (
                # 资讯类宽泛问句（无检索动词但有明确资讯意图）：
                # “今天有什么新闻”“AI 最新进展有哪些”这类才视为资讯检索；
                # 单独出现“新闻/资讯”名词（如“新闻里说/这新闻是假的”）不算。
                re.search(r"(新闻|资讯|要闻|热点|头条|快讯|趋势报告|排行榜|最新进展|新消息)", text)
                and re.search(r"(有什么|有哪些|是啥|是哪些|是什么|啥|哪些|怎么样|如何|吗|呢|"
                              r"最新|最近|今天|今日|昨天|昨日|本周|本月|近期|今年)", text)
                and not re.search(r"[A-Za-z0-9]", text)
            )
        )
        # A1 修复（2026-10-10）：本地对象排除词补全——命中日志/技能库/记忆/知识库/
        # 本地文档等"本地对象"时绝不触发联网搜索直通（原表只有文件/目录/桌面等物理词，
        # "搜索最近五天的日志""读取技能库"会被 _web_trigger 强联网抢占主链）。
        if _web_trigger and not re.search(
                r"(文件|目录|文件夹|本地|桌面|磁盘|图片|视频|软件|进程|设备|回收站|注册表|"
                r"日志|log|技能库|技能|记忆|知识库|本地文档|evolution)", text, re.IGNORECASE):
            # P9 结构化任务前缀分流：命中【任务：…】/移植/实现/验证/重构到某子系统等
            # 强任务形态时，用户要的是"做一件事"而非"查资料"，return None 放行
            # _run_task_workflow 任务闭环，不进搜索直通层（叠加在现有例外之上，不删旧逻辑）。
            if self._SEARCH_TASK_PREFIX_RE.search(text):
                return None
            # 搜索词抽取：克隆 V7 _extract_search_query
            # （动词切片+去请求语+去时间词，替代旧的多轮正则剥离，避免“还有/最近”等脏词残留）
            # 口语新闻问句且无具体话题（不含字母数字）时直接归一为时间要闻
            if (re.search(r"(新闻|要闻|资讯|头条|大事|热点|热榜)", text)
                    and re.search(r"(有什么|有哪些|重点|重大|大事|热点|热门|发生|什么|啥|哪些)", text)
                    and not re.search(r"[A-Za-z0-9]", text)):
                time_word = "昨日" if re.search(r"(昨天|昨日|前天)", text) else "今日"
                q = time_word + "要闻"
            else:
                q = extract_search_query(text)
            if not q or len(q) < 2:
                q = text.strip()
            # 2026-09-15 修复（"联网搜索暂时不可用"误报根因）：抽取/回退结果为纯
            # 触发词（"帮我搜""搜索一下"）时，说明用户没给出任何检索目标——此时
            # 绝不调用搜索工具（旧行为把触发词本身当搜索词透传，Bing 判为词典
            # 查询被过滤 → 三层链全空 → 误报"联网搜索暂时不可用（搜索词：帮我搜）"），
            # 直接引导用户补充检索目标。
            if not q or len(q) < 2 or is_pure_search_trigger(q):
                return ("请告诉我要搜索的具体内容或关键词（例如：帮我搜「XXX 最新进展」），"
                        "我再去联网检索。")
            q = re.sub(r"\s+", " ", q).strip(" \t，。！？?!;；、:：")
            if len(q) >= 2 and not is_pure_search_trigger(q):
                entry = None
                # V8.5 停止键：进入搜索链前先检查取消信号，已置位直接中止
                self._raise_if_cancel_requested()
                # P9 搜索规划层优先：LLM 识别任务核心 → 拆解结构化子查询 → 多路合并检索。
                # 任何环节失败/空结果一律静默回退下方 P7 智能分派 → RESEARCHER → 旧 web_search 链。
                if bool(getattr(config, "SEARCH_PLAN_ENABLED", True)):
                    try:
                        entry = self._plan_search_task(q)
                    except Exception as exc:  # noqa: BLE001
                        if isinstance(exc, RuntimeError) and "生成已由用户停止" in str(exc):
                            raise
                        logger.warning("搜索规划层异常，回退 P7 智能分派链: %s", exc)
                        entry = None
                    self._raise_if_cancel_requested()
                # P7 智能搜索接线：SEARCH_MULTI_ENABLED 为真时强检索优先走智能搜索子系统，
                # 按意图分派 search_news / search_deep / search_multi；分派异常或空结果
                # 一律降级回旧 web_search 单点通道兜底（接口零删除零回归）。
                if bool(getattr(config, "SEARCH_MULTI_ENABLED", True)):
                    # P7 修复四：每次智能搜索前清空降级标注（避免跨次残留）
                    self._last_smart_degrade_note = ""
                    try:
                        entry = self._direct_smart_search(q)
                    except Exception as exc:  # noqa: BLE001
                        if isinstance(exc, RuntimeError) and "生成已由用户停止" in str(exc):
                            raise
                        logger.warning("智能搜索分派异常，降级旧通道: %s", exc)
                        entry = None
                    self._raise_if_cancel_requested()
                if not isinstance(entry, dict) or entry.get("status") != "ok":
                    # P7 修复四：智能搜索失败 → 先委派 RESEARCHER 子代理（新搜索子系统）增强；
                    # 委派受保护（超时/失败/不可用一律返回 None 静默），随后才回退旧 web_search 单点兜底。
                    if self._RESEARCH_BOOST_ENABLED:
                        try:
                            boosted = self._boost_by_researcher(q)
                            if isinstance(boosted, dict) and boosted.get("status") == "ok":
                                entry = boosted
                        except Exception as _be:  # noqa: BLE001
                            if isinstance(_be, RuntimeError) and "生成已由用户停止" in str(_be):
                                raise
                            logger.warning("research boost skipped: %s", _be)
                        self._raise_if_cancel_requested()
                    if not isinstance(entry, dict) or entry.get("status") != "ok":
                        try:
                            entry = self.tools.call("web_search", {"query": q})
                            # P7 修复四：降级链透明化——智能搜索判空降级到旧通道时，
                            # 把降级标注写入 result.note，随结果展示给用户，避免误判。
                            if (isinstance(entry, dict) and entry.get("status") == "ok"
                                    and getattr(self, "_last_smart_degrade_note", "")):
                                _r = entry.setdefault("result", {})
                                _r["note"] = self._last_smart_degrade_note
                        except Exception as exc:  # noqa: BLE001
                            if isinstance(exc, RuntimeError) and "生成已由用户停止" in str(exc):
                                raise
                            logger.warning("强制搜索失败: %s", exc)
                        self._raise_if_cancel_requested()
                if not isinstance(entry, dict) or entry.get("status") != "ok":
                    logger.warning("强制搜索未成功: %s", entry)
                    # 失败场景也回填工具日志，前端展示“web_search → err”，
                    # 避免失败提示被误认为“预设残留直出”
                    if isinstance(entry, dict):
                        self._last_direct_tool_log = [entry]
                    # P3-3 失败自动降级：联网搜索失败时先查本机记忆库，
                    # 命中则给出可参考的本地资料（标注非实时联网结果）
                    local = self._related_memory_block(q)
                    if local:
                        return (
                            f"联网搜索暂时不可用（搜索词：{q}）。"
                            "已降级为本机记忆库检索，以下内容来自本机、非实时联网结果，"
                            "仅供参考；未编造任何联网搜索结果。\n"
                            + local.strip()
                        )
                    # 克隆 V7 反幻觉约束：工具失败时如实报告，绝不放行 LLM 编造结果
                    return (
                        f"联网搜索暂时不可用（搜索词：{q}）。"
                        "我未编造任何搜索结果，请稍后重试或换个说法。"
                    )
                self._last_direct_tool_log = [entry]
                result = entry.get("result") or {}
                results = result.get("results") or []
                if not results:
                    # 克隆 V7 反幻觉约束：空结果如实说明，禁止假装搜到内容
                    note = result.get("note", "")
                    # P3-3 失败自动降级：引擎返回空结果时先查本机记忆库
                    local = self._related_memory_block(q)
                    if local:
                        return (
                            f"联网搜索“{q}”未返回有效结果"
                            + (f"（{note}）" if note else "")
                            + "。已降级为本机记忆库检索，以下内容来自本机、非实时联网结果，"
                              "仅供参考；未编造任何内容。\n"
                            + local.strip()
                        )
                    return (
                        f"联网搜索“{q}”未返回有效结果"
                        + (f"（{note}）" if note else "")
                        + "。未编造任何内容，可换关键词或稍后重试。"
                    )
                engine = result.get("engine", "")
                # 对齐 V7：只标注真实引擎，不再宣称“近30天时效过滤”
                # （Bing qft 仅为请求参数，结果未必真按 30 天过滤，标注反而制造误导）
                marks = [engine] if engine else []
                hidden_concept = result.get("hidden_concept", 0)
                if hidden_concept:
                    marks.append(f"已剔除 {hidden_concept} 条概念科普类")
                # 每次直通搜索都带“本次实时抓取时刻”：同一关键词不同时刻重问，
                # 时间戳必然不同，可直接证明回答是当场联网搜到的，而非缓存/日志直出
                fetched_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time()))
                time_mark = "时效模式(已过滤旧闻)" if result.get("time_filtered") else ""
                parts = [m for m in marks if m]
                if time_mark:
                    parts.append(time_mark)
                # P7 修复四：降级链透明化——智能搜索判空降级后，旧通道兜底成功的结果
                # 也标注降级原因（note 由兜底调用方写入 result.note）
                degrade_note = result.get("note", "")
                if degrade_note:
                    parts.append(degrade_note)
                head = (
                    f"【联网搜索 · {fetched_at}】搜索“{result.get('query', q)}”"
                    f"共 {len(results)} 条结果"
                    + (f"（{'｜'.join(parts)}）：" if parts else "：")
                )
                lines = [head]
                for i, r in enumerate(results, 1):
                    title = r.get("title", "")
                    source = r.get("source", "")
                    date_txt = r.get("date") or ""
                    title_extra = (
                        (f"〔{source}〕" if source else "")
                        + (f"〔{date_txt}〕" if date_txt else "")
                    )
                    lines.append(f"{i}. {title}{title_extra}")
                    snippet = re.sub(
                        r"^\s*(?:\d{4}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*[日号]?\s*[·•]?\s*",
                        "",
                        r.get("snippet", ""),
                    )
                    if snippet:
                        lines.append(f"   {snippet[:80]}")
                    lines.append(f"   {r.get('url', '')}")
                block = "\n".join(lines)
                # 自动抓取的首条正文：时效类查询优先提炼“带时间锚点”的新闻条目，
                # 让回复呈现的是“此刻抓取到的实时动态”，而不是整页滚动文本——
                # 整页贴正文（如 AITNT 当日滚动页）观感像日志缓存且长而重复
                detail = result.get("detail", "")
                if detail and result.get("time_filtered"):
                    live_items, live_has_anchor = self._extract_live_news_items(detail)
                    if live_items:
                        brief = "\n".join(
                            f"▸ {s[:160]}{'…' if len(s) > 160 else ''}"
                            for s in live_items[:8]
                        )
                        if live_has_anchor:
                            block += (
                                "\n\n---- 本次抓取到的实时动态（带时间锚点，来自首条来源，如实转述）----\n"
                                + brief
                            )
                        else:
                            block += (
                                "\n\n---- 首条来源当日滚动页资讯（源站未标注单条时间，按页面顺序，如实转述）----\n"
                                + brief
                            )
                    elif self._looks_like_news_text(detail):
                        block += "\n\n---- 以下为首条结果正文（真实抓取）----\n" + detail[:1200]
                    # 非新闻正文（广告/导航页）：不贴正文，避免把口号行当资讯
                elif detail:
                    block += "\n\n---- 以下为首条结果正文（真实抓取）----\n" + detail[:800]
                # P9 结果默认强制综合：不再依赖“总结/摘要”字样，搜索返回后默认交给
                # LLM 生成带真实来源的要点总结；无 LLM 时 _summarize_web_search 首行
                # 守卫（self.llm is None → return None）兜底回退直贴真实条目列表。
                summary = self._summarize_web_search(text, block)
                if summary:
                    return summary
                return block
        return None

    @staticmethod
    def _filter_fresh_news(
        results: list[dict], hours: int = 24
    ) -> tuple[list[dict], dict]:
        """修复① 24h 时效过滤（日期粒度 %Y-%m-%d）：

        - 日期为今天/昨天的条目 → fresh（时效内，前置）；
        - 日期更早的旧闻 → stale（剔除）；
        - 无时间戳条目 → nodate（保留但降权排后，避免时效 query 空转）。
        返回 (过滤后列表, 统计 dict)。
        """
        import datetime as _dt
        today = _dt.date.today()
        threshold = today - _dt.timedelta(days=1)  # 昨天（含）以内视为 24h 内
        fresh: list[dict] = []
        stale: list[dict] = []
        nodate: list[dict] = []
        for r in results:
            d = str(r.get("date") or "").strip()
            if not d:
                nodate.append(r)
                continue
            try:
                d_obj = _dt.datetime.strptime(d[:10], "%Y-%m-%d").date()
            except Exception:  # noqa: BLE001  无法解析视为无时间戳
                nodate.append(r)
                continue
            if d_obj >= threshold:
                fresh.append(r)
            else:
                stale.append(r)
        kept = fresh + nodate
        return kept, {
            "fresh": len(fresh),
            "stale_filtered": len(stale),
            "no_date": len(nodate),
        }

    def _direct_smart_search(self, q: str) -> Optional[dict]:
        """P7 智能搜索接线：按意图分派 search_news / search_deep / search_multi。

        返回归一化为 web_search 同构结构（status+result.results），供 _try_web_direct
        既有拼装/反幻觉/记忆降级逻辑复用，接口零改动。
        返回 None 表示智能搜索未命中 / 空结果 / 异常，由调用方降级旧 web_search 单点通道。
        """
        # 修复①（2026-09-15）时效路由：命中时效词（今天/今日/当天/最新/刚刚/now 等）
        # 或新闻意图词时强制优先走 search_news 新闻源，避免时效 query 落入通用聚合。
        if self._FRESH_QUERY_RE.search(q) or self._SMART_NEWS_INTENT_RE.search(q):
            tool_name = "search_news"
            call_args: dict[str, Any] = {"query": q, "max_results": 12}
        elif self._SMART_DEEP_INTENT_RE.search(q):
            tool_name = "search_deep"
            call_args = {"query": q, "max_rounds": 1}
        else:
            tool_name = "search_multi"
            call_args = {"query": q, "max_results": 10}
        try:
            res = self.tools.call(tool_name, call_args)
        except Exception as exc:  # noqa: BLE001
            logger.warning("智能搜索 %s 异常: %s", tool_name, exc)
            self._last_smart_degrade_note = (
                "智能搜索降级：实时源调用异常，已回退基础搜索")
            return None
        if not isinstance(res, dict) or res.get("status") != "ok":
            logger.warning("智能搜索 %s 未成功: %s", tool_name, res)
            self._last_smart_degrade_note = (
                "智能搜索降级：实时源未返回有效结果，已回退基础搜索")
            return None
        # 归一化为 web_search 同构结构；空结果同样返回 None 触发降级，杜绝假装搜到内容
        fresh_stats: dict = {"fresh": 0, "stale_filtered": 0, "no_date": 0}
        if tool_name == "search_news":
            items = res.get("articles") or []
            if not items:
                # P7 修复四：降级链透明化——记录降级原因，供旧通道兜底后随结果展示
                self._last_smart_degrade_note = (
                    "智能搜索降级：实时新闻源不可达，已回退基础搜索")
                return None
            results = [{
                "title": it.get("title", ""), "url": it.get("url", ""),
                "snippet": it.get("snippet", ""), "date": it.get("date", ""),
                "source": it.get("source", ""),
            } for it in items]
            # 修复① 24h freshness 过滤：仅保留今天/昨天的时效条目，
            # 更早旧闻剔除；无时间戳条目保留但降权排后（避免时效 query 空转）。
            results, fresh_stats = self._filter_fresh_news(results)
            if not results:
                self._last_smart_degrade_note = (
                    "智能搜索降级：实时新闻源无可信时效条目，已回退基础搜索")
                return None
        elif tool_name == "search_deep":
            sources = res.get("sources") or []
            if not sources and not (res.get("found") or 0):
                self._last_smart_degrade_note = (
                    "智能搜索降级：深度检索未返回有效结果，已回退基础搜索")
                return None
            results = [{
                "title": s.get("title", ""), "url": s.get("url", ""),
                "snippet": (
                    f"来源 {s.get('engine','')} / 可信度 {s.get('credible_score',0)}"
                    f" / 交叉命中 {s.get('cross_hits',0)}"
                ),
                "source": s.get("engine", ""),
            } for s in sources]
            rp = res.get("report_path")
            if rp:
                results.append({
                    "title": "深度检索报告已落盘",
                    "url": rp,
                    "snippet": (
                        f"共 {res.get('found',0)} 条原始结果；子题："
                        f"{'｜'.join(res.get('sub_topics') or [])}"
                    ),
                    "source": "search_deep",
                })
        else:  # search_multi
            items = res.get("results") or []
            if not items:
                self._last_smart_degrade_note = (
                    "智能搜索降级：多引擎聚合未返回有效结果，已回退基础搜索")
                return None
            results = [{
                "title": r.get("title", ""), "url": r.get("url", ""),
                "snippet": r.get("snippet", ""), "date": r.get("date", ""),
                "source": r.get("source") or r.get("engine", ""),
            } for r in items]
        # 2026-09-15 修复（触发词透传后的"假成功"）：工具返回 status=ok 但条目全是
        # 空壳（无 url 且无有效标题，历史坑：纠偏文本污染被当成搜索结果）时，
        # 视为无效结果不进成功分支——避免把空命中喂给生成层、再误报搜索不可用。
        results = [r for r in results
                   if str(r.get("url") or "").strip()
                   or len(str(r.get("title") or "").strip()) >= 2]
        if not results:
            self._last_smart_degrade_note = (
                "智能搜索降级：命中结果均为空条目（无有效标题/链接），已回退基础搜索")
            logger.warning("智能搜索 %s 返回 ok 但无有效条目，视为无效", tool_name)
            return None
        return {
            "status": "ok",
            "result": {
                "query": res.get("query") or q,
                "engine": tool_name,  # 前端可据此展示“真实命中的智能搜索工具”
                "results": results,
                "note": "",
                # 修复①：时效过滤标记与统计，_try_web_direct 据此展示
                # “时效模式(已过滤旧闻)”并支撑生成层时效兜底口径。
                "time_filtered": bool(fresh_stats.get("stale_filtered", 0)),
                "fresh_stats": fresh_stats,
            },
        }

    def _plan_search_task(self, q: str) -> Optional[dict]:
        """P9 搜索规划层：LLM 识别任务核心 → 拆解子目标 → 生成结构化子查询 → 多路合并检索。

        返回与 _direct_smart_search 同构的 {"status","result"}（status=ok 时才视为成功）；
        任何环节失败（开关关闭 / 无 LLM / 生成异常 / 解析失败 / 检索全空）一律返回 None，
        由调用方静默回退原 P7 智能分派 → RESEARCHER → 旧 web_search 链（接口零回归）。
        """
        if not bool(getattr(config, "SEARCH_PLAN_ENABLED", True)):
            return None
        if getattr(self, "llm", None) is None:
            return None
        try:
            resp = self.llm.generate(
                prompt=(
                    "你是搜索任务规划器。用户提出一次联网检索请求，请先识别其任务核心，"
                    "再把它拆解为最多 3 个互补的结构化子查询（覆盖不同子目标/角度），"
                    "供多源检索合并。\n"
                    "严格只输出 JSON 数组，每项 {\"query\":\"子查询词\", \"intent\":\"意图说明\"}；"
                    "禁止输出 JSON 之外的任何文字、解释或 Markdown 围栏。\n"
                    f"检索请求：{q}"
                ),
                system_prompt=self.build_system_prompt(user_text=q),
                history=[],
                temperature=0.2,
                max_tokens=512,
                get_logprobs=False,
            )
            text = (getattr(resp, "text", None) or "").strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning("搜索规划层 LLM 生成失败: %s", exc)
            return None
        sub_queries = self._parse_search_sub_queries(text)
        if not sub_queries:
            return None
        merged: list[dict] = []
        seen_urls: set[str] = set()
        max_total = max(1, int(getattr(config, "SEARCH_PLAN_MAX_RESULTS", 12)))
        for item in sub_queries:
            sub_q = str(item.get("query", "")).strip()
            if not sub_q:
                continue
            try:
                res = self._direct_smart_search(sub_q)
            except Exception as exc:  # noqa: BLE001
                logger.warning("搜索规划层子查询检索异常 %r: %s", sub_q, exc)
                res = None
            if not isinstance(res, dict) or res.get("status") != "ok":
                continue
            for r in ((res.get("result") or {}).get("results") or []):
                url = r.get("url", "")
                if url and url in seen_urls:
                    continue
                if url:
                    seen_urls.add(url)
                merged.append(r)
                if len(merged) >= max_total:
                    break
            if len(merged) >= max_total:
                break
        if not merged:
            return None
        return {
            "status": "ok",
            "result": {
                "query": q,
                "engine": "search_plan",  # 前端可据此展示“搜索规划层多路合并”来源
                "results": merged,
                "note": "",
            },
        }

    @staticmethod
    def _parse_search_sub_queries(text: str) -> list[dict]:
        """解析规划层 LLM 输出的子查询（容忍 JSON 数组 / 纯文本行两种形态）。

        返回 [{"query","intent"}]；解析不出任何子查询返回空列表（调用方回退 P7 链）。
        """
        if not text:
            return []
        text = text.strip()
        candidates: list[str] = [text]
        fm = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
        if fm:
            candidates.insert(0, fm.group(1).strip())
        for cand in candidates:
            try:
                parsed = json.loads(cand)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(parsed, list):
                out: list[dict] = []
                for it in parsed:
                    if not isinstance(it, dict):
                        continue
                    sq = str(it.get("query", "")).strip()
                    if sq:
                        out.append({"query": sq,
                                    "intent": str(it.get("intent", "")).strip()})
                return out[:6] if out else []
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        lines = [re.sub(r"^[\d一二三四五六]+\s*[.、)）]\s*", "", ln) for ln in lines]
        out = []
        seen: set[str] = set()
        for ln in lines:
            ln = ln.strip(" \t-–—*·、\"'“”‘’「」『』")
            if not ln or len(ln) < 2 or ln.lower().startswith("json"):
                continue
            if ln in seen:
                continue
            seen.add(ln)
            out.append({"query": ln, "intent": ""})
            if len(out) >= 6:
                break
        return out

    def _semantic_extract_search_query(self, user_text: str) -> Optional[str]:
        """P9 语义抽词：LLM 从整句提取核心检索短语（供 web_query.extract_search_query hook）。

        结构化任务前缀直接返回 None（放行调用方正则链路 / 不入搜索）；无 LLM 返回 None；
        LLM 抽取失败或结果非法返回 None —— 调用方一律回退原 V7 正则清洗，签名不变。
        """
        if not user_text:
            return None
        if self._SEARCH_TASK_PREFIX_RE.search(user_text):
            return None
        # A3 修复（2026-10-10）：本地对象词抽词拦截——读取/总结/分析/搜索日志、技能库、
        # 记忆、知识库、本地文档等本地对象时直接返回 None，禁止压成关键词送联网；
        # 回退正则链路后 web_query.extract_search_query 亦做同源拦截（双保险）。
        if re.search(r"(日志|log|技能库|技能|记忆|知识库|本地|本地文档|evolution)",
                     user_text, re.IGNORECASE):
            return None
        if getattr(self, "llm", None) is None:
            return None
        try:
            resp = self.llm.generate(
                prompt=(
                    "从用户检索句里抽出 1 个最核心的检索短语（主题词/实体，3~12 个中文词，"
                    "不换行、不加引号）。只输出短语本身，禁止输出任何解释、标点修饰或整句。\n"
                    f"用户检索句：{user_text}"
                ),
                system_prompt=self.build_system_prompt(user_text=user_text),
                history=[],
                temperature=0.1,
                max_tokens=64,
                get_logprobs=False,
            )
            phrase = (getattr(resp, "text", None) or "").strip()
        except Exception as exc:  # noqa: BLE001
            # V8.5 停止键：取消异常必须向上传播，禁止吞掉后继续走搜索降级链。
            # 仅当存在 cancel_event（API/远程模式）时传播；本地模式无事件行为不变。
            _ce = getattr(self, "cancel_event", None)
            if _ce is not None and (
                    _ce.is_set() or
                    (isinstance(exc, RuntimeError) and "生成已由用户停止" in str(exc))):
                raise
            logger.warning("语义抽词失败: %s", exc)
            return None
        phrase = re.sub(r"[\"'“”‘’「」『』`]", "", phrase)
        phrase = re.sub(r"[\n\r]+", " ", phrase).strip(" \t，。！？?!;；、:：")
        if len(phrase) < 2 or len(phrase) > 60:
            return None
        return phrase

    def _boost_by_researcher(self, query: str) -> Optional[dict]:
        if not self._RESEARCH_BOOST_ENABLED:
            return None
        sub = self.tools.get("subagent") if self.tools else None
        mgr = getattr(sub, "mgr", None)
        if mgr is None:
            return None
        import threading
        box: dict[str, Optional[dict]] = {"entry": None}

        def _worker():
            try:
                # 延迟导入：与 AgentTeam 同一模块，避免顶层循环依赖
                from ..agents.subagent_manager import RESEARCHER_TOOLS
                name = "ResearcherBoost"
                mgr.create_agent(
                    name, description="智能搜索失败时的检索增强子代理（新搜索子系统）",
                    tools=list(RESEARCHER_TOOLS), permission_level="readonly",
                    context_window=4096,
                )
                task = (
                    f"联网检索：“{query}”。\n"
                    "优先使用 search_multi(聚合搜索) / search_news(新闻实时) / search_deep(深度搜索)；"
                    "若它们都不可用，再退回 web_search/web_fetch 兜底。\n"
                    "只输出一个 JSON 数组（不要输出任何解释、前言或代码块围栏），数组元素格式："
                    "{\"title\":\"标题\",\"url\":\"https://真实文章链接\",\"source\":\"来源名\","
                    "\"snippet\":\"一句话摘要\"}，最多 8 条。\n"
                    "若检索失败，只输出 [] 或如实一句话说明失败原因，绝不编造任何结果。"
                )
                resp = mgr.run_sync(name, task, timeout=self._RESEARCH_BOOST_TIMEOUT)
                resp = resp or {}
                text = (resp.get("response") or resp.get("result") or "").strip()
                # 纯失败汇报不作为成功 entry（仍走 web_search 兜底，避免把“检索失败”当结果直出）
                if not text or text[:10].startswith(
                        ("失败", "无法", "检索失败", "网络不可用", "超时", "出错", "抱歉")):
                    return
                # P7 修复一：严格校验——过滤纠偏类系统文本（“[系统指令]…/没有任何工具调用记录”等
                # 被子代理当结果直出的污染），要求结构化条目且含有效 url，有效条目数≥1 才算成功。
                entries = self._parse_researcher_boost(text)
                if not entries:
                    logger.warning("research boost 无有效条目（疑似纠偏文本污染），放弃增强")
                    return
                box["entry"] = {
                    "status": "ok",
                    "result": {
                        "query": query,
                        "engine": "researcher_boost",
                        "results": entries,
                    },
                }
                logger.info("research boost ok: query=%r valid=%d", query, len(entries))
            except Exception as exc:  # noqa: BLE001
                logger.warning("research boost worker failed: %s", exc)

        try:
            th = threading.Thread(target=_worker, name="research-boost", daemon=True)
            th.start()
            th.join(timeout=self._RESEARCH_BOOST_TIMEOUT + 2)
        except Exception as exc:  # noqa: BLE001
            logger.warning("research boost dispatch failed: %s", exc)
            box["entry"] = None
        return box["entry"]

    def _parse_researcher_boost(self, text: str) -> list[dict]:
        """解析 RESEARCHER 子代理增强检索结果：JSON 数组优先，行格式兜底。

        返回已剔除纠偏文本/无有效 url 的条目列表（title+url+source+snippet）；
        无任何有效条目时返回 []（调用方放弃增强、继续走旧 web_search 兜底）。
        """
        if not text:
            return []
        import json as _json
        entries: list[dict] = []
        cands: list[str] = []
        fm = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
        if fm:
            cands.append(fm.group(1).strip())
        am = re.search(r"(\[.*\])", text, re.S)
        if am:
            cands.append(am.group(1).strip())
        cands.append(text.strip())
        for cand in cands:
            try:
                data = _json.loads(cand)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(data, dict) and isinstance(data.get("results"), list):
                data = data["results"]
            if isinstance(data, list):
                entries = [it for it in data if isinstance(it, dict)]
                break
        if not entries:
            # 行格式兜底：标题｜来源｜URL｜摘要 或 标题 - URL - 摘要
            for ln in text.splitlines():
                ln = ln.strip(" \t-–—*·、\"'“”‘’「」『』")
                if not ln or len(ln) < 8:
                    continue
                url_m = re.search(r"(https?://[^\s|｜]+)", ln, re.IGNORECASE)
                if not url_m:
                    continue
                url = url_m.group(1).rstrip(".,;:!?）】)]}")
                head = ln[:url_m.start()].strip(" \t|｜-–—")
                tail = ln[url_m.end():].strip(" \t|｜-–—")
                title, source = head, ""
                for sep in ("｜", "|"):
                    if sep in head:
                        parts = [p.strip() for p in head.split(sep)]
                        title, source = parts[0], (parts[1] if len(parts) > 1 else "")
                        break
                entries.append({"title": title, "url": url,
                                "source": source, "snippet": tail})
        valid: list[dict] = []
        seen: set[str] = set()
        for it in entries:
            title = str(it.get("title") or "").strip()
            url = str(it.get("url") or "").strip()
            snippet = str(it.get("snippet") or it.get("summary") or "").strip()
            source = str(it.get("source") or "").strip()
            if not title or not url.lower().startswith(("http://", "https://")):
                continue
            if url in seen:
                continue
            if self._BOOST_JUNK_RE.search(title) or self._BOOST_JUNK_RE.search(snippet):
                continue
            seen.add(url)
            valid.append({
                "title": title[:200],
                "url": url[:500],
                "snippet": snippet[:300],
                "source": source[:80] or "researcher_boost",
            })
            if len(valid) >= 8:
                break
        return valid

    def _looks_like_news_text(self, detail: str) -> bool:
        """粗略判断抓取正文是否像“新闻/资讯页”而非广告导航页。

        广告导航页（如工具站首页）常见大量口号行但几乎无新闻动作词；
        新闻滚动页绝大多数资讯行都含发布/开源/融资等动词。命中率过低判定非新闻。
        """
        lines = [ln.strip() for ln in (detail or "").splitlines() if ln.strip()]
        if not lines:
            return False
        hits = sum(1 for ln in lines if self._INFO_VERB_RE.search(ln))
        return hits >= 2 and hits >= max(2, int(len(lines) * 0.25))

    def _extract_live_news_items(self, detail: str) -> tuple:
        """从抓取正文中提炼“实时新闻条目”，返回 (条目列表, 是否带时间锚)。

        时效类查询（新闻/资讯/进展等）的正文常是当日滚动页（AITNT/AIbase 等），
        整页贴出又长又重复，观感像日志缓存。逐级提取短条目：
        1) 按空行分段 → 2) 按句号切句 → 3) 按行切（过滤导航行），取滚动资讯行。
        均要求命中足够条才返回，否则返回 ([], False)（调用方回退为截断正文）。
        """
        text = (detail or "").strip()
        if not text:
            return [], False
        candidates = []
        for seg in re.split(r"\n\s*\n", text):
            seg = seg.strip()
            if len(seg) >= 12 and self._TIME_ANCHOR_RE.search(seg):
                candidates.append(seg)
        has_anchor = True
        if len(candidates) < 3:
            # 无空行分段的滚动页：按句号切句重试（保留含“信源/时间”的句子）
            candidates = [
                s.strip()
                for s in re.split(r"(?<=[。！？!?])", text)
                if s.strip() and len(s.strip()) >= 12 and self._TIME_ANCHOR_RE.search(s)
            ]
        if len(candidates) < 3:
            # 当日滚动页（如 AITNT）按行即一条资讯，但源站常不标单条时间：
            # 按行切 + 过滤导航/广告行 + 要求含资讯动词，作为“当日滚动资讯”条目
            has_anchor = False
            candidates = []
            for raw in text.splitlines():
                line = raw.strip()
                if len(line) < 40 or len(line) > 260:
                    continue
                if self._NAV_LINE_RE.search(line) or self._AD_LINE_RE.search(line):
                    continue
                if not self._INFO_VERB_RE.search(line):
                    continue
                candidates.append(line)
            if len(candidates) < 3:
                return [], False
        # 去重（滚动页常重复同一条资讯）；保留原始出现顺序
        seen, uniq = set(), []
        for s in candidates:
            key = s[:40]
            if key in seen:
                continue
            seen.add(key)
            uniq.append(s)
        return uniq[:10], has_anchor

    def _find_last_search_first_url(self) -> Optional[str]:
        """回溯 self.history 中最近一次搜索结果块，提取第 1 条结果的真实 URL。

        搜索结果块是 web.py WebSearchTool 返回的纯文本列表：
           搜索“...”共 N 条结果（Bing）：
           1. 标题〔source〕
              snippet
              https://real-url
           2. ...
        URL 行独立成行，因此取文本中第一个行首 http(s) 链接即为第 1 条结果 URL。
        """
        for msg in reversed(self.history):
            content = str(msg.get("content", ""))
            if msg.get("role") != "assistant":
                continue
            if "条结果" not in content and "共 " not in content:
                continue
            m = re.search(r"(?m)^\s*(https?://[^\s]+)", content)
            if m:
                return m.group(1).rstrip(".,;:!?）】\"'“”")
        return None

    def _summarize_web_search(self, user_text: str, search_block: str) -> Optional[str]:
        """基于真实搜索结果生成带反幻觉护栏的要点总结（克隆 V7 搜索总结逻辑）。

        仅允许引用 search_block 中真实出现的条目/链接；失败返回 None（上层回退直贴列表）。
        """
        if not hasattr(self, "llm") or self.llm is None:
            return None
        try:
            result = self.llm.generate(
                prompt=(
                    "请用简洁自然的中文回答用户的问题。\n"
                    "硬性规则：\n"
                    "1. 只能使用下方【实时搜索结果】里真实出现的条目、标题、来源与链接，"
                    "禁止编造任何不存在的条目、链接、发布日期、数据或事件；\n"
                    "2. 若搜索结果明显跑题或不足以回答，如实说明"
                    "“这次搜索没有找到与问题直接相关的内容”，不要将就条目硬答；\n"
                    "3. 组织成要点式总结而非逐条罗列，引用具体来源作支撑；\n"
                    "4. 严禁输出关于搜索机制/搜索过程本身的任何元评论"
                    "（如“这次搜索暴露了一个问题”“搜索结果显示”“搜索流程”等），"
                    "不要讨论工具、通道或失败，直接回答问题本身；\n"
                    "5. 若没有当日或直接相关条目，直接基于已有近期条目输出要点，"
                    "并用一句话说明时效限制"
                    "（如“以上为近期可查到的信息，可能未覆盖今日最新动态”）。\n"
                    f"用户问题：{user_text}\n\n【实时搜索结果】\n{search_block}"
                ),
                system_prompt=self.build_system_prompt(user_text=user_text),
                history=[],
                temperature=0.3,
                # P0-A1（2026-09-23）输出预算与后端 ctx 容量绑定：原硬编码 2048 会把
                # 长总结拦腰截断（≈1000 中文字）；改为 ctx 容量 − prompt 预留开销，
                # 下发后仍由 llm 的 _budgeted_num_predict / _fit_messages_to_ctx 兜底。
                max_tokens=min(int(self._settings.get("max_tokens", 4096)),
                               max(1024, int(getattr(config, "N_CTX", 8192) or 8192)
                                   - int(getattr(config, "OLLAMA_CTX_RESERVE_TOKENS", 512) or 512))),
                get_logprobs=False,
            )
            text = (result.text or "").strip()
            if len(text) < 5:
                return None
            # 附上真实条目清单，便于用户核对，防止总结被误认为凭空生成
            real_lines = [
                ln for ln in search_block.splitlines()
                if ln.strip() and not ln.startswith(("  ", "\t"))
            ]
            return text + "\n\n【本次搜索的真实条目】\n" + "\n".join(real_lines)
        except Exception as exc:  # noqa: BLE001
            logger.warning("搜索总结生成失败: %s", exc)
            return None

    def _try_embedded_plugin_direct(self, text: str) -> Optional[tuple[str, list[dict[str, Any]]]]:
        """嵌入式插件请求强制路由：命中代码/日志诊断意图时经 embedded_plugin 工具调用。

        返回 (回复文本, 工具日志)；未命中插件能力或调用失败时返回 None（放行给后续链路）。
        """
        if remote_guard is not None and remote_guard.is_remote():
            # 远程受限：嵌入式插件可深度触碰系统源码/日志，禁止远程直通
            return None
        if not text or len(text.strip()) < 2:
            return None
        if not self._EMBED_PLUGIN_RE.search(text):
            return None
        # P0 修复（2026-10-18）：含具体文件路径/扩展名的请求放行给真实文件工具链，
        # 禁止被嵌入式插件直通旁路劫持（本地评测：读取 logs\...\xxx.log 被误拦截
        # 成插件诊断秒回）。embedded_plugin 面向"诊断/探索"语义，用户给出具体
        # 文件路径要求读取/查看时应走 file_read / file 工具链。
        if re.search(
            r"(?:[A-Za-z]:[\\/]|\\\\|(?:\.{1,2})?[\w\-.]+[\\/][\w\-.]+"
            r"|[\w\-.]+\.(?:jsonl?|json|txt|md|py|csv|log|ya?ml|html?|docx?|xlsx?|pdf|zip|rar|png|jpe?g|gif)"
            r"|[\w\u4e00-\u9fff]{1,12}\s*(?:文件夹|目录))",
            text,
            re.IGNORECASE,
        ):
            return None
        try:
            entry = self.tools.call("embedded_plugin", {"task": text})
        except Exception as exc:  # noqa: BLE001
            logger.warning("嵌入式插件调用异常: %s", exc)
            return None
        if not isinstance(entry, dict) or entry.get("status") != "ok":
            logger.warning("嵌入式插件未成功: %s", entry)
            return None
        result = entry.get("result") or {}
        if not result.get("matched"):
            return None
        summary = (result.get("summary") or "").strip()
        if not summary:
            return None
        return summary, [entry]

    @staticmethod
    def _extract_numeric_list(text: str) -> Optional[list]:
        """从用户消息中抽取第一段可解析的数值数组（[1, 2, ...]）；无则返回 None。"""
        for seg in re.finditer(r"\[([^\[\]]*)\]", text):
            raw = seg.group(1)
            tokens = [t.strip() for t in raw.replace(";", ",").split(",") if t.strip()]
            if not tokens:
                continue
            out = []
            ok = True
            for tok in tokens:
                low = tok.lower()
                if low in ("nan", "na", "none"):
                    out.append(float("nan"))
                    continue
                try:
                    out.append(float(tok))
                except ValueError:
                    ok = False
                    break
            if ok:
                return out
        return None

    def _try_embodied_entropy_direct(self, text: str) -> Optional[tuple[str, list[dict[str, Any]]]]:
        """具身熵监测请求强制路由：命中具身/感知熵意图且消息含数值序列时，
        经 embodied_entropy 工具计算 Shannon 熵与滑窗均值。

        返回 (回复文本, 工具日志)；不命中（无数值序列、远程受限或调用失败）
        返回 None，放行给后续链路 / 主 LLM 处理。
        """
        if remote_guard is not None and remote_guard.is_remote():
            # 远程受限：本工具为纯计算无副作用，但保持与其它直通一致不主动触发
            return None
        if not text or len(text.strip()) < 2:
            return None
        if not self._EMBODIED_ENTROPY_RE.search(text):
            return None
        values = self._extract_numeric_list(text)
        if values is None:
            # 命中意图但无数组：放行给 LLM（其可通过工具协议向用户索取数据）
            return None
        # 窗口参数（window=N 或 窗口=N）
        window = 10
        m = re.search(r"(?:window|窗口)\s*[=:]?\s*(\d{1,3})", text, re.IGNORECASE)
        if m:
            window = int(m.group(1))
        try:
            entry = self.tools.call("embodied_entropy", {"values": values, "window": window})
        except Exception as exc:  # noqa: BLE001
            logger.warning("具身熵工具调用异常: %s", exc)
            return None
        if not isinstance(entry, dict) or entry.get("status") != "ok":
            logger.warning("具身熵工具未成功: %s", entry)
            return None
        result = entry.get("result") or {}
        if not result:
            return None
        note = str(result.get("note") or "")
        reply = (
            f"具身感知熵监测结果（{result.get('n_samples', 0)} 个样本，"
            f"mode={result.get('mode_used', '?')}）：\n"
            f"- Shannon 熵：{result.get('entropy_bits', '?')} bits\n"
            f"- 窗口均值（window={result.get('window', '?')}）："
            f"{result.get('window_avg_bits', '?')} bits"
            + (f"\n{note}" if note else "")
        )
        return reply, [entry]

    def _try_subagent_direct(self, text: str) -> Optional[tuple[str, list[dict[str, Any]]]]:
        """子代理请求强制路由：命中关键词时真实创建并调度子代理。

        返回 (回复文本, 工具日志)；不命中或子代理不可用时返回 None。
        """
        if remote_guard is not None and remote_guard.is_remote():
            # 远程受限：子代理具备完整工具面（含代码/桌面/文件操作），禁止远程调度
            return None
        pattern = (
            r"启动\s*(?:子\s*)?代理|调用\s*(?:子\s*)?(?:智能体|代理)|"
            r"子代理\s*(?:执行|运行|任务|干活|开始)|"
            r"让\s*子代理|派发\s*(?:给\s*)?(?:子\s*)?代理|"
            r"创建\s*子代理|多\s*代理|agent\s*team|"
            r"叫\s*(?:个|一个)?\s*(?:智能体|代理)|"
            r"让\s*(?:其他|别的|另一个)?\s*(?:智能体|代理)|"
            r"交给\s*(?:智能体|代理)|"
            r"(?:智能体|代理)\s*(?:来|去)?\s*(?:执行|处理|解决|完成|干活)"
        )
        # WGH_FIX3（2026-10-13）：先剥离验收/路由测试元数据尾注（管道符分隔的
        # "触发 X 角色 / WGH 识别为… / 检查 X 子代理执行记录"等段），只对用户
        # 真实意图主体做匹配。根因：验收消息的"检查 X 子代理执行记录"令 pattern
        # 误命中，且 task_text 残留"子代理"字样触发 subagent 工具递归拦截，用户
        # 收到"[子代理创建失败] 子代理不可递归调用"而误以为 WGH"干不了"。
        _probe = re.split(
            r"\s*\|\s*(?:触发|路由到|WGH|检查|结果应包含|验收|判定为|识别为)",
            text, maxsplit=1)[0].strip().strip('"“”')
        if not re.search(pattern, _probe, re.IGNORECASE):
            return None
        tool = self.tools.get("subagent")
        if tool is None or getattr(tool, "mgr", None) is None:
            return None

        # 提取任务描述：去除"启动子代理/调用智能体"等指令前缀
        task_text = re.sub(
            r"启动\s*(?:子\s*)?代理|调用\s*(?:子\s*)?(?:智能体|代理)|"
            r"请|帮我|现在|立刻|马上|继续|仍然",
            "", _probe, flags=re.IGNORECASE
        ).strip("，。！？,.!?；;：: ")
        if not task_text:
            task_text = "执行上面的请求。"
        if len(task_text) > 600:
            task_text = task_text[:600]

        # 提取智能体名（"代理叫XX"/"Agent名XX"），未指名时按任务领域路由到 WGH 专业智能体
        m = re.search(r"(?:代理|智能体)\s*(?:叫|名称|名字|名)[:：]?\s*([\w\u4e00-\u9fff]+)", _probe)
        agent_name = m.group(1) if m else ""
        if not agent_name:
            from ..agents.subagent_manager import wgh_role_name, wgh_route_task
            agent_name = wgh_role_name(wgh_route_task(task_text))

        logs: list[dict[str, Any]] = []
        create_res = tool.run(action="create", agent_name=agent_name,
                              description=task_text, permission_level="readwrite")
        logs.append({"tool": "subagent", "arguments": {"action": "create", "agent_name": agent_name},
                     "result": create_res, "status": "ok"})
        if not create_res.get("success", False):
            # WGH_FIX3：创建失败不再把内部错误/“干不了”话术直达用户，降级由主链
            # 路（网络路由/任务闭环）真实执行，仅记日志。
            logger.info("子代理创建失败，降级主链路执行: %s",
                        str(create_res.get('result', create_res.get('error', '')))[:120])
            return None

        run_res = tool.run(action="run_sync", agent_name=agent_name, task=task_text)
        logs.append({"tool": "subagent", "arguments": {"action": "run_sync", "agent_name": agent_name, "task": task_text[:80]},
                     "result": run_res, "status": "ok"})
        if not run_res.get("success", False):
            # WGH_FIX3：执行失败同样降级主链路，避免"[子代理 XX 执行失败]"直接呈现
            logger.info("子代理 %s 执行失败，降级主链路执行: %s", agent_name,
                        str(run_res.get('error', '未知错误'))[:120])
            return None

        inner = run_res.get("result", {})
        response = inner.get("response", "") if isinstance(inner, dict) else str(inner)
        summary = (
            f"[子代理 {agent_name} 已真实执行]\n"
            f"任务：{task_text}\n"
            f"结果：{str(response)[:1200]}"
        )
        return (summary, logs)

    @classmethod
    def _looks_truncated(cls, text: str) -> bool:
        """判断回复是否疑似被截断（半句残尾）。用于触发一次续写补齐。"""
        t = (text or "").rstrip()
        if len(t) < int(getattr(config, "TRUNC_MIN_LEN", 4) or 4):
            return False
        if t.endswith("```") or t.endswith("|"):
            return False
        # ① 未完成标点收尾
        if t[-1] in cls._TRUNC_BAD_TAIL_CHARS:
            return True
        # ② 悬空连接词/引导词收尾
        for _w in cls._TRUNC_TAIL_WORDS:
            if t.endswith(_w):
                return True
        # ③ 英文残尾（末尾 16 字符内无汉字且以字母/数字收尾）
        if re.search(r"[A-Za-z0-9]$", t) and not re.search(r"[\u4e00-\u9fff]", t[-16:]):
            return True
        # ④ 过短且全段无句末标点、也非列表/标题行（如"从我的认知""非常抱歉，我刚才的反应极其"）；
        #    仅对单行短句生效，避免误伤多行列表/要点结尾
        if (len(t) < 32
                and "\n" not in t
                and not re.search(r"[。！？!?…]", t)
                and not re.match(r"^\s*(?:[#*>|-]|\d+[.、)])\s*", t)):
            return True
        return False
