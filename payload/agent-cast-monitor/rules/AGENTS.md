# Agent Cast 实时监控面板（agent-cast-monitor）使用规范

- 当通过 `agent-cast` 调用其他外部 Agent（执行 `cast.py run` 或 `cast.py test`）时，**在启动 `cast.py run` 之前先调用一次 `monitor_agent_cast`**（传入即将调用的 `member`、`scene`、`folder`），在 Antigravity 右侧边栏自动打开实时监控面板，让用户实时看到思考过程、工具调用、目录文件变动、运行耗时与卡死提醒，并可随时中止任务或一键跳转浏览器大屏看板。
- 当用户要求「查看 / 监控 / 追踪 / 停止」正在运行的外部 Agent，或「打开 Agent Cast 监控面板 / 网页看板」时，直接调用 `monitor_agent_cast` 工具（需要同时弹出浏览器网页看板时传入 `open_web: true`）。
