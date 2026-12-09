# 部署文档

适用版本：v0.1.8 · 三种方式：Docker Compose（推荐）/ GHCR 镜像 / 源码部署

## 1. 环境要求

| 方式 | 要求 |
|---|---|
| Docker Compose | Docker 24+，Compose v2.24.4+，amd64 或 arm64 |
| 源码部署 | Python 3.9+，pip；无其他系统依赖（jieba/plotly 等纯 pip 安装） |
| 真实数据 | 已认证公众号 + 管理员配合开通开发者中心（Mock 模式不需要） |

## 2. Docker Compose 部署（推荐）

```bash
git clone https://github.com/neon9809/mp-assistant.git && cd mp-assistant
mkdir -p data config
# 可选：如需文件配置，首次部署时复制 config.example.toml 到 config/config.toml
docker compose up -d          # migrate（一次性迁移）→ app(8501) + worker
docker compose logs migrate   # 看迁移输出；可重复执行
curl http://localhost:8501/_stcore/health   # 200 即就绪
```

服务说明：

| 服务 | 说明 |
|---|---|
| `migrate` | 一次性任务：`scripts/migrate.py` 幂等迁移（空库建表 / 旧库升级），app/worker 等它成功后再启动 |
| `app` | Streamlit 看板，端口 8501，healthcheck `/_stcore/health` |
| `worker` | 常驻 worker：每日 08:10 同步 + 启动补漏 + 管理任务队列 |
| `api` | 检索 API（v0.1.12），端口 8502（`0.0.0.0:8502`），healthcheck `/api/v1/health`；密钥在管理面板「API 密钥」生成 |

**关于 `api` 服务**：明文 HTTP（内网部署决策），鉴权只靠 API Key；必须**单实例运行**——分钟限流与全文小时配额计数在进程内存，多实例各自计数、限额按实例数放大。access log 默认关闭（URL 含搜索词），需要时 `command` 加 `--access-log`。上线步骤与接口契约见 README「检索 API」章节；发布后记得把「检索」页加入管理面板的受保护页面。

数据都在宿主机 `./data`（SQLite 库、审计日志、备份、词表），升级镜像不丢数据。

**默认：构建当前源码。** `docker compose up -d` 由 `migrate` 使用 `pull_policy: build` 从当前工作树构建 `localhost/mp-assistant:local`。`app`、`worker` 只使用本地镜像，不会回退到远端应用镜像。Dockerfile 的基础镜像和安装依赖仍可能需要联网。

**可选：只使用 GHCR 发布镜像。** 在同一目录放置 `docker-compose.yml` 和 `docker-compose.ghcr.yml`，不需要源码。将以下两个变量持久化到该部署目录的 `.env`，或在每个运维终端设置；后续备份、恢复和升级都要沿用同一选择：

```bash
export COMPOSE_FILE=docker-compose.yml:docker-compose.ghcr.yml
export MPAN_IMAGE_SHA256='替换为已验证的多架构镜像摘要的64位十六进制值'
docker compose config --images       # 应只显示同一个 ghcr.io/...@sha256:... 镜像
docker compose pull && docker compose up -d --no-build
```

`.env` 中直接写 `变量名=值`。覆盖文件移除构建配置，三个服务使用同一个摘要；不提供摘要会报错，不会使用 `latest`。两种模式共用数据卷和端口配置，默认仅绑定 `127.0.0.1:8501`；检索 API（api 服务）默认绑定 `0.0.0.0:8502`，仅靠 API Key 鉴权——公网暴露需自行评估，或改为 `127.0.0.1:8502:8502` 后加反代。

## 3. 源码部署

```bash
git clone https://github.com/<OWNER>/mp-assistant.git && cd mp-assistant
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# 可选：如需文件配置，首次部署时复制 config.example.toml 到 config.toml
.venv/bin/python scripts/migrate.py       # 幂等迁移（可重复执行）
.venv/bin/streamlit run app/app.py --server.address 127.0.0.1
.venv/bin/python -m mpan.worker           # 常驻 worker（推荐）
```

裸 cron 方式（`--once` 幂等，任意时刻可跑）：

```bash
10 8 * * * cd ~/mp-assistant && .venv/bin/python -m mpan.worker --once >> data/sync.log 2>&1
50 7 * * * cd ~/mp-assistant && .venv/bin/python scripts/backup_db.py    # 每日备份
```

## 4. 配置说明（config.toml 可选，日常配置用管理面板）

```toml
[auth]
# 推荐用 TOTP（管理员面板或下面命令生成）；totp_secret 留空且不设 password 时看板免登录（仅本机调试）
# totp_secret = ""                       # 使用下文命令独立生成，不要复用示例密钥
# password = ""                          # 静态密码兜底（默认留空禁用）
debug_noauth = false                     # 生产必须 false
totp_pages = ["总览", "榜单", "关键词", "选题助手", "专题榜单", "系统状态", "管理"]

[[accounts]]
name = "示例账号"       # 看板显示名，可自定义
mock = true             # true=确定性 Mock（零凭据体验）；接入真实数据改 false
appid = ""              # 公众平台 AppID
secret = ""             # AppSecret（也可只在管理面板保存，不落 config.toml）

[periods]
# 学期起止，用于看板学期切换；不填则自动按月/年分组
# [[periods.semester]]
# name = "2026 春季学期"
# start = "2026-03-02"
# end = "2026-07-10"

[llm]
enabled = false          # 选题建议/榜单总结/分类；false 时全部离线可用
base_url = "https://open.bigmodel.cn/api/paas/v4"
model = "glm-4-flash"
api_key = ""             # 建议只在管理面板保存
```

配置优先级：管理面板（settings.json，热生效）> config.toml。**config.toml 完全可选**：
不提供时全部走面板配置（首次进入按引导新增账号，可选模拟数据）；手动配置放 `config/config.toml`
（Compose 只挂载 `./config:/app/config:ro`；源码部署也可使用项目根 `config.toml`）。
AppSecret / TOTP / LLM Key 都建议只在管理面板保存（原子落盘 0600，不进 git）。

## 5. 接入真实数据

1. 公众平台（mp.weixin.qq.com）管理员扫码 → 设置与开发 → 开发者中心 → 成为开发者，
   获取 **AppID / AppSecret**（Secret 重置后只显示一次，妥善保存）；
2. 基本配置 → IP 白名单 → 加入部署机出口 IP（查询：`curl ifconfig.me`）；
3. 确认账号为**已认证**公众号（数据接口仅认证账号可调用）；
4. `config.toml` 填入 appid/secret、`mock = false`（或看板管理面板里改）；
5. 执行一次 `python -m mpan.ingest sync`（终点自动截断到昨日，缺口自动回补）；
6. 数据时间范围限制：官方逐篇数据有可查窗口，超出范围的日期无法补抓，以接口返回为准。

## 6. 安全初始化（公网暴露前必读）

新实例由部署者在可信交互终端初始化，不能在网页上认领管理员。先保持外部入口关闭，在部署主机的项目根目录按部署方式任选一条命令：

```bash
docker compose exec app python -m mpan.ingest admin-passwd  # Compose，app 已就绪
.venv/bin/python -m mpan.ingest admin-passwd                # 源码，使用与服务相同的数据目录
```

按提示输入两次相同的独立管理员密码（至少 8 位）。在 CI 或其他非 TTY 环境请改用可信交互终端，不要使用 `exec -T`、命令行参数或管道传密码。已有管理员无需执行此命令，重复运行会重设密码。

1. 从本机或 SSH 隧道打开看板，刷新后用管理员密码解锁；无账号时先在「公众号凭据」新增账号；
2. 管理 → 安全 → **TOTP 动态验证码** → 「生成绑定密钥」→ 验证器 App
   （Google Authenticator / 1Password 等）扫码或手动录入 → 输入 App 当前 6 位动态码
   确认 → **立即生效**（写入 settings.json，登录门随即开启）；
3. 受保护页面保持默认（全部页面受保护）；换手机先「解除绑定」再重新绑定。

看板 TOTP 的文件配置方式（与管理员密码独立）：

```bash
python -c "import pyotp; print(pyotp.random_base32())"   # 生成密钥
# 填入 config.toml [auth].totp_secret（容器部署需重启生效），验证器 App 手动录入该密钥
```

- **必须**：HTTPS 反向代理（Caddy/Nginx）+ TOTP 登录 + `debug_noauth = false`；
- 建议保持 `totp_pages` 全部页面受保护（默认）；
- 登录限流（15 分钟错 5 次锁定）与管理操作审计在 `data/audit.log` 查看；
- `config.toml` 与 `data/` 不提交 git、不进镜像。

Caddy 反代示例：

```
dash.example.com {
    reverse_proxy 127.0.0.1:8501
}
```

## 7. 备份与恢复

```bash
.venv/bin/python scripts/backup_db.py 30
# 或在运行中的 Compose 实例上备份（默认保留 14 天）
docker compose exec -T app python scripts/backup_db.py
```

脚本仅备份 SQLite，不含 `settings.json` 或配置文件。它使用在线一致快照，比对关键表行数并校验完整性，通过后才发布压缩包。备份目录为 `0700`，新包为 `0600`；升级后检查历史备份和异地副本权限。临时目录至少预留两份未压缩快照的空间。

恢复前暂停定时任务，停止所有访问此库的进程（包括其他容器），确认没有迁移进行中。数据库配置须指向可信目录中的实际文件；文件或任一级父目录为符号链接时会拒绝恢复，包括悬空链接。目标卷另留一份解压库和一份原库副本的空间。用备份命令实际打印的文件名替换示例值：

```bash
archive=/app/data/backups/实际文件名.db.gz
docker compose stop app worker &&
  docker compose run --rm --no-deps --entrypoint python app scripts/backup_db.py --restore "$archive" &&
  docker compose run --rm --no-deps --entrypoint python migrate scripts/migrate.py &&
  docker compose start app worker
```

源码部署停库后运行：

```bash
.venv/bin/python scripts/backup_db.py --restore data/backups/实际文件名.db.gz &&
  .venv/bin/python scripts/migrate.py
```

仅在恢复和迁移都成功后重启服务。两种方式都在目标库同一文件系统解压，验证 `integrity_check` 和关键表可读后，保留 `mpan.db.pre-restore-*` 原库副本，再原子替换。缺包、解压或校验失败不会覆盖现库；保持停服，换一个已知良好的备份重试。若提示存在 `-wal`、`-shm` 或 `-journal`，不要直接删除：确认客户端全部退出，让 SQLite 正常完成恢复和关闭，再重试。核对恢复数据后，按保留策略单独清理原库副本。

## 8. 升级

从旧版升级前先阅读[认证安全升级](SECURITY_UPGRADE.md)：保留原数据卷，旧看板和管理员令牌失效，已有管理员密码保留。确认看板门禁和管理员解锁分别生效后再恢复外部入口。

镜像工作流在 Python 3.12 上用镜像同一份 `requirements.txt` 运行完整 pytest；失败不构建、不推送。PR 和手动触发只验证；`main` 推送更新 `main`、`sha-*`，不更新 `latest`；稳定版本标签（如 `v1.2.3`）发布 `1.2.3`、`1.2`、`latest` 和 `sha-*`。预发布版本不推进 `latest`。升级前记录当前源码版本或 GHCR 摘要，并保留升级前的备份。

```bash
# 两种 Compose 模式：备份并停服，确认成功后再升级
docker compose exec -T app python scripts/backup_db.py &&
  docker compose stop app worker

# 二选一：本地构建模式，切换到已验证的源码后
docker compose up -d
# 或 GHCR 模式：保留第 2 节的 COMPOSE_FILE，更新 MPAN_IMAGE_SHA256 后
docker compose pull && docker compose up -d --no-build

# 源码
git pull && .venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/migrate.py             # 幂等；升级前先备份、停写
# 注意：常驻 worker 需重启才会加载新代码
```

迁移机制：Alembic 正式升级路径；应用启动时的加列式自动迁移作为安全网（不删不改），
专题榜单及成员关系由正式修订创建；已由 `init_db()` 建好这两张表的实例升级时保留原数据。不要手动 `stamp head` 跳过迁移。迁移失败保持停服；需要回退时同时切回旧镜像摘要并按第 7 节恢复升级前快照，再用旧版本迁移和启动。

## 9. 故障排查

| 现象 | 排查 |
|---|---|
| 看板打不开 | `docker compose logs app`；health 端点 `/_stcore/health` |
| 没有数据 | 管理面板「数据起点与同步」看水位/分片；`python -m mpan.ingest status` |
| 同步报错 61501 | 请求日期超出官方可查范围（数据起点配置过晚）；调低数据起点 |
| token 失效 | 客户端自动刷新；连续失败检查 AppSecret 与 IP 白名单 |
| 正文抓取失败 | 系统状态页看死信数；管理面板一键重置死信（多为文章被删除/链接失效） |
| 登录不上 | TOTP 时间同步（手机时间偏差）；限流锁 15 分钟后自动解除 |
| LLM 调不通 | 管理面板「LLM 配置」测试连接；Key 不回显，留空表示保持旧值 |
