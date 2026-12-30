#!/bin/bash
set -euo pipefail

# 自动切换到本脚本所在的 AutoPush 仓库根目录（换电脑或换路径都能直接双击运行）
REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$REPO_DIR"

# 补充 macOS 常见 Python 路径（Finder 双击启动时默认 PATH 不含 Homebrew / uv）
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

echo "🚀 正在启动 AutoPush 自选股管理工作台..."
echo "📂 仓库目录: $REPO_DIR"
echo "🐍 Python: $PYTHON_BIN ($("$PYTHON_BIN" --version 2>&1))"
echo "💡 浏览器会自动打开工作台页面；不用时直接关闭本窗口或按 Ctrl+C 即可退出。"
echo ""

set +e
"$PYTHON_BIN" -m src.admin "$@"
EXIT_CODE=$?
set -e

if [ "$EXIT_CODE" -ne 0 ]; then
  echo ""
  echo "⚠️ 工作台已退出（退出码: $EXIT_CODE）。"
  read -r -p "按回车键关闭窗口..."
fi
