# POC 2: Scan the flatbed through WIA 2.0 and save as PNG, with timing.
#   -Path epson : vendor WIA driver (\\.\Usbscan0), any dpi 50-1200
#   -Path escl  : Microsoft eSCL-over-USB class driver, dpi in 100/200/300/600/1200
param(
    [ValidateSet('epson', 'escl')][string]$Path = 'epson',
    [int]$Dpi = 150,
    [ValidateSet('color', 'gray', 'bw')][string]$Mode = 'color',
    [string]$OutFile = (Join-Path $PSScriptRoot "out\scan_$(Get-Date -Format yyyyMMdd_HHmmss).png")
)
$ErrorActionPreference = 'Stop'
$WIA_FORMAT_PNG = '{B96B3CAF-0728-11D3-9D7B-0000F81EF32E}'
$dataType = @{ color = 3; gray = 2; bw = 0 }[$Mode]
$bpp = @{ color = 24; gray = 8; bw = 1 }[$Mode]

$dm = New-Object -ComObject WIA.DeviceManager
$info = $dm.DeviceInfos | Where-Object {
    # The eSCL class device reports Type 65535 instead of 1 (scanner), so match on DeviceID only.
    (($Path -eq 'escl') -and $_.DeviceID -like 'SWD\EsclUsb*') -or (($Path -eq 'epson') -and $_.DeviceID -notlike 'SWD\EsclUsb*' -and $_.Type -eq 1)
} | Select-Object -First 1
if (-not $info) { throw "Scanner path not found: $Path" }

$item = $info.Connect().Items.Item(1)
# WIA Properties.Item() accepts the property ID as a string; assigning through the pipeline fails the COM cast.
function Set-WiaProp($id, $value) { $item.Properties.Item([string]$id).Value = $value }
Set-WiaProp 4103 $dataType          # Data Type
Set-WiaProp 4104 $bpp               # Bits Per Pixel
Set-WiaProp 6147 $Dpi               # Horizontal Resolution
Set-WiaProp 6148 $Dpi               # Vertical Resolution
$maxX = $item.Properties.Item('6151').SubTypeMax
$maxY = $item.Properties.Item('6152').SubTypeMax
Set-WiaProp 6151 $maxX              # full width
Set-WiaProp 6152 $maxY              # full height

$sw = [Diagnostics.Stopwatch]::StartNew()
$img = $item.Transfer($WIA_FORMAT_PNG)
$sw.Stop()
New-Item -ItemType Directory -Force (Split-Path $OutFile) | Out-Null
if ($img.FormatID -eq $WIA_FORMAT_PNG) {
    $img.SaveFile($OutFile)
} else {
    # Drivers often ignore the requested format and return BMP; WIA.ImageProcess cannot be configured
    # from PowerShell 5.1 (COM cast error), so convert in memory with System.Drawing instead.
    Add-Type -AssemblyName System.Drawing
    $bytes = [byte[]]$img.FileData.BinaryData
    $ms = New-Object IO.MemoryStream(, $bytes)
    $bmp = [Drawing.Image]::FromStream($ms)
    $bmp.Save($OutFile, [Drawing.Imaging.ImageFormat]::Png)
    $bmp.Dispose(); $ms.Dispose()
}
[pscustomobject]@{
    Path = $Path; Dpi = $Dpi; Mode = $Mode
    Width = $img.Width; Height = $img.Height
    Seconds = [math]::Round($sw.Elapsed.TotalSeconds, 1)
    SizeKB = [math]::Round((Get-Item $OutFile).Length / 1KB)
    File = $OutFile
}
