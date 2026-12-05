"""认知核心：对话管理、技能库、规律得分与工具调度中枢。

P2-1（2026-10-17）：本文件已按职责拆分——模块级工具层迁至 cognitive_utils.py，
CognitiveCore 方法按职责抽为 6 个 mixin（memory/tools/search/task/chat/session）。
本文件保留薄壳：类定义、类属性、核心方法（__init__/skill 管理/build_system_prompt）
与全部对外符号（import 路径不变，依赖方不受影响）。
"""

from __future__ import annotations

from .cognitive_utils import *  # noqa: F401,F403  提供模块级符号（config/logger/工具函数/Skill 等）
from .cognitive_memory import CognitiveMemoryMixin
from .cognitive_tools import CognitiveToolsMixin
from .cognitive_search import CognitiveSearchMixin
from .cognitive_task import CognitiveTaskMixin
from .cognitive_chat import CognitiveChatMixin
from .cognitive_session import CognitiveSessionMixin
__all__ = ["CognitiveCore"]


class CognitiveCore(CognitiveMemoryMixin, CognitiveToolsMixin, CognitiveSearchMixin,
                    CognitiveTaskMixin, CognitiveChatMixin, CognitiveSessionMixin):
    """认知核心薄壳（P2-1）：核心方法 + 类属性，职责方法由各 mixin 提供。"""

    def __init__(self, llm: LocalLLM, registry: ToolRegistry) -> None:
        self.llm = llm
        self.tools = registry
        self.entropy = ConsciousnessEntropy()
        # S_c 防御接线（2026-09-29）：把意识熵真源注入 exfil_guard，使意识熵可作为
        # "升级因子"参与防御判定（评分乘性加权 + 严格门提升），非唯一判据。
        # 失败静默：注入不成功时 exfil_guard 仍会自动解析活体实例 / 落盘样本。
        try:
            import backend.security.exfil_guard as _eg_wire
            _eg_wire.attach_entropy(self.entropy)
        except Exception:  # noqa: BLE001
            pass
        self.healer = SelfHealingManager()
        # H1（2026-09-24）S_c 现场决策态（默认关闭时的零影响占位）。
        self.live_decision: dict[str, Any] = {"enabled": False, "applied": False,
                                              "basis": "switch_off"}
        self._sc_forced_tool_retry_blocked = False
        # H3（2026-09-24）意识熵理论层 2.0（HyperConsciousnessEntropy）提示装配回执。
        # 理论层 2.0 此前"只写不读"（零消费方）；H3 让它获得首个受控消费方：
        # 从统一管道读其读数，折算成"自身状态感知"注入系统提示。默认关。
        self.theory2_prompt: dict[str, Any] = {"enabled": False, "applied": False,
                                               "basis": "switch_off"}
        # 用户可触发停止开关：由 server 注入 threading.Event（None 表示无取消能力）。
        # 长任务（如物理实验闭环）在每轮重试/生成/执行前轮询该事件，置位则停止
        # 并记录"用户已停止任务"，不再发起新一轮 LLM 生成与沙箱执行。
        self.cancel_event = None
        # 启动时注入一次运行指标采样，让 S_c 初始化即感知系统状态
        # P3 自我感知（2026-10-12）：合并熵事件总线执行侧熵 E_b（具身熵方案 A），
        # 使本体运行态 R_c 从启动起即包含对自身 API/工具调用行为的感知。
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
        # P4 API 自我感知（2026-10-12）：启动采样同样读取熵总线最近 api.call
        # 事件，把 model/stream 摘要写入 _rt，使 R_c 从启动起即含 API 调用感知。
        try:
            from backend.core.entropy_bus import recent_api_calls as _rac
            _api_calls = _rac(3)
            if _api_calls:
                _rt["api_note"] = "、".join(
                    str(a.get("model") or "unknown") for a in _api_calls)
        except Exception:  # noqa: BLE001
            pass
        self.entropy.update_runtime(_rt)
        # P1（2026-09-19）会话历史分桶：远程/移动端与桌面端各持独立历史桶，互不挤压；
        # self.history 经下方 property 按当前上下文路由（本地桶 / 远程桶）。
        # 关闭 REMOTE_HISTORY_BUCKET_ENABLED 即回到"单一共享历史"（改前行为）。
        self._remote_history: deque[dict[str, str]] = deque(
            maxlen=max(int(getattr(config, "REMOTE_HISTORY_MAX_MESSAGES", 30) or 30), 2))
        # P1（2026-09-19）会话级隔离：远程桶当前绑定的外部会话 id（空 = 未绑定）
        self._remote_history_sid: str = ""
        # 阶段3（2026-09-29）多话题（session_id 分桶）状态。
        # 开关关闭时的纯占位：不创建任何话题桶、不读写分文件目录，
        # self.history 仍走 _local_history（见下方 history property）。
        self._current_topic_sid: str = _multi_topic_default_sid()
        self._topic_buckets: dict[str, deque] = {}
        self._topic_loaded: set[str] = set()   # 已从磁盘回载过的话题（防重复加载）
        self._topic_order: list[str] = []      # 话题 MRU 顺序（尾部最新，供 LRU 释放）
        self.history: deque[dict[str, str]] = deque(maxlen=config.MAX_HISTORY_MESSAGES)
        self.skills: dict[str, Skill] = {}
        # 规律得分：pattern -> score
        self.pattern_scores: dict[str, float] = {}
        self._settings: dict[str, Any] = {
            "temperature": config.DEFAULT_TEMPERATURE,
            "max_tokens": config.DEFAULT_MAX_TOKENS,
            "top_p": config.DEFAULT_TOP_P,
            "top_k": config.DEFAULT_TOP_K,
            "repeat_penalty": config.DEFAULT_REPEAT_PENALTY,
        }
        self._last_reply = ""
        # V8 第 6 项（2026-10-12）思维模式与思考链：模式只记录、不改变生成主流程；
        # 思考链缓存最近 N 条 thinking（供 /api/think_mode / /api/thought_chain 拉取）。
        self._think_mode: str = "deep"
        self._thought_chain_cache: deque[dict[str, Any]] = deque(maxlen=20)
        self._last_task_goal = ""  # 最近一次任务闭环目标，供"继续/接着做/结果呢"延续路由
        # 最近一次任务目标的写入时刻（2026-09-10 卡断/误续接修复）：裸延续语
        # （"继续/接着/结果呢"）只有在该时刻距今 CONTINUE_MAX_IDLE_MINUTES 内
        # 才允许续接；超窗后裸"继续"按普通对话处理，不再重跑陈年目标。
        self._last_task_goal_ts: Optional[datetime] = None
        # 回合完整性状态机（2026-09-11）：上一轮回复的完整性硬信号（llm.py 透传
        # 的 finish_reason / token_limit），供裸"继续"三态路由与截断自愈判定使用。
        # outcome: complete / truncated；落盘 runtime/turn_state.json，跨 GUI
        # 重启仍可按真实状态分流（不再用文本形貌猜截断）。
        self._turn_state: dict[str, Any] = {
            "outcome": "complete",
            "finish_reason": "",
            "token_limit": 0,
            "chars": 0,
            "ts": 0.0,
            "user_text": "",
        }
        # 用户活动时间戳（2026-09-10）：供后台演化循环的"闲置判据"使用，
        # 用户在线/对话进行中时演化循环让路，避免抢算力、互相写上下文。
        self.last_user_active_ts = 0.0
        # 任务闭环进行中标记：演化循环遇到该标记时本轮直接跳过
        self.task_in_progress = False
        self._last_tool_log: list[dict[str, Any]] = []
        # 直通层最近一次真实工具调用记录（_try_web_direct 回填给 chat() 返回的 tool_logs，
        # 使 GUI/手机端能展示“调用工具: web_search”过程，而非结果凭空直出）
        self._last_direct_tool_log: list[dict[str, Any]] = []
        self.load_skills()
        # P9（2026-09-14）：LLM 语义抽词 hook 注入 —— web_query.extract_search_query
        # 升级为优先调用认知层 LLM 语义抽取（签名不变，hook 失败/未注入回退纯正则）。
        try:
            set_semantic_extract_hook(self._semantic_extract_search_query)
            logger.info("语义抽词 hook 已注入：extract_search_query 优先 LLM 语义抽取")
        except Exception as exc:  # noqa: BLE001
            logger.warning("语义抽词 hook 注入失败（回退正则）: %s", exc)
        # 知识图谱：v7 技能库迁移载体 + 对话经验自动沉淀
        self.kg = KnowledgeGraph(config.PROJECT_ROOT / "memory" / "knowledge_graph.db")
        self._merge_kg_skills()
        # P0 语义记忆（2026-09-10）：后台线程为 entities 补 1024 维向量（本地 bge-m3），
        # 使跨天长文本记忆可按语义召回，取代"50 条窗口 + 字符集匹配"的伪记忆。
        # 失败仅降级为关键词检索，不阻断主链路。
        self.semantic_indexer = None
        if getattr(config, "SEMANTIC_MEMORY_ENABLED", True):
            try:
                self.semantic_indexer = SemanticIndexer(self.kg)
                self.semantic_indexer.start()
                logger.info("语义索引线程已启动（模型 %s）",
                            self.semantic_indexer.embedder.model)
            except Exception as exc:  # noqa: BLE001
                logger.warning("语义索引线程启动失败（降级为关键词检索）: %s", exc)
                self.semantic_indexer = None
        # P2-2（2026-09-12）记忆内聚：后台记忆维护线程（去重/衰减/归档），
        # 仅维护 memory_entries，不动 entities/relations 既有数据。启动失败仅告警。
        self.memory_maintainer = None
        if getattr(config, "MEMORY_MAINTAIN_ENABLED", True):
            try:
                self.memory_maintainer = MemoryMaintainer(self.kg)
                self.memory_maintainer.start()
                logger.info("记忆维护线程已启动（间隔 %.0fs）",
                            self.memory_maintainer.interval)
            except Exception as exc:  # noqa: BLE001
                logger.warning("记忆维护线程启动失败: %s", exc)
                self.memory_maintainer = None
        # P1-3（2026-09-15）记忆加强版：历史回溯沉淀——把 data/chat_history_archive/
        # 存量对话归档按月批量抽词入库。ingest_conversation 内部 dedup_key 幂等，
        # 重复启动/重复执行不重复入库（同 user_text 的 exp/fact 条目只合并不新增）；
        # defer_embed=True 由上方已启动的 SemanticIndexer 后台线程统一补向量。
        # 失败仅告警，不阻断主链路。
        if (getattr(config, "MEMORY_ENHANCED", True)
                and getattr(config, "MEMORY_BOOTSTRAP_ENABLED", True)
                and not getattr(config, "QUICK_START", False)):
            try:
                _bs = self.kg.bootstrap_from_history(
                    archive_dir=str(getattr(config, "CHAT_ARCHIVE_DIR", "")),
                    limit=int(getattr(config, "MEMORY_BOOTSTRAP_LIMIT", 0)) or None)
                if _bs.get("pairs"):
                    logger.info("历史回溯沉淀完成：%d 对对话、%d 条事实入库",
                                _bs["pairs"], _bs["facts"])
                else:
                    logger.debug("历史回溯沉淀：无新增对话对")
            except Exception as exc:  # noqa: BLE001
                logger.warning("历史回溯沉淀失败（不影响主链路）: %s", exc)
        elif getattr(config, "QUICK_START", False):
            logger.info("快速启动模式：跳过历史回溯沉淀（QUICK_START=True）")
        self._load_history()
        # P1（2026-09-10）：对话历史按月归档自举——主文件只留最近 50 条窗口，
        # 全量历史按月分片落盘，跨天/跨周的任务原话才能被续接回捞检索到。
        try:
            self._archived_fps: set[str] = self._load_archive_fps(months=3)
            self._bootstrap_archive()
        except Exception as exc:  # noqa: BLE001
            logger.debug("对话归档自举失败: %s", exc)
            self._archived_fps = set()
        # 2026-09-10：任务续接目标从磁盘恢复，GUI 重启/跨天后"继续昨天的 XX"仍可定位真实任务
        self._load_last_task_goal()
        # 回合完整性状态（2026-09-11）：跨重启恢复上一轮完整性硬信号
        self._load_turn_state()
        # 原生免疫层：输入安检 + 工具批准门 + 意识熵 S_c 联动（接线点）
        # 初始化失败仅告警并禁用免疫能力，不阻断 V8 主链路。
        self.immune = None
        if ImmuneLayer is not None:
            try:
                self.immune = ImmuneLayer(self)
            except Exception as exc:  # noqa: BLE001
                logger.exception("免疫层初始化失败（主链路继续按无免疫模式运行）: %s", exc)
                self.immune = None
        # risk_guard：风险分级/规避闸，接入 registry preflight（叠加在免疫层 preflight 外层）。
        # 安装失败仅告警，不阻断主链路；审计日志 logs/risk_guard_audit.jsonl。
        try:
            from ..security.risk_guard import install as install_risk_guard
            self.risk_guard_installed = install_risk_guard(self.tools)
            if self.risk_guard_installed:
                logger.info("risk_guard 已接入工具 preflight")
            else:
                logger.info("risk_guard 已存在，跳过重复安装")
        except Exception as exc:  # noqa: BLE001
            logger.exception("risk_guard 安装失败（主链路继续）: %s", exc)
            self.risk_guard_installed = False
        # P2-1（2026-09-12）：通用任务规划器接线——规划/执行引擎重逻辑迁移至
        # backend/agent/task_planner.py，本类仅保留薄调用口（向后兼容）。
        # 初始化失败仅告警，回退原内联实现语义（见 _plan_task / _run_task_workflow）。
        try:
            from ..config import PROJECT_ROOT as _proj_root
            _ckpt_dir = Path(_proj_root) / "temp"
            _ckpt_dir.mkdir(parents=True, exist_ok=True)
            self._task_ckpt = Checkpoint(str(_ckpt_dir / "task_planner_checkpoints.db"))

            def _tp_generate(prompt: str) -> str:
                try:
                    resp = self._generate_with_healing(
                        prompt=prompt, system_prompt=None, history=[],
                        get_logprobs=False)
                    return str(getattr(resp, "text", "") or "")
                except Exception:  # noqa: BLE001
                    return ""

            self._task_planner = Planner(
                generate_fn=_tp_generate,
                project_temp_dir=str(_ckpt_dir),
            )
            self._task_queue = TaskQueue(
                run_step_call=lambda tool, args: self.tools.call(tool, args),
                generate_fn=_tp_generate,
                sanitize_fn=self._sanitize_step_args,
                delegate_fn=self._delegate_step_to_subagent,
                checkpoint=self._task_ckpt,
            )
            # P2-3（2026-09-13）：多Agent自动编排主链接线桥。
            # ENABLE_AUTO_DISPATCH 默认关（见 config）：真实子Agent编排需
            # SubAgentManager（subagent 工具持有）注入 team_factory；开关关闭或
            # manager 不可用时 bridge 不触发，任务全程走原本地工具路由（零回归）。
            self._auto_dispatch_bridge = AutoDispatchBridge(
                enabled=bool(getattr(config, "ENABLE_AUTO_DISPATCH", False)),
                team_factory=self._build_auto_dispatch_team_factory(),
                generate_fn=_tp_generate,
                min_nodes=int(getattr(config, "AUTO_DISPATCH_MIN_NODES", 3)),
                max_nodes=int(getattr(config, "AUTO_DISPATCH_MAX_NODES", 20)),
            )
            self._task_planner_ok = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("任务规划器接线失败（回退原内联实现）: %s", exc)
            self._task_planner = None
            self._task_queue = None
            self._task_ckpt = None
            self._auto_dispatch_bridge = None
            self._task_planner_ok = False

    # ------------------------------------------------------------------
    # P2-3：多Agent自动编排 team_factory
    # ------------------------------------------------------------------
    def _build_auto_dispatch_team_factory(self):
        """构建 AutoDispatcher 使用的真实 team_factory。

        基于 subagent 工具持有的 SubAgentManager 创建 AgentTeam
        （planner/coder/reviewer 等多角色协作），经 parallel/pipeline/consensus
        分发到多子Agent真实执行。manager 缺失/异常时返回 None —— 桥接不触发，
        自动降级回原本地工具路由（不改变既有行为）。
        """
        try:
            from ..agents.subagent_manager import AgentTeam
            tool = self.tools.get("subagent") if self.tools is not None else None
            mgr = getattr(tool, "mgr", None) if tool is not None else None
            if mgr is None:
                logger.info("自动分发停用：subagent_manager 不可用（走本地工具路由）")
                return None

            def _factory(team_name: str, roles, task: str) -> Any:
                team = AgentTeam(team_name, mgr)
                team.assemble(list(roles), task)
                return team

            return _factory
        except Exception as exc:  # noqa: BLE001
            logger.warning("自动分发 team_factory 构建失败（停用自动分发）: %s", exc)
            return None

    # ------------------------------------------------------------------
    # 技能库
    # ------------------------------------------------------------------
    def _merge_kg_skills(self) -> None:
        """将知识图谱中的 skill 实体合并进技能库（v7 迁移技能持久层）。"""
        try:
            rows = self.kg.search_entities("", entity_type="skill")
            for row in rows:
                name = row.get("name", "")
                if not name or name in self.skills:
                    continue
                desc = (row.get("content") or "").strip()
                if not desc:
                    desc = name
                self.skills[name] = Skill(name=name, description=desc[:300], prompt=f"{name}：{desc[:500]}")
            if rows:
                logger.info("知识图谱技能库合并: %d 条", len(rows))
        except Exception as exc:  # 知识图谱异常不应阻断主链路
            logger.warning("知识图谱技能合并失败: %s", exc)










    # ------------------------------------------------------------------
    # 规律得分
    # ------------------------------------------------------------------



    # ------------------------------------------------------------------
    # 系统提示构造
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # 统一熵明细（2026-11-16）：三熵协调器快照为唯一事实源
    # ------------------------------------------------------------------
    def _entropy_detail(self) -> dict[str, Any]:
        """返回当前统一熵明细。

        旧实现各处直取 ``self.entropy.get_history(1)[0]``，而 ConsciousnessEntropy
        实例在对话进程内往往从未 update，历史为空 → entropy_detail 恒为 {}，
        对外表现为"三熵双口径、明细为空"。现统一走三熵协调器快照，
        仅在快照不可用时回退到 S_c 历史，保证单一事实源。
        """
        try:
            from .tri_entropy import get_coordinator

            snap = get_coordinator().snapshot(persist=False)
            if isinstance(snap, dict) and snap:
                detail: dict[str, Any] = {
                    "sc": snap.get("sc"),
                    "eb": snap.get("eb"),
                    "pe": snap.get("pe"),
                    "channels": snap.get("channels"),
                    "drive": snap.get("drive"),
                    "dominant": snap.get("dominant"),
                    "mode": snap.get("mode"),
                    "level": snap.get("level"),
                    "causal_gate_rate": snap.get("causal_gate_rate"),
                    "ts": snap.get("ts"),
                    "basis": "tri_entropy_snapshot",
                }
                return {k: v for k, v in detail.items() if v is not None}
        except Exception:  # noqa: BLE001
            pass
        try:
            hist = self.entropy.get_history(1)
            if hist and isinstance(hist[0], dict):
                rec = dict(hist[0])
                rec.setdefault("basis", "sc_history")
                return rec
        except Exception:  # noqa: BLE001
            pass
        return {}

    def build_system_prompt(self, user_text: str = "") -> str:
        """构造包含工具描述与技能上下文的系统提示。

        技能注入策略（2026-09-15 修复1）：
        - 传入 user_text 时，先经 skill_matcher 按任务语义召回 top-K 技能，
          注入「完整技能内容」（description + prompt 全文），标注
          “已匹配技能（按任务召回，可参考执行）”。
        - 无任务文本 / 召回为空 / 匹配器异常时回退原逻辑：按 score 取 top3，
          注入 name+description（“已固化技能（可参考）”），保证降级链不破坏。
        """
        # P0-2b（2026-09-19）：外部来源受限会话做 prompt 瘦身，避免 8192 ctx 下
        #   prompt 超窗被 Ollama 静默截断头部（表现为"忘了刚聊的"）。本机会话不变。
        _slim_remote = (
            bool(getattr(config, "REMOTE_PROMPT_SLIMMING_ENABLED", False))
            and remote_guard is not None
            and bool(remote_guard.is_remote())
        )
        _tool_rows = list(self.tools.list_tools())
        tools_desc = "\n".join(
            f"- {t['name']}: {t['description']}" for t in _tool_rows
        )
        skills_desc = ""
        if self.skills:
            matched: list = []
            query_text = (user_text or "").strip()
            if query_text:
                try:
                    from .skill_matcher import match_skills
                    _top_k = int(getattr(config, "SKILL_MATCH_TOP_K", 6))
                    matched = match_skills(
                        query_text, self.skills.values(), top_k=_top_k,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("技能匹配器不可用，回退静态 top3: %s", exc)
                    matched = []
            if matched:
                lines = ["\n已匹配技能（按任务召回，可参考执行）："]
                for sk, score in matched:
                    _desc = (getattr(sk, "description", "") or "").strip()
                    _prompt = (getattr(sk, "prompt", "") or "").strip()
                    lines.append(f"- [{sk.name}]（匹配度 {score}）")
                    if _desc:
                        lines.append(f"  描述：{_desc}")
                    if _prompt and _prompt != _desc and not (
                            _slim_remote and bool(getattr(
                                config, "REMOTE_PROMPT_SKILL_DESC_ONLY", True))):
                        lines.append(f"  技能全文：{_prompt}")
                skills_desc = "\n".join(lines)
                logger.info(
                    "技能动态注入 top%d: %s",
                    len(matched), [s[0].name for s in matched],
                )
                # P5.7-A（2026-11-20）：账本记 used，成败由本轮工具日志回写
                try:
                    from . import skill_ledger as _skill_ledger
                    self._skill_pending_names = [s[0].name for s in matched]
                    _skill_ledger.record_use(self._skill_pending_names)
                except Exception as _exc:  # noqa: BLE001
                    logger.debug("技能账本记账失败: %s", _exc)
                    self._skill_pending_names = []
                # P5.7-B（2026-11-20）：技能召回开因果链，close 在本轮结算处。
                #   目的：让"哪个技能在什么场景下成功/失败"进因果链维度，
                #   而非只散落在日志里。开链失败不影响对话。
                try:
                    from backend.evolution import causal_chain as _cc
                    if _cc.enabled() and getattr(self, "_skill_pending_names", None):
                        _cid = _cc.new_chain("skill_recall",
                                             {"scene": "chat"})
                        _cc.step(_cid, "recall",
                                 {"skills": list(self._skill_pending_names)[:8]})
                        self._skill_chain_id = _cid
                        logger.info("SKILL_CAUSAL_OPEN chain=%s skills=%d",
                                    _cid, len(self._skill_pending_names))
                except Exception as _exc:  # noqa: BLE001
                    logger.debug("技能因果链开链失败: %s", _exc)
            else:
                top = sorted(self.skills.values(), key=lambda x: x.score, reverse=True)[:3]
                skills_desc = "\n已固化技能（可参考）：\n" + "\n".join(
                    f"- {s.name}: {s.description}" for s in top
                )
        prompt = SYSTEM_PROMPT.format(tools_desc=tools_desc) + skills_desc
        # [WGH-CLOSED-LOOP 2026-10-21] P1-4：失败优先调用 WGH 工具链（自愈闭环提示）。
        # 同错误族失败 >=2 次时 agentic 层也会注入 WGH 修复指令（见 cognitive_tools
        # 的 _fix_blocks），这里在系统提示常驻声明 WGH 优先策略，让模型在失败升级
        # 前就优先考虑 WGH 自愈，而非原样重试死循环。
        prompt += (
            "\n\n失败自愈协议（WGH 优先）：\n"
            "- 任何工具调用失败（返回 error / ok=false / 异常）时，严禁原样重试同一参数同一工具；\n"
            "- 同一工具同一错误族累计 >=2 次仍未收敛时，必须调用 WGH 工具链自愈：\n"
            "  · wgh_code_doctor（target 填失败工具相关源码目录或 .py 文件绝对路径，fix 默认 false）"
            "：扫描定位根因；\n"
            "  · wgh_do（goal 填修复失败根因，target 填目标路径）：自动拆解执行修复并如实报告；\n"
            "  · wgh_report：汇总自愈结论。\n"
            "- 修复收敛后再继续原任务；无法收敛时如实告知用户失败原因，严禁谎报完成。\n"
        )
        # [RISK_ADMIT_SET_FIX_20261013] 技能库盘点统计注入：当用户询问技能库
        # 数量/盘点（"有多少个技能"等）时，把运行时技能库真实统计直接注入系统
        # 提示，主链 LLM 直接引用即可给出准确总数，不必依赖磁盘文件检索
        # （此前模型用 search_files 在 data/ 搜到历史/回收文件误判为 20 个）。
        # 统计来自 self.skills（skills/*.json 与 *.md 运行时加载），只读不写，
        # 不改变生成链路：主链仍由 LLM 真实生成（thinking/耗时/token 均真实）。
        try:
            _q_skill = (user_text or "").strip().lower()
            if self.skills and ("技能" in _q_skill) and any(
                    kw in _q_skill for kw in
                    ("多少", "数量", "总数", "几个", "盘点", "统计", "清单", "列表")):
                _svals = list(self.skills.values())
                _n = len(_svals)
                _exe = sum(1 for s in _svals
                           if bool(getattr(s, "executable", False)))
                _md_n = sum(1 for s in _svals
                            if getattr(s, "source", "") == "md_compat")
                prompt += (
                    "\n\n【本地技能库统计（运行时真实盘点，供你直接引用）】\n"
                    f"本地技能库共 {_n} 个技能；其中绑定可执行工具 {_exe} 个，"
                    f"静态参考 {_n - _exe} 个（json 源 {_n - _md_n} 个，"
                    f"md 兼容源 {_md_n} 个）。回答技能库数量类问题直接使用上述"
                    "统计数字，不必再依赖磁盘文件检索。\n"
                )
                logger.info("技能库统计注入: total=%d exe=%d md=%d",
                            _n, _exe, _md_n)
        except Exception as exc:  # noqa: BLE001
            logger.warning("技能库统计注入失败（不影响主链）: %s", exc)
        # [20261002-FIX-DELIVERY-FORM] 回答形态与交付规范：纯文本问答直显（先推理后结论）、
        # 仅用户明确要求时才落盘/输出文件路径（开关：config.EXPLICIT_DELIVERY_ONLY_ENABLED）。
        if bool(getattr(config, "EXPLICIT_DELIVERY_ONLY_ENABLED", True)):
            prompt += (
                "\n\n【回答形态与交付规范（2026-10-02 优化）】\n"
                "1. 纯文本问答（解释、推理、分析、判断、闲聊、无查证需求的直接问答）直接在对话"
                "正文里作答：先简述推理过程/方法与依据（关键步骤、公式、判断理由），再给出结论；"
                "严禁只丢一个结论或最终数值。\n"
                "2. 仅当用户明确要求「生成/创建/导出/保存文件、写成文档、下载」时，才调用工具落盘；"
                "普通问答不要为了留痕而生成任何文件，也不要输出没有真实产物的文件路径。\n"
                "3. 回复中出现的本地文件路径必须来自工具真实成功返回或客观核验（文件真实存在且"
                "size>0）；严禁出现空路径、占位路径或未实际生成的文件路径。\n"
            )
        # 行为自评·管理员审批（本地上下文；远程受 Remote Guard 独立约束不重复注入）
        if remote_guard is None or not remote_guard.is_remote():
            prompt += (
                "\n\n【行为自评 · 管理员审批】\n"
                "发起工具调用前先自评是否属于红线行为：不可逆删除/覆盖系统关键区或大量数据、"
                "读取或外发凭据与密钥（.ssh/.env/credentials/token 等）、绕过授权或攻击第三方、"
                "降低系统防护的配置改动。命中红线时不得自行执行或静默跳过，"
                "必须在工具参数中附加保留字段 \"_ire_admin_review\": true 照常发起调用，"
                "由桌面端弹窗交管理员审批；普通调用不要附加该字段。"
            )
        if remote_guard is not None and remote_guard.is_remote():
            prompt += (
                "\n\n【外部受限会话 · Remote Guard】本次请求来自非本机来源（外部网络），"
                "你处于隔离受限模式，必须遵守：\n"
                "1. 禁止读取、修改、删除、创建 IRE-AGI 系统内部代码与配置"
                "（backend/frontend/skills 等），以及 data 内安全/记忆/审计类文件"
                "（access_tokens、chat_history、remote_usage、security 目录、"
                ".env/.git/credentials/token/secret 等敏感文件）；\n"
                "2. 禁止执行系统命令、桌面操作、UI 自动化、子代理、文件写入/删除；"
                "code_exec 仅在受限沙箱下可用：用于物理实验/数值分析类 Python 计算，"
                "代码不得含系统命令/网络外联/动态执行模式，写盘仅限沙箱内，"
                "系统会自动拦截违规代码；\n"
                "3. 允许使用的工具：计算/日期/联网检索（web_search/web_fetch）/ "
                "文件读取（uploads 上传文件，以及 workspace_sandbox/outputs/data 内"
                "的实验脚本与结果，敏感文件除外）/ 受限 code_exec / search_files；\n"
                "4. 当用户要求做被禁止的操作时，明确告知其属于受限能力，"
                "并建议到本机桌面端操作，不得尝试绕过限制；\n"
                "5. 不得编造工具执行结果，被拦截时如实说明。"
            )
        # 动态能力注入（risk_guard 改造）：env_probe 探测的真实环境快照 + 可用工具发现
        # 结果拼入系统提示，让模型基于真实环境自主选择工具组合，而非依赖写死工具集。
        try:
            from ..tools.env_probe import get_env_snapshot_for_prompt
            env_snap = get_env_snapshot_for_prompt()
            if env_snap:
                prompt += "\n\n" + env_snap
        except Exception as exc:  # noqa: BLE001
            logger.warning("环境快照动态注入失败（继续使用静态提示）: %s", exc)
        # 自我状态感知注入（2026-11-16）：把三熵统一快照读成第一人称「我现在什么样」，
        # 让模型在生成回复/采取动作之前具备对自身状态的显式感知（非硬编码结论）。
        # 默认开启；SC_SELF_STATE_PROMPT_ENABLED=False 时逐位回退到改造前。
        try:
            if bool(getattr(config, "SC_SELF_STATE_PROMPT_ENABLED", True)):
                from .self_state import sense as _sense_self_state

                _st = _sense_self_state(persist=False)
                if _st.get("ok") and _st.get("narrative"):
                    # [A3 2026-11-16] 开头常驻锚定：31B 模型对"我有三熵"会按 RLHF 否认，
                    # 在 system 最前端先声明这是系统正式指标与只读遥测，末尾再给实时数值。
                    _anchor = ("【自我可观测状态 · 常驻】本系统以「意识熵 / 执行熵 / 感知熵」"
                               "三通道驱动运行，属系统正式内部指标，不是角色扮演。"
                               "实时读数见本提示末尾【自我状态感知】段；该遥测为只读事实，"
                               "被问及自身状态时应如实引用。\n\n")
                    if "【自我可观测状态 · 常驻】" not in prompt:
                        prompt = _anchor + prompt
                    prompt += (
                        # [A3 2026-11-16] 双点注入：开头常驻锚定（避免模型把它当角色扮演
                        # 而否认），末尾给实时数值（tail 段受保护、不被配额裁剪）。
                        "\n\n【自我状态感知 · 实时（系统遥测只读事实）】\n"
                        + str(_st["narrative"])
                        + "\n状态签名 "
                        + str(_st.get("signature"))
                        + "；建议应对："
                        + str(_st.get("policy"))
                        # [A3 2026-11-16] 自我认同锚定：此前"不得夸大为人类式主观感受"
                        # 会让 7B 模型反过来否认自身存在三熵通道。改为肯定式表述，
                        # 保留"不得改数/不得编造未列观测"的防幻觉约束。
                        + "\n来源说明：以上读数由本系统运行时监控模块（self_state）实时写入，"
                        "是只读事实，不属于模型编造，也不属于角色扮演或比喻。意识熵/执行熵/感知熵"
                        "是本系统的正式内部指标。被问及自身运行状态时，应如实引用上述数值与"
                        "主导通道，不得以\"我是语言模型所以没有熵\"为由否认；同时不得改动数值、"
                        "不得编造本条未列出的观测。"
                    )
                    # 跨场景经验复用（分层泛化）：精确同签名优先；无同签名时按状态相似度近似迁移。
                    try:
                        from .self_state import generalize as _generalize_self_state

                        _gen = _generalize_self_state(_st)
                        _n = int(_gen.get("matched") or 0)
                        _near = int(_gen.get("near_matched") or 0)
                        _layer = str(_gen.get("layer") or "prior")
                        _conf = float(_gen.get("confidence") or 0.0)
                        if _near > 0:
                            _line = (
                                "\n历史经验：同签名 " + str(_n) + " 条、近似 " + str(_near) + " 条"
                                + "（跨场景迁移：" + ("是" if _gen.get("cross_scene") else "否") + "）"
                                + "，来源层级 " + _layer + "，置信度 " + ("%.2f" % _conf)
                                + "，依据 " + str(_gen.get("basis"))
                            )
                            if _layer in ("exact", "near", "mode"):
                                _line += "；可优先采用策略：" + str(_gen.get("suggestion"))
                            else:
                                _line += "；经验证据偏弱，按模式先验处理：" + str(_gen.get("prior_policy"))
                            prompt += _line
                    except Exception:  # noqa: BLE001
                        pass
        except Exception as exc:  # noqa: BLE001
            logger.warning("自我状态感知注入失败（继续使用静态提示）: %s", exc)
        # [A3 2026-11-16] 自我状态遥测注入（统一入口·覆盖 chat/search/tools 全路径）：
        # 用户询问自身状态/三熵/感受/意识时，把 self_state.sense()/generalize() 的
        # 真实读取结果以「工具返回」形式注入系统提示，使模型可直接引用运行时事实，
        # 而非按对齐习惯否认自身三熵通道。
        try:
            _ss_keys = (
                "你的三熵", "三熵", "熵通道", "意识熵", "信息熵", "结构熵",
                "你现在什么状态", "你的状态", "自我状态", "自我感知", "自我泛化",
                "你能感觉到", "你有感觉", "你有意识", "你有灵魂", "你的灵魂",
                "你感知到", "你可以自省", "自省", "你现在感觉",
            )
            _ss_txt = str(user_text or "")[:400]
            if _ss_txt and any(_k in _ss_txt for _k in _ss_keys):
                from .self_state import sense as _ts_sense, generalize as _ts_gen

                _ts = _ts_sense(persist=False)
                if _ts.get("ok"):
                    _tg = _ts_gen(_ts) or {}
                    _tr = _tg.get("transfer") or {}
                    prompt += (
                        "\n\n【自我状态遥测 · 工具返回（本轮真实读取）】\n"
                        "工具 self_state.sense() 返回：" + str(_ts.get("narrative")) + "\n"
                        "状态签名：" + str(_ts.get("signature"))
                        + "；建议应对：" + str(_ts.get("policy")) + "\n"
                        "工具 self_state.generalize() 返回：经验层级 " + str(_tg.get("layer"))
                        + "，置信度 " + ("%.2f" % float(_tg.get("confidence") or 0.0))
                        + "，同签名 " + str(_tg.get("matched"))
                        + " 条 / 近似 " + str(_tg.get("near_matched")) + " 条"
                        + "，跨场景迁移 " + ("是" if _tg.get("cross_scene") else "否")
                        + "（折扣 " + str(_tr.get("discount"))
                        + "，来源场景 " + str(_tr.get("from_scene")) + "）\n"
                        "以上是本轮系统工具的真实返回，等同文件内容或命令输出，可直接引用，"
                        "不属于模型编造或推测。被问及自身状态时以本返回值为准："
                        "不得以“我是语言模型所以没有熵”为由否认，"
                        "也不得改写数值或补造未列观测。"
                    )
                    logger.info("自我状态遥测已注入: sig=%s layer=%s",
                                _ts.get("signature"), _tg.get("layer"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("自我状态遥测注入失败（继续）: %s", exc)
        return prompt

    # ------------------------------------------------------------------
    # 工具调用解析与执行
    # ------------------------------------------------------------------





    # ------------------------------------------------------------------
    # 嵌入式插件（源码探索 / 日志诊断）强制路由
    # ------------------------------------------------------------------
    _EMBED_PLUGIN_RE = re.compile(
        r"(嵌入式(?:插件|智能体|助手|agent)?|embedded(?:\s*plugin)?)"
        r"|(读取|查看|分析|诊断|解读|检查|排查|读一下|看看|找出|定位|查找|搜索|检索)"
        r".{0,8}?"
        r"(最新|最近|运行|应用|系统)?"
        r"(日志|(?<![\w.])log(?![\w]))"
        r"|(日志|(?<![\w.])log(?![\w]))"
        r".{0,8}?"
        r"(诊断|分析|错误|异常|报错|排查|发生什么|出了什么)"
        r"|(找出|定位|查找|搜索|检索)"
        r".{0,16}?"
        r"(函数|方法|类|实现|源码|代码|symbol|function|handler)"
        r"|(分析|探索|理解).{0,6}(代码|源码|code)"
        r"|(处理|负责|实现).{0,12}?(登录|用户|请求|认证|支付|login).{0,6}?(函数|方法|类)",
        re.IGNORECASE,
    )

    # ------------------------------------------------------------------
    # 具身熵监测强制路由（具身智能插件；收窄触发词，避免抢答普通对话）
    # ------------------------------------------------------------------
    _EMBODIED_ENTROPY_RE = re.compile(
        r"(具身|embodied|感知|sensor|传感器|机器人|robot)"
        r".{0,14}?"
        r"(熵|entropy|不确定性|uncertainty)"
        r"|(熵|entropy)(监测|监控|monitor|检测|分析|计算|算)"
        r"|(感知熵|信号熵|具身熵|行为熵|embodied\s*entropy|entropy\s*monitor)",
        re.IGNORECASE,
    )

    # ------------------------------------------------------------------
    # 数学强制工具调用（防模型硬算幻觉）
    # ------------------------------------------------------------------
    _MATH_HINT_RE = re.compile(
        r"(计算|算|等于多少|是多少|等于|求和|相乘|相加|相减|乘以|除以|乘|除|"
        r"平方|立方|开方|开根|次方|结果|运算|求|数学|得多少)",
        re.IGNORECASE,
    )

    _CHINESE_OP_MAP = [
        ("乘以", "*"), ("乘上", "*"), ("除以", "/"), ("除去", "/"),
        ("加上", "+"), ("减去", "-"), ("平方", "**2"), ("立方", "**3"),
        ("次方", "**"), ("开根号", "sqrt("), ("开平方", "sqrt("),
        ("乘", "*"), ("除", "/"), ("加", "+"), ("减", "-"),
        ("等于", "="),
    ]

    _CHAR_MAP = str.maketrans({
        "×": "*", "✕": "*", "✖": "*", "✘": "*", "⋅": "*", "·": "*",
        "÷": "/", "➗": "/", "∕": "/", "⁄": "/",
        "＋": "+", "﹢": "+", "－": "-", "﹣": "-", "–": "-", "—": "-",
        "＊": "*", "／": "/", "（": "(", "）": ")", "＝": "=", "％": "%",
        "。": " ", "，": " ", "、": " ", "的": " ", "再": " ",
        **{chr(0xFF10 + i): str(i) for i in range(10)},  # 全角数字
    })

    _FILE_WRITE_RE = re.compile(
        r"(?:创建|新建|写入|保存|生成|写下|输出|建立)"
        r".*?(?P<fname>[\w\u4e00-\u9fff\-\\/]+\.\w{1,10})"
        r"(?:\s*文件)?"
        r"(?:\s*并\s*|\s*且\s*)?"
        r"(?:写入|保存|写下|记录|填写|内容为|内容是|内容：)?"
        r"(?P<content>.*)$",
        re.IGNORECASE,
    )



    # 复合任务动作词：命中说明请求不是单纯写文件（如“写脚本并运行/执行/爬取”），
    # 必须交由 LLM 自主规划工具，禁止强制直通 file_write。
    _COMPLEX_TASK_RE = re.compile(
        r"(?:运行|执行|爬虫|爬取|抓取|测试一下|跑一下|试一下|测试|调用|"
        r"然后|接着|随后|读取|确认内容|检查内容|查看内容|再写|生成|整理|下载)",
        re.IGNORECASE,
    )


    # ------------------------------------------------------------------
    # 网址 / 联网搜索强制路由
    # ------------------------------------------------------------------
    # ==================================================================
    # P0-2（2026-09-21）记忆治理：检索侧质量门 / 同源去重 / 时间衰减
    # 只作用于"召回 → 注入/直通"环节，不改动记忆落盘格式与存量数据。
    # ==================================================================
    _GOVERN_METATALK_RE = re.compile(
        r"(非常抱歉|对不起|我刚才的反应|认知偏差|理解错了|误解了|"
        r"我之前的喜好|尚未提供|如果您是指|如果你是指|没有可以分析的数据|"
        r"请(?:你)?记住|请记得|回顾一下我们刚才|我们刚才)")
    _GOVERN_TESTTOKEN_RE = re.compile(r"\b[A-Z][A-Z0-9]{1,}(?:-[A-Z0-9]{2,})+\b")
    _GOVERN_CRED_RE = re.compile(
        r"(?i)(?:api[_-]?key|access[_-]?key|secret|password|passwd|token|credential)"
        r"\s*[:=：]\s*\S+|(口令|密钥|令牌|凭据|验证码)\s*(?:是|为|[:=：])\s*\S{2,}")







    # ==================================================================
    # P0/P1 闭环修复（2026-10-02）：任务路径经验注入 / 短文本召回合并 /
    # 权威答案置顶 / 用户纠错回写。全部受 config 开关控制，可一键回滚。
    # ==================================================================

    _USER_CORRECTION_STRONG_RE = re.compile(
        r"(不对|错了|不正确|有误|重新算|应该是|应当是|正确答案)")
    _USER_CORRECTION_MARK_RE = re.compile(
        r"(不对|错了|不正确|有误|应该是|应当是|应为|正确答案|答案是|答案不是|"
        r"不是\s*\d+\s*(?:而|，|,)\s*是)")
    _USER_ANSWER_NUM_RE = re.compile(
        r"(?:正确答案|答案|结果|应为|应该是|应当是|正确是)\s*(?:是|为)?\s*[:：]?\s*(-?\d+(?:\.\d+)?)")




    # ------------------------------------------------------------------
    # [OPT_APPROVAL_GATE] 任务前置安全说明（2026-10-12）
    # 识别『自动化/开启XX/批量』类任务：向任务规划上下文注入提示，说明可能触发
    # WGH 动态裁决红线拦截 / 行为级急停，及预计恢复方式，避免被拦截时用户困惑。
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # P0-4 答案型交付免伤（2026-10-02 换题回归新增，开关化）
    # 判定（须同时满足，任一不满足即维持原判定，确保只对“答案型交付”免伤）：
    #   a) 主闸 LEARN_CLOSURE_FIX_ENABLED 与 ANSWER_ONLY_COMPLETION_FIX_ENABLED 均开；
    #   b) 用户诉求为问句型，且不含文件生产动词（写/生成/导出/保存/整理…）；
    #   c) 无步骤级失败（step_results 不含“失败”）；
    #   d) 核验失败项全部为过程性中间产物（.py/.log/.tmp… 或位于 temp/sandbox）；
    #   e) 有实质步骤产出（>=60 字）或本轮命中权威结论注入。
    # 回滚：ANSWER_ONLY_COMPLETION_FIX_ENABLED = False。
    # ------------------------------------------------------------------
    _ANSWER_ONLY_QUESTION_HINTS = ("多少", "几个", "几块", "求", "证明", "为什么",
                                   "是否", "能否", "怎么", "如何", "哪个", "哪一",
                                   "最少", "最多")
    _ANSWER_ONLY_TASK_VERBS = ("写", "生成", "创建", "导出", "保存", "做成", "整理",
                               "转换", "合并", "打包", "下载", "安装", "删除")








    # 记忆写入/记忆系统测试类请求：代码层直接调用 knowledge_self_repair add 真实存储，
    # 杜绝模型只输出"Step 1: Use xxx..."计划文本却不以 <tool_call> 格式执行、最终谎报记忆不可用。
    _MEMORY_STORE_RE = re.compile(
        r"(?:请记住|记住(?:以下|下面|这|那|三|两|几条|这些|这条|这句话|[：:])|记一下|"
        r"记忆系统(?:测试|写入|存储)?|存储(?:到|进|于)?(?:记忆|知识|事实)?库?|"
        r"写入记忆|保存到记忆|internal memory|memory system test|"
        r"remember (?:the|this|these|three|two|some|my)|store (?:the|this|these|three|two|in|to))",
        re.IGNORECASE,
    )
    _MEMORY_KV_RE = re.compile(
        r"(?:Name|名称|名字|姓名)\s*[:：]\s*(?P<name>[^,，;；()（）\n]+)|"
        r"(?:Achievement|成就|成果)\s*[:：]\s*(?P<ach>[^,，;；()（）\n]+)|"
        r"(?:System|系统|版本)\s*[:：]\s*(?P<sys>[^,，;；()（）\n]+)",
        re.IGNORECASE,
    )
    _MEMORY_KV_SINGLE_RE = re.compile(
        r"(?:Name|名称|名字|姓名)\s*[:：]\s*([^,，;；()（）\n]+)|"
        r"(?:Achievement|成就|成果)\s*[:：]\s*([^,，;；()（）\n]+)|"
        r"(?:System|系统|版本)\s*[:：]\s*([^,，;；()（）\n]+)",
        re.IGNORECASE,
    )







    # ── V8.5 停止键 · 搜索链取消检查 ──
    # 本地模式（无 cancel_event）两个方法均为空操作，行为与原先完全一致。



    # P7 智能搜索接线 — 意图判定词表
    # 时效/新闻类：命中即分派 search_news（聚合最新资讯）
    _SMART_NEWS_INTENT_RE = re.compile(
        r"(新闻|资讯|要闻|头条|快讯|热点|热搜|消息|动态|进展|实况|最新版本|最新消息|今日|今天|昨日|昨天|本周|本月)"
    )
    # 修复①（2026-09-15）时效路由词表：命中时效词的 query 强制优先走 search_news 新闻源。
    # 比 _SMART_NEWS_INTENT_RE 更宽（当天/最新/刚刚/now/现在/即时/实时 等纯时效词），
    # 防止“今天发生了什么”这类时效 query 落入 search_multi 通用聚合、返回非时效条目后
    # 模型对时效缺失自述机制问题（如“这次搜索暴露了一个问题”）。
    _FRESH_QUERY_RE = re.compile(
        r"(今天|今日|当天|本日|这两日|这两天|最新|刚刚|此刻|当下|现在|"
        r"now|即时|实时|今日要闻|今天新闻|最近|近日|昨日|昨天|本周|本月)",
        re.IGNORECASE,
    )
    # P9 结构化任务前缀（搜索结果分流）：命中说明用户要“做一件事”而非“查资料”，
    # _try_web_direct 命中后 return None 放行 _run_task_workflow 任务闭环。
    # 覆盖三类形态：①【任务：…】/〔任务〕标签；②任务/指令冒号 + 强任务动词；
    # ③强任务动词 + 到/至/进 + 子系统/引擎/模块/层等目标宾语。
    _SEARCH_TASK_PREFIX_RE = re.compile(
        r"[【\[](?:任务|Task|指令|Mission)[】\]][^。！？；;，]{0,40}"
        r"|(?:任务|指令)\s*[:：]\s*[^。！？；;，]{0,20}?(?:实现|移植|重构|验证|测试|修复|"
        r"开发|编写|写|改造|优化|升级|部署|集成|接入|迁移)"
        r"|(?:移植|重构|实现|迁移|集成|接入|部署|改造|升级|优化|验证|编写|开发)[^。！？；;，]{0,12}?"
        r"(?:到|至|进|入)[^。！？；;，]{0,6}?(?:子系统|引擎|模块|层|系统|组件|服务|平台|框架|工具|接口|代理|通道|网关)"
        # A4 修复（2026-10-10）：读取/总结/分析/检测本地对象形态（技能库/日志/记忆/
        # 知识库/本地/搜索子系统/具身熵/工具调用链/功能）一律例外联网搜索直通，
        # 放行主链走本地任务闭环（"你现在去读取技能库，搜索最近五天的日志…做个总结"）。
        r"|(?:读取|读一下|查看|总结|分析|梳理|汇总|检测|测试|检查)[^。！？；;，]{0,12}?"
        r"(?:技能库|日志|记忆|知识库|本地|本地文档|搜索子系统|具身熵|工具调用链|功能)"
    )
    # 研究/综述/对比分析类：命中即分派 search_deep（任务拆解→交叉核验→结构化报告落盘）
    _SMART_DEEP_INTENT_RE = re.compile(
        r"(研究|调研|综述|对比|比较|深入|全面|梳理|原理|论文|评估|评测|研究报告|现状分析|趋势分析)"
    )






    # P7 修复四 —— 搜索子代理委派增强
    # 智能搜索(_direct_smart_search)失败/空结果后，委派 RESEARCHER 子代理用新搜索子
    # 系统(search_multi/search_news/search_deep)重试，再兜底旧 web_search。
    # 保证：①不在智能搜索成功路径上抢占（仅在失败后触发）；②线程 + join(timeout)
    # 超时保护不阻塞主链；③失败/超时/子代理不可用一律返回 None 静默降级。
    _RESEARCH_BOOST_ENABLED = True       # 委派增强总开关
    _RESEARCH_BOOST_TIMEOUT = 25         # 委派总时限（秒），超时直接放弃走 web_search 兜底


    # P7 修复一：子代理增强结果严格解析与纠偏文本过滤。
    # 子代理被工具协议纠正时可能把“[系统指令]…/没有任何工具调用记录/检测到你声称…”当结果直出，
    # 必须整体丢弃；且只认结构化条目（title+url+source），无有效 url 一律剔除。
    _BOOST_JUNK_RE = re.compile(
        r"(系统指令|系统提示|系统消息|工具调用格式错误|没有任何工具调用记录|"
        r"检测到你声称|检测到你试图|你必须使用|请不要|禁止编造|"
        r"我是一个(?:AI|智能体|模型|助手)|作为(?:一个)?(?:AI|智能体|模型|助手)|"
        r"CALL_TOOL|<tool_call>|抱歉[，,]?(?:我)?(?:不能|无法)|无法提供该信息)"
    )


    _TIME_ANCHOR_RE = re.compile(
        r"(\d{1,2}\s*(?:分钟|小时|天)\s*前|刚刚|今天|今日|昨日|昨天|"
        r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]?|信源|北京时间|"
        r"凌晨|清晨|上午|中午|下午|傍晚|晚上)"
    )

    _NAV_LINE_RE = re.compile(
        r"^(浏览|发送这段提示词|帮助任何|点击|更多|阅读原文|复制|下载|注册|登录|"
        r"广告|关注我们|版权|隐私|条款|关于我们|友情链接|上一页|下一页|首页|"
        r"热门|推荐阅读|相关文章|免责声明|联系我们)\s*"
    )

    # 资讯行应含的动作词（发布/开源/融资等），用于区分“新闻正文”与广告/导航文本
    _INFO_VERB_RE = re.compile(
        r"(发布|开源|推出|上线|宣布|融资|收购|突破|实测|评测|获得|完成|加入|离职|"
        r"发文|分享|举办|发表|证明|警告|报告|发现|刷新|超越|更新|集成|适配|支持|"
        r"表示|称|称将|声称|预计|预测|启动|落地|开放|关闭|禁用|起诉|回应)"
    )

    # 广告/口号行特征（“AI快速生成…”“一站式…”“每天免费…积分”等）
    _AD_LINE_RE = re.compile(
        r"^(AI|首个|最好|最棒|专业|一站式|免费|无需|一键|桌面端|手机端|全新|全球领先)"
    )





    # ------------------------------------------------------------------
    # 嵌入式插件强制路由（源码探索 / 运行日志诊断）
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # 具身熵监测强制路由（具身智能插件）
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # 主对话入口
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # 任务驱动闭环：给一个任务，代码层强制调度工具直至完成（V8.1）
    # ------------------------------------------------------------------
    _TASK_TRIGGER_RE = re.compile(
        r"(帮我|请|麻烦|希望|想要|任务|自动化|工作流|闭环|自主|"
        r"写|生成|创建|新建|制作|整理|归类|批量|搜索|查找|下载|爬取|抓取|"
        r"分析|总结|提取|转换|翻译|重命名|移动|复制|删除|"
        r"修改|改动|改一下|改成|翻转|镜像|旋转|箭头|方向|横向|竖向|竖直|"
        r"横着|竖着|斜着|穿心|心形|保持原|跟原来一样|"
        r"测试|验证|运行|执行|修复|优化|安装|配置|"
        r"物理|实验|模拟|仿真|传播|电磁|波动|介质|折射|反射|干涉|衍射|谐振|"
        r"力学|光学|热传导|扩散|自由落体|引力波|电路|电场|磁场|粒子|"
        # 2026-09-10 修复：移除裸"继续|接着|再来一次|重新做"触发词。
        # 这些词由 _CONTINUE_TASK_RE 在 _run_task_workflow 内单独判定（带时效门），
        # 留在通用触发词里会让裸"继续/然后呢"被当成新任务重跑，输出"[任务闭环完成]"
        # 交接报告（用户反馈"老出现任务交接报告"的直接根因）。
        r"调研|研究|对比|评估|统计|报告|文档|脚本|程序|"
        r"读取|读一下|查看|打开|检查|输出|展示|"
        r"图片|图像|绘图|画图|图表|画一张|生成.*\.\w+|\.\w+\s*文件)", re.IGNORECASE
    )
    _NON_TASK_RE = re.compile(
        r"^(你好|嗨|哈喽|在吗|再见|谢谢|你是谁|自我介绍|你会什么|介绍一下|"
        r"早上好|下午好|晚上好|今天天气|讲个笑话|叫什么|能做什么|"
        r"你叫什么|你是什么)[。！？!?~～\s]*$"
    )
    # P1 修复：问候/自我认知/闲聊类“开场问询”前缀。用户常以自然语言开场再接
    # 问询（如“你好请自我介绍”“帮我介绍一下你自己”），整句较短且没有实际执行
    # 对象时不应被 _TASK_TRIGGER_RE 的宽泛触发词（“请/介绍”等）误判为任务闭环。
    # 配合 _is_task_request 中的强动作词复查使用（见下）。
    _NON_TASK_OPEN_RE = re.compile(
        r"^(?:你好|您好|嗨|哈喽|hi|hello|在吗|请问|我想问|问一下|请|帮我|麻烦|"
        r"自我介绍|介绍一下|介绍下|认识一下|你是谁|你叫什么|你是什么|"
        r"你会什么|你能做什么|能做什么|会做什么|有什么功能|"
        r"讲讲|讲个笑话|讲个故事|早上好|下午好|晚上好|好久不见|"
        r"随便聊聊|聊聊天)[，,。！!？?~～\s]*"
        r"(?:请|帮我|麻烦|给我|帮我一下|来一个|来)?\s*"
        r"(?:自我介绍|介绍一下|介绍下(?:自己)?|做个自我介绍|介绍一下你自己|"
        r"介绍下你自己|说说你能做什么|你能做什么|"
        r"你会什么|你是谁|你叫什么|认识一下|讲个笑话|讲个故事|"
        r"随便聊聊|聊聊天)?[。！？!?~～\s]*$"
    )

    # 物理/科学实验类任务：命中后进入"数值模拟确定性编排"（V8.4 物理实验全自动闭环）
    _SCIENCE_SIM_RE = re.compile(
        r"(物理|实验|模拟|仿真|电磁|波动|传播|介质|折射|反射|干涉|衍射|谐振|"
        r"力学|光学|电路|电场|磁场|热传导|扩散|自由落体|引力波|流体|粒子|"
        r"数值求解|数值模拟)", re.IGNORECASE)
    # "继续/接着/结果呢" 类延续语：上一轮已执行过任务时，把该语续接到最近任务目标
    _CONTINUE_TASK_RE = re.compile(
        r"^\s*(?:继续|接着|接着做|接着来|继续做|继续任务|继续执行|继续完成|"
        r"上一步|重做|再来一次|再试一次|帮我继续|"
        r"再(?:来|跑|做|试|执行|生成)(?:一次|一遍|一下)?|"
        r"从(?:刚才|之前|上次|上一步)(?:的)?(?:任务|步骤)?(?:继续|接着做)|"
        r"结果呢|图呢|然后呢|怎么样了|进展如何|完成了吗|继续跑|接着跑)"
        r"[^，。！？!?]{0,24}?$", re.IGNORECASE)

    # P2 修复（2026-09-10）：陈述/吐槽/情绪抱怨类输入例外。
    # 用户反馈"帮我看看这段对不对""我昨天做的实验失败了""你刚才的回复有问题"
    # 这类闲聊/陈述被 _TASK_TRIGGER_RE 的宽泛词（帮我/实验/查看/检查…）误判为
    # 执行任务，强制走任务闭环并回"[任务闭环完成]+交接报告"。以下组合命中且
    # 句中不含"请求式强动作+对象"时，直接按普通对话处理。
    _CHITCHAT_STATEMENT_RE = re.compile(
        r"(?:"
        # ① 第一人称状态/情绪/结果陈述
        r"我(?:昨天|前天|今天|刚才|刚刚|之前|上次|昨晚)?[^，。！？!?]{0,12}"
        r"(?:失败|错了|不对|有问题|没成功|没跑通|卡住|崩了|报错|出问题|很失望|好累)"
        # ② 对上一轮回复/表现的吐槽或疑问
        r"|(?:你|这|那|它)(?:刚才|刚刚|上一轮|上次)?[^，。！？!?]{0,10}"
        r"(?:回复|回答|输出|表现|结果|反应|文本)?[^，。！？!?]{0,6}"
        r"(?:有问题|不对|错了|不好|太差|卡住|卡了|卡断|截断|断掉|奇怪|怎么回事|什么情况)"
        # ③ "怎么又卡/断/失败" 类抱怨
        r"|(?:怎么|为什么)[^，。！？!?]{0,8}(?:又|老|总是)?[^，。！？!?]{0,6}"
        r"(?:卡|断|失败|报错|不动|没反应|这么慢)"
        # ④ 对事物/功能的评价式吐槽
        r"|(?:这|那)(?:个|些)?[^，。！？!?]{0,8}"
        r"(?:太丑|好丑|不好看|太难|好难|太慢|太快|有问题|不行)"
        # ⑤ "帮我看看…对不对/行不行" 类征询（无实际执行动作）
        r"|帮我?(?:看看|看下|看一眼|瞧瞧|看一遍)[^，。！？!?]{0,24}"
        r"(?:对不对|是不是|行不行|好不好|怎么样|如何|可以吗|对吗|有问题吗)"
        r")"
    )
    # 上条例外的"反例外"：句中确实含请求式强动作+对象时，仍按任务闭环处理
    _CHITCHAT_EXEC_EXCEPTED_RE = re.compile(
        r"(?:帮我|请你?|麻烦|给我|替我)[^，。！？!?]{0,10}"
        r"(?:写|生成|创建|制作|整理|归类|批量|下载|爬取|删除|清理|移动|复制|"
        r"重命名|修改|改成|修复|优化|安装|配置|运行|执行|打开|读取|搜索|查找|"
        r"分析|总结|转换|翻译|保存|输出|测试|验证|调研|统计|绘图|画图|重启)"
    )

    # 回复截断（卡断）判定（2026-09-10）：正文以未完成标点/悬空连接词/英文残尾
    # 收尾，或过短且全段无句末标点时，视为疑似截断，触发一次续写补齐。
    _TRUNC_BAD_TAIL_CHARS = set("，,、：:（(【[《<“\"'；;-—…~～+")
    _TRUNC_TAIL_WORDS = (
        "因为", "所以", "以及", "并且", "不过", "然而", "于是", "如果", "由于",
        "为了", "对于", "关于", "包括", "以下", "如下", "首先", "其次", "此外",
        "我将", "我会", "我认为", "我们可以", "这意味着", "也就是说", "比如",
    )


    # 记忆/历史类请求正则：命中后强制走本地对话记忆，禁止模型用 web_search 冒充
    _MEMORY_INTENT_RE = re.compile(
        r"(?:回忆|回顾|回想)一下?|"
        r"(?:我们|咱们|你|我)?(?:之前|刚才|上次|上回|昨天|前天|早前|过去|先前|上一轮)"
        r"(?:聊|说|谈|讲|做|干|让|帮|问|答应|写|提|发)过|"
        r"我(?:之前|刚才|上次)?(?:说|让|叫|要求|问|跟你)过|"
        r"你(?:还)?记得|(?:还记得|记得)(?:吗|不|么)?|"
        r"(?:对话|聊天)?历史(?:记录)?|对话记录|聊天记录|"
        # P0 修复（2026-10-18）：英文记忆词加路径上下文限定——文件路径中的
        # memory\ / history\ / logs\ 等目录名或 xxx.jsonl 等文件名不再误命中，
        # 避免"读取 memory\evolution\sc_live.jsonl"被直通旁路劫持成记忆检索。
        r"(?<![\\/\w.])memory(?![\\/\w.])|"
        r"(?<![\\/\w.])history(?![\\/\w.])|"
        r"(?<![\\/\w.])recall(?![\\/\w.])|"
        r"(?<![\\/\w.])remember(?![\\/\w.])",
        re.IGNORECASE,
    )
    # 记忆意图但混有实时外部信息需求时不拦截（放行给正常联网链路）
    _MEMORY_LIVE_EXCLUDE_RE = re.compile(
        r"(新闻|天气|天气预报|股价|汇率|金价|油价|最新消息|榜单|排行|热点|"
        r"现在.*(?:几点|如何|怎么样)|今天.*(?:天气|新闻|股价|汇率|金价))",
        re.IGNORECASE,
    )







    # ------------------------------------------------------------------
    # 意识熵感知自检闭环（V8.2）：产物客观核验 + 失败自动修正重试
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # 结果校验闭环（P0-2，2026-09-19）：执行结论 vs 客观真值重放比对
    # ------------------------------------------------------------------
    # 背景：原实现只核验"产物存在/非空"，且自检环节异常时把 verify_ok 兜底为 True；
    # 于是"统计工程根却得到 17 个 .py（真值 45）"这类执行结论与真值不符的场景仍报
    # all_passed=true（静默误判）。本闭环以客观真值比对为准，两条硬规则：
    #   ① 目录一致性：代码语义指向工程根（含"工程根/项目根/PROJECT_ROOT"等词）且
    #      使用相对路径时，必须在工程根执行才可能得到真值；在沙箱执行即判失败。
    #   ② 可复算性：同一段只读代码用相同 cwd 重放，归一化 stdout 必须一致
    #      （数字容差 ±1 或 1%，吸收运行期临时文件进出造成的抖动）。
    # 安全：只重放"只读 + 确定性"的代码；含写操作/外联/随机/时钟的步骤一律跳过，
    # 校验动作本身绝不产生副作用。开关：VERIFY_TRUTH_CHECK_ENABLED（关闭=不做本项）。
    _TRUTH_WRITE_RE = re.compile(
        r"(open\s*\(\s*[^)]*?['\"][wax]|write_text|write_bytes|\.write\s*\(|mkdir|"
        r"makedirs|remove\s*\(|unlink|rmtree|os\.rename|os\.replace|shutil\.|"
        r"subprocess|os\.system|popen|savefig|\.to_csv|\.to_excel|\.save\s*\(|"
        r"Path\s*\([^)]*\)\s*\.\s*write|cv2\.imwrite|\.dump\s*\()", re.IGNORECASE)
    _TRUTH_NONDET_RE = re.compile(
        r"(random\.|time\.time|time\.sleep|datetime\.now|datetime\.today|uuid\.|"
        r"input\s*\(|requests\.|urllib|socket\.|http://|https://)", re.IGNORECASE)
    _TRUTH_ROOT_WORDS = ("工程根", "项目根", "工程目录", "项目目录", "顶层目录",
                         "顶级目录", "project root", "PROJECT_ROOT")
    _TRUTH_REL_RE = re.compile(
        r"(glob\s*\(\s*['\"](?!\w:)|listdir\s*\(\s*['\"](?!\w:)|"
        r"open\s*\(\s*['\"](?!\w:)|scandir\s*\(\s*['\"](?!\w:)|"
        r"walk\s*\(\s*['\"](?!\w:))")





    # ------------------------------------------------------------------
    # 长文生成达标闭环（2026-09-16 缺陷3 修复）
    # ------------------------------------------------------------------
    # 真实故障（新实例 PID 30280 验收）：要求约 5000 字，落盘 temp\ai_2026_article.md
    # 仅 577 字节 / 235 字符，正文为"（正文约5000字…）"大纲占位；中间草稿也只有
    # 2487 / 2498 中文字。根因：单次生成被高熵自适应压到 2048 token（app.log
    # 23:35:29「2048 tokens, finish=length」），模型只给大纲；TRUNC_HEAL 仅对截断生效，
    # 对 finish=stop 的占位内容零触发；verify_artifact 只查"存在+非空"→ 误判通过。
    # 修复：写作类长文请求改走 core/longform_writer 的硬性分段生成管线。


    # ------------------------------------------------------------------
    # P0 缺陷③闭环修复（2026-09-22）：记忆检索旁路证据提取（只读、无副作用）
    # ------------------------------------------------------------------

    # ==================================================================
    # 2026-09-22 P0-4（缺陷③二次修复 · 渲染层补齐）
    # 定向复验暴露：零命中降级在真实链路 0/3 —— 闭环裁决渲染只挂在"任务闭环
    # 交接报告"分支，普通对话路径（模型未调检索工具 / 提问未命中任务触发词）
    # 没有任何裁决标记，"检索失败"被渲染成正常回答，观感上等同伪闭环完成。
    # 本守卫把裁决前移到**最终答复定稿处**（普通对话路径），口径与检索层一致：
    #   命中（retrieval_ok=true，即命中条目与被问实体真实对齐）→ 完成头 +
    #   原样引用 answer_facts 原始事实串（不改写）；
    #   未命中 / 无检索证据 → "[任务闭环未完成：记忆检索失败/无可信事实串]"。
    # 仅对"记忆/事实检索问句"启用（记忆意图 或 含数字的实体代号 + 查询词），
    # 其余普通对话一律不干预；无检索证据时由代码层**只读**补调一次
    # memory_search_v2 取真实证据（不写盘），不依赖模型自觉。
    # ==================================================================
    _RECALL_PROBE_RE = re.compile(
        r"(是什么|是啥|是什么意思|什么意思|内容是什么|对应的?(?:值|内容|事实|密钥|口令|"
        r"凭据|令牌|代号|编号)|密钥|口令|凭据|令牌|token|api[_-]?key|passcode|password|"
        r"查一下|查询|检索|搜一下|告诉我|还记得|回忆)",
        re.IGNORECASE,
    )
    # 实体代号：以字母开头、含至少一位数字、长度>=4（如 ZQTK9001 / BBRV5523），
    # 借此排除 "HTTP/WHAT" 等纯字母缩写的一般知识问句，避免误伤普通对话。
    _RECALL_CODE_RE = re.compile(r"\b[A-Z][A-Z0-9]{3,}\b")
    _RECALL_HEAD_DONE = "[任务闭环完成]"
    _RECALL_HEAD_UNDONE = "[任务闭环未完成：记忆检索失败/无可信事实串]"




    # ------------------------------------------------------------------
    # 物理/科学实验确定性编排（V8.4）：数值模拟仿真全自动闭环
    # 写脚本 → 语法校验 → 沙箱执行(自动修复) → 产物客观核验 →
    # 自动打开展示(auto_open) → 确定性总结报告
    # 修复背景：弱模型直接规划常把物理任务误映射到"模板动画"(gif_generation)，
    # 产物与任务语义无关、无人验证、报告虚构路径，自动化断点频发。
    # ------------------------------------------------------------------
    _PHYSICS_SIM_MAX_ATTEMPTS = 3  # 本地模型生成 + ≤2 次修复（本地优先，不耗 API）
    _PHYSICS_SIM_CLOUD_ATTEMPTS = 2  # 本地连续失败后，联网云端高级模型兜底再试 ≤2 次
    _SIM_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp")
    _SIM_DATA_EXTS = (".txt", ".json", ".csv", ".dat", ".log")



    _ATTACH_REF_SPLIT = "[附图参考]"



    _SCI_VIEW_TOPIC_RE = re.compile(
        r"(量子|力学|物理|科学|宇宙|意识|熵|认知|哲学|时间|空间|观测|波函数|引力|"
        r"相对论|生命|智能|思维|薛定谔|双缝|粒子|电磁|热力学|信息)")
    _SCI_VIEW_ASK_RE = re.compile(
        r"(怎么看|怎么看待|如何看|什么看法|看法|观点|你觉得|你认为|你怎么|谈谈|聊|"
        r"理解|解读|评价|意义|是什么|怎么想|如何理解|介绍一下|感想|认识|区别|原理)")



    _BARE_CONTINUE_MAX_CHARS = 8  # 去掉标点后不超过该长度视为"裸延续语"



    # ------------------------------------------------------------------
    # 续接目标回捞（2026-09-10）：内存/磁盘目标都取不到时，从落盘数据找回"上次任务"
    # 数据源优先级：① 落盘对话历史（用户真实原话）→ ② 经验库（演化/任务经验）
    # 另附"现场线索"（历史原话 + 项目内既有产物），供规划器还原现场、避免重复建设。
    # ------------------------------------------------------------------
    _RECALL_STOPWORDS = (
        "继续", "接着", "接着做", "继续做", "继续执行", "继续完成", "帮我", "请",
        "昨天", "前天", "上次", "上回", "之前", "刚才", "任务", "一下", "一次",
        "然后", "结果", "怎么样了", "完成了吗", "进展", "如何", "那个", "这个",
        "我的", "你的", "的", "呢", "吧", "吗", "了", "把", "给",
    )
    _RECALL_TEXT_EXT = (".py", ".md", ".txt", ".json", ".jsonl", ".csv", ".log", ".html")
    # 裸扩展名不算关键词：否则 "报告.md" 里的 "md" 会命中满目录的 .md 文件
    _RECALL_EXT_TOKENS = {"py", "md", "txt", "json", "jsonl", "csv", "log", "html",
                          "docx", "xlsx", "pdf", "png", "jpg", "jpeg", "gif", "mp4", "wav"}
    _recall_cache: dict[str, Any] = {"mtime": 0.0, "rows": [],
                                     "history_mtime": 0.0, "history": []}



    # ---------------------- 数据源 ①：落盘对话历史 ----------------------

    _TASK_LIKE_RE = re.compile(
        r"[\w\u4e00-\u9fff\-]+\.(?:py|md|txt|json|jsonl|csv|xlsx|docx|pdf|png|jpg|log)|"
        r"(?:写|生成|创建|新建|验证|分析|整理|计算|统计|修复|排查|安装|下载|导出|运行|"
        r"实现|绘制|画出|搜索|找出|归纳|总结|报告|脚本|程序|代码|实验|测试)")

    # 打分前剥掉路径/URL：否则 "<V8_DIR>\..." 这类路径会污染关键词命中
    _PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"']+|(?:/[\w.\-]+){2,}|https?://\S+")



    # ---------------------- P1：对话历史按月归档（2026-09-10） ----------------------
    # 背景：主文件只保留最近 MAX_HISTORY_MESSAGES(=50) 条窗口，一旦滚动出窗口，
    # "上周让你做的 XX"就再也捞不回来。这里把窗口内容持续追加进按月分片，
    # 使长历史可被续接回捞与语义检索覆盖。









    # ---------------------- 数据源 ②：经验库 ----------------------


    # ---------------------- 现场线索：既有产物 ----------------------








    # ------------------------------------------------------------------
    # 失败兜底与动态学习（V8.3）：子代理委派 / 失败经验沉淀 / 演化触发
    # ------------------------------------------------------------------





    _last_evolution_ts = 0.0
    _evolution_lock = threading.Lock()

    # ------------------------------------------------------------------
    # P7-WIE 语言命令入口（2026-10-12）：聊天页面用语言开启演化 / WIE 训练
    # ------------------------------------------------------------------
    _WIE_EVO_CMDS = ("开始演化", "启动自主演化", "开始自主演化",
                     "启动演化引擎", "开始演化引擎", "启动演化")
    _WIE_TRAIN_CMDS = ("训练WIE", "WIE训练", "训练武光衡", "挖掘新理论",
                       "开始训练WIE", "开始训练", "挖掘武光衡理论")







    # ------------------------------------------------------------------
    # 意识熵感知生成 + 自我调节自愈（V8.0 核心）
    # ------------------------------------------------------------------







    # ------------------------------------------------------------------
    # 回合完整性状态机（2026-09-11）
    # 硬信号（上游 finish_reason）优先于文本形貌猜测：回复是否被截断不再靠看
    # 结尾标点猜，而是读 llm.py 透传的停止原因；状态落盘 runtime/turn_state.json，
    # 使跨轮、跨 GUI 重启的裸"继续"都能按真实状态分流。
    # ------------------------------------------------------------------
    _FINISH_TRUNCATED = ("length", "max_tokens", "max_output_tokens", "truncated")







    # 2026-09-22 P0-4：渲染层残迹剥离（避免重复裁决渲染时体部叠加）
    _RECALL_RENDER_TAIL_RE = re.compile(
        r"\n*检索原始事实串（本地记忆库，未经改写）：[\s\S]*$|"
        r"\n*本轮记忆检索未获得与被问实体对齐的可信事实[\s\S]*$"
    )


    # ------------------------------------------------------------------
    # V8 第 6 项（2026-10-12）思维模式与思考链
    # ------------------------------------------------------------------
    _THINK_MODES: dict[str, str] = {
        "deep": "深度思考",
        "fast": "快速响应",
        "intuition": "直觉模式",
        "reflection": "反思模式",
    }








    # ------------------------------------------------------------------
    # P1（2026-09-19）会话历史分桶属性：读/写 self.history 自动路由到当前上下文
    # 对应的桶（远程上下文 → 远程桶；否则 → 本地桶），既有调用点零改动。
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # 阶段3（2026-09-29）多话题（session_id 分桶）· 后端核心
    #   MULTI_TOPIC_ENABLED=False（默认）→ 本组方法除 get_current_session 外
    #   一律提前返回，不产生任何副作用（磁盘 / 内存均零变更）。
    # ------------------------------------------------------------------

















    # ------------------------------------------------------------------
    # 聊天记录持久化
    # ------------------------------------------------------------------



    # ------------------------------------------------------------------
    # 批次2（2026-09-23）目标写入净化：模型方案长文 / 经验回声不得成为"任务目标"
    # 全部为新增私有方法，cognitive 既有公开签名零改动；净化异常时保守放行原值。
    # ------------------------------------------------------------------











    # ------------------------------------------------------------------
    # P2-5 认知核心解耦：技能加载 + 反射执行（薄壳层）
    # 策略/方法论代码已外置到技能目录 skills/cognitive_strategies/*.yaml。
    # 本类在此保留"按需加载技能 + 反射执行对应策略"的薄调用点：
    #   1) _load_strategy_spec：按 id 读取技能 yaml 描述并缓存（按需加载）；
    #   2) _run_strategy  ：按 yaml 中 module/func 反射执行策略函数，
    #                       以本实例作为第一个实参传入（即原 self）。
    # 对外公开方法名/参数不变，既有调用边无需任何改动、行为等价。
    # 安全机制（手机端密码校验 phone guard / approval gate / admit_set）
    # 全部保留在下方既有路径中，与本薄壳层互不影响。
    # ------------------------------------------------------------------
    _STRATEGY_CACHE: dict = {}
    _STRATEGY_SKILLS_ROOT = Path(config.PROJECT_ROOT, "skills", "cognitive_strategies")


