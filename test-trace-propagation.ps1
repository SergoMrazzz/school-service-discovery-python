param(
    [string]$GatewayUrl = $(if ($env:APP_GATEWAY_URL) { $env:APP_GATEWAY_URL } else { 'http://127.0.0.1:8080' }),
    [string]$JaegerUrl = 'http://127.0.0.1:16686',
    [ValidateRange(1, 180)]
    [int]$TimeoutSeconds = 60
)

$ErrorActionPreference = 'Stop'
$smokeTest = Join-Path $PSScriptRoot 'test-tracing.ps1'
& $smokeTest `
    -GatewayUrl $GatewayUrl `
    -JaegerUrl $JaegerUrl `
    -TimeoutSeconds $TimeoutSeconds
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

Write-Output 'PASS W3C traceparent and tracestate reach both downstream services; X-Request-ID remains distinct.'
exit 0
