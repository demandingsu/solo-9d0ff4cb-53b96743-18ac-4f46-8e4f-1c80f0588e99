"""状态机/晋升/回滚逻辑测试（临时数据目录，真实文件与 flock）。"""

import asyncio
import json

from app.config import Settings
from app.runtime import TableStore
from app.tables import build_table

NEW_VALUES = [0, 12, 26, 42, 60, 80, 102, 126, 152, 180, 205, 226, 240, 249, 253, 255]


def make_store(tmp_path) -> TableStore:
    settings = Settings(data_dir=tmp_path / "data")
    store = TableStore(settings)
    store.initialize()
    return store


def test_initialize_seeds_last_good(tmp_path):
    store = make_store(tmp_path)
    rt = store.get("coated")
    assert rt.served_version == "COATED-2026.12.01-R1"
    assert len(rt.good["values"]) == 16
    assert (store.settings.good_dir / "coated.json").exists()
    assert (store.settings.locks_dir / "coated.lock").exists()


def test_valid_candidate_promotes_and_clears_rollback(tmp_path):
    store = make_store(tmp_path)
    rt = store.get("coated")
    store.rollback("coated", reason="stuck", operator="tester")
    assert rt.mode == "rollback"

    candidate = rt.paper.candidate_path(store.settings)
    candidate.write_text(json.dumps(build_table("coated", "COATED-R2", NEW_VALUES)), encoding="utf-8")

    store.recheck("coated")

    assert rt.served_version == "COATED-R2"
    assert rt.mode == "auto"  # 锁释放 + 校验通过 -> 自动切回
    assert rt.promotion_count == 1
    assert list(store.settings.archive_dir.glob("coated.*.json"))
    assert json.loads((store.settings.good_dir / "coated.json").read_text(encoding="utf-8"))["version"] == "COATED-R2"


def test_half_table_rejected_and_old_kept(tmp_path):
    store = make_store(tmp_path)
    rt = store.get("coated")
    candidate = rt.paper.candidate_path(store.settings)
    candidate.write_text('{\n "version": "HALF",\n "values": [0, 12, 26,', encoding="utf-8")

    store.recheck("coated")

    assert rt.served_version == "COATED-2026.12.01-R1"  # 继续发旧版
    assert rt.rejection_count == 1
    assert "JSON" in (rt.candidate.last_error or "")
    assert list(store.settings.quarantine_dir.glob("coated.*.bad.json"))
    assert not candidate.exists()  # 坏表已移走留档


def test_out_of_range_rejected(tmp_path):
    store = make_store(tmp_path)
    rt = store.get("offset")
    bad_values = [0, 8, 18, 30, 44, 60, 78, 98, 120, 144, 170, 198, 220, 236, 247, 999]
    candidate = rt.paper.candidate_path(store.settings)
    candidate.write_text(json.dumps(build_table("offset", "BAD", bad_values)), encoding="utf-8")

    store.recheck("offset")

    assert rt.served_version == "OFFSET-2026.12.01-R1"
    assert rt.rejection_count == 1
    assert "255" in (rt.candidate.last_error or "")


def test_lock_held_blocks_promotion(tmp_path):
    """持锁时即使候选文件完整，也不得晋升（写进程可能还在写）。"""
    import fcntl
    import os

    store = make_store(tmp_path)
    rt = store.get("coated")
    lock_path = rt.paper.lock_path(store.settings)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)  # 模拟卡住的写表进程

    candidate = rt.paper.candidate_path(store.settings)
    candidate.write_text(json.dumps(build_table("coated", "TOO-EARLY", NEW_VALUES)), encoding="utf-8")
    store._scan_paper(rt)

    assert rt.served_version == "COATED-2026.12.01-R1"
    assert rt.candidate.status == "writing"
    assert candidate.exists()  # 候选保持不动
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


def test_rollback_wakes_waiting_futures(tmp_path):
    store = make_store(tmp_path)
    rt = store.get("coated")

    async def scenario():
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        rt.waiters.add(fut)
        result = store.rollback("coated", reason="test")
        table = await asyncio.wait_for(fut, timeout=2)
        return result, table

    result, table = asyncio.run(scenario())
    assert result["released_waiters"] == 1
    assert table["version"] == "COATED-2026.12.01-R1"
    assert rt.mode == "rollback"


def test_paper_isolation(tmp_path):
    """coated 出坏表不影响 offset 的状态与服务版本。"""
    store = make_store(tmp_path)
    coated = store.get("coated")
    offset = store.get("offset")

    cand = coated.paper.candidate_path(store.settings)
    cand.write_text("{broken json", encoding="utf-8")
    store.scan_all()

    assert coated.rejection_count == 1
    assert offset.served_version == "OFFSET-2026.12.01-R1"
    assert offset.rejection_count == 0
