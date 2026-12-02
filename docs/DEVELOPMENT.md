# 开发文档

适用版本：v0.1.8 · 面向参与开发的工程师

## 1. 技术路线

轻量单机，不上微服务：

```
微信官方 API / Mock（Pydantic 契约共享）
        ↓
独立 worker：同步、回补、正文、分类、重试（APScheduler + 任务队列 + 文件锁）
        ↓
SQLite (WAL + 外键) + SQLAlchemy + Alembic
        ↓
纯函数指标层（analysis.py：输入 DataFrame/模型，输出结果，不直接读写库）
        ↓
Streamlit 看板 / Word 月报 / CLI（同一套指标结果的不同出口）
```

- **保留 Streamlit**：内部工具不引入独立前端；
- **保留 SQLite**：单机少量用户足够；WAL、外键、定期备份；
- **Pydantic 只在系统边界**：微信响应、Mock、分析结果、LLM 输入用契约约束（`contracts.py`）；
- **暂不引入** Celery / PostgreSQL / FastAPI / 独立前端——出现真实规模需求再升级。

## 2. 模块地图

```
mpan/
  constants.py       渠道/颜色/版本/口径文案收敛（改 UI 先看这里）
  contracts.py       Pydantic 响应契约（真实客户端与 Mock 共用）
  wechat_client.py   官方 datacube 客户端（token 刷新/结构化 errcode/网络错误分类）+ 确定性 Mock
  config.py          配置加载；settings.json 原子写入（0600）+ 审计留痕 + 损坏显式报错
  db.py              SQLAlchemy 模型；外键+WAL；加列式自动迁移（安全网）；init 文件锁
  ingest.py          同步流水线：统计 → 分片水位 → 正文队列 → 分类（CLI: sync/status/admin-passwd）
  worker.py          每日 worker（08:10 + 启动补漏 + 30s 服务循环；--once 供 cron）
  jobs.py            管理面板 → worker 的任务投递 + 心跳
  article_fetcher.py 正文抓取（域名白名单 + 逐跳重定向校验；FetchError 区分永久/临时）
  nlp.py             jieba 词性 + 领域词表（内置通用 + data/lexicon.json 自定义）+ 评分
  analysis.py        口径拆分的核心分析层（榜单/渠道/关键词/生命周期/自然日差分）
  topics.py          高校内容节点日历 + 历史同期表现 + 选题建议
  report.py          Word 月报（read_user 口径 + 报告月下月节点）
  security.py        Argon2/PBKDF2 口令哈希 + 登录限流
  llm.py             LLM 调用（榜单总结/选题建议/分类；显式触发 + 预算 + test_connection）
alembic/             数据库迁移（正式升级路径）
app/
  app.py             看板主入口（导航/门禁/页面路由；页面函数尽量薄）
  data_access.py     看板数据访问（st.cache_data 缓存包装 SQL）
  ui_charts.py       Plotly 图表（CHART_STYLE 统一样式）
  admin_ui.py        管理面板（凭据/词表/同步/学期/安全/LLM/专题榜单/报告导出）
  components/        totp_input（自动提交验证码）、trust_store（信任令牌 localStorage）
scripts/
  migrate.py         幂等迁移入口（空库 / v0.5 旧库 / 已 stamp 库都能跑；Docker 入口调用）
  backup_db.py       SQLite 在线备份（backup API → gzip → 恢复校验 → 保留 14 天）
docker/entrypoint.sh 容器入口：先迁移再启动
tests/               pytest 套件（见 §5）
```

## 3. 关键设计

### 3.1 分片水位与缺口回补

- `sync_shards` 按「账号 × 发表日」记录 `latest_stat_date` / `complete` / 尝试次数 / 错误；
- 30 天窗口走完且无延迟 → complete；无文章日也落分片（宽限 2 天后 complete）；
- 同步计划自动扩展到最早的未完成分片（断更真空缺一并补齐），单轮上限 500 天；
- 同一日期一轮只查一次；任何失败日期不推进完成水位。

### 3.2 统计口径（改分析代码前必读）

- **内容队列口径**：按发表日期选文章，每篇取最新累计快照；`as_of`、文章年龄、成熟度列必备；
- **自然日口径**：累计快照按 stat_date 差分，发表当天累计值计入当日；负数修订保留记录；
- **生命周期**：D30 只用成熟文章（窗口走完），终值 = D29 快照；未成熟只展示 D1/D3/D7；
- **月报总阅读**：直接汇总逐篇 read_user，渠道大类明细单列；
- 改口径必须先写失败测试（golden 数据集），再改实现。

### 3.3 同步/正文可靠性

- 按日事务提交；瞬时错误（系统繁忙/配额/频控/网络/非 JSON/5xx）指数退避 2/4/8s 抖动；
- token 失效自动刷新；跨进程文件锁互斥；中断遗留 running 记录自动关闭；
- 正文队列：失败按 1h/6h/24h/3d/7d… 退避；永久失败（无效链接/白名单外/404/已删除）
  或超 8 次进死信；新文章优先；管理员重置死信入口在管理面板。

### 3.4 领域词表机制

- 内置 `LEXICON`（通用高校词表，`mpan/nlp.py`）保证常见高教词汇不被 jieba 切碎；
- 本校专属词放 `data/lexicon.json`（管理面板「关键词排除」页维护），
  `nlp.apply_lexicon()` 合并注册并清分词缓存；`data/` 不进 git，各部署实例自有词表。

### 3.5 安全模型

- TOTP 动态码（推荐）+ 按页门禁 + 信任期（HMAC 令牌存浏览器 localStorage）；
- 管理员密码 Argon2 独立存储；登录限流；审计日志；
- settings.json 原子写 0600；正文抓取域名白名单 + 重定向校验；
- `MPAN_NOAUTH` 仅在 `debug_noauth = true` 时生效（生产禁用）。

## 4. 开发环境

```bash
git clone https://github.com/<OWNER>/mp-assistant.git && cd mp-assistant
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt 2>/dev/null \
  || .venv/bin/pip install -r requirements.txt pytest ruff
cp config.example.toml config.toml          # Mock 模式开箱即用
.venv/bin/python -m pytest tests/           # 全量测试
.venv/bin/ruff check app/ mpan/ tests/
.venv/bin/streamlit run app/app.py          # 本地看板（Mock 数据）
```

## 5. 测试

```bash
python -m pytest tests/ -q                  # 113 项，最慢用例 ≈1s
python -m pytest tests/ -k caliber          # 只跑口径相关
```

| 文件 | 守护内容 |
|---|---|
| test_sync_bounds | 同步终点=昨日、61501 结构化、失败日期不推进水位 |
| test_shards_backfill | 分片 complete 语义、缺口回补、无文章日落片 |
| test_mock_determinism | Mock 确定性、契约一致性（与真实客户端共用 Pydantic 模型） |
| test_analysis_caliber | 内容队列/自然日口径、D30 生命周期只用成熟文章 |
| test_security_nlp | 口令哈希、限流、标题加权、自定义词表 |
| test_report | 月报口径（read_user 汇总、渠道差异、下月节点） |
| test_ingest_pipeline | 正文队列退避、死信、分类 |
| test_llm_classify | LLM 分类与规则降级 |
| test_topic_boards | 专题榜单（创建/重名/成员增删/删除级联） |
| test_app_smoke / test_v052_pages | AppTest 冒烟 + 按页门禁 |

约定：测试不依赖网络与真实凭据（conftest 里 MPAN_ROOT/MPAN_DB_URL 指向临时目录）；
新缺陷先写失败测试再修；口径不变量测试是回归底线。

## 6. 数据库迁移（Alembic）

```bash
python scripts/migrate.py                   # 推荐：幂等入口，三种库状态都能处理
alembic upgrade head                        # 已 stamp 的库
alembic revision --autogenerate -m "..."    # 改模型后生成迁移
```

- 新增列请在 revision 里做存在性检查（与加列式安全网幂等兼容）；
- 应用启动时的加列式自动迁移只加列不删改，作为未跑迁移时的安全网；
- 破坏性变更（改类型/删列）必须走 Alembic revision + 文档说明。

## 7. 编码约定

- 中文注释与文档字符串；面向「运营可读」而非学术化表述；
- ruff 必须全绿（`ruff check app/ mpan/ tests/`）；导入排序交给 `ruff --fix`；
- UI 层：中文文案短句；图表样式集中在 `ui_charts.CHART_STYLE`；颜色/渠道名/版本号
  收敛在 `constants.py`，禁止散落硬编码；
- 全部 Streamlit API 用当前写法（`width="stretch"`），不用已弃用的 `use_container_width`；
  注意 `st.plotly_chart` 没有 width 参数（`st.dataframe` 才有）；
- 渠道大类 collapse 时构建新 DataFrame（"其他"既是场景名又是大类名，原地 drop 会把自己删掉）；
- AppTest 没有 segmented_control 访问器：导航级验证靠单元测试页面函数 + 浏览器实测；
- 敏感值（AppSecret/Key/密码）永不打印、永不入库、永不提交。

## 8. 发布流程

1. 版本号三处同步：`mpan/constants.py APP_VER`、`mpan/__init__.py __version__`、`pyproject.toml version`；
2. `CHANGELOG.md` 新条目（用户可感知的变化，按功能/修复/安全分组）；
3. 测试全绿 + ruff 全绿；本地 Docker 构建通过；
4. 推送与项目版本一致的 tag（如 `v0.1.8`），由 GitHub Actions 测试、构建并发布多架构镜像至 GHCR
   （`.github/workflows/docker.yml`，amd64 + arm64）；
5. 发布后按[部署文档第 2 节](DEPLOYMENT.md#2-docker-compose-部署推荐)选择 GHCR 覆盖文件及该版本的摘要，在临时部署目录执行 `docker compose pull && docker compose up -d --no-build`，确认 `migrate` 成功。默认 Compose 测的是工作树构建，不是发布产物。
