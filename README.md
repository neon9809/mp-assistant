# mp-assistant · 公众号内容运营分析助手

面向高校（同样适用于任意组织）公众号运营团队的内部数据分析工具：通过微信公众平台官方
datacube 接口同步**逐篇阅读数据**与**文章正文**，提供看板、榜单、关键词提取、选题助手、
专题榜单与 Word 月报导出，把「上一批发得怎么样、下一批发什么」变成有数据依据的决策。

> 纯官方接口 + 公开网页抓取，无客户端 hook、无账号池；Mock 模式可零凭据体验全部功能。

## 功能特性

- **看板**：总览（阅读/粉丝趋势、渠道构成）、按年/学期/月切换，图表 Plotly 渲染
- **榜单**：总榜 / 增量榜 / 完读率 / 订阅观众 / 朋友圈 / 算法推荐 / 好友转发 / 搜一搜
- **专题榜单**：管理员自选文章集合成榜，子榜口径与榜单页一致
- **关键词**：jieba 词性 + 领域词表 + 短语搭配，评分公式显式（文档频率 × 词长 × 标题通道）
- **检索**（v0.1.12）：关键词 AND/OR 全文检索，看板「检索」页（胶囊输入、片段/全文、命中高亮、CSV）；对外 `GET /api/v1/search` 供 Agent 调用
- **选题助手**：高校内容节点日历 + 历史同期表现 + LLM 建议（可选，显式按钮触发）
- **Word 月报**：按当前账号选择月份生成，或下载该账号最近 12 份报告（`read_user` 口径 + 下月节点预告）
- **每日自动分析**：常驻 worker（08:10 同步 + 缺口回补 + 正文抓取 + 分类），管理面板补跑
- **数据可信**：同步终点截断到昨日、「账号 × 发表日」分片水位、延迟数据重查、
  统计口径拆分（内容队列 / 自然日）、生命周期只用成熟文章
- **安全**：TOTP 动态码登录、按页门禁、信任期免验证、Argon2 口令哈希、登录限流、审计日志

## 快速开始

日常查看使用分析看板；只有点「管理」或某个任务入口才进入管理工作区。首次配置按「设置本地管理员密码 → 添加账号 → 数据起点与同步 → 返回分析看板」操作。升级已有实例保留旧密码，无须再运行 `admin-passwd`。

### Docker Compose（推荐）

```bash
git clone https://github.com/neon9809/mp-assistant.git && cd mp-assistant
docker compose up -d                 # migrate → app(8501) + worker
# 仅新实例：在部署主机的可信交互终端运行，按提示输入两次独立管理员密码
docker compose exec app python -m mpan.ingest admin-passwd
open http://localhost:8501
```

**config.toml 完全可选**：所有日常配置（账号凭据、同步起点、学期、TOTP、LLM、词表、
多账号）都能在管理面板完成并持久化；需要手动配置时，把文件放 `config/config.toml`
（compose 已挂载 `./config:/app/config:ro`，双路径自动探测）。

默认从当前工作树构建 `localhost/mp-assistant:local`，三个服务共用，不拉取 GHCR 应用镜像。
要部署发布版，请按[部署文档第 2 节](docs/DEPLOYMENT.md#2-docker-compose-部署推荐)显式选择
`docker-compose.ghcr.yml` 和已验证的镜像摘要。两种方式默认看板只监听 `127.0.0.1:8501`；检索 API（v0.1.12 起的 api 服务）监听 `0.0.0.0:8502`，仅靠 API Key 鉴权；大屏服务（v0.1.14 起的 bigscreen 服务）监听 `0.0.0.0:8503`，仅靠只读令牌鉴权——两者公网暴露需自行评估。

### 源码部署

```bash
git clone https://github.com/neon9809/mp-assistant.git && cd mp-assistant
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/migrate.py       # 首次建库或升级旧库，成功后再启动服务
.venv/bin/python -m mpan.ingest admin-passwd  # 仅新实例，在可信交互终端执行
.venv/bin/streamlit run app/app.py --server.address 127.0.0.1
# 另开终端，配置账号后：
.venv/bin/python -m mpan.ingest sync      # 同步到昨日，自动回补缺口
.venv/bin/python -m mpan.ingest status    # 水位 / 分片 / 正文失败状态
.venv/bin/python -m mpan.report --month 2026-11 --account-id 2 --account-name '校园号'  # 替换为目标 ID 和内部名
.venv/bin/python -m mpan.topics --days 45        # 选题助手
.venv/bin/python -m mpan.worker           # 常驻 worker：每天 08:10 同步 + 补漏
```

详细部署（配置字段、管理员初始化、HTTPS 反代、备份恢复、升级迁移）见
**[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)**。

`admin-passwd` 在已有实例上会重设管理员密码。CI 或非 TTY 环境请跳过这一步，保持入口关闭，改在可信交互终端执行；不要加 `-T` 或通过管道传密码。初始化后刷新网页，解锁管理面板并新增账号（Mock 无需公众号凭据）。管理员密码不保护看板；开放 HTTPS 入口前请单独配置看板门禁。

## 文档导航

| 文档 | 内容 |
|---|---|
| [docs/API.md](docs/API.md) | 检索 API 调用文档（v0.1.12）：鉴权、参数、响应、限流、示例 |
| [docs/PRD.md](docs/PRD.md) | 产品需求：背景、目标用户、功能需求、非目标、路线图 |
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | 部署：Docker / 源码、配置、安全初始化、备份、升级 |
| [安全升级指南](docs/SECURITY_UPGRADE.md) | 旧令牌失效、已有密码保留、TOTP 兼容性与签名密钥轮换 |
| [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) | 开发：架构、模块地图、口径设计、测试、迁移、发布流程 |
| [CHANGELOG.md](CHANGELOG.md) | 版本历史 |

## 数据口径（重要）

| 事项 | 说明 |
|---|---|
| 内容队列口径 | 「某期间发表的文章表现如何」：按发表日期选文章，每篇取最新累计快照；带最新统计日（as_of）、文章年龄、成熟度列 |
| 自然日口径 | 「阅读在什么日期发生」：每篇文章累计快照按 stat_date 差分，**发表当天的累计值计入当日**；跨文章不做用户去重；负数修订保留记录 |
| 统计窗口 | 每篇只统计**发表后 30 天内**（D0..D29）累计（官方上限） |
| 成熟度 | 「成熟」= 30 天窗口走完（数值为终值）；「增长中」只展示 D1/D3/D7 早期曲线 |
| D30 生命周期 | **只用成熟文章**，终值取 D29 快照 |
| 人数 vs 次数 | API 给的是「阅读人数」；文章页底部的阅读量是「次数」，两者略有差异 |
| 渠道映射 | 订阅观众=公众号消息+公众号主页；好友转发=聊天会话；朋友圈=朋友圈；算法=推荐；搜索=搜一搜 |
| 月报总阅读 | 直接汇总逐篇 `read_user`；渠道大类明细单独列出，差异如实展示 |
| 数据起点 | 官方逐篇数据有可查时间范围限制，超出范围的日期无法补抓（以接口实际返回为准） |
| 同步终点 | 一律**昨天**（官方当日数据未定稿）；任何失败日期不推进完成水位 |
| 配额 | 稳态下每轮接口调用 = 计划天数 × 3（逐篇 + 粉丝增减 + 累计粉丝）；已完成分片不再查询；`sync_runs.api_calls` 可核对 |

**月报归属**：新文件名为 `账号<ID>_<身份指纹>_月报_YYYY-MM.docx`。指纹来自数据库中的账号内部名、AppID 和账号创建时间，不使用显示别名。历史列表只显示 ID 和指纹均匹配的报告。恢复原账号记录后仍可下载；复用 ID、重建账号或更改内部名、AppID 后，请重新生成。CLI 仍支持仅传 ID，恢复数据库后的定时任务建议同时传 `--account-name` 校验内部名。

**旧月报**：`月报_YYYY-MM.docx` 和仅带整数 ID 的 `账号<ID>_月报_YYYY-MM.docx` 都原样保留在 `data/reports`，不迁移、不列入下载列表。分发前请按目标账号和月份重新生成并核对抬头与总数，不要仅改文件名。

## 同步机制

- **分片水位**：`sync_shards` 表按「账号 × 发表日」记录已获得的最新 stat_date、完整状态、
  尝试次数与错误；30 天窗口走完且无延迟 → complete；无文章日也落分片，不再每轮重查。
- **缺口回补**：同步计划自动扩展到最早的未完成分片——断更/停机后的真空缺一并补齐；
  单轮上限 500 天，剩余缺口后续轮次继续。
- **延迟数据**：快照行保存 is_delay、ingested_at 与原始响应；延迟分片进入后续重查，
  系统状态页明确展示未完成分片 / 延迟 / 正文失败 / 死信数量。
- **可靠性**：按日事务提交；瞬时错误指数退避 2/4/8s 带抖动；token 失效自动刷新；
  跨进程文件锁互斥；中断遗留的 running 记录自动关闭。
- **正文抓取队列**：失败文章按 1h/6h/24h/3d/7d… 退避重试，永久失败进死信（不占批次），
  新文章优先；管理面板可一键重置死信。
- **管理员补跑**：worker 在线时投递任务页面不阻塞；离线时回退页面内执行。

## 架构

```
微信官方 datacube API / 确定性 Mock
        ↓
mpan/wechat_client.py   官方客户端（token 刷新 / 结构化 errcode / 网络错误分类）+ Mock
        ↓
mpan/ingest.py          同步流水线：统计 → 分片水位 → 正文队列 → 分类
mpan/worker.py          每日 worker（APScheduler + 启动补漏；--once 供 cron）
mpan/jobs.py            管理面板 → worker 任务投递 + 心跳
        ↓
SQLite (WAL + 外键) + SQLAlchemy + Alembic
        ↓
mpan/analysis.py        纯函数口径层（榜单 / 渠道 / 关键词 / 生命周期 / 自然日差分）
mpan/nlp.py             jieba 词性 + 领域词表（内置通用 + 管理面板自定义）
mpan/topics.py          选题节点日历与历史同期
mpan/report.py          Word 月报
        ↓
app/                    Streamlit 看板（app.py + data_access / ui_charts / admin_ui / search_page）
mpan/api.py             检索 API（FastAPI · GET /api/v1/search · Bearer Key · 限流/配额）
mpan/bigscreen.py       大屏服务（FastAPI · /bigscreen 页 + /api/v1/bs/{theme,data} · 只读 token）
mpan/bigscreen_pack.py  大屏主题包加载/校验/回退（data/themes/*.json）
mpan/bigscreen_data.py  大屏数据聚合（复用榜单口径）
```

多账号：`config.toml` 写多个 `[[accounts]]`，或直接在管理面板「公众号凭据」新增；数据按账号隔离，看板顶部切换（单账号不显示切换器）。

## 大屏看板（v0.1.14）

投在办公室/会议室大屏或电视上无人值守展示运营数据的独立服务（端口 8503，`docker compose up -d bigscreen` 启用）。

### 使用

1. 管理面板 →「大屏」：展示账号、主题、刷新/轮播节奏、夜间降亮度时段都在这里配；页面直接给出带令牌的大屏地址，浏览器打开后 F11 全屏或以 kiosk 模式常驻（`chrome --kiosk <地址>`）。
2. 令牌随 URL（`?token=`，只读、仅能看大屏聚合数据），泄露在管理面板一键重置；程序调用可改用 `Authorization: Bearer <token>`。
3. 主题包是 `data/themes/*.json`（出厂 `mp-dark`，首启自动落地到 data/themes 供直接改副本）；校验失败自动回退内置默认并写审计日志，不会白屏。当前生效键：`tokens`、`echarts`、`layout.chart_font`、`layout.tiers[].kpi_max_cards`；`layout` 其余键（`tiers[].grid/font`、`strip`、`pie_label_min_width`）已纳入 schema 校验、向前兼容保留，后续版本接线——改它们暂不生效。

### 自适应流式布局

按视口宽高比自动分五档，档内纯流式栅格——任意比例铺满、不留黑边、不变形，同一页面从 4:3 到 32:9 通用：

| 档 | 触发 | 布局 |
|---|---|---|
| 偏方 | AR < 1.5（4:3/5:4） | 主图升主角 2×2，KPI 收 4 卡（不减图） |
| 标准 | 1.5–2.1（16:9 附近，默认） | 三栏：渠道构成 / 双图纵排 / 榜单轮播 |
| 超宽 | 2.1–3.7（21:9–32:9） | 四列一行 |
| 条带全量 | ≥3.7 且高 ≥520px | 四列紧凑，KPI 收 4 卡 |
| 条带降级 | ≥3.7 且高 <520px | 仅页头 + KPI + 滚动条（图表让位） |

页面内容：页头（账号 / 数据截止 / 时钟 / 档位角标）、KPI 六卡（累计阅读、近 1 天与近 7 天增量、发文总数、近 30 天发文、完读率中位）、近 30 天新增阅读趋势、推送传播生命周期中位曲线、阅读来源构成、榜单轮播（总榜 / 7 日增量 / 完读率）、最新发文滚动条。无人值守：30 秒自动刷新、15 秒榜单轮播、22:00–07:00 自动降亮度、亮屏补拉与每日低峰自动刷新。echarts.min.js 随包分发，不依赖 CDN、无构建链。

## 检索 API（v0.1.12）

库内文章的标题+正文关键词检索，供 Agent / 其他系统程序化调用。明文 HTTP（内网部署决策），鉴权只靠 API Key。

### 认证与密钥管理

- 管理面板 →「API 密钥」→ 生成：填备注、选检索范围（可多账号）、勾选"不受全文配额"（可信调用方用）；明文 `mpa_<key_id>_<secret>` **只显示一次**，泄露立即吊销（即时生效，无需重发——改作用域也不用重发）。
- 请求头：`Authorization: Bearer mpa_<key_id>_<secret>`。**禁止 `?key=` 传参**（会落进代理/访问日志）。

### `GET /api/v1/search`

| 参数 | 默认 | 说明 |
|---|---|---|
| `q` | 必填 | 关键词，空格分隔可传多个 `q=`；最多 10 个词 |
| `match` | `all` | `all`=全部词命中（AND）；`any`=任一词命中（OR）。注意 `any` 在中文常见词下召回极宽（实测 86%），故默认按相关度排序 |
| `sort` | `all`→`date` / `any`→`relevance` | `date` 时间倒序 / `relevance` 相关度（标题命中优先）/ `reads` 阅读量（无快照置后） |
| `content` | `snippet` | `snippet`=命中词前后各 40 字 + `highlights` 坐标；`full`=完整正文（单页上限 20 篇） |
| `limit` / `offset` | 20 / 0 | 分页；snippet 上限 100，full 上限 20 |
| `category` / `date_from` / `date_to` | — | 分类与发表日期筛选 |
| `snippet_chars` | 40 | 1–200 |

```bash
curl -H "Authorization: Bearer mpa_k1d_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx" \
     "http://<host>:8502/api/v1/search?q=科研&q=进展&content=full&limit=5"
```

响应含 `total / query / accounts / matched_terms / items`；item 含 `title, url, publish_date, category, read_user, has_body, fetch_status, score, snippet|body_text, highlights`。`highlights` 为码点 `[start,end)`、相对片段；`content=full` 时无片段、`highlights=[]`。`has_body=false` 表示正文抓取失败（`fetch_status=failed`），`body_text` 为空串不是文章为空。`score` 是不透明数值，不得跨查询比较绝对值（未来换检索实现语义会变）。

### 限流与配额（管理面板可调，即时生效）

- **分钟限流**：默认 150 次/分/Key（`settings.json` 的 `api.rate_limit_per_minute`），进程内存滑动窗口。超出返回 429 + `Retry-After`，`error.limit` 回显当前值。单 worker 实测吞吐 ~200–250 QPS（349 篇库），调高前自行评估设备。注意：重启清零；**多 worker/多实例部署时限额按进程数放大**，且各实例计数独立——`python -m mpan.api` 设计为单实例运行。
- **全文小时配额**：`content=full` 按自然小时计篇数，默认 500 篇/时（`api.full_hourly_quota`）；`snippet` 不受此配额约束。可对单个 Key 勾选「不受限」（`quota_exempt`，跳过小时配额，仍受分钟限流）。
- **认证失败**：按 `IP+key_id` 限速 10 次/分；401 统一 ~200ms 延迟防时序探测。

### 错误契约

统一 `{"error": {"code": "...", "message": "..."}}`：400 `invalid_argument`（参数越界/词数超限/日期倒置）、401 `unauthorized`、403 `scope_empty`（Key 作用域为空）、404 `not_found`、429 `rate_limited`（带 `Retry-After`）、500 `internal_error`（不泄堆栈）。

### 审计与隐私

- 调用按 `(key_id, 自然小时)` 聚合到 `api_audit` 表（次数 + full 篇数）；**不记录搜索关键词**；access log 默认关闭（uvicorn 会把含搜索词的完整 URL 写盘，如需开启用 `--access-log` 显式打开）。
- 备份恢复注意：恢复旧备份 = 其后新建的 Key 丢失、**已吊销 Key 复活**，恢复后到管理面板人工核对密钥列表。

### 上线步骤（新部署必做）

1. 管理面板 → 安全 → 需要验证的页面 → 勾选「检索」→ 保存（新页默认公开，不勾就是匿名可访问）。
2. 管理面板 → API 密钥 → 生成 Key 并配置检索范围。
3. `docker compose up -d api`（compose 已含 healthcheck；GHCR 部署用 `docker-compose.ghcr.yml`，已同步包含 api 服务）。

## 安全

- **TOTP 动态验证码登录**（推荐）；静态密码仅在 totp_secret 留空时可用（默认禁用）
- **输满 6 位自动提交**；**信任期免验证**（30 分钟 → 3 天 → 30 天梯度）；令牌 HMAC 签名存浏览器
- **按页门禁**：可配置哪些页面需要验证；管理员密码独立（Argon2），不回退访问密码
- **登录限流**：15 分钟窗口错 5 次锁定；管理操作写审计日志
- 凭据写入 settings.json：原子落盘 + 0600 权限；正文抓取仅允许 mp.weixin.qq.com https 链接
- 公网暴露必须加 HTTPS 反代；`config.toml`（AppSecret / totp_secret）不提交 git
- SQLite 备份默认保留 14 天，不含配置或凭据。恢复时先停库，再用 `scripts/backup_db.py --restore` 校验并替换；不要直接解压覆盖现库。源码与 Compose 的完整命令见[部署文档第 7 节](docs/DEPLOYMENT.md#7-备份与恢复)。

安全设计细节见 [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) 的「安全初始化」一节。

## 开发

```bash
python -m pytest tests/       # 同步不变量 / 口径不变量 / 门禁 / AppTest 冒烟
ruff check app/ mpan/ tests/  # 代码风格
python scripts/migrate.py     # 幂等迁移入口（空库 / 旧库 / 已 stamp 库都能跑）
```

贡献与发布流程见 [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)。

## License

[MIT](LICENSE)
