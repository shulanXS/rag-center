# 连接池与员工网页复验

## 源码与测量版本

[指标与旧版本对照](../RESULTS.md#有界连接池与网页恢复复验) · [源码校验和](environment.json) · [增量 Git bundle](source.bundle)。在包含基线提交 `3c4b228708f350ef934dcd29e70fe452c0563d4d` 的副本里可恢复两个实验版本。

```bash
git bundle verify eval/results/policy_refactor/pool/source.bundle
git fetch ./eval/results/policy_refactor/pool/source.bundle 'refs/heads/*:refs/policy-experiments/*'
git show refs/policy-experiments/pool-formal:app/policy/storage.py
git show refs/policy-experiments/pool-candidate:scripts/policy_portal_check.py
```

`pool-formal` 对应六轮负载。最终验收版 `pool-candidate` 增加了浏览器回执恢复、验收用例及逐轮诊断命令。两版使用相同的服务连接池、提问热路径和 k6 到达脚本；最终版将原有提问请求头的校验提取为共享函数。

## 独立复跑五分钟试验

完成[共用启动步骤](../README.md#reproduce-the-dispatch-experiment)后，在隔离副本的同一个 shell 中运行以下命令。每种投递模式各三轮五分钟，每秒 10 个问题。每个常驻进程的 psycopg 连接池上限为 10。[连接池文档](https://www.psycopg.org/psycopg3/docs/advanced/pool.html)

```bash
mkdir -p "$OUT/formal"
.venv/bin/python -c 'from scripts.policy_pilot import run; import sys; run("-m","scripts.policy_dispatch_benchmark","run",sys.argv[1],sys.argv[2],"--seconds","300","--rates","10","--repeats","3")' "$K6" "$OUT/formal"
python3 scripts/summarize_policy_dispatch.py "$OUT/formal" "$OUT/summary.json"
.venv/bin/python -c 'from scripts.policy_pilot import run; import sys; run("-m","scripts.policy_dispatch_benchmark","diagnose",sys.argv[1],sys.argv[2])' "$OUT/formal/load.json" "$OUT/connections.json"
```

`formal/*.jsonl.gz` 保存持久任务 ID、状态和服务端时间。`summary.json` 汇总每轮 p95 并取三轮中位数，列出仅服务器完成和客户端观察到完成两种计数。`connections.json` 逐轮读取该批任务首次写入到最后完成期间的 PostgreSQL 日志，记录配置上限、耗尽行数及连接采样峰值。逐秒采样可能遗漏瞬时峰值。

## 单独验收问答、权限与浏览器

在固定到达率实验结束后运行功能验证，避免角色变更和额外负载影响数据。设置 `POLICY_BASELINE_REPORT` 为原版员工 API 同一业务日期的 `paired.json`，复验版会检查问题及标准的校验和。

```bash
export POLICY_REPORT_DIR="$OUT/acceptance"
python3 scripts/policy_pilot.py verify
uv run --no-project --with playwright==1.60.0 python -m playwright install --with-deps --only-shell chromium
uv run --no-project --with playwright==1.60.0 python -m scripts.policy_portal_check "$OUT/browser.json" --business-date 2026-12-04
.venv/bin/python -c 'from scripts.policy_pilot import run; import sys; run("-m","scripts.policy_delivery_drill","run",sys.argv[1])' "$OUT/delivery_fault.json"
```

可用 `--chromium /path/to/chrome-headless-shell` 指定已安装的浏览器。故障恢复脚本会中断本项目的 Redis 和测试 worker，请在隔离栈空闲时运行。[浏览器断言](browser.json) · [故障恢复记录](delivery_fault.json)

完整 pytest 命令使用隔离 PostgreSQL 和仓库默认测试搜索索引。员工问答使用独立索引 `policy_pilot_chunks`。

```bash
TEST_DATABASE_URL=postgresql+psycopg://postgres:synthetic-local-only@127.0.0.1:18767/policy_pilot \
ELASTICSEARCH_URL=http://127.0.0.1:18769 REQUIRE_INTEGRATION_DB=1 \
LANGFUSE_ENABLED=false RAGAS_DO_NOT_TRACK=true .venv/bin/python -m pytest -q
python3 scripts/policy_pilot.py stop
```
