# 员工知识问答的证据选择与放行实验

员工可以把一个问题拆成几项结论，打开每项结论所引用的原文，并看到哪一项需要本人记录或更多信息。演示使用公开英文文档和模拟员工身份。35 份文档、397 个块构成留出实验语料。curl 和 HTTPX 的固定修订用于创造新的可核对问题，[原文清单](../eval/fixtures/evidence_release/sources.json)同时记录上游版本、原始字节和索引文本的 SHA-256。

本文记录修复输出截断之前的对照实验。当前默认阅读器的截断恢复、质量和负载复验见[阅读器修复验收](knowledge-reader-recovery.md)。

当前员工默认使用 pgvector 向量检索、按前八块次序入包、单轮回答。实验配置可用 `KNOWLEDGE_EVIDENCE_POLICY=coverage` 启动独立 API；普通员工请求无法通过请求体自行启用补查。

## 48 题留出的质量结果

| 配置 | 完整且有据 / 48 | 含无依据断言 / 48 | 错误拒答 | 首轮入包 / 58 | 引用命中 / 58 | 非法输出 | 实际输入 / 输出 token |
|---|---:|---:|---:|---:|---:|---:|---:|
| 向量，前八块顺序入包 | 30 | 8 | 4 | 55 | 45 | 1 | 69,193 / 3,753 |
| 向量，新选段器，完整预算 | 28 | 10 | 5 | 57 | 38 | 4 | 91,069 / 3,897 |
| 新选段器，短首轮直接停止 | 32 | 5 | 1 | 55 | 46 | 2 | 62,069 / 3,438 |
| 同一短首轮，允许从原候选补读 | 32 | 5 | 1 | 55 | 46 | 2 | 62,069 / 3,438 |
| 同一短首轮，允许发起新检索 | 32 | 5 | 1 | 55 | 46 | 2 | 62,069 / 3,438 |

五行为匿名机器评审结果。留出实验实际执行 144 次阅读器调用，得到 240 份策略输出，去重后有 130 张机器评分卡。后三行共享同一首轮生成，各行的 token 按单独运行该配置的用量列出。表中分母 58 是跨题计数的必要事实。错误拒答指题目有可答事实，整份回答却给出资料不足或要求澄清。五个配置的前 20 均召回 58/58，选段和阅读仍会损失事实。[机器评分及配对胜负](../eval/results/knowledge/evidence-release/quality-results.json) · [原始轨迹](../eval/results/knowledge/evidence-release/holdout.jsonl)

完整预算候选对控制组为 3 胜、5 负、40 平，未满足放行条件。按单事实、跨文档、条件、部分可答、不可答五类分开，控制组通过数为 12/12、8/16、5/8、1/6、4/6，候选为 11/12、9/16、3/8、1/6、4/6。若只检查登记锚点与回答状态，控制组通过 35/48，完整预算候选通过 29/48。跨文档的首轮证据收齐数却从 13/16 提高到 16/16。[硬锚点计分](../eval/results/knowledge/evidence-release/holdout-summary.json)

第 26 题新增第二份引文，回答了 HTTPX 空闲连接默认保留多久。第 1 题正确引用 curl 连接建立的条件，模型却把完整答案拆成部分可答。召回正确的片段只能证明模型有机会答对。

短首轮的三个分支 48 题逐题相同。冻结配置的阅读器从未给出可执行的文档补查短语，因此多出的两道通过题不能归功于第二次检索。短首轮还同时改变了证据预算与输出 schema，直接把它提升为默认会使用已经打开的留出集调参。

**补查为何没有触发。** 在三个已知开发题中主动从首轮移除一份所需文档，模型三次都识别出缺口，却都省略了可选的补检索字段。为第 11 题人工指定检索短语，真实检索能取回该文档，但该次生成没有引用它。开发诊断随后只改一处，让 schema 总是要求返回搜索字段，实时记录问题仍可返回空串。三个文档缺口中两个触发，两个实时记录对照均未触发；其中一题的新检索引用被移除的文档并给出完整回答，原候选补读仍为部分回答。该改动仅在开发诊断中运行，样本和来源已经被看过。[冻结策略诊断](../eval/results/knowledge/evidence-release/development-gap-probe.json) · [必填字段诊断](../eval/results/knowledge/evidence-release/development-required-gap-probe.json) · [复现脚本](../scripts/knowledge_release_probe.py)

**12 对抽查。** 作者将本次复核委托给助手。按既定规则抽取机器一胜一负 8 对、双通过 2 对、双失败 2 对，共涉及 10 道不同问题。助手读匿名答复和固定修订原文，先保存判定，再核对机器分数。12 对中有 5 对的 A/B 判定完全一致。助手参与过实现，也已看过汇总结果；此项为助手原文复核，作者本人评分未执行。

有两类分歧直接影响如何解读 30/48 与 28/48。机器把「307 后 POST 改为 GET」判为通过，而同一引文明确说该状态码应保留原方法。另两对重复考 HTTPX 连接池，答复写明了配置位置，实例类型只出现在引用里；严格执行登记标准会判缺项，但题面只问了位置。前者是裁判错判，后者也涉及题面和评分标准的宽严。抽查按差异分层，5/12 不能用作全体一致率，表中的机器分数也没有用抽查结果事后改写。[逐项复核、原文行号及分歧](../eval/results/knowledge/evidence-release/assistant-results.json)

**权限与原文。** 对 240 份输出逐一检查了 4,800 个首轮候选记录、1,968 个入模块记录、6,594 个入包片段及 572 个返回引用。按对应模拟身份均可访问，引文与原文位置全部匹配。这项检查验证来源身份和位置；一句话的含义是否受来源支持另由语义评分检查。[逐项审计](../eval/results/knowledge/evidence-release/audit-results.json)

## 单机负载与放行

每分钟 6 次的三个窗口中，控制组完成 75 次、失败 15 次；完整预算候选完成 91 次、短首轮候选完成 92 次，两个候选均零失败，三组均零丢弃。成功任务的普通题/复合题 p95 分别为 3.77/5.12 秒、3.25/6.47 秒、2.76/3.96 秒。两个候选通过负载门槛，但质量或补查独立贡献未达标。继续使用的控制配置也没有达到该档位的零失败要求。

把相同六题按单并发走员工 API，控制组的 Support 休假交接题返回 HTTP 502。随后三次直接重读中有一次生成到第 360 个输出 token 时结束，JSON 列表尚未闭合；其余两次通过结构校验。该证据定位了一种可复现故障，整场压测仅保留了汇总状态，无法把所有失败都归给它。30 次/分钟时三种配置分别丢弃 222、140、57 次到达，均无法持续接住该档流量。[逐题 HTTP 重放](../eval/results/knowledge/evidence-release/errors-results.json) · [解析错误复查](../eval/results/knowledge/evidence-release/invalid-outputs-results.json) · [最终放行判定](../eval/results/knowledge/evidence-release/decision-results.json)

[三档到达率的五分钟窗口汇总](../eval/results/knowledge/evidence-release/load-report.md)列出完成、失败、丢弃，以及普通题和复合题的 p95。每个配置都有真实登录、默认问答请求、跨身份回执和引用检查。[配置与原始窗口](../eval/results/knowledge/evidence-release/load/) · [历史版本的独立压测](../eval/results/knowledge/cross/load-manifest.json)

## 开发集为什么选向量单跳

| 首轮策略 | 整题严格通过 / 32 | 跨文档全部证据入包 / 8 | 引用命中事实 / 36 |
|---|---:|---:|---:|
| 向量，依次取前八块 | 18 | 3 | 23 |
| 向量，新选段器 | 25 | 6 | 30 |
| BM25，新选段器 | 23 | 5 | 27 |
| RRF，新选段器 | 22 | 6 | 28 |

换选段器后，向量检索的前 20 仍然覆盖 32/36 个所需事实，首轮入包从 27/36 提至 32/36。8 道单事实题从 5 题通过到 7 题，无配对回退。跨文档题由 2/8 到 5/8。RRF 召回了 34/36 个事实，却有更少整题通过。[逐题观测](../eval/results/knowledge/evidence-release/dev.jsonl) · [按题型的配对得失](../eval/results/knowledge/evidence-release/development-results.json)

举例而言，第 11 题要求同时解释 Kubernetes readiness 失败时 Service 端点如何变化，以及常规 init container 能否配置探针。旧版只把第一项证据送进模型，新版把两项都送入并引用。第 24 题则出现了回退。模型拿到了字幕依据，也引用了它，却额外标出缺口，让本可完整回答的问题变成部分可答。要诊断这类问题，须同时看入模证据和回答状态。

本表的「前八块」控制组与候选共用本轮严格输出校验。改造前的真实历史实现另有源码快照，原始回放的 32 次调用引用了 21/36 个所需事实。本地模型的重新生成及输出校验都可能改变计数，历史记录和本轮控制组单列。压测结束后，从归档源码在独立目录实跑同一批 32 题，逐题候选次序和入包片段与冻结记录匹配，召回、入包、引用三项再次得到 32、27、21。[历史基线](../eval/results/knowledge/reader-audit/single-pass-baseline/verification.json) · [重放校验](../eval/results/knowledge/evidence-release/archive-replay.json)

## 查询链路

```text
员工登录 → 检索当前版本中有权访问的前 20 个块
        → 在 2,000 个证据 token 内选择带原文位置的片段
        → 本地阅读器对每一项给出结论、原文编号、缺口或澄清请求
        → 服务端验证编号属于本次输入，再查权限并保存私有回执
        → 员工重开答复或原文时重新检查权限
```

| 工程取舍 | 实施及验证 |
|---|---|
| 保留版本化入库、PostgreSQL 权限判定、OIDC 和可重开回执 | 这些组件已经能处理文档撤回、换版和权限变化。逐项核对补查输入与回执能复用同一个权限边界。[授权逻辑](../app/knowledge/service.py) · [故障回放](../scripts/knowledge_cross_drills.py) |
| 用前八块顺序入包作基线，检验证据重选 | 在已授权候选内以 SQLite FTS5 的 BM25 给原文片段排序，对显式的复合提问轮流取各项结果，再补同块上下文。Markdown 表头和可识别的表行共同入预算，PDF 表格沿用列名、行、页码与区域。保留原句可逐条核查。[证据选择器](../app/knowledge/packing.py) · [SQLite FTS5](https://www.sqlite.org/fts5.html) |
| 按评测决定检索方式 | pgvector 精确搜索适合几百块的可重复参照，Elasticsearch BM25 可匹配选项名与标识符，RRF 融合两组次序。候选深度、阅读器和预算相同即可检验增加第二路召回的价值。[检索实现](../app/knowledge/service.py) · [开发集结果](../eval/results/knowledge/evidence-release/dev-summary.json) |
| 把补检索约束为一次可归因的实验 | 短首轮明确输出可查的文档缺口，再在「停止」「原候选补读」「授权语料补查」中择一。后两者共享首轮生成和余下预算。无新片段就不再调用模型，超时保留已经证实的部分。首轮非法输出返回 HTTP 502，超时返回 504。[阅读器](../app/knowledge/reader.py) · [员工 API](../app/knowledge/api.py) |

截至 2026 年 12 月 5 日，微软公开提供 classic RAG 与 agentic retrieval 两条路径，AWS Bedrock 提供检索方式和重排选项。这些资料为实验选项提供依据。具体默认值由本项目的用户任务、语料、模型与机器决定。Onyx 已有连接器和权限同步，项目的面试价值在于能沿一题展示候选、实际入模原文、引用和撤权结果，并测出多花一次模型调用能修好哪些题。这里没有与 Onyx 的同数据集性能对比。[Microsoft Foundry IQ](https://learn.microsoft.com/en-us/azure/search/retrieval-augmented-generation-overview) · [Amazon Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/kb-test-config.html) · [Onyx](https://docs.onyx.app/overview/core_features/connectors)

## English résumé bullets

- Built a token-budgeted evidence selector over 20 authorized retrieval candidates, increasing first-pass coverage of all required facts from 13/16 to 16/16 held-out multi-document questions at a fixed 2,000-token limit. [Implementation](../app/knowledge/packing.py) · [Experiment](../eval/results/knowledge/evidence-release/holdout-summary.json)
- Built matched-budget controls to distinguish a new search from a second read of existing candidates. Traced zero follow-ups on 48 held-out questions to an optional routing field and tested a required-field variant on withheld-source and live-record controls. [Implementation](../app/knowledge/reader.py) · [Experiment](../eval/results/knowledge/evidence-release/development-gap-probe.json)
- Verified document-level access across retrieval, follow-up generation and private answer replay. Matched 572 returned citations to actual model inputs and confirmed that a mid-request revocation blocked receipt creation. [Implementation](../app/knowledge/api.py) · [Citation audit](../eval/results/knowledge/evidence-release/audit-results.json) · [Revocation test](../eval/results/knowledge/evidence-release/authorization-drills.json)
- Built a paired RAG release harness with 48 held-out questions, masked semantic grading and authenticated k6 workloads. Identified a candidate that put more required facts in context yet produced fewer fully supported answers, 28/48 versus 30/48. [Evaluation](../scripts/knowledge_release_eval.py) · [Results](../eval/results/knowledge/evidence-release/quality-results.json) · [Load harness](../scripts/knowledge_release_load.py)

## 面试时如何捍卫四项工作

| 能力 | 面试官最值得追问的问题 | 可以现场打开的证据 |
|---|---|---|
| 固定预算下的选段 | 如果检索没变，为什么能多答对？拿一题同时展示前 20、原包、新包与引用。若必需事实已在输入中，再检查是否输出多余缺口或错误断言。 | 第 11 题和第 24 题分别展示成功与回退。[开发集配对](../eval/results/knowledge/evidence-release/development-results.json) |
| 定向补查 | 多一次读模型也可能改善答案，你如何分离新检索的贡献？先固定短首轮结果，比较原候选补读和重新检索，再检查赢题是否真的引用了前 20 以外的块。单独比较与足额单跳的全体 48 题，包含从未触发的题。 | [三种分支的共用首轮](../app/knowledge/reader.py) · [逐题对照逻辑](../scripts/knowledge_release_results.py) |
| 权限与引用 | 模型读了 8 个块只引用 1 个，撤回未引用块后，历史答案还能打开吗？回执保存所有入模块。重开、保存、模型准入分别查权限；补查已开始后撤权，最后一次校验返回 409。 | [API](../app/knowledge/api.py) · [撤权与回执实测](../eval/results/knowledge/evidence-release/authorization-drills.json) |
| 评测与延迟 | 怎样防止调开发题、只报成功时延或把模型裁判当人工？先冻结新题和判定规则；同题配对给出胜负及无依据断言；成功请求的 p95 和所有失败、丢弃分别列出。人工分层抽样只能用来查错。 | [预登记协议](../eval/fixtures/evidence_release/protocol.json) · [匿名评分](../scripts/knowledge_release_review.py) · [恒定到达率负载](../scripts/bench/knowledge_arrivals.js) |

## 在一台机器重跑

使用 Linux 或 WSL2，按[依赖及模型安装](knowledge-rag.md#run-from-a-checkout)准备 Python 环境、BGE-small 编码器、Ollama、已固定摘要的 Qwen2.5 及其 tokenizer。独立 PostgreSQL、Elasticsearch 和 OIDC 的配置见[本地环境](knowledge-cross.md#local-setup)。本次机器为 Intel Core Ultra 9 275HX、RTX 5070 Laptop GPU（8,151 MiB 显存）、WSL 可见内存约 17.6 GiB。Qwen2.5 7.6B 的 Q4_K_M 量化可在这张显卡上运行；固定其权重才能把差异归因到问答链路。换阅读器或语言需要重跑同一评测。运行负载时各配置顺序使用同一模型服务。与本轮实验完全对应的代码可在仓库的独立副本中还原，代码归档及每个文件的 SHA-256 均已保留。[运行环境与摘要](../eval/results/knowledge/evidence-release/environment.json) · [冻结代码](../eval/results/knowledge/evidence-release/evaluated-code.zip)

下面的 Bash 命令在仓库根目录执行。为开发和留出各提供一个空的本地数据库，`PGROOT` 是包含账户、端口但不含库名的本地 DSN。示例沿用仓库的合成账号。原始文档可以复用按内容校验的缓存。要逐字重放已发表的源码哈希，可在独立仓库副本根目录先执行 `unzip -o eval/results/knowledge/evidence-release/evaluated-code.zip -x scripts/knowledge_release_results.py`。当前工作树可直接生成新一轮成对记录。将 `ENC_TOKENIZER` 和 `READER_TOKENIZER` 指向安装步骤中的两个对应文件。为保护现有实验，`OUT` 使用一个新目录。

```bash
set -euo pipefail
export PATH="$PWD/.venv/bin:$PATH"
export PGROOT=postgresql://postgres:synthetic-local-only@127.0.0.1:18967
export ELASTICSEARCH_URL=http://127.0.0.1:18969
export KNOWLEDGE_ENCODER=http://127.0.0.1:18870/embeddings
export KNOWLEDGE_OLLAMA_URL=http://127.0.0.1:11434
export ENC_TOKENIZER=/tmp/rag-knowledge/model/tokenizer.json
export READER_TOKENIZER=/tmp/rag-knowledge/reader-tokenizer.json
export OUT="$PWD/eval/reports/replay-$(date +%s)"
EXP_ROOT=$(mktemp -d)
EMP=34000000-0000-4000-8000-000000000001
HR=34000000-0000-4000-8000-000000000002

for split in dev holdout; do
  db="evidence_${split}_$(date +%s)"
  psql "$PGROOT/postgres" -v ON_ERROR_STOP=1 -c "CREATE DATABASE $db"
  export DATABASE_URL="$PGROOT/$db" KNOWLEDGE_INDEX="$db" KNOWLEDGE_DATA="$EXP_ROOT/$split"
  extra=eval/fixtures/reader_confirmation/sources.json
  if [ "$split" = holdout ]; then extra=eval/fixtures/evidence_release/sources.json; fi
  mkdir -p "$KNOWLEDGE_DATA"
  cp "$READER_TOKENIZER" "$KNOWLEDGE_DATA/reader-tokenizer.json"
  python -m scripts.knowledge_sources "$KNOWLEDGE_DATA" --tokenizer "$ENC_TOKENIZER" \
    --additional-sources ops/knowledge/finance/sources.json --additional-sources "$extra"
  python -m app.knowledge.index init
  python -m app.knowledge.index restrict finance gsa/card "$HR"
  python -m app.knowledge.index grant "$EMP" finance
  python -m app.knowledge.index grant "$HR" finance
  python -m app.knowledge.index import
  python -m scripts.knowledge_release_eval "$split" --out "$OUT"
  if [ "$split" = dev ]; then
    python -m scripts.knowledge_release_probe --out "$OUT/gap-probe.json"
    python -m scripts.knowledge_release_probe --required-lookup --out "$OUT/required-gap-probe.json"
  fi
done
python -m scripts.knowledge_release_results development --out "$OUT" --save
python -m scripts.knowledge_release_results audit --out "$OUT" --save
python -m scripts.knowledge_release_review grade --out "$OUT"
python -m scripts.knowledge_release_review sample --out "$OUT"
python -m scripts.knowledge_release_results quality --out "$OUT" --save
```

保留最后一轮的数据库、索引和数据环境变量。为本地测试 realm 注册所选的 callback 与 web origin，或使用独立的本地 Keycloak；其 fixture 用户和 subject 与仓库示例相同。确认端口空闲，设置 `K6` 指向本机可执行文件。每个窗口重新通过 OIDC 登录，窗口内复用该员工会话。一次任务包括提问、实际模型生成与回执重开，登录与预热发生在采样窗口之前。规定的六个问题按固定顺序循环，其中两个是复合问题。3 种服务配置 × 3 个到达率 × 3 次五分钟窗口，纯采样共需 135 分钟，预热与排空另计。相同配置重跑会继续缺失窗口，时钟中断的窗口会连同所在对照组保留后重测。[负载控制器](../scripts/knowledge_release_load.py) · [k6 工作负载](../scripts/bench/knowledge_arrivals.js)

```bash
export KNOWLEDGE_PUBLIC_URL=http://127.0.0.1:19175
export KNOWLEDGE_ISSUER=http://127.0.0.1:19176/realms/policy-pilot
export K6=/tmp/rag-knowledge/k6
python -m scripts.knowledge_release_load --out "$OUT"
python -m scripts.knowledge_release_results load --out "$OUT" --save
python -m scripts.knowledge_release_results errors --out "$OUT" --save
python -m scripts.knowledge_release_results invalid-outputs --out "$OUT" --save
python -m scripts.knowledge_release_results decision --out "$OUT" --save
# 若作者亲自评审，使用 $OUT/blind/review.html，将其真实评分导出为 votes.json 后执行
python -m scripts.knowledge_release_review import --out "$OUT" --review votes.json
python -m scripts.knowledge_release_results human --out "$OUT" --save
```

## 现场演示

先用一条命令离线查看同题对照。输出逐项显示事实是否进入前 20、首轮原文、补查原文和最终引用，并保留模型实际 token。

```bash
for arm in baseline dense; do
  .venv/bin/python -m scripts.knowledge_release_results case --id release-26 --arm "$arm"
done
```

本机实验 realm 已登记演示端口 19178。使用前文留出库的环境变量，在单独终端运行下列命令可打开员工页面。选择本地示例账号 `hr`（密码 `demo-hr-only`），提问 “In HTTPX, what is the default maximum number of connections?”，再从回答打开原文与私有回执。新建 realm 时一并登记 `http://127.0.0.1:19178/auth/callback` 和该 web origin。[员工门户](http://127.0.0.1:19178/) · [演示端口的真实登录、三条原文引用和跨身份回执检查](../eval/results/knowledge/evidence-release/demo-portal.json)

```bash
export KNOWLEDGE_PUBLIC_URL=http://127.0.0.1:19178
python -m uvicorn app.knowledge.api:app --host 127.0.0.1 --port 19178 --no-access-log
```

## 判分口径

开发集 32 题已经用于定位失败，只用于选配置。每项所需证据按题计一次，一题可有多个事实。开发指标要求状态正确并引用所有登记锚点；留出主指标要求结论答全、各自有据、适用条件正确且缺口描述准确，允许等价引文。两种指标分开报告。匿名机器评分使用相同本地模型的独立提示，对重复输出只评一次。它与答题模型可能共享偏差，抽样复核专门检查这个问题。

48 道新题分为单事实 12、跨文档 16、条件 8、部分可答 6、不可答 6。人审最多 12 对，按预先登记的差异分层抽样，不能用这 12 对推算总体正确率。离线首次读取的 4,096 上下文和 2,000 证据 token 单独对照分轮的 2,560+1,536 上下文和 1,250+750 证据 token。本次历史实验的分轮输出上限为 360+220，完整单轮为 360，比较时记录实际调用和实际 token。[冻结协议](../eval/fixtures/evidence_release/protocol.json) · [配对实验](../scripts/knowledge_release_eval.py) · [匿名评分](../scripts/knowledge_release_review.py)
