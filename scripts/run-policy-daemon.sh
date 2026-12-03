#!/usr/bin/env bash
set -euo pipefail

# 在任意 Mac / Linux 电脑上启动顶层政策速报 + 开盘资金确认常驻监听（默认仅工作日 09:00-15:30 CST 每 90 秒轮询）
# 如需 7x24 全天监听，运行：POLICY_ALL_DAY=1 ./scripts/run-policy-daemon.sh

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR"

if [ ! -f "$ROOT_DIR/.env" ]; then
  echo "错误：未找到 $ROOT_DIR/.env，请先复制公司电脑的 .env 到此目录。" >&2
  exit 1
fi

INTERVAL="${POLICY_POLL_INTERVAL:-90}"
EXTRA_ARGS="--trading-hours-only"
if [ "${POLICY_ALL_DAY:-0}" = "1" ]; then
  EXTRA_ARGS=""
fi

echo "启动 AutoPush 顶层政策速报常驻监听（每 ${INTERVAL} 秒检查一次东财/新浪 7×24）..."
exec python3 -m src.saas.runner --market policy --mode policy --role primary --daemon --interval "$INTERVAL" $EXTRA_ARGS
