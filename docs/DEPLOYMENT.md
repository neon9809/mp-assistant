# 部署文档

适用版本：v0.1.13 · 两种方式：Docker Compose（推荐，可切换 GHCR 发布镜像）/ 源码部署

## 1. 环境要求

| 方式 | 要求 |
|---|---|
| Docker Compose | Docker 24+，Compose v2.24.4+，amd64 或 arm64 |
| 源码部署 | Linux 推荐，Python 3.9+ 与 pip；同步锁使用 Unix `fcntl`，Windows 请使用 Docker 或 WSL |
| 真实数据 | 已认证公众号 + 管理员配合开通开发者中心（Mock 模式不需要） |

## 2. Docker Compose 部署（推荐）

```bash
git clone https://github.com/neon9809/mp-assistant.git && cd mp-assistant
mkdir -p data config
# 可选：如需文件配置，首次部署时复制 config.example.toml 到 config/config.toml
docker compose up -d          # migrate → app(8501) + worker + api(8502)
docker compose logs migrate   # 看迁移输出；可重复执行
curl http://localhost:8501/_stcore/health   # 看板进程探活
curl http://localhost:8502/api/v1/health    # API 进程探活，不检查数据库
```

服务说明：

| 服务 | 说明 |
|---|---|
| `migrate` | 一次性任务：`scripts/migrate.py` 幂等迁移（空库建表 / 旧库升级），app/worker/api 等它成功后再启动 |
| `app` | Streamlit 看板，端口 8501，healthcheck `/_stcore/health` |
| `worker` | 常驻 worker：每日 08:10 同步 + 启动补漏 + 管理任务队列 |
| `api` | 检索 API（v0.1.12），端口 8502（`0.0.0.0:8502`），healthcheck `/api/v1/health`；密钥在管理面板「API 密钥」生成 |

**关于 `api` 服务**：明文 HTTP（内网部署决策），鉴权只靠 API Key；必须**单实例运行**——认证失败限速、分钟限流与全文小时配额计数都在进程内存，多实例各自计数、限额按实例数放大，重启清零。全文配额是正常调用规模控制，不是严格交付硬上限。access log 默认关闭（URL 含搜索词），需要时 `command` 加 `--access-log`。`/api/v1/health` 只检查进程，不验证数据库。上线步骤与接口契约见 [API 文档](API.md)；发布后记得把「检索」页加入管理面板的受保护页面。

持久化数据都在宿主机 `./data`：SQLite 库、`settings.json`、审计日志、备份、词表、报告，以及看板／管理员／API Key 的独立密钥文件。升级镜像不会清空该目录；整目录备份与权限保护见第 6、7 节。

**默认：构建当前源码。** `docker compose up -d` 由 `migrate` 使用 `pull_policy: build` 从当前工作树构建 `localhost/mp-assistant:local`。`app`、`worker`、`api` 只使用本地镜像，不会回退到远端应用镜像。Dockerfile 的基础镜像和安装依赖仍可能需要联网。

**可选：只使用 GHCR 发布镜像。** 在同一目录放置 `docker-compose.yml` 和 `docker-compose.ghcr.yml`，不需要源码。将以下两个变量持久化到该部署目录的 `.env`，或在每个运维终端设置；后续备份、恢复和升级都要沿用同一选择：

```bash
export COMPOSE_FILE=docker-compose.yml:docker-compose.ghcr.yml
export MPAN_IMAGE_SHA256='替换为已验证的多架构镜像摘要的64位十六进制值'
docker compose config --images       # 应只显示同一个 ghcr.io/...@sha256:... 镜像
docker compose pull && docker compose up -d --no-build
```

`.env` 中直接写 `变量名=值`。覆盖文件移除构建配置，`migrate`、`app`、`worker`、`api` 使用同一个摘要；不提供摘要会报错，不会使用 `latest`。两种模式共用数据卷和端口配置：看板默认仅绑定 `127.0.0.1:8501`，检索 API 默认绑定 `0.0.0.0:8502`，仅靠 API Key 鉴权。不需要 API 时可停止该服务；需要本机反代时改为 `127.0.0.1:8502:8502`，公网调用必须另行配置 HTTPS。

## 3. 源码部署

```bash
git clone https://github.com/neon9809/mp-assistant.git && cd mp-assistant
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# 可选：如需文件配置，首次部署时复制 config.example.toml 到 config.toml
.venv/bin/python scripts/migrate.py       # 幂等迁移（可重复执行）

# 三个常驻进程分别在不同终端启动：
.venv/bin/streamlit run app/app.py --server.address 127.0.0.1
.venv/bin/python -m mpan.worker           # 常驻 worker（推荐）
.venv/bin/python -m mpan.api --host 127.0.0.1 --port 8502  # 检索 API；需要对外监听时再调整 host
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
totp_pages = ["总览", "榜单", "关键词", "选题助手", "专题榜单", "检索", "系统状态", "管理"]

[[accounts]]
name = "示例账号"       # 看板显示名，可自定义
mock = true             # true=确定性 Mock（零凭据体验）；接入真实数据改 false
appid = ""              # 公众平台 AppID
secret = ""             # AppSecret（也可只在管理面板保存，不落 config.toml）

[periods]
# 学期起止，用于看板学期切换；键为学期名，值为闭区间起止日期
"2026 春季学期" = ["2026-03-02", "2026-07-10"]
"2026 秋季学期" = ["2026-09-01", "2027-01-15"]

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
4. 在管理面板填入 AppID/AppSecret 并关闭 Mock；文件配置则在实际生效的 TOML 中设置 `appid`、`secret`、`mock = false`；
5. 执行一次同步：Compose 用 `docker compose exec app python -m mpan.ingest sync`，源码用 `.venv/bin/python -m mpan.ingest sync`；终点自动截断到昨日，缺口自动回补；
6. 数据时间范围限制：官方逐篇数据有可查窗口，超出范围的日期无法补抓，以接口返回为准。

## 6. 安全初始化（公网暴露前必读）

新实例由部署者在可信交互终端初始化，不能在网页上认领管理员。先保持外部入口关闭，在部署主机的项目根目录按部署方式任选一条命令：

```bash
docker compose exec app python -m mpan.ingest admin-passwd  # Compose，app 已就绪
.venv/bin/python -m mpan.ingest admin-passwd                # 源码，使用与服务相同的数据目录
```

按提示输入两次相同的独立管理员密码（至少 8 位）。在 CI 或其他非 TTY 环境请改用可信交互终端，不要使用 `exec -T`、命令行参数或管道传密码。已有管理员无需执行此命令，重复运行会重设密码。

1. 从本机或 SSH 隧道打开看板，刷新后用管理员密码解锁。v0.1.18 起，尚未绑定 TOTP 且未选择永久跳过时，解锁后先进入**看板安全设置**引导，完成后才出现管理任务与账号添加；
2. 安全引导二选一（两条路互斥，选其一即可）：
   - **绑定 TOTP**（推荐）：「绑定 TOTP」→ 验证器扫码（iOS 18+ 用自带「密码」App，安卓推荐 Aegis）或手动录入密钥 → 输入验证器当前 6 位动态码 → **立即生效**，当前会话直接续接，不需要重新登录。二维码等同于团队共享的看板登录凭据：每位成员扫同一个二维码，只经可信渠道分发；绑定完成后页面不再显示二维码与完整密钥，成员退出或疑似泄露时重新绑定并分发新二维码；
   - **选择暂不绑定**：阅读风险声明后**逐字输入**（输入框拦截粘贴与拖放）→ 确认后永久跳过。**跳过后业务页面仍是匿名可访问**——仅当实例确实只在安全、可信的内部网络中使用时才选；之后仍可随时在「安全」页绑定；
3. 引导完成后，无账号时在「公众号凭据」新增账号；之后要换绑定或换手机：管理 → 安全 → **TOTP 动态验证码** → 「生成绑定密钥」→ 验证器 App 扫码或手动录入 → 输入当前 6 位动态码确认；
4. 新实例未显式配置 `totp_pages` 时默认全部页面受保护；已有实例若保存过显式列表，升级到 v0.1.12 及以上后需手动把「检索」加入列表。
5. **解除绑定会立即吊销整个实例的登录**（v0.1.18）：所有设备的看板信任与管理员登录同时失效，当前设备直接退出。之后重新解锁：已永久跳过的直接进入管理面板，否则重新进入安全引导。

已有实例升级到 v0.1.18：已绑定 TOTP 的实例行为不变；未绑定的实例在下一次解锁管理面板时进入安全引导，完成前无法在面板里新增账号或执行管理任务。判定只看「当前是否绑定 TOTP」和「是否已永久跳过」，与账号数量、是否配置访问密码无关。

看板 TOTP 的文件配置方式（与管理员密码独立）：

```bash
python -c "import pyotp; print(pyotp.random_base32())"   # 生成密钥
# 填入 config.toml [auth].totp_secret（容器部署需重启生效），验证器 App 手动录入该密钥
```

- **必须**：HTTPS 反向代理（Caddy/Nginx）+ TOTP 登录 + `debug_noauth = false`；
- 建议保持 `totp_pages` 全部页面受保护；显式列表不会自动吸纳未来新增页面，升级后要复核；
- 登录限流（15 分钟错 5 次锁定）与管理操作审计在 `data/audit.log` 查看；
- `config.toml` 与 `data/` 不提交 git、不进镜像；
- 检索 API 的 Bearer Key 与看板门禁是两套独立鉴权。8502 如需跨不可信网络访问，必须与看板一样使用 HTTPS 反代，不能只依赖明文 HTTP＋API Key。

Caddy 反代示例：

```
dash.example.com {
    reverse_proxy 127.0.0.1:8501
}

# 可选：仅当确实需要对外提供检索 API 时启用；
# 同时把 Compose 的 8502 改绑 127.0.0.1，避免绕过 HTTPS 直连。
api.example.com {
    reverse_proxy 127.0.0.1:8502
}
```

## 7. 备份与恢复

```bash
.venv/bin/python scripts/backup_db.py 30
# 或在运行中的 Compose 实例上备份（默认保留 14 天）
docker compose exec -T app python scripts/backup_db.py
```

脚本仅备份 SQLite，不含 `settings.json`、`config.toml` 或 `data/api_keys.key` 等密钥文件。它使用在线一致快照，比对关键表行数并校验完整性，通过后才发布压缩包。备份目录为 `0700`，新包为 `0600`；升级后检查历史备份和异地副本权限。临时目录至少预留两份未压缩快照的空间。灾备还应单独备份 `settings.json` 和整个密钥文件集合；只恢复 SQLite 而丢失 `api_keys.key`，会导致全部现有 API Key 失效。

当前恢复脚本会强制检查 `api_keys`、`api_key_accounts`、`api_audit` 三张表。**v0.1.12 之前的备份不含这些表，不能直接用当前脚本恢复**：先用与备份匹配的旧版本代码恢复，再切换到当前版本执行 `scripts/migrate.py`，不要为绕过校验手工删表或修改备份。

恢复前暂停定时任务，停止所有访问此库的进程（包括其他容器），确认没有迁移进行中。数据库配置须指向可信目录中的实际文件；文件或任一级父目录为符号链接时会拒绝恢复，包括悬空链接。目标卷另留一份解压库和一份原库副本的空间。用备份命令实际打印的文件名替换示例值：

```bash
archive=/app/data/backups/实际文件名.db.gz
docker compose stop app worker api &&
  docker compose run --rm --no-deps --entrypoint python app scripts/backup_db.py --restore "$archive" &&
  docker compose run --rm --no-deps --entrypoint python migrate scripts/migrate.py &&
  docker compose start app worker api
```

源码部署停库后运行：

```bash
.venv/bin/python scripts/backup_db.py --restore data/backups/实际文件名.db.gz &&
  .venv/bin/python scripts/migrate.py
```

仅在恢复和迁移都成功后重启服务。两种方式都在目标库同一文件系统解压，验证 `integrity_check` 和关键表可读后，保留 `mpan.db.pre-restore-*` 原库副本，再原子替换。缺包、解压或校验失败不会覆盖现库；保持停服，换一个已知良好的备份重试。若提示存在 `-wal`、`-shm` 或 `-journal`，不要直接删除：确认客户端全部退出，让 SQLite 正常完成恢复和关闭，再重试。核对恢复数据后，按保留策略单独清理原库副本。

## 8. 升级

从 v0.1.8 之前的版本升级时先阅读[认证安全升级](SECURITY_UPGRADE.md)：保留原数据卷，旧看板和管理员令牌失效，已有管理员密码保留。其他版本升级按 CHANGELOG 检查迁移与端口变化；升级到 v0.1.12 及以上后，应复核「检索」页门禁和 8502 暴露面，再恢复外部入口。

镜像工作流在 Python 3.12 上通过 `pip install -e ".[dev]"` 安装项目与测试依赖并运行完整 pytest；失败不构建、不推送。PR 和手动触发只验证；`main` 推送更新 `main`、`sha-*`，不更新 `latest`；稳定版本标签（如 `v1.2.3`）发布 `1.2.3`、`1.2`、`latest` 和 `sha-*`。预发布版本不推进 `latest`。升级前记录当前源码版本或 GHCR 摘要，并保留升级前的备份。

```bash
# 两种 Compose 模式：备份并停服，确认成功后再升级
docker compose exec -T app python scripts/backup_db.py &&
  docker compose stop app worker api

# 二选一：本地构建模式，切换到已验证的源码后
docker compose up -d
# 或 GHCR 模式：保留第 2 节的 COMPOSE_FILE，更新 MPAN_IMAGE_SHA256 后
docker compose pull && docker compose up -d --no-build

# 源码
git pull && .venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/migrate.py             # 幂等；升级前先备份、停写
# 停掉 app、worker、api 后再迁移；三个常驻进程都需重启才会加载新代码
```

迁移机制：Alembic 是正式升级路径；应用启动时的加列式自动迁移只作为安全网（不删不改）。专题榜单、API 密钥／作用域和 API 小时审计表均有正式修订；`init_db()` 已建表的实例升级时保留原数据。不要手动 `stamp head` 跳过迁移。迁移失败保持停服；需要回退时同时切回旧镜像摘要并按第 7 节恢复升级前快照，再用与备份匹配的版本恢复和启动。

## 9. 故障排查

| 现象 | 排查 |
|---|---|
| 看板打不开 | `docker compose logs app`；health 端点 `/_stcore/health` |
| 没有数据 | 管理面板「数据起点与同步」看水位/分片；`python -m mpan.ingest status` |
| 同步报错 61501 | 请求日期超出官方可查范围（数据起点配置过晚）；调低数据起点 |
| 同步报错 45009 | 当日官方接口配额耗尽，本轮会快速终止；次日再补。多账号共用 AppID 时检查系统状态页的共享配额警示并错峰同步 |
| 检索 API 不可用 | `docker compose logs api`；先查 `/api/v1/health`，再用有效 Key 发一次检索。health 为 200 不代表数据库正常 |
| API 返回 401／403 | 401 检查 Bearer 前缀、完整 Key 与吊销状态；403 `scope_empty` 表示该 Key 未配置可检索账号 |
| API 返回 429 | 按 `Retry-After` 退避；区分认证失败限速、分钟限流与全文小时配额，不要立即并发重试 |
| token 失效 | 客户端自动刷新；连续失败检查 AppSecret 与 IP 白名单 |
| 正文抓取失败 | 系统状态页看死信数；管理面板一键重置死信（多为文章被删除/链接失效） |
| 登录不上 | TOTP 时间同步（手机时间偏差）；限流锁 15 分钟后自动解除 |
| LLM 调不通 | 管理面板「LLM 配置」测试连接；Key 不回显，留空表示保持旧值 |
| 大屏打不开（8503） | `docker compose logs bigscreen`；先查 `/api/v1/health`；401 表示令牌不对，到管理面板「大屏」复制新地址 |
| 大屏改了配置/主题没生效 | 行为配置（刷新/轮播/字号倍率等）与主题变更均下一轮询周期生效（默认 5 分钟），无需刷新页面；主题需为 `data/themes/*.json` 且校验通过，坏包会回退内置 mp-dark 并在审计日志留 `bigscreen-theme-fallback` |

## 10. 大屏服务（v0.1.14 起，v0.1.15 指标定稿，端口 8503）

投在办公室/会议室大屏或电视上的无人值守展示页，与看板（8501）相互独立。

- **启用**：compose 已含 `bigscreen` 服务（`docker-compose.ghcr.yml` 同步），`docker compose up -d bigscreen` 即可；首启自动生成只读令牌并落地出厂主题包。地址与大屏配置（展示账号/主题/节奏/全局字号倍率/夜间降亮度/低配降载）在管理面板「大屏」。
- **令牌**：随 URL `?token=`（大屏浏览器书签一次输入长期有效），泄露一键重置；程序调用可用 `Authorization: Bearer`。令牌只读，仅能拉大屏聚合数据。
- **主题包**：`data/themes/*.json` 优先于镜像内出厂 `themes/`；内置 5 套：`mp-dark`（深海蓝金）、`mp-obsidian`（曜石黑）、`mp-violet`（深紫霓虹）、`mp-warm`（暖夜琥珀）、`mp-wechat`（微信绿），管理面板「大屏」主题下拉直接切换；校验失败自动回退内置 mp-dark（审计日志 `bigscreen-theme-fallback`）。主题即唯一布局配置面（档位边界/栅格/字号/条带与矮屏阈值/标签阈值全部接线），改主题文件无需重启——大屏端下一轮询自动生效。全局字号倍率例外地放管理面板（`[bigscreen].font_scale`，默认 1.0，0.5–2.0，常用 0.8–1.4）：跨 DPI/观看距离统一缩放全部文字，下一轮询或刷新页面生效。
- **自适应**：同一页面按视口宽高比自动分档（竖屏/偏方/标准/超宽/条带全量/条带降级），档内纯流式栅格；另有矮屏紧凑/低矮两级降级。档位边界与字号在主题包 `layout` 段可调，JS 唯一判档、CSS 按属性选择器出栅格。
- **大屏机常驻**：推荐 x86 mini PC + Chrome kiosk：`chrome --kiosk --no-first-run --user-data-dir=<独立目录> <大屏地址>`；Linux 主机层加 `xset s off -dpms noblank` 防息屏。页面自带亮屏补拉与每日 04:30 自动刷新自愈；22:00–07:00 自动降亮度（时段可在管理面板调）。
- **低配设备**：先开「限 1 倍像素密度」与「关闭过渡动画」，仍卡再试「SVG 渲染器」；均为管理面板开关，保存即生效。
- **升级注意**：曾把「数据刷新间隔」改成非 300s 的实例升级后仍保持旧值（管理面板显式保存过的配置优先于新默认）；升级后请到管理面板确认刷新间隔。
