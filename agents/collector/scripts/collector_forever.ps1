# Runs the collector forever, one run of -CycleMinutes after another. When a run ends, a Devin operator cycle
# (agents/collector_operator.md) starts in the background on that run's report while the next run starts at once;
# at most one Devin at a time (if the last one is still working, this run's report is skipped).
# Devin's process id is written to stats/operator/devin.pid: while it runs, the collector does not start crawling
# new trial sources (Devin may be running their trial itself; one site must not get two crawlers). Postgres + SearXNG come from <repo>/deploy/docker-compose.yml (started here if Docker is up).
# Stop: Ctrl+C (the current run stops after its current pages; nothing is lost, unfinished pages go back to the queue).
#
#   powershell -ExecutionPolicy Bypass -File agents\collector\scripts\collector_forever.ps1
#   options: -CycleMinutes 60 -FirstCycleMinutes 10 -DevinModel swe-2-flash-medium -NoDevin
param(
    [double]$CycleMinutes = 60,
    [double]$FirstCycleMinutes = 10,
    [int]$BudgetWaitMinutes = 30,
    [string]$DevinModel = $(if ($env:JUSOOR_DEVIN_MODEL) { $env:JUSOOR_DEVIN_MODEL } else { "swe-2-flash-medium" }),
    [switch]$NoDevin
)
$ErrorActionPreference = "Continue"
$Harness = Split-Path -Parent $PSScriptRoot
$Repo = Split-Path -Parent (Split-Path -Parent $Harness)      # <repo>/agents/collector -> <repo>
$Python = Join-Path $Repo ".venv\Scripts\python.exe"
$EnvFile = Join-Path $Repo "deploy\.env"      # one database for all agents: the main stack, never agents/collector/deploy
$ReportDir = Join-Path $Harness "stats\collector_runs"
$OperatorDir = Join-Path $Harness "stats\operator"
New-Item -ItemType Directory -Force $ReportDir, $OperatorDir | Out-Null

# deploy/.env -> environment (password stays in the file, never printed)
$vars = @{}
Get-Content $EnvFile | Where-Object { $_ -match "^\s*([A-Z_]+)=(.*)$" } | ForEach-Object {
    $vars[$Matches[1]] = $Matches[2].Trim()
}
$port = if ($vars["PG_PORT"]) { $vars["PG_PORT"] } else { "5432" }
$env:JUSOOR_PG_DSN = "postgresql://jusoor:$($vars['POSTGRES_PASSWORD'])@127.0.0.1:$port/jusoor"
$env:JUSOOR_SEARXNG_URL = "http://127.0.0.1:8888"
$env:PYTHONPATH = $Harness
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUNBUFFERED = "1"

Set-Location $Harness
docker compose -f (Join-Path $Repo "deploy\docker-compose.yml") --env-file $EnvFile up -d postgres searxng

$PidFile = Join-Path $OperatorDir "devin.pid"
$devinProc = $null
$devinCycle = 0
$devinLog = $null

function Write-DevinDone {
    if ($null -ne $script:devinProc -and $script:devinProc.HasExited) {
        Write-Host "[$(Get-Date -Format s)] cycle $($script:devinCycle) : Devin finished (exit $($script:devinProc.ExitCode)), log $($script:devinLog)"
        Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
        $script:devinProc = $null
    }
}

$cycle = 0
$p = $null
try {
while ($true) {
    Write-DevinDone
    $cycle++
    $minutes = if ($cycle -eq 1) { $FirstCycleMinutes } else { $CycleMinutes }
    $stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMdd_HHmmss")
    $report = Join-Path $ReportDir "run_$stamp.json"
    $log = Join-Path $ReportDir "run_$stamp.log"
    Write-Host "[$(Get-Date -Format s)] cycle $cycle : collector run, $minutes minutes -> $report"
    # Start-Process keeps the program's own UTF-8 output (PowerShell 5.1 redirection would write UTF-16)
    $p = Start-Process -FilePath $Python -NoNewWindow -PassThru `
        -ArgumentList @("-m", "harness.collector", "run", "--minutes", "$minutes", "--report", "`"$report`"") `
        -RedirectStandardOutput $log -RedirectStandardError "$log.err"
    $null = $p.Handle          # keeps the exit code readable after the process ends
    $p.WaitForExit()
    Write-Host "[$(Get-Date -Format s)] cycle $cycle : run finished (exit $($p.ExitCode))"
    if ($p.ExitCode -eq 3) {
        # data/ is full: fetching would throw pages away. Warn, wait, try again (a person raises JUSOOR_BUDGET_MB
        # or frees space; the loop goes on by itself once there is room)
        Write-Host "[$(Get-Date -Format s)] cycle $cycle : DATA BUDGET FULL (JUSOOR_BUDGET_MB). Nothing is saved until it is raised or space is freed. Next try in $BudgetWaitMinutes minutes." -ForegroundColor Red
        Start-Sleep -Seconds ($BudgetWaitMinutes * 60)
        continue
    }

    Write-DevinDone
    if (-not $NoDevin) {
        if ($null -ne $devinProc) {
            Write-Host "[$(Get-Date -Format s)] cycle $cycle : Devin of cycle $devinCycle still working; this report is skipped"
        } else {
            $prompt = "Read agents/collector_operator.md and do one operator cycle. The last run report is $report " +
                      "(log: $log). Today (UTC) is $stamp. The next collector run is already working while you work."
            $devinLog = Join-Path $OperatorDir "devin_$stamp.log"
            $devinCycle = $cycle
            Write-Host "[$(Get-Date -Format s)] cycle $cycle : Devin operator ($DevinModel) started in the background"
            $devin = (Get-Command devin).Source
            $devinProc = Start-Process -FilePath $devin -NoNewWindow -PassThru `
                -ArgumentList @("--model", $DevinModel, "--permission-mode", "smart", "--respect-workspace-trust", "false",
                                "-p", "`"$prompt`"") `
                -RedirectStandardOutput $devinLog -RedirectStandardError "$devinLog.err"
            $null = $devinProc.Handle
            Set-Content -LiteralPath $PidFile -Value $devinProc.Id -Encoding ascii
        }
    }
}
} finally {
    # Ctrl+C: stop the collector run and Devin with their child processes (scrapers, browsers); unfinished pages
    # go back to the queue at the next run (frontier.reset_running)
    foreach ($proc in @($p, $devinProc)) {
        if ($null -ne $proc -and -not $proc.HasExited) {
            & taskkill.exe /T /F /PID $proc.Id | Out-Null
        }
    }
    Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
    Write-Host "[$(Get-Date -Format s)] loop stopped"
}
