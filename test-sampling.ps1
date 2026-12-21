param(
    [ValidateRange(1, 10000)]
    [int]$Requests = 100,
    [ValidateRange(1, 20)]
    [int]$Concurrency = 5
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $Python)) {
    throw "Project virtual-environment interpreter not found: $Python"
}

Push-Location $ProjectRoot
try {
    & $Python -m performance.sampling_comparison `
        --requests $Requests `
        --concurrency $Concurrency
    if ($LASTEXITCODE -ne 0) {
        throw "Sampling comparison failed with exit code $LASTEXITCODE."
    }
}
finally {
    Pop-Location
}
