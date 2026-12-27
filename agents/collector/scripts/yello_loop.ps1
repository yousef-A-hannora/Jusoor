# Finishes the Yello directories and imports the new companies: see yello_loop.py. Stop: Ctrl+C.
$Harness = Split-Path -Parent $PSScriptRoot
$Repo = Split-Path -Parent (Split-Path -Parent $Harness)      # <repo>/agents/collector -> <repo>
$vars = @{}
Get-Content (Join-Path $Harness "deploy\.env") | Where-Object { $_ -match "^\s*([A-Z_]+)=(.*)$" } | ForEach-Object {
    $vars[$Matches[1]] = $Matches[2].Trim()
}
$port = if ($vars["PG_PORT"]) { $vars["PG_PORT"] } else { "5432" }
$env:JUSOOR_PG_DSN = "postgresql://jusoor:$($vars['POSTGRES_PASSWORD'])@127.0.0.1:$port/jusoor"
$env:PYTHONPATH = $Harness
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUNBUFFERED = "1"
Set-Location $Harness
& (Join-Path $Repo ".venv\Scripts\python.exe") scripts\yello_loop.py
