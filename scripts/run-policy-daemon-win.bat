@echo off
chcp 65001 >nul
cd /d "%~dp0\.."

if not exist ".env" (
  echo 错误：未找到 .env 文件，请先将公司电脑的 .env 复制到项目根目录。
  pause
  exit /b 1
)

python -m src.saas.runner --market policy --mode policy --role primary --daemon --interval 90 --trading-hours-only
