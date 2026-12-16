#!/bin/sh
# mp-assistant 容器入口：fresh-start 检查 → 幂等迁移 → 执行服务命令。
# compose 里由 migrate 服务先跑一次（app/worker 等它成功后再起，两容器不会并发建表），
# app/worker 通过 MPAN_SKIP_MIGRATE=1 跳过重复迁移。
set -e
cd /app

# v0.1.5：config.toml 可选——管理面板可完成全部日常配置（凭据/起点/学期/TOTP/LLM/词表）。
# 手动配置时挂载 ./config 目录并把文件放 config/config.toml（双路径自动探测）。
# 若按旧方式把单文件挂载到 /app/config.toml 且宿主机没先建文件，Docker 会把挂载点建成
# 同名目录——load_config 会容错为默认 Mock 配置并在看板提示，这里打印迁移指引。
if [ -d /app/config.toml ]; then
  echo "[entrypoint] 警告：/app/config.toml 是目录（单文件挂载且宿主机未建文件的产物），"
  echo "[entrypoint] 将以默认模拟配置启动。建议：宿主机 rm -rf config.toml，改挂载 ./config 目录，"
  echo "[entrypoint] 配置放 config/config.toml；或直接用管理面板完成全部配置。"
fi

if [ "${MPAN_SKIP_MIGRATE:-0}" = "1" ]; then
  echo "[entrypoint] MPAN_SKIP_MIGRATE=1，跳过迁移（由 migrate 服务负责）"
else
  python scripts/migrate.py
fi
exec "$@"
