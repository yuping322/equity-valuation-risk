---
description: 运行财务质量引擎（FQE），先采集最新可验证财务事实，再输出 normalized earnings / red flags / verdict
argument-hint: "[company]"
---

Load the `financial-quality-engine` skill and produce machine-readable intermediate outputs (JSON) first via `evr research fqe`.

Hard constraints:
- Financial facts should be refreshed to the requested `as_of_date` before scoring (via EVR providers / `CanonicalFinancialLedger` or verified filings).
- Time-sensitive inputs must include source notes and `as_of_date`.
- If fresh verifiable data is missing, keep fields `null`/insufficient and avoid model-filled pseudo-facts.

CLI execution:
```bash
evr research fqe --input <financial_facts.json> --case research_cases/case_YYYYMMDD_<ticker>
# 或直接从 EVR ledger 转换并执行：
evr research fqe --ledger <ledger.json> --case research_cases/case_YYYYMMDD_<ticker>
```
