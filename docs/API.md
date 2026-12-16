# 检索 API 调用文档（v0.1.15）

面向调用方（Agent、脚本、其他系统）的搜索接口完整说明。部署与运维见 `README.md`「检索 API」章节；本文只讲**怎么调**。

- 基地址：`http://<部署机>:8502`
- 版本前缀：`/api/v1`（行为变更会升版本号，不会原地破坏旧字段）
- 传输：明文 HTTP（内网部署决策）；JSON 请求/响应，UTF-8
- 鉴权：除 `GET /api/v1/health` 外，每个请求都要带 API Key（下述），检索接口无匿名访问

---

## 1. 鉴权

管理面板 →「API 密钥」生成，形态 `mpa_<key_id>_<secret>`，**明文只在生成时显示一次**，请妥善保存。泄露立即在面板吊销（即时生效，无需通知调用方换流程——重新领一个新 Key 即可）。

每个请求带请求头：

```
Authorization: Bearer mpa_xxxxxxxxxx_xxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

- **不要**用 `?key=...` 传参——会被 400 拒绝，且 URL 会连着搜索词一起落进代理/访问日志。
- Key 的「检索范围」决定能搜到哪些公众号的文章；范围由管理员在面板配置，调用方无法（也不需要）指定账号。
- 连续鉴权失败按「来源 IP＋解析出的 key_id」组合限速（每个组合 10 次/分，返回 429）；这不是纯 IP 全局限速。认证失败时请检查 `Bearer ` 前缀（必须有一个空格）与完整令牌。

## 2. 接口

### `GET /api/v1/search`

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `q` | 字符串 | **必填** | 检索词。可重复传多个 `q=`，也可在一个 `q=` 里用空格/逗号/顿号分隔；合计最多 **10 个词**，空词自动忽略 |
| `match` | 枚举 | `all` | `all`＝所有词都出现（AND，精准）；`any`＝任一词出现（OR，宽召回） |
| `sort` | 枚举 | `all`→`date`；`any`→`relevance` | `date` 发表时间倒序；`relevance` 相关度（标题命中优先）；`reads` 累计阅读量降序（无阅读数据的排最后） |
| `content` | 枚举 | `snippet` | `snippet`＝返回命中词前后各 40 字的片段（默认）；`full`＝返回完整正文，**单页上限 20 篇** |
| `limit` | 整数 | 20 | 每页条数，1–100（`content=full` 时 ≤20） |
| `offset` | 整数 | 0 | 跳过的条数（翻页用），≥0 |
| `snippet_chars` | 整数 | 40 | 片段命中词前后各取几字，1–200 |
| `category` | 字符串 | 不筛 | 按文章分类精确筛选（如「科研进展」） |
| `date_from` / `date_to` | 日期 | 不筛 | 按发表日期筛选，`YYYY-MM-DD`，含边界 |

匹配是**连续子串**匹配：`q=入学` 能命中「新生入学」；不做同义词/分词扩展/错字纠正（近似检索在规划中的矢量检索版本）。ASCII 不区分大小写，中文原样匹配。特殊字符（`% _ ' " & < >`）按字面量处理，无需转义。

#### 排序与分页的稳定性

三种排序都带唯一键兜底，**同一请求翻页不会出现重复或漏项**；但两次搜索之间若数据库有新增文章，页间内容可能移动——需要严格一致的分页时，固定同一组参数连续翻完即可。

### `GET /api/v1/health`

无需鉴权。返回 `{"status": "ok"}`，只表示 HTTP 进程能够响应；它不查询数据库，不代表数据库可读、迁移完成或检索一定成功。Compose 的容器 healthcheck 也使用这一进程级探活。

## 3. 响应结构

```json
{
  "total": 35,
  "limit": 20,
  "offset": 0,
  "query": {"terms": ["科研", "进展"], "match": "all", "sort": "date", "content": "snippet"},
  "accounts": [{"id": 2, "name": "示例公众号"}],
  "matched_terms": {"科研": 180, "进展": 44},
  "items": [ {…} ]
}
```

| 字段 | 说明 |
|---|---|
| `total` | 命中总数（不是本页条数）。翻页判断用 `offset + limit < total` |
| `query` | 服务端实际使用的参数（回显，供调用方校验） |
| `accounts` | 本次检索覆盖的账号（Key 的检索范围） |
| `matched_terms` | **每个词独立命中多少篇**（与 match 模式无关）。AND 模式下若 total 很小，用它定位是哪个词太窄 |

`items` 每项：

| 字段 | 说明 |
|---|---|
| `id` / `msgid` | 库内文章 ID / 微信消息 ID |
| `title` / `url` | 标题与微信原文链接（`mp.weixin.qq.com`） |
| `publish_date` | 发表日期 `YYYY-MM-DD` |
| `category` | 分类（可能为空） |
| `read_user` | 累计阅读人数；无阅读快照时为 `null` |
| `account_id` / `account_name` | 所属公众号 |
| `has_body` | 返回正文是否非空。**false 不代表原文章没有正文**，可能尚未抓取或抓取失败，需结合 `fetch_status` 判断 |
| `fetch_status` | 正文抓取状态：空串表示尚未抓取，`ok` 表示成功，`failed` 表示失败；是否进入死信由管理面板另行列示 |
| `score` | 相关度得分，**仅当次查询内排序有意义**，不要跨查询比较或落库 |
| `snippet` 或 `body_text` | `content=snippet` 时为 `snippet`（`content=full` 时无此字段）；`full` 时为 `body_text` 完整正文 |
| `highlights` | 命中位置，`[start, end)` 左闭右开、Unicode 字符下标、**相对 `snippet`**；`content=full` 时为 `[]` |

片段两端有 `…` 表示截断；`highlights` 用于在 UI 高亮：

```python
snippet = "…近期科研成果速递…"; hl = [[3, 5]]
for s, e in sorted(hl, reverse=True):
    snippet = snippet[:s] + "**" + snippet[s:e] + "**" + snippet[e:]
```

## 4. 错误与限流

所有错误统一为 `{"error": {"code": "...", "message": "..."}}`：

| HTTP | code | 场景 |
|---|---|---|
| 400 | `invalid_argument` | 参数缺失/越界/日期倒置/词数超限/`?key=` 传参；message 会说明具体哪个参数 |
| 401 | `unauthorized` | Key 缺失/错误/已吊销 |
| 403 | `scope_empty` | 该 Key 未配置检索范围（找管理员） |
| 404 | `not_found` | 路径错误 |
| 405 | `method_not_allowed` | 路径存在但 HTTP 方法不支持 |
| 429 | `rate_limited` | 触发认证失败限速、分钟限流或全文配额，**带 `Retry-After` 秒数**，照它等 |
| 500 | `internal_error` | 服务端问题（可重试一次，仍失败找管理员） |

检索成功路径有两类调用控制（响应里 `error.message` 会区分）；认证失败限速也可能返回 429：

- **分钟限流**：默认 150 次/分钟/Key（面板可调）。snippet 与 full 都计，认证成功的请求进入滑动窗口。
- **全文小时配额**：`content=full` 按自然小时累计返回篇数，默认 500 篇/小时（面板可调）；部分 Key 勾选了「不受限」则豁免。snippet 调用**不计**入此配额。配额触发时 `Retry-After` 是到下一个整点的秒数。

全文配额采用“请求前预扣、完成后按实际返回篇数修正”的进程内控制，**不是严格的交付硬上限**：跨过阈值的最后一页可能超过配置值，并发请求也可能因预扣而暂时收到 429。它适合控制正常调用规模，不应被当作防批量抓取的强安全边界。

**调用方义务**：收到 429 必须按 `Retry-After` 退避重试，不要立即打第二轮；批量任务请控制并发。仓库历史实测在 349 篇语料、单 worker 下约为 200–250 QPS，仅供容量量级参考，不构成不同机器与语料下的性能保证。

## 5. 调用示例

### curl

```bash
# 全部词（AND），时间倒序，返回片段
curl -G "http://10.0.0.5:8502/api/v1/search" \
  -H "Authorization: Bearer mpa_xxxx_yyyy" \
  --data-urlencode "q=科研 进展" --data-urlencode "limit=10"

# 任一词（OR）+ 相关度排序 + 日期范围
curl -G "http://10.0.0.5:8502/api/v1/search" \
  -H "Authorization: Bearer mpa_xxxx_yyyy" \
  --data-urlencode "q=校庆" --data-urlencode "q=校史" \
  --data-urlencode "match=any" \
  --data-urlencode "date_from=2026-01-01"

# 取完整正文（Agent 消费全文场景）
curl -G "http://10.0.0.5:8502/api/v1/search" \
  -H "Authorization: Bearer mpa_xxxx_yyyy" \
  --data-urlencode "q=新生入学" --data-urlencode "content=full"
```

### Python（含 429 退避）

```python
import os, time, requests

BASE = "http://10.0.0.5:8502"
HDRS = {"Authorization": "Bearer " + os.environ["MPAN_API_KEY"]}

def search(terms, **params):
    for attempt in range(3):
        r = requests.get(f"{BASE}/api/v1/search",
                         params={"q": terms, **params}, headers=HDRS, timeout=15)
        if r.status_code == 429:
            time.sleep(int(r.headers.get("Retry-After", "5")) + 1)
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("重试后仍被限流")

data = search(["科研", "进展"])                     # AND，片段
data = search(["新生入学"], content="full")         # 全文，单页 ≤20

# 翻页取全量：按实际返回条数推进，兼容未来页宽调整
items, offset = [], 0
while True:
    page = search(["科研"], limit=100, offset=offset)
    batch = page["items"]
    items += batch
    offset += len(batch)
    if not batch or offset >= page["total"]:
        break
```

### Agent 使用建议

1. **优先 `match=all`**；召回不足时再放宽到 `any`，并配合 `matched_terms` 检查是哪个词没贡献（贡献为 0 的词换成更常见的说法）。
2. `any` 模式在中文常用词下可能召回很宽，务必配合 `sort=relevance`（默认即是）并只取前几条；实际召回率取决于当前语料。
3. 要**完整正文**才用 `content=full`（计小时配额、单页 20）；做列表/筛选用默认 snippet 省配额。
4. `has_body=false` 时不要把它当「空文章」处理；先看 `fetch_status` 区分尚未抓取与抓取失败。确需重抓时让管理员在面板检查失败队列或重置抓取死信。
5. 长任务应按全文小时配额规划调用量，并保留跨阈值末页和并发预扣的余量；需要稳定大批取全文时，优先降低并发、按 429 退避，或找管理员调整配额／设置豁免。
6. 搜索词来自用户输入时，注意服务端上限 10 词、单页上限，超出会 400——按报错 message 收敛参数重发即可。

## 6. 约定与变更

- 接口前缀带 `/api/v1`；未来不兼容变更会升级为 `/api/v2` 并保留 v1 一段时间。
- 新增响应字段视为兼容变更，调用方应忽略未知字段。
- 单实例部署：分钟限流、认证失败限速与全文配额计数都在服务进程内存中，服务重启即清零；多 worker／多实例会各自计数，不能把配置值理解为全集群总限额。
- API 调用统计按 `(key_id, 自然小时)` 聚合，记录次数和全文返回篇数，不记录搜索词；统计在内存中缓冲并定期批量写库，面板上的最近调用时间和次数可能略有延迟。
- 默认 access log 关闭，避免含搜索词的 URL 落盘；如显式开启 `--access-log`，调用方仍不得用 URL 传 Key。

## 7. 大屏服务 API（v0.1.14 起，v0.1.15 指标定稿，端口 8503）

大屏服务与检索 API 相互独立，鉴权用 `settings.json [bigscreen].token`（管理面板「大屏」可查看与重置）。支持 `Authorization: Bearer <token>` 与 URL `?token=`（大屏浏览器书签场景）。`/api/v1/health` 不鉴权（编排健康检查用）。错误契约与检索 API 相同。

### `GET /api/v1/bs/data`

大屏全部数据的聚合载荷（只读，不落任何调用记录）：

| 字段 | 说明 |
|---|---|
| `account` | `{id, name, mock}`：大屏展示的账号（管理面板可选，默认第一个） |
| `as_of` | 最新快照日（YYYY-MM-DD） |
| `generated_at` | 载荷生成时间 |
| `empty` | 无账号或无数据时 `true`（其余字段为空结构） |
| `status` | 页头状态：`{total_reads, total_posts, delay_days, sync_status, sync_at}`（累计阅读 / 全部发文数 / 延迟天数 / 最近同步状态与时间） |
| `kpi` | 6 卡：`g1/g7/r30/finish/fans/engage`（含 `label/value/unit/subtitle`；g7 带 `compare:{prev,pct}`；r30 带 `posts/avg`；finish 带 `n`） |
| `secondary` | 次级指标条：`delivery`（送达率，加权，带 n）/ `activetime`（平均阅读时长，分钟）/ `subscribe`（阅读后关注 7 天增量）/ `fans_source`（增粉来源 TOP3） |
| `trend` | 近 30 天 `[{"date","reads","posts","fans"}]`（自然日差分口径，负修订不计入 reads；窗口锚定最新快照日；`fans` 为每日净增粉丝，无 data 为 null） |
| `trend_meta` | `{negative_revisions}`：近 30 天平台负修订条数（趋势卡脚注） |
| `lifecycle` | 成熟文章中位 `[{"day","pct","n","p25","p75"}]`（pct = 占 D30 终值比例，n 样本数，p25/p75 分位带） |
| `lifecycle_early` | `{n_immature, at_days:[{day, reads_median, n}]}`（未成熟文章 D1/D3/D7 绝对阅读中位数） |
| `channels` / `channels_previous` | 本期（近 30 天发文）/ 上期（前 30 天发文）渠道四大类 `[{"name","value","pct"}]` |
| `channels_trend` | 近 12 个月渠道构成 `[{"month","items":[{"name","value","pct","color"}]}]`（按发文月份、每篇最新快照；`color` 为渠道固定语义色 BIG_COLORS，不随主题） |
| `categories` | 近 30 天分类效能 `[{"name","posts","reads","finish_median","n"}]`（前 8 + 其他，完读率中位 n<3 为 null） |
| `keywords` / `month_keywords` | 近 30 天热词 / 本月热词（字符串数组） |
| `tops` | 5 榜轮播：`growth`（7 日增量）/ `finish`（完读率，近 30 天且阅读≥50，带基数 base）/ `total`（阅读总榜）/ `gain`（涨幅榜，当前阅读≥500）/ `share`（分享榜）；每项带 `items[].{title,value,unit,url,date,base?,extra?}` 与 `note` |
| `ticker` | 最新 10 篇 `[{"title","date","category","url","delta_72h","window"}]`（72h 阅读增量；不满 72h 的 `window` 为「截至 Nh」；缺快照 `delta_72h` 为 null） |
| `last_sync` | 该账号最近一次同步状态（`status/started_at/finished_at`） |
| `playback` | 行为参数：刷新/轮播秒数、`font_scale` 全局字号倍率（0.5–2.0，默认 1.0；非法值回默认）、夜间降亮度时段、低配降载开关（大屏端按此执行；刷新默认 300s，数据日更） |

### `GET /api/v1/bs/theme`

当前主题包（归一后的 JSON，`schema` 为 `mp-assistant.bigscreen-theme/1`）：`tokens`（视觉色板）、`echarts`（registerTheme 覆写段）、`layout`（档位/字号配置，缺省 = 单档标准纯流式）。响应含 `name / requested / source`（user=用户覆盖，factory=出厂，builtin=回退内置）与 `warnings`。大屏端轮询比对内容变化即自动重建，主题切换无需重启。
