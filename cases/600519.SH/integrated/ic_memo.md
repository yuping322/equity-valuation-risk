# 基本面研究工作底稿（Model Draft）：贵州茅台（600519.SH）

> **使用说明**：本底稿由自动化量化模型与规则引擎生成，属于待人工尽调的初筛研究线索，不构成买方投委会（IC）正式投资评级。

- **研究基准日**：`2026-12-25`

## 核心结论总览

| 维度 | 状态 / 结论 |
|---|---|
| EVR 量化门禁 | PASS |
| Forensics 财务排雷 | PASS (score=18.8, Low, haircut=0%) |
| Risk Monitor 交易风控 | PASS (max_severity=clear, triggered=0) |
| FQE 盈利质量 | Grade C (overall=0.51) |
| CPE 竞争定位与护城河 | 未运行 |
| CPE 估值溢折价观点 | 未运行 |
| Deep Research QA | Pass (Critical=0, Warning=0, Info=0) |

## 一、EVR 量化底座与排雷门禁

| 核心指标 | 数值 |
|---|---|
| 最终门禁 / 仓位上限 | PASS / 100.0% |
| 脆弱度分数 / 区间 | 0.00 (LOW) |
| Clean ROIC | 33.9% |
| Clean NOPAT / Clean FCF | 75,100,399,898.22 / 67,661,778,785.22 |
| Clean 净债务 | -49,860,985,788.03 |
| 市场隐含增长率 (Reverse DCF) | 16.3% |
| Clean EPV / 资产底线 (每股) | 730.43 / 216.91 |

### 1.3 Forensics 组合排雷与 Risk Monitor 交易风控

- **Forensics 门禁**：`PASS` （脆弱性评分 `18.8`，区间 `Low`，估值折扣 `0%`，分项：FQ=29.9, BS=12.0, GV=22.2, TR=57.1, NG=N/A, EX=0.0）
- **Risk Monitor 风控**：`PASS` （最高级别 `clear`，已评估 `21` 条规则，触发 `0` 条 / 清除 `17` 条）

## 二、财务质量与盈利规范化（FQE）

| 盈利质量维度 | 数值 / 分数 |
|---|---|
| 报告净利润 → 规范化净利润 | 82,320,067,101.68 → 82,320,067,101.68 |
| 盈利质量 (earnings_quality) | 0.43 |
| 应计质量 (accrual_quality) | 0.00 |
| 现金流质量 (cash_quality) | 0.58 |
| 资产负债表质量 (balance_sheet_quality) | 1.00 |
| 公司治理质量 (governance_quality) | 1.00 |
| 综合评分 / 评级 / 置信度 | 0.51 / **C** / 0.75 |

**FQE 综合判断**：以应计质量、现金转化、资产负债表风险与治理基础信号为核心的 FQE MVP 结论。 当前命中红旗 1 项（含趋势），整体评分=0.51，等级=C。

### 财务红旗清单（Red Flags）

- **[MEDIUM] 经营现金流无法支撑报告净利润** (`fq_cash_003`)：2025FY OCF/NI=0.75，低于 0.80（证据：`evi_metric_贵州茅台_2026-12-25_operating_cash_flow_2025FY, evi_metric_贵州茅台_2026-12-25_net_income_2025FY`）

## 三、竞争格局与护城河论证（CPE）

_未运行 CPE 模块（可独立通过 `evr research cpe-init` / `cpe-seed` 补充）。_

## 四、研究质量审计与关键不确定性（QA）

- **QA 结论**：`Pass` （约束通过率：100.0%，总问题数：0）

**信源分级说明（Source Tiering）**：
- 当前主要基于结构化财务账本与模型推导，进入正式投资决策前须回溯巨潮资讯 / 交易所 / HKEXnews / SEC EDGAR 原始公告原文核验。
