"""defense/b_sensor.py —— B 入侵感知（四类只读 psutil 感知器）。

感知维度（全部只读，无任何修改副作用）：
  1. process 进程感知：增量对比新进程，规则分级告警
  2. port    监听端口感知：增量对比新 listener，规则分级告警
  3. file    文件感知：受保护区新增/修改可执行文件 diff 告警
  4. net     外连感知：新增远程外连目标（seen 去重，防刷屏）

基线学习：启动首轮快照自动写入 data/defense/baseline/current.json 并建基线；
后续轮次与"上一轮快照"增量 diff，保证 60s 内可告警（poll 默认 5s）。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

from .. import config
from . import rules as R
from .events import DefenseEvent, EventBus, LEVEL_CODES
__all__ = ["IntrusionSensorHub"]

try:
    import psutil
except Exception:  # pragma: no cover
    psutil = None


def _listener_conns() -> list:
    """跨平台监听连接快照（status=LISTEN）。

    Windows 部分 psutil 版本不支持 kind='listener'（ValueError: invalid kind），
    统一走 kind='tcp' 过滤 LISTEN，kind='all' 兜底，保证端口感知可用。
    """
    if psutil is None:
        return []
    for kind in ("tcp", "all"):
        try:
            return [c for c in psutil.net_connections(kind=kind)
                    if c.status == "LISTEN" and c.laddr]
        except Exception:
            continue
    return []


def _load_cfg(cfg: dict | None) -> dict:
    return cfg if cfg is not None else R.load_rules_config()


class IntrusionSensorHub:
    """入侵感知器 Hub：持有 EventBus 与四个感知器线程（合一轮询循环）。"""

    def __init__(self, bus: EventBus, cfg: dict | None = None) -> None:
        self.bus = bus
        self.cfg = _load_cfg(cfg)
        if psutil is None:
            raise RuntimeError("psutil 不可用，无法启动入侵感知")
        self._root = config.PROJECT_ROOT
        self._data_dir = Path(config.DATA_DIR) / (self.cfg.get("paths", {}).get("data_root", "defense"))
        self._baseline_dir = self._data_dir / (self.cfg.get("paths", {}).get("baseline_dir", "baseline"))
        self._baseline_dir.mkdir(parents=True, exist_ok=True)

        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._baseline = self._load_baseline()

        # 轮询状态
        self._prev_procs: dict[int, tuple[str, float]] = {}
        self._prev_listeners: set[tuple] = set()
        self._file_snapshot: dict[str, float] = {}
        self._reported_procs: set[int] = set()
        self._reported_ports: set[tuple] = set()
        self._reported_files: set[str] = set()
        self._reported_remote: set[tuple] = set()
        self._learning = True  # 首轮建基线
        self._baseline_ready_at: Optional[str] = None

        # 基线文件快照（持久化用，先按目录集合抽样）
        self._process_baseline: set[str] = set()
        self._port_baseline: set[tuple] = set()

    # ------------------------------------------------------------ 生命周期
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True,
                                        name="defense-b-sensor")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def get_baseline_status(self) -> dict[str, Any]:
        return {
            "learning": self._learning,
            "baseline_ready": self._baseline_ready_at or ("--" if not self._learning else "学习中"),
            "baseline_file": str(self._baseline_dir / "current.json"),
            "process_baseline_size": len(self._process_baseline),
            "port_baseline_size": len(self._port_baseline),
        }

    # ------------------------------------------------------------ 基线持久化
    def _load_baseline(self) -> dict:
        p = self._baseline_dir / "current.json"
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_baseline(self) -> None:
        payload = {
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "processes": sorted(self._process_baseline),
            "listeners": sorted(f"{p}|{a}" for p, a in self._port_baseline),
            "files_count": len(self._file_snapshot),
            "note": "24h 基线学习：首个快照作为基线；运行时按上一轮增量 diff 告警。",
        }
        try:
            (self._baseline_dir / "current.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    # ------------------------------------------------------------ 轮询主循环
    def _poll_loop(self) -> None:
        # 首轮：建基线（学习，不告警）
        try:
            self._first_snapshot()
        except Exception:
            pass
        self._learning = False
        self._baseline_ready_at = time.strftime("%Y-%m-%d %H:%M:%S")
        self._save_baseline()

        poll = max(2, int(self.cfg.get("sensor", {}).get("poll_seconds", 5)))
        file_poll = max(poll, int(self.cfg.get("sensor", {}).get("file_poll_seconds", 10)))
        tick = 0
        while not self._stop.is_set():
            try:
                self._poll_process()
                self._poll_ports()
                self._poll_remote()
                if tick % max(1, file_poll // poll) == 0:
                    self._poll_files()
            except Exception as exc:  # 感知器永不崩线程
                self.bus.emit(DefenseEvent(
                    sensor="orchestrator", category="internal", level="low",
                    message=f"感知轮询异常: {exc!r}"))
            tick += 1
            self._stop.wait(poll)

    def _first_snapshot(self) -> None:
        if psutil is None:
            return
        for p in psutil.process_iter(["pid", "name", "create_time"]):
            try:
                self._prev_procs[p.info["pid"]] = (p.info["name"] or "", p.info["create_time"] or 0.0)
                self._process_baseline.add((p.info["name"] or "").lower())
            except Exception:
                continue
        try:
            for c in _listener_conns():
                if c.pid is None or not c.laddr:
                    continue
                key = (c.laddr.port, c.laddr.ip)
                self._prev_listeners.add(key)
                self._port_baseline.add(key)
        except Exception:
            pass
        self._file_snapshot = self._collect_files()
        self._reported_procs = set(self._prev_procs.keys())
        self._reported_ports = set(self._prev_listeners)
        self._reported_files = set(self._file_snapshot.keys())

    # ------------------------------------------------------------ 进程感知
    def _poll_process(self) -> None:
        if psutil is None:
            return
        cur: dict[int, tuple[str, float]] = {}
        try:
            for p in psutil.process_iter(["pid", "name", "create_time", "exe"]):
                try:
                    info = p.info
                    cur[info["pid"]] = (info["name"] or "", info["create_time"] or 0.0)
                except Exception:
                    continue
        except Exception:
            return
        new_pids = set(cur.keys()) - set(self._prev_procs.keys())
        for pid in new_pids:
            if pid in self._reported_procs:
                continue
            name = cur[pid][0]
            exe = ""
            try:
                exe = psutil.Process(pid).exe() or ""
            except Exception:
                exe = ""
            ev = R.judge_new_process(
                {"pid": pid, "name": name, "exe": exe, "create_time": cur[pid][1]},
                self.cfg)
            if ev.code >= LEVEL_CODES.get("medium", 3) or self.cfg.get("sensor", {}).get("log_all_process", False):
                self.bus.emit(ev)
            self._reported_procs.add(pid)
        self._prev_procs = cur

    # ------------------------------------------------------------ 端口感知
    def _poll_ports(self) -> None:
        if psutil is None:
            return
        try:
            conns = _listener_conns()
        except Exception:
            return
        cur: set[tuple] = set()
        for c in conns:
            if c.pid is None or not c.laddr:
                continue
            cur.add((c.laddr.port, c.laddr.ip, c.pid))
        seen_keys = {(p, a) for p, a, _pid in cur}
        for port, addr, pid in sorted(cur, key=lambda x: x[0]):
            key = (port, addr)
            if key in self._prev_listeners or key in self._reported_ports:
                continue
            if key in self._port_baseline:
                continue
            proc = None
            try:
                proc = {"name": psutil.Process(pid).name() or "", "exe": psutil.Process(pid).exe() or "", "pid": pid}
            except Exception:
                proc = {"name": "", "exe": "", "pid": pid}
            ev = R.judge_new_listener({"port": port, "addr": addr, "pid": pid}, proc, self.cfg)
            if ev.code >= LEVEL_CODES.get("medium", 3):
                self.bus.emit(ev)
                self._reported_ports.add(key)
        self._prev_listeners = seen_keys

    # ------------------------------------------------------------ 外连感知
    def _poll_remote(self) -> None:
        if psutil is None or not self.cfg.get("net", {}).get("watch_remote", True):
            return
        try:
            conns = psutil.net_connections(kind="tcp")
        except Exception:
            return
        for c in conns:
            if c.status not in ("ESTABLISHED", "SYN_SENT") or not c.raddr:
                continue
            ip, port = c.raddr.ip, c.raddr.port
            if ip.startswith("127.") or ip == "::1" or ip.startswith("10.") or \
               ip.startswith("192.168.") or ip.startswith("172."):
                continue
            key = (ip, port)
            if key in self._reported_remote:
                continue
            proc = None
            if c.pid:
                try:
                    proc = {"name": psutil.Process(c.pid).name() or "", "pid": c.pid}
                except Exception:
                    proc = None
            ev = R.judge_remote_conn(ip, port, proc)
            self.bus.emit(ev)
            self._reported_remote.add(key)

    # ------------------------------------------------------------ 文件感知
    def _watch_roots(self) -> list[Path]:
        roots = []
        for r in self.cfg.get("files", {}).get("watch_roots", []):
            p = Path(self._root) / r
            if p.is_dir():
                roots.append(p)
        return roots

    def _excluded(self, p: Path) -> bool:
        parts = [x.lower() for x in p.parts]
        for ex in self.cfg.get("files", {}).get("exclude_dirs", []):
            if ex.lower() in parts:
                return True
        return False

    def _collect_files(self) -> dict[str, float]:
        snap: dict[str, float] = {}
        exe_exts = tuple(self.cfg.get("files", {}).get("exe_extensions", [".py"]))
        for root in self._watch_roots():
            try:
                for dirpath, dirnames, filenames in os.walk(root):
                    dp = Path(dirpath)
                    if self._excluded(dp):
                        dirnames[:] = []
                        continue
                    dirnames[:] = [d for d in dirnames if d.lower() not in
                                   ("__pycache__", ".git", "node_modules")]
                    for fn in filenames:
                        if not fn.lower().endswith(exe_exts):
                            continue
                        fp = Path(dirpath) / fn
                        try:
                            st = fp.stat()
                        except Exception:
                            continue
                        snap[str(fp)] = st.st_mtime
            except Exception:
                continue
        return snap

    def _poll_files(self) -> None:
        cur = self._collect_files()
        # 新增
        for fp_str in cur:
            if fp_str in self._file_snapshot or fp_str in self._reported_files:
                continue
            fp = Path(fp_str)
            root = next((r for r in self._watch_roots()
                         if fp_str.startswith(str(r))), self._root)
            ev = R.judge_new_file(fp, root, self.cfg)
            self.bus.emit(ev)
            self._reported_files.add(fp_str)
        # 修改（既有可执行文件 mtime 变化 -> info 记录）
        for fp_str, old_mtime in self._file_snapshot.items():
            new_mtime = cur.get(fp_str)
            if new_mtime is None:
                continue
            if abs(new_mtime - old_mtime) > 1.0 and fp_str not in self._reported_files:
                root = next((r for r in self._watch_roots()
                             if fp_str.startswith(str(r))), self._root)
                ev = R.judge_file_modified(Path(fp_str), root, self.cfg)
                self.bus.emit(ev)
                self._reported_files.add(fp_str)
        self._file_snapshot = cur
