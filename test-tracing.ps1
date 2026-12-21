param(
    [string]$GatewayUrl = $(if ($env:APP_GATEWAY_URL) { $env:APP_GATEWAY_URL } else { 'http://127.0.0.1:8080' }),
    [string]$JaegerUrl = 'http://127.0.0.1:16686',
    [ValidateRange(1, 180)]
    [int]$TimeoutSeconds = 60
)

$ErrorActionPreference = 'Stop'
$traceId = [guid]::NewGuid().ToString('N')
$parentSpanId = [guid]::NewGuid().ToString('N').Substring(0, 16)
$requestId = 'trace-' + [guid]::NewGuid().ToString('N').Substring(0, 20)
$traceState = 'copilot=smoke'
$traceparent = "00-$traceId-$parentSpanId-01"
$uri = "$($GatewayUrl.TrimEnd('/'))/api/grades/student/1"
$deadline = (Get-Date).AddSeconds($TimeoutSeconds)

function Get-AttributeValue {
    param(
        [object[]]$Attributes,
        [string]$Name
    )
    $attribute = $Attributes | Where-Object { $_.key -eq $Name } | Select-Object -First 1
    if ($null -eq $attribute) {
        return $null
    }
    if ($null -ne $attribute.value.stringValue) {
        return [string]$attribute.value.stringValue
    }
    if ($null -ne $attribute.value.intValue) {
        return [string]$attribute.value.intValue
    }
    if ($null -ne $attribute.value.boolValue) {
        return [string]$attribute.value.boolValue
    }
    return $null
}

function Convert-JaegerTrace {
    param([object]$TraceResponse)

    $spans = New-Object System.Collections.ArrayList
    foreach ($resourceSpan in @($TraceResponse.result.resourceSpans)) {
        $serviceName = Get-AttributeValue `
            -Attributes @($resourceSpan.resource.attributes) `
            -Name 'service.name'
        foreach ($scopeSpan in @($resourceSpan.scopeSpans)) {
            foreach ($span in @($scopeSpan.spans)) {
                [void]$spans.Add([pscustomobject]@{
                    service = $serviceName
                    traceId = [string]$span.traceId
                    spanId = [string]$span.spanId
                    parentSpanId = [string]$span.parentSpanId
                    traceState = [string]$span.traceState
                    name = [string]$span.name
                    kind = [int]$span.kind
                    startTimeUnixNano = [decimal]$span.startTimeUnixNano
                    endTimeUnixNano = [decimal]$span.endTimeUnixNano
                    attributes = @($span.attributes)
                })
            }
        }
    }
    return @($spans)
}

try {
    $response = Invoke-WebRequest `
        -Uri $uri `
        -Headers @{
            traceparent = $traceparent
            tracestate = $traceState
            'X-Request-ID' = $requestId
        } `
        -UseBasicParsing `
        -TimeoutSec 10
    if ($response.StatusCode -ne 200) {
        throw "Gateway returned HTTP $($response.StatusCode), expected 200."
    }
    if ($response.Headers['X-Request-ID'] -ne $requestId) {
        throw 'Gateway did not preserve the distinct X-Request-ID.'
    }
    $responseBody = $response.Content | ConvertFrom-Json
    if ($responseBody.request_id -ne $requestId) {
        throw 'The grade-service response did not preserve the X-Request-ID through the downstream request.'
    }

    $trace = $null
    $spans = @()
    $services = @()
    $lastQueryError = $null
    do {
        try {
            $trace = Invoke-RestMethod `
                -Uri "$($JaegerUrl.TrimEnd('/'))/api/v3/traces/$traceId" `
                -TimeoutSec 5
            if (@($trace.result.resourceSpans).Count -gt 0) {
                $spans = @(Convert-JaegerTrace -TraceResponse $trace)
                $services = @(
                    $spans.service |
                        Where-Object { $_ } |
                        Select-Object -Unique
                )
                $hasAllServices = $true
                foreach ($requiredService in @(
                    'api-gateway',
                    'grade-service',
                    'student-service'
                )) {
                    if ($services -notcontains $requiredService) {
                        $hasAllServices = $false
                    }
                }
                if ($hasAllServices) {
                    break
                }
            }
        }
        catch {
            $statusCode = $null
            if ($_.Exception.Response -and $_.Exception.Response.StatusCode) {
                $statusCode = [int]$_.Exception.Response.StatusCode
            }
            if ($statusCode -ne 404) {
                throw "Jaeger v3 trace lookup failed with HTTP ${statusCode}: $($_.Exception.Message)"
            }
            $lastQueryError = $_.Exception.Message
        }
        Start-Sleep -Milliseconds 500
    } while ((Get-Date) -lt $deadline)

    if ($null -eq $trace -or $spans.Count -eq 0) {
        throw "Jaeger did not return trace $traceId within $TimeoutSeconds seconds. Last lookup: $lastQueryError"
    }

    if ($services -notcontains 'api-gateway' -or
        $services -notcontains 'grade-service' -or
        $services -notcontains 'student-service') {
        throw "Jaeger returned only a partial trace for $TimeoutSeconds seconds. Services found: $($services -join ', ')."
    }
    if (@($spans | Where-Object { $_.traceId -ne $traceId }).Count -gt 0) {
        throw 'Jaeger returned one or more spans with a different Trace ID.'
    }
    if (@($spans.spanId | Select-Object -Unique).Count -ne $spans.Count) {
        throw 'Jaeger trace contains duplicate Span IDs.'
    }
    $unconnectedSpans = @(
        $spans | Where-Object {
            -not $_.parentSpanId -or $_.parentSpanId -eq '0000000000000000'
        }
    )
    $externalParents = @(
        $spans | Where-Object {
            $_.parentSpanId -and
            $_.parentSpanId -ne '0000000000000000' -and
            $spans.spanId -notcontains $_.parentSpanId
        }
    )
    if ($unconnectedSpans.Count -gt 0 -or $externalParents.Count -ne 1 -or
        $externalParents[0].service -ne 'api-gateway' -or
        $externalParents[0].kind -ne 2 -or
        $externalParents[0].parentSpanId -ne $parentSpanId) {
        throw 'Trace contains disconnected roots or does not preserve the single external parent at the Gateway boundary.'
    }

    $services = @($spans.service | Where-Object { $_ } | Select-Object -Unique)
    foreach ($requiredService in @('api-gateway', 'grade-service', 'student-service')) {
        if ($services -notcontains $requiredService) {
            throw "Trace $traceId is missing required service '$requiredService'. Found: $($services -join ', ')."
        }
    }

    $gatewayClient = $spans |
        Where-Object { $_.service -eq 'api-gateway' -and $_.kind -eq 3 } |
        Select-Object -First 1
    $gradeServer = $spans |
        Where-Object {
            $_.service -eq 'grade-service' -and
            $_.kind -eq 2 -and
            (Get-AttributeValue -Attributes $_.attributes -Name 'http.route') -eq '/api/grades/student/{student_id}'
        } |
        Select-Object -First 1
    $gradeClient = $spans |
        Where-Object { $_.service -eq 'grade-service' -and $_.kind -eq 3 } |
        Select-Object -First 1
    $studentServer = $spans |
        Where-Object {
            $_.service -eq 'student-service' -and
            $_.kind -eq 2 -and
            (Get-AttributeValue -Attributes $_.attributes -Name 'http.route') -eq '/api/students/{student_id}'
        } |
        Select-Object -First 1

    if ($null -eq $gatewayClient -or $null -eq $gradeServer -or
        $null -eq $gradeClient -or $null -eq $studentServer) {
        throw "Trace $traceId lacks expected Gateway/grade/student HTTP client/server spans."
    }
    if ($gradeServer.parentSpanId -ne $gatewayClient.spanId) {
        throw "grade-service span parent $($gradeServer.parentSpanId) does not match Gateway HTTPX span $($gatewayClient.spanId)."
    }
    if ($studentServer.parentSpanId -ne $gradeClient.spanId) {
        throw "student-service span parent $($studentServer.parentSpanId) does not match grade-service HTTPX span $($gradeClient.spanId)."
    }
    foreach ($downstreamSpan in @($gradeServer, $studentServer)) {
        if ($downstreamSpan.traceState -ne $traceState) {
            throw "$($downstreamSpan.service) did not preserve the incoming W3C tracestate."
        }
    }

    $totalDurationMs = [math]::Round(
        ([double](($spans | Measure-Object -Property endTimeUnixNano -Maximum).Maximum) -
        [double](($spans | Measure-Object -Property startTimeUnixNano -Minimum).Minimum)) / 1000000,
        3
    )
    Write-Output "PASS Gateway request returned HTTP $($response.StatusCode)."
    Write-Output "PASS Jaeger v3 API returned the exact trace ID: $traceId"
    Write-Output "PASS distributed services: $($services -join ', ')"
    Write-Output "PASS spans: $($spans.Count); unique Span IDs; one Trace ID."
    Write-Output "PASS parent-child: api-gateway HTTPX -> grade-service HTTP server -> grade-service HTTPX -> student-service HTTP server."
    Write-Output "PASS X-Request-ID is distinct and preserved through the grade response: $requestId"
    Write-Output 'PASS W3C tracestate is preserved through grade-service and student-service.'
    Write-Output "Observed trace timeline duration: $totalDurationMs ms"
    exit 0
}
catch {
    Write-Error "FAIL tracing smoke test: $($_.Exception.Message)"
    exit 1
}
