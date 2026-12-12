# Register DDT realtime push guard as a logon-triggered persistent task (no admin needed)
# The guard owns dtt_realtime_push.py and auto-restarts it on crash.
# svchost launches the task at logon -> clean environment (no tool-shell PATH pollution).
# Usage: powershell -ExecutionPolicy Bypass -File install_push_task.ps1
$ErrorActionPreference = "Stop"

$taskName  = "DTT_Push_Guard"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$guardPy   = Join-Path $scriptDir "dtt_push_guard.py"

# pythonw absolute path (Get-Command may not be available in the task's context)
$pythonw = "C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\pythonw.exe"
if (-not (Test-Path $pythonw)) {
    try { $pythonw = (Get-Command pythonw -ErrorAction Stop).Source }
    catch { Write-Host "pythonw.exe not found." -ForegroundColor Red; exit 1 }
}

if (-not (Test-Path $guardPy)) {
    Write-Host "Guard script not found: $guardPy" -ForegroundColor Red
    exit 1
}

$action = New-ScheduledTaskAction `
    -Execute $pythonw `
    -Argument "`"$guardPy`"" `
    -WorkingDirectory $scriptDir

$trigger = New-ScheduledTaskTrigger -AtLogOn

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable
# PS 5.1 的 New-ScheduledTaskSettingsSet 无 -MultipleInstancesPolicy 参数；
# 建对象后赋值（守护进程自身另有命名互斥体，这里是双保险）。
$settings.MultipleInstancesPolicy = "IgnoreNew"

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Description "DDT realtime push guard: owns dtt_realtime_push.py, auto-restart on crash (start at logon)" `
    -Force | Out-Null

Write-Host "Registered task '$taskName'. Guard starts at logon and auto-restarts the pusher on crash." -ForegroundColor Green
Write-Host "Recover manually: Start-ScheduledTask -TaskName $taskName"
Write-Host "Guard log: $scriptDir\dtt_push_guard.log"
