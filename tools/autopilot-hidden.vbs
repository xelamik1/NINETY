' Starts the NINETY autopilot with NO window at all (PowerShell's -WindowStyle Hidden still flashes one).
' Used by the scheduled task that tools\install-autopilot.ps1 creates. Waits for the run to finish.
Dim shell, here
Set shell = CreateObject("WScript.Shell")
here = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)
shell.Run "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File """ & here & "\autopilot-run.ps1""", 0, True
