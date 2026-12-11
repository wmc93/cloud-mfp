# Build the desktop app (dist\CloudMFP\CloudMFP.exe) and put shortcuts on the desktop and in the Start menu.
#
#   .\scripts\build-desktop.ps1                   # data stays in this project's data\ folder
#   .\scripts\build-desktop.ps1 -DataDir D:\mfp   # or anywhere else
#   .\scripts\build-desktop.ps1 -NoShortcut
#
# The exe bundles Python, the server, the printer agent and the web UI. It still needs the Microsoft Edge
# WebView2 runtime, which Windows 10/11 already has.
param([string]$DataDir = '', [switch]$NoShortcut)
# PyInstaller logs to stderr; Windows PowerShell would treat that as an error under 'Stop', so check exit codes.
$ErrorActionPreference = 'Continue'

$root = Split-Path $PSScriptRoot -Parent
$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not $DataDir) { $DataDir = Join-Path $root 'data' }
$static = Join-Path $root 'mfp\server\static'
$icon = Join-Path $root 'assets\cloudmfp.ico'

& $py -m pip install -q pyinstaller
& $py (Join-Path $root 'scripts\make_icon.py') | Out-Null

& $py -m PyInstaller --noconfirm --clean --windowed --name CloudMFP --icon $icon `
    --distpath (Join-Path $root 'dist') --workpath (Join-Path $root 'build\pyinstaller') `
    --specpath (Join-Path $root 'build') `
    --add-data "$static;mfp\server\static" `
    --collect-all webview --collect-all pypdfium2 --collect-all pypdfium2_raw --collect-all winrt `
    --collect-submodules uvicorn --hidden-import mfp.agent.windows --hidden-import mfp.agent.driver `
    --hidden-import pystray._win32 --hidden-import mfp.appicon `
    --exclude-module fastmcp --exclude-module mfp.mcp_server `
    (Join-Path $root 'scripts\cloudmfp_launcher.py')
if ($LASTEXITCODE) { throw "PyInstaller failed ($LASTEXITCODE)" }

$exe = Join-Path $root 'dist\CloudMFP\CloudMFP.exe'
"Built $exe"

if (-not $NoShortcut) {
    $shell = New-Object -ComObject WScript.Shell
    $places = @([Environment]::GetFolderPath('Desktop'), (Join-Path ([Environment]::GetFolderPath('Programs')) ''))
    foreach ($dir in $places) {
        $lnk = $shell.CreateShortcut((Join-Path $dir '雲端事務機.lnk'))
        $lnk.TargetPath = $exe
        $lnk.Arguments = "--data `"$DataDir`""
        $lnk.WorkingDirectory = Split-Path $exe
        $lnk.IconLocation = "$exe,0"
        $lnk.Description = '雲端事務機：列印、掃描、影印'
        $lnk.Save()
        "Shortcut: $($lnk.FullName)"
    }
}
