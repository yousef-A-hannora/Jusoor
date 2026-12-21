# Yellow Pages Egypt: run the collector in a loop until every category is done.
# The site rate-limits bursts with 403s; the collector stops on a block and this
# script waits, then resumes (done-categories file + company_id dedupe make
# every rerun continue where the last one stopped).
#   .\scrape_yp_loop.ps1            run in foreground
# Launched detached:  Start-Process powershell -ArgumentList '-File', "$PWD\agents\collector\scrape_yp_loop.ps1" -WindowStyle Hidden
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$doneFile = Join-Path $here "data\reports\yellowpages_done.txt"
$runJson = Join-Path $here "data\reports\yellowpages_run.json"
$cooldown = New-TimeSpan -Minutes 10

while ($true) {
    docker run --rm -e JUSOOR_BUDGET_MB=2048 -e JUSOOR_DELAY=4 `
        -v "${here}:/work" jusoor/harness:1.0 run yellowpages_eg | Out-Null

    $done = 0
    if (Test-Path $doneFile) { $done = (Get-Content $doneFile | Measure-Object -Line).Lines }
    $total = 0
    if (Test-Path $runJson) {
        try { $total = (Get-Content $runJson -Raw | ConvertFrom-Json).categories_total } catch {}
    }
    Write-Host "$(Get-Date -Format u)  categories done: $done / $total"

    # categories_total < 600 means the index walk itself was cut short (e.g. a
    # 403 on /p2) - that is NOT done, keep retrying.
    if ($total -ge 600 -and $done -ge $total) { Write-Host "ALL CATEGORIES DONE"; break }
    $stopped = ""
    if (Test-Path $runJson) {
        try { $stopped = (Get-Content $runJson -Raw | ConvertFrom-Json).stopped } catch {}
    }
    if ($stopped -match "budget") { Write-Host "STOPPED: data budget reached - raise JUSOOR_BUDGET_MB and rerun"; break }

    Write-Host "cooldown $cooldown then resume..."
    Start-Sleep $cooldown
}
