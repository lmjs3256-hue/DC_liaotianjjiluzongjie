# Register SN74 ownership-change watcher as a scheduled task (no admin needed).
# v1.0.1: launches a RESIDENT pythonw process (checks owner every 10 s) instead of
#         firing --once every 5 min. Task re-fires every 1 min only as a self-heal
#         backstop: if the resident process dies, IgnoreNew no longer blocks and the
#         task pulls it back up. On success the script disables this task and exits.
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

# Resident mode: no --once flag -> script loops forever with a 10 s interval.
$action = New-ScheduledTaskAction `
    -Execute $pythonw `
    -Argument "`"$watchPy`"" `
    -WorkingDirectory $scriptDir

# Re-fire every 1 minute as a self-heal backstop. While the resident process is
# alive the task stays in "Running" state and MultipleInstances=IgnoreNew drops
# these triggers. If the process dies, the next trigger starts a fresh instance.
$start = (Get-Date).AddMinutes(1)
$trigger = New-ScheduledTaskTrigger -Once -At $start `
    -RepetitionInterval (New-TimeSpan -Minutes 1) `
    -RepetitionDuration (New-TimeSpan -Days 30)

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0)   # 0 = unlimited; a 10-min cap would kill the resident watcher

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Description "SN74 ownership-transfer resident watcher: checks on-chain owner_hotkey every 10 s, pushes TG+Feishu on success, self-disables. 1-min re-fire is a self-heal backstop only." `
    -Force | Out-Null

Write-Host "Registered task '$taskName' (resident 10s watch; 1-min self-heal trigger). Log: $scriptDir\sn74_owner_watch.log" -ForegroundColor Green

# Start it once immediately so we don't wait for the first trigger.
Start-ScheduledTask -TaskName $taskName
Write-Host "Started '$taskName' once. Check: Get-ScheduledTask -TaskName $taskName | Select State" -ForegroundColor Green
