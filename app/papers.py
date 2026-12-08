"""两种内置纸型注册表。

新增纸型只需在此追加 :class:`PaperDef` 并放入对应样表；
锁文件、good/staging 文件名均按纸型 id 派生，彼此隔离。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .config import Settings


@dataclass(frozen=True)
class PaperDef:
    """一种纸型及其在数据目录中的文件约定。"""

    id: str
    name_zh: str
    name_en: str
    description: str
    sample_file: str

    def lock_path(self, settings: Settings) -> Path:
        return settings.locks_dir / f"{self.id}.lock"

    def good_path(self, settings: Settings) -> Path:
        return settings.good_dir / f"{self.id}.json"

    def candidate_path(self, settings: Settings) -> Path:
        return settings.staging_dir / f"{self.id}.candidate.json"

    def control_path(self, settings: Settings) -> Path:
        return settings.control_dir / f"{self.id}.cmd"

    def sample_path(self, settings: Settings) -> Path:
        return settings.samples_dir / self.sample_file


PAPERS: tuple[PaperDef, ...] = (
    PaperDef(
        id="coated",
        name_zh="铜版纸",
        name_en="Coated art paper",
        description="高光涂布铜版纸，用于画册、海报、包装打样",
        sample_file="coated.json",
    ),
    PaperDef(
        id="offset",
        name_zh="双胶纸",
        name_en="Uncoated offset paper",
        description="未涂布双胶纸（胶版纸），用于书籍、说明书、办公印件打样",
        sample_file="offset.json",
    ),
)

PAPER_BY_ID: dict[str, PaperDef] = {paper.id: paper for paper in PAPERS}


def get_paper(paper_id: str) -> PaperDef | None:
    return PAPER_BY_ID.get(paper_id)
