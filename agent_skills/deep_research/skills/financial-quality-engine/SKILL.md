# Financial Quality Engine (FQE)

description: 财务质量与盈利规范化引擎。先采集最新可验证财务事实（支持直接从 EVR `CanonicalFinancialLedger` 转换），再通过 `evr research fqe` 输出 `adjustments.json`、`red_flags.json`、`verdict.json` 与 `evidence.jsonl`。

## 核心目标

回答五个主观研究前置问题：
1. 报告利润是否可信
2. 经营现金流与自由现金流是否支撑利润
3. 报表附注中有哪些必须调整的一次性或口径项（`one_off_adjustments`）
4. 应计质量（Sloan）、资产负债表与治理结构是否存在红旗
5. 最终可否形成可信的 Normalized Earnings 口径供估值模型消费

## 执行步骤

1. **准备输入数据**
   - 推荐：直接使用 EVR 标准化账本执行 `evr research fqe --ledger <ledger.json> --case <case_dir>`。
   - 或参考 `src/equity_valuation_risk/deep_research/examples/sample_financial_facts.json` 构造 `financial_facts.json`，执行 `evr research fqe --input <facts.json> --case <case_dir>`。
2. **补充主观调账台账**
   - 核对年报/中报附注中的非经常性损益、重大减值转回、研发资本化异常，在 `one_off_adjustments[]` 中填入 `id / period / direction / amount / reason / source_refs / confidence` 后重跑。
3. **运行 QA 校验**
   - 执行 `evr research qa --case <case_dir>`，确保桥接对账、证据引用与版本契约全部通过。

## 输出契约

详见 `src/equity_valuation_risk/deep_research/contracts/fqe-output-contract.json` 与 `src/equity_valuation_risk/deep_research/rules/fqe_mvp_rules.json`。
