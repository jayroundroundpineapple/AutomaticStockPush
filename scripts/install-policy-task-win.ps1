# 在 Windows 上注册 AutoPush 顶层政策速报开机自启后台任务（仅工作日 09:00-15:30 CST 轮询）
# 用法：在项目根目录打开 PowerShell，运行：
#   powershell -ExecutionPolicy Bypass -File .\scripts\install-policy-task-win.ps1

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RootDir = Split-Path -Parent $ScriptDir
$TaskName = "AutoPushPolicyWire"
$EnvFile = Join-Path $RootDir ".env"

if (-not (Test-Path $EnvFile)) {
    Write-Error "未找到 $EnvFile，请先将 .env 复制到项目根目录再运行本脚本。"
    exit 1
}

$PythonCmd = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $PythonCmd) {
    $PythonCmd = (Get-Command py -ErrorAction SilentlyContinue).Source
}
if (-not $PythonCmd) {
    Write-Error "未检测到 Python，请先安装 Python 3.10+ 并勾选 Add to PATH。"
    exit 1
}

$Args = "-m src.saas.runner --market policy --mode policy --role primary --daemon --interval 90 --trading-hours-only"
$Action = New-ScheduledTaskAction -Execute $PythonCmd -Argument $Args -WorkingDirectory $RootDir
$Trigger = New-ScheduledTaskTrigger -AtLogOn
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Description "AutoPush 顶层政策速报 + 开盘资金确认常驻监听" -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName

Write-Host "✅ 已安装并启动 Windows 后台开机自启任务：$TaskName" -ForegroundColor Green
Write-Host "   查看状态：Get-ScheduledTask -TaskName $TaskName"
Write-Host "   如需卸载：Unregister-ScheduledTask -TaskName $TaskName -Confirm:`$false"
