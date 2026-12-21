param(
    [switch]$SkipLiveJaeger
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $Python)) {
    throw "Project virtual-environment interpreter not found: $Python"
}

Push-Location $ProjectRoot
try {
    Write-Output '== Tracing unit and mocked integration tests =='
    & $Python -m pytest tests\test_tracing.py tests\test_gateway.py -q
    if ($LASTEXITCODE -ne 0) {
        throw "Tracing tests failed with exit code $LASTEXITCODE."
    }

    Write-Output '== Local sampling comparison (in-memory exporter) =='
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\test-sampling.ps1
    if ($LASTEXITCODE -ne 0) {
        throw "Sampling comparison failed with exit code $LASTEXITCODE."
    }

    if (-not $SkipLiveJaeger) {
        Write-Output '== Live Gateway-to-Jaeger tracing =='
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\test-tracing.ps1
        if ($LASTEXITCODE -ne 0) {
            throw "Live tracing test failed with exit code $LASTEXITCODE."
        }
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\test-trace-propagation.ps1
        if ($LASTEXITCODE -ne 0) {
            throw "Live propagation test failed with exit code $LASTEXITCODE."
        }
    }

    Write-Output 'PASS observability checks completed.'
}
catch {
    Write-Error "FAIL test-observability.ps1: $($_.Exception.Message)"
    exit 1
}
finally {
    Pop-Location
}
