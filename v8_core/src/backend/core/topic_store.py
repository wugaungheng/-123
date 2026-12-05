"""阶段3b（2026-09-29）：多话题（对话主题）元数据存储。

本模块只承载"话题"这一产品概念所需的**元数据索引**（话题 id / 标题 / 创建
时间 / 最近使用时间 / 当前话题），话题的**对话内容**仍由 ``cognitive.py`` 的
分文件历史桶（``data/<MULTI_TOPIC_HISTORY_DIR>/<sid>.jsonl``）承载——两者
同源同目录，本模块不读写任何对话内容（仅按需统计行数用于界面展示）。

设计约束
--------
1. **开关与参数运行期动态读取**：全部经 ``getattr(config, ...)`` 实时取值
   （MULTI_TOPIC_ENABLED / MULTI_TOPIC_HISTORY_DIR / MULTI_TOPIC_DEFAULT_SID /
   MULTI_TOPIC_MAX_TOPICS），config 覆盖即时生效、无需重启；任何读取异常一律
   回退默认值（视为"关闭"），保证调用方可安全降级。
2. **话题 id 安全化唯一真源**：``sanitize_topic_id()`` 为全项目唯一实现，
   ``cognitive._topic_path()`` 亦复用本函数，杜绝 ``../`` 路径穿越与非法文件名。
3. **无损优先**：任何失败（目录只读 / JSON 损坏 / 并发写入）只记日志并返回
   安全默认值，**绝不抛异常**，不影响对话主链路；写入采用"临时文件 + 原子替换"。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
__all__ = ["multi_topic_enabled", "default_sid", "max_topics", "history_dir", "index_path", "sanitize_topic_id", "sanitize_title", "new_topic_id", "load_index", "save_index", "list_topics", "get_current", "ensure_topic", "create_topic", "touch_topic", "set_current", "rename_topic", "deleted_dir", "deletable", "delete_topic", "topic_history_path", "topic_message_count"]

try:  # 运行期配置对象（不可用时全部按默认值 → 视为关闭）
    from backend import config as _config
except Exception:  # noqa: BLE001
    _config = None

logger = logging.getLogger("ire_agi.topic_store")

_INDEX_NAME = "topics.json"
_FALLBACK_SID = "global"
_MAX_TITLE_LEN = 40
_MAX_SID_LEN = 80
# 与 cognitive._topic_path 原内联实现逐位一致的安全化规则
_UNSAFE_SID_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
_UNSAFE_TITLE_RE = re.compile(r"[\r\n\t]+")


# ----------------------------------------------------------------------
# 配置（运行期动态读取）
# ----------------------------------------------------------------------
def _cfg(name: str, default: Any) -> Any:
    """运行期读取配置项（缺失 / 异常回退默认值，绝不抛异常）。"""
    try:
        return getattr(_config, name, default)
    except Exception:  # noqa: BLE001
        return default


def multi_topic_enabled() -> bool:
    """多话题总开关（运行期动态读取；异常视为关闭）。"""
    try:
        return bool(_cfg("MULTI_TOPIC_ENABLED", False))
    except Exception:  # noqa: BLE001
        return False


def default_sid() -> str:
    """默认话题 id（已安全化）。"""
    try:
        _raw = str(_cfg("MULTI_TOPIC_DEFAULT_SID", _FALLBACK_SID) or _FALLBACK_SID)
    except Exception:  # noqa: BLE001
        _raw = _FALLBACK_SID
    return sanitize_topic_id(_raw)


def max_topics() -> int:
    """话题数量上限（非法值回退 50）。"""
    try:
        _n = int(_cfg("MULTI_TOPIC_MAX_TOPICS", 50) or 50)
    except Exception:  # noqa: BLE001
        _n = 50
    return _n if _n > 0 else 50


def history_dir() -> Path:
    """话题历史目录（与 cognitive 分文件桶同源同目录；相对路径按 data 解析）。"""
    try:
        _raw = str(_cfg("MULTI_TOPIC_HISTORY_DIR", "chat_history_sessions") or
                   "chat_history_sessions")
    except Exception:  # noqa: BLE001
        _raw = "chat_history_sessions"
    _p = Path(_raw)
    if not _p.is_absolute():
        try:
            _base = Path(str(_cfg("DATA_DIR", "data")))
        except Exception:  # noqa: BLE001
            _base = Path("data")
        _p = _base / _p
    return _p


def index_path() -> Path:
    """话题元数据索引文件路径（与分文件历史同目录）。"""
    return history_dir() / _INDEX_NAME


# ----------------------------------------------------------------------
# 话题 id / 标题安全化
# ----------------------------------------------------------------------
def sanitize_topic_id(session_id: Any) -> str:
    """把任意 session_id 规整为可安全用作文件名的**话题 id**（唯一真源）。

    规则（与改造前 cognitive._topic_path 内联实现逐位一致，**不做前置 strip**）：
    非法字符 ``\\ / : * ? " < > |`` 与 C0 控制符 -> ``_``；随后裁剪两端空格与点；
    空串回退默认 id；超长截断到 80 字符。
    """
    try:
        _sid = "" if session_id is None else str(session_id)
    except Exception:  # noqa: BLE001
        _sid = ""
    _safe = _UNSAFE_SID_RE.sub("_", _sid).strip(" .")
    if not _safe:
        return _FALLBACK_SID
    return _safe[:_MAX_SID_LEN]


def sanitize_title(title: Any, fallback: str = "") -> str:
    """话题标题规整：去换行 / 去首尾空白 / 限长 40；空则回退。"""
    try:
        _t = "" if title is None else str(title)
    except Exception:  # noqa: BLE001
        _t = ""
    _t = _UNSAFE_TITLE_RE.sub(" ", _t).strip()
    if not _t:
        _t = str(fallback or "").strip()
    return _t[:_MAX_TITLE_LEN]


def new_topic_id() -> str:
    """生成新话题 id（时间戳 + 随机后缀，避免同名冲突）。"""
    try:
        _ts = time.strftime("%Y%m%d%H%M%S")
    except Exception:  # noqa: BLE001
        _ts = str(int(time.time()))
    _rnd = os.urandom(3).hex()
    return sanitize_topic_id(f"topic_{_ts}_{_rnd}")


# ----------------------------------------------------------------------
# 索引读写（原子写 + 永不抛异常）
# ----------------------------------------------------------------------
def _now_text() -> str:
    """本地时间文本（ASCII 格式串，避免中文格式符编码问题）。"""
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%S")
    except Exception:  # noqa: BLE001
        return ""


def _empty_index() -> Dict[str, Any]:
    _sid = default_sid()
    return {"version": 1, "updated_at": _now_text(), "current": _sid,
            "topics": [{"id": _sid, "title": "默认话题",
                        "created_at": _now_text(), "updated_at": _now_text()}]}


def _norm_topic(item: Any) -> Optional[Dict[str, Any]]:
    """把索引中的一条记录规整成合法话题项；非法返回 None。"""
    if not isinstance(item, dict):
        return None
    _sid = sanitize_topic_id(item.get("id"))
    if not _sid:
        return None
    return {
        "id": _sid,
        "title": sanitize_title(item.get("title"), fallback=_sid),
        "created_at": str(item.get("created_at") or _now_text()),
        "updated_at": str(item.get("updated_at") or _now_text()),
    }


def load_index() -> Dict[str, Any]:
    """读取话题索引（文件缺失 / 损坏 / 无 topics 字段 → 返回含默认话题的空索引）。

    返回结构：``{"version", "updated_at", "current", "topics": [...]}``；
    topics 已去重（同 id 保留首条）并按 ``updated_at`` 倒序（最新在前）。
    """
    _idx = {"version": 1, "updated_at": _now_text(),
            "current": default_sid(), "topics": []}
    _raw: Any = None
    try:
        _p = index_path()
        if _p.exists():
            _raw = json.loads(_p.read_text(encoding="utf-8-sig"))
    except Exception as _exc:  # noqa: BLE001
        logger.warning("话题索引读取失败（按空索引处理）: %s", _exc)
        _raw = None
    if isinstance(_raw, dict):
        _seen: set = set()
        _items: List[Dict[str, Any]] = []
        for _it in (_raw.get("topics") or []):
            _t = _norm_topic(_it)
            if _t is None or _t["id"] in _seen:
                continue
            _seen.add(_t["id"])
            _items.append(_t)
        _items.sort(key=lambda t: str(t.get("updated_at") or ""), reverse=True)
        # 载入不做数量裁剪（裁剪只发生在新建时），避免历史话题被静默丢弃
        _idx["topics"] = _items
        _idx["current"] = sanitize_topic_id(_raw.get("current") or default_sid())
        _idx["updated_at"] = str(_raw.get("updated_at") or _now_text())
        try:
            _idx["version"] = int(_raw.get("version", 1) or 1)
        except Exception:  # noqa: BLE001
            _idx["version"] = 1
    # 默认话题必须在列表中（否则界面无法呈现"当前话题"）
    _def = default_sid()
    if not any(t["id"] == _def for t in _idx["topics"]):
        _idx["topics"].append({"id": _def, "title": "默认话题",
                               "created_at": _now_text(),
                               "updated_at": _now_text()})
    return _idx


def save_index(index: Dict[str, Any]) -> bool:
    """原子写话题索引（临时文件 + os.replace）；失败只记日志并返回 False。"""
    try:
        _idx = dict(index or {})
        _idx["updated_at"] = _now_text()
        _idx.setdefault("version", 1)
        if not isinstance(_idx.get("topics"), list):
            _idx["topics"] = []
        _p = index_path()
        _p.parent.mkdir(parents=True, exist_ok=True)
        _tmp = _p.with_name(_p.name + ".tmp")
        _tmp.write_text(json.dumps(_idx, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        os.replace(str(_tmp), str(_p))
        return True
    except Exception as _exc:  # noqa: BLE001
        logger.warning("话题索引写入失败: %s", _exc)
        return False


# ----------------------------------------------------------------------
# 话题操作
# ----------------------------------------------------------------------
def _find(index: Dict[str, Any], sid: str) -> Optional[Dict[str, Any]]:
    for _t in index.get("topics") or []:
        if _t.get("id") == sid:
            return _t
    return None


def list_topics() -> List[Dict[str, Any]]:
    """话题列表（默认话题置顶，其余按最近使用倒序）。"""
    _idx = load_index()
    _def = default_sid()
    _items = list(_idx.get("topics") or [])
    _items.sort(key=lambda t: (t.get("id") != _def,
                               -_ts_rank(t.get("updated_at"))))
    return _items


def _ts_rank(text: Any) -> float:
    """把 ISO 文本时间转成可比较数值（解析失败按 0）。"""
    _s = str(text or "")
    try:
        return time.mktime(time.strptime(_s[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:  # noqa: BLE001
        return 0.0


def get_current() -> str:
    """当前话题 id（索引中的 current，缺失回退默认话题）。"""
    try:
        return sanitize_topic_id(load_index().get("current") or default_sid())
    except Exception:  # noqa: BLE001
        return default_sid()


def ensure_topic(sid: Any, title: Any = None, *, touch: bool = True) -> Dict[str, Any]:
    """确保话题存在（不存在则登记），返回该话题记录；失败返回安全占位。"""
    _sid = sanitize_topic_id(sid)
    try:
        _idx = load_index()
        _t = _find(_idx, _sid)
        if _t is None:
            _t = {"id": _sid, "title": sanitize_title(title, fallback=_sid),
                  "created_at": _now_text(), "updated_at": _now_text()}
            _idx["topics"] = [_t] + list(_idx.get("topics") or [])
        elif title:
            _t["title"] = sanitize_title(title, fallback=_t.get("title") or _sid)
        if touch:
            _t["updated_at"] = _now_text()
        _idx["current"] = _sid
        save_index(_idx)
        return _t
    except Exception as _exc:  # noqa: BLE001
        logger.warning("ensure_topic 失败: %s", _exc)
        return {"id": _sid, "title": sanitize_title(title, fallback=_sid),
                "created_at": _now_text(), "updated_at": _now_text()}


def create_topic(title: Any = None) -> Optional[Dict[str, Any]]:
    """新建话题并置为当前；超出上限返回 None（调用方提示用户）。"""
    try:
        _idx = load_index()
        if len(_idx.get("topics") or []) >= max_topics():
            logger.warning("话题数量已达上限 %d，拒绝新建", max_topics())
            return None
        _sid = new_topic_id()
        _t = {"id": _sid,
              "title": sanitize_title(title, fallback=f"话题 {len(_idx['topics']) + 1}"),
              "created_at": _now_text(), "updated_at": _now_text()}
        _idx["topics"] = [_t] + list(_idx.get("topics") or [])
        _idx["current"] = _sid
        save_index(_idx)
        return _t
    except Exception as _exc:  # noqa: BLE001
        logger.warning("create_topic 失败: %s", _exc)
        return None


def touch_topic(sid: Any, title: Any = None) -> bool:
    """刷新话题最近使用时间（不存在则登记）；失败返回 False。"""
    try:
        _sid = sanitize_topic_id(sid)
        _idx = load_index()
        _t = _find(_idx, _sid)
        if _t is None:
            _t = {"id": _sid, "title": sanitize_title(title, fallback=_sid),
                  "created_at": _now_text(), "updated_at": _now_text()}
            _idx["topics"] = [_t] + list(_idx.get("topics") or [])
        _t["updated_at"] = _now_text()
        save_index(_idx)
        return True
    except Exception:  # noqa: BLE001
        return False


def set_current(sid: Any) -> bool:
    """登记当前话题（自动补登记未知话题）；失败返回 False。"""
    try:
        _sid = sanitize_topic_id(sid)
        _idx = load_index()
        _t = _find(_idx, _sid)
        if _t is None:
            _t = {"id": _sid, "title": _sid, "created_at": _now_text(),
                  "updated_at": _now_text()}
            _idx["topics"] = [_t] + list(_idx.get("topics") or [])
        _t["updated_at"] = _now_text()
        _idx["current"] = _sid
        return save_index(_idx)
    except Exception:  # noqa: BLE001
        return False


def rename_topic(sid: Any, title: Any) -> bool:
    """重命名话题；空标题 / 话题不存在返回 False。"""
    try:
        _sid = sanitize_topic_id(sid)
        _new = sanitize_title(title)
        if not _new:
            return False
        _idx = load_index()
        _t = _find(_idx, _sid)
        if _t is None:
            return False
        _t["title"] = _new
        _t["updated_at"] = _now_text()
        return save_index(_idx)
    except Exception:  # noqa: BLE001
        return False


# ----------------------------------------------------------------------
# 阶段3c（2026-09-29）：删除话题
# ----------------------------------------------------------------------
_DELETED_DIR_NAME = "_deleted"


def deleted_dir() -> Path:
    """已删除话题的历史归档目录（话题历史目录下的**子目录**）。

    刻意放在子目录：``cognitive._load_all_topic_buckets`` / ``_local_history_files``
    只扫描历史目录**顶层**的 ``*.jsonl``，归档到子目录的历史不会被下次启动
    重新识别为"仍然存在的话题"（防复活）。
    """
    return history_dir() / _DELETED_DIR_NAME


def deletable(sid: Any) -> Dict[str, Any]:
    """判断话题是否可删除：``{"ok": bool, "reason": str, "title": str}``。"""
    _out = {"ok": False, "reason": "", "title": ""}
    try:
        _sid = sanitize_topic_id(sid)
        if not _sid:
            _out["reason"] = "话题 id 无效"
            return _out
        if _sid == default_sid():
            _out["reason"] = "默认话题不可删除"
            return _out
        _t = _find(load_index(), _sid)
        if _t is None:
            _out["reason"] = "话题不存在"
            return _out
        _out["ok"] = True
        _out["title"] = str(_t.get("title") or _sid)
    except Exception as _exc:  # noqa: BLE001
        logger.warning("deletable 判定失败: %s", _exc)
        _out["ok"] = False
        _out["reason"] = "话题索引不可用"
    return _out


def _archive_topic_history(sid: str) -> str:
    """把话题历史分文件**移动**到 ``_deleted/`` 归档；返回归档路径（无文件返回 ""）。

    语义为"移出可扫描范围"而非物理销毁：文件仍可在磁盘上人工找回，但不再被
    任何读取路径扫描到。失败只记日志（元数据仍会删除，历史文件保留原处）。
    """
    try:
        _src = topic_history_path(sid)
        if not _src.is_file():
            return ""
        _dir = deleted_dir()
        _dir.mkdir(parents=True, exist_ok=True)
        _dst = _dir / (f"{sanitize_topic_id(sid)}."
                       f"{time.strftime('%Y%m%d_%H%M%S')}.jsonl")
        os.replace(str(_src), str(_dst))
        return str(_dst)
    except Exception as _exc:  # noqa: BLE001
        logger.warning("话题历史归档失败（元数据已删除，历史文件保留原处）: %s", _exc)
        return ""


def delete_topic(sid: Any) -> Dict[str, Any]:
    """删除话题：清理索引元数据 + 归档历史分文件，并给出应切换到的话题。

    返回 ``{"ok", "reason", "deleted_id", "title", "next_id", "archived_to",
    "message_count"}``；**永不抛异常**（失败以 ok=False + reason 表达）。

    约定：
    * 默认话题（``MULTI_TOPIC_DEFAULT_SID``）不可删除（``deletable`` 拦截）；
    * 删除的是"当前话题"时，``next_id`` 取剩余话题中最近使用的一个
      （``load_index`` 已按 updated_at 倒序，默认话题恒在列表中兜底）；
    * 历史文件移到 ``<历史目录>/_deleted/`` 下（可人工找回，但不再被扫描）；
    * 本函数**只处理磁盘元数据**；``cognitive`` 侧的内存桶清理由调用方
      （GUI）随后调用 ``core.forget_session(sid)`` 完成，避免落盘复活。
    """
    _sid = sanitize_topic_id(sid)
    _res: Dict[str, Any] = {"ok": False, "reason": "", "deleted_id": _sid,
                            "title": "", "next_id": "", "archived_to": "",
                            "message_count": 0}
    _chk = deletable(_sid)
    if not _chk.get("ok"):
        _res["reason"] = str(_chk.get("reason") or "不可删除")
        return _res
    _res["title"] = str(_chk.get("title") or _sid)
    try:
        _idx = load_index()
        _idx["topics"] = [t for t in (_idx.get("topics") or [])
                          if t.get("id") != _sid]
        _cur = sanitize_topic_id(_idx.get("current") or default_sid())
        if _cur == _sid:
            # 剩余列表已按最近使用倒序（load_index 保证），首项即"下一个话题"
            _next = (sanitize_topic_id(_idx["topics"][0].get("id"))
                     if _idx["topics"] else default_sid())
            _idx["current"] = _next
        else:
            _next = _cur
        if not save_index(_idx):
            _res["reason"] = "话题索引写入失败"
            return _res
        _res["next_id"] = _next
        _res["message_count"] = topic_message_count(_sid)
        _res["archived_to"] = _archive_topic_history(_sid)
        _res["ok"] = True
        logger.info("已删除话题: %s（next=%s）", _sid[:32], _next[:32])
        return _res
    except Exception as _exc:  # noqa: BLE001
        logger.warning("delete_topic 失败: %s", _exc)
        _res["ok"] = False
        _res["reason"] = f"删除失败: {_exc}"
        return _res


def topic_history_path(sid: Any) -> Path:
    """话题对应的历史分文件路径（只读查询，不创建文件）。"""
    _sid = sanitize_topic_id(sid)
    return history_dir() / f"{_sid}.jsonl"


def topic_message_count(sid: Any) -> int:
    """统计话题历史文件中的对话条数（仅用于界面展示；异常返回 0）。"""
    try:
        _p = topic_history_path(sid)
        if not _p.is_file():
            return 0
        _n = 0
        with _p.open("r", encoding="utf-8") as _fh:
            for _line in _fh:
                _line = _line.strip()
                if not _line:
                    continue
                try:
                    _obj = json.loads(_line)
                except Exception:  # noqa: BLE001
                    continue
                if isinstance(_obj, dict) and _obj.get("role") in ("user", "assistant"):
                    _n += 1
        return _n
    except Exception:  # noqa: BLE001
        return 0


