"""运行路径与全局配置。

所有运行期数据都放在 ``CALIB_DATA_DIR`` 下，便于：
- 本地自测：指向临时/仓库内 ``var/data``；
- Docker Compose：挂载到容器内 ``/data``（compose 中绑定 ``./var/data``）。

目录约定::

    <data_dir>/
      locks/      <paper>.lock     每纸型一把 flock 锁（写进程持 EX，取表请求等 SH）
      good/       <paper>.json     上次校验通过、当前对外服务的表（原子替换）
      staging/    <paper>.candidate.json  写表进程正在写的候选表（可能是半份）
      quarantine/ <paper>.<ts>.bad.json   校验失败的坏表留档
      archive/    <paper>.<version>.<sha8>.json  已成功晋升的候选表留档
      control/    <paper>.cmd      写表暂停控制文件（continue / abort）
      events.jsonl                 运行事件流水
"""

from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class Settings:
    """服务与写表进程共用的路径配置（二者通过同一 DATA_DIR 协作）。"""

    def __init__(
        self,
        data_dir: str | Path | None = None,
        samples_dir: str | Path | None = None,
        poll_interval: float | None = None,
        proc_root: str | None = None,
    ) -> None:
        self.data_dir = Path(
            data_dir
            or os.environ.get("CALIB_DATA_DIR")
            or (REPO_ROOT / "var" / "data")
        )
        self.samples_dir = Path(
            samples_dir
            or os.environ.get("CALIB_SAMPLES_DIR")
            or (REPO_ROOT / "samples")
        )
        self.poll_interval = float(
            poll_interval
            if poll_interval is not None
            else os.environ.get("CALIB_POLL_INTERVAL", "1.0")
        )
        self.proc_root = proc_root or os.environ.get("CALIB_PROC_ROOT", "/proc")

        self.locks_dir = self.data_dir / "locks"
        self.good_dir = self.data_dir / "good"
        self.staging_dir = self.data_dir / "staging"
        self.quarantine_dir = self.data_dir / "quarantine"
        self.archive_dir = self.data_dir / "archive"
        self.control_dir = self.data_dir / "control"
        self.events_log = self.data_dir / "events.jsonl"

        self.ensure_dirs()

    def ensure_dirs(self) -> None:
        for directory in (
            self.data_dir,
            self.locks_dir,
            self.good_dir,
            self.staging_dir,
            self.quarantine_dir,
            self.archive_dir,
            self.control_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
