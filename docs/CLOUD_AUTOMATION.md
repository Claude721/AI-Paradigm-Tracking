# GitHub 云端运行与 V0 验收

## 默认工作流

weekly-radar.yml 每周一 08:00（Asia/Shanghai）运行（`cron: "0 8 * * 1"`、`timezone: "Asia/Shanghai"`），Ubuntu / Python 3.12，作业上限 120 分钟。研究 3600 秒、报告 1200 秒，主程序最多 85 分钟，其余时间用于依赖、离线门、状态恢复、邮件和制品上传。研究费用上限不变。本机不用开机。正常启动后预计 10:00 前完成，但 GitHub 调度/排队可能延迟，不能承诺精确送达时间；调度修改须部署到默认分支才生效，不因修改代码自动补跑。

定时触发会调用已配置模型及邮件；人工测试仍需用户授权。代码修复和上传本身不是新增付费测试/发信授权。

## 手动选项

| Input | 作用 |
|---|---|
| smoke_only=true | 模型最小 JSON、公开/OpenAlex/GitHub 输入能力；不调用 Tavily/X/Reddit/Semantic Scholar、SMTP，不发信或恢复生产状态 |
| source_check_only=true | 优先于 Smoke；逐入口 HTTP/生产解析/临时 SQLite 检查，无模型/SMTP/生产状态 |
| source_platform_checks=false | 默认不测付费/需批准平台；显式开启才做已启用平台的最小有界请求 |
| reset_state=false | 恢复 V0 状态。找不到可信快照时停止，首次部署或获准从空库重建才手动设置 true |
| lookback_days | 正式普通窗口支持 3/7/30/60/90 天；3 天仍是会调用研究模型及邮件的正式运行，不是低费用保证 |
| seed_arxiv_ids | 临时材料可见性，不提高技术准入 |
| resume_campaign_id | 严格恢复指定原计划，必须关闭 Smoke 且不重置 |

正式运行需 smoke_only=false、source_check_only=false。不必等待所有官网检查全绿。

云端 smoke_only=true：每个独立模型配置最多一次请求、输出上限 64 tokens、验证完整 JSON；相同模型/地址/Key 去重，SDK 不自动重试。输出停止原因为 length 但完整返回 `{"ok":true}` 时可通过，不因预算停止单独否决；半个 JSON 或空正文仍不通过。原点召回能力门槛沿用 PARADIGM_MIN_PRIMARY_SOURCES（默认 2 类），其他入口失败留诊断，不要求全绿；模型鉴权、JSON 契约或有效输入不足仍失败。JSON 制品保留实际输入/输出/总 tokens，缺用量标 unknown，不能算费用为零。Smoke 不是正式判断或写作质量验收；不会自动串联 3 天研究。

## 模型、信源与邮件配置

Settings → Secrets and variables → Actions：

- MAIN/SUB 独立的六项 Repository Variables 必填：SUB_AGENT_PROVIDER、SUB_AGENT_MODEL、SUB_AGENT_BASE_URL；MAIN_AGENT_PROVIDER、MAIN_AGENT_MODEL、MAIN_AGENT_BASE_URL。正式/Smoke 与单路线工作流读取同一套双层配置，无全局继承、跨角色借用或硬编码兜底。纯信源检查不要求模型配置。
- 两项独立 Secret：SUB_AGENT_LLM_API_KEY、MAIN_AGENT_LLM_API_KEY；可以先填同一个现有 Key，但不能放 Variables。任一角色缺项在调用模型前明确失败。
- 旧全局模型 Variables 及 DASHSCOPE_API_KEY / LLM_API_KEY / SUB_AGENT_API_KEY / MAIN_AGENT_API_KEY 不再读取；先配置新 Secret 再删旧项。GitHub 不提供旧值读回，不在聊天或日志中迁移明文。
- 换某层提供方只修改该层三项 Variables 与对应 Secret，无需改代码，不限 Qwen。地址填兼容 API 根地址，不是 /chat/completions 完整路径。
- 可选 SUB_AGENT_REQUEST_OPTIONS / MAIN_AGENT_REQUEST_OPTIONS 已映射到正式、Smoke 与独立样本。协议默认按 PROVIDER 选择，不绑定模型 ID/固定地址；特殊兼容接口以 JSON 配置输出参数、extra_body 和省略参数，见配置清单。修改后模型缓存失效，不恢复旧参数结果。
- 当前 MAIN 使用 DeepSeek 时，关闭思考的 Repository Variable 值为 `MAIN_AGENT_REQUEST_OPTIONS={"extra_body":{"thinking":{"type":"disabled"}}}`；不要只设共享 `LLM_ENABLE_THINKING=false` 或继续使用 low。此项不改 SUB、不改 Key、不提高 Token 上限；修改 Variable 不会自动触发研究，实际效果在下一次授权运行的审计中验证。
- 推荐 OPENALEX_API_KEY；GITHUB_TOKEN 自动取 github.token，不另建同名 Secret。
- SMTP_USERNAME、SMTP_PASSWORD、SMTP_TO Secrets；现有 QQ SSL 发送路径不变。
- X、未批准 Reddit、未批准 Semantic Scholar 保持关闭，不为 V0 新增付费平台。
- 参数与范围详见 [配置清单](CONFIGURATION_CHECKLIST.md)。已有 30/60 天回补仍是有效覆盖，不在清理时静默缩到 14 天；只有所有者明确选择使用默认时才改值/删除。自动预算续跑保持 false。
- 正式周报和单路线验收默认映射 `PARADIGM_PAPER_AUTHOR_GATE_ENABLED=true`；缺少论文关键作者凭据时不发起技术模型请求。源检查、纯模型Smoke、报告续投及交付状态恢复不增加人物抓取；审计单独记录作者取材状态，不改邮件确认语义。
- Variables 只在工作流显式映射时生效；不必把全部默认值建成 Repository Variables。FOLLOW_BUILDERS_ENABLED/FEED_URL、TAVILY_SOCIAL_MAX_RESULTS、PARADIGM_ALLOW_UPDATES、LOG_LEVEL 支持按需覆盖。旧 TAVILY_MAX_REQUESTS_PER_RUN 使用现行 TAVILY_REQUEST_SAFETY_LIMIT；旧 PRIORITY_RESEARCH_MAX_LINKS_PER_PAGE 不再消费，不能当新详情参数的别名。
- SOURCING_LOOKBACK_DAYS 与 PARADIGM_SEED_ARXIV_IDS 来自手动 inputs；SCHEDULE_* 仅本地调度/日期，不修改云端 cron。当前 QQ 邮件策略、PIPELINE_MODE=paradigm 固定，不读取同名 Repository Variables。

## V0 状态 epoch

当前 schema v10 增加 superseded 研究计划与范围交付凭据，保留此前检查点、outbox 和 credit 数据结构。

云端只恢复本仓库默认分支未过期的 `paradigm-radar-v0-state-<run_id>`。重跑时状态、报告、审计制品均加 `-attempt-N` 后缀，保留前一次结果。跨页按状态制品创建时间排序，核对 GitHub 摘要、运行编号、重跑序号和提交。新快照另存数据库 SHA-256、源码指纹和回放清单，迁移前复核数据库摘要及关键表计数。

每次运行后以不可变 run_id 快照保存。下载副本先执行 quick_check、schema/领域对象/任务/额度/链接契约，再覆盖工作库；较新快照损坏可回退较早健康 V0 快照。下载中断或磁盘故障直接停止，避免用旧状态覆盖新进度。找不到可用快照时先排查过期、权限和存储，再判断是否需要显式重建。

新交付的正文随 SQLite 的 `report_outbox` 滚动保留。旧记录缺正文时，在主程序结束后按同一运行、重跑序号和代码版本配对状态、审计与报告。只有确认邮件成功、交付键与文件名匹配并通过制品摘要校验才回填，绝不按日期猜测。每次最多用 100 秒启动回填查询，步骤总上限 3 分钟，未补齐的记录下轮重试。核对 `state-meta.json` 中 `replay_inventory.delivered` 与 `retained_bodies` 的差值，再用 `scripts/replay_agenda.py --verify` 查看每批正文长度和 SHA-256。制品保留 90 天，长期回放还需定期备份滚动快照和单独寄送的审阅数据。

### 正式邮件成功但快照未保存

分别检查 `pipeline_result.json` 的 `email_sent`、`review-mail-receipt.json` 的 `smtp_accepted` 与 `upload_state` 的结果。收到两份邮件的 SMTP 回执仍可能缺少本次研究状态。不要直接重跑已投递的批次。

当主程序已执行且正常状态未上传，Runner 会尝试通过 SQLite 在线备份保存 `paradigm-radar-rescue-<run_id>-attempt-<N>`，保留 90 天。隔离包只含业务数据库和 `rescue.json`，不上传邮件专用审阅数据。它不能被自动恢复或触发续跑，任务保持失败。人工排查时先比对 GitHub 制品和库文件的 SHA-256，在独立副本执行迁移及领域校验。Runner 硬取消、磁盘或制品服务不可用时仍可能丢失本轮快照。

正常恢复时，若上一份可信快照之后只有同次运行的审计和报告，程序会核对两个制品的摘要、代码版本、成功投递、报告名和完整路线列表，按日期和路线签名复算交付键。能完全匹配的周报原稿、来源和签名保存在 `radar_meta` 的 `delivery-receipt:*` 记录里，只拦截同路线同签名的重复发表。回执不补造研究队列、额度、人物或技术判断，无法据此重建完整回放。新版本或其他路线继续按原技术与时效规则审查。

本次失败状态不必清空：Technical Report 旧类型和完成回执在实际恢复时复核，保持机制 ID、健康兄弟判断、交付历史和 credit 账本。无效类型不得静默改成 other，未知类型在原有机制请求内重判；不会仅为迁移追加索引请求。修复后的首轮因研究规则更新可能需要复核相关综合，不能用旧成功标记跳过。

v5 续投开始和渲染结束时，逐条核对已完成的任务回执、来源版本和持久化研究结论。发生变更的路线从本次交付中排除，其他路线沿用核验过的草稿。若全部排除，交付运行回执。恢复过程中不重新执行模型研究，重封后再次发生变更时停止确认并保留待交付任务。

恢复合规 outbox 时优先完成投递。正式邮件必须由 SMTP 接受全部收件人才确认，部分拒收保留待投递。部分接受或确认前进程硬退出时，部分收件人可能再次收到同一 Message-ID 的邮件。续投成功且状态上传成功后，单独排队本周研究。报告制品上传故障不再阻止这次排队。

### 显式清空线上状态

2026-10-29 按所有者明确要求，先核对无运行中/排队任务，再删除 26 份历史研究状态快照（12 份 V0、14 份旧版）和 2 个 Python/pip 依赖缓存；复查两类剩余均为 0。其余 68 个报告、审计、样本和离线验收制品保留，Git 历史、Secrets/Variables、SMTP 设置、本地私有审阅档案和人工反馈未改。这里只清理 GitHub 存储，不清理提供方模型前缀缓存，也不重置任何供应商额度。

最新 V0 `40632085461` 与旧版 `37899070924` 两份完整状态已下载到本机 `.private/cloud-cleanup-20261029/`，核对 GitHub SHA256、ZIP CRC 及 SQLite quick_check=ok；本地清单记录精确删除 ID 和回执。备份不进 Git、不上传其他服务。已删除快照无法从 GitHub 直接找回；这两份备份可人工恢复对应时点，不承诺恢复所有更早快照的独有内容。

这次清理后的首个正式任务从空库建立新计划，旧模型缓存、失败队列、去重与投递签名不再沿用，可能重新研究或交付旧窗口内材料。后续运行已重新产生V0状态，不能再据本节历史说明假设线上无快照；正常使用`reset_state=false`。已配置的回补/冷启动窗口仍生效，清理没有缩短范围、放宽Rubric或开启自动续跑。Tavily月度保护仍先查询当前实际账户用量，未知时停止该提供方搜索，不能把清库当额度归零。依赖缓存自动重建，不属于研究事实。

清理和推送本身不启动正式研究或邮件；push 只自动运行无生产密钥、无模型/SMTP 的离线 CI。上述是一次授权维护，不将清库变成常规报错处理方式。

## 研究与交付

`PARADIGM_DIRECTION_SIGNALS_ENABLED`已映射为可选Variable、默认true。增强阶段共享免费方向背景，公开Feed/岗位不带认证信息，arXiv延续正常限速与熔断；网络/解析/上限中断记未知，不变成技术否定或全局失败。候选JSON保留来源状态、原点版本绑定、截止日与样本ID；不保存简历/求职者信息、完整新闻或岗位描述。报告仅允许当前来源绑定的背景URL，旧续投保留当时as_of日期。SMTP/调度/研究完成凭据不变，不需要清库。离线发布门显式关闭该联网增强；真实信源检查用`scripts/check_direction_signals.py`单独执行，不调用模型或邮件。详见[免费方向信源](FREE_DIRECTION_SOURCES.md)。

`PARADIGM_RESEARCH_FOCUS_ENABLED`也显式映射、默认true。同次便宜SUB资格请求补收益对照，工作查询在有界取材范围内前移，与深挖共享来源/窗口/配置绑定的缓存，不新增选材模型或重复购买成功查询；既有Tavily额度保护不变。无信号留观察，选材异常另记pending/failed，不作技术否定或深挖完成。审计`research_focus`记录research/watch/pending，旧待办记录`candidate_focus_watch_count`及`candidate_focus_failure_count`；单条CAS冲突不得扣住其他交付、不得覆盖新快照，真实存储故障仍停止。发布门基线关闭新策略，组合回归显式同时开启选材及免费背景，并通过MockTransport验证实际HTTP路径和恢复；不调用真实网络。没有新增Key、调度或邮件必需项。

传播与发布者名气为软约束：技术合格路线不因没有知名作者、KOL 转发或二次讨论而被否决。当前 Rubric 只用技术题决定资格；普通分享/互动、独立复现/采用分别留档。即使全部补充传播查询失败，也允许基于可用一手材料继续技术研究，回执仍为失败/未知，不伪造零讨论。

历史更新不再总限 4 条：PARADIGM_RESEARCH_REFRESH_LIMIT=4 只约束无当前事件的后台轮询，0 仅关闭轮询。当前传播事件匹配的旧路线另行召回，旧 pending 以独立深挖任务加入新周；未形成路线的旧原点可再次初筛。7 天约束事件日期，不约束技术年龄；同窗续跑保持冻结范围。无需新增配置、清库或轮换 Key。

默认取材软基准为 48 原点、4 条后台历史轮询，加上当前事件匹配的旧路线；普通 7 天/高信号 14 天。新计划按来源/领域/发布组分散，审计逐来源记录“选定/发现”。论文、官方文章和原创思想均保守预筛，品牌不豁免；正式报告逐机制核验。全部技术合格候选进入深挖，不设 Top-K；未完成保留真实待办，不以整批闭合作为交付前提。旧深挖上限不再映射到正式 Workflow。单官网/API 故障只记缺口，不同发现通道不是独立复现。

正式工作流固定开启身份与研究价值检查；单路线验收也固定核验身份。研究前先盘点全部发现，按内部排位与证据动态扩展工作查询、SUB 摘要补查与正式研究。扩容可能增加 token 与外部查询，查阅 work_census.allocation；冻结批次保留原名单与排位，详见[调度规则](RESEARCH_AGENDA.md)；不对全量盘点调用模型。选定的索引论文可公开核对 arXiv 首发，无新 Key。已选路线的修订上游按独立依赖账本补审，失败不扣住其他对象的结构修复/人物补充或正式交付。配置、cron、SMTP 和制品命名均不变，无需清库或新增 Variables。上传后仍需授权真实运行，代码验证不是付费调用/发信授权。

社区渠道执行统一判定，不允许调度层放行后综合层再以任一失败渠道拒绝。Tavily 次数保护不足会给出容量提醒而不截断深挖；2026-10-15 线上 `TAVILY_REQUEST_SAFETY_LIMIT` 已从 12 改为 0，其余月度费用保护、平台开关及自动续跑默认不变。

默认 v5 以每周交付为主目标：单条失败、未尝试、预算停止、来源覆盖不足均独立留档，不否决其他合格结果。没有可发表路线（包括模型/信源整体故障）也发送本周运行回执，不能写成技术否定或“没有重要技术”。不再发送阶段性 memo，也不声称研究计划已经完成。

delivery_scope 仍从 SQLite 核对数量、逐对象版本与入选路线自己的成功记录。发表前逐条起草、过滤失败正文，冻结实际发表子集；之后确定性组装报告，不再依赖总编调用。delivery_ready 是交付资格，research_health 是研究健康度，fresh_research_completed 不因交付成功而变真。未建 outbox 的 v3/v4 活动计划升级为 v5，历史冻结 outbox 不重写。无需更改 Variables、Key 或 reset_state。

每条路线及每个 URL 必须可追溯，人物不猜测、中文正文无评分表。单条编辑/原文问题只阻止该条发表，全部无正文则发回执。EMAIL_PUSH_REQUIRED=true 后 SMTP 失败仍使交付失败，保留 outbox；只有投递确认才更新实际发表对象的 last_reported_signature。交付成功不等于本期研究无故障或覆盖完整。

v5 周报以已交付 outbox 的单条排除记录作为跨期补写队列。只复用此前完成、当前模型策略及来源版本仍匹配的研究检查点。补写不消耗后台轮询名额，不重复深挖；有新关联事件时优先走正常刷新。本期仍重新核对时效、技术、正文、原文链接及交付历史。不因旧稿失败延长窗口或补发过期周报。审计中 publication_retries 表示复用检查点，不是新付费请求或已发邮件；weekly_route_validation 按轮次记录脱敏校验原因，不保留失败草稿。延期的历史候选按取材访问轮转，绝不把轮转当作深挖完成。

最终成稿验收包含程序追加的署名、人物与原文索引，不只检查模型正文。v5渲染异常用已冻结草稿逐条复核，确定性重封健康子集；无法归因到单条的组装问题发明确运行回执。此恢复不新增模型/Tavily调用，不重开研究任务、不清除原始判断或人工反馈；交付只读账本快照。先事务保存替代交付再停用旧outbox，SMTP未确认仍失败；SQLite或文件写入故障不可冒充成功降级。

Run 41575999316的旧程序把12条成功对象错误退回pending_deep。恢复方案使用下述独立入口，不用reset_state清库，也不会把真实待办标记成功。离线回放不等于线上恢复，更不证明后续真实研究质量和跨周稳定性。

### 仅恢复失败交付状态

`recover-delivery.yml`仅手动触发，需明确授权，`source_run_id`必填。它与正式周任务共用并发锁，只读GitHub元数据；若指定制品不再是最新V0状态就停止，不能覆盖新运行。先核对GitHub ZIP摘要与原run的提交SHA，再上传原始状态备份，之后才生成修复副本。无生产Secrets、无模型/搜索/SMTP、无自动续跑，原制品不删除。

只恢复v5最终成稿失败：原冻结路线已研究完成、当前来源未换版、执行回执及attempt身份未变，且当前研究快照仅status被改成pending_deep时，才能修正状态。原提交必须为当前仓库祖先；在无凭据、拒绝网络的子进程中仅重算冻结输入的精确草稿键，不跑历史主程序，也不按路线名字借缓存。原稿继续通过当前全文链接、中文、署名和编辑门；新判断、新输入或异常对象跳过，真实未完成研究保持待办。

替代outbox与已核验正文先落盘，再以CAS修正状态，事务失败整体回滚。旧quarantined失败行不改写；radar_meta另存恢复回执，重跑幂等。last_reported_signature、原始模型判断、费用账本和人工反馈保持原值。新状态制品沿用`paradigm-radar-v0-state-<run_id>`，下一次正式入口可直接投递已有正文，不必重做研究。恢复成功不等于邮件已经发送。

本地可先运行`scripts/recover_delivery.py --state-zip <路径> --expected-sha256 <核验摘要> --output-dir <新目录>`做只读计划；加`--apply`也只在新目录输出修复状态副本，绝不原地修改或发信。目录必须不存在。实际上传到线上仍用已授权工作流，不能提交DB/ZIP到代码仓库。正式周任务未来恢复投递后仍按现有契约保存状态并独立排队本期研究；本独立恢复工作流不执行该动作。

2026-11-03授权执行的[恢复run 41605600238](https://github.com/Claude721/AI-Paradigm-Tracking/actions/runs/41605600238)已成功，来源为41575999316，补丁提交`bc963d0`。修复前备份、恢复后V0状态和审计均已保存；下载对照确认仅12条误退状态被纠正，其余3条真待办、原失败记录、历史费用及投递签名保留。12条正文处于待投递，并未发信、调用模型/Tavily或自动续跑。不需要再对原失败run重复恢复；已有更新状态时此入口会拒绝覆盖。真实发信和新研究需另有授权，详见[工程状态](PROJECT_HEALTH_REPORT.md)。

独立审阅 JSON 邮件失败不再把已交付周报翻成整轮失败；该辅助步骤显式 warning，并在 Job Summary 标明“本轮数据留存未完成”，不能宣称留存成功，也不擅自上传私有材料。正式报告 SMTP、状态持久化和运行环境故障仍是需要处理的交付/基础设施错误。

人物归因为软约束：已查未找到、未披露具名作者、接口异常或模型辅助归因不足分别记录，均不阻断已合格技术交付；报告不能因此虚构人物。技术/时效/原文/链接门和费用保护不放松。

V0 执行顺序为全部首次技术访问 → 剩余时间内的定向结构修复 → 有界人物补充；后两段耗时在审计中单列。修复不重复检索，人物阶段不能占用未访问候选的首次机会。Technical Report 切片失败后继续处理尚未访问的兄弟机制；只有索引内全部机制均已访问，部分失败才可归为局部失败。恢复旧 v4 时，仅对来源版本、失败时间区间和分机制记录均能证明的错误回执作分类修正，不清空 pending、不改历史模型判断或费用账本。

审计与 `pipeline_result.json` 的 `execution_summary` 明确执行方式（new_research/resumed_research/delivery_only/unknown）、本次新增、本期累计、本期待办和全库积压。`fresh_research_executed/completed` 仅指新发现批次；`research_executed` 另行表示进入研究路径。工作流排队条件仍使用 `recovered_delivery_only`，不因这些展示字段改变续投、调度或费用保护。短续跑不代表重新采集了全部信源。

输入清理诊断与技术判断分账：`frontier_coverage.origin_input_exclusions` 记录跨入口被拦住的非研究页/挑战页，官方目录另有 `index_exclusions`、`detail_exclusions` 与 `detail_access_issues`。明确非研究详情可缓存排除回执；挑战页仍待重试，不计技术淘汰、不因单页异常否决健康材料。正文优先文章主体，保留作者、日期和报告链接，不绕过访问护栏。

## 信源诊断与独立测试

source_check_only 采用 --v0-readiness：有至少 2 类可用一手输入样本时可通过输入能力检查，但每个 failed/not_executed/not_tested 仍保留，acceptance_complete 不会被改成 true。这不是正式研究或生产 V0 认证。

不带 --v0-readiness 的本地 scripts/source_audit.py 仍是严格全清单诊断；有缺口就非零退出。--entry/--kind 子集不能声明 V0 输入能力完成。诊断不恢复生产库，不调用模型或邮件，不发送失败提醒。

source_platform_checks 只有单次明确授权后才开启；Tavily/X 可能消耗额度，不自动加钱或绕过挑战。401 检查 Key，403 区分权限/网络护栏，429 区分频率/额度，404/解析空目录检查路径/格式，不整体轮换所有 Secrets。见 [来源诊断](SOURCE_ACCEPTANCE.md)、[Key 指南](SOURCE_API_KEY_VERIFICATION.md)。

独立 source-interface-acceptance.yml 仅验授权 NYU/Tavily，默认 live_authorized=false，无模型/邮件/生产状态。NYU 最多 8 次身份 GET，Tavily 在包含额度/PAYG 条件明确后最多 1 次 basic；未知限额不搜索。2026-10-13 单次授权已经执行，后续用户要求暂不调用，不自动追加复验。

one-route-acceptance.yml 默认 3 天，两层合计最多 20 元、无邮件/生产状态。正常研究的 arxiv_id 与 primary_url 必须且只能选一项；后者须在已登记官方索引原样出现，生产解析器核验正文与原始日期。旧材料、仅修改日期、无日期不支付研究模型；拒绝多机制 Technical Report，不截断或放宽准入。`models_only=true` 则两项原点都留空，只各发一次最小模型请求，不调用其他信源。

价格保护通过 `price_contracts` 输入 sub/main 两角色 JSON 与 `pricing_verified_on`，不含代码日期或模型白名单。实际模型、地址、最高原价、完整输入容量、总输出参数/误差与响应模型别名须匹配；核验日期必须是运行当天。客户端共享一个账本与停止线，未知用量/取消不退款，不自动重跑。价格数据配置不限制生产模型选择。`identity_requests=0–8` 显式允许单路线 OpenAlex 人物身份查询；模型冒烟不注入该 Key，其他收费平台/SMTP 均不注入。研究采用 V0 部分来源容错；事实质量门保留，人物归因尽力而为且不虚构。完整输入格式见[样本指南](ONE_ROUTE_ACCEPTANCE.md)。

历史 Runner 证据见 [来源](RUN_38347140838_SOURCE_REVIEW.md)、[接口](RUN_38370843944_INTERFACE_REVIEW.md)。当时全入口闭合目标不再适用 V0 交付。

## 制品、权限与故障

- paradigm-radar-v0-state-<run_id>：数据库及 state-meta.json，90 天保留。
- paradigm-radar-audit-<run_id>：去敏审计、current_run.log、离线门、Doctor、状态恢复/准备诊断。
- 本期报告制品：合规 Markdown，报告/邮件失败不丢研究检查点。
- 独立接口/单路线制品使用各自 namespace，不污染生产状态。
- 新增审阅数据不再上传 GitHub Artifact：默认 Runner 本地保存 JSON，`mail_reviews` 在研究后独立用现有 SMTP/SMTP_TO 寄送 `research-reviews-<run_id>-<attempt>.zip`。邮件只是数据副本，不是阶段性研究报告；ZIP 未加密，须私人保存。无需归档 Secret 或初始化输入；历史累计和人工反馈由用户电脑上离线 merge 保留，不回传云端。详见 [JSON 留存](RESEARCH_ARCHIVE.md)。

V0 数据附件还保存发现、取材和周报成稿快照，以及逐路线写作请求和可见回答。审计文件 `review-mail-receipt.json` 的 `replay_stages` 只列已收集的阶段，不含正文。阶段缺失时先核对是否中断或续跑。成稿不证明 SMTP 接受，附件也不能替代状态库。附件可能增加分片，全部分片须保存在同一目录。操作见[独立回放](RESEARCH_ARCHIVE.md#没有本周数据库时回放)。

研究/报告/SMTP 普通失败后仍尝试寄出已捕获样本，再检查留存错误。数据邮件失败不回滚研究或投递，不把已发正式报告标记成未发，也不为归档追加模型调用；如已启用预算自动续跑，还需 mail_reviews 成功。ZIP 超出 EMAIL_MAX_ATTACHMENT_BYTES 时自动拆分寄送，任一分片或收件人失败都会告警。审计中的 logs/review-mail-receipt.json 仅记录摘要、大小、计数与投递结果。Runner 销毁后未寄出数据无法找回，邮件/本地档案是该审阅数据的保存通道；请及时下载并备份。原有三类业务制品及自动续跑的默认关闭状态不变。

contents: read；actions: write 只用于已有 outbox 恢复后的新研究或显式授权预算续跑，不推送仓库。checkout 不持久化凭据、不下载无关子模块。各步骤有稳定 id，故障通知区分依赖、配置、状态、研究、SMTP 和上传失败；平台硬取消/Runner 故障不保证后置步骤执行。

离线测试清除生产 Variables/Secrets、忽略 .env，代理拒绝网络；还隔离 GITHUB_STEP_SUMMARY/OUTPUT/ENV/STATE/PATH，防止 fixture 污染真实 Runner 结果。

独立的 `offline-regression.yml` 在 push / pull_request / 手动触发时，用 Ubuntu 的 Python 3.11、3.12 各跑完整发布门。它只有 contents: read，不映射生产 Secrets，不恢复生产状态、不发信、不自动排队研究。保存的 `offline-regression-<python>-<run_id>-<attempt>` 只有去敏测试与代码身份记录，14 天保留。生产 `weekly-radar.yml` 仍先过同一完整发布门；两项 CI 通过后才进行授权正式验收，不用线上付费运行发现本可离线暴露的错误。需要平台侧强制阻止合并时，可另行把两项 CI 设为分支保护检查；代码新增 CI 不会自动修改仓库保护设置。

PARADIGM_AUTO_RESUME_ENABLED=false 默认不扩大支出。开启后只在状态上传成功、同批纯预算延期、次数/时间/已确认 tokens 未达限时排队；覆盖/执行故障与未知用量停止自动链。MAX_TOKENS 是轮间停止线，不是人民币单请求硬费用上限。

## 生产验收

部署代码后，先确认执行 SHA 与有效配置，再进行授权正式运行。从真实审计看本期选定/完成数、合格路线、用量与质量，而不是只看 Workflow 绿色。确认邮件、V0 状态上传、重复投递跳过、下一周新窗口推进。

离线通过是工程发布条件，不是真实模型质量或生产稳定性证明。最近真实测试及尚未验收边界见 [工程状态](PROJECT_HEALTH_REPORT.md)。

## 发送到受力分析项目后台

主周任务在状态准备完成并尝试上传后，使用专用写入密钥运行 `scripts/force_handoff.py`，把已交付周报写入受力分析站点后台。失败单独告警，独立 `force-handoff.yml` 在每周一12:00（Asia/Shanghai）读取已有制品补收。手动触发只转发最近一份完整的既有交付用于验证。

2026年11月9日的[云端验收42575158578](https://github.com/Claude721/AI-Paradigm-Tracking/actions/runs/42575158578)成功，上游运行42559561408中当日新周报及2条结构化路线已写入项目后台，后台累计5份完整周报、56条路线版本和2份待配对原文。原报告和证据由受力项目的R2持久保存，原文读取受保护。协议与重试说明见[后台交付](FORCE_PROJECT_HANDOFF.md)。
