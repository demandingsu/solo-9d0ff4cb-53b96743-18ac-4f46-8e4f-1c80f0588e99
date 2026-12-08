# 打样台 · 纸型色阶校准表取表服务

面向打样台的 Linux 取表服务：**按纸型**提供带**版本号**和 **16 个色阶值**的校准表。
用 FastAPI 实现，配两种纸型样表、可中途暂停的写表进程、基于 `/proc` 的锁巡检、
值班员「切回上次校验通过表」的回滚能力，以及「锁释放 + 新版校验通过才切回、
坏表继续发旧版」的安全晋升状态机。Docker Compose 一键启动，浏览器从 `/docs` 演示。

## 做成的功能

| # | 需求 | 实现 |
|---|------|------|
| 1 | FastAPI Linux 取表服务 | `app/main.py`，uvicorn 运行；`/docs`(Swagger)、`/redoc`、`/openapi.json`、中文首页 `/` |
| 2 | 两种纸型样表，各有版本号 + 16 色阶值 | `samples/coated.json`（铜版纸 `COATED-2026.12.01-R1`，线性 16 级）、`samples/offset.json`（双胶纸 `OFFSET-2026.12.01-R1`，暗部加密曲线）；含 sha256 校验和 |
| 3 | 写表进程可写到一半暂停，随后写完或留半份 | `python -m app.writer write --paper … --pause-after 8`：写到第 8 个值后停在截断 JSON 上并**持锁等待**；`control --action continue` 补完，`--action abort`（或 SIGTERM）留下半份表、退出码 2 |
| 4 | 从 `/proc` 查持锁/等锁进程及对应纸型 | `GET /admin/locks` 与 `python -m app.proclock` / `app.writer locks`：解析 `/proc/locks` 的 `持锁行` 与 `-> 等待行`，按 `主:次设备号:inode` 匹配 `locks/<paper>.lock`，再用 `/proc/<pid>/cmdline`、`comm`、`status`、`/proc/<pid>/fd` 补全进程与纸型 |
| 5 | 值班员把卡住纸型切到上次校验通过的表 | `POST /admin/papers/{paper}/rollback`（可带 reason/operator）；服务始终保留 `good/<paper>.json` 上次校验通过表 |
| 6 | 写锁还在时，已等锁请求也收到旧表+版本号 | 取表请求在工作线程阻塞申请共享 flock（真实进入 `/proc/locks` 等待队列）并登记到纸型等待集合；回滚立即唤醒全部已排队请求，返回旧表与 `X-Table-Version`；回滚后新请求直接取旧表 |
| 7 | 其他纸型照常取表，主进程保持运行 | 每纸型独立锁/状态/候选目录；巡检异常按纸型隔离并记事件；`/healthz` 可探活；自测验证 offset 全程正常、服务进程不退出 |
| 8 | 锁释放且新版校验通过后才可切回；坏表继续发旧版 | 后台巡检（默认 0.4–1s）仅在能拿到纸型 EX 锁时处理候选；严格校验 16 值/范围/单调/纸型/checksum；通过才原子替换 `good/` 并归档、自动解除回滚；失败把坏表移入 `quarantine/`，旧表不动 |
| 9 | Docker Compose 启动，从 `/docs` 演示 | `Dockerfile`（python:3.11-slim）+ `docker-compose.yml`（8000 端口、`./var/data:/data` 卷、健康检查）；`scripts/compose_demo.sh` 自动走完整动线 |
| 10 | 自测与实测报告 | `tests/`（27 个 pytest）+ `scripts/selftest.py`（37 项端到端检查，自动起真实服务与写表进程）；结果见 [`TEST_REPORT.md`](TEST_REPORT.md) |

## 目录结构

```
.
├── app/
│   ├── main.py        # FastAPI 路由、取表等锁/回滚竞速、管理接口、/docs 与中文首页
│   ├── config.py      # 路径与环境变量（CALIB_DATA_DIR 等）
│   ├── papers.py      # 两种纸型注册表与文件约定
│   ├── tables.py     # 表模型、16 值/范围/单调/checksum 校验、原子写
│   ├── proclock.py    # /proc/locks + /proc/*/fd 巡检（含 python -m app.proclock）
│   ├── runtime.py     # 每纸型状态机、等待者队列、候选晋升/隔离、后台巡检、事件流水
│   ├── writer.py      # 写表进程 CLI：write / wait-lock / control / locks
│   └── seed.py        # 样表定义与首次启动播种
├── samples/           # 两种纸型样表（随镜像分发，首次启动复制到 good/）
├── scripts/
│   ├── selftest.py        # 端到端自测（默认自动起服务，37 项断言）
│   └── compose_demo.sh    # Docker Compose 全流程演示+断言
├── tests/             # pytest 单元/集成测试（27 个）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt / requirements-dev.txt
└── TEST_REPORT.md     # 实测结果、取证摘录与余项
```

运行期数据（`CALIB_DATA_DIR`，容器内 `/data`，Compose 绑定 `./var/data`）：

```
/data
├── locks/<paper>.lock            # 每纸型一把 flock（writer 持 EX；取表线程等 SH）
├── good/<paper>.json             # 上次校验通过、当前对外服务的表（原子替换）
├── staging/<paper>.candidate.json # 写表进程正在写的候选（可能是半份）
├── quarantine/<paper>.<ts>.bad.json  # 校验失败坏表留档
├── archive/<paper>.<version>.<sha>.json  # 已晋升候选留档
├── control/<paper>.cmd          # 暂停控制文件（continue/abort）
└── events.jsonl                  # 回滚/晋升/拒绝/锁等待事件流水
```

## 方式一：Docker Compose（推荐）

前置：Docker Engine 20.10+ 与 Compose v2。

```bash
docker compose up -d --build          # 构建并启动，首次会把 samples/ 播种到 ./var/data/good
docker compose ps                     # 健康检查通过后
# 浏览器打开 http://localhost:8000/docs
```

一键自动演示（含断言，需要 `curl`、`python3`）：

```bash
bash scripts/compose_demo.sh
```

手动按 `/docs` 动线演示（在项目根目录执行）：

```bash
# 1) 基线取表（也可直接在 /docs 点 Try it out）
curl -s http://localhost:8000/papers/coated/table | python3 -m json.tool
curl -s http://localhost:8000/papers/offset/table | python3 -m json.tool

# 2) 另开终端：写表进程写到第 8 个色阶值后暂停，持写锁、留下半份 JSON
docker compose exec api python -m app.writer write --paper coated \
  --version COATED-2026.12.08-R2 --preset coated-r2 --pause-after 8

# 3) 再开终端：从 /proc 查持锁/等锁进程与纸型
curl -s http://localhost:8000/admin/locks | python3 -m json.tool
docker compose exec api python -m app.writer locks --all-papers

# 4) 制造并发等锁请求（可在 /docs 或多个终端同时 GET /papers/coated/table）
for i in 1 2 3 4; do curl -s http://localhost:8000/papers/coated/table -o /tmp/w$i.json & done

# 5) 值班员回滚卡住的纸型 -> 已等锁请求收到旧版 COATED-2026.12.01-R1
curl -s -X POST http://localhost:8000/admin/papers/coated/rollback \
  -H 'Content-Type: application/json' \
  -d '{"reason":"写表中途暂停卡住","operator":"值班员"}' | python3 -m json.tool
wait; for f in /tmp/w*.json; do python3 -c "import json,sys; d=json.load(open('$f')); print(d['version'], d['served_from'], len(d['values']))"; done
curl -s http://localhost:8000/papers/offset/table | python3 -m json.tool   # 另一纸型照常

# 6) 让暂停的写表进程写完 -> 锁释放、校验通过后自动切到 R2
docker compose exec api python -m app.writer control --paper coated --action continue
sleep 2; curl -s http://localhost:8000/papers/coated/table | python3 -c "import sys,json; d=json.load(sys.stdin); print(d['version'], d['served_from'])"

# 7) 坏表恢复：写一份越界坏表并结束，服务拒绝后继续发 R2
docker compose exec api python -m app.writer write --paper coated \
  --version COATED-BAD-RANGE --preset bad-range
curl -s -X POST http://localhost:8000/admin/papers/coated/recheck >/dev/null
curl -s http://localhost:8000/papers/coated/table | python3 -c "import sys,json; print(json.load(sys.stdin)['version'])"
curl -s http://localhost:8000/admin/state | python3 -m json.tool

# 收尾
docker compose down
```

> 想演示「留下半份表」：把第 2 步的暂停进程用
> `docker compose exec api python -m app.writer control --paper coated --action abort`
> （或 `docker compose exec api kill -TERM <writer pid>`）结束；
> 半份 JSON 留在 `./var/data/staging/`，巡检校验失败后隔离到 `quarantine/`，旧版继续服务。

## 方式二：本机直接运行（无 Docker 时用于开发/自测）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt          # 运行服务只需 fastapi/uvicorn/pydantic
export CALIB_DATA_DIR=$PWD/var/data      # 不设则默认 <repo>/var/data
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 打开 http://localhost:8000/docs
```

写表进程（另开终端，同样设置 `CALIB_DATA_DIR`）：

```bash
python -m app.writer write --paper coated --version COATED-2026.12.08-R2 \
  --values 0,12,26,42,60,80,102,126,152,180,205,226,240,249,253,255 \
  --pause-after 8
python -m app.writer control --paper coated --action continue   # 或 abort
python -m app.writer wait-lock --paper coated                    # 制造 /proc 等锁进程
python -m app.proclock --json                      # /proc 锁巡检（默认全部纸型，可加 --paper coated）
python -m app.writer locks --all-papers             # 等价的 writer 子命令（人类可读文本）
```

### 自测

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -q            # 27 个单元/集成测试
python scripts/selftest.py            # 37 项端到端检查：自动起随机端口服务 + 真实 writer
```

`selftest.py` 默认在 `var/selftest/` 下使用隔离数据目录、保存 `server.log`、
各 writer 日志与 `selftest-result.json`，覆盖：基线取表、`/proc` 持/等锁映射、
4 个并发等锁请求在回滚后收旧表、回滚后新请求即时旧表、offset 不受影响、
主进程存活、合法 R2 锁释放后自动切回、半表 abort 恢复、越界坏表恢复、事件流水。
也可 `python scripts/selftest.py --base-url http://localhost:8000` 对已运行服务做 HTTP 断言。

## HTTP API 一览

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/` | 中文演示首页（入口与动线） |
| GET | `/docs` | Swagger UI（可直接 Try it out） |
| GET | `/redoc` / `/openapi.json` | ReDoc / OpenAPI 描述 |
| GET | `/healthz` | 存活检查（pid、uptime、data_dir） |
| GET | `/papers` | 两种纸型、当前版本、mode、锁状态 |
| GET | `/papers/{paper_id}/table` | 取表：`version` + `values[16]`；响应头 `X-Table-Version`/`X-Served-From`；body 额外含 `served_from`(`validated`/`last_good_rollback`)、`mode`(`auto`/`rollback`)、`lock_held` |
| GET | `/admin/state` | 全部纸型状态机快照（候选状态、等待请求数、锁持有者/等待者、最近事件） |
| GET | `/admin/locks` | `/proc` 锁巡检：每纸型 holder/waiters 的 pid、cmdline、state、fd、dev:inode |
| GET | `/admin/events?paper=&limit=` | 事件流水 |
| POST | `/admin/papers/{paper_id}/rollback` | 值班员回滚到上次校验通过表，唤醒等锁请求；body `{"reason":"…","operator":"…"}` |
| POST | `/admin/papers/{paper_id}/clear-rollback` | 解除回滚标记（不直接换版；新版仍须校验通过才晋升） |
| POST | `/admin/papers/{paper_id}/recheck` | 立即执行一次候选巡检/校验晋升 |

纸型 id：`coated`（铜版纸）、`offset`（双胶纸）。未知纸型返回 404 并给出已知列表。

## 关键设计说明

- **锁是 Linux flock，且写进程全程持锁**：writer 在写候选前获取 `locks/<paper>.lock`
  的排他锁，中途暂停不释放；取表请求在工作线程申请共享锁，因此排队中的 HTTP 请求
  会以 uvicorn 进程 TGID 出现在 `/proc/locks`（工作线程的阻塞 flock 记在进程 TGID 下，已实测）。
- **回滚不依赖抢锁**：值班员回滚是应用层动作——把纸型置为 `rollback` 并直接用内存中的
  上次校验通过表应答已排队的 future；即使内核写锁仍被卡住的 writer 持有，请求也能拿到旧表。
  回滚模式下的新请求直接发 `good/` 旧表。
- **切换回新版有严格闸门**：巡检只有在 `LOCK_EX|LOCK_NB` 成功（写锁已释放、无读锁瞬态占用）
  时才读候选；JSON 解析 + 16 值 + `[0,255]` + 单调不减 + 纸型一致 + checksum 全部通过，
  才原子替换 `good/` 并把模式从 rollback 自动恢复为 auto。任一失败则隔离坏表、保留旧表。
- **故障隔离**：每纸型独立运行时对象、锁文件与目录；后台循环对单纸型异常 catch 并记事件，
  主进程与其他纸型不受影响。
- **容器内 `/proc` 即容器 PID 命名空间**：写表进程通过 `docker compose exec api …`
  在同一容器内运行，`/admin/locks` 看到的 pid/cmdline 与容器内 `ps` 一致。

## 配置（环境变量）

| 变量 | 默认 | 说明 |
|------|------|------|
| `CALIB_DATA_DIR` | `<repo>/var/data`（镜像内 `/data`） | 运行期数据根目录 |
| `CALIB_SAMPLES_DIR` | `<repo>/samples`（镜像内 `/app/samples`） | 样表目录 |
| `CALIB_POLL_INTERVAL` | `1.0`（selftest 用 0.4） | 候选巡检周期秒 |
| `CALIB_PROC_ROOT` | `/proc` | procfs 根（测试可注入伪造 proc 树） |

## 实测结论摘要

- `pytest tests/`：**27 passed**。
- `scripts/selftest.py`：**37/37 项检查通过，退出码 0**（含两条必测主线：
  持锁切换旧表、坏表恢复）。
- 现场手工取证转录与完整数据见 [`TEST_REPORT.md`](TEST_REPORT.md)。

## 余项与限制

1. 本构建沙箱**没有 Docker 守护进程/CLI**，未能在此环境实际 `docker compose up --build`；
   已做的等价验证：Compose YAML 解析通过、`bash -n` 演示脚本通过、用与镜像 CMD 相同的
   `uvicorn app.main:app` 直跑完成全部端到端验证、依赖版本即 `requirements.txt` 锁定版本。
   在有 Docker 的机器上执行 `bash scripts/compose_demo.sh` 即可复核容器路径。
2. 回滚是**运行时状态**（内存），服务重启后模式回到 `auto`，但 `good/` 中上次校验通过表持久化，
   重启即继续发该表；遗留的半份/坏候选会在启动巡检时被拒绝隔离。
3. 取表等待采用「内核 flock 阻塞线程 + asyncio 竞速回滚」：被回滚抢先的请求其锁等待线程
   会在写锁释放后自行收尾（立即解锁关闭）；超高并发下受 uvicorn/默认线程池容量约束，
   本演示场景（个位数并发）已实测，生产可按需改为信号量/专用锁队列。
4. 样表色阶定义为 0–255 灰阶数值与单调曲线；如打样台需要 CMYK/密度单位或更复杂校验规则，
   在 `app/tables.py` 的校验规则与 `samples/` 中扩展即可（校验器与接口已留出 `unit` 字段）。
