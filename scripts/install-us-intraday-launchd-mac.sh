#!/usr/bin/env bash
set -euo pipefail

# 在 macOS 上安装 AutoPush 美股盘中快讯后台常驻任务
# 默认（全量模式）：每 90 秒扫一次自选行情（Yahoo），每 5 分钟扫一次 SEC 披露与 8-K
# 加 --price-only：纯行情模式（仅扫 Yahoo 90 秒实时暴涨/急跌异动，跳过 sec.gov，由 GitHub Actions 继续扫 SEC）
# 收盘后 2 小时内自动补发美股收盘无事回执（close_us）

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PLIST_LABEL="com.autopush.us-intraday"
PLIST_PATH="$HOME/Library/LaunchAgents/${PLIST_LABEL}.plist"
LOG_DIR="$ROOT_DIR/logs"
PYTHON_BIN="$(command -v python3)"
PRICE_ONLY=0
SKIP_CHECK=0

for arg in "$@"; do
  case "$arg" in
    --price-only) PRICE_ONLY=1 ;;
    --skip-network-check) SKIP_CHECK=1 ;;
    *) echo "未知参数：$arg（可选：--price-only / --skip-network-check）" >&2; exit 2 ;;
  esac
done

if [ ! -f "$ROOT_DIR/.env" ]; then
  echo "错误：未找到 $ROOT_DIR/.env，请先配置后再安装。" >&2
  exit 1
fi

if [ "$SKIP_CHECK" -ne 1 ]; then
  if [ "$PRICE_ONLY" -eq 1 ]; then
    if ! curl -fsS -o /dev/null --max-time 8 \
      -A "Mozilla/5.0" \
      "https://qt.gtimg.cn/q=usNVDA"; then
      echo "错误：当前无法连通腾讯美股行情接口，暂不启用美股盘中常驻。" >&2
      exit 1
    fi
  else
    if ! curl -fsS -o /dev/null --max-time 8 \
      -A "AutomaticStockPush contact@automaticstockpush.org" \
      "https://www.sec.gov/files/company_tickers.json"; then
      echo "错误：当前网络/代理无法连通 www.sec.gov（TLS 超时或被拒），暂不启用美股全量常驻。" >&2
      echo "提示：可改用纯行情模式（不依赖 sec.gov）：bash scripts/install-us-intraday-launchd-mac.sh --price-only" >&2
      exit 1
    fi
  fi
fi

mkdir -p "$HOME/Library/LaunchAgents" "$LOG_DIR"

EXTRA_ARGS=""
if [ "$PRICE_ONLY" -eq 1 ]; then
  EXTRA_ARGS=$'    <string>--price-only</string>\n'
fi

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
    <string>intraday</string>
    <string>--role</string>
    <string>primary</string>
    <string>--daemon</string>
    <string>--interval</string>
    <string>90</string>
    <string>--full-interval</string>
    <string>300</string>
    <string>--lookback-days</string>
    <string>1</string>
${EXTRA_ARGS}  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/us-intraday.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/us-intraday.err.log</string>
</dict>
</plist>
EOF

launchctl unload "$PLIST_PATH" 2>/dev/null || true
launchctl load -w "$PLIST_PATH"

if [ "$PRICE_ONLY" -eq 1 ]; then
  echo "✅ 已安装并启动美股盘中纯行情常驻：${PLIST_LABEL}（90s Yahoo 行情异动；SEC 披露继续由 Actions 负责）"
else
  echo "✅ 已安装并启动美股盘中全量常驻：${PLIST_LABEL}（90s Yahoo 行情 + 300s SEC 扫描）"
fi
echo "   配置文件：${PLIST_PATH}"
echo "   实时日志：tail -f \"${LOG_DIR}/us-intraday.log\""
echo "   如需卸载：launchctl unload -w \"${PLIST_PATH}\" && rm -f \"${PLIST_PATH}\""
