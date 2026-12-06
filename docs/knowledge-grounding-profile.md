# 逐句引文核查与问答延迟

> 历史实验记录。当前 DeepSeek 配置、实测质量和延迟请看 [README](../README.md#reader-acceptance)。本页历史得分不能作为当前阅读器的成绩。

员工问答继续使用原来的默认阅读器。每次调用 `POST /api/answers`，响应头 `Server-Timing` 提供匿名阶段耗时，单位为毫秒。离线核查工具接受员工保存的回答，逐个结论检查其自身附带的引文，可以定位到答案项、原句、原始证据 ID 和引文全文。[计时实现](../app/knowledge/timing.py) · [员工入口实测](../eval/results/knowledge/grounding-profile/demo.json)

## 引文核查能发现什么

真实回答曾同时声称“重试延迟设为零会恢复默认退避”和“设为零会禁用指数退避”。CPU 上的英语自然语言推断模型分别判为支持和矛盾。报告保留该句实际检查过的整组引用。分类以一句或一个编号步骤为单位，复合句要求所有细节均有据；工具检查结论，对整题遗漏的评估仍使用原有配对评分。超出模型上下文的样本显式计为未判。[原始回答](../eval/results/knowledge/grounding-profile/sample-answer.json) · [逐句结果](../eval/results/knowledge/grounding-profile/nli-sample.json) · [固定模型](https://huggingface.co/cross-encoder/nli-deberta-v3-small)

| 本地评分器与题集 | 三分类正确 | 检出无据或矛盾 | 有据陈述误报 |
|---|---:|---:|---:|
| historical reader 生成式评分，首轮 21 条测试陈述 | 8/21 | 14/14 | 7/7 |
| DeBERTa NLI，同一组 21 条 | 13/21 | 12/14 | 3/7 |
| DeBERTa NLI，新冻结的 6 份文档、18 条陈述 | 17/18 | 12/12 | 0/6 |

第二行用于比较已知样本。第三行覆盖另一组来源，每份文档提供一个有据、一个矛盾和一个证据不足的例子。三分类错的一条把明确矛盾判成了证据不足。参考标签由 AI 助手根据固定原文整理，包含真实答复和构造的对照；三例抽查由作者委托助手判定，未取得独立人工标签。类别比例是实验设计，不能用来估算员工问答的实际错误率。当前将结果用于离线排查与人工复核，自动拦截还需要更有代表性的样本和人工校准。[原生成式评分](../eval/results/knowledge/grounding-profile/grounding.json) · [同题比较](../eval/results/knowledge/grounding-profile/nli-development.json) · [独立确认与混淆矩阵](../eval/results/knowledge/grounding-profile/nli-confirmation.json)

## 在同一台机器上定位延迟

计时覆盖查询编码、权限内检索、证据装包、首次非空模型内容、模型调用和回执写入。模型服务返回的预填充、解码耗时另列；多次调用的耗时累加，首次内容从 API 请求开始计时。模型调用包括权限检查、等待本机推理服务、推理和读完响应流。这些嵌套时间不能相加。员工收到完整校验后的答复，首次模型内容是内部指标。

选择 8 道已有问题，含长答案、资料缺口、配置条件和流程题。正式测量前预热，同一身份交替请求两种提示，每问重复两轮，每份答复都重开回执。

| 指标 | 默认提示 | 简短提示候选 |
|---|---:|---:|
| 请求数、严格质量通过 | 16、13 | 16、15 |
| HTTP 或回执错误 | 0 | 1 次 502 |
| 客户端问答加回执中位数 | 3.13 秒 | 3.35 秒 |
| 累计模型调用时间 / 累计服务端总时间 | 99.46% | 99.35% |

按题和轮次配对，简短提示的延迟中位变化为慢 1.21%，未达到预设的降低 10% 且零错误标准。保留默认提示。两种提示都使用同一本机推理服务，运行时负载、缓存和抽样波动限制了对微小差值的解释。默认服务另做了五分钟 k6 开环验证，每分钟六次，31/31 答复及回执成功，零丢弃，31 次均采得服务端计时，端到端 P95 为 17.36 秒。该窗口用于检验可观测性和请求完整性。[冻结协议](../eval/results/knowledge/grounding-profile/protocol.json) · [配对结果](../eval/results/knowledge/grounding-profile/profile-summary.json) · [k6 原始窗口](../eval/results/knowledge/grounding-profile/load/answers-6pm-1.json)

## 本机复现

先完成 [README 的本机环境准备](../README.md#2-build-the-live-demo)。下面从仓库根目录调用同一个 CPU 编码器环境。评分模型使用固定修订和校验过的 safetensors 权重。问答进程无需加载评分模型。

```bash
PY="$PWD/.venv/bin/python"
OUT=$(mktemp -d)
export KNOWLEDGE_DATA="${KNOWLEDGE_DATA:-$PWD/.rag-local}"
export KNOWLEDGE_ENCODER_PYTHON="$KNOWLEDGE_DATA/encoder-env/bin/python"
export KNOWLEDGE_NLI_DIR="$KNOWLEDGE_DATA/nli"
"$PY" -m scripts.knowledge_assets nli "$KNOWLEDGE_DATA"
"$PY" -m scripts.knowledge_grounding benchmark --fixture eval/fixtures/knowledge_grounding_confirmation.json --out "$OUT/confirmation.json"
"$PY" -m scripts.knowledge_grounding audit --question 'With curl retrying a transfer, what happens when the configured retry delay is zero?' --answer eval/results/knowledge/grounding-profile/sample-answer.json --out "$OUT/answer-audit.json"
```

在单独终端为候选启动临时本机服务。默认服务与候选复用同一索引和模型；登录使用已注册的演示端口。

```bash
KNOWLEDGE_PUBLIC_URL=http://127.0.0.1:19174 "$PY" -m scripts.knowledge_profile candidate --url http://127.0.0.1:19174
# 从设置好 OUT、PY 的另一个终端运行
export KNOWLEDGE_PUBLIC_URL=http://127.0.0.1:19178
"$PY" -m scripts.knowledge_profile capture --url "$KNOWLEDGE_PUBLIC_URL" --compare http://127.0.0.1:19174 --out "$OUT/profile.jsonl"
"$PY" -m scripts.knowledge_profile cards --out "$OUT/profile.jsonl"
# 按卡片评分并保存到同目录 profile-grades.json，字段沿用阅读器验收报告
"$PY" -m scripts.knowledge_profile report --out "$OUT/profile.jsonl"
"$PY" -m scripts.knowledge_load --phase answers --server-defaults --rounds 1 --seconds 300 --per-minute 6 --workload eval/fixtures/knowledge_cross_load.json --out "$OUT/load"
```
