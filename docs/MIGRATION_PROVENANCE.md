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
