# V0 配置清单

生产密钥仅放本地 .env 或 GitHub Actions Secrets，不写进聊天、Variables、日志或 Git。模板为 [.env.example](../.env.example)。

## 可选私有研究留存（不改变研究逻辑）

| 配置 | 含义 |
|---|---|
| `RESEARCH_ARCHIVE_ENABLED`（Variable） | 默认 true，保存研究记录。显式 false 停止采集，无法完成正常研究归档 |
| `COS_ARCHIVE_SECRET_ID` / `COS_ARCHIVE_SECRET_KEY`（Secrets） | 仅用于私有归档的腾讯云 CAM 子用户密钥 |
| `COS_ARCHIVE_REGION`（Variable） | 默认 `ap-shanghai`，须与专用桶地域一致 |
| `COS_ARCHIVE_BUCKET`（Variable） | 留空使用原邮件流程，填写带 APPID 的完整桶名启用[自动归档](PRIVATE_ARCHIVE.md) |
| `RESEARCH_ARCHIVE_DIR`（本地） | 专用私人目录，默认 `.private/research_archive`；云端固定映射该路径，不读取同名 Variable |

未配置 COS 时无需新增 Secret。未配置或研究包上传未确认时，普通 ZIP 通过 SMTP_TO 全部收件人留存，超过 EMAIL_MAX_ATTACHMENT_BYTES 时分片。核对收件人访问权限。审阅 ZIP 不进 GitHub 制品，Smoke 和信源检查不寄数据附件。个人反馈仍由离线 merge 管理，详见[研究记录](RESEARCH_ARCHIVE.md)。

本清单描述默认 paradigm/V0 路径，不要求把全部默认参数复制到 GitHub Variables。模型六项字段及云端投递所需 Secrets 配好即可；其余只有需要覆盖默认行为时才显式设置。`config.py` 中 legacy 的 Product Hunt、WeChat、QuantFilter、自建 Feed 参数仍有代码消费者，但不属于 V0 配置，不能把“当前路径不用”误写为全项目死代码。

## 配置放在哪里、怎样才生效

| 配置面 | 生效规则 |
|---|---|
| GitHub Variables / Secrets | 必须由 `.github/workflows/weekly-radar.yml` 显式注入；仅在设置页建名称不会自动成为进程环境变量 |
| 本地 `.env` | `config.py` 读取；显式进程环境优先于 `.env`；来源诊断脚本故意忽略 `.env` |
| Workflow inputs | `lookback_days`、`seed_arxiv_ids`、`reset_state` 等只对当前手动运行生效，不是 Repository Variables |
| 本地调度/自定义路径 | `SCHEDULE_*`、`PARADIGM_RUBRIC_PATH`、`FRONTIER_LANDSCAPE_PATH` 不在云端 Variables 映射中；GitHub cron 与默认仓库路径由工作流/代码管理 |
| 云端邮件策略 | 当前固定 QQ 465/SSL，正式运行 `EMAIL_PUSH_ENABLED/REQUIRED=true`；同名 Repository Variables 不会改变这个固定策略 |

共享的 `LLM_REQUEST_TIMEOUT_SECONDS` 与 `LLM_ENABLE_THINKING` 是请求策略，不是全局模型/Key。后者是 DashScope 协议默认值，不依赖模型名或地址，不保证任意厂商关闭思考；角色请求选项可覆盖。`FOLLOW_BUILDERS_ENABLED/FEED_URL`、`TAVILY_SOCIAL_MAX_RESULTS`、`PARADIGM_ALLOW_UPDATES` 与 `LOG_LEVEL` 已映射到云端，默认不需要建这些 Variables。

## 最小配置

- PIPELINE_MODE=paradigm。
- MAIN/SUB 分别配置能完成 Chat Completions / JSON 的模型 API，各自模型名、地址和 Key 对应；可以使用同一模型和同一 Key。
- 默认公开来源保持开启；至少 2 个一手发现通道可用是广度目标，也是默认 Smoke 输入门槛，不是正式 v5 交付的前提。OpenAlex 与 GitHub 推荐，但不是全部信源都必须配置/成功。
- 如需邮件，SMTP 配置完整；已有发信功能不需要重新设计。
- 自动续跑、X、未获批 Reddit 和未获批 Semantic Scholar 保持关闭。

## 模型可替换

本地两套独立字段（下列模型与地址只是示例，不是运行兜底）：

```env
SUB_AGENT_PROVIDER=dashscope
SUB_AGENT_MODEL=qwen3.8-flash
SUB_AGENT_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
SUB_AGENT_LLM_API_KEY=
SUB_AGENT_REQUEST_OPTIONS=
MAIN_AGENT_PROVIDER=dashscope
MAIN_AGENT_MODEL=qwen3.8-max
MAIN_AGENT_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
MAIN_AGENT_LLM_API_KEY=
MAIN_AGENT_REQUEST_OPTIONS=
LLM_REQUEST_TIMEOUT_SECONDS=180
LLM_ENABLE_THINKING=false
```

上面的 Qwen 是示例，不是准入要求。MAIN 与 SUB 可以使用不同厂商、不同模型、不同地址和不同 Key；各自独立，不继承全局、不互相借用、不猜测厂商默认模型。提供方字段是 API 服务商标签（阿里云为 dashscope），不是必须写模型开发商；地址填 SDK 接口根地址，不含 /chat/completions 路径或密钥。接口须支持 Chat Completions 和完整 JSON。本地 Ollama 也须显式填写本角色 provider/model/base_url，只有 Key 可以免填。

Actions 对应：

| 类型 | 名称 | 说明 |
|---|---|---|
| Variable | SUB_AGENT_PROVIDER | 必填，初筛 API 服务商 |
| Variable | SUB_AGENT_MODEL | 必填，初筛/机制提取模型 ID |
| Variable | SUB_AGENT_BASE_URL | 必填，初筛接口根地址 |
| Secret | SUB_AGENT_LLM_API_KEY | SUB 专用 Key，云端必填 |
| Variable | MAIN_AGENT_PROVIDER | 必填，深挖 API 服务商 |
| Variable | MAIN_AGENT_MODEL | 必填，综合判断/人物/写作模型 ID |
| Variable | MAIN_AGENT_BASE_URL | 必填，深挖接口根地址 |
| Secret | MAIN_AGENT_LLM_API_KEY | MAIN 专用 Key，云端必填 |

设置路径：仓库 Settings → Secrets and variables → Actions。六个模型字段放 Variables → Repository variables；两个 Key 放 Secrets → Repository secrets。正式/Smoke 与单路线工作流均读取这两套配置；任一角色缺失时在调用模型前明确失败。source_check_only 不调用模型，因此不要求模型配置。

换某层模型时只改该层三项 Variables 和对应 Secret，另一层不受影响。不再读取旧 LLM_PROVIDER、LLM_MODEL、LLM_BASE_URL、LLM_API_KEY、DASHSCOPE_API_KEY、SUB_AGENT_API_KEY、MAIN_AGENT_API_KEY。部署前先配置两组新 Key 再删除旧项；GitHub 无法读回已有 Secret，须在 Secrets 页面重新填入，不把 Key 发到聊天。迁移可以先在两项 Secret 填同一个现有 Key，不必申请新 Key。信源 Key 不需要重置。

Doctor 核对配置完整、URL 格式、请求选项结构，不限定模型 ID。Smoke 验证真实连接和响应；同 provider/model/url/Key/请求选项才共用检查。`PROVIDER=dashscope` 明确选择百炼兼容协议，即使换模型或 workspace 地址也应用配置；其他标签默认标准 Chat Completions，不根据模型名前缀猜 Qwen 参数。该协议默认显式非思考、总输出限制，仍须 Smoke 核验提供方真正支持的能力。

可选 Variables：`SUB_AGENT_REQUEST_OPTIONS` / `MAIN_AGENT_REQUEST_OPTIONS`，空值跟随提供方协议。JSON 只接受 `output_limit`（`max_tokens` 或 `max_completion_tokens`）、`extra_body` 对象、`omit_parameters` 数组（仅 `temperature` / `response_format`）。额外请求体整体替换默认值，不能包含模型/输出上限/凭据。举例：

```json
{"output_limit":"max_completion_tokens","extra_body":{"enable_thinking":false},"omit_parameters":[]}
```

旧模型不支持思考参数时可用 `{"output_limit":"max_tokens","extra_body":{}}`；不接受 temperature 或 JSON mode 的兼容接口可配置 `omit_parameters`，但完整 JSON/业务字段与非长度异常闸门仍保留。`finish_reason=length` 不直接拒绝完整有效回答；不可读内容携带原草稿作有界补全，输出上限不自动增加，仍未闭合则只保留该对象待办。修改选项会使对应模型缓存失效；设置这些 Variables 后不用修改代码。非兼容的原生 API 不能仅靠换 URL 接入；不要把密钥放这些 JSON 中。

DeepSeek 官方兼容接口默认启用思考、强度为 high。当前 MAIN 按用户要求关闭思考，将 **Repository Variable `MAIN_AGENT_REQUEST_OPTIONS`** 显式设为：

```json
{"extra_body":{"thinking":{"type":"disabled"}}}
```

此配置只关闭 MAIN 的思考；SUB 的阿里云配置不变，不修改 Key 或提高输出上限。旧的 `reasoning_effort=low` 只是强度档位，不是 CoT Token 硬限额；关闭时移除它，不另外发送非思考模式不需要的 effort 字段。共享 `LLM_ENABLE_THINKING=false` 只控制 DashScope 协议，不会关闭其他服务的默认思考。未来更换厂商时按新接口协议调整本角色 REQUEST_OPTIONS，不能沿用不兼容参数；实际正文、结束原因与用量仍需验收。接口见 [DeepSeek 官方思考模式文档](https://api-docs.deepseek.com/guides/thinking_mode/)。

Run 39209247579 的 MAIN 选项为空，60 次综合全部 `finish_reason=length`，57 次正文为空，思考用了 332,458 / 335,993 个完成 Token。这是模型模式与当前输出预算不匹配，不是最终 Rubric 认为所有技术不成立。控制强度后先做代表性小样本验收，不能据配置保存或 64-Token 的连接探针保证完整研究正常，也不通过无限提高输出上限来掩盖问题。

独立 one-route-acceptance.yml 默认 3 天、单材料/单路线、两层合计 20 元内；价格由 `price_contracts` 两角色 JSON 输入，不是代码中的模型/日期白名单。输入 arxiv_id 或 primary_url 二选一，核对原始发布时间；`models_only=true` 则不选原点，只各验一次模型。初筛使用 SUB，深挖/人物/写作使用 MAIN，两个实际接口分别匹配当日核验价格、输出契约，共享一个费用账本；未知用量停止。单路线 `identity_requests=0–8` 显式控制 OpenAlex 身份查询；其他收费平台和邮件不注入。价格契约不是生产模型限制，见 [单路线说明](ONE_ROUTE_ACCEPTANCE.md)。

## 研究量与取材

| Variable | 默认 | 语义 |
|---|---:|---|
| SOURCING_LOOKBACK_DAYS | 7 | 普通发现与本期发布窗口；Actions 手动用 lookback_days |
| PARADIGM_RECALL_OVERLAP_DAYS | 14 | 正式报告、重点研究者、官方入口回补 |
| PARADIGM_BOOTSTRAP_LOOKBACK_DAYS | 14 | 冷启动也保持有界，不引入 60 天积压 |
| PARADIGM_RESEARCH_ORIGIN_LIMIT | 48 | 工作查询、摘要对照补查与正式研究的软基准。高优工作按证据扩容，非费用上限；显式安全限额、时间及提供方保护独立生效 |
| PARADIGM_RESEARCH_REFRESH_LIMIT | 4 | 无当前事件的后台历史轮询数，含旧 pending，0–50；0 只关闭轮询，不关闭当前传播事件召回 |
| PARADIGM_MIN_PRIMARY_SOURCES | 2 | 一手发现通道广度目标，1–9；正式 v5 仅作诊断，Smoke 仍作入口验收门槛 |
| PARADIGM_SOURCE_QUERY_LIMIT | 100 | arXiv 翻页目标。常规传输页大小 min(2 × 目标, 500)，已取整页纳入，显式发现安全限额除外 |
| PARADIGM_SOURCE_PAGE_LIMIT | 2 | OpenAlex/OpenReview/已支持官方目录每查询分页上限，1–20；到限不是穷尽成功 |
| PARADIGM_OFFICIAL_DETAIL_LIMIT | 6 | 每官方入口本进程新增详情上限，1–100 |

这些是研究排期和正常取材边界，不是技术淘汰，不声称全量完成。已有 GitHub Variables 会覆盖默认；显式 30/60 天不是废弃配置，会继续增加高信号回补范围。有效回补窗口不小于普通窗口，冷启动不小于回补窗口。若希望使用 14 天起点，再明确改值或删除相应覆盖，不在清理时静默改研究范围。

以下额外熔断默认仍为 0：PARADIGM_DISCOVERY_SAFETY_LIMIT、PARADIGM_ANALYSIS_SAFETY_LIMIT、PARADIGM_REPORT_SAFETY_LIMIT、PARADIGM_REFRESH_SAFETY_LIMIT。熔断/超时/未选不写成 Rubric 淘汰。全部合格候选进入深挖队列，不配置 Top-K；旧 PARADIGM_RESEARCH_DEEP_LIMIT / PARADIGM_DEEP_SAFETY_LIMIT 不生效。v5 不以全部尝试/成功作为交付前提，预算/依赖待办如实留存，不扣住已完成正文。没有新增开关。PARADIGM_MIN_PRIMARY_SOURCES=2 现在是通道广度健康目标，不再作为交付否决票；费用保护仍限制新增调用，不限制成果发表。

PARADIGM_RUBRIC_PATH、FRONTIER_LANDSCAPE_PATH 默认留空使用仓库量表/地图。PARADIGM_MIN_SUBSTANTIVE_DISCUSSIONS=2、PARADIGM_MIN_SECONDARY_ENGAGEMENT=50 是客观承接辅助边界，不是模型主观分。PARADIGM_ALLOW_UPDATES=true，相同证据签名不重复交付。

当前技术准入只使用技术题分数；发布者、独立验证、传播和多原点承接按辅助事实留档，不再凭未知机构/低声量否决。无需新增开关或 Key。当前事件可唤醒超出 7 天的旧技术；索引只提供复核线索，已核验帖子/转发与独立复现分开记录。7 天限制事件日期，不限制原技术年龄；已有传播 API 均失败也允许基于可用一手材料做技术判断，失败回执仍为未知。

## 信源与增强

| 配置 | 默认/要求 |
|---|---|
| OPENALEX_API_KEY（Secret） | 推荐；论文与人物身份增强，未配置降级，不匿名补查 |
| OPENREVIEW_VENUES | 可选会议 group ID；按年份核对，不能填网页 URL |
| RESEARCH_FEED_URLS | 可选官方 RSS/Atom；不能填普通 HTML 首页 |
| RESEARCH_WATCHLIST_MODE | merge；自定义追加，replace 才替换内置目录 |
| PRIORITY_RESEARCH_PAGES | 留空用内置名单，添加不等于发布者背书 |
| PRIORITY_RESEARCH_LINK_SAFETY_LIMIT | 0；非零是官方详情额外熔断，仍受 V0 详情上限 |
| PRIORITY_RESEARCH_CONCURRENCY | 6，范围 1–12 |
| PRIORITY_BIBLIOGRAPHY_RESOLUTION_ENABLED | false；NYU 等无 ID 引用只有开启才搜索身份 |
| PRIORITY_BIBLIOGRAPHY_REQUEST_LIMIT | 8，范围 1–100，每进程，不是月度额度 |
| ESTABLISHED_RESEARCH_ORGANIZATIONS / MONITORED_RESEARCH_ORGANIZATIONS / PRIORITY_RESEARCHERS | 留空用内置；不要填整所大学/歧义裸词 |
| LESSWRONG_SOURCE_ENABLED / ALIGNMENT_FORUM_SOURCE_ENABLED / KOL_SOURCE_ENABLED | true，公开 RSS，无 Key |
| LESSWRONG_KARMA_THRESHOLD | 30，只是入选下限，不是精确 karma |
| KOL_CUSTOM_FEED_URLS | 可选，自定义无核验身份默认二次解读 |
| FOLLOW_BUILDERS_ENABLED / FOLLOW_BUILDERS_FEED_URL | true / 模板公开地址；不需要本地子模块 |
| GITHUB_TOKEN | Actions 自动注入 github.token，不另建同名 Secret |
| KOL_X_SOURCE_ENABLED / TWITTER_BEARER_TOKEN | false / 空；无免费 Token 不需要开启 |
| TWITTER_WATCH_ACCOUNTS | 留空用目录，不假称覆盖所有即时发言 |
| SEMANTIC_SCHOLAR_ENABLED / SEMANTIC_SCHOLAR_API_KEY | false / 空；获批后才开启，不匿名请求 |
| REDDIT_API_ACCESS_APPROVED | false；获得符合用途的批准后再开启 |
| REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET / REDDIT_USER_AGENT | 获批后的 OAuth 配置，Secret 不放 Variables |

正常 HTTP/API/RSS 抓取，不使用 Computer Use。反爬和单入口访问失败保留审计，不拖住健康路线。无标识书目不进入技术证据，未解析不等于没有论文，也不否决其他原点。

参考起步 Feed：Google Research、BAIR、OpenAI RSS 可按实际情况配置。合法空 Feed、登录 HTML、错误 XML 和解析不到文章必须区分；不要仅由 200 判定成功。

Tavily 可选配置：

```env
TAVILY_API_KEY=
TAVILY_SOCIAL_SEARCH_ENABLED=true
TAVILY_SOCIAL_SEARCH_DOMAINS=x.com,twitter.com,reddit.com,xiaohongshu.com
TAVILY_SOCIAL_MAX_RESULTS=12
TAVILY_DISCOVERY_DOMAINS=
TAVILY_REQUEST_SAFETY_LIMIT=0
TAVILY_MONTHLY_CREDIT_LIMIT=1000
```

正式组合检索由 TAVILY_DISCOVERY_DOMAINS 控制，留空全网索引；SOCIAL_SEARCH_DOMAINS 供 Smoke。结果不是平台全量或独立承接，也没有可用来推断声量的互动数字。

查询按真实原点题名及 ID/作者绑定，不需要新增检索配置；泛关键词同名结果不再进入当前工作证据。旧索引中关联未确认的材料保留原记录与输入版本，只作未展开账本，不能作为负判断或承接。原点选材与贡献判定同样无需新增 Variables/Secret；改变的是运行规则，不是接口鉴权。

`TAVILY_REQUEST_SAFETY_LIMIT` 是有效的可选次数保护，不是深挖条数。所有选定合格候选进入深挖队列并尽力逐条尝试；未执行或未完成仍留真实待办，不阻断其他合格路线。到限后保留 Tavily 缺口，已有其他健康通道时继续。正常全候选搜索可使用 `0`，但不得顺带关闭月度保护。线上当前值以仓库设置与实际 run 为准，保存配置不等于搜索复验。

月度保护先核验实际 UTC 账户用量，再在 SQLite 原子预留，未知请求扣费不退款并停止该提供方后续搜索。0 明确关闭月度保护，不表示免费；账本不能锁住其他客户端，提供方 PAYG/硬限额仍需所有者控制。新 V0 epoch 的首个用量观察读取实际账户使用量，不把清库当作供应商额度清零。

独立 NYU/Tavily 验收的 included-only 费用保护更严格；它失败不等于生产 Key 无效。额外接口验收仍须当次明确授权，历史授权不是自动复验或充值许可。见 [Key 指南](SOURCE_API_KEY_VERIFICATION.md)。

## 超时、并发与自动续跑

| Variable | 默认 |
|---|---:|
| LLM_REQUEST_TIMEOUT_SECONDS | 180 |
| SMOKE_CHECK_TIMEOUT_SECONDS | 30 |
| PARADIGM_RUN_BUDGET_SECONDS | 3600 |
| PARADIGM_STAGE_RESERVE_SECONDS | 1200 |
| PARADIGM_DISCOVERY_SOURCE_TIMEOUT_SECONDS | 600 |
| PARADIGM_REPORT_TIMEOUT_SECONDS | 1200 |
| PARADIGM_REPORT_REQUEST_TIMEOUT_SECONDS | 360 |
| PARADIGM_REPORT_ROUTE_CONCURRENCY | 2 |
| PARADIGM_REPORT_MAX_RENDER_ATTEMPTS | 3 |
| PARADIGM_ANALYSIS_BATCH_SIZE / PARADIGM_ORIGIN_PREFILTER_BATCH_SIZE | 6 / 24（队列粒度，资格请求按输出容量再拆到最多 8 条） |
| PARADIGM_ORIGIN_PREFILTER_ENABLED | true；论文/官方文章/原创思想/原生实现均保守预筛，正式报告另走机制索引 |
| PARADIGM_TECHNICAL_REPORT_MECHANISM_SLICE | 2 |
| PARADIGM_DEEP_BATCH_SIZE / PARADIGM_DEEP_CONCURRENCY | 1 / 2 |
| PARADIGM_RESEARCHER_PROFILE_LIMIT / PARADIGM_KEY_RESEARCHER_LIMIT | 6 / 3 |
| PARADIGM_PRIORITY_AUTHOR_SWEEP_ENABLED | true |
| PARADIGM_DIRECTION_SIGNALS_ENABLED | true；免费媒体/公开招聘/arXiv方向背景，独立于技术资格；不需要Key，入口失败不阻断交付 |
| PARADIGM_RESEARCH_FOCUS_ENABLED | 正式 Workflow 固定 true；本地可关闭作对照。查询与深挖复用，观察不是技术淘汰 |
| PARADIGM_PAPER_AUTHOR_GATE_ENABLED | 正式及单路线 Workflow 固定 true；仅本地离线对照可关。论文、组织、博客和论坛按来源类型核验，不需要新 Key |
| PARADIGM_AUTO_RESUME_ENABLED | false |
| PARADIGM_AUTO_RESUME_MAX_RUNS / TOTAL_BUDGET_SECONDS / MAX_TOKENS | 4 / 14400 / 4000000 |

最后一行分别为 PARADIGM_AUTO_RESUME_MAX_RUNS、PARADIGM_AUTO_RESUME_TOTAL_BUDGET_SECONDS、PARADIGM_AUTO_RESUME_MAX_TOKENS。开启后也只处理健康状态上传后的同批纯预算延期；执行、覆盖故障和未知用量不自动扩大支出。tokens 是轮间停止线，不是人民币单轮硬费用上限。

方向背景来源与中文术语位于`taxonomy/direction_channels.json`，继承既有技术覆盖地图并保留独立版本。默认每进程免费Feed/岗位各读一次，arXiv最多8个实际匹配主题、每主题最多300条元数据、每次附加阶段45秒；仅完整队列可比较增减。它们约束提供方请求，不截断技术深挖名单。工作流已映射同名Variable，留空按默认true，不必新建配置；无需猎聘/BOSS Cookie或个人授权Token。国内招聘官方授权路径及未启用原因见[信源验收](FREE_DIRECTION_SOURCES.md)。

同窗续跑保持选定计划。正常跨周运行归档旧未交付研究计划，待投递 outbox 仍优先恢复。v5 的交付成功不要求 pending 清零或全部已尝试；未建 outbox 的 v3/v4 计划保留原窗口和任务升级，历史冻结 outbox 保留原契约。无须重置数据库或更改模型/API Key。

## 邮件与验收

```env
EMAIL_PUSH_ENABLED=true
EMAIL_PUSH_REQUIRED=true
EMAIL_MAX_ATTACHMENT_BYTES=10000000
SMTP_HOST=smtp.qq.com
SMTP_PORT=465
SMTP_USERNAME=
SMTP_PASSWORD=
SMTP_FROM=
SMTP_TO=
SMTP_USE_SSL=true
SMTP_USE_STARTTLS=false
```

应用密码/SMTP 授权码不是登录密码；SSL 与 STARTTLS 不得同时开启。Actions 默认 QQ SSL，SMTP_USERNAME/PASSWORD/TO 为 Secrets。发送失败不提前登记签名，已完成研究和合规报告保留。

本地默认 SCHEDULE_DAY_OF_WEEK=mon、SCHEDULE_HOUR=8、SCHEDULE_MINUTE=0、SCHEDULE_TIMEZONE=Asia/Shanghai。它们不改变 GitHub cron；云端按 Workflow 的 schedule 每周一 08:00 运行，修改须部署到默认分支。已有本地 .env 显式值不会自动改写；如使用本地调度，需自行同步。只选一种调度，避免本机/云端重复。

先零网络 Doctor 与离线门，再在获得授权后做 Smoke/正式运行。source_check_only 仅诊断输入，不测模型/SMTP。逐入口缺口不要求全部修完才能正式研究；--v0-readiness 只表示有足够有界输入能力样本，不证明生产 V0。正式验收检查实际研究、报告、邮件、状态和去重，不能只看 Actions 绿色。

云端 V0 使用 schema v10 与独立状态 epoch，第一次不恢复旧失败队列；后续恢复健康 V0 快照。见 [云端指南](CLOUD_AUTOMATION.md)。

## 冗余与废弃配置清理

| 名称/类型 | 状态与处理 |
|---|---|
| LLM_PROVIDER / LLM_MODEL / LLM_BASE_URL / LLM_API_KEY / DASHSCOPE_API_KEY / 旧角色 API_KEY | 已退出运行契约，使用两套角色配置后删除，不启用别名回退 |
| TAVILY_MAX_REQUESTS_PER_RUN | 已废弃且不被工作流消费；按本库单进程调用语义迁到 TAVILY_REQUEST_SAFETY_LIMIT，再删除旧名称 |
| PRIORITY_RESEARCH_MAX_LINKS_PER_PAGE | 已废弃，不是 PARADIGM_OFFICIAL_DETAIL_LIMIT 的同义项；删除它不改变当前默认每入口 6 条详情，不自动套用旧值 |
| 手动建的 GITHUB_TOKEN Secret | 工作流自动注入 github.token；本地独立 Token 可以需要，但云端同名 Repository Secret 不需要 |
| 额外 SAFETY_LIMIT、并发/批次、冷启动/回补、不同搜索域名 | 仍有实际消费者，语义不同，不当作重复配置删除；通常使用默认即可 |
| legacy / 本地专用参数 | 默认云端不消费，不需要为 V0 建 Variables；保留后端兼容能力，不删除历史证据或用户本地配置 |

历史上 2026-10-14 将旧 Tavily 12 次限制迁到现行名称；2026-10-15 已改为 0，月度保护仍为默认 1000。旧目录值 4 不映射到不同语义的新详情参数；有效 30 天回补保留。线上未发现旧全局模型、深挖上限或归档 Secret 残留，不轮换或读回现有 Secrets。配置检查不证明提供方实际连通性或研究质量。

## 受力分析后台交付

`FORCE_SITE_URL` 使用仓库 Variable，`FORCE_SITE_INGEST_TOKEN` 使用专用于后台接收接口的仓库 Secret。主周任务和独立 `force-handoff.yml` 均显式映射这两项。上游任务仅复用既有原报告、冻结结构记录和运行审计，不增加模型、搜索或邮件调用。部署及验收见[后台交付](FORCE_PROJECT_HANDOFF.md)。
