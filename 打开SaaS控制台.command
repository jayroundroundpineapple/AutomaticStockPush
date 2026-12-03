#!/bin/bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$REPO_DIR"

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/Library/Frameworks/Python.framework/Versions/Current/bin:$PATH"

PYTHON_BIN=""
for candidate in python3.12 /opt/homebrew/bin/python3 /usr/local/bin/python3 "$HOME/.local/bin/python3.12" "$HOME/.local/bin/python3" python3 /usr/bin/python3; do
  if resolved="$(command -v "$candidate" 2>/dev/null)" && "$resolved" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)" >/dev/null 2>&1; then
    PYTHON_BIN="$resolved"
    break
  fi
done

if [ -z "$PYTHON_BIN" ]; then
  echo "❌ 未找到 python3，请先安装 Python 3.12+ 后重试。"
  read -r -p "按回车键退出..."
  exit 1
fi

echo "🚀 正在启动 AutoPush SaaS 订阅与发卡控制台..."
echo "📂 仓库目录: $REPO_DIR"
echo "💡 如需连接云端 Supabase，请在根目录 .env 配置 SUPABASE_URL / SUPABASE_SERVICE_KEY / SAAS_SECRET_KEY。"
echo ""

set +e
"$PYTHON_BIN" -m src.saas.web_portal
EXIT_CODE=$?
set -e

if [ "$EXIT_CODE" -ne 0 ]; then
  echo ""
  echo "⚠️ 控制台已退出（退出码: $EXIT_CODE）。"
  read -r -p "按回车键关闭窗口..."
fi
