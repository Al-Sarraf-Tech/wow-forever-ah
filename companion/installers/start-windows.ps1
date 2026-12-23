# Forever AH Companion - Windows PowerShell launcher
# Right-click > "Run with PowerShell", or:  powershell -ExecutionPolicy Bypass -File .\start-windows.ps1
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$root = Split-Path -Parent (Split-Path -Parent $here)  # package root (parent of companion/)
Set-Location $root
try { $Host.UI.RawUI.WindowTitle = "Forever AH Companion Uploader" } catch {}

function Find-Python {
    foreach ($c in @(@("py", "-3"), @("python"), @("python3"))) {
        $cmd = Get-Command $c[0] -ErrorAction SilentlyContinue
        if ($cmd) {
            $pre = @(); if ($c.Count -gt 1) { $pre = $c[1..($c.Count-1)] }
            try {
                & $c[0] @pre -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" 2>$null
                if ($LASTEXITCODE -eq 0) { return @{ Exe = $c[0]; Pre = $pre } }
            } catch {}
        }
    }
    foreach ($exe in @((Join-Path $here "forever-ah-companion.exe"), (Join-Path $here "dist\forever-ah-companion.exe"))) {
        if (Test-Path $exe) { return @{ Exe = $exe; Pre = @() } }
    }
    return $null
}

$py = Find-Python
if (-not $py) {
    Write-Host ""
    Write-Host "  Python 3.9 or newer was not found." -ForegroundColor Yellow
    Write-Host "  Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH')"
    Write-Host "  or use the standalone forever-ah-companion.exe."
    Read-Host "Press Enter to close"
    exit 1
}

$cfg = Join-Path $root "companion.json"
$extra = @()
if (-not (Test-Path $cfg)) {
    Write-Host "First run: let's set up your server." -ForegroundColor Cyan
    $extra = @("--setup")
}
& $py.Exe @($py.Pre) -m companion.uploader @extra @args
$rc = $LASTEXITCODE
Write-Host ""
Write-Host "Uploader exited with code $rc."
Read-Host "Press Enter to close"
exit $rc

