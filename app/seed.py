"""两种纸型的样表定义与初始化。

- ``samples/<paper>.json`` 是随仓库/镜像分发的样表（含版本号、16 个色阶值、
  checksum），即“附两种纸型的样表”；
- 服务首次启动时把样表复制到 ``<data_dir>/good/<paper>.json``，
  作为“上次校验通过的表”初始版本；
- ``python -m app.seed --write-samples`` 可按本模块定义重新生成 samples 文件。
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

from .config import REPO_ROOT, Settings
from .papers import PAPERS
from .tables import build_table

# 铜版纸：近似线性的 16 级灰阶（0 -> 255，末端补满）
COATED_VALUES = [0, 16, 32, 48, 64, 80, 96, 112, 128, 144, 160, 176, 192, 208, 224, 255]
COATED_VERSION = "COATED-2026.12.01-R1"

# 双胶纸：暗部加密的曲线型 16 级灰阶（纸张白度低于铜版纸，高光段拉宽）
OFFSET_VALUES = [0, 8, 18, 30, 44, 60, 78, 98, 120, 144, 170, 198, 220, 236, 247, 255]
OFFSET_VERSION = "OFFSET-2026.12.01-R1"

SAMPLE_SPECS: dict[str, dict[str, object]] = {
    "coated": {
        "version": COATED_VERSION,
        "values": COATED_VALUES,
        "paper_name": "铜版纸（高光涂布）",
        "note": "出厂样表：16 级色阶，近似线性递推，用于铜版纸打样校准",
    },
    "offset": {
        "version": OFFSET_VERSION,
        "values": OFFSET_VALUES,
        "paper_name": "双胶纸（未涂布）",
        "note": "出厂样表：16 级色阶，暗部加密曲线，用于双胶纸打样校准",
    },
}


def build_sample_tables() -> dict[str, dict]:
    tables: dict[str, dict] = {}
    for paper in PAPERS:
        spec = SAMPLE_SPECS[paper.id]
        tables[paper.id] = build_table(
            paper.id,
            str(spec["version"]),
            list(spec["values"]),  # type: ignore[arg-type]
            paper_name=str(spec["paper_name"]),
            note=str(spec["note"]),
            source="seed-sample",
        )
    return tables


def write_sample_files(samples_dir: Path) -> list[Path]:
    samples_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for paper_id, table in build_sample_tables().items():
        path = samples_dir / f"{paper_id}.json"
        path.write_text(json.dumps(table, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        written.append(path)
    return written


def ensure_good_seeded(settings: Settings) -> dict[str, dict]:
    """把 samples 样表播种到 good 目录；返回 paper_id -> 表对象。

    若 good 中已有表则原样加载（保留现场），并做一次严格校验。
    """
    from .tables import load_and_validate

    seeded: dict[str, dict] = {}
    for paper in PAPERS:
        good_path = paper.good_path(settings)
        if not good_path.exists():
            sample_path = paper.sample_path(settings)
            if not sample_path.exists():
                # 镜像/部署中 samples 缺失时，用内置定义即时生成
                tables = build_sample_tables()
                good_path.parent.mkdir(parents=True, exist_ok=True)
                from .tables import atomic_write_json

                atomic_write_json(good_path, tables[paper.id])
            else:
                good_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(sample_path, good_path)
        table = load_and_validate(good_path, expected_paper=paper.id)
        seeded[paper.id] = table
    return seeded


def main() -> None:
    parser = argparse.ArgumentParser(description="生成两种纸型的样表 JSON")
    parser.add_argument(
        "--write-samples",
        action="store_true",
        help="把样表写入 <samples_dir>/<paper>.json（默认仓库 samples/）",
    )
    parser.add_argument("--samples-dir", default=str(REPO_ROOT / "samples"))
    args = parser.parse_args()

    if args.write_samples:
        paths = write_sample_files(Path(args.samples_dir))
        for path in paths:
            print(f"wrote {path}")
    else:
        for paper_id, table in build_sample_tables().items():
            print(json.dumps(table, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
