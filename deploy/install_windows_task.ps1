# Optional helper to run Market Alert Bot 24/7 in the background on Windows via Task Scheduler.
# Usage (run in PowerShell):
#   powershell -ExecutionPolicy Bypass -File D:\Antigravity\projects\market-bot\deploy\install_windows_task.ps1

param(
    [string]$ProjectRoot = "D:\Antigravity\projects\market-bot",
    [string]$TaskName = "MarketAlertBot24x7"
)

$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$ScriptPath = Join-Path $ProjectRoot "run_bot_24x7.py"

if (-not (Test-Path $PythonExe)) {
    Write-Error "Virtualenv Python not found at $PythonExe"
    exit 1
}

$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument "`"$ScriptPath`"" -WorkingDirectory $ProjectRoot
$Trigger = New-ScheduledTaskTrigger -AtLogOn
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Days 3650)

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Description "Market Alert Bot 24/7 (Capital.com DEMO - Alerts Only)" `
    -Force

Write-Host "Registered Windows Scheduled Task '$TaskName'."
Write-Host "To start now:  Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "To stop:       Stop-ScheduledTask -TaskName '$TaskName'"
Write-Host "To remove:     Unregister-ScheduledTask -TaskName '$TaskName' -Confirm:`$false"
