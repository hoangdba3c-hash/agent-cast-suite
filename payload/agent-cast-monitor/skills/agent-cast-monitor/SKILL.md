---
name: agent-cast-monitor
description: Real-time Antigravity side-pane and full-page monitor for agent-cast multi-agent runs (live thoughts, tool calls, modified files, stall detection, one-click stop, and synced local Web Dashboard). Use when dispatching an external agent via agent-cast or when the user wants to inspect, monitor, or stop running external agents.
---

# Agent Cast 实时监控面板

通过 `monitor_agent_cast` 工具在 Antigravity 右侧边栏或左侧独立视图中实时可视化 `agent-cast` 调用其他 Agent 的全过程：

- **实时过程时间线**：思考过程、工具调用与命令执行结果、权限放行、执行计划与流式输出
- **运行状态与卡死告警**：实时计时、最近活动时间（超过 2 分钟无新事件自动提醒）
- **改动文件实时列表**：点击文件直接在 Antigravity 中打开查看；只读场景若文件被误改立即标红告警
- **实时干预与联动**：一键中止卡死/跑偏的外部 Agent、将状态摘要引用到当前对话、一键打开同步的本地 Web 大屏看板

## 使用方法

1. **派发外部 Agent 前先打开面板**：调用 `monitor_agent_cast({ member: "codex", scene: "work", folder: "<目录>" })`，再运行 `cast.py run`。
2. **随时查看或追踪**：空参调用 `monitor_agent_cast({})` 或传入 `{ run_id: "<run_id>" }`；需要顺带弹出浏览器大屏看板时传 `{ open_web: true }`。
