param(
    [ValidateRange(1, 100)]
    [int]$RateLimitProbeCount = 40
)

$ErrorActionPreference = 'Stop'
$GatewayUrl = 'http://127.0.0.1:8080'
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

function Get-HealthyConsulInstances {
    param([string]$ConsulAddress, [string]$ServiceName)
    $uri = "$ConsulAddress/v1/health/service/$ServiceName`?passing=true"
    $entries = Invoke-RestMethod -Uri $uri -TimeoutSec 5
    return @(
        foreach ($entry in @($entries)) {
            if (
                $entry.Service.Service -eq $ServiceName -and
                @($entry.Checks | Where-Object { $_.Status -ne 'passing' }).Count -eq 0
            ) {
                $entry.Service
            }
        }
    )
}

function Assert-Status {
    param($Response, [int]$ExpectedStatus, [string]$Operation)
    if ([int]$Response.StatusCode -ne $ExpectedStatus) {
        throw "$Operation returned HTTP $($Response.StatusCode), expected $ExpectedStatus."
    }
}

try {
    $health = Invoke-WebRequest `
        -Uri "$GatewayUrl/health" `
        -TimeoutSec 5 `
        -UseBasicParsing
    Assert-Status $health 200 'Gateway health'
    $healthBody = $health.Content | ConvertFrom-Json
    if ($healthBody.service -ne 'api-gateway' -or $healthBody.status -ne 'ok') {
        throw 'Gateway health response did not identify a healthy api-gateway.'
    }
    Write-Output 'PASS Gateway /health is ready on 127.0.0.1:8080.'

    $routeCases = @(
        @{ path = '/api/students'; property = 'service_name'; expected = 'student-service' },
        @{ path = '/api/grades'; property = 'service_name'; expected = 'grade-service' },
        @{ path = '/api/schedule'; property = 'service_name'; expected = 'schedule-service' },
        @{ path = '/api/attendance'; property = 'service_name'; expected = 'attendance-service' },
        @{ path = '/api/fees'; property = 'service_name'; expected = 'fee-service' }
    )
    foreach ($case in $routeCases) {
        $response = Invoke-RestMethod `
            -Uri "$GatewayUrl$($case.path)" `
            -TimeoutSec 10
        if ($response.($case.property) -ne $case.expected) {
            throw "$($case.path) did not reach $($case.expected)."
        }
        Write-Output "PASS $($case.path) -> $($case.expected)."
    }

    $traceId = 'gateway-smoke-' + [guid]::NewGuid().ToString('N')
    $student = Invoke-RestMethod `
        -Uri "$GatewayUrl/api/students/1?class_name=2A" `
        -Headers @{ 'X-Request-ID' = $traceId } `
        -TimeoutSec 10
    if (
        $student.student_id -ne 1 -or
        $student.class_name -ne '2A'
    ) {
        throw 'Student GET returned an unexpected response.'
    }
    Write-Output "PASS GET /api/students/1?class_name=2A => HTTP 200; student_id=$($student.student_id)."

    $studentPost = Invoke-RestMethod `
        -Uri "$GatewayUrl/api/students/lookup" `
        -Method Post `
        -ContentType 'application/json' `
        -Body '{"student_id":1,"class_name":"2A"}' `
        -TimeoutSec 10
    if ($studentPost.student_id -ne 1) {
        throw 'Student POST lookup returned an unexpected response.'
    }
    Write-Output 'PASS POST /api/students/lookup => HTTP 200.'

    $gradeHeaders = @{ 'X-Request-ID' = $traceId }
    $grade = Invoke-RestMethod `
        -Uri "$GatewayUrl/api/grades/student/1?class_name=2A" `
        -Headers $gradeHeaders `
        -TimeoutSec 10
    if (
        $grade.student.student_id -ne 1 -or
        $grade.request_id -ne $traceId
    ) {
        throw 'Grade GET did not return the student or propagate the request ID.'
    }
    Write-Output "PASS GET /api/grades/student/1 => HTTP 200; request_id=$($grade.request_id)."

    $gradePost = Invoke-RestMethod `
        -Uri "$GatewayUrl/api/grades/student/lookup" `
        -Method Post `
        -ContentType 'application/json' `
        -Headers @{ 'X-Request-ID' = $traceId } `
        -Body '{"student_id":1,"class_name":"2A"}' `
        -TimeoutSec 10
    if (
        $gradePost.student.student_id -ne 1 -or
        $gradePost.request_id -ne $traceId
    ) {
        throw 'Grade POST did not return the student or propagate the request ID.'
    }
    Write-Output 'PASS POST /api/grades/student/lookup => HTTP 200; request ID propagated.'

    try {
        Invoke-RestMethod -Uri "$GatewayUrl/api/students/999" -TimeoutSec 10 | Out-Null
        throw 'Unknown student ID unexpectedly returned a successful response.'
    }
    catch {
        $statusCode = $null
        if ($_.Exception.Response -and $_.Exception.Response.StatusCode) {
            $statusCode = [int]$_.Exception.Response.StatusCode
        }
        if ($statusCode -ne 404) {
            throw "Unknown student ID returned HTTP $statusCode instead of 404."
        }
    }
    Write-Output 'PASS Unknown student ID returns HTTP 404 through the Gateway.'

    $consulAddress = Get-ConsulAddress
    $studentInstances = @(Get-HealthyConsulInstances $consulAddress 'student-service')
    if ($studentInstances.Count -lt 2) {
        throw "Expected two healthy student-service instances; found $($studentInstances.Count)."
    }
    $studentIds = @($studentInstances | ForEach-Object { [string]$_.ID })
    $selectedCounts = @{}
    for ($index = 0; $index -lt 10; $index++) {
        $selection = Invoke-RestMethod `
            -Uri "$GatewayUrl/api/grades/student-service" `
            -TimeoutSec 10
        $selectedId = [string]$selection.selectedInstanceId
        if ($studentIds -notcontains $selectedId) {
            throw "Grade service selected an instance outside passing Consul results: $selectedId."
        }
        if (-not $selectedCounts.ContainsKey($selectedId)) {
            $selectedCounts[$selectedId] = 0
        }
        $selectedCounts[$selectedId]++
    }
    foreach ($instance in $studentInstances) {
        $instanceId = [string]$instance.ID
        if (-not $selectedCounts.ContainsKey($instanceId)) {
            throw "Gateway -> grade-service did not reach student-service instance $instanceId."
        }
        Write-Output (
            'PASS Gateway -> grade-service -> student-service: {0} port={1} requests={2}' -f
            $instanceId, $instance.Port, $selectedCounts[$instanceId]
        )
    }

    $rateLimited = $false
    $successCount = 0
    for ($index = 0; $index -lt $RateLimitProbeCount; $index++) {
        try {
            Invoke-WebRequest `
                -Uri "$GatewayUrl/api/students/1" `
                -TimeoutSec 10 `
                -UseBasicParsing | Out-Null
            $successCount++
        }
        catch {
            $statusCode = $null
            if ($_.Exception.Response -and $_.Exception.Response.StatusCode) {
                $statusCode = [int]$_.Exception.Response.StatusCode
            }
            if ($statusCode -eq 429) {
                $retryAfter = $_.Exception.Response.Headers['Retry-After']
                if (-not $retryAfter -or [int]$retryAfter -lt 1) {
                    throw 'Rate limit returned 429 without a valid Retry-After header.'
                }
                $rateLimited = $true
                break
            }
            throw
        }
    }
    if (-not $rateLimited) {
        throw "Rate limit did not return HTTP 429 within $RateLimitProbeCount requests."
    }
    $healthAfterLimit = Invoke-WebRequest `
        -Uri "$GatewayUrl/health" `
        -TimeoutSec 5 `
        -UseBasicParsing
    Assert-Status $healthAfterLimit 200 'Gateway health while rate limited'
    Write-Output (
        'PASS rate limiting: {0} successful probe(s), then HTTP 429 with Retry-After; /health remains available.' -f
        $successCount
    )

    Write-Output 'PASS API Gateway live integration checks completed.'
}
catch {
    Write-Error ("FAIL API Gateway integration test: {0}" -f $_.Exception.Message)
    exit 1
}
