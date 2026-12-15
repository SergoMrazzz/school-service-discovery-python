$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'

if (-not (Test-Path $Python)) {
    Write-Error "Project virtual-environment interpreter not found: $Python"
    exit 1
}

Push-Location $ProjectRoot
try {
    Write-Output '== Circuit Breaker deterministic demonstration =='
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\test-circuit-breaker.ps1
    if ($LASTEXITCODE -ne 0) { throw 'test-circuit-breaker.ps1 failed' }

    Write-Output '== Retry and exponential backoff deterministic demonstration =='
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\test-retry.ps1
    if ($LASTEXITCODE -ne 0) { throw 'test-retry.ps1 failed' }

    Write-Output '== Fallback deterministic demonstration =='
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\test-fallback.ps1
    if ($LASTEXITCODE -ne 0) { throw 'test-fallback.ps1 failed' }

    Write-Output '== Resilience-focused unit and fault-injection tests =='
    & $Python -m pytest -q `
        tests\test_circuit_breaker.py `
        tests\test_retry.py `
        tests\test_fallback.py `
        tests\test_fault_injection.py `
        tests\test_student_client.py `
        tests\test_gateway.py
    if ($LASTEXITCODE -ne 0) {
        throw "Resilience pytest tests failed with exit code $LASTEXITCODE"
    }
    Write-Output 'PASS deterministic resilience demonstrations and tests completed.'
}
catch {
    Write-Error ("FAIL resilience test suite: {0}" -f $_.Exception.Message)
    exit 1
}
finally {
    Pop-Location
}
