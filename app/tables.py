"""色阶校准表的数据结构、校验规则与读写工具。

一份合法表必须包含：
- ``version``：非空版本号字符串；
- ``values``：**恰好 16 个**色阶值，数值、有限、落在 ``[0, 255]``；
- 序列单调不减（校准灰阶不允许回退）；
- ``paper_type`` 与请求纸型一致（晋升时按纸型校验）；
- 若带 ``checksum``，必须与除 checksum 外的规范化内容一致。

半份表（JSON 被截断）、缺值、越界、乱序、校验和不符都会被
:class:`TableValidationError` 拒绝，调用方据此继续发旧版。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any

SCHEMA = "proof-calibration-table/v1"
STEP_COUNT = 16
VALUE_MIN = 0.0
VALUE_MAX = 255.0


class TableValidationError(ValueError):
    """候选表校验失败，``errors`` 为全部可读原因。"""

    def __init__(self, errors: list[str] | str) -> None:
        self.errors = errors if isinstance(errors, list) else [errors]
        super().__init__("；".join(self.errors))


def canonical_bytes(obj: dict[str, Any]) -> bytes:
    """计算校验和所用的规范化字节（排除 checksum 字段本身）。"""
    payload = {key: value for key, value in obj.items() if key != "checksum"}
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def compute_checksum(obj: dict[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canonical_bytes(obj)).hexdigest()


def normalize_values(values: list[Any]) -> list[int | float]:
    """把输入规整为 JSON 友好的数值（int 保持 int）。"""
    normalized: list[int | float] = []
    for value in values:
        if isinstance(value, bool):
            raise TableValidationError(["色阶值不允许是布尔值"])
        if not isinstance(value, (int, float)):
            raise TableValidationError([f"色阶值不是数值: {value!r}"])
        if not math.isfinite(float(value)):
            raise TableValidationError(["色阶值必须是有限数"])
        normalized.append(value)
    return normalized


def build_table(
    paper_id: str,
    version: str,
    values: list[Any],
    *,
    paper_name: str | None = None,
    note: str | None = None,
    source: str = "writer-cli",
    unit: str = "gray-level-0..255",
) -> dict[str, Any]:
    """构造一份带 checksum 的完整表（不做业务范围校验，坏表也可由写进程产出）。"""
    if not isinstance(version, str) or not version.strip():
        raise ValueError("version 必须是非空字符串")
    if len(values) != STEP_COUNT:
        raise ValueError(f"色阶值必须是 {STEP_COUNT} 个，实际 {len(values)} 个")
    table: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_type": paper_id,
        "version": version.strip(),
        "steps": STEP_COUNT,
        "unit": unit,
        "values": normalize_values(values),
    }
    if paper_name:
        table["paper_name"] = paper_name
    table["source"] = source
    if note:
        table["note"] = note
    table["checksum"] = compute_checksum(table)
    return table


def parse_table_bytes(raw: bytes | str) -> dict[str, Any]:
    """解析表字节；JSON 截断/非法时抛出带原因的校验错误。"""
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TableValidationError([f"表不是合法 JSON（可能写到一半被截断）: {exc}"]) from exc
    if not isinstance(obj, dict):
        raise TableValidationError(["表顶层必须是 JSON 对象"])
    return obj


def validate_table(
    obj: dict[str, Any],
    expected_paper: str | None = None,
    *,
    verify_checksum: bool = True,
) -> dict[str, Any]:
    """对已解析的表执行全部校验，返回原对象；失败抛 :class:`TableValidationError`。"""
    errors: list[str] = []

    version = obj.get("version")
    if not isinstance(version, str) or not version.strip():
        errors.append("缺少非空 version 版本号")

    steps = obj.get("steps")
    if steps is not None and steps != STEP_COUNT:
        errors.append(f"steps 应为 {STEP_COUNT}，实际为 {steps!r}")

    values = obj.get("values")
    numeric_values: list[int | float] = []
    if not isinstance(values, list):
        errors.append("values 必须是数组")
    else:
        if len(values) != STEP_COUNT:
            errors.append(f"色阶值数量应为 {STEP_COUNT}，实际 {len(values)}")
        for index, value in enumerate(values):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                errors.append(f"values[{index}] 不是数值: {value!r}")
                continue
            if not math.isfinite(float(value)):
                errors.append(f"values[{index}] 不是有限数: {value}")
                continue
            if value < VALUE_MIN or value > VALUE_MAX:
                errors.append(
                    f"values[{index}]={value} 超出色阶范围 [{VALUE_MIN:g}, {VALUE_MAX:g}]"
                )
            numeric_values.append(value)

        for index in range(1, len(numeric_values)):
            if numeric_values[index] < numeric_values[index - 1]:
                errors.append(
                    "色阶序列必须单调不减: "
                    f"values[{index - 1}]={numeric_values[index - 1]} > "
                    f"values[{index}]={numeric_values[index]}"
                )
                break

    paper_type = obj.get("paper_type")
    if not isinstance(paper_type, str) or not paper_type.strip():
        errors.append("缺少 paper_type 纸型标识")
    elif expected_paper is not None and paper_type != expected_paper:
        errors.append(f"纸型不匹配: 表内为 {paper_type!r}，期望 {expected_paper!r}")

    checksum = obj.get("checksum")
    if verify_checksum and isinstance(checksum, str) and checksum.startswith("sha256:"):
        actual = compute_checksum(obj)
        if actual != checksum:
            errors.append("checksum 校验不通过（内容与校验和不一致，可能被截断或损坏）")

    if errors:
        raise TableValidationError(errors)
    return obj


def load_and_validate(path: Path, expected_paper: str | None = None) -> dict[str, Any]:
    """从磁盘读取并校验一份表。"""
    raw = Path(path).read_bytes()
    return validate_table(parse_table_bytes(raw), expected_paper=expected_paper)


def atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    """同目录临时文件 + fsync + rename 的原子发布。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(obj, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass


def version_slug(version: str) -> str:
    """把版本号转成可用于文件名的安全片段。"""
    return "".join(ch if ch.isalnum() or ch in ".-_" else "_" for ch in version).strip("_")[:80] or "unknown"
