# cognitive_tools.py —— P2-1 拆分产物（由 backend/core/cognitive.py 的 CognitiveCore 原样迁出方法体，
# 不改变业务逻辑；类属性与 __init__ 等仍留在薄壳核心类中）。
from __future__ import annotations

import re  # noqa: F401  显式引入（星号导入受 __all__ 限制，不保证 re 可见）
from .cognitive_utils import *  # noqa: F401,F403
__all__ = ["CognitiveToolsMixin"]


def _tool_error_family(name: str, res: Any) -> str:
    """[FIX_V8_API_BLOCK_20261021] P0-2：把工具失败结果归一为「错误族」。

    死循环证据：exec_failures 中 verify_artifact 同调用 signature
    a8bccf3b158606d9 repeat_index 达 19 次仍原样重试——旧『同签名』判据
    用 reason 文本做 key，reason 每次略变导致漏检。改用错误族计数，
    跨 reason 变体也能识别同一类失败，用于 ≥2 次收敛 / ≥3 次硬停止。
    """
    if not isinstance(res, dict):
        return f"TOOL_ERROR_{name}"
    if name == "verify_artifact":
        if res.get("ok") is False:
            return "VERIFY_FAILED"
        return "VERIFY_ERROR"
    if name == "code_exec":
        msg = " ".join(str(res.get(k) or "") for k in ("error", "stderr", "reason"))
        _ec = str(res.get("exit_code"))
        if _ec == "-3" or "静态检查" in msg or "完整性检查" in msg or "安全拦截" in msg:
            return "CODE_EXEC_BLOCKED"
        if "SyntaxError" in msg or "语法错误" in msg:
            return "CODE_EXEC_SYNTAX"
        if "ModuleNotFoundError" in msg:
            return "CODE_EXEC_NO_MODULE"
        return "CODE_EXEC_ERROR"
    if name in ("file_read", "document_read", "search_files", "search_multi",
                "search_news", "search_deep"):
        msg = " ".join(str(res.get(k) or "") for k in ("error", "reason", "stderr"))
        low = msg.lower()
        if ("不存在" in msg or "not exist" in low or "not found" in low
                or "no such" in low):
            return "FILE_NOT_FOUND"
        return "READ_ERROR"
    return f"TOOL_ERROR_{name}"


class CognitiveToolsMixin:
    def _parse_tool_calls(self, text: str) -> list[dict[str, Any]]:
        """从模型输出中解析工具调用（兼容多种输出风格）。"""
        calls: list[dict[str, Any]] = []

        def try_append(raw: str) -> None:
            if not raw:
                return
            _fixed, _trunc = _fix_json_ex(raw)
            for cand, _is_fixed in ((raw, False), (_fixed, True)):
                try:
                    data = json.loads(cand)
                except json.JSONDecodeError:
                    continue
                data = _normalize_cn_keys(data)
                # 2026-09-15 修复（长文落盘失败）：截断恢复成功的工具调用不再整段
                # 丢弃，标记后照常执行（content 按已生成部分保留，完整性由后续
                # 核验/续写链判定，避免"JSON 解析失败"导致长文直接丢失）。
                if isinstance(data, dict) and data.get("name"):
                    if _is_fixed and _trunc:
                        data["_json_truncated_recovered"] = True
                        logger.warning(
                            "工具调用 JSON 截断已恢复解析（%s，内容按已生成部分保留，"
                            "将由核验/续写链判定完整性）: %s",
                            str(data.get("name")), raw[:80])
                    self._rescue_args_inplace(data, raw)
                    calls.append(data)
                    return
                if isinstance(data, list):
                    _hit = False
                    for item in data:
                        item = _normalize_cn_keys(item)
                        if isinstance(item, dict) and item.get("name"):
                            if _is_fixed and _trunc:
                                item["_json_truncated_recovered"] = True
                            self._rescue_args_inplace(item, raw)
                            calls.append(item)
                            _hit = True
                    if _hit:
                        if _is_fixed and _trunc:
                            logger.warning(
                                "工具调用 JSON 截断已恢复解析（数组，%d 项，内容按已生成"
                                "部分保留）: %s", len(calls), raw[:80])
                        return
                    continue
            logger.warning("工具调用 JSON 解析失败: %s", raw[:100])

        # 0) V7 兼容格式（克隆自 v7 ire_agi_v7.py _extract_tool_calls）：
        #    [CALL_TOOL:tool_name key=val ...] 或 [CALL_TOOL:tool_name]
        # [TOOL_NAME_FUZZY 2026-10-19] 工具名放宽为"非空、不含 : 与 ]"（兼容
        # 中文/口语化描述），解析后经 _resolve_calltool_name 映射为真实工具名。
        _v7_has_calls = False
        for tool_name, params_str in re.findall(
            r"\[CALL_TOOL:([^:\]]+?)\s+([^\]]+)\]", text
        ):
            params: dict[str, str] = {}
            for m in re.finditer(
                r"(\w+)=(\"([^\"]*)\"|'([^']*)'|(\S+))", params_str
            ):
                val = m.group(3) or m.group(4) or m.group(5)
                if val is not None:
                    params[m.group(1)] = val
            if params:
                calls.append({"name": self._resolve_calltool_name(tool_name),
                              "arguments": params})
                _v7_has_calls = True
        if not _v7_has_calls:
            for tool_name in re.findall(r"\[CALL_TOOL:([^:\]]+?)\]", text):
                calls.append({"name": self._resolve_calltool_name(tool_name),
                              "arguments": {}})
                _v7_has_calls = True

        # 1) 标准 <tool_call>...</tool_call>
        matches = list(TOOL_CALL_RE.finditer(text))
        # 2) 未闭合的 <tool_call>
        if not matches:
            matches = list(TOOL_CALL_UNCLOSED_RE.finditer(text))
        for match in matches:
            try_append(match.group(1))

        # 2.5) 中文标签 <工具调用>...</工具调用>（本地模型格式漂移，此前漏解析）
        if not calls:
            for match in TOOL_CALL_CN_RE.finditer(text):
                try_append(match.group(1))
        if not calls:
            for match in TOOL_CALL_CN_UNCLOSED_RE.finditer(text):
                try_append(match.group(1))

        # 3) 变体前缀（tool_call: / 调用工具: 等）
        if not calls:
            for match in TOOL_CALL_VARIANT_RE.finditer(text):
                try_append(match.group(1))
                if calls:
                    break

        # 4) 裸 JSON 对象兜底（{"name": ...}，含数组内对象）
        if not calls:
            for raw in _extract_json_objects(text):
                try_append(raw)
                if calls:
                    break

        return calls

    def _rescue_args_inplace(self, call: dict[str, Any], raw: str) -> None:
        """抢救被拆空的文本内容参数（2026-09-16 修复 file_write content 拆空）。

        仅当解析出的 content 明显短于原始文本中的 content 段时改写，
        并用工具 schema 的合法参数名清理错位产生的多余键（如 default / init）。
        """
        name = str(call.get("name") or "")
        args = call.get("arguments")
        if not isinstance(args, dict):
            return
        allowed: Optional[set[str]] = None
        tool = self.tools.get(name) if getattr(self, "tools", None) is not None else None
        if tool is not None:
            try:
                props = ((tool.schema().get("parameters") or {}).get("properties")) or {}
                if props:
                    allowed = set(str(k) for k in props.keys())
            except Exception:  # noqa: BLE001
                allowed = None
        fixed, note = _repair_tool_args(name, args, raw, allowed)
        if note:
            if fixed is not args:
                call["arguments"] = fixed
                call["_args_rescued"] = note
            else:
                # 仅诊断（内容碎片已被拆散、无法可靠拼接）：不改参数，留痕供上游重新生成
                call["_args_repair_diag"] = note

    def _normalize_arguments(self, tool_name: str, raw: str) -> dict[str, Any]:
        """将模型输出的字符串 arguments 规范化为字典。

        优先按 JSON 解析；解析失败则尝试作为该工具唯一必填参数的值。
        """
        s = raw.strip()
        if s:
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
        # 按工具 schema 的 required 参数兜底
        schema = self.tools.get(tool_name).schema() if self.tools.get(tool_name) else {}
        required = schema.get("parameters", {}).get("required", [])
        if len(required) == 1:
            return {required[0]: raw}
        return {"value": raw}

    def execute_tool_calls(
        self, text: str, max_rounds: int = 3
    ) -> tuple[list[dict[str, Any]], str]:
        """执行模型输出中的所有工具调用。

        返回 (工具日志列表, 汇总文本)。最多执行 max_rounds 轮，
        防止模型无限循环调用。
        """
        logs: list[dict[str, Any]] = []
        summaries: list[str] = []
        current_text = text
        blocked = False  # 原生免疫层：本轮工具结果命中注入时置 True
        # [V8_FIX_20261029 旧图顶包] 本轮任务开始时间戳，注入模型侧核验守卫，
        # 用于拦截"mtime 早于本轮任务开始"的旧产物冒充本轮成果核验通过。
        _task_start_ts = time.time()
        # [FIX_V8_20261021] 同类签名失败升级计数器：
        # key = "{tool}|{error_signature}"，同 key 失败 >=2 次后，agentic 下一轮
        # 注入"修复指令"（真实签名 + 截断/缺参纠正），不再原样把失败结果喂回模型
        # 死循环重试（exec_failures 证据：code_exec 截断 SyntaxError 连错 10+ 次）。
        # [WGH-CLOSED-LOOP 2026-10-21] P1-3：同族失败硬停止计数跨轮持久化。
        # 旧实现 _fail_sig 为 execute_tool_calls 局部变量，跨轮/进程重启即清零，
        # 硬停止门槛（>=3 次）无法跨轮累计，死循环重试可能复发。现改为读写
        # data/fail_sig_state.json 持久化状态，仅保留 24h 窗口内的失败族计数，
        # 既避免重启清零，也防止陈旧计数长期累积误伤新任务。
        _FAIL_STATE_FILE = os.path.join(str(config.PROJECT_ROOT), "data",
                                        "fail_sig_state.json")
        _FAIL_STATE_WINDOW = 24 * 3600  # 持久化计数保留窗口（秒）

        def _load_fail_state() -> dict[str, int]:
            try:
                if os.path.exists(_FAIL_STATE_FILE):
                    with open(_FAIL_STATE_FILE, "r", encoding="utf-8") as _f:
                        _raw = json.load(_f)
                    _counts = _raw.get("counts") if isinstance(_raw, dict) else None
                    _updates = _raw.get("last_update") if isinstance(_raw, dict) else None
                    if isinstance(_counts, dict):
                        _now = time.time()
                        _out: dict[str, int] = {}
                        for _k, _v in _counts.items():
                            if isinstance(_v, int) and _v > 0:
                                _lt = (_updates or {}).get(str(_k))
                                _lt = float(_lt) if _lt else 0.0
                                if _now - _lt <= _FAIL_STATE_WINDOW:
                                    _out[str(_k)] = _v
                        return _out
            except Exception:  # noqa: BLE001
                pass
            return {}

        def _save_fail_state(st: dict[str, int]) -> None:
            try:
                _now = time.time()
                _prev: dict[str, float] = {}
                if os.path.exists(_FAIL_STATE_FILE):
                    try:
                        with open(_FAIL_STATE_FILE, "r", encoding="utf-8") as _f:
                            _prev_raw = json.load(_f)
                        if (isinstance(_prev_raw, dict)
                                and isinstance(_prev_raw.get("last_update"), dict)):
                            _prev = {str(k): float(v)
                                     for k, v in _prev_raw["last_update"].items()}
                    except Exception:  # noqa: BLE001
                        pass
                _updates = {_k: _prev.get(str(_k), _now) for _k in st}
                _tmp = _FAIL_STATE_FILE + ".tmp"
                with open(_tmp, "w", encoding="utf-8") as _f:
                    json.dump({"counts": st, "last_update": _updates,
                               "saved_at": _now}, _f, ensure_ascii=False, indent=2)
                os.replace(_tmp, _FAIL_STATE_FILE)
            except Exception:  # noqa: BLE001
                pass

        _fail_sig: dict[str, int] = _load_fail_state()
        # [FIX_V8_20261021] agentic 轮内最近一次 system_prompt，供截断修复复用
        _loop_system_prompt = ""
        # V8.5 弹窗残留修复（2026-09-10）：兜底二次拦截所需——最近一条用户消息，
        # 用于判断用户是否显式要求打开浏览器/访问网页。
        _last_user_text = ""
        for _h in reversed(self.history):
            if _h.get("role") == "user":
                _last_user_text = str(_h.get("content", ""))
                break
        # [V8_FIX_20261029] 注入协议层缺参自动补全所需用户原话：补全逻辑已下沉到
        # registry.call（覆盖认知工作流并行路径），这里负责喂料。
        try:
            from ..tools.registry import set_recent_user_text as _set_recent_user_text
        except Exception:  # noqa: BLE001
            _set_recent_user_text = None
        if _set_recent_user_text is not None:
            _set_recent_user_text(_last_user_text)
        for _ in range(max_rounds):
            calls = self._parse_tool_calls(current_text)
            if not calls:
                break
            round_summaries: list[str] = []
            for call in calls:
                name = call.get("name", "")
                args = call.get("arguments") or {}
                # 模型偶尔将 arguments 输出为字符串（如 "print('Hello')"）
                if isinstance(args, str):
                    args = self._normalize_arguments(name, args)
                # ── TOOL_PARAM_FIX（2026-10-13）：写盘工具执行前参数完整性校验 ──
                # file_write 等写盘工具的 JSON 若在流式生成中被硬截断（path 停在
                # 路径中途 / content 缺失），_fix_json_ex 补引号补括号后可能"解析
                # 成功"但参数残缺。执行前必须校验 path/content 完整，残缺一律
                # 拒绝执行并明确失败，绝不让用户看到"已写入"而实际未写/写残。
                if name in _TEXT_CONTENT_TOOLS:
                    _rec = bool(call.get("_json_truncated_recovered"))
                    _wc_ok, _wc_reason = _write_args_complete(name, args, _rec)
                    if not _wc_ok:
                        logs.append({
                            "tool": name,
                            "arguments": args,
                            "status": "error",
                            "result": {
                                "error": f"写入失败：参数不完整（{_wc_reason}），"
                                         "已取消写盘，未写入任何文件。"
                            },
                            "param_incomplete_guard": True,
                            "duration_ms": 0.0,
                        })
                        round_summaries.append(
                            f"[工具 {name} 参数校验失败，未执行] "
                            f"{_wc_reason}（不写入，避免假落盘）。"
                        )
                        self.healer.record_tool(ok=False)
                        logger.warning(
                            "写盘参数完整性校验拦截（%s，不执行）: %s",
                            name, _wc_reason)
                        continue
                # V8.5 弹窗残留修复（2026-09-10）：兜底二次拦截——即使调用块逃过
                # chat() 的剥离（格式漂移 / 未闭合 / 任务工作流与远程路径回流），
                # 只要用户未显式要求打开浏览器，浏览器类工具一律不执行。
                if (name.lower() in _BROWSER_TOOL_NAMES
                        and not _BROWSER_REQ_RE.search(_last_user_text)):
                    logs.append({
                        "tool": name,
                        "arguments": args,
                        "result": {"error": "用户未要求打开浏览器，浏览器类工具已拦截"},
                        "status": "error",
                        "duration_ms": 0.0,
                        "skipped_browser_guard": True,
                    })
                    round_summaries.append(
                        f"工具 {name} 已被浏览器弹窗防护拦截（用户未要求打开浏览器），"
                        "本步骤未执行。"
                    )
                    logger.info("浏览器弹窗防护拦截工具调用: %s", name)
                    continue
                # 自动通用搜索收口（2026-09-10 用户要求关停自动通用搜索）：未开启
                # config.AUTO_WEB_SEARCH_ENABLED 时，用户未显式要求检索，联网检索类
                # 工具（web_search/web_fetch 等）一律不执行——从执行层根治"没发消息
                # 也自己搜/自己弹"的行为；前台显式检索需求（"查一下/搜索/新闻"）照旧放行。
                if (name.lower() in _WEB_SEARCH_TOOL_NAMES
                        and not getattr(config, "AUTO_WEB_SEARCH_ENABLED", False)
                        and not _SEARCH_REQ_RE.search(_last_user_text)):
                    logs.append({
                        "tool": name,
                        "arguments": args,
                        "result": {"error": "自动通用搜索已关闭（用户未显式要求检索），检索类工具已拦截"},
                        "status": "error",
                        "duration_ms": 0.0,
                        "skipped_autosearch_guard": True,
                    })
                    round_summaries.append(
                        f"工具 {name} 已被自动搜索总闸拦截（用户未要求检索），本步骤未执行。"
                    )
                    logger.info("自动搜索总闸拦截工具调用: %s", name)
                    continue
                # 频控护栏：同一工具连续失败已达 2 次，第 3 次起直接拦截。
                # 防止“搜不到就反复搜”的死循环，并如实上报失败而非伪造成功闭环。
                consecutive_fails = 0
                for log in reversed(logs):
                    if log.get("tool") == name and log.get("status") == "error":
                        consecutive_fails += 1
                    else:
                        break
                if consecutive_fails >= 2:
                    logs.append({
                        "tool": name,
                        "arguments": args,
                        "result": {"error": "工具连续调用2次仍失败，按频控规则停止调用"},
                        "status": "error",
                        "duration_ms": 0.0,
                        "skipped_by_rate_limit": True,
                    })
                    round_summaries.append(
                        f"工具 {name} 已连续失败 2 次，频控拦截后续调用，本步骤未能完成。"
                    )
                    continue
                # [FIX_V8_API_BLOCK_20261021] P0-3：同错误族累计失败 ≥3 次硬停止。
                # 与上方『频控护栏』的区别：频控只看"连续"失败，这里按累计错误族
                # （跨轮、跨 reason 变体）统计，专门打断 verify_artifact / code_exec
                # 死循环重试（exec_failures 实证：verify_artifact 同一调用重复 19 次、
                # code_exec 静态拦截重复 10+ 次仍原样重发）。
                _stop_meta = None
                for _fk2, _cnt2 in _fail_sig.items():
                    _tk2, _sep2, _tsig2 = _fk2.partition("|")
                    if _sep2 and _tk2 == name and _cnt2 >= 3:
                        _stop_meta = (_tsig2, _cnt2)
                        break
                if _stop_meta is not None:
                    logs.append({
                        "tool": name,
                        "arguments": args,
                        "result": {"error": f"工具 {name} 错误族（{_stop_meta[0]}）已累计失败 "
                                           f"{_stop_meta[1]} 次，按同族硬停止规则停止调用，"
                                           "请改用其它工具/路径完成，严禁原样重试。"},
                        "status": "error",
                        "duration_ms": 0.0,
                        "hard_stop_by_same_family": True,
                    })
                    round_summaries.append(
                        f"工具 {name} 错误族（{_stop_meta[0]}）已累计失败 "
                        f"{_stop_meta[1]} 次，硬停止该工具调用，请换用其它路径。"
                    )
                    continue
                # A3（2026-09-23）：模型侧 verify_artifact 调用动机闸门。
                # 只拦"探路式核验（未写入且磁盘不存在）"与"连续失败后重复核验"，
                # 正常核验路径与认知核心内部核验不受影响（零回归）。
                # [V8_FIX_20261029] 注入本轮任务开始时间，追加旧产物顶包拦截。
                _vguard = getattr(self, "_verify_model_guard", None)
                if _vguard is None:
                    _vguard = _VerifyArtifactModelGuard(round_start=_task_start_ts)
                    self._verify_model_guard = _vguard
                else:
                    _vguard.set_round_start(_task_start_ts)
                _vblock = _vguard.check(name, args, logs)
                if _vblock is not None:
                    logs.append(_vblock)
                    round_summaries.append(
                        f"工具 {name} 已被模型侧核验闸门拦截（"
                        f"{_vblock['result'].get('error')}），本步骤未执行。"
                    )
                    continue
                try:
                    entry = self.tools.call(name, args)
                    # [V8_FIX_20261029 WGH-缺参自动补全]：wgh_do 缺 goal 被协议层
                    # 拦截时，自动从最近用户原话提取任务目标补全并重试一次（仅一次），
                    # 避免"WGH 装不会"（20:16 鹈鹕动画任务实证：缺 goal 被拦后两连败）。
                    # 纯确认短句（好的/继续/可以等）不做补全来源，防止把语气词当任务目标。
                    if (name == "wgh_do"
                            and isinstance(entry.get("result"), dict)
                            and entry.get("result", {}).get("protocol_missing_params")
                            and "goal" in (entry.get("result", {}).get("missing_params") or [])):
                        _goal_cand = str(_last_user_text or "").strip()
                        _trim_goal = _goal_cand
                        for _suf in ("【来自手机消息】", "来自手机消息", "【来自手机】"):
                            _trim_goal = _trim_goal.replace(_suf, "").strip()
                        _is_ack = (len(_trim_goal) < 8
                                   or bool(re.match(r"^(好的?|嗯|恩|哈|ok|OK|是|对|可以|行|继续|收到|知道了|谢谢|辛苦|明白|好的收到|好嘞|好耶|没问题)([。.!！~～]|$)+"
                                                    , _trim_goal)))
                        if _is_ack or not _trim_goal:
                            # 用户原话无任务性内容：补全不可行，直接把缺参错误如实上报
                            # （失败走真实失败链，禁止静默兜底顶包）。
                            pass
                        else:
                            _fill_args = dict(args)
                            # goal 用任务原话，target 优先保留模型已给参数
                            _fill_args["goal"] = _trim_goal
                            logger.warning(
                                "wgh_do 缺 goal，自动从用户原话补全重试: %s (len=%d)",
                                _trim_goal[:80], len(_trim_goal))
                            entry = self.tools.call(name, _fill_args)
                            if isinstance(entry.get("result"), dict):
                                entry["result"]["wgh_goal_autofilled"] = True
                    logs.append(entry)
                    if name == "verify_artifact":
                        _vguard.note_result(args, entry)
                    # 真实成败判定：不只看 registry status，还必须检查
                    # exit_code 非 0、verify_artifact 的 ok=false 等显式失败标记。
                    real_ok = _entry_ok(entry)
                    res = entry.get("result")
                    if real_ok and isinstance(res, dict) and res.get("ok") is False:
                        real_ok = False
                    self.healer.record_tool(ok=real_ok)
                    result_text = json.dumps(
                        entry["result"], ensure_ascii=False
                    )[:1500]
                    # 原生免疫层：工具结果注入安检（tool_result 来源，阈值从严）。
                    # 命中后本轮不把原始结果送入后续推理，攻击写 attack_log.json。
                    _immune = getattr(self, "immune", None)
                    if (_immune is not None
                            and getattr(_immune, "enable_injection_scan", False)
                            and not blocked):
                        _fb = _immune.scan_tool_feedback(result_text)
                        if _fb.get("flagged"):
                            blocked = True
                            _fam = _fb.get("family") or "unknown"
                            logger.warning("免疫层拦截工具结果注入（tool_result, %s）: tool=%s",
                                           _fam, name)
                    if real_ok:
                        round_summaries.append(
                            f"[工具 {name} 已执行] 结果: {result_text}"
                        )
                    else:
                        # 失败必须显式标注，禁止用"已执行"掩盖真实失败
                        reason = ""
                        if isinstance(res, dict):
                            reason = str(res.get("reason") or res.get("error")
                                         or res.get("stderr") or "")[:500]
                        # [FIX_V8_20261021] 同类签名失败升级计数（见 _fail_sig）
                        _sig = (reason or str(res) or "unknown")[:100]
                        _fk = f"{name}|{_sig}"
                        _fail_sig[_fk] = _fail_sig.get(_fk, 0) + 1
                        round_summaries.append(
                            f"[工具 {name} 执行失败（工具返回非成功，不得宣称完成）] "
                            f"结果: {result_text}"
                            + (f" 失败原因: {reason}" if reason else "")
                        )
                except Exception as exc:  # noqa: BLE001
                    self.healer.record_tool(ok=False)
                    logs.append({"tool": name, "arguments": args,
                                 "status": "error", "result": {"error": str(exc)}})
                    # [FIX_V8_20261021] 同类签名失败升级计数（见 _fail_sig）
                    # [FIX_V8_API_BLOCK_20261021] P0-2：同样按错误族归一。
                    _fk = f"{name}|{_tool_error_family(name, {'error': str(exc)})}"
                    _fail_sig[_fk] = _fail_sig.get(_fk, 0) + 1
                    round_summaries.append(f"[工具 {name} 执行失败] {exc}")
            if blocked:
                # 本轮工具结果命中注入：整体覆盖为本轮摘要（原结果不进推理），
                # 并停止继续 agentic 循环（不再把受污染结果送回模型）。
                round_summaries = [
                    "[免疫层拦截] 本轮工具结果疑似包含注入内容（来源 tool_result），"
                    "已阻止其进入后续推理并记录攻击日志（logs/immune/attack_log.json）。"
                    "请结束当前任务并如实告知用户。"
                ]
                summaries.extend(round_summaries)
                break
            summaries.extend(round_summaries)
            # Agentic loop：把本轮工具结果反馈给模型，让其决定是否还有后续工具调用
            # （例如写完脚本后用 code_exec 运行），直到模型表示完成或达到轮次上限。
            user_task = ""
            for h in reversed(self.history):
                if h.get("role") == "user":
                    user_task = h.get("content", "")
                    break
            # [FIX_V8_20261021] 同类签名失败升级：>=2 次的失败签名注入修复指令，
            # 附真实工具签名（防 CTX-STAGE2 裁剪导致模型看不见 schema 而缺参）。
            _fix_blocks: list[str] = []
            for _fk, _cnt in _fail_sig.items():
                if _cnt < 2:
                    continue
                _tk, _sep, _tsig = _fk.partition("|")
                _spec = self._compact_tool_spec(_tk)
                # [FIX_V8_API_BLOCK_20261021] P0-2：路径类/核验类错误族 ≥2 次时，
                # 强制引导模型转 search_files 收敛，而不是继续凭记忆猜测路径重试
                # （verify_artifact 死循环 19 次的直接成因）。
                _fam_note = ""
                if _sep and _tsig in ("VERIFY_FAILED", "FILE_NOT_FOUND", "READ_ERROR"):
                    _fam_note = (
                        f"\n4) 错误族 {_tsig} 已累计 {_cnt} 次——请停止凭记忆猜测路径，"
                        "先调用 search_files 定位真实存在的文件路径，再基于该路径核验/读取；"
                        "若确认路径不存在，如实结束该步骤并向用户报告。"
                    )
                # [WGH-CLOSED-LOOP 2026-10-21] P0-2：同错误族 >=2 次未收敛时接线 WGH
                # 工具链，打通"失败→WGH 辅助→收敛"闭环。注入真实工具签名
                # （wgh_code_doctor: target 必填/fix 默认 false；wgh_do: goal 必填），
                # 先 scan 定位根因再 wgh_do 执行修复，避免模型凭记忆原样重试死循环。
                _wgh_note = ""
                if _sep and _cnt >= 2:
                    _wgh_note = (
                        f"\n5) 该错误族已累计 {_cnt} 次且普通重试未收敛——必须切换到 WGH 工具链自愈：\n"
                        "   ① 调用 wgh_code_doctor 扫描定位根因（scan 只报告不写盘，真实签名："
                        "{\"name\": \"wgh_code_doctor\", \"arguments\": {\"target\": "
                        "\"<失败工具相关源码目录或 .py 文件绝对路径>\", \"fix\": false}}）；\n"
                        "   ② 确认根因后调用 wgh_do 执行修复（自动拆解多步执行并如实报告，真实签名："
                        "{\"name\": \"wgh_do\", \"arguments\": {\"goal\": \"修复<失败根因>\", "
                        "\"target\": \"<目标目录或文件绝对路径>\"}}）；\n"
                        "   ③ 收敛后再继续原任务；若仍无法收敛，如实告知用户失败原因，"
                        "严禁无 WGH 辅助下原样重试同一失败调用。"
                    )
                _fix_blocks.append(
                    f"[修复指令] 工具 {_tk} 已连续 {_cnt} 次以相同错误失败"
                    + (f"（{_tsig}）。" if _sep else "。")
                    + "根因多为输出被 max_tokens 截断或必填参数残缺。请按真实签名一次性修正：\n"
                    + (_spec or f"{_tk} 的必填参数必须完整给出")
                    + "\n要求：1) 必填参数完整、JSON 语法完整；"
                    "2) code_exec 的 code 若超过 200 行，拆分多次调用（先主逻辑后分段）；"
                    "3) 严禁原样重复上一次已失败的调用。"
                    + _fam_note
                    + _wgh_note
                )
            _fix_note = "\n\n" + "\n\n".join(_fix_blocks) if _fix_blocks else ""
            _loop_system_prompt = (self.build_system_prompt(user_text=user_task)
                                   + _api_self_note())
            next_resp = self.llm.generate(
                prompt=(
                    "用户原始任务：\n" + user_task[:800]
                    + "\n\n当前进度——已完成的工具调用及结果：\n"
                    + "\n".join(round_summaries)
                    + _fix_note
                    + "\n\n请对照原始任务检查：是否还有必须完成的工具调用步骤"
                    "（例如刚写好的脚本还需要用 code_exec 运行、运行后还需读取产物等）？"
                    "如果某个工具调用标为“执行失败”，必须先修正参数/换工具重试，"
                    "重试仍失败则如实结束并报告失败原因，严禁宣称该步骤完成；"
                    "如果有，请继续以 <tool_call>{\"name\": \"工具名\", "
                    "\"arguments\": {...}}</tool_call> 格式调用下一个工具；"
                    "只有当所有步骤都真正执行成功后，才回复：完成"
                ),
                system_prompt=_loop_system_prompt,
                history=[],
                temperature=0.3,
                max_tokens=int(config.DEFAULT_MAX_TOKENS),
                get_logprobs=False,
            )
            current_text = next_resp.text
            # [FIX_V8_20261021] agentic 轮内截断工具调用修复：code_exec 长代码在
            # max_tokens 内被硬截断后 _fix_json_ex 会"补全解析"出残缺 code，直接
            # 执行必报 SyntaxError 并原样重试（exec_failures 连错 10+ 次）。命中
            # 未闭合调用块先补全，补全后再解析执行。
            try:
                if _detect_truncated_tool_call(current_text):
                    logger.warning("agentic 轮检测到截断工具调用，触发修复重试")
                    current_text = self._heal_truncated_toolcall(
                        current_text, _loop_system_prompt)
            except Exception as _ttc_exc:  # noqa: BLE001
                logger.warning("agentic 轮截断修复异常: %s", _ttc_exc)
            if self._parse_tool_calls(current_text):
                continue
            break
        # [WGH-CLOSED-LOOP 2026-10-21] P1-3：执行结束回写同族失败计数到持久化状态，
        # 供后续轮次/进程加载，保证硬停止门槛跨轮累计不因重启清零。
        _save_fail_state(_fail_sig)
        return logs, "\n".join(summaries)

    def _compact_tool_spec(self, name: str) -> str:
        """[FIX_V8_20261021] 从 registry 取单个工具的精简签名（一行式），
        供 agentic 失败升级修复指令注入（CTX-STAGE2 裁剪后模型看不到完整
        schema，需在修复指令中回填真实参数名/必填项）；registry 不可用或
        未命中时返回空串。
        """
        try:
            if self.tools is None:
                return ""
            for d in self.tools.list_tools():
                if str(d.get("name", "")).lower() != str(name).lower():
                    continue
                _desc = str(d.get("description", "") or "").replace("\n", " ")[:200]
                _params = d.get("parameters") or d.get("properties") or {}
                if isinstance(_params, dict):
                    _keys = list(_params.keys())
                elif isinstance(_params, str):
                    _keys = [p.strip() for p in _params.split(",") if p.strip()]
                else:
                    _keys = []
                _req = d.get("required") or []
                if isinstance(_req, (list, tuple)) and _req:
                    _keys = list(dict.fromkeys(list(_req) + list(_keys)))
                _keys = _keys[:8]
                _sig = f"工具 {name} 签名: {name}({', '.join(_keys) if _keys else '...'})"
                if _req:
                    _sig += f"；必填: {', '.join(str(x) for x in _req[:6])}"
                if _desc:
                    _sig += f"；用途: {_desc}"
                return _sig
            return ""
        except Exception:  # noqa: BLE001
            return ""

    def _resolve_calltool_name(self, raw_name: str) -> str:
        """[TOOL_NAME_FUZZY 2026-10-19] 把模型输出的工具名（中文/口语化/带
        语气词）解析为真实工具名。复用 registry.get 的四层容错（精确/别名/
        描述关键词/归一化包含）；解析失败保留原名，由 registry.call 统一按
        "未知工具"处理（错误信息含候选工具列表）。
        """
        if not raw_name:
            return raw_name
        try:
            if self.tools is not None:
                tool = self.tools.get(str(raw_name).strip())
                if tool is not None:
                    return tool.name
        except Exception:  # noqa: BLE001
            pass
        return raw_name

    def _heal_truncated_toolcall(self, text: str, system_prompt: str) -> str:
        """TOOL_PARAM_FIX（2026-10-13）：对未闭合/截断的工具调用块做一次修复性重试。

        把已收集的截断片段作为上下文，让模型补全完整调用块（<tool_call> JSON
        或 [CALL_TOOL:...] 形式，[PROTOCOL_FIX 2026-10-19] 起兼容 [CALL_TOOL:
        硬截断）；补全成功则替换原片段（后续主链正常解析执行）；补全失败则原样
        返回，由 chat() 返回前清理层剥离残留并显示明确失败。仅在检测到截断时
        触发一次，不影响正常路径。
        """
        try:
            ttc = _detect_truncated_tool_call(text)
            if not ttc:
                return text
            _name, _snippet = ttc
            _heal = self.llm.generate(
                prompt=(
                    "你上一段输出中的工具调用被截断（未闭合，因输出长度限制"
                    "中途停止）。请补全该调用块：\n"
                    "若截断片段是 <tool_call> JSON，补全为完整 "
                    "<tool_call>{\"name\": \"工具名\", \"arguments\": {...}}"
                    "</tool_call>；\n"
                    "若截断片段是 [CALL_TOOL: 形式，补全为完整 "
                    "[CALL_TOOL:工具名 参数=值 ...]（工具名用英文，参数如 "
                    "path=、content=，补全缺失的 ] 与残缺字段）。\n"
                    "保持已输出部分内容不变，只补全缺失的闭合括号/引号与残缺"
                    "字段（path/content 必须完整）。不要输出任何其它内容。\n\n"
                    "截断片段如下：\n" + _snippet
                ),
                system_prompt=system_prompt,
                history=[],
                temperature=0.1,
                max_tokens=int(getattr(config, "DEFAULT_MAX_TOKENS", 2048) or 2048),
                get_logprobs=False,
            )
            _heal_text = str(getattr(_heal, "text", "") or "").strip()
            _fixed_call = self._parse_tool_calls(_heal_text)
            if not _fixed_call:
                logger.warning(
                    "TOOL_PARAM_FIX：截断工具调用补全失败（name=%s），"
                    "将剥离残留并明确报错", _name)
                return text
            _repl = _heal_text
            if _repl.startswith("[CALL_TOOL:"):
                # [CALL_TOOL: 硬截断修复：直接以补全文本替换截断前缀
                _start = text.rfind("[CALL_TOOL:")
                if _start >= 0:
                    text = text[:_start] + _repl
            else:
                if not _repl.startswith("<tool_call>"):
                    _repl = "<tool_call>" + _repl
                if not _repl.endswith("</tool_call>"):
                    _repl = _repl + "</tool_call>"
                _start = text.rfind("<tool_call>")
                if _start < 0:
                    _start = text.rfind("<工具调用>")
                if _start >= 0:
                    # 未闭合块延伸到文本末尾（_detect 用 \Z 匹配），整体替换
                    text = text[:_start] + _repl
            logger.warning(
                "TOOL_PARAM_FIX：截断工具调用修复重试成功（name=%s）",
                str(_fixed_call[0].get("name", _name)))
            return text
        except Exception as _exc:  # noqa: BLE001 —— 修复失败保留原文本由上层剥离
            logger.warning("TOOL_PARAM_FIX 修复重试异常（忽略）: %s", _exc)
            return text

    def _extract_math_expression(self, *args, **kwargs):
        # 从用户消息中提取数学表达式；非计算请求返回 None。
        return self._run_strategy('math_direct', 'extract_math_expression', *args, **kwargs)

    def _try_math_direct(self, *args, **kwargs):
        # 检测数学计算请求，强制走 calculator 工具返回结果；非计算请求返回 None。
        return self._run_strategy('math_direct', 'try_math_direct', *args, **kwargs)

    def _try_file_direct(self, text: str) -> Optional[tuple[str, str]]:
        """检测明确的“创建/写入文件”请求，强制走 file_write 工具，防模型谎报。

        返回 (回复文本, 写入路径)；非文件写入请求返回 None。
        """
        if remote_guard is not None and remote_guard.is_remote():
            # 远程受限：文件写入会触碰工作区，禁止直通（registry 允许清单亦兜底）
            return None
        if not text:
            return None
        # 复合任务（写文件后又要求运行/执行/爬取）不直通，交由 LLM 自主调度工具
        if self._COMPLEX_TASK_RE.search(text):
            return None
        m = self._FILE_WRITE_RE.search(text)
        if not m:
            return None
        fname = (m.group("fname") or "").strip("/\\")
        content = (m.group("content") or "").strip()
        content = re.sub(
            r"^(?:并|且)?\s*(?:写入|保存|写下|记录|填写|内容为|内容是|内容：)+", "", content,
        ).strip(" \t，。；、!！?？\"'")
        if not fname or not content:
            return None
        try:
            entry = self.tools.call("file_write", {"path": fname, "content": content})
        except Exception as exc:  # noqa: BLE001
            logger.warning("强制写文件失败: %s", exc)
            return None
        if not isinstance(entry, dict) or entry.get("status") != "ok":
            logger.warning("强制写文件未成功: %s", entry)
            return None
        result = entry.get("result") or {}
        path = result.get("path") or fname
        # 防幻觉：写入后立即用 verify_artifact 客观核验（存在且非空），未通过不宣称成功
        try:
            v = self.tools.call("verify_artifact", {"type": "file", "path": str(path)})
            vres = v.get("result", {}) if isinstance(v.get("result"), dict) else v
            if not vres.get("ok"):
                logger.warning("强制写文件后核验未通过: %s", vres)
                return None
        except Exception as exc:  # noqa: BLE001
            logger.warning("强制写文件后核验异常: %s", exc)
            return None
        return f"已写入文件：{path}", str(path)

    @staticmethod
    def _govern_on() -> bool:
        """P0-2 记忆治理总开关（默认 on；关闭即回滚到治理前口径）"""
        return bool(getattr(config, "MEMORY_GOVERN_ENABLED", True))

    def _govern_blocked(self, name: Any, content: Any) -> bool:
        """P0-2 检索侧质量门：元对话/自指类与测试口令/凭据类条目不得注入、不得直通。"""
        if not self._govern_on():
            return False
        mt_on = bool(getattr(config, "MEMORY_GOVERN_METATALK_FILTER", True))
        tk_on = bool(getattr(config, "MEMORY_GOVERN_SECRET_BLOCK", True))
        if not mt_on and not tk_on:
            return False
        txt = "%s %s" % (name or "", content or "")
        if mt_on and self._GOVERN_METATALK_RE.search(txt):
            return True
        if tk_on:
            for m in self._GOVERN_TESTTOKEN_RE.finditer(txt):
                tok = m.group(0)
                if len(tok) >= 6 and re.search(r"\d{2,}", tok):
                    return True
            if self._GOVERN_CRED_RE.search(txt):
                return True
        return False

    @staticmethod
    def _govern_decay(created_at: Any) -> float:
        """P0-2 时间衰减：陈旧条目相似度折减（半衰期可配，折减下限 MEMORY_GOVERN_DECAY_FLOOR）。

        P3-2（2026-09-26）衰减统一：MEMORY_P3_ENABLED 与 MEMORY_P3_RECENCY_UNIFY
        同时为真时恒返回 1.0（不再折减）——同一 created_at 的时效折减统一由 KG
        检索层（knowledge_graph._p3_apply_temporal → temporal_graph.recency_factor）
        承担，消除"认知层 + KG 层"对同一条目的双重衰减。两个开关默认均为 False，
        故默认行为与改造前逐位一致（一键回滚）。
        """
        try:
            if bool(getattr(config, "MEMORY_P3_ENABLED", False)) and \
                    bool(getattr(config, "MEMORY_P3_RECENCY_UNIFY", False)):
                return 1.0
        except Exception:  # noqa: BLE001
            pass
        try:
            raw = str(created_at or "").strip()
            if not raw:
                return 1.0
            ts = None
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f",
                        "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    ts = datetime.strptime(raw[:26], fmt)
                    break
                except Exception:  # noqa: BLE001
                    continue
            if ts is None:
                return 1.0
            half = float(getattr(config, "MEMORY_GOVERN_DECAY_HALFLIFE_DAYS", 180) or 180)
            floor = float(getattr(config, "MEMORY_GOVERN_DECAY_FLOOR", 0.85) or 0.85)
            if half <= 0:
                return 1.0
            age_days = max(0.0, (datetime.now() - ts).total_seconds() / 86400.0)
            return max(min(floor, 1.0), min(1.0, 0.5 ** (age_days / half)))
        except Exception:  # noqa: BLE001
            return 1.0

    @staticmethod
    def _govern_dup_key(name: Any, content: Any) -> str:
        """P0-2 同源指纹：标题归一化 + 正文前段归一化（同源条目只保留高分一条）。"""
        def _n(s: Any) -> str:
            return re.sub(r"[\W_]+", "", str(s or ""), flags=re.UNICODE).lower()
        return "%s|%s" % (_n(name)[:40], _n(content)[:120])
