"""写表进程（Linux 命令行）：获取纸型写锁 -> 写候选表 -> 可中途暂停 -> 写完或留半份。

典型用法（在容器内与 API 共享 /data 卷）::

    # 1) 写到第 8 个色阶值时暂停（文件是截断的半份 JSON），持锁不释放
    python -m app.writer write --paper coated --version COATED-2026.12.08-R2 \
        --values 0,12,26,42,60,80,102,126,152,180,205,226,240,249,253,255 \
        --pause-after 8

    # 2a) 值班员/自测让它继续：补完剩余 8 个值与校验和，正常退出并释放锁
    python -m app.writer control --paper coated --action continue

    # 2b) 或让它放弃：进程退出（退出码 2），半份表留在 staging/，锁由内核释放
    python -m app.writer control --paper coated --action abort

    # 也可以直接给暂停中的进程发 SIGUSR1=继续 / SIGTERM=放弃（留半份）

    # 另起一个写进程抢同一把锁，会在 /proc/locks 中成为可见的等锁进程：
    python -m app.writer wait-lock --paper coated --hold-seconds 120

    # 终端直接巡检 /proc 持锁/等锁进程：
    python -m app.writer locks --json
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .config import Settings
from .papers import PAPER_BY_ID, PAPERS, PaperDef
from .tables import STEP_COUNT, build_table

# 便于演示的内置新表/坏表预设（均为 16 个值；坏表由服务端校验拒绝）
PRESETS: dict[str, list[float]] = {
    # 铜版纸 R2：微调曲线
    "coated-r2": [0, 12, 26, 42, 60, 80, 102, 126, 152, 180, 205, 226, 240, 249, 253, 255],
    # 双胶纸 R2
    "offset-r2": [0, 6, 15, 27, 41, 57, 75, 95, 118, 142, 168, 195, 218, 235, 246, 255],
    # 坏表：第 8 个值越界（999 > 255）
    "bad-range": [0, 16, 32, 48, 64, 80, 96, 112, 999, 160, 176, 192, 208, 224, 240, 255],
    # 坏表：序列回退
    "bad-monotonic": [0, 16, 32, 48, 64, 80, 96, 112, 128, 144, 160, 176, 200, 190, 224, 255],
}


def log(message: str) -> None:
    print(f"[writer {os.getpid()}] {message}", flush=True)


def parse_values(args: argparse.Namespace) -> list[Any]:
    if args.values_file:
        data = json.loads(Path(args.values_file).read_text(encoding="utf-8"))
        if isinstance(data, dict) and "values" in data:
            data = data["values"]
        if not isinstance(data, list):
            raise SystemExit("--values-file 必须是 JSON 数组或含 values 数组的对象")
        return data
    if args.values:
        return [float(token) if "." in token else int(token) for token in args.values.split(",") if token != ""]
    if args.preset:
        if args.preset not in PRESETS:
            raise SystemExit(f"未知预设 {args.preset}，可选: {', '.join(PRESETS)}")
        return list(PRESETS[args.preset])
    raise SystemExit("必须提供 --values / --values-file / --preset 之一")


class PauseController:
    """暂停控制点：控制文件 + SIGUSR1/SIGTERM/SIGINT 双通道。"""

    def __init__(self, paper: PaperDef, settings: Settings, timeout: float = 0.0) -> None:
        self.cmd_file = paper.control_path(settings)
        self.cmd_file.parent.mkdir(parents=True, exist_ok=True)
        self.continue_event = threading.Event()
        self.abort_event = threading.Event()
        self.deadline = time.monotonic() + timeout if timeout and timeout > 0 else None

        def on_continue(_signum: int, _frame: object) -> None:
            self.continue_event.set()

        def on_abort(_signum: int, _frame: object) -> None:
            self.abort_event.set()

        try:
            signal.signal(signal.SIGUSR1, on_continue)
            signal.signal(signal.SIGTERM, on_abort)
            signal.signal(signal.SIGINT, on_abort)
        except (ValueError, OSError):
            # 非主线程/平台不支持时忽略，控制文件仍可用
            pass

    def wait_for_action(self) -> str:
        log(f"已在半程暂停，等待控制：写控制文件 {self.cmd_file}（内容 continue/abort），"
            f"或发 SIGUSR1 继续 / SIGTERM 放弃")
        while True:
            if self.abort_event.is_set():
                return "abort"
            if self.continue_event.is_set():
                return "continue"
            try:
                content = self.cmd_file.read_text(encoding="utf-8").strip().lower()
                if content in ("continue", "abort"):
                    try:
                        self.cmd_file.unlink()
                    except OSError:
                        pass
                    return content
            except FileNotFoundError:
                pass
            except OSError:
                pass
            if self.deadline is not None and time.monotonic() >= self.deadline:
                log("暂停超时，按 abort 处理（保留半份表）")
                return "abort"
            time.sleep(0.2)


def _json_number(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def write_candidate_incremental(
    candidate_path: Path,
    table: dict[str, Any],
    pause_after: int,
    controller: PauseController | None,
) -> str:
    """按“先写前 N 个色阶值 -> 暂停 -> 补完”的方式写候选表。

    暂停时磁盘上是缺少剩余值与闭合括号的截断 JSON（真实的半份表）。
    返回 ``completed`` 或 ``aborted``。
    """
    values: list[Any] = table["values"]
    pause_after = max(0, min(pause_after, STEP_COUNT))
    candidate_path.parent.mkdir(parents=True, exist_ok=True)

    with open(candidate_path, "w", encoding="utf-8") as handle:
        handle.write("{\n")
        handle.write(f'  "schema": {json.dumps(table["schema"], ensure_ascii=False)},\n')
        handle.write(f'  "paper_type": {json.dumps(table["paper_type"])},\n')
        handle.write(f'  "version": {json.dumps(table["version"])},\n')
        handle.write(f'  "steps": {table["steps"]},\n')
        handle.write(f'  "unit": {json.dumps(table["unit"])},\n')
        if table.get("paper_name"):
            handle.write(f'  "paper_name": {json.dumps(table["paper_name"], ensure_ascii=False)},\n')
        handle.write('  "values": [')

        for index in range(pause_after):
            if index > 0:
                handle.write(", ")
            handle.write(_json_number(values[index]))
        handle.flush()
        os.fsync(handle.fileno())
        if pause_after < STEP_COUNT:
            log(f"已写入前 {pause_after}/{STEP_COUNT} 个色阶值，文件 {candidate_path} "
                f"当前 {candidate_path.stat().st_size} 字节（半份，等待暂停控制）")
        else:
            log(f"已写入全部 {STEP_COUNT} 个色阶值，继续写收尾字段 {candidate_path} "
                f"当前 {candidate_path.stat().st_size} 字节")

        if pause_after < STEP_COUNT and controller is not None:
            action = controller.wait_for_action()
            if action == "abort":
                log(f"放弃写入：半份表保留在 {candidate_path} "
                    f"（{candidate_path.stat().st_size} 字节，未闭合 JSON）")
                return "aborted"
            log("收到 continue，补写剩余色阶值并收尾")

        for index in range(pause_after, STEP_COUNT):
            handle.write(", ")
            handle.write(_json_number(values[index]))
        handle.write("]")

        # 尾部字段统一用“逗号前缀”写入，保证最后一个字段后没有尾随逗号，
        # 无论 source/note 是否存在，产出的都是合法 JSON。
        tail_fields: list[tuple[str, str]] = [
            ("checksum", json.dumps(table["checksum"])),
        ]
        if table.get("source"):
            tail_fields.append(("source", json.dumps(table["source"], ensure_ascii=False)))
        if table.get("note"):
            tail_fields.append(("note", json.dumps(table["note"], ensure_ascii=False)))
        for key, rendered in tail_fields:
            handle.write(f',\n  "{key}": {rendered}')
        handle.write("\n}\n")
        handle.flush()
        os.fsync(handle.fileno())

    return "completed"


def acquire_paper_lock(paper: PaperDef, settings: Settings) -> tuple[int, int]:
    """打开并以阻塞方式获取纸型 EX flock，返回 (fd, inode)。"""
    lock_path = paper.lock_path(settings)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    inode = os.fstat(fd).st_ino
    log(f"打开锁文件 {lock_path} (inode={inode})，申请排他写锁 LOCK_EX ...")
    fcntl.flock(fd, fcntl.LOCK_EX)
    log(f"已持有纸型 {paper.id} 的排他写锁 pid={os.getpid()} inode={inode}")
    return fd, inode


def cmd_write(args: argparse.Namespace) -> int:
    paper = PAPER_BY_ID[args.paper]
    settings = Settings()
    values = parse_values(args)
    table = build_table(
        paper.id,
        args.version,
        values,
        paper_name=paper.name_zh,
        note=args.note or f"writer CLI 写入版本 {args.version}",
        source="writer-cli",
    )
    candidate = paper.candidate_path(settings)

    fd, inode = acquire_paper_lock(paper, settings)
    exit_code = 0
    try:
        controller = None
        if args.pause_after < STEP_COUNT:
            controller = PauseController(paper, settings, timeout=args.pause_timeout)
        result = write_candidate_incremental(
            candidate, table, pause_after=args.pause_after, controller=controller
        )
        if result == "aborted":
            exit_code = 2
        else:
            log(f"写表完成：{candidate} ({candidate.stat().st_size} 字节) "
                f"version={args.version} values={len(values)}")
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)
        log(f"已释放纸型 {paper.id} 写锁 (inode={inode})，进程退出 code={exit_code}")
    return exit_code


def cmd_wait_lock(args: argparse.Namespace) -> int:
    """抢同一纸型的 EX 锁并等待，用于在 /proc/locks 中制造“等锁进程”。"""
    paper = PAPER_BY_ID[args.paper]
    settings = Settings()
    lock_path = paper.lock_path(settings)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    inode = os.fstat(fd).st_ino
    log(f"wait-lock 进程 pid={os.getpid()} 开始等待 {lock_path} (inode={inode}) 的 EX 锁")
    fcntl.flock(fd, fcntl.LOCK_EX)  # 阻塞：持锁者释放前本进程在 /proc/locks 中显示为 -> 等待
    log(f"wait-lock 进程 pid={os.getpid()} 已获得锁（持锁者已释放）")

    stop = threading.Event()

    def stop_handler(_signum: int, _frame: object) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, stop_handler)
    signal.signal(signal.SIGINT, stop_handler)
    stop.wait(timeout=args.hold_seconds if args.hold_seconds and args.hold_seconds > 0 else None)

    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)
    log("wait-lock 退出并释放锁")
    return 0


def cmd_control(args: argparse.Namespace) -> int:
    paper = PAPER_BY_ID[args.paper]
    settings = Settings()
    cmd_file = paper.control_path(settings)
    cmd_file.parent.mkdir(parents=True, exist_ok=True)
    cmd_file.write_text(f"{args.action}\n", encoding="utf-8")
    log(f"已写入控制命令 {args.action} -> {cmd_file}")
    return 0


def cmd_locks(args: argparse.Namespace) -> int:
    from .proclock import format_human_report, inspect_all

    settings = Settings(proc_root=args.proc_root)
    report = inspect_all(settings, PAPERS if args.all_papers else [PAPER_BY_ID[args.paper]])
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    else:
        print(format_human_report(report))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="app.writer",
        description="纸型色阶校准表写表进程 / 锁巡检工具",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_write = sub.add_parser("write", help="获取纸型写锁并写候选表（可中途暂停）")
    p_write.add_argument("--paper", required=True, choices=[p.id for p in PAPERS])
    p_write.add_argument("--version", required=True, help="新版本号，如 COATED-2026.12.08-R2")
    p_write.add_argument("--values", help="16 个逗号分隔色阶值，如 0,16,...,255")
    p_write.add_argument("--values-file", help="JSON 文件（数组或含 values 的对象）")
    p_write.add_argument("--preset", choices=sorted(PRESETS), help="内置演示预设")
    p_write.add_argument("--pause-after", type=int, default=STEP_COUNT,
                         help="写完前 N 个色阶值后暂停（默认 16=不暂停）")
    p_write.add_argument("--pause-timeout", type=float, default=0.0,
                          help="暂停最长等待秒数；超时按 abort 处理（默认一直等）")
    p_write.add_argument("--note", default=None, help="写入表的 note 字段")
    p_write.set_defaults(func=cmd_write)

    p_wait = sub.add_parser("wait-lock", help="阻塞等待纸型 EX 锁（用于 /proc 等锁进程演示）")
    p_wait.add_argument("--paper", required=True, choices=[p.id for p in PAPERS])
    p_wait.add_argument("--hold-seconds", type=float, default=60.0,
                        help="拿到锁后持有多少秒（默认 60；收到 SIGTERM 立即退出）")
    p_wait.set_defaults(func=cmd_wait_lock)

    p_ctrl = sub.add_parser("control", help="向暂停中的写表进程发 continue/abort 控制文件")
    p_ctrl.add_argument("--paper", required=True, choices=[p.id for p in PAPERS])
    p_ctrl.add_argument("--action", required=True, choices=["continue", "abort"])
    p_ctrl.set_defaults(func=cmd_control)

    p_locks = sub.add_parser("locks", help="从 /proc 巡检持锁/等锁进程及对应纸型")
    p_locks.add_argument("--paper", default="coated", choices=[p.id for p in PAPERS])
    p_locks.add_argument("--all-papers", action="store_true", help="巡检全部纸型")
    p_locks.add_argument("--json", action="store_true", help="输出 JSON")
    p_locks.add_argument("--proc-root", default="/proc", help="procfs 根（容器内默认 /proc）")
    p_locks.set_defaults(func=cmd_locks)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
