# Register DDT CDP/Edge guard (holds the real-Edge CDP port AND auto-maintains login)
# as a logon-triggered persistent task. svchost launches it -> clean environment,
# no tool-shell PATH pollution. Crash auto-restart via task settings.
# Usage: powershell -ExecutionPolicy Bypass -File install_cdp_task.ps1
$ErrorActionPreference = "Stop"

$taskName  = "DTT_CDP_Guard"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$guardPy   = Join-Path $scriptDir "dtt_cdp_guard.py"
$launcher  = Join-Path $scriptDir "run_cdp_guard.ps1"

if (-not (Test-Path $guardPy)) {
    Write-Host "Guard script not found: $guardPy" -ForegroundColor Red
    exit 1
}
if (-not (Test-Path $launcher)) {
    Write-Host "Launcher not found: $launcher" -ForegroundColor Red
    exit 1
}

# Launch via wrapper so DTT_EDGE_PROFILE / DTT_CDP_PORT env are set (same as the
# startup vbs), and so the task tracks the real pythonw lifetime for RestartCount.
$action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$launcher`"" `
    -WorkingDirectory $scriptDir

$trigger = New-ScheduledTaskTrigger -AtLogOn

# Python guard returns 0 quickly when another instance holds the named mutex,
# so IgnoreNew + a bounded RestartCount is safe: no duplicate Edge, crash recovers.
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1)
# 守护进程自身有命名互斥体，不会双开；此处不强设 MultipleInstancesPolicy
# （带 RestartCount 的 settings 对象在 PS5.1 下该属性不可写，避免注册失败）。

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Description "DDT real-Edge CDP guard: holds debug port 9444 and auto-maintains dtt login (start at logon, restart on crash)" `
    -Force | Out-Null

Write-Host "Registered task '$taskName'. CDP guard + auto-login start at logon." -ForegroundColor Green
Write-Host "Recover manually: Start-ScheduledTask -TaskName $taskName"
