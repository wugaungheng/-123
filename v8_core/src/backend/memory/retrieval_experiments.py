# -*- coding: utf-8 -*-
"""P5.2 检索排序优化·离线对照实验实现（独立模块，生产检索路径零接入）。

背景
----
P5.1 加固后暴露三类排序短板：
  1. **提问式条目抢占答案**：库内"用户请求：…？"形态的对话轮条目与题面同构，
     语义分高于真正的答案（记录类）条目，导致 12 题未首位命中。
  2. **标识符/数字型查询词语义盲区**：`E2E-ALPHA-0919` / `10741` / `12页`
     这类查询词向量无区分度，只能靠关键词精确通道，而长串标识符 df 小却常被
     `MEMORY_HYBRID_TERM_MAX_DF` / 词数上限挤掉。
  3. **同构技能族干扰**：「X 专精技能」字面仅差 2~4 字，语义区分不足，
     同族候选互相挤占（G46/G47/G48 等题仅关键词通道召回、语义 top1 分为 0）。

本模块职责
----------
提供 ``experimental_search(kg, query, limit, flags)``，在**不改** 生产方法
``KnowledgeGraph.search_hybrid`` 的前提下，实现三组候选优化：

  A. 提问类条目降权（``a=True``）
     严格三条件：① 只降权不剔除（RRF 乘性系数，条目仍在候选池）；
     ② 指令/偏好类问句不降（"帮我…""请…""我要…"等祈使句、偏好陈述跳过）；
     ③ 仅当"同话题存在记录类条目"时才生效（无替代答案可用则不降权）。

  B. 标识符精确匹配例外（``b=True``）
     对编号/连字符串/纯数字查询词：例外 df 上限（只要 df>=1 即入选），
     并把关键词通道票权放大 ``MEMORY_EXP_B_IDENT_BOOST`` 倍。

  C. 技能族内关系区分（``c=True``）
     用 P2-3.1 新增的技能派生边（relation_type='derived_from'，两端名含"技能"），
     对池中技能族候选做族内区分：派生对端文本命中查询词者获得 RRF 加成。

  force_replica=True 时强制走本模块的"复刻管线"（A/B/C 全关），
  用于与生产 ``search_hybrid`` 做逐位等价性自检。

安全与约束
----------
- 默认全部关闭；``MEMORY_EXP_*`` 开关位于 config.py，关闭时本模块只被评测调用，
  生产进程不加载、行为零变化。
- 只读：本模块只做 SELECT，不写库、不新增表列、不改任何既有方法签名。
- 不依赖任何付费 API。
"""
import logging
import re

from backend import config
__all__ = ["resolve_flags", "user_request_text", "has_interrogative", "is_directive", "is_record_item", "is_identifier_term", "is_date_like_term", "ident_tokens_for_query", "candidate_terms", "terms_with_boost", "skill_derived_neighbors", "experimental_search"]

logger = logging.getLogger(__name__)

# 变体 → 开关组合（memory_eval.py --variant 使用）
VARIANT_FLAGS = {
    "baseline": {"a": False, "b": False, "c": False, "force_replica": False},
    "replica": {"a": False, "b": False, "c": False, "force_replica": True},
    "A": {"a": True, "b": False, "c": False, "force_replica": False},
    "B": {"a": False, "b": True, "c": False, "force_replica": False},
    "C": {"a": False, "b": False, "c": True, "force_replica": False},
    "ABC": {"a": True, "b": True, "c": True, "force_replica": False},
}


def resolve_flags(variant):
    """变体名 → 开关字典；'baseline' 返回 None（评测里直接走生产实现）。"""
    key = str(variant or "baseline").strip()
    if key.lower() == "baseline":
        return None
    fl = VARIANT_FLAGS.get(key) or VARIANT_FLAGS.get(key.upper())
    if fl is None:
        return None
    return dict(fl)


def _f(name, default):
    try:
        return float(getattr(config, name, default))
    except Exception:  # noqa: BLE001
        return float(default)


def _i(name, default):
    try:
        return int(getattr(config, name, default))
    except Exception:  # noqa: BLE001
        return int(default)


# ---------------------------------------------------------------------------
# 通用文本特征
# ---------------------------------------------------------------------------
_REQ_RE = re.compile(r"用户请求[：:]\s*")
# 记录类条目的正文标记：处理结果段（有该标记说明条目是"对话轮记录"）
_RESP_MARK_RE = re.compile(r"(处理结果|助手回复|回复)[：:]")
# 疑问特征
_QMARK_RE = re.compile(r"[?？]")
_WH_RE = re.compile(
    r"(是什么|是什么样|什么样|哪些|哪个|哪一|哪一个|多少|几(个|条|次|页|张)|"
    r"怎么(样|做|办|回事)|如何|为什么|为何|是否|有没有|能不能|可不可以|"
    r"还记得|记不记得|记不记得|是谁|在哪|在哪里|什么时候|几点)")
# 指令/偏好特征（防护②：这些问句不降权）
_DIRECTIVE_RE = re.compile(
    r"(帮我|帮忙|替我|给我|请(你)?(帮|把|给|问|查|找|打开|看|做|写|读)|"
    r"我要|我想|我需要|我希望|我倾向|我更喜欢|我习惯|我要求|务必|一定要|"
    r"记住|记下|别忘|不要忘|以后都|默认|保持|继续|接着|下一步|接下来|"
    r"用中文|用英文|简洁|详细(点|一点)|格式(为|用)|按照|按(照)?以下)")


def _norm(s):
    return re.sub(r"\s+", " ", str(s or "")).strip()


def user_request_text(content):
    """从"对话轮"条目正文中截取"用户请求"段（非对话轮条目返回空串）。

    真实态样例：
        ``用户请求：帮我看看这个脚本\n处理结果：...``
        ``用户请求：我的偏好是中文回答？``
    """
    text = str(content or "")
    m = _REQ_RE.search(text)
    if not m:
        return ""
    seg = text[m.end():]
    # 截到"处理结果/助手回复"或首个换行
    cut = len(seg)
    for pat in (_RESP_MARK_RE,):
        mm = pat.search(seg)
        if mm and mm.start() < cut:
            cut = mm.start()
    seg = seg[:cut]
    seg = seg.split("\n")[0]
    return _norm(seg)


def has_interrogative(text):
    """是否呈提问形态（问号或疑问词）。"""
    s = str(text or "")
    return bool(_QMARK_RE.search(s) or _WH_RE.search(s))


def is_directive(text):
    """是否指令/偏好类表达（A 组防护②：这类问句不降权）。"""
    return bool(_DIRECTIVE_RE.search(str(text or "")))


def is_record_item(content):
    """是否"记录类"条目（非对话提问轮，即真正的答案载体）。"""
    return not user_request_text(content)


# ---------------------------------------------------------------------------
# B 组：标识符识别 + 候选词抽取（复刻生产词提取逻辑）
# ---------------------------------------------------------------------------
_IDENT_RE = re.compile(
    r"^(?:"
    r"[A-Za-z]{1,6}[-_]\d[\w\-_\.]*"       # E2E-ALPHA-0919 / SKI-12 / P5-1
    r"|\d[\w\-_\.]*[-_][\w\-_\.]*\d"        # 10741-2 / 3.4-1
    r"|\d+(?:\.\d+)?"                       # 10741 / 3.4 / 12
    r")$")


def is_identifier_term(term):
    """编号 / 连字符串 / 纯数字 → 视为标识符型查询词。"""
    t = str(term or "").strip()
    if not t:
        return False
    if len(t) > 48:
        return False
    if _IDENT_RE.match(t):
        return True
    # 长串含连字符且含数字（如 E2E-ALPHA-0919 被切段后的子串）
    if re.search(r"\d", t) and re.search(r"[-_]", t):
        return True
    # 纯数字内含（如 "12页" 切出的 "12"）
    if re.fullmatch(r"[0-9]{1,12}", t):
        return True
    return False


_IDENT_TOKEN_RE = re.compile(
    r"[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)+"    # E2E-ALPHA-0919 / SKI-12 / P5-1
    r"|\d+(?:[-_]\d+)+"                             # 10741-2 / 2026-09-19
    r"|\d{2,}")                                     # 10741 / 12

# 日期/时间型 token：对"标识符检索"无区分度（年月日常见于大量无关条目），
# 提权只会把噪声顶上来 —— P5.2 实测 F40（暗号题，query 含 2026-09-19）因此退化。
_DATE_LIKE_RE = re.compile(
    r"^\d{4}[-/_]\d{1,2}(?:[-/_]\d{1,2})?$"
    r"|^\d{4}年\d{1,2}月(?:\d{1,2}日)?$"
    r"|^\d{1,2}[-/_]\d{1,2}$")


def is_date_like_term(t):
    """判断 token 是否为日期/时间型（如 2026-09-19、2026年9月、09-19）。"""
    return bool(_DATE_LIKE_RE.match(str(t or "").strip()))


def ident_tokens_for_query(query):
    """B 组：直接从原始 query 抽取标识符型 token（编号/连字符串/纯数字）。

    生产 ``_hybrid_query_terms_df`` 只取英文数字混合串（须字母开头）与中文 n-gram，
    **纯数字与"12 页"这类数字词天然漏掉**，正是 P5.1 暴露的标识符盲区之一。
    """
    toks = []
    seen = set()
    for t in _IDENT_TOKEN_RE.findall(str(query or "")):
        t = t.strip()
        if t and t not in seen and len(t) <= 48:
            seen.add(t)
            toks.append(t)
    return toks


def candidate_terms(query):
    """复刻 ``KnowledgeGraph._hybrid_query_terms_df`` 的候选词生成（不改生产）。"""
    q = str(query or "")
    cands = re.findall(r"[A-Za-z][A-Za-z0-9_\-\.]{1,}", q)
    for seg in re.findall(r"[\u4e00-\u9fff]+", q):
        if len(seg) <= 3:
            cands.append(seg)
        else:
            for n in (3, 2):
                cands.extend(seg[i:i + n] for i in range(len(seg) - n + 1))
    uniq, seen = [], set()
    for t in cands:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return uniq


def terms_with_boost(kg, query, ident_excepted=False):
    """返回 ``[(term, df, boost)]``。

    非 B 模式：完全等价于 ``kg._hybrid_query_terms_df``（boost 恒 1.0）。
    B 模式：在原结果基础上，
      ① 已在名单中的标识符词 → boost = B_BOOST；
      ② 不在名单中但为标识符型且 df>=1 的词 → **例外 df 上限**追加
         （上限 B_IDENT_MAX 个），boost = B_BOOST。
    """
    max_terms = _i("MEMORY_HYBRID_TERM_MAX", 10)
    max_df = _i("MEMORY_HYBRID_TERM_MAX_DF", 30)
    base = kg._hybrid_query_terms_df(query, max_terms=max_terms, max_df=max_df) or []
    if not ident_excepted:
        return [(t, int(df), 1.0) for t, df in base]

    boost = _f("MEMORY_EXP_B_IDENT_BOOST", 2.0)
    ident_max = _i("MEMORY_EXP_B_IDENT_MAX", 6)
    # P5.2 修正：日期/时间型 token 参与提权会引入噪声（F40 退化实证），默认排除
    exclude_date = bool(getattr(config, "MEMORY_EXP_B_EXCLUDE_DATE", True))

    def _is_ident(t):
        if not is_identifier_term(t):
            return False
        return not (exclude_date and is_date_like_term(t))

    out = []
    base_map = {}
    for t, df in base:
        base_map[t] = int(df)
    for t, df in base:
        out.append((t, int(df), boost if _is_ident(t) else 1.0))
    # 例外候选 = ① 原候选里被判定为标识符的词；② 直接从 query 抽出的标识符 token
    cands = [t for t in candidate_terms(query) if _is_ident(t)]
    for t in ident_tokens_for_query(query):
        if _is_ident(t) and t not in cands:
            cands.append(t)
    # 放宽而非取消上限：库内过常见的数字（如年份前缀）无区分度，纳进来只会加噪
    ident_max_df = _i("MEMORY_EXP_B_IDENT_MAX_DF", 200)
    extra = []
    for t in cands:
        if t in base_map:
            continue
        try:
            if not kg._term_is_informative(t):
                continue
            df = int(kg._term_df(t))
        except Exception:  # noqa: BLE001
            continue
        if df < 1 or df > ident_max_df:
            continue
        extra.append((t, df))
    # 追加词按稀有度排序，最多 ident_max 个
    extra.sort(key=lambda x: (x[1], -len(x[0])))
    for t, df in extra[:ident_max]:
        out.append((t, int(df), boost))
    return out


# ---------------------------------------------------------------------------
# 复刻管线 + A/B/C 注入
# ---------------------------------------------------------------------------
def _apply_a(pool, terms_meta, diag=None):
    """A：提问类条目降权（三条件严格生效，只降权不剔除）。"""
    penalty = _f("MEMORY_EXP_A_PENALTY", 0.55)
    rare_df = _i("MEMORY_HYBRID_RARE_DF", 3)
    mid_df = _i("MEMORY_HYBRID_MID_DF", 10)
    idx = {}
    for ent in pool.values():
        idx[id(ent)] = ent
    rare_terms = {t for t, df, _b in terms_meta if int(df) <= mid_df}
    all_terms = [t for t, _df, _b in terms_meta]
    rare_min = _i("MEMORY_EXP_A_TOPIC_RARE_MIN", 1)
    any_min = _i("MEMORY_EXP_A_TOPIC_ANY_MIN", 2)
    n_down = 0
    down_items = []
    for key, ent in list(pool.items()):
        item = ent["item"]
        if str(item.get("source") or "") != "memory":
            continue
        req = user_request_text(item.get("content") or "")
        if not req:                       # 非对话轮条目 → 不降
            continue
        if not has_interrogative(req):    # 非提问形态（纯陈述） → 不降
            continue
        if is_directive(req):             # 防护②：指令/偏好类 → 不降
            continue
        # 防护③：池内存在"同话题的记录类条目"（有替代答案）才降权
        same_topic = False
        for k2, e2 in pool.items():
            if k2 == key:
                continue
            it2 = e2["item"]
            if user_request_text(it2.get("content") or ""):
                continue                  # 也是提问类，不算记录类
            txt = (it2.get("name") or "") + "\n" + (it2.get("content") or "")
            n_rare = sum(1 for t in rare_terms if t and t in txt)
            n_any = sum(1 for t in all_terms if t and t in txt)
            if n_rare >= rare_min or n_any >= any_min:
                same_topic = True
                break
        if same_topic:
            ent["rrf"] = float(ent["rrf"]) * penalty
            ent["item"]["_exp_a"] = "downweighted"
            n_down += 1
            if len(down_items) < 20:
                down_items.append({
                    "id": item.get("id"), "req": str(req)[:70],
                    "content": str(item.get("content") or "")[:80],
                    "directive": bool(is_directive(req)),
                })
        else:
            ent["item"]["_exp_a"] = "kept(no_same_topic_record)"
    if isinstance(diag, dict):
        diag["a_down_items"] = down_items
    return n_down


def skill_derived_neighbors(kg, eid):
    """C：取实体的技能派生边对端（name 集合, 拼接文本）—— 只读 SQL。"""
    try:
        with kg._lock:
            rows = kg._conn.execute(
                "SELECT e.name, e.content FROM relations r JOIN entities e "
                "ON e.id = (CASE WHEN r.source_id=? THEN r.target_id "
                "               ELSE r.source_id END) "
                "WHERE r.relation_type='derived_from' "
                "AND (r.source_id=? OR r.target_id=?) "
                "AND e.name LIKE '%技能%'",
                (int(eid), int(eid), int(eid))).fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.debug("C 组派生边查询失败: %s", exc)
        return set(), ""
    names, parts = set(), []
    for r in rows or []:
        nm = str(r[0] or "")
        if nm:
            names.add(nm)
        parts.append(nm)
        parts.append(str(r[1] or ""))
    return names, "\n".join(parts)


_SKILL_SUFFIX_RE = re.compile(r"(专精技能|经验技能|技能)$")


def _own_text_score(text, terms):
    """候选自身文本对查询词的加权命中强度（长词权重高，单次出现计数封顶 3）。"""
    score = 0.0
    for t in terms:
        c = text.count(t)
        if c:
            score += len(t) * min(3, c)
    return score


def _family_of(neighbor_sets, n):
    """并查集：派生边相连（互为对端）的候选归入同一技能族。"""
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(n):
        for j in range(i + 1, n):
            if neighbor_sets[j] & neighbor_sets[i]:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri
    groups = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    return groups


def _apply_c(kg, pool, terms_meta, k0, diag=None):
    """C：技能族内关系区分重排。

    步骤：① 取池内技能族候选（entity_type='skill' 且名称以"…技能"结尾）；
    ② 用 derived_from 边把互为派生对端的候选归入同一族（并查集连通分量）；
    ③ 族内按"候选自身文本对查询词的命中强度"做**相对**区分：
       强度最高者获满额加成，其余按 own/max 比例衰减。

    设计要点：不做整体加分（整体加分对同族候选无区分度，反而会把噪声一起抬高），
    而是只在族内做相对重排；族内无查询词证据、或族内只有 1 个候选时不干预。
    """
    terms = [t for t, _d, _b in terms_meta if t]
    if not terms:
        return 0
    cands = []
    for key, ent in list(pool.items()):
        item = ent["item"]
        if str(item.get("entity_type") or "") != "skill":
            continue
        name = str(item.get("name") or "")
        if not _SKILL_SUFFIX_RE.search(name):
            continue
        try:
            eid = kg._entity_id_by_name(name)
        except Exception:  # noqa: BLE001
            eid = 0
        if not eid:
            continue
        nb_names, _nb_text = skill_derived_neighbors(kg, eid)
        if not nb_names:
            continue                       # 无派生边的技能 → 不属任何族，跳过
        own = _own_text_score(name + "\n" + str(item.get("content") or ""), terms)
        cands.append({"key": key, "name": name, "nb": nb_names, "own": own})
    if len(cands) < 2:
        return 0
    groups = _family_of([c["nb"] for c in cands], len(cands))
    bonus_unit = _f("MEMORY_EXP_C_BONUS", 1.0) / (k0 + 1.0)
    n_boost = 0
    n_groups = 0
    for _g, idxs in groups.items():
        if len(idxs) < 2:                  # 族内无对手 → 无需区分
            continue
        mx = max(cands[i]["own"] for i in idxs)
        if mx <= 0:                        # 族内无任何查询词证据 → 不干预
            continue
        n_groups += 1
        for i in idxs:
            w = float(cands[i]["own"]) / float(mx)
            if w <= 0:
                continue
            key = cands[i]["key"]
            pool[key]["rrf"] = float(pool[key]["rrf"]) + bonus_unit * w
            pool[key]["item"]["_exp_c"] = "family_rank(%.2f)" % w
            n_boost += 1
    if isinstance(diag, dict):
        diag["c_family_groups"] = n_groups
        diag["c_candidates"] = len(cands)
    return n_boost


def experimental_search(kg, query, limit=6, flags=None, diag=None):
    """离线实验检索入口（复刻生产三路 RRF 管线 + 可选 A/B/C 注入）。

    flags: {"a":bool,"b":bool,"c":bool,"force_replica":bool}
    diag:  可选 dict，回填本次生效统计（a_down / c_boosted），供对照分析。
    """
    fl = dict(flags or {})
    use_a = bool(fl.get("a"))
    use_b = bool(fl.get("b"))
    use_c = bool(fl.get("c"))
    force_replica = bool(fl.get("force_replica"))
    if not force_replica and not (use_a or use_b or use_c):
        return kg.search_hybrid(query, limit=limit)

    if not bool(getattr(config, "MEMORY_HYBRID_RRF_ENABLED", True)):
        return kg._search_hybrid_legacy(query, limit=limit)

    k = max(1, int(limit or 6))
    k0 = float(getattr(config, "MEMORY_HYBRID_RRF_K", 60.0))
    w_sem = float(getattr(config, "MEMORY_HYBRID_W_SEMANTIC", 1.0))
    w_kw = float(getattr(config, "MEMORY_HYBRID_W_KEYWORD", 0.7))
    w_rel = float(getattr(config, "MEMORY_HYBRID_W_RELATION", 0.5))
    pool: dict[tuple, dict] = {}

    def _add(item, rank, channel, weight):
        key = (item.get("source"), int(item.get("id") or 0))
        if not key[1]:
            return
        ent = pool.get(key)
        if ent is None:
            ent = {"item": dict(item), "best": {}, "rrf": 0.0, "channels": []}
            pool[key] = ent
        contrib = float(weight) / (k0 + float(rank))
        if contrib > float(ent["best"].get(channel, 0.0)):
            ent["best"][channel] = contrib
        ent["rrf"] = sum(ent["best"].values())
        if channel not in ent["channels"]:
            ent["channels"].append(channel)
        if float(item.get("score") or 0) > float(ent["item"].get("score") or 0):
            ent["item"] = dict(item)

    # 路 1：语义
    sem = []
    try:
        sem = kg.search_semantic(
            query,
            limit=max(k * 8, int(getattr(config, "MEMORY_HYBRID_SEM_POOL", 50))),
            min_score=0.0) or []
    except Exception as exc:  # noqa: BLE001
        logger.debug("实验检索-语义通道失败: %s", exc)
    for i, it in enumerate(sem, 1):
        _add(it, i, "semantic", w_sem)

    # 路 2：关键词（B 组在此注入例外与提权）
    terms_meta = terms_with_boost(kg, query, ident_excepted=use_b)
    for t, df, boost in terms_meta:
        w = w_kw * kg._kw_term_weight(df) * float(boost)
        try:
            rows = kg._like_rows(t, limit=2)
        except Exception:  # noqa: BLE001
            rows = []
        for i, it in enumerate(rows, 1):
            _add(it, i, "keyword", w)

    # 路 3：关系桥接（与生产实现逐位一致，含其异常吞噬行为）
    if bool(getattr(config, "MEMORY_HYBRID_REL_ENABLED", True)):
        h = int(getattr(config, "MEMORY_RELATION_HOPS", 2))
        seeds = []
        for ent in sorted(pool.values(), key=lambda x: -x["rrf"])[:3]:
            eid = kg._entity_id_by_name(ent["item"].get("name"))
            if eid and eid not in seeds:
                seeds.append(eid)
        for sd in seeds:
            try:
                nb = kg.query_relations(sd, hops=h, limit=8) or []
            except Exception:  # noqa: BLE001
                nb = []
            for it in nb:
                nm = it.get("target_name") or it.get("name")
                if not nm:
                    continue
                for j, hit in enumerate(kg._like_rows(nm, limit=1), 1):
                    _add(hit, j, "relation", w_rel)

    # C 组：族内区分加成（排序前）
    _dg = diag if isinstance(diag, dict) else None
    n_c = _apply_c(kg, pool, terms_meta, k0, diag=_dg) if use_c else 0
    # A 组：提问类降权（排序前；在 C 之后，符合"只降权不剔除"的宽松顺序）
    n_a = _apply_a(pool, terms_meta, diag=_dg) if use_a else 0
    if isinstance(diag, dict):
        diag["a_down"] = n_a
        diag["c_boosted"] = n_c
        diag["pool_size"] = len(pool)
        diag["terms"] = [(t, int(d), float(b)) for t, d, b in terms_meta]

    out = []
    ranked = sorted(pool.values(), key=lambda x: (-x["rrf"],
                                                  -float(x["item"].get("score") or 0)))
    for ent in ranked[:k]:
        item = dict(ent["item"])
        item["rrf"] = round(float(ent["rrf"]), 6)
        item["channels"] = list(ent["channels"])
        out.append(item)
    return out
