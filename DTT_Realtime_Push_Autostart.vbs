' DDT realtime push autostart (v1.69) - launched by Windows at logon.
' Starts dtt_realtime_push.py with pythonw (GUI subsystem, no console window).
' A named mutex inside the script guarantees a single instance, so this and a
' manual /push start can never run two pushers over the same cursor.
' Only the Python console is hidden; the logged-in Edge CDP window is untouched.
Option Explicit

Dim fso, ws, dir, pyw, script

dir    = "D:\UGit\DC_price_talkzongjie\DC_liaotianjjiluzongjie"
script = dir & "\dtt_realtime_push.py"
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

' 0 = hide console, False = do not wait for the pusher to exit
ws.Run """" & pyw & """ """ & script & """", 0, False
