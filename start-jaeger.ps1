$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$ComposeFile = Join-Path $ProjectRoot 'docker-compose.jaeger.yml'
$ComposeArguments = @(
    'compose',
    '--project-name', 'school-observability',
    '--file', $ComposeFile
)

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw 'Docker CLI is not installed or is not on PATH.'
}
& docker info --format '{{.ServerVersion}}' 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw 'Docker Desktop is unavailable. Start Docker Desktop and retry.'
}

& docker @ComposeArguments up -d
if ($LASTEXITCODE -ne 0) {
    throw "Jaeger Compose startup failed with exit code $LASTEXITCODE."
}

function Test-TcpPort {
    param([int]$Port)
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $pending = $client.BeginConnect('127.0.0.1', $Port, $null, $null)
        if (-not $pending.AsyncWaitHandle.WaitOne(1000)) {
            return $false
        }
        $client.EndConnect($pending)
        return $true
    }
    catch {
        return $false
    }
    finally {
        $client.Close()
    }
}

$deadline = (Get-Date).AddSeconds(90)
do {
    $portsReady = (Test-TcpPort 4317) -and
        (Test-TcpPort 4318) -and
        (Test-TcpPort 16686)
    if ($portsReady) {
        try {
            $ui = Invoke-WebRequest `
                -Uri 'http://127.0.0.1:16686/' `
                -UseBasicParsing `
                -TimeoutSec 3
            if ($ui.StatusCode -eq 200) {
                Write-Output 'PASS Jaeger UI: http://127.0.0.1:16686'
                Write-Output 'PASS OTLP gRPC listener: 127.0.0.1:4317'
                Write-Output 'PASS OTLP HTTP listener: 127.0.0.1:4318'
                Write-Output 'Jaeger uses transient in-memory storage.'
                exit 0
            }
        }
        catch {
            Write-Verbose "Jaeger UI is not ready yet: $($_.Exception.Message)"
        }
    }
    Start-Sleep -Seconds 2
} while ((Get-Date) -lt $deadline)

throw 'Jaeger did not make its UI and OTLP ports ready within 90 seconds.'
