# 周报自动归档到腾讯云 COS

配置一次后，GitHub Actions 每周交付周报并独立归档。电脑可关机，无需 Codex、定时开机或每周整理邮件。正常时只收正式周报或运行回执。**如果收到研究数据附件，请保留所有分片**，这表示未启用 COS 或私有上传未能确认。

## 一次性配置

1. 登录[腾讯云 COS](https://console.cloud.tencent.com/cos/bucket)，按提示开通服务并[新建存储桶](https://cloud.tencent.com/document/product/436/14106)。建议上海、标准存储、私有读写、专桶专用。保持默认的仅所有者可访问，不添加桶策略，不启用版本控制，不设自动删除或转冷规则。复制完整桶名，末尾包含系统分配的数字 APPID。COS 可能收取存储、请求和公网回读流量费用，建议开启费用提醒。GitHub 托管的 Runner 与国内桶之间会传输数据。
2. 用浏览器打开项目里的[离线策略生成器](cos-policy.html)（GitHub 网页上请先下载该 HTML）。输入完整桶名，地域默认 `ap-shanghai`。复制生成的 JSON。在[访问管理 CAM 策略](https://console.cloud.tencent.com/cam/policy)新建自定义策略，选择按策略语法创建、空白模板，粘贴并保存。**策略关联子用户，不添加到 COS 桶上。**
3. 在 [CAM 用户列表](https://console.cloud.tencent.com/cam)创建专用子用户，选择编程访问，仅关联上一步策略。妥善保存该子用户密钥，不用主账号密钥。不要把密钥贴进聊天、仓库、网页生成器或普通变量。
4. 在 [GitHub Actions Secrets](https://github.com/Claude721/AI-Paradigm-Tracking/settings/secrets/actions) 用 New repository secret 分别添加 `COS_ARCHIVE_SECRET_ID` 和 `COS_ARCHIVE_SECRET_KEY`，值为子用户 SecretId 和 SecretKey。在 [Actions Variables](https://github.com/Claude721/AI-Paradigm-Tracking/settings/variables/actions) 中，上海无需设置地域，其他地域先设置 `COS_ARCHIVE_REGION`。**最后添加 `COS_ARCHIVE_BUCKET`**，值为完整桶名。保留 `RESEARCH_ARCHIVE_ENABLED=true` 默认值。
5. 打开[周报私有归档与补收](https://github.com/Claude721/AI-Paradigm-Tracking/actions/workflows/weekly-archive.yml)，选择 main 并点 Run workflow。只验证权限、写回一个小测试对象并扫描已请求归档的运行，不调用模型或发邮件。看到 `Private bucket access and readback OK` 表示存储读写通过。第一次正式周报完成后，归档任务应显示运行号及 `archived` 或 `verified`。建议开启 GitHub Actions 失败通知。

无需每周重复这些步骤。删除桶名变量可停止新归档并恢复附件模式，已有对象保留。若需轮换密钥，先更新两项 Secrets 并测试，再停用旧密钥。

## 自动保存的范围

- 每次正式运行由主任务在 Runner 销毁前直接写入研究 ZIP。确认回读一致后跳过附件邮件。失败时有限重试，并按原逻辑向全部 SMTP_TO 发送普通 ZIP 或分片。请确认收件人均可接触原文、模型输入和可见回答。
- 独立任务在主任务结束后运行，北京时间每天 06:27 再扫描最近 100 次已结束的周报工作流。只处理本仓库默认分支，日常补收只接受带启用标记的审计包。未启用前的历史附件、个人反馈、GitHub 控制台完整日志不自动导入。GitHub 原有报告、审计、业务数据库制品仍保留 90 天，沿用公开仓库原有可见性。新增私有研究 ZIP 不进 GitHub 制品。COS 备份不改变每周从 GitHub 恢复生产状态的路径。
- 每次运行单独保存到 `paradigm-radar/v1/<run_id>/<attempt>/`。正常研究有数据库与元数据、去敏审计与运行日志、Markdown 周报、研究记录四份 ZIP。程序回读并核对摘要、运行与代码身份、数据库清单、投递正文、研究阶段及发表路线，最后才写 `COMPLETE.json`。仅补投历史周报会标成 `delivery_only`，不要求本次重新发现。续跑标成 `resume`，从原批次查找前序输入。
- `COMPLETE.json` 说明归档通过当时检查。研究覆盖缺口仍保留，外部网页变化、未采集记录和未返回的模型内容无法复原。清单记录代码提交号，长期复核还需保留 Git 历史。相同运行重试使用[禁止覆盖写入](https://cloud.tencent.com/document/product/436/7749)，重复对象要回读一致。完成后日常检查对象是否存在及大小，恢复时重算 SHA-256。此保护不防管理员删除或密钥泄漏。
- 归档失败不撤回周报，不重跑研究。已有制品可在保留期内重新补收。若只剩隔离数据库、捕获错误、缺件或交付未确认，保留可用材料并报错，不生成正常完成清单。平台强制停止、欠费、定时任务停用或同时丢失云端和邮件副本时，无法保证补齐。

权限按[腾讯云 CAM 操作表](https://cloud.tencent.com/document/product/598/69901)限定。只检查桶 ACL、桶策略及[版本状态](https://cloud.tencent.com/document/api/436/19888)，并授权指定目录的 PutObject、GetObject、HeadObject。若出现 HTTP 403，先核对桶名后缀、地域、密钥和关联策略，不要开放公共读写。因版本控制会影响防覆盖，本项目只使用从未启用版本控制的新桶。

## 需要回放或异常补件时

在已安装项目依赖的环境额外执行 `python -m pip install -r requirements-archive.txt`。用安全方式向当前进程注入上面的环境变量，命令不依赖本机 Codex。下例中用真实运行号及重跑序号替换 RUN_ID 和 ATTEMPT。

```bash
python -m scripts.cos_archive restore RUN_ID ATTEMPT
```

恢复到全新的 `.private/weekly-archive/runs/RUN_ID-ATTEMPT/`，拒绝覆盖已有目录或生产数据库。按[研究记录回放](RESEARCH_ARCHIVE.md#没有本周数据库时回放)用研究 ZIP 复盘，核对历史版本时使用清单中的 commit。跨周评估时逐次恢复并保留原始包。

若出现 `Missing review ZIP`，先确认同次审计包已补收到 COS，把邮件全部分片保存在同一目录，再执行下列命令，最后重新运行「周报私有归档与补收」。只接受匹配原审计摘要、运行号及序号的研究包。若邮件也缺片，保留缺失记录。

```bash
python -m scripts.cos_archive recover-reviews RUN_ID ATTEMPT "完整 ZIP 或任一分片路径"
```
