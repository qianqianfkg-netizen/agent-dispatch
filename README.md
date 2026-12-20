# Agent Dispatch

跨 Agent 派活与验收调度器：用户只跟 Codex 或 Antigravity（AGY）沟通一次，A 发出一次任务，Pi / DSH 负责开发、自测与返工，独立只读会话负责审查，正常完成只回一份简报。

- **做什么**：把「A 派活 → 调度器选路 → B1 执行 → 独立快验 → B2 审查 → 简报」串成一条可靠流水线，卡住或需要拍板时才打断用户。
- **当前状态**：P0 连通性验证已通过（Codex → Pi、AGY → Pi），阶段规划见 [PLAN.md](PLAN.md)，实测记录见 [docs/P0_REPORT.md](docs/P0_REPORT.md)。
- **实现源**：本仓库是调度器唯一实现源；对外短 Skill 将放在 `~/Workspace/skills/agent-dispatch/`。
- **验证**：`python3 -m py_compile tools/p0_probe.py`；P0 探针用法见 [docs/P0_REPORT.md](docs/P0_REPORT.md)。
- **动态进度与规则**：见 [PROGRESS.md](PROGRESS.md) 与 [AGENTS.md](AGENTS.md)。
