<#
.SYNOPSIS
  Runs the "sales opening" load test (loadtest/sales_opening.js) and checks there was no double sale.

.DESCRIPTION
  k6 runs in Docker (image grafana/k6), inside the compose network, and talks to nginx exactly like a
  real client (nginx -> 3 api replicas). No local k6 or Python is needed.
  After the run, SQL queries prove: sold seats == paid orders, no seat has two paid orders,
  and the workers issued a ticket for every paid order.
  The full output is saved to loadtest/results/<time>.txt.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File loadtest\run.ps1            # 200 buyers, 100 seats
  powershell -ExecutionPolicy Bypass -File loadtest\run.ps1 -Vus 50 -Seats 25
#>
param(
    [int]$Vus = 200,
    [int]$Seats = 100,
    [string]$K6Image = "grafana/k6:0.49.0",
    [string]$BaseUrl = "http://nginx",  # name inside the compose network; nginx -> 3 api replicas
    [string]$Network = "css4004-ticketing_backend"
)

$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)  # repo root: `docker compose` needs it
$resultsDir = Join-Path $PSScriptRoot "results"
New-Item -ItemType Directory -Force $resultsDir | Out-Null
$outFile = Join-Path $resultsDir ("{0}_vus{1}_seats{2}.txt" -f (Get-Date -Format "yyyy-MM-dd_HH-mm-ss"), $Vus, $Seats)

# Lines are kept in memory and written to the file once (Save-Log): appending line by line made
# Windows report "file is being used by another process" (antivirus scanning between writes).
$log = New-Object System.Collections.Generic.List[string]
function Write-Both([string]$Text) { Write-Host $Text; $log.Add($Text) }
function Save-Log { [System.IO.File]::WriteAllLines($outFile, $log); Write-Host "Saved to $outFile" }

function Invoke-Sql([string]$Sql) {
    return (docker compose exec -T postgres psql -U tickets -d tickets -At -F "," -c $Sql).Trim()
}

Write-Both "# Sales opening load test: $Vus buyers, $Seats seats, $(Get-Date -Format o)"
Write-Both "# k6 image: $K6Image, target: $BaseUrl (inside network $Network)"
Write-Both ""

# ---------- 1. k6 ----------
# k6 prints its progress and logs to stderr; 'Continue' stops PowerShell 5.1 from treating them as errors.
$k6Output = & {
    $ErrorActionPreference = "Continue"
    docker run --rm -i --network $Network -e "VUS=$Vus" -e "SEATS=$Seats" -e "BASE_URL=$BaseUrl" `
        -v "${PSScriptRoot}:/scripts:ro" $K6Image run --no-color /scripts/sales_opening.js 2>&1
} | ForEach-Object { "$_" }
$k6Exit = $LASTEXITCODE
$k6Output | ForEach-Object { Write-Both $_ }
Write-Both "k6 exit code: $k6Exit"

$eventLine = $k6Output | Select-String -Pattern "EVENT_ID=(\d+)" | Select-Object -First 1
if ($null -eq $eventLine) { Write-Both "No EVENT_ID in the k6 output: setup failed, nothing to check."; Save-Log; exit 1 }
$eventId = [int]$eventLine.Matches[0].Groups[1].Value

# ---------- 2. consistency checks in PostgreSQL ----------
$paidOrders = "SELECT o.* FROM orders o JOIN seats s ON s.id = o.seat_id WHERE s.event_id = $eventId AND o.status = 'paid'"
Write-Both ""
Write-Both "# Consistency checks for event $eventId (SQL, run right after the test)"
$sold = Invoke-Sql "SELECT count(*) FROM seats WHERE event_id = $eventId AND status = 'sold'"
$orders = Invoke-Sql "SELECT count(*) FROM ($paidOrders) p"
$doubles = Invoke-Sql "SELECT count(*) FROM (SELECT seat_id FROM ($paidOrders) p GROUP BY seat_id HAVING count(*) > 1) d"
$reserved = Invoke-Sql "SELECT count(*) FROM seats WHERE event_id = $eventId AND status = 'reserved'"
Write-Both "seats total            : $Seats"
Write-Both "seats sold             : $sold"
Write-Both "paid orders            : $orders"
Write-Both "seats with >1 paid order (double sale): $doubles"
Write-Both "seats still reserved (unpaid holds)   : $reserved"

# Tickets are issued asynchronously by the 2 workers (eventual consistency): wait until all exist.
$sw = [Diagnostics.Stopwatch]::StartNew()
do {
    $tickets = [int](Invoke-Sql "SELECT count(*) FROM tickets t JOIN ($paidOrders) p ON p.id = t.order_id")
    if ($tickets -ge [int]$orders) { break }
    Start-Sleep -Seconds 1
} while ($sw.Elapsed.TotalSeconds -lt 120)
Write-Both "tickets issued         : $tickets (all present $([math]::Round($sw.Elapsed.TotalSeconds, 1)) s after the test ended)"
$lag = Invoke-Sql "SELECT round(avg(extract(epoch FROM t.issued_at - p.created_at))::numeric, 2), round(max(extract(epoch FROM t.issued_at - p.created_at))::numeric, 2) FROM tickets t JOIN ($paidOrders) p ON p.id = t.order_id"
Write-Both "payment -> worker picked the order, avg,max seconds: $lag"

$ok = ([int]$sold -eq [int]$orders) -and ([int]$doubles -eq 0) -and ($tickets -eq [int]$orders)
Write-Both ""
Write-Both $(if ($ok) { "RESULT: OK - sold seats == paid orders, no double sale, every paid order has a ticket" } else { "RESULT: FAILED - see numbers above" })
Save-Log
if (-not $ok) { exit 1 }
