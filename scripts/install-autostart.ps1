# Start the desktop app (server + printer agent + floating box) when you log on. No administrator rights needed.
# Easier: in the app, Settings -> "桌面程式" -> turn on "開機時自動啟動". This script writes the same entry.
#
#   .\scripts\install-autostart.ps1                 # register
#   .\scripts\install-autostart.ps1 -Remove         # unregister
#
# Uses dist\CloudMFP\CloudMFP.exe when it has been built (scripts\build-desktop.ps1), otherwise runs the
# source with the project's Python. It starts as the floating box; double-click the box for the full window.
# The entry is HKCU\Software\Microsoft\Windows\CurrentVersion\Run\CloudMFP. Scheduled tasks from older
# versions ("CloudMFP Server", "CloudMFP Agent", "CloudMFP Desktop") are removed.
param([switch]$Remove, [string]$DataDir = '')

$root = Split-Path $PSScriptRoot -Parent
if (-not $DataDir) { $DataDir = Join-Path $root 'data' }
$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
foreach ($old in 'CloudMFP Server', 'CloudMFP Agent', 'CloudMFP Desktop') {
    Unregister-ScheduledTask -TaskName $old -Confirm:$false -ErrorAction SilentlyContinue
}
if ($Remove) {
    Remove-ItemProperty -Path $runKey -Name 'CloudMFP' -ErrorAction SilentlyContinue
    'Removed.'
    return
}

$exe = Join-Path $root 'dist\CloudMFP\CloudMFP.exe'
if (Test-Path $exe) {
    $command = "`"$exe`" --float --data `"$DataDir`""
} else {
    $command = "`"$(Join-Path $root '.venv\Scripts\pythonw.exe')`" -m mfp.desktop --float --data `"$DataDir`""
}
Set-ItemProperty -Path $runKey -Name 'CloudMFP' -Value $command
"Registered: $command"
