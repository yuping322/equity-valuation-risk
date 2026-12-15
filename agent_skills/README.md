# Agent Skills (独立于纯代码引擎)

本目录存放面向 AI 助手（Claude Code / Cursor / Codex / MCP Agent 等）的主观研究工作流命令与 Skill 规范，**与 `src/equity_valuation_risk/` 中的纯 Python 引擎彻底分离**：

- **无大模型可独立运行**：`src/equity_valuation_risk/deep_research/` 及 `evr research ...` CLI 均为纯确定性 Python 代码，不依赖任何 LLM SDK 或提示词即可独立执行。
- **有大模型时协同增效**：AI 助手加载本目录中的 `commands/` 和 `skills/`，负责联网取证、财报附注抽取、竞争格局主张撰写与主观研报综合，并通过调用 `evr research` / `evr evaluate` / `evr valuation` / `evr risk` / `evr forensics` CLI 完成确定性计算与 QA 门禁校验。

## 目录结构

```text
agent_skills/
  deep_research/
    commands/
      research.md                   # 统一主观研究入口工作流（按需串联各独立模块）
      financial-quality.md          # 财务质量引擎（FQE）工作流
      competitive-positioning.md    # 竞争格局引擎（CPE）联网取证工作流
      deep-research-qa.md           # 证据链与跨引擎一致性 QA 工作流
    skills/
      financial-quality-engine/SKILL.md
      competitive-positioning-engine/
        SKILL.md
        references/web-grounded-sourcing-playbook.md
      deep-research-qa/SKILL.md
```
