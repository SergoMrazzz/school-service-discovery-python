$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$RuntimeDirectory = Join-Path $ProjectRoot '.runtime'
$StatePath = Join-Path $RuntimeDirectory 'managed-processes.json'

function Get-ConsulAddress {
    if (-not [string]::IsNullOrWhiteSpace($env:APP_CONSUL_URL)) {
        return $env:APP_CONSUL_URL.TrimEnd('/')
    }

    $envPath = Join-Path $ProjectRoot '.env'
    if (Test-Path $envPath) {
        foreach ($line in Get-Content $envPath) {
            $match = [regex]::Match($line, '^\s*APP_CONSUL_URL\s*=\s*(.*?)\s*$')
            if ($match.Success) {
                $value = $match.Groups[1].Value.Trim('"', "'")
                if (-not [string]::IsNullOrWhiteSpace($value)) {
                    return $value.TrimEnd('/')
                }
            }
        }
    }
    return 'http://127.0.0.1:8500'
}

if (-not (Test-Path $StatePath)) {
    Write-Output 'No project-managed services are recorded; nothing was stopped.'
    exit 0
}

try {
    $savedState = (
        [System.IO.File]::ReadAllText($StatePath) | ConvertFrom-Json
    )
}
catch {
    throw "Could not read managed-process state '$StatePath': $($_.Exception.Message)"
}

$ConsulAddress = Get-ConsulAddress
$remainingRecords = New-Object System.Collections.ArrayList
$stopErrors = New-Object System.Collections.ArrayList
$processSnapshot = @(Get-CimInstance Win32_Process)

foreach ($record in @($savedState.instances)) {
    if ($null -eq $record) {
        continue
    }

    $recordHadError = $false
    if (
        $record.consulRegistered -ne $false -and
        -not [string]::IsNullOrWhiteSpace([string]$record.instanceId)
    ) {
        try {
            $escapedId = [uri]::EscapeDataString([string]$record.instanceId)
            Invoke-RestMethod `
                -Method Put `
                -Uri "$ConsulAddress/v1/agent/service/deregister/$escapedId" `
                -TimeoutSec 4 | Out-Null
            Write-Output (
                '{0} | instance={1} | status=deregistered' -f
                $record.serviceName,
                $record.instanceId
            )
        }
        catch {
            $statusCode = $null
            if ($_.Exception.Response -and $_.Exception.Response.StatusCode) {
                $statusCode = [int]$_.Exception.Response.StatusCode
            }
            if ($statusCode -eq 404) {
                Write-Output (
                    '{0} | instance={1} | status=already absent from Consul' -f
                    $record.serviceName, $record.instanceId
                )
            }
            else {
                $recordHadError = $true
                [void]$stopErrors.Add(
                    "Deregistration failed for $($record.instanceId): $($_.Exception.Message)"
                )
            }
        }
    }

    $recordedIds = @($record.processIds | ForEach-Object { [int]$_ })
    if ($record.rootProcessId) {
        $recordedIds += [int]$record.rootProcessId
    }
    $token = [string]$record.ownerToken
    $ownedProcesses = @(
        $processSnapshot |
            Where-Object {
                $recordedIds -contains [int]$_.ProcessId -and
                $_.CommandLine -and
                $_.CommandLine.IndexOf(
                    $token,
                    [System.StringComparison]::Ordinal
                ) -ge 0
            } |
            Sort-Object CreationDate -Descending
    )

    foreach ($ownedProcess in $ownedProcesses) {
        try {
            Stop-Process -Id ([int]$ownedProcess.ProcessId) -Force
            Write-Output (
                '{0} | pid={1} | status=stopped' -f
                $record.serviceName,
                $ownedProcess.ProcessId
            )
        }
        catch {
            $recordHadError = $true
            [void]$stopErrors.Add(
                "Could not stop owned PID $($ownedProcess.ProcessId): $($_.Exception.Message)"
            )
        }
    }

    $remainingOwned = @(
        Get-CimInstance Win32_Process |
            Where-Object {
                $recordedIds -contains [int]$_.ProcessId -and
                $_.CommandLine -and
                $_.CommandLine.IndexOf(
                    $token,
                    [System.StringComparison]::Ordinal
                ) -ge 0
            }
    )
    if ($remainingOwned.Count -gt 0 -or $recordHadError) {
        [void]$remainingRecords.Add($record)
    }
}

if ($remainingRecords.Count -eq 0) {
    Remove-Item -Path $StatePath -Force
}
else {
    $temporaryPath = "$StatePath.tmp"
    $json = ConvertTo-Json `
        -InputObject ([ordered]@{ instances = @($remainingRecords) }) `
        -Depth 8
    [System.IO.File]::WriteAllText(
        $temporaryPath,
        $json,
        (New-Object System.Text.UTF8Encoding($false))
    )
    Move-Item -Path $temporaryPath -Destination $StatePath -Force
}

if ($stopErrors.Count -gt 0) {
    foreach ($message in $stopErrors) {
        Write-Error $message
    }
    exit 1
}
Write-Output 'All processes started by start-all.ps1 have been stopped.'
