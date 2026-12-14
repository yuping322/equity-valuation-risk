# Plugin D · Fundamental Forensics v2.0

> 基本面财务取证与脆弱性评分引擎（财务内生排雷 + 因果触发链 + 标准化 `forensics_gate`）

## 核心升级（v1 → v2.0）

1. **修复致命反向阈值 Bug**：重构 `PointSignal` 为显式 `(safe_threshold, danger_threshold)`，彻底修复 `ocf_ni_risk` (`low=1.0, high=0.4`) 恒为 0 导致 3/4 组合预警失效的问题，并正式启用 `PointSignal.weight` 加权。
2. **OCF/NI 四象限矩阵**：杜绝亏损且现金流为负（双负）产生正比值被误判健康的陷阱。
3. **A 股高胜率内生排雷因子**：在保留旧 8 信号兼容性的基础上，新增应收-营收剪刀差、存货-营收剪刀差、Sloan 应计占比、**存贷双高**、**其他应收款占款**、**现金短债比**与资产负债率。
4. **行业路由（Sector Profile Routing）**：自动区分 `STANDARD`、`FINANCIAL`（银行/保险/券商）与 `CONTRACT_HEAVY`（地产/建工/军工），消除跨行业误杀。
5. **双源真实财报装配层**：复用 Valuation v4 已验证的理杏仁 OpenAPI 主源 + 东财 datacenter/emweb 免费兜底与本地缓存，支持接驳 `risk-monitor` 外生信号。
6. **标准化 `forensics_gate` 契约**：输出 `PASS / WATCH / REDUCE / VETO`、`veto_reasons`、`valuation_haircut_pct` 与批量 `blacklist.csv`，支持 `standard` 与 `strict_smallcap` 两档预设。

## 快速开始

```bash
# 运行全部单元测试
pytest .claude/plugins/fundamental-forensics/tests -v

# 单股实时财报取证
python3 .claude/plugins/fundamental-forensics/tools/build_forensics_outputs.py \
  --symbol 600519.SH --output-dir /tmp/ff_600519

# 批量生成换仓前排雷黑名单
python3 .claude/plugins/fundamental-forensics/tools/build_forensics_outputs.py \
  --symbols-file pool.csv --output-dir /tmp/ff_batch --preset strict_smallcap
```
