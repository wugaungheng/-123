# cognitive_task.py —— P2-1 拆分产物（由 backend/core/cognitive.py 的 CognitiveCore 原样迁出方法体，
# 不改变业务逻辑；类属性与 __init__ 等仍留在薄壳核心类中）。
from __future__ import annotations

from .cognitive_utils import *  # noqa: F401,F403
__all__ = ["CognitiveTaskMixin"]


class CognitiveTaskMixin:
    def _is_task_request(self, text: str) -> bool:
        """判断是否为需要任务闭环的执行类请求（排除纯闲聊与单步简单问答）。"""
        if not text or len(text.strip()) < 4:
            return False
        # 意识熵理论训练协议/理论问答例外：不走任务闭环，直接对话生成真实内容
        if re.search(r"(意识熵|S_c|规律库|meta_rules|上位规律|武光衡)", text, re.IGNORECASE):
            return False
        if self._NON_TASK_RE.match(text.strip()):
            return False
        # P2 修复（2026-09-10）：陈述/吐槽/情绪抱怨例外。命中闲聊陈述特征且不含
        # "请求式强动作+对象"时，按普通对话处理，避免被"帮我/实验/查看"等宽泛
        # 触发词误判为任务、强制输出"[任务闭环完成]+交接报告"。
        if self._CHITCHAT_STATEMENT_RE.search(text) and not\
                self._CHITCHAT_EXEC_EXCEPTED_RE.search(text):
            return False
        # 仅当句中带有“实际执行动作”（写/建/整理/搜索/下载/删除/修改/打开等强
        # 动词 + 具体对象）才视为任务；无执行对象的纯问询（如“你好请自我介绍”）
        # 直接当普通对话处理，不进任务闭环。
        stripped = text.strip()
        if len(stripped) <= 48 and self._NON_TASK_OPEN_RE.match(stripped):
            if not re.search(
                r"(写|生成|创建|新建|制作|整理|归类|批量|下载|爬取|抓取|删除|"
                r"移动|复制|重命名|修改|改成|修复|优化|安装|配置|运行|执行|"
                r"打开|读取|读一下|搜索|查找|分析|总结|转换|翻译|保存|输出|"
                r"测试|验证|调研|统计|报告|绘图|画图|展示|列出)"
                r"\S{0,8}(文件|脚本|程序|图片|图像|文档|网站|网页|目录|文件夹|"
                r"代码|视频|音频|数据|表格|列表|内容|这段|这个)",
                stripped,
            ):
                return False
        if len(text) < 20 and re.search(r"(等于|是多少|怎么|什么|吗|呢)", text):
            return False
        return bool(self._TASK_TRIGGER_RE.search(text))

    def _plan_task(self, user_task: str, tool_names: list[str],
                   history: str = "", extra_ctx: str = "") -> list[dict]:
        """让模型把任务拆解为可执行步骤（JSON 数组），最多 8 步。

        P2-1（2026-09-12）：提示词组装与 JSON 解析重逻辑已迁移至
        backend/agent/task_planner.Planner.plan；此处仅保留薄调用口，
        签名 / 返回结构 / 兜底语义与迁移前完全一致（向后兼容）。
        """
        if not self._task_planner_ok or self._task_planner is None:
            logger.warning("任务规划器不可用，_plan_task 返回空（调用方降级单步代码执行）")
            return []
        exp_block = self._load_failure_experience(limit=3, task_hint=user_task)
        return self._task_planner.plan(
            user_task, tool_names, history=history,
            extra_ctx=extra_ctx, experience_block=exp_block,
        )

    def _fix_tmp_path(self, s: str) -> str:
        """/tmp/、/home/、/workspace/ 及 temp/ 等路径 -> 项目 temp 目录（保持多步一致）。"""
        if isinstance(s, str) and re.match(r"^/(?:tmp|home|workspace|root|data|user)/", s):
            # P2FIX_20261006（P2 项1）：工程根硬编码 -> 运行时 PROJECT_ROOT；
            # 并新增"已在工程内则原样保留"，避免把用户给定的工程内目标路径改写成 temp。
            try:
                _p2_proot = os.path.realpath(str(config.PROJECT_ROOT))
                if os.path.realpath(s).startswith(_p2_proot + os.sep):
                    return s
            except Exception:  # noqa: BLE001
                pass
            return os.path.join(
                str(config.PROJECT_ROOT), "temp",
                os.path.basename(s))
        if isinstance(s, str) and re.match(r"^temp[/\\]", s):
            # P2FIX_20261006（P2 项1）：工程根硬编码 -> 运行时 PROJECT_ROOT
            return os.path.join(str(config.PROJECT_ROOT), s)
        return s

    def _sanitize_step_args(self, args: dict) -> dict:
        """步骤参数归一化：把模型可能给出的 Linux 风格路径/命令修正为 Windows 可用形式。"""
        out = dict(args)
        for key in ("path", "file_path", "filename", "dir", "directory"):
            if isinstance(out.get(key), str):
                out[key] = self._fix_tmp_path(out[key])
        if isinstance(out.get("code"), str):
            code = out["code"]
            # "python3 xx.py" / "python xx.py" 命令行式调用 → 转为可执行 Python
            code = re.sub(
                r"\bpython3?\s+([^\s;]+\.py)",
                lambda m: "import runpy; runpy.run_path(%s)" % json.dumps(self._fix_tmp_path(m.group(1))),
                code,
            )
            # 代码字符串内引号包裹的类 Unix 路径（open('/home/x.txt') 等）→ Windows 路径
            code = re.sub(
                r"(['\"])(/[^'\"]+)(\1)",
                lambda m: json.dumps(self._fix_tmp_path(m.group(2))),
                code,
            )
            # 代码字符串内引号包裹的 temp/ 相对路径（open('temp/x.png') 等）→ 项目绝对路径
            code = re.sub(
                r"(['\"])temp/([^'\"]*)(\1)",
                lambda m: json.dumps(os.path.join(
                    str(config.PROJECT_ROOT),
                    "temp", m.group(2))),
                code,
            )
            code = code.replace("python3 ", "python ").replace("python3 ", "python ")
            out["code"] = code
        return out

    def _generate_task_code(self, user_task: str, history: str = "") -> str:
        """规划失败兜底：让模型直接生成一段自包含 Python 代码完成整个任务。

        生成一段代码比生成 JSON 步骤稳定得多；代码在 code_exec 沙箱执行。

        P2-1（2026-09-12）：生成逻辑已迁移至 Planner.plan_code_fallback，
        此处保持薄调用口，签名 / 返回 / 兜底文本与原实现一致（向后兼容）。
        """
        if not self._task_planner_ok or self._task_planner is None:
            return "print('任务执行失败：无法生成执行代码')"
        return self._task_planner.plan_code_fallback(user_task, history=history)

    def _recent_context(self, n: int = 6) -> str:
        """取最近 n 轮对话作为任务背景上下文（截断每轮长度）。"""
        lines = []
        for item in list(self.history)[-n:]:
            role = "用户" if item.get("role") == "user" else "AI"
            text = str(item.get("content", ""))[:300].replace("\n", " ")
            lines.append(f"{role}: {text}")
        return "\n".join(lines)

    def _self_verify_artifacts(self, *args, **kwargs):
        # 从工具日志提取真实产物，用 verify_artifact 做零 LLM 依赖的客观核验。
        # 
        #         返回 (核验记录列表, 未通过数)。核验对象：
        #         - image_generation / gif_generation -> 图片存在、可解码、非空白/纯色；
        #         - image_edit      -> 同上，并要求与原图存在差异（确认确实发生了修改）；
        #         - file_write      -> 文件存在且非空；其中脚本(.py/.ps1/.bat/.cmd/.sh/.js)与
        #                              网页(.html/.htm)类产物必须再真实运行/打开一次
        #                              （type=launch），核验的是"能打开"而非仅"存在"；
        #         - code_exec       -> 源码中以写模式写出的脚本/网页路径同样纳入"能否打开"核验
        #                              （自动化脚本常经此通道落盘，只查存在会漏检打不开的脚本）。
        return self._run_strategy('artifact_verify', 'self_verify_artifacts', *args, **kwargs)

    def _patrol_claimed_paths(
        self, tool_logs: list[dict[str, Any]]
    ) -> tuple[str, list[str], list[str], int]:
        """防路径幻觉巡检锁（V8 路径幻觉修复核心，可独立自测）。

        对工具日志中出现的每个本地产物路径做客观磁盘核验（存在 && size>0）。
        - file_read / search_files / verify_artifact 的成功返回自带存在性证据，直接入信任集；
        - 其余工具结果中出现的路径逐个调 verify_artifact(type=file) 核验；
        - 核验失败（不存在/为空文件）进入 fake_paths；核验通道不可用进入 unknown_paths。
        返回 (guard 文本, fake_paths, unknown_paths, trusted_count)。
        """
        fake_paths: list[str] = []
        unknown_paths: list[str] = []
        trusted: set[str] = set()
        _path_re = re.compile(
            r"[A-Za-z]:[\\/][^\s\"'<>|,;]+\.(?:gif|png|jpe?g|webp|bmp|"
            r"mp4|avi|mov|mkv|txt|md|py|json|csv|log|ya?ml|html?|docx?|"
            r"xlsx?|pptx?|pdf|zip|rar)", re.IGNORECASE)
        for entry in tool_logs:
            if not isinstance(entry, dict):
                continue
            tool = entry.get("tool", "")
            blob = " ".join([
                str(entry.get("arguments") or ""),
                str(entry.get("result") or "")])
            if tool in ("file_read", "search_files", "verify_artifact"):
                if _entry_ok(entry):
                    trusted.update(_path_re.findall(blob))
                continue
            for p in set(_path_re.findall(blob)):
                if p in trusted:
                    continue
                try:
                    v = self.tools.call("verify_artifact", {"type": "file", "path": p})
                    if v.get("immune_blocked") or v.get("status") == "error":
                        unknown_paths.append(p)
                    else:
                        vres = v.get("result") if isinstance(v.get("result"), dict) else v
                        if bool(vres.get("ok")):
                            trusted.add(p)
                        else:
                            fake_paths.append(p)
                except Exception:  # noqa: BLE001
                    unknown_paths.append(p)
        fake_paths = list(dict.fromkeys(fake_paths))
        unknown_paths = list(dict.fromkeys(unknown_paths))
        guard = ""
        if fake_paths or unknown_paths:
            guard = (
                "\n\n[产物路径客观巡检结果] 系统已对上述工具日志中出现的"
                "本地文件路径逐一做磁盘核验（要求真实存在且 size>0）：\n")
            if fake_paths:
                guard += (
                    "- 以下路径经核验【不存在或为空文件】，严禁在最终回答中声称"
                    "已生成/引用它们，必须如实说明生成失败或先重新真实生成：\n  "
                    + "\n  ".join(fake_paths) + "\n")
            if unknown_paths:
                guard += (
                    "- 以下路径未能完成客观核验（核验通道不可用），引用前必须先用"
                    "search_files 确认真实存在，否则禁止引用：\n  "
                    + "\n  ".join(unknown_paths) + "\n")
        return guard, fake_paths, unknown_paths, len(trusted)

    @staticmethod
    def _truth_norm(text: str) -> tuple[str, list[float]]:
        """归一化执行输出：非数字骨架 + 数字序列（供容差比对）。"""
        s = str(text or "")
        nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", s)]
        skeleton = re.sub(r"-?\d+(?:\.\d+)?", "#", s)
        skeleton = re.sub(r"\s+", " ", skeleton).strip()
        return skeleton, nums

    @classmethod
    def _truth_same(cls, a: str, b: str) -> tuple[bool, str]:
        """归一化比对两次执行输出：结构必须一致，数字容差 ±1 或 1%。"""
        sa, na = cls._truth_norm(a)
        sb, nb = cls._truth_norm(b)
        if sa != sb:
            return False, "输出结构不一致"
        if len(na) != len(nb):
            return False, f"数值个数不一致（{len(na)} vs {len(nb)}）"
        for i, (x, y) in enumerate(zip(na, nb)):
            if abs(x - y) > max(1.0, 0.01 * abs(x)):
                return False, f"第 {i + 1} 个数值不一致（{x} vs {y}）"
        return True, "一致"

    def _truth_replay_check(self, logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """对 code_exec 只读执行结论做客观真值重放比对（P0-2 闭环）。

        返回核验记录（与 _self_verify_artifacts 同构，便于统一统计与展示）；
        无法参与判定的步骤（含写操作/非确定性/超出重放预算/通道不可用）跳过并
        计入 self._truth_last["skipped"]，不伪造"通过"，也不制造假失败。
        """
        enabled = bool(getattr(config, "VERIFY_TRUTH_CHECK_ENABLED", True))
        self._truth_last = {"enabled": enabled, "checked": 0, "skipped": 0}
        if not enabled:
            return []
        root = str(getattr(config, "PROJECT_ROOT", "") or "")
        max_steps = int(getattr(config, "VERIFY_TRUTH_REPLAY_MAX", 5) or 5)
        records: list[dict[str, Any]] = []
        checked = 0
        for entry in logs or []:
            if not isinstance(entry, dict) or entry.get("tool") != "code_exec":
                continue
            res = entry.get("result")
            if isinstance(res, dict) and isinstance(res.get("result"), dict):
                res = res["result"]
            if not isinstance(res, dict) or "exit_code" not in res:
                self._truth_last["skipped"] += 1
                continue
            args = entry.get("arguments") or entry.get("args") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:  # noqa: BLE001
                    args = {}
            code = str((args or {}).get("code") or "").strip()
            if not code:
                self._truth_last["skipped"] += 1
                continue
            if res.get("exit_code") != 0:
                self._truth_last["skipped"] += 1
                continue  # 已失败的执行不在本闭环判定范围
            if self._TRUTH_WRITE_RE.search(code) or self._TRUTH_NONDET_RE.search(code):
                self._truth_last["skipped"] += 1
                continue  # 有副作用或不可复算，跳过（绝不重放写操作）
            if checked >= max_steps:
                self._truth_last["skipped"] += 1
                continue
            cwd = str(res.get("cwd") or "")
            proj = str(res.get("project_root") or root)
            stdout0 = str(res.get("stdout") or "")
            root_hint = any(w in code for w in self._TRUTH_ROOT_WORDS)
            abs_anchored = ("PROJECT_ROOT" in code) or bool(re.search(r"[A-Za-z]:[\\/]", code))
            # ① 目录一致性：语义指向工程根 + 相对路径 + 实际不在工程根 → 结论不可信
            if (root_hint and proj and cwd and not abs_anchored
                    and self._TRUTH_REL_RE.search(code)
                    and os.path.normcase(os.path.abspath(cwd))
                    != os.path.normcase(os.path.abspath(proj))):
                records.append({
                    "tool": "code_exec_truth", "path": cwd, "ok": False,
                    "verdict": ("目录错位：代码语义指向工程根且用相对路径，实际 cwd="
                                f"{cwd}（工程根={proj}）→ 执行结论不可作为真值"),
                })
                checked += 1
                continue
            # ② 可复算性：相同 cwd 重放同一段只读代码，归一化输出必须一致
            try:
                again = self.tools.call("code_exec", {"code": code,
                                                      "workdir": cwd or None})
            except Exception:  # noqa: BLE001
                self._truth_last["skipped"] += 1
                continue
            if isinstance(again, dict) and isinstance(again.get("result"), dict):
                again = again["result"]
            if not isinstance(again, dict) or "exit_code" not in again:
                self._truth_last["skipped"] += 1
                continue
            checked += 1
            if again.get("exit_code") != 0:
                records.append({
                    "tool": "code_exec_truth", "path": cwd, "ok": False,
                    "verdict": (f"真值重放执行失败（exit={again.get('exit_code')}），"
                                "无法确认执行结论"),
                })
                continue
            same, why = self._truth_same(stdout0, str(again.get("stdout") or ""))
            records.append({
                "tool": "code_exec_truth", "path": cwd, "ok": bool(same),
                "verdict": ("真值重放一致（cwd=%s）" % (cwd or "?")) if same
                else f"真值重放不一致：{why}",
            })
        self._truth_last["checked"] = checked
        return records

    def _self_verify_loop(
        self, user_message: str, logs: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], bool, list[dict[str, Any]]]:
        """自检主循环：核验 -> 失败自动修正重试（≤2 次）-> 复核。

        对 image_generation 空白/纯色这类确定性可修复的失败，基于原 prompt
        重新生成更丰富的内容并再次核验，形成"核验-修正-复核"闭环。
        返回 (最终核验记录, 是否全部通过, 修正动作日志)。
        """
        try:
            records, _fail_count = self._self_verify_artifacts(logs)
        except Exception as exc:  # noqa: BLE001
            # P0-2 fail-safe：核验通道异常绝不再兜底为"通过"（原实现 records=[]+ok=True
            # 会把未核验的产物当成达标，属静默误判）。开关关闭时保留旧语义以便回滚。
            logger.warning("产物核验通道异常: %s", exc)
            if bool(getattr(config, "VERIFY_TRUTH_CHECK_ENABLED", True)):
                records = [{
                    "tool": "verify_artifact", "path": "(核验通道)", "ok": False,
                    "verdict": f"核验通道异常，按未通过处理（fail-safe）：{exc}",
                }]
            else:
                records = []
        fixes: list[dict[str, Any]] = []
        attempts = 0
        max_retry = int(getattr(config, "VERIFY_MAX_RETRIES", 2))
        resolved: set[str] = set()  # 已被自动修正闭环解决的失败产物路径
        while attempts < max_retry:
            pending = [
                r for r in records
                if not r.get("ok") and r.get("path") not in resolved
                and r.get("tool") == "image_generation"
            ]
            if not pending:
                break  # 无可自动修复的生成型失败
            target = pending[0]
            try:
                prev_args = target.get("arguments") or {}
                prompt = str(prev_args.get("prompt", "")) or user_message
                fix_attempt = self.tools.call("image_generation", {
                    "prompt": prompt + "（重要：上一次生成的图被客观核验为空白/纯色无效图，"
                                      "这次必须生成内容丰富、结构清晰的完整画面，严禁产生空白或单色图）",
                })
                fixes.append(fix_attempt)
                logs.append(fix_attempt)
                rv = self._self_verify_artifacts([fix_attempt])
                if len(rv[0]) == 1 and rv[1] == 0:
                    resolved.add(target["path"])
            except Exception as exc:  # noqa: BLE001
                fixes.append({"tool": "image_generation", "status": "error",
                              "result": {"error": str(exc)}})
            attempts += 1
            records, _fail_count = self._self_verify_artifacts(logs)
        # 结果校验闭环（P0-2）：执行结论 vs 客观真值重放比对（只读、零副作用）
        truth_records = self._truth_replay_check(logs)
        if truth_records:
            records = list(records) + truth_records
        # 最终只统计未被自动修正解决的失败项
        final_fail = sum(
            1 for r in records
            if not r.get("ok") and r.get("path") not in resolved
        )
        return records, final_fail == 0, fixes

    def _longform_request(self, text: str) -> Optional[dict[str, Any]]:
        """识别"写 N 字长文"类请求；非长文请求返回 None（原路由零回归）。"""
        if not bool(getattr(config, "LONGFORM_PIPELINE_ENABLED", True)):
            return None
        if remote_guard is not None and remote_guard.is_remote():
            return None  # 远程受限：不触发本地长文写作闭环
        try:
            from .longform_writer import parse_longform_request
        except Exception as exc:  # noqa: BLE001
            logger.warning("长文管线模块加载失败，回落原链路: %s", exc)
            return None
        try:
            return parse_longform_request(text, str(config.PROJECT_ROOT / "temp"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("长文请求解析失败，回落原链路: %s", exc)
            return None

    def _run_longform_workflow(self, user_message: str,
                               req: dict[str, Any]) -> Optional[dict]:
        """硬性分段生成长文 → 逐段追加落盘 → 累计字数达标判定 → 客观核验 → 交接报告。"""
        try:
            from .longform_writer import run_longform
        except Exception as exc:  # noqa: BLE001
            logger.warning("长文管线不可用，回落原链路: %s", exc)
            return None
        t0 = time.time()
        goal = int(req.get("goal_chars") or 0)
        try:
            res = run_longform(self, req)
        except Exception as exc:  # noqa: BLE001
            logger.exception("长文管线执行异常: %s", exc)
            self._persist_failure_experience(user_message, f"长文管线异常: {exc}")
            return None
        vres = res.get("verify") or {}
        checks = vres.get("checks") or {}
        ok = bool(res.get("ok"))
        path = str(res.get("path") or "")
        actual = int(res.get("chars") or 0)
        verdict = ("已通过（存在 + 字数达标 + 无占位内容）" if ok
                   else "未通过（字数不足或含占位内容）")
        logs: list[dict[str, Any]] = [{
            "tool": "verify_artifact",
            "arguments": {"type": "file", "path": path, "min_chars": goal,
                          "forbid_placeholder": True},
            "result": vres,
            "ok": ok,
            "summary": f"{path} -> {verdict}",
        }]
        self._last_tool_log = logs
        self._last_verify = {
            "verifies": [{"tool": "verify_artifact", "path": path, "ok": ok,
                          "verdict": verdict,
                          "detail": f"目标 {goal} 字 / 实际 {actual} 字 "
                                    f"(中文字 {res.get('cjk')} + 西文词 {res.get('words')})"}],
            "all_passed": ok,
            "fixes": [],
        }
        backup = res.get("backup_path") or ""
        head = (f"[长文写作完成] 目标 {goal} 字，实际落盘 {actual} 字"
                if ok else
                f"[长文写作未达标] 目标 {goal} 字，实际落盘 {actual} 字")
        report = [
            head,
            f"落盘文件：{path}",
            (f"分段执行：{res.get('segments')} 段（占位重生成 {res.get('placeholder_retries')} 次，"
             f"顶断续写 {res.get('truncation_resumes')} 次，"
             f"提前收尾补齐 {res.get('short_resumes')} 次，丢弃 {res.get('skipped_segments')} 段），"
             f"耗时 {res.get('elapsed_s')} 秒"),
            ("客观核验：verify_artifact ok=True，字数校验 "
             f"min_chars={checks.get('min_chars', goal)}、实际 {checks.get('char_count', actual)}，"
             "占位检测未命中；" if ok else
             "客观核验：verify_artifact ok=False，"
             f"checks={ {k: v for k, v in checks.items() if k in ('char_count', 'min_chars', 'min_chars_ok', 'placeholder', 'placeholder_ok')} }；"),
        ]
        if backup:
            report.append(f"原文件已备份：{backup}")
        if not ok:
            report.append("说明：已达到安全阀（段数/时长）仍未补足目标字数，文件按已写内容保留；"
                          "可要求“继续补写”后由本管线接着写。")
        reply = "\n".join(report)
        runtime = self.healer.collect_runtime_metrics()
        if not ok:
            runtime = dict(runtime, failure=min(1.0, runtime.get("failure", 0.0) + 0.2))
            self._persist_failure_experience(user_message, reply[:500])
        sc = self.entropy.update(reply, None, runtime=runtime, query=user_message)
        self.update_pattern_scores(user_message, success=ok)
        self._last_reply = reply
        self._record_evolution_experience(user_message, ok)
        logger.info("长文闭环: goal=%d actual=%d ok=%s path=%s %.1fs",
                    goal, actual, ok, path, time.time() - t0)
        return {
            "reply": reply,
            "sc": sc,
            "entropy_detail": self.entropy.get_history(1)[0] if self.entropy.get_history(1) else {},
            "tool_logs": logs,
            "verify": getattr(self, "_last_verify", None),
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "duration_s": round(time.time() - t0, 2),
            "tokens_per_second": 0.0,
            "settings": dict(self._settings),
            "longform_workflow": True,
            "longform_detail": res,
            # P4_FIX 2026-10-12: 保持 /api/chat 响应恒含 thinking 键
            "thinking": "",
        }

    def _collect_recall_evidence(self, logs: Optional[list]) -> tuple:
        """提取本轮记忆检索（memory_search_v2）的旁路证据，供闭环完成态裁决使用。

        返回 (facts_text, retrieval_ok, render_rule)：
          facts_text   —— answer_facts 原始事实串（未经改写）拼接文本，无则空串；
          retrieval_ok —— 检索工具自报的可信命中判定；本轮未发生记忆检索时为 None；
          render_rule  —— 检索工具下发的渲染强约束文本，无则为空串。

        边界：只读留痕、不判定业务结果；缺字段一律按“无证据”返回（None/空串），
        仅取最近一次检索记录，避免跨轮证据混用导致误降级。
        """
        facts_parts: list[str] = []
        rule = ""
        ok: Optional[bool] = None
        hints = ("memory_search", "memory_recall", "knowledge_search")
        for entry in reversed(list(logs or [])):
            if not isinstance(entry, dict):
                continue
            if not any(h in str(entry.get("tool", "") or "") for h in hints):
                continue
            payload: Any = entry.get("result")
            for _ in range(3):  # 兼容 registry 包装层 {"result": {...}} 的嵌套
                if isinstance(payload, dict) and isinstance(payload.get("result"), dict):
                    payload = payload["result"]
                else:
                    break
            if not isinstance(payload, dict):
                continue
            if isinstance(payload.get("retrieval_ok"), bool):
                ok = bool(payload["retrieval_ok"])
            rule = str(payload.get("render_rule") or "").strip()
            _facts = payload.get("answer_facts")
            if _facts:
                if isinstance(_facts, (list, tuple)):
                    facts_parts.append(
                        "\n".join(str(x) for x in _facts if str(x or "").strip()))
                else:
                    facts_parts.append(str(_facts))
            break  # 仅取最新一次检索记录
        facts_text = "\n".join(p for p in facts_parts if p.strip()).strip()
        return (facts_text[:1500], ok, rule)

    def _recall_render_guard(self, user_message: str,
                             tool_logs: Optional[list]) -> Optional[tuple]:
        """记忆检索闭环裁决渲染守卫。

        返回 (header, body) 表示需按裁决渲染；返回 None 表示本轮不干预
        （非记忆/事实检索问句）。
        """
        msg = str(user_message or "")
        if not msg:
            return None
        _code = self._RECALL_CODE_RE.search(msg)
        _code_ok = bool(_code and re.search(r"\d", _code.group(0)))
        triggered = bool(self._MEMORY_INTENT_RE.search(msg)) or bool(
            _code_ok and self._RECALL_PROBE_RE.search(msg))
        if not triggered:
            return None
        facts, ok, rule = self._collect_recall_evidence(tool_logs)
        # 2026-09-22 二次修复（真实链路）：仅当"未判定为命中"时才复核。
        # 真实链路里模型自调的 memory_search_v2 常把整句/上下文长串当 query，
        # 命中条目分数低于阈值 → qualified=0 / retrieval_ok=false（假阴性）。
        # 因此这里用**被问实体代号**（或整句）做一次只读复核补调：命中被问实体
        # 即计命中（与提问实体真实对齐），任何空参/长参数广召回一律不采信。
        if not (bool(ok) and facts):
            _mq = self._RECALL_CODE_RE.search(msg)
            _probe = _mq.group(0) if (_mq and re.search(r"\d", _mq.group(0))) else msg[:200]
            payload: Any = None
            try:
                payload = self.tools.call("memory_search_v2",
                                          {"query": _probe, "limit": 10})
            except Exception as exc:  # noqa: BLE001 —— 兜底检索失败不得影响正文
                logger.warning("记忆检索复核补调失败: %s", exc)
            for _ in range(3):  # 兼容 registry 包装层嵌套
                if isinstance(payload, dict) and isinstance(payload.get("result"), dict):
                    payload = payload["result"]
                else:
                    break
            if isinstance(payload, dict):
                if isinstance(payload.get("retrieval_ok"), bool):
                    ok = bool(payload["retrieval_ok"])
                if not rule:
                    rule = str(payload.get("render_rule") or "").strip()
                _f = payload.get("answer_facts")
                if _f:
                    if isinstance(_f, (list, tuple)):
                        facts = "\n".join(str(x) for x in _f if str(x or "").strip())
                    else:
                        facts = str(_f)
                    facts = facts[:1500].strip()
                if not facts:
                    _hint = str(payload.get("hint") or "").strip()
                    if _hint:
                        rule = _hint + ("\n" + rule if rule else "")
        if bool(ok) and facts:
            # P0-1（2026-10-21）：记忆检索结果一律以"历史记录、仅参考"口径呈现，
            # 实时工具执行结果优先，禁止旧失败结论覆盖本轮实时成功结果。
            return (self._RECALL_HEAD_DONE,
                    "历史记忆检索结果（本地记忆库，仅参考；已标注历史记录与时间戳，"
                    "实时结果优先）：\n" + facts)
        body = ("本轮记忆检索未获得与被问实体对齐的可信事实"
                "（命中条目未通过实体对齐门槛，视同未检索到），不作为任务完成交付。")
        if rule:
            body = body + "\n" + rule[:600]
        return (self._RECALL_HEAD_UNDONE, body)

    def _run_task_workflow(self, user_message: str) -> Optional[dict]:
        """任务驱动闭环主入口：规划 → 逐步骤执行（失败自动修正重试）→ 交接报告。"""
        if remote_guard is not None and remote_guard.is_remote():
            # 远程受限：任务驱动闭环会自主规划并执行多步工具（含代码生成/执行），
            # 一律降级为普通对话，绝不远程触发
            return None
        # 纯科学问答（疑问句式、无执行动作）拦截：降级普通对话，不乱执行工具
        if self._science_qa_excepted(user_message):
            return None
        # [A3 2026-11-16] 自感问句（三熵/自身状态/意识/灵魂）不属于执行类任务，
        # 一律降级普通对话：交由 build_system_prompt 注入「自我状态遥测 · 工具返回」
        # 后如实作答，避免被任务闭环劫持去查代码/查 RSI 状态（表现为答"无熵通道"）。
        try:
            _ss_keys = (
                "你的三熵", "三熵", "熵通道", "意识熵", "信息熵", "结构熵",
                "你现在什么状态", "你的状态", "自我状态", "自我感知", "自我泛化",
                "你能感觉到", "你有感觉", "你有意识", "你有灵魂", "你的灵魂",
                "你感知到", "你可以自省", "自省", "你现在感觉",
            )
            _ss_q = str(user_message or "")[:400]
            if _ss_q and any(_k in _ss_q for _k in _ss_keys):
                logger.info("自感问句降级普通对话（跳过任务闭环）: %s", _ss_q[:40])
                return None
        except Exception as _exc:  # noqa: BLE001
            logger.debug("自感问句判定跳过: %s", _exc)
        raw_user_message = user_message  # 未加工原话，供续接目标落盘判定
        eff_task = user_message
        recall_ctx = ""
        # "继续/接着做/结果呢" 类延续语：续接最近一次任务闭环目标，真正接着做
        # 2026-09-10 修复：裸延续语（无对象）加时效门——目标写入时刻超出窗口
        # （CONTINUE_MAX_IDLE_MINUTES，默认 30 分钟）时不再续接，直接降级普通
        # 对话，避免陈年目标被一句"继续"劫持后重跑并输出交接报告。
        if self._is_continue_request(user_message):
            _bare = self._is_bare_continue_request(user_message)
            # 回合完整性状态机（2026-09-11）：上一轮被截断时的裸"继续"是"接着写"，
            # 不是重跑任务 —— 直接让路回普通对话（续写由 chat 主链 + 截断自愈链
            # 完成），避免文本断层的对话被陈年任务目标劫持。
            if _bare and self._resolve_continue_route() == "fill_text":
                logger.info("裸延续语命中截断态，按续写对话处理，不续接任务目标")
                return None
            if _bare and not self._continue_ctx_fresh():
                logger.info("裸延续语已超续接窗口，降级为普通对话: %s",
                            user_message.strip()[:30])
                return None
            if not self._last_task_goal and not _bare:
                # 2026-09-10 修复（"继续昨天的哥德巴赫任务"跑偏根因之二）：目标只存内存、
                # GUI 重启即失 → 续接没有真实目标，弱模型自行发挥（量子力学幻觉、乱建脚本）。
                # 内存/磁盘都取不到时，改为从落盘对话历史/经验库回捞"上次任务"，有据可续。
                recalled = self._recall_task_from_experience(user_message)
                if recalled:
                    self._last_task_goal = recalled
                    self._save_last_task_goal()
                    logger.info("续接目标缺失，已从落盘对话历史/经验库回捞: %s", recalled[:60])
            if self._last_task_goal:
                eff_task = ("继续之前的任务（用户催促/要求继续并查看结果，请完整执行并出结论）："
                            + self._last_task_goal)
                recall_ctx = self._format_experience_recall(self._last_task_goal)
        if not self._is_task_request(eff_task):
            return None
        user_message = eff_task
        # 供下轮"继续/接着做"延续路由：续接语沿用原目标（否则"继续之前的任务（…）"
        # 会被当成新目标层层套娃）；并把目标落盘，跨天/GUI 重启后仍可续接。
        if raw_user_message == eff_task or not self._last_task_goal:
            self._last_task_goal = user_message
            self._save_last_task_goal()
        # P0-1 闭环修复（2026-10-02）：任务路径经验注入——补位 _chat_pipeline 中
        # 因 _run_task_workflow 提前 return 而被跳过的 _related_memory_block 注入点。
        # 注入同时进入 ①任务规划 extra_ctx ②交接报告 prompt，保证解题路径能召回
        # 到「用户纠正/已核验」的权威结论，而不只是执行步骤。
        if self._learn_closure_on():
            try:
                _tp_mem = self._task_path_memory_block(user_message)
            except Exception as exc:  # noqa: BLE001
                _tp_mem = ""
                logger.debug("任务路径经验注入失败（不影响主链路）: %s", exc)
            if _tp_mem:
                recall_ctx = (recall_ctx + _tp_mem).strip()
        # [OPT_APPROVAL_GATE] 任务前置安全说明：『自动化/开启』类任务注入安全提示，
        # 说明可能触发批准门/行为级急停及预计等待；被 brake_latched 拒绝时，
        # 由 registry 拒绝信息（pending + 剩余秒数 + 暂停写脚本指引）兜底提示。
        try:
            _gate_note = self._approval_gate_preflight_note(user_message)
        except Exception:  # noqa: BLE001
            _gate_note = ""
        if _gate_note:
            recall_ctx = (recall_ctx + "\n" + _gate_note).strip()
            logger.info("安全前置说明注入（任务可能触发批准门/急停）: %s",
                        user_message.strip()[:40])
        # 物理/科学实验任务：确定性数值模拟编排（写脚本→执行→核验→打开→报告），
        # 不再依赖弱模型规划步骤，杜绝误映射到模板动画
        if self._is_physics_run_request(user_message):
            sim_reply = self._run_physics_sim_workflow(user_message)
            if sim_reply is not None:
                return sim_reply

        ctx = self._recent_context()
        tool_names = [t["name"] for t in self.tools.list_tools()]
        steps = self._plan_task(user_message, tool_names, history=ctx,
                                extra_ctx=recall_ctx)
        if not steps:
            logger.warning("任务规划为空，降级为单步代码执行: %s", user_message[:60])
            code = self._generate_task_code(user_message, history=ctx)
            steps = [{"goal": "执行用户任务", "tool": "code_exec",
                      "arguments": {"code": code}}]

        logs: list[dict[str, Any]] = []
        step_results: list[str] = []
        t0 = time.time()

        def _exec_steps(plan_steps: list[dict]) -> tuple[list[str], list[dict[str, Any]]]:
            """执行规划步骤：修正参数→换工具→委派子代理三级补救；返回 (结果文本, 日志)。

            P2-1（2026-09-12）：执行引擎重逻辑已整体迁移至
            backend/agent/task_planner.TaskQueue.execute_steps；此处保持薄调用口，
            签名 / 文本输出格式与迁移前完全一致（向后兼容）。
            """
            if not self._task_planner_ok or self._task_queue is None:
                return ([f"步骤{idx + 1}[{step.get('goal', '')}]: 失败(任务规划器不可用)"
                         for idx, step in enumerate(plan_steps)], [])
            return self._task_queue.execute_steps(plan_steps, tool_names)

        # 第 1 轮执行：先尝试 P2-3 多Agent自动分发（仅复杂多步任务触发）。
        # 触发成功(dispatched) → 采用子Agent编排回写结果；未触发(None)或分发
        # 失败(fallback) → 降级回原本地工具路由 _exec_steps，主链路不中断、零回归。
        _dispatch = None
        _bridge = getattr(self, "_auto_dispatch_bridge", None)
        if _bridge is not None:
            try:
                _dispatch = _bridge.try_dispatch(
                    user_message, tool_names, steps=steps,
                    history=ctx, extra_ctx=recall_ctx)
            except Exception as exc:  # noqa: BLE001
                logger.warning("自动分发桥接异常，降级本地执行: %s", exc)
                _dispatch = None
        if _dispatch and _dispatch.get("mode") == "dispatched":
            step_results = _dispatch.get("step_results") or []
            logs = _dispatch.get("logs") or []
            logger.info("P2-3 自动分发：%d 节点经 AutoDispatcher 编排完成（本地省略）",
                        len(_dispatch.get("step_results") or []))
        else:
            step_results, logs = _exec_steps(steps)

        # 失败补救循环：有失败步骤则重新规划替代方案再执行（不装死，最多 2 轮）
        # WGH_FIX3：原地打转检测——若新一轮补救后失败目标集合与上一轮完全相同，
        # 说明是确定性失败（路径/文件不存在、外部服务不可达等），再规划只会继续
        # 空转（真实案例：D:\数据\sales_2026.xlsx 不存在，模型反复探测 42 次工具
        # 报错仍"干不了"），立即停止并在交接报告中如实说明失败原因。
        _prev_failed: set = set()
        for _round in range(2):
            failed_goals = [s for s in step_results if "失败" in s or "不存在" in s]
            if not failed_goals:
                break
            _cur = set(failed_goals)
            if _cur and _cur == _prev_failed:
                logs.append({"tool": "task_workflow", "arguments": {},
                             "result": "补救规划原地打转（失败目标无变化），停止空转并如实报告",
                             "status": "failed"})
                logger.info("任务补救原地打转，停止空转: %s", " / ".join(sorted(_cur)[:3]))
                break
            _prev_failed = _cur
            remedy_text = (
                "以下步骤执行失败，请重新规划完全不同的替代执行方案（换工具/换路径/换实现方式），"
                "确保不再使用已失败的方式：\n" + "\n".join(failed_goals[:6])
            )
            new_steps = self._plan_task(remedy_text, tool_names, history=ctx)
            if not new_steps:
                break
            new_results, new_logs = _exec_steps(new_steps)
            step_results.extend(new_results)
            logs.extend(new_logs)

        # === 意识熵感知自检闭环：对真实产物执行客观核验，防模型编造成功 ===
        verify_records: list[dict[str, Any]] = []
        verify_fail_count = 0
        try:
            verify_records, verify_ok, _fixes = self._self_verify_loop(user_message, logs)
            verify_fail_count = sum(0 if (r.get("ok")) else 1 for r in verify_records)
            self._last_verify = {
                "verifies": verify_records,
                "all_passed": verify_ok,
                "truth_check": dict(getattr(self, "_truth_last", {}) or {}),
                "fixes": [{"tool": f.get("tool"), "status": f.get("status"),
                           "result": f.get("result")} for f in _fixes],
            }
        except Exception as exc:  # noqa: BLE001
            # P0-2 闭环：自检核验不可用时不再兜底为"通过"（原 all_passed=True 属静默
            # 误判），而是按未通过处理（fail-safe）；开关关闭时保留旧语义便于一键回滚。
            _fail_safe = bool(getattr(config, "VERIFY_TRUTH_CHECK_ENABLED", True))
            verify_records, verify_ok = [], (not _fail_safe)
            verify_fail_count = 0 if verify_ok else 1
            self._last_verify = {"verifies": [], "all_passed": verify_ok,
                                 "truth_check": dict(getattr(self, "_truth_last", {}) or {}),
                                 "fail_safe": _fail_safe, "fixes": []}
            logger.warning("自检核验环节异常（fail-safe=%s）: %s", _fail_safe, exc)
        if verify_fail_count > 0:
            self.healer.record_tool(ok=False)

        # 交接报告：基于真实执行流水 + 产物核验证据让模型总结
        workflow_done = all("失败" not in s for s in step_results) and verify_ok
        # D 修复（2026-10-10）：done=True 与工具报错/自检覆盖率联动——本轮存在工具
        # 执行报错或自检覆盖率不足时，不得宣告完整闭环（completion_auditor 已采集
        # _RUN["errors"]，此处纳入判定；自检任务另做覆盖率勾稽）。
        _audit_errors: list = []
        _cov_block = ""
        try:
            from .. import completion_auditor as _ca
            _audit_errors = list(_ca._RUN.get("errors") or [])
            _ca.note_self_test_coverage(user_message, logs)
            _cov_block = _ca.self_test_coverage_block()
        except Exception:  # noqa: BLE001
            _audit_errors, _cov_block = [], ""
        if _audit_errors:
            workflow_done = False
        # P0 修复（2026-10-18）：主链闭环判定联动"用户目标路径缺失"——此前
        # _check_user_targets 只在文本层（audit_reply_text）降级表头，主链
        # workflow_done 未联动，导致"回复称三步成功但磁盘无 step_c/final.txt"
        # 时审计守卫已警告、主链仍报 [任务闭环完成]（执行链与审计链未收敛）。
        _user_missing: list = []
        try:
            _user_missing = list(_ca._check_user_targets(dict(_ca._VERIFIED), 10))
        except Exception:  # noqa: BLE001
            _user_missing = []
        if _user_missing:
            workflow_done = False
        if _cov_block and ("未覆盖" in _cov_block or "覆盖率不足" in _cov_block):
            workflow_done = False
        # === P0 缺陷③闭环修复（2026-09-22）：完成态声明与检索事实串对齐 ===
        # 背景：闭环报告曾在正文仅含“见步骤N输出”等未填充占位时仍以 [任务闭环完成]
        # 声明成功（完成态声明失真）。此处对接 memory_search_v2 旁路字段
        # （render_rule / answer_facts / retrieval_ok）：
        #   ① 事实串非空 → 原始事实串直接渲染进报告正文（不做改写）；
        #   ② retrieval_ok=false 或事实串为空 → 显式降级为“未完成/检索失败”。
        # 本轮未发生记忆检索时 _recall_ok 为 None，判定语义与改动前逐位一致。
        _recall_facts, _recall_ok, _recall_rule = self._collect_recall_evidence(logs)
        _recall_degraded = bool(_recall_ok is not None
                                and (not _recall_ok or not _recall_facts))
        if _recall_degraded:
            workflow_done = False

        _done_head = ("[任务闭环完成]" if workflow_done
                      else "[任务闭环执行完毕（含失败步骤）]")
        if _recall_degraded:
            _done_head = "[任务闭环未完成：记忆检索失败/无可信事实串]"
        verify_block = ""
        if verify_records:
            verify_block = (
                "\n\n产物客观核验结果（verify_artifact，来自真实磁盘检查）：\n"
                + "\n".join(f"- {r['tool']} -> {r['path']}: {r['verdict']}" for r in verify_records)
            )
        if verify_fail_count:
            verify_block += f"\n注意：共有 {verify_fail_count} 项产物未通过核验，禁止将其声明为成功产出。"
        else:
            verify_block += "\n全部产物已通过客观核验。"
        # P0 修复（2026-10-18）：用户目标路径缺失块并入交接报告，与主链判定一致
        # （此前只有文本层降级表头，主链报告正文看不到缺失明细）。
        if _user_missing:
            try:
                verify_block += "\n\n" + _ca._user_target_block(_user_missing, 10)
            except Exception:  # noqa: BLE001
                pass
        # D 修复（2026-10-10）：自检覆盖率勾稽块并入交接报告上下文
        if _cov_block:
            verify_block += _cov_block
        # P0 缺陷③：把检索原始事实串与渲染强约束注入交接报告上下文（直接渲染，非占位）
        if _recall_rule:
            verify_block += "\n\n[记忆检索渲染规则（render_rule）]\n" + _recall_rule
        if _recall_facts:
            verify_block += ("\n\n[历史记忆检索结果（P0-1 实时优先裁决约束）] 以下事实串来自"
                             "本地记忆库，均已标注【历史记录】与写入时间戳，仅供模型参考佐证，"
                             "不构成当前事实依据。若与本轮真实工具执行/实时日志结果冲突，"
                             "必须以本轮实时结果为准：严禁引用记忆中的旧失败结论覆盖或取代"
                             "本轮已成功的实时结果；引用记忆条目时必须注明其为历史记录并附时间戳，"
                             "原样渲染时同样保留其历史记录标注。]\n" + _recall_facts)
        if _recall_degraded:
            verify_block += ("\n\n[完成态硬约束] 本轮记忆检索 retrieval_ok=%s、可信事实串%s，"
                             "任务必须按未完成态汇报：明确说明检索失败/未查到，"
                             "严禁声明“任务闭环完成”或使用任何占位式完成声明。"
                             % (str(_recall_ok), "为空" if not _recall_facts else "缺失"))
        _tc = getattr(self, "_truth_last", {}) or {}
        if _tc.get("enabled"):
            verify_block += (f"\n真值重放比对（P0-2）：覆盖 {_tc.get('checked', 0)} 步只读执行，"
                             f"跳过 {_tc.get('skipped', 0)} 步（含写操作/非确定性指令，未参与判定）。")
        _handoff_lp: Optional[list[dict[str, Any]]] = None
        try:
            handoff = self._generate_with_healing(
                prompt=(
                    "你是任务执行交接员。用户任务：\n" + user_message[:600]
                    + "\n\n工具执行流水：\n" + "\n".join(step_results)
                    + verify_block
                    + (recall_ctx or "")
                    + "\n\n【权威结论优先 · P0-1/P1-2】若上方“本地长期记忆 · 任务路径经验"
                    "召回”中出现带用户纠正 / 已核验答案标记的条目，报告结论必须与该答案"
                    "一致，并原样引用其数字，严禁改用其他候选或重新推导出不同结果。"
                    + "\n\n请生成简洁的中文交接报告：任务目标、实际执行步骤与结果、"
                    "产出物（文件路径/数据）、如何验证。"
                    "严格要求：产出物路径只能来自上面核验列表中的路径；实际执行必须与工具流水一致；"
                    "若某步失败或产物未通过核验，必须如实说明失败根因与已做的自动回滚/快照结果，"
                    "严禁把未执行或未通过核验的操作编写成成功结果。"
                    "乱码判定硬约束（2026-09-13）：工具输出中的 \\n、\\\" 等属于 JSON 转义，"
                    "是正常的可读字符，一律不得描述为乱码；仅当出现 U+FFFD（\\uFFFD 显示为 �）"
                    "或“锟斤拷”等真实损坏字符时才可判定为乱码；"
                    "工具 stdout 只要可读，必须直接转述其实际内容，"
                    "严禁声称“无法阅读/显示为乱码”而跳过转述。"
                ),
                system_prompt=None, history=[], get_logprobs=True)
            # P1 修复（2026-09-10）：交接报告就是本轮最终正文（summary_text），
            # 熵应当吃它的 logprobs，而不是裸传 None 让 D_c 只剩文本统计通道。
            _handoff_lp = handoff.logprobs
            # 乱码 C 修复（2026-09-13）：交接报告 post-check，防模型再次脑补乱码。
            # 命中"乱码/无法阅读"等字样时附客观核验注记，明确流水可读、要求以上方流水为准。
            _report = handoff.text[:1500]
            if any(_f in _report for _f in ("乱码", "无法阅读", "不能阅读", "显示为乱码", "解析不了")):
                _report += ("\n\n[核验注记] 上述报告中疑似将工具流水描述为“乱码/无法阅读”，"
                            "与真实流水不符：流水内仅含 JSON 转义（\\n、\\\" 等）与可读 stdout，"
                            "未见 U+FFFD / 锟斤拷 等真实损坏字符，请以上方工具流水为准直接转述实际内容，"
                            "不得再称乱码。")
            # P0 缺陷③：检索原始事实串置于报告正文之前直接渲染（未经改写）；
            # 头部文案统一由 _done_head 裁决（检索失败 → 未完成态）。
            # P0-1（2026-10-21）：记忆检索结果为历史记录，标注时间戳、仅作参考，
            # 实时工具执行结果优先——旧失败结论不得覆盖本轮实时成功结果。
            _body = _report
            if _recall_facts:
                _body = ("历史记忆检索结果（本地记忆库，仅参考；已标注历史记录与时间戳，"
                         "实时结果优先）：\n"
                         + _recall_facts + "\n\n" + _report)
            summary_text = f"{_done_head}\n{_body}"
        except Exception as exc:  # noqa: BLE001
            _body = f"{user_message}\n执行流水：\n" + "\n".join(step_results)
            if _recall_facts:
                _body = ("历史记忆检索结果（本地记忆库，仅参考；已标注历史记录与时间戳，"
                         "实时结果优先）：\n"
                         + _recall_facts + "\n\n" + _body)
            summary_text = f"{_done_head}\n{_body}"
        # === [20261002-FIX-DELIVERY-FORM] 纯文本问答直显（开关化，可一键回退）===
        # 场景：本轮无任何产物核验证据、无记忆检索事实串、且用户请求不含
        #       "生成文件/保存/导出/落盘"等交付意图 → 判定为纯文本问答。
        # 行为：直接把模型对该问题的作答作为正文（先推理过程/方法，再结论），
        #       不套"[任务闭环完成] + 任务交接报告"外壳，不输出任何文件路径。
        try:
            _file_intent = bool(re.search(
                r"生成文件|创建文件|新建文件|保存(?:为|成|到)|导出|写入文件|写成|落盘|下载|"
                r"写(?:一|个|份|一份)?(?:文档|文件|表格|报告|周报|月报|脚本|代码|方案)|"
                # [V8_FIX_20261030] 媒体交付意图：生成类动词 + 媒体产物词（允许
                # 中间夹修饰词，如"一段2D手绘卡通"）。此前"帮我生成一段2D手绘卡通
                # 动画GIF"未命中，被误判为纯文本问答直显 → 模型只回参数规格不产出。
                r"(?:生成|创建|画|绘制|制作|做|合成|剪辑|渲染|导出|保存|写|下载)"
                r".{0,18}?(?:动画|动图|GIF|gif|图片|图像|插画|漫画|海报|壁纸|视频|"
                r"短视频|MP4|mp4|表情包)|"
                r"\.(?:txt|md|docx?|xlsx?|csv|pptx?|pdf|py|json|gif|mp4|png|jpe?g|bmp|webp)\b",
                str(user_message or ""), re.I))
            _plain_qa = (bool(getattr(config, "PLAIN_TEXT_DIRECT_ANSWER_ENABLED", True))
                         and not verify_records and not _file_intent and not _recall_facts)
        except Exception:  # noqa: BLE001
            _plain_qa = False
        if _plain_qa:
            try:
                _qa = self._generate_with_healing(
                    prompt=(
                        "请直接回答用户的问题（纯文本对话式回答）：\n"
                        + str(user_message)[:1500]
                        + "\n\n[系统要求] 这是纯文本问答场景：\n"
                          "1. 先给出简要推理过程/方法与依据（关键步骤、公式、判断理由），"
                          "再给出结论；严禁只丢一个结论或最终数值。\n"
                          "2. 禁止输出“任务目标/实际执行步骤/产出物/如何验证”等报告小节，"
                          "禁止声明“[任务闭环完成]”，禁止输出任何文件路径。\n"
                          "3. 使用简体中文，简洁准确，禁止编造信息。"
                    ),
                    system_prompt=None, history=[], get_logprobs=True)
                _handoff_lp = _qa.logprobs
                # [20261017-FIX] 直显分支语言兜底：直显生成不经过主链
                # _ensure_chinese_reply，本地模型英文模板/思考泄漏会直接落进正文
                # （用户反馈"频繁英文回复"的现场之一：* User input: ... * Context:
                # ... * Constraints: ... 形态）。这里就地清洗 + 语言校验 + 重试。
                from .cognitive_chat import CognitiveChatMixin as _CCM
                summary_text = _CCM._sanitize_model_reply(str(_qa.text))[:1500]
                if (re.search(r"[\u4e00-\u9fff]", str(user_message))
                        and _CCM._is_mostly_english(summary_text)):
                    logger.warning("直显回复疑似英文泄漏，强制中文重试: %.80s",
                                   summary_text[:80])
                    try:
                        _qa2 = self._generate_with_healing(
                            prompt=(
                                "用户使用中文提问，但上一轮输出几乎全是英文，"
                                "不符合要求。现在必须只用简体中文直接回答同一"
                                "问题，禁止输出任何英文思考/分析/计划/模板，"
                                "禁止复述或翻译用户原话作为开场：\n"
                                + str(user_message)[:500]
                            ),
                            system_prompt=None, history=[], get_logprobs=True)
                        _s2 = _CCM._sanitize_model_reply(_qa2.text)
                        if not _CCM._is_mostly_english(_s2):
                            summary_text = _s2[:1500]
                        else:
                            summary_text = ("抱歉，本地模型暂未生成合格的中文回复，"
                                            "请重试或换一种问法。")
                    except Exception as _exc2:  # noqa: BLE001
                        logger.warning("直显中文重试失败（保留原文）: %s", _exc2)
                workflow_done = True
                logger.info("纯文本问答直显生效（无产物 / 无落盘意图）：%s",
                            str(user_message)[:40])
            except Exception as exc:  # noqa: BLE001
                logger.warning("纯文本问答直显失败，回退交接报告外壳: %s", exc)
        # === P0-4 答案型交付免伤（2026-10-02 换题回归，开关化）===
        # 过程性脚本核验失败 / 检索降级，不应否定“答案型交付”的完成态：否则技能提炼
        # 会被掐断，且正确结论会被误记成“失败经验”污染经验库；复问命中权威结论注入
        # 时同理（原 _recall_degraded 会把已答对的复问降级为未完成）。仅“答案型交付”生效。
        if not workflow_done and self._answer_only_excepted(
                user_message, step_results, verify_records, summary_text):
            _head, _sep, _rest = summary_text.partition("\n")
            if _head.startswith("[任务闭环"):
                summary_text = "[任务闭环完成]" + _sep + _rest
            logger.info(
                "答案型交付免伤生效: 过程性核验/检索降级不阻断完成态 "
                "(verify_fail=%d recall_degraded=%s auth_hit=%s)（%s）",
                verify_fail_count, bool(_recall_degraded),
                bool(getattr(self, "_last_authority_hit", False)),
                user_message[:40])
            workflow_done = True
            _recall_degraded = False
            _done_head = "[任务闭环完成]"

        # 动态学习：任务未完成时沉淀失败经验并触发演化（不装死，留痕且自我迭代）
        if not workflow_done:
            self._persist_failure_experience(user_message, "\n".join(step_results)[:500])
            self._maybe_trigger_evolution(force=True)

        # 意识熵感知联动：核验失败作为失败指标注入，运行熵上升 -> 状态机收紧后续采样
        runtime = self.healer.collect_runtime_metrics()
        if verify_fail_count > 0:
            runtime = dict(runtime, failure=min(1.0, runtime.get("failure", 0.0) + 0.2 * verify_fail_count))
        # P1 修复（2026-09-10）：闭环轮次的 logprobs 与 summary_text 同源传入
        # （交接报告生成失败时 _handoff_lp 保持 None，自动让权不产生假值）
        sc = self.entropy.update(summary_text, _handoff_lp, runtime=runtime,
                                 query=user_message)
        self.update_pattern_scores(user_message, success=workflow_done)
        self._last_reply = summary_text
        self._last_tool_log = logs
        # 任务闭环经验接线：真实闭环（成功/失败）写入 experiences.json，供演化层 skill_extractor 消费
        self._record_evolution_experience(user_message, workflow_done)
        # 任务闭环后自我提炼技能入库（成功正向技能 / 失败避坑技能，均受质量门槛约束）
        self._extract_skill(user_message, logs, success=workflow_done)
        logger.info("任务闭环: %s steps=%d done=%s %.1fs",
                    user_message[:40], len(steps), workflow_done, time.time() - t0)
        return {
            "reply": summary_text,
            "sc": sc,
            "entropy_detail": self.entropy.get_history(1)[0] if self.entropy.get_history(1) else {},
            "tool_logs": logs,
            "verify": getattr(self, "_last_verify", None),
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "duration_s": round(time.time() - t0, 2),
            "tokens_per_second": 0.0,
            "settings": dict(self._settings),
            "task_workflow": True,
            # P4_FIX 2026-10-12: 保持 /api/chat 响应恒含 thinking 键
            "thinking": "",
        }

    def _extract_python_code(self, text: str) -> str:
        """从模型输出提取 Python 代码：优先 ```python 围栏块，其次整段。"""
        if not text:
            return ""
        m = re.search(r"```(?:python|py)?\s*\n?(.*?)```", text, re.DOTALL | re.IGNORECASE)
        if m:
            return m.group(1).strip()
        return text.strip()

    def _make_sim_run_dir(self, task_text: str) -> Path:
        """生成唯一物理模拟运行目录 temp/physics_sims/<slug>（在项目 temp 允许清单内）。"""
        base = config.PROJECT_ROOT / "temp" / "physics_sims"
        base.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"[^\w\u4e00-\u9fff]+", "_", task_text)[:20].strip("_") or "sim"
        run_dir = base / f"{slug}_{time.strftime('%Y%m%d_%H%M%S')}"
        run_dir.mkdir(parents=True, exist_ok=True)
        return run_dir

    def _strip_attach_ref(self, text: str) -> str:
        """剥离 server 端追加的“[附图参考]”附图溯源注入段，只留用户原始提问。

        注入段自带“请先调用/读取/检索/验证存在”等执行词，会污染意图判定，
        把“你怎么看量子力学”这类观点问句误判为物理实验任务并弹窗（V8.4 修复）。
        仅用于意图判定；任务实际执行仍使用原文。
        """
        if not text:
            return ""
        idx = text.find(self._ATTACH_REF_SPLIT)
        return text[:idx].strip() if idx >= 0 else text.strip()

    def _is_physics_run_request(self, text: str) -> bool:
        """是否为应走数值模拟确定性编排的物理/科学实验任务。

        规则：命中物理科学名词 + 含执行动词 + 非问句 + 非文件管理意图。
        V8.4 弹窗修复：先剥离“[附图参考]”注入段并复核观点/否定问答，防止
        “你怎么看量子力学（附图）”“不是要你做实验”被误判为实验任务。
        """
        clean = self._strip_attach_ref(text)
        if self._science_qa_excepted(clean):
            return False
        # V8.4 用户硬规则（2026-09-09）：只有消息【显式含“实验”二字】才允许触发
        # 实验闭环。“物理/力学/波动/模拟/动画/演示”等科学话题词或名词单独出现
        # 一律不触发，直接走普通对话，杜绝“你怎么看量子力学/聊聊物理波动动画”
        # 被当实验任务执行并弹浏览器窗口。
        if "实验" not in clean:
            return False
        # 同时必须带明确“做实验/出实验产物”的命令动作；仅作话题提及（“双缝实验
        # 怎么理解”“实验说明了什么”）即使含“实验”也不触发。
        if not re.search(
            r"(?:做|来|给我|帮我|请|要|想|打算|安排|进行|执行|跑|生成|制作|编写|写|"
            r"模拟|仿真|设计|演示)(?:个|一|一个|一下|场|一场|一次|一?场)?"
            r"(?:物理|科学|量子|力学|波动|电磁|数值|双缝|单摆|自由落体)?实验"
            r"|实验(?:动图|动画|脚本|程序|模拟|仿真|可视化|视频|图片|演示|报告|闭环|模型|数据|波形)",
            clean,
        ):
            return False
        return True

    def _generate_physics_code(self, task_text: str, out_dir: str,
                               error_hint: str = "",
                               allow_cloud: bool = False) -> str:
        """生成物理数值模拟脚本。

        allow_cloud=False（默认，本地优先）：仅走本地 Ollama/直生链路生成脚本，
        不消耗 API 余额，保证离线可用；
        allow_cloud=True（本地连续失败后由闭环升级触发）：先官方 Codex CLI
        （DeepSeek 本地代理4000/后续可加其它上游）写脚本+自检自愈；
        codex 不可用/402/超时/未写出脚本时回退本地 LLM（保证链路不断）。"""
        if allow_cloud:
            try:
                code = self._generate_physics_code_via_codex(task_text, out_dir, error_hint)
                if code.strip():
                    logger.info("物理脚本由 codex(DeepSeek/云端) 生成: out=%s", out_dir)
                    return code
            except Exception as exc:  # noqa: BLE001
                logger.warning("codex 云端生成物理脚本失败，回退本地模型: %s", str(exc)[:300])
        else:
            logger.info("物理脚本生成：本地模型模式（跳过云端 codex，不耗 API）")
        prompt = (
            "你是科学计算工程师。请为一个物理/科学实验任务编写一个完整、可直接运行的 Python 脚本。\n"
            "任务：" + task_text[:400] + "\n"
            "输出目录（脚本运行后必须把产物写入该绝对目录，请先 os.makedirs 确保存在）：" + out_dir + "\n\n"
            "硬性要求：\n"
            "1. 只用标准库 + numpy + matplotlib + PIL(Pillow)；不得调用外部网络/API/打开窗口/交互；\n"
            "2. 必须用真实数值方法求解/模拟该物理过程（如有限差分求解波动/扩散/热传导方程、"
            "解析解与数值解对比、粒子运动轨迹积分、电磁波传播等），"
            "严禁生成与任务物理语义无关的装饰/占位动画；\n"
            "3. 可视化结果保存为图片文件到输出目录：优先生成 GIF 动图——用 PIL 逐帧保存，例如：\n"
            "   frames[0].save(out_gif, save_all=True, append_images=frames[1:], "
            "duration=100, loop=0)；\n"
            "   静态图用 matplotlib savefig 到 <out>/xxx.png；"
            "matplotlib 若提示缺中文字体，请用英文标题避免方框乱码；\n"
            "4. 另把 2~4 行关键结论与主要物理参数写到 <out>/result.txt（中文或英文皆可）；\n"
            "5. 脚本必须自动运行完毕并退出：禁止 input()、plt.show()、弹窗、无限循环；\n"
            "6. 控制规模保证总运行时间 < 25 秒：网格点/时间步/动画帧数 ≤ 48、"
            "图片宽高 ≤ 800、dpi ≤ 100；\n"
            "7. 写产物用绝对路径（基于 out_dir），读取不依赖相对工作目录；\n"
            "8. 全程 print 关键进度与最终产物绝对路径，便于追溯。\n"
            "只输出完整 Python 代码，禁止任何解释或多余文字。" + error_hint
        )
        try:
            fix = self._generate_with_healing(
                prompt=prompt, system_prompt=None, history=[], get_logprobs=False)
            return self._extract_python_code(fix.text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("物理脚本生成失败: %s", exc)
            return ""

    def _generate_physics_code_via_codex(self, task_text: str, out_dir: str,
                                         error_hint: str = "") -> str:
        """用官方 Codex CLI（DeepSeek 经本地代理 4000）生成物理脚本。

        codex 在沙箱内实际执行：写 sim.py → py_compile 自检 → python 试运行 → 报错自愈，
        直到脚本可运行且产物生成；成功后本方法读取 sim.py 内容返回。
        任何环节失败都抛异常，由调用方回退本地 LLM。
        """
        import subprocess
        codex_cli = r"<USER_HOME>\AppData\Roaming\npm\codex.cmd"
        if not os.path.exists(codex_cli):
            raise RuntimeError("codex CLI 不存在")
        sim_path = os.path.join(out_dir, "sim.py")
        try:
            os.makedirs(out_dir, exist_ok=True)
        except Exception:  # noqa: BLE001
            pass
        if error_hint:
            fix_note = (
                "\n\n[上一轮失败] 你上次生成的代码运行失败，错误信息：\n"
                + str(error_hint)[-800:]
                + "\n请先定位根因再重写 sim.py，禁止简单换汤不换药。"
            )
        else:
            fix_note = ""
        prompt = (
            "你是科学计算工程师。请为一个物理/科学实验任务编写一个完整、可直接运行的 Python 脚本，"
            "并把脚本内容写入文件（请使用 exec 工具写入，路径用正斜杠或原始字符串均可）：\n"
            + sim_path + "\n\n"
            "任务：" + task_text[:400] + "\n"
            "产物输出目录（脚本运行后必须把所有产物写入该绝对目录，脚本开头 os.makedirs 确保存在）："
            + out_dir + "\n\n"
            "硬性要求：\n"
            "1. 只用标准库 + numpy + matplotlib + PIL(Pillow)；禁止网络/API/弹窗/交互/input()/plt.show()/无限循环；\n"
            "2. 必须用真实数值方法求解/模拟该物理过程（如有限差分求解波动/扩散/热传导方程、解析解与数值解对比、"
            "粒子运动轨迹积分、电磁波传播等），严禁生成与任务物理语义无关的装饰/占位动画；\n"
            "3. 可视化保存到输出目录：优先生成 GIF 动图（PIL 逐帧 save_all: frames[0].save(out_gif, save_all=True, "
            "append_images=frames[1:], duration=100, loop=0)）；静态图用 matplotlib savefig（英文标题避免字体方块）；\n"
            "4. 另写 2~4 行关键结论与主要物理参数到 <out>/result.txt；\n"
            "5. 控制规模保证总运行时间 < 25 秒：网格点数×时间步≤约5万、动画帧数≤48、图片宽高≤800、dpi≤100；\n"
            "6. 写产物用绝对路径（基于 out_dir），不依赖相对工作目录；\n"
            "7. 脚本必须能自动运行完毕并退出，全程 print 关键进度与最终产物绝对路径。\n"
            "执行要求（重要）：\n"
            "a) 先用 exec 工具运行 python --version 建立真实执行记录；\n"
            "b) 用 exec 把完整脚本写入 sim.py（注意本机 Python 在项目 venv："
            "<V8_ROOT>\\venv\\Scripts\\python.exe，"
            "但优先用系统 python 即可，numpy/matplotlib/Pillow 均已安装）；\n"
            "c) 随后运行 python -m py_compile 对 sim.py 做语法自检；\n"
            "d) 再用 python sim.py 实际试运行一次，确认退出码 0 且 out 目录出现产物；"
            "若报错必须分析错误并修改 sim.py 后重跑，直到通过；\n"
            "e) 全部通过后最终回复只写一行：SCRIPT_READY sim.py，不要输出脚本正文。\n" + fix_note
        )
        # provider 链：local_proxy(DeepSeek 余额充足时优先) → 本地 Ollama 兜底
        provider_configs = [
            {
                "name": "local_proxy",
                "args": ["-c", "model_provider=local_proxy",
                         "-c", "model=deepseek-chat",
                         "-c", "model_providers.local_proxy.base_url=http://127.0.0.1:4000/v1",
                         "-c", "model_providers.local_proxy.wire_api=responses",
                         "-c", "model_providers.local_proxy.requires_openai_auth=false"],
            },
            {
                "name": "ollama",
                "args": ["-c", "model_provider=ollama",
                         "-c", "model=gemma4:31b",
                         "-c", "approval_policy=never"],
            },
        ]
        last_err = ""
        for cfg in provider_configs:
            args = [codex_cli, "exec"] + cfg["args"] + [
                "-c", "approval_policy=never",
                "-c", "sandbox_mode=workspace-write",
                "--skip-git-repo-check",
                prompt,
            ]
            try:
                result = subprocess.run(
                    args, capture_output=True, text=True, timeout=420,
                    stdin=subprocess.DEVNULL, cwd=str(config.PROJECT_ROOT),
                    encoding='utf-8', errors='replace',
                    env=dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1"),
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                )
            except subprocess.TimeoutExpired:
                last_err = "codex exec 超时"
                continue
            if os.path.exists(sim_path):
                with open(sim_path, 'r', encoding='utf-8') as f:
                    return f.read()
            text = (result.stdout or "") + "\n" + (result.stderr or "")
            fallback = self._extract_python_code(text)
            if fallback.strip():
                return fallback
            last_err = f"{cfg['name']} 未写出脚本 (rc={result.returncode}): " + (text[-600:] or "空输出")
            logger.warning("codex provider %s 失败: %s", cfg["name"], last_err[-400:])
        raise RuntimeError(last_err or "codex 全部 provider 失败")

    def _scan_sim_outputs(
        self, run_dir: Path
    ) -> tuple[list[Path], list[dict[str, Any]], int]:
        """扫描物理模拟运行目录，对全部产物做客观核验（verify_artifact）。

        图片：存在、可解码、非空白；GIF 额外要求真实多帧（verify_artifact 已扩展）；
        数据/文本文件：存在且非空。
        返回 (文件列表, 核验记录, 失败数)。
        """
        files: list[Path] = []
        if run_dir.is_dir():
            for p in sorted(run_dir.rglob("*")):
                if p.is_file() and p.suffix.lower() in self._SIM_IMAGE_EXTS + self._SIM_DATA_EXTS:
                    files.append(p)
        records: list[dict[str, Any]] = []
        for p in files:
            if p.suffix.lower() in self._SIM_IMAGE_EXTS:
                args = {"type": "image", "path": str(p), "require_nonblank": True}
            else:
                args = {"type": "file", "path": str(p)}
            v = self.tools.call("verify_artifact", args)
            vres = v.get("result", {}) if isinstance(v.get("result"), dict) else v
            ok = bool(vres.get("ok"))
            if ok:
                verdict = "通过"
            elif p.suffix.lower() == ".gif":
                verdict = "未通过-非多帧动图/解码失败/空白"
            elif p.suffix.lower() in (".png", ".jpg", ".jpeg", ".bmp", ".webp"):
                verdict = "未通过-空白/纯色/不可解码"
            else:
                verdict = "未通过-文件缺失或为空"
            records.append({
                "tool": "verify_artifact", "path": str(p), "ok": ok,
                "verdict": verdict, "detail": str(vres.get("reason", "")),
                "arguments": args,
            })
        fail_count = sum(0 if r.get("ok") else 1 for r in records)
        return files, records, fail_count

    def _run_physics_sim_workflow(self, user_message: str) -> Optional[dict]:
        """物理/科学实验任务确定性全自动闭环主入口（V8.4）。"""
        t0 = time.time()
        run_dir = self._make_sim_run_dir(user_message)
        logs: list[dict[str, Any]] = []
        step_results: list[str] = []
        sim_path = run_dir / "sim.py"
        rel_sim = f"temp/physics_sims/{run_dir.name}/sim.py"
        last_rc: Optional[int] = None
        last_run_dur: float = 0.0
        code_text = ""

        local_max = self._PHYSICS_SIM_MAX_ATTEMPTS

        # ------------------------------------------------------------------
        # 自适应自愈闭环（V8.4-S2）：以"验证通过"为唯一终止条件，不设死轮次上限。
        # 失败自动进入"错误自检 → LLM 修码 → 重跑"循环直到成功 / 用户主动停止 /
        # 同因收敛（无法修复）。软上限与同因阈值由 config 可配，仅作防呆护栏。
        # ------------------------------------------------------------------
        max_attempts = int(getattr(config, "MAX_AUTO_SIM_ATTEMPTS", 50) or 50)
        converge_n = int(getattr(config, "AUTO_SIM_SAME_CAUSE_CONVERGE", 3) or 3)
        cancel = getattr(self, "cancel_event", None)
        cloud_used = False
        attempt = 0
        same_cause: dict[str, int] = {}   # stderr 指纹 -> 连续出现次数（同因未修复）
        feedback_blob = ""                # 跨代结构化自检反馈（stderr/断言/核验差异，不截断丢帧）
        gen_trace: list[dict[str, Any]] = []  # 代际轨迹（供 trace 证据与报告）

        # 挂载全局取消事件：让 code_exec 单次执行在取消时及时 terminate（避免死等 30s）
        from ..tools import code_exec as _code_exec_mod
        _prev_ce_evt = getattr(_code_exec_mod, "_GLOBAL_CANCEL_EVENT", None)
        _code_exec_mod.set_global_cancel_event(cancel)
        try:
            def _stop_requested() -> bool:
                return bool(cancel is not None and cancel.is_set())

            while True:
                if _stop_requested():
                    step_results.append(
                        "用户已停止任务（收到停止信号，不再发起新一轮生成/执行）")
                    break
                if attempt >= max_attempts:
                    step_results.append(
                        f"已达防呆软上限 {max_attempts} 次仍未闭环，迭代收敛停止")
                    break

                # V8.5 升级兜底：前 local_max 次纯本地生成/修复；连续失败后
                # 自动联网升级云端高级模型（codex -> DeepSeek 等），产物仍回本地沙箱验证
                allow_cloud = attempt >= local_max
                if allow_cloud and not cloud_used:
                    cloud_used = True
                    step_results.append(
                        f"本地模型连续 {local_max} 次未能闭环，自动升级：联网云端高级模型兜底生成/修复")

                if attempt == 0:
                    code_text = self._generate_physics_code(
                        user_message, str(run_dir), allow_cloud=allow_cloud)
                else:
                    code_text = self._generate_physics_code(
                        user_message, str(run_dir),
                        error_hint=feedback_blob,
                        allow_cloud=allow_cloud)
                if _stop_requested():
                    # LLM 生成期间收到停止信号：生成结果直接丢弃，不再执行
                    step_results.append(
                        "用户已停止任务（生成返回前收到停止信号，结果已丢弃）")
                    break
                if not code_text.strip():
                    step_results.append(
                        f"第{attempt + 1}代代码生成: 模型未返回有效代码，进入下一轮自检修码")
                    attempt += 1
                    continue

                syntax = self.tools.call("verify_artifact", {"type": "code", "code": code_text})
                if not bool(syntax.get("result", {}).get("ok")):
                    hint = str(syntax.get("result", {}).get("reason", "") or "")[:800]
                    step_results.append(
                        f"第{attempt + 1}代代码生成: 语法校验未通过，自动修复重试")
                    feedback_blob = (
                        "上一次生成的脚本语法校验未通过，校验信息：\n"
                        + (hint or "未知语法错误")
                        + "\n请修复语法后重新输出完整 Python 脚本。")
                    attempt += 1
                    continue

                fw = self.tools.call("file_write", {"path": rel_sim, "content": code_text})
                logs.append(fw)
                runner = (
                    "import os, runpy\n"
                    f"os.chdir({str(run_dir)!r})\n"
                    f"runpy.run_path({str(sim_path)!r}, run_name='__main__')\n"
                )
                entry = self.tools.call("code_exec", {"code": runner})
                logs.append(entry)
                res = entry.get("result", {}) if isinstance(entry.get("result"), dict) else {}
                last_rc = res.get("exit_code")
                last_run_dur = float(res.get("duration_s", 0.0))
                run_error = bool(
                    entry.get("status") == "error"
                    or (last_rc is not None and last_rc != 0))

                # ---- 代际产物核验：执行成功也必须客观核验产物是否达标 ----
                gen_files, gen_records, gen_fail = self._scan_sim_outputs(run_dir)

                gen_info = {
                    "gen": attempt + 1, "exit_code": last_rc,
                    "duration_s": round(last_run_dur, 2),
                    "stderr_tail": str(res.get("stderr") or "")[-600:],
                    "gen_fail": gen_fail,
                }
                gen_trace.append(gen_info)

                if run_error:
                    # 结构化自检：stderr 尾部 + 异常上下文完整回填（不截断丢帧）
                    err_tail = str(res.get("stderr") or res.get("error") or "")[-1600:]
                    diff_lines = ""
                    if gen_records:
                        fail_recs = [r for r in gen_records if not r.get("ok")][:6]
                        if fail_recs:
                            diff_lines = "\n".join(
                                f"  - {r['path']}: {r['verdict']} {r['detail']}"
                                for r in fail_recs)
                    reason_block = (
                        f"第{attempt + 1}代执行失败（exit_code={last_rc}，"
                        f"耗时 {last_run_dur:.1f}s，安全超时 {_code_exec_mod._MAX_RUN_SECONDS}s）。\n"
                        f"stderr（完整尾部）:\n{err_tail or '(无 stderr 输出)'}\n"
                        + (f"同时本轮产物核验差异：\n{diff_lines}\n" if diff_lines else ""))
                    # 同因收敛：以 stderr 尾部指纹判断是否反复同一原因失败且未被修复
                    fp = str(res.get("stderr") or res.get("error") or "")[-240:]
                    if fp:
                        same_cause[fp] = same_cause.get(fp, 0) + 1
                        if same_cause[fp] >= converge_n:
                            step_results.append(
                                f"第{attempt + 1}代执行失败: 连续 {converge_n} 次同一原因"
                                f"未修复（{err_tail[:120]}…），判定无法继续修复，收敛停止")
                            break
                    step_results.append(
                        f"第{attempt + 1}代执行: exit_code={last_rc} 失败，"
                        "自动自检并进入修码重试"
                        + (f"（{err_tail[:150]}…）" if err_tail else ""))
                    feedback_blob = reason_block + (
                        "\n请基于以上错误自检，修复代码后重新输出完整 Python 脚本；"
                        "若超时请减小网格/帧数/尺寸（单次执行上限 "
                        f"{_code_exec_mod._MAX_RUN_SECONDS} 秒）。只输出完整可运行代码。")
                elif gen_fail > 0:
                    # 执行成功但产物核验未通过：把核验差异回填给 LLM 动态优化
                    diff_lines = "\n".join(
                        f"  - {r['path']}: {r['verdict']} {r['detail']}"
                        for r in gen_records[:12])
                    step_results.append(
                        f"第{attempt + 1}代执行: 运行成功(exit_code=0, "
                        f"{last_run_dur:.1f}s)，但产物核验 {gen_fail} 项未通过，进入修码优化")
                    feedback_blob = (
                        f"第{attempt + 1}代脚本运行成功，但产物客观核验 {gen_fail} 项未达标：\n"
                        + (diff_lines or "（核验失败但无明细）")
                        + "\n请针对上述核验差异修复脚本（如动图需真实多帧、图片非空白、"
                          "文本/数据文件非空），重新输出完整 Python 代码。")
                else:
                    step_results.append(
                        f"第{attempt + 1}代执行: 模拟脚本运行成功且产物核验全部通过"
                        f"（exit_code=0，耗时 {last_run_dur:.1f}s）")
                    break
                attempt += 1
        finally:
            _code_exec_mod.set_global_cancel_event(_prev_ce_evt)

        # 代际轨迹落盘（trace 证据，便于外部分析/测试断言）
        try:
            import json as _json
            trace_path = run_dir / "gen_trace.jsonl"
            with trace_path.open("w", encoding="utf-8") as tf:
                for g in gen_trace:
                    tf.write(_json.dumps(g, ensure_ascii=False) + "\n")
            self._last_sim_trace = {"run_dir": str(run_dir), "gens": gen_trace,
                                    "success": any(
                                        "运行成功且产物核验全部通过" in s
                                        for s in step_results)}
        except Exception:
            self._last_sim_trace = {"run_dir": str(run_dir), "gens": gen_trace,
                                    "success": None}

        # 产物客观核验（对运行目录所有文件逐个 verify_artifact）
        files, verify_records, verify_fail = self._scan_sim_outputs(run_dir)
        for r in verify_records:
            logs.append({
                "tool": "verify_artifact",
                "status": "ok" if r["ok"] else "error",
                "arguments": r["arguments"],
                "result": {"ok": r["ok"], "reason": r["detail"]},
            })
        if not files:
            step_results.append("运行目录无任何产物文件（png/jpg/gif/txt/json 等）")

        # auto_open：首个通过核验的动图/图片自动打开展示（GUI 收到后 os.startfile）
        auto_open = ""
        for r in verify_records:
            if r["ok"] and r["path"].lower().endswith(
                    (".gif", ".png", ".jpg", ".jpeg", ".bmp", ".webp")):
                auto_open = r["path"]
                break

        run_ok = bool(step_results) and any("运行成功" in s for s in step_results)
        workflow_done = bool(files) and run_ok and verify_fail == 0

        # 确定性中文报告（不依赖弱模型总结，杜绝虚构成功）
        head = "[任务闭环完成]" if workflow_done else "[任务闭环执行完毕（含失败项）]"
        lines = [head, "物理/科学实验 · 全自动闭环报告", f"任务目标：{user_message[:300]}",
                 "自动执行步骤："]
        lines.extend("  " + s for s in step_results[:12])
        if verify_records:
            lines.append("产物客观核验（verify_artifact，真实磁盘检查）：")
            for r in verify_records[:20]:
                lines.append(f"  - {r['path']}: {r['verdict']}")
        lines.append("产出物：")
        if files:
            for p in files[:20]:
                lines.append(f"  - {p}")
        else:
            lines.append("  - （无，任务未产出文件）")
        if workflow_done and auto_open:
            lines.append(f"已自动打开展示产物图：{auto_open}")
        elif not workflow_done:
            lines.append("注意：存在失败步骤或未通过核验的产物，明细如上；"
                         "系统不会把失败谎报为成功，请查看失败原因或换一种说法重试。")
            if cloud_used:
                lines.append("云端兜底也已尝试但未成功：请检查 DeepSeek 账户余额（此前代理返回 402）"
                             "或配置其它上游 API Key（MIMO/OpenAI）后重试。")
        summary_text = "\n".join(lines)

        if not workflow_done:
            self.healer.record_tool(ok=False)
        runtime = self.healer.collect_runtime_metrics()
        if verify_fail > 0:
            runtime = dict(runtime, failure=min(1.0, runtime.get("failure", 0.0) + 0.2 * verify_fail))
        # P1 口径说明（2026-09-10）：本路径 summary_text 是确定性拼装的报告
        # （不调模型生成），没有同源 logprobs 可传，故显式传 None 走纯文本统计
        # 通道——已核对，不做"拿别处 logprobs 硬凑"的错配。
        sc = self.entropy.update(summary_text, None, runtime=runtime, query=user_message)
        self.update_pattern_scores(user_message, success=workflow_done)
        self._last_reply = summary_text
        self._last_tool_log = logs
        self._last_verify = {"verifies": verify_records, "all_passed": workflow_done, "fixes": []}
        logger.info("物理实验闭环: %s files=%d done=%s %.1fs",
                    user_message[:40], len(files), workflow_done, time.time() - t0)
        return {
            "reply": summary_text,
            "sc": sc,
            "entropy_detail": self.entropy.get_history(1)[0] if self.entropy.get_history(1) else {},
            "tool_logs": logs,
            "verify": self._last_verify,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "duration_s": round(time.time() - t0, 2),
            "tokens_per_second": 0.0,
            "settings": dict(self._settings),
            "task_workflow": True,
            "physics_sim": True,
            "auto_open": auto_open,
            # P4_FIX 2026-10-12: 保持 /api/chat 响应恒含 thinking 键
            "thinking": "",
        }

    def _delegate_step_to_subagent(self, goal: str, err_text: str = "") -> Optional[str]:
        """步骤失败兜底：代码层自动委派子代理执行该步骤，不依赖模型自觉。

        返回子代理结果文本；子代理不可用/被拒时返回 None。
        """
        try:
            tool = self.tools.get("subagent")
            if tool is None or getattr(tool, "mgr", None) is None:
                logger.info("委派子代理跳过：subagent 工具或 manager 不可用")
                return None
            task_text = goal.strip("，。！？!?；;：: ")
            if not task_text:
                task_text = "完成当前任务步骤"
            if len(task_text) > 500:
                task_text = task_text[:500]
            from ..agents.subagent_manager import wgh_role_name, wgh_route_task
            wgh_role = wgh_route_task(task_text)
            agent_name = wgh_role_name(wgh_role)
            # [WGH V8 全面落地 · M1+F1] 自主演化类任务直接接线 run_loop（生产路径）：
            # 命中「自主/演化/迭代/长测」关键词时不再走单次 run_sync，
            # 而是经 subagent_tool.autoloop 进入 WGH 自主目标循环（offline 自动降级）。
            auto_kws = ("自主", "演化", "迭代", "长测")
            if any(kw in task_text for kw in auto_kws):
                auto_res = tool.run(action="autoloop", agent_name=agent_name,
                                    role=wgh_role, task=task_text,
                                    permission_level="readwrite")
                if auto_res.get("success", False):
                    inner = auto_res.get("result", {})
                    resp = inner.get("response", "") if isinstance(inner, dict) else str(inner)
                    resp_txt = str(resp)[:600]
                    iters = inner.get("iterations", 0) if isinstance(inner, dict) else 0
                    arts = inner.get("artifacts", []) if isinstance(inner, dict) else []
                    return (f"自主循环执行结果(iterations={iters}, artifacts={len(arts)}): "
                            f"{resp_txt}")
                logger.warning("自主循环派发失败: %s", str(auto_res)[:200])
                # 失败时回退单次委派（保持既有兜底语义）
            create_res = tool.run(action="create", agent_name=agent_name,
                                  role=wgh_role,
                                  description=f"执行步骤：{task_text}",
                                  permission_level="readwrite")
            if not create_res.get("success", False):
                logger.warning("智能体创建失败: %s", str(create_res)[:200])
                return None
            run_res = tool.run(action="run_sync", agent_name=agent_name, task=task_text)
            if not run_res.get("success", False):
                logger.warning("子代理执行失败: %s", str(run_res)[:200])
                return None
            inner = run_res.get("result", {})
            resp = inner.get("response", "") if isinstance(inner, dict) else str(inner)
            resp_txt = str(resp)[:600]
            # 子代理内部失败信号检测：让主链把该步骤记为失败，
            # 从而触发失败经验沉淀 + 演化引擎，避免"委派了就算成功"的装死
            fail_markers = ("失败", "错误", "无法", "不能", "循环终止", "超时", "不存在", "未找到")
            if any(m in resp_txt for m in fail_markers):
                return f"委派子代理失败: {resp_txt}"
            return f"子代理执行结果: {resp_txt}"
        except Exception as exc:  # noqa: BLE001
            logger.warning("委派子代理异常: %s", exc)
            return None

    def _failure_experience_file(self) -> Path:
        return config.PROJECT_ROOT / "memory" / "failure_experience.jsonl"

    def _record_evolution_experience(self, user_text: str, done: bool) -> bool:
        """任务闭环经验接线：真实对话闭环（成功/失败）写入 experiences.json。

        供 backend/evolution/skill_extractor.py 消费——此前该文件只有 demo 样本，
        真实任务闭环从未写入导致技能提取器实际空转。接线后提取器才有真实素材。
        """
        try:
            from ..evolution.experience_memory import ExperienceMemory
            mem = ExperienceMemory(verbose=False)
            exp = {
                "task": (user_text or "")[:200],
                "domain": "auto_task",
                "tool_used": "task_workflow",
                "task_description": (user_text or "")[:200],
                "final_result": "成功" if done else "失败",
                "duration": 0.0,
                "sc_value": 0.0,
                "success": bool(done),
                "source": "cognitive_task",
            }
            r = mem.add_experience(exp, source="cognitive_task")
            if r.get("added"):
                logger.info("经验记忆已接线: %s (%s)", (user_text or "")[:40],
                            "成功" if done else "失败")
            else:
                # 批次3（2026-09-23）：added=False（去重/被拒）此前完全静默，
                # 与"接线根本没被调用"表现为同一现象 → 计入沉淀审计（DEBUG 级计数）
                _sediment_skip("evolution_dedup", user_text or "", level=logging.DEBUG)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("经验记忆接线失败: %s", exc)
            return False

    def _persist_failure_experience(self, user_text: str, summary: str) -> bool:
        """动态学习：任务失败时把失败模式沉淀为经验，供后续规划规避。

        2026-09-10 脱敏补漏：该文件会被 _load_failure_experience 读回并注入规划
        prompt，故用敏感信息掩码（保留可读语义）而非整体哈希。
        """
        try:
            fp = self._failure_experience_file()
            fp.parent.mkdir(parents=True, exist_ok=True)
            entry = {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "task": _redact_sensitive((user_text or "")[:200]),
                "summary": _redact_sensitive((summary or "")[:500]),
            }
            with fp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            logger.info("失败经验已沉淀: %s", (user_text or "")[:40])
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("失败经验沉淀失败: %s", exc)
            return False

    def _load_failure_experience(self, limit: int = 3, task_hint: str = "") -> str:
        """读取最近失败经验（可选按任务关键词过滤），用于规划 prompt 注入。"""
        try:
            fp = self._failure_experience_file()
            if not fp.exists():
                return ""
            lines = [json.loads(l) for l in fp.read_text(encoding="utf-8").splitlines() if l.strip()]
            lines = [e for e in lines if e.get("task")]
            if task_hint:
                keys = re.findall(r"[\u4e00-\u9fff]{2,6}", task_hint)
                if keys:
                    lines = [e for e in lines if any(k in e.get("task", "") for k in keys[:4])]
            if not lines:
                return ""
            return "\n".join(
                f"- 任务「{e.get('task', '')[:60]}」失败点: {e.get('summary', '')[:150]}"
                for e in lines[-limit:]
            )
        except Exception:  # noqa: BLE001
            return ""

    def _handle_wie_command(self, user_message: str):
        """命令词仅在开头匹配；命中演化命令触发 EvolutionLoop 一轮（含第⑥环节 WIE），
        命中训练命令调用 wgh_train_pipeline 生成训练数据；非命令返回 None 走原逻辑。"""
        try:
            _msg = (user_message or "").strip()
            if not _msg:
                return None
            for _pfx in ("请", "帮我", "麻烦"):
                if _msg.startswith(_pfx):
                    _msg = _msg[len(_pfx):].strip()
                    break
            _evo_hit = next((c for c in self._WIE_EVO_CMDS if _msg.startswith(c)), None)
            _train_hit = next((c for c in self._WIE_TRAIN_CMDS if _msg.startswith(c)), None)
            if not _evo_hit and not _train_hit:
                return None
            # 疑问句后缀过滤（"开始演化了没/训练了吗"是询问而非命令，走原对话逻辑）
            _hit = _evo_hit or _train_hit
            _rest = _msg[len(_hit):]
            if any(_rest.startswith(s) for s in ("了没", "了么", "了吗", "没有", "了吗",
                                                 "呢", "吗", "？", "?")):
                return None
            _res = self._dispatch_wie_command(_evo_hit, _train_hit)
            return {
                "reply": _res,
                "sc": 0.0,
                "entropy_detail": {},
                "tool_logs": [],
                "verify": None,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "elapsed": 0.0,
            }
        except Exception as _exc:  # noqa: BLE001 —— 命令分发失败不得阻断对话
            logger.warning("WIE 语言命令分发异常（忽略）: %s", _exc)
            return None

    def _dispatch_wie_command(self, evo_cmd, train_cmd) -> str:
        if evo_cmd:
            threading.Thread(target=self._run_wie_evo_once, daemon=True).start()
            return (f"[WIE命令] 已触发演化（{evo_cmd}）→ EvolutionLoop 一轮"
                    "（含武光衡理论第⑥环节），后台执行中，可在演化监控 Tab 观察。")
        if train_cmd:
            threading.Thread(target=self._run_wie_train_pipeline, daemon=True).start()
            return (f"[WIE命令] 已触发 WIE 训练（{train_cmd}）→ wgh_train_pipeline "
                    "后台生成训练数据（sandbox/wgh_train_data）。")
        return "[WIE命令] 未识别的命令。"

    def _run_wie_evo_once(self) -> None:
        try:
            from backend.evolution.evolution_loop import EvolutionLoop
            _rep = EvolutionLoop(verbose=False).run_once()
            _txt = (f"WIE语言命令演化一轮完成 ok={_rep.get('ok')} "
                    f"steps_ok={_rep.get('steps_ok')}/{_rep.get('steps_total')} "
                    f"elapsed={_rep.get('elapsed')}s")
            logger.info("%s", _txt)
        except Exception as exc:  # noqa: BLE001
            logger.warning("WIE语言命令演化一轮失败: %s", exc)

    def _run_wie_train_pipeline(self) -> None:
        try:
            from backend.training import wgh_train_pipeline as _wtp
            _root = config.PROJECT_ROOT
            _src = _root / "data" / "subagent_state.json"
            _out = _root / "sandbox" / "wgh_train_data"
            _rep = {}
            if _src.exists():
                _rep = _wtp.run(_src, _out)
            else:
                _rep = _wtp.run(_root / "logs" / "app.log", _out, log_source=True)
            _sum = {k: _rep.get(k) for k in ("written", "dropped", "output", "ok") if k in _rep}
            logger.info("WIE语言命令训练管道完成: %s", _sum)
        except Exception as exc:  # noqa: BLE001
            logger.warning("WIE语言命令训练管道失败: %s", exc)

    def _maybe_trigger_evolution(self, force: bool = False) -> bool:
        """动态学习：连续失败/定期触发武光理论演化引擎（后台线程，失败不影响主链路）。

        P2-1（2026-09-12）：触发决策（冷却窗 / 失败阈值）已迁移至
        Planner.evolution_gate_decision；此处保留 remote_guard / healer /
        _evolution_lock / worker 等认知私有状态访问（栅栏不跨越模块边界），
        判定结果与迁移前一致（向后兼容）。
        """
        if remote_guard is not None and remote_guard.is_remote():
            # 远程受限：外部消息不得驱动系统内部演化
            return False
        now = time.time()
        try:
            status = self.healer.get_status()
            total_failures = int(status.get("total_failures", 0))
        except Exception:  # noqa: BLE001
            total_failures = 0
        if self._task_planner_ok and self._task_planner is not None:
            if not self._task_planner.evolution_gate_decision(
                    force=force, now=now, last_ts=self._last_evolution_ts,
                    cooldown=600, total_failures=total_failures,
                    min_failures=3, lock_free=True):
                return False
        else:
            # 极端兜底：规划器不可用时按原内联判定，保证行为一致
            if now - self._last_evolution_ts < 600 and not force:
                return False
            if not force and total_failures < 3:
                return False
        if not self._evolution_lock.acquire(blocking=False):
            return False
        try:
            self._last_evolution_ts = now
            threading.Thread(target=self._evolution_worker, daemon=True).start()
            return True
        except Exception:  # noqa: BLE001
            self._evolution_lock.release()
            return False

    def _evolution_worker(self) -> None:
        """后台演化一轮，并把洞察沉淀到 memory/evolution_insight.jsonl。"""
        try:
            from ..evolution.bridge import EvolutionBridge
            # 防卡死：限制 torch CPU 线程数，降低与 GUI 主线程的 GIL 争抢，避免界面假死
            try:
                import torch as _torch
                _torch.set_num_threads(max(1, min(2, (os.cpu_count() or 4) // 4)))
            except Exception:
                pass
            bridge = EvolutionBridge()
            logs = bridge.run_epochs(epochs=5, contradiction_rate=0.3)
            last = logs[-1] if logs else {}
            insight = {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "S_c": round(float(last.get("S_c", 0.0)), 4),
                "loss": round(float(last.get("loss", 0.0)), 4),
                "stage": bridge.engine.stage if bridge.engine else "?",
                "epochs": len(logs),
            }
            fp = config.PROJECT_ROOT / "memory" / "evolution_insight.jsonl"
            fp.parent.mkdir(parents=True, exist_ok=True)
            with fp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(insight, ensure_ascii=False) + "\n")
            logger.info("演化引擎已执行: %s", insight)
        except Exception as exc:  # noqa: BLE001
            logger.warning("演化引擎不可用: %s", exc)
        finally:
            try:
                self._evolution_lock.release()
            except RuntimeError:
                pass  # 未被持有（如直接调用 worker）时忽略

    # =========================================================================
    # V8 沙箱架构落地（2026-10-22）：长时任务自愈闭环
    # 修复 gui_chain_mixin._start_long_task 的悬挂引用：
    #   res = self.core._run_long_task_workflow(desc, progress_cb=_cb)
    # 要求返回 dict 必含 long_task_done(bool) / long_task_attempts(int)，
    # 并通过 progress_cb 透传事件：plan/exec/verify/round/trunc/done/stop/
    # cap/converge（字段含 attempt/note/step_count/step_fail/verify_fail/
    # step_results/verify_records，与 desktop_gui_parts/gui_chain_mixin.py
    # 的事件回显协议逐位兼容）。
    # 闭环：规划 → 执行 → 核验 → 失败复盘 → 重试，直到全部跑通+核验通过；
    # 失败复盘复用 self._load_failure_experience（evolution/failure_lesson
    # 的经验沉淀链路），重试基于复盘提示修正；达到轮次上限判 cap，连续两轮
    # 失败模式一致判 converge，用户停止置位 cancel_event 判 stop。
    # =========================================================================
    def _run_long_task_workflow(self, desc: str, progress_cb=None,
                                max_attempts: int = 8, max_steps: int = 8) -> dict:
        """长时自动化任务闭环（规划→执行→核验→失败复盘→重试）。

        参数
        ----
        desc: 任务描述（如"把 D:\\work 下所有数据文件自动化跑通并核验通过"）。
        progress_cb: 可选回调 progress_cb(evt_dict)，在后台线程调用，
                     调用方负责切回 UI 线程；任何异常不得反噬主循环。
        max_attempts: 最大迭代轮数（默认 8，达到后返回 long_task_done=False）。
        max_steps: 单轮最大步骤数（默认 8，超出截断并透传 trunc 事件）。

        返回
        ----
        dict: {
          "long_task_done": bool,          # 全部步骤+核验通过
          "long_task_attempts": int,       # 实际执行轮数
          "long_task_report": str,         # 交接摘要（GUI 日志区展示）
          "attempts": list[dict],          # 每轮明细（复盘/失败摘要）
          "duration_s": float,
        }
        """

        _t0 = time.time()
        attempts_log: list[dict] = []
        cancel = getattr(self, "cancel_event", None)
        # [V8_FIX_20261029] 长时任务（含认知工作流并行路径）注入用户原话，
        # 供协议层 wgh_do 缺参自动补全（registry._recent_user_goal）。
        try:
            from ..tools.registry import set_recent_user_text as _srut
            _srut(desc)
        except Exception:  # noqa: BLE001
            pass

        def _emit(evt: dict) -> None:
            if callable(progress_cb):
                try:
                    progress_cb(evt)
                except Exception:  # noqa: BLE001
                    logger.warning("长时任务 progress_cb 回调异常: %s", evt.get("type"))

        def _tool_names() -> list[str]:
            try:
                if self.tools is None:
                    return []
                return [str(t.get("name", "")) for t in self.tools.list_tools()
                        if t.get("name")]
            except Exception:  # noqa: BLE001
                return []

        # ---- 规划 ----
        _emit({"type": "plan", "attempt": 0, "note": "任务开始，进入规划阶段",
               "step_count": 0})
        try:
            steps = self._plan_task(desc, _tool_names()[:64] or [], history="")
        except Exception as exc:  # noqa: BLE001
            logger.warning("长时任务规划失败，降级单步兜底: %s", exc)
            steps = []
        if not steps:
            steps = [{"name": "wgh_do", "action": desc,
                      "args": {"goal": desc}}]
        if len(steps) > max_steps:
            steps = steps[:max_steps]
            _emit({"type": "trunc", "attempt": 0,
                   "note": f"规划步骤超上限，截断为 {max_steps} 步"})

        # 运行时发现核验类工具（非允许清单，动态探测，允许为空）
        verify_tools = [n for n in _tool_names()
                        if "verify" in n.lower() or "check" in n.lower()]

        for attempt in range(1, max_attempts + 1):
            if cancel is not None and getattr(cancel, "is_set", lambda: False)():
                _emit({"type": "stop", "attempt": attempt,
                       "note": "收到停止信号，任务已在当前轮安全停止"})
                return {"long_task_done": False, "long_task_attempts": attempt,
                        "long_task_report": "用户已停止，未完成",
                        "attempts": attempts_log,
                        "duration_s": round(time.time() - _t0, 2)}

            # ---- 执行 ----
            _emit({"type": "exec", "attempt": attempt,
                   "note": f"第 {attempt} 轮执行 {len(steps)} 个步骤",
                   "step_count": len(steps)})
            step_results: list[dict] = []
            step_fail = 0
            for idx, st in enumerate(steps, 1):
                if cancel is not None and getattr(cancel, "is_set", lambda: False)():
                    break
                name = str(st.get("name") or st.get("action") or f"step_{idx}")
                ok, err = False, ""
                try:
                    args = dict(st.get("args") or {})
                    if not args and st.get("action"):
                        args = {"goal": str(st.get("action"))}
                    r = self.tools.call(name, args) if self.tools is not None else {}
                    if not isinstance(r, dict):
                        r = {}
                    ok = bool(r.get("ok") or r.get("error_code") == 0
                              or not r.get("error"))
                    if not ok:
                        err = str(r.get("error") or r.get("message") or r)[:300]
                except Exception as exc:  # noqa: BLE001
                    err = f"{type(exc).__name__}: {exc}"[:300]
                if not ok:
                    step_fail += 1
                step_results.append({"step": idx, "name": name, "ok": ok,
                                     "error": err})

            # ---- 核验 ----
            _emit({"type": "verify", "attempt": attempt,
                   "note": f"第 {attempt} 轮自检核验"})
            verify_records: list[dict] = []
            verify_fail = 0
            for sr in step_results:
                if sr["ok"]:
                    verify_records.append({
                        "path": sr["name"], "ok": True, "verdict": "执行成功"})
                    continue
                # 执行失败即核验不通过；若存在核验类工具，尝试做一次真实核验
                verdict = "执行失败，核验不通过"
                if verify_tools:
                    try:
                        vr = self.tools.call(verify_tools[0],
                                             {"target": sr["name"],
                                              "goal": desc})
                        if isinstance(vr, dict) and (vr.get("ok")
                                                     or vr.get("error_code") == 0):
                            verdict = "复验通过（运行时核验工具）"
                            sr["ok"] = True
                            step_fail -= 1
                    except Exception:  # noqa: BLE001
                        pass
                if verdict.startswith("执行失败"):
                    verify_fail += 1
                verify_records.append({"path": sr["name"], "ok": sr["ok"],
                                       "verdict": verdict})

            # ---- 轮次汇总 ----
            _emit({"type": "round", "attempt": attempt,
                   "note": f"第 {attempt} 轮结束", "step_count": len(steps),
                   "step_fail": step_fail, "verify_fail": verify_fail,
                   "step_results": step_results[:6],
                   "verify_records": verify_records[:4]})

            if step_fail == 0 and verify_fail == 0:
                _emit({"type": "done", "attempt": attempt,
                       "note": "全部跑通+核验通过"})
                return {"long_task_done": True, "long_task_attempts": attempt,
                        "long_task_report": f"全部跑通+核验通过（{attempt} 轮）",
                        "attempts": attempts_log,
                        "duration_s": round(time.time() - _t0, 2)}

            # ---- 失败复盘（失败经验沉淀 → 下轮修正） ----
            try:
                exp = self._load_failure_experience(limit=3, task_hint=desc)
            except Exception:  # noqa: BLE001
                exp = ""
            fail_steps = [sr.get("name") for sr in step_results if not sr.get("ok")]
            attempts_log.append({
                "attempt": attempt, "step_fail": step_fail,
                "verify_fail": verify_fail,
                "failed_steps": fail_steps,
                "errors": [sr.get("error") for sr in step_results
                           if not sr.get("ok")][:3],
                "review_note": (exp.strip()[:200] if exp and exp.strip()
                                else "无可用失败经验，保持原方案重试")})

            # 收敛判定：连续两轮失败模式完全一致 → converge（避免无效空转）
            if len(attempts_log) >= 2:
                _prev = attempts_log[-2].get("failed_steps", [])
                if _prev and _prev == fail_steps:
                    _emit({"type": "converge", "attempt": attempt,
                           "note": "连续两轮失败模式一致，判定收敛，停止迭代"})
                    return {"long_task_done": False, "long_task_attempts": attempt,
                            "long_task_report": "收敛停止：失败模式未改善，"
                                                "详见交接报告",
                            "attempts": attempts_log,
                            "duration_s": round(time.time() - _t0, 2)}

            _emit({"type": "round", "attempt": attempt,
                   "note": f"第 {attempt} 轮失败，进入复盘重试（"
                           f"{attempts_log[-1].get('review_note', '')[:60]}）",
                   "step_fail": step_fail, "verify_fail": verify_fail})

        # ---- 轮次上限 ----
        _emit({"type": "cap", "attempt": max_attempts,
               "note": f"已达最大迭代轮数 {max_attempts}，停止"})
        return {"long_task_done": False, "long_task_attempts": max_attempts,
                "long_task_report": f"已达 {max_attempts} 轮上限，未全部通过，"
                                    "详见交接报告",
                "attempts": attempts_log,
                "duration_s": round(time.time() - _t0, 2)}
