Option Explicit
On Error Resume Next

Dim shell, fso, baseDir, scriptPath, command
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
scriptPath = baseDir & "\start-asset-hub.ps1"

If Not fso.FileExists(scriptPath) Then
    shell.Popup "Asset Hub launcher script is missing: " & scriptPath, 0, "Asset Hub", 16
    WScript.Quit 1
End If

command = "powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File """ & scriptPath & """"
shell.Run command, 0, False

If Err.Number <> 0 Then
    shell.Popup "Asset Hub could not start: " & Err.Description, 0, "Asset Hub", 16
    WScript.Quit 1
End If
WScript.Quit 0
