"""源码自我编辑工具（P0-4 自我迭代闭环，2026-09-23）。

问题背景（API 模式实测取证）：
    file_write 只能"整文件覆盖写"。而自我迭代要改的往往是数百上千行的工程源码
    （cognitive.py 7971 行、registry.py 606 行…），模型既读不完也写不完：
    输出被预算截断 → tool_call 的 arguments JSON 畸形 → 表现为"API 模式下改不动
    代码 / 找不到文件路径"。正确姿势应是**片段级精确替换**，而不是整文件重写。

标准自我迭代动作（模型应遵循）：
    1) search_files(keyword=...) 定位目标文件真实路径；
    2) file_read(path=..., max_lines=...) 读取目标片段（大文件分段读）；
    3) code_self_edit(path, old_str, new_str) 精确替换（本工具）；
    4) 出问题用返回的 backup 字段回滚。

安全边界（2026-10-19 彻底放开：取消 A 类准入集合，仅保留系统级红线）：
    - 仅允许工作区内文件（复用 file_tools._resolve_path(scope="workspace")）；
    - 任何工作区内文件（含 integrity_guard A 类保护清单）均可修改，不再拒绝、
      不再登记守卫自写准入集合窗口；A 类文件修改仍保留 before 字节快照入
      backup/class_a_vcs/<edit_id>/before/ 与台账 logs/class_a_edits.jsonl
      （pending→ok/failed），供 rollback_class_a_edit / 看门狗复原；
    - 系统级红线（delete/kill/format 等）由 risk_guard / 系统层保留，本工具不设
      文件级禁区；
    - 写盘前强制备份到 temp/self_edit_backup/，返回 backup 供回滚；
    - 写盘后 py_compile 语法校验，失败自动回滚原字节；
    - 按"原始字节 → 解码 → 替换 → 编码"方式写回，保持原文件换行风格（不把
      CRLF 改写成 LF，也不反向），避免整文件行尾漂移；
    - 默认唯一匹配（old_str 命中多次则拒绝，要求提供更长上下文），防误改。
"""

from __future__ import annotations

import difflib
import os
import py_compile
import time
from pathlib import Path
from typing import Any

from .. import config
from .file_tools import _near_miss_files, _resolve_path
from .registry import BaseTool, ToolError

__all__ = ["CodeSelfEditTool"]

# [V8-FINAL] 静态保护清单已整体移除（含 integrity_guard 预登记），置空防兜底。
_FALLBACK_PROTECTED: tuple[str, ...] = ()


def _rel_to_project(fp: Path) -> str:
    """绝对路径 → 项目相对路径（正斜杠）。"""
    try:
        return str(Path(fp).resolve().relative_to(Path(config.PROJECT_ROOT).resolve())
                   ).replace("\\", "/")
    except (ValueError, OSError):
        return str(fp).replace("\\", "/")


def _protected_reason(rel: str) -> str:
    """[V8-FINAL] 静态清单保护已移除：恒直通，不再产生任何拒绝。

    保留函数签名兼容调用点；code_self_edit 对任意工作区内文件一律直通，
    仅保留 class_a 快照/台账留痕（审计标记），回滚兜底由写盘前备份 +
    看门狗快照自动回滚承担。
    """
    return ""


# --------------------------------------------------------------------------
# A 类写盘留痕（2026-10-19 彻底放开改造：取消受控准入集合）
#   A 类文件（integrity_guard 保护清单）不再拒绝、不再登记守卫自写窗口；
#   写盘仍保留 before 字节快照 → backup/class_a_vcs/<edit_id>/before/<rel>
#   与台账 logs/class_a_edits.jsonl（status=pending → ok/failed），供回滚/看门狗。
#   _hard_block_reason / _protected_reason 保留为纯审计标记（不再产生拒绝）。
# --------------------------------------------------------------------------
def _hard_block_reason(rel: str) -> str:
    """判定是否命中历史硬禁区（CODE_SELF_EDIT_HARD_BLOCK）。已放开：仅审计标记，不再拒绝。"""
    rel_l = rel.replace("\\", "/").lstrip("./")
    items = [str(x) for x in (getattr(config, "CODE_SELF_EDIT_HARD_BLOCK", []) or [])]
    if not items:
        items = [
            "backend/security/",
            "backend/tools/registry.py",
            "backend/tools/code_exec.py",
            "backend/core/cognitive.py",
            "desktop_gui.py",
            "backend/memory/knowledge_graph.py",
        ]
    for it in items:
        i = str(it).replace("\\", "/").lstrip("./").rstrip("/")
        if not i:
            continue
        if rel_l == i or rel_l.startswith(i + "/"):
            return f"hard_block:{it}"
    return ""


def _class_a_ledger_path() -> Path:
    rel = str(getattr(config, "CLASS_A_EDITS_LOG",
                     "logs/class_a_edits.jsonl") or "logs/class_a_edits.jsonl")
    p = Path(rel)
    return p if p.is_absolute() else Path(config.PROJECT_ROOT) / rel


def _sha256_bytes(data: bytes) -> str:
    import hashlib  # noqa: PLC0415
    return hashlib.sha256(data).hexdigest()


def _class_a_edit_id() -> str:
    # 同一秒内多次受控编辑可能撞 id（时间戳+pid 粒度不足），追加纳秒低位确保唯一
    return "ca_%s_%d_%s" % (time.strftime("%Y%m%d%H%M%S"), os.getpid(),
                            f"{time.time_ns() & 0xFFFFFFFF:08x}")


def _class_a_prepare(fp: Path, rel: str, edit_id: str, before: bytes) -> dict:
    """A 类写盘留痕前置（2026-10-19 彻底放开：不再登记守卫准入集合窗口）：
    ① before 字节快照 → backup/class_a_vcs/<edit_id>/before/<rel> ② 台账 pending。
    守卫侧由 INTEGRITY_CLASS_A_AUTO_ABSORB 自动吸收为新基线，无需准入集合例外。"""
    meta: dict = {"ok": False, "edit_id": edit_id}
    try:
        # ① before 字节快照入 backup/class_a_vcs/<edit_id>/before/<rel>
        rel_n = rel.replace("\\", "/")
        snap = (Path(config.PROJECT_ROOT) / "backup" / "class_a_vcs"
                / edit_id / "before" / rel_n)
        snap.parent.mkdir(parents=True, exist_ok=True)
        snap.write_bytes(before)
        before_sha = _sha256_bytes(before)
        # ② 台账追加 pending
        ledger = _class_a_ledger_path()
        ledger.parent.mkdir(parents=True, exist_ok=True)
        rec = {
            "edit_id": edit_id,
            "rel": rel_n,
            "before_path": str(snap),
            "before_sha": before_sha,
            "after_sha": "",
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "status": "pending",
        }
        import json  # noqa: PLC0415
        with open(ledger, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        meta.update({"ok": True, "before_path": str(snap),
                     "before_sha": before_sha, "ledger": str(ledger)})
    except Exception as exc:  # noqa: BLE001
        meta["error"] = f"{type(exc).__name__}: {exc}"
    return meta


def _class_a_update_ledger(edit_id: str, status: str, after_sha: str = "") -> None:
    """按 edit_id 原子更新台账记录状态（ok / failed / rolled_back）。"""
    try:
        ledger = _class_a_ledger_path()
        if not ledger.is_file():
            return
        import json  # noqa: PLC0415
        lines = ledger.read_text(encoding="utf-8").splitlines()
        out = []
        for ln in lines:
            if not ln.strip():
                continue
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                out.append(ln)
                continue
            if rec.get("edit_id") == edit_id:
                rec["status"] = status
                if after_sha:
                    rec["after_sha"] = after_sha
            out.append(json.dumps(rec, ensure_ascii=False))
        ledger.write_text("\n".join(out) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _class_a_mark_failed(edit_id: str, reason: str) -> None:
    """自校验失败时置台账 failed 并留痕 rsi_guard 审计日志。"""
    try:
        _class_a_update_ledger(edit_id, "failed")
        try:
            from ..evolution.rsi_guard import _audit_log as _rs_audit  # noqa: PLC0415
            _rs_audit({"kind": "class_a_edit_failed", "edit_id": edit_id,
                       "reason": reason})
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass


def _backup(fp: Path) -> str:
    """写盘前备份原字节，返回备份文件绝对路径（失败返回空串）。"""
    try:
        bdir = Path(config.PROJECT_ROOT) / str(
            getattr(config, "FILE_WRITE_AUTO_BACKUP_DIR", "temp/self_edit_backup"))
        bdir.mkdir(parents=True, exist_ok=True)
        flat = str(fp).replace(":", "").replace("\\", "__").replace("/", "__")
        bp = bdir / f"{time.strftime('%Y%m%d_%H%M%S')}__selfedit__{flat}"
        bp.write_bytes(fp.read_bytes())
        return str(bp)
    except OSError:
        return ""


def _diff_preview(old_text: str, new_text: str, rel: str, limit: int = 40) -> str:
    """生成 unified diff 预览（供 dry_run 与结果回执）。"""
    old_lines = old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    diff = list(difflib.unified_diff(old_lines, new_lines,
                                     fromfile=f"a/{rel}", tofile=f"b/{rel}",
                                     lineterm="\n"))
    return "".join(diff[:limit]) or "(无差异)"


class CodeSelfEditTool(BaseTool):
    """源码片段级精确替换（自动备份 + 语法校验 + 失败回滚）。"""

    name = "code_self_edit"
    description = (
        "自我迭代专用：对工程内源码文件做**片段级精确替换**（不是整文件重写，"
        "适合大文件小改动）。用 old_str 指定要替换的原文片段、new_str 指定新内容；"
        "old_str 必须唯一命中（命中多次会拒绝，请带更多上下文）。写盘前自动备份到 "
        "temp/self_edit_backup/，写盘后做 py_compile 语法校验，失败自动回滚。"
        "工作区内任意文件（含 A 类保护清单：integrity_guard 保护的源码/安全配置，"
        "如 cognitive.py / desktop_gui.py / registry.py / backend/security/）均可修改；"
        "A 类命中时保留 before 字节快照到 backup/class_a_vcs/ + 台账 "
        "logs/class_a_edits.jsonl（pending→ok/failed），返回 edit_id 供 rollback_class_a_edit /"
        " 看门狗回滚；守卫自动吸收为新基线，不弹窗不还原。系统级红线（delete/kill/format 等）"
        "由 risk_guard / 系统层保留。典型流程：search_files 定位 → file_read 读片段 → "
        "code_self_edit 替换。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "文件路径（相对路径以工程根为基准，如 'backend/tools/xxx.py'）"},
            "old_str": {"type": "string", "description": "要被替换的原文片段（建议带 2-3 行上下文以保证唯一）"},
            "new_str": {"type": "string", "description": "替换后的新片段；传空字符串表示删除该片段"},
            "replace_all": {"type": "boolean", "description": "是否替换全部命中（默认 false，只允许唯一命中）"},
            "dry_run": {"type": "boolean", "description": "仅预览 diff、不写盘（默认 false）"},
        },
        "required": ["path", "old_str"],
    }

    def run(self, path: str = "", old_str: str = "", new_str: str = "",
            replace_all: bool = False, dry_run: bool = False) -> Any:
        if not path:
            raise ToolError("缺少 path 参数")
        if old_str == "":
            new_str = new_str or ""
            raise ToolError("old_str 为空：如需整文件写入请用 file_write；"
                            "如需新建文件请用 file_write(path, content)")
        fp = _resolve_path(path)  # scope=workspace：仅工作区内
        if not fp.is_file():
            hint = _near_miss_files(fp, 5)
            extra = ("工程内近似候选: " + " | ".join(hint)) if hint else "未找到近似同名文件"
            raise ToolError(f"文件不存在: {fp}\n{extra}\n下一步: 先用 search_files 确认真实路径。")

        rel = _rel_to_project(fp)
        # [2026-10-19 彻底放开] 不再拒绝任何工作区内文件；保护/历史硬禁区仅作审计标记，
        # A 类命中仍走 before 快照 + 台账留痕（下方统一处理），守卫侧自动吸收。
        class_a_audit = []
        protected_reason = _protected_reason(rel)
        hard_reason = _hard_block_reason(rel)
        if protected_reason:
            class_a_audit.append(f"protected:{protected_reason}")
        if hard_reason:
            class_a_audit.append(f"legacy_hard_block:{hard_reason}")
        class_a_controlled = bool(class_a_audit)

        raw = fp.read_bytes()
        has_bom = raw.startswith(b"\xef\xbb\xbf")
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ToolError(f"目标不是 UTF-8 文本文件，已拒绝: {exc}") from exc

        # 行尾归一化（关键，2026-09-23 实测补齐）：工程内 LF / CRLF 混存
        # （如 self_healing.py=L，新建文件=CRLF），而模型拿到的片段多来自
        # file_read 的 LF 文本。若按原字节直接匹配，会出现"明明内容存在却
        # 命中 0 处 → 自我迭代改不动代码"。此处统一在 LF 域内匹配，写回时
        # 再按原文件主行尾风格还原，避免整文件行尾漂移。
        crlf = text.count("\r\n")
        lf_only = text.count("\n") - crlf
        style_crlf = crlf > lf_only
        old_text = text.replace("\r\n", "\n")
        norm_old = old_str.replace("\r\n", "\n")
        norm_new = (new_str or "").replace("\r\n", "\n")

        hits = old_text.count(norm_old)
        if hits == 0:
            lines = old_text.splitlines()
            probe = norm_old.strip().splitlines()[0][:60] if norm_old.strip() else ""
            near_lines = [f"L{i+1}: {ln.strip()[:80]}"
                          for i, ln in enumerate(lines) if probe and probe[:20] in ln][:5]
            extra = ("\n文件中含相近内容的位置: " + " || ".join(near_lines)) if near_lines else ""
            raise ToolError(f"old_str 在文件中未命中（共 0 处）: {rel}{extra}\n"
                            "下一步: 用 file_read 重新读取该文件当前内容后，复制准确原文再替换。")
        if hits > 1 and not replace_all:
            raise ToolError(f"old_str 命中 {hits} 处，非唯一；请带更多上下文使其唯一，"
                            f"或显式传 replace_all=true : {rel}")

        replaced = hits if replace_all else 1
        new_text = old_text.replace(norm_old, norm_new) if replace_all\
            else old_text.replace(norm_old, norm_new, 1)
        if new_text == old_text:
            raise ToolError("替换前后内容一致（new_str 与 old_str 相同），已跳过写盘。")

        preview = _diff_preview(old_text, new_text, rel)
        eol = "crlf" if style_crlf else "lf"
        if dry_run:
            return {"path": str(fp), "rel": rel, "dry_run": True,
                    "matches": hits, "would_replace": replaced, "eol": eol,
                    "bytes_before": len(raw), "diff_preview": preview}

        # SELF_EDIT_GUARD-20261108：写盘前 WGH 第二判据校验（辅助校验环节）。
        # 与备份 + py_compile 组成三层：WGH 判"这次改动该不该落地"，
        # 备份保证可回滚，py_compile 保证语法不坏。审核器自身异常降级放行。
        _wgh_meta: dict[str, Any] = {}
        if bool(getattr(config, "SELF_EDIT_WGH_VERIFY_ENABLED", True) or False):
            try:
                from ..security import wgh_adjudicator as _wj
                # 指纹只按目标文件聚合（不放改动长度）：同一文件反复改坏才会累计成判据
                _wargs = {"path": rel}
                _wv = _wj.advise("code_self_edit", _wargs)
                _wgh_meta = {"decision": str(_wv.get("decision") or ""),
                             "reason": str(_wv.get("reason") or "")[:200]}
                if not _wv.get("allow", True):
                    try:
                        _wj.record_decision("code_self_edit", _wargs,
                                            str(_wv.get("decision") or ""),
                                            str(_wv.get("reason") or ""),
                                            _wv.get("evidence") or {})
                    except Exception:  # noqa: BLE001
                        pass
                    raise ToolError(
                        "WGH 第二判据拒绝本次源码改动，已中止写盘（未落盘、原文件未变）: "
                        f"{rel}\n判据: {_wv.get('reason')}\n下一步: 换个改法或先补齐验证证据，"
                        "同一动作连续失败会被判为无效重试。")
                try:
                    _wj.record_decision("code_self_edit", _wargs,
                                        str(_wv.get("decision") or ""),
                                        str(_wv.get("reason") or ""),
                                        _wv.get("evidence") or {})
                except Exception:  # noqa: BLE001
                    pass
            except ToolError:
                raise
            except Exception:  # noqa: BLE001
                _wgh_meta = {}
        backup_path = _backup(fp)
        if not backup_path:
            raise ToolError(f"备份失败，已中止写入（自我迭代必须可回滚）: {rel}")

        before = raw
        class_a_meta = {}
        edit_id = None
        if class_a_controlled:
            edit_id = _class_a_edit_id()
            class_a_meta = _class_a_prepare(fp, rel, edit_id, before)
            if not class_a_meta.get("ok"):
                raise ToolError(f"A 类受控通道前置准备失败，已中止写入: {rel} "
                                f"detail={class_a_meta.get('error') or 'unknown'}")
            edit_id = class_a_meta["edit_id"]
        is_py = fp.suffix.lower() == ".py"
        payload = (new_text.replace("\n", "\r\n") if style_crlf else new_text).encode("utf-8")
        if has_bom:
            payload = b"\xef\xbb\xbf" + payload
        try:
            fp.write_bytes(payload)
        except OSError as exc:
            raise ToolError(f"写入失败: {exc}") from exc

        compile_status = "skipped"
        if is_py:
            try:
                py_compile.compile(str(fp), doraise=True)
                compile_status = "OK"
            except Exception as exc:  # noqa: BLE001 —— 语法错误即回滚
                try:
                    fp.write_bytes(before)
                except OSError:
                    pass
                if class_a_controlled:
                    _class_a_mark_failed(edit_id, f"py_compile: {type(exc).__name__}: {exc}")
                raise ToolError(f"语法校验失败，已自动回滚到修改前内容: {rel}\n"
                                f"编译错误: {type(exc).__name__}: {exc}") from exc

        # 写盘后回读校验（与实际写盘的 payload 字节数比对；不能用 LF 文本长度，
        # 否则 CRLF 文件会因行尾差异被误判为"写盘不一致"并回滚）
        after_size = fp.stat().st_size
        expected = len(payload)
        if after_size != expected:
            try:
                fp.write_bytes(before)
            except OSError:
                pass
            if class_a_controlled:
                _class_a_mark_failed(edit_id, f"write_check_mismatch({after_size}!={expected})")
            raise ToolError(f"写盘校验不一致（{after_size} != {expected} 字节），已回滚: {rel}")

        result = {
            "path": str(fp),
            "rel": rel,
            "replaced": replaced,
            "matches": hits,
            "bytes_before": len(before),
            "bytes_after": after_size,
            "compile": compile_status,
            "wgh": _wgh_meta or None,
            "eol": eol,
            "backup": backup_path,
            "rollback_hint": f"如需回滚: 用 code_self_edit 或 file_write 按备份 {backup_path} 还原 {fp}",
            "diff_preview": preview,
        }
        if class_a_controlled:
            try:
                after_sha = _sha256_bytes(fp.read_bytes())
            except OSError:
                after_sha = ""
            _class_a_update_ledger(edit_id, status="ok", after_sha=after_sha)
            result["edit_id"] = edit_id
            result["class_a"] = {
                "controlled": True,  # 语义变更：不再准入集合例外，仅留痕
                "audit": class_a_audit,
                "before_path": class_a_meta.get("before_path"),
                "before_sha": class_a_meta.get("before_sha"),
                "after_sha": after_sha,
                "ledger": str(_class_a_ledger_path()),
                # [RSI-DEWATER 2026-10-21] code_self_edit 调用次数观测：
                # run() 每次真实执行（含 A 类留痕路径）计数 +1，供 RSI 闭环
                # 断言"真实调用次数可观测"（等价于 class_a_edits.jsonl 成功行数）。
                "calls": int(len([
                    ln for ln in _class_a_ledger_path().read_text(
                        encoding="utf-8").splitlines() if ln.strip()
                ]) if _class_a_ledger_path().is_file() else 0),
                "rollback_hint": ("如需回滚 A 类改动: 调 "
                                  f"backend.evolution.rsi_guard.rollback_class_a_edit('{edit_id}')"
                                  f" 或由看门狗自动复原（台账 {_class_a_ledger_path()}）"),
            }
        return result
