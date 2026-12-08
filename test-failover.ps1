param(
    [ValidateRange(10, 300)]
    [int]$DetectionTimeoutSeconds = 90,
    [ValidateRange(10, 180)]
    [int]$RecoveryTimeoutSeconds = 60,
    [ValidateRange(2, 100)]
    [int]$RequestCount = 10,
    [ValidateRange(1, 30)]
    [int]$RequestTimeoutSeconds = 8,
    [ValidateRange(50, 5000)]
    [int]$PollIntervalMilliseconds = 250
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
$RuntimeDirectory = Join-Path $ProjectRoot '.runtime'
$LogDirectory = Join-Path $RuntimeDirectory 'logs'
$StatePath = Join-Path $RuntimeDirectory 'managed-processes.json'
$ResultsPath = Join-Path $RuntimeDirectory 'failover-results.json'
$script:ManagedRecords = $null
$script:FailedRecord = $null
$script:FailureTriggered = $false
$script:Recovered = $false
$script:FailureData = $null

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

function Write-ManagedState {
    param([object[]]$Records)
    if (-not (Test-Path $RuntimeDirectory)) {
        New-Item -ItemType Directory -Path $RuntimeDirectory -Force | Out-Null
    }
    $temporaryPath = "$StatePath.tmp"
    $json = ConvertTo-Json -InputObject ([ordered]@{ instances = @($Records) }) -Depth 8
    [System.IO.File]::WriteAllText(
        $temporaryPath,
        $json,
        (New-Object System.Text.UTF8Encoding($false))
    )
    Move-Item -Path $temporaryPath -Destination $StatePath -Force
}

function Write-FailoverResults {
    param([object]$Results)
    $temporaryPath = "$ResultsPath.tmp"
    $json = ConvertTo-Json -InputObject $Results -Depth 8
    [System.IO.File]::WriteAllText(
        $temporaryPath,
        $json,
        (New-Object System.Text.UTF8Encoding($false))
    )
    Move-Item -Path $temporaryPath -Destination $ResultsPath -Force
}

function Get-ConsulArray {
    param([string]$Uri)
    $response = Invoke-WebRequest -Uri $Uri -TimeoutSec 5
    return ($response.Content | ConvertFrom-Json)
}

function Get-HealthyInstances {
    param([string]$ServiceName)
    $escapedName = [uri]::EscapeDataString($ServiceName)
    $entries = @(Get-ConsulArray "$script:ConsulAddress/v1/health/service/$escapedName`?passing=true")
    foreach ($entry in $entries) {
        if (
            $null -ne $entry.Service -and
            [string]$entry.Service.Service -eq $ServiceName -and
            [int]$entry.Service.Port -gt 0 -and
            @($entry.Checks | Where-Object { $_.Status -ne 'passing' }).Count -eq 0
        ) {
            Write-Output $entry
        }
    }
}

function Get-InstanceInfo {
    param($Service)
    $address = [string]$Service.Address
    if ($address.Contains(':')) {
        $address = "[$address]"
    }
    return Invoke-RestMethod `
        -Uri "http://$address`:$([int]$Service.Port)/info" `
        -TimeoutSec $RequestTimeoutSeconds
}

function Get-GradeService {
    $instances = @(Get-HealthyInstances 'grade-service')
    if ($instances.Count -eq 0) {
        throw 'No healthy grade-service instance is registered.'
    }
    return $instances[0].Service
}

function Test-RecordOwnsProcess {
    param($Record, $Process)
    if (-not (Test-Path $Python)) {
        return $false
    }
    $payload = [ordered]@{
        record = @{
            serviceName = [string]$Record.serviceName
            ownerToken = [string]$Record.ownerToken
            processIds = @($Record.processIds | ForEach-Object { [int]$_ })
            rootProcessId = [int]$Record.rootProcessId
        }
        processId = [int]$Process.ProcessId
        commandLine = [string]$Process.CommandLine
        serviceName = 'student-service'
    } | ConvertTo-Json -Compress -Depth 5
    $pythonCode = (
        'import json,sys; from school_discovery.process_ownership import ' +
        'is_owned_service_process; d=json.load(sys.stdin); ' +
        'sys.exit(0 if is_owned_service_process(d[''record''], d[''processId''], ' +
        'd[''commandLine''], d[''serviceName'']) else 1)'
    )
    $payload | & $Python -c $pythonCode 2>$null
    return $LASTEXITCODE -eq 0
}

function Get-OwnedProcesses {
    param($Record)
    $recordedIds = @($Record.processIds | ForEach-Object { [int]$_ })
    if ($Record.rootProcessId) {
        $recordedIds += [int]$Record.rootProcessId
    }
    $processes = @(
        Get-CimInstance Win32_Process |
            Where-Object {
                $recordedIds -contains [int]$_.ProcessId -and
                (Test-RecordOwnsProcess $Record $_)
            }
    )
    if ($processes.Count -eq 0) {
        throw "No live PID matches the owner token and managed PID record for $($Record.instanceId)."
    }
    return $processes
}

function Get-HealthRecord {
    param([string]$InstanceId)
    $entries = @(Get-ConsulArray "$script:ConsulAddress/v1/health/service/student-service`?passing=false")
    foreach ($entry in $entries) {
        if ($entry.Service.ID -eq $InstanceId) {
            return $entry
        }
    }
    return $null
}

function Test-CatalogContains {
    param([string]$InstanceId)
    try {
        $catalog = @(Get-ConsulArray "$script:ConsulAddress/v1/catalog/service/student-service")
        foreach ($entry in $catalog) {
            if ($entry.ServiceID -eq $InstanceId) {
                return $true
            }
        }
        return $false
    }
    catch {
        return $null
    }
}

function Start-RecoveredInstance {
    if (-not (Test-Path $Python)) {
        throw "Project virtual-environment interpreter not found: $Python"
    }
    if (-not (Test-Path $LogDirectory)) {
        New-Item -ItemType Directory -Path $LogDirectory -Force | Out-Null
    }

    $token = [guid]::NewGuid().ToString('N')
    $stdoutPath = Join-Path $LogDirectory "student-service-recovery-$token.out.log"
    $stderrPath = Join-Path $LogDirectory "student-service-recovery-$token.err.log"
    $record = [pscustomobject]@{
        serviceName = 'student-service'
        instanceId = $null
        port = $null
        ownerToken = $token
        rootProcessId = 0
        processIds = @()
        startedUtc = (Get-Date).ToUniversalTime().ToString('o')
        stdout = $stdoutPath
        stderr = $stderrPath
    }
    [void]$script:ManagedRecords.Add($record)
    Write-ManagedState @($script:ManagedRecords)

    $arguments = '-m school_discovery --service-name student-service --port 0 --process-token {0}' -f $token
    $process = Start-Process `
        -FilePath $Python `
        -ArgumentList $arguments `
        -WorkingDirectory $ProjectRoot `
        -WindowStyle Hidden `
        -RedirectStandardOutput $stdoutPath `
        -RedirectStandardError $stderrPath `
        -PassThru
    $record.rootProcessId = [int]$process.Id
    $record.processIds = @([int]$process.Id)
    Write-ManagedState @($script:ManagedRecords)

    $deadline = (Get-Date).AddSeconds($RecoveryTimeoutSeconds)
    do {
        $processes = @(
            Get-CimInstance Win32_Process |
                Where-Object {
                    $_.CommandLine -and
                    $_.CommandLine.IndexOf($token, [System.StringComparison]::Ordinal) -ge 0
                }
        )
        if ($processes.Count -gt 0) {
            $record.processIds = @($processes | ForEach-Object { [int]$_.ProcessId })
            if ($record.processIds -notcontains [int]$process.Id) {
                $record.processIds += [int]$process.Id
            }
            Write-ManagedState @($script:ManagedRecords)
        }
        $instances = @(Get-HealthyInstances 'student-service')
        foreach ($entry in $instances) {
            try {
                $info = Get-InstanceInfo $entry.Service
                if (
                    $info.service_name -eq 'student-service' -and
                    $info.instance_id -eq $entry.Service.ID -and
                    [int]$info.listening_port -eq [int]$entry.Service.Port -and
                    $entry.Service.ID -notin @(
                        $script:FailureData.failedInstanceId,
                        $script:FailureData.survivorInstanceId
                    )
                ) {
                    $record.instanceId = [string]$entry.Service.ID
                    $record.port = [int]$entry.Service.Port
                    Write-ManagedState @($script:ManagedRecords)
                    return $entry
                }
            }
            catch {
            }
        }
        if ($processes.Count -eq 0) {
            break
        }
        Start-Sleep -Milliseconds $PollIntervalMilliseconds
    } while ((Get-Date) -lt $deadline)

    foreach ($ownedProcess in @(Get-OwnedProcesses $record)) {
        Stop-Process -Id ([int]$ownedProcess.ProcessId) -Force -ErrorAction SilentlyContinue
    }
    throw "Recovery instance did not become healthy. See $stderrPath"
}

$mainError = $null
try {
    if (-not (Test-Path $StatePath)) {
        throw "Managed state was not found. Run .\start-all.ps1 -StudentInstances 2 first."
    }
    $script:ConsulAddress = Get-ConsulAddress
    $leader = Invoke-RestMethod -Uri "$script:ConsulAddress/v1/status/leader" -TimeoutSec 3
    if ([string]::IsNullOrWhiteSpace([string]$leader)) {
        throw 'Consul is reachable but has no elected leader.'
    }

    $savedState = [System.IO.File]::ReadAllText($StatePath) | ConvertFrom-Json
    $script:ManagedRecords = New-Object System.Collections.ArrayList
    foreach ($record in @($savedState.instances)) {
        if ($null -ne $record) {
            [void]$script:ManagedRecords.Add($record)
        }
    }

    $healthyBefore = @(Get-HealthyInstances 'student-service')
    if ($healthyBefore.Count -ne 2) {
        throw "Expected exactly two healthy student-service instances; found $($healthyBefore.Count)."
    }

    $managedCandidates = @(
        foreach ($entry in $healthyBefore) {
            $record = @(
                $script:ManagedRecords |
                    Where-Object {
                        $_.serviceName -eq 'student-service' -and
                        $_.instanceId -eq $entry.Service.ID
                    }
            ) | Select-Object -First 1
            if ($null -ne $record) {
                [pscustomobject]@{ service = $entry.Service; record = $record }
            }
        }
    )
    if ($managedCandidates.Count -ne 2) {
        throw 'Both student-service instances must be present in project-managed state before failure testing.'
    }

    $target = $managedCandidates[0]
    $survivor = $managedCandidates[1].service
    $targetInfo = Get-InstanceInfo $target.service
    if (
        $targetInfo.instance_id -ne $target.service.ID -or
        [int]$targetInfo.listening_port -ne [int]$target.service.Port
    ) {
        throw 'Target /info metadata does not match the healthy Consul registration.'
    }
    $ownedProcesses = @(Get-OwnedProcesses $target.record)
    if (
        @($ownedProcesses | Where-Object {
            $_.CommandLine -and $_.CommandLine.Contains('-m school_discovery')
        }).Count -lt 1
    ) {
        throw 'Ownership validation did not find the target service worker process.'
    }

    Write-Output (
        'Target: instance={0} port={1}; survivor: instance={2} port={3}' -f
        $target.service.ID, $target.service.Port, $survivor.ID, $survivor.Port
    )
    Write-Output (
        'Managed PIDs to terminate: {0}' -f
        (($ownedProcesses | ForEach-Object { [int]$_.ProcessId }) -join ', ')
    )

    $script:FailureData = [ordered]@{
        failureStartedUtc = $null
        detectionUtc = $null
        detectionElapsedSeconds = $null
        failedInstanceId = [string]$target.service.ID
        failedPort = [int]$target.service.Port
        failedManagedPids = @($ownedProcesses | ForEach-Object { [int]$_.ProcessId })
        criticalStatus = 'NOT OBSERVED'
        catalogEntryPresent = $null
        survivorInstanceId = [string]$survivor.ID
        survivorPort = [int]$survivor.Port
        failoverRequests = 0
        recoveryInstanceId = $null
        recoveryPort = $null
        recoveryRequests = @{}
    }

    $script:FailureData.failureStartedUtc = (Get-Date).ToUniversalTime().ToString('o')
    $script:FailureTriggered = $true
    foreach ($ownedProcess in ($ownedProcesses | Sort-Object {
        if ([int]$_.ProcessId -eq [int]$target.record.rootProcessId) { 1 } else { 0 }
    })) {
        Stop-Process -Id ([int]$ownedProcess.ProcessId) -Force
    }
    Write-Output (
        'Forced termination completed at {0}; no Consul deregistration was sent.' -f
        $script:FailureData.failureStartedUtc
    )

    $deadline = (Get-Date).AddSeconds($DetectionTimeoutSeconds)
    $detected = $false
    do {
        $passingInstances = @(Get-HealthyInstances 'student-service')
        if (@($passingInstances | Where-Object {
            $_.Service.ID -eq $target.service.ID
        }).Count -eq 0) {
            $script:FailureData.detectionUtc = (Get-Date).ToUniversalTime().ToString('o')
            $script:FailureData.detectionElapsedSeconds = (
                [DateTimeOffset]::Parse($script:FailureData.detectionUtc) -
                [DateTimeOffset]::Parse($script:FailureData.failureStartedUtc)
            ).TotalSeconds
            $healthRecord = Get-HealthRecord $target.service.ID
            if ($null -ne $healthRecord) {
                $serviceChecks = @(
                    $healthRecord.Checks |
                        Where-Object { $_.ServiceID -eq $target.service.ID }
                )
                if ($serviceChecks.Count -gt 0) {
                    $script:FailureData.criticalStatus = [string]$serviceChecks[0].Status
                }
            }
            $script:FailureData.catalogEntryPresent = Test-CatalogContains $target.service.ID
            $detected = $true
            break
        }
        Start-Sleep -Milliseconds $PollIntervalMilliseconds
    } while ((Get-Date) -lt $deadline)

    if (-not $detected) {
        throw "Failure detection timed out after $DetectionTimeoutSeconds seconds."
    }
    Write-Output (
        'PASS Consul excluded target from passing discovery in {0:N2}s; health={1}; catalog entry present={2}' -f
        $script:FailureData.detectionElapsedSeconds,
        $script:FailureData.criticalStatus,
        $script:FailureData.catalogEntryPresent
    )

    $remaining = @(Get-HealthyInstances 'student-service')
    if (
        $remaining.Count -ne 1 -or
        $remaining[0].Service.ID -ne $survivor.ID
    ) {
        throw 'The expected second student-service instance did not remain the sole healthy instance.'
    }
    $survivorInfo = Get-InstanceInfo $remaining[0].Service
    if ($survivorInfo.instance_id -ne $survivor.ID) {
        throw 'The surviving instance /info endpoint is not responding with its registered identity.'
    }

    $grade = Get-GradeService
    $gradeAddress = [string]$grade.Address
    if ($gradeAddress.Contains(':')) {
        $gradeAddress = "[$gradeAddress]"
    }
    $gradeUri = "http://$gradeAddress`:$([int]$grade.Port)/api/grades/student-service"
    $timer = [System.Diagnostics.Stopwatch]::StartNew()
    for ($index = 0; $index -lt $RequestCount; $index++) {
        $result = Invoke-RestMethod -Uri $gradeUri -TimeoutSec $RequestTimeoutSeconds
        if (
            $result.selectedInstanceId -ne $survivor.ID -or
            [int]$result.selectedPort -ne [int]$survivor.Port -or
            [int]$result.healthyInstanceCount -ne 1
        ) {
            throw "Failover response selected an unexpected instance: $($result | ConvertTo-Json -Compress)"
        }
        $script:FailureData.failoverRequests++
    }
    $timer.Stop()
    if ($timer.Elapsed.TotalSeconds -ge ($RequestCount * $RequestTimeoutSeconds)) {
        throw 'Failover requests exceeded the configured bounded request-time budget.'
    }
    Write-Output (
        'PASS failover: {0}/{0} grade requests reached survivor {1} in {2:N2}s.' -f
        $RequestCount, $survivor.ID, $timer.Elapsed.TotalSeconds
    )
}
catch {
    $mainError = $_.Exception.Message
}
finally {
    if ($script:FailureTriggered -and -not $script:Recovered) {
        try {
            Write-Output 'Restarting failed student-service with a new owner token and dynamic port.'
            $recoveredEntry = Start-RecoveredInstance
            $script:FailureData.recoveryInstanceId = [string]$recoveredEntry.Service.ID
            $script:FailureData.recoveryPort = [int]$recoveredEntry.Service.Port
            $script:Recovered = $true
            Write-Output (
                'PASS recovery registered a new instance: {0} port={1}' -f
                $script:FailureData.recoveryInstanceId,
                $script:FailureData.recoveryPort
            )
        }
        catch {
            $recoveryError = $_.Exception.Message
            if ($mainError) {
                $mainError = "$mainError; recovery also failed: $recoveryError"
            }
            else {
                $mainError = "Recovery failed: $recoveryError"
            }
        }
    }
}

if ($mainError) {
    if ($script:FailureData) {
        Write-FailoverResults $script:FailureData
    }
    Write-Error "FAIL failover test: $mainError"
    exit 1
}

try {
    if (-not $script:Recovered) {
        $recoveredEntry = Start-RecoveredInstance
        $script:FailureData.recoveryInstanceId = [string]$recoveredEntry.Service.ID
        $script:FailureData.recoveryPort = [int]$recoveredEntry.Service.Port
        $script:Recovered = $true
    }

    $healthyAfterRecovery = @(Get-HealthyInstances 'student-service')
    if ($healthyAfterRecovery.Count -ne 2) {
        throw "Expected two healthy instances after recovery; found $($healthyAfterRecovery.Count)."
    }
    if ($script:FailureData.recoveryInstanceId -eq $script:FailureData.failedInstanceId) {
        throw 'Recovered process reused the failed instance ID.'
    }

    $healthyIds = @($healthyAfterRecovery | ForEach-Object { [string]$_.Service.ID })
    $grade = Get-GradeService
    $gradeAddress = [string]$grade.Address
    if ($gradeAddress.Contains(':')) {
        $gradeAddress = "[$gradeAddress]"
    }
    $gradeUri = "http://$gradeAddress`:$([int]$grade.Port)/api/grades/student-service"
    for ($index = 0; $index -lt $RequestCount; $index++) {
        $result = Invoke-RestMethod -Uri $gradeUri -TimeoutSec $RequestTimeoutSeconds
        if ($healthyIds -notcontains [string]$result.selectedInstanceId) {
            throw "Recovered load balancer selected an instance outside the healthy registry: $($result.selectedInstanceId)"
        }
        if (-not $script:FailureData.recoveryRequests.ContainsKey([string]$result.selectedInstanceId)) {
            $script:FailureData.recoveryRequests[[string]$result.selectedInstanceId] = 0
        }
        $script:FailureData.recoveryRequests[[string]$result.selectedInstanceId]++
    }
    foreach ($instanceId in $healthyIds) {
        if (-not $script:FailureData.recoveryRequests.ContainsKey($instanceId)) {
            throw "Round robin did not send traffic to recovered instance $instanceId."
        }
    }

    Write-FailoverResults $script:FailureData
    foreach ($entry in $healthyAfterRecovery) {
        Write-Output (
            'PASS recovered service: {0} port={1}' -f
            $entry.Service.ID, $entry.Service.Port
        )
    }
    foreach ($instanceId in $script:FailureData.recoveryRequests.Keys) {
        Write-Output (
            'PASS recovery traffic: {0} requests to {1}' -f
            $script:FailureData.recoveryRequests[$instanceId], $instanceId
        )
    }
    Write-Output "Results saved to $ResultsPath"
}
catch {
    Write-FailoverResults $script:FailureData
    Write-Error "FAIL recovery verification: $($_.Exception.Message)"
    exit 1
}
