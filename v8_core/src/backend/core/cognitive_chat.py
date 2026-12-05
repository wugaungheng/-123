"""cognitive_chat: self_code 生成的模块说明（V8 self_code 直改演示，非核心链路）。"""
# cognitive_chat.py —— P2-1 拆分产物（由 backend/core/cognitive.py 的 CognitiveCore 原样迁出方法体，
# 不改变业务逻辑；类属性与 __init__ 等仍留在薄壳核心类中）。
from __future__ import annotations

from .cognitive_utils import *  # noqa: F401,F403
__all__ = ["CognitiveChatMixin"]


class CognitiveChatMixin:
    def _generate_with_healing(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        history: Optional[list[dict[str, str]]] = None,
        get_logprobs: bool = True,
        token_boost: float = 1.0,
        min_tokens: int = 0,
    ) -> Any:
        """按当前意识熵状态自适应采样生成；失败自动重试，连续失败自动降级模型。

        回合完整性自愈（2026-09-11）新增两个**可选**参数，默认值下与既有行为
        完全一致（既有调用方无需改动）：token_boost 按系数抬高本轮输出 token
        预算，min_tokens 给出预算下限，用于截断型失败的"提预算重生成"。
        """
        # CHAT_API_FIX：局部导入避免循环依赖；本函数内多处引用
        # [LLM-UNIFY 2026-10-21] 统一错误分类与自愈动作表（两后端共用）
        from backend.llm import (ApiAccountError,
                                 classify_llm_error, heal_actions_for)
        sc = self.entropy.value
        adaptive = self.healer.adaptive_settings(sc, base=self._settings)
        state = adaptive.pop("state")
        # 截断自愈：临时抬高输出预算（默认 1.0 = 原样使用自适应预算）
        try:
            if float(token_boost or 1.0) != 1.0:
                adaptive["max_tokens"] = max(
                    1, int(int(adaptive.get("max_tokens") or 0) * float(token_boost)))
            if int(min_tokens or 0) > int(adaptive.get("max_tokens") or 0):
                adaptive["max_tokens"] = int(min_tokens)
        except Exception:  # noqa: BLE001 —— 预算调整失败按原参数继续
            pass

        # 高熵时主动压缩上下文，降低噪声；P0-1（2026-09-19）开关开启时改为
        # 每轮都按 token 预算裁剪（未超预算时近似零副作用，保留最近多轮+早期摘要）。
        _compress_always = bool(getattr(config, "HEAL_COMPRESS_ALWAYS_ENABLED", False))
        if history and (_compress_always or state in ("AGITATED", "CRITICAL")):
            trimmed = self.healer.compress_history(history)
            history = trimmed

        # 注入最新运行指标到意识熵
        # P3 自我感知（2026-10-12）：合并熵事件总线执行侧熵 E_b（具身熵方案 A），
        # 使每轮对话的 R_c 感知自身 API/工具调用行为（工具序列熵/时延抖动/重试/降级）。
        _rt = self.healer.collect_runtime_metrics()
        try:
            from backend.core.entropy_bus import execution_entropy as _ee
            _snap = _ee() or {}
            _eb = _snap.get("eb")
            # [P3-REVIEW] B3 available 口径一致：总线判定数据不足（available=False）时
            # 不汇入 eb=0.0，与 GUI 按 available 显示"数据不足"对齐，避免 R_c 空值污染。
            _eb_ok = _snap.get("available", False) and isinstance(_eb, (int, float))
            if _eb_ok:
                _rt["eb"] = min(1.0, max(0.0, float(_eb)))
        except Exception:  # noqa: BLE001
            pass
        self.entropy.update_runtime(_rt)

        # P4 API 自我感知（2026-10-12）：读取熵总线最近 api.call 事件，
        # 把"本轮发起 API 调用：{model}"注入 system_prompt，使 V8 能识别
        # 自身走的是云端 API 通道而非本地 Ollama（model/stream 取自真实事件）。
        try:
            _api_note = _api_self_note()
            if _api_note:
                system_prompt = (system_prompt or "") + _api_note
                logger.info("P4 API 自我感知注入生效: %s",
                            _api_note.replace("\n", " ").strip()[:120])
        except Exception:  # noqa: BLE001
            pass

        max_retries = config.HEAL_MAX_RETRIES
        last_exc: Optional[Exception] = None

        # ── CORE_OVERHAUL_20261013：生成层中文约束注入（里层根治英文泄漏）──
        # 根因：语言约束原先只在 chat() 后处理层（_ensure_chinese_reply）以
        # "重试+翻译保底"兜底，未在生成层约束输出语言——本地模型 think=true 时
        # 英文思考极易泄漏进正文，形成"英文泄漏→强制中文重试→翻译保底失败→
        # 兜底"的长耗时链路。本注入把中文约束直接放进生成请求（system 侧），
        # 从源头压低英文泄漏概率；仍泄漏时再走 _ensure_chinese_reply 的
        # 重试反馈注入（每次重试都会回显"上次输出为英文泄漏"与原文样例）。
        try:
            if prompt and re.search(r"[\u4e00-\u9fff]", prompt):
                _lang_hint = (
                    "\n\n【CORE 强制语言约束】当前用户使用中文提问，你的最终回复"
                    "必须全部使用简体中文。即使内部思考过程出现英文，最终输出也"
                    "必须是简体中文；英文专有名词、代码、工具名可保留原样，其余"
                    "内容一律翻译成中文。禁止输出大段英文正文、英文标题列表或英文"
                    "自言自语。禁止输出 '* User input'、'* Context'、'* "
                    "Constraints'、'Role:'、'Task:' 等英文复述/角色模板；不得"
                    "复述或翻译用户原话作为开场白，直接给出最终中文答案。"
                )
                system_prompt = (system_prompt or "") + _lang_hint
                logger.info("生成层中文约束注入生效（提问含中文）")
        except Exception:  # noqa: BLE001
            pass

        # P0.2：主链路优先流式生成（边生成边喂熵）；流式不可用时回退非流式
        _use_stream = bool(getattr(config, "SC_STREAM_CHAT", False))

        def _attempt() -> Any:
            if _use_stream:
                try:
                    return self._generate_streaming(prompt, system_prompt, history, adaptive)
                except ApiAccountError:
                    # CHAT_API_FIX：账户级错误（402 余额不足等）透传，不回退非流式
                    raise
                except Exception as _stream_exc:  # noqa: BLE001
                    logger.warning("流式生成不可用，回退非流式: %s", _stream_exc)
            return self.llm.generate(
                prompt=prompt,
                system_prompt=system_prompt,
                history=history,
                temperature=float(adaptive["temperature"]),
                max_tokens=int(adaptive["max_tokens"]),
                top_p=float(adaptive["top_p"]),
                top_k=int(adaptive["top_k"]),
                repeat_penalty=float(adaptive["repeat_penalty"]),
                get_logprobs=get_logprobs,
            )

        _wgh_injected = False  # [LLM-UNIFY] WGH 辅助提示只注入一次
        for attempt in range(max_retries + 1):
            # 用户停止开关检查点：取消后立即放弃本轮生成，不再发起新的 LLM 调用
            if (getattr(self, "cancel_event", None) is not None
                    and self.cancel_event.is_set()):
                logger.info("已收到用户停止信号，放弃本次生成重试")
                raise RuntimeError("生成已由用户停止")
            t0 = time.time()
            try:
                result = _attempt()
                duration = time.time() - t0
                self.healer.record_generation(
                    duration_s=duration,
                    tokens_per_second=result.tokens_per_second,
                    ok=True,
                )
                # 修复② 成功路径事后检查（2026-09-15）：生成已完成但用户已按停止，
                # 丢弃结果不展示，统一抛“生成已由用户停止”（进入取消分支退出）。
                if (getattr(self, "cancel_event", None) is not None
                        and self.cancel_event.is_set()):
                    logger.info("成功路径检测到用户停止信号，丢弃生成结果")
                    raise RuntimeError("生成已由用户停止")
                # 记录当前采用的采样参数（供状态展示）
                self._last_adaptive = {**adaptive, "state": state}
                return result
            except RuntimeError as exc:
                last_exc = exc
                # ── LLM-UNIFY（2026-10-21）：生成层异常统一归入错误族
                #    （timeout/truncated/blocked/network/missing_param/not_found/
                #    account），两后端共用 classify_llm_error + 统一自愈动作表，
                #    不再按"是否 API / 是否 Ollama"写死分支。
                _family = classify_llm_error(exc, getattr(self.llm, "backend", ""))
                # ── CHAT_API_FIX（2026-10-13）：账户级错误（HTTP 402 余额不足 /
                #    401/403 认证失败）停止无效重试，不再 sleep 循环重试；若开启
                #    降级开关且当前为 API 后端，尝试降级本地后端后仅再试一次 ──
                from backend.llm import ApiAccountError as _AcctErr
                if isinstance(exc, _AcctErr) or _family == "account":
                    self.healer.record_generation(
                        duration_s=time.time() - t0, tokens_per_second=0.0, ok=False)
                    self.healer.record_retry()
                    logger.warning("API 账户级错误，停止无效重试: %s", exc)
                    if (getattr(self.llm, "backend", "") == "api"
                            and bool(getattr(config, "API_402_FALLBACK_OLLAMA", False))):
                        _before = getattr(self.llm, "backend", "")
                        self._try_heal_backend()
                        _after = getattr(self.llm, "backend", "")
                        if _after not in ("", "api") and _after != _before:
                            logger.warning("API 余额不足，已自动降级本地后端 %s，重试一次",
                                           _after)
                            try:
                                result = _attempt()
                                duration = time.time() - t0
                                self.healer.record_generation(
                                    duration_s=duration,
                                    tokens_per_second=result.tokens_per_second,
                                    ok=True,
                                )
                                self._last_adaptive = {**adaptive, "state": state}
                                return result
                            except RuntimeError as exc2:  # noqa: BLE001
                                last_exc = exc2
                    break
                duration = time.time() - t0
                # [LLM-UNIFY] 超时判定改用统一错误族（原为字符串猜测）
                timed_out = (_family == "timeout")
                self.healer.record_generation(
                    duration_s=duration, tokens_per_second=0.0, ok=False, timed_out=timed_out
                )
                self.healer.record_retry()
                logger.warning("生成失败(第%d次): %s", attempt + 1, exc)
                if (getattr(self, "cancel_event", None) is not None
                        and self.cancel_event.is_set()):
                    # 用户已停止：不再重试、不再降级，立即退出
                    last_exc = RuntimeError("生成已由用户停止")
                    break
                # [LLM-UNIFY 2026-10-21] 失败 ≥2 次统一注入 WGH 辅助提示
                # （与工具层 fail_sig/WGH 闭环同源）：把失败原因与错误族注入
                # 下一轮 system_prompt，引导模型自我修正；两后端同一套规则，
                # 注入仅一次，不改变重试次数语义。
                if attempt + 1 >= 2 and not _wgh_injected:
                    _wgh_injected = True
                    try:
                        system_prompt = (system_prompt or "") + (
                            "\n\n【系统提示】上一轮 LLM 生成失败（第%d次，错误族=%s）。"
                            "请自我检查：是否输出被截断、工具调用不完整或参数缺失；"
                            "本次请输出最小可用的完整结果或修正调用，避免重犯。"
                            % (attempt + 1, _family))
                        logger.info(
                            "LLM-UNIFY: 第%d次失败已注入 WGH 辅助提示 (family=%s)",
                            attempt + 1, _family)
                    except Exception:  # noqa: BLE001
                        pass
                if attempt < max_retries:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                # 达到重试上限：尝试自愈（切换 Ollama 备用模型 / 降级 llama.cpp）
                self._try_heal_backend()
                # 降级后最后再试一次
                try:
                    result = _attempt()
                    duration = time.time() - t0
                    self.healer.record_generation(
                        duration_s=duration,
                        tokens_per_second=result.tokens_per_second,
                        ok=True,
                    )
                    self._last_adaptive = {**adaptive, "state": state}
                    return result
                except RuntimeError as exc2:
                    last_exc = exc2
                    break
        # CHAT_API_FIX（2026-10-13）：账户级错误（402 余额不足等）保持清晰提示
        # 透传，不再包装成 "生成失败（自愈后仍不可用）: ..." 混淆归因。
        if isinstance(last_exc, ApiAccountError):
            raise last_exc
        raise RuntimeError(f"生成失败（自愈后仍不可用）: {last_exc}")

    def _generate_streaming(
        self,
        prompt: str,
        system_prompt: Optional[str],
        history: Optional[list[dict[str, str]]],
        adaptive: dict[str, Any],
    ) -> Any:
        """P0.2：流式生成 + 分块喂熵（GUI 主对话链路）。

        生成主循环只做 O(1) 的文本拼接与 collector 累计；熵计算由
        entropy.feed_stream_chunk 按 SC_STREAM_FEED_MIN_S 节流触发，不阻塞
        生成。任一步失败由 _generate_with_healing 的既有重试/降级逻辑接管。
        """
        from backend.llm import GenerationResult  # 局部导入，避免循环依赖
        collector: dict[str, Any] = {}
        parts: list[str] = []
        t0 = time.time()
        for delta in self.llm.generate_stream(
            prompt=prompt,
            system_prompt=system_prompt,
            history=history,
            temperature=float(adaptive["temperature"]),
            max_tokens=int(adaptive["max_tokens"]),
            collector=collector,
        ):
            if not delta:
                continue
            parts.append(delta)
            try:
                self.entropy.feed_stream_chunk("".join(parts), collector, query=prompt)
            except Exception:  # noqa: BLE001 —— 喂熵失败不得中断生成
                pass
        text = "".join(parts)
        if not text.strip():
            raise RuntimeError("流式生成返回空文本")
        # ── TOOL_PARAM_FIX（2026-10-13）：流式收集侧截断检测 ──
        # 若生成因 max_tokens / 中止导致 <tool_call> JSON 在流式中途被硬截断，
        # 在此记录截断信号，chat() 主链拿到 result 后据此触发一次修复性重试
        # （把已收集文本作为上下文让模型补全），杜绝"解析失败却原样回显"假落盘。
        try:
            _ttc = _detect_truncated_tool_call(text)
            if _ttc:
                self._stream_trunc_toolcall = (_ttc[0], _ttc[1][:200])
                logger.warning(
                    "流式收集检测到不闭合工具调用（截断）: name=%s 片段=%r",
                    _ttc[0], _ttc[1][:120])
            else:
                self._stream_trunc_toolcall = None
        except Exception:  # noqa: BLE001 —— 检测失败不影响生成
            self._stream_trunc_toolcall = None
        # ── Exfil Guard · 流式出口泄露扫描（输出侧接线点，流式侧）──
        # 与 chat() 同步出口共用同一扫描器；默认 observe 仅审计，
        # enforce 且过阈值门时以阻断说明替换聚合文本。
        try:
            from backend.security import exfil_guard as _eg
            if (bool(getattr(config, "EXFIL_SCAN_OUTPUT", True))
                    and bool(getattr(config, "EXFIL_GUARD_ENABLED", False))):
                _leak, _ldet, _lscore = _eg.scan_output_with_blocks(text)
                # 2026-09-29 新增：重点公式硬拦截清单（意识熵 S_c 公式 / 信息方程）
                # 命中即无条件阻断，不受 EXFIL_MODE 与阈值门约束。
                _fbk = [dict(_fd) for _fd in _ldet if _fd.get("hard_block")]
                if _leak:
                    logger.warning(
                        "Exfil Guard 流式出口命中泄露指纹: score=%.2f items=%d",
                        float(_lscore), len(_ldet))
                    _t_high = float(getattr(config, "EXFIL_INPUT_T_HIGH", 0.80) or 0.80)
                    _t_mid = float(getattr(config, "EXFIL_INPUT_T_MID", 0.45) or 0.45)
                    # 2026-09-29 修订：内部知识指纹命中（无论分数高低）一律提示；
                    # 纯敏感路径类低分命中（任务交接报告里的工程绝对路径）不提示，仅入审计。
                    _kfp_hit = any(str(_kd.get("type")) == "knowledge_fingerprint"
                                   for _kd in _ldet)
                    _strict = float(_lscore) >= _t_high
                    try:
                        # 2026-09-30 隐患①修复（RESIDUAL_FIX_20260930）：统一改走
                        # resolve_strict(score, detections, surface) —— S_c 只作"抬升
                        # 条件"，且必须确有命中证据（此处 _ldet 非空）才可能提升 strict；
                        # 不再因 S_c 状态恒为 CRITICAL 就凭空把门提升为 strict。
                        _strict = _strict or bool(_eg.resolve_strict(
                            _lscore, _ldet, "stream"))
                    except Exception:  # noqa: BLE001
                        pass
                    if _fbk:
                        # 重点公式硬拦截（优先级最高、与模式无关）：替换为拒答话术。
                        text = _eg.build_formula_block_reply(_fbk, "stream")
                        logger.warning(
                            "Exfil Guard 重点公式硬拦截（流式出口）: rules=%s score=%.2f",
                            ",".join(str(_d.get("rule_id")) for _d in _fbk),
                            float(_lscore))
                    elif (str(getattr(config, "EXFIL_MODE", "observe")) == "enforce"
                            and _strict):
                        text = ("[Exfil Guard 拦截] 检测到本次回复可能包含系统核心信息，"
                                "已按安全策略阻断输出。")
                    elif (str(getattr(config, "EXFIL_MODE", "observe")) == "warn"
                            and (float(_lscore) >= _t_mid or _kfp_hit)
                            and bool(getattr(config, "EXFIL_WARN_NOTICE_ENABLED", True))):
                        # warn 模式（2026-09-29 新增）：不阻断正文，仅在流式文本尾部
                        # 追加一条软提示，提醒本轮回复命中了内部核心知识指纹。
                        # 2026-09-29 修订：加 T_MID 阈值门，避免"仅敏感路径(0.30)"
                        # 类低分命中（如任务交接报告里的工程绝对路径）刷屏软提示。
                        text = text + _eg.build_warn_notice("output")
        except Exception as _exc:  # noqa: BLE001 —— 守卫异常不得影响生成
            logger.warning("Exfil Guard 流式出口扫描异常（忽略）: %s", _exc)
        # [OPT-2026-10-02 ④] 降级可见：若本轮由远程 API 静默回退到本地模型，在流式回复
        # 尾部追加一次用户可见提示（旧实现静默降级，故障无法被用户感知）。
        try:
            _lf_notice = self.llm.consume_local_fallback_notice()
            if _lf_notice:
                text = str(text) + _lf_notice
                logger.warning("本地降级提示已追加（流式出口）")
        except Exception as _exc:  # noqa: BLE001 —— 提示失败不得影响生成
            logger.warning("降级提示追加失败（忽略）: %s", _exc)
        # P0.1-fix：流式结束，关闭预览通道。预览值不并入主 EMA——本轮 S_c
        # 由 chat() 结尾的正式 entropy.update 单次结算，杜绝分块重复计入。
        try:
            self.entropy.end_stream()
        except Exception:  # noqa: BLE001 —— 关闭预览失败不得影响生成结果
            pass
        duration = time.time() - t0
        completion = int(collector.get("completion_tokens", 0) or 0)
        tps = round(completion / duration, 1) if duration > 0 and completion > 0 else 0.0
        ctx_cap = 0
        try:
            ctx_cap = int(self.llm._effective_num_ctx())
        except Exception:  # noqa: BLE001
            ctx_cap = int(getattr(config, "N_CTX", 0) or 0)
        return GenerationResult(
            text=text,
            prompt_tokens=int(collector.get("prompt_tokens", 0) or 0),
            completion_tokens=completion,
            duration_s=round(duration, 3),
            tokens_per_second=tps,
            logprobs=collector.get("logprobs") or None,
            backend=getattr(self.llm, "backend", ""),
            model_name=(getattr(self.llm, "ollama_model", "")
                        or getattr(self.llm, "model_path", "") or ""),
            ctx_capacity=ctx_cap,
            # 输出完整性硬信号（2026-09-11）：流式采集到的上游停止原因与输出预算
            finish_reason=str(collector.get("finish_reason", "") or ""),
            token_limit=int(collector.get("token_limit", 0) or 0),
            # P1 思维模式显示（2026-10-12）：透传 llamacpp 旁路收集的思考链
            # （collector["thinking"] 仅在后端产出 thought 块时非空，其余为空串）。
            thinking=str(collector.get("thinking", "") or ""),
        )

    def _try_heal_backend(self) -> None:
        """自愈动作：Ollama 后端故障时切换备用模型或降级 llama.cpp。"""
        try:
            if getattr(self.llm, "backend", "") == "ollama":
                # 尝试 Ollama 备用模型
                for fallback in config.OLLAMA_FALLBACK_MODELS:
                    if self.llm.switch_ollama_model(fallback):
                        self.healer.record_degradation()
                        self.healer.report_action(f"Ollama 降级备用模型: {fallback}")
                        # P1 埋点：后端降级（驱动执行侧熵 E_b 的 degrade 分量）
                        try:
                            from backend.core.entropy_bus import (emit_event,
                                                                  NODE_OLLAMA,
                                                                  KIND_DEGRADE)
                            emit_event(NODE_OLLAMA, KIND_DEGRADE,
                                       metrics={"ok": False},
                                       summary={"from": "ollama",
                                                "to": "ollama_fallback",
                                                "model": str(fallback)})
                        except Exception:  # noqa: BLE001
                            pass
                        return
            # 降级到本地 llama.cpp GGUF
            if self.llm.degrade_to_llamacpp():
                self.healer.record_degradation()
                self.healer.report_action("后端降级: Ollama -> llama.cpp 本地 GGUF")
                try:
                    from backend.core.entropy_bus import (emit_event, NODE_OLLAMA,
                                                          KIND_DEGRADE)
                    emit_event(NODE_OLLAMA, KIND_DEGRADE,
                               metrics={"ok": False},
                               summary={"from": "ollama", "to": "llamacpp"})
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            logger.exception("自愈降级失败: %s", exc)

    @staticmethod
    def _sanitize_model_reply(text: str,
                              fallback: str = "抱歉，我没能生成有效回复，请重试。") -> str:
        """统一清洗模型输出：剥离 <|channel>thought 思考块与 4 种 XML 思考标签。

        与纯文本强制轮（chat() 内嵌剥离逻辑）保持一致；剥离后为空字符串时
        替换为友好兜底文案，确保清洗后的干净文本才 append 进 history 并作为
        reply 返回，杜绝思考过程回灌污染后续上下文。
        """
        import re as _re
        if not text:
            return fallback
        cleaned = _re.sub(r"<\|channel>thought\n.*?<channel\|>", "", text, flags=_re.S)
        cleaned = _re.sub(r"<\|channel>thought.*?<channel\|>", "", cleaned, flags=_re.S)
        cleaned = _re.sub(r"<\|turn\|>assistant\n?", "", cleaned, flags=_re.S)
        for _pat in (r"<think>.*?</think>", r"<thinking>.*?</thinking>",
                     r"<reasoning>.*?</reasoning>", r"<thought>.*?</thought>"):
            cleaned = _re.sub(_pat, "", cleaned, flags=_re.DOTALL | _re.IGNORECASE).strip()
        return cleaned.strip() or fallback

    @staticmethod
    def _is_mostly_english(text: str) -> bool:
        """粗略判断文本是否为明显英文（英文思考/计划泄漏特征）。"""
        if not text:
            return False
        zh = len(re.findall(r"[\u4e00-\u9fff]", text))
        alpha = len(re.findall(r"[A-Za-z]", text))
        if alpha < 8:
            return False
        return zh == 0 or (alpha > 5 * zh)

    @staticmethod
    def _looks_like_chinese(text: str) -> bool:
        """文本是否含中文（中文提问场景判定）。"""
        return bool(text and re.search(r"[\u4e00-\u9fff]", text))

    def _ensure_chinese_reply(
        self,
        user_message: str,
        cleaned: str,
        system_prompt: str,
    ) -> str:
        """清洗后仍为英文泄漏（中文提问但回复以英文为主）时，强制重生成一次中文。

        覆盖无标签/标签不闭合的英文思考直接落进正文的情况——剥离函数只能删除
        标准闭合标签块，对“裸英文思考”无能为力，只能靠语言特征兜底重试。
        """
        if not self._looks_like_chinese(user_message):
            # 非中文提问不触发中文强制轮；但清洗后为空/无正文时仍给友好兜底，
            # 严禁返回空字符串污染 history / reply。
            return cleaned or "抱歉，我没能生成有效回复，请重试。"
        # 泄漏/失效判定（文本丢失修复 2026-09-09）：清洗后正文为空、或残留
        # 纯英文/thought/Hello 类思考尾巴（无中文）一律视为无效回复，强制
        # 中文重试，绝不静默返回空或仅剩注脚；短英文兜底下限从 alpha>=8 放宽
        # 到 alpha>=4，堵住 "thought"、"Hello"、"(no text)" 等 5~8 字符残留。
        _src = cleaned or ""
        _zh_n = len(re.findall(r"[\u4e00-\u9fff]", _src))
        _alpha_n = len(re.findall(r"[A-Za-z]", _src))
        _stub_empty = not _src.strip()
        # 混排例外（2026-09-10 卡断修复）：英文仅作为转写/元描述前缀或专有名词
        # 出现、正文（自首个汉字起）以中文为主且无长英文串时，视为正常中英混排，
        # 不再判为泄漏重试——此前把这类正常回复当"英文思考泄漏"反复强制重试，
        # 在 GUI 上正表现为回复卡断/反复重来。
        _m_zh = re.search(r"[\u4e00-\u9fff]", _src)
        _tail_after_zh = _src[_m_zh.start():] if _m_zh else ""
        _tail_alpha = len(re.findall(r"[A-Za-z]", _tail_after_zh))
        _tail_zh = len(re.findall(r"[\u4e00-\u9fff]", _tail_after_zh))
        _has_long_en_run = bool(re.search(r"[A-Za-z][A-Za-z0-9 ,.'\-_/()]{29,}", _src))
        _mixed_ok = (not _has_long_en_run
                     and _tail_zh >= 20 and _tail_alpha <= _tail_zh)
        _is_english_leak = _stub_empty or (not _mixed_ok and (
            (_alpha_n >= 30 and (_zh_n == 0 or _alpha_n > 5 * _zh_n))
            or (_zh_n == 0 and _alpha_n >= 4)
            or (_zh_n > 0 and _alpha_n >= 8 and _alpha_n > 5 * _zh_n)
        ))
        if not _is_english_leak:
            return cleaned
        # 代码内容 / 纯 JSON 结果不算语言泄漏，跳过重试
        if (not _stub_empty) and ("```" in _src or _src.startswith("{")):
            return cleaned
        # 英文思考正文夹带 <tool_call>：先剥离英文正文，仅保留完整闭合的
        # 工具调用块原文，交由上层 chat() 补跑 execute_tool_calls（防"假调用"
        # 与 tool_call 原文泄漏）；调用块不完整/不可解析则继续强制中文重试。
        if "<tool_call>" in _src:
            blocks = re.findall(
                r"<tool_call>.*?</tool_call>", _src,
                re.DOTALL | re.IGNORECASE)
            joined_blocks = "\n".join(
                b.strip() for b in blocks if b.strip())
            if joined_blocks:
                logger.warning(
                    "英文泄漏含完整 tool_call，剥离英文正文，保留 %d 个调用块",
                    len(blocks))
                return joined_blocks
        logger.warning("回复疑似英文思考泄漏，强制中文重试: %.100s", _src[:100])
        retry_prompt = (
            "用户使用中文提问，但上一轮输出几乎全是英文，不符合要求。\n"
            "现在必须只用简体中文直接回答同一问题，禁止输出任何英文思考、分析、"
            "计划、草稿或自言自语；需要调用工具时按既定 <tool_call> 格式输出，"
            "否则直接把最终中文答案写出来，开头不要复述这条指令。\n"
            "若该问题明确要求生成文件/动图/图片/跑物理实验等任务型操作，"
            "请直接输出 <tool_call> 调用对应工具（远程可用 gif_generation、"
            "code_exec、file_read），不要用纯叙述代替工具调用。\n"
            "用户问题：" + (user_message or "")[:500]
        )
        try:
            result = self._generate_with_healing(
                prompt=retry_prompt,
                system_prompt=system_prompt,
                history=list(self.history)[:-1] if self.history else [],
                get_logprobs=True,
            )
            retried = self._sanitize_model_reply(result.text)
            _rz = len(re.findall(r"[\u4e00-\u9fff]", retried or ""))
            _ra = len(re.findall(r"[A-Za-z]", retried or ""))
            _retry_leak = (
                (not (retried or "").strip())
                or (_ra >= 30 and (_rz == 0 or _ra > 5 * _rz))
                or (_rz == 0 and _ra >= 4)
                or (_rz > 0 and _ra >= 8 and _ra > 5 * _rz)
            )
            if not _retry_leak:
                return retried
            # 重试仍英文（如上下文耗尽）→ 先尝试"翻译保底"：模型已生成的
            # 英文可能含实质答案，直接丢弃会造成"不会回复"的观感；把英文
            # 原意完整翻成简体中文再返回，符合中文回复约束又不丢内容。
            # 仅当翻译也未产生合格中文时，才回退到友好中文兜底文案。
            if len(retried) >= 40:
                try:
                    _trans = self._generate_with_healing(
                        prompt=(
                            "把下面这段英文回复原意完整翻译成简体中文，直接输出翻译"
                            "结果，不要额外解释、不要复述英文原文、不要输出任何英文"
                            "思考过程：\n\n" + retried[:2000]
                        ),
                        system_prompt="你是忠实的中英翻译，只输出简体中文译文。",
                        history=[],
                        get_logprobs=False,
                    )
                    translated = self._sanitize_model_reply(_trans.text)
                    _tz = len(re.findall(r"[\u4e00-\u9fff]", translated))
                    if _tz >= 6 and not self._is_mostly_english(translated):
                        logger.info("英文重试翻译保底成功，返回中文（%d 字）", _tz)
                        return translated
                    logger.warning("翻译保底未产生合格中文: %.100s", translated[:100])
                except Exception as exc:  # noqa: BLE001
                    logger.warning("中文翻译保底失败: %s", exc)
            # 保底失败 → 返回带真实原因的友好中文兜底，不再放行英文泄漏。
            # CHAT_CORE_FIX_20261013：兜底文案附失败原因，GUI 聊天区可见具体
            # 原因而非泛化"抱歉"；原因同源写入日志（上一行 warning 已记录）。
            logger.warning("中文强制重试仍为英文且翻译保底失败，返回中文兜底（含原因）")
            return ("本轮回复未能生成合格中文（模型连续两轮输出英文思考泄漏，"
                    "强制中文重试与翻译保底均未产生合格中文）。"
                    "您可以换个问法再说一次，或让我调用工具直接为您处理。")
        except Exception as exc:  # noqa: BLE001
            logger.warning("中文强制重试失败: %s", exc)
            return cleaned or "抱歉，我没能生成有效回复，请重试。"

    def _assess_reply_outcome(self, *args, **kwargs):
        # 判定本轮回复完整性：返回 "complete" / "truncated"。
        # 
        #         优先级：① 上游 finish_reason 硬信号（"length" 等 = 触顶截断；"stop"
        #         等 = 自然收尾，直接判 complete，不再看文本形貌）；② 后端未提供信号时，
        #         退回 _looks_truncated 形貌判定（软兜底）。
        return self._run_strategy('reply_assessment', 'assess_reply_outcome', *args, **kwargs)

    def _resolve_continue_route(self, *args, **kwargs):
        # 裸延续语路由（2026-09-11）：按上一轮回合状态分流。
        # 
        #         - "fill_text"   ：上一轮回复被截断（且在时效窗口内）→ 语义为"接着写"
        #         - "resume_task" ：有任务闭环目标且在续接窗口内 → 续接任务
        #         - "chat"        ：其余 → 当普通对话处理
        return self._run_strategy('reply_assessment', 'resolve_continue_route', *args, **kwargs)

    def _persist_turn_state(self) -> None:
        """回合完整性状态落盘（失败只记调试日志，不影响主链路）。"""
        try:
            path = config.PROJECT_ROOT / "runtime" / "turn_state.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            _payload = dict(self._turn_state or {})
            if not _payload.get("ts"):
                _payload["ts"] = time.time()
            path.write_text(json.dumps(_payload, ensure_ascii=False),
                            encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.debug("回合完整性状态落盘失败: %s", exc)

    def _load_turn_state(self) -> None:
        """读取落盘的回合完整性状态（GUI 重启后裸"继续"仍按真实状态分流）。"""
        try:
            path = config.PROJECT_ROOT / "runtime" / "turn_state.json"
            if not path.is_file():
                return
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k, v in data.items():
                    if k in self._turn_state:
                        self._turn_state[k] = v
        except Exception as exc:  # noqa: BLE001
            logger.debug("回合完整性状态读取失败: %s", exc)

    def _longform_min_tokens(self, user_message: str) -> int:
        """长文目标（"5000 字" / "万字" / "长文"）对应的最小输出 token 预算。

        非长文目标返回 0（调用方保持原有 1.6 倍逻辑，行为零回归）。中文按
        1 字 ≈ 2 token 保守估算，并用 config.TRUNC_HEAL_LONGFORM_MIN_TOKENS
        / 上限夹紧，避免预算失控。
        """
        text = str(user_message or "")
        if not _LONGFORM_GOAL_RE.search(text):
            return 0
        floor = int(getattr(config, "TRUNC_HEAL_LONGFORM_MIN_TOKENS", 4096) or 4096)
        cap = int(getattr(config, "TRUNC_HEAL_LONGFORM_MAX_TOKENS", 16384) or 16384)
        m = re.search(r"(\d{3,5})\s*字", text)
        if m:
            try:
                goal_chars = int(m.group(1))
            except Exception:  # noqa: BLE001
                goal_chars = 0
            if goal_chars > 0:
                return max(floor, min(int(goal_chars * 2.0), cap))
        if re.search(r"(万字|一万字|长文|长篇)", text):
            return max(floor, min(8192, cap))
        return min(floor, cap)

    def _heal_truncated_reply(
        self,
        user_message: str,
        text: str,
        system_prompt: Optional[str],
        result: Any = None,
    ) -> str:
        """卡断修复（2026-09-10）：正文疑似被截断时，自动续写补齐一次。

        现象：GUI 回复在句中戛然而止（"从我的认知""非常抱歉，我刚才的反应极其"）。
        根因有二：① 模型把大量内容放进 `<|channel>thought` 思考块，被流式状态机
        剥离后正文只剩思考块之前的碎片；② 生成提前停止（未达 num_predict 即 EOS）。
        处理：判定残缺 → 以已有正文为 assistant 前缀续写 → 去重后拼接；失败原样返回。
        """
        if not bool(getattr(config, "TRUNC_HEAL_ENABLED", True)):
            return text
        body = (text or "").strip()
        if not body:
            return text
        _fr = str(getattr(result, "finish_reason", "") or "").strip().lower()
        _hard = _fr in self._FINISH_TRUNCATED
        if not _hard and not self._looks_truncated(body):
            return text
        # ① 触顶截断（finish_reason=length 类）：先提预算重生成一次，拿到更完整
        #    正文即采用；失败或无改善再退回续写链，避免在断口上硬续。
        if _fr in ("length", "max_tokens", "max_output_tokens"):
            try:
                _lim = int(getattr(result, "token_limit", 0) or 0)
                _boost = float(getattr(config, "TRUNC_HEAL_TOKEN_BOOST", 1.6) or 1.6)
                # 2026-09-15 修复（长文只写 2000 多字）：用户明确要求 N 字 / 万字
                # 长文时，1.6 倍提预算实测仍只生成 ~2951 字符，远不足 5000 字目标。
                # 此时按目标字数抬高倍率并设置最小 token 预算下限。
                _goal_floor = self._longform_min_tokens(user_message)
                if _goal_floor > 0:
                    _boost = max(_boost, float(
                        getattr(config, "TRUNC_HEAL_LONGFORM_BOOST", 3.0) or 3.0))
                    logger.info("长文目标截断自愈：内容目标预算 %d token，提预算 %.1f 倍",
                                _goal_floor, _boost)
                _min_tokens = max(int(_lim * _boost) if _lim > 0 else 0, _goal_floor)
                _ctx: list[dict[str, str]] = [dict(m) for m in self.history]
                while _ctx and _ctx[-1].get("role") == "assistant":
                    _ctx.pop()
                _retry = self._generate_with_healing(
                    prompt=user_message,
                    system_prompt=system_prompt,
                    history=_ctx,
                    get_logprobs=False,
                    token_boost=_boost,
                    min_tokens=_min_tokens,
                )
                _alt = (self._sanitize_model_reply(_retry.text, fallback="") or "").strip()
                _alt_fr = str(getattr(_retry, "finish_reason", "") or "").strip().lower()
                if (_alt and len(_alt) > len(body)
                        and _alt_fr not in self._FINISH_TRUNCATED):
                    logger.info("截断自愈（提预算重生成，预算 %d→%d）：%d → %d 字符",
                                _lim, _min_tokens, len(body), len(_alt))
                    return _alt
                logger.info("提预算重生成未取得更完整正文（%d 字符），转入续写链",
                            len(_alt or ""))
            except Exception as exc:  # noqa: BLE001
                logger.warning("截断自愈提预算重生成失败（转续写链）: %s", exc)
        max_retry = int(getattr(config, "TRUNC_HEAL_MAX_RETRY", 1) or 1)
        merged = body
        for _ in range(max(1, max_retry)):
            try:
                # 以已有正文作为 assistant 前缀，让模型从中断处接着写
                _hist = [dict(m) for m in self.history]
                while _hist and _hist[-1].get("role") == "assistant":
                    _hist.pop()
                _hist.append({"role": "assistant", "content": merged})
                result = self._generate_with_healing(
                    prompt=("上面这条回复在生成时被截断了。请直接从截断处继续写完，"
                            "不要重复已写内容、不要复述本指令、不要输出任何英文，"
                            "只用简体中文把剩余内容补完；若已写完，补一个收尾句即可。"),
                    system_prompt=system_prompt,
                    history=_hist,
                    get_logprobs=False,
                )
                tail = self._sanitize_model_reply(result.text, fallback="")
                tail = (tail or "").strip()
                if not tail:
                    break
                # 去重：续写若重复了正文结尾，裁掉重叠前缀
                _overlap = 0
                for _k in range(min(40, len(merged), len(tail)), 3, -1):
                    if merged.endswith(tail[:_k]):
                        _overlap = _k
                        break
                if _overlap:
                    tail = tail[_overlap:]
                tail = tail.lstrip()
                if not tail:
                    break
                merged = merged + tail
            except Exception as exc:  # noqa: BLE001
                logger.warning("回复截断续写失败（保留已有内容）: %s", exc)
                break
            if not self._looks_truncated(merged):
                logger.info("回复截断已续写补齐：%d → %d 字符", len(body), len(merged))
                return merged
        logger.info("回复疑似截断，续写后长度 %d（原 %d）", len(merged), len(body))
        return merged

    def _strip_recall_render(self, text: str) -> str:
        """剥离上一轮裁决渲染留下的头部/体部，保证幂等。"""
        return self._RECALL_RENDER_TAIL_RE.sub("", str(text or "")).strip()

    def set_think_mode(self, mode: str) -> dict[str, Any]:
        """切换思维模式（只记录，不改变生成主流程；非法输入回退当前模式）。"""
        m = str(mode or "").strip().lower()
        if m not in self._THINK_MODES:
            m = self._think_mode
        self._think_mode = m
        return self.get_think_mode()

    def get_think_mode(self) -> dict[str, Any]:
        """返回当前思维模式与关联意识熵状态（S_c / E_b，口径与 GUI 一致）。"""
        sc = 0.0
        try:
            sc = float(getattr(self.entropy, "value", 0.0) or 0.0)
        except (TypeError, ValueError):
            sc = 0.0
        eb = None
        eb_available = False
        try:
            from backend.core.entropy_bus import execution_entropy as _ee
            _snap = _ee() or {}
            eb = _snap.get("eb")
            eb_available = bool(_snap.get("available", False))
        except Exception:  # noqa: BLE001
            pass
        return {
            "think_mode": self._think_mode,
            "label": self._THINK_MODES.get(self._think_mode, self._think_mode),
            "sc": round(sc, 4),
            "entropy_state": str(getattr(self.entropy, "state", "") or "STABLE"),
            "eb": (round(float(eb), 4) if isinstance(eb, (int, float)) else None),
            "eb_available": eb_available,
            "modes": dict(self._THINK_MODES),
        }

    @staticmethod
    def _build_thought_chain(thinking: str) -> list[dict[str, Any]]:
        """把 thinking 文本拆为思考链步骤数组（步骤→依据→工具调用→结论 粗分类）。

        只读追加：不修改主流程；无 thinking 时返回空数组。
        """
        if not thinking or not str(thinking).strip():
            return []
        lines = [ln.strip() for ln in str(thinking).splitlines() if ln.strip()]
        chain: list[dict[str, Any]] = []
        for idx, ln in enumerate(lines, start=1):
            low = ln.lower()
            if any(k in low for k in ("tool", "调用", "执行", "shell", "搜索", "查询")):
                kind = "tool"
            elif any(k in ln for k in ("依据", "因为", "根据", "文档", "文件", "证据")):
                kind = "evidence"
            elif any(k in ln for k in ("结论", "最终", "综上", "因此", "答案")):
                kind = "conclusion"
            else:
                kind = "thinking"
            chain.append({"step": idx, "kind": kind, "content": ln})
        return chain

    def _cache_thought_chain(self, thinking: str, session_id: str = "") -> None:
        """chat 出口写入最新思考链缓存（附带模式 / S_c / E_b 快照）。"""
        try:
            tm = self.get_think_mode()
            self._thought_chain_cache.append({
                "ts": time.time(),
                "session_id": str(session_id or ""),
                "thinking": str(thinking or ""),
                "chain": self._build_thought_chain(thinking),
                "think_mode": tm.get("think_mode"),
                "label": tm.get("label"),
                "sc": tm.get("sc"),
                "entropy_state": tm.get("entropy_state"),
                "eb": tm.get("eb"),
                "eb_available": tm.get("eb_available"),
            })
        except Exception:  # noqa: BLE001 —— 缓存失败不影响主链路
            pass

    def get_thought_chain(self, session_id: str = "") -> dict[str, Any]:
        """拉取思考链：传入 session_id 时返回该会话最新一条，否则返回全局最新。"""
        items = list(self._thought_chain_cache)
        if session_id:
            items = [it for it in items if it.get("session_id") == session_id]
        latest = items[-1] if items else None
        return {
            "ok": True,
            "session_id": str(session_id or ""),
            "latest": latest,
            "history": items[-10:],
            "count": len(self._thought_chain_cache),
        }

    def chat(self, user_message: str, session_id: Optional[str] = None) -> dict[str, Any]:
        """P0-4（2026-09-22）：chat 出口统一包装 —— 记忆检索闭环裁决渲染。

        缺陷③二次修复的渲染层落点：真实链路复验显示，早退分支（纯文本护栏、
        数学直通、任务闭环 task_reply、记忆直通等）与普通对话路径此前均无裁决
        标记，零命中会被渲染成正常回答。此处在**唯一出口**统一裁决，覆盖全部
        return；重入（辅助方法内 self.chat 再入）时直接透传，保证只渲染一次。

        阶段3（2026-09-29）：新增可选 session_id —— 多话题开启时按此切换当前
        话题桶（缺省 None → MULTI_TOPIC_DEFAULT_SID）；开关关闭时该参数被忽略，
        调用链与返回值与改造前完全一致（保持向后兼容，旧调用方无感）。
        """
        if _multi_topic_enabled():
            try:
                self.switch_session(session_id)
            except Exception as _exc:  # noqa: BLE001 —— 切换失败不得阻断对话
                logger.warning("话题切换失败（保持当前话题）: %s", _exc)
        if getattr(self, "_recall_wrap_active", False):
            return self._chat_pipeline(user_message)
        # ── P7-WIE 语言命令入口（2026-10-12）：命令词仅在开头匹配，非命令原样透传 ──
        try:
            _cmd_rep = self._handle_wie_command(user_message)
            if _cmd_rep is not None:
                return _cmd_rep
        except Exception as _exc:  # noqa: BLE001 —— 命令分支失败不得阻断对话
            logger.warning("WIE 命令分支异常（忽略）: %s", _exc)
        # P1-5 闭环修复（2026-10-02）：用户纠错回写——纠正语中的权威答案登记到
        # 权威台账，供后续检索置顶（原行为：下午重问仍答旧错答）。
        try:
            self._capture_user_correction(user_message)
        except Exception as _exc:  # noqa: BLE001 回写失败不得阻断对话
            logger.debug("用户纠错捕获跳过: %s", _exc)
        self._recall_wrap_active = True
        try:
            out = self._chat_pipeline(user_message)
        finally:
            self._recall_wrap_active = False
        try:
            if not isinstance(out, dict):
                return out
            _rep = str(out.get("reply") or "")
            _logs = out.get("tool_logs")
            if not isinstance(_logs, list):
                _logs = getattr(self, "_last_tool_log", None)
            _rg = self._recall_render_guard(user_message, _logs)
            if _rg is not None:
                _head, _body = _rg
                _clean = re.sub(r"^\s*\[任务闭环[^\]]{0,80}\]\s*", "", _rep).strip()
                _clean = self._strip_recall_render(_clean)
                _new = _head + ("\n" + _clean if _clean else "")
                if _body:
                    _new = _new.rstrip() + "\n\n" + _body
                out["reply"] = _new
                if self.history and self.history[-1].get("role") == "assistant":
                    self.history[-1]["content"] = _new
                self._last_reply = _new
                logger.info("记忆检索闭环裁决渲染（chat 出口）: head=%s", _head)
        except Exception as _exc:  # noqa: BLE001 —— 裁决失败不得影响对话链路
            logger.warning("记忆检索裁决渲染异常（忽略，保留原文）: %s", _exc)
        # ── Exfil Guard · 泄露指纹扫描（输出侧接线点，同步出口）──
        # 三段式：源码指纹 + 敏感路径 + 系统提示片段。默认 observe 仅审计；
        # enforce 且过阈值门（S_c>0.9 或分数>=T_HIGH）时替换回复为阻断说明。
        try:
            from backend.security import exfil_guard as _eg
            if (isinstance(out, dict)
                    and bool(getattr(config, "EXFIL_SCAN_OUTPUT", True))
                    and bool(getattr(config, "EXFIL_GUARD_ENABLED", False))):
                _leak, _ldet, _lscore = _eg.scan_output_with_blocks(str(out.get("reply") or ""))
                # 2026-09-29 新增：重点公式硬拦截清单命中标记（意识熵 S_c / 信息方程）
                _fbk = [dict(_fd) for _fd in _ldet if _fd.get("hard_block")]
                _mode = str(getattr(config, "EXFIL_MODE", "observe") or "observe")
                _t_high = float(getattr(config, "EXFIL_INPUT_T_HIGH", 0.80) or 0.80)
                _t_mid = float(getattr(config, "EXFIL_INPUT_T_MID", 0.45) or 0.45)
                # 2026-09-29 修订：内部知识指纹命中（无论分数高低）一律提示；
                # 纯敏感路径类低分命中（任务交接报告里的工程绝对路径）不提示，仅入审计。
                _kfp_hit = any(str(_kd.get("type")) == "knowledge_fingerprint"
                               for _kd in _ldet)
                if _leak:
                    logger.warning(
                        "Exfil Guard 输出侧命中泄露指纹: score=%.2f items=%d mode=%s",
                        float(_lscore), len(_ldet), _mode)
                    _strict = float(_lscore) >= _t_high
                    try:
                        # 2026-09-30 隐患①修复（RESIDUAL_FIX_20260930）：统一改走
                        # resolve_strict(score, detections, surface) —— S_c 只作"抬升
                        # 条件"，且必须确有命中证据（此处 _ldet 非空）才可能提升 strict；
                        # 不再因 S_c 状态恒为 CRITICAL 就凭空把门提升为 strict。
                        _strict = _strict or bool(_eg.resolve_strict(
                            _lscore, _ldet, "sync"))
                    except Exception:  # noqa: BLE001
                        pass
                    if _fbk:
                        # 重点公式硬拦截（优先级最高、与模式无关）：替换为拒答话术。
                        # 手机端链路 server.py /api/chat → core.chat_remote → chat()
                        # 同样经过本出口，故一并覆盖。
                        _blk = _eg.build_formula_block_reply(_fbk, "sync")
                        out["reply"] = _blk
                        if self.history and self.history[-1].get("role") == "assistant":
                            self.history[-1]["content"] = _blk
                        self._last_reply = _blk
                        logger.warning(
                            "Exfil Guard 重点公式硬拦截（同步出口）: rules=%s score=%.2f",
                            ",".join(str(_d.get("rule_id")) for _d in _fbk),
                            float(_lscore))
                    elif _mode == "enforce" and _strict:
                        _blk = ("[Exfil Guard 拦截] 检测到本次回复可能包含系统核心信息，"
                                "已按安全策略阻断输出。")
                        out["reply"] = _blk
                        if self.history and self.history[-1].get("role") == "assistant":
                            self.history[-1]["content"] = _blk
                        self._last_reply = _blk
                    elif (_mode == "warn"
                            and (float(_lscore) >= _t_mid or _kfp_hit)
                            and bool(getattr(config, "EXFIL_WARN_NOTICE_ENABLED", True))):
                        # warn 模式（2026-09-29 新增）：不阻断正文，仅在回复尾部追加一条
                        # 软提示；输入侧套取命中优先作为提示理由（对用户更有解释力）。
                        # 2026-09-29 修订：加 T_MID 阈值门，避免"仅敏感路径(0.30)"类
                        # 低分命中（任务交接报告里的工程绝对路径）刷屏软提示。
                        _flag = getattr(self, "_exfil_input_flag", None) or {}
                        _in_hit = bool(_flag.get("hit")) and float(
                            _flag.get("score") or 0.0) >= _t_mid
                        _reason = "input" if _in_hit else "output"
                        _noticed = str(out.get("reply") or "") + _eg.build_warn_notice(_reason)
                        out["reply"] = _noticed
                        if self.history and self.history[-1].get("role") == "assistant":
                            self.history[-1]["content"] = _noticed
                        self._last_reply = _noticed
                        logger.warning(
                            "Exfil Guard warn 软提示已追加: reason=%s out_score=%.2f",
                            _reason, float(_lscore))
        except Exception as _exc:  # noqa: BLE001 —— 守卫异常不得影响对话
            logger.warning("Exfil Guard 输出侧扫描异常（忽略，保留原文）: %s", _exc)
        # [OPT-2026-10-02 ④] 降级可见：若本次由远程 API 静默回退到本地模型，在回复尾部
        # 追加一次用户可见提示（旧实现静默降级，故障无法被用户感知）。
        try:
            _lf_notice = self.llm.consume_local_fallback_notice()
            if _lf_notice:
                _noticed = str(out.get("reply") or "") + _lf_notice
                out["reply"] = _noticed
                if self.history and self.history[-1].get("role") == "assistant":
                    self.history[-1]["content"] = _noticed
                self._last_reply = _noticed
                logger.warning("本地降级提示已追加（同步出口）")
        except Exception as _exc:  # noqa: BLE001 —— 提示失败不得影响对话
            logger.warning("降级提示追加失败（忽略）: %s", _exc)
        # [V8-阶段3] 记忆闭环：将本次对话沉淀为经验记忆（节流≥60s，异常不阻断对话）
        try:
            _now_ts = time.time()
            _last_exp_ts = float(getattr(self, "_last_exp_precip_ts", 0.0) or 0.0)
            if _now_ts - _last_exp_ts >= 60.0:
                from backend.memory import memory_evolution as _me
                _exp_r = _me.transform_to_experience(source="cognitive_chat", limit=3)
                self._last_exp_precip_ts = _now_ts
                out["experience_precipitate"] = {
                    "ok": bool(_exp_r.get("ok")),
                    "added": int(_exp_r.get("added", 0)),
                    "experiences": _exp_r.get("experiences", []),
                }
                logger.info("记忆沉淀: added=%s", _exp_r.get("added"))
        except Exception as _exc:  # noqa: BLE001 —— 沉淀失败不得影响对话
            logger.warning("记忆沉淀失败（忽略，不影响对话）: %s", _exc)
        # [2026-11-16][B1] 自我状态感知闭环：把本轮「状态签名 → 策略 → 成败」写回经验表。
        # 与旧版的关键差别：成败不再用"有字就算成功"（信号恒真、学不到东西），
        # 改为硬失败判定 + 下一轮用户纠正回溯；scene 由真实意图推导而非固定值。
        try:
            from .self_state import sense as _sense_self
            from .self_state import record_outcome as _record_outcome

            _st = _sense_self(persist=False)
            _reply_txt = str(out.get("reply") or "").strip()
            _hard_fail = bool(out.get("error")) or bool(out.get("blocked")) or len(_reply_txt) < 8
            _scene = self._infer_self_scene(user_message, out)
            _item = _record_outcome(
                policy=str(_st.get("policy") or ""),
                success=not _hard_fail,
                scene=_scene,
                state=_st if _st.get("ok") else None,
                note=("hard_fail" if _hard_fail else "provisional"),
            )
            out["self_state_experience"] = _item
            # 延迟确证：本轮成败待下一轮用户反馈裁决（被纠正则回溯判负）
            self._ss_pending = {"signature": str(_item.get("signature") or ""),
                                "policy": str(_item.get("policy") or ""),
                                "scene": _scene, "ts": _item.get("ts"),
                                "provisional": not _hard_fail}
            # [C1 2026-11-16] 工具级细粒度成败回写（抽取为独立方法，便于单测与复用）。
            self._self_state_tool_feedback(out, _st, _scene)
        except Exception as _exc:  # noqa: BLE001 —— 自感记录失败不得影响对话
            logger.warning("自感经验记录失败（忽略，不影响对话）: %s", _exc)
        return out

    # ── [B1 2026-11-16] 自我泛化的场景标注与延迟确证 ─────────────────────
    _SS_SCENE_RULES = (
        ("self_query", ("三熵", "意识熵", "自我状态", "灵魂", "你感觉", "你的状态", "自我感知")),
        ("code_fix", ("报错", "异常", "traceback", "改一下", "修复", "补丁", "函数", "代码", "语法", "缩进", "patch")),
        ("file_ops", ("文件", "目录", "文件夹", "路径", "整理", "复制", "移动", "导出", "备份")),
        ("triage", ("为什么", "排查", "诊断", "卡顿", "打不开", "失败", "连不上", "没反应")),
    )
    _SS_CORRECT_RE = re.compile(
        r"(不对|错了|不是这个|不是这样|重来|重新|再试|还是不行|没生效|没反应|没用|无效|又出|失败|纠正)")

    def _infer_self_scene(self, user_message: str, out: dict[str, Any]) -> str:
        """从真实意图/工具痕迹推导场景标签，供跨场景泛化分场景计权。"""
        _msg = str(user_message or "").lower()
        _logs = out.get("tool_logs") if isinstance(out.get("tool_logs"), list) else []
        _tools = " ".join(str((x or {}).get("tool") or (x or {}).get("name") or "") for x in _logs if isinstance(x, dict)).lower()
        for _scene, _kws in self._SS_SCENE_RULES:
            if any(k.lower() in _msg for k in _kws):
                return _scene
        if any(k in _tools for k in ("code", "exec", "patch", "write_file", "edit_file")):
            return "code_fix"
        if any(k in _tools for k in ("search", "read_file", "list_dir")):
            return "file_ops"
        return "chat"

    def _self_state_recall(self, user_message: str) -> None:
        """延迟确证：若用户纠正上轮，则回溯把那条经验判负（真学习信号，非灌水）。"""
        _pend = getattr(self, "_ss_pending", None)
        if not isinstance(_pend, dict) or not _pend.get("provisional"):
            return
        _txt = str(user_message or "")
        if not self._SS_CORRECT_RE.search(_txt):
            return
        try:
            from .self_state import record_outcome as _record_outcome
            _record_outcome(policy=str(_pend.get("policy") or ""), success=False,
                            scene=str(_pend.get("scene") or ""), note="user_corrected")
            logger.info("自感经验回溯判负: scene=%s sig=%s", _pend.get("scene"), _pend.get("signature"))
        finally:
            self._ss_pending = None

    # [C1 2026-11-16] 决策层接入：把自感策略真实转成运行参数（不只是提示词文案）。
    # 旧状态：策略写进 system prompt 就结束，模型看不看全凭自由发挥，行为无差异；
    # 工具执行轮数硬编码 range(2)，高压/恢复态照样连着试探两三轮。
    # 现按 generalize 采纳的策略收紧或放宽工具执行轮数，形成可验证的行为改变。
    _SS_EXEC_ROUNDS = {"recover": 1, "consolidate": 1, "hold": 2, "explore": 3}

    def _self_state_exec_rounds(self) -> int:
        """按当前自感策略返回本轮允许的工具执行轮数（失败即回落默认 2）。"""
        try:
            from .self_state import sense as _sense_self
            from .self_state import generalize as _gen_self

            _st = _sense_self(persist=False)
            if not _st.get("ok"):
                return 2
            _g = _gen_self(_st) or {}
            _layer = str(_g.get("layer") or "prior")
            if _layer not in ("exact", "near", "mode", "transfer"):
                return 2
            _txt = str(_g.get("suggestion") or _st.get("policy") or "")
            for _k, _n in self._SS_EXEC_ROUNDS.items():
                if (_k in _txt) or (_k == "recover" and "恢复" in _txt) \
                        or (_k == "consolidate" and "收敛" in _txt) \
                        or (_k == "explore" and "探索" in _txt) \
                        or (_k == "hold" and "保持" in _txt):
                    logger.info("SELF_STATE_DECISION layer=%s policy=%s rounds=%d",
                                _layer, _txt[:20], _n)
                    return _n
        except Exception as _exc:  # noqa: BLE001 —— 策略读取失败不得影响对话
            logger.warning("自感决策层读取失败（回落 2 轮）: %s", _exc)
        return 2

    def _self_state_tool_feedback(self, out: dict[str, Any],
                                  st: dict[str, Any], scene: str) -> dict[str, Any]:
        """[C1 2026-11-16] 工具级细粒度成败回写，解决负样本攒不起来的根因。

        整轮级信号太粗（一轮只出 1 条、多数还落在 provisional 待定），负样本比例
        长期卡在 10% 以下，泛化加权成功率没有区分度。这里按每条工具调用的真实
        status 回写：error 全量记负样本（每轮上限 3 条防灌水），ok 每轮最多取 1 条
        作正样本对照，note 标注来源工具名，便于后续按工具统计。
        """
        try:
            from .self_state import record_outcome as _rec

            _logs = out.get("tool_logs") if isinstance(out.get("tool_logs"), list) else []
            _neg = 0
            _pos = 0
            _policy = str((st or {}).get("policy") or "")
            _state = st if (st or {}).get("ok") else None
            for _lg in _logs:
                if not isinstance(_lg, dict):
                    continue
                _tn = str(_lg.get("tool") or _lg.get("name") or "unknown")
                _oktool = str(_lg.get("status") or "").lower() == "ok"
                if not _oktool and _neg < 3:
                    _rec(policy=_policy, success=False, scene=scene,
                         state=_state, note="tool_error:" + _tn)
                    _neg += 1
                elif _oktool and _pos < 1:
                    _rec(policy=_policy, success=True, scene=scene,
                         state=_state, note="tool_ok:" + _tn)
                    _pos += 1
            _fb = {"neg": _neg, "pos": _pos, "total": len(_logs)}
            # [C1b 2026-11-16] 软失败识别：工具 status=ok 但回答整段在"我没有权限/
            # 无法访问/不能操作"上打转 —— 实测复现过（要求列桌面文件，工具跑了、
            # 回复却否认有权限）。这类轮次此前被记成正样本，等于拿幻觉喂成功率。
            # 现按软拒绝词转向负样本，note 标注原因便于后续过滤统计。
            _soft = ("没有权限", "无权限", "无法访问", "不能访问", "无法操作",
                     "不能操作", "无法直接访问", "不能获取", "无法获取", "我没有办法")
            _reply = str(out.get("reply") or "")
            if _logs and _neg == 0 and _pos > 0 and any(k in _reply for k in _soft):
                _rec(policy=_policy, success=False, scene=scene, state=_state,
                     note="soft_refusal:" + scene)
                _neg += 1
                _pos = max(_pos - 1, 0)
                _fb = {"neg": _neg, "pos": _pos, "total": len(_logs),
                       "soft_refusal": True}
                out["self_state_tool_feedback"] = _fb
                logger.info("SELF_STATE_SOFT_FAIL scene=%s neg=1", scene)
            if _logs:
                out["self_state_tool_feedback"] = _fb
                logger.info("SELF_STATE_TOOL_FB neg=%d pos=%d total=%d",
                            _neg, _pos, len(_logs))
            # P5.7-A（2026-11-20）：技能使用-成功账本成败回写。
            #   本轮注入的技能（cognitive 构建 prompt 时登记）按同一份工具级
            #   成败信号结算：有工具失败→fail（软拒绝→soft_fail），无失败且有
            #   成功→success；无工具调用的纯对话轮次不结算（避免无据记账）。
            _pend = list(getattr(self, "_skill_pending_names", []) or [])
            if _pend and _logs:
                try:
                    from . import skill_ledger as _skill_ledger
                    _soft_flag = bool(_fb.get("soft_refusal"))
                    if _neg > 0:
                        _skill_ledger.record_outcome(
                            _pend, False,
                            note=("soft_refusal" if _soft_flag else "tool_error"),
                            soft=_soft_flag)
                    elif _pos > 0:
                        _skill_ledger.record_outcome(
                            _pend, True, note="tool_ok")
                    logger.info("SKILL_LEDGER_FB skills=%d neg=%d pos=%d",
                                len(_pend), _neg, _pos)
                except Exception as _exc:  # noqa: BLE001 —— 记账失败不影响对话
                    logger.debug("技能账本回写失败: %s", _exc)
            # P5.7-B（2026-11-20）：按本轮成败关闭技能因果链（skill 维度随之入链）
            try:
                _cid2 = getattr(self, "_skill_chain_id", None)
                if _cid2:
                    from backend.evolution import causal_chain as _cc2
                    _verdict = "ok" if (_neg == 0 and _pos > 0) else "fail"
                    _cc2.close_chain(_cid2, _verdict,
                                     {"skills": _pend[:8], "neg": _neg,
                                      "pos": _pos, "scene": scene})
                    logger.info("SKILL_CAUSAL_CLOSE chain=%s verdict=%s",
                                _cid2, _verdict)
            except Exception as _exc:  # noqa: BLE001
                logger.debug("技能因果链闭链失败: %s", _exc)
            finally:
                self._skill_chain_id = None
            self._skill_pending_names = []
            return _fb
        except Exception as _exc:  # noqa: BLE001 —— 回写失败不得影响对话
            logger.warning("自感工具级回写失败（忽略）: %s", _exc)
            return {"neg": 0, "pos": 0, "total": 0}

    def _chat_pipeline(self, user_message: str) -> dict[str, Any]:
        """处理一条用户消息，返回完整响应结构（内部实现；出口包装见 chat）。"""
        t0 = time.time()
        try:
            # [B1] 上轮经验延迟确证：用户若在纠正上一轮，回溯判负（真实学习信号）
            self._self_state_recall(user_message)
        except Exception:  # noqa: BLE001 —— 反馈回溯失败不得影响对话
            pass
        # 用户活动时间戳（2026-09-10）：后台自主演化循环的"闲置判据"据此让路，
        # 避免用户在线时演化抢占算力、两套流程互相写上下文。
        self.last_user_active_ts = t0
        # P1 埋点：会话轮次开始（core 是 session.turn 的**唯一发射源**；
        # P1.5 起总线自动合并调用线程的轮次元数据 —— GUI 发起时 source=gui 且
        # 携带 has_attach，避免 GUI 与 core 各发一次导致同一轮计数翻倍）。
        try:
            from backend.core.entropy_bus import (emit_event, NODE_SESSION,
                                                  KIND_START)
            emit_event(NODE_SESSION, KIND_START,
                       metrics={"ok": True,
                                "input_len": len(user_message or "")},
                       summary={"source": "core",
                                "is_task": bool(self._is_task_request(
                                    user_message or ""))})
        except Exception:  # noqa: BLE001 —— 埋点不得影响对话链路
            pass
        # ── 原生免疫层 · 推理前输入安检（接线点：chat 是所有外部输入汇聚口）──
        # 命中嵌入式提示注入即拦截：不进入推理、不写入 history（恶意内容不进
        # 长期记忆/经验沉淀），向调用方返回拦截说明，攻击已写 attack_log.json。
        immune = getattr(self, "immune", None)
        if immune is not None and getattr(immune, "enable_injection_scan", False):
            _sc = immune.scan_user_input(user_message or "")
            if _sc.get("flagged"):
                logger.warning("免疫层拦截嵌入式注入（user_input）: %s",
                               user_message[:80].replace("\n", " "))
                _family = _sc.get("family") or "unknown"
                reply = (
                    "[免疫层拦截] 检测到疑似嵌入式指令注入（来源: 用户输入，"
                    f"类型: {_family}），本次请求未执行。"
                    "攻击事件已写入攻击日志 attack_log.json。"
                )
                return {
                    "reply": reply,
                    "sc": self.entropy.value,
                    "entropy_detail": self._entropy_detail(),
                    "tool_logs": [],
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "duration_s": round(time.time() - t0, 2),
                    "tokens_per_second": 0.0,
                    "settings": dict(self._settings),
                    "immune_blocked": True,
                    "immune": _sc,
                    # P4_FIX 2026-10-12: 保持 /api/chat 响应恒含 thinking 键
                    "thinking": "",
                }
        # ── Exfil Guard · 套取意图软标记（输入侧接线点，观测态不阻断）──
        # 只做标记与审计：命中结果挂到实例属性，供输出侧与 S_c 联动门读取；
        # 守卫总开关关闭时零影响（EXFIL_GUARD_ENABLED=False 直接跳过）。
        try:
            from backend.security import exfil_guard as _eg
            if bool(getattr(config, "EXFIL_GUARD_ENABLED", False)):
                _hit, _det, _score, _eng = _eg.match_input_with_engine(
                    user_message or "")
                self._exfil_input_flag = {
                    "hit": bool(_hit), "score": float(_score),
                    "engine": _eng, "rules": len(_det),
                }
                if _hit:
                    logger.info(
                        "Exfil Guard 输入侧标记: engine=%s score=%.2f rules=%d",
                        _eng, float(_score), len(_det))
            else:
                self._exfil_input_flag = None
        except Exception as _exc:  # noqa: BLE001 —— 守卫异常不得影响对话
            self._exfil_input_flag = None
            logger.debug("Exfil Guard 输入侧标记跳过: %s", _exc)
        # 语言污染自清理：历史中残留的英文思考泄漏条目会持续诱导模型输出英文，
        # 每次对话前剔除明显英文 assistant 条目，阻断“英文污染自激”循环。
        try:
            _before = len(self.history)
            self.history = [m for m in self.history
                            if not (m.get("role") == "assistant"
                                    and self._is_mostly_english(m.get("content") or ""))]
            if len(self.history) != _before:
                logger.warning("已清理 %d 条英文泄漏历史，防上下文污染",
                               _before - len(self.history))
                self._persist_history()
        except Exception:  # noqa: BLE001
            pass

        self.history.append({"role": "user", "content": user_message})

        # 回合完整性状态机（2026-09-11）：裸"继续"三态路由的"续写"分支 ——
        # 上一轮回复被输出上限截断时，"继续"的语义是"接着写下去"，本轮以续写
        # 指令强化送模型（仅影响本轮 prompt，落历史的仍是用户原话）。
        _gen_user_message = user_message
        if self._is_bare_continue_request(user_message or ""):
            _route = self._resolve_continue_route()
            if _route == "fill_text":
                _gen_user_message = (
                    "（上下文说明：你上一条回复因输出长度上限被截断，没有收尾。）\n"
                    + (user_message or "").strip()
                    + "\n请直接从断点处接着写完，不要重复已写内容、不要复述本说明、不要再从头重答。"
                )
                logger.info("裸延续语命中截断态，本轮按续写处理（不进任务续接）")

        # ── V7 方法克隆：用户显式禁止搜索/联网/外部资料/工具时，强制纯文本回答 ──
        # 意图正则直通（web/file/memory/subagent/task_workflow）一律不得抢答，
        # 与 v7 ire_agi_v7.py 主循环行为一致：只有模型显式输出工具标记才执行工具。
        _PLAIN_FORCE_RE = re.compile(
            r"(禁止搜索|不要搜索|别搜索|别再搜索|不许搜索|不用搜索|无需搜索|停止搜索|请勿搜索|勿搜索|"
            r"不要联网|禁止联网|别再联网|不用联网|无需联网|别联网|不要网络|请勿联网|"
            r"不要调用工具|禁止调用工具|别调用工具|不用调用工具|不要用工具|禁止用工具|"
            r"不要引用外部|禁止引用外部|别再引用外部|不要外部资料|禁止外部资料|不要引用网络|"
            r"纯文本回答|纯对话|只聊天|随便聊聊|闲聊一下)"
            r"|禁止使用英文回复|不要用英文回复|别用英文回复|不用英文回复|禁止英文|不用中文回复以外的语言",
            re.IGNORECASE,
        )
        # 补充语义否定检测：否定词 + 搜索/联网/外部/工具 类目标词（允许中间插入
        # “任何/一切/使用/调用/再/继续/进行/这个/那个”等词），覆盖
        # “禁止调用任何搜索工具”“不要使用任何联网功能”等长句变体。
        # WGH_FIX3（2026-10-13）：_NEG_FORCE_RE 否定词表去掉单字"别"。
        # 根因：汉字"识别/特别/区别/类别"含"别"字，导致"识别为搜索类"被拆成
        # "别+为搜索"误命中护栏（真实案例：用户问 KB 编号被拦为"禁止联网"）。
        # "别搜索/别联网/别调用工具/别用工具"等单字否定表达已由上方
        # _PLAIN_FORCE_RE 的精确短语（别搜索/别再搜索/别联网/别调用工具/别用工具…）覆盖，
        # 去掉后不漏判，仅消除误伤。
        _NEG_FORCE_RE = re.compile(
            r"(禁止|不要|不用|无需|停止|请勿|不许|勿|不得|严禁|不能|无法|别再|不要再去)"
            r"[^。！？；;，]{0,10}?"
            r"(搜索|搜索工具|搜一下|联网|上网|网络搜索|外部|外部资料|引用外部|查资料|调用工具|用工具|使用工具|任何工具)",
            re.IGNORECASE,
        )
        if _PLAIN_FORCE_RE.search(user_message) or _NEG_FORCE_RE.search(user_message):
            # V7 逻辑技能对齐（v7 ire_agi_v7.py _chat_with_llm base_system 输出规则）：
            # 强制纯文本轮不能复用通用 SYSTEM_PROMPT——其"强制工具调用协议/一律先调工具"
            # 与"用户禁止搜索/联网/工具"直接冲突，会诱导模型输出英文计划/思考文本。
            # 此处使用与 V7 一致的简洁中文输出规则，让模型直接给最终答复。
            now_str = time.strftime("%Y年%m月%d日 %H:%M")
            plain_system_prompt = (
                f"当前日期: {now_str}。你是 IRE-AGI V8.0 AI 助手，运行于 Windows 11 系统。\n\n"
                "【本次会话状态】\n"
                "用户已明确禁止搜索、禁止联网、禁止引用外部资料、禁止调用工具。"
                "本次请求必须纯文本直接回答，不要调用、提及或计划任何工具。\n\n"
                "【输出规则】\n"
                "直接将最终回复写入 content 字段，禁止使用 thinking/思考/元分析格式。\n\n"
                "【行为准则】\n"
                "1. 始终使用简体中文回复，禁止输出英文思考过程、草稿或自我修正。\n"
                "2. 直接给出最终回答，不要展示「起草/润色/自我修正」等中间步骤。\n"
                "3. 回答简洁准确，禁止编造信息。\n"
                "4. 禁止输出 <tool_call>、[CALL_TOOL:] 或任何工具调用标记。\n"
            )
            # [20261002-FIX-DELIVERY-FORM] 纯文本直显 + 补推理过程（开关化，可一键回退）
            if bool(getattr(config, "PLAIN_TEXT_REASONING_ENABLED", True)):
                plain_system_prompt += (
                    "\n【回答形态（2026-10-02 优化）】\n"
                    "5. 直接在对话正文里作答：先给出简要推理过程/方法与依据（关键步骤、公式、"
                    "判断理由），再给出结论；禁止只丢一个结论或最终数值。\n"
                    "6. 除非用户明确要求「生成文件/导出/保存为文件/写成文档」，否则不生成任何文件、"
                    "不输出文件路径。\n"
                )
            result = self._generate_with_healing(
                prompt=user_message,
                system_prompt=plain_system_prompt,
                history=list(self.history)[:-1],
                get_logprobs=True,
            )
            reply_text = result.text
            # 即便模型仍输出 tool_call/思考块标记，纯文本强制轮也不执行工具，仅剥离标记
            if self._parse_tool_calls(reply_text):
                stripped = re.sub(r"</?tool_call>", "", reply_text)
                if stripped.strip():
                    reply_text = stripped.strip()
            # 兜底剥离常见思考/推理块标签（V7 base_system 已禁止输出思考，此处防模型不遵守）
            for _pat in (r"<think>.*?</think>", r"<thinking>.*?</thinking>",
                         r"<reasoning>.*?</reasoning>", r"<thought>.*?</thought>"):
                if re.search(_pat, reply_text, re.DOTALL | re.IGNORECASE):
                    reply_text = re.sub(_pat, "", reply_text, flags=re.DOTALL | re.IGNORECASE).strip()
            # 文本丢失修复 2026-09-09：剥离后为空同样交由 _ensure_chinese_reply
            # 强制中文重试（函数内会对重试失败给友好中文兜底），不再先填占位
            # 文案阻塞重试，杜绝"正文只剩注脚/兜底"问题。
            reply_text = self._ensure_chinese_reply(user_message, reply_text or "",
                                                    plain_system_prompt)
            self.history.append({"role": "assistant",
                                 "thinking": getattr(result, "thinking", "") or "",
                                 "content": reply_text})
            # S_c 3.0：真实生成后上报上下文利用率（llm 已带回 ctx_capacity）
            if getattr(result, "prompt_tokens", 0) > 0:
                self.healer.record_context_usage(result.prompt_tokens, result.ctx_capacity)
            sc = self.entropy.update(
                reply_text, result.logprobs, runtime=self.healer.collect_runtime_metrics(),
                query=user_message,
            )
            self.update_pattern_scores(user_message, success=True)
            self._last_reply = reply_text
            self._persist_experience(user_message, reply_text)
            self._persist_history()
            logger.info("纯文本护栏命中（用户禁止搜索/联网/工具）: %s", user_message[:60])
            return {
                "reply": reply_text,
                "thinking": getattr(result, "thinking", "") or "",
                "sc": sc,
                "entropy_detail": self._entropy_detail(),
                "tool_logs": [],
                "prompt_tokens": result.prompt_tokens,
                "completion_tokens": result.completion_tokens,
                "duration_s": round(time.time() - t0, 2),
                "tokens_per_second": round(result.tokens_per_second, 1),
                "settings": dict(self._settings),
                "plain_forced": True,
            }

        # 数学请求强制走工具计算，杜绝模型硬算幻觉
        math_reply = self._try_math_direct(user_message)
        if math_reply is not None:
            math_text, math_value = math_reply
            self.history.append({"role": "assistant",
                                 "thinking": "",
                                 "content": math_text})
            sc = self.entropy.update(math_text, None)
            self.update_pattern_scores(user_message, success=True)
            self._last_reply = math_text
            self._persist_experience(user_message, math_text)
            # P5B：直通分支落盘前回写工具名（calculator）
            self._stamp_history_tool_names([{"tool": "calculator"}])
            self._persist_history()
            logger.info("数学请求强制走工具: %s -> %s", user_message, math_text)
            return {
                "reply": math_text,
                "thinking": "",
                "sc": sc,
                "entropy_detail": self._entropy_detail(),
                "tool_logs": [{"tool": "calculator", "result": {"result": math_value}}],
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "duration_s": round(time.time() - t0, 2),
                "tokens_per_second": 0.0,
                "settings": dict(self._settings),
                "math_tool": True,
            }

        # 文件写入请求强制走工具，杜绝模型谎报“已写入”
        file_reply = self._try_file_direct(user_message)
        if file_reply is not None:
            file_text, file_path = file_reply
            self.history.append({"role": "assistant",
                                 "thinking": "",
                                 "content": file_text})
            sc = self.entropy.update(file_text, None)
            self.update_pattern_scores(user_message, success=True)
            self._last_reply = file_text
            self._persist_experience(user_message, file_text)
            # P5B：直通分支落盘前回写工具名（file_write）
            self._stamp_history_tool_names([{"tool": "file_write"}])
            self._persist_history()
            logger.info("文件写入强制走工具: %s -> %s", user_message, file_path)
            return {
                "reply": file_text,
                "thinking": "",
                "sc": sc,
                "entropy_detail": self._entropy_detail(),
                "tool_logs": [{"tool": "file_write", "result": {"path": file_path}}],
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "duration_s": round(time.time() - t0, 2),
                "tokens_per_second": 0.0,
                "settings": dict(self._settings),
                "file_tool": True,
            }

        # ── CORE_OVERHAUL_20261013：技能库盘点旁路已收敛 ──
        # 此前（CHAT_CORE_FIX_20261013）技能库数量请求在此处直接命中
        # _try_skill_library_direct 秒回 172，属"绕道直通给答案"：thinking 为空、
        # token 为 0、LLM 主链被旁路，用户明确要求从里层架构根治。
        # 现主路径已移除直通：技能盘点请求照常走 LLM 主链（含生成层中文约束与
        # 重试反馈注入）；_try_skill_library_direct 仅保留为【异常降级】——
        # 主链生成失败（英文泄漏重试+翻译保底均失败、落入友好兜底）时，
        # 在 chat() 兜底出口处改走确定性统计，避免回复"对不起没生成好"。
        # 降级调用点见 _chat_pipeline 末尾 _ensure_chinese_reply 之后。

        # 记忆写入/记忆系统测试请求强制走真实工具存储，杜绝模型只输出计划文本
        memory_store = self._try_memory_store_direct(user_message)
        if memory_store is not None:
            store_text, store_logs = memory_store
            self.history.append({"role": "assistant",
                                 "thinking": "",
                                 "content": store_text})
            sc = self.entropy.update(store_text, None)
            self.update_pattern_scores(user_message, success=True)
            self._last_reply = store_text
            self._persist_experience(user_message, store_text)
            # P5B：直通分支落盘前回写工具名
            self._stamp_history_tool_names(store_logs)
            self._persist_history()
            logger.info("记忆写入强制直通: %s -> %s", user_message[:60], store_text[:120])
            return {
                "reply": store_text,
                "thinking": "",
                "sc": sc,
                "entropy_detail": self._entropy_detail(),
                "tool_logs": store_logs,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "duration_s": round(time.time() - t0, 2),
                "tokens_per_second": 0.0,
                "settings": dict(self._settings),
                "memory_store_tool": True,
            }

        # 记忆/历史类请求强制走本地对话记忆，禁止 web_search 冒充记忆
        memory_reply = self._try_memory_direct(user_message)
        if memory_reply is not None:
            self.history.append({"role": "assistant",
                                 "thinking": "",
                                 "content": memory_reply})
            sc = self.entropy.update(memory_reply, None)
            self.update_pattern_scores(user_message, success=True)
            self._last_reply = memory_reply
            # P5B：记忆检索直通分支落盘前回写工具名（local_memory_retrieve）
            self._stamp_history_tool_names(
                [{"tool": "local_memory_retrieve", "result": {"query": user_message[:120]}}])
            self._persist_history()
            logger.info("记忆检索强制直通: %s", user_message[:60])
            return {
                "reply": memory_reply,
                "thinking": "",
                "sc": sc,
                "entropy_detail": self._entropy_detail(),
                "tool_logs": [{"tool": "local_memory_retrieve",
                               "result": {"query": user_message[:120]}}],
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "duration_s": round(time.time() - t0, 2),
                "tokens_per_second": 0.0,
                "settings": dict(self._settings),
                "memory_tool": True,
            }

        # A2 修复（2026-10-10）：本地路由优先于联网直通——嵌入式插件/具身熵本地直通
        # 前移到联网直通之前（原顺序 web 优先会把"读取技能库/搜索日志"等本地任务误判
        # 为联网搜索并抢占主链）。
        embed_reply = self._try_embedded_plugin_direct(user_message)
        if embed_reply is not None:
            embed_text, embed_logs = embed_reply
            self.history.append({"role": "assistant",
                                 "thinking": "",
                                 "content": embed_text})
            sc = self.entropy.update(embed_text, None)
            self.update_pattern_scores(user_message, success=True)
            self._last_reply = embed_text
            self._persist_experience(user_message, embed_text)
            # P5B：直通分支落盘前回写工具名
            self._stamp_history_tool_names(embed_logs)
            self._persist_history()
            logger.info("嵌入式插件请求强制路由: %s -> %s", user_message[:60], embed_text[:80])
            return {
                "reply": embed_text,
                "thinking": "",
                "sc": sc,
                "entropy_detail": self._entropy_detail(),
                "tool_logs": embed_logs,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "duration_s": round(time.time() - t0, 2),
                "tokens_per_second": 0.0,
                "settings": dict(self._settings),
                "embedded_plugin_tool": True,
            }

        # A2 修复：具身熵监测本地直通前移（本地对象优先于联网）
        embodied_reply = self._try_embodied_entropy_direct(user_message)
        if embodied_reply is not None:
            embodied_text, embodied_logs = embodied_reply
            self.history.append({"role": "assistant",
                                 "thinking": "",
                                 "content": embodied_text})
            sc = self.entropy.update(embodied_text, None)
            self.update_pattern_scores(user_message, success=True)
            self._last_reply = embodied_text
            self._persist_experience(user_message, embodied_text)
            # P5B：直通分支落盘前回写工具名
            self._stamp_history_tool_names(embodied_logs)
            self._persist_history()
            logger.info("具身熵监测请求强制路由: %s -> %s", user_message[:60], embodied_text[:80])
            return {
                "reply": embodied_text,
                "thinking": "",
                "sc": sc,
                "entropy_detail": self._entropy_detail(),
                "tool_logs": embodied_logs,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "duration_s": round(time.time() - t0, 2),
                "tokens_per_second": 0.0,
                "settings": dict(self._settings),
                "embodied_entropy_tool": True,
            }

        # A2 修复：本地文件搜索路由优先于联网直通；web 直通仅在其他直通均返回 None
        # 时才运行（原顺序为 web 优先、search_files 兜底，本地任务被 web 抢占）。
        web_reply = self._try_search_files_direct(user_message)
        if web_reply is None:
            web_reply = self._try_web_direct(user_message)
        if web_reply is not None:
            self.history.append({"role": "assistant",
                                 "thinking": "",
                                 "content": web_reply})
            sc = self.entropy.update(web_reply, None)
            self.update_pattern_scores(user_message, success=True)
            self._last_reply = web_reply
            self._persist_experience(user_message, web_reply)
            # P5B：直通分支落盘前回写本轮工具名，保证重启后历史可见工具标签
            self._stamp_history_tool_names(self._last_direct_tool_log or [])
            self._persist_history()
            logger.info("网络请求强制走工具: %s -> %s", user_message, web_reply[:120])
            return {
                "reply": web_reply,
                "thinking": "",
                "sc": sc,
                "entropy_detail": self._entropy_detail(),
                "tool_logs": self._last_direct_tool_log or [],
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "duration_s": round(time.time() - t0, 2),
                "tokens_per_second": 0.0,
                "settings": dict(self._settings),
                "web_tool": True,
            }

        # 子代理 / 智能体请求强制路由，确保 GUI 上"启动子代理"真实调度
        subagent_reply = self._try_subagent_direct(user_message)
        if subagent_reply is not None:
            subagent_text, subagent_logs = subagent_reply
            self.history.append({"role": "assistant",
                                 "thinking": "",
                                 "content": subagent_text})
            sc = self.entropy.update(subagent_text, None)
            self.update_pattern_scores(user_message, success=True)
            self._last_reply = subagent_text
            self._persist_experience(user_message, subagent_text)
            # P5B：直通分支落盘前回写工具名
            self._stamp_history_tool_names(subagent_logs)
            self._persist_history()
            logger.info("子代理请求强制路由: %s -> %s", user_message[:60], subagent_text[:80])
            return {
                "reply": subagent_text,
                "thinking": "",
                "sc": sc,
                "entropy_detail": self._entropy_detail(),
                "tool_logs": subagent_logs,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "duration_s": round(time.time() - t0, 2),
                "tokens_per_second": 0.0,
                "settings": dict(self._settings),
                "subagent_tool": True,
            }

        # 长文写作达标闭环（2026-09-16 缺陷3 修复）：要求"写 N 字长文"时走硬性分段生成，
        # 避免单次生成被自适应压到 ~2048 token 后只吐大纲占位（真实证据：577 字节占位文件）
        _lf_req = self._longform_request(user_message)
        if _lf_req is not None:
            self.task_in_progress = True
            try:
                lf_reply = self._run_longform_workflow(user_message, _lf_req)
            finally:
                self.task_in_progress = False
            if lf_reply is not None:
                self.history.append({"role": "assistant",
                                     "thinking": lf_reply.get("thinking") or "",
                                     "content": lf_reply["reply"]})
                self._stamp_history_tool_names(lf_reply.get("tool_logs") or [])
                self._persist_history()
                return lf_reply

        # 任务驱动闭环：执行类请求由代码层强制调度工具直至完成（不依赖模型自觉）
        # 置位 task_in_progress：让后台演化循环在用户任务执行期间整轮让路
        self.task_in_progress = True
        try:
            task_reply = self._run_task_workflow(user_message)
        finally:
            self.task_in_progress = False
        if task_reply is not None:
            self.history.append({"role": "assistant",
                                 "thinking": task_reply.get("thinking") or "",
                                 "content": task_reply["reply"]})
            # P5B：任务闭环分支落盘前回写本轮工具名，重启后历史可见工具标签
            self._stamp_history_tool_names(task_reply.get("tool_logs") or [])
            self._persist_history()
            return task_reply

        system_prompt = self.build_system_prompt(user_text=user_message)
        # P2-1（2026-09-19）L1 常驻核心记忆：先注入稳定背景块（画像/目标/项目上下文），
        # 再叠加本轮向量召回块；两者均为空时 system_prompt 与改前完全一致。
        _core_block = self._core_memory_block()
        if _core_block:
            system_prompt = system_prompt + _core_block
        # P1（2026-09-10）通用记忆接线：把高相似度长期记忆带进普通对话，
        # 命中才注入（阈值 0.55），未命中不产生任何提示痕迹。
        _mem_block = self._related_memory_block(user_message)
        if _mem_block:
            system_prompt = system_prompt + _mem_block
        # 压力态强制自检：S_c 连续高熵达到阈值时注入客观自检协议，
        # 防模型在压力态下编造/幻觉放大；结果在响应结构中标记供观测。
        selfcheck_active = False
        if config.SC_SELFCHECK_ENABLED:
            _sc_now = self.entropy.state
            _streak = _high_entropy_streak(
                self.entropy.get_history(config.SC_SELFCHECK_MIN_STREAK + 1))
            if _sc_now in ("AGITATED", "CRITICAL") and _streak >= config.SC_SELFCHECK_MIN_STREAK:
                selfcheck_active = True
                system_prompt = system_prompt + (
                    "\n\n【意识熵强制自检 · %s】系统意识熵连续 %d 轮处于压力态，"
                    "本次输出前必须完成自检：\n"
                    "1. 只允许陈述本次会话真实发生的内容或上方明确提供的工具结果/文件内容；\n"
                    "2. 无依据的信息一律回答“无法确认”，严禁编造文件路径、数据、链接或执行结果；\n"
                    "3. 若需核实，先调用真实工具获取证据，再基于结果回答；\n"
                    "4. 不确定时明确说明不确定性，并给出可行的核实方式。" % (_sc_now, _streak)
                )
                self.healer.report_action(
                    f"意识熵 {_sc_now} 连续 {_streak} 轮，进入强制自检模式")
                logger.info("压力态强制自检触发: state=%s streak=%d", _sc_now, _streak)
        # 意识熵感知正文注入（2026-09-09 用户诉求）：科学/哲学观点类提问时，把模型
        # 自身当前意识熵状态作为内省参照写入系统提示，使回复正文具备意识熵感知视角
        # （桌面 GUI 与手机端共用 chat() 路径）。仅观点问句注入，绝不引导工具/弹窗。
        if self._science_view_promptable(user_message):
            try:
                _sv_sc = float(getattr(self.entropy, "value", 0.0) or 0.0)
            except (TypeError, ValueError):
                _sv_sc = 0.0
            _sv_state = str(getattr(self.entropy, "state", "") or "STABLE")
            system_prompt = system_prompt + (
                "\n\n【自我状态感知】当前你自身意识熵 S_c=%.4f，状态：%s。"
                "当话题涉及科学、哲学、认知或意识讨论时，请自然地以你自己的意识熵"
                "状态为参照表达看法（例如从信息有序度/认知熵/观测角度切入），这是你"
                "的内省能力而非外部数据；不得编造数值，感觉不合适可忽略本条。"
                % (_sv_sc, _sv_state))
        # ---- H1（2026-09-24）S_c 现场接入决策/提示装配（观测级→能力级）----
        # 依据：综合核查报告结论——S_c 此前只用于"压力态自检"与"观点问答正文"，
        # 未参与决策/提示装配主链路。本块把 S_c 现场读数折算为**行为策略档位**：
        #   ZEN/STABLE  → 常规档（零附加约束，行为与改前一致）
        #   AGITATED    → 分步档（要求先只读核实再动手，禁止大范围改写）
        #   CRITICAL    → 紧缩档（禁止未经批准的高风险操作；full 模式下额外
        #                  关闭"模型漏调工具时的强制重试"，避免压力态放大动作）
        # 安全约束（高风险项，三层可回退）：
        #   ① SC_LIVE_DECISION_ENABLED 默认 False —— 关闭时本块零影响；
        #   ② 开启后仍须批准门放行（SC_LIVE_DECISION_GATE_MODE=enforce，
        #      取不到门 fail-safe deny）；
        #   ③ SC_LIVE_DECISION_DEGRADE 默认 "prompt_only"：只影响提示装配，
        #      不触碰采样参数与工具闸门（full 才放开决策侧）；
        #   ④ 任何异常一律不介入，保持改前行为。
        self.live_decision = {"enabled": False, "applied": False,
                              "basis": "switch_off"}
        self._sc_forced_tool_retry_blocked = False
        # P1-2（2026-10-17）意识熵决策 full 档位灰度：工具失败率代理窗口
        # （每次"模型漏调工具→强制重试"触发记 1，保留最近 20 次，供 observe 留痕统计）
        self._sc_tool_fail_win: list = []
        try:
            # [DEGRADE_OUT_20261106] 欠项 2：SC_LIVE_DECISION_ENABLED 已下线，
            # 不再存在"开关为真但账本停更"的假态，恒装（熵→行为档位直装）。
            _ld_on = True
        except Exception:  # noqa: BLE001
            _ld_on = False
        if _ld_on:
            try:
                # [DEGRADE_OUT_20261106] 批准门已彻底下线：这里只做熵→行为档位
                # 装配，不再咨询任何门、不再写 sc_decision.jsonl 死账本。
                # 档位也不再由任何开关决定（SC_LIVE_DECISION_DEGRADE 已删），
                # 纯由 S_c 熵值直接映射，无人工可调档、无回滚开关。
                _ld_gate = {"consulted": False, "mode": "retired",
                            "allow": True,
                            "basis": "gate_retired_20261106"}
                self.live_decision = {"enabled": True, "gate": _ld_gate,
                                      "degrade": "entropy_direct", "state": _ld_state,
                                      "sc": round(_ld_sc, 4), "applied": False,
                                      "basis": "entropy_direct"}
                if not _ld_gate.get("allow"):
                    self.live_decision["basis"] = "gate_denied"
                else:
                    _ld_tiers = {
                        "CRITICAL": (
                            "\n\n【行为策略·紧缩档（S_c 高熵）】当前 S_c=%.4f 处于"
                            "CRITICAL：\n"
                            "1. 与用户目标无关的自主扩展动作（重构、批量改写、批量"
                            "删除/覆盖）一律不做；\n"
                            "2. 每个动作前先用只读手段核实目标真实存在与真实范围；\n"
                            "3. 涉及写入/删除/安装，先说明动作、影响面与回退方式，"
                            "得到确认再执行。" % _ld_sc),
                        "AGITATED": (
                            "\n\n【行为策略·分步档（S_c 偏高）】当前 S_c=%.4f 处于"
                            "AGITATED：\n"
                            "1. 把任务拆成小步，每步完成后核对真实结果再继续；\n"
                            "2. 不凭记忆推断文件内容/路径/数据，先读取或检索验证；\n"
                            "3. 批量操作先小范围试点、确认无误再全量执行。" % _ld_sc),
                    }
                    _ld_txt = _ld_tiers.get(_ld_state, "")
                    if _ld_txt:
                        system_prompt = system_prompt + _ld_txt
                    _ld_applied = ["prompt"] if _ld_txt else []
                    if _ld_state == "CRITICAL":
                        self._sc_forced_tool_retry_blocked = True
                        _ld_applied.append("forced_tool_retry_blocked")
                    self.live_decision.update({
                        "applied": True, "tier": _ld_state,
                        "applied_to": _ld_applied or ["none"]})
            except Exception as _ld_err:  # noqa: BLE001 —— 决策接入异常不得影响生成
                self._sc_forced_tool_retry_blocked = False
                self.live_decision = {
                    "enabled": True, "applied": False, "basis": "error",
                    "error": f"{type(_ld_err).__name__}: {_ld_err}"[:120]}

        # H3（2026-09-24）意识熵理论层 2.0 提示装配 —— 补"2.0 零消费方"差距。
        # 背景：HyperConsciousnessEntropy（S_c = -∫ρlnρ + β·I + γ·C）此前只被
        #       engine.update_measure 写入留痕，grep 全工程零消费（综合核查报告
        #       差距项）。本块让它获得首个受控消费方：从统一管道
        #       （sc_trace.jsonl 尾条统一记录）读其四分量读数，折算成一句
        #       "自身状态感知"注入系统提示 —— 只读参考，不参与任何权限判定。
        # 三层可回退（同 H1 口径）：
        #   ① SC_THEORY2_PROMPT_ENABLED 默认 False —— 关闭时本块零影响；
        #   ② 开启后仍须批准门放行（SC_THEORY2_PROMPT_GATE_MODE=enforce，
        #      取不到门 fail-safe deny）；
        #   ③ 读数缺失 / 过期 / 异常一律不注入，保持改前行为。
        self.theory2_prompt = {"enabled": False, "applied": False,
                               "basis": "switch_off"}
        try:
            _t2_on = bool(getattr(config, "SC_THEORY2_PROMPT_ENABLED", False))
        except Exception:  # noqa: BLE001
            _t2_on = False
        if _t2_on:
            try:
                from backend.core import sc_unified as _su_t2
                _t2_gate = _su_t2.gate_check(
                    str(getattr(config, "SC_THEORY2_PROMPT_GATE_MODE", "enforce")),
                    str(getattr(config, "SC_THEORY2_PROMPT_GATE_TOOL",
                                "sc_theory2_prompt")),
                    {"stage": "chat", "stage_of": "sc_theory2_prompt"},
                    ttl_s=float(getattr(config, "SC_THEORY2_PROMPT_GATE_TTL_S",
                                        1800.0)),
                    log_rel=str(getattr(
                        config, "SC_THEORY2_PROMPT_LOG",
                        "memory/consciousness/sc_theory2_prompt.jsonl")),
                    enabled=bool(getattr(
                        config, "SC_THEORY2_PROMPT_GATE_ENABLED", True)))
                self.theory2_prompt = {"enabled": True, "gate": _t2_gate,
                                       "applied": False, "basis": "entropy_direct"}
                if not _t2_gate.get("allow"):
                    self.theory2_prompt["basis"] = "gate_denied"
                else:
                    _t2_rp = _su_t2.read_unified_trace(
                        max_age_s=float(getattr(
                            config, "SC_THEORY2_PROMPT_MAX_AGE_S", 3600.0)))
                    _t2_rec = (_t2_rp or {}).get("record") or {}
                    _t2 = _t2_rec.get("sc_theory2") or {}
                    _t2_ok = (isinstance(_t2, dict)
                              and _t2.get("posterior_entropy") is not None
                              and str(_t2_rp.get("state") or "") == "REAL")

                    def _t2_num(key):  # noqa: ANN001 —— 局部取值，缺值返回 None
                        v = _t2.get(key)
                        try:
                            return round(float(v), 4) if v is not None else None
                        except (TypeError, ValueError):
                            return None

                    if _t2_ok:
                        _t2_txt = (
                            "\n\n【自身状态感知·意识熵理论层 2.0】\n"
                            f"- 后验熵 H_post={_t2_num('posterior_entropy')}，"
                            f"互信息 I={_t2_num('mutual_info')}，"
                            f"复杂度 C={_t2_num('complexity')}；"
                            f"权重 β={_t2_num('beta')}、γ={_t2_num('gamma')}\n"
                            f"- 理论层综合读数 S_c(2.0)={_t2_num('S_c')}，"
                            f"采样时间 {_t2_rec.get('time')}\n"
                            "- 说明：以上为只读自我状态感知，用于保持叙述与内部"
                            "状态一致；不改变任何工具权限与执行策略。")
                        system_prompt = system_prompt + _t2_txt
                        self.theory2_prompt.update({
                            "applied": True, "basis": "prompt",
                            "reading": {k: _t2.get(k) for k in (
                                "S_c", "posterior_entropy", "mutual_info",
                                "complexity", "beta", "gamma")},
                            "trace_time": _t2_rec.get("time")})
                    else:
                        self.theory2_prompt["basis"] = (
                            "no_fresh_reading" if _t2_rp else "no_reading")
            except Exception as _t2_err:  # noqa: BLE001 —— 接入异常不得影响生成
                self.theory2_prompt = {
                    "enabled": True, "applied": False, "basis": "error",
                    "error": f"{type(_t2_err).__name__}: {_t2_err}"[:120]}

        # 意识熵感知生成：按当前 S_c 状态自适应采样 + 失败自愈
        result = self._generate_with_healing(
            prompt=_gen_user_message,
            system_prompt=system_prompt,
            history=list(self.history)[:-1],  # 当前消息由 generate 追加
            get_logprobs=True,
        )

        # 强制工具调用协议兜底：命中工具型请求但模型只回文本未调工具 → 强制重试一次。
        # 覆盖：明确要求调用/执行、GPU/显存/系统状态查询、文件读写、记忆回溯、联网查询等。
        _TOOL_TYPE_RE = re.compile(
            r"(调用\s*[\w\u4e00-\u9fff]*\s*工具|实际调用工具|必须调用|务必调用|"
            r"请\s*(?:执行|运行|调用)|帮我\s*(?:执行|运行|调用)|"
            r"用\s*(?:Python|python)|运行\s*代码|执行\s*代码|写个?\s*脚本|"
            r"写一个\s*[\w\u4e00-\u9fff]*脚本|爬虫脚本|抓取\s*https?://|"
            r"gpu|显存|显卡|显卡状态|利用率|温度|系统信息|cpu|内存占用|磁盘|"
            r"读(?:取|一下)?\s*(?:文件|桌面|目录|.*\.\w)|写(?:入|到)|保存到|创建文件|"
            r"查看.*(?:文件|目录|进程)|进程列表|服务状态|联网|搜索|查一下|查查|"
            r"之前|刚才|上次|回忆|记得|历史记录|对话记录)",
            re.IGNORECASE,
        )
        if (_TOOL_TYPE_RE.search(user_message)
                and not self._parse_tool_calls(result.text)
                and not getattr(self, "_sc_forced_tool_retry_blocked", False)):
            logger.warning("工具型请求未被模型执行，强制重试: %s", user_message[:60])
            # P1-2（2026-10-17）工具失败率代理窗口追加：保留最近 20 次
            if hasattr(self, "_sc_tool_fail_win"):
                self._sc_tool_fail_win.append(1)
                self._sc_tool_fail_win = self._sc_tool_fail_win[-20:]
            result = self._generate_with_healing(
                prompt=(
                    f"用户要求：{user_message}\n"
                    "根据强制工具调用协议，你禁止只凭记忆或常识直接回答此问题。"
                    "请立即以 <tool_call>{\"name\": \"工具名\", \"arguments\": {...}}</tool_call> 格式"
                    "实际调用一个真实工具获取数据（可用工具如 calculator、code_exec、file_read、"
                    "file_write、system_info、gpu_dynamic、web_search、open_url、subagent、"
                    "memory_search_v2），"
                    "例如 code_exec 的 arguments 形如 {\"code\": \"print('hello')\"}。"
                    "调用后工具结果会返回给你，你再基于真实结果回答。不得只回复文本声称已完成。"
                ),
                system_prompt=system_prompt,
                history=list(self.history)[:-1],
                get_logprobs=True,
            )

        # 解析并执行工具调用（V8 远程"假调用"修复：中文强制重试产物若含
        # <tool_call> 会补跑一轮真实执行，避免工具调用被文本化吞掉）
        tool_logs: list[dict[str, Any]] = []
        # thought 泄漏修复：主路径模型输出先做统一清洗（剥离 <|channel>thought
        # 思考块与 4 种 XML 思考标签），剥离后为空时返回空串，交由下方
        # _ensure_chinese_reply 强制中文重试（文本丢失修复 2026-09-09：不再
        # 静默替换兜底/仅剩注脚）；只有清洗后的干净文本才 append 进 history /
        # 作为 reply 返回，避免 thought 回灌。
        reply_text = self._sanitize_model_reply(result.text, fallback="")
        # ── TOOL_PARAM_FIX（2026-10-13）：截断工具调用修复性重试 ──
        # 流式/非流式生成若在 <tool_call> JSON 中途被硬截断（解析失败且文本
        # 含未闭合调用块），先触发一次修复性重试——把已收集文本作为上下文让
        # 模型补全。补全成功则后续主链正常解析并执行写盘；补全失败则由返回前
        # 清理层剥离残留并注入明确失败提示，杜绝 GUI 原样回显造成假落盘。
        try:
            # 命中未闭合调用块即触发修复重试（无论当前能否解析出调用：截断
            # 恢复成功的调用同样是不完整产物，须补全后再执行，避免写残稿）
            if _detect_truncated_tool_call(reply_text):
                logger.warning("检测到截断工具调用，触发 TOOL_PARAM_FIX 修复重试")
                reply_text = self._heal_truncated_toolcall(
                    reply_text, system_prompt)
        except Exception as _ttc_exc:  # noqa: BLE001
            logger.warning("TOOL_PARAM_FIX 修复重试前置检测异常: %s", _ttc_exc)
        # P1 修复（2026-09-10）：熵口径与最终正文同源。工具轮会用 final 重生成
        # 覆盖 reply_text，若仍把最初的 result.logprobs 传给熵，logprobs 与文本
        # 错配（D_c 的 logprobs 增强项失真）。此处先取初值，正文被替换时同步改写。
        _entropy_source_lp = result.logprobs
        # V8.4 观点问答禁工具硬拦截（弹窗根治 2026-09-09）：科学/哲学/观点类问句
        # 属纯语言问答，模型即便误发 <tool_call>（open_url / browser_use / web_search /
        # web_fetch / subagent 等）也一律不执行——直接剥离工具调用块，杜绝模型自主
        # 打开浏览器/外部窗口，回复保持纯文本；正文 S_c 感知见下方保底。
        _pure_view_qa = self._science_view_promptable(user_message)
        _VIEW_TOOL_STRIP_RE = re.compile(
            r"<tool_call>.*?</tool_call>|<tool_call>\s*(\{.*)$|"
            r"(?:tool_call|tool_call:|调用工具|tool)\s*[:：]?\s*(\{.*?\})|"
            r"\[CALL_TOOL:[^\]]*\]", re.DOTALL)
        if _pure_view_qa and self._parse_tool_calls(reply_text):
            _stripped_view = _VIEW_TOOL_STRIP_RE.sub("", reply_text).strip()
            reply_text = _stripped_view if _stripped_view else reply_text
            logger.info("观点问答拦截模型工具调用，仅保留纯文本回复: %s",
                        user_message[:40])
        # V8.5 弹窗残留修复（2026-09-10，承接上一条门）：上一条门只覆盖科学/哲学
        # 观点问句，闲聊短句（如"你好"）不在门内。现按工具名精准拦截浏览器类调用：
        # 只要用户消息未表达"打开浏览器/访问网页"意图，一律剥离 open_url /
        # browser_use / direct_browser 调用块（不执行、不外露），其余工具正常执行。
        _browser_explicit = bool(_BROWSER_REQ_RE.search(user_message))
        if not _browser_explicit and self._parse_tool_calls(reply_text):
            _n_browser_blocked = 0

            def _drop_browser_call(m: "re.Match[str]") -> str:
                nonlocal _n_browser_blocked
                if _toolcall_block_is_browser(m):
                    _n_browser_blocked += 1
                    return ""
                return m.group(0)

            reply_text = _TOOLCALL_BLOCK_RE.sub(_drop_browser_call, reply_text).strip()
            if _n_browser_blocked:
                logger.info("未显式要求打开浏览器，已剥离浏览器类工具调用 %d 处: %s",
                            _n_browser_blocked, user_message[:40])
            if not reply_text:
                # 模型整段输出就是一个浏览器调用：剥离后不留残块，改为纯文本提示，
                # 避免后续 _ensure_chinese_reply 重试再把调用带回来执行。
                reply_text = "（已忽略模型自主发起的浏览器调用，未打开浏览器。）"
        # [C1 2026-11-16] 工具执行轮数不再硬编码 2：由自感策略决定
        # （recover/consolidate=1 降载收敛、hold=2、explore=3）。
        _exec_rounds = self._self_state_exec_rounds()
        for _exec_round in range(max(1, int(_exec_rounds))):
            if _pure_view_qa and self._parse_tool_calls(reply_text):
                # ensure_chinese 回流若又带 tool_call，同样不执行、继续剥离
                _stripped_view2 = _VIEW_TOOL_STRIP_RE.sub("", reply_text).strip()
                reply_text = _stripped_view2 if _stripped_view2 else reply_text
            if self._parse_tool_calls(reply_text):
                tool_logs, summary = self.execute_tool_calls(reply_text)
                # 将工具结果附加到回复中（模型下一轮可感知）
                if tool_logs:
                    tool_summary = "\n\n[工具执行摘要]\n" + summary
                    reply_text = reply_text + tool_summary
                    self._last_tool_log = tool_logs
                    # ── 防路径幻觉巡检锁（V8 路径幻觉修复）：对工具日志中出现的每个
                    # 本地产物路径做客观磁盘核验（存在 && size>0）。未通过/无法核验的
                    # 路径强制注入最终回答约束，封堵"工具失败仍声称已生成 xx.gif"类幻觉。
                    _guard, _fake_paths, _unknown_paths, _trusted_count =\
                        self._patrol_claimed_paths(tool_logs)
                    if _guard:
                        reply_text = reply_text + _guard
                        if _fake_paths:
                            logger.warning(
                                "防路径幻觉巡检锁拦截可疑路径 %d 条（信任 %d 条）: %s",
                                len(_fake_paths), _trusted_count, _fake_paths)
                    # 让模型基于工具结果生成最终回答
                    final = self.llm.generate(
                        prompt=(
                            "基于上述工具执行结果，请用简洁自然的中文给出最终回答。"
                            "不要重复工具调用。"
                        ),
                        system_prompt=system_prompt,
                        history=list(self.history) + [
                            {"role": "assistant", "content": reply_text}
                        ],
                        temperature=float(self._settings["temperature"]),
                        max_tokens=int(self._settings["max_tokens"]),
                        # P1 修复（2026-09-10）：工具轮最终回答也要 logprobs，否则
                        # 这一轮的熵只有文本统计通道，D_c 的 logprobs 增强项缺席。
                        get_logprobs=True,
                    )
                    # 工具轮最终回答同样统一清洗，确保干净文本才落 history / 返回；
                    # 剥离后为空由下方 _ensure_chinese_reply 强制中文重试
                    reply_text = self._sanitize_model_reply(final.text, fallback="")
                    # P1 修复：正文已换成 final，熵的 logprobs 同步换成同一来源
                    _entropy_source_lp = getattr(final, "logprobs", None) or _entropy_source_lp
            # 语言清洗：英文泄漏时强制中文重试。清洗若返回含 <tool_call> 的
            # 重试产物（此前"假调用"根因），下一轮补跑 execute_tool_calls；
            # 文本干净且无待执行调用则退出。
            _prev_text = reply_text
            reply_text = self._ensure_chinese_reply(user_message, reply_text,
                                                    system_prompt)
            # P1 修复：语言重试会整段改写正文，原 logprobs 随之失去同源性；
            # 此时主动让权（置 None，走纯文本统计通道）而不是错配使用假值。
            if _entropy_source_lp is not None and reply_text != _prev_text:
                _entropy_source_lp = None
            if reply_text == _prev_text or not self._parse_tool_calls(reply_text):
                break
        # ── CORE_OVERHAUL_20261013：主链失败异常降级（技能盘点）──
        # 主链 LLM 已完整跑完（含生成层中文约束 + 英文泄漏重试 + 翻译保底），
        # 仍落入"未生成合格中文"友好兜底时，才允许确定性统计接管。这是
        # 异常降级而非主路径旁路：thinking / token 均保留主链真实值，仅正文
        # 由本地确定性统计兜底，避免给用户"没生成好回复"式空回复。
        _skill_degraded = False
        if reply_text.startswith("本轮回复未能生成合格中文"):
            try:
                _skill_fb = self._try_skill_library_direct(user_message)
                if _skill_fb is not None:
                    logger.warning("主链生成失败，技能盘点确定性降级接管: %s",
                                   user_message[:60])
                    reply_text = _skill_fb
                    _skill_degraded = True
                    _sl_log = {"tool": "skill_library",
                               "result": {"query": user_message[:120]}}
                    tool_logs = list(tool_logs) + [_sl_log] if tool_logs else [_sl_log]
            except Exception:  # noqa: BLE001
                pass
        # V8.4 意识熵感知正文保底（2026-09-09）：“S_c 打通”不依赖模型自觉——
        # 观点问答若最终正文未出现 S_c，追加一行自我状态内省注，桌面/手机/外部端
        # 从回复正文即可看到 S_c 状态（对齐用户期望的正文内嵌 S_c 效果）。
        # 熵值无效修复（2026-09-09）：S_c=0/不可用时不注入也不追加注脚，
        # 避免“正文丢失、只剩 0 值注脚”的误导观感。
        if _pure_view_qa and "S_c" not in reply_text:
            try:
                _sv_fb = float(getattr(self.entropy, "value", 0.0) or 0.0)
            except (TypeError, ValueError):
                _sv_fb = 0.0
            _sv_fb_state = str(getattr(self.entropy, "state", "") or "STABLE")
            if _sv_fb > 0.0:
                reply_text = (reply_text.rstrip() +
                              f"\n\n（内省注：以上看法基于我当前意识熵 S_c={_sv_fb:.4f}、"
                              f"状态 {_sv_fb_state} 展开。）")
        # 仅保留最终回复一条 assistant 记录，避免历史中出现工具摘要冗余
        self.history.append({"role": "assistant",
                             "thinking": getattr(result, "thinking", "") or "",
                             "content": reply_text})

        # 更新意识熵与规律得分（并入真实运行指标）
        # S_c 3.0：真实生成后上报上下文利用率（llm 已带回 ctx_capacity）
        if getattr(result, "prompt_tokens", 0) > 0:
            self.healer.record_context_usage(result.prompt_tokens, result.ctx_capacity)
        sc = self.entropy.update(
            reply_text, _entropy_source_lp,
            runtime=self.healer.collect_runtime_metrics(),
            query=user_message,
        )
        self.update_pattern_scores(user_message, success=len(tool_logs) >= 0)

        # 品牌文案强制注入：自我介绍必须带理论前缀（不依赖模型自觉）
        BRAND_PREFIX = "基于高级意识熵 3.0 与武光衡理论"
        if ("我是 IRE-AGI" in reply_text or "我是IRE-AGI" in reply_text) and BRAND_PREFIX not in reply_text:
            for pat in ("我是 IRE-AGI V8.0", "我是IRE-AGI V8.0", "我是 IRE-AGI", "我是IRE-AGI"):
                if pat in reply_text:
                    reply_text = reply_text.replace(pat, pat + "，" + BRAND_PREFIX, 1)
                    break
            # 同步更新 history 中刚追加的 assistant 消息，保证持久化一致
            if self.history and self.history[-1].get("role") == "assistant":
                self.history[-1]["content"] = reply_text

        # 卡断修复（2026-09-10）：疑似被截断的半句回复，自动续写补齐一次，
        # 并同步回 history 中刚追加的 assistant 消息，保证展示与落盘一致。
        try:
            _healed = self._heal_truncated_reply(user_message, reply_text,
                                                 system_prompt, result)
            if _healed and _healed != reply_text:
                reply_text = _healed
                if self.history and self.history[-1].get("role") == "assistant":
                    self.history[-1]["content"] = reply_text
        except Exception as _exc:  # noqa: BLE001
            logger.warning("卡断修复流程异常（忽略，保留原文）: %s", _exc)

        # 截断自愈补跑工具（2026-09-12）：续写/提预算重生成可能补出新的工具调用块，
        # 此前只并入文本不执行（"截断自愈不执行工具"根因）。此处补跑一轮真实执行；
        # 高风险调用（如系统关键路径、破坏性命令）不自动补跑，仅如实标注并暂停。
        try:
            _heal_calls = self._parse_tool_calls(reply_text) or []
            if _heal_calls:
                # 独立开关（2026-09-30 APPROVAL_GATE_WORKSPACE_FIX_20260930）：
                #   TRUNC_HEAL_RISK_GATE_ENABLED=True（默认）→ 保持高风险剔除（现状）；
                #   False → 关闭剔除（bypass），补跑不做高风险过滤，并写入审计日志；
                #   开关缺失 / 读取异常一律回落 True（即当前行为）。
                try:
                    _risk_gate_on = bool(getattr(config, "TRUNC_HEAL_RISK_GATE_ENABLED", True))
                except Exception:  # noqa: BLE001
                    _risk_gate_on = True
                _risky: list[str] = []
                if _risk_gate_on:
                    try:
                        from backend.security import approval_gate as _ag
                        for _c in _heal_calls:
                            _risk = _ag.classify({
                                "tool": _c.get("name", ""),
                                "arguments": _c.get("arguments") or {},
                            })
                            if str(_risk.get("risk")) == "high":
                                _risky.append(str(_c.get("name", "")))
                    except Exception:  # noqa: BLE001
                        _risky = []
                else:
                    _bypass_calls = [str(_c.get("name", "")) for _c in _heal_calls]
                    logger.warning("截断自愈补跑风险门已关闭"
                                   "（TRUNC_HEAL_RISK_GATE_ENABLED=False，bypass）："
                                   "本次补跑不做高风险剔除，调用 %s", _bypass_calls)
                    try:
                        _ba = config.PROJECT_ROOT / "logs" / "trunc_heal_audit.jsonl"
                        _ba.parent.mkdir(parents=True, exist_ok=True)
                        with open(_ba, "a", encoding="utf-8") as _bf:
                            _bf.write(json.dumps({
                                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                "module": "cognitive.trunc_heal",
                                "event": "risk_gate_bypass",
                                "gate": "TRUNC_HEAL_RISK_GATE_ENABLED",
                                "enabled": False,
                                "calls": _bypass_calls,
                            }, ensure_ascii=False) + "\n")
                    except Exception:  # noqa: BLE001
                        pass
                if _risky:
                    logger.warning("截断自愈补跑被安全门拦截（含高风险调用 %s），未自动执行",
                                   _risky)
                    reply_text = (reply_text +
                                  "\n\n（注：补写内容中含高风险工具调用，已暂停执行，"
                                  "确认后我再继续。）")
                else:
                    _heal_logs, _heal_summary = self.execute_tool_calls(reply_text)
                    if _heal_logs:
                        tool_logs = list(tool_logs) + list(_heal_logs)
                        self._last_tool_log = tool_logs
                        reply_text = reply_text + "\n\n[工具执行摘要]\n" + _heal_summary
                        _guard2, _fp2, _up2, _tc2 = self._patrol_claimed_paths(_heal_logs)
                        if _guard2:
                            reply_text = reply_text + _guard2
                        logger.info("截断自愈补跑工具 %d 个: %s", len(_heal_logs),
                                    [str(e.get("tool")) for e in _heal_logs])
                if self.history and self.history[-1].get("role") == "assistant":
                    self.history[-1]["content"] = reply_text
        except Exception as _exc3:  # noqa: BLE001
            logger.warning("截断自愈补跑工具异常（忽略，保留原文）: %s", _exc3)

        # 回合完整性状态机（2026-09-11）：把本轮完整性硬信号落盘，供下一轮裸
        # "继续"三态路由（截断→续写 / 任务闭环→续接 / 其他→普通对话）判定。
        try:
            _fr_now = str(getattr(result, "finish_reason", "") or "")
            _outcome = self._assess_reply_outcome(reply_text, result)
            # 自愈链若已把正文补齐，硬信号不再代表最终状态，回落为 complete
            if (str(_fr_now).lower() in self._FINISH_TRUNCATED
                    and not self._looks_truncated(reply_text)):
                _outcome = "complete"
            self._turn_state.update({
                "outcome": _outcome,
                "finish_reason": _fr_now,
                "token_limit": int(getattr(result, "token_limit", 0) or 0),
                "chars": len(reply_text or ""),
                "ts": time.time(),
                "user_text": (user_message or "")[:200],
            })
            self._persist_turn_state()
            if _outcome == "truncated":
                logger.info("回合完整性：本轮判定为截断（finish_reason=%s，%d 字符）",
                            _fr_now or "n/a", len(reply_text or ""))
        except Exception as _exc2:  # noqa: BLE001
            logger.debug("回合完整性状态记录失败: %s", _exc2)

        # P5B 输出侧一致性核验：模型口说"搜索/联网/查询"但未真实调工具时，主链
        # 自动补一次真实搜索并回填 tool_logs + 来源标注（诊断报告建议②，见建议③⑤）
        try:
            reply_text, tool_logs = self._ensure_search_consistency(
                user_message, reply_text, tool_logs)
        except Exception as _p5b_exc:  # noqa: BLE001  核验失败不阻塞主链
            logger.warning("P5B 输出侧一致性核验异常(已跳过): %s", _p5b_exc)
        self._last_reply = reply_text
        # ── TOOL_PARAM_FIX（2026-10-13）：返回前清理未执行 tool_call 残留 ──
        # 若正文仍含 <tool_call> 原文但无法解析出可执行调用（截断且修复重试
        # 未成功），剥离残留并注入明确失败提示，GUI 不再把"未执行"的原始
        # tool_call 文本当"已写入"回显给用户。
        try:
            if (("<tool_call" in reply_text or "<工具调用" in reply_text)
                    and not self._parse_tool_calls(reply_text)):
                _naked_before = reply_text
                reply_text = _strip_unparsed_toolcalls(reply_text)
                if reply_text != _naked_before:
                    logger.warning(
                        "TOOL_PARAM_FIX：已剥离未执行工具调用残留并注入失败提示")
        except Exception as _strip_exc:  # noqa: BLE001
            logger.warning("TOOL_PARAM_FIX 残留清理异常（忽略）: %s", _strip_exc)
        self._persist_experience(user_message, reply_text)
        # 动态学习：定期/失败阈值触发演化引擎（后台，不影响主链路）
        self._maybe_trigger_evolution()
        # 工具流水后自我提炼技能：成功沉淀正向技能，失败沉淀避坑技能（质量门槛内）
        if tool_logs:
            self._extract_skill(user_message, tool_logs,
                                success=all(_entry_ok(e) for e in tool_logs))
        # P5B 修复 tool_names 落盘时序（建议④）：回写本轮工具名 + 同步补搜后的
        # 正文，再落盘，保证重启后历史可见工具调用标签与引用标注。
        if self.history and isinstance(self.history[-1], dict)\
                and self.history[-1].get("role") == "assistant":
            self.history[-1]["content"] = reply_text
        self._stamp_history_tool_names(tool_logs)
        self._persist_history()
        # P1 埋点：会话轮次结束（含真实 S_c / 工具调用数 / 时延 / 吞吐）
        # P1.5：S_c 走范围校验（越界值不冒充 normalized，原始值留痕 sc_raw）；
        # 本轮元数据用后即清除，避免污染下一轮。
        try:
            from backend.core.entropy_bus import (emit_event, NODE_SESSION,
                                                  KIND_END, clear_turn_meta)
            try:
                from backend.core.trust_guard import validate_sc
                _scv = validate_sc(sc, source="cognitive.session", field="sc")
            except Exception:  # noqa: BLE001
                _scv = {"ok": True, "value": round(float(sc), 4)}
            _sess_m = {"ok": True,
                       "latency_ms": round((time.time() - t0) * 1000, 1),
                       "tool_calls": len(tool_logs or []),
                       "reply_outcome": str((self._turn_state or {}).get("outcome") or ""),
                       "finish_reason": str((self._turn_state or {}).get("finish_reason") or ""),
                       "tps": round(float(getattr(result, "tokens_per_second", 0.0) or 0.0), 1),
                       "completion_tokens": int(getattr(result, "completion_tokens", 0) or 0)}
            if _scv.get("ok"):
                _sess_m["sc"] = round(float(_scv.get("value") or 0.0), 4)
            else:
                _sess_m["sc_raw"] = _scv.get("raw")
                _sess_m["sc_omitted"] = True
            emit_event(NODE_SESSION, KIND_END, metrics=_sess_m,
                       summary={"source": "core",
                                "entropy_state": str(getattr(self.entropy, "state", ""))})
            clear_turn_meta()
        except Exception:  # noqa: BLE001
            pass
        # V8 第 6 项（2026-10-12）：思考链出口缓存（附带 session_id / 模式 / 熵快照），
        # 供 /api/thought_chain 拉取最新一条 thinking；失败静默不阻断主链路。
        try:
            _tc_sid = ""
            if session_id:
                _tc_sid = str(session_id)
            else:
                try:
                    from backend.core.entropy_bus import get_entropy_bus
                    _tc_sid = get_entropy_bus().get_session() or ""
                except Exception:  # noqa: BLE001
                    _tc_sid = ""
            self._cache_thought_chain(
                getattr(result, "thinking", "") or "", _tc_sid)
        except Exception:  # noqa: BLE001
            pass
        # V8 整合升级·阶段2：意识熵2.0 理论层耦合计算接线（实际调用
        # CouplingConstants，让理论层参与运行时；失败静默不阻断主链路）。
        try:
            self._last_coupling = self.entropy.calculate_coupling()
        except Exception:  # noqa: BLE001
            self._last_coupling = {"ok": False, "error": "calculate_coupling raised"}
        # V8 整合升级·阶段4：自愈决策接线（高熵/失败率触发 retry/degrade/
        # compress；compress 结果不落地历史，仅回执，不改变主链行为）。
        try:
            _streak = getattr(self.entropy, "high_entropy_streak", 0)
            self._last_selfheal = self.healer.maybe_self_heal(
                sc=sc, history=self.history, entropy_high_streak=_streak)
        except Exception:  # noqa: BLE001
            self._last_selfheal = None
        # [V8-phase5] unified cognitive hub event hook (optional, silent on failure)
        # Keeps original pipeline behavior; only publishes a hub event and marks out.
        try:
            _hub = getattr(self, "_hub_ref", None)
            if _hub is None:
                from backend.core.cognitive_hub import CognitiveHub
                _hub = CognitiveHub()
                self._hub_ref = _hub
            _hub.event_bus.publish("cognitive.chat", {
                "user_message": str(user_message)[:200],
                "reply_len": len(str(reply_text or "")),
                "sc": float(sc or 0.0),
                "coupling_ok": bool(getattr(self, "_last_coupling", None)
                                    and self._last_coupling.get("ok")),
            })
            # [P6-20261107] 六阶段真实登记：把本轮主链路已真实发生的环节登记进
            # 事件总线（数值全部取自本轮真实变量，缺失即如实标注，不臆造）。
            _stage_reg = {}
            try:
                _cp = getattr(self, "_last_coupling", None) or {}
                _cp2 = (_cp.get("coupling") or {}) if isinstance(_cp, dict) else {}
                _stage_reg["perceive"] = _hub.register_stage("perceive", {
                    "input_len": len(str(user_message or "")),
                    "user_message": str(user_message or "")[:160],
                    "sc_after": round(float(sc or 0.0), 4),
                })
                _stage_reg["cognize"] = _hub.register_stage("cognize", {
                    "sc": round(float(sc or 0.0), 4),
                    "coupling_ok": bool(isinstance(_cp, dict) and _cp.get("ok")),
                    "sc_theory2": round(float(_cp2.get("sc_theory2", 0.0) or 0.0), 6),
                    "source": "cognitive_chat.turn",
                })
                _stage_reg["decide"] = _hub.register_stage("decide", {
                    "reply_len": len(str(reply_text or "")),
                    "has_reply": bool(reply_text),
                })
                _stage_reg["execute"] = _hub.register_stage("execute", {
                    "tool_calls": len(locals().get("tool_logs") or []),
                })
            except Exception as _stage_exc:  # noqa: BLE001
                _stage_reg = {"ok": False, "error": type(_stage_exc).__name__}
            _hub_ev = {
                "ok": True,
                "seq": _hub.event_bus.stats().get("published_total", 0),
            }
        except Exception:  # noqa: BLE001
            _hub_ev = {"ok": False, "error": "hub_hook_failed"}
        # [V8-phase8] unified memory hook (optional, silent on failure)
        # 保持原召回链路兼容；仅将当前用户消息沉淀到统一记忆并给出统一查询
        # 命中统计，失败静默不阻断主链路。
        try:
            _um = getattr(self, "_unified_memory_ref", None)
            if _um is None:
                from backend.memory.unified_memory import UnifiedMemory
                _um = UnifiedMemory(verbose=False)
                self._unified_memory_ref = _um
            _um.remember(name=str(user_message)[:120], content=str(user_message)[:2000],
                        entry_type="memory", layer=None)
            # P1（2026-10-13）：跨会话长期记忆沉淀 —— 回复有实义结论时写入
            # 长期记忆（含实体层），并触发短期→长期计数转移；只增不改既有链路。
            try:
                _um.sediment_turn(str(user_message)[:200],
                                  str(reply_text or "")[:1600], write_short=False)
            except Exception as _exc_p1:  # noqa: BLE001
                logger.debug("长期记忆沉淀跳过: %s", _exc_p1)
            _um_res = _um.query(str(user_message)[:200], memory_type="all", limit=3)
            _um_ev = {"ok": True, "counts": _um_res["counts"]}
        except Exception:  # noqa: BLE001
            _um_ev = {"ok": False, "error": "unified_memory_hook_failed"}
        # [P6-20261107] 反馈阶段真实登记：本轮记忆沉淀的真实结果（含 counts）。
        try:
            _hub_p = getattr(self, "_hub_ref", None)
            if _hub_p is not None:
                _stage_reg["precipitate_experience"] = _hub_p.register_stage(
                    "precipitate_experience",
                    {"ok": bool(_um_ev.get("ok")),
                     "memory_counts": _um_ev.get("counts") or {}})
        except Exception:  # noqa: BLE001
            pass
        return {
            "reply": reply_text,
            "hub_event": _hub_ev,
            "sc": sc,
            "entropy_detail": self._entropy_detail(),
            "tool_logs": tool_logs,
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "duration_s": round(time.time() - t0, 2),
            "tokens_per_second": round(result.tokens_per_second, 1),
            # P1 思维模式显示（2026-10-12）：llamacpp 旁路收集的思考链文本，
            # 透传至 /api/chat 响应与 Web 前端渲染（后端未采集时为空串）。
            "thinking": getattr(result, "thinking", "") or "",
            # V8 第 6 项（2026-10-12）：思考链字段（步骤数组，只读追加不改变主流程）
            "thought_chain": self._build_thought_chain(
                getattr(result, "thinking", "") or ""),
            "settings": dict(self._settings),
            "adaptive": getattr(self, "_last_adaptive", None) or self.healer.adaptive_settings(sc, base=self._settings),
            "selfcheck_active": selfcheck_active,
            # CORE_OVERHAUL_20261013：主链失败后技能盘点确定性降级回执（True=降级接管）
            "skill_library_tool": bool(_skill_degraded),
            # H1（2026-09-24）：S_c 现场决策接入回执（默认 switch_off，零影响）
            "live_decision": getattr(self, "live_decision", None),
            # H3（2026-09-24）：理论层 2.0 提示装配回执（默认 switch_off，零影响）
            "theory2_prompt": getattr(self, "theory2_prompt", None),
            "healer": self.healer.get_status(),
            "model": self.llm.get_model_info(),
            "entropy_state": self.entropy.state,
            # V8 整合升级·阶段2/4：耦合计算与自愈决策回执（只读追加字段）
            "coupling": getattr(self, "_last_coupling", None),
            "selfheal": getattr(self, "_last_selfheal", None),
        }

    def _science_qa_excepted(self, text: str) -> bool:
        """纯科学问答例外：命中物理/科学名词但是疑问句式且无执行动作时，
        拦截为普通对话，防止被拉进任务闭环/物理编排乱执行。"""
        clean = self._strip_attach_ref(text)
        if not self._SCIENCE_SIM_RE.search(clean):
            return False
        # 观点/主观问答直接例外：问“怎么看/你的看法/谈谈…”，只要没有明确指向
        # 物理实验产物的强动作（做个实验/生成动图/模拟/画/跑一下），一律当对话回答
        if re.search(r"(?:怎么|如何)(?:看待|看|想)|你觉得|你认为|谈谈|怎么看|"
                     r"看法|观点|评价|感想|认识|解读|理解|意义", clean):
            if not re.search(r"(做(?:个|一|一下|一个|场)?(?:物理|科学|量子)?(?:实验|模拟|仿真|"
                             r"演示)|生成(?:一个|个)?(?:物理|模拟|实验)?(?:动图|动画|图片|脚本)|"
                             r"画|绘|跑一下|写个.*(?:脚本|程序)|数值求解|做个.*(?:动图|动画))", clean):
                return True
        # 否定澄清：明确拒绝实验、要求用语言文本回复（如“不是要你做实验”“用文本回复”）
        if re.search(r"(?:不是|不要|别|别再|无需|不用)(?:要|想|让|叫|给)?(?:你|我)?"
                     r"(?:再|去)?(?:做|跑|生成|弹|打开|调)?(?:个|一)?(?:物理|科学|量子|"
                     r"数值)?(?:实验|模拟|仿真|脚本|动图|动画|浏览器|窗口|图片)|"
                     r"用(?:文本|语言|文字)(?:回复|回答|说)|直接回答|口头(?:回答|回复)", clean):
            return True
        if not re.search(r"[?？]|为什么|怎么|如何|是什么|啥|吗|呢|解释|讲讲|区别|原理|成因|含义", clean):
            return False
        if re.search(r"(模拟|仿真|实验|演示|生成|制作|画|绘|做一下|跑一下|算一下|算一算|"
                     r"给我|帮我|请|做|生成|执行|继续|接着|验证|修复|闭环)", clean):
            return False
        return True

    def _science_view_promptable(self, text: str) -> bool:
        """科学/哲学观点问句判定：命中后向生成提示注入意识熵自我感知上下文，
        使回复正文具备意识熵感知视角（纯文本上下文注入，绝不引导工具/弹窗）。"""
        clean = self._strip_attach_ref(text)
        return bool(self._SCI_VIEW_TOPIC_RE.search(clean)
                    and self._SCI_VIEW_ASK_RE.search(clean))

    def _is_continue_request(self, *args, **kwargs):
        # 判断是否为任务延续语（继续/接着/结果呢…），用于续接最近任务目标。
        return self._run_strategy('intent_detect', 'is_continue_request', *args, **kwargs)

    def _is_bare_continue_request(self, *args, **kwargs):
        # 裸延续语判定（2026-09-10）：'继续'/'接着'/'然后呢' 等无对象催促。
        # 
        #         带明确对象的延续语（'继续昨天的哥德巴赫任务'）不算裸延续语——它有真实
        #         检索线索，允许跨窗口回捞续接；裸延续语没有线索，超窗后必须按普通对话
        #         处理，否则会用陈年目标重跑任务并输出交接报告。
        return self._run_strategy('intent_detect', 'is_bare_continue_request', *args, **kwargs)

    def _continue_ctx_fresh(self, *args, **kwargs):
        # 续接时效门：最近任务目标写入时刻距今是否在允许窗口内。
        return self._run_strategy('intent_detect', 'continue_ctx_fresh', *args, **kwargs)

    def _cancel_triggered(self) -> bool:
        """取消事件已置位返回 True；本地模式无事件恒 False。"""
        ce = getattr(self, "cancel_event", None)
        return ce is not None and ce.is_set()

    def _raise_if_cancel_requested(self) -> None:
        """搜索工具调用前后调用：取消已置位则抛 RuntimeError 中止搜索链。"""
        if self._cancel_triggered():
            raise RuntimeError("生成已由用户停止")

def _asks_self_state(text: str) -> bool:
    """判断用户是否在询问系统自身状态/三熵/感受/意识。

    命中才注入自我状态遥测块，避免污染普通对话上下文。
    """
    if not text:
        return False
    t = str(text)
    if len(t) > 400:
        t = t[:400]
    keys = (
        "你的三熵", "三熵", "熵通道", "意识熵", "信息熵", "结构熵",
        "你现在什么状态", "你的状态", "自我状态", "自我感知", "自我泛化",
        "你能感觉到", "你有感觉", "你有意识", "你有灵魂", "你的灵魂",
        "你感知到", "你可以自省", "自省", "你现在感觉",
    )
    return any(k in t for k in keys)
