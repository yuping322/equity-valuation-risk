# Deep Research — 主观研究统一工作台

`equity_valuation_risk.deep_research` 是面向主观基本面研究的统一入口工作台（纯 Python 引擎，无大模型即可独立运行），同时保持 `core`、`valuation`、`risk_monitor`、`forensics`、`fqe`、`cpe`、`qa` 每个模块均可独立执行。

## 核心能力

- **统一 Case 工作台（`case.py`）**：将个股研究沉淀至 `research_cases/case_YYYYMMDD_<ticker>/`（支持 `EVR_RESEARCH_DIR` 环境变量覆盖），通过 `integrated/manifest.json` 追踪各独立模块运行状态。
- **FQE 财务质量引擎（`fqe.py`）**：输出规范化盈利桥接（`adjustments.json`）、单期/连续趋势红旗（`red_flags.json`）、五维评分与评级（`verdict.json`）及可回溯证据流（`evidence.jsonl`）。支持手工/外部 `financial_facts.json` 或直接由 EVR `CanonicalFinancialLedger` 自动转换（默认 `annual_only=True`，仅选取年报 `-12-31` 期间避免中报/季报同比口径失真）。
- **CPE 竞争格局引擎（`cpe.py`）**：提供四件套契约脚手架（`market_map` / `peer_clusters` / `claims` / `verdict`）及基于 EVR `CanonicalFinancialLedger` 的同行定量对标 `claims` 草案自动生成（`cpe-seed`），增量合并、绝不覆盖研究员手工确认的主张。
- **Deep Research QA（`qa.py`）**：审计 FQE 桥接对账与版本治理、CPE 高 severity 权威来源与防编造约束，以及 **EVR `FundamentalVerdict` × FQE × CPE** 跨引擎一致性。
- **主观投研备忘录（`presentation/research_memo.py`）**：自动汇总 `evr_core` + `FQE` + `CPE` + `QA` 产出 `integrated/ic_memo.md`。
- **代码与 Agent Skills 分离**：纯代码引擎在 `src/equity_valuation_risk/deep_research/`，AI 助手工作流提示词与联网取证规范独立存放在顶层 `agent_skills/deep_research/`。

## 常用 CLI（`evr research`）

```bash
# 1. 统一入口：基于 EVR ledger 一键运行 EVR Core + FQE + 可选 CPE 同行对标 + QA + IC Memo
evr research run --ledger ledger.json --case research_cases/case_20260412_600519

# 2. 独立初始化 Case 工作空间
evr research init 600519 --name 贵州茅台 --as-of 2026-04-12

# 3. 独立运行 FQE（支持 financial_facts.json 或直接输入 EVR ledger.json）
evr research fqe --input src/equity_valuation_risk/deep_research/examples/sample_financial_facts.json --case research_cases/case_20260412_600519
evr research fqe --ledger ledger.json --case research_cases/case_20260412_600519

# 4. 独立初始化 CPE 四件套模板 / 注入同行定量对标草案
evr research cpe-init --case research_cases/case_20260412_600519 --ticker 600519 --name 贵州茅台
evr research cpe-seed --case research_cases/case_20260412_600519 --ledger subject.json --peers peer1.json peer2.json

# 5. 独立运行 QA（自动检测 raw/evr/verdict.json 做跨引擎一致性审计）
evr research qa --case research_cases/case_20260412_600519

# 6. 汇总生成主观投研备忘录（integrated/ic_memo.md）
evr research memo --case research_cases/case_20260412_600519
```

## 批量验证脚本（`scripts/run_deep_research_batch.py`）

仓库内置支持断点续跑、SQLite 缓存与速率限制的批量跑批脚本，适用于本地大样本（100 / 300 / 1,000+ 股票）策略验证：

```bash
# 基于中证 300 / 500 / 1000 成分股运行 1,000 支非金融 A 股验证（支持中途中断自动续跑）
python3 scripts/run_deep_research_batch.py \
  --source csindex \
  --indices 000300,000905,000852 \
  --count 1000 \
  --exclude-financial \
  --workers 4 \
  --rate-limit 4.0 \
  --out-csv research_cases/deep_research_1000_results.csv

# 或基于自定义标的列表文件（.txt / .csv / .json）运行
python3 scripts/run_deep_research_batch.py \
  --source file \
  --symbols-file ./my_watchlist.txt \
  --workers 4
```
