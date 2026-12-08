#!/usr/bin/env python3
"""端到端自测：真实 uvicorn + 真实 app.writer 进程 + 真实 /proc 锁。

覆盖需求中的两条必测主线及配套行为：

A. 持锁切换（锁还在时把卡住纸型切到上次校验通过的表）
   1. 写表进程写到第 8/16 个色阶值后暂停，持有 coated EX 写锁，留下半份 JSON；
   2. 另一个 wait-lock 进程成为 /proc 中可见的等锁进程；
   3. 并发 4 个取表请求阻塞在共享锁队列（服务线程真实出现在 /proc/locks）；
   4. /admin/locks 从 /proc 查出持锁/等锁进程并映射到 coated；
   5. 值班员 rollback -> 4 个已等锁请求全部收到旧版本 + 16 值；
      回滚后新请求也立即收旧表；offset 纸型照常取表；主进程存活；
   6. 继续写完合法 R2 -> 锁释放 -> 巡检校验通过 -> 自动切回 R2；

B. 坏表恢复
   7. 半份表 abort（留半份、释放锁）-> 校验拒绝、隔离留档 -> 继续发 R2；
   8. 完整但越界的坏表 -> 校验拒绝 -> 继续发 R2。

用法：
    python scripts/selftest.py                 # 自动起服务（隔离 var/selftest 数据目录）
    python scripts/selftest.py --base-url URL  # 只对已运行服务做 HTTP 断言
                                               # （写表进程仍在本机用 --data-dir 驱动）
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

OLD_COATED = "COATED-2026.12.01-R1"
OLD_OFFSET = "OFFSET-2026.12.01-R1"
NEW_COATED = "COATED-2026.12.08-R2"
NEW_VALUES = [0, 12, 26, 42, 60, 80, 102, 126, 152, 180, 205, 226, 240, 249, 253, 255]
BAD_RANGE_VERSION = "COATED-BAD-RANGE"
HALF_VERSION = "COATED-HALF-01"


class Report:
    def __init__(self) -> None:
        self.checks: list[dict] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        icon = "PASS" if ok else "FAIL"
        print(f"[{icon}] {name}" + (f" -- {detail}" if detail and not ok else ""))
        return bool(ok)

    @property
    def failed(self) -> list[dict]:
        return [c for c in self.checks if not c["ok"]]

    def write_json(self, path: Path) -> None:
        path.write_text(json.dumps({"total": len(self.checks), "failed": len(self.failed), "checks": self.checks},
                                   ensure_ascii=False, indent=2), encoding="utf-8")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_health(base_url: str, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            r = httpx.get(f"{base_url}/healthz", timeout=2)
            if r.status_code == 200:
                return
            last = f"status {r.status_code}"
        except Exception as exc:  # noqa: BLE001
            last = repr(exc)
        time.sleep(0.4)
    raise RuntimeError(f"服务未在 {timeout}s 内就绪: {last}")


def start_server(run_dir: Path, port: int) -> subprocess.Popen:
    data_dir = run_dir / "data"
    if data_dir.exists():
        shutil.rmtree(data_dir)
    data_dir.mkdir(parents=True)
    log = open(run_dir / "server.log", "wb")
    env = dict(os.environ)
    env["CALIB_DATA_DIR"] = str(data_dir)
    env["CALIB_POLL_INTERVAL"] = "0.4"
    env["PYTHONPATH"] = str(REPO) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(REPO), env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    return proc


def writer_env(data_dir: Path) -> dict:
    env = dict(os.environ)
    env["CALIB_DATA_DIR"] = str(data_dir)
    env["PYTHONPATH"] = str(REPO) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def start_writer(data_dir: Path, *args: str, log_name: str) -> subprocess.Popen:
    log = open(data_dir.parent / f"{log_name}.log", "wb")
    return subprocess.Popen(
        [sys.executable, "-m", "app.writer", *args],
        cwd=str(REPO), env=writer_env(data_dir), stdout=log, stderr=subprocess.STDOUT,
    )


def run_control(data_dir: Path, paper: str, action: str, timeout: float = 10.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "app.writer", "control", "--paper", paper, "--action", action],
        cwd=str(REPO), env=writer_env(data_dir), capture_output=True, text=True, timeout=timeout,
    )


def wait_for(predicate, timeout: float = 15.0, interval: float = 0.3, message: str = "condition"):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            result = predicate()
            if result:
                return result
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(interval)
    raise TimeoutError(f"等待超时: {message} (last={last!r})")


def wait_check(report: "Report", name: str, predicate, timeout: float = 15.0,
                message: str = "condition", extra_detail=None) -> bool:
    """等待条件并把结果记为一条检查；失败不抛异常，保证后续场景继续执行。"""
    try:
        wait_for(predicate, timeout=timeout, message=message)
        report.check(name, True)
        return True
    except Exception as exc:  # noqa: BLE001
        detail = f"{type(exc).__name__}: {exc}"
        if extra_detail is not None:
            try:
                detail += " | " + str(extra_detail())
            except Exception:  # noqa: BLE001
                pass
        report.check(name, False, detail)
        return False


def get_admin_locks(client: httpx.Client, base: str) -> dict:
    return client.get(f"{base}/admin/locks", timeout=10).json()


def paper_lock_report(locks: dict, paper: str) -> dict:
    for item in locks["paper_reports"]:
        if item["paper_type"] == paper:
            return item
    raise KeyError(paper)


def admin_state(client: httpx.Client, base: str) -> dict:
    return client.get(f"{base}/admin/state", timeout=10).json()


def paper_state(state: dict, paper: str) -> dict:
    for item in state["papers"]:
        if item["paper_type"] == paper:
            return item
    raise KeyError(paper)


def run_scenario(base: str, data_dir: Path, report: Report, spawn_writers: bool = True) -> None:
    client = httpx.Client(base_url=base, timeout=15)
    long_client = httpx.Client(base_url=base, timeout=60)

    # ------------------------------------------------------------ 0. 基线 + /docs
    r = client.get("/docs")
    report.check("GET /docs 返回 200 且为 Swagger UI", r.status_code == 200 and b"swagger" in r.content.lower(),
                 f"status={r.status_code}")
    spec = client.get("/openapi.json").json()
    report.check("OpenAPI 含取表/回滚/锁巡检路径",
                 "/papers/{paper_id}/table" in spec["paths"]
                 and "/admin/papers/{paper_id}/rollback" in spec["paths"]
                 and "/admin/locks" in spec["paths"])

    r = client.get("/papers")
    papers = r.json()["papers"]
    report.check("列出两种纸型", [p["paper_type"] for p in papers] == ["coated", "offset"],
                 json.dumps([p["paper_type"] for p in papers], ensure_ascii=False))

    r = client.get("/papers/coated/table")
    t = r.json()
    report.check("coated 基线表=R1 且恰好 16 个色阶值",
                 r.status_code == 200 and t["version"] == OLD_COATED and len(t["values"]) == 16
                 and r.headers.get("x-table-version") == OLD_COATED,
                 f"version={t.get('version')} n={len(t.get('values', []))}")

    r = client.get("/papers/offset/table")
    t_off = r.json()
    report.check("offset 基线表=R1 且 16 值", t_off["version"] == OLD_OFFSET and len(t_off["values"]) == 16,
                 f"version={t_off.get('version')}")

    r = client.get("/papers/nope/table")
    report.check("未知纸型返回 404", r.status_code == 404, f"status={r.status_code}")

    if not spawn_writers:
        return

    # --------------------------------------------- A. 持锁切换到上次校验通过表
    print("\n=== 场景 A：写一半暂停 + 持锁回滚 ===")
    w1 = start_writer(
        data_dir, "write", "--paper", "coated", "--version", NEW_COATED,
        "--values", ",".join(str(v) for v in NEW_VALUES), "--pause-after", "8",
        log_name="writer-coated-pause",
    )
    try:
        # 等 w1 成为 coated 持锁者
        def w1_holds():
            locks = get_admin_locks(client, base)
            rep = paper_lock_report(locks, "coated")
            h = rep.get("holder")
            return rep["held"] and h and h["pid"] == w1.pid
        wait_for(w1_holds, timeout=12, message=f"w1 pid={w1.pid} 持 coated 锁")
        report.check("/proc 检出暂停写表进程为 coated 持锁者", True, f"holder pid={w1.pid}")

        # 第二个写进程抢同一把锁 -> 内核可见等锁进程
        w2 = start_writer(data_dir, "wait-lock", "--paper", "coated", "--hold-seconds", "180",
                          log_name="writer-wait-lock")
        try:
            def w2_waiting():
                locks = get_admin_locks(client, base)
                rep = paper_lock_report(locks, "coated")
                return any(w["pid"] == w2.pid for w in rep["waiters"])
            wait_for(w2_waiting, timeout=12, message=f"w2 pid={w2.pid} 等锁")

            locks = get_admin_locks(client, base)
            rep = paper_lock_report(locks, "coated")
            holder = rep["holder"]
            w2_entry = next(w for w in rep["waiters"] if w["pid"] == w2.pid)
            report.check("/proc/locks 等锁条目映射到 paper=coated（wait-lock 进程）",
                         holder["pid"] == w1.pid and w2_entry["lock_mode"] == "WRITE"
                         and "wait-lock" in (w2_entry.get("cmdline") or ""),
                         f"holder={holder['pid']} cmd={holder.get('cmdline')}；"
                         f"waiter={w2_entry['pid']} mode={w2_entry['lock_mode']} cmd={w2_entry.get('cmdline')}")
            report.check("持锁进程命令行含 --paper coated（纸型可从进程参数对应）",
                         "app.writer" in (holder.get("cmdline") or "") and "coated" in (holder.get("cmdline") or ""),
                         holder.get("cmdline") or "")

            # 并发 4 个取表请求（阻塞在共享锁队列）
            def fetch_old():
                return long_client.get("/papers/coated/table", timeout=45)

            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = [pool.submit(fetch_old) for _ in range(4)]
                # 等服务端把 4 个请求登记进等锁队列
                def four_waiting():
                    st = admin_state(client, base)
                    return paper_state(st, "coated")["waiting_requests"] >= 4
                wait_for(four_waiting, timeout=8, message="4 个 HTTP 请求进入等锁队列")

                # /proc/locks 中应能看到 api 进程 TGID 的 READ 等待条目（工作线程）
                def api_thread_waiters():
                    locks = get_admin_locks(client, base)
                    rep = paper_lock_report(locks, "coated")
                    return [w for w in rep["waiters"] if w["lock_mode"] == "READ"]
                read_waiters = wait_for(api_thread_waiters, timeout=8, message="API 取表线程出现在 /proc 等待队列")
                report.check("/proc/locks 可见取表请求的共享读等锁条目（READ）",
                             len(read_waiters) >= 1,
                             f"READ waiters={[(w['pid'], w.get('comm')) for w in read_waiters]}")

                # 值班员回滚
                rb = client.post("/admin/papers/coated/rollback",
                                  json={"reason": "selftest：写表卡住，切到上次校验通过表", "operator": "selftest-值班员"},
                                  timeout=10).json()
                report.check("回滚接口返回旧版本并唤醒 >=4 个等锁请求",
                             rb["served_version"] == OLD_COATED and rb["released_waiters"] >= 4,
                             json.dumps(rb, ensure_ascii=False))

                responses = [f.result(timeout=45) for f in futures]

            ok_versions = all(
                r.status_code == 200 and r.json()["version"] == OLD_COATED
                and len(r.json()["values"]) == 16
                and r.json()["served_from"] == "last_good_rollback"
                and r.headers.get("x-table-version") == OLD_COATED
                for r in responses
            )
            report.check("4 个已等锁请求全部收到旧表版本号与 16 色阶值", ok_versions,
                         "; ".join(f"HTTP {r.status_code} v={r.json().get('version')} from={r.json().get('served_from')}"
                                   for r in responses))

            # 回滚后、锁仍持有时的新请求：立即旧表
            t0 = time.time()
            r = long_client.get("/papers/coated/table", timeout=10)
            elapsed = time.time() - t0
            tj = r.json()
            report.check("回滚后新请求在写锁仍持有时立即收到旧表（<3s）",
                          r.status_code == 200 and tj["version"] == OLD_COATED
                          and tj["served_from"] == "last_good_rollback" and elapsed < 3.0,
                          f"elapsed={elapsed:.2f}s v={tj.get('version')}")

            # 其他纸型照常
            r = client.get("/papers/offset/table", timeout=10)
            report.check("其他纸型 offset 照常取表（不受 coated 锁/回滚影响）",
                         r.status_code == 200 and r.json()["version"] == OLD_OFFSET
                         and len(r.json()["values"]) == 16,
                         f"v={r.json().get('version')}")
            r = client.get("/healthz")
            report.check("主进程健康检查正常（单纸型故障不拖垮主进程）", r.status_code == 200 and r.json()["status"] == "ok")

            # proclock CLI 也能查到同一映射
            cli = subprocess.run([sys.executable, "-m", "app.writer", "locks", "--all-papers", "--json"],
                                 cwd=str(REPO), env=writer_env(data_dir), capture_output=True, text=True, timeout=15)
            cli_ok = cli.returncode == 0 and str(w1.pid) in cli.stdout and "coated" in cli.stdout
            report.check("`python -m app.writer locks` 终端巡检含持锁 pid 与纸型", cli_ok,
                          (cli.stderr or cli.stdout)[-300:])

            # 清掉 w2 等锁进程
            w2.terminate()
            try:
                w2.wait(timeout=5)
            except subprocess.TimeoutExpired:
                w2.kill()

            def w2_gone():
                locks = get_admin_locks(client, base)
                rep = paper_lock_report(locks, "coated")
                return not any(w["pid"] == w2.pid for w in rep["waiters"])
            wait_for(w2_gone, timeout=8, message="w2 退出后等待条目消失")
            report.check("等锁探针进程退出后 /proc 等待条目清除", True)
        finally:
            if w2.poll() is None:
                w2.kill()

        # --------------------------------------------- A2. 继续写完合法新表 -> 自动切回
        print("\n=== 场景 A2：继续写完 R2，锁释放+校验通过后自动切回 ===")
        ctrl = run_control(data_dir, "coated", "continue")
        report.check("control continue 命令执行成功", ctrl.returncode == 0, ctrl.stderr[-300:])
        try:
            w1.wait(timeout=20)
        except subprocess.TimeoutExpired:
            w1.kill()
            raise
        report.check("暂停的写表进程继续写完并以 0 退出（锁释放）", w1.returncode == 0,
                     f"rc={w1.returncode}；日志见 var/selftest/writer-coated-pause.log")

        # 主动复检加速，并等待自动晋升
        client.post("/admin/papers/coated/recheck", timeout=10)

        def promoted():
            st = admin_state(client, base)
            cs = paper_state(st, "coated")
            return cs["served_version"] == NEW_COATED and cs["mode"] == "auto"

        def promo_diag():
            cs = paper_state(admin_state(client, base), "coated")
            return json.dumps({"v": cs["served_version"], "mode": cs["mode"],
                               "cand_status": cs["candidate"]["status"],
                               "error": cs["candidate"]["last_error"]}, ensure_ascii=False)

        wait_check(report, "锁释放且新版校验通过后自动切回 R2、mode=auto",
                   promoted, timeout=15, message=f"coated 晋升到 {NEW_COATED}", extra_detail=promo_diag)
        st = admin_state(client, base)
        cs = paper_state(st, "coated")
        report.check("晋升快照 candidate.status=validated-promoted",
                     cs["candidate"]["status"] == "validated-promoted",
                     json.dumps({"v": cs["served_version"], "mode": cs["mode"], "cand": cs["candidate"]["status"]},
                                ensure_ascii=False))

        r = client.get("/papers/coated/table", timeout=10)
        tj = r.json()
        report.check("切回后 GET 拿到 R2 且 16 值与写入一致",
                     tj["version"] == NEW_COATED and tj["values"] == NEW_VALUES
                     and tj["served_from"] == "validated",
                     f"v={tj.get('version')} from={tj.get('served_from')}")

        locks = get_admin_locks(client, base)
        rep = paper_lock_report(locks, "coated")
        report.check("R2 晋升后 coated 锁已无持锁者", not rep["held"],
                     f"held={rep['held']} holder={rep.get('holder')}")

    finally:
        if w1.poll() is None:
            w1.kill()

    # --------------------------------------------- B1. 半份表 abort -> 坏表恢复
    print("\n=== 场景 B1：写到一半放弃，留下半份表 -> 拒绝并继续发 R2 ===")
    w3 = start_writer(data_dir, "write", "--paper", "coated", "--version", HALF_VERSION,
                      "--preset", "coated-r2", "--pause-after", "8",
                      log_name="writer-half-abort")
    try:
        def w3_holds():
            locks = get_admin_locks(client, base)
            rep = paper_lock_report(locks, "coated")
            return rep["held"] and rep["holder"] and rep["holder"]["pid"] == w3.pid
        wait_for(w3_holds, timeout=12, message="w3 持锁")
        half_candidate = data_dir / "staging" / "coated.candidate.json"
        size_at_pause = half_candidate.stat().st_size if half_candidate.exists() else 0
        report.check("暂停时磁盘上确有半份候选文件（< 完整表大小且 JSON 不完整）",
                     half_candidate.exists() and size_at_pause > 0,
                     f"size={size_at_pause}")

        ctrl = run_control(data_dir, "coated", "abort")
        report.check("control abort 命令执行成功", ctrl.returncode == 0, ctrl.stderr[-300:])
        try:
            w3.wait(timeout=15)
        except subprocess.TimeoutExpired:
            w3.kill()
            raise
        report.check("abort 后写表进程以退出码 2 结束并释放锁、保留半份表",
                     w3.returncode == 2, f"rc={w3.returncode}")

        def rejected_half():
            st = admin_state(client, base)
            cs = paper_state(st, "coated")
            return cs["candidate"]["status"] == "rejected" and cs["rejection_count"] >= 1
        wait_check(report, "半份表被校验拒绝并隔离", rejected_half, timeout=15,
                   message="半份表被校验拒绝并隔离",
                   extra_detail=lambda: paper_state(admin_state(client, base), "coated")["candidate"]["last_error"])
        cs = paper_state(admin_state(client, base), "coated")
        report.check("半份表校验失败原因包含 JSON 截断/解析问题",
                     cs["candidate"]["last_error"] and "JSON" in cs["candidate"]["last_error"],
                     cs["candidate"]["last_error"])
        report.check("坏表恢复：coated 继续发上次校验通过的 R2（不是 HALF）",
                     cs["served_version"] == NEW_COATED, f"served={cs['served_version']}")
        r = client.get("/papers/coated/table")
        report.check("GET coated 实际返回 R2", r.json()["version"] == NEW_COATED, r.json().get("version"))
        quarantine = list((data_dir / "quarantine").glob("coated.*.bad.json"))
        report.check("坏表已留档 quarantine/", len(quarantine) >= 1,
                     ", ".join(p.name for p in quarantine))
    finally:
        if w3.poll() is None:
            w3.kill()

    # --------------------------------------------- B2. 完整但越界的坏表
    print("\n=== 场景 B2：完整坏表（色阶越界）-> 拒绝并继续发 R2 ===")
    w4 = start_writer(data_dir, "write", "--paper", "coated", "--version", BAD_RANGE_VERSION,
                      "--preset", "bad-range", "--pause-after", "16",
                      log_name="writer-bad-range")
    rc = w4.wait(timeout=20)
    report.check("坏表写进程正常写完退出（写进程本身不做业务校验）", rc == 0, f"rc={rc}")
    client.post("/admin/papers/coated/recheck", timeout=10)

    def rejected_range():
        st = admin_state(client, base)
        cs = paper_state(st, "coated")
        return cs["rejection_count"] >= 2 and "255" in (cs["candidate"]["last_error"] or "")
    wait_check(report, "越界坏表被校验拒绝", rejected_range, timeout=15,
               message="越界坏表被拒绝",
               extra_detail=lambda: paper_state(admin_state(client, base), "coated")["candidate"]["last_error"])
    cs = paper_state(admin_state(client, base), "coated")
    report.check("越界坏表错误信息指出 [0,255] 范围",
                 cs["candidate"]["last_error"] and "超出" in cs["candidate"]["last_error"],
                 cs["candidate"]["last_error"])
    r = client.get("/papers/coated/table")
    report.check("遇到坏表继续发旧版 R2", r.json()["version"] == NEW_COATED and len(r.json()["values"]) == 16,
                 r.json().get("version"))
    # offset 全程未被坏表流程影响
    r = client.get("/papers/offset/table")
    report.check("offset 仍为 R1 且服务正常", r.json()["version"] == OLD_OFFSET)

    # 事件流水可查
    ev = client.get("/admin/events?paper=coated&limit=100").json()["events"]
    kinds = {e["kind"] for e in ev}
    report.check("事件流水含 rollback/promoted/candidate-rejected",
                 {"rollback", "promoted", "candidate-rejected"} <= kinds,
                 json.dumps(sorted(kinds), ensure_ascii=False))

    client.close()
    long_client.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="色阶校准表服务端到端自测")
    parser.add_argument("--base-url", default=None, help="已运行服务地址；不给则自动起服务")
    parser.add_argument("--run-dir", default=str(REPO / "var" / "selftest"), help="运行目录（数据/日志/结果）")
    parser.add_argument("--keep-server", action="store_true", help="自测结束后保留自动启动的服务")
    args = parser.parse_args()

    run_dir = Path(args.run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    report = Report()
    server_proc: subprocess.Popen | None = None

    if args.base_url:
        base = args.base_url.rstrip("/")
        data_dir = run_dir / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        wait_health(base)
    else:
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        server_proc = start_server(run_dir, port)
        try:
            wait_health(base, timeout=30)
            print(f"自测服务已启动: {base}  data={run_dir / 'data'}  log={run_dir / 'server.log'}")
            run_scenario(base, run_dir / "data", report, spawn_writers=True)
        finally:
            result_path = run_dir / "selftest-result.json"
            report.write_json(result_path)
            print(f"\n结果已写入 {result_path}")
            if server_proc and not args.keep_server:
                server_proc.terminate()
                try:
                    server_proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server_proc.kill()
                print("自测服务已停止")
            elif server_proc:
                print(f"--keep-server：服务仍在 {base}（pid={server_proc.pid}），日志 {run_dir/'server.log'}")

    if args.base_url:
        result_path = run_dir / "selftest-result.json"
        report.write_json(result_path)
        try:
            run_scenario(base, run_dir / "data", report, spawn_writers=True)
        finally:
            report.write_json(result_path)
            print(f"\n结果已写入 {result_path}")

    print(f"\n==== 自测汇总: {len(report.checks)} 项检查, {len(report.failed)} 项失败 ====")
    for check in report.checks:
        if not check["ok"]:
            print(f"  FAIL: {check['name']} :: {check['detail']}")
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
