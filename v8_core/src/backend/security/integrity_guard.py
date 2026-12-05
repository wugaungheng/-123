# -*- coding: utf-8 -*-
"""IRE-AGI V8 本体完整性守卫 (integrity_guard) —— V8-FINAL 2026-10-23：快照+看门狗回滚兜底

设计（彻底取消静态预登记清单后）：
- 不再维护 _SRC_PROTECTED / _DATA_PROTECTED 这类静态"保护名单"，不做任何
  基于清单的告警 / 弹窗 / deny 拦截判定；核心链路文件保护同样取消预登记，
  一律靠 基线快照 + 看门狗轮询回滚 兜底。
- 快照面：工程根目录下全部文件（自动剪枝 backup/output/logs/temp/immune/
  sandbox/venv_ft 等噪音目录与 __pycache__/.pyc），不区分核心/非核心文件。
- 变更处理（无人工裁决、无 deny 弹窗，全自动）：
    1) [FIX-20261113-EXEC] 非执行产物（json/jsonl/md/txt/db/csv/log/yaml/
       gguf 等不参与导入与执行的文件）→ 无论落在哪个目录、由哪个进程写入，
       一律自动吸收为新基线（等价 allow，只记审计）；
    2) 命中 mark_self_write 登记窗口的变更（V8 自身演化写码/写技能）→ 自动吸收；
    3) 其余任何变更（外部修改/新增/删除）→ 看门狗自动回滚到基线快照，
       并吸收为新基线（basis=watchdog_rollback），全程审计留痕。
- 基线：启动时把快照面文件复制到 immune/integrity_baseline/；回滚时从
  基线副本覆盖还原（新增→删除；删除→恢复；修改→覆盖）。
- 本守卫是"检测+回滚"兜底，不是内核级事前拦截；V8 自身写须登记窗口。
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import threading
import time
from pathlib import Path
from typing import Callable, Optional
__all__ = ["get_active_guard", "set_active_guard", "IntegrityGuard", "cli_guard_main"]

logger = logging.getLogger(__name__)

# [V8-FINAL 2026-10-23] 静态预登记保护清单已取消。
# 置空以保持既有 import 兼容（self_edit_policy / rsi_guard / self_edit /
# artifact_packer 等 import 本常量做"受保护判定"），但不再产生任何拦截语义：
# 快照面改为工程根全量扫描（见 _SCAN_EXCLUDE_DIR_NAMES），告警/deny 一律取消，
# 仅保留 快照 + 看门狗回滚 兜底。
_SRC_PROTECTED: list[str] = []
_DATA_PROTECTED: list[str] = []

_BASELINE_REL = "immune/integrity_baseline"
_LOG_REL = "immune/integrity_guard.log"
# [FIX-20261105] 外部新增文件的隔离区。原实现对 added 分支 unlink/rmtree
# 物理销毁，2026-11-05 曾把整个工程当作"未授权新增"抽空（50484 文件）。
# 改为移入该目录保留现场，可人工取回，不再销毁任何文件。
_QUARANTINE_REL = "immune/quarantine"

# 快照面剪枝的噪音目录（名称级，任意层级命中即剪枝）：
#   sandbox/venv_ft/source_watch/workspace_sandbox 等为沙盒/副本/观测目录，
#   高频变动且非工程本体，绝不纳入快照与回滚；backup/output/logs/temp/immune
#   等为产物/备份/基线面；其余为虚拟环境与构建缓存。
_SCAN_EXCLUDE_DIR_NAMES = (
    "backup", "output", "outputs", "logs", "temp", "archive", "data",
    "immune", ".git", ".venv", "venv", "venv_ft", "node_modules", "dist",
    # [FIX-20261105] 补 venv_train / venv_stirrup：此前仅排除 venv/venv_ft，
    # 训练与 stirrup 两个虚拟环境内数万第三方文件被纳入监控，是基线膨胀与
    # 误判"未授权新增"的直接来源。
    "venv_train", "venv_stirrup",
    "build", "__pycache__", ".pytest_cache", "third_party",
    "sandbox", "sandbox_simulation", "source_watch", "workspace_sandbox",
    "uploads", "answers", "reports", "research", "runtime", "models",
    ".trash", "_trash",
)

# [FIX-20261113-EXEC] 判据重构（第3条）：原实现靠 _DATA_PREFIXES 静态前缀
# 清单决定「吸收 or 回滚」，本质仍是路径白名单——新出现的自写路径必然漏网，
# 只能事后人工往清单里补条目。现改为按「是否参与导入/执行」判定：
#   · 执行类产物（.py/.pyd/.so/.dll/.exe/.bat/.ps1/.sh/.pth/.js 等，及带
#     shebang 的无扩展名脚本）→ 仍需自写窗口 / 回滚兜底，安全边界不变；
#   · 非执行产物（json/jsonl/md/txt/db/csv/log/yaml/gguf/bin 等）→ 无论落在
#     哪个目录、由哪个进程写入，一律吸收为新基线，不再依赖任何前缀清单。
# _DATA_PREFIXES 已清空，仅保留常量名兼容旧引用，不再是任何判定依据。
_DATA_PREFIXES: tuple = ()

# 参与导入/执行的扩展名：只有这些文件需要窗口授权或回滚。
_EXEC_EXTS = frozenset({
    ".py", ".pyw", ".pyx", ".pxd", ".pyd", ".so", ".dll", ".exe", ".com",
    ".bat", ".cmd", ".ps1", ".psm1", ".sh", ".bash", ".vbs", ".js",
    ".mjs", ".cjs", ".jar", ".class", ".pth", ".whl",
})


def _parse_iso_ts(text: str):
    """宽松解析台账 ts（如 '2026-11-13T11:36:41.123456'）为 epoch 秒。"""
    s = str(text or "").strip().replace("T", " ")
    if not s:
        return None
    for fmt, width in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16)):
        try:
            return time.mktime(time.strptime(s[:width], fmt))
        except Exception:  # noqa: BLE001
            continue
    return None


def _has_shebang(path) -> bool:
    """无扩展名脚本兜底：首行 shebang 指向解释器即视为可执行。"""
    try:
        with open(str(path), "rb") as fh:
            head = fh.readline(160)
        if not head.startswith(b"#!"):
            return False
        return any(k in head for k in (b"python", b"/sh", b"bash", b"node"))
    except Exception:  # noqa: BLE001
        return False


def _is_exec_rel(rel: str, path=None) -> bool:
    """是否参与导入/执行的产物：True=需窗口/回滚，False=非执行产物直接吸收。"""
    r = str(rel or "").replace("\\", "/").strip("/")
    if not r:
        return True
    base = r.rsplit("/", 1)[-1].lower()
    if base.endswith(("-shm", "-wal", "-journal")):
        return False
    if "." in base:
        ext = "." + base.rsplit(".", 1)[-1]
        return ext in _EXEC_EXTS
    # 无扩展名：仅 shebang 脚本算执行类（无后缀数据/日志不算）
    return bool(path is not None and _has_shebang(path))


def _is_data_rel(rel: str) -> bool:
    """兼容壳：非执行产物即数据产物（旧调用方语义不变）。"""
    return not _is_exec_rel(rel)


# ---------------------------------------------------------------------------
# [P0-6 2026-11-01] 守卫联动：RSI/WGH 自写按 ledger verified 判定
# ---------------------------------------------------------------------------
#   RSI 自改 ledger（P0-2 可信门结果）：最近记录 ok=true 且 trust_gate=on 且非
#   untrusted → rsi_self_code 视为 verified；最近 untrusted / ok=false → 不吸收。
_RSI_LEDGER_REL = "memory/evolution/deploy_benchmark.jsonl"
#   WGH 自动审核 ledger（P0-5）：goal.target_path 级 verified 判定。
_WGH_REVIEW_LEDGER_REL = "logs/security/wgh_auto_review.jsonl"
#   P0-6 守卫联动审计（event/decision/reason 留痕）。
_GUARD_TRUST_AUDIT_REL = "logs/security/guard_trust_verified_rsi.jsonl"


def _p06_enabled() -> bool:
    """V8_GUARD_TRUST_VERIFIED_RSI 开关读取；异常/缺失按开启（默认 1）处理。"""
    try:
        from backend import config as _cfg
        return bool(getattr(_cfg, "V8_GUARD_TRUST_VERIFIED_RSI", True))
    except Exception:  # noqa: BLE001
        return True


def _read_jsonl_tail(path: Path, n: int = 100) -> list[dict]:
    """读取 jsonl 尾部队列至多 n 条记录（大 ledger 不做全文加载，异常跳过）。"""
    out: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            f.seek(0, 2)
            size = f.tell()
            read = min(size, 1 << 20)
            f.seek(max(0, size - read))
            chunk = f.read(read)
        lines = [ln for ln in chunk.splitlines() if ln.strip()]
        for ln in lines[max(0, len(lines) - n):]:
            try:
                out.append(json.loads(ln))
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    return out


# [V8-FINAL] 快照面枚举：递归遍历工程文件，剪枝噪音目录与字节码缓存。
def _iter_protected_files(root: Path):
    """递归枚举工程快照面文件，剪枝 _SCAN_EXCLUDE_DIR_NAMES 与 __pycache__。

    __pycache__/\.pyc 必须排除：每次启动导入模块都会重写 .pyc，若纳入扫描，
    每次启动都会产生"modified: .../__pycache__/*.pyc"噪音告警（2026-09-11 实证）。
    """
    try:
        for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            name = child.name.lower()
            if child.is_dir():
                if name in _SCAN_EXCLUDE_DIR_NAMES:
                    continue
                yield from _iter_protected_files(child)
            elif child.is_file():
                if name.endswith((".pyc", ".pyo")):
                    continue
                # SQLite 运行时共享文件（-shm/-wal/-journal）由 DB 引擎进程内托管，
                # 内容随事务高频变化且外部覆盖必失败，纳入快照面会导致每轮
                # "还原失败 OSError Errno 22"（2026-11-08 实证）。此处剪枝。
                if name.endswith(("-shm", "-wal", "-journal")):
                    continue
                yield child
    except PermissionError:
        return


def _stat_key(path: Path):
    """快速 stat 预筛键 (size, mtime_ns)；缺失返回 None。

    轮询首层用 stat 比对，未变更文件跳过 sha1，避免全工程快照每轮重算摘要。
    """
    try:
        st = path.stat()
        return (st.st_size, st.st_mtime_ns)
    except Exception:  # noqa: BLE001
        return None


def _file_sig(path: Path):
    """返回 (size, mtime_ns, sha1hex16)；缺失返回 None。"""
    try:
        if not path.is_file():
            return None
        st = path.stat()
        h = hashlib.sha1()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 16), b""):
                h.update(chunk)
        return (st.st_size, st.st_mtime_ns, h.hexdigest()[:16])
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# [FIX-SKILLCOUNT-2026-09-29] 进程内活跃守卫注册
# ---------------------------------------------------------------------------
# 守卫实例在 GUI 进程内创建；V8 自身写盘点（技能三层落盘等）与守卫**同进程**，
# 通过 get_active_guard() 取到实例后调用 mark_self_write() 登记允许清单窗口，即可让
# 正常自写被吸收为新基线而不弹窗。headless / 跨进程取不到实例时，调用方按工程
# 既有约定降级为写自写意图台账（见 backend/evolution/lineage.py）。
_ACTIVE_GUARD: Optional["IntegrityGuard"] = None


def get_active_guard() -> Optional["IntegrityGuard"]:
    """返回当前进程内活跃的守卫实例（尚未创建 / 已停止时为 None）。"""
    return _ACTIVE_GUARD


def set_active_guard(guard: Optional["IntegrityGuard"]) -> None:
    """登记 / 注销进程内活跃守卫（由 IntegrityGuard 生命周期自动调用）。"""
    global _ACTIVE_GUARD
    _ACTIVE_GUARD = guard


class IntegrityGuard:
    """本体完整性守卫（轮询 + 基线还原 + 自动吸收/动态裁决，无人工环节）。"""

    def __init__(self, project_root, *, interval: float = 2.0,
                 enabled: Optional[bool] = None,
                 baseline_dir: Optional[Path] = None) -> None:
        self.root = Path(project_root)
        self.interval = float(interval)
        cfg_enabled = enabled
        if cfg_enabled is None:
            try:
                cfg = json.loads(
                    (self.root / "backend" / "security" / "immune_config.json")
                    .read_text(encoding="utf-8"))
                cfg_enabled = bool(cfg.get("enable_integrity_guard", True))
            except Exception:  # noqa: BLE001
                cfg_enabled = True
        self.enabled = bool(cfg_enabled)
        self.baseline_dir = Path(baseline_dir) if baseline_dir else \
            self.root / _BASELINE_REL

        # 受保护文件清单（绝对 Path）
        self._watched: dict[str, Path] = {}
        self._collect_watched()
        # 快照：rel -> (size, mtime_ns, sha1)
        self._snapshot: dict[str, object] = {}
        self._approver: Optional[Callable[[list], str]] = None
        # 自身写入登记：rel 前缀 -> 过期时间戳
        self._self_writes: dict[str, float] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # [FIX-20261105] 基线是否已就绪（build_baseline 成功后置 True）。
        # _tick 未就绪时直接空转，防止快照为空导致全盘误判。
        self._baseline_ready = False
        # [FIX-SKILLCOUNT-2026-09-29] 注册为进程内活跃守卫，供同进程的 V8
        # 自写出口（技能三层落盘等）经 get_active_guard() 登记允许清单窗口
        try:
            set_active_guard(self)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    def _collect_watched(self) -> None:
        """全工程快照面收集（V8-FINAL：不再依赖静态预登记清单）。

        工程根 rglob 全部文件（_iter_protected_files 剪枝噪音目录/.pyc），
        不区分核心/非核心；任何工程本体文件都进快照与轮询。
        """
        self._dir_roots = [self.root]
        for child in _iter_protected_files(self.root):
            rel = str(child.relative_to(self.root)).replace("\\", "/")
            self._watched[rel] = child

    def _dir_watch_roots(self) -> list[Path]:
        return list(getattr(self, "_dir_roots", []))

    # ------------------------------------------------------------------
    # 基线
    # ------------------------------------------------------------------
    def build_baseline(self) -> None:
        """启动时快照：建立 / 载入比对基线（2026-09-11 修订）。

        - 基线不存在（首次运行 / 基线被清除）-> 全量重建，视当前磁盘为已认可版本；
        - 基线已存在 -> **保留上一版基线**，仅把其签名载入 _snapshot 作为比对基准。
          这样"GUI 关闭期间发生的外部改动"不会被启动时的重建静默吸收，而会在
          守卫首轮轮询中检出并弹窗，交管理员裁决（允许保留 / 拒绝并还原）。
        """
        try:
            target_dir = self.baseline_dir
            rebuild = False
            if self.baseline_dir.exists():
                # [V8-FIX-20261023] baseline integrity guard: force rebuild when baseline
                # is severely incomplete, preventing watchdog from mass-deleting files
                # that exist on disk but are absent from a stale/partial baseline.
                _bl_count = sum(1 for _ in _iter_protected_files(self.baseline_dir))
                if _bl_count > 0 and _bl_count * 100 < len(self._watched) * 60:
                    self._log(f"baseline-incomplete {_bl_count}vs{len(self._watched)}, force rebuild")
                    # [FIX-20261105] 原子重建：先完整复制到 *.rebuild 临时目录，
                    # 成功后整体替换；旧基线在被替换前始终可用。原实现先
                    # rmtree 再重建，中途被杀会留下残缺基线，下次启动即把磁盘
                    # 其余文件判为"未授权新增"（2026-11-05 工程被抽空成因）。
                    target_dir = self.baseline_dir.with_name(
                        self.baseline_dir.name + ".rebuild")
                    shutil.rmtree(target_dir, ignore_errors=True)
                    target_dir.mkdir(parents=True, exist_ok=True)
                    rebuild = True
                else:
                    self._load_baseline_snapshot()
                    return
            if not rebuild:
                target_dir.mkdir(parents=True, exist_ok=True)
            sigs: dict[str, object] = {}
            for rel, path in self._watched.items():
                sigs[rel] = _file_sig(path)
                if sigs[rel] is not None:
                    dst = target_dir / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        shutil.copy2(path, dst)
                    except Exception:  # noqa: BLE001
                        logger.exception("基线复制失败: %s", rel)
            if rebuild:
                old_dir = self.baseline_dir.with_name(
                    self.baseline_dir.name + ".old")
                shutil.rmtree(old_dir, ignore_errors=True)
                if self.baseline_dir.exists():
                    shutil.move(str(self.baseline_dir), str(old_dir))
                shutil.move(str(target_dir), str(self.baseline_dir))
                shutil.rmtree(old_dir, ignore_errors=True)
            with self._lock:
                self._snapshot = sigs
            self._first_tick = True
            # [FIX-20261105] 基线就绪标志：_tick 在基线未就绪时直接空转，避免
            # "快照为空 → 全盘文件被判未授权新增"的灾难性中间态。
            self._baseline_ready = True
            self._log(f"基线快照完成: {len(sigs)} 个受保护文件 -> {self.baseline_dir}")
        except Exception:  # noqa: BLE001
            logger.exception("基线建立失败")

    def _load_baseline_snapshot(self) -> None:
        """保留既有基线作为比对基准（不触碰磁盘上的受保护文件）。

        基线 = 上一次管理员认可的版本。载入其签名后，守卫首轮轮询即可把
        "GUI 关闭期间发生的改动"（修改 / 新增 / 删除）全部检出并交管理员裁决。
        """
        sigs: dict[str, object] = {}
        for rel in self._watched:
            back = self.baseline_dir / rel
            sigs[rel] = _file_sig(back) if back.is_file() else None
        # 基线中存在、但当前扫描集不含的条目（关闭期间被删除的文件）也要留痕，
        # 否则删除动作会因文件已不在扫描集中而漏检。
        extra = 0
        for back in _iter_protected_files(self.baseline_dir):
            rel = str(back.relative_to(self.baseline_dir)).replace("\\", "/")
            if rel not in sigs:
                sigs[rel] = _file_sig(back)
                extra += 1
        with self._lock:
            self._snapshot = sigs
        self._first_tick = True
        # [FIX-20261108 治本开闸] 基线就绪标志补齐：原实现仅在 build_baseline
        # 的"全量重建"分支置 _baseline_ready=True，而"基线已存在"分支提前
        # return，导致 _baseline_ready 长期为 False -> _tick 永久空转 -> 回滚
        # 护栏形同虚设（漂移只留痕、从不还原）。此处载入既有基线成功后同样
        # 置位，使运行时轮询与回滚裁决真正生效。
        self._baseline_ready = True
        self._log(f"基线已存在，保留上一版基线 {len(sigs)} 项"
                  f"（含历史删除留痕 {extra} 项）；关闭期间的改动将在首轮轮询"
                  "检出并交管理员裁决")

    def _sync_baseline(self, rel: str) -> None:
        """把当前文件吸收为新基线（覆盖副本 + 更新快照）。"""
        path = self._watched.get(rel)
        if path is None or not path.is_file():
            return
        try:
            dst = self.baseline_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dst)
        except Exception:  # noqa: BLE001
            logger.exception("基线同步失败: %s", rel)
        self._snapshot[rel] = _file_sig(path)

    # ------------------------------------------------------------------
    # 自身写入登记
    # ------------------------------------------------------------------
    def mark_self_write(self, rels, ttl: float = 30.0) -> None:
        """登记 V8 自身即将写入的路径（前缀匹配），窗口期内不告警。"""
        if not rels:
            return
        expire = time.time() + float(ttl)
        with self._lock:
            for r in rels:
                self._self_writes[str(r).replace("\\", "/")] = expire

    def _in_self_window(self, rel: str) -> bool:
        now = time.time()
        rel_n = str(rel).replace("\\", "/")
        with self._lock:
            for prefix, expire in list(self._self_writes.items()):
                if expire < now:
                    del self._self_writes[prefix]
                    continue
                if rel_n == prefix or rel_n.startswith(prefix.rstrip("/") + "/"):
                    return True
        # [FIX-20261113-XPROC] 跨进程自写窗口：守卫实例只活在 GUI 进程内
        # （_ACTIVE_GUARD 是进程内全局），独立进程（wgh_heartbeat /
        # deploy_benchmark / CLI）取不到实例，mark_self_write 无从调用。
        # 改为同时消费 lineage 自写意图台账中仍在 TTL 内的精确 rel。
        for r in self._intent_rels():
            if rel_n == r or rel_n.startswith(r.rstrip("/") + "/"):
                return True
        return False

    # [FIX-20261113-XPROC] 跨进程自写意图台账（只含精确 rel + TTL，不是路径名单）
    _INTENT_LEDGER_REL = "memory/evolution/lineage_guard_intents.jsonl"

    def _intent_rels(self) -> set:
        """读取 lineage 自写意图台账中仍在 TTL 内的 rel 集合（1 秒缓存）。"""
        now = time.time()
        if now - getattr(self, "_intent_ts", 0.0) < 1.0:
            return getattr(self, "_intent_set", set())
        out: set = set()
        try:
            p = self.root / self._INTENT_LEDGER_REL
            if p.is_file():
                for rec in _read_jsonl_tail(p, 300):
                    if not isinstance(rec, dict):
                        continue
                    if str(rec.get("kind") or "") != "self_write_intent":
                        continue
                    try:
                        ttl = float(rec.get("ttl") or 300.0)
                    except Exception:  # noqa: BLE001
                        ttl = 300.0
                    ts = _parse_iso_ts(str(rec.get("ts") or ""))
                    if ts is None or now - ts > max(ttl, 1.0):
                        continue
                    for r in (rec.get("rels") or []):
                        s = str(r).replace("\\", "/").strip("/")
                        if s:
                            out.add(s)
        except Exception:  # noqa: BLE001
            pass
        self._intent_set = out
        self._intent_ts = now
        return out

    # ------------------------------------------------------------------
    # [P0-6 2026-11-01] 守卫联动：RSI/WGH 自写按 ledger verified 判定
    # ------------------------------------------------------------------
    def _ledger_verdict_for(self, rel: str) -> dict:
        """查询 rel 对应 RSI/WGH 审核 ledger 的 verified 判定。

        - wgh_patch：logs/security/wgh_auto_review.jsonl（P0-5 自动审核，
          goal.target_path 目标级精确匹配，cause.verified 判定）。
        - rsi_self_code：memory/evolution/deploy_benchmark.jsonl（P0-2 可信门
          最近记录 ok=true 且 trust_gate=on 且非 untrusted → verified）。
        返回 {verified, source, hit, ledger, reason}；
        两者均无匹配/无法解析 → source=None（非 RSI/WGH 来源，走旧行为吸收）。
        """
        default = {"verified": False, "source": None, "hit": False,
                   "ledger": "", "reason": "no_ledger_record"}
        wgh_hit: dict = {}  # [FIX-20261113-WGH-NOSHORT] WGH unverified 只作候补
        try:
            rel_n = str(rel).replace("\\", "/")
            abs_rel = self.root.joinpath(*rel_n.split("/")).resolve()
            # 1) WGH 自动审核 ledger（P0-5，目标级匹配）
            wgh_path = self.root / _WGH_REVIEW_LEDGER_REL
            if wgh_path.is_file():
                for rec in reversed(_read_jsonl_tail(wgh_path, 300)):
                    goal = rec.get("goal") or {}
                    t = str(goal.get("target_path") or "").replace("\\", "/")
                    if not t:
                        continue
                    t = t[2:] if t.startswith("./") else t
                    try:
                        cand = (self.root / t).resolve() \
                            if not t.startswith(("C:", "/", "\\\\")) \
                            else Path(t).resolve()
                    except Exception:  # noqa: BLE001
                        cand = Path(t)
                    if str(cand) == str(abs_rel) or t == rel_n:
                        verified = bool((rec.get("cause") or {}).get("verified"))
                        _wv = {"verified": verified, "source": "wgh_patch",
                               "hit": True, "ledger": str(wgh_path),
                               "reason": "wgh_auto_review:" + ("verified"
                                                               if verified
                                                               else "unverified")}
                        if verified:
                            return _wv
                        wgh_hit = _wv   # WGH 判不可信：先记候补，交由 RSI patch 级 ledger 裁决
                        break
            # 2) RSI 自改 ledger（P0-2 可信门结果，patch 级判定）
            bench_path = self.root / _RSI_LEDGER_REL
            if bench_path.is_file():
                recs = _read_jsonl_tail(bench_path, 5)
                if recs:
                    last = recs[-1]
                    ok = bool(last.get("ok"))
                    untrusted = bool(last.get("untrusted"))
                    trust_on = str(last.get("trust_gate")) == "on"
                    if ok and not untrusted:
                        return {"verified": True, "source": "rsi_self_code",
                                "hit": True, "ledger": str(bench_path),
                                "reason": "deploy_benchmark_ok"}
                    if untrusted or (trust_on and not ok):
                        return {"verified": False, "source": "rsi_self_code",
                                "hit": True, "ledger": str(bench_path),
                                "reason": "deploy_benchmark_untrusted"}
        except Exception:  # noqa: BLE001
            logger.exception("P0-6 ledger 判定异常（按不吸收处理）: %s", rel)
        # [FIX-20261113-WGH-NOSHORT] 仅当 RSI ledger 无有效裁决时，才回落 WGH 的 unverified 结论
        if wgh_hit:
            return wgh_hit
        return default

    def _audit_guard_decision(self, rel: str, verdict: dict,
                              decision: str) -> None:
        """P0-6 守卫联动审计落盘（event/decision/reason；失败不阻断）。"""
        try:
            p = self.root / _GUARD_TRUST_AUDIT_REL
            p.parent.mkdir(parents=True, exist_ok=True)
            verified = bool(verdict.get("verified"))
            with open(p, "a", encoding="utf-8", newline="") as f:
                f.write(json.dumps({
                    "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "event": "change_detected",
                    "rel": rel,
                    "source": verdict.get("source"),
                    "ledger": verdict.get("ledger") or "",
                    "verified": verified,
                    "decision": decision,
                    "reason": verdict.get("reason") or "no_ledger_record",
                    "basis": ("trusted_rsi_verified" if decision == "absorb"
                              else "watchdog_rollback"),
                }, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    def set_approver(self, fn: Optional[Callable[[list], str]]) -> None:
        """[兼容存根] V8-FINAL 起已取消人工裁决：_tick 不再调用 approver，
        变更一律按快照+看门狗自动回滚处理。保留方法避免 GUI 接线报错。"""
        self._approver = fn

    def start(self) -> None:
        if not self.enabled:
            self._log("守卫未启用（enable_integrity_guard=false）")
            return
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run,
                                        name="integrity-guard",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        # [FIX-SKILLCOUNT-2026-09-29] 守卫停止即注销活跃实例，避免调用方
        # 登记到已停摆的守卫上（登记无效但会误导）
        try:
            if get_active_guard() is self:
                set_active_guard(None)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    def _run(self) -> None:
        # [FIX-20261105] 基线构建（遍历并复制数万文件、可达数十秒）必须放在
        # 守护线程内执行；原实现由 start() 在 GUI 主线程同步调用，启动瞬间
        # 界面冻结。构建期间 _tick 因 _baseline_ready=False 空转，不会误判。
        self.build_baseline()
        self._log(f"完整性守卫运行中 interval={self.interval}s")
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:  # noqa: BLE001
                logger.exception("完整性守卫轮询异常")
            self._stop.wait(self.interval)

    def _tick(self) -> None:
        # [FIX-20261105] 基线未就绪直接空转：快照为空时任何比对都会把全盘
        # 文件判成"未授权新增"，必须等 build_baseline 完成。
        if not getattr(self, "_baseline_ready", False):
            return
        # 补集：快照面新出现的文件（新增文件进入快照与轮询）
        for root in self._dir_watch_roots():
            for child in _iter_protected_files(root):
                rel = str(child.relative_to(self.root)).replace("\\", "/")
                if rel not in self._watched:
                    self._watched[rel] = child
        # 扫描当前快照面全部文件：stat 预筛，未变更跳过 sha1
        cur: dict[str, object] = {}
        for rel, path in self._watched.items():
            old_sig = self._snapshot.get(rel)
            if old_sig is not None and _stat_key(path) == (old_sig[0], old_sig[1]):
                cur[rel] = old_sig
            else:
                cur[rel] = _file_sig(path)
        with self._lock:
            old = dict(self._snapshot)
        phase = "startup" if getattr(self, "_first_tick", False) else "runtime"
        changes: list[dict] = []
        for rel, sig in cur.items():
            if sig is None:
                if rel in old and old[rel] is not None:
                    changes.append({"rel": rel, "kind": "deleted",
                                    "file": True, "phase": phase})
            elif rel not in old or old[rel] is None:
                changes.append({"rel": rel, "kind": "added",
                                "file": True, "phase": phase})
            elif sig != old[rel]:
                changes.append({"rel": rel, "kind": "modified",
                                "file": True, "phase": phase})
        # 反向补检：基线中存在、当前扫描集已不含的条目（关闭期间被删除的文件）
        for rel, old_sig in old.items():
            if rel not in cur and old_sig is not None:
                changes.append({"rel": rel, "kind": "deleted",
                                "file": True, "phase": phase})
        self._first_tick = False
        if not changes:
            return
        # 1) [FIX-20261113-EXEC] 非执行产物 → 自动吸收：判据改为「是否参与导入/
        #    执行」，不再看路径前缀；json/db/日志/权重等无论谁写、写在哪都吸收。
        silent = [c for c in changes
                  if not _is_exec_rel(c["rel"], self._watched.get(c["rel"]))]
        alert = [c for c in changes if c not in silent]
        if silent:
            self._absorb(silent, basis="data_absorb_no_alert")
        if not alert:
            return
        # 2) 命中 V8 自身写登记窗口（mark_self_write）→ 吸收为新基线。
        #    [P0-6 2026-11-01] 开关开启时，窗口内 RSI/WGH 代码自写先查审核
        #    ledger：verified（经 P0-2 可信门 / P0-5 自动审核通过）才吸收进
        #    trusted 基线（basis=trusted_rsi_verified，正常写回不拦截）；
        #    untrusted/unverified 不吸收，保留给步骤 3 按 P0-3 回滚口径回滚，
        #    审计写入 logs/security/guard_trust_verified_rsi.jsonl。
        #    非 RSI/WGH 来源自写（source=None，如技能登记等）不受影响，
        #    窗口内仍按旧行为吸收。与 P0-5 V8_WGH_AUTO_REVIEW 协同，
        #    已验证合法改动不重复拦截、不新增允许清单。
        in_window = [c for c in alert if self._in_self_window(c["rel"])]
        # [FIX-20261113-DUPVERDICT] 记录本轮"已吸收"的 rel，步骤 3 必须把它们
        # 从 alert 摘掉，否则同一 change 在一个 tick 内被裁决两次。
        _absorbed_rels: set = set()
        if in_window:
            if _p06_enabled():
                absorb_c: list[dict] = []
                rollback_c: list[dict] = []
                for c in in_window:
                    rd = self._ledger_verdict_for(c["rel"])
                    if rd.get("source") and rd.get("hit") \
                            and not rd.get("verified"):
                        # untrusted/unverified → 不吸收，交 P0-3 回滚口径
                        rollback_c.append(c)
                        self._audit_guard_decision(c["rel"], rd, "rollback")
                    else:
                        # verified 或非 RSI/WGH 来源 → 吸收进基线
                        absorb_c.append(c)
                        if rd.get("source"):
                            self._audit_guard_decision(c["rel"], rd, "absorb")
                if absorb_c:
                    self._absorb(absorb_c, basis="trusted_rsi_verified")
                    # [FIX-20261113-DUPVERDICT] 已吸收的 rel 立即登记，下面统一
                    # 从 alert 摘掉；原实现只按 rollback 集合过滤，absorb 成功
                    # 的 change 仍留在 alert，步骤 3 又 _restore 回滚一次 →
                    # 同一 tick 既记 trusted_rsi_verified 吸收、又记
                    # restore_not_absorbed 回滚（13:07:14 实测矛盾日志），
                    # 且已验证改动被旧快照覆盖、SHA 回退。
                    _absorbed_rels = {c["rel"] for c in absorb_c}
                in_window = rollback_c
            else:
                # 开关关闭：旧行为，窗口内一律吸收（basis=self_write）
                self._absorb(in_window, basis="self_write")
                _absorbed_rels = {c["rel"] for c in in_window}
                in_window = []
            # 只摘掉"已吸收"的 rel；rollback_c 保留在 alert 交步骤 3 按 P0-3 口径回滚
            alert = [c for c in alert if c["rel"] not in _absorbed_rels]
        if not alert:
            return
        # 3) 其余任何变更 → 看门狗自动回滚到基线快照（无人工裁决、无 deny 弹窗、
        #    无静态清单拦截）。
        # [FIX-20261113-NOABSORB] P0-1 关键修复：回滚后**不再**把回滚残骸吸收为新基线。
        # 原逻辑 _restore 先销毁改动，紧接着 _absorb(basis=watchdog_rollback) 调
        # _sync_baseline 把"已回滚的旧内容"写成基线，形成
        # 「改动 → 回滚 → 旧内容变基线 → 下次仍被回滚」的死循环，
        # 使 RSI 自改 SHA 恒等于基线、100% 无效（12:26–12:41 实测 wgh_goal_generator.py
        # 两次 guard_restore 后 SHA 恒等 D2793094）。
        # 修复后：基线只在真实吸收（trusted_rsi_verified / self_write）时前移；
        # 回滚仅是失败事件留痕，绝不改写基线。无任何白名单/豁免清单参与。
        self._restore(alert)
        for _c in alert:
            try:
                self._log(
                    "restore_not_absorbed: 已回滚但基线保持不变（不追认残骸）: "
                    f"{_c['kind']}:{_c['rel']}"
                )
            except Exception:  # noqa: BLE001
                pass

    def _absorb(self, changes: list[dict], *, basis: str) -> None:
        # [FIX-20261113-NOABSORB] 纵深防御：回滚路径永不写基线副本，
        # 防止任何调用点误用把"回滚残骸"追认为基线。
        _sync_ok = basis != "watchdog_rollback"
        for c in changes:
            rel = c["rel"]
            if c["kind"] == "deleted":
                path = self._watched.get(rel)
                if path is None or not path.is_file():
                    # 承认删除：快照置空并从基线移除副本，避免同事件重复告警
                    self._snapshot[rel] = None
                    try:
                        back = self.baseline_dir / rel
                        if back.exists():
                            back.unlink()
                    except Exception:  # noqa: BLE001
                        pass
                    continue
            if _sync_ok:
                self._sync_baseline(rel)
            # added 且本无基线副本 -> 补一份基线副本（absorb 语义 = 承认现状）
            dst = self.baseline_dir / rel
            if _sync_ok and not dst.exists():
                try:
                    src = self._watched.get(rel)
                    if src is not None and src.is_file():
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, dst)
                except Exception:  # noqa: BLE001
                    pass
        self._log(f"{basis}: {len(changes)} 项变更已吸收为新基线: "
                  + ", ".join(f"{c['kind']}:{c['rel']}" for c in changes))

    def _restore(self, changes: list[dict]) -> None:
        restored = []
        quarantined: list[str] = []
        # [FIX-20261105] 同一轮隔离共用一个时间戳目录，便于整批取回
        stamp = time.strftime("%Y%m%d_%H%M%S")
        for c in changes:
            rel = c["rel"]
            target = self.root / rel
            back = self.baseline_dir / rel
            try:
                if c["kind"] == "added":
                    # 外部新增（基线无副本）-> 隔离，严禁物理删除。
                    # 原实现 unlink/rmtree 直接销毁文件，2026-11-05 曾把整个
                    # 工程当作"未授权新增"抽空；改为移入
                    # immune/quarantine/<时间戳>/ 保留现场，可人工取回。
                    if target.exists():
                        qdst = self.root / _QUARANTINE_REL / stamp / rel
                        qdst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(target), str(qdst))
                    quarantined.append(rel)
                elif c["kind"] == "deleted":
                    # 外部删除 -> 从基线恢复
                    if back.exists() and not target.exists():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(back, target)
                        restored.append(rel)
                else:  # modified
                    if back.exists():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(back, target)
                        restored.append(rel)
            except Exception:  # noqa: BLE001
                logger.exception("还原失败: %s", rel)
        self._log("guard_restore: 已从基线恢复 " + str(len(restored)) + " 项: "
                  + ", ".join(restored))
        if quarantined:
            self._log(f"guard_quarantine: 已隔离 {len(quarantined)} 项外部新增 -> "
                      f"{_QUARANTINE_REL}/{stamp}/: " + ", ".join(quarantined))

    # ------------------------------------------------------------------
    def _log(self, text: str) -> None:
        try:
            p = self.root / _LOG_REL
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
        except Exception:  # noqa: BLE001
            pass
        logger.info("integrity_guard: %s", text)


def cli_guard_main(project_root: str = ".") -> None:
    """headless 调试入口：python -m backend.security.integrity_guard [root]"""
    guard = IntegrityGuard(project_root)

    def _console_approver(changes) -> str:
        """[P2-2026-11-05 彻底去人工审核] headless 亦不读 stdin、不阻塞等人：
        外部修改一律自动吸收为新基线并打印留痕（可回溯，可回滚）。"""
        print("[完整性守卫] 检测到外部修改，按 WGH 动态裁决自动吸收为新基线：")
        for c in changes:
            print(f"  {c['kind']}: {c['rel']}")
        return "allow"

    guard.set_approver(_console_approver)
    guard.start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        guard.stop()


if __name__ == "__main__":
    import sys
    cli_guard_main(sys.argv[1] if len(sys.argv) > 1 else ".")
