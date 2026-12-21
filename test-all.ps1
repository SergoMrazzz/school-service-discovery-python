param(
    [switch]$SkipLiveFailover,
    [switch]$SkipLoadBalancing,
    [switch]$RunPerformanceBenchmark
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'

if (-not (Test-Path $Python)) {
    Write-Error "Project virtual-environment interpreter not found: $Python"
    exit 1
}

Push-Location $ProjectRoot
try {
    Write-Output '== Python compilation =='
    & $Python -m compileall -q school_discovery tests performance test-performance.py
    if ($LASTEXITCODE -ne 0) {
        throw "compileall failed with exit code $LASTEXITCODE"
    }

    Write-Output '== PowerShell syntax =='
    $scriptErrors = @()
    foreach ($scriptName in @(
        'start-all.ps1',
        'stop-all.ps1',
        'test-gateway.ps1',
        'test-loadbalancing.ps1',
        'test-failover.ps1',
        'test-performance.ps1',
        'test-circuit-breaker.ps1',
        'test-retry.ps1',
        'test-fallback.ps1',
        'test-resilience.ps1',
        'start-jaeger.ps1',
        'stop-jaeger.ps1',
        'test-tracing.ps1',
        'test-trace-propagation.ps1',
        'test-observability.ps1',
        'test-sampling.ps1',
        'test-all.ps1'
    )) {
        $parseErrors = @()
        [System.Management.Automation.Language.Parser]::ParseFile(
            (Join-Path $ProjectRoot $scriptName),
            [ref]$null,
            [ref]$parseErrors
        ) | Out-Null
        if ($parseErrors.Count -gt 0) {
            $scriptErrors += $parseErrors
        }
    }
    if ($scriptErrors.Count -gt 0) {
        throw "PowerShell parsing failed: $($scriptErrors[0].Message)"
    }

    Write-Output '== Python unit tests, including mocked Consul outage/recovery =='
    & $Python -m pytest -q
    if ($LASTEXITCODE -ne 0) {
        throw "pytest failed with exit code $LASTEXITCODE"
    }

    Write-Output '== Deterministic Circuit Breaker, Retry and Fallback scenarios =='
    & $Python -m school_discovery.resilience_demo --scenario all
    if ($LASTEXITCODE -ne 0) {
        throw "resilience_demo failed with exit code $LASTEXITCODE"
    }

    Write-Output '== Start or reuse services: two student-service instances =='
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-all.ps1 -StudentInstances 2
    if ($LASTEXITCODE -ne 0) {
        throw "start-all.ps1 failed with exit code $LASTEXITCODE"
    }

    Write-Output '== API Gateway routing and rate limiting =='
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\test-gateway.ps1
    if ($LASTEXITCODE -ne 0) {
        throw "test-gateway.ps1 failed with exit code $LASTEXITCODE"
    }

    if (-not $SkipLoadBalancing) {
        Write-Output '== Sequential Load Balancing =='
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\test-loadbalancing.ps1
        if ($LASTEXITCODE -ne 0) {
            throw "test-loadbalancing.ps1 failed with exit code $LASTEXITCODE"
        }
    }

    if (-not $SkipLiveFailover) {
        Write-Output '== Forced failure, Consul detection, failover, and recovery =='
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\test-failover.ps1
        if ($LASTEXITCODE -ne 0) {
            throw "test-failover.ps1 failed with exit code $LASTEXITCODE"
        }
    }

    if ($RunPerformanceBenchmark) {
        Write-Output '== Bounded performance benchmark on isolated temporary Gateway =='
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\test-performance.ps1
        if ($LASTEXITCODE -ne 0) {
            throw "test-performance.ps1 failed with exit code $LASTEXITCODE"
        }
    }

    Write-Output 'PASS all requested automated/live checks completed.'
    Write-Output 'Live Consul agent outage is NOT VERIFIED: this script does not stop or alter a shared agent.'
}
catch {
    Write-Error "FAIL test-all.ps1: $($_.Exception.Message)"
    exit 1
}
finally {
    Pop-Location
}
