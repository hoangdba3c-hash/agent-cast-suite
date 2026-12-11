param([ValidateSet('install','scan','verify','ui')][string]$Action = 'install')
$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$candidates = @()
foreach ($name in @('py.exe','python.exe','python3.exe')) {
    $cmd = Get-Command $name -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notlike '*\Microsoft\WindowsApps\*') {
        $prefix = @(); if ($name -eq 'py.exe') { $prefix = @('-3') }
        $candidates += @{ Exe=$cmd.Source; Prefix=$prefix }
    }
}
$known = @("$env:LOCALAPPDATA\Programs\Python\Python*\python.exe", "$env:ProgramFiles\Python*\python.exe")
foreach ($pattern in $known) {
    foreach ($item in (Get-ChildItem -Path $pattern -File -ErrorAction SilentlyContinue | Sort-Object FullName -Descending)) {
        $candidates += @{ Exe=$item.FullName; Prefix=@() }
    }
}
foreach ($candidate in $candidates) {
    $exe = $candidate.Exe; $prefix = $candidate.Prefix
    & $exe @prefix -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>$null
    if ($LASTEXITCODE -eq 0) {
        Write-Host "Python: $exe"
        & $exe @prefix (Join-Path $PSScriptRoot 'install.py') $Action
        exit $LASTEXITCODE
    }
}
Write-Host 'Python 3.9+ was not found. Install Python from https://www.python.org/downloads/windows/' -ForegroundColor Yellow
Write-Host 'Enable Add python.exe to PATH during setup, then run install.cmd again.'
Write-Host 'No administrator privileges or automatic downloads are required by this package.'
exit 3
