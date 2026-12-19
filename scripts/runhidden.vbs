' Silently launch start_kb.ps1 (window mode 0 = hidden, False = do not wait).
' Scheduled task calls: wscript.exe "<root>\scripts\runhidden.vbs"
' -Force is only for boot start: bypass the 15-minute watchdog throttle so every
' service comes up immediately. The watchdog task calls start_kb.ps1 directly
' (no -Force) and is throttled inside the script.
' Paths are derived from this file's location, so the repo can live in any folder.
Set fso = CreateObject("Scripting.FileSystemObject")
Set ws = CreateObject("WScript.Shell")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
root = fso.GetParentFolderName(scriptDir)
script = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File """ & scriptDir & "\start_kb.ps1"" -Root """ & root & """ -Force"
ws.Run script, 0, False