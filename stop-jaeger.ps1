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
    throw 'Docker Desktop is unavailable; no container was changed.'
}

$containerIds = @(& docker @ComposeArguments ps --quiet jaeger)
if ($LASTEXITCODE -ne 0) {
    throw "Could not inspect the project-owned Jaeger container: $LASTEXITCODE."
}
if ($containerIds.Count -eq 0 -or [string]::IsNullOrWhiteSpace([string]$containerIds[0])) {
    Write-Output 'Jaeger is not running for the school-observability Compose project.'
    exit 0
}

& docker @ComposeArguments stop jaeger
if ($LASTEXITCODE -ne 0) {
    throw "Could not stop the project-owned Jaeger container: $LASTEXITCODE."
}
Write-Output 'PASS stopped only the Jaeger service in school-observability.'
Write-Output 'Container and data were not removed; no other Docker resources were changed.'
