"""写表进程增量写入测试：暂停续写完产出合法且 checksum 通过的表；abort 留半份。"""

import json
from pathlib import Path

from app.tables import load_and_validate
from app.writer import PauseController, write_candidate_incremental

VALUES = [0, 12, 26, 42, 60, 80, 102, 126, 152, 180, 205, 226, 240, 249, 253, 255]


class StubController:
    def __init__(self, action: str):
        self.action = action

    def wait_for_action(self) -> str:
        return self.action


def test_incremental_continue_produces_valid_table(tmp_path: Path):
    from app.tables import build_table

    candidate = tmp_path / "coated.candidate.json"
    table = build_table("coated", "R2", VALUES, paper_name="铜版纸", note="续写完")
    result = write_candidate_incremental(candidate, table, pause_after=8,
                                        controller=StubController("continue"))
    assert result == "completed"
    # 关键：产物必须是合法 JSON 且通过完整校验（含 checksum）
    validated = load_and_validate(candidate, expected_paper="coated")
    assert validated["version"] == "R2"
    assert validated["values"] == VALUES
    assert len(validated["values"]) == 16


def test_incremental_abort_leaves_half_table(tmp_path: Path):
    from app.tables import build_table
    from app.tables import TableValidationError, parse_table_bytes

    candidate = tmp_path / "coated.candidate.json"
    table = build_table("coated", "HALF", VALUES)
    result = write_candidate_incremental(candidate, table, pause_after=8,
                                        controller=StubController("abort"))
    assert result == "aborted"
    raw = candidate.read_bytes()
    # 半份文件存在、较短、且 JSON 解析失败
    assert 0 < len(raw) < 400
    try:
        parse_table_bytes(raw)
        raise AssertionError("半份表不应能解析为 JSON")
    except TableValidationError:
        pass


def test_full_write_without_pause_is_valid(tmp_path: Path):
    from app.tables import build_table

    candidate = tmp_path / "offset.candidate.json"
    table = build_table("offset", "O2", VALUES)
    result = write_candidate_incremental(candidate, table, pause_after=16, controller=None)
    assert result == "completed"
    assert load_and_validate(candidate, expected_paper="offset")["version"] == "O2"
