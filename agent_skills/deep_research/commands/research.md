---
description: 主观深度研究统一入口：初始化 Case 工作空间，按需串联 EVR 量化底座、FQE 盈利质量、CPE 竞争格局与 QA 证据链审计
argument-hint: "[ticker] [as_of_date]"
---

作为个股主观研究的统一编排工作流，所有产物统一沉淀至 `research_cases/case_YYYYMMDD_<ticker>/`（可通过环境变量 `EVR_RESEARCH_DIR` 覆盖）。各底层模块均支持独立运行，按研究需求自由组合：

1. **初始化与定量底座（可选）**：
   - 如已有 `CanonicalFinancialLedger` JSON，运行统一入口命令：
     `evr research run --ledger <ledger.json> --case research_cases/case_YYYYMMDD_<ticker>`
   - 如仅做 FQE 或从头手工建档，运行：`evr research init <ticker> --as-of YYYY-MM-DD`
2. **盈利质量与主观调账（FQE）**：
   - 加载 `financial-quality-engine` skill，补充附注级 `one_off_adjustments` 与治理事实，执行 `evr research fqe --case <case_dir> --input <facts.json>`。
3. **竞争格局与护城河（CPE）**：
   - 加载 `competitive-positioning-engine` skill，先通过 `evr research cpe-init` / `evr research cpe-seed` 建立骨架与同行定量对标草案，再按 `web-grounded-sourcing-playbook.md` 联网取证补全四件套 JSON。
4. **跨引擎 QA 门禁**：
   - 加载 `deep-research-qa` skill，运行 `evr research qa --case <case_dir>`，核查 FQE、CPE 及 EVR 量化门禁之间的证据链与一致性。
5. **生成主观投研备忘录（IC Memo）**：
   - 运行 `evr research memo --case <case_dir>`，将 EVR 量化底座、FQE、CPE 与 QA 结果汇总渲染为 `integrated/ic_memo.md`。

硬约束：
- 先落盘机器可读 JSON 中间产物，再撰写面向投资者的 Markdown 结论。
- 事实、推断、结论严格分层；无可验证最新数据时必须标注 `null` 或 `tentative`，禁止用模型记忆补数。
