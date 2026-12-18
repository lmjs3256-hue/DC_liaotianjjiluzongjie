# Register SN74 ownership-change watcher as a scheduled task (no admin needed).
# Runs every 5 minutes for up to 30 days; the script self-disables on success.
# svchost launches the task -> clean environment (no tool-shell PATH pollution).
# Usage: powershell -ExecutionPolicy Bypass -File install_sn74_watch_task.ps1
$ErrorActionPreference = "Stop"

$taskName  = "SN74_Owner_Watch"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$watchPy   = Join-Path $scriptDir "sn74_owner_watch.py"

$pythonw = "C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\pythonw.exe"
if (-not (Test-Path $pythonw)) {
    try { $pythonw = (Get-Command pythonw -ErrorAction Stop).Source }
    catch { Write-Host "pythonw.exe not found." -ForegroundColor Red; exit 1 }
}
if (-not (Test-Path $watchPy)) {
    Write-Host "Watcher script not found: $watchPy" -ForegroundColor Red; exit 1
}

$action = New-ScheduledTaskAction `
    -Execute $pythonw `
    -Argument "`"$watchPy`" --once" `
    -WorkingDirectory $scriptDir

# Start 1 minute from now, repeat every 5 minutes for up to 30 days.
$start = (Get-Date).AddMinutes(1)
$trigger = New-ScheduledTaskTrigger -Once -At $start `
    -RepetitionInterval (New-TimeSpan -Minutes 5) `
    -RepetitionDuration (New-TimeSpan -Days 30)

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10)

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Description "SN74 ownership-transfer watcher: checks on-chain owner_hotkey every 5 min, pushes TG+Feishu on success, self-disables." `
    -Force | Out-Null

Write-Host "Registered task '$taskName' (every 5 min). Log: $scriptDir\sn74_owner_watch.log" -ForegroundColor Green

# Start it once immediately so we don't wait for the first trigger.
Start-ScheduledTask -TaskName $taskName
Write-Host "Started '$taskName' once. Check: Get-ScheduledTask -TaskName $taskName | Select State" -ForegroundColor Green
