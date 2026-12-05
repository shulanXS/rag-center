# rag-center 重构与面试答辩

## 一、原架构取舍与改造后的数据流

现有项目最值得保留的需求是员工能查到哪版制度、什么条件适用，以及结论能否回到一段可打开的原文。最容易被面试官追穿的设计是让模型把审核过的原文回抄一遍，程序随后又强制逐字相等。在这个答复契约下，额外调用只能引入超时、输出变形和外发权限检查。首版直接在服务端拼接已审核引文，精确保存字符区间。原 fixture 已经没有付费调用，成本收益要用真实账单另外证明。

| 原项目环节 | 处理 | 取舍依据 |
| --- | --- | --- |
| OIDC 身份、管理员审核、版本有效区间、原件、原文定位 | 保留 | 正常端到端验收依赖这五项，普通员工与 HR 对同一问题可以有不同答案 |
| 员工直接读原件或章节时允许绕过受众过滤 | 删除绕过开关 | 同库仍可有不同受众。搜索、历史、原件和来源页面都必须尊重员工现在的权限 |
| 再发一次语义检索来猜已登记的例外制度编号 | 改为 PostgreSQL 按编号精确解析 | 先按可读范围、生效日和业务条件过滤，再数不同的修订与章节。只有一项时才可答复 |
| 回抄模型与答案链路密钥 | 移除 | 核准材料已经给出完整答案，保留 embedding 的独立审批与观测 |
| 每两秒扫描投递作为唯一热路径 | 保留扫描兜底，增加提交后投递 | 数据库事务保护受理记录。快速路径缩短正常等待，进程或 broker 故障仍可恢复 |
| 只有 13 道合成题和一次 12 请求探针 | 保留为回归，并补真实中文来源和固定到达率实验 | 回归擅长发现权限和版本错误，真实检索需验证同义表达和相似条款，负载实验必须计完成与拒绝数 |

**写入与发布。** 管理员导入原件和版本 → 审核每节的条件、引用编号、原文与区间 → 投影检索索引并检查就绪 → 发布有生效区间的版本。PostgreSQL 保存可见性和证据原文，搜索索引提名候选。

**员工问答。** Keycloak 登录 → FastAPI 从会话取得员工身份 → PostgreSQL 在同一事务写任务和投递记录 → 提交后通知 Celery，定时任务补发 → worker 以租约领取 → 在可见修订内运行首轮 BM25 / dense 检索 → 回读数据库原文和状态 → 必要时解析一次编号 → 引用完整时渲染 → 提交前重验租约和所用修订。员工轮询读取结果，打开旧任务和原件时再次验证当前权限。用户未提供适用条件可返回 clarify。询问特批但缺少唯一依据时整题返回 insufficient。

## 二、组件与选型

| 组件 | 本项目直接使用的能力 | 面试时要说清的代价 |
| --- | --- | --- |
| FastAPI、Keycloak / OIDC | 真实浏览器登录协议和可集成测试的员工 HTTP 入口 | OIDC 证明身份，制度库成员、受众和业务日期需要应用自己判断 |
| PostgreSQL、psycopg、Alembic | 权限与版本真值、短事务、唯一键、行锁、受理与投递同事务 | 审核原文必须回库，单机容量受查库与建连成本约束。租约允许重算，最终结果按当前租约提交 |
| Elasticsearch 中文分析器、pgvector、Sentence Transformers | 分别测词法检索、真实中文向量及融合。通过临时 512 维索引与服务现有索引隔离 | 两种引擎带来编码时间、索引空间和投影一致性成本。以同一语料和权限范围测收益，再决定是否切换 |
| Celery、Redis | 仓库已使用的任务传递与定时扫描 | 向 broker 发送与数据库提交分属两个系统，生产者和消费者都需处理重复。快速路径和扫描共享同一领取逻辑 |
| pytest、httpx、k6 | 确定性契约、真实 OIDC 与固定到达率的吞吐/延迟观测 | 500 ms 轮询使用户观察到的完成晚于服务端完成，两段必须分报 |

这些选择针对单机可复现的制度助手。事务发件箱、PostgreSQL 锁、精确向量搜索与 RRF 均有公开实现和文档，可以逐项说明其保证与代价。[AWS 事务发件箱](https://docs.aws.amazon.com/prescriptive-guidance/latest/cloud-design-patterns/transactional-outbox.html) · [PostgreSQL 16 锁](https://www.postgresql.org/docs/16/explicit-locking.html) · [pgvector](https://github.com/pgvector/pgvector) · [Elasticsearch RRF](https://www.elastic.co/docs/reference/elasticsearch/rest-apis/reciprocal-rank-fusion) · [k6 固定到达率](https://grafana.com/docs/k6/latest/using-k6/scenarios/executors/constant-arrival-rate/)

## 三、五项工程实现与验收入口

| 编号 | 实现与本地验收 | 原始证据 |
| --- | --- | --- |
| 1 | 统一章节、来源页、原件与历史读取；切换普通员工与 HR，检验撤权先于结果提交及撤回先于索引刷新 | contracts、drills 的带身份与时序用例 |
| 2 | 首轮检索沿用共享内核，对显式编号只解一次；覆盖 0、1、多个、重复命中、已过期、不适用与不可读目标 | contracts 的答案、引用数与查找次数；paired 的逐题原文区间 |
| 3 | 固定中文 BGE 权重与公开出处，把词法、向量和 RRF 放在相同候选范围评估；按制度族做配对重采样 | 员工政策题、LeCoQA 和私有种子题三份独立检索报告 |
| 4 | 用按用户隔离的幂等键和回执恢复浏览器提问；在有界数据库连接池上对照定时与提交后投递，并中断 broker 和 worker | pool/formal 的逐任务数据、connections.json 的连接峰值、browser.json 的客户端恢复和 delivery_fault.json 的终态 |
| 5 | 冻结数据与评分，旧版和新版都通过同一员工 API，单轮消融单独运行，区分权限、生效版本、检索、选择和输出错误 | baseline 与 phase2 的 paired 报告、环境清单和复现命令 |

## 四、与工程亮点一一对应的英文简历

1. Centralized employee access checks for policy excerpts, source pages, and original files, and revalidated every revision used by a saved answer when an employee reopened it after a role change.
2. Replaced a quote-copying model finalizer with deterministic rendering and an exact policy-code lookup, preserving all 13 end-to-end regression outcomes with zero answer-stage model calls.
3. Evaluated BM25, Chinese dense retrieval, and reciprocal rank fusion on 32 public HR questions with official article citations and 100 legal retrieval queries. Dense retrieval found the cited HR article in the top five for 28 of 32 questions, versus 18 for BM25 and 27 for fusion.
4. Built idempotent question delivery with a PostgreSQL outbox and bounded connection pools. At 10 questions/s on one host, post-commit dispatch reduced median run-level p95 queue time from 1.97 s to 13 ms across three five-minute runs per mode, with all 18,005 submissions observed complete.
5. Built an OIDC-to-citation evaluation harness that replayed both releases through the employee API, checked roles, effective dates, source spans and abstentions, and distinguished release regressions from a single-pass retrieval ablation.

第 2 条的模型调用仅指答案生成阶段，第 3 条的指标只属于对应公开语料，第 4 条的到达率、机器与重复次数属于简历主张的一部分。第 1、2、5 条关注的分别是权限、答复计算和验证工具。

## 五、与每项经历对应的深挖

1. **已登录员工拿到一条旧链接时，系统在哪一层决定能否读取？** 说明身份、库成员、受众和发布日期是四个不同条件。用同一公开库中的 HR 条款验证普通员工三个来源入口均被拒绝、HR 三个入口都能打开。历史任务按原业务日期选版本，按当前身份重验包括未展示候选在内的全部已用修订。撤权后已发送给客户端的字节仍可能在客户端留存。
2. **两条同号制度一条过期，另一条只对 P3 生效，P2 该看到什么？** 展开过滤顺序，说明为什么不能先 LIMIT 1。若全部不适用则整题依据不足。唯一匹配时返回主条款与例外两个来源；重复关联同一修订/章节只计一次。说清由管理员审核的条件字段和关键词覆盖首版业务范围，自由形式的例外条件仍需要建模与独立验收。
3. **怎么证明是真的中文向量，RRF 又值不值得维护？** 给出模型权重、维度、索引和查询文本的编码方式，展示同题三路 top-5。说明为何官方答复只能证明它引用了哪条，其他措辞近似的条款亦可能相关。对比配对差异与置信区间；六道有首跳标签的内部题饱和时，需要用独立材料回答排序问题。
4. **数据库提交了，客户端丢回执，Redis 也停了，怎么保证这次提问最终有结果？** 先用人和幂等键找回同一任务，再说明提交后通知、持久投递行、定时扫描和租约。可发生重复投递与重复计算，过期执行者不能用旧租约覆盖结果。网页在首个 POST 前把随机键写入标签页，会话重新鉴权后按原键取回自己的任务。连接池上限按进程生效，并须给检索连接与管理端留余量。用逐批对账区分准入拒绝、丢失迭代、服务端和客户端延迟，同时报告 PostgreSQL 连接上限与实际采样峰值。
5. **为什么旧报告是 12/13，而这次两版可能都是 13/13？** 画出三个路径。旧的固定单轮消融不跟随例外，旧发布版的完整 API 已能进行第二轮。比较版本时要对齐员工身份、业务日期、问题、评分和入口。看逐题错因与证据，而不把一题的翻转说成业务成功率的普遍提升。

[实测数据与过载边界](RESULTS.md) · [实验复现说明](README.md) · [32 题出处和条款索引](employee_labels.jsonl)
