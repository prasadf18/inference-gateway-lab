# Reproducible benchmark: starts the worker and a multi-process gateway locally,
# drives a fixed number of requests through them, and saves the results.
#
#   powershell -File scripts\bench.ps1 -Requests 1000000 -Concurrency 256 -Workers 4
#
# Requires: the .venv from the README, and bin\loadgen.exe
#   (cd loadtest\go; go build -o ..\..\bin\loadgen.exe .)
param(
    [int]$Requests = 1000000,
    [int]$Concurrency = 256,
    [int]$Workers = 4,
    [string]$Label = "bench"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$py = Join-Path $root ".venv\Scripts\python.exe"
$results = Join-Path $root "results"
New-Item -ItemType Directory -Force $results, "$root\logs" | Out-Null

# On Windows a venv's python.exe starts the real interpreter as a child, and uvicorn
# --workers spawns more children, so stop whole process trees, not single processes.
function Stop-Stack {
    # Matches the gateway, the worker and uvicorn's multiprocessing children. This assumes
    # no other uvicorn or multiprocessing Python program is running on the machine.
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -match 'gateway:app|app\\worker\.py|spawn_main' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 1
}

Stop-Stack
Start-Sleep -Seconds 2
if (Get-NetTCPConnection -LocalPort 18080 -State Listen -ErrorAction SilentlyContinue) {
    throw "port 18080 is already in use by another process; free it and re-run"
}
Remove-Item "$root\.prom" -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force "$root\.prom" | Out-Null

# Ports are non-default because Docker Desktop on the test machine held 8000 and 50051.
$env:WORKER_PORT = "15051"
$env:WORKER_METRICS_PORT = "19101"
$env:WORKER_ADDR = "localhost:15051"
$env:PROMETHEUS_MULTIPROC_DIR = "$root\.prom"
# bench-key has an effectively unlimited allowance so the limiter is not the bottleneck.
# (The limiter keeps per-process state, so with several processes limits are per process.)
$env:API_KEYS = "bench-key:benchmark:1000000:2000000,demo-key:acme:100:200,free-key:freeloader:5:10"

$cpu = Get-CimInstance Win32_Processor | Select-Object -First 1
@(
    "date: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')",
    "cpu: $($cpu.Name.Trim()) ($($cpu.NumberOfCores) cores / $($cpu.NumberOfLogicalProcessors) threads)",
    "ram_gb: $([math]::Round((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory/1GB,1))",
    "os: $((Get-CimInstance Win32_OperatingSystem).Caption)",
    "python: $(& $py --version)",
    "gateway_processes: $Workers",
    "requests: $Requests",
    "concurrency: $Concurrency"
) | Set-Content "$results\$Label-environment.txt"

Start-Process -FilePath $py -ArgumentList "app\worker.py" `
    -RedirectStandardOutput "logs\worker.out" -RedirectStandardError "logs\worker.err" -WindowStyle Hidden
Start-Sleep -Seconds 2
Start-Process -FilePath $py `
    -ArgumentList "-m", "uvicorn", "gateway:app", "--app-dir", "app", "--port", "18080", `
                  "--workers", "$Workers", "--log-level", "warning", "--no-access-log" `
    -RedirectStandardOutput "logs\gateway.out" -RedirectStandardError "logs\gateway.err" -WindowStyle Hidden

$healthy = $false
for ($i = 0; $i -lt 60 -and -not $healthy; $i++) {
    Start-Sleep -Seconds 1
    try { Invoke-RestMethod http://127.0.0.1:18080/healthz | Out-Null; $healthy = $true } catch {}
}
if (-not $healthy) { Stop-Stack; throw "gateway did not become healthy within 60s" }

Write-Host "running $Requests requests at concurrency $Concurrency against $Workers gateway processes"
& "$root\bin\loadgen.exe" -url http://127.0.0.1:18080 -n $Requests -c $Concurrency -keys bench-key |
    Set-Content "$results\$Label-loadgen.json"

# Totals as seen by Prometheus, aggregated across all gateway processes.
(Invoke-WebRequest http://127.0.0.1:18080/metrics/ -UseBasicParsing).Content -split "`n" |
    Where-Object { $_ -match '^(gateway_requests_total|gateway_upstream_errors_total|gateway_rate_limited_total)' } |
    Set-Content "$results\$Label-metrics.txt"

Stop-Stack
Write-Host "done. results in $results"
Get-Content "$results\$Label-loadgen.json"
