# Migration Provenance

本文件按跨仓库约定记录 `equity-valuation-risk` 的初始迁出溯源与改造清单。

## 上游来源

- **源仓库**：`https://github.com/yuping322/lixinger-openapi`
- **基线 Commit**：`f630277`（`Merge pull request #40 from yuping322/sync/2026-12-14-eeg-v2-ff-v27`）
- **迁出日期**：`2026-12-14`
- **初始化方式**：作为独立新项目干净初始化（`v0.1.0`），不保留原仓无关文档与历史提交

## 模块映射

| 原路径（`lixinger-openapi`） | 新路径（`equity-valuation-risk`） | 说明 |
|---|---|---|
| `.claude/plugins/valuation/{adapters,core,reporting}` | `src/equity_valuation_risk/valuation/{adapters,core,reporting}` | 统一包命名空间，清理 `/dev/shm` 硬编码缓存 |
| `.claude/plugins/valuation/valuation_cli.py` | `src/equity_valuation_risk/valuation/cli.py` | 接入 `evr valuation` |
| `.claude/plugins/valuation/skills/{vc-startup-model,peer-analysis}/scripts/*.py` | `src/equity_valuation_risk/valuation/models/` | 转为正规 Python 子模块 |
| `.claude/plugins/valuation/skills/company-valuation/examples/*.json` | `src/equity_valuation_risk/valuation/examples/` | 打包为包内样例资源 |
| `.claude/plugins/valuation/tests/` + `skills/company-valuation/scripts/test_auto_valuation.py` | `tests/valuation/` | 收口到顶层 pytest 套件，新增 `test_validate_sample.py` |
| `.claude/plugins/risk-monitor/skills/risk-signal-engine/{data,engine,rules,fixtures}` | `src/equity_valuation_risk/risk_monitor/{data,engine,rules,fixtures}` | `lixinger_adapter.py` 彻底切断对 `query_data` 的隐式依赖，改用 `common.lixinger_client` |
| `.claude/plugins/risk-monitor/orchestrator/*` + `skills/risk-monitor-orchestrator/dispatcher.py` | `src/equity_valuation_risk/risk_monitor/orchestrator/` | 默认状态/缓存迁移至 `EVR_STATE_DIR` / `EVR_CACHE_DIR` |
| `.claude/plugins/risk-monitor/skills/risk-signal-engine/scripts/{validate_rules,lint_rules}.py` | `src/equity_valuation_risk/risk_monitor/validation/` | 接入 `evr risk validate-rules` / `lint-rules` 及 pytest |
| `.claude/plugins/risk-monitor/state/api_cache.sqlite` | **已剔除** | 不纳入版本控制 |
| `.claude/plugins/risk-monitor/tests/*.py` | `tests/risk_monitor/` | 移除 `sys.path.insert`，统一包导入 |
| `.claude/plugins/fundamental-forensics/{adapters,engine,contracts,examples}` | `src/equity_valuation_risk/forensics/{adapters,engine,contracts,examples}` | 复用 `common.lixinger_client.resolve_lixinger_token` |
| `.claude/plugins/fundamental-forensics/tools/build_forensics_outputs.py` | `src/equity_valuation_risk/forensics/cli.py` | 接入 `evr forensics` |
| `.claude/plugins/fundamental-forensics/scripts/*.py` | `scripts/forensics_benchmarks/` | 清理 `/working_dir/...` 绝对路径与 `sys.path.insert` |
| `.claude/plugins/fundamental-forensics/tests/*.py` | `tests/forensics/` | 移除 `sys.path.insert`，统一包导入 |

## 已消除的耦合与工程债

1. **彻底断开源仓 `query_data` 依赖**：由 `src/equity_valuation_risk/common/lixinger_client.py` 独立实现重试、Token 解析与 POST 请求，并由 `tests/common/test_repo_isolation.py` 在 CI 中永久锁定。
2. **消除命名空间冲突**：原 `adapters`、`engine`、`core`、`reporting`、`data` 全部收敛至 `equity_valuation_risk.{valuation,risk_monitor,forensics}`，实现全仓单进程 `pytest -v tests/`。
3. **清理运行态产物与硬编码路径**：剔除 `api_cache.sqlite`、`/dev/shm/valuation_peers_cache` 与 `/working_dir/...` 绝对路径。


## 增量迁入：Deep Research（主观研究统一工作台）

- **源仓库**：`https://github.com/mycomgroup/lixinger-openapi`（`.claude/plugins/deep-research` + `docs/deep_research_product_design.md`）
- **迁入日期**：`2026-12-14`
- **架构原则**：代码引擎与 Agent Skills 彻底分离（无大模型亦可独立运行）；`deep_research` 作为主观研究统一入口，各底层模块（`core` / `valuation` / `risk_monitor` / `forensics` / `fqe` / `cpe` / `qa`）保持完全独立运行能力。

| 原路径（`mycomgroup/lixinger-openapi`） | 新路径（`equity-valuation-risk`） | 说明 |
|---|---|---|
| `.claude/plugins/deep-research/skills/financial-quality-engine/scripts/fqe_mvp.py` | `src/equity_valuation_risk/deep_research/fqe.py` | 重构为正规包模块，接入 `common.paths` 与 `manifest.json` |
| `.claude/plugins/deep-research/skills/financial-quality-engine/rules/fqe_mvp_rules.json` | `src/equity_valuation_risk/deep_research/rules/fqe_mvp_rules.json` | 纳入 `pyproject.toml` package-data |
| `.claude/plugins/deep-research/skills/*/references/*-output-contract.json` | `src/equity_valuation_risk/deep_research/contracts/` | 统一收口 FQE / CPE 输出契约 |
| `.claude/plugins/deep-research/skills/*/examples/`（含 `outputs/*.json`） | `src/equity_valuation_risk/deep_research/examples/`（含 `sample_fqe_outputs/`） | 迁入茅台财务事实样例、FQE 基线输出样例与宁德时代 CPE 四件套样例 |
| `.claude/plugins/deep-research/skills/deep-research-qa/scripts/deep_research_qa.py` | `src/equity_valuation_risk/deep_research/qa.py` | 修复原仓合并冲突 bug，新增 EVR `FundamentalVerdict` 跨引擎一致性审计 |
| 新增模块 | `src/equity_valuation_risk/deep_research/{case,cpe,bridge,cli}.py` | 统一 Case 工作台、CPE 同行定量种子、EVR Ledger→FQE 年报口径桥接（`annual_only=True`）与 `evr research` CLI |
| 新增展示与 MCP 桥接 | `src/equity_valuation_risk/presentation/research_memo.py` & `agent_bridge/mcp_tools.py` | 新增主观投研备忘录渲染（`ic_memo.md`）与 5 个 FastMCP 工具 |
| 新增批量验证脚本 | `scripts/run_deep_research_batch.py` | 支持中证指数成分股或本地标的列表的可断点续跑大样本验证 |
| `.claude/plugins/deep-research/{commands,skills/*.md}` | `agent_skills/deep_research/` | 独立 Agent Skills 目录，所有执行命令指向 `evr research` |
| `.claude/plugins/deep-research/.claude-plugin/plugin.json` | **已剔除** | Claude 插件元数据，由 `agent_skills/README.md` 替代 |
| `docs/deep_research_product_design.md` + 插件 `README.md` | `docs/deep_research/{deep_research_product_design,README,web-grounded-sourcing-playbook}.md` | 沉淀产品设计文档、CLI 手册与联网取证规范 |
| CI 门禁更新 | `.github/workflows/ci.yml` | Gate 1 与 Gate 6 补充 `evr research` CLI 帮助与离线端到端冒烟校验 |
