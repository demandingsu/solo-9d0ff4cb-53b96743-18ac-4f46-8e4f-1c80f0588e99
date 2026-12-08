# 实测报告：纸型色阶校准表取表服务

- 日期：2026-12-08（UTC）
- 被测代码：`/workspace`（FastAPI 服务 + `app.writer` 写表进程 + `/proc` 锁巡检）
- 结论：**需求两条必测主线（持锁切换旧表、坏表恢复）均实测通过；自动化 27 个 pytest 全过、端到端 37 项检查全过（退出码 0）。**

## 1. 测试环境

| 项 | 实际值 |
|----|--------|
| 操作系统 | Linux 6.8.0-147-generic（x86_64，容器/沙箱内） |
| Python | 3.11.2（venv） |
| FastAPI / Pydantic | 0.165.2 / 2.14.4 |
| Uvicorn | 0.56.0（`uvicorn[standard]`） |
| httpx / pytest | 0.29.0 / 9.2.0 |
| 文件系统 | `/workspace` 为 `/dev/sdb` ext4；`/proc/locks` 可读 |
| Docker | **本沙箱无 docker/podman 二进制、无 `/var/run/docker.sock`、无 root/sudo，无法实际 `docker compose up`**（见第 6 节） |

测试方式：

1. `python -m pytest tests/ -q`：校验规则、`/proc/locks` 解析（伪造 proc 树）、
   状态机晋升/隔离/持锁阻断/回滚唤醒、FastAPI 路由（TestClient 跑完整 lifespan）、
   写表器增量产物合法性。
2. `python scripts/selftest.py`：在 `var/selftest/data` 隔离目录中**自动启动真实
   uvicorn 进程**（随机端口、`CALIB_POLL_INTERVAL=0.4`）与**真实 `app.writer` 子进程**，
   用 httpx + 线程池并发，跑完整业务动线并输出 `var/selftest/selftest-result.json`。
3. 额外一次带原始转录的现场演示（`/tmp/calib_live_demo2.sh`，数据目录 `/tmp/calib-demo2`，
   端口 8012），抓取 `/admin/locks` 原始 JSON、回滚响应、并发请求应答与事件流水。

## 2. 自动化结果（最终一轮）

```
$ python -m pytest tests/ -q
...........................                                                             [100%]
27 passed, 1 warning in 1.24s
```

```
$ python scripts/selftest.py
==== 自测汇总: 37 项检查, 0 项失败 ====
selftest exit=0
```

37 项检查清单（全部 PASS，节选自 `var/selftest/selftest-result.json`）：

- 文档/基线：`/docs` 200 且为 Swagger UI；OpenAPI 含取表/回滚/锁巡检 9 个路径；
  列出 coated/offset 两纸型；coated=R1 16 值且响应头 `X-Table-Version` 一致；
  offset=R1 16 值；未知纸型 404。
- 持锁切换（场景 A）：
  - `/proc` 检出暂停写表进程为 coated 持锁者（pid 与 writer 子进程一致）；
  - `/proc/locks` 等锁条目映射到 coated，wait-lock 探针以 `WRITE` 模式等待且 cmdline 含 `wait-lock`；
  - 持锁进程 cmdline 含 `app.writer ... --paper coated`；
  - **4 个并发取表请求的服务线程以 `READ` 模式真实出现在 `/proc/locks` 等待队列（pid=uvicorn TGID）**；
  - 回滚接口 `released_waiters >= 4`、返回 `COATED-2026.12.01-R1`；
  - **4 个已等锁请求全部 200、版本 R1、16 值、`served_from=last_good_rollback`、响应头版本一致**；
  - 回滚后、锁仍持有时的新请求 <3s 收到 R1（`last_good_rollback`）；
  - offset 照常取 R1；`/healthz` ok 且服务进程存活；
  - `python -m app.writer locks --all-papers --json` 含持锁 pid 与纸型；
  - 探针退出后 `/proc` 等待条目清除。
- 自动切回（场景 A2）：`control continue` 成功；暂停 writer 写完以退出码 0 释放锁；
  状态机在 15s 内晋升 `COATED-2026.12.08-R2` 且 `mode=auto`、`candidate.status=validated-promoted`；
  GET 返回 R2 且 16 值与写入完全一致；coated 锁无持锁者。
- 半表恢复（场景 B1）：暂停时磁盘确有半份候选；`control abort` 后 writer 退出码 2、
  半份表保留；巡检以「JSON 解析失败（截断）」拒绝并移入 `quarantine/`；
  **coated 继续发 R2（不是 HALF 版本）**；坏表留档文件存在。
- 坏表恢复（场景 B2）：`--preset bad-range`（values[8]=999）完整写完；复检拒绝，
  错误含「超出 [0,255]」；GET 仍为 R2；offset 仍 R1；事件流水含
  `rollback / promoted / candidate-rejected` 三类。

## 3. 必测主线一：持锁切换（原始取证摘录）

来自干净同步的现场演示转录（角色经同步确认：w1=暂停写表进程 pid 689 持锁，
w2=wait-lock 探针 pid 698 等锁，uvicorn pid 672）：

`GET /admin/locks` 关键输出：

```text
[coated] 铜版纸 lock_inode=4995211 held=True waiters=1
  持锁 HOLDER pid=689 FLOCK mode=WRITE state=S (sleeping)
    cmdline: /tmp/venv/bin/python -m app.writer write --paper coated
             --version COATED-2026.12.08-R2 --preset coated-r2 --pause-after 8
  等锁 WAITER pid=698 FLOCK mode=WRITE comm=python
    cmdline: /tmp/venv/bin/python -m app.writer wait-lock --paper coated --hold-seconds 60
[offset] 双胶纸 lock_inode=4995213 held=False waiters=0
```

3 个并发 GET 排队后，`/proc/locks` 中同时可见探针与 **API 自己的 3 个共享读等待线程**
（`/proc/locks` 把工作线程的阻塞 flock 记在进程 TGID 672 下，已在开发期专门实验确认）：

```text
waiter pid=698 mode=WRITE cmd=... app.writer wait-lock --paper coated --hold-sec
waiter pid=672 mode=READ  cmd=/tmp/venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8...
waiter pid=672 mode=READ  cmd=/tmp/venv/bin/python -m uvicorn app.main:app ...
waiter pid=672 mode=READ  cmd=/tmp/venv/bin/python -m uvicorn app.main:app ...
服务端登记等锁 HTTP 请求数 = 3
```

值班员回滚响应（写锁仍在 pid 689 手中）：

```json
{
  "paper_type": "coated",
  "mode": "rollback",
  "served_version": "COATED-2026.12.01-R1",
  "rollback_operator": "值班员-小王",
  "reason": "现场演示：写表进程中途暂停卡住",
  "released_waiters": 3,
  "registered_waiters_at_signal": 3
}
```

3 个已等锁请求的实际应答：

```text
get1 -> coated COATED-2026.12.01-R1 | 色阶值 16 个 | last_good_rollback | 前4值 [0, 16, 32, 48]
get2 -> coated COATED-2026.12.01-R1 | 色阶值 16 个 | last_good_rollback | 前4值 [0, 16, 32, 48]
get3 -> coated COATED-2026.12.01-R1 | 色阶值 16 个 | last_good_rollback | 前4值 [0, 16, 32, 48]
```

回滚后新请求响应头：`x-table-version: COATED-2026.12.01-R1`、
`x-served-from: last_good_rollback`、`HTTP/1.1 200 OK`。
同一时刻：`offset -> OFFSET-2026.12.01-R1 16 值, validated`；
`healthz -> ok pid 672`。

## 4. 必测主线二：锁释放+校验通过切回 / 坏表恢复

继续写完合法 R2 后（控制文件 `continue` 被暂停进程消费）：

```text
w1 exit code=0
coated version = COATED-2026.12.08-R2
mode= auto | served= COATED-2026.12.08-R2 | candidate= validated-promoted | lock_held= False
```

事件流水（时间戳为 UTC）：

```text
14:37:19 service-start        | 已加载上次校验通过的表 version=COATED-2026.12.01-R1
14:37:20 writer-still-locked  | 写锁仍被持有（pid=689 ... --pause-after 8），候选表保持等待，不晋升
14:37:21 rollback             | 值班员(值班员-小王) ... 立即唤醒 3 个等锁请求
14:37:23 promoted             | 新版表校验通过并晋升: COATED-2026.12.01-R1 -> COATED-2026.12.08-R2；锁已释放，自动解除回滚、切回新版
14:37:24 candidate-rejected   | 候选表校验失败，继续发上次校验通过的表 version=COATED-2026.12.08-R2；
                                原因: values[8]=999 超出色阶范围 [0, 255]；色阶序列必须单调不减 ...
```

越界坏表后实测：

```text
rejection_count= 1
last_error= values[8]=999 超出色阶范围 [0, 255]；色阶序列必须单调不减: values[8]=999 > values[9]=160
坏表后 GET coated -> COATED-2026.12.08-R2
quarantine 留档: coated.20261208-143724.bad.json
```

半份表路径由 selftest B1 覆盖：abort 后 writer 退出码 2，
`quarantine/coated.*.bad.json` 内容为截断 JSON，错误为
`表不是合法 JSON（可能写到一半被截断）: Expecting ...`，服务继续发 R2。

## 5. 自测过程中真实发现并修复的缺陷

自测不是走过场——首轮运行确实抓到 3 个问题，均已修复并回归：

1. **写表器尾随逗号导致“写完的合法意图表”成为坏 JSON**（首轮 selftest A2 晋升超时暴露）：
   增量写表在最后一个可选字段 `note` 后固定写 `,\n}`，产出
   `"note": "...",\n}` 非法 JSON，被校验正确拒绝并隔离。改为尾部字段逗号前缀拼接，
   并新增 `tests/test_writer.py` 3 个回归用例（续写完产物通过完整 checksum 校验、
   abort 留半份解析失败、不暂停全量写合法）。修复后 selftest 37/37。
2. **`/proc/locks` 解析格式误判**（pytest 暴露）：真实格式为
   `105: -> FLOCK …`（箭头在锁编号冒号之后）且位置字段是三段
   `主:次:inode`（如 `00:4c:4798338`），初版正则把箭头放在行首、设备/inode 按两段解析。
   已按实测格式修正，并用伪造 proc 树的 `tests/test_proclock.py` 锁定映射行为。
3. **`python -m app.proclock` 入口缺 `--paper` 参数**（现场演示第 6 步暴露）：
   已补齐 `--paper/--json/--proc-root`，与 `app.writer locks` 入口一致并实测通过。

另：现场演示第 1 版驱动因同时启动 w1/w2 存在启动竞态，出现 w2 先持锁、w1 排队的角色互换
（服务映射本身仍正确）；正式 `selftest.py` 与第 2 版演示均采用“轮询确认 w1 的 pid 成为
holder 后再启动等待者”的同步，取证角色与设计一致。

## 6. Docker Compose 验证情况（如实说明）

- 本沙箱**未安装 Docker**（`which docker` 无结果、无 `/var/run/docker.sock`、无 sudo），
  因此无法在此执行 `docker compose up --build` 取得容器内实测。
- 已完成的等价/静态验证：
  - `docker-compose.yml` 通过 PyYAML 解析，服务 `api`、端口 `8000:8000`、
    卷 `./var/data:/data`、健康检查齐备；
  - `bash -n scripts/compose_demo.sh` 语法通过；`scripts/selftest.py` 与 `app/` 全部
    `py_compile`/`compileall` 通过；
  - 端到端自测使用与 Dockerfile `CMD` 等价的启动方式
    （`python -m uvicorn app.main:app --host … --port …`，单进程、同一份 `app` 代码、
    同一套 `CALIB_DATA_DIR`/flock/`/proc` 机制），37 项全过；
  - `requirements.txt` 锁定的 fastapi/uvicorn/pydantic 正是本机实测通过的版本；
    镜像基础 `python:3.11-slim-bookworm` 与本机 Python 3.11 同 minor。
- 在有 Docker 的机器上的复核命令：
  ```bash
  docker compose up -d --build
  bash scripts/compose_demo.sh        # 自动走完持锁回滚/切回/坏表恢复并断言
  # 或浏览器打开 http://localhost:8000/docs 按 README 动线手动演示
  ```

## 7. 余项与已知限制

1. **容器路径尚未在真实 Docker 守护进程下跑过**（环境限制，非代码问题）；
   需在带 Docker 的环境用 `scripts/compose_demo.sh` 做最后一英里复核。
2. 回滚标记为进程内状态：服务重启后回到 `auto`，但 `good/` 上次校验通过表持久，
   对外仍发旧版；启动巡检会处理遗留候选。
3. 取表等锁用「工作线程阻塞 flock + asyncio 竞速回滚」：被回滚抢先的线程会在写锁释放后
   自行解锁收尾；个位数并发已实测，超大并发可再加专用线程池/信号量。
4. 色阶校验目前为 0–255、16 值、单调不减 + checksum；若打样台需要 CMYK/密度单位、
   容差或多段曲线规则，扩展 `app/tables.py` 即可，接口与样表结构已预留 `unit`。
5. 未做 git 提交（按约定仅在用户要求时提交）；全部改动为工作区未跟踪/未提交状态，
   `var/`、`.pytest_cache/` 已被 `.gitignore` 排除，`var/selftest/` 保留了本轮自测日志与
   `selftest-result.json` 供核查。
