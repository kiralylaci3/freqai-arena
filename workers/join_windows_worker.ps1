# FreqAI Arena — Join a Windows 10/11 machine to distributed Arena load balancing
# Features: preflight, pinned auto-install of missing deps, automatic market data sync
#           with SHA-256 integrity check, checkpoint resume, verification.
param(
    [Parameter(Mandatory=$true)][string]$CoordinatorHost,
    [string]$FallbackHost = "",
    [int]$Port = 5432,
    [string]$DbName = "freqai_arena",
    [string]$DbUser = "arena_worker",
    [int]$Workers = 2,
    [string]$Prefix = ($env:COMPUTERNAME.ToLower()),
    [string]$WorkerDir = "$env:USERPROFILE\freqtrade-worker",
    [int]$DataDays = 450,
    [string]$DataFromSsh = "",
    [switch]$SkipData
)

$ErrorActionPreference = "Stop"
$RepoDir = Split-Path -Parent $PSScriptRoot
New-Item -ItemType Directory -Force -Path $WorkerDir | Out-Null
$StateFile = "$WorkerDir\.install.state"

function Test-StepDone([string]$name) {
    return (Test-Path $StateFile) -and ((Get-Content $StateFile) -contains $name)
}
function Set-StepDone([string]$name) {
    if (-not (Test-StepDone $name)) {
        Add-Content -Path $StateFile -Value $name
    }
}

Write-Host "=== FreqAI Arena — Windows 10/11 Worker Setup ==="

# 1. Preflight checks
Write-Host "--- Step 1: Preflight checks ---"
$os = Get-CimInstance Win32_OperatingSystem
$ramMB = [int]($os.TotalVisibleMemorySize / 1024)
$drive = (Split-Path -Qualifier $WorkerDir).TrimEnd(':')
$freeGB = [math]::Round((Get-PSDrive -Name $drive).Free / 1GB, 1)
Write-Host "[OK]   OS: $($os.Caption) ($($env:PROCESSOR_ARCHITECTURE))"
if ($ramMB -ge 2048) { Write-Host "[OK]   RAM: $ramMB MB" } else { Write-Host "[WARN] Low RAM: $ramMB MB (recommend >= 2048 MB)" }
if ($freeGB -ge 2) { Write-Host "[OK]   Free disk space on ${drive}: $freeGB GB" } else { Write-Host "[FAIL] Need at least 2 GB free disk space."; exit 1 }

$tcp = Test-NetConnection -ComputerName $CoordinatorHost -Port $Port -WarningAction SilentlyContinue
if ($tcp.TcpTestSucceeded) {
    Write-Host "[OK]   Coordinator reachable at ${CoordinatorHost}:${Port}"
} else {
    Write-Host "[WARN] Coordinator ${CoordinatorHost}:${Port} did not respond right now — check server/Tailscale/LAN."
}

# 2. Check / install Python 3.12 if missing
if (-not (Test-StepDone "python_ready")) {
    $hasPy312 = $false
    try { & py -3.12 --version *> $null; if ($LASTEXITCODE -eq 0) { $hasPy312 = $true } } catch {}
    if (-not $hasPy312) {
        Write-Host "[INFO] Python 3.12 not found. Attempting automatic install via winget..."
        if (Get-Command winget -ErrorAction SilentlyContinue) {
            winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
        } else {
            Write-Host "[FAIL] Python 3.12 is missing and winget is unavailable."
            Write-Host "       Fix: Install Python 3.12 from https://www.python.org/downloads/ and re-run this script."
            exit 1
        }
    }
    Set-StepDone "python_ready"
    Write-Host "[OK]   Python 3.12 available."
}

# Always refresh the worker program so an already joined machine gets extract-job protection.
New-Item -ItemType Directory -Force -Path "$WorkerDir\futures_top20\data", "$WorkerDir\code_cache" | Out-Null
Copy-Item "$RepoDir\arena\arena_auto_worker.py" "$WorkerDir\arena_auto_worker.py" -Force
Copy-Item "$RepoDir\arena\arena_data_guard.py" "$WorkerDir\arena_data_guard.py" -Force

# 3. Copy files & configure arena_db.env
$envFile = "$WorkerDir\arena_db.env"
if (-not (Test-StepDone "files_configured") -or -not (Test-Path $envFile)) {
    $secPass = Read-Host -AsSecureString "Enter server database password (ARENA_DB_PASS)"
    $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($secPass)
    $plainPass = [System.Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
    [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)

    New-Item -ItemType Directory -Force -Path "$WorkerDir\futures_top20\data", "$WorkerDir\code_cache" | Out-Null
    Copy-Item "$RepoDir\arena\arena_auto_worker.py" "$WorkerDir\arena_auto_worker.py" -Force
    Copy-Item "$RepoDir\arena\arena_data_guard.py" "$WorkerDir\arena_data_guard.py" -Force
    Copy-Item "$RepoDir\workers\arena_worker_supervisor.py" "$WorkerDir\arena_worker_supervisor.py" -Force
    Copy-Item "$RepoDir\arena\train_ft20_winner.py" "$WorkerDir\train_ft20_winner.py" -Force
    Copy-Item "$RepoDir\arena\futures_top20\ft20_core.py" "$WorkerDir\futures_top20\ft20_core.py" -Force
    Copy-Item "$RepoDir\arena\futures_top20\download_fapi_1m.py" "$WorkerDir\futures_top20\download_fapi_1m.py" -Force
    Copy-Item "$RepoDir\requirements-worker.txt" "$WorkerDir\requirements-worker.txt" -Force

@"
ARENA_DB_HOST=$CoordinatorHost
ARENA_DB_HOST_FALLBACK=$FallbackHost
ARENA_DB_PORT=$Port
ARENA_DB_NAME=$DbName
ARENA_DB_USER=$DbUser
ARENA_DB_PASS=$plainPass
"@ | Set-Content -Path $envFile -Encoding UTF8
    $plainPass = $null
    icacls $envFile /inheritance:r /grant:r "$($env:USERNAME):(R,W)" | Out-Null
    Set-StepDone "files_configured"
    Write-Host "[OK]   Worker scripts and arena_db.env configured."
} else {
    Write-Host "[OK]   Worker scripts already configured (resuming)."
}

# 4. Create venv & install pinned packages
if (-not (Test-StepDone "venv_ready") -or -not (Test-Path "$WorkerDir\.venv\Scripts\python.exe")) {
    Push-Location $WorkerDir
    if (-not (Test-Path ".venv\Scripts\python.exe")) {
        & py -3.12 -m venv .venv
    }
    & ".\.venv\Scripts\python.exe" -m pip install --upgrade pip
    & ".\.venv\Scripts\pip.exe" install -r requirements-worker.txt
    Pop-Location
    Set-StepDone "venv_ready"
    Write-Host "[OK]   Python 3.12 venv and pinned worker packages installed."
} else {
    Write-Host "[OK]   Python venv already installed (resuming)."
}

# 5. Automatic market data sync & SHA-256 integrity check (no manual copying!)
Write-Host "--- Step 5: Market data sync & integrity check ---"
$dataDir = "$WorkerDir\futures_top20\data"
if ($SkipData) {
    Write-Host "[INFO] Skipping local market data sync (-SkipData). Worker can still execute distributed eval jobs via PostgreSQL blobs."
} elseif (-not (Test-StepDone "data_ready") -or -not (Test-Path "$dataDir\features_1h.parquet")) {
    if ($DataFromSsh -ne "") {
        Write-Host "[INFO] Syncing market data from coordinator via SCP: $DataFromSsh"
        & scp -r "$($DataFromSsh.TrimEnd('/'))/*" "$dataDir\"
        if ($LASTEXITCODE -ne 0) { throw "SCP data transfer failed" }
        & "$WorkerDir\.venv\Scripts\python.exe" "$WorkerDir\futures_top20\download_fapi_1m.py" --out-dir "$dataDir" --verify-only --build-features
        if ($LASTEXITCODE -ne 0) { throw "Data integrity verification failed after SCP" }
    } else {
        Write-Host "[INFO] Downloading/refreshing top-20 Binance public market data ($DataDays days) with SHA-256 verification..."
        & "$WorkerDir\.venv\Scripts\python.exe" "$WorkerDir\futures_top20\download_fapi_1m.py" --out-dir "$dataDir" --days $DataDays --build-features
        if ($LASTEXITCODE -ne 0) { throw "Automatic Binance public market data sync failed" }
    }
    Set-StepDone "data_ready"
    Write-Host "[OK]   Worker market data synced and integrity-verified."
} else {
    Write-Host "[OK]   Worker market data already synced and verified (resuming)."
}

# 6. Register hidden user-level logon task
$argStr = "arena_worker_supervisor.py --workers $Workers --prefix $Prefix --poll-sec 3.0 --env " + [char]34 + $envFile + [char]34 + " --data-dir " + [char]34 + "$dataDir" + [char]34 + " --cache-dir " + [char]34 + "$WorkerDir\code_cache" + [char]34
$action = New-ScheduledTaskAction -Execute "$WorkerDir\.venv\Scripts\pythonw.exe" -Argument $argStr -WorkingDirectory $WorkerDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Hidden -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName "FreqAI_Arena_AutoWorker" -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Start-ScheduledTask -TaskName "FreqAI_Arena_AutoWorker"

# 7. Verification
Write-Host "--- Verification ---"
$vFail = 0
try {
    & "$WorkerDir\.venv\Scripts\python.exe" -c "import numpy, pandas, pyarrow, psycopg2, sklearn, lightgbm, xgboost, catboost"
    if ($LASTEXITCODE -eq 0) { Write-Host "[OK]   All worker Python packages imported cleanly." } else { throw "import error" }
} catch {
    Write-Host "[FAIL] Worker Python package import failed."
    Write-Host "       Fix: Re-run join_windows_worker.ps1"
    $vFail = 1
}

try {
    & "$WorkerDir\.venv\Scripts\python.exe" -c "import pathlib, psycopg2; env = dict(l.split('=',1) for l in pathlib.Path(r'$envFile').read_text(encoding='utf-8').splitlines() if '=' in l and not l.strip().startswith('#')); c = psycopg2.connect(host=env['ARENA_DB_HOST'], port=int(env['ARENA_DB_PORT']), dbname=env['ARENA_DB_NAME'], user=env['ARENA_DB_USER'], password=env['ARENA_DB_PASS'], connect_timeout=5); c.close()"
    if ($LASTEXITCODE -eq 0) { Write-Host "[OK]   PostgreSQL connection to coordinator (${CoordinatorHost}:${Port}) succeeded." } else { throw "db error" }
} catch {
    Write-Host "[FAIL] Could not connect to coordinator PostgreSQL at ${CoordinatorHost}:${Port}."
    Write-Host "       Fix: Check server PostgreSQL, LAN/Tailscale connection, and ARENA_DB_PASS."
    $vFail = 1
}

if (-not $SkipData) {
    try {
        & "$WorkerDir\.venv\Scripts\python.exe" "$WorkerDir\futures_top20\download_fapi_1m.py" --out-dir "$dataDir" --verify-only --build-features *> $null
        if ($LASTEXITCODE -eq 0) { Write-Host "[OK]   Local market data integrity verified (all 20 symbols + features_1h.parquet)." } else { throw "verify failed" }
    } catch {
        Write-Host "[FAIL] Local market data integrity check failed."
        Write-Host "       Fix: Re-run join_windows_worker.ps1"
        $vFail = 1
    }
}

$task = Get-ScheduledTask -TaskName "FreqAI_Arena_AutoWorker" -ErrorAction SilentlyContinue
if ($task) {
    Write-Host "[OK]   Scheduled Task registered: FreqAI_Arena_AutoWorker (State: $($task.State))"
} else {
    Write-Host "[FAIL] Scheduled Task FreqAI_Arena_AutoWorker was not found."
    $vFail = 1
}

Write-Host ""
Write-Host "Code updates are pulled automatically from PostgreSQL. Lease: 60s, Heartbeat: 10s."
Write-Host "XGBoost jobs remain pinned to Linux. Workers are optional accelerators and never required by the server."
exit $vFail
