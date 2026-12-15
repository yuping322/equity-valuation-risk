---
description: 对 research case 的中间产物进行 QA（期间一致性、桥接对账、证据引用、时效完整性与 EVR 跨引擎一致性）
argument-hint: "[case_path]"
---

Load the `deep-research-qa` skill and audit the provided case outputs.

QA focus includes:
- FQE normalized earnings bridge reconciliation, score bounds, rules/schema versions, and red-flag evidence references.
- CPE four-file contract completeness, high-severity claim authoritative sourcing, and no unbacked numeric claims in `verdict.json`.
- Cross-engine consistency across FQE, CPE, and EVR `FundamentalVerdict` (when `raw/evr/verdict.json` or `--evr-verdict` is present).

CLI execution:
```bash
evr research qa --case research_cases/case_YYYYMMDD_<ticker>
```
