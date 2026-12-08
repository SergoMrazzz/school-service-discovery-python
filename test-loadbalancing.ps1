param(
    [ValidateRange(2, 100)]
    [int]$RequestCount = 20
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path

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

function Get-ConsulArray {
    param([string]$Uri)
    $response = Invoke-WebRequest -Uri $Uri -TimeoutSec 5
    $parsed = $response.Content | ConvertFrom-Json
    if ($null -eq $parsed) {
        return @()
    }
    return $parsed
}

function Get-ServiceUrl {
    param($Service, [string]$Path)
    $address = [string]$Service.Address
    if ($address.Contains(':')) {
        $address = "[$address]"
    }
    return "http://$address`:$([int]$Service.Port)$Path"
}

try {
    $ConsulAddress = Get-ConsulAddress
    $studentEntries = @(Get-ConsulArray "$ConsulAddress/v1/health/service/student-service`?passing=true")
    $studentInstances = @(
        foreach ($entry in $studentEntries) {
            if (
                $entry.Service.Service -eq 'student-service' -and
                @($entry.Checks | Where-Object { $_.Status -ne 'passing' }).Count -eq 0 -and
                $entry.Service.Port -gt 0
            ) {
                $entry.Service
            }
        }
    )
    $expectedById = @{}
    foreach ($instance in $studentInstances) {
        $expectedById[[string]$instance.ID] = [int]$instance.Port
    }
    if ($expectedById.Count -lt 2) {
        throw "Expected two healthy student-service instances; found $($expectedById.Count). Run .\start-all.ps1 -StudentInstances 2 first."
    }

    $gradeEntries = @(Get-ConsulArray "$ConsulAddress/v1/health/service/grade-service`?passing=true")
    $gradeService = $null
    foreach ($entry in $gradeEntries) {
        if (
            $entry.Service.Service -eq 'grade-service' -and
            @($entry.Checks | Where-Object { $_.Status -ne 'passing' }).Count -eq 0
        ) {
            $gradeService = $entry.Service
            break
        }
    }
    if ($null -eq $gradeService) {
        throw 'No healthy grade-service instance is registered in Consul.'
    }

    $gradeUrl = Get-ServiceUrl $gradeService '/api/grades/student-service'
    $counts = @{}
    for ($index = 0; $index -lt $RequestCount; $index++) {
        $result = Invoke-RestMethod -Uri $gradeUrl -TimeoutSec 10
        $instanceId = [string]$result.selectedInstanceId
        if (-not $expectedById.ContainsKey($instanceId)) {
            throw "Response used an instance ID not in the live healthy registry: $instanceId"
        }
        if ([int]$result.selectedPort -ne $expectedById[$instanceId]) {
            throw "Response port does not match Consul for instance $instanceId."
        }
        if ([int]$result.healthyInstanceCount -lt 2) {
            throw 'Grade service did not observe both healthy student instances.'
        }
        if (-not $counts.ContainsKey($instanceId)) {
            $counts[$instanceId] = 0
        }
        $counts[$instanceId]++
    }

    foreach ($instance in $studentInstances) {
        $instanceId = [string]$instance.ID
        if (-not $counts.ContainsKey($instanceId)) {
            throw "Round robin did not send any sequential requests to $instanceId."
        }
        Write-Output (
            'PASS instance={0} port={1} requests={2}' -f
            $instanceId, $instance.Port, $counts[$instanceId]
        )
    }
    $summary = (
        'PASS sequential round robin: {0} requests reached {1} healthy instances; ' +
        'selected ports matched the dynamic Consul registry.'
    ) -f $RequestCount, $expectedById.Count
    Write-Output $summary
}
catch {
    Write-Error ("FAIL load-balancing integration test: {0}" -f $_.Exception.Message)
    exit 1
}
