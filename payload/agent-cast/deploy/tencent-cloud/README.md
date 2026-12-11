# 腾讯云服务器部署说明（云端直跑 + 本地实时推送双模式）

本目录随 `agent-cast` 源码一起分发，零第三方依赖（仅需 Linux 上安装 Python 3.9+）。

## 1. 一键部署到腾讯云服务器

把整个 `agent-cast/` 目录传到服务器后执行：

```bash
chmod +x deploy/tencent-cloud/deploy.sh
PORT=18429 bash deploy/tencent-cloud/deploy.sh
```

脚本会自动完成：
- 安装 `agent-cast` 到 `/opt/agent-cast`，并软链到 `~/.agents/skills/agent-cast` 与 `~/.claude/skills/agent-cast`（云端直接跑 Agent 也能立即用）
- 生成随机访问令牌并写入 `~/.config/agent-cast/web.env`（权限 `600`）
- 注册并启动 `systemd` 服务 `agent-cast-web`（开机自启、崩溃自动拉起）

## 2. 放行端口或配置 HTTPS

- **快速直连**：在腾讯云控制台「轻量应用服务器防火墙 / CVM 安全组」放行 TCP `18429`（建议来源 IP 仅限自己常用网络或配合强 Token）。
- **推荐域名 HTTPS**：按 [nginx-agent-cast.conf.tpl](nginx-agent-cast.conf.tpl) 配置 Nginx 反代（已开启 SSE 无缓冲），然后把 `web.env` 里的 `AGENT_CAST_WEB_HOST` 设为 `127.0.0.1` 并 `sudo systemctl restart agent-cast-web`。

## 3. 本地电脑接入实时推送

在本地电脑执行一次（用部署脚本输出的 Token）：

```bash
python cast.py remote --url http://<服务器IP>:18429 --token <ACCESS_TOKEN> --name 我的Windows电脑 --test
```

之后：
- 本地电脑每次运行 `cast.py run`，思考过程、工具调用、改动文件、原始日志会自动实时推送到腾讯云看板；
- 手机或异地浏览器打开云端看板即可实时盯盘，点击 **「🛑 停止任务」** 会自动回传中止信号给本地电脑并终止对应 Agent 子进程；
- 在腾讯云服务器本机直接运行 `cast.py run` 的任务也会同时出现在同一个看板中（通过「🖥️ 本机 / 💻 远程」标签区分）。
