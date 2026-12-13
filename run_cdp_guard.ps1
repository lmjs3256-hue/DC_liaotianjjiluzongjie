# Launcher / supervisor for the DTT CDP guard (kept alive by scheduled task DTT_CDP_Guard).
# Sets the same env the startup vbs used (dedicated Edge profile + CDP port), then
# owns pythonw in a restart loop: if the guard dies for ANY reason, relaunch it.
# This is what makes the auto-login watch thread truly persistent -- Task
# Scheduler's own RestartCount proved unreliable (a wait-wrapper exiting after a
# killed child counts as a normal completion and does not re-trigger).
$ErrorActionPreference = "Stop"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$guardPy   = Join-Path $scriptDir "dtt_cdp_guard.py"

$pythonw = "C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\pythonw.exe"
if (-not (Test-Path $pythonw)) { exit 1 }

$env:DTT_EDGE_PROFILE = "C:\Users\Administrator\dtt_edge_profile"
$env:DTT_CDP_PORT     = "9444"

# Child guard uses a named mutex: if another instance already holds it, pythonw
# returns immediately. Relaunching in a tight loop would spin, so back off when
# the child exits too fast (< 8s).
while ($true) {
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $p = Start-Process -FilePath $pythonw -ArgumentList "`"$guardPy`"" `
            -WorkingDirectory $scriptDir -WindowStyle Hidden -PassThru -Wait
    $sw.Stop()
    if ($sw.Elapsed.TotalSeconds -lt 8) {
        # Likely lost the mutex to another instance, or crashed on startup.
        Start-Sleep -Seconds 10
    } else {
        Start-Sleep -Seconds 3
    }
}
