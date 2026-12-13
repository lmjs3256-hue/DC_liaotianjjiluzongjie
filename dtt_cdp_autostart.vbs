' DTAO community fetch: keep the real-Edge CDP guard alive (hidden, no console).
' v1.30.68: now delegates to run_cdp_guard.ps1, which sets the dedicated-profile
' env and supervises the guard with a restart loop (survives guard crashes).
' The scheduled task DTT_CDP_Guard runs the same launcher; the guard's named
' mutex guarantees only one pythonw instance survives either entry point.
Set ws = CreateObject("WScript.Shell")
dir = "D:\UGit\DC_price_talkzongjie\DC_liaotianjjiluzongjie"
ps  = "powershell.exe"
launcher = dir & "\run_cdp_guard.ps1"
If Not CreateObject("Scripting.FileSystemObject").FileExists(launcher) Then WScript.Quit
ws.CurrentDirectory = dir
' 0 = hide console window, False = do not wait (launcher supervises itself)
ws.Run """" & ps & """ -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File """ & launcher & """", 0, False
