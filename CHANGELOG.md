# Changelog

## 未发布

- **榜单 / 专题榜单**：各子榜（总榜、增量榜、完读率、五个渠道榜）在 Top10 表下方新增「查看完整榜单（N 篇）」按钮，点击弹窗显示当前口径内的全部条目（排序与主表一致），并提供 CSV 下载（UTF-8 带 BOM，Excel 直接打开）。主表、柱状图、大模型总结仍按 Top10。

## v0.1.10 · 2026-12-02 学期起止保存修复

- **修复**：管理工作区「学期起止」在还没有任何学期的实例上新增行后保存，会抛出 `'str' object has no attribute 'isoformat'` 导致整页报错。空编辑器没有列类型，Streamlit 会把新增行的日期按字符串回传；现在空表显式按日期列建表，保存前把每个单元格统一解析为日期（`date`/`datetime`/ISO 字符串均可）。开始晚于结束、或日期无法识别的行，按行号提示且不保存。

## v0.1.9 · 2026-12-02 签名密钥权限处理修复

- **修复**：`data/trust.key` / `data/admin.key` 权限不是 `0600` 时不再拒绝启动。v0.1.8 在 `data` 目录位于不保存权限位的卷（NTFS/exFAT/CIFS/FUSE 等）或密钥被手工复制丢失模式位的实例上，会在看板首页抛出 `expected a private regular file (0600)` 导致整站不可用。现在就地收紧为 `0600`，密钥值不变、已签发令牌不失效；卷不支持权限位时在日志中警告后继续。非普通文件或长度错误仍拒绝使用。

## v0.1.8 · 2026-12-02 认证升级与多账号修复

- **首次配置**：Compose 默认仅监听本机。新实例须由部署者在可信交互终端运行 `admin-passwd`；非 TTY 环境请改用人工终端，不要通过管道传密码。网页不能认领管理员。
- **安全迁移**：看板和管理员令牌改用独立签名密钥。升级后旧令牌失效，已有管理员密码保留；看板仍须单独配置门禁。升级前请按[安全升级指南](docs/SECURITY_UPGRADE.md)备份并核对旧 TOTP 绑定。
- **月报**：面板核对账号内部名与 ID，按 ID 和身份指纹生成、列出报告，避免恢复数据库后 ID 复用导致串号。CLI 可同时指定 `--account-name` 与 `--account-id`；均省略时仍取首个配置账号。无身份指纹的旧月报保留在原目录，不列入历史下载。
- **管理面板**：按选定任务加载对应管理区；删除专题榜单时，确认、实际删除和审计记录使用同一目标。
- **同步与补跑**：单账号失败不再跳过后续账号；按发表日汇总各篇延迟状态，常规同步补查缺失的粉丝数据。常驻 worker 可续领进程退出时遗留的任务，`--once` 不再报告队列消费者在线。
- **部署**：专题榜单及成员表纳入 Alembic 迁移；SQLite 恢复先校验临时库再替换。镜像构建须先通过 Python 3.12 测试，主分支推送不再更新 `latest`。

## v0.1.7 — 2026-12-01 接口配额可视化与 45009 警示

### 功能
- **系统状态页新增「接口每日配额」**：调用官方 getApiQuota 实时显示各数据接口的
  已用/当日限额/剩余（文章数据、粉丝增减、累计粉丝），剩余 ≤10% 标黄。
  配额每接口独立计数（实测各 1000 次/天），每日 0 点重置。
- **45009 配额耗尽警示**：存在因「接口每日配额耗尽（45009）」失败的分片时，
  系统状态页红色提示今日剩余拉取无法成功、0 点自动恢复后重新全量补齐即可，
  以及公众平台后台手动清零（每月 10 次）的应急指引。
- `mpan.wechat_client.get_api_quota()`：官方 getApiQuota 封装（查询不消耗数据接口配额）；
  数据拉取接口 getarticletotaldetail 不在配额查询体系（官方 quota 接口返回 76021），
  其耗尽状态由失败分片检测 + 警示文案呈现。

### 背景
多实例部署共用同一公众号 AppID 时，接口每日配额会被分摊——全量回补（约 1100 次调用）
单日即可耗尽多个接口的额度，且失败静默不推进水位。本版本让耗尽状态在系统状态页可见，
避免「总览一直暂无数据」无从排查。
## v0.1.6 — 2026-12-01 移除内置模拟账号，引导式初始化

### 变更
- **不再注入内置模拟账号**：`load_config` 移除「无账号时兜底『模拟公众号』」的逻辑；
  `config.example.toml` 的账号段改为注释示例。配置文件与面板都无需预置账号。
- **引导式初始化**：无账号时看板横幅与管理入口照常可用，主体区显示引导卡片
  （管理 → 完成初始化设置管理员密码 → 解锁 → 「公众号凭据」新增账号——可选模拟数据
  或真实凭据）；管理面板在无账号时只显示账号管理区（新增/删除），创建后其余功能解锁。
- 新增账号仍可选「使用模拟数据」开关——需要演示/开发环境时手动勾选即可，不再默认存在。

### 测试
- 119 项全绿；`test_config_toml_as_directory_falls_back` 适配（无配置 = 无账号）；
  空库端到端实测：初始化 → 解锁 → 无账号新增引导 → 新增后看板恢复正常，全程无异常。
## v0.1.5 — 2026-12-01 config.toml 可选化 + 模拟标志实时显示

### 变更
- **config.toml 完全可选，部署零前置**：所有日常配置（账号凭据、多账号、同步起点、
  学期、TOTP、按页门禁、LLM、领域词表、报告导出）都能在管理面板完成并持久化。
  不提供 config.toml 时以默认 Mock 配置开箱启动。
  - `load_config` 双路径探测：项目根 `config.toml` 或 `config/config.toml`（Docker 推荐
    挂载 `./config:/app/config:ro`——宿主机目录不存在时 Docker 自动建空目录，天然回退默认，
    彻底规避「单文件挂载点被建成目录」的 IsADirectoryError 陷阱）；
  - `docker-compose.yml` 三处挂载改为 `./config` 目录式；
  - entrypoint 移除自动生成逻辑，目录化残留改为打印迁移指引；
  - README / DEPLOYMENT 同步更新（快速开始不再需要 cp 配置文件）。
- **模拟标志显示实时化（方案 B）**：顶部账号标注与系统状态页的「模拟数据/真实接口」
  改读配置真源（settings 合并后的 mock），不再依赖 DB Account 标志——此前凭据页关闭
  模拟后要等下一轮同步 DB 翻正，显示滞后一轮。

### 测试
- 117 → **119 项**：`test_config_subdirectory_probe`（子目录探测）；
  `test_config_toml_as_directory_falls_back` 适配新提示文案。
## v0.1.4 — 2026-12-01 多账号管理 UI

### 功能
- **管理面板「公众号凭据」页升级为多账号管理**：
  - 账号清单（内部名 + 模拟/凭据状态标注）；
  - **新增账号**：内部名（唯一）+ 显示名 + AppID/AppSecret + 模拟开关，保存到
    settings.json 并即建 DB 行（立即出现在看板切换器）；
  - **删除账号**：仅限面板新增（settings 来源）且无文章数据的账号（数据库存在
    粉丝/分片等关联数据时明确报错）；config.toml 定义的账号在配置文件中管理；
  - 编辑当前账号（显示名/凭据/mock）保持不变。
- `load_config()`：settings.json 里的 config.toml 之外账号注入 `[[accounts]]` 生效
  （此前面板新增的账号不进配置，worker 同步不到）。

### 说明
- 多账号分析开箱即用：config.toml 写多个 `[[accounts]]`，或面板新增；worker 每日
  遍历全部账号同步，数据按账号隔离，看板顶部切换（单账号不显示切换器）。

### 测试
- 117 → **118 项**：settings-only 账号注入（`test_settings_only_account_injected`）。
## v0.1.3 — 2026-12-01 单账号界面与账号显示名

### 优化
- **单账号不再显示账号下拉**：顶部「公众号」选择器只在配置了多个账号时出现；
  单账号部署直接使用该账号，顶部显示账号名（模拟数据会标注）。
- **账号显示名**：管理面板「公众号凭据」新增「显示名称」——配置好真实公众号后
  把默认的「示例账号」改成自己的公众号名，看板顶部与系统状态页即时生效。
  别名存 settings.json（不改内部名，任务/凭据匹配链零影响）。
- 凭据页「使用模拟数据」开关补充说明文案（开启=确定性模拟数据，接入真实公众号需关闭）。
## v0.1.2 — 2026-12-01 fresh-start 体验修复

首次部署（新实例）初始化路径的四处阻断 + 一处配置合并 bug：

### 修复
- **配置合并顺序**：`load_config()` 的 settings.json 合并漏了 `llm` 段——面板保存的
  LLM 配置刷新即丢；`sync` 段则是整体替换，settings 无该段时会抹掉 config.toml 里的
  `[sync]`。现 sync / admin / llm 统一为「默认值 ← config.toml ← settings.json」三段合并。
- **config.toml 目录化容错**：宿主机没先创建 config.toml 时，Docker 会把挂载点建成同名
  目录，migrate 直接 `IsADirectoryError` 崩溃。现 `load_config` 对目录容错为未配置
  （默认 Mock 配置开箱可跑）并在看板顶部提示修复命令；`docker/entrypoint.sh` 在
  config.toml 缺失时自动从 example 生成（Mock 模式）。
- **管理面板初始化死锁**：无管理员哈希 + 无访问密码时，「管理」页第一道访问密码框与
  第二道解锁框都永远失败，而设置入口恰好在面板内。现：未配置任何认证时管理页跳过
  第一道；无哈希时面板显示「完成初始化（设置管理员密码）」引导而非解锁框。
- **同步起点不生效**：面板「立即补跑」只是最近 31 天增量，配置的起点只对 CLI `--full`
  生效。「数据起点与同步」页新增**「从起点全量补齐」**按钮（投递 worker 的 full 任务，
  worker 离线时页面内执行），并展示当前起点与官方数据范围提示。

### 变更
- `jobs.enqueue_sync(full=)` / `worker.sync_one_account(full=)` 支持全量任务；
  `docker/entrypoint.sh` fresh-start 配置兜底。

### 测试
- 115 → **117 项**：`test_config_merge.py`（llm/sync 三段合并 + 目录化容错）。
## v0.1.1 — 2026-12-01 TOTP 面板绑定 + LLM 领域词表优化

### 功能
- **TOTP 绑定进管理面板**：「安全」页新增绑定区——生成密钥 → 验证器 App 扫码
  （otpauth 二维码）或手动录入 → 输入当前 6 位动态码确认，写入 settings.json
  **立即生效**（无需改 config.toml、无需重启容器）；支持解除绑定（换手机场景）；
  文案引导先设管理员密码再绑定。
- **LLM 优化领域词表**：公众号凭据与 LLM 均配置后，「关键词排除」页显示
  「使用 LLM 优化关键词表」按钮——先校验初始拉取完成（≥10 篇），取最近 120 篇
  标题 + 正文片段交 LLM 提炼本校专属词（2-8 汉字、滤通用词、与现有词表去重），
  合并进 data/lexicon.json 立即生效并写审计日志；后续每日同步/分类自动沿用，
  无需重复生成。
- `mpan/llm.suggest_lexicon()`：JSON 输出解析 + 清洗层；requirements 新增 `qrcode[pil]`。

### 修复
- 部署文档 §6：v0.1.0 实际没有面板绑定入口，原「填入管理面板」表述与实现不符；
  现改为面板流程（推荐）+ config.toml 命令行备用方式。

### 测试
- 113 → **115 项**：`test_totp_bind_flow`（绑定流数据层：门禁生效 + verify），
  `test_suggest_lexicon_cleans_and_merges`（词表清洗层）。
## v0.1.0 — 2026-12-01 首个开源公开发布

> 对外首个版本。内部版本沿革（v0.4 原型 → v0.5 数据可信 → v0.5.7 开源整备）见下方条目；
> 发布时收敛为 0.1.0 起版。

## v0.5.7 — 2026-12-01 领域词表面板化 + 开源整备

### 功能
- **领域词表进管理面板**：「关键词排除」页新增「领域词表（分词白名单）」——内置通用高校
  词表之外，本校专属词（校名、校区、特色项目）在面板逐行维护，保存到 `data/lexicon.json`
  （原子写，不进 git），即时注册到 jieba 并清分词缓存；`nlp.apply_lexicon / custom_lexicon /
  save_custom_lexicon` 三层 API + 启动自动合并。

### 开源整备
- **内置内容泛化**：Mock 文章模板、领域词表、停用词、示例配置（`示例账号`）、README 全部
  去除特定机构痕迹；本校词改由 `data/lexicon.json` 本地维护。
- **文档四件套**：重写 README（开源版）；新增 docs/PRD.md、docs/DEPLOYMENT.md、
  docs/DEVELOPMENT.md；移除内部审计文档。
- **Docker 多阶段构建**：builder（pip --prefix 隔离依赖）→ runtime（仅运行时产物 + PYTHONPATH），
  不再带 sqlite3 CLI；`.github/workflows/docker.yml` 经 buildx+QEMU 构建
  `linux/amd64 + linux/arm64` 多架构镜像发布 GHCR（semver/latest/sha 标签、gha 缓存）；
  docker-compose 三个服务统一 `image` + `build` 双通道。
- `.gitignore` 补齐（.pytest_cache/.ruff_cache/*.log/dist 等）。

### 测试
- 112 → **113 项**：新增 `test_custom_lexicon_extends_builtin`（词表保存/合并/生效）。
## v0.5.6 — 2026-12-01 专题榜单

### 功能
- **新导航页「专题榜单」**（与总览/榜单/关键词/选题助手/系统状态并列）：管理员自选文章集合，单独成榜。
- **创建与管理**（管理面板 →「专题榜单」）：输入名称创建多个榜单（同账号重名拦截）；按标题关键词搜索推文，**不定项勾选**加入；成员列表可勾选移除；删除榜单（成员关系一并移除，文章不受影响）；全部操作写审计日志。
- **查看**：页面右上角选择榜单；子榜与「榜单」页完全一致（总榜/增量榜/完读率/订阅观众/朋友圈/算法推荐/好友转发/搜一搜），全部只统计榜单成员文章——增量榜与生命周期按成员文章过滤（`growth_board` / `lifecycle_curve` / `early_lifecycle` 新增 `only_article_ids` 参数）。
- 看板「专题榜单」页右上角下拉切换榜单；渲染逻辑抽取为 `render_rank_views()` 与「榜单」页共用。
- `load_rows` 增加 msgid / 分享人数 列；新表 `topic_boards` / `topic_board_items`（账号内榜单重名唯一、榜单内文章唯一），启动时 create_all 自动建表。

### 测试
- 108 → **110 项**：`tests/test_topic_boards.py`（创建/重名/增删成员/去重/删除级联/成员列表），门禁测试 PAGES 同步加「专题榜单」。
## v0.5.5 — 2026-12-01 LLM 分类（可新建类别，降级规则）

### 功能
- **文章分类全面接入 LLM**：正文入库后由 LLM 批量分类（20 篇一次请求），LLM 可在现有类别都不贴切时**新建类别**（2-12 字，入审计日志 `llm-new-category`）；来源记 `cat_source`（llm/rule）可追溯。
- **降级链**：LLM 未启用 / 调用失败 / 单篇输出无效 → 自动降级规则分类器（cat_source=rule），无文章因 LLM 失败而漏分类；单次流水线限 10 个 LLM 请求，超出走规则。
- **管理面板「LLM 配置」新增「LLM 分类复核」**：一键把规则分类与未分类、且有正文的历史文章全部交 LLM 重分（复核范围不含已由 LLM 分类的文章）。
- 每日稳态成本：新文章 1-2 篇 = 1 次 LLM 请求。
- **Word 月报改公文排版**（按 make_docx.py 成文样式）：标题方正小标宋二号居中、正文仿宋_GB2312 三号（首行缩进 2 字符、行距固定 30 磅、两端对齐）、层级标题黑体三号、表格仿宋小四；删除口径说明段与 Top10 成熟度列；总阅读/下月节点数据口径不变。

### 修复
- **重同步覆盖已有分类**：Mock 契约行自带分类，此前每次重新同步都会把分类重置回 mock 来源并覆盖 LLM/规则结果；现改为仅首次入库时写入。

### 测试
- 102 → **108 项**：`tests/test_llm_classify.py`（LLM 分类+新建类别+审计、失败降级、未启用降级、单篇无效逐篇降级、复核范围、JSON 围栏解析）。
## v0.5.4 — 2026-12-01 管理面板 LLM 配置 + Word 月报导出

### 功能
- **管理面板新增「LLM 配置」页**：启用开关、调用地址 base_url、模型、API Key（密码框，留空保持不变），「测试连接」用最小请求实测三项配置（成功显示模型响应，失败给出网络/解析原因），「保存」写 settings.json（原子 + 0600 + 审计日志）立即生效。LLM 仍只在榜单总结与选题建议两个显式按钮处被调用（每日限额），同步与统计不依赖。
- **管理面板新增「报告导出」页**：月份下拉（按实际发文月份），一键生成 Word 月报并直接下载；历史报告（data/reports/）列出最近 12 份可下载。与命令行 python -m mpan.report 同一数据管线（read_user 口径 + 报告月下月节点 + 成熟度标注）。
- `mpan.llm.test_connection()` 新增；旧 cron（08:00 ingest sync）正式由 worker 接管（README 同步更新）。

### 修复
- **正文抓取误判死信**（实测发现）：微信接口返回的文章链接本为 http://mp.weixin.qq.com/...，v0.5 的白名单强制 https 把合法链接判成永久死信。现统一升级为 https 再过域名白名单；重置死信后 60 篇全部抓取成功。
- **「标题缺失」误判永久失败**（实测发现）：微信对连续请求间歇性返回无正文节点的降级变体页，一次抖动即进死信。现按临时失败退避重试（真删除仍由 GONE_MARKERS 判死）。
- 「月份」下拉改为**按实际发文月份**生成（此前按官方数据起点列出 2025 全年空月）；`st.plotly_chart` 的 `width=` 误传触发弃用告警一并清除。
- 全量补跑（--full）入库 2025-11/12 共 60 篇历史文章（1176 次接口调用，392 天）。

### 测试
- 白名单回归用例更新（http 升级语义）；全量 102 项通过。
## v0.5.3 — 2026-12-01 信任期 + 文案精简

### 功能
- **分级免验证期**：首次验证 30 分钟；同一天第 3 次验证 → 3 天；5 天内第 5 次 → 30 天；一天不活跃（最近访问超过 36 小时）即失效且验证计数重新开始。管理员密码记住 1 天。
- 实现：`mpan.security.TrustTokens`（HMAC-SHA256 签名，密钥从 totp_secret/访问密码派生；payload 带 iat/last/lvl/hist），令牌经 1px 隐藏组件 `app/components/trust_store` 存在浏览器 localStorage（组件 iframe 与看板同源），每次运行读回校验；活跃时每 10 分钟续期 `last`；换密钥即全部作废；「退出登录」清浏览器令牌。
- 首次加载先等组件回报再画登录门，受信任用户不会看到登录页闪一下；组件不可用时可用「验证」按钮手动进入。
- `auth.session_hours` 由上述策略取代（配置里写了也会被忽略）。

### 文案
- 全面精简 v0.5.1–0.5.2 加的提示：登录卡只保留「动态验证码」标签（去掉 placeholder 与说明行）；锁卡只保留「「X」需要验证」；管理面板的 worker/死信/同步进度/受保护页面说明各缩成一句；系统状态页的指标 help 缩成短语；按钮「保存受保护页面」→「保存」、「恢复默认（全部保护）」→「恢复默认」、「退出登录（清除本次验证）」→「退出登录」、「立即补跑（起点 → 昨日）」→「立即补跑」。

### 测试
- 88 → **102 项**：`tests/test_v053_trust.py`（首次 30 分钟、当天第 3 次 3 天、每天 1 次连续 5 天 30 天、隔天重置、不活跃失效并清零、活跃延续链条、touch 只续活跃不延期、篡改/换密钥作废、管理员 1 天）；AppTest 预设「浏览器已回报无令牌」以适配组件。
- 真实浏览器：登录后 localStorage 写入 `mpan_trust_v1`；刷新后免验证直接进入；管理员解锁后 `mpan_admin_v1` 写入、刷新后仍解锁；退出登录后两枚令牌清除并回到登录页。

## v0.5.2 — 2026-12-01 按页门禁 + TOTP 自动提交

### 功能
- **管理面板可设置哪些页面需要验证才可见**：`[auth].totp_pages`（总览/榜单/关键词/选题助手/系统状态/管理），管理面板「安全」页多选 + 保存/恢复默认，写入 settings.json 立即生效。不写或写全 = 整站登录门（与 v0.5 一致）；只保护部分时其他页面无需登录，受保护页面在原位显示验证卡，验证一次后全部打开；「管理」受保护时按钮显示 🔒，打开面板先过看板验证再问管理员密码。
- **TOTP 输满 6 位自动验证**：新增静态自定义组件 `app/components/totp_input`（无需构建，走 Streamlit 组件消息协议），输满即提交、过滤非数字、回车也可；输错刷新输入框并计一次限流。Streamlit 原生 `text_input` 只在回车/失焦时上报，实测逐键不会同步到 `session_state`，所以必须用组件。
- 「安全」页新增「退出登录（清除本次验证）」。

### 修复
- **settings.json 的 auth 段会整体替换 config.toml 的 [auth]**（v0.5 潜伏问题，首次被 v0.5.2 的保存功能触发）：此前只要 settings.json 出现 `auth` 键，`totp_secret` 就会被默认值覆盖、门禁静默关闭。现在三段合并：默认值 ← config.toml ← settings.json，并有回归测试。
- `[auth]` 只写部分键时补齐默认值（`debug_noauth` / `session_hours` / `totp_pages`）。

### 测试
- 77 → **88 项**：`tests/test_v052_pages.py`（受保护页面解析、三段合并、TOTP 校验、保存落盘、门禁判定、会话过期、管理面板渲染）；`test_app_smoke.py` 新增部分门禁（总览公开 / 总览上锁）两个 AppTest。
- 真实浏览器实测：部分门禁下总览免登录可见 → 系统状态锁卡 → 错码提示并刷新 → 有效码免点击解锁；整站门禁登录页免点击进入；管理面板「安全」页保存落盘。

### 已知限制
- Streamlit 1.50 的 AppTest 不能进入自定义组件内部，也不能对 `segmented_control` 做二次 run（widget 状态序列化 bug），因此自动提交与导航切换靠浏览器实测而非自动化测试。

## v0.5.1 — 2026-12-01 「长跑稳定性」修复版

依据《审计与开发方案》（2026-12-01）逐项修复；全部缺陷均有最小复现脚本确认，修复后由不变量测试锁定。

### P0（正确性 / 配额 / 可用性）
- **回补日重复查询**（`ingest.sync_account`）：`plan_days + backfill_days` 拼接导致回补日被遍历两次；现在计划列表即完整计划，同一日期一轮只查一次。
- **正文抓取批次饥饿**（`ingest.run_body_pipeline`）：永久失败文章不再占满每轮 30 个名额。改为退避队列：失败按 1h/6h/24h/3d/7d/7d/7d 延后重试，永久失败（无效链接 / 白名单外 / 404 / 已删除）或超过 8 次进死信 `articles.fetch_dead`；候选集排除死信与未到期项，新文章优先；新增 `reset_dead_letters()`，管理面板可重置。
- **网络异常不重试**（`wechat_client` / `ingest._query_day`）：超时 / 连接重置 / 非 JSON / HTTP 5xx 统一包成 `APIError(errcode=-2)`，与 -1/45009/45011 一样指数退避（带随机抖动）；删除永远执行不到的 `except (ConnectionError, TimeoutError)`。
- **无文章日永远没有分片**（`ingest`）：空日也落 `SyncShard`（`n_articles=0`），宽限 2 天（防官方索引延迟）后 complete，不再每轮重查；稳态调用 = 计划天数 × 3。
- **自然日口径丢掉发表当天阅读**（`analysis.daily_read_diff`）：首条快照（D0）的累计值就是当天发生量，现在计入发表日；只加载了窗口尾部（首条晚于 D0）时仍不臆造增量。Mock 饱和曲线 D0 不再恒为 0（相位 0.7，D0 占终值 20%–32%），此前它把这个缺陷完全掩盖。

### P1（逻辑偏差 / 文档与实现不一致）
- **分片 complete 语义**：改为「窗口走完 **且** 最新快照无 is_delay」，与 README 一致；Mock 账本不再在 D29 永久打延迟标。
- **水位计算**：完成水位只由当前区间 `[start, end]` 的失败决定，回补区失败单独记录（"回补失败 N 天"）。
- **运行记录**：`SyncRun.days` 记实际计划天数；新增 `api_calls`；分片 `attempts` 按天计不按文章数；CLI `sync` 默认 `trigger=manual`（可 `--trigger` 指定）；上次异常中断遗留的 `running` 记录在下次同步开始时关闭。
- **页面内跑长任务**：管理面板「立即补跑」改为向 `data/jobs/` 投递任务（`mpan/jobs.py`），worker 每 30 秒领取执行并刷心跳；worker 心跳 90 秒内在线才投递，否则回退页面内执行；页面用 `st.fragment` 每 5 秒刷新进度。
- **配置热生效**：`app.py` 的 `CONF` 改为 30 秒缓存，管理面板保存后 `st.cache_data.clear()` 立即生效。
- **Docker 并发初始化 / 备份**：compose 新增一次性 `migrate` 服务（`scripts/migrate.py` 幂等入口：空库建表 / v0.5 旧库先 stamp 再 upgrade / 已 stamp 直接 upgrade），app/worker 等它成功再启动；`init_db()` 在跨进程文件锁内执行；`scripts/backup_db.sh`（依赖 sqlite3 CLI，镜像里没有）替换为 `scripts/backup_db.py`（backup API → gzip → 恢复校验 → 轮转）。
- **settings.json 损坏静默降级**：解析失败时改名保留为 `settings.json.corrupt-<时间戳>`、写审计日志、`load_config()["settings_error"]` 让看板顶部亮红；不再悄悄回到硬编码默认。
- **worker / 管理面板在 mock 模式下崩溃**（新发现）：`make_client(..., end=...)` 不传 `start` 时 `MockClient(start=None)` 立即崩溃；`MockClient` 现在 start/end 均可为 None。
- **相对路径的 SQLite URL 依赖进程 CWD**（新发现）：`sqlite:///data/mpan.db` 曾按 CWD 解析，`MPAN_ROOT` 指向别处时仍会打开项目目录下的库；现在统一按配置根解析为绝对路径（engine / Alembic / migrate / backup 口径一致）。
- **缺失依赖声明**（新发现）：alembic 只装在 venv 里，未写进 requirements/pyproject；镜像里 migrate 会失败。已补 `alembic>=1.13`。

### P2（可维护性 / 卫生）
- `ingest.LOCK_PATH` 改为动态 `_lock_path()`（跟随 MPAN_ROOT）。
- 删除死代码：`contracts.__all__` 不再导出 `ValidationError/Optional`；`WeChatClient` 改用 `contracts.parse_user_*`；`_body_hash` 去掉无意义的 `[:64]`；`hexdig` 拼写。
- `app.py` 榜单渠道列按 `SCENES` 名取，不再依赖 `df.columns[4:11]` 列序。
- `sync_start` 默认起点改为 `constants.DATA_ORIGIN`；默认学期表移到 `constants.DEFAULT_SEMESTERS`。
- 静态密码比较改 `hmac.compare_digest`。
- `audit.log` 超过 5 MB 轮转为 `audit.log.1`。
- 测试退避时长在 `conftest` 里归零（原 `test_all_failed_marks_run_failed` 真实 sleep 42 秒）。
- `ruff --fix` 清理 import 排序；`mpan/__init__.__version__`、`pyproject` 版本号对齐 0.5.1。

### 测试
- 47 → **77 项**，最慢用例 ≈1 秒。新增：
  - `tests/test_sync_invariants.py`：一轮同日只查一次、空日落分片/宽限期、网络错误退避、非瞬时错误不重试、D29 延迟分片保持 open、水位忽略回补失败、运行记录真实性、死信不阻塞批次、临时失败退避与到期重试、超次死信与重置、中断 running 记录关闭。
  - `tests/test_caliber_invariants.py`：Mock D0 > 0 且占终值 10%–40%、D0 计入发表日、非 D0 首条不臆造、`自然日合计 + 负修订 == 队列合计` 守恒、发文日为高点。
  - `tests/test_v051_hardening.py`：settings 损坏显式报错、审计日志轮转、任务队列生命周期、worker 服务循环执行/撞锁放回、幂等迁移（空库 / v0.5 旧库 / 重复执行）、备份恢复校验。

### 升级提示
- 常驻 worker 必须重启才会加载新代码。
- 推荐先 `python scripts/backup_db.py`，再 `python scripts/migrate.py`（幂等）。
- 首次运行会把最近 2 天之外的无文章日一次性落为 complete 分片；之后每轮只查未完成分片。
- 真实账号里此前反复失败的正文，第一轮会按新规则重试一次：永久失败进死信、临时失败按退避延后；管理面板「数据起点与同步」可查看与重置。

## v0.5 — 2026-11-30 「数据可信与自动分析」
- 同步终点截断到昨日、分片回补、is_delay 重查、口径拆分、生命周期只用成熟文章、正文管线独立、worker + 文件锁、Argon2、Alembic。
