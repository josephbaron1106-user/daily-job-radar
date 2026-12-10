Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

projectDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonwExe = projectDir & "\.venv\Scripts\pythonw.exe"
mainScript = projectDir & "\main.py"

shell.CurrentDirectory = projectDir
shell.Run """" & pythonwExe & """ """ & mainScript & """", 0, False
