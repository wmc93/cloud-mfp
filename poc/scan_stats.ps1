# Helper: print brightness stats for scan PNGs and write 200 px wide thumbnails (*_thumb.png) next to them.
param([string]$Dir = (Join-Path $PSScriptRoot 'out'))
Add-Type -AssemblyName System.Drawing
foreach ($f in Get-ChildItem $Dir -Filter 'scan_*.png' | Where-Object Name -notlike '*_thumb*') {
    $b = [Drawing.Bitmap]::FromFile($f.FullName)
    $sum = 0; $n = 0; $min = 255; $max = 0
    for ($y = 0; $y -lt $b.Height; $y += 40) {
        for ($x = 0; $x -lt $b.Width; $x += 40) {
            $c = $b.GetPixel($x, $y); $l = [int](($c.R + $c.G + $c.B) / 3)
            $sum += $l; $n++
            if ($l -lt $min) { $min = $l }
            if ($l -gt $max) { $max = $l }
        }
    }
    '{0}: {1}x{2} mean={3:N0} min={4} max={5}' -f $f.Name, $b.Width, $b.Height, ($sum / $n), $min, $max
    $t = $b.GetThumbnailImage(200, [int](200 * $b.Height / $b.Width), $null, [IntPtr]::Zero)
    $t.Save(($f.FullName -replace '\.png$', '_thumb.png'))
    $t.Dispose(); $b.Dispose()
}
