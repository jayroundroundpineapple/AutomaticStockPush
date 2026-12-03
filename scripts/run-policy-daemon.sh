#!/usr/bin/env bash
set -euo pipefail

# 在任意 Mac / Linux 电脑上启动顶层政策速报 + 开盘资金确认常驻监听（每 90 秒轮询一次）
# 前提：项目根目录已配置 .env（含 SUPABASE_URL、SUPABASE_SERVICE_KEY、SAAS_SECRET_KEY）

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR"

if [ ! -f "$ROOT_DIR/.env" ]; then
  echo "错误：未找到 $ROOT_DIR/.env，请先复制公司电脑的 .env 到此目录。" >&2
  exit 1
fi

INTERVAL="${POLICY_POLL_INTERVAL:-90}"
echo "启动 AutoPush 顶层政策速报常驻监听（每 ${INTERVAL} 秒检查一次东财/新浪 7×24）..."
exec python3 -m src.saas.runner --market policy --mode policy --role primary --daemon --interval "$INTERVAL"
