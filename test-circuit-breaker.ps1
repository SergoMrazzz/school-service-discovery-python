$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'

if (-not (Test-Path $Python)) {
    Write-Error "Project virtual-environment interpreter not found: $Python"
    exit 1
}

Push-Location $ProjectRoot
try {
    & $Python -m school_discovery.resilience_demo --scenario circuit
    if ($LASTEXITCODE -ne 0) {
        throw "Circuit Breaker demonstration failed with exit code $LASTEXITCODE"
    }
    Write-Output 'PASS Circuit Breaker state transitions and OPEN rejection verified.'
}
catch {
    Write-Error ("FAIL Circuit Breaker demonstration: {0}" -f $_.Exception.Message)
    exit 1
}
finally {
    Pop-Location
}
