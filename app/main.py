"""FastAPI 取表服务主程序。

启动::

    uvicorn app.main:app --host 0.0.0.0 --port 8000

交互式文档： ``/docs``（Swagger UI）、``/redoc``、``/openapi.json``。

核心取表路径 ``GET /papers/{paper_id}/table``：
- 正常模式下先参与纸型锁队列（在工作线程中阻塞申请共享读锁，
  因此“等锁中的 HTTP 请求”会真实出现在 ``/proc/locks`` 中）；
- 值班员调用回滚后，所有已在等锁的请求立即收到上次校验通过的旧表
  及版本号（响应头 ``X-Table-Version`` 同步给出）；
- 回滚模式下的新请求直接取旧表，不再等锁；
- 纸型之间状态与锁互不影响，单纸型异常不会退出主进程。
"""

from __future__ import annotations

import asyncio
import fcntl
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from . import __version__
from .config import Settings
from .papers import PAPERS, PAPER_BY_ID
from .runtime import TableStore

# 已被回滚抢先返回、但内核锁等待仍在后台线程收尾的任务，
# 用模块级集合持有强引用，避免 asyncio 任务被提前回收。
_DETACHED_LOCK_TASKS: set[asyncio.Task] = set()


# ------------------------------------------------------------------ schemas
class TableResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    table_schema: str = Field(alias="schema")
    paper_type: str
    version: str
    steps: int
    unit: str | None = None
    values: list[int | float]
    checksum: str | None = None
    paper_name: str | None = None
    source: str | None = None
    note: str | None = None
    served_from: str = Field(
        description="validated=当前校验通过版本；last_good_rollback=回滚/等锁期间发的上次校验通过表"
    )
    mode: str = Field(description="auto=自动晋升；rollback=值班员回滚中")
    lock_held: bool = Field(description="巡检时刻该纸型写锁是否仍被持有")


class RollbackBody(BaseModel):
    reason: str | None = Field(default=None, description="回滚原因（值班记录）")
    operator: str | None = Field(default=None, description="值班员标识")


# ------------------------------------------------------------------ helpers
def _shared_lock_cycle(lock_path: str) -> bool:
    """在工作线程中阻塞申请共享读锁，拿到后立即释放。

    阻塞期间该线程对应的进程会以 TGID 出现在 /proc/locks 的等待条目里。
    """
    fd = os.open(lock_path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)
    return True


def _table_payload(table: dict[str, Any], *, served_from: str, mode: str, lock_held: bool) -> dict[str, Any]:
    payload = dict(table)
    payload["served_from"] = served_from
    payload["mode"] = mode
    payload["lock_held"] = lock_held
    return payload


def create_app(data_dir: str | Path | None = None) -> FastAPI:
    settings = Settings(data_dir=data_dir)
    store = TableStore(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store.initialize()
        # 启动即巡检一次：处理上次进程退出时遗留的候选表（半份/坏表）
        await asyncio.to_thread(store.scan_all)
        store.refresh_lock_reports()
        store.start_watcher()
        try:
            yield
        finally:
            await store.stop_watcher()

    app = FastAPI(
        title="打样台 · 纸型色阶校准表取表服务",
        description=(
            "按纸型获取带**版本号**与 **16 个色阶值**的校准表。\n\n"
            "演示动线：\n"
            "1. `GET /papers` 查看两种纸型（coated 铜版纸 / offset 双胶纸）；\n"
            "2. `GET /papers/coated/table` 取当前表；\n"
            "3. 用写表进程制造“写一半暂停、持锁卡住”："
            "`python -m app.writer write --paper coated --version V2 --preset coated-r2 --pause-after 8`；\n"
            "4. `GET /admin/locks` 从 /proc 查看持锁/等锁进程与纸型映射；\n"
            "5. `POST /admin/papers/coated/rollback` 把卡住纸型切到上次校验通过的表，"
            "已等锁的请求同样收到旧表与版本号；\n"
            "6. `python -m app.writer control --paper coated --action continue` 写完，"
            "锁释放且新版校验通过后自动切回；坏表则继续发旧版。"
        ),
        version=__version__,
        lifespan=lifespan,
        openapi_tags=[
            {"name": "取表", "description": "打样台按纸型取色阶校准表"},
            {"name": "值班管理", "description": "回滚、复检、状态与事件"},
            {"name": "/proc 锁巡检", "description": "持锁/等锁进程及对应纸型"},
            {"name": "系统", "description": "健康检查与首页"},
        ],
    )
    app.state.settings = settings
    app.state.store = store

    # ------------------------------------------------------------- 系统
    @app.get("/healthz", tags=["系统"], summary="健康检查（主进程存活）")
    async def healthz() -> dict[str, Any]:
        import time

        return {
            "status": "ok",
            "service": "proof-calibration-table",
            "pid": store.pid,
            "uptime_seconds": round(time.time() - store.started_at, 1),
            "data_dir": str(settings.data_dir),
        }

    @app.get("/", tags=["系统"], include_in_schema=False)
    async def index() -> Response:
        html = _landing_html()
        return Response(content=html, media_type="text/html; charset=utf-8")

    # ------------------------------------------------------------- 取表
    @app.get(
        "/papers",
        tags=["取表"],
        summary="列出全部纸型及当前服务版本/锁状态",
    )
    async def list_papers() -> dict[str, Any]:
        items = []
        for paper in PAPERS:
            rt = store.get(paper.id)
            lock = rt.last_lock_report or {}
            items.append(
                {
                    "paper_type": paper.id,
                    "name_zh": paper.name_zh,
                    "name_en": paper.name_en,
                    "description": paper.description,
                    "sample": f"/samples/{paper.sample_file}",
                    "table_url": f"/papers/{paper.id}/table",
                    "served_version": rt.served_version,
                    "mode": rt.mode,
                    "lock_held": bool(lock.get("held")),
                    "waiting_requests": len(rt.waiters),
                }
            )
        return {"count": len(items), "papers": items}

    @app.get(
        "/papers/{paper_id}/table",
        response_model=TableResponse,
        tags=["取表"],
        summary="按纸型取色阶校准表（版本号 + 16 个色阶值）",
    )
    async def get_table(paper_id: str, response: Response) -> TableResponse:
        if PAPER_BY_ID.get(paper_id) is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": "unknown_paper_type",
                    "paper_type": paper_id,
                    "known": [paper.id for paper in PAPERS],
                },
            )
        rt = store.get(paper_id)

        if rt.mode == "rollback":
            # 回滚生效期间：无论锁是否还在，直接发上次校验通过的旧表
            table = rt.good
            served_from = "last_good_rollback"
        else:
            loop = asyncio.get_running_loop()
            rollback_future: asyncio.Future[dict[str, Any]] = loop.create_future()
            rt.waiters.add(rollback_future)
            lock_task = asyncio.ensure_future(
                asyncio.to_thread(
                    _shared_lock_cycle, str(rt.paper.lock_path(settings))
                )
            )
            _DETACHED_LOCK_TASKS.add(lock_task)
            lock_task.add_done_callback(_DETACHED_LOCK_TASKS.discard)
            try:
                await asyncio.wait(
                    {lock_task, rollback_future},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if rollback_future.done() and not lock_task.done():
                    # 值班员在等锁期间执行了回滚：立即用旧表应答
                    table = rollback_future.result()
                    served_from = "last_good_rollback"
                else:
                    if lock_task.done() and lock_task.exception() is not None:
                        raise lock_task.exception()  # type: ignore[misc]
                    # 已取得共享锁（写锁已释放）：发当前校验通过的表
                    table = rt.good
                    served_from = "validated" if rt.mode == "auto" else "last_good_rollback"
            finally:
                rt.waiters.discard(rollback_future)

        lock_held = bool((rt.last_lock_report or {}).get("held"))
        payload = _table_payload(
            table, served_from=served_from, mode=rt.mode, lock_held=lock_held
        )
        response.headers["X-Table-Version"] = str(table.get("version"))
        response.headers["X-Paper-Type"] = paper_id
        response.headers["X-Served-From"] = served_from
        response.headers["Cache-Control"] = "no-store"
        return TableResponse.model_validate(payload)

    # ------------------------------------------------------- 值班管理
    @app.get(
        "/admin/state",
        tags=["值班管理"],
        summary="全部纸型的服务状态机快照（版本/模式/候选表/等待数/事件）",
    )
    async def admin_state() -> dict[str, Any]:
        return store.service_snapshot()

    @app.get(
        "/admin/events",
        tags=["值班管理"],
        summary="运行事件流水（回滚、晋升、坏表拒绝等）",
    )
    async def admin_events(paper: str | None = None, limit: int = 50) -> dict[str, Any]:
        if paper is not None and PAPER_BY_ID.get(paper) is None:
            raise HTTPException(status_code=404, detail={"error": "unknown_paper_type", "paper_type": paper})
        return {"events": store.recent_events(paper, limit)}

    @app.post(
        "/admin/papers/{paper_id}/rollback",
        tags=["值班管理"],
        summary="值班员把卡住的纸型切到上次校验通过的表，并唤醒等锁请求",
    )
    async def admin_rollback(paper_id: str, body: RollbackBody | None = None) -> dict[str, Any]:
        if PAPER_BY_ID.get(paper_id) is None:
            raise HTTPException(status_code=404, detail={"error": "unknown_paper_type", "paper_type": paper_id})
        body = body or RollbackBody()
        return store.rollback(paper_id, reason=body.reason, operator=body.operator)

    @app.post(
        "/admin/papers/{paper_id}/clear-rollback",
        tags=["值班管理"],
        summary="解除回滚标记（新版本仍须锁释放且校验通过才会切换）",
    )
    async def admin_clear_rollback(paper_id: str, body: RollbackBody | None = None) -> dict[str, Any]:
        if PAPER_BY_ID.get(paper_id) is None:
            raise HTTPException(status_code=404, detail={"error": "unknown_paper_type", "paper_type": paper_id})
        body = body or RollbackBody()
        return store.clear_rollback(paper_id, operator=body.operator)

    @app.post(
        "/admin/papers/{paper_id}/recheck",
        tags=["值班管理"],
        summary="立即执行一次候选表巡检/校验晋升（不必等轮询）",
    )
    async def admin_recheck(paper_id: str) -> dict[str, Any]:
        if PAPER_BY_ID.get(paper_id) is None:
            raise HTTPException(status_code=404, detail={"error": "unknown_paper_type", "paper_type": paper_id})
        return await asyncio.to_thread(store.recheck, paper_id)

    # ---------------------------------------------------- /proc 锁巡检
    @app.get(
        "/admin/locks",
        tags=["/proc 锁巡检"],
        summary="从 /proc/locks 与 /proc/*/fd 查每纸型持锁/等锁进程",
    )
    async def admin_locks() -> dict[str, Any]:
        return await asyncio.to_thread(store.refresh_lock_reports)

    return app


def _landing_html() -> str:
    return """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>打样台 · 纸型色阶校准表取表服务</title>
<style>
 body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;margin:0;background:#f5f6f8;color:#1f2430}
 header{background:#16324f;color:#fff;padding:28px 32px}
 header h1{margin:0 0 6px;font-size:24px}
 header p{margin:0;opacity:.85;font-size:14px}
 main{max-width:960px;margin:24px auto;padding:0 20px}
 .card{background:#fff;border:1px solid #e3e6ec;border-radius:10px;padding:20px 24px;margin:16px 0;box-shadow:0 1px 2px rgba(20,30,50,.04)}
 h2{font-size:17px;margin:0 0 12px;color:#16324f}
 a{color:#0b63c7;text-decoration:none}
 a:hover{text-decoration:underline}
 code,pre{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
 pre{background:#0f1b2d;color:#d7e3f4;padding:14px 16px;border-radius:8px;overflow-x:auto;font-size:12.5px;line-height:1.6}
 .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}
 .link{display:block;padding:14px 16px;border:1px solid #d4dae4;border-radius:8px;background:#fafbfd}
 .link b{display:block;margin-bottom:4px}
 .tag{display:inline-block;background:#e8f0fe;color:#174ea6;border-radius:999px;padding:2px 10px;font-size:12px;margin-right:6px}
 ol li{margin:6px 0;line-height:1.7;font-size:14px}
 .ok{color:#1a7f37;font-weight:600}
</style></head><body>
<header>
 <h1>打样台 · 按纸型取色阶校准表</h1>
 <p>FastAPI + Linux flock + /proc 锁巡检 ｜ 两种纸型样表（版本号 + 16 个色阶值）｜ 持锁可回滚旧表，坏表不覆盖好表</p>
</header>
<main>
 <div class="card">
  <h2>交互演示入口</h2>
  <div class="grid">
   <a class="link" href="/docs"><b>📘 Swagger UI（/docs）</b>在线 Try it out 全部接口</a>
   <a class="link" href="/redoc"><b>📄 ReDoc</b>只读接口文档</a>
   <a class="link" href="/openapi.json"><b>🧾 OpenAPI JSON</b>机器可读描述</a>
   <a class="link" href="/healthz"><b>❤️ /healthz</b>主进程存活检查</a>
   <a class="link" href="/papers"><b>📚 /papers</b>两种纸型与当前版本</a>
   <a class="link" href="/admin/locks"><b>🔒 /admin/locks</b>/proc 持锁/等锁进程</a>
   <a class="link" href="/admin/state"><b>🛠 /admin/state</b>状态机与事件</a>
   <a class="link" href="/papers/coated/table"><b>🎨 铜版纸表</b>coated</a>
   <a class="link" href="/papers/offset/table"><b>📖 双胶纸表</b>offset</a>
  </div>
 </div>
 <div class="card">
  <h2>Docker Compose 演示动线</h2>
  <ol>
   <li><span class="tag">启动</span><code>docker compose up -d --build</code>，浏览器打开 <a href="/docs">http://localhost:8000/docs</a></li>
   <li><span class="tag">写一半暂停</span>容器内启动写表进程（持写锁、留半份 JSON）：
<pre>docker compose exec -T api python -m app.writer write --paper coated \\
  --version COATED-2026.12.08-R2 --preset coated-r2 --pause-after 8</pre></li>
   <li><span class="tag">查锁</span>打开 <a href="/admin/locks">/admin/locks</a>：holder 是 writer 进程，waiters 含等锁进程与取表请求线程（均映射到 coated 锁文件）</li>
   <li><span class="tag">卡住回滚</span>在 /docs 调用 <code>POST /admin/papers/coated/rollback</code>；并发等锁的 GET 立即收到旧版本 <code>COATED-2026.12.01-R1</code> 与 16 个值，而 <a href="/papers/offset/table">offset</a> 照常取表</li>
   <li><span class="tag">写完切回</span><code>docker compose exec -T api python -m app.writer control --paper coated --action continue</code>；锁释放且校验通过后自动切到 R2</li>
   <li><span class="tag">坏表恢复</span>写一个越界坏表（<code>--preset bad-range</code>）并结束，服务校验拒绝、隔离坏表，继续发 R2 旧版</li>
  </ol>
  <p class="ok">本地无 Docker 时可用 <code>python scripts/selftest.py</code> 跑完整自测（自动起服务与写表进程）。</p>
 </div>
</main></body></html>"""


app = create_app()
