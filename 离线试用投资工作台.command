#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
echo "离线试用 · 仅使用本机归档和独立草稿，已关闭远端刷新及发布"
exec bash ./打开自选股工作台.command --offline
