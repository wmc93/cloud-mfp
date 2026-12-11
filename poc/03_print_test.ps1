# POC 3 + 5: Render a small test page, estimate CMYK ink coverage, optionally print it through the
# Windows spooler with an explicit PrintTicket, then track the job and compare IPP ink levels.
#   -DryRun : render + coverage only (writes out\testpage.png), nothing is printed
param(
    [string]$PrinterName = 'EPSON L4260 Series',
    [ValidateSet('OneSided', 'TwoSidedLongEdge', 'TwoSidedShortEdge')][string]$Duplex = 'OneSided',
    [ValidateSet('Color', 'Grayscale', 'Monochrome')][string]$Color = 'Color',
    [ValidateSet('Normal', 'High')][string]$Quality = 'Normal',
    [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationCore, PresentationFramework, WindowsBase, System.Printing, ReachFramework

# ---------- 1. Build the page (A4 in WPF device-independent units, 96 per inch) ----------
$W = 793.7; $H = 1122.5
$visual = New-Object Windows.Media.DrawingVisual
$dc = $visual.RenderOpen()
$dc.DrawRectangle([Windows.Media.Brushes]::White, $null, (New-Object Windows.Rect 0, 0, $W, $H))
$face = New-Object Windows.Media.Typeface 'Segoe UI'
function Draw-Text($text, $x, $y, $size) {
    $ft = New-Object Windows.Media.FormattedText($text, [Globalization.CultureInfo]::InvariantCulture,
        [Windows.FlowDirection]::LeftToRight, $face, $size, [Windows.Media.Brushes]::Black, 1.0)
    $dc.DrawText($ft, (New-Object Windows.Point $x, $y))
}
$stamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
Draw-Text 'Cloud MFP POC - print test' 60 60 22
Draw-Text "$stamp  |  $Duplex  |  $Color  |  $Quality" 60 96 12
$swatches = @(
    @{ Name = 'C'; Color = [Windows.Media.Color]::FromRgb(0, 255, 255) },
    @{ Name = 'M'; Color = [Windows.Media.Color]::FromRgb(255, 0, 255) },
    @{ Name = 'Y'; Color = [Windows.Media.Color]::FromRgb(255, 255, 0) },
    @{ Name = 'K'; Color = [Windows.Media.Color]::FromRgb(0, 0, 0) }
)
$i = 0
foreach ($s in $swatches) {
    $x = 60 + $i * 50
    $dc.DrawRectangle((New-Object Windows.Media.SolidColorBrush $s.Color), $null, (New-Object Windows.Rect $x, 130, 36, 36))
    Draw-Text $s.Name ($x + 13) 170 11
    $i++
}
$dc.Close()

# ---------- 2. Rasterise at 72 dpi and estimate coverage per channel ----------
$dpi = 72
$pxW = [int]($W * $dpi / 96); $pxH = [int]($H * $dpi / 96)
$rtb = New-Object Windows.Media.Imaging.RenderTargetBitmap($pxW, $pxH, $dpi, $dpi, [Windows.Media.PixelFormats]::Pbgra32)
$rtb.Render($visual)
$stride = $pxW * 4
$pixels = New-Object byte[] ($stride * $pxH)
$rtb.CopyPixels($pixels, $stride, 0)
$cov = @{ C = 0.0; M = 0.0; Y = 0.0; K = 0.0 }
for ($p = 0; $p -lt $pixels.Length; $p += 4) {
    $b = $pixels[$p] / 255.0; $g = $pixels[$p + 1] / 255.0; $r = $pixels[$p + 2] / 255.0
    $k = 1 - [Math]::Max($r, [Math]::Max($g, $b))
    if ($k -lt 1) {
        $cov.C += (1 - $r - $k) / (1 - $k); $cov.M += (1 - $g - $k) / (1 - $k); $cov.Y += (1 - $b - $k) / (1 - $k)
    }
    $cov.K += $k
}
$n = $pxW * $pxH
$coverage = [ordered]@{}
foreach ($ch in 'C', 'M', 'Y', 'K') { $coverage[$ch] = [Math]::Round(100 * $cov[$ch] / $n, 3) }

$outDir = Join-Path $PSScriptRoot 'out'
New-Item -ItemType Directory -Force $outDir | Out-Null
$enc = New-Object Windows.Media.Imaging.PngBitmapEncoder
$enc.Frames.Add([Windows.Media.Imaging.BitmapFrame]::Create($rtb))
$fs = [IO.File]::Create((Join-Path $outDir 'testpage.png')); $enc.Save($fs); $fs.Close()
"Coverage % of page area (ISO 5% page ~ 5.0): C={0} M={1} Y={2} K={3}" -f $coverage.C, $coverage.M, $coverage.Y, $coverage.K
if ($DryRun) { 'DryRun: rendered out\testpage.png, nothing printed.'; return }

# ---------- 3. Print with an explicit PrintTicket and track the job ----------
function Get-InkLevels {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $null = [Windows.Devices.Printers.IppPrintDevice, Windows.Devices.Printers, ContentType = WindowsRuntime]
    $dev = [Windows.Devices.Printers.IppPrintDevice]::FromPrinterName($PrinterName)
    $names = [System.Collections.Generic.List[string]]::new(); $names.Add('marker-levels')
    # Indexing the WinRT IMapView with ['key'] returns null in PowerShell 5.1; enumerate the pairs instead.
    foreach ($kv in $dev.GetPrinterAttributes($names)) {
        if ($kv.Key -eq 'marker-levels') { return (@($kv.Value.GetIntegerArray()) -join '/') }
    }
}
$inkBefore = Get-InkLevels
$server = New-Object System.Printing.LocalPrintServer
$queue = $server.GetPrintQueue($PrinterName)
$ticket = $queue.DefaultPrintTicket.Clone()
$ticket.PageMediaSize = New-Object System.Printing.PageMediaSize([System.Printing.PageMediaSizeName]::ISOA4)
$ticket.PageMediaType = [System.Printing.PageMediaType]::Plain
$ticket.Duplexing = [System.Printing.Duplexing]::$Duplex
$ticket.OutputColor = [System.Printing.OutputColor]::$Color
$ticket.OutputQuality = [System.Printing.OutputQuality]::$Quality
$ticket.CopyCount = 1
$merged = $queue.MergeAndValidatePrintTicket($queue.UserPrintTicket, $ticket).ValidatedPrintTicket
$queue.CurrentJobSettings.Description = "CloudMFP POC test $stamp"
$writer = [System.Printing.PrintQueue]::CreateXpsDocumentWriter($queue)
$sw = [Diagnostics.Stopwatch]::StartNew()
$writer.Write($visual, $merged)
"Submitted at $stamp; tracking job..."
# Spooler "Completed" only means the data reached the device. Physical completion is tracked through the
# IPP printer-state (4 = processing, 3 = idle). Retained jobs stay listed, so stop on Completed/Error.
function Get-IppState {
    $dev = [Windows.Devices.Printers.IppPrintDevice]::FromPrinterName($PrinterName)
    $names = [System.Collections.Generic.List[string]]::new(); $names.Add('printer-state'); $names.Add('printer-state-reasons')
    $r = @{}
    foreach ($kv in $dev.GetPrinterAttributes($names)) {
        $r[$kv.Key] = if ($kv.Key -eq 'printer-state') { $kv.Value.GetEnumArray()[0] } else { $kv.Value.GetKeywordArray() -join ',' }
    }
    $r
}
$spoolDone = $null; $sawProcessing = $false
for ($t = 0; $t -lt 240; $t++) {
    $queue.Refresh()
    $job = $queue.GetPrintJobInfoCollection() | Where-Object { $_.Name -like "CloudMFP POC test $stamp*" } | Select-Object -First 1
    $ipp = Get-IppState
    $js = if ($job) { $job.JobStatus } else { 'gone' }
    '{0,5:N1}s  spooler={1}  ipp-state={2}  reasons={3}' -f $sw.Elapsed.TotalSeconds, $js, $ipp['printer-state'], $ipp['printer-state-reasons']
    if (-not $spoolDone -and ($js -match 'Completed|Printed|gone')) { $spoolDone = $sw.Elapsed.TotalSeconds }
    if ($js -match 'Error') { 'Job error'; break }
    if ($ipp['printer-state'] -eq 4) { $sawProcessing = $true }
    if ($spoolDone -and $sawProcessing -and $ipp['printer-state'] -eq 3) { break }
    if ($spoolDone -and -not $sawProcessing -and ($sw.Elapsed.TotalSeconds - $spoolDone) -gt 30) { 'No IPP processing state seen within 30 s after spooling'; break }
    Start-Sleep -Milliseconds 500
}
'Spooler handed off after {0:N1}s; printer idle again after {1:N1}s' -f $spoolDone, $sw.Elapsed.TotalSeconds
"Ink levels K/C/M/Y before: $inkBefore  after: $(Get-InkLevels)"
