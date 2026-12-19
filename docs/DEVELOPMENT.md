# 开发文档

适用版本：v0.1.13 · 面向参与开发的工程师

## 1. 技术路线

轻量单机、多进程，不上微服务体系：

```
微信官方 API / Mock（Pydantic 契约共享）
        ↓
独立 worker：同步、回补、正文、分类、重试（APScheduler + 任务队列 + 文件锁）
        ↓
SQLite (WAL + 外键) + SQLAlchemy + Alembic
        ├── analysis.py：内容队列／自然日／生命周期等指标口径
        │       ↓
        │   Streamlit 看板 / Word 月报 / CLI
        │
        └── search.py：看板与 HTTP API 共用的检索内核
                ↓
        Streamlit 检索页 / FastAPI 检索服务（api.py，8502）
```

Compose 包含一次性 `migrate` 和三个常驻进程 `app`、`worker`、`api`。它们共用同一 SQLite 数据库；API 检索走只读连接，密钥认证和调用统计使用独立写连接。

- **保留 Streamlit**：内部工具不引入独立前端；
- **保留 SQLite**：单机少量用户足够；WAL、外键、定期备份；检索 API 使用 `session_ro()` 只读连接；
- **Pydantic 只在系统边界**：微信响应与 Mock 共用 `contracts.py` 契约，避免真实／模拟数据分叉；
- **FastAPI 只承担检索 HTTP API**：同步端点由框架线程池执行，单 worker 运行；不把现有 Streamlit 应用改写成通用前后端项目；
- **暂不引入** Celery / PostgreSQL / Redis / 独立前端——出现真实规模需求再升级。

## 2. 模块地图

```
mpan/
  constants.py       渠道/颜色/版本/口径文案收敛（改 UI 先看这里）
  contracts.py       Pydantic 响应契约（真实客户端与 Mock 共用）
  wechat_client.py   官方 datacube 客户端（token 刷新/结构化 errcode/网络错误分类）+ 确定性 Mock
  config.py          配置加载；settings.json 原子写入（0600）+ 审计留痕 + 损坏显式报错
  db.py              SQLAlchemy 模型；外键+WAL；只读会话；加列式自动迁移（安全网）；init 文件锁
  ingest.py          同步流水线：统计 → 分片水位 → 正文队列 → 分类（CLI: sync/bodies/status/admin-passwd）
  worker.py          每日 worker（08:10 + 启动补漏 + 30s 服务循环；--once 供 cron）
  jobs.py            管理面板 → worker 的任务投递 + 心跳
  article_fetcher.py 正文抓取（域名白名单 + 逐跳重定向校验；FetchError 区分永久/临时）
  nlp.py             jieba 词性 + 领域词表（内置通用 + data/lexicon.json 自定义）+ 评分
  analysis.py        口径拆分的核心分析层（榜单/渠道/关键词/生命周期/自然日差分）
  search.py          检索内核：AND/OR、三种排序、片段与高亮坐标、稳定分页；UI/API 共用
  api.py             FastAPI 检索服务：Bearer 鉴权、限流/全文配额、统一错误、后台统计落库
  api_keys.py        API Key 生成/HMAC 校验、账号作用域、吊销、统计缓冲与面板取数
  appid_quota.py     多账号共用 AppID 检测，为系统状态页共享配额警示供数
  topics.py          高校内容节点日历 + 历史同期表现 + 选题建议
  report.py          Word 月报（read_user 口径 + 报告月下月节点）
  security.py        Argon2/PBKDF2 口令哈希 + 登录限流 + TrustTokens + 独立服务端密钥
  llm.py             LLM 调用（榜单总结/选题建议/分类；显式触发 + 预算 + test_connection）
alembic/             数据库迁移（正式升级路径）
app/
  app.py             看板主入口（导航/门禁/页面路由；页面函数尽量薄）
  data_access.py     看板数据访问（st.cache_data 缓存包装 SQL）
  search_page.py     检索页：关键词胶囊、筛选、分页、片段/全文与 CSV
  rank_boards.py     完整榜单弹窗、CSV 与安全文件名等复用逻辑
  ui_charts.py       Plotly 图表（CHART_STYLE 统一样式）
  admin_ui.py        管理面板（凭据/词表/同步/学期/安全/API 密钥/LLM/专题榜单/报告导出）
  components/        totp_input（自动提交验证码）、trust_store（信任令牌 localStorage）、
                     typed_declaration（逐字输入框：拦截粘贴 / 拖放，不打断输入法组字）
scripts/
  migrate.py         幂等迁移入口（空库 / v0.5 旧库 / 已 stamp 库都能跑；Docker 入口调用）
  backup_db.py       SQLite 在线备份（backup API → gzip → 恢复校验 → 保留 14 天）
docker/entrypoint.sh 容器入口：可执行幂等迁移；Compose 常驻服务以 MPAN_SKIP_MIGRATE=1 跳过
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

- 按日事务提交；系统繁忙、频控和网络类瞬时错误指数退避 2/4/8s 抖动；
- errcode 45009 表示当日配额耗尽，不做无效重试，立即终止当前账号本轮，剩余日期留待下轮；系统状态页检测共用 AppID 并提示配额互挤；
- token 失效自动刷新；跨进程文件锁互斥；中断遗留 running 记录自动关闭；
- 正文队列：失败按 1h/6h/24h/3d/7d… 退避；永久失败（无效链接/白名单外/404/已删除）
  或超 8 次进死信；新文章优先；管理员重置死信入口在管理面板。

### 3.4 领域词表机制

- 内置 `LEXICON`（通用高校词表，`mpan/nlp.py`）保证常见高教词汇不被 jieba 切碎；
- 本校专属词放 `data/lexicon.json`（管理面板「关键词排除」页维护），
  `nlp.apply_lexicon()` 合并注册并清分词缓存；`data/` 不进 git，各部署实例自有词表。

### 3.5 安全模型

- TOTP 动态码（推荐）+ 按页门禁 + 信任期（HMAC 令牌存浏览器 localStorage）；
- 看板 TOTP 安全引导（v0.1.18）：管理员解锁后既无当前 TOTP 也无永久跳过标记（`auth.totp_onboarding_skip`）
  时，`render_admin_dialog` 只渲染引导，不渲染管理任务与账号添加；判定函数 `onboarding_needed(conf)`。
  绑定与解除在安全页和引导中共用 `totp_start_binding` / `totp_bind` / `render_totp_binding`；
  解除走 `unbind_totp`：先 `rotate_server_key("admin.key")` 再清空 `totp_secret`（全实例登录吊销）。
  逐字声明只存常量 `TOTP_SKIP_DECLARATION`，展示与 `declaration_matches()` 校验同源；防粘贴只是交互保证，
  服务端始终校验完整字符串；
- 管理员密码 Argon2 独立存储；登录限流；审计日志；
- settings.json 原子写 0600；正文抓取域名白名单 + 重定向校验；
- API Key 为高熵随机令牌，数据库只存服务端 HMAC-SHA256；按账号限制检索作用域，吊销即时生效；
- API 默认关闭 access log，禁止 `?key=`，不记录搜索关键词；调用统计缓冲后批量落库；
- `MPAN_NOAUTH` 仅在 `debug_noauth = true` 时生效（生产禁用）；显式 `totp_pages` 列表不会自动保护新增页面。

## 4. 开发环境

```bash
git clone https://github.com/neon9809/mp-assistant.git && cd mp-assistant
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"           # 运行依赖 + pytest/ruff/httpx
cp config.example.toml config.toml          # 可选；也可全部在管理面板配置
.venv/bin/python scripts/migrate.py         # 初始化开发数据库
.venv/bin/python -m pytest                  # 全量测试
.venv/bin/ruff check .
.venv/bin/streamlit run app/app.py          # 本地看板
.venv/bin/python -m mpan.api --host 127.0.0.1  # 需要调试检索 API 时另开终端
```

## 5. 测试

```bash
python -m pytest -q                         # v0.1.13 当前 282 项
python -m pytest -k caliber                 # 只跑口径相关
python -m pytest tests/test_search.py tests/test_api_service.py  # 检索内核与 API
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
| test_v0118_onboarding | 安全引导判定与分页、绑定 / 跳过互斥、逐字声明校验、解除绑定全实例吊销 |
| test_nav_constants | 页名常量、导航位置，禁止数字下标回潮 |
| test_search / test_search_page | AND/OR、排序分页、片段坐标、缺失正文、CSV |
| test_api_keys / test_admin_api_keys | Key 创建、HMAC 校验、作用域、吊销、迁移与模型同构 |
| test_api_service / test_api_limits | API 契约、鉴权、限流、全文配额与审计落库 |
| test_v0112_hotfix | 并发计数、预扣修正、缓冲失败合并、只读检索与写锁并存 |
| test_quota_abort / test_appid_quota | 45009 快速终止与共用 AppID 风险检测 |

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
- 页面分支使用 `PAGE_*` 页名常量，不得恢复 `NAV[0]` / `PAGES[5]` 等数字下标；
- AppTest 没有 segmented_control 完整交互能力：检索页等导航级验证靠单元测试页面函数＋真实浏览器实测；
- AppTest（Streamlit 1.50）另有两处局限，写「换页后继续操作」的用例时注意：① 元素树不截断变短页面的尾部旧控件，
  同一实例再次 `run()` 会因控件状态已清理而 `KeyError`——用同一份会话状态新开实例继续（见
  `test_v0118_onboarding._continue`）；② `segmented_control` 渲染过的实例无法把状态带入下一轮（抛 `ValueError`），
  看板页之后还要点击的用例需把它打成空桩。自定义组件的 JS 行为 AppTest 不执行，必须在真实浏览器里实测；
- 敏感值（AppSecret/Key/密码）永不打印、永不入库、永不提交。

## 8. 发布流程

1. 版本号三处同步：`mpan/constants.py APP_VER`、`mpan/__init__.py __version__`、`pyproject.toml version`；同时更新 API／部署／开发文档的适用版本，避免代码与文档分叉；
2. `CHANGELOG.md` 新条目（用户可感知的变化，按功能/修复/安全分组）；
3. 测试全绿 + ruff 全绿；本地 Docker 构建通过；
4. 用真实 Compose 栈验证迁移、看板、worker 和 API；涉及 Streamlit 控件时补浏览器实测，不能只以 pytest 代替；
5. 推送与项目版本一致的 tag（如 `v0.1.13`），由 GitHub Actions 测试、构建并发布多架构镜像至 GHCR
   （`.github/workflows/docker.yml`，amd64 + arm64）；
6. 发布后按[部署文档第 2 节](DEPLOYMENT.md#2-docker-compose-部署推荐)选择 GHCR 覆盖文件及该版本的摘要，在临时部署目录执行 `docker compose pull && docker compose up -d --no-build`，确认 `migrate` 成功及 `app`／`api` 探活。默认 Compose 测的是工作树构建，不是发布产物。
