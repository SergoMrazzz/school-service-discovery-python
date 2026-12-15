param(
    [ValidateRange(1, 1000)]
    [int]$Concurrency = 25,
    [ValidateRange(1024, 65535)]
    [int]$Port = 8081,
    [ValidateRange(1, 100000)]
    [int]$RateLimitRequests = 2000,
    [ValidateRange(1, 300)]
    [int]$StartupTimeoutSeconds = 30
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
$RuntimeDirectory = Join-Path $ProjectRoot '.runtime'
$LogDirectory = Join-Path $RuntimeDirectory 'logs'
$process = $null
$token = [guid]::NewGuid().ToString('N')
$oldRateLimit = $env:APP_GATEWAY_RATE_LIMIT_REQUESTS
$oldWindow = $env:APP_GATEWAY_RATE_LIMIT_WINDOW_SECONDS

function Get-TokenProcesses {
    param([string]$OwnerToken, [int]$RecordedProcessId)
    return @(
        Get-CimInstance Win32_Process |
            Where-Object {
                [int]$_.ProcessId -eq $RecordedProcessId -and
                $_.CommandLine -and
                $_.CommandLine.IndexOf(
                    $OwnerToken,
                    [System.StringComparison]::Ordinal
                ) -ge 0 -and
                $_.CommandLine.Contains('-m school_discovery.gateway')
            }
    )
}

function Test-GatewayHealth {
    param([int]$GatewayPort)
    Add-Type -AssemblyName System.Net.Http
    $handler = New-Object System.Net.Http.HttpClientHandler
    $handler.UseProxy = $false
    $client = New-Object System.Net.Http.HttpClient($handler)
    $client.Timeout = [TimeSpan]::FromSeconds(2)
    try {
        $response = $client.GetAsync(
            "http://127.0.0.1:$GatewayPort/health"
        ).GetAwaiter().GetResult()
        if (-not $response.IsSuccessStatusCode) {
            return $false
        }
        $health = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult() |
            ConvertFrom-Json
        return (
            $health.service -eq 'api-gateway' -and
            $health.status -eq 'ok'
        )
    }
    catch {
        return $false
    }
    finally {
        $client.Dispose()
        $handler.Dispose()
    }
}

try {
    if (-not (Test-Path $Python)) {
        throw "Project virtual-environment interpreter not found: $Python"
    }
    if ($RateLimitRequests -lt 1620) {
        throw 'RateLimitRequests must be at least 1620 for the default 20/100/500/1000 scenarios.'
    }
    $listeners = @(
        Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    )
    if ($listeners.Count -gt 0) {
        throw "Benchmark port $Port is already in use; no process was stopped."
    }
    if (-not (Test-Path $LogDirectory)) {
        New-Item -ItemType Directory -Path $LogDirectory -Force | Out-Null
    }

    $stdoutPath = Join-Path $LogDirectory "performance-gateway-$token.out.log"
    $stderrPath = Join-Path $LogDirectory "performance-gateway-$token.err.log"
    $env:APP_GATEWAY_RATE_LIMIT_REQUESTS = [string]$RateLimitRequests
    $env:APP_GATEWAY_RATE_LIMIT_WINDOW_SECONDS = '60'
    $arguments = '-m school_discovery.gateway --service-name api-gateway --host 127.0.0.1 --port {0} --process-token {1}' -f $Port, $token
    $process = Start-Process `
        -FilePath $Python `
        -ArgumentList $arguments `
        -WorkingDirectory $ProjectRoot `
        -WindowStyle Hidden `
        -RedirectStandardOutput $stdoutPath `
        -RedirectStandardError $stderrPath `
        -PassThru
    $env:APP_GATEWAY_RATE_LIMIT_REQUESTS = $oldRateLimit
    $env:APP_GATEWAY_RATE_LIMIT_WINDOW_SECONDS = $oldWindow

    $deadline = (Get-Date).AddSeconds($StartupTimeoutSeconds)
    $ready = $false
    do {
        if (Test-GatewayHealth $Port) {
            $ready = $true
            break
        }
        $owned = @(Get-TokenProcesses $token ([int]$process.Id))
        if ($owned.Count -eq 0) {
            break
        }
        Start-Sleep -Milliseconds 300
    } while ((Get-Date) -lt $deadline)
    if (-not $ready) {
        throw "Temporary benchmark Gateway did not become ready. See $stderrPath"
    }

    Write-Output (
        'Running isolated benchmark Gateway at 127.0.0.1:{0} with temporary limit {1}/60s and concurrency {2}.' -f
        $Port, $RateLimitRequests, $Concurrency
    )
    & $Python (Join-Path $ProjectRoot 'test-performance.py') `
        --base-url "http://127.0.0.1:$Port" `
        --concurrency $Concurrency `
        --scenarios 20 100 500 1000
    if ($LASTEXITCODE -ne 0) {
        throw "test-performance.py failed with exit code $LASTEXITCODE"
    }
}
catch {
    Write-Error ("FAIL performance test: {0}" -f $_.Exception.Message)
    exit 1
}
finally {
    $env:APP_GATEWAY_RATE_LIMIT_REQUESTS = $oldRateLimit
    $env:APP_GATEWAY_RATE_LIMIT_WINDOW_SECONDS = $oldWindow
    if ($null -ne $process) {
        $ownedProcesses = @(Get-TokenProcesses $token ([int]$process.Id))
        foreach ($ownedProcess in $ownedProcesses) {
            Stop-Process -Id ([int]$ownedProcess.ProcessId) -Force
        }
        if ($ownedProcesses.Count -eq 0) {
            $remainingListeners = @(
                Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
            )
            if ($remainingListeners.Count -gt 0) {
                Write-Warning (
                    'Could not verify ownership of the listener on benchmark port {0}; it was not terminated.' -f
                    $Port
                )
            }
        }
    }
}
