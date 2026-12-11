# Run every non-printing POC step in order. Printing (03 without -DryRun) is left out on purpose:
# it uses paper and ink, so run it by hand.
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
& (Join-Path $here '01_ipp_attributes.ps1')
py -I (Join-Path $here 'ipp_parse.py') (Join-Path $here 'out\ipp_attributes.bin') (Join-Path $here 'out\ipp_attributes.json')
& (Join-Path $here '02_wia_scan.ps1') -Path epson -Dpi 150 | Format-List
& (Join-Path $here '02_wia_scan.ps1') -Path escl -Dpi 200 | Format-List
& (Join-Path $here 'scan_stats.ps1')
& (Join-Path $here '03_print_test.ps1') -DryRun
