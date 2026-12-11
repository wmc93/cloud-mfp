# POC 1: Read all IPP printer attributes through Windows IPP-over-USB (WinRT IppPrintDevice).
# Writes the raw IPP Get-Printer-Attributes response; ipp_parse.py turns it into JSON.
param(
    [string]$PrinterName = 'EPSON L4260 Series',
    [string]$OutFile = (Join-Path $PSScriptRoot 'out\ipp_attributes.bin')
)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Devices.Printers.IppPrintDevice, Windows.Devices.Printers, ContentType = WindowsRuntime]

$dev = [Windows.Devices.Printers.IppPrintDevice]::FromPrinterName($PrinterName)
if (-not $dev) { throw "IPP printer not found: $PrinterName" }

$names = [System.Collections.Generic.List[string]]::new()
$names.Add('all')
$names.Add('media-col-database')
$buf = $dev.GetPrinterAttributesAsBuffer($names)
# PowerShell 5.1 sees the IBuffer as a bare __ComObject; reflection Invoke lets the CLR QI it to IBuffer.
$toArray = [System.Runtime.InteropServices.WindowsRuntime.WindowsRuntimeBufferExtensions].GetMethod('ToArray', [Type[]]@([Windows.Storage.Streams.IBuffer]))
$bytes = [byte[]]$toArray.Invoke($null, @($buf))

New-Item -ItemType Directory -Force (Split-Path $OutFile) | Out-Null
[IO.File]::WriteAllBytes($OutFile, $bytes)
"Saved $($bytes.Length) bytes -> $OutFile"
