"""色阶表校验规则测试。"""

import json

import pytest

from app.tables import (
    TableValidationError,
    build_table,
    parse_table_bytes,
    validate_table,
)

GOOD_VALUES = [0, 16, 32, 48, 64, 80, 96, 112, 128, 144, 160, 176, 192, 208, 224, 255]


def test_build_and_validate_good_table():
    table = build_table("coated", "V1", GOOD_VALUES)
    validated = validate_table(table, expected_paper="coated")
    assert validated["version"] == "V1"
    assert len(validated["values"]) == 16
    assert validated["checksum"].startswith("sha256:")


def test_sample_files_all_valid():
    from app.config import REPO_ROOT
    from app.tables import load_and_validate

    for paper in ("coated", "offset"):
        table = load_and_validate(REPO_ROOT / "samples" / f"{paper}.json", expected_paper=paper)
        assert len(table["values"]) == 16
        assert table["version"]


def test_half_truncated_json_rejected():
    raw = '{\n  "paper_type": "coated",\n  "version": "V2",\n  "values": [0, 12, 26,'
    obj = parse_table_bytes(raw) if False else None
    with pytest.raises(TableValidationError) as exc:
        parse_table_bytes(raw)
    assert "JSON" in exc.value.errors[0]


def test_wrong_value_count_rejected():
    # build_table 自身要求恰好 16 个值
    with pytest.raises(ValueError):
        build_table("coated", "V", GOOD_VALUES[:8])
    # 绕过构造器构造的 8 值表应被校验拒绝
    bad = {"schema": "x", "paper_type": "coated", "version": "V", "steps": 16,
           "values": GOOD_VALUES[:8]}
    with pytest.raises(TableValidationError) as exc:
        validate_table(bad, expected_paper="coated", verify_checksum=False)
    assert any("16" in e for e in exc.value.errors)


def test_out_of_range_rejected():
    values = list(GOOD_VALUES)
    values[7] = 999
    bad = {"paper_type": "coated", "version": "V", "values": values}
    with pytest.raises(TableValidationError) as exc:
        validate_table(bad, expected_paper="coated", verify_checksum=False)
    assert any("255" in e for e in exc.value.errors)


def test_non_monotonic_rejected():
    values = list(GOOD_VALUES)
    values[13], values[14] = values[14], values[13]  # 制造回退
    bad = {"paper_type": "offset", "version": "V", "values": values}
    with pytest.raises(TableValidationError) as exc:
        validate_table(bad, expected_paper="offset", verify_checksum=False)
    assert any("单调" in e for e in exc.value.errors)


def test_paper_mismatch_rejected():
    table = build_table("coated", "V", GOOD_VALUES)
    with pytest.raises(TableValidationError):
        validate_table(table, expected_paper="offset")


def test_checksum_tamper_detected():
    table = build_table("coated", "V", GOOD_VALUES)
    table["values"][0] = 5  # 改内容但不更新 checksum
    with pytest.raises(TableValidationError) as exc:
        validate_table(table, expected_paper="coated")
    assert any("checksum" in e for e in exc.value.errors)


def test_bool_and_nan_rejected():
    bad = {"paper_type": "coated", "version": "V",
           "values": [True] + GOOD_VALUES[:15]}
    with pytest.raises(TableValidationError):
        validate_table(bad, verify_checksum=False)
    nan = {"paper_type": "coated", "version": "V",
           "values": [float("nan")] + GOOD_VALUES[:15]}
    with pytest.raises(TableValidationError):
        validate_table(nan, verify_checksum=False)


def test_json_roundtrip_keeps_ints():
    table = build_table("coated", "V", GOOD_VALUES)
    again = json.loads(json.dumps(table))
    assert again["values"] == GOOD_VALUES
