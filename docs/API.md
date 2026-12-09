# 检索 API 调用文档（v0.1.12）

面向调用方（Agent、脚本、其他系统）的搜索接口完整说明。部署与运维见 `README.md`「检索 API」章节；本文只讲**怎么调**。

- 基地址：`http://<部署机>:8502`
- 版本前缀：`/api/v1`（行为变更会升版本号，不会原地破坏旧字段）
- 传输：明文 HTTP（内网部署决策）；JSON 请求/响应，UTF-8
- 鉴权：每个请求都要带 API Key（下述），无匿名访问

---

## 1. 鉴权

管理面板 →「API 密钥」生成，形态 `mpa_<key_id>_<secret>`，**明文只在生成时显示一次**，请妥善保存。泄露立即在面板吊销（即时生效，无需通知调用方换流程——重新领一个新 Key 即可）。

每个请求带请求头：

```
Authorization: Bearer mpa_xxxxxxxxxx_xxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

- **不要**用 `?key=...` 传参——会被 400 拒绝，且 URL 会连着搜索词一起落进代理/访问日志。
- Key 的「检索范围」决定能搜到哪些公众号的文章；范围由管理员在面板配置，调用方无法（也不需要）指定账号。
- 连续鉴权失败会按来源 IP 限速（10 次/分，返回 429）；密码错误请检查 `Bearer ` 前缀（必须有一个空格）与完整令牌。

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

匹配是**连续子串**匹配：`q=雄安` 能命中「雄安校区」；不做同义词/分词扩展/错字纠正（近似检索在规划中的矢量检索版本）。ASCII 不区分大小写，中文原样匹配。特殊字符（`% _ ' " & < >`）按字面量处理，无需转义。

#### 排序与分页的稳定性

三种排序都带唯一键兜底，**同一请求翻页不会出现重复或漏项**；但两次搜索之间若数据库有新增文章，页间内容可能移动——需要严格一致的分页时，固定同一组参数连续翻完即可。

### `GET /api/v1/health`

无需鉴权。返回 `{"status": "ok"}`，用于探活。

## 3. 响应结构

```json
{
  "total": 35,
  "limit": 20,
  "offset": 0,
  "query": {"terms": ["科研", "进展"], "match": "all", "sort": "date", "content": "snippet"},
  "accounts": [{"id": 2, "name": "中国地质大学北京"}],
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
| `has_body` | 是否抓到了正文。**false 时 `body_text`/片段不代表文章内容为空**，配合 `fetch_status=failed` 理解 |
| `fetch_status` | 正文抓取状态（`ok` / `failed` / …） |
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
| 429 | `rate_limited` | 触发限流/配额，**带 `Retry-After` 秒数**，照它等 |
| 500 | `internal_error` | 服务端问题（可重试一次，仍失败找管理员） |

两类 429（响应里 `error.message` 会区分）：

- **分钟限流**：默认 150 次/分钟/Key（面板可调）。snippet 与 full 都计。
- **全文小时配额**：`content=full` 按自然小时累计返回篇数，默认 500 篇/小时（面板可调）；部分 Key 勾选了「不受限」则豁免。snippet 调用**不计**入此配额。配额触发时 `Retry-After` 是到下一个整点的秒数。

**调用方义务**：收到 429 必须按 `Retry-After` 退避重试，不要立即打第二轮；批量任务请控制并发（单 worker 实测服务端可承 ~200–250 QPS，但正常使用远用不到）。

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
  --data-urlencode "q=雄安校区" --data-urlencode "content=full"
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
data = search(["雄安校区"], content="full")         # 全文，单页 ≤20

# 翻页取全量（snippet 每页 50 时）
items, offset = [], 0
while True:
    page = search(["科研"], limit=50, offset=offset)
    items += page["items"]
    offset += 50
    if offset >= page["total"]:
        break
```

### Agent 使用建议

1. **优先 `match=all`**；召回不足时再放宽到 `any`，并配合 `matched_terms` 检查是哪个词没贡献（贡献为 0 的词换成更常见的说法）。
2. `any` 模式在中文常用词下召回极宽（两词实测命中 86% 全库），务必配合 `sort=relevance`（默认即是）并只取前几条。
3. 要**完整正文**才用 `content=full`（计小时配额、单页 20）；做列表/筛选用默认 snippet 省配额。
4. `has_body=false` 的文章拿不到正文（抓取失败），不要把它当「空文章」处理；确需全文时让管理员在面板重置抓取死信。
5. 长任务把 Key 的调用量规划进小时配额：500 篇/小时 ≈ 每分钟 8 篇全文；不够找管理员调大或勾选免限。
6. 搜索词来自用户输入时，注意服务端上限 10 词、单页上限，超出会 400——按报错 message 收敛参数重发即可。

## 6. 约定与变更

- 接口前缀带 `/api/v1`；未来不兼容变更会升级为 `/api/v2` 并保留 v1 一段时间。
- 新增响应字段视为兼容变更，调用方应忽略未知字段。
- 单实例部署：限流与配额计数在服务进程内存中，服务重启即清零。
