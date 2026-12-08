"""每纸型的运行时状态与“候选表 -> 校验 -> 晋升/隔离”状态机。

状态规则（与需求逐条对应）：

- ``good/<paper>.json`` 始终是**上次校验通过的表**，是默认服务内容，
  也是值班员回滚的目标；
- 写表进程全程持有 ``locks/<paper>.lock`` 的 EX flock（含中途暂停），
  候选字节写在 ``staging/<paper>.candidate.json``，可能只有半份；
- 后台巡检（以及 ``POST /admin/papers/<p>/recheck``）在能拿到 EX 锁时
  （即写锁已释放且没有读锁瞬态占用）读取候选表并严格校验：
  * 通过 -> 原子替换 good、归档候选、切换到新版本；若此前处于
    rollback 模式则自动解除（“锁释放且新版校验通过后才可切回”）；
  * 失败 -> 候选移入 quarantine 留档、记录错误，**good 原表不动**，
    对外继续发旧版（“遇到坏表就继续发旧版”）；
- 值班员 ``rollback`` 把纸型置为 rollback 并立即唤醒所有正在等锁的
  HTTP 请求，让它们拿到 good（旧表）及版本号；之后到达的请求在
  rollback 模式下直接取 good，不再等锁。
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import shutil
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import proclock
from .config import Settings
from .papers import PAPERS, PaperDef
from .tables import (
    TableValidationError,
    atomic_write_json,
    load_and_validate,
    parse_table_bytes,
    validate_table,
    version_slug,
)


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@dataclass
class CandidateStatus:
    exists: bool = False
    path: str | None = None
    size: int = 0
    mtime: str | None = None
    sha256: str | None = None
    status: str = "absent"  # absent | writing | validated-promoted | rejected
    checked_at: str | None = None
    last_error: str | None = None
    last_version: str | None = None


@dataclass
class PaperRuntime:
    paper: PaperDef
    good: dict[str, Any] | None = None
    mode: str = "auto"  # auto | rollback
    rollback_reason: str | None = None
    rollback_operator: str | None = None
    rollback_at: str | None = None
    served_version: str | None = None
    candidate: CandidateStatus = field(default_factory=CandidateStatus)
    waiters: set[asyncio.Future] = field(default_factory=set)
    events: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=100))
    last_lock_report: dict[str, Any] | None = None
    promotion_count: int = 0
    rejection_count: int = 0
    rollback_count: int = 0


class TableStore:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.runtimes: dict[str, PaperRuntime] = {
            paper.id: PaperRuntime(paper=paper) for paper in PAPERS
        }
        self.started_at = time.time()
        self.pid = os.getpid()
        self._watcher_task: asyncio.Task | None = None

    # ------------------------------------------------------------------ init
    def initialize(self) -> None:
        """建目录、touch 锁文件、播种/加载上次校验通过的表。"""
        from .seed import ensure_good_seeded

        seeded = ensure_good_seeded(self.settings)
        for paper in PAPERS:
            rt = self.runtimes[paper.id]
            # 锁文件预先创建，保证 /proc/locks 的 inode 映射稳定
            lock_path = paper.lock_path(self.settings)
            lock_path.touch(exist_ok=True)
            rt.good = seeded[paper.id]
            rt.served_version = rt.good["version"]
            self.event(
                rt,
                "service-start",
                f"已加载上次校验通过的表 version={rt.served_version}",
                version=rt.served_version,
            )

    def get(self, paper_id: str) -> PaperRuntime:
        rt = self.runtimes.get(paper_id)
        if rt is None:
            raise KeyError(paper_id)
        return rt

    # ---------------------------------------------------------------- events
    def event(self, rt: PaperRuntime, kind: str, message: str, **extra: Any) -> dict[str, Any]:
        entry = {"ts": now_iso(), "paper": rt.paper.id, "kind": kind, "message": message, **extra}
        rt.events.append(entry)
        try:
            with open(self.settings.events_log, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass
        return entry

    def recent_events(self, paper_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if paper_id is not None:
            return list(self.runtimes[paper_id].events)[-limit:]
        merged: list[dict[str, Any]] = []
        for rt in self.runtimes.values():
            merged.extend(rt.events)
        merged.sort(key=lambda item: item["ts"])
        return merged[-limit:]

    # ------------------------------------------------------------- rollback
    def rollback(
        self, paper_id: str, reason: str | None = None, operator: str | None = None
    ) -> dict[str, Any]:
        rt = self.get(paper_id)
        if rt.good is None:
            raise RuntimeError(f"纸型 {paper_id} 尚无校验通过的表，无法回滚")
        rt.mode = "rollback"
        rt.rollback_reason = reason or "值班员手动切换到上次校验通过的表"
        rt.rollback_operator = operator or "值班员"
        rt.rollback_at = now_iso()
        rt.rollback_count += 1

        released = 0
        for future in list(rt.waiters):
            if not future.done():
                future.set_result(rt.good)
                released += 1

        self.event(
            rt,
            "rollback",
            f"值班员({rt.rollback_operator}) 将 {paper_id} 切到上次校验通过的表 "
            f"version={rt.good['version']}；立即唤醒 {released} 个等锁请求",
            version=rt.good["version"],
            released_waiters=released,
            reason=rt.rollback_reason,
        )
        return {
            "paper_type": paper_id,
            "mode": rt.mode,
            "served_version": rt.good["version"],
            "rollback_at": rt.rollback_at,
            "rollback_operator": rt.rollback_operator,
            "reason": rt.rollback_reason,
            "released_waiters": released,
            "registered_waiters_at_signal": len(rt.waiters),
        }

    def clear_rollback(self, paper_id: str, operator: str | None = None) -> dict[str, Any]:
        """值班员手动解除回滚标记（不会主动切换版本；新版本仍须校验通过才晋升）。"""
        rt = self.get(paper_id)
        rt.mode = "auto"
        rt.rollback_reason = None
        rt.rollback_operator = None
        rt.rollback_at = None
        self.event(rt, "rollback-cleared", f"值班员({operator or '值班员'}) 解除回滚标记，恢复自动晋升")
        return {"paper_type": paper_id, "mode": rt.mode, "served_version": rt.served_version}

    # ----------------------------------------------------------- lock views
    def refresh_lock_reports(self) -> dict[str, Any]:
        report = proclock.inspect_all(self.settings, PAPERS)
        by_paper = {item["paper_type"]: item for item in report["paper_reports"]}
        for paper_id, item in by_paper.items():
            self.runtimes[paper_id].last_lock_report = item
        return report

    # ------------------------------------------------- candidate promotion
    def scan_all(self) -> None:
        """巡检所有纸型（同步实现，调用方用 to_thread 包装）。"""
        for rt in self.runtimes.values():
            try:
                self._scan_paper(rt)
            except Exception as exc:  # 单纸型异常绝不能拖垮主进程/其他纸型
                self.event(rt, "scan-error", f"巡检异常（已隔离，主进程继续运行）: {exc!r}")

    def recheck(self, paper_id: str) -> dict[str, Any]:
        rt = self.get(paper_id)
        self._scan_paper(rt)
        return self.paper_snapshot(rt)

    def _update_candidate_stat(self, rt: PaperRuntime, candidate: Path) -> None:
        status = rt.candidate
        if candidate.exists():
            stat = candidate.stat()
            status.exists = True
            status.path = str(candidate)
            status.size = stat.st_size
            status.mtime = datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds")
        else:
            status.exists = False
            status.path = str(candidate)

    def _scan_paper(self, rt: PaperRuntime) -> None:
        paper = rt.paper
        settings = self.settings
        candidate = paper.candidate_path(settings)
        lock_path = paper.lock_path(settings)

        self._update_candidate_stat(rt, candidate)

        # 先刷新 /proc 锁视图（供状态接口与日志）
        try:
            rt.last_lock_report = proclock.inspect_paper(paper, settings)
        except Exception as exc:
            self.event(rt, "lock-inspect-error", f"/proc 锁巡检失败: {exc!r}")

        if not candidate.exists():
            # 候选已被晋升归档或隔离：保留上一次终态（promoted/rejected），
            # 由 snapshot 的 exists=false 反映当前没有新候选；
            # 下一个新候选出现时会在下方重新进入 writing/校验流程。
            return

        # 尝试拿 EX 锁：拿不到说明写表进程仍持锁（可能正在中途暂停），
        # 此时绝不能校验/晋升半份表。
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                rt.candidate.status = "writing"
                rt.candidate.checked_at = now_iso()
                holder = rt.last_lock_report.get("holder") if rt.last_lock_report else None
                holder_desc = (
                    f"pid={holder['pid']} cmd={holder.get('cmdline')}" if holder else "未知持锁进程"
                )
                # 只在状态变化时记事件，避免每秒刷屏
                if not any(e["kind"] == "writer-still-locked" for e in list(rt.events)[-3:]):
                    self.event(
                        rt,
                        "writer-still-locked",
                        f"写锁仍被持有（{holder_desc}），候选表保持等待，不晋升",
                        candidate_size=rt.candidate.size,
                    )
                return

            # 已拿到写锁 => 写表进程已释放（写完退出或中途放弃退出）。
            raw = candidate.read_bytes()
            rt.candidate.checked_at = now_iso()
            try:
                obj = parse_table_bytes(raw)
                validate_table(obj, expected_paper=paper.id)
            except TableValidationError as exc:
                self._reject_candidate(rt, candidate, exc.errors, raw)
                return

            self._promote_candidate(rt, candidate, obj)
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(lock_fd)

    def _promote_candidate(self, rt: PaperRuntime, candidate: Path, obj: dict[str, Any]) -> None:
        paper = rt.paper
        good_path = paper.good_path(self.settings)
        old_version = rt.served_version
        new_version = obj["version"]

        atomic_write_json(good_path, obj)
        rt.good = obj
        rt.served_version = new_version
        rt.promotion_count += 1

        rt.candidate.status = "validated-promoted"
        rt.candidate.last_error = None
        rt.candidate.last_version = new_version
        rt.candidate.sha256 = obj.get("checksum")

        archive_name = f"{paper.id}.{version_slug(new_version)}.{str(obj.get('checksum',''))[-8:] or 'nocheck'}.json"
        archive_path = self.settings.archive_dir / archive_name
        try:
            shutil.move(str(candidate), str(archive_path))
        except OSError:
            archive_path = self.settings.archive_dir / f"{paper.id}.{int(time.time())}.json"
            shutil.move(str(candidate), str(archive_path))

        cleared_rollback = rt.mode == "rollback"
        if cleared_rollback:
            rt.mode = "auto"
            rt.rollback_reason = None
            rt.rollback_operator = None
            rt.rollback_at = None

        self.event(
            rt,
            "promoted",
            f"新版表校验通过并晋升: {old_version} -> {new_version}；"
            + ("锁已释放，自动解除回滚、切回新版" if cleared_rollback else "对外服务版本已更新"),
            old_version=old_version,
            new_version=new_version,
            archive=str(archive_path),
            rollback_cleared=cleared_rollback,
        )

    def _reject_candidate(
        self, rt: PaperRuntime, candidate: Path, errors: list[str], raw: bytes
    ) -> None:
        rt.rejection_count += 1
        rt.candidate.status = "rejected"
        rt.candidate.last_error = "；".join(errors)
        try:
            rt.candidate.sha256 = "sha256:" + __import__("hashlib").sha256(raw).hexdigest()
        except Exception:
            pass

        quarantine_name = f"{rt.paper.id}.{datetime.now().strftime('%Y%m%d-%H%M%S')}.bad.json"
        quarantine_path = self.settings.quarantine_dir / quarantine_name
        try:
            shutil.move(str(candidate), str(quarantine_path))
        except OSError:
            quarantine_path = self.settings.quarantine_dir / quarantine_name + ".copy"
            shutil.copyfile(candidate, quarantine_path)
            try:
                candidate.unlink()
            except OSError:
                pass

        self.event(
            rt,
            "candidate-rejected",
            f"候选表校验失败，继续发上次校验通过的表 version={rt.served_version}；"
            f"原因: {rt.candidate.last_error}；坏表已留档 {quarantine_path}",
            errors=errors,
            served_version=rt.served_version,
            quarantine=str(quarantine_path),
        )

    # ------------------------------------------------------------- watcher
    async def watcher_loop(self) -> None:
        interval = max(0.2, self.settings.poll_interval)
        while True:
            await asyncio.sleep(interval)
            try:
                await asyncio.to_thread(self.scan_all)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 后台循环本身永不退出
                for rt in self.runtimes.values():
                    self.event(rt, "watcher-error", f"后台巡检循环异常（已恢复）: {exc!r}")

    def start_watcher(self) -> asyncio.Task:
        self._watcher_task = asyncio.create_task(self.watcher_loop())
        return self._watcher_task

    async def stop_watcher(self) -> None:
        if self._watcher_task is not None:
            self._watcher_task.cancel()
            try:
                await self._watcher_task
            except asyncio.CancelledError:
                pass

    # ----------------------------------------------------------- snapshots
    def paper_snapshot(self, rt: PaperRuntime) -> dict[str, Any]:
        lock = rt.last_lock_report or {}
        return {
            "paper_type": rt.paper.id,
            "paper_name_zh": rt.paper.name_zh,
            "paper_name_en": rt.paper.name_en,
            "description": rt.paper.description,
            "mode": rt.mode,
            "served_version": rt.served_version,
            "last_good_version": rt.good["version"] if rt.good else None,
            "rollback": {
                "active": rt.mode == "rollback",
                "reason": rt.rollback_reason,
                "operator": rt.rollback_operator,
                "at": rt.rollback_at,
                "count": rt.rollback_count,
            },
            "candidate": {
                "exists": rt.candidate.exists,
                "path": rt.candidate.path,
                "size": rt.candidate.size,
                "mtime": rt.candidate.mtime,
                "status": rt.candidate.status,
                "checked_at": rt.candidate.checked_at,
                "last_error": rt.candidate.last_error,
                "last_version": rt.candidate.last_version,
            },
            "waiting_requests": len(rt.waiters),
            "promotion_count": rt.promotion_count,
            "rejection_count": rt.rejection_count,
            "lock": {
                "held": lock.get("held", False),
                "holder": lock.get("holder"),
                "waiter_count": lock.get("waiter_count", 0),
                "waiters": lock.get("waiters", []),
                "lock_file": lock.get("lock_file"),
                "inode": lock.get("inode"),
            },
            "recent_events": list(rt.events)[-10:],
        }

    def service_snapshot(self) -> dict[str, Any]:
        return {
            "service": "proof-calibration-table",
            "pid": self.pid,
            "started_at": now_iso(),
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "data_dir": str(self.settings.data_dir),
            "poll_interval": self.settings.poll_interval,
            "papers": [self.paper_snapshot(rt) for rt in self.runtimes.values()],
        }
