# mp-assistant · 公众号内容运营分析助手

面向高校（同样适用于任意组织）公众号运营团队的内部数据分析工具：通过微信公众平台官方
datacube 接口同步**逐篇阅读数据**与**文章正文**，提供看板、榜单、关键词提取、选题助手、
专题榜单与 Word 月报导出，把「上一批发得怎么样、下一批发什么」变成有数据依据的决策。

> 纯官方接口 + 公开网页抓取，无客户端 hook、无账号池；Mock 模式可零凭据体验全部功能。

## 功能特性

- **看板**：总览（阅读/粉丝趋势、渠道构成）、按年/学期/月切换，图表 Plotly 渲染
- **榜单**：总榜 / 增量榜 / 完读率 / 订阅观众 / 朋友圈 / 算法推荐 / 好友转发 / 搜一搜
- **专题榜单**：管理员自选文章集合成榜，子榜口径与榜单页一致（v0.5.6）
- **关键词**：jieba 词性 + 领域词表 + 短语搭配，评分公式显式（文档频率 × 词长 × 标题通道）
- **选题助手**：高校内容节点日历 + 历史同期表现 + LLM 建议（可选，显式按钮触发）
- **Word 月报**：一键导出成文格式的月度报告（read_user 口径 + 下月节点预告）
- **每日自动分析**：常驻 worker（08:10 同步 + 缺口回补 + 正文抓取 + 分类），管理面板补跑
- **数据可信**：同步终点截断到昨日、「账号 × 发表日」分片水位、延迟数据重查、
  统计口径拆分（内容队列 / 自然日）、生命周期只用成熟文章
- **安全**：TOTP 动态码登录、按页门禁、信任期免验证、Argon2 口令哈希、登录限流、审计日志

## 快速开始

### Docker Compose（推荐）

```bash
git clone https://github.com/neon9809/mp-assistant.git && cd mp-assistant
docker compose up -d                 # migrate → app(8501) + worker
# 首次打开 8501：管理 → 设置管理员密码 → 新增账号（可选模拟数据或真实凭据）
open http://localhost:8501
```

**config.toml 完全可选**：所有日常配置（账号凭据、同步起点、学期、TOTP、LLM、词表、
多账号）都能在管理面板完成并持久化；需要手动配置时，把文件放 `config/config.toml`
（compose 已挂载 `./config:/app/config:ro`，双路径自动探测）。

compose 同时带 `image` 与 `build`：本地有源码时自动构建；发布后把 `image` 换成你的
GHCR 地址即可免构建。镜像多架构（`linux/amd64` + `linux/arm64`）：

```bash
docker pull ghcr.io/neon9809/mp-assistant:latest
```

### 源码部署

```bash
git clone https://github.com/neon9809/mp-assistant.git && cd mp-assistant
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
python -m mpan.ingest sync   # 账号需先在管理面板新增（或 config.toml [[accounts]]）           # 同步（终点自动截断到昨日；缺口自动回补）
python -m mpan.ingest status         # 水位 / 分片 / 正文失败状态
python -m streamlit run app/app.py   # 看板 http://localhost:8501
python -m mpan.worker                # 常驻 worker：每天 08:10 同步 + 补漏（推荐）
python -m mpan.report --month 2026-11          # Word 月报
python -m mpan.topics --days 45                # 选题助手
```

详细部署（配置字段、管理员初始化、HTTPS 反代、备份恢复、升级迁移）见
**[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)**。

首次启动后进入管理面板设置管理员密码 / TOTP；Mock 模式（`mock = true`）无需任何凭据即可
体验全部功能。

## 文档导航

| 文档 | 内容 |
|---|---|
| [docs/PRD.md](docs/PRD.md) | 产品需求：背景、目标用户、功能需求、非目标、路线图 |
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | 部署：Docker / 源码、配置、安全初始化、备份、升级 |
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
app/                    Streamlit 看板（app.py + data_access / ui_charts / admin_ui）
```

多账号：`config.toml` 写多个 `[[accounts]]`，或直接在管理面板「公众号凭据」新增；数据按账号隔离，看板顶部切换（单账号不显示切换器）。

## 安全

- **TOTP 动态验证码登录**（推荐）；静态密码仅在 totp_secret 留空时可用（默认禁用）
- **输满 6 位自动提交**；**信任期免验证**（30 分钟 → 3 天 → 30 天梯度）；令牌 HMAC 签名存浏览器
- **按页门禁**：可配置哪些页面需要验证；管理员密码独立（Argon2），不回退访问密码
- **登录限流**：15 分钟窗口错 5 次锁定；管理操作写审计日志
- 凭据写入 settings.json：原子落盘 + 0600 权限；正文抓取仅允许 mp.weixin.qq.com https 链接
- 公网暴露必须加 HTTPS 反代；`config.toml`（AppSecret / totp_secret）不提交 git
- 备份：`scripts/backup_db.py`（Python backup API → gzip → 恢复校验 → 保留 14 天）

安全设计细节见 [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) 的「安全初始化」一节。

## 开发

```bash
python -m pytest tests/       # 113 项测试（同步不变量 / 口径不变量 / 门禁 / AppTest 冒烟）
ruff check app/ mpan/ tests/  # 代码风格
python scripts/migrate.py     # 幂等迁移入口（空库 / 旧库 / 已 stamp 库都能跑）
```

贡献与发布流程见 [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)。

## License

[MIT](LICENSE)
