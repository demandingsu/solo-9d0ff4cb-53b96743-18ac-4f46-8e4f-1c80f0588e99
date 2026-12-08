#!/usr/bin/env bash
# Docker Compose 全流程演示 + 断言（需要 docker compose 与 curl、python3）。
# 对应 README「Docker Compose 演示」一节；在有 Docker 守护进程的机器上运行：
#   bash scripts/compose_demo.sh
set -euo pipefail

cd "$(dirname "$0")/.."
BASE="${BASE_URL:-http://localhost:8000}"
DC="docker compose"
OLD_VERSION="COATED-2026.12.01-R1"
NEW_VERSION="COATED-2026.12.08-R2"
FAIL=0

say() { printf '\n\033[1;36m==== %s ====\033[0m\n' "$*"; }
ok()   { printf '\033[1;32m[PASS]\033[0m %s\n' "$*"; }
bad()  { printf '\033[1;31m[FAIL]\033[0m %s\n' "$*"; FAIL=1; }

jget() { python3 -c "import sys,json; d=json.load(sys.stdin); print($1)"; }

say "1. 构建并启动 Docker Compose"
$DC up -d --build
for i in $(seq 1 60); do
  if curl -fsS "$BASE/healthz" >/dev/null 2>&1; then break; fi
  sleep 2
done
curl -fsS "$BASE/healthz" | python3 -m json.tool
ok "healthz 就绪；浏览器打开 $BASE/docs 查看 Swagger"

say "2. 基线：两种纸型样表（版本号 + 16 色阶值）"
COATED=$(curl -fsS "$BASE/papers/coated/table")
OFFSET=$(curl -fsS "$BASE/papers/offset/table")
echo "$COATED" | jget "d['version']"
[ "$(echo "$COATED" | jget "d['version']")" = "$OLD_VERSION" ] \
  && [ "$(echo "$COATED" | jget "len(d['values'])")" = "16" ] && ok "coated 基线 $OLD_VERSION / 16 值" || bad "coated 基线不符"
[ "$(echo "$OFFSET" | jget "d['version']")" = "OFFSET-2026.12.01-R1" ] \
  && [ "$(echo "$OFFSET" | jget "len(d['values'])")" = "16" ] && ok "offset 基线 / 16 值" || bad "offset 基线不符"

say "3. 写表进程写到第 8 个值暂停（持 coated 写锁，留半份 JSON）"
$DC exec -d api python -m app.writer write --paper coated \
  --version "$NEW_VERSION" --preset coated-r2 --pause-after 8
sleep 3
LOCKS=$(curl -fsS "$BASE/admin/locks")
echo "$LOCKS" | python3 -m json.tool | sed -n '1,80p'
HOLDER_PID=$(echo "$LOCKS" | jget "next(p for p in d['paper_reports'] if p['paper_type']=='coated')['holder']['pid']")
[ -n "$HOLDER_PID" ] && ok "/proc 检出 coated 持锁进程 pid=$HOLDER_PID" || bad "未检出持锁者"

say "4. 并发 4 个取表请求（等锁）+ 一个 wait-lock 等锁进程"
$DC exec -d api python -m app.writer wait-lock --paper coated --hold-seconds 120
mkdir -p /tmp/calib-demo-wait
for i in 1 2 3 4; do
  curl -fsS "$BASE/papers/coated/table" -o "/tmp/calib-demo-wait/w$i.json" &
done
sleep 3
STATE=$(curl -fsS "$BASE/admin/state")
WAITING=$(echo "$STATE" | jget "next(p for p in d['papers'] if p['paper_type']=='coated')['waiting_requests']")
[ "$WAITING" -ge 4 ] && ok "服务端登记等锁 HTTP 请求 $WAITING 个" || bad "等锁请求数不足: $WAITING"
curl -fsS "$BASE/admin/locks" | jget "[(w['pid'],w['lock_mode'],w.get('cmdline','')[:60]) for p in d['paper_reports'] if p['paper_type']=='coated' for w in p['waiters']]"

say "5. 值班员回滚 coated -> 上次校验通过表（锁仍持有）"
RB=$(curl -fsS -X POST "$BASE/admin/papers/coated/rollback" -H 'Content-Type: application/json' \
  -d '{"reason":"compose demo：写表卡住，切旧表","operator":"值班员"}')
echo "$RB" | python3 -m json.tool
[ "$(echo "$RB" | jget "d['served_version']")" = "$OLD_VERSION" ] \
  && [ "$(echo "$RB" | jget "d['released_waiters']")" -ge 4 ] && ok "回滚唤醒等锁请求并返回 $OLD_VERSION" || bad "回滚响应不符"
wait
for i in 1 2 3 4; do
  V=$(jget "d['version']" < "/tmp/calib-demo-wait/w$i.json")
  F=$(jget "d['served_from']" < "/tmp/calib-demo-wait/w$i.json")
  N=$(jget "len(d['values'])" < "/tmp/calib-demo-wait/w$i.json")
  echo "  等锁请求 w$i -> version=$V values=$N from=$F"
  [ "$V" = "$OLD_VERSION" ] && [ "$N" = "16" ] && [ "$F" = "last_good_rollback" ] \
    && ok "w$i 收到旧表+版本号" || bad "w$i 未收到旧表"
done
curl -fsS "$BASE/papers/offset/table" | jget "'offset 照常: ' + d['version'] + ' values=' + str(len(d['values']))"
curl -fsS "$BASE/healthz" | jget "'主进程存活 pid=' + str(d['pid']) + ' uptime=' + str(d['uptime_seconds'])"

say "6. 继续写完合法 R2 -> 锁释放+校验通过 -> 自动切回"
$DC exec -T api python -m app.writer control --paper coated --action continue
for i in $(seq 1 30); do
  V=$(curl -fsS "$BASE/papers/coated/table" | jget "d['version']" || true)
  [ "$V" = "$NEW_VERSION" ] && break
  sleep 1
done
echo "coated now: $V"
[ "$V" = "$NEW_VERSION" ] && ok "自动切回 $NEW_VERSION" || bad "未切到新版（当前 $V）"

say "7. 坏表恢复：越界坏表被拒，继续发 R2"
$DC exec -T api python -m app.writer write --paper coated --version COATED-BAD-RANGE --preset bad-range
curl -fsS -X POST "$BASE/admin/papers/coated/recheck" >/dev/null
sleep 2
BAD_STATE=$(curl -fsS "$BASE/admin/state")
echo "$BAD_STATE" | jget "next(p for p in d['papers'] if p['paper_type']=='coated')['candidate']"
V=$(curl -fsS "$BASE/papers/coated/table" | jget "d['version']")
[ "$V" = "$NEW_VERSION" ] && ok "坏表后继续发 $NEW_VERSION" || bad "坏表后版本异常: $V"

say "8. 事件流水"
curl -fsS "$BASE/admin/events?paper=coated&limit=20" | jget "[(e['kind'],e['message'][:80]) for e in d['events']]"

rm -rf /tmp/calib-demo-wait
if [ "$FAIL" -ne 0 ]; then
  echo "\n存在失败检查，请查看上方 [FAIL] 与 'docker compose logs api'。"
  exit 1
fi
echo "\n全部 Compose 演示断言通过。服务仍在运行：$BASE/docs（停止: docker compose down）"
