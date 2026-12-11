#!/usr/bin/env bash
# Agent Cast 腾讯云 / Linux 一键部署脚本（零第三方依赖，仅需 Python 3.9+）
# 同时支持：1) 云服务器本机直接跑 agent-cast 2) 接收本地电脑实时推送进度与远程中止
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_SRC="$(cd "${SCRIPT_DIR}/../.." && pwd)"
INSTALL_DIR="${INSTALL_DIR:-/opt/agent-cast}"
DATA_DIR="${DATA_DIR:-${HOME}/.config/agent-cast}"
ENV_FILE="${ENV_FILE:-${DATA_DIR}/web.env}"
PORT="${PORT:-18429}"
HOST="${HOST:-0.0.0.0}"
SERVICE_NAME="agent-cast-web"

echo "==> 检查 Python 3.9+"
PYTHON_BIN="$(command -v python3 || command -v python || true)"
if [ -z "${PYTHON_BIN}" ]; then
  echo "错误：未找到 python3，请先安装 Python 3.9+。" >&2
  exit 1
fi
"${PYTHON_BIN}" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' || {
  echo "错误：Python 版本过低，需要 3.9+。" >&2
  exit 1
}
echo "使用 Python: ${PYTHON_BIN} ($(${PYTHON_BIN} --version))"

echo "==> 安装 agent-cast 源码到 ${INSTALL_DIR}"
if [ "$(id -u)" -eq 0 ]; then
  mkdir -p "${INSTALL_DIR}"
  cp -a "${SKILL_SRC}/." "${INSTALL_DIR}/"
else
  sudo mkdir -p "${INSTALL_DIR}"
  sudo cp -a "${SKILL_SRC}/." "${INSTALL_DIR}/"
  sudo chown -R "$(id -un):$(id -gn)" "${INSTALL_DIR}"
fi
chmod +x "${INSTALL_DIR}/cast.py" "${INSTALL_DIR}/cast_web.py"

echo "==> 同步到当前用户的 AI CLI Skill 目录（方便在云端直接跑 agent-cast）"
for target in "${HOME}/.agents/skills/agent-cast" "${HOME}/.claude/skills/agent-cast"; do
  mkdir -p "$(dirname "${target}")"
  ln -sfn "${INSTALL_DIR}" "${target}"
done

mkdir -p "${DATA_DIR}/runs"
chmod 700 "${DATA_DIR}"

if [ -n "${TOKEN:-}" ]; then
  ACCESS_TOKEN="${TOKEN}"
elif [ -f "${ENV_FILE}" ] && grep -q '^AGENT_CAST_WEB_TOKEN=' "${ENV_FILE}"; then
  ACCESS_TOKEN="$(grep '^AGENT_CAST_WEB_TOKEN=' "${ENV_FILE}" | head -n1 | cut -d= -f2-)"
else
  ACCESS_TOKEN="$("${PYTHON_BIN}" -c 'import secrets; print(secrets.token_urlsafe(24))')"
fi

cat > "${ENV_FILE}" <<EOF
AGENT_CAST_CONFIG=${DATA_DIR}/config.json
AGENT_CAST_RUNS_DIR=${DATA_DIR}/runs
AGENT_CAST_WEB_HOST=${HOST}
AGENT_CAST_WEB_PORT=${PORT}
AGENT_CAST_WEB_TOKEN=${ACCESS_TOKEN}
PYTHONUNBUFFERED=1
EOF
chmod 600 "${ENV_FILE}"

echo "==> 配置 systemd 常驻服务 (${SERVICE_NAME})"
RUN_USER="$(id -un)"
SERVICE_CONTENT="[Unit]
Description=Agent Cast Live Monitor Web Dashboard
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
WorkingDirectory=${INSTALL_DIR}
EnvironmentFile=${ENV_FILE}
ExecStart=${PYTHON_BIN} ${INSTALL_DIR}/cast_web.py --serve
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
"

if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  if [ "$(id -u)" -eq 0 ]; then
    printf '%s' "${SERVICE_CONTENT}" > "/etc/systemd/system/${SERVICE_NAME}.service"
    systemctl daemon-reload
    systemctl enable --now "${SERVICE_NAME}"
    systemctl restart "${SERVICE_NAME}"
  else
    printf '%s' "${SERVICE_CONTENT}" | sudo tee "/etc/systemd/system/${SERVICE_NAME}.service" >/dev/null
    sudo systemctl daemon-reload
    sudo systemctl enable --now "${SERVICE_NAME}"
    sudo systemctl restart "${SERVICE_NAME}"
  fi
  sleep 1
  systemctl is-active --quiet "${SERVICE_NAME}" && echo "systemd 服务已启动并设为开机自启。"
else
  echo "未检测到 systemd，改用 nohup 后台启动..."
  pkill -f "${INSTALL_DIR}/cast_web.py --serve" 2>/dev/null || true
  set -a; source "${ENV_FILE}"; set +a
  nohup "${PYTHON_BIN}" "${INSTALL_DIR}/cast_web.py" --serve > "${DATA_DIR}/web.log" 2>&1 &
  sleep 1
fi

echo "==> 本地健康检查"
"${PYTHON_BIN}" -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:${PORT}/api/health', timeout=3).read().decode())"

echo ""
echo "=========================================================="
echo "部署完成！"
echo "  监听地址 : http://${HOST}:${PORT}"
echo "  访问令牌 : ${ACCESS_TOKEN}"
echo "  配置文件 : ${ENV_FILE}"
echo ""
echo "在腾讯云控制台「防火墙 / 安全组」放行 TCP ${PORT}（或配 Nginx HTTPS）后："
echo "  1) 浏览器访问 : http://<你的服务器IP>:${PORT}"
echo "  2) 本地电脑绑定推送："
echo "     python cast.py remote --url http://<你的服务器IP>:${PORT} --token ${ACCESS_TOKEN} --name 我的电脑 --test"
echo "=========================================================="
