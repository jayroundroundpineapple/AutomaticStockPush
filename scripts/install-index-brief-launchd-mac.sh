#!/usr/bin/env bash
set -euo pipefail

# 在 macOS 上安装 AutoPush 宽基指数 & VIX 定时简报后台常驻任务
# - A股（中证A500 / 沪深300 / 创业板指 / 科创50）：交易日 09:15 CST（开盘前15分钟）、15:30 CST（收盘后30分钟）
# - 美股（QQQ / VOO / VIX / VXN）：交易日 09:15 ET（开盘前15分钟）、16:30 ET（收盘后30分钟），自动适配夏/冬令时

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PLIST_LABEL="com.autopush.index-brief"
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
    <string>dca</string>
    <string>--mode</string>
    <string>brief</string>
    <string>--role</string>
    <string>primary</string>
    <string>--daemon</string>
    <string>--interval</string>
    <string>30</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/index-brief.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/index-brief.err.log</string>
</dict>
</plist>
EOF

launchctl unload "$PLIST_PATH" 2>/dev/null || true
launchctl load -w "$PLIST_PATH"

echo "✅ 已安装并启动宽基指数 & VIX 定时简报常驻：${PLIST_LABEL}"
echo "   配置文件：${PLIST_PATH}"
echo "   实时日志：tail -f \"${LOG_DIR}/index-brief.log\""
echo "   手动演练（A股收盘后）：python3 -m src.saas.runner --market dca --mode brief --session cn --slot post_close --dry-run"
echo "   手动演练（美股开盘前）：python3 -m src.saas.runner --market dca --mode brief --session us --slot pre_open --dry-run"
echo "   如需卸载：launchctl unload -w \"${PLIST_PATH}\" && rm -f \"${PLIST_PATH}\""
