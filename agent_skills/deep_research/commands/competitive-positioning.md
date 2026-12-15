---
description: 运行竞争格局引擎（CPE），先采集最新可验证数据，再输出 market map / peer clusters / claims / verdict
argument-hint: "[company]"
---

Load the `competitive-positioning-engine` skill.

Hard constraints:
- Collect latest verifiable evidence first (Tier 1 > Tier 2 > Tier 3), then generate the four JSON files under `<case>/competitive_positioning/`.
- Time-sensitive facts must include `source` and `as_of_date`.
- If fresh verifiable data is unavailable, downgrade to `tentative`/`null` instead of filling with model memory.
- `verdict.json` must only summarize evidence-backed claims.

CLI execution:
```bash
# 初始化四件套模板
evr research cpe-init --case research_cases/case_YYYYMMDD_<ticker> --ticker <ticker>
# 可选：基于 EVR ledger 注入同行定量对标草案
evr research cpe-seed --case research_cases/case_YYYYMMDD_<ticker> --ledger <subject.json> --peers <peer1.json> <peer2.json>
```
