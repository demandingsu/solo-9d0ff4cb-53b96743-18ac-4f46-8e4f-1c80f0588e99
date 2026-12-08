"""从 Linux ``/proc`` 查出每纸型的持锁/等锁进程。

数据来源（全部是内核/ProcFS 真实信息，不依赖应用自报）：

1. ``/proc/locks``：每行一把锁；被阻塞的等待锁行以 ``->`` 开头，
   与持锁行共用同一个锁编号。flock 条目形如::

       30: FLOCK  ADVISORY  WRITE 201 00:4c:4986315 0 EOF
       30: -> FLOCK  ADVISORY  READ 201 00:4c:4986315 0 EOF

   其中 ``201`` 是持有/等待该锁的进程 TGID（工作线程的阻塞 flock
   也会记在进程 TGID 下，已实测），``00:4c:4986315`` 是
   ``设备号:inode``，对应 ``locks/<paper>.lock``。

2. ``/proc/<pid>/cmdline``、``/proc/<pid>/comm``、``/proc/<pid>/status``：
   补全进程命令行、状态、PPID。

3. ``/proc/<pid>/fd/<n>`` 符号链接：找出所有把某纸型锁文件打开的进程，
   作为 inode 匹配之外的第二条映射路径（也能看到锁 fd）。

提供 :func:`inspect_all` 供管理接口调用，``python -m app.proclock``
可直接在终端打印巡检结果。
"""

from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .config import Settings
from .papers import PAPERS, PaperDef

_LOCK_LINE_RE = re.compile(
    r"^(?P<lock_id>\d+):\s+"
    r"(?P<arrow>->\s*)?"
    r"(?P<kind>\S+)\s+"
    r"(?P<advisory>\S+)\s+"
    r"(?P<mode>READ|WRITE)\s+"
    r"(?P<pid>\d+)\s+"
    # 位置字段为内核打印的 ``主设备号:次设备号:inode``，如 00:4c:4798338
    r"(?P<location>[0-9a-fA-F]+:[0-9a-fA-F]+:\d+)\s+"
    r"(?P<start>\S+)\s+(?P<end>\S+)\s*$"
)


@dataclass
class RawLock:
    lock_id: str
    kind: str
    advisory: str
    mode: str  # READ（共享）/ WRITE（排他）
    pid: int
    dev: str
    inode: int
    start: str
    end: str
    waiting: bool

    def key(self) -> tuple[str, int]:
        return (self.dev.lower(), self.inode)


@dataclass
class ProcessInfo:
    pid: int
    tgid: int | None = None
    ppid: int | None = None
    state: str | None = None
    comm: str | None = None
    cmdline: str | None = None
    fds: list[dict[str, str]] = field(default_factory=list)


def parse_proc_locks_text(text: str) -> list[RawLock]:
    """解析 ``/proc/locks`` 文本（纯函数，便于测试）。"""
    locks: list[RawLock] = []
    for line in text.splitlines():
        line = line.rstrip()
        if not line.strip():
            continue
        match = _LOCK_LINE_RE.match(line)
        if not match:
            continue
        dev_part, inode_part = match.group("location").rsplit(":", 1)
        locks.append(
            RawLock(
                lock_id=match.group("lock_id"),
                kind=match.group("kind"),
                advisory=match.group("advisory"),
                mode=match.group("mode"),
                pid=int(match.group("pid")),
                dev=dev_part.lower(),
                inode=int(inode_part),
                start=match.group("start"),
                end=match.group("end"),
                waiting=bool(match.group("arrow")),
            )
        )
    return locks


def dev_inode_key(path: Path) -> tuple[str, int]:
    """返回与 /proc/locks 相同格式的 ``(major:minor 十六进制, inode)``。"""
    stat = os.stat(path)
    dev = f"{os.major(stat.st_dev):02x}:{os.minor(stat.st_dev):02x}"
    return (dev, stat.st_ino)


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(errors="replace")
    except (OSError, PermissionError):
        return None


def read_process_info(pid: int, proc_root: str = "/proc") -> ProcessInfo:
    proc_dir = Path(proc_root) / str(pid)
    info = ProcessInfo(pid=pid)

    status_text = _read_text(proc_dir / "status")
    if status_text:
        for line in status_text.splitlines():
            if line.startswith("State:"):
                info.state = line.split(":", 1)[1].strip()
            elif line.startswith("Tgid:"):
                try:
                    info.tgid = int(line.split(":", 1)[1].strip())
                except ValueError:
                    pass
            elif line.startswith("PPid:"):
                try:
                    info.ppid = int(line.split(":", 1)[1].strip())
                except ValueError:
                    pass

    comm = _read_text(proc_dir / "comm")
    if comm is not None:
        info.comm = comm.strip()

    cmdline_raw = _read_text(proc_dir / "cmdline")
    if cmdline_raw is not None:
        parts = [part for part in cmdline_raw.split("\x00") if part]
        info.cmdline = " ".join(parts) if parts else None

    fd_dir = proc_dir / "fd"
    try:
        for fd_path in fd_dir.iterdir():
            try:
                target = os.readlink(fd_path)
            except OSError:
                continue
            info.fds.append({"fd": fd_path.name, "target": target})
    except (OSError, PermissionError):
        pass

    return info


def scan_all_fd_targets(proc_root: str = "/proc") -> dict[int, ProcessInfo]:
    """扫描所有进程的 fd 符号链接，返回 pid -> ProcessInfo（含 fds）。"""
    result: dict[int, ProcessInfo] = {}
    proc_path = Path(proc_root)
    try:
        entries = list(proc_path.iterdir())
    except OSError:
        return result
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        info = read_process_info(pid, proc_root)
        result[pid] = info
    return result


def _process_brief(info: ProcessInfo | None) -> dict[str, Any] | None:
    if info is None:
        return None
    return {
        "pid": info.pid,
        "tgid": info.tgid,
        "ppid": info.ppid,
        "state": info.state,
        "comm": info.comm,
        "cmdline": info.cmdline,
        "lock_fds": [fd for fd in info.fds if "locks" in fd["target"]],
    }


def inspect_paper(
    paper: PaperDef,
    settings: Settings,
    locks: list[RawLock] | None = None,
    fd_processes: dict[int, ProcessInfo] | None = None,
    proc_root: str | None = None,
) -> dict[str, Any]:
    """巡检单个纸型的锁状态。"""
    proc_root = proc_root or settings.proc_root
    lock_path = paper.lock_path(settings)
    lock_path_t = str(lock_path.resolve())

    try:
        key = dev_inode_key(lock_path)
        stat_error = None
    except OSError as exc:  # 锁文件尚不存在
        key = ("", -1)
        stat_error = str(exc)

    if locks is None:
        locks_text = _read_text(Path(proc_root) / "locks") or ""
        locks = parse_proc_locks_text(locks_text)
    if fd_processes is None:
        fd_processes = scan_all_fd_targets(proc_root)

    matched = [lock for lock in locks if lock.key() == key and key[1] != -1]

    # 按锁编号分组：非 arrow 行为持锁者，arrow 行为等待者
    holders: list[RawLock] = []
    waiters: list[RawLock] = []
    for lock in matched:
        (waiters if lock.waiting else holders).append(lock)

    def enrich(lock: RawLock) -> dict[str, Any]:
        info = fd_processes.get(lock.pid) or read_process_info(lock.pid, proc_root)
        brief = _process_brief(info) or {"pid": lock.pid}
        brief.update(
            {
                "lock_id": lock.lock_id,
                "kind": lock.kind,
                "advisory": lock.advisory,
                "lock_mode": lock.mode,  # WRITE=排他写锁 / READ=共享读锁
                "waiting": lock.waiting,
                "dev": lock.dev,
                "inode": lock.inode,
            }
        )
        return brief

    holder_briefs = [enrich(lock) for lock in holders]
    waiter_briefs = [enrich(lock) for lock in waiters]

    # 第二条映射路径：所有打开了本纸型锁文件的进程（即使 /proc/locks 暂未列）
    openers: list[dict[str, Any]] = []
    for pid, info in sorted(fd_processes.items()):
        mine = [
            fd
            for fd in info.fds
            if Path(fd["target"]).resolve(strict=False) == Path(lock_path_t)
            or fd["target"] == str(lock_path)
        ]
        if mine:
            openers.append(
                {
                    "pid": pid,
                    "state": info.state,
                    "comm": info.comm,
                    "cmdline": info.cmdline,
                    "lock_fds": mine,
                }
            )

    return {
        "paper_type": paper.id,
        "paper_name_zh": paper.name_zh,
        "lock_file": str(lock_path),
        "dev": key[0],
        "inode": key[1],
        "stat_error": stat_error,
        "held": bool(holders),
        "holder_count": len(holder_briefs),
        "waiter_count": len(waiter_briefs),
        "holder": holder_briefs[0] if holder_briefs else None,
        "holders": holder_briefs,
        "waiters": waiter_briefs,
        "processes_with_lock_open": openers,
        "matched_lock_entries": [asdict(lock) for lock in matched],
    }


def inspect_all(
    settings: Settings,
    papers: tuple[PaperDef, ...] | list[PaperDef] = PAPERS,
) -> dict[str, Any]:
    """一次性解析 /proc/locks 与 /proc/*/fd，返回全部纸型的巡检结果。"""
    proc_root = settings.proc_root
    locks_text = _read_text(Path(proc_root) / "locks") or ""
    locks = parse_proc_locks_text(locks_text)
    fd_processes = scan_all_fd_targets(proc_root)

    paper_reports = [
        inspect_paper(paper, settings, locks=locks, fd_processes=fd_processes, proc_root=proc_root)
        for paper in papers
    ]

    # 附带：/proc/locks 中所有 FLOCK/POSIX 条目里，能映射到本服务纸型的汇总
    paper_by_inode: dict[tuple[str, int], str] = {}
    for paper in papers:
        try:
            paper_by_inode[dev_inode_key(paper.lock_path(settings))] = paper.id
        except OSError:
            continue

    mapped_entries: list[dict[str, Any]] = []
    for lock in locks:
        paper_id = paper_by_inode.get(lock.key())
        if paper_id:
            mapped_entries.append(
                {
                    "paper_type": paper_id,
                    "pid": lock.pid,
                    "mode": lock.mode,
                    "waiting": lock.waiting,
                    "lock_id": lock.lock_id,
                    "kind": lock.kind,
                }
            )

    return {
        "proc_root": proc_root,
        "locks_file": f"{proc_root}/locks",
        "paper_reports": paper_reports,
        "mapped_lock_entries": mapped_entries,
    }


def format_human_report(report: dict[str, Any]) -> str:
    """给 ``python -m app.proclock`` 用的终端文本。"""
    lines: list[str] = []
    lines.append(f"== /proc 锁巡检 (proc_root={report['proc_root']}) ==")
    for item in report["paper_reports"]:
        lines.append(
            f"\n[{item['paper_type']}] {item['paper_name_zh']}  "
            f"lock={item['lock_file']} inode={item['inode']} "
            f"held={item['held']} waiters={item['waiter_count']}"
        )
        holder = item.get("holder")
        if holder:
            lines.append(
                f"  持锁: pid={holder['pid']} mode={holder['lock_mode']} "
                f"state={holder.get('state')} comm={holder.get('comm')}"
            )
            lines.append(f"        cmd: {holder.get('cmdline')}")
        else:
            lines.append("  持锁: 无")
        for waiter in item["waiters"]:
            lines.append(
                f"  等锁: pid={waiter['pid']} mode={waiter['lock_mode']} "
                f"state={waiter.get('state')} comm={waiter.get('comm')}"
            )
            lines.append(f"        cmd: {waiter.get('cmdline')}")
        if not item["waiters"]:
            lines.append("  等锁: 无")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys

    from .papers import PAPER_BY_ID

    parser = argparse.ArgumentParser(description="从 /proc 巡检各纸型锁的持锁/等锁进程")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--proc-root", default="/proc")
    parser.add_argument(
        "--paper",
        choices=[paper.id for paper in PAPERS],
        help="只巡检指定纸型（默认全部）",
    )
    args = parser.parse_args(argv)

    from .config import Settings

    settings = Settings(proc_root=args.proc_root)
    papers = [PAPER_BY_ID[args.paper]] if args.paper else list(PAPERS)
    report = inspect_all(settings, papers)
    if args.json:
        import json

        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    else:
        print(format_human_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
