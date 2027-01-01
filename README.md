# EVR 持久化投研状态与按天报告归档（`evr-state`）

本分支由 GitHub Actions 自动维护（请勿合并回 `main`）。打开下方任意日期即可回看当天全部周报、财报快评与单股深研内容。

## 📅 按天浏览归档（最近 60 天）

| 日期 | 当日汇总 | 周度 8 轨初筛 | 财报时间窗快评 |
|:---|:---|:---|:---|
| `2027-01-01` | [daily/2027-01-01.md](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/daily/2027-01-01.md) | - | [财报快评](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/earnings/reports/earnings_flash_2027-01-01.md) |
| `2026-12-31` | [daily/2026-12-31.md](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/daily/2026-12-31.md) | - | [财报快评](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/earnings/reports/earnings_flash_2026-12-31.md) |
| `2026-12-30` | [daily/2026-12-30.md](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/daily/2026-12-30.md) | - | [财报快评](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/earnings/reports/earnings_flash_2026-12-30.md) |
| `2026-12-29` | [daily/2026-12-29.md](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/daily/2026-12-29.md) | - | [财报快评](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/earnings/reports/earnings_flash_2026-12-29.md) |
| `2026-12-28` | [daily/2026-12-28.md](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/daily/2026-12-28.md) | [周报](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/weekly/reports/weekly_research_pack_2026-12-28.md) / [CSV](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/weekly/reports/weekly_matched_2026-12-28.csv) | [财报快评](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/earnings/reports/earnings_flash_2026-12-28.md) |
| `2026-12-26` | [daily/2026-12-26.md](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/daily/2026-12-26.md) | [周报](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/weekly/reports/weekly_research_pack_2026-12-26.md) / [CSV](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/weekly/reports/weekly_matched_2026-12-26.csv) | [财报快评](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/earnings/reports/earnings_flash_2026-12-26.md) |
| `2026-12-25` | [daily/2026-12-25.md](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/daily/2026-12-25.md) | [周报](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/weekly/reports/weekly_research_pack_2026-12-25.md) / [CSV](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/weekly/reports/weekly_matched_2026-12-25.csv) | [财报快评](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/earnings/reports/earnings_flash_2026-12-25.md) |
| `2026-12-24` | [daily/2026-12-24.md](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/daily/2026-12-24.md) | [周报](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/weekly/reports/weekly_research_pack_2026-12-24.md) / [CSV](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/weekly/reports/weekly_matched_2026-12-24.csv) | - |

## 🔬 已建档单股深度研究

| 代码 | 名称 | 基准日 | 档案直达 |
|:---|:---|:---|:---|
| `600519.SH` | 贵州茅台 | `2026-12-25` | [一页摘要](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/cases/600519.SH/integrated/one_page_summary.md) / [IC底稿](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/cases/600519.SH/integrated/ic_memo.md) / [核查清单](https://github.com/yuping322/equity-valuation-risk/blob/evr-state/cases/600519.SH/integrated/manual_checklist.md) |

## 目录说明

- `daily/`：按天合并汇总（同一天的周报、财报监控与单股深研都在同一页）。
- `weekly/`：周度 8 轨快照（`latest_snapshot.json`、`snapshot_YYYY-MM-DD.json`）及 `reports/`。
- `earnings/`：SQLite 财报事件去重台账与 `reports/`。
- `cases/`：单股深度研究档案。
