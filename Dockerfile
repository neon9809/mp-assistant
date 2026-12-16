# mp-assistant 多阶段构建：builder 装依赖 → runtime 只带运行时必需品
# 目标平台：linux/amd64 + linux/arm64（GitHub Actions buildx 自动构建，见 .github/workflows/docker.yml）
# 服务分工（migrate / app / worker）见 docker-compose.yml

# ---------- 阶段 1：builder ----------
FROM python:3.12-slim AS builder
WORKDIR /build

# 依赖清单先行，代码变更时命中层缓存。
# PIP_INDEX_URL：国内部署本地构建时传镜像站加速（如
#   docker compose build --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple migrate）；
# 默认留空走官方源，CI（GHCR 构建）不受影响。
ARG PIP_INDEX_URL=""
COPY requirements.txt ./
RUN pip install --no-cache-dir --prefix=/install --retries 10 --timeout 120 \
    ${PIP_INDEX_URL:+--index-url "$PIP_INDEX_URL"} -r requirements.txt

# ---------- 阶段 2：runtime ----------
FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/install/bin:${PATH}" \
    PYTHONPATH="/install/lib/python3.12/site-packages"

WORKDIR /app

# 只拷贝依赖产物（不含 pip 缓存 / 编译工具链）
COPY --from=builder /install /install

COPY mpan ./mpan
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./
COPY scripts ./scripts
COPY docker/entrypoint.sh /entrypoint.sh
COPY config.example.toml ./
COPY themes ./themes
RUN chmod +x /entrypoint.sh && mkdir -p /app/data
VOLUME ["/app/data"]

EXPOSE 8501
EXPOSE 8502
EXPOSE 8503

# 默认起看板；worker / migrate 服务用 command 覆盖
ENTRYPOINT ["/entrypoint.sh"]
CMD ["streamlit", "run", "app/app.py", "--server.port=8501", "--server.address=0.0.0.0"]
