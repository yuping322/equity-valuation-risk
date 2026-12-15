# Competitive Positioning Engine (CPE) — Evidence-First

description: 竞争格局与护城河引擎。定义比较空间、构建 `peer_clusters`，遵循 web-grounded evidence-first 原则产出 `market_map.json / peer_clusters.json / claims.json / verdict.json`。

## 硬约束

1. **先取证，后推断，再写结论**：严禁使用模型记忆编造份额、增速或财务数据；缺少可验证来源时设为 `null` 或降级为 `tentative`。
2. **先定量起底，再联网补证据**：
   - 先运行 `evr research cpe-init --case <case_dir> --ticker <ticker>` 生成四件套契约骨架。
   - 如已有同行 `CanonicalFinancialLedger`，运行 `evr research cpe-seed --case <case_dir> --ledger <subject.json> --peers <peer1.json> ...` 自动注入同行定量对标 `claims` 草案。
   - 再按 `references/web-grounded-sourcing-playbook.md` 采集公司年报/官网、监管/交易所公告、行业协会与高质量媒体证据。
3. **证据门禁要求**：
   - 高 severity 主张（`severity == "high"`）至少提供 2 条 `supporting_evidence`，且至少 1 条来自官方或监管/行业协会来源（`official_company / regulator / industry_association`）。
   - `verdict.json` 只能综合已被 `claims.json` 支持的结论，不得引入未在 `claims.json` 中出现的新数字。

## 参考契约与样例

- 契约：`src/equity_valuation_risk/deep_research/contracts/cpe-output-contract.json`
- 样例：`src/equity_valuation_risk/deep_research/examples/catl_300750/`
- 取证手册：`references/web-grounded-sourcing-playbook.md`
