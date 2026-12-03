#!/usr/bin/env bash
set -euo pipefail

# 在 macOS 上安装 AutoPush 美股每日早报定时任务（周二至周六 09:20 CST 运行，早于 Actions 09:45 哨兵）
# 跑完写入 primary 心跳后，GitHub Actions saas-fallback-sentinel 会自动静默跳过不重发

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PLIST_LABEL="com.autopush.us-daily"
PLIST_PATH="$HOME/Library/LaunchAgents/${PLIST_LABEL}.plist"
LOG_DIR="$ROOT_DIR/logs"
PYTHON_BIN="$(command -v python3)"
SKIP_CHECK="${1:-}"

if [ ! -f "$ROOT_DIR/.env" ]; then
  echo "错误：未找到 $ROOT_DIR/.env，请先配置后再安装。" >&2
  exit 1
fi

if [ "$SKIP_CHECK" != "--skip-network-check" ]; then
  if ! curl -fsS -o /dev/null --max-time 8 \
    -A "AutomaticStockPush contact@automaticstockpush.org" \
    "https://www.sec.gov/files/company_tickers.json"; then
    echo "错误：当前网络/代理无法连通 www.sec.gov（TLS 超时或被拒），暂不启用本地美股早报定时。" >&2
    echo "请先在代理工具切换可访问 SEC 的节点并验证：curl -I https://www.sec.gov/files/company_tickers.json" >&2
    echo "连通后重新运行：bash scripts/install-us-daily-launchd-mac.sh" >&2
    exit 1
  fi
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
    <string>us</string>
    <string>--mode</string>
    <string>daily</string>
    <string>--role</string>
    <string>primary</string>
    <string>--lookback-days</string>
    <string>3</string>
  </array>
  <key>StartCalendarInterval</key>
  <array>
    <dict><key>Weekday</key><integer>2</integer><key>Hour</key><integer>9</integer><key>Minute</key><integer>20</integer></dict>
    <dict><key>Weekday</key><integer>3</integer><key>Hour</key><integer>9</integer><key>Minute</key><integer>20</integer></dict>
    <dict><key>Weekday</key><integer>4</integer><key>Hour</key><integer>9</integer><key>Minute</key><integer>20</integer></dict>
    <dict><key>Weekday</key><integer>5</integer><key>Hour</key><integer>9</integer><key>Minute</key><integer>20</integer></dict>
    <dict><key>Weekday</key><integer>6</integer><key>Hour</key><integer>9</integer><key>Minute</key><integer>20</integer></dict>
  </array>
  <key>RunAtLoad</key>
  <false/>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/us-daily.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/us-daily.err.log</string>
</dict>
</plist>
EOF

launchctl unload "$PLIST_PATH" 2>/dev/null || true
launchctl load -w "$PLIST_PATH"

echo "✅ 已安装 macOS 定时任务：${PLIST_LABEL}（周二至周六 09:20 CST 执行）"
echo "   配置文件：${PLIST_PATH}"
echo "   日志路径：${LOG_DIR}/us-daily.log"
echo "   手动测试一次（演练）：python3 -m src.saas.runner --market us --mode daily --role primary --lookback-days 3 --dry-run"
echo "   如需卸载：launchctl unload -w \"${PLIST_PATH}\" && rm -f \"${PLIST_PATH}\""
