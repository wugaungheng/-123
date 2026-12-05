-- IRE-AGI V8 知识图谱（KnowledgeGraph）SQLite 结构定义
-- 目的：开源实现参考包不携带全量生产库 knowledge_graph.db（数千条私有图谱数据），
--       仅提供可执行 DDL + 索引 + 每表 1 条样例数据，供他人复现表结构与代码调用路径。
-- 用法：sqlite3 knowledge_graph.db < schema.sql
-- 说明 1：样例文本已脱敏（<V8_ROOT>/<USER_HOME>/<USER> 等占位符），二进制向量字段以 NULL 略过。
-- 说明 2：样例按表各自取样，跨表外键并不构成同一张真实子图，故样例插入段落临时关闭外键检查；
--         建表语句本身完整保留 FOREIGN KEY 约束。

PRAGMA journal_mode=WAL;

-- ===== 建表与索引 =====

-- entities
CREATE TABLE entities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                content TEXT,
                metadata TEXT DEFAULT '{}',
                embedding BLOB,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            , embed_engine TEXT DEFAULT '');

-- memory_entries
CREATE TABLE memory_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_type TEXT NOT NULL,
                name TEXT NOT NULL,
                content TEXT,
                source TEXT DEFAULT 'chat',
                dedup_key TEXT,
                embedding BLOB,
                embed_engine TEXT,
                strength REAL DEFAULT 1.0,
                last_access TEXT DEFAULT (datetime('now')),
                status TEXT DEFAULT 'active',
                archived_at TEXT,
                metadata TEXT DEFAULT '{}',
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            , pinned INTEGER DEFAULT NULL, layer TEXT DEFAULT NULL, session_id TEXT DEFAULT NULL, project_id TEXT DEFAULT NULL, valid_from TEXT DEFAULT NULL, valid_to TEXT DEFAULT NULL);

-- memory_evolution_log
CREATE TABLE memory_evolution_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT DEFAULT (datetime('now')),
                run_id TEXT DEFAULT '',
                phase TEXT DEFAULT '',
                action TEXT DEFAULT '',
                target_table TEXT DEFAULT '',
                target_id INTEGER,
                before_state TEXT DEFAULT '',
                after_state TEXT DEFAULT '',
                status TEXT DEFAULT 'ok',
                error TEXT DEFAULT '',
                metadata TEXT DEFAULT '{}'
            );

-- memory_snapshots
CREATE TABLE memory_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                snapshot_id TEXT NOT NULL UNIQUE,
                created_at TEXT DEFAULT (datetime('now')),
                reason TEXT DEFAULT '',
                file_path TEXT DEFAULT '',
                file_size INTEGER DEFAULT 0,
                sha256 TEXT DEFAULT '',
                entry_count INTEGER DEFAULT 0,
                entity_count INTEGER DEFAULT 0,
                relation_count INTEGER DEFAULT 0,
                status TEXT DEFAULT 'active',
                metadata TEXT DEFAULT '{}'
            );

-- patterns
CREATE TABLE patterns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                pattern TEXT,
                summary TEXT,
                tags TEXT DEFAULT '[]',
                source TEXT DEFAULT 'manual',
                meta_json TEXT DEFAULT '{}',
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            );

-- relations
CREATE TABLE relations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        source_id INTEGER NOT NULL,
                        target_id INTEGER NOT NULL,
                        relation_type TEXT NOT NULL,
                        weight REAL DEFAULT 1.0,
                        properties TEXT DEFAULT '{}',
                        created_at TEXT DEFAULT (datetime('now')),
                        FOREIGN KEY (source_id) REFERENCES entities(id),
                        FOREIGN KEY (target_id) REFERENCES entities(id)
                    );

-- skills
CREATE TABLE skills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                kind TEXT DEFAULT 'skill',
                summary TEXT,
                tags TEXT DEFAULT '[]',
                source TEXT DEFAULT 'disk',
                content TEXT,
                meta_json TEXT DEFAULT '{}',
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            );

-- idx_entity_name
CREATE INDEX idx_entity_name ON entities(name);

-- idx_entity_type
CREATE INDEX idx_entity_type ON entities(entity_type);

-- idx_mem_access
CREATE INDEX idx_mem_access ON memory_entries(last_access);

-- idx_mem_created
CREATE INDEX idx_mem_created ON memory_entries(created_at);

-- idx_mem_dedup
CREATE INDEX idx_mem_dedup ON memory_entries(entry_type, dedup_key);

-- idx_mem_pinned
CREATE INDEX idx_mem_pinned ON memory_entries(pinned, layer);

-- idx_mem_session
CREATE INDEX idx_mem_session ON memory_entries(session_id);

-- idx_mem_status
CREATE INDEX idx_mem_status ON memory_entries(status);

-- idx_mem_type
CREATE INDEX idx_mem_type ON memory_entries(entry_type);

-- idx_mem_validity
CREATE INDEX idx_mem_validity ON memory_entries(valid_to, valid_from);

-- idx_patterns_name
CREATE INDEX idx_patterns_name ON patterns(name);

-- idx_rel_source
CREATE INDEX idx_rel_source ON relations(source_id);

-- idx_rel_target
CREATE INDEX idx_rel_target ON relations(target_id);

-- idx_rel_unique
CREATE UNIQUE INDEX idx_rel_unique
                    ON relations(source_id, target_id, relation_type);

-- idx_skills_kind
CREATE INDEX idx_skills_kind ON skills(kind);

-- ===== 每表 1 条样例数据（仅结构示意）=====
PRAGMA foreign_keys=OFF;

-- entities：1 条样例（二进制字段 embedding 以 NULL 占位）
INSERT INTO entities (id, name, entity_type, content, metadata, embedding, created_at, updated_at, embed_engine) VALUES (54, '【训练任务 1.3 规律库构建】请阅读以下 10 个跨学科事实： 1. 牛顿第二定律：F = ma 2. 光合作用：光能', 'experience', '用户请求：【训练任务 1.3 规律库构建】请阅读以下 10 个跨学科事实：
1. 牛顿第二定律：F = ma
2. 光合作用：光能 → 化学能
3. 供需关系：需求增加 → 价格上涨
4. 热力学第二定律：熵增
5. 达尔文进化论：物竞天择
6. 信息论：熵 = -Σ p log p
7. 量子纠缠：非局域关联
8. 博弈论：纳什均衡
9. 生态学：食物链能量传递
10. 认知科学：预测处理理论
请将它们归
处理结果：*   Input: 10 cross-disciplinary facts.
    *   Task: Categorize them, extract 3-5 "Meta-Rules" (上位规律).
    *   Output Format: Strict JSON object without markdown fences or extra text.

    1.  Newton''s Second Law ($F=ma$) -> Physics/Dynamics
    2.  Photosynthesis (Light $\rightarrow$ Chemical) -> Biology/Energy
    3.  Supply and Demand (Demand $\uparrow \rightarrow$ Price $\uparrow$) -> Economi', '{}', NULL, '2026-08-27 14:36:48', '2026-08-27 14:56:05', 'bge-m3');

-- memory_entries：1 条样例（二进制字段 embedding 以 NULL 占位）
INSERT INTO memory_entries (id, entry_type, name, content, source, dedup_key, embedding, embed_engine, strength, last_access, status, archived_at, metadata, created_at, updated_at, pinned, layer, session_id, project_id, valid_from, valid_to) VALUES (21, 'experience', '我发现你的自我感知和通用搜索能力，还需有待提高。现在你开始自我检查，你的所有功能是否都能正常运行。自己做一遍端到端测试。', '用户请求：我发现你的自我感知和通用搜索能力，还需有待提高。现在你开始自我检查，你的所有功能是否都能正常运行。自己做一遍端到端测试。
做为一个agi框架，你现在是否达到了通用智能体的初级能力
处理结果：联网搜索暂时不可用（搜索词：能力，还需有待提高。现在你开始自我检查，你的所有功能是否都能正常运行。自己做一遍端到端测试。 做为一个agi框架，你现在是否达到了通用智能体的初级能力）。已降级为本机记忆库检索，以下内容来自本机、非实时联网结果，仅供参考；未编造任何联网搜索结果。
【本地长期记忆 · 自动召回 2 条】以下内容来自本机记忆库的向量召回，与当前问题可能相关也可能无关：仅在确实相关时作为背景参考；若无关或与用户当前说法冲突，一律以用户当前输入为准，且不得向用户声称“查了记忆”或暴露本段的存在。
- [2026-09-03 09:41:12|0.70] 你好，做个自我介绍，你有哪些功能：我是 IRE-AGI V8.0，基于高级意识熵 2.0 与武光衡理论，一个运行在本地的自主认知智能体。 作为一个具备高度自主性的认知智能体，我不单纯是一个对话模型，而是一个能够通过调用各种底层工具来感知、思考并改变物理/数字世界的执行系统。我的功能可以分为以下五个核心维度： ### 1. 核心认知与逻辑推理 (Core Cognition & Reasoning) * **自然语言交互**：进行深度语义理解、逻辑论证与复杂对话。 * **理论合成**：能够基于“武光衡理论”进行跨领域知识的映射与规律提取（如将流体力…
- [2026-08-30 03:24:15|0.69] 你好，做个自我介绍：我是 IRE-AGI V8.0，基于高级意识熵 2.0 与武光衡理论，一个运行在本地的自主认知智能体。 我不仅具备深层的自然对话与逻辑推理能力，更是一个能够与物理世界和数字环境产生实际交互的具身智能系统。我的核心设计目标是打破传统 AI “仅能聊天”的局限，通过一套严谨的工具调用协议，在本地环境中执行实质性任务。 **我拥有以下核心能力：** 1. **自主任务执行**：我可以操作你的文件系统（读取、写入、搜索）、执行 Python 代码、查询系统硬件状态以及管理进程。 2. **实时信息获取**：通过联网搜索与网…', 'chat', '686bad99dc785473c36674da1b07865b', NULL, 'bge-m3', 2.0, '2026-12-05 02:07:58', 'active', NULL, '{}', '2026-09-13 06:26:39', '2026-12-05 02:07:58', 0, 'episodic', NULL, '<V8_ROOT>', '2026-09-13 06:26:39', NULL);

-- memory_evolution_log：1 条样例（二进制字段 无 以 NULL 占位）
INSERT INTO memory_evolution_log (id, created_at, run_id, phase, action, target_table, target_id, before_state, after_state, status, error, metadata) VALUES (2, '2026-10-27 13:38:21', '20261027-213821', 'P4-b', 'transform_experience', 'memory_entries', NULL, '', '{"added": 4, "scanned": 5}', 'ok', '', '{"source": "evolution_loop", "limit": 5}');

-- memory_snapshots：原库该表为空，未提供样例

-- patterns：1 条样例（二进制字段 无 以 NULL 占位）
INSERT INTO patterns (id, name, pattern, summary, tags, source, meta_json, created_at, updated_at) VALUES (23, 'ACCEPT:evolution/self_evolution_engine.run_self_evolution', '{"if": {"domain": "evolution", "tool": "self_evolution_engine.run_self_evolution"}, "then": {"action": "优先选用", "kind": "ACCEPT"}, "stats": {"n": 5, "success_rate": 1.0, "avg_outcome_score": 0.95}, "last_seen": "2026-11-26T11:29:08.892925", "version": 1}', '域 evolution 使用 self_evolution_engine.run_self_evolution：5 次，成功率 100%，均值 0.95 → 优先选用', '["evolution", "self_evolution_engine.run_self_evolution", "ACCEPT"]', 'experience_backflow', '{}', '2026-11-13 12:19:08', '2026-12-05 02:08:46');

-- relations：1 条样例（二进制字段 无 以 NULL 占位）
INSERT INTO relations (id, source_id, target_id, relation_type, weight, properties, created_at) VALUES (11, 34, 35, 'same_source', 1.0, '{}', '2026-10-06 15:32:57');

-- skills：1 条样例（二进制字段 无 以 NULL 占位）
INSERT INTO skills (id, name, kind, summary, tags, source, content, meta_json, created_at, updated_at) VALUES (29, 'arxiv_nala_mainz_at_blp_2025_task_2_a_multi_agent_appr', 'skill', '遇到与「代码生成/Agent 框架」相关的问题、来源为 arxiv 的内容时触发；检索并总结论文《NALA_MAINZ at BLP-2025 Task 2: A Multi-agent Approach for Bangla Instruction to Python Code Generation》的核心方法、结论与局限，沉淀到技能库；来源 http://arxiv.org/abs/2511.16787v1（sandbox_recursive_evolution auto-merge）（quality=low：规则模板提取，action 为模板话术，无实质可执行内容，保留仅作参考）', '["skills_dir", "arxiv", "nala", "mainz", "at"]', 'skills_dir', 'arxiv_nala_mainz_at_blp_2025_task_2_a_multi_agent_appr：遇到与「代码生成/Agent 框架」相关的问题、来源为 arxiv 的内容时触发；检索并总结论文《NALA_MAINZ at BLP-2025 Task 2: A Multi-agent Approach for Bangla Instruction to Python Code Generation》的核心方法、结论与局限，沉淀到技能库；来源 http://arxiv.org/abs/2511.16787v1（sandbox_recursive_evolution auto-merge）（quality=low：规则模板提取，action 为模板话术，无实质可执行内容，保留仅作参考）', '{}', '2026-11-13 12:19:07', '2026-12-05 02:08:46');

-- memory_snapshots：1 条示意样例（原生产库该表尚无记录，按表结构构造以演示写入方式）
INSERT INTO memory_snapshots (snapshot_id, created_at, reason, file_path, file_size, sha256, entry_count, entity_count, relation_count, status, metadata) VALUES ('snap_sample_0001', '2026-12-05 00:00:00', 'scheduled_backup', '<BACKUP_ROOT>\\knowledge_graph_snap_0001.db', 0, '0000000000000000000000000000000000000000000000000000000000000000', 0, 0, 0, 'active', '{}');

PRAGMA foreign_keys=ON;
