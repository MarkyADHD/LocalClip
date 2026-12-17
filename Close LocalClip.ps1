# Stops everything LocalClip.ps1 started: web app, backend, worker, Redis and Postgres.
$ErrorActionPreference = "SilentlyContinue"
$state = Join-Path $PSScriptRoot ".localclip"
$pids = Join-Path $state "pids"
$written = (Get-Item $pids).LastWriteTime
foreach ($id in Get-Content $pids) {
    # Only a process started before the list was written is ours. After the PC was shut down with LocalClip open,
    # the list is still here and Windows has given these numbers to other apps (OBS, the browser...): leave those.
    $p = Get-Process -Id $id
    if ($p.StartTime -and $p.StartTime -le $written) { taskkill /PID $id /T /F *> $null }
}
Remove-Item $pids
# Redis starts before uv sync and the build, so a start that failed there left it running with no pid saved.
Get-Process redis-server | Where-Object { $_.Path -like "$state\*" } | Stop-Process -Force
$pgCtl = Join-Path $state "tools\pgsql\bin\pg_ctl.exe"
if (Test-Path $pgCtl) { & $pgCtl -D (Join-Path $state "postgres") stop -m fast *> $null }
