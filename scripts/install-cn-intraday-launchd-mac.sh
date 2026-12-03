#!/usr/bin/env bash
set -euo pipefail

# 在 macOS 上安装 AutoPush A股盘中快讯后台常驻任务
# 开盘后每 90 秒扫一次自选行情，每 5 分钟做一次全量公告扫描（节省免费接口额度）
# 只在交易时段运行，合盖/断电不会推送 —— 长期跑建议用 Mac mini 并保持通电

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PLIST_LABEL="com.autopush.cn-intraday"
PLIST_PATH="$HOME/Library/LaunchAgents/${PLIST_LABEL}.plist"
LOG_DIR="$ROOT_DIR/logs"
PYTHON_BIN="$(command -v python3)"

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
    <string>cn</string>
    <string>--mode</string>
    <string>intraday</string>
    <string>--role</string>
    <string>primary</string>
    <string>--daemon</string>
    <string>--interval</string>
    <string>90</string>
    <string>--full-interval</string>
    <string>300</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/cn-intraday.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/cn-intraday.err.log</string>
</dict>
</plist>
EOF

launchctl unload "$PLIST_PATH" 2>/dev/null || true
launchctl load -w "$PLIST_PATH"

echo "✅ 已安装并启动 macOS 后台常驻任务：${PLIST_LABEL}"
echo "   配置文件：${PLIST_PATH}"
echo "   实时日志：tail -f \"${LOG_DIR}/cn-intraday.log\""
echo "   如需卸载：launchctl unload -w \"${PLIST_PATH}\" && rm -f \"${PLIST_PATH}\""
echo
echo "提示：装上常驻进程后，请把 .github/workflows/cn-intraday-alert.yml 的定时任务停掉，"
echo "      避免 Actions 排队延迟导致重复推送，也省下私有仓库的 Actions 分钟数。"
