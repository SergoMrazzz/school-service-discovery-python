param(
    [ValidateRange(5, 180)]
    [int]$StartupTimeoutSeconds = 45,
    [ValidateRange(1, 10)]
    [int]$StudentInstances = 1
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
$RuntimeDirectory = Join-Path $ProjectRoot '.runtime'
$LogDirectory = Join-Path $RuntimeDirectory 'logs'
$StatePath = Join-Path $RuntimeDirectory 'managed-processes.json'
$ServiceNames = @('student-service', 'grade-service', 'schedule-service', 'attendance-service', 'fee-service')
$GatewayServiceName = 'api-gateway'
$GatewayHost = '127.0.0.1'
$GatewayPort = 8080
$Mutex = New-Object System.Threading.Mutex($false, 'Local\SchoolDiscoveryStartAll')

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
    $state = [ordered]@{ instances = @($Records) }
    $json = ConvertTo-Json -InputObject $state -Depth 8
    [System.IO.File]::WriteAllText(
        $temporaryPath,
        $json,
        (New-Object System.Text.UTF8Encoding($false))
    )
    Move-Item -Path $temporaryPath -Destination $StatePath -Force
}

function Get-ConsulInstances {
    param([string]$ConsulAddress, [string]$ServiceName)
    $escapedName = [uri]::EscapeDataString($ServiceName)
    $uri = "$ConsulAddress/v1/health/service/$escapedName`?passing=true"
    $response = Invoke-WebRequest -Uri $uri -TimeoutSec 4
    $parsed = $response.Content | ConvertFrom-Json
    if ($null -eq $parsed) {
        return @()
    }
    return $parsed
}

function Get-InfoReadyInstances {
    param([string]$ConsulAddress, [string]$ServiceName)
    $entries = @(Get-ConsulInstances $ConsulAddress $ServiceName)
    $readyInstances = New-Object System.Collections.ArrayList
    foreach ($entry in $entries) {
        if ($null -eq $entry -or $null -eq $entry.Service) {
            continue
        }
        $service = $entry.Service
        if ([string]$service.Service -ne $ServiceName) {
            continue
        }
        $address = [string]$service.Address
        if ($address.Contains(':')) {
            $address = "[$address]"
        }
        try {
            $info = Invoke-RestMethod `
                -Uri "http://$address`:$([int]$service.Port)/info" `
                -TimeoutSec 2
            if (
                [string]$info.service_name -eq $ServiceName -and
                [string]$info.instance_id -eq [string]$service.ID -and
                [int]$info.listening_port -eq [int]$service.Port
            ) {
                [void]$readyInstances.Add([pscustomobject]@{
                    serviceName = $ServiceName
                    instanceId = [string]$service.ID
                    address = [string]$service.Address
                    port = [int]$service.Port
                    status = 'Passing'
                })
            }
        }
        catch {
        }
    }
    foreach ($readyInstance in $readyInstances) {
        Write-Output $readyInstance
    }
}

function Get-TokenProcesses {
    param([string]$Token)
    return @(
        Get-CimInstance Win32_Process |
            Where-Object {
                $_.CommandLine -and
                $_.CommandLine.IndexOf($Token, [System.StringComparison]::Ordinal) -ge 0
            }
    )
}

function Get-GatewayInfo {
    param(
        [switch]$AllowUnavailable,
        [switch]$AllowStarting
    )

    $probe = New-Object System.Net.Sockets.TcpClient
    try {
        $probe.Connect($GatewayHost, $GatewayPort)
    }
    catch {
        $baseException = $_.Exception.GetBaseException()
        if (
            ($AllowUnavailable -or $AllowStarting) -and
            $baseException -is [System.Net.Sockets.SocketException] -and
            $baseException.SocketErrorCode -eq
                [System.Net.Sockets.SocketError]::ConnectionRefused
        ) {
            return $null
        }
        throw
    }
    finally {
        $probe.Close()
    }

    Add-Type -AssemblyName System.Net.Http
    $handler = New-Object System.Net.Http.HttpClientHandler
    $handler.UseProxy = $false
    $client = New-Object System.Net.Http.HttpClient($handler)
    $client.Timeout = [TimeSpan]::FromSeconds(2)
    try {
        $healthResponse = $client.GetAsync(
            "http://${GatewayHost}:$GatewayPort/health"
        ).GetAwaiter().GetResult()
        if (-not $healthResponse.IsSuccessStatusCode) {
            throw "Port $GatewayPort returned HTTP $([int]$healthResponse.StatusCode) for /health."
        }
        $health = $healthResponse.Content.ReadAsStringAsync().GetAwaiter().GetResult() |
            ConvertFrom-Json
        if ([string]$health.service -ne $GatewayServiceName) {
            throw "Port $GatewayPort is occupied by a different HTTP application."
        }
        $infoResponse = $client.GetAsync(
            "http://${GatewayHost}:$GatewayPort/info"
        ).GetAwaiter().GetResult()
        if (-not $infoResponse.IsSuccessStatusCode) {
            throw "Gateway /info returned HTTP $([int]$infoResponse.StatusCode)."
        }
        $info = $infoResponse.Content.ReadAsStringAsync().GetAwaiter().GetResult() |
            ConvertFrom-Json
        if (
            [string]$info.service_name -ne $GatewayServiceName -or
            [string]::IsNullOrWhiteSpace([string]$info.instance_id) -or
            [int]$info.listening_port -ne $GatewayPort
        ) {
            throw 'The API Gateway /info response did not match its listener.'
        }
        return $info
    }
    catch {
        $baseException = $_.Exception.GetBaseException()
        if (
            $AllowStarting -and
            $baseException -is [System.Threading.Tasks.TaskCanceledException]
        ) {
            return $null
        }
        throw
    }
    finally {
        $client.Dispose()
        $handler.Dispose()
    }
}

try {
    if (-not $Mutex.WaitOne(0)) {
        throw 'Another start-all.ps1 invocation is already running.'
    }
    if (-not (Test-Path $Python)) {
        throw "Project virtual-environment interpreter not found: $Python"
    }

    $ConsulAddress = Get-ConsulAddress
    try {
        $leader = Invoke-RestMethod -Uri "$ConsulAddress/v1/status/leader" -TimeoutSec 3
    }
    catch {
        throw "Consul is not accessible at the configured address: $($_.Exception.Message)"
    }
    if ([string]::IsNullOrWhiteSpace([string]$leader)) {
        throw 'Consul is reachable but has no elected leader.'
    }

    if (-not (Test-Path $LogDirectory)) {
        New-Item -ItemType Directory -Path $LogDirectory -Force | Out-Null
    }
    $managedRecords = New-Object System.Collections.ArrayList
    if (Test-Path $StatePath) {
        $savedState = (
            [System.IO.File]::ReadAllText($StatePath) | ConvertFrom-Json
        )
        foreach ($record in @($savedState.instances)) {
            if ($null -ne $record) {
                [void]$managedRecords.Add($record)
            }
        }

    }

    Write-Output 'Consul is reachable. Starting/reusing school services in order.'
    foreach ($serviceName in $ServiceNames) {
        $desiredInstances = 1
        if ($serviceName -eq 'student-service') {
            $desiredInstances = $StudentInstances
        }
        $readyInstances = @(Get-InfoReadyInstances $ConsulAddress $serviceName)
        foreach ($readyInstance in $readyInstances) {
            Write-Output (
                '{0} | instance={1} | port={2} | status={3} (reused)' -f
                $readyInstance.serviceName, $readyInstance.instanceId,
                $readyInstance.port, $readyInstance.status
            )
        }

        foreach ($record in @($managedRecords)) {
            if (
                $record.serviceName -eq $serviceName -and
                @($readyInstances | Where-Object {
                    $_.instanceId -eq $record.instanceId
                }).Count -eq 0
            ) {
                $tokenProcesses = @(Get-TokenProcesses ([string]$record.ownerToken))
                if ($tokenProcesses.Count -gt 0) {
                    throw "$serviceName is already managed but is not passing /info."
                }
            }
        }

        while ($readyInstances.Count -lt $desiredInstances) {
        $token = [guid]::NewGuid().ToString('N')
        $stdoutPath = Join-Path $LogDirectory "$serviceName-$token.out.log"
        $stderrPath = Join-Path $LogDirectory "$serviceName-$token.err.log"
        $arguments = '-m school_discovery --service-name {0} --port 0 --process-token {1}' -f $serviceName, $token
        $process = Start-Process `
            -FilePath $Python `
            -ArgumentList $arguments `
            -WorkingDirectory $ProjectRoot `
            -WindowStyle Hidden `
            -RedirectStandardOutput $stdoutPath `
            -RedirectStandardError $stderrPath `
            -PassThru

        $record = [pscustomobject]@{
            serviceName = $serviceName
            instanceId = $null
            port = $null
            ownerToken = $token
            rootProcessId = [int]$process.Id
            processIds = @([int]$process.Id)
            startedUtc = (Get-Date).ToUniversalTime().ToString('o')
            stdout = $stdoutPath
            stderr = $stderrPath
        }
        [void]$managedRecords.Add($record)
        Write-ManagedState @($managedRecords)

        $deadline = (Get-Date).AddSeconds($StartupTimeoutSeconds)
        $registeredInstance = $null
        do {
            $ownedProcesses = @(Get-TokenProcesses $token)
            if ($ownedProcesses.Count -gt 0) {
                $record.processIds = @($ownedProcesses | ForEach-Object { [int]$_.ProcessId })
                if ($record.processIds -notcontains [int]$process.Id) {
                    $record.processIds += [int]$process.Id
                }
                Write-ManagedState @($managedRecords)
            }
            $registeredInstances = @(
                Get-InfoReadyInstances $ConsulAddress $serviceName
            )
            $registeredInstance = $null
            foreach ($candidate in $registeredInstances) {
                if ($readyInstances.instanceId -notcontains $candidate.instanceId) {
                    $registeredInstance = $candidate
                    break
                }
            }
            if ($null -ne $registeredInstance -or $ownedProcesses.Count -eq 0) {
                break
            }
            Start-Sleep -Milliseconds 500
        } while ((Get-Date) -lt $deadline)

        if ($null -eq $registeredInstance) {
            foreach ($ownedProcess in @(Get-TokenProcesses $token)) {
                Stop-Process -Id ([int]$ownedProcess.ProcessId) -Force -ErrorAction SilentlyContinue
            }
            [void]$managedRecords.Remove($record)
            Write-ManagedState @($managedRecords)
            throw "Could not start $serviceName and observe passing /info. See logs: $stderrPath"
        }

        $record.instanceId = $registeredInstance.instanceId
        $record.port = $registeredInstance.port
        Write-ManagedState @($managedRecords)
        Write-Output (
            '{0} | instance={1} | port={2} | status=Passing (started)' -f
            $registeredInstance.serviceName, $registeredInstance.instanceId,
            $registeredInstance.port
        )
        $readyInstances += $registeredInstance
        }
    }

    $gatewayRecord = @(
        $managedRecords |
            Where-Object { $_.serviceName -eq $GatewayServiceName }
    ) | Select-Object -First 1
    $gatewayInfo = Get-GatewayInfo -AllowUnavailable
    if ($null -ne $gatewayInfo) {
        $ownedGateway = $false
        if (
            $null -ne $gatewayRecord -and
            -not [string]::IsNullOrWhiteSpace([string]$gatewayRecord.ownerToken)
        ) {
            $gatewayProcesses = @(
                Get-TokenProcesses ([string]$gatewayRecord.ownerToken)
            )
            if ($gatewayProcesses.Count -gt 0) {
                $gatewayRecord.processIds = @(
                    $gatewayProcesses | ForEach-Object { [int]$_.ProcessId }
                )
                $gatewayRecord.port = $GatewayPort
                Write-ManagedState @($managedRecords)
                $ownedGateway = $true
            }
        }
        $ownershipLabel = 'pre-existing, not managed by this script'
        if ($ownedGateway) {
            $ownershipLabel = 'reused'
        }
        Write-Output (
            '{0} | instance={1} | port={2} | status=Ready ({3})' -f
            $GatewayServiceName, $gatewayInfo.instance_id, $GatewayPort,
            $ownershipLabel
        )
    }
    else {
        if (
            $null -ne $gatewayRecord -and
            -not [string]::IsNullOrWhiteSpace([string]$gatewayRecord.ownerToken)
        ) {
            $existingGatewayProcesses = @(
                Get-TokenProcesses ([string]$gatewayRecord.ownerToken)
            )
            if ($existingGatewayProcesses.Count -gt 0) {
                throw 'api-gateway is already project-managed but is not ready; refusing to start a duplicate.'
            }
            [void]$managedRecords.Remove($gatewayRecord)
            $gatewayRecord = $null
            Write-ManagedState @($managedRecords)
        }

        $token = [guid]::NewGuid().ToString('N')
        $stdoutPath = Join-Path $LogDirectory "$GatewayServiceName-$token.out.log"
        $stderrPath = Join-Path $LogDirectory "$GatewayServiceName-$token.err.log"
        $arguments = '-m school_discovery.gateway --service-name api-gateway --host 127.0.0.1 --port 8080 --process-token {0}' -f $token
        $process = Start-Process `
            -FilePath $Python `
            -ArgumentList $arguments `
            -WorkingDirectory $ProjectRoot `
            -WindowStyle Hidden `
            -RedirectStandardOutput $stdoutPath `
            -RedirectStandardError $stderrPath `
            -PassThru

        $gatewayRecord = [pscustomobject]@{
            serviceName = $GatewayServiceName
            instanceId = $null
            port = $GatewayPort
            ownerToken = $token
            rootProcessId = [int]$process.Id
            processIds = @([int]$process.Id)
            startedUtc = (Get-Date).ToUniversalTime().ToString('o')
            stdout = $stdoutPath
            stderr = $stderrPath
            consulRegistered = $false
        }
        [void]$managedRecords.Add($gatewayRecord)
        Write-ManagedState @($managedRecords)

        $deadline = (Get-Date).AddSeconds($StartupTimeoutSeconds)
        $gatewayInfo = $null
        do {
            $gatewayProcesses = @(Get-TokenProcesses $token)
            if ($gatewayProcesses.Count -gt 0) {
                $gatewayRecord.processIds = @(
                    $gatewayProcesses | ForEach-Object { [int]$_.ProcessId }
                )
                if ($gatewayRecord.processIds -notcontains [int]$process.Id) {
                    $gatewayRecord.processIds += [int]$process.Id
                }
                Write-ManagedState @($managedRecords)
            }
            $gatewayInfo = Get-GatewayInfo -AllowUnavailable -AllowStarting
            if ($null -ne $gatewayInfo -or $gatewayProcesses.Count -eq 0) {
                break
            }
            Start-Sleep -Milliseconds 500
        } while ((Get-Date) -lt $deadline)

        if ($null -eq $gatewayInfo) {
            foreach ($ownedProcess in @(Get-TokenProcesses $token)) {
                Stop-Process -Id ([int]$ownedProcess.ProcessId) -Force -ErrorAction SilentlyContinue
            }
            [void]$managedRecords.Remove($gatewayRecord)
            Write-ManagedState @($managedRecords)
            throw "Could not start api-gateway on port $GatewayPort. See logs: $stderrPath"
        }

        Write-Output (
            '{0} | instance={1} | port={2} | status=Ready (started)' -f
            $GatewayServiceName, $gatewayInfo.instance_id, $GatewayPort
        )
    }
}
finally {
    if ($Mutex -and $Mutex.SafeWaitHandle -and -not $Mutex.SafeWaitHandle.IsClosed) {
        try {
            $Mutex.ReleaseMutex()
        }
        catch {
        }
    }
    $Mutex.Dispose()
}
