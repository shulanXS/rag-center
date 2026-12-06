# 有输出上限的 RAG 阅读器

员工从默认入口提问时，服务在 4,096 token 的上下文内读取有权限的证据，按问题各部分给出结论、引文或资料缺口。原实现的首轮生成上限为 360 token，遇到较长的结构化答案时，模型有时会在 JSON 数组中途停下。这个问题可以在本机真实登录后复现。[原始 EOF 与 token 记录](../eval/results/knowledge/evidence-release/invalid-outputs-results.json) · [修复前的八次员工请求](../eval/results/knowledge/reader-output-budget/before-handoff.json)

## 默认请求的处理

1. 服务记录模型的停止原因和实际输入、输出 token。通常由原来的提示词、证据包和结构化生成完成问答。若 JSON 在最后一个可用 token 合法结束，并且结论引用了编号操作步骤，服务将同一来源中已入包的连续步骤显示在对应结论中。[阅读器](../app/knowledge/reader.py) · [Ollama Chat API](https://docs.ollama.com/api/chat)
2. 若模型报告长度耗尽，同时校验器检测到不完整 JSON，服务在本次请求的截止时间内最多再调用一次阅读器。它把同一批授权证据交给模型，只要求按问题返回状态、主题和证据编号。服务用原文构成回答。恢复输出最多使用剩余上下文中的 1,536 token，并预留 64 token 给消息模板。每次调用单独记账。[证据选择和预算](../app/knowledge/reader.py)
3. 恢复调用再次检查输入权限。无效编号、其他格式错误和超时仍走各自的错误路径。服务只在最终权限检查成功后写回执。缺口、撤权及预留补检索预算均有回归测试。[授权和模型流](../app/knowledge/service.py) · [回执事务](../app/knowledge/api.py) · [回归测试](../tests/test_knowledge_reader_budget.py)

开发时也实测了直接放宽输出预算和重新生成摘要。前者能返回完整 JSON，但有一份答案写出认领和标记完成两个动作，对应项目的引文却跳过了这两行。后者把建议使用宏的条件与自动取消分配的条件混在了一起。最终恢复路径让模型选择证据，由服务显示原文；代价是长列表可能重复，且触发恢复的请求要支付第二次推理成本。[扩大预算的原始回答](../eval/results/knowledge/reader-output-budget/development/elastic-budget.json) · [再次生成摘要的原始回答](../eval/results/knowledge/reader-output-budget/development/prose-retry.json)

## 问答质量

| 员工请求 | 旧版 | 修复版 | 判分口径 |
|---|---:|---:|---|
| 已知截断回归，连续 8 次 | 8 次 HTTP 502 | 8/8 有行动步骤、引文和有效回执 | 逐条检查离岗记录、接手认领、记录更新和完成交接 |
| 24 道普通新题 | 14/24 | 14/24 | 所有必要事实由该项引文支持，状态和资料缺口正确 |
| 6 道额外的长答案新题 | 0/6，含 2 次 HTTP 502 | 2/6，全部返回有效回执 | 同一严格判分，覆盖多个操作步骤和代码配置 |

两组新题总计 30 对。两道由失败转为通过，没有原先通过而本次失败的配对；两版各有 6 份答复包含未获该项引文支持的说法。普通组全部在首次调用完成。长答案组在客户应急复盘和 HTTPX 四类超时配置上触发了恢复，两份回答都通过逐项核对。其余长题仍有遗漏或引文不足，例如回答列出了几类电话的用途却漏掉时长。[普通组逐项评分](../eval/results/knowledge/reader-output-budget/grades.json) · [普通组配对结果](../eval/results/knowledge/reader-output-budget/quality.json) · [长答案逐项评分](../eval/results/knowledge/reader-output-budget/long-form/grades.json) · [长答案配对结果](../eval/results/knowledge/reader-output-budget/long-form/quality.json)

题面、必要事实、来源和预期缺口先于各组运行冻结，实际服务只接收问题。普通组覆盖单事实、多事实、条件、部分可答、不可答。长答案题集在最后一次正文渲染修正前冻结，实际执行的阅读器版本以顶层运行登记为准。两个构建在相同账号下交替先后运行，语料为 35 份公开文档、397 个块。AI 助手对去除版本名字的答案逐项核对，相同卡片只评一次。这次评价能检出样本内退化，样本量不足以估计企业流量的总体正确率。[原始员工答复](../eval/results/knowledge/reader-output-budget/paired.jsonl) · [长答案原始员工答复](../eval/results/knowledge/reader-output-budget/long-form/paired.jsonl)

## 单机开放到达负载

在同一台 RTX 5070 Laptop GPU 工作站上，沿用历史对照的六题混合负载。每轮运行五分钟，每分钟六次真实 OIDC 员工问答。成功条件包含回执重开。

| 窗口 | 完成 | 失败 | 丢弃 | 问答及回执 P95 |
|---|---:|---:|---:|---:|
| 1 | 31 | 0 | 0 | 11.65 秒 |
| 2 | 30 | 0 | 0 | 11.70 秒 |
| 3 | 30 | 0 | 0 | 12.01 秒 |

三轮合计 91/91，历史同负载为 75/90。第一轮在窗口边界多发了一个请求。全部 15 次交接题都在第 360 个 token 合法结束，正文均含关键步骤，三轮共重开了 91 份不同回执。这组三轮中第二次模型调用的次数是零。[逐窗口指标及各题计数](../eval/results/knowledge/reader-output-budget/acceptance.json) · [实际回答与回执](../eval/results/knowledge/reader-output-budget/load/) · [历史负载](../eval/results/knowledge/evidence-release/load-report.md)

延迟仍有代价。取三轮各自 P95 的中位数，普通题从历史的 3.77 秒升至 11.77 秒，复合题从 5.12 秒变为 4.13 秒。旧的不超过 1.2 倍普通题 P95 的门槛仍未满足。历史延迟只统计成功的任务，曾返回 502 的请求没有进入旧版延迟分布。[延迟与旧门槛核对](../eval/results/knowledge/reader-output-budget/acceptance.json)

另加一个五分钟窗口，将混合负载中的两题换成已触发截断的长题，保持每分钟六次和同一单卡环境。31 个请求全部完成，零失败、零丢弃。10 个长题请求实际触发第二次模型调用，10/10 回执中的结论和引文与已匿名判为通过的两张卡片逐字匹配。此窗口 P95 为 31.72 秒。四个窗口合计完成 122 个请求。[新增负载](../eval/results/knowledge/reader-output-budget/recovery-workload.json) · [恢复次数与质量核对](../eval/results/knowledge/reader-output-budget/recovery-load/audit.json)

已在本机员工演示入口重新登录，验证回答回执可以重开、三条引文可到达原文、另一身份重开该回执得到 404。[演示入口](http://127.0.0.1:19178/) · [实际入口验收记录](../eval/results/knowledge/reader-output-budget/demo.json)

**English résumé bullet**

- Built bounded recovery for truncated structured outputs in a permission-aware RAG service, reducing failed answer-and-receipt requests from 15/90 to 0/91 at six requests per minute on one GPU, with no previously passing answers lost across 30 paired evaluation questions.

## 复现

沿用留出实验的 PostgreSQL 数据库、索引、数据目录、编码服务、模型和本地 OIDC realm。两个回调端口需预先登记。模型摘要、分词器摘要、语料摘要和本次代码指纹可与归档记录核对。[留出环境准备](knowledge-evidence-release.md) · [本次运行环境](../eval/results/knowledge/reader-output-budget/environment.json) · [本次代码与题集摘要](../eval/results/knowledge/reader-output-budget/registration.json)

在仓库根目录运行下列命令，分别在两个终端启动服务。控制组在临时目录中导入归档代码，两组复用同一索引和模型。

```bash
ROOT="$PWD"
PY="$ROOT/.venv/bin/python"
CONTROL=$(mktemp -d)
unzip -q eval/results/knowledge/evidence-release/evaluated-code.zip -d "$CONTROL"
export KNOWLEDGE_RETRIEVAL_MODE=dense KNOWLEDGE_EVIDENCE_POLICY=ranked
export KNOWLEDGE_SUPPLEMENT_POLICY=off KNOWLEDGE_ANSWER_STYLE=itemized
# 终端一（沿用上述环境）
(cd "$CONTROL" && KNOWLEDGE_PUBLIC_URL=http://127.0.0.1:19178 "$PY" -m uvicorn app.knowledge.api:app --host 127.0.0.1 --port 19178)
# 终端二（仓库根目录，同一组环境变量）
KNOWLEDGE_PUBLIC_URL=http://127.0.0.1:19175 .venv/bin/python -m uvicorn app.knowledge.api:app --host 127.0.0.1 --port 19175
```

从第三个终端运行验收。每次使用空目录保存原始回答和 k6 窗口。盲评时只打开各组的 `cards.json`，核对每项结论与其附带引文。为每个卡片键记录 `facts_and_gap_complete`、`unsupported` 两个布尔值和 `reason`，保存为同目录的 `grades.json`。已归档评分可以在输出完全相同的卡片上复用。[普通新题和事前标准](../eval/fixtures/knowledge_reader_budget.json) · [长答案题](../eval/fixtures/knowledge_reader_budget_long.json)

```bash
export KNOWLEDGE_PUBLIC_URL=http://127.0.0.1:19175
export KNOWLEDGE_ISSUER=http://127.0.0.1:19176/realms/policy-pilot
export K6=/tmp/rag-knowledge/k6
OUT=$(mktemp -d)
PY="$PWD/.venv/bin/python"
"$PY" -m scripts.knowledge_reader_budget handoff --arm before --out "$OUT"
"$PY" -m scripts.knowledge_reader_budget handoff --arm after --out "$OUT"
"$PY" -m scripts.knowledge_reader_budget paired --fixture eval/fixtures/knowledge_reader_budget_long.json --out "$OUT/long-form"
"$PY" -m scripts.knowledge_reader_budget paired --out "$OUT"
"$PY" -m scripts.knowledge_load --phase answers --server-defaults --rounds 3 --seconds 300 --per-minute 6 --workload eval/fixtures/knowledge_cross_load.json --out "$OUT/load"
"$PY" -m scripts.knowledge_load --phase answers --server-defaults --rounds 1 --seconds 300 --per-minute 6 --workload eval/results/knowledge/reader-output-budget/recovery-workload.json --out "$OUT/recovery-load"
# 两组匿名评分就绪后
"$PY" -m scripts.knowledge_reader_budget summary --out "$OUT"
"$PY" -m scripts.knowledge_reader_budget summary --fixture eval/fixtures/knowledge_reader_budget_long.json --out "$OUT/long-form"
"$PY" -m scripts.knowledge_reader_budget verify --out "$OUT"
```

计时区间包含问答和回执重开。三个独立窗口均先登录、预热，再按固定速率发送只含问题的员工请求。窗口结束后再次读取同一批回执，逐题核对测到的内容。核对工具会在失败、丢到达、缺回执或关键回归失效时以非零状态退出。[k6 负载](../scripts/bench/knowledge_arrivals.js) · [验收工具](../scripts/knowledge_reader_budget.py) · [k6 开环模型](https://grafana.com/docs/k6/latest/using-k6/scenarios/executors/constant-arrival-rate/)
