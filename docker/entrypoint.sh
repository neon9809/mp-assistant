#!/bin/sh
# mp-assistant 容器入口：先做 fresh-start 配置兜底，再幂等迁移，最后执行服务命令。
# compose 里由 migrate 服务先跑一次（app/worker 等它成功后再起，两容器不会并发建表），
# app/worker 通过 MPAN_SKIP_MIGRATE=1 跳过重复迁移。
set -e
cd /app

# v0.1.2 fresh-start：没有 config.toml 就从 example 生成默认配置（Mock 模式，开箱可跑）；
# 挂载点被 Docker 建成目录（宿主机没先创建文件）时无法原地生成，load_config 会容错为
# 默认配置并提示，这里只打印可操作的指引。
if [ ! -e /app/config.toml ]; then
  echo "[entrypoint] 未发现 config.toml（fresh start）：已从 config.example.toml 生成默认配置（Mock 模式）"
  cp /app/config.example.toml /app/config.toml
elif [ -d /app/config.toml ]; then
  echo "[entrypoint] 警告：/app/config.toml 是目录（宿主机未先创建文件时 Docker 挂载的产物）。"
  echo "[entrypoint] 本次将以默认模拟配置启动。修复：宿主机执行 rm -rf config.toml && cp config.example.toml config.toml 后重启。"
fi

if [ "${MPAN_SKIP_MIGRATE:-0}" = "1" ]; then
  echo "[entrypoint] MPAN_SKIP_MIGRATE=1，跳过迁移（由 migrate 服务负责）"
else
  python scripts/migrate.py
fi
exec "$@"
