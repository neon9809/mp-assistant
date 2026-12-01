# 部署文档

适用版本：v0.5.6+ · 三种方式：Docker Compose（推荐）/ GHCR 镜像 / 源码部署

## 1. 环境要求

| 方式 | 要求 |
|---|---|
| Docker Compose | Docker 24+（compose v2）， amd64 或 arm64 |
| 源码部署 | Python 3.9+，pip；无其他系统依赖（jieba/plotly 等纯 pip 安装） |
| 真实数据 | 已认证公众号 + 管理员配合开通开发者中心（Mock 模式不需要） |

## 2. Docker Compose 部署（推荐）

```bash
mkdir mp-assistant && cd mp-assistant
mkdir -p data config
# 拉取编排文件（或从仓库复制 docker-compose.yml / config.example.toml）
cp config.example.toml config.toml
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

数据都在宿主机 `./data`（SQLite 库、审计日志、备份、词表），升级镜像不丢数据。

镜像多架构（`linux/amd64` + `linux/arm64`）：

```bash
docker pull ghcr.io/<OWNER>/mp-assistant:latest
```

## 3. 源码部署

```bash
git clone https://github.com/<OWNER>/mp-assistant.git && cd mp-assistant
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.toml config.toml
python scripts/migrate.py                 # 幂等迁移（可重复执行）
.venv/bin/streamlit run app/app.py        # 看板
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
# totp_secret = "JBSWY3DPEHPK3PXP"      # base32；配合验证器 App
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
（compose 已挂载 `./config:/app/config:ro`，也兼容项目根 `config.toml`）。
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

推荐全程网页操作（无需改配置、无需重启容器）：

1. 打开看板（首次未配置认证时可直接进入）→ 管理 → 安全 → **设置管理员密码**（≥8 位）；
2. 管理 → 安全 → **TOTP 动态验证码** → 「生成绑定密钥」→ 验证器 App
   （Google Authenticator / 1Password 等）扫码或手动录入 → 输入 App 当前 6 位动态码
   确认 → **立即生效**（写入 settings.json，登录门随即开启）；
3. 受保护页面保持默认（全部页面受保护）；换手机先「解除绑定」再重新绑定。

命令行备用方式：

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
python scripts/backup_db.py            # SQLite backup API → gzip → 恢复校验 → 保留 14 天
python scripts/backup_db.py 30         # 自定义保留天数
ls data/backups/                       # mpan-YYYYmmdd-HHMMSS.db.gz

# 恢复：停 app/worker → 解压替换 → 起服务
docker compose stop app worker
gunzip -c data/backups/mpan-XXXX.db.gz > data/mpan.db
docker compose start app worker
```

## 8. 升级

```bash
# Docker
docker compose pull && docker compose up -d     # migrate 服务会自动跑迁移

# 源码
git pull && .venv/bin/pip install -r requirements.txt
python scripts/migrate.py                       # 幂等；升级前先 backup_db.py
# 注意：常驻 worker 需重启才会加载新代码
```

迁移机制：Alembic 正式升级路径；应用启动时的加列式自动迁移作为安全网（不删不改），
之后 `alembic stamp head` 对齐基线。**升级前必须备份。**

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
