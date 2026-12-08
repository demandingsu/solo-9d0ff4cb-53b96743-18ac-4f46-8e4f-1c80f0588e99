"""/proc/locks 解析与纸型映射测试（用伪造 proc 树，不依赖宿主进程）。"""

import os
from pathlib import Path

from app.config import Settings
from app.papers import PAPER_BY_ID
from app.proclock import inspect_all, parse_proc_locks_text


def test_parse_holder_and_waiter_lines():
    text = (
        "30: FLOCK  ADVISORY  WRITE 201 00:4c:4986315 0 EOF\n"
        "30: -> FLOCK  ADVISORY  READ 205 00:4c:4986315 0 EOF\n"
        "31: FLOCK  ADVISORY  WRITE 300 fe:01:12345 0 EOF\n"
    )
    locks = parse_proc_locks_text(text)
    assert len(locks) == 3
    holder = locks[0]
    waiter = locks[1]
    assert holder.waiting is False and holder.pid == 201 and holder.mode == "WRITE"
    assert waiter.waiting is True and waiter.pid == 205 and waiter.mode == "READ"
    assert holder.key() == ("00:4c", 4986315)
    assert waiter.key() == holder.key()


def _build_fake_proc(tmp_path: Path, lock_path: Path, holder_pid: int, waiter_pid: int) -> Path:
    proc = tmp_path / "proc"
    proc.mkdir()
    dev = f"{os.major(lock_path.stat().st_dev):02x}:{os.minor(lock_path.stat().st_dev):02x}"
    inode = lock_path.stat().st_ino
    (proc / "locks").write_text(
        f"30: FLOCK  ADVISORY  WRITE {holder_pid} {dev}:{inode} 0 EOF\n"
        f"30: -> FLOCK  ADVISORY  WRITE {waiter_pid} {dev}:{inode} 0 EOF\n",
        encoding="utf-8",
    )
    for pid, cmd in [
        (holder_pid, ["python", "-m", "app.writer", "write", "--paper", "coated"]),
        (waiter_pid, ["python", "-m", "app.writer", "wait-lock", "--paper", "coated"]),
    ]:
        pdir = proc / str(pid)
        (pdir / "fd").mkdir(parents=True)
        (pdir / "comm").write_text("python3\n", encoding="utf-8")
        (pdir / "status").write_text(f"Name:\tpython3\nState:\tS (sleeping)\nTgid:\t{pid}\nPPid:\t1\n",
                                     encoding="utf-8")
        (pdir / "cmdline").write_text("\x00".join(cmd) + "\x00", encoding="utf-8")
        os.symlink(lock_path, pdir / "fd" / "3")
    return proc


def test_inspect_all_maps_holder_and_waiter_to_paper(tmp_path):
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir)
    paper = PAPER_BY_ID["coated"]
    lock_path = paper.lock_path(settings)
    lock_path.touch()

    proc = _build_fake_proc(tmp_path, lock_path, holder_pid=4242, waiter_pid=4343)
    settings.proc_root = str(proc)

    report = inspect_all(settings)
    coated = next(p for p in report["paper_reports"] if p["paper_type"] == "coated")
    assert coated["held"] is True
    assert coated["holder"]["pid"] == 4242
    assert "app.writer" in coated["holder"]["cmdline"] and "--paper coated" in coated["holder"]["cmdline"]
    assert len(coated["waiters"]) == 1
    assert coated["waiters"][0]["pid"] == 4343
    assert "wait-lock" in coated["waiters"][0]["cmdline"]
    # fd 扫描的第二条映射路径
    opener_pids = {p["pid"] for p in coated["processes_with_lock_open"]}
    assert {4242, 4343} <= opener_pids
    # 汇总映射
    mapped = {(e["paper_type"], e["pid"], e["waiting"]) for e in report["mapped_lock_entries"]}
    assert ("coated", 4242, False) in mapped
    assert ("coated", 4343, True) in mapped


def test_inspect_without_locks(tmp_path):
    settings = Settings(data_dir=tmp_path / "data2", proc_root=str(tmp_path / "no-proc"))
    report = inspect_all(settings)
    assert report["paper_reports"] == [
        p for p in report["paper_reports"] if p["paper_type"] in ("coated", "offset")
    ]
    assert all(p["held"] is False and p["waiter_count"] == 0 for p in report["paper_reports"])
