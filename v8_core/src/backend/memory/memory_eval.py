# -*- coding: utf-8 -*-
"""IRE-AGI V8 · P5 记忆评测基线（LongMemEval 30 题 + 话题连续性 20 题）。

P5.1 评测加固（2026-09-20）
-------------------------
- 默认题集升级为 **LongMemEval 45 题 + 话题连续性 40 题**（全部基于库内真实条目
  构造，带 ``difficulty`` 分层 easy/medium/hard；见 config 的 P5.1 段）。
- 开关 ``MEMORY_EVAL_HARDENED_SET_ENABLED``：False 时回落 30/20 旧题集，
  分数与加固前一致，可比对（报告 ``set.variant`` 标注 hardened/baseline）。
- 报告新增 ``by_difficulty`` 分层统计（含 Hit@k 与拒答正确率分开统计），
  用于暴露"满分无区分度"问题。
- 配套 ``eval_set_verify.py``：机器化核验"应命中题答案真实存在 / 拒答题答案无
  泄漏"，防止出题放水。

设计红线
--------
1. 只读评测：内部用 ``sqlite3.backup`` 把生产库复制到系统临时目录，全部检索只
   作用于副本，生产库零写入；可反复运行、结果可复现（同库同码同分）。
2. 开关化：``MEMORY_EVAL_ENABLED=False`` 时 ``run_eval`` 直接返回
   ``{"enabled": False}``，不触碰任何检索链路（可一键关闭）。
3. 兼容性：不修改、不依赖 ``KnowledgeGraph`` 任何公开方法签名变化；只调用既有的
   ``search_semantic`` / ``search_entities``，关键词通道走独立只读 SQL 连接。
4. 离线可用：语义通道用本地 Ollama 嵌入（bge-m3），不依赖任何付费 API。
   Ollama 不可用时自动降级为纯关键词通道，并在报告中标注 ``semantic_available``。

CLI
---
    python -m backend.memory.memory_eval                 # 默认写到 eval/reports/
    python -m backend.memory.memory_eval --out <目录>
"""
import argparse
import datetime as dt
import gc
import json
import logging
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
__all__ = ["check_db_health", "run_eval", "render_md", "main"]

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

logger = logging.getLogger(__name__)

_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(_HERE))
EVAL_DIR = os.path.join(_HERE, "eval")
LONGMEM_FILE = os.path.join(EVAL_DIR, "longmemeval_30.jsonl")
CONTINUITY_FILE = os.path.join(EVAL_DIR, "continuity_20.jsonl")
DEFAULT_DB = os.path.join(ROOT, "memory", "knowledge_graph.db")


def _cfg(key, default):
    try:
        from backend import config
        return getattr(config, key, default)
    except Exception:  # noqa: BLE001
        return default


def _cfg_any(keys, default):
    """按候选键名依次取值（兼容同义命名，老配置缺失时回落默认值）。"""
    try:
        from backend import config
    except Exception:  # noqa: BLE001
        return default
    for k in keys:
        v = getattr(config, k, None)
        if v is not None:
            return v
    return default


def _load_jsonl(path):
    rows = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _resolve_sets(ev_dir=None):
    """解析本次评测使用的题集（P5.1 加固开关，向后兼容）。

    返回 ``(longmem_path, continuity_path, variant, meta)``：
      - 加固开关 True 且两个加固题集文件都存在 → longmemeval_45 / continuity_40，
        ``variant="hardened"``；
      - 否则回落 longmemeval_30 / continuity_20，``variant="baseline"``
        （与加固前行为完全一致，旧基线分数可直接比较）。
    代码层默认 False：配置文件缺失或开关被删时行为不变（一键回滚）。
    """
    ev = ev_dir or EVAL_DIR
    hardened = bool(_cfg("MEMORY_EVAL_HARDENED_SET_ENABLED", False))
    lm_name = str(_cfg("MEMORY_EVAL_LONGMEM_SET_HARDENED",
                       "longmemeval_45.jsonl") or "longmemeval_45.jsonl")
    ct_name = str(_cfg("MEMORY_EVAL_CONTINUITY_SET_HARDENED",
                       "continuity_40.jsonl") or "continuity_40.jsonl")
    lm = os.path.join(ev, os.path.basename(lm_name))
    ct = os.path.join(ev, os.path.basename(ct_name))
    if hardened and os.path.exists(lm) and os.path.exists(ct):
        return lm, ct, "hardened", {"longmemeval": os.path.basename(lm),
                                    "continuity": os.path.basename(ct)}
    return (LONGMEM_FILE, CONTINUITY_FILE, "baseline",
            {"longmemeval": os.path.basename(LONGMEM_FILE),
             "continuity": os.path.basename(CONTINUITY_FILE)})


_DIFF_ORDER = ["easy", "medium", "hard", "unspecified"]


def _diff_rate(d: dict) -> dict:
    """难度分层统计的派生比率（Hit@k 只看应命中题；拒答单独统计）。"""
    out = dict(d)
    out["rate"] = round(d["hit"] / d["total"], 4) if d.get("total") else 0.0
    out["hit_at_k"] = (round(d["hit_at_k"] / d["should_hit"], 4)
                       if d.get("should_hit") else 0.0)
    out["abstention_acc"] = (round(d["abstain_ok"] / d["abstain_total"], 4)
                             if d.get("abstain_total") else 0.0)
    return out


def _sort_diffs(diffs: dict) -> dict:
    return {k: _diff_rate(v) for k, v in
            sorted(diffs.items(),
                   key=lambda x: _DIFF_ORDER.index(x[0])
                   if x[0] in _DIFF_ORDER else len(_DIFF_ORDER))}


def _copy_db(src, dst):
    """用 sqlite3.backup 做一致性副本（不占用源库写锁，生产库零污染）。"""
    src_conn = sqlite3.connect("file:%s?mode=ro" % src.replace("\\", "/"), uri=True)
    dst_conn = sqlite3.connect(dst)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    return dst


def _clear_readonly(path):
    """递归清除只读属性：Windows 下只读属性会让 shutil.rmtree 直接失败。"""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    is_dir = stat.S_ISDIR(st.st_mode)
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    if not is_dir:
        return False
    for root_dir, dirs, files in os.walk(path):
        for name in files + dirs:
            try:
                os.chmod(os.path.join(root_dir, name), stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
    return True


def _close_kg(kg):
    """彻底释放 KnowledgeGraph 持有的 sqlite 连接与 -wal/-shm 句柄。

    KnowledgeGraph 未实现 close()，原代码 kg.close() 抛 AttributeError 后被
    except 静默吞掉，WAL 连接一直持有评测副本的 -wal/-shm 句柄，Windows 下
    目录删除必然静默失败，导致 %TEMP%\ire_eval_* 无限累积。
    先尝试官方 close()，再兜底关闭内部连接并做 WAL checkpoint。
    """
    if kg is None:
        return
    closer = getattr(kg, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[memory_eval] kg.close() 失败: %s: %s",
                           type(exc).__name__, exc)
    conn = getattr(kg, "_conn", None)
    if conn is None:
        return
    try:
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:  # noqa: BLE001
            pass
        conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[memory_eval] 关闭 KnowledgeGraph 连接失败: %s: %s",
                       type(exc).__name__, exc)
    try:
        kg._conn = None
    except Exception:  # noqa: BLE001
        pass


def _safe_rmtree(path, attempts=5, base_delay=0.2):
    """安全删除临时目录：清只读属性 + gc.collect + 递增间隔重试。

    失败时写 warning 日志并返回 False，绝不静默吞异常；返回值不写入 report，
    保持既有报告结构不变。
    """
    if not path or not os.path.exists(path):
        return True
    last_err = None
    for idx in range(1, attempts + 1):
        try:
            shutil.rmtree(path)
            return True
        except FileNotFoundError:
            return True
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            logger.warning("[memory_eval] 删除临时目录第 %d/%d 次失败: %s | %s: %s",
                           idx, attempts, path, type(exc).__name__, exc)
            _clear_readonly(path)
            gc.collect()
            time.sleep(base_delay * idx)
    if not os.path.exists(path):
        return True
    residual = []
    for root_dir, _dirs, files in os.walk(path):
        for name in files:
            residual.append(os.path.join(root_dir, name))
    logger.warning("[memory_eval] 临时目录清理失败(已重试 %d 次): %s | 最后错误: %s: %s | 残留文件: %s",
                   attempts, path, type(last_err).__name__, last_err, residual[:5])
    return False


def _kw_hits(conn, terms, limit=3):
    """关键词通道：纯 SQL LIKE（零嵌入开销），返回带 created_at 的候选。"""
    out = []
    for t in terms:
        pat = "%" + str(t) + "%"
        try:
            rows = conn.execute(
                "SELECT id, name, content, created_at FROM memory_entries "
                "WHERE content LIKE ? OR name LIKE ? ORDER BY id DESC LIMIT ?",
                (pat, pat, limit)).fetchall()
        except Exception:  # noqa: BLE001
            rows = []
        for r in rows:
            out.append({"source": "memory", "id": int(r[0]), "name": r[1] or "",
                        "content": r[2] or "", "created_at": r[3] or "", "score": 0.60})
        try:
            rows = conn.execute(
                "SELECT id, name, content FROM entities "
                "WHERE content LIKE ? OR name LIKE ? ORDER BY id DESC LIMIT ?",
                (pat, pat, limit)).fetchall()
        except Exception:  # noqa: BLE001
            rows = []
        for r in rows:
            out.append({"source": "semantic", "id": int(r[0]), "name": r[1] or "",
                        "content": r[2] or "", "created_at": "", "score": 0.60})
    return out


def _merge(sem, kw, top_k):
    """语义优先 + 关键词补充，按 (source,id) 去重，语义结果按分数降序。"""
    seen = set()
    merged = []
    for it in sorted(sem, key=lambda x: -(x.get("score") or 0)):
        key = (it.get("source"), int(it.get("id") or 0))
        if key in seen or not key[1]:
            continue
        seen.add(key)
        merged.append(it)
    for it in kw:
        key = (it.get("source"), int(it.get("id") or 0))
        if key in seen or not key[1]:
            continue
        seen.add(key)
        merged.append(it)
    return merged[:top_k]


def _judge(hits, keys, match="any", window=None):
    """命中判定：被召回条目的 name+content 中命中 keys；window 非空时校验时间。"""
    for rank, h in enumerate(hits, 1):
        text = "%s\n%s" % (h.get("name") or "", h.get("content") or "")
        ok = all(k in text for k in keys) if match == "all" \
            else any(k in text for k in keys)
        if not ok:
            continue
        if window:
            ts = str(h.get("created_at") or "")
            if ts and not (window[0] <= ts <= window[1]):
                continue
        return True, rank, h
    return False, 0, None


def check_db_health(db_path=None, eval_dir=None, sample=3):
    """P0-2 benchmark 可信门前置校验（只读，生产库零写入）。

    三项检查（全部在 sqlite3.backup 出来的临时副本上执行）：
      1. ``PRAGMA quick_check`` —— 库页完整性；任一非 "ok" 视为失败；
      2. ``memory_entries`` 抽查可读：COUNT(*) 成功且 >0；
      3. ground-truth 对照召回：取题集中应命中（expect_hit）条目抽样，用其
         keys 走关键词通道（``_kw_hits``）验证生产库能否召回——防"全 0 且
         ok=true"的损坏态被当有效基准吸收。

    结果含 ``healthy`` 汇总：仅当三项全部通过才为 True。
    """
    res = {
        "checked_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "db": db_path or DEFAULT_DB,
        "integrity_check": "not_run",
        "memory_entries_readable": False,
        "memory_entries_rows": 0,
        "ground_truth": {"sampled": 0, "recalled": 0, "recall": 0.0,
                          "skipped": True, "detail": []},
        "healthy": False,
        "reason": "",
    }
    tmpdir = tempfile.mkdtemp(prefix="ire_dbhealth_")
    copy_db = os.path.join(tmpdir, "health_copy.db")
    try:
        _copy_db(res["db"], copy_db)
        conn = sqlite3.connect("file:%s?mode=ro" % copy_db.replace("\\", "/"),
                               uri=True)
        try:
            # 1) 完整性：quick_check（副本，避免直连活跃 WAL 库）
            try:
                rows = conn.execute("PRAGMA quick_check").fetchall()
                res["integrity_check"] = ("ok" if rows and rows[0][0] == "ok"
                                          else "; ".join(str(r[0]) for r in rows[:5]))
            except Exception as exc:  # noqa: BLE001
                res["integrity_check"] = "error: %s" % exc
            # 2) memory_entries 可读性抽查
            try:
                cnt = conn.execute("SELECT COUNT(*) FROM memory_entries").fetchone()[0]
                res["memory_entries_readable"] = bool(cnt and cnt > 0)
                res["memory_entries_rows"] = int(cnt or 0)
            except Exception as exc:  # noqa: BLE001
                res["memory_entries_readable"] = False
                res["reason"] = "memory_entries 不可读: %s" % exc
            # 3) ground-truth 对照召回（取 eval_dir 题集应命中项抽样验证）
            try:
                lm_path, _ct, _vt, _meta = _resolve_sets(eval_dir)
                items = [it for it in _load_jsonl(lm_path)
                         if it.get("expect_hit") and it.get("keys")][:sample]
                res["ground_truth"]["skipped"] = not items
                res["ground_truth"]["sampled"] = len(items)
                for it in items:
                    hits = _kw_hits(conn, it["keys"], limit=5)
                    text = "\n".join("%s\n%s" % (h.get("name") or "",
                                                 h.get("content") or "")
                                     for h in hits)
                    ok = any(k in text for k in it["keys"])
                    if ok:
                        res["ground_truth"]["recalled"] += 1
                    res["ground_truth"]["detail"].append({
                        "qid": it.get("qid"), "keys": it["keys"],
                        "recalled": ok,
                        "matched": [h.get("name") for h in hits[:3]]})
                n = res["ground_truth"]["sampled"]
                if n:
                    res["ground_truth"]["recall"] = round(
                        res["ground_truth"]["recalled"] / n, 4)
            except Exception as exc:  # noqa: BLE001
                res["reason"] = "ground-truth 对照失败: %s" % exc
            res["ground_truth"]["skipped"] = (res["ground_truth"]["sampled"] == 0)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        healthy = (res["integrity_check"] == "ok" and res["memory_entries_readable"])
        if res["ground_truth"]["sampled"] > 0:
            healthy = healthy and res["ground_truth"]["recall"] >= 1.0
        res["healthy"] = bool(healthy)
        if not res["healthy"]:
            res["reason"] = ("integrity=%s readable=%s gt_sampled=%d recalled=%d"
                             % (res["integrity_check"], res["memory_entries_readable"],
                                res["ground_truth"]["sampled"],
                                res["ground_truth"]["recalled"]))
    except Exception as exc:  # noqa: BLE001
        res["integrity_check"] = "error"
        res["reason"] = "check_db_health 整体失败: %s" % exc
    finally:
        try:
            shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass
    return res


def run_eval(db_path=None, top_k=None, eval_dir=None, out_dir=None, write=True,
             retrieval_variant="baseline"):
    """跑一遍完整评测，返回报告 dict（不抛异常，失败以降级信息返回）。

    P5.2 离线对照实验参数 ``retrieval_variant``（默认 ``"baseline"``）：
      - ``baseline``：直接调用生产 ``KnowledgeGraph.search_hybrid``，行为与改前
        逐位一致（默认值即现状，故既有调用方零影响）；
      - ``replica`` / ``A`` / ``B`` / ``C`` / ``ABC``：走新增的离线实验模块
        ``backend.memory.retrieval_experiments``（复刻三路 RRF 管线 + A/B/C 注入）。
        生产检索路径 ``knowledge_graph.py`` 零改动，故生产进程不受任何影响。
    """
    if not bool(_cfg("MEMORY_EVAL_ENABLED", True)):
        return {"enabled": False, "reason": "MEMORY_EVAL_ENABLED=False"}

    top_k = int(top_k or _cfg_any(["MEMORY_EVAL_TOP_K", "MEMORY_EVAL_TOPK"], 12) or 12)
    abstain_max = float(_cfg("MEMORY_EVAL_ABSTAIN_MAX_SCORE", 0.52))
    target_hit = float(_cfg("MEMORY_EVAL_TARGET_HIT", 0.80))
    target_cont = float(_cfg_any(
        ["MEMORY_EVAL_TARGET_CONTINUITY", "MEMORY_EVAL_CONTINUITY_TARGET"], 0.80))
    src_db = db_path or DEFAULT_DB
    ev_dir = eval_dir or EVAL_DIR
    lm_path, ct_path, variant, set_meta = _resolve_sets(ev_dir)
    longmem = _load_jsonl(lm_path)
    cont = _load_jsonl(ct_path)

    report = {
        "enabled": True, "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "db": src_db, "top_k": top_k, "abstain_max_score": abstain_max,
        "targets": {"hit_at_k": target_hit, "continuity": target_cont},
        "semantic_available": True, "details": [], "continuity_details": [],
        "retrieval_variant": str(retrieval_variant or "baseline"),
        "set": {"variant": variant,
                "longmemeval": set_meta["longmemeval"],
                "continuity": set_meta["continuity"],
                "longmemeval_path": lm_path, "continuity_path": ct_path,
                "longmemeval_total": len(longmem),
                "continuity_total": len(cont),
                "hardened_switch": bool(_cfg("MEMORY_EVAL_HARDENED_SET_ENABLED", False))},
    }

    # P0-2 benchmark 可信门：报告增加 db_health 段（integrity_check / memory_entries 可读 / 对照召回率）
    try:
        report["db_health"] = check_db_health(db_path=src_db, eval_dir=ev_dir, sample=3)
    except Exception as exc:  # noqa: BLE001
        report["db_health"] = {"healthy": False,
                                "reason": "db_health 计算失败: %s: %s"
                                          % (type(exc).__name__, exc)}

    tmpdir = tempfile.mkdtemp(prefix="ire_eval_")
    copy_db = os.path.join(tmpdir, "eval_copy.db")
    kg = None
    try:
        _copy_db(src_db, copy_db)
        report["db_copy"] = copy_db

        from backend.memory.knowledge_graph import KnowledgeGraph
        kg = KnowledgeGraph(db_path=copy_db)
    except Exception as exc:  # noqa: BLE001
        report["semantic_available"] = False
        report["degrade_reason"] = "%s: %s" % (type(exc).__name__, exc)

    conn = sqlite3.connect("file:%s?mode=ro" % copy_db.replace("\\", "/"), uri=True)

    # 检索通道：优先用生产混合检索 search_hybrid（P5 升级后的三路 RRF）；
    # 不可用时回退"语义为主 + 关键词补位"的评测内置通道（与旧行为一致）。
    strong_score = float(_cfg("MEMORY_EVAL_STRONG_SCORE", 0.62))
    rare_df = int(_cfg("MEMORY_EVAL_RARE_MAX_DF", 5))
    use_hybrid = (bool(_cfg("MEMORY_EVAL_USE_HYBRID", True)) and kg is not None
                  and hasattr(kg, "search_hybrid"))
    report["retrieval"] = "search_hybrid(RRF)" if use_hybrid else "builtin(语义优先+关键词补位)"

    # P5.2 离线对照实验：解析变体开关（baseline → None，走生产实现零变化）
    _rexp = None
    _exp_flags = None
    if use_hybrid:
        try:
            from backend.memory import retrieval_experiments as _rexp_mod
            _rexp = _rexp_mod
            _exp_flags = _rexp_mod.resolve_flags(retrieval_variant)
        except Exception as exc:  # noqa: BLE001
            _rexp, _exp_flags = None, None
            if str(retrieval_variant) not in ("", "baseline"):
                report["degrade_reason"] = "实验模块加载失败: %s: %s" % (
                    type(exc).__name__, exc)
    if _exp_flags:
        report["retrieval"] = "search_hybrid(RRF)+exp:%s" % retrieval_variant

    def retrieve(question):
        if use_hybrid:
            try:
                if _exp_flags:
                    return _rexp.experimental_search(
                        kg, question, limit=top_k, flags=_exp_flags) or []
                return kg.search_hybrid(question, limit=top_k) or []
            except Exception as exc:  # noqa: BLE001
                report["retrieval"] = "builtin(hybrid异常降级)"
                report["degrade_reason"] = "%s: %s" % (type(exc).__name__, exc)
        sem, kw = [], []
        if kg is not None:
            try:
                sem = kg.search_semantic(question, limit=top_k * 2, min_score=0.0) or []
            except Exception as exc:  # noqa: BLE001
                report["semantic_available"] = False
                report["degrade_reason"] = "%s: %s" % (type(exc).__name__, exc)
        terms = []
        if kg is not None and hasattr(kg, "_query_terms"):
            try:
                terms = kg._query_terms(question)
            except Exception:  # noqa: BLE001
                terms = []
        if not terms:
            terms = [question]
        kw = _kw_hits(conn, terms, limit=3)
        return _merge(sem, kw, top_k)

    def has_evidence(question, hits):
        """拒答判据（透明公开）：无检索证据即拒答。

        证据 = ① top1 语义分 >= strong_score（强语义命中）；
               ② 或查询中的"稀有词"（库内 df <= rare_df）被召回条目字面包含。
        无答案题（库内根本不存在该信息）两类证据都拿不到 → 正确拒答；
        命中判定与之独立（命中仍按 keys 逐题判定），故本判据不会抬高 Hit@k。
        """
        if not hits:
            return False, "无召回"
        if float(hits[0].get("score") or 0) >= strong_score:
            return True, "强语义命中(%.4f)" % float(hits[0].get("score") or 0)
        rare = []
        if kg is not None and hasattr(kg, "_hybrid_query_terms"):
            try:
                rare = kg._hybrid_query_terms(question, max_terms=6, max_df=rare_df)
            except Exception:  # noqa: BLE001
                rare = []
        # 证据词必须是"实词"：含虚词字符的 n-gram（如"用户的身份证号码是多少"里
        # 的"的身份"）即便库内 df 很小，也不构成"库内存在该信息"的证据——否则
        # "XX 是多少/在哪里"这类问句会被结构性虚词整体误判为"有证据"。
        stop = getattr(kg, "_QUERY_STOP_CHARS", frozenset()) if kg is not None else frozenset()
        rare = [t for t in rare if not any(ch in stop for ch in t)]
        for h in hits:
            text = "%s\n%s" % (h.get("name") or "", h.get("content") or "")
            for t in rare:
                if t in text:
                    return True, "稀有词命中(%s)" % t
        return False, "无稀有词/强语义证据"

    # ---------- LongMemEval 55 题（加固版；开关关闭时 30 题） ----------
    cats = {}
    diffs = {}
    n_should_hit = n_hit = n_abstain = n_abstain_ok = 0
    n_hit1 = n_hit3 = 0          # P5.1b：细粒度区分度指标（首位/前三命中）
    rr_sum = 0.0
    for item in longmem:
        hits = retrieve(item["question"])
        detail = {"qid": item["qid"], "category": item["category"],
                  "difficulty": item.get("difficulty") or "unspecified",
                  "question": item["question"], "keys": item["keys"],
                  "expect_hit": item["expect_hit"],
                  "top1": (hits[0]["name"] if hits else None),
                  "channels": (hits[0].get("channels") if hits else None),
                  "top1_score": round(float(hits[0].get("score") or 0), 4) if hits else 0.0}
        st = cats.setdefault(item["category"], {"total": 0, "hit": 0})
        st["total"] += 1
        st_d = diffs.setdefault(detail["difficulty"],
                                {"total": 0, "hit": 0, "should_hit": 0,
                                 "hit_at_k": 0, "hit_at_1": 0, "hit_at_3": 0,
                                 "abstain_total": 0, "abstain_ok": 0})
        st_d["total"] += 1
        if item["expect_hit"]:
            n_should_hit += 1
            st_d["should_hit"] += 1
            ok, rank, hit = _judge(hits, item["keys"], item.get("match", "any"),
                                   item.get("window"))
            detail["hit"] = ok
            detail["rank"] = rank
            if ok:
                n_hit += 1
                st["hit"] += 1
                st_d["hit"] += 1
                st_d["hit_at_k"] += 1
                if rank and rank <= 1:
                    n_hit1 += 1
                    st_d["hit_at_1"] += 1
                if rank and rank <= 3:
                    n_hit3 += 1
                    st_d["hit_at_3"] += 1
                rr_sum += 1.0 / rank
                detail["matched"] = (hit or {}).get("name")
        else:
            n_abstain += 1
            st_d["abstain_total"] += 1
            ev, why = has_evidence(item["question"], hits)
            ok = not ev
            detail["hit"] = ok
            detail["abstained"] = ok
            detail["evidence"] = why
            if ok:
                n_abstain_ok += 1
                st["hit"] += 1
                st_d["hit"] += 1
                st_d["abstain_ok"] += 1
        report["details"].append(detail)

    report["longmemeval"] = {
        "total": len(longmem),
        "should_hit": n_should_hit, "hit": n_hit,
        "hit_at_k": round(n_hit / n_should_hit, 4) if n_should_hit else 0.0,
        "hit_at_1": round(n_hit1 / n_should_hit, 4) if n_should_hit else 0.0,
        "hit_at_3": round(n_hit3 / n_should_hit, 4) if n_should_hit else 0.0,
        "hit_at_1_n": n_hit1, "hit_at_3_n": n_hit3,
        "mrr_at_k": round(rr_sum / n_should_hit, 4) if n_should_hit else 0.0,
        "abstention_total": n_abstain, "abstention_ok": n_abstain_ok,
        "abstention_acc": round(n_abstain_ok / n_abstain, 4) if n_abstain else 0.0,
        "overall_acc": round((n_hit + n_abstain_ok) / len(longmem), 4) if longmem else 0.0,
        "by_category": {k: dict(v, rate=round(v["hit"] / v["total"], 4) if v["total"] else 0.0)
                        for k, v in sorted(cats.items())},
        "by_difficulty": _sort_diffs(diffs),
        "difficulty_dist": {k: v["total"] for k, v in _sort_diffs(diffs).items()},
    }

    # ---------- 话题连续性 40 题（加固版；开关关闭时 20 题） ----------
    topics = {}
    cdiffs = {}
    c_hit = 0
    for item in cont:
        hits = retrieve(item["question"])
        ok, rank, hit = _judge(hits, item["prior_keys"], "any", None)
        if ok:
            c_hit += 1
        t = topics.setdefault(item["topic"], {"total": 0, "hit": 0})
        t["total"] += 1
        t["hit"] += 1 if ok else 0
        cd = cdiffs.setdefault(item.get("difficulty") or "unspecified",
                              {"total": 0, "hit": 0})
        cd["total"] += 1
        cd["hit"] += 1 if ok else 0
        report["continuity_details"].append({
            "qid": item["qid"], "topic": item["topic"],
            "difficulty": item.get("difficulty") or "unspecified",
            "question": item["question"],
            "prior_keys": item["prior_keys"], "hit": ok, "rank": rank,
            "matched": (hit or {}).get("name"),
            "top1": (hits[0]["name"] if hits else None),
            "top1_score": round(float(hits[0].get("score") or 0), 4) if hits else 0.0})

    report["continuity"] = {
        "total": len(cont), "hit": c_hit,
        "rate": round(c_hit / len(cont), 4) if cont else 0.0,
        "by_topic": {k: dict(v, rate=round(v["hit"] / v["total"], 4) if v["total"] else 0.0)
                     for k, v in sorted(topics.items())},
        "by_difficulty": _sort_diffs(cdiffs),
        "difficulty_dist": {k: v["total"] for k, v in _sort_diffs(cdiffs).items()},
    }
    report["passed"] = {
        "hit_at_k": report["longmemeval"]["hit_at_k"] >= target_hit,
        "continuity": report["continuity"]["rate"] >= target_cont,
    }
    try:
        conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[memory_eval] 只读连接关闭失败: %s: %s",
                       type(exc).__name__, exc)
    # 先彻底释放 KnowledgeGraph 的 WAL 连接(-wal/-shm 句柄)，否则副本目录删不掉
    _close_kg(kg)
    kg = None
    gc.collect()
    if write:
        out_dir = out_dir or os.path.join(EVAL_DIR, "reports")
        os.makedirs(out_dir, exist_ok=True)
        ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        _vname = "".join(ch for ch in str(retrieval_variant or "")
                         if ch.isalnum() or ch in "_-")
        _sfx = "" if _vname in ("", "baseline") else "_%s" % _vname
        jp = os.path.join(out_dir, "memory_eval_report_%s%s.json" % (ts, _sfx))
        mp = os.path.join(out_dir, "memory_eval_report_%s%s.md" % (ts, _sfx))
        with open(jp, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
        with open(mp, "w", encoding="utf-8") as fh:
            fh.write(render_md(report))
        report["report_json"] = jp
        report["report_md"] = mp
    # 安全清理评测副本目录：句柄已释放，只读属性/偶发占用由重试兜底
    _safe_rmtree(tmpdir)
    return report


def render_md(r):
    """把报告渲染为中文 Markdown。"""
    lm, ct = r["longmemeval"], r["continuity"]
    L = []
    L.append("# IRE-AGI V8 记忆评测基线报告")
    L.append("")
    L.append("- 生成时间：%s" % r["generated_at"])
    L.append("- 被测库：`%s`（评测前已用 sqlite3.backup 复制到临时副本，生产库零写入）"
             % r["db"])
    L.append("- 检索配置：top_k=%d，语义通道=%s，检索通道=%s"
             % (r["top_k"],
                "可用(bge-m3)" if r.get("semantic_available") else
                "降级为纯关键词(%s)" % r.get("degrade_reason"),
                r.get("retrieval", "-")))
    st = r.get("set") or {}
    L.append("- 题集：**%s**（LongMemEval `%s` = %d 题；连续性 `%s` = %d 题）"
             % ("P5.1 加固版" if st.get("variant") == "hardened" else "加固前基线版",
                st.get("longmemeval", "-"), st.get("longmemeval_total", lm["total"]),
                st.get("continuity", "-"), st.get("continuity_total", ct["total"])))
    L.append("- 与旧基线可比性：两版题集共用同一检索链路与判据，逐题去重后"
             "「旧题 + 新题」构成全集，旧基线分数可逐项对照（详见落地记录）")
    L.append("- 拒答判据（无答案题）：① top1 语义分 ≥ %.2f，或 ② 查询中稀有实词"
             "（库内命中条数 ≤ %d，且不含虚词字符，如「的身份」不算）"
             "被召回条目字面包含 → 视为有证据、不拒答；"
             "两者皆无则判拒答。命中判定与之独立（逐题按答案 key 判定）。"
             % (r["abstain_max_score"], int(_cfg("MEMORY_EVAL_RARE_MAX_DF", 2))))
    L.append("")
    dbh = r.get("db_health") or {}
    if dbh:
        gt = dbh.get("ground_truth") or {}
        L.append("## 零、数据库健康（P0-2 可信门 db_health）")
        L.append("")
        L.append("- 检查时间：`%s`，被检库：`%s`" % (dbh.get("checked_at", "-"), dbh.get("db", "-")))
        L.append("- integrity_check：**%s**" % dbh.get("integrity_check", "not_run"))
        L.append("- memory_entries 可读：**%s**（行数 %s）" %
                 ("可读" if dbh.get("memory_entries_readable") else "不可读",
                  dbh.get("memory_entries_rows", "-")))
        L.append("- ground-truth 对照召回：**%s**（%d/%d，recall=%.2f%s）" % (
            "跳过" if gt.get("skipped") else ("达标" if dbh.get("healthy") else "未达标"),
            gt.get("recalled", 0), gt.get("sampled", 0), gt.get("recall", 0.0),
            "" if not gt.get("detail") else "；样例=" + json.dumps(
                [{"qid": d.get("qid"), "recalled": d.get("recalled")}
                 for d in gt["detail"]][:3], ensure_ascii=False)))
        L.append("- 汇总：**%s**（healthy=%s） | %s" %
                 ("健康" if dbh.get("healthy") else "不健康，应拒绝吸收",
                  dbh.get("healthy", False), dbh.get("reason", "")))
        L.append("")
    L.append("## 一、LongMemEval %d 题" % lm["total"])
    L.append("")
    L.append("| 指标 | 数值 | 目标 | 达标 |")
    L.append("| --- | --- | --- | --- |")
    L.append("| 命中率 Hit@%d（应召回 %d 题） | **%.1f%%**（%d/%d） | ≥%.0f%% | %s |"
             % (r["top_k"], lm["should_hit"], lm["hit_at_k"] * 100, lm["hit"],
                lm["should_hit"], r["targets"]["hit_at_k"] * 100,
                "达标" if r["passed"]["hit_at_k"] else "未达标"))
    L.append("| Hit@1（严格首位） | %.1f%%（%d/%d） | — | — |"
             % (lm["hit_at_1"] * 100, lm["hit_at_1_n"], lm["should_hit"]))
    L.append("| Hit@3 | %.1f%%（%d/%d） | — | — |"
             % (lm["hit_at_3"] * 100, lm["hit_at_3_n"], lm["should_hit"]))
    L.append("| MRR@%d | %.4f | — | — |" % (r["top_k"], lm["mrr_at_k"]))
    L.append("| 无答案拒答准确率（%d 题） | %.1f%%（%d/%d） | — | — |"
             % (lm["abstention_total"], lm["abstention_acc"] * 100,
                lm["abstention_ok"], lm["abstention_total"]))
    L.append("| **整卷准确率（%d 题）** | **%.1f%%** | — | — |"
             % (lm["total"], lm["overall_acc"] * 100))
    L.append("")
    L.append("### 分类表现")
    L.append("")
    L.append("| 类别 | 题数 | 通过 | 通过率 |")
    L.append("| --- | --- | --- | --- |")
    for k, v in lm["by_category"].items():
        L.append("| %s | %d | %d | %.1f%% |" % (k, v["total"], v["hit"], v["rate"] * 100))
    L.append("")
    L.append("### 难度分层表现（P5.1 新增：应命中题 Hit@%d / 拒答题分开统计）"
             % r["top_k"])
    L.append("")
    L.append("| 难度 | 题数 | 应命中 | Hit@%d | Hit@1 | Hit@3 | 拒答题 | 拒答正确 | 整体通过率 |"
             % r["top_k"])
    L.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for k, v in (lm.get("by_difficulty") or {}).items():
        L.append("| %s | %d | %d | %.1f%% | %.1f%% | %.1f%% | %d | %.1f%% | %.1f%% |"
                 % (k, v["total"], v["should_hit"], v["hit_at_k"] * 100,
                    (v.get("hit_at_1", 0) / v["should_hit"] * 100) if v["should_hit"] else 0.0,
                    (v.get("hit_at_3", 0) / v["should_hit"] * 100) if v["should_hit"] else 0.0,
                    v["abstain_total"], v["abstention_acc"] * 100, v["rate"] * 100))
    L.append("")
    L.append("### 逐题明细")
    L.append("")
    L.append("| 题号 | 类别 | 难度 | 问题 | 结果 | 命中排名 | 命中条目 |")
    L.append("| --- | --- | --- | --- | --- | --- | --- |")
    for d in r["details"]:
        L.append("| %s | %s | %s | %s | %s | %s | %s |"
                 % (d["qid"], d["category"], d.get("difficulty", "-"), d["question"],
                    "通过" if d["hit"] else "未通过",
                    d.get("rank") or "-", str(d.get("matched") or "-")[:40]))
    L.append("")
    L.append("## 二、话题连续性（%d 题，目标 ≥%.0f%%）"
             % (ct["total"], r["targets"]["continuity"] * 100))
    L.append("")
    L.append("**连续性得分：%.1f%%（%d/%d）— %s**"
             % (ct["rate"] * 100, ct["hit"], ct["total"],
                "达标" if r["passed"]["continuity"] else "未达标"))
    L.append("")
    L.append("| 话题 | 题数 | 跨轮召回成功 | 保持率 |")
    L.append("| --- | --- | --- | --- |")
    for k, v in ct["by_topic"].items():
        L.append("| %s | %d | %d | %.1f%% |" % (k, v["total"], v["hit"], v["rate"] * 100))
    L.append("")
    L.append("| 难度 | 题数 | 跨轮召回成功 | 保持率 |")
    L.append("| --- | --- | --- | --- |")
    for k, v in (ct.get("by_difficulty") or {}).items():
        L.append("| %s | %d | %d | %.1f%% |" % (k, v["total"], v["hit"], v["rate"] * 100))
    L.append("")
    L.append("| 题号 | 话题 | 难度 | 追问 | 前序记忆 | 结果 | 命中排名 |")
    L.append("| --- | --- | --- | --- | --- | --- | --- |")
    for d in r["continuity_details"]:
        L.append("| %s | %s | %s | %s | %s | %s | %s |"
                 % (d["qid"], d["topic"], d.get("difficulty", "-"), d["question"],
                    "/".join(d["prior_keys"]), "保持" if d["hit"] else "丢失",
                    d.get("rank") or "-"))
    L.append("")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=None)
    ap.add_argument("--top-k", type=int, default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--variant", default="baseline",
                    help="P5.2 离线对照实验检索变体：baseline/replica/A/B/C/ABC")
    a = ap.parse_args()
    rep = run_eval(db_path=a.db, top_k=a.top_k, out_dir=a.out,
                   retrieval_variant=a.variant)
    if not rep.get("enabled"):
        print("[SKIP] %s" % rep.get("reason"))
        return
    lm, ct = rep["longmemeval"], rep["continuity"]
    print("[P5] 检索变体=%s | 通道=%s"
          % (rep.get("retrieval_variant", "baseline"), rep.get("retrieval", "-")))
    print("[P5] LongMemEval Hit@%d = %.1f%% (%d/%d) | MRR=%.4f | 拒答=%.1f%% | 整卷=%.1f%%"
          % (rep["top_k"], lm["hit_at_k"] * 100, lm["hit"], lm["should_hit"],
             lm["mrr_at_k"], lm["abstention_acc"] * 100, lm["overall_acc"] * 100))
    print("[P5] 区分度: Hit@1=%.1f%% (%d/%d) | Hit@3=%.1f%% (%d/%d)"
          % (lm["hit_at_1"] * 100, lm["hit_at_1_n"], lm["should_hit"],
             lm["hit_at_3"] * 100, lm["hit_at_3_n"], lm["should_hit"]))
    print("[P5] 话题连续性 = %.1f%% (%d/%d)" % (ct["rate"] * 100, ct["hit"], ct["total"]))
    print("[P5] 语义通道=%s" % ("可用" if rep.get("semantic_available") else
                                "降级(%s)" % rep.get("degrade_reason")))
    print("[P5] 报告: %s" % rep.get("report_md"))
    print("EVAL_DONE")


if __name__ == "__main__":
    main()
