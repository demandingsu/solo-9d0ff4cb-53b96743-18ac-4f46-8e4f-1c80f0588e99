"""FastAPI 路由级测试（TestClient 会运行 lifespan：播种 + 后台巡检）。"""

from fastapi.testclient import TestClient

from app.main import create_app


def test_docs_and_health(tmp_path):
    app = create_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        r = client.get("/healthz")
        assert r.status_code == 200 and r.json()["status"] == "ok"
        assert client.get("/docs").status_code == 200
        spec = client.get("/openapi.json").json()
        assert "/papers/{paper_id}/table" in spec["paths"]


def test_fetch_baseline_tables(tmp_path):
    app = create_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        for paper, version in [("coated", "COATED-2026.12.01-R1"), ("offset", "OFFSET-2026.12.01-R1")]:
            r = client.get(f"/papers/{paper}/table")
            assert r.status_code == 200
            body = r.json()
            assert body["version"] == version
            assert len(body["values"]) == 16
            assert body["served_from"] == "validated"
            assert r.headers["x-table-version"] == version
        assert client.get("/papers/nope/table").status_code == 404


def test_rollback_then_serves_old_immediately(tmp_path):
    app = create_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        rb = client.post("/admin/papers/coated/rollback",
                         json={"reason": "unit test", "operator": "pytest"})
        assert rb.status_code == 200
        assert rb.json()["served_version"] == "COATED-2026.12.01-R1"

        r = client.get("/papers/coated/table")
        body = r.json()
        assert body["version"] == "COATED-2026.12.01-R1"
        assert body["mode"] == "rollback"
        assert body["served_from"] == "last_good_rollback"

        state = client.get("/admin/state").json()
        coated = next(p for p in state["papers"] if p["paper_type"] == "coated")
        assert coated["mode"] == "rollback"
        assert coated["rollback"]["operator"] == "pytest"

        locks = client.get("/admin/locks").json()
        assert set(locks["paper_reports"][0].keys()) >= {"paper_type", "holder", "waiters"}


def test_recheck_endpoint_and_events(tmp_path):
    import json

    app = create_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        data_dir = tmp_path / "data"
        candidate = data_dir / "staging" / "coated.candidate.json"
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_text(json.dumps({
            "schema": "proof-calibration-table/v1",
            "paper_type": "coated",
            "version": "UNIT-R2",
            "steps": 16,
            "values": list(range(16)),  # 0..15 单调、合法
        }), encoding="utf-8")
        r = client.post("/admin/papers/coated/recheck")
        assert r.status_code == 200
        assert r.json()["served_version"] == "UNIT-R2"

        events = client.get("/admin/events?paper=coated").json()["events"]
        assert any(e["kind"] == "promoted" for e in events)
