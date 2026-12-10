' run_update_daily_hidden.vbs - windowless wrapper for the DailyUpdate scheduled task.
'
' Why: the task used to launch update_daily.bat directly; the console window it created could be
' closed/disconnected (STATUS_CONTROL_C_EXIT 0xC000013A), killing the whole 70-minute pipeline
' mid-run (2026-10-27, 11-03, 11-05, 11-06 all died this way). This wrapper runs cmd with a
' hidden window (style 0) and waits, so a console close cannot deliver CTRL_C to the pipeline.
' A single retry is kept for source flakiness.
Dim sh, base, cmd, rc
Set sh = CreateObject("WScript.Shell")
base = Left(WScript.ScriptFullName, InStrRev(WScript.ScriptFullName, "\"))
cmd = "cmd /c """"" & base & "..\backend\update_daily.bat"""""
rc = sh.Run(cmd, 0, True)
WScript.Quit rc
