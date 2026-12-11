# Agent Cast Suite（技能 + 实时监控插件一体化包）

将 **Agent Cast 多模型协作技能** 与 **Agent Cast Monitor 实时可视化监控插件** 捆绑打包，支持：

- **全链路实时可视化**：调用 Codex / Claude Code / Antigravity / DeepSeek Harness 等外部 Agent 时，实时展示思考过程、工具调用、目录文件改动、执行计划、耗时、静默/卡死告警与一键停止。
- **全局协作总览**：支持多 Agent 并行协作卡片网格、发起方→被调方协作链路（如 `Antigravity → GPT`、`Claude Code → Gemini`）及按项目目录分组的历史脉络。
- **三种监控入口（共享同一数据源）**：
  1. **桌面独立监控窗口**：安装后自动在桌面生成 **「Agent Cast 监控」** 快捷方式，双击即开（无黑框，不依赖 Antigravity 是否打开，跨 Codex / Claude Code / DSH 通用）。
  2. **Antigravity 右侧边栏 & 左侧全屏面板**：内置 `agent-cast-monitor` MCP App 插件，支持点击改动文件直达编辑器、引用状态到对话、一键跳转网页大屏。
  3. **腾讯云 / Linux 公网云端看板**：内置 `payload/agent-cast/deploy/tencent-cloud/` 一键部署脚本（Token 鉴权 + SSE + systemd + Nginx 模板），同时支持云端直跑与本地实时推送/远程停止。

## 目录结构

```text
agent-cast-suite/
├── install.cmd                      # Windows 一键安装（技能 + 插件 + 桌面快捷方式 + 扫描工具）
├── scan.cmd                         # 重新扫描本机 AI CLI 工具
├── ui.cmd                           # 启动/打开实时监控看板
├── install.py / launch.ps1          # 跨宿主安装脚本与 SHA-256 校验器
├── manifest.json                    # 全部文件的 SHA-256 完整性清单
└── payload/
    ├── agent-cast/                  # 核心技能（cast.py / cast_monitor.py / cast_web.py / launch_monitor.pyw / deploy/tencent-cloud/）
    └── agent-cast-monitor/          # Antigravity 右侧边栏 MCP App 插件（含预构建 dist/monitor-app.html）
```

## 快速开始（Windows）

1. 下载并完整解压本仓库或 Release 中的 `agent-cast-suite.zip`。
2. 双击 `install.cmd`（无需管理员权限，需要 Python 3.9+）。
3. 自动安装到：
   - `%USERPROFILE%\.agents\skills\agent-cast`（Codex / DeepSeek Harness）
   - `%USERPROFILE%\.claude\skills\agent-cast`（Claude Code）
   - `%USERPROFILE%\.gemini\config\skills\agent-cast`（Antigravity 技能）
   - `%USERPROFILE%\.gemini\config\plugins\agent-cast-monitor`（Antigravity 右侧边栏插件）
   - 桌面快捷方式：`Agent Cast 监控.lnk`
4. 随时双击桌面 **「Agent Cast 监控」** 或在 Antigravity 右侧边栏打开 **「Agent Cast 监控」** 即可实时盯盘。

## 云端部署（腾讯云 / Linux）

详见 [payload/agent-cast/deploy/tencent-cloud/README.md](payload/agent-cast/deploy/tencent-cloud/README.md)。

## 许可与致谢

- 上游 `agent-cast` 技能基于 [KKKKhazix/khazix-skills](https://github.com/KKKKhazix/khazix-skills/tree/main/agent-cast)（MIT License）。
- 本套件的实时事件采集、本地/云端 Web 看板、桌面启动器与 `agent-cast-monitor` 插件均按 MIT License 发布。
