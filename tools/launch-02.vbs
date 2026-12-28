' CODE-02 quick launcher (hidden): ensure brain+memory engines are up (only if down),
' then start the HUD. Invoked by the Ctrl+Shift+O desktop shortcut.
Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
root = fso.GetParentFolderName(root)
WshShell.CurrentDirectory = root

' llama-server (:8080) — health check via HTTP; start only if down
On Error Resume Next
Set http = CreateObject("MSXML2.XMLHTTP")
http.Open "GET", "http://127.0.0.1:8080/health", False
http.Send
llamaUp = (Err.Number = 0 And http.Status = 200)
Err.Clear
If Not llamaUp Then
    WshShell.Run "powershell -NoProfile -ExecutionPolicy Bypass -File """ & root & "\tools\llama-server.ps1"" start", 0, False
    WScript.Sleep 3000
End If

' Qdrant (:6333) — same pattern
Set http2 = CreateObject("MSXML2.XMLHTTP")
http2.Open "GET", "http://127.0.0.1:6333/", False
http2.Send
qdrantUp = (Err.Number = 0 And http2.Status = 200)
Err.Clear
If Not qdrantUp Then
    WshShell.Run "powershell -NoProfile -ExecutionPolicy Bypass -File """ & root & "\tools\qdrant.ps1"" start", 0, False
    WScript.Sleep 2000
End If
On Error Goto 0

' Start the HUD (visible — it's the app window)
WshShell.Run """C:\Users\AIZEN D MANOJ\Documents\Projects\02\.venv\Scripts\python.exe"" main.py --hud", 1, False
