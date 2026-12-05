"""cognitive_session: self_code 生成的模块说明（V8 self_code 直改演示，非核心链路）。"""
# cognitive_session.py —— P2-1 拆分产物（由 backend/core/cognitive.py 的 CognitiveCore 原样迁出方法体，
# 不改变业务逻辑；类属性与 __init__ 等仍留在薄壳核心类中）。
from __future__ import annotations

from .cognitive_utils import *  # noqa: F401,F403
# P2-1 符号承接（修复 NameError）：_sanitize_topic_id 定义于 cognitive_utils.py
# （topic_store.sanitize_topic_id 别名，其不可用时为 None 回退），它以下划线开头
# 且不在 cognitive_utils.__all__ 中，import * 不会带入，故此处显式承接，保持
# 拆分前 CognitiveCore._topic_path 的语义（与 cognitive_utils.py 的兜底一致）。
from .cognitive_utils import _sanitize_topic_id  # noqa: F401
__all__ = ["CognitiveSessionMixin"]


class CognitiveSessionMixin:
    @property
    def history(self) -> Any:
        """当前上下文对应的历史桶（远程桶 / 本地话题桶 / 本地单桶）。

        优先级：远程上下文（Remote Guard）→ 远程桶；其次多话题开启 → 当前话题
        分桶；两者都不命中 → 原有本地单桶（改造前行为，逐位等价）。
        """
        if _history_bucket_enabled() and _in_remote_context():
            return self._remote_history
        if _multi_topic_enabled():
            return self._topic_bucket()
        return self._local_history

    @history.setter
    def history(self, value: Any) -> None:
        if _history_bucket_enabled() and _in_remote_context():
            self._remote_history = value
        elif _multi_topic_enabled():
            # 阶段3：整体赋值（如语言污染自清理的 self.history = [...]）只作用于
            # 当前话题桶，不波及其它话题，语义与改造前的"只作用于本地桶"一致。
            _sid = self.get_current_session()
            self._topic_buckets[_sid] = value
            self._touch_topic(_sid)
        else:
            self._local_history = value

    @property
    def history(self) -> Any:
        """当前上下文对应的历史桶（远程桶 / 本地话题桶 / 本地单桶）。

        优先级：远程上下文（Remote Guard）→ 远程桶；其次多话题开启 → 当前话题
        分桶；两者都不命中 → 原有本地单桶（改造前行为，逐位等价）。
        """
        if _history_bucket_enabled() and _in_remote_context():
            return self._remote_history
        if _multi_topic_enabled():
            return self._topic_bucket()
        return self._local_history

    @history.setter
    def history(self, value: Any) -> None:
        if _history_bucket_enabled() and _in_remote_context():
            self._remote_history = value
        elif _multi_topic_enabled():
            # 阶段3：整体赋值（如语言污染自清理的 self.history = [...]）只作用于
            # 当前话题桶，不波及其它话题，语义与改造前的"只作用于本地桶"一致。
            _sid = self.get_current_session()
            self._topic_buckets[_sid] = value
            self._touch_topic(_sid)
        else:
            self._local_history = value

    def get_current_session(self) -> str:
        """当前话题 session_id（开关关闭时为默认 sid；纯只读，无副作用）。"""
        _sid = str(getattr(self, "_current_topic_sid", "") or "")
        return _sid or _multi_topic_default_sid()

    def _normalize_sid(self, session_id: Optional[str] = None) -> str:
        """话题 id 归一化：None / 空白 → MULTI_TOPIC_DEFAULT_SID。"""
        _sid = str(session_id or "").strip()
        return _sid or _multi_topic_default_sid()

    def switch_session(self, session_id: Optional[str] = None) -> bool:
        """切换当前对话话题（把 self.history 路由到 session_id 对应的桶）。

        返回是否真的发生了切换；开关关闭 → no-op 返回 False（改前行为）。
        切换动作：①先把旧话题内存桶落盘（防 LRU 释放/异常丢数据）；②改当前
        话题 id；③惰性创建并回载目标话题桶（磁盘有历史则注入）。
        session_id 缺省（None/空白）→ 回到 MULTI_TOPIC_DEFAULT_SID 默认话题。
        """
        if not _multi_topic_enabled():
            return False
        _sid = self._normalize_sid(session_id)
        _cur = self.get_current_session()
        if _sid == _cur and _sid in getattr(self, "_topic_buckets", {}):
            self._touch_topic(_sid)
            return False
        try:
            self._persist_topic_bucket(_cur)
        except Exception as exc:  # noqa: BLE001 —— 落盘失败不阻断切换
            logger.debug("话题切换落盘失败（忽略）: %s", exc)
        self._current_topic_sid = _sid
        _bucket = self._topic_bucket(_sid)
        self._evict_topics_if_needed()
        logger.info("已切换对话话题: %s（%d 条）",
                    _sid[:32], len(_bucket) if _bucket is not None else 0)
        return True

    def forget_session(self, session_id: Optional[str] = None) -> bool:
        """阶段3c（2026-09-29）：删除话题时清理该话题的**内存桶**（防落盘复活）。

        只清内存态（``_topic_buckets`` / ``_topic_loaded`` / ``_topic_order``），
        不动磁盘：话题元数据与历史分文件的删除由 ``topic_store.delete_topic``
        负责，GUI 先删元数据、再调用本方法。清桶后该话题不会再被
        ``_persist_topic_bucket`` / ``_evict_topics_if_needed`` 写回磁盘，
        避免"已删除的话题下次启动又出现在话题栏"。

        不改变当前话题 id（由调用方随后 ``switch_session(next_id)`` 完成切换；
        此时旧桶已不在内存，切换时的落盘为 no-op）。返回是否真的清掉了一个桶。
        """
        if not _multi_topic_enabled():
            return False
        try:
            _sid = self._normalize_sid(session_id)
            _bucket = getattr(self, "_topic_buckets", {}).pop(_sid, None)
            getattr(self, "_topic_loaded", set()).discard(_sid)
            _order = getattr(self, "_topic_order", None)
            if _order and _sid in _order:
                _order.remove(_sid)
            logger.info("已清理话题内存桶: %s（原 %d 条）", _sid[:32],
                        len(_bucket) if _bucket is not None else 0)
            return _bucket is not None
        except Exception as exc:  # noqa: BLE001 —— 清理失败不影响主链路
            logger.debug("清理话题内存桶失败（忽略）: %s", exc)
            return False

    def _touch_topic(self, session_id: str) -> None:
        """刷新话题的 MRU 位置（尾部最新）。"""
        _order = getattr(self, "_topic_order", None)
        if _order is None:
            self._topic_order = []
            _order = self._topic_order
        if session_id in _order:
            _order.remove(session_id)
        _order.append(session_id)

    def _topic_path(self, session_id: Optional[str] = None) -> Path:
        """某个话题的历史分文件路径（文件名做安全化，防路径穿越/非法字符）。

        阶段3b（2026-09-29）：安全化算法下沉为 ``topic_store.sanitize_topic_id``
        （GUI 话题索引与后端分文件命名的唯一真源）；模块不可用时使用下方等价
        内联实现，二者逐位一致。
        """
        _sid = self._normalize_sid(session_id or self.get_current_session())
        if _sanitize_topic_id is not None:
            _safe = _sanitize_topic_id(_sid)
        else:
            _safe = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", _sid).strip(" .") or "global"
        return _multi_topic_history_dir() / f"{_safe[:80]}.jsonl"

    def _topic_bucket(self, session_id: Optional[str] = None,
                      create: bool = True) -> Optional[deque]:
        """取（必要时惰性创建 + 磁盘回载）指定话题的内存历史桶。"""
        _sid = self._normalize_sid(session_id or self.get_current_session())
        _bucket = getattr(self, "_topic_buckets", {}).get(_sid)
        if _bucket is not None:
            self._touch_topic(_sid)
            return _bucket
        if not create:
            return None
        _bucket = deque(maxlen=int(getattr(config, "MAX_HISTORY_MESSAGES", 100) or 100))
        self._topic_buckets[_sid] = _bucket
        self._touch_topic(_sid)
        if _sid not in getattr(self, "_topic_loaded", set()):
            self._topic_loaded.add(_sid)
            try:
                self._load_topic_bucket(_sid)
            except Exception as exc:  # noqa: BLE001 —— 回载失败退化为空桶
                logger.debug("话题桶回载失败（忽略）: %s", exc)
        return _bucket

    def _evict_topics_if_needed(self) -> None:
        """话题桶超过 MULTI_TOPIC_MAX_TOPICS 时，按最久未用先落盘再释放。"""
        _max = _multi_topic_max_topics()
        _cur = self.get_current_session()
        while len(self._topic_buckets) > _max:
            _victim = next((s for s in self._topic_order
                            if s != _cur and s in self._topic_buckets), None)
            if _victim is None:
                break
            try:
                self._persist_topic_bucket(_victim)
            except Exception as exc:  # noqa: BLE001
                logger.debug("话题桶释放前落盘失败（忽略）: %s", exc)
            self._topic_buckets.pop(_victim, None)
            self._topic_loaded.discard(_victim)
            if _victim in self._topic_order:
                self._topic_order.remove(_victim)
            logger.info("话题桶超过上限 %d，已落盘并释放最久未用话题: %s",
                        _max, _victim[:32])

    def _load_topic_bucket(self, session_id: str) -> int:
        """把某个话题的分文件历史回载进其内存桶，返回加载条数。

        默认话题（MULTI_TOPIC_DEFAULT_SID）在分文件尚不存在时，回退读取升级前的
        单文件 chat_history.jsonl —— 保证"开启多话题"这一瞬间桌面端既有历史不断档
        （只读回退，不迁移、不改写、不删除旧文件）。
        """
        _bucket = self._topic_buckets.get(session_id)
        if _bucket is None:
            return 0
        _fp = self._topic_path(session_id)
        _srcs: list[Path] = [_fp]
        if not _fp.exists() and session_id == _multi_topic_default_sid():
            _legacy = Path(str(getattr(config, "CHAT_HISTORY_FILE", "") or ""))
            if str(_legacy):
                _srcs.append(_legacy)
        _loaded = 0
        for _src in _srcs:
            if not _src.exists():
                continue
            try:
                with _src.open("r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            msg = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not (isinstance(msg, dict)
                                and msg.get("role") in ("user", "assistant")):
                            continue
                        _row = {"role": msg["role"],
                                "content": str(msg.get("content", ""))}
                        if msg.get("meta_line"):
                            _row["meta_line"] = str(msg["meta_line"])
                        if msg.get("tool_names"):
                            _row["tool_names"] = list(msg["tool_names"])
                        _bucket.append(_row)
                        _loaded += 1
            except Exception as exc:  # noqa: BLE001 —— 单文件损坏不影响其它话题
                logger.debug("读取话题历史失败（%s）: %s", session_id[:24], exc)
        if _loaded:
            logger.info("已加载话题历史 %d 条（session=%s）", _loaded, session_id[:24])
        return _loaded

    def _persist_topic_bucket(self, session_id: Optional[str] = None) -> None:
        """把某个话题的内存桶全量写回其分文件（沿用原落盘脱敏口径）。"""
        _sid = self._normalize_sid(session_id or self.get_current_session())
        _bucket = self._topic_buckets.get(_sid)
        if _bucket is None:
            return
        _fp = self._topic_path(_sid)
        try:
            _fp.parent.mkdir(parents=True, exist_ok=True)
            with _fp.open("w", encoding="utf-8") as fh:
                for msg in _bucket:
                    out = dict(msg)
                    if out.get("role") in ("user", "assistant"):
                        out["content"] = _redact_sensitive(out.get("content") or "")
                    if out.get("meta_line"):
                        out["meta_line"] = _redact_sensitive(out["meta_line"])
                    fh.write(json.dumps(out, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning("保存话题聊天记录失败（session=%s）: %s", _sid[:24], exc)

    def _local_history_file(self) -> Path:
        """本地历史落盘文件：多话题开启 → 当前话题分文件；关闭 → 原单文件。"""
        if _multi_topic_enabled():
            return self._topic_path()
        return Path(str(getattr(config, "CHAT_HISTORY_FILE", "") or ""))

    def _local_history_files(self) -> list[Path]:
        """本地历史可读文件集合（多话题开启时含全部分话题文件 + 旧单文件）。

        只用于**读**侧（续接回捞 / 归档自举）：单话题模式返回原单文件（等价改造前）。
        """
        if not _multi_topic_enabled():
            _fp = Path(str(getattr(config, "CHAT_HISTORY_FILE", "") or ""))
            return [_fp] if str(_fp) else []
        _out: list[Path] = []
        _d = _multi_topic_history_dir()
        try:
            if _d.exists():
                _out = sorted((p for p in _d.glob("*.jsonl") if p.is_file()),
                              key=lambda p: p.stat().st_mtime)
        except OSError:
            _out = []
        _legacy = Path(str(getattr(config, "CHAT_HISTORY_FILE", "") or ""))
        if str(_legacy):
            _out.append(_legacy)   # 升级前的单文件历史仍参与召回（不迁移、不删除）
        return _out

    def _load_all_topic_buckets(self) -> int:
        """启动时按分文件恢复各话题内存桶（多话题开启时由 _load_history 调用）。"""
        _total = 0
        _d = _multi_topic_history_dir()
        _names: list[str] = []
        try:
            if _d.exists():
                _names = [p.stem for p in sorted(_d.glob("*.jsonl"),
                                                 key=lambda p: p.stat().st_mtime)
                          if p.is_file()]
        except OSError:
            _names = []
        _default = _multi_topic_default_sid()
        if _default not in _names:
            _names.append(_default)
        for _sid in _names[:_multi_topic_max_topics()]:
            self._topic_buckets[_sid] = deque(
                maxlen=int(getattr(config, "MAX_HISTORY_MESSAGES", 100) or 100))
            self._topic_loaded.add(_sid)
            self._touch_topic(_sid)
            _total += self._load_topic_bucket(_sid)
        self._current_topic_sid = _default
        logger.info("多话题模式：已恢复 %d 个话题桶 / 共 %d 条历史（当前话题=%s）",
                    len(self._topic_buckets), _total, _default[:24])
        return _total

    def _session_meta(self) -> dict:
        """P2-2/P1：当前会话 id 的 meta 载体（未携带 / 开关关闭 → 空 dict）。"""
        try:
            if not bool(getattr(config, "MEMORY_P2_2_ENABLED", True)):
                return {}
            from backend.core.entropy_bus import get_entropy_bus
            _sid = get_entropy_bus().get_session()
            return {"session_id": str(_sid)} if _sid else {}
        except Exception:  # noqa: BLE001
            return {}

    def chat_remote(self, user_message: str) -> dict[str, Any]:
        """远程受限会话入口：手机 / 外部网络连接统一走此方法。

        与 chat() 共享全部对话历史与状态，但整个处理过程处于 remote_guard
        隔离上下文：高危工具、内部文件写改、任务工作流、子代理、经验沉淀与
        演化触发等全部被拒绝或跳过，本地 GUI 请求不受影响。
        """
        if remote_guard is None:
            return self.chat(user_message)
        with remote_guard.remote_context(active=True):
            # P1（2026-09-19）会话级隔离：先把远程桶切换到本次请求的会话
            self._sync_remote_bucket_session()
            return self.chat(user_message)

    def _sync_remote_bucket_session(self) -> None:
        """P1（2026-09-19）：把远程历史桶切换到当前请求所属的外部会话。

        多个外部会话（手机浏览器 / 桌面远程页多标签）共用同一个内存桶；切换时
        先把旧会话的桶落盘，再按新会话 id 重载其自身历史，避免彼此串味。
        开关关闭 / 未携带会话 id → 不做切换（保持原行为）。返回是否存在切换。
        """
        if not (_history_bucket_enabled() and _remote_session_isolation_enabled()):
            return
        try:
            _sid = str((self._session_meta() or {}).get("session_id") or "")
        except Exception:  # noqa: BLE001
            _sid = ""
        if not _sid or _sid == self._remote_history_sid:
            return
        if self._remote_history_sid:
            try:
                self._persist_remote_history()
            except Exception as exc:  # noqa: BLE001
                logger.debug("远程桶切换落盘失败: %s", exc)
        self._remote_history.clear()
        self._remote_history_sid = _sid
        _n = 0
        try:
            _n = int(self._load_remote_history(session_id=_sid) or 0)
        except Exception as exc:  # noqa: BLE001
            logger.debug("远程桶切换重载失败: %s", exc)
        logger.info("远程历史桶已绑定会话: %s（%d 条）", _sid[:16], _n)

    def reset_conversation(self) -> None:
        """清空对话历史（内存 + 磁盘）。

        阶段3（2026-09-29）：多话题开启时只清"当前话题"（内存桶 + 其分文件），
        其它话题不受影响；关闭时 _local_history_file() 即原单文件，行为等价改造前。
        """
        self.history.clear()
        self.entropy.reset()
        self.healer.reset()
        try:
            self._local_history_file().unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("清空聊天记录文件失败: %s", exc)
        logger.info("对话已重置")

    def _load_history(self) -> None:
        """启动时从磁盘加载历史聊天记录（最多 MAX_HISTORY_MESSAGES 条）。

        阶段3（2026-09-29）：多话题开启时按分文件恢复各话题桶（当前话题回到默认
        sid），关闭时走下方原单文件读取路径（与改造前逐位等价）。
        """
        self.history.clear()
        if _multi_topic_enabled():
            self._load_all_topic_buckets()
            # P1：加载远程独立历史桶（与本地桶互不覆盖）
            self._load_remote_history()
            return
        fp = config.CHAT_HISTORY_FILE
        if not fp.exists():
            return
        loaded = 0
        try:
            with fp.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(msg, dict) and msg.get("role") in ("user", "assistant"):
                        _loaded = {"role": msg["role"],
                                   "content": str(msg.get("content", ""))}
                        # 保留 meta_line（意识熵状态行）与 tool_names，供桌面端
                        # 重启后仍能还原渲染历史回复的状态小字
                        if msg.get("meta_line"):
                            _loaded["meta_line"] = str(msg["meta_line"])
                        if msg.get("tool_names"):
                            _loaded["tool_names"] = list(msg["tool_names"])
                        self.history.append(_loaded)
                        loaded += 1
        except OSError as exc:
            logger.warning("读取聊天记录失败: %s", exc)
        logger.info("已加载 %d 条历史聊天记录", loaded)
        # P1：加载远程独立历史桶（与本地桶互不覆盖）
        self._load_remote_history()

    def _load_last_task_goal(self) -> None:
        """恢复最近一次任务闭环目标（2026-09-10 跨天续接修复）。

        修复背景：用户隔天说"继续昨天的哥德巴赫任务"，但 _last_task_goal 只存在内存，
        GUI 重启即失，续接正则命中后没有真实目标可续，eff_task 退化为普通提问，
        模型随即用 web_search/自造脚本应答（量子力学幻觉、乱建脚本的根因之一）。
        现在目标落盘并带时间戳，超过 LAST_TASK_GOAL_MAX_AGE_HOURS 视为过期。
        """
        try:
            fp = getattr(config, "LAST_TASK_GOAL_FILE", None)
            if not fp or not Path(fp).exists():
                return
            data = json.loads(Path(fp).read_text(encoding="utf-8")) or {}
            goal = str(data.get("goal") or "").strip()
            if not goal:
                return
            ts = str(data.get("ts") or "")
            max_age = float(getattr(config, "LAST_TASK_GOAL_MAX_AGE_HOURS", 72) or 0)
            if ts and max_age > 0:
                try:
                    age_h = (datetime.now()
                             - datetime.fromisoformat(ts)).total_seconds() / 3600.0
                    if age_h > max_age:
                        logger.info("上次任务目标已过期(%.1fh)，不作为续接依据: %s",
                                    age_h, goal[:40])
                        return
                except Exception:  # noqa: BLE001
                    pass
            self._last_task_goal = goal
            try:
                # 2026-09-10：记录目标写入时刻，供裸延续语的续接时效门使用
                self._last_task_goal_ts = (datetime.fromisoformat(ts) if ts else None)
            except Exception:  # noqa: BLE001
                self._last_task_goal_ts = None
            logger.info("已恢复上次任务目标（跨天续接可用）: %s", goal[:60])
        except Exception as exc:  # noqa: BLE001
            logger.warning("恢复上次任务目标失败: %s", exc)

    def _save_last_task_goal(self) -> None:
        """落盘最近一次任务闭环目标，供重启/跨天后续接。"""
        try:
            if not (self._last_task_goal or "").strip():
                return
            # 批次2（2026-09-23）目标写入净化：拦截"模型方案长文被回灌成任务目标"。
            # 背景：data/last_task_goal.json 的 goal 曾被写成模型《P2 分层关联实施方案》
            # 原文，重启后 GUI 把方案长文当"上次任务目标"回灌进上下文，形成自我感染
            # 闭环。净化判定为回灌时，改用最近一条真实用户短请求（保留跨天续接能力）；
            # 找不到回退值则拒绝落盘（只在 INFO 留痕），绝不把长文写进目标文件。
            # 关闭 config.LAST_TASK_GOAL_PURIFY_ENABLED 后完全回退改前行为。
            if bool(getattr(config, "LAST_TASK_GOAL_PURIFY_ENABLED", True)):
                _clean = self._purify_task_goal(self._last_task_goal)
                if not _clean:
                    logger.info("任务目标落盘被净化拦截（疑似模型长文回灌，仅保留内存态）: %s",
                                (self._last_task_goal or "")[:60])
                    return
                if _clean != self._last_task_goal:
                    self._last_task_goal = _clean
            fp = getattr(config, "LAST_TASK_GOAL_FILE", None)
            if not fp:
                return
            fp = Path(fp)
            fp.parent.mkdir(parents=True, exist_ok=True)
            _now = datetime.now()
            fp.write_text(json.dumps(
                {"goal": self._last_task_goal,
                 "ts": _now.isoformat(timespec="seconds")},
                ensure_ascii=False), encoding="utf-8")
            # 2026-09-10：同步内存时间戳，供裸延续语的续接时效门使用
            self._last_task_goal_ts = _now
        except Exception as exc:  # noqa: BLE001
            logger.warning("保存任务目标失败: %s", exc)

    @staticmethod
    def _goal_tokens(text: str) -> set:
        """目标文本 → 字符 3-gram 集合（中文短句比对用，不引入分词依赖）。"""
        _t = re.sub(r"\s+", "", str(text or ""))
        if not _t:
            return set()
        if len(_t) <= 3:
            return {_t}
        return {_t[i:i + 3] for i in range(len(_t) - 2)}

    def _goal_structure_hit(self, text: str) -> bool:
        """方案长文结构特征判定：多级标题 / 编号列表 / 表格 / 代码围栏。"""
        _t = str(text or "")
        if not _t:
            return False
        if "```" in _t:
            return True
        _lines = [ln.strip() for ln in _t.splitlines() if ln.strip()]
        _h = sum(1 for ln in _lines if ln.startswith("#"))
        _num = sum(1 for ln in _lines if re.match(r"^\d{1,2}[.、)]\s*\S", ln))
        _bul = sum(1 for ln in _lines if re.match(r"^[-*+]\s+\S", ln))
        _tbl = sum(1 for ln in _lines if ln.startswith("|") and ln.count("|") >= 2)
        if _h >= 2 or _num >= 3 or _bul >= 3 or _tbl >= 2:
            return True
        # 标题 + 列表混排是方案文典型骨架
        if _h >= 1 and (_num + _bul) >= 2:
            return True
        return False

    def _goal_echo_hit(self, text: str) -> bool:
        """与知识库最近沉淀的 experience 原文做 Jaccard(3-gram) 比对，判定回灌回声。"""
        try:
            _kg = getattr(self, "kg", None)
            if _kg is None:
                return False
            _n = int(getattr(config, "LAST_TASK_GOAL_ECHO_LOOKBACK", 5))
            _thr = float(getattr(config, "LAST_TASK_GOAL_ECHO_JACCARD", 0.6))
            _rows = _kg.search_memory("用户请求", limit=_n, entry_type="experience")
            if not _rows:
                return False
            _tset = self._goal_tokens(text)
            if not _tset:
                return False
            for _r in _rows:
                _rs = self._goal_tokens(str((_r or {}).get("content", "") or ""))
                if not _rs:
                    continue
                _inter = len(_tset & _rs)
                _union = len(_tset | _rs)
                # 双条件：Jaccard（等长近似复制）+ 重叠系数（短目标被长经验文整体包含，
                # 如 goal 恰是某轮"用户请求"原文——这是回灌最典型的形态，Jaccard 会因
                # 长度悬殊而漏判，故补 min() 归一化的覆盖率）。
                _cover = _inter / max(1, min(len(_tset), len(_rs)))
                if _union and ((_inter / _union) >= _thr or _cover >= _thr):
                    return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("目标回声判定跳过: %s", exc)
        return False

    def _goal_fallback_from_history(self) -> str:
        """从对话历史反向找最近一条"真实用户短请求"作为净化回退值。"""
        try:
            _maxc = int(getattr(config, "LAST_TASK_GOAL_MAX_CHARS", 200))
            for _m in reversed(list(getattr(self, "history", []) or [])):
                try:
                    _role = str((_m or {}).get("role", "")).lower()
                    _c = str((_m or {}).get("content", "") or "").strip()
                except Exception:  # noqa: BLE001
                    continue
                if _role != "user" or not _c:
                    continue
                if len(_c) > _maxc or self._goal_structure_hit(_c):
                    continue
                if self._goal_echo_hit(_c):
                    continue
                return _c
        except Exception as exc:  # noqa: BLE001
            logger.debug("目标回退取历史失败: %s", exc)
        return ""

    def _purify_task_goal(self, raw: str) -> str:
        """批次2 净化入口：返回可落盘目标；判定为回灌且无回退值时返回 ""。"""
        try:
            _t = re.sub(r"[ \t]+", " ", str(raw or "")).strip()
            if not _t:
                return ""
            _maxc = int(getattr(config, "LAST_TASK_GOAL_MAX_CHARS", 200))
            _bad = (len(_t) > _maxc
                    or self._goal_structure_hit(_t)
                    or self._goal_echo_hit(_t))
            if not _bad:
                return _t
            _fb = self._goal_fallback_from_history()
            if _fb:
                logger.info("任务目标净化：判定为模型长文/回声回灌，回退为最近真实用户请求: %s",
                            _fb[:40])
                return _fb
            return ""
        except Exception as exc:  # noqa: BLE001 —— 净化异常保守放行，不阻断原链路
            logger.warning("任务目标净化异常（放行原值）: %s", exc)
            return str(raw or "").strip()

    def _persist_history(self) -> None:
        """将当前内存历史全量写回磁盘（jsonl，最近 MAX_HISTORY_MESSAGES 条）。

        2026-09-10 脱敏补漏：落盘前对 user/assistant 正文做**敏感信息掩码**
        （API Key / Token / 私钥 / 手机号 / 邮箱 / 身份证）。此前该文件 0 处脱敏，
        对话原文（含用户粘贴的密钥、脚本、个人信息）全部明文落盘。
        注意：这里用 redact_sensitive 而非 redact_text——该文件会被重新读回作为
        后续对话上下文，整体哈希等于把上下文清空，属功能性破坏。
        掩码只作用于落盘副本，内存中的 history 保持原文以保证本轮上下文完整。
        """
        # P1（2026-09-19）：远程会话历史写入**独立文件**，不污染桌面端 chat_history.jsonl
        if _history_bucket_enabled() and _in_remote_context():
            self._persist_remote_history()
            return
        # 阶段3（2026-09-29）：多话题开启 → 当前话题写入独立分文件（互不覆盖），
        # 不再整体覆盖 chat_history.jsonl；关闭时走下方原路径（逐位等价改造前）。
        if _multi_topic_enabled():
            try:
                config.ensure_dirs()
                self._persist_topic_bucket()
                # P1（2026-09-10）：同步追加按月归档（按指纹幂等去重），
                # 保住滚出窗口之外的长历史，供续接回捞/语义检索使用。
                self._archive_history()
            except OSError as exc:
                logger.warning("保存聊天记录失败: %s", exc)
            return
        try:
            config.ensure_dirs()
            with config.CHAT_HISTORY_FILE.open("w", encoding="utf-8") as fh:
                for msg in self.history:
                    out = dict(msg)
                    role = out.get("role")
                    if role in ("user", "assistant"):
                        out["content"] = _redact_sensitive(out.get("content") or "")
                    if out.get("meta_line"):
                        out["meta_line"] = _redact_sensitive(out["meta_line"])
                    fh.write(json.dumps(out, ensure_ascii=False) + "\n")
            # P1（2026-09-10）：同步追加按月归档（按指纹幂等去重），
            # 保住滚出 50 条窗口之外的长历史，供续接回捞/语义检索使用。
            self._archive_history()
        except OSError as exc:
            logger.warning("保存聊天记录失败: %s", exc)

    def _remote_history_path(self) -> Optional[Path]:
        """P1：远程独立历史文件路径（开关关闭或无配置时返回 None）。"""
        if not _history_bucket_enabled():
            return None
        fp = getattr(config, "REMOTE_HISTORY_FILE", None)
        return Path(fp) if fp else None

    def _persist_remote_history(self) -> None:
        """P1：把远程桶写回远程独立历史文件（同样做敏感信息掩码）。

        会话级隔离开启时：只重写**本会话**的行，文件中其它会话（含升级前的
        无归属行）原样保留，使多会话历史在磁盘上共存、互不覆盖。
        """
        fp = self._remote_history_path()
        if fp is None:
            return
        _iso = _remote_session_isolation_enabled()
        _sid = str(getattr(self, "_remote_history_sid", "") or "")
        try:
            fp.parent.mkdir(parents=True, exist_ok=True)
            keep: list[str] = []
            if _iso and _sid and fp.exists():
                try:
                    with fp.open("r", encoding="utf-8") as fh:
                        for line in fh:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                _row = json.loads(line)
                            except json.JSONDecodeError:
                                continue
                            if not isinstance(_row, dict):
                                continue
                            if str(_row.get("_sid") or "") == _sid:
                                continue  # 本会话旧行由本次重写
                            keep.append(json.dumps(_row, ensure_ascii=False))
                except OSError as exc:
                    logger.warning("读取远程聊天记录失败: %s", exc)
            with fp.open("w", encoding="utf-8") as fh:
                for _ln in keep:
                    fh.write(_ln + "\n")
                for msg in self._remote_history:
                    out = dict(msg)
                    out.pop("_sid", None)
                    if out.get("role") in ("user", "assistant"):
                        out["content"] = _redact_sensitive(out.get("content") or "")
                    if out.get("meta_line"):
                        out["meta_line"] = _redact_sensitive(out["meta_line"])
                    if _iso and _sid:
                        out["_sid"] = _sid
                    fh.write(json.dumps(out, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning("保存远程聊天记录失败: %s", exc)

    def _load_remote_history(self, session_id: Optional[str] = None) -> int:
        """P1：加载远程独立历史（仅当分桶开关开启），返回加载条数。

        会话级隔离开启且给定 session_id 时，只加载该会话自己的行；该会话
        暂无记录时，回退加载**无归属**的升级前历史（会话延续优先，避免升级
        瞬间"刚聊的话题消失"）。
        """
        fp = self._remote_history_path()
        if fp is None or not fp.exists():
            return 0
        _iso = _remote_session_isolation_enabled()
        _sid = str(session_id or getattr(self, "_remote_history_sid", "") or "")
        rows: list[dict] = []
        try:
            with fp.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(msg, dict) and msg.get("role") in ("user", "assistant"):
                        if _iso and _sid and str(msg.get("_sid") or "") not in (_sid, ""):
                            continue      # 其它会话的行：隔离期间不注入
                        rows.append(msg)
        except OSError as exc:
            logger.warning("读取远程聊天记录失败: %s", exc)
            return 0
        if _iso and _sid and not any(
                str(r.get("_sid") or "") == _sid for r in rows):
            rows = [r for r in rows if not str(r.get("_sid") or "")]
        loaded = 0
        for msg in rows:
            _loaded = {"role": msg["role"],
                       "content": str(msg.get("content", ""))}
            if msg.get("meta_line"):
                _loaded["meta_line"] = str(msg["meta_line"])
            if msg.get("tool_names"):
                _loaded["tool_names"] = list(msg["tool_names"])
            self._remote_history.append(_loaded)
            loaded += 1
        if loaded:
            logger.info("已加载 %d 条远程会话历史（session=%s）",
                        loaded, (_sid or "-")[:8])
        return loaded

    def get_status(self) -> dict[str, Any]:
        """返回系统状态（供前端面板）。"""
        status = {
            "model": self.llm.get_model_info(),
            "sc": self.entropy.value,
            "entropy_state": self.entropy.state,
            "entropy_detail": self.entropy.get_history(1)[0] if self.entropy.get_history(1) else {},
            "healer": self.healer.get_status(),
            "skills": self.get_skill_list(),
            "patterns": self.get_pattern_scores(),
            "tool_logs": self.tools.get_call_log(30),
            "settings": dict(self._settings),
            "history_len": len(self.history),
        }
        # 免疫层状态并入状态面板
        _immune = getattr(self, "immune", None)
        if _immune is not None:
            try:
                status["immune"] = _immune.get_status()
            except Exception:  # noqa: BLE001
                status["immune"] = {"enabled": False, "error": "status_unavailable"}
        return status

    def update_settings(self, **kwargs: Any) -> dict[str, Any]:
        """更新推理设置。"""
        allowed = {"temperature", "max_tokens", "top_p", "top_k", "repeat_penalty"}
        for k, v in kwargs.items():
            if k in allowed:
                try:
                    self._settings[k] = float(v)
                except (TypeError, ValueError):
                    logger.warning("忽略非法设置 %s=%r", k, v)
        logger.info("设置已更新: %s", self._settings)
        return dict(self._settings)

    def _load_strategy_spec(self, strategy_id: str) -> dict:
        """按需加载技能：读取 skills/cognitive_strategies/reali_skill_<id>.yaml 并缓存。"""
        cached = type(self)._STRATEGY_CACHE.get(strategy_id)
        if cached is not None:
            return cached
        fp = self._STRATEGY_SKILLS_ROOT / ("reali_skill_" + strategy_id + ".yaml")
        spec: dict = {"id": strategy_id, "module": None, "strategies": {}}
        if not fp.exists():
            raise RuntimeError("策略技能文件缺失: %s" % fp)
        cur_name = None
        in_strategies = False
        for line in fp.read_text(encoding="utf-8").splitlines():
            s = line.rstrip()
            if not s or s.lstrip().startswith("#"):
                continue
            indent = len(s) - len(s.lstrip())
            key, _, val = s.strip().partition(":")
            key = key.strip().strip('"')
            val = val.strip()
            if indent == 0:
                in_strategies = (key == "strategies")
                if not in_strategies and val:
                    spec[key] = val
                cur_name = None
            elif indent == 2 and in_strategies:
                cur_name = key
                spec.setdefault("strategies", {})[cur_name] = {"func": ""}
            elif indent == 4 and in_strategies and cur_name:
                spec["strategies"][cur_name][key] = val
        if not spec.get("module"):
            raise RuntimeError("技能 %s 缺少 module 声明" % strategy_id)
        type(self)._STRATEGY_CACHE[strategy_id] = spec
        return spec

    def _run_strategy(self, strategy_id: str, func_name: str, *args, **kwargs):
        """按需加载技能 + 反射执行：按技能描述定位策略函数并调用策略实现。
        host（本实例）作为第一个实参传入（原 self），逻辑与改造前完全一致。"""
        spec = self._load_strategy_spec(strategy_id)
        entry = (spec.get("strategies") or {}).get(func_name)
        if not entry:
            raise RuntimeError("技能 %s 未声明策略 %s" % (strategy_id, func_name))
        module = __import__(spec["module"], fromlist=["*"])
        fn = getattr(module, entry.get("func") or func_name, None)
        if fn is None:
            raise RuntimeError("策略函数缺失: %s.%s" % (spec["module"], func_name))
        return fn(self, *args, **kwargs)
