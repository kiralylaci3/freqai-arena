# Repoint an existing Windows worker to a replacement coordinator server
param(
    [Parameter(Mandatory=$true)][string]$NewHost,
    [string]$NewFallback = "",
    [string]$WorkerDir = "$env:USERPROFILE\freqtrade-worker"
)
$ErrorActionPreference = "Stop"
$envFile = "$WorkerDir\arena_db.env"
if (-not (Test-Path $envFile)) {
    $envFile = "$WorkerDir\futures_top20\arena_db.env"
}
if (-not (Test-Path $envFile)) {
    Write-Host "[FAIL] arena_db.env not found in $WorkerDir"
    exit 1
}
$lines = Get-Content $envFile | ForEach-Object {
    if ($_ -match '^ARENA_DB_HOST=') { "ARENA_DB_HOST=$NewHost" }
    elseif ($NewFallback -ne "" -and $_ -match '^ARENA_DB_HOST_FALLBACK=') { "ARENA_DB_HOST_FALLBACK=$NewFallback" }
    else { $_ }
}
$lines | Set-Content -Path $envFile -Encoding UTF8
Stop-ScheduledTask -TaskName "FreqAI_Arena_AutoWorker" -ErrorAction SilentlyContinue
Start-Sleep -Seconds 2
Start-ScheduledTask -TaskName "FreqAI_Arena_AutoWorker"
Write-Host "[OK] Windows worker repointed to: $NewHost"
