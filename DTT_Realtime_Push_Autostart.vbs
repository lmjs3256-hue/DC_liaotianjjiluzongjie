' DDT realtime push guard autostart (v1.71) - launched by Windows at logon.
' Starts dtt_push_guard.py with pythonw (GUI subsystem, no console window).
' The guard owns dtt_realtime_push.py and auto-restarts it on crash.
' A named mutex inside the guard guarantees a single guard instance, so this
' vbs and the DTT_Push_Guard scheduled task never run two guards / two pushers.
' Only the Python console is hidden; the logged-in Edge CDP window is untouched.
Option Explicit

Dim fso, ws, dir, pyw, script

dir    = "D:\UGit\DC_price_talkzongjie\DC_liaotianjjiluzongjie"
script = dir & "\dtt_push_guard.py"
pyw    = "C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\pythonw.exe"

Set fso = CreateObject("Scripting.FileSystemObject")
Set ws  = CreateObject("WScript.Shell")

If Not fso.FileExists(script) Then
    WScript.Quit 1
End If
If Not fso.FileExists(pyw) Then
    pyw = "pythonw.exe"
End If

ws.CurrentDirectory = dir
ws.Environment("PROCESS")("DTT_CDP_PORT") = "9444"

' 0 = hide console, False = do not wait for the guard to exit
ws.Run """" & pyw & """ """ & script & """", 0, False
