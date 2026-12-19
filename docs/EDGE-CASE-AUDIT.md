# Usage Hub 深度边界回归与账务 / 安全审计

> **状态**：B1–B10 均已修复并通过离线回归
> **运行位置**：Mac mini
> **最后核对**：2026-12-19（基于当前源码与纯离线实测）
> **关联文档**：[CODEBASE](CODEBASE.md) · [Architecture](ARCHITECTURE.md) · [边界回归测试](../tests/test_edge_cases.py)

## 1. 结论与验证范围

2026-12-19 修复前复测得到 41 项通过、10 项预期失败。已移除全部 10 个严格预期失败标记，保留原始断言，并新增 41 个边界执行项。当前 **92 个边界用例和全量 200 个 Python 用例全部通过**，另有 2 个 Node 看板用例通过。

测试使用临时 SQLite、模拟日志、FastAPI 进程内 `TestClient` 和精简 DOM。`tests/conftest.py` 在导入应用前设置 `USAGE_HUB_SKIP_DOTENV=1`。本次验证未读取本机服务凭据，未启动或重启真实服务，未修改生产账本。看板验证范围为 JS 语法和渲染结果，未连接浏览器或实时 API。

### 1.1 修复与回归索引

行号对应本次验收工作区。末列均指 `tests/test_edge_cases.py`。

| 编号 | 实现位置 | 修复后的约束 | 回归起始行 |
|---|---|---|---|
| B1 | `app/main.py:380–412` | 六种分组的金额和计数共享快照、过滤条件和完整分组键。保留任意币种及显式零金额，缺价仍计入调用量。 | 160、175 |
| B2 | `app/accounting.py:62–65,120–125` | 两轮均按 `event_id` 升序保留同一副本。迟到的较小 ID 会同步改变两张关联表，空 ID 不参与副本判定。 | 244、280、846 |
| B3 | `app/accounting.py:194–204` | 通过 `gateway_matches` 的唯一配对及相同非空请求 ID 才能更新未知或网关占位供应商。跨客户端和歧义记录保留原值。 | 314、333 |
| B4 | `app/accounting.py:205–214` | 仅向无金额的配对网关复制原生 `(cost, currency, cost_mode)`。保留已有金额和零值，重复重建结果一致。 | 351、368 |
| B5 | `app/main.py:81–90,101,162,393,492` | 每条 CommandCode 输入先减读写缓存并以零为下限。汇总、分组和套餐月用量共用此规则，原始事件和匹配签名口径保持独立。 | 386、393 |
| B6 | `app/adapters/opencode.py:48–55,69–71` | 无正金额时，仅配置内订阅或明确的 `coding-plan` 标识可记 `included`，其余初始为 `unknown`。正金额优先。 | 430、443 |
| B7 | `app/main.py:418–425,542–546` | 余额、额度、支出和网关账户快照在最新时间戳并列时取最大插入 ID，保留空币种分组。 | 501、512、524 |
| B8 | `app/main.py:39–43` | 纯日期上限在本地时区转换前补齐至 23:59:59.999999。显式时刻保持原有精度，次日零点排除。 | 580、597 |
| B9 | `app/adapters/dsh_pricing.py:35–38,67–81`，`app/adapters/dsh_sessions.py:77–83`，`app/adapters/astrbot.py:111–117`，`app/ingest.py:77–85` | 仅给已知 Flash 与 V4-Pro 型号套用内置价表。三个调用点均保留未知金额、空币种和未知模式。显式配置的价表仍可独立定价。 | 706、735、744 |
| B10 | `app/adapters/dsh_pricing.py:8–33,57–64` | 按北京时间和年份查表，覆盖 2026 和 2027，验证跨年、七个假期、相邻工作日及周末。 | 729、774、785 |

2027 年七段放假日期已按国务院办公厅 2026 年 11 月 5 日《国务院办公厅关于2027年部分节假日安排的通知》（国办发明电〔2026〕10号）核对。周末补班仍按项目既有周末非峰值口径处理。以后年度需按新通知维护，表外年份目前仅区分周末和工作日。

`static/dashboard.html:301–313,506–513,521–525,695` 按币种逐项显示金额。未知价格显示“未定价”，套餐显示“套餐内”，缺少口径的空集合显示“暂无金额”。仅有 USD 实报金额的 CommandCode 行显示 GOAT 估算额度。`tests/dashboard.test.js` 覆盖多币种、零值、微小金额和口径标签。

**已有数据的边界**　下次对账会重建关联并补齐符合条件的缺失网关成本。已有非空金额保持原值，含既往错误估算或此前继承的金额。旧 OpenCode 行需重新解析源文件才能更新初始分类。此次未执行历史重算、强制采集或生产迁移。

## 2. 已验证的保护行为

### 2.1 鉴权边界

- `USAGE_API_TOKEN=""` 且 `USAGE_HUB_ALLOW_UNAUTHENTICATED` 未放开时，`/v1/providers` 返回 503。
- 只有显式设置允许匿名后，空 token 的 `/v1/*` 才返回 200。
- 缺失、错误、大小写变化、双空格、前导空格、尾随空格和尾随 tab 的 Bearer 均返回 401；只有完整字符串 `Bearer exact-token` 返回 200。
- 配置 token 后，`/` 与 `/healthz` 仍无需凭据；匿名开关存在时，非空 token 的 `/v1/*` 仍执行 Bearer 校验。

### 2.2 账务、去重与原始记录

- `/v1/summary` 同时返回 `CNY=1.25`、`USD=2.5`、`EUR=3.75`；`cost=None` 行仍贡献 token 和 calls。
- 一个未知 calls 行与已知 calls=4、calls=0 行混合时，返回 `calls=null`、`known_calls=4`、`unknown_call_rows=1`，没有把未知量当成一次或零次。
- 基本场景中，匹配成功的原生日志、fork 副本、Fireworks billing 聚合行均不进入 `accounted_usage_events`，未匹配直连请求和 magpie 行仍计数；`/v1/events` 保留全部 5 条原始行。
- response_id 的唯一双向匹配可跨延迟和模型名变化；一个原生行对两个网关行、两个不同原生行对一个网关行时均不建立关联，全部原始行继续计数。

### 2.3 快照、时间与解析器

- 余额按 `(provider, currency, kind)` 取最新值，`NULL` 与 USD/CNY 不互相覆盖；同 provider 的 USD 旧值不会覆盖新值。
- Codex 已过 `resets_at` 的窗口在 API 中保持 `used_pct=0`、`remaining_pct=100`、`reset_at_ms=null`、`stale=true`；未过期窗口不受影响。
- 日期闭区间覆盖 00:00:00.000 和 23:59:59.999，排除次日 00:00:00.000；带 `Z` 与 `+08:00` 的同一时刻可精确匹配。
- 非法日期、不存在的日历日和反向区间返回 400；非法 `group_by`、越界事件 limit 返回 422；分页 newest-first 与 `next_offset` 正确。
- CommandCode、magpie 跳过损坏 JSONL 和非对象行；OpenCode 损坏 JSON、AstrBot 缺失文件/无表 SQLite 均安全返回空结果；空库 API 返回零汇总和空集合。
- DeepSeek V4-Pro 在 2026-09-14 12:00（北京时间）切换到 Flash 价表，峰谷按调用时刻另行判定。切换前一分钟和切换时刻分别命中 Pro 峰值价与 Flash 非峰值价。

## 3. B1–B10 修复前复现记录（2026-12-14）

- **B1** 同一行的 token 与 calls 正常返回，但 EUR 3.75 不出现在 `cost`；`/v1/summary` 能正确返回 EUR。
- **B2** 插入顺序让 `keeper` 先参与匹配，但按 event_id 排序后 `fork-copy` 成为去重 keeper；结果 `fork-copy` 与 `gateway` 同时进入计费视图。
- **B3** dsh 原生行与 commandcode 网关行因 agent 不同而未配对，但原生行的 `provider` 仍从 `unknown` 被改成 `deepseek`。
- **B4** 原生行含 USD 0.25，匹配后视图只保留无成本的 magpie 行，汇总 `cost={}`。
- **B5** `input=100`（已含 cache_read=30）、`output=20` 的总量返回 150，而预期为 120。
- **B6** `providerID=paid-provider-without-plan`、`cost=0` 的事件被标记为 `included`，无法与真正套餐用量区分。
- **B7** 同 provider/currency/kind/ts_ms 下，后插入 total=20 的记录被忽略，API 返回先插入的 total=10。
- **B8** `to=2026-06-15` 不包含当天 23:59:59.999 的事件。
- **B9** `deepseek-not-a-model` 的 100 万非峰值 input 返回 CNY 1.0，而非未定价。
- **B10** 2027-01-01 10:00（北京时间，周五）`is_peak()` 返回 `True`。

## 4. 离线验收记录

从工作区根目录运行，测试临时目录和测试进程主目录均隔离在 `usage-hub/.pytest_cache/` 下。禁用第三方 pytest 插件自动加载。

```console
$ python3 -m pytest usage-hub/tests/test_edge_cases.py -v
============================== 92 passed in 1.09s ==============================
$ python3 -m pytest usage-hub/tests -v
collecting ... collected 200 items
============================= 200 passed in 4.51s ==============================
$ sed -n '/^<script>$/,/^<\/script>$/p' usage-hub/static/dashboard.html | sed '1d;$d' | node --check
$ node --check usage-hub/tests/dashboard.test.js
$ node --test usage-hub/tests/dashboard.test.js
ℹ tests 2
ℹ suites 0
ℹ pass 2
ℹ fail 0
ℹ cancelled 0
ℹ skipped 0
ℹ todo 0
$ git -C usage-hub diff --check
```

Python 合计 200 passed、0 failed、0 xfailed、0 skipped。分项为 accounting 40、antigravity 10、auth 3、call_counts 14、edge_cases 92、magpie_accounts 3、parsers 38。两个 `node --check` 及 `git diff --check` 均退出 0。

## 5. 脱敏检查与建议拆分

扫描完整 `git diff` 与 `git ls-files --others --exclude-standard` 列出的全部未跟踪文件。初筛发现 README 和 CODEBASE 各有一处历史绑定地址，均已改为私有接口描述。复扫未发现个人绝对路径、私网地址、邮箱、真实 API 密钥、私钥或可用凭据。保留的回环地址、环境变量名和测试用 Bearer 字符串均已复核。检查范围不含被忽略文件或 Git 历史。

建议按下列顺序选择本次对应的改动块，每组带上相关测试。工作区起始已有 17 个已修改文件和 5 个未跟踪文件，原有无关改动另行审阅。未暂存、提交或推送。

1. `test: isolate dotenv during collection`，包含配置开关与测试初始化。
2. `fix(accounting): align fork keepers and settle unique matches`，包含 B2–B4。
3. `fix(api): preserve currencies and normalize usage boundaries`，包含 B1、B5、B7、B8。
4. `fix(pricing): distinguish subscriptions and unknown models`，包含 B6、B9、B10。
5. `fix(dashboard): render known amounts and unknown pricing`，包含看板和 Node 测试。
6. `docs: update accounting contracts and redact deployment details`，包含 README、架构、代码地图与审计记录。

## 6. 验收工作区快照

下列 Git 输出包含任务开始前的改动。`diff --stat` 仅统计已跟踪文件，`docs/reviews/` 下的未跟踪文件为 `2026-11-29-ai-review.md`。

```console
$ git -C usage-hub status -s
 M README.md
 M app/accounting.py
 M app/adapters/astrbot.py
 M app/adapters/codex_quota.py
 M app/adapters/dsh_ledger.py
 M app/adapters/dsh_pricing.py
 M app/adapters/dsh_sessions.py
 M app/adapters/magpie.py
 M app/adapters/magpie_quota.py
 M app/adapters/opencode.py
 M app/config.py
 M app/db.py
 M app/ingest.py
 M app/main.py
 M config/pricing.yaml
 M docs/ARCHITECTURE.md
 M static/dashboard.html
 M tests/test_accounting.py
 M tests/test_call_counts.py
 M tests/test_magpie_accounts.py
 M tests/test_parsers.py
?? docs/CODEBASE.md
?? docs/EDGE-CASE-AUDIT.md
?? docs/reviews/
?? tests/conftest.py
?? tests/dashboard.test.js
?? tests/test_auth.py
?? tests/test_edge_cases.py
$ git -C usage-hub diff --stat
 README.md                     | 180 ++++++++++++++++++++++++++++++------------
 app/accounting.py             |  93 +++++++++++++++++++++-
 app/adapters/astrbot.py       |   5 +-
 app/adapters/codex_quota.py   |  12 ++-
 app/adapters/dsh_ledger.py    |   2 +
 app/adapters/dsh_pricing.py   |  77 +++++++++---------
 app/adapters/dsh_sessions.py  |   7 +-
 app/adapters/magpie.py        |   3 +
 app/adapters/magpie_quota.py  |  17 +++-
 app/adapters/opencode.py      |   6 +-
 app/config.py                 |  19 ++++-
 app/db.py                     |  11 +++
 app/ingest.py                 | 140 ++++++++++++++++++++++++++++----
 app/main.py                   | 115 ++++++++++++++++-----------
 config/pricing.yaml           |  43 ++++++++--
 docs/ARCHITECTURE.md          | 169 +++++++++++++++++++++++----------------
 static/dashboard.html         |  26 +++---
 tests/test_accounting.py      | 180 +++++++++++++++++++++++++++++++++++++++++-
 tests/test_call_counts.py     |   1 +
 tests/test_magpie_accounts.py |   1 +
 tests/test_parsers.py         |  99 ++++++++++++++++++++++-
 21 files changed, 950 insertions(+), 256 deletions(-)
```
