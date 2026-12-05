# 制度助手交接手册

## 员工与负责人

本地入口及三套合成账号见[项目首页](../README.md)。首次种子以当时下月一日为差旅标准切换点。使用明确日期可重复演示旧标准和新标准。地区、职级和休假资格属于查询条件。个人假期余额仍由 HR 业务系统提供。

负责人录入章节或上传 Markdown、DOCX、文本 PDF，先预览规范正文，逐节确认用于回答的原文、关键词、地区、资格、金额与单位及例外制度编号。界面提供可编辑的规则草案。没有问答意义的章节标为 null。关键事实有疑问时保留草稿。扫描页、超限文档或无法定位的材料需先人工复核。引用偏移按规范章节的 Unicode 字符计数，采用左闭右开区间；PDF 页标题和受控原件用于核查版面。

索引就绪、规则确认后才可发布。对仍生效的前版使用“换版”。接口 `POST /admin/revisions/{rid}/supersede` 接受 `previous_revision`、`effective_date`，与草稿起始日一致。PG 在一个事务内截断前版、发布新版并写入事件。冲突返回 409，调用方重新读取目录。正式历史可按权限查看；撤回立即阻止新查询、引用和受影响历史答案。旧资料只有经确认的规则进入新的问答路径；未确认的既有正式材料仍可作为正式原文查看。

## 数据边界与配置

生产使用企业 OIDC、PG 组授权、按库批准的模型目的地和服务端会话。部署 PG/pgvector、ES（IK 插件）、Redis、受信 OIDC、TLS 反向代理和推理端点，限制后台服务的网络访问，启用数据库/索引/备份的存储层加密和组织信任链。PG 原件额外使用 Fernet 加密，密钥和备份须分别保管与演练。日志仅记录操作元数据。

复制 `ops/policy/enterprise.env.example` 到仓库外受控文件，提供实际凭据。数据库 URL 需要 sslmode=verify-full，Redis 使用 rediss，模型和员工入口使用 HTTPS。嵌入基地址填写到 API 前缀，库许可列表登记完整的 /embeddings。答案由本地审核原文生成。配置 1536 维嵌入并保持该索引代际模型一致。OIDC 注册精确回调 /auth/callback、PKCE S256，机密客户端可配 POLICY_CLIENT_SECRET。ES 通过 POLICY_SEARCH_KEY 使用受限 API key。重建当前 ES 投影可在企业容器内运行 python -m scripts.policy_access --reproject。正式环境不得使用本机密码、合成身份或公开的共享 API key。

```bash
export POLICY_ENV_FILE=/protected/policy.env
docker compose -f ops/policy/enterprise.compose.yml up --build -d
docker compose -f ops/policy/enterprise.compose.yml run --rm -v /protected/access.json:/run/access.json:ro api python -m scripts.policy_access /run/access.json
```

授权清单示例。subject 使用 IdP 的不可变 sub。同一主体列出的组是权威集合；停用用 active=false。省略的主体保持原配置。服务主体先列入 employees，再用 services 指定密钥所在的环境变量和显式权限，空 scopes 表示撤销。脚本需由有权运维人员调用。

```json
{
  "libraries":[{"id":"staff-policies","name":"全员制度","group":"staff","embedding":["https://models.example.invalid/v1/embeddings"],"evaluation":[]}],
  "employees":[{"subject":"replace-with-employee-sub","name":"制度负责人","groups":["staff"],"publisher":true}],
  "services":[]
}
```

## 数据库连接与员工端恢复

FastAPI 在启动与关闭时管理 psycopg 连接池。Celery 子进程首次使用数据库时建池，退出时关闭。每个服务进程的 `DB_POOL_SIZE` 默认为 10，`DB_POOL_TIMEOUT_SECONDS` 默认为 30 秒。部署时按 API 进程数、Celery 子进程数分别预算连接，并为已有 SQLAlchemy 检索连接、登录服务、迁移与运维预留空间。读 `pg_stat_activity.application_name` 中的 `policy-api` 和 `policy-worker` 可核对实际占用。一次性管理脚本自行关闭连接。企业 embedding 端点的响应时间也会影响持有权限检查事务的时长。[本机连接与负载实验](../eval/results/policy_refactor/pool/README.md)

员工页面在单个标签页记录随机回执编号。短暂网络中断后按原幂等键重发，刷新页面后用当前会话恢复已提交的问题。相同键属于不同员工时各自独立。读取回执与答案都重新验证已用修订。显式退出清除标签页回执。

## 评测与恢复

- `python3 scripts/policy_pilot.py verify` 运行确定性 OIDC 演示、配对评测、故障演练和小规模并发探针。演练只操作隔离的合成数据库。报告在 eval/reports/policy-pilot 下。原 9 题的冻结对照独立校验，新增制度家族单独标记；任何种子结果都不能替代业务负责人标注。
- 本地解析对照命令为 `.venv/bin/python -m scripts.policy_parsers`。可传 `--docling-python /path/to/separate/venv/bin/python`；对照使用不访问外部推理服务的 Docling Native PDF 和 Office 后端。固定样本包括跨页差旅标准、合并表头、单位和例外。两个后端均找回八项标注，因此当前保留已有解析器。验收只涉及这些样本。
- `python3 scripts/policy_pilot.py live` 是兼容入口，以本地合成身份运行 API 并标注 fixture。生产仿真应使用独立验收租户或数据集，分角色运行 `python -m scripts.policy_acceptance /protected/cases.json --out /protected/result.json`。每题含 id、credential_variable、request、kind、required、evidence（revision、section、start、end）、forbidden_revisions。凭据代表对应角色并具有 retrieve 和 eval 范围。报告只写案例标识和错误类别。实际 OIDC 登录、离职撤权、数据驻留、保留期限、并发目标、成本和恢复目标须由接收企业另外签收。
- `python3 scripts/policy_pilot.py backup` 对试点 PG 做快照、SHA-256 校验、临时数据库恢复及逐表内容摘要比对。原件随数据库备份。企业部署应对本组织的受管备份执行同等演练，并保管原件解密密钥。旧快照恢复后，开放流量之前重新对齐当前成员资格、撤回、服务凭据与会话。
- 回退时先关闭员工入口，保持 PG 权限与撤回记录，恢复通过同一发布门槛的兼容应用镜像。新增 schema 的降级涉及规则、审计和原件，应先恢复到隔离库验证。降级到只支持统一目的地清单的版本时，只有三个阶段都获准的端点可保留，其他端点需重新审核。不得把旧租户 API 重新暴露为员工入口。

## 企业试点开放顺序

先在企业验收环境接入真实身份源和获准模型，由制度负责人核对金额、适用条件与引文。第一批员工只授予全员库权限。使用指定测试身份完成在途撤权、历史答案封锁、索引延迟撤回和备份恢复演练，确认日志和模型请求没有越权正文后，再给获准的 HR 组授予受限库权限。任一权限、撤回或数据流向案例失败即暂停开放；恢复服务前用当前授权和撤回数据复测。

## 迁移记录

改造前已完整备份工作树、未提交改动、上传材料和试点数据库。恢复副本及校验清单保存在仓库外的私有目录。退役的旧前端、租户 HTTP 路由、图稿及中间实验已经归档。本地旧基础设施卷没有被清空。共享检索、解析、预算、测试和正式历史基线继续保留。

## 验收记录

新数据卷的备份恢复演练核对了 25 张表的行数与内容摘要。员工问答、撤权和单机负载的实测值见实验报告。[备份恢复记录](clean-install.json) · [员工系统实测](../eval/results/policy_refactor/RESULTS.md)
