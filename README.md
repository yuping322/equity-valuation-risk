# equity-valuation-risk

独立、自包含的基本面财务取证（`forensics`）、事件驱动风险监控（`risk_monitor`）与多模型内在价值评估（`valuation`）Python 引擎包。

## 开发指南

[企业基本面研究引擎 · 总体技术与设计文档](docs/FUNDAMENTAL_RESEARCH_DESIGN.md) 说明面向主观研究的产品边界、现有实现、财务数据口径、经营预测、估值归因与财报事件更新方案。后续开发可从[分阶段任务](docs/FUNDAMENTAL_RESEARCH_DESIGN.md#roadmap)和[验收用例](docs/FUNDAMENTAL_RESEARCH_DESIGN.md#tests)开始。

## 核心模块

| 模块 | 包路径 | 核心能力 |
|---|---|---|
| **Deep Research** | `equity_valuation_risk.deep_research` | 主观研究统一入口工作台（Case 管理、FQE 盈利质量与调账台账、CPE 竞争格局脚手架与同行定量种子、QA 证据链与 EVR 跨引擎审计）；Agent Skills 独立存放于 `agent_skills/` |
| **Valuation** | `equity_valuation_risk.valuation` | DCF、Comps、行业模型（金融/资源/项目融资/REIT/SaaS/VC）、Reverse DCF、二维敏感性矩阵、历史估值锚点、批量安全边际与快照 diff |
| **Risk Monitor** | `equity_valuation_risk.risk_monitor` | 9 维度 31 条风控规则引擎、公告/新闻/异动事件驱动重算、告警生命周期状态机、PIT 回放、组合风险聚合与 MCP 工具 |
| **Forensics** | `equity_valuation_risk.forensics` | 内生财务取证（OCF/NI 四象限、存贷双高、Sloan 应计、应收/存货剪刀差）、行业路由、同行截面标准化、因果红旗图与 `forensics_gate`（`PASS / WATCH / REDUCE / VETO`） |
| **Common** | `equity_valuation_risk.common` | 独立 Lixinger OpenAPI HTTP 客户端与 Token 解析、统一资源定位及可配置缓存/状态路径 |

## 安装

要求 Python >= 3.11。

```bash
# 基础安装（核心引擎 + CLI）
pip install -e .

# 含图表与开发测试依赖
pip install -e ".[charts,dev]"

# 含 AkShare 免费兜底数据源
pip install -e ".[all]"
```

## 快速开始（`evr` CLI）

### 1. 配置 Token（在线抓取时可选）

优先级：`--token` 参数 > 环境变量 `LIXINGER_TOKEN` > 当前/上级目录 `token.cfg` > `~/.config/equity-valuation-risk/token.cfg`。

可选环境变量：
- `EVR_CACHE_DIR`：自定义缓存目录（默认 `~/.cache/equity-valuation-risk`）
- `EVR_STATE_DIR`：自定义风控状态数据库目录（默认 `~/.local/state/equity-valuation-risk`）
- `EVR_RESEARCH_DIR`：自定义深度研究 Case 目录（默认当前目录下 `research_cases/`）

使用本地 qdata v2 时，将 `QDATA_ROOT` 设为包含 `snapshots/` 和 `canonical/` 的库根目录。
支持 `--qdata-dir` 的命令也可直接传入该目录或其 `snapshots/` 子目录。
显式参数优先，其次依次读取 `EVR_QDATA_SNAPSHOT_DIR`、`QDATA_SNAPSHOT_DIR`、`QDATA_ROOT`。

### 2. 常用命令（日常只需记住 5 条主命令）

```bash
# 1. 数据源健康与连通性自检（以 Tushare Pro 为主，无需 LIXINGER_TOKEN）
evr doctor --network

# 2. 周度多风格 A 股初筛 + 主观研判卡片（含 Track K 周期底部/困境反转与价格位置标签）
evr screen weekly --out-dir reports/weekly --watchlist config/core_watchlist.json

# 3. 财报时间窗两段式监控（fast=快评，full=三表就绪后正式重算一页纸摘要）
evr watch earnings --stage fast --state-dir .cache/evr_watch --out-dir reports/earnings --watchlist config/core_watchlist.json

# 4. 单股一键深度研究（自动拉数并生成 one_page_summary.md / ic_memo.md / manual_checklist.md）
evr research deep 600519.SH --case research_cases/600519

# 5. 主观投资逻辑与硬证伪台账（含人工裁决留痕）
evr thesis init --case research_cases/600519 --symbol 600519.SH --claim "高端白酒定价权稳固" --indicator "gross_margin>=0.85"
evr thesis review --case research_cases/600519 --persist
evr thesis decide --case research_cases/600519 --action maintain --rationale "批价稳定且现金流兑现"

# 6. 跨标的定期复核与轻量化股价刷新（锁定 WACC，仅重算赔率与隐含预期）
evr review --cases-dir research_cases
evr research refresh-prices --cases-dir research_cases --prices-json prices.json

# 7. FPE 原生交易限制契约导出（兼容 trading_restrictions/2.0）
evr export-fpe --input verdict.json --out restrictions_v2.json --format fpe_v2
```

> **可持续更新的单公司输入契约**：在 `<case>/inputs/` 下放置 `qualitative_facts.json`（核实后的附注/调账事实）与 `assumptions.json`（版本化三情景经营假设、压力冲击与披露前锁定预测），重跑 `evr research deep` 或 `evr watch earnings --stage full` 时会自动加载并生成情景区间、估值变化归因、压力测试与预测偏差对比。
>
> **GitHub Actions 定时运行**：仓库已内置 [weekly-screen.yml](.github/workflows/weekly-screen.yml)（每周六 20:00 北京时间）与 [earnings-watch.yml](.github/workflows/earnings-watch.yml)（工作日 18/20/22 点快评 + 08:00 正式重算）。只需在 GitHub 仓库 Secrets 中配置 `TUSHARE_TOKEN`，并在 [`config/core_watchlist.json`](config/core_watchlist.json) 填入你的核心自选/持仓代码即可自动产出 Markdown 报告（直接显示在 Actions Summary 并上传 Artifacts）。

#### 底层子模块独立命令

```bash
# 主观深度研究工作台（统一入口，各子模块亦可独立运行）
evr research run --ledger ./ledger.json --case research_cases/case_20260412_600519
evr research fqe --input src/equity_valuation_risk/deep_research/examples/sample_financial_facts.json --case research_cases/case_20260412_600519
evr research cpe-init --case research_cases/case_20260412_600519 --ticker 600519 --name 贵州茅台
evr research qa --case research_cases/case_20260412_600519

# 估值引擎：离线样例运行 / 在线单股估值 / 批量估值 / 快照对比
evr valuation run --input src/equity_valuation_risk/valuation/examples/sample_input.json --outdir ./val_out --no-charts
evr valuation fetch 600519 --market CN --out ./600519_input.json
evr valuation batch --targets ./targets.csv --outdir ./batch_out
evr valuation diff 600519 --cases-root ./cases

# 风险监控引擎：离线/在线扫描、事件更新与规则门禁
evr risk scan --watchlist 600519,000858 --as-of-date 2026-04-12 --mode engine_only --offline
evr risk event-update --watchlist 600519 --event-window 3d --mode engine_only --offline
evr risk validate-rules
evr risk lint-rules

# 财务取证引擎：样例 JSON / 在线单股 / 批量黑名单
evr forensics --input src/equity_valuation_risk/forensics/examples/sample_input.json --output-dir ./ff_out
evr forensics --symbol 600519.SH --output-dir ./ff_out
```

## 验证与 CI 门禁

```bash
# 规则 Schema 校验与语义/AST Lint
evr risk validate-rules
evr risk lint-rules

# 单进程运行全量测试（含独立性静态审计 + 三模块单元测试与集成测试）
LIXINGER_TOKEN="" pytest -v tests/
```

GitHub Actions 工作流见 [`.github/workflows/ci.yml`](.github/workflows/ci.yml)，在 Python 3.11 / 3.12 上自动执行 6 道门禁。

## 来源与架构说明

本项目从 `yuping322/lixinger-openapi`（commit `f630277`）迁出并完全解耦，详细溯源与目录映射见 [`docs/MIGRATION_PROVENANCE.md`](docs/MIGRATION_PROVENANCE.md)。
