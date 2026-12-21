# Run a harness command inside the Docker image (Windows PowerShell).
#   .\jusoor.ps1 list
#   .\jusoor.ps1 run wuzzuf_jobs --max-pages 2
# Keys: put them in agents\collector\.env (one KEY=value per line). Never commit .env.
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$envArgs = @()
if (Test-Path (Join-Path $here ".env")) { $envArgs = @("--env-file", (Join-Path $here ".env")) }
docker run --rm -i @envArgs -v "${here}:/work" jusoor/harness:1.0 @args
