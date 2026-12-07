<#
.SYNOPSIS
  Fault injection for the ticketing stack (CONTRACT.md 4.5, owner: Aiday).

.DESCRIPTION
  Run from the repository root while the stack is up (docker compose up -d --wait).
  A background job sends GET /health through nginx every 200 ms for the whole run and records
  every answer (time, HTTP status, replica that answered). Meanwhile the script breaks things:

    1. docker stop one api replica      -> requests must keep succeeding (nginx retries the next replica)
    2. docker restart postgres          -> /health may return 503 for a few seconds, then must recover,
                                           and a write (register a user) must work again
    3. docker kill one worker           -> the other worker must still issue the ticket of a new order
    4. docker stop redis                -> GET /admin/stats must still answer 200 ("cached": false)

  After every step it checks that the system recovered. Exit code 0 = all steps passed.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\fault_injection.ps1
#>
param(
    [string]$BaseUrl = "http://localhost:8080",
    [int]$RecoveryTimeoutSec = 180
)

$ErrorActionPreference = "Stop"
$Api = "$BaseUrl/api/v1"
$TrafficFile = Join-Path $env:TEMP "fault_injection_traffic.csv"
$Phases = New-Object System.Collections.ArrayList
$Results = New-Object System.Collections.ArrayList

# ---------- helpers ----------

function Write-Step([string]$Text) { Write-Host ""; Write-Host "=== $Text ===" -ForegroundColor Cyan }

function Get-HttpStatus([string]$Url) {
    # Returns the HTTP status code; 0 = no connection at all.
    try { return (Invoke-WebRequest -UseBasicParsing -Uri $Url -TimeoutSec 5).StatusCode }
    catch [System.Net.WebException] {
        if ($_.Exception.Response) { return [int]$_.Exception.Response.StatusCode }
        return 0
    }
}

function Invoke-Json([string]$Method, [string]$Url, $Body = $null, [hashtable]$Headers = @{}) {
    $params = @{ Method = $Method; Uri = $Url; Headers = $Headers; TimeoutSec = 30 }
    if ($null -ne $Body) { $params.Body = ($Body | ConvertTo-Json -Compress); $params.ContentType = "application/json" }
    return Invoke-RestMethod @params
}

function Get-JsonList([string]$Url, [hashtable]$Headers = @{}) {
    # Windows PowerShell 5.1 returns a JSON array as ONE object; this unrolls it into a real array.
    $content = (Invoke-WebRequest -UseBasicParsing -Uri $Url -Headers $Headers -TimeoutSec 30).Content
    return @($content | ConvertFrom-Json | ForEach-Object { $_ })
}

function Wait-Until([scriptblock]$Condition, [int]$TimeoutSec, [double]$EverySec = 1) {
    # Returns the number of seconds it took, or -1 on timeout.
    $sw = [Diagnostics.Stopwatch]::StartNew()
    while ($sw.Elapsed.TotalSeconds -lt $TimeoutSec) {
        try { if (& $Condition) { return [math]::Round($sw.Elapsed.TotalSeconds, 1) } } catch { }
        Start-Sleep -Milliseconds ([int]($EverySec * 1000))
    }
    return -1
}

function Get-ContainerHealth([string]$Id) {
    return (docker inspect --format "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}" $Id).Trim()
}

function Read-Traffic {
    # The background job is still appending to the file: open it with FileShare.ReadWrite so Windows
    # does not refuse with "file is used by another process".
    $stream = [System.IO.File]::Open($TrafficFile, 'Open', 'Read', 'ReadWrite')
    try { $text = (New-Object System.IO.StreamReader($stream)).ReadToEnd() } finally { $stream.Close() }
    return $text -split "`r?`n" | Where-Object { $_ } | ForEach-Object {
        $p = $_.Split(","); [pscustomobject]@{ T = [datetime]$p[0]; Code = [int]$p[1]; By = $p[2] }
    }
}

function Start-Phase([string]$Name) { [void]$Phases.Add([pscustomobject]@{ Name = $Name; Start = Get-Date; End = $null }) }
function Stop-Phase { $Phases[$Phases.Count - 1].End = Get-Date }

function Add-Result([string]$Step, [bool]$Passed, [string]$Evidence) {
    [void]$Results.Add([pscustomobject]@{ Step = $Step; Result = $(if ($Passed) { "PASS" } else { "FAIL" }); Evidence = $Evidence })
    $color = if ($Passed) { "Green" } else { "Red" }
    Write-Host ("{0}: {1} - {2}" -f $Step, $(if ($Passed) { "PASS" } else { "FAIL" }), $Evidence) -ForegroundColor $color
}

function New-Buyer {
    $email = "fault$(Get-Random)@test.kz"
    Invoke-Json POST "$Api/auth/register" @{ email = $email; password = "Passw0rd123"; full_name = "Fault Test"; role = "buyer" } | Out-Null
    $token = (Invoke-Json POST "$Api/auth/login" @{ email = $email; password = "Passw0rd123" }).access_token
    return @{ Authorization = "Bearer $token" }
}

function Invoke-Purchase([hashtable]$Auth) {
    # Buys one available seat of any published event; returns the order.
    $ev = Get-JsonList "$Api/events?limit=100" | Where-Object { $_.available_seats -gt 0 } | Select-Object -First 1
    if ($null -eq $ev) { throw "no event with available seats" }
    $seat = (Get-JsonList "$Api/events/$($ev.id)/seats?status=available")[0]
    $reservation = Invoke-Json POST "$Api/reservations" @{ seat_id = $seat.id } ($Auth + @{ "Idempotency-Key" = [guid]::NewGuid().ToString() })
    return Invoke-Json POST "$Api/orders" @{ reservation_id = $reservation.id } ($Auth + @{ "Idempotency-Key" = [guid]::NewGuid().ToString() })
}

# ---------- 0. preconditions + background traffic ----------

Write-Step "0. Preconditions"
if ((Get-HttpStatus "$BaseUrl/health") -ne 200) { throw "Stack is not healthy: GET $BaseUrl/health is not 200. Run: docker compose up -d --wait" }
$apiIds = @(docker compose ps -q api)
$workerIds = @(docker compose ps -q worker)
Write-Host "api replicas: $($apiIds.Count), workers: $($workerIds.Count)"
if ($apiIds.Count -lt 2 -or $workerIds.Count -lt 2) { throw "Need at least 2 api replicas and 2 workers running" }

Remove-Item $TrafficFile -ErrorAction SilentlyContinue
$traffic = Start-Job -ArgumentList "$BaseUrl/health", $TrafficFile -ScriptBlock {
    param($Url, $OutFile)
    while ($true) {
        $time = (Get-Date).ToString("o")
        try {
            $r = Invoke-WebRequest -UseBasicParsing -Uri $Url -TimeoutSec 5
            $code = $r.StatusCode; $by = $r.Headers["X-Served-By"]
        } catch {
            $code = 0; $by = "-"
            if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode }
        }
        Add-Content -Path $OutFile -Value "$time,$code,$by"
        Start-Sleep -Milliseconds 200
    }
}
Write-Host "background traffic started (GET /health every 200 ms)"
Start-Sleep -Seconds 5
Start-Phase "baseline"; Start-Sleep -Seconds 10; Stop-Phase

try {
    # ---------- 1. one api replica down ----------
    Write-Step "1. docker stop one api replica"
    $victim = $apiIds[0]
    Start-Phase "1. api replica stopped"
    docker stop $victim | Out-Null
    Start-Sleep -Seconds 20
    Stop-Phase
    docker start $victim | Out-Null
    $took = Wait-Until { (Get-ContainerHealth $victim) -eq "healthy" } $RecoveryTimeoutSec 2
    $lines = Read-Traffic
    $phase = $Phases | Where-Object Name -eq "1. api replica stopped"
    $inPhase = @($lines | Where-Object { $_.T -ge $phase.Start -and $_.T -le $phase.End })
    $failed = @($inPhase | Where-Object Code -ne 200).Count
    Add-Result "1. api replica down" ($failed -eq 0 -and $took -ge 0) "$($inPhase.Count) requests while stopped, $failed failed; replica healthy again after $took s"

    # ---------- 2. postgres restart ----------
    Write-Step "2. docker restart postgres"
    Start-Phase "2. postgres restart"
    docker compose restart postgres | Out-Null
    $took = Wait-Until { (Get-HttpStatus "$BaseUrl/health") -eq 200 } $RecoveryTimeoutSec 0.5
    $writeOk = $false
    $writeTook = Wait-Until { $null = New-Buyer; $true } $RecoveryTimeoutSec 1
    if ($writeTook -ge 0) { $writeOk = $true }
    Start-Sleep -Seconds 3
    Stop-Phase
    Add-Result "2. postgres restart" ($took -ge 0 -and $writeOk) "/health 200 again $took s after restart returned; first successful write after $writeTook s more"

    # ---------- 3. one worker killed ----------
    Write-Step "3. docker kill one worker"
    $victim = $workerIds[0]; $survivor = $workerIds[1]
    Start-Phase "3. worker killed"
    docker kill $victim | Out-Null
    $killedAt = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    $buyer = New-Buyer
    $order = Invoke-Purchase $buyer
    $took = Wait-Until { @(Get-JsonList "$Api/tickets/me" $buyer | Where-Object order_id -eq $order.id).Count -eq 1 } 60 0.5
    $victimState = Get-ContainerHealth $victim
    # The worker logs to stderr; 'Continue' stops PowerShell 5.1 from treating those lines as errors.
    $survivorLog = (& { $ErrorActionPreference = "Continue"; docker logs --since $killedAt $survivor 2>&1 } |
        ForEach-Object { "$_" } | Select-String "issued=") -join " | "
    Stop-Phase
    docker start $victim | Out-Null
    Add-Result "3. worker killed" ($took -ge 0 -and $victimState -ne "running") "order #$($order.id) got its ticket $took s after payment while the killed worker was '$victimState'; survivor log: $survivorLog"

    # ---------- 4. redis down ----------
    Write-Step "4. docker stop redis"
    Start-Phase "4. redis stopped"
    docker compose stop redis | Out-Null
    $admin = @{ Authorization = "Bearer " + (Invoke-Json POST "$Api/auth/login" @{ email = "admin@tickets.kz"; password = "AdminPass123!" }).access_token }
    $stats = Invoke-Json GET "$Api/admin/stats" $null $admin
    Stop-Phase
    docker compose start redis | Out-Null
    $took = Wait-Until { (Get-ContainerHealth (docker compose ps -q redis)) -eq "healthy" } $RecoveryTimeoutSec 1
    Add-Result "4. redis down" ($stats.cached -eq $false -and $took -ge 0) "GET /admin/stats answered with cached=$($stats.cached) and $(@($stats.events).Count) events while Redis was down; Redis healthy again after $took s"
}
finally {
    Stop-Job $traffic | Out-Null
    Remove-Job $traffic -Force | Out-Null
}

# ---------- summary of the background traffic per phase ----------

Write-Step "Background traffic (GET /health through nginx) per phase"
$all = Read-Traffic
$table = foreach ($ph in $Phases) {
    $rows = @($all | Where-Object { $_.T -ge $ph.Start -and $_.T -le $ph.End })
    $codes = ($rows | Group-Object Code | Sort-Object Name | ForEach-Object { "$($_.Name) x$($_.Count)" }) -join ", "
    [pscustomobject]@{
        Phase    = $ph.Name
        Seconds  = [math]::Round(($ph.End - $ph.Start).TotalSeconds, 1)
        Requests = $rows.Count
        OK_200   = @($rows | Where-Object Code -eq 200).Count
        Codes    = $codes
        Replicas = @($rows | Where-Object Code -eq 200 | Select-Object -ExpandProperty By -Unique).Count
    }
}
$table | Format-Table -AutoSize | Out-String -Width 200 | Write-Host
Write-Host "(status 0 = no connection; Replicas = distinct api replicas that answered 200)"

Write-Step "Result"
$Results | Format-Table -AutoSize -Wrap | Out-String -Width 200 | Write-Host
$failedSteps = @($Results | Where-Object Result -eq "FAIL").Count
if ($failedSteps -gt 0) { Write-Host "$failedSteps step(s) FAILED" -ForegroundColor Red; exit 1 }
Write-Host "All steps PASSED" -ForegroundColor Green
exit 0
