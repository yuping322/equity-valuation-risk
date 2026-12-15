# Deep Research QA

description: 对 `research_cases/case_YYYYMMDD_<ticker>/` 中的 FQE、CPE 及 EVR 量化底座产物执行证据链、契约与跨引擎一致性审计。

## 执行命令

```bash
evr research qa --case research_cases/case_YYYYMMDD_<ticker>
# 如需显式指定 EVR FundamentalVerdict 路径做跨引擎交叉校验：
evr research qa --case research_cases/case_YYYYMMDD_<ticker> --evr-verdict <verdict.json>
```

## 审计覆盖项

1. **FQE 审计**：必需文件齐全性、历史期数（< 5 年 Warning）、Normalized Earnings 桥接对账、五维分数与评级一致性、契约与规则版本一致性、红旗 `evidence_refs` 完整性。
2. **CPE 审计**：四件套完整性、高 severity 主张权威来源核验、`peer_clusters` 结构合法性、`verdict.json` 字段值域与防编造检查（禁止引入未在 `claims` 中出现的数字）。
3. **跨引擎一致性**：
   - `FQE × CPE` 主体标识一致性与方向张力检查。
   - `EVR FundamentalVerdict × FQE × CPE` 主体一致性、量化 Gate（`VETO / REDUCE`）与 FQE A 级/CPE `premium` 冲突预警、以及 Reverse DCF 高隐含增速与 `narrowing` 护城河背离提示。

## 判定标准

- 存在任意 `Critical` → `Fail`（CLI 退出码 `2`）
- 无 `Critical` 但存在 `Warning` → `Pass with Issues`（CLI 退出码 `0`）
- 仅 `Info` 或无问题 → `Pass`（CLI 退出码 `0`）
