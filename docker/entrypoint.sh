#!/bin/sh
# mp-assistant 容器入口（v0.5.1 / 审计 P1-6）：先幂等迁移，再执行服务命令。
# compose 里由 migrate 服务先跑一次（app/worker 等它成功后再起，两容器不会并发建表），
# app/worker 通过 MPAN_SKIP_MIGRATE=1 跳过重复迁移。
set -e
cd /app
if [ "${MPAN_SKIP_MIGRATE:-0}" = "1" ]; then
  echo "[entrypoint] MPAN_SKIP_MIGRATE=1，跳过迁移（由 migrate 服务负责）"
else
  python scripts/migrate.py
fi
exec "$@"
