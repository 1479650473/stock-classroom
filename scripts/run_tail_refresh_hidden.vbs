' run_tail_refresh_hidden.vbs - windowless wrapper for the TailRefresh scheduled task (21:45).
Dim sh, base, cmd, rc
Set sh = CreateObject("WScript.Shell")
base = Left(WScript.ScriptFullName, InStrRev(WScript.ScriptFullName, "\"))
cmd = "cmd /c """"" & base & "tail_refresh.bat"""""
rc = sh.Run(cmd, 0, True)
WScript.Quit rc
