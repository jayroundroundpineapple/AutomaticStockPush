#!/usr/bin/env bash
set -euo pipefail

# 在 macOS 上安装 AutoPush 顶层政策速报后台常驻任务（开机自启 + 崩溃自拉起 + 仅工作日 09:00-15:30 CST 轮询）

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PLIST_LABEL="com.autopush.policy-wire"
PLIST_PATH="$HOME/Library/LaunchAgents/${PLIST_LABEL}.plist"
LOG_DIR="$ROOT_DIR/logs"
PYTHON_BIN="$(command -v python3)"
INTERVAL="${POLICY_POLL_INTERVAL:-180}"

if [ ! -f "$ROOT_DIR/.env" ]; then
  echo "错误：未找到 $ROOT_DIR/.env，请先将 .env 复制到项目根目录再运行本脚本。" >&2
  exit 1
fi

mkdir -p "$HOME/Library/LaunchAgents" "$LOG_DIR"

cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${PLIST_LABEL}</string>
  <key>WorkingDirectory</key>
  <string>${ROOT_DIR}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/caffeinate</string>
    <string>-s</string>
    <string>-i</string>
    <string>${PYTHON_BIN}</string>
    <string>-m</string>
    <string>src.saas.runner</string>
    <string>--market</string>
    <string>policy</string>
    <string>--mode</string>
    <string>policy</string>
    <string>--role</string>
    <string>primary</string>
    <string>--daemon</string>
    <string>--interval</string>
    <string>${INTERVAL}</string>
    <string>--trading-hours-only</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/policy-daemon.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/policy-daemon.err.log</string>
</dict>
</plist>
EOF

# Unload old instance if present, then load fresh
launchctl unload "$PLIST_PATH" 2>/dev/null || true
launchctl load -w "$PLIST_PATH"

echo "✅ 已安装并启动 macOS 后台常驻任务：${PLIST_LABEL}"
echo "   配置文件：${PLIST_PATH}"
echo "   实时日志：tail -f \"${LOG_DIR}/policy-daemon.log\""
echo "   如需卸载：launchctl unload -w \"${PLIST_PATH}\" && rm -f \"${PLIST_PATH}\""
