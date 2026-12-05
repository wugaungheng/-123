# -*- coding: utf-8 -*-
"""P5.1 评测题集公平性核验（2026-09-20）：题目不得放水的机器化证据。

目的
----
对加固题集（longmemeval_45 / continuity_40）逐题做**离线、只读**核验：
  1. 应命中题（expect_hit=True）：答案 key 必须真实存在于库内某条**非 remote**
     条目（memory_entries 或 entities）中；给出 df、命中条目 id/layer/时间；
     带 window 的题还须存在落在时间窗内的条目。
  2. 无答案题（expect_hit=False）：答案 key 在**全库**（含 remote）df 必须为 0，
     否则说明"库里其实有答案"，该题不构成有效拒答题 → 标记 LEAK 并需剔除或改题。
  3. 话题连续性题（continuity）：prior_keys 必须真实存在于非 remote 条目中。

红线：本脚本只读生产库（uri mode=ro），不写入任何数据；不修改题集文件。

用法
----
    python -m backend.memory.eval_set_verify
    python -m backend.memory.eval_set_verify --longmem <path> --continuity <path> --out <dir>
"""
import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
__all__ = ["verify", "main"]

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(_HERE))
EVAL_DIR = os.path.join(_HERE, "eval")
DEFAULT_DB = os.path.join(ROOT, "memory", "knowledge_graph.db")


def _cfg(key, default):
    try:
        from backend import config
        return getattr(config, key, default)
    except Exception:  # noqa: BLE001
        return default


def _load_jsonl(path):
    rows = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _scan(conn, key, exclude_remote=True):
    """返回 key 在库内的命中明细 [(table,id,name,created_at,layer)]。"""
    pat = "%" + str(key) + "%"
    out = []
    sql = ("SELECT id, name, created_at, COALESCE(layer,'') FROM memory_entries "
           "WHERE (COALESCE(name,'')||COALESCE(content,'')) LIKE ?")
    if exclude_remote:
        sql += " AND COALESCE(layer,'')!='remote'"
    for r in conn.execute(sql, (pat,)):
        out.append(("memory", int(r[0]), str(r[1] or ""), str(r[2] or ""), str(r[3] or "")))
    for r in conn.execute(
            "SELECT id, name, created_at FROM entities "
            "WHERE (COALESCE(name,'')||COALESCE(content,'')) LIKE ?", (pat,)):
        out.append(("entity", int(r[0]), str(r[1] or ""), str(r[2] or ""), ""))
    return out


def _multi_scan(conn, group):
    """返回子词命中集合（用于判断 GROUP 是否命中）。"""
    return {k: _scan(conn, k) for k in group}


def verify(db_path=None, longmem_path=None, continuity_path=None, out_dir=None, write=True):
    src = db_path or DEFAULT_DB
    lm_path = longmem_path or os.path.join(EVAL_DIR, "longmemeval_55.jsonl")
    ct_path = continuity_path or os.path.join(EVAL_DIR, "continuity_40.jsonl")
    conn = sqlite3.connect("file:%s?mode=ro" % src.replace("\\", "/"), uri=True)
    lm = _load_jsonl(lm_path)
    ct = _load_jsonl(ct_path)

    report = {
        "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "db": src, "longmemeval_set": lm_path, "continuity_set": ct_path,
        "longmemeval": [], "continuity": [], "fair": True, "issues": [],
    }

    for item in lm:
        keys = list(item.get("keys") or [])
        match = item.get("match", "any")
        per = {k: _scan(conn, k, exclude_remote=True) for k in keys}
        miss = [k for k, v in per.items() if not v]
        if item.get("expect_hit"):
            ok = (not miss) if match == "all" else (len(miss) < len(keys))
            win_ok = True
            if item.get("window"):
                w0, w1 = item["window"]
                rows = [r for v in per.values() for r in v]
                win_ok = any(w0 <= r[3] <= w1 for r in rows if r[3])
            rec = {"qid": item["qid"], "category": item.get("category"),
                   "difficulty": item.get("difficulty", "unspecified"),
                   "answerable_in_db": bool(ok), "window_ok": bool(win_ok),
                   "keys_df": {k: len(v) for k, v in per.items()},
                   "missing_keys": miss,
                   "sample": {k: [(t, i, n[:40], ts, ly) for t, i, n, ts, ly in v[:2]]
                              for k, v in per.items() if v}}
            if not ok or not win_ok:
                report["fair"] = False
                report["issues"].append("%s 应命中题在库内无答案/时间窗不匹配" % item["qid"])
        else:
            all_rows = {k: _scan(conn, k, exclude_remote=False) for k in keys}
            leak = {k: len(v) for k, v in all_rows.items() if v}
            rec = {"qid": item["qid"], "category": item.get("category"),
                   "difficulty": item.get("difficulty", "unspecified"),
                   "abstention_valid": not leak, "leak_keys": leak}
            if leak:
                report["fair"] = False
                report["issues"].append("%s 拒答题的 key 在库内存在（%s）→ 题目无效" %
                                        (item["qid"], ",".join(leak)))
        report["longmemeval"].append(rec)

    for item in ct:
        keys = list(item.get("prior_keys") or [])
        per = {k: _scan(conn, k, exclude_remote=True) for k in keys}
        miss = [k for k, v in per.items() if not v]
        ok = len(miss) < len(keys)  # 判据是 any
        rec = {"qid": item["qid"], "topic": item.get("topic"),
               "difficulty": item.get("difficulty", "unspecified"),
               "answerable_in_db": bool(ok),
               "keys_df": {k: len(v) for k, v in per.items()}, "missing_keys": miss}
        if not ok:
            report["fair"] = False
            report["issues"].append("%s 连续性题 prior_keys 在库内无答案" % item["qid"])
        report["continuity"].append(rec)

    conn.close()
    report["summary"] = {
        "longmemeval_total": len(lm), "continuity_total": len(ct),
        "issues": len(report["issues"]),
    }
    if write:
        out_dir = out_dir or os.path.join(EVAL_DIR, "reports")
        os.makedirs(out_dir, exist_ok=True)
        ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        fp = os.path.join(out_dir, "eval_set_verify_%s.json" % ts)
        with open(fp, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
        report["report_json"] = fp
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=None)
    ap.add_argument("--longmem", default=None)
    ap.add_argument("--continuity", default=None)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    rep = verify(db_path=a.db, longmem_path=a.longmem,
                 continuity_path=a.continuity, out_dir=a.out)
    s = rep["summary"]
    print("[VERIFY] LongMemEval %d 题 / 连续性 %d 题；公平性问题 %d 个"
          % (s["longmemeval_total"], s["continuity_total"], s["issues"]))
    for i in rep["issues"]:
        print("  [!] %s" % i)
    print("[VERIFY] 报告: %s" % rep.get("report_json"))
    print("VERIFY_DONE")


if __name__ == "__main__":
    main()
