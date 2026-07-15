# Agent Tracker launcher: Docker -> Postgres -> migrations -> UI -> browser.
# Run via launch.bat (double-click) or:  powershell -ExecutionPolicy Bypass -File launch.ps1
#
# Works under Windows PowerShell 5.1 and pwsh: native commands are judged by exit
# code only (their stderr chatter is routed through cmd, which 5.1 can't trip over).
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

function Quiet([string]$cmdline) {
    cmd /c "$cmdline >nul 2>&1"
    return ($LASTEXITCODE -eq 0)
}

Write-Host ""
Write-Host "=== Agent Tracker ===" -ForegroundColor Cyan

# --- 1. Docker engine (start Docker Desktop if the daemon is down) -------------
Write-Host "[1/5] Docker engine"
# probe twice: the first call can fail while merely WAKING an idle engine
if (-not (Quiet "docker info") -and -not (Quiet "docker info")) {
    $dd = Join-Path $env:ProgramFiles "Docker\Docker\Docker Desktop.exe"
    if (-not (Test-Path $dd)) {
        Write-Host "  Docker daemon is down and Docker Desktop was not found at:" -ForegroundColor Red
        Write-Host "  $dd"
        Write-Host "  Start Docker manually, then run this launcher again."
        exit 1
    }
    Write-Host "  daemon is down - starting Docker Desktop (can take a minute)..."
    Start-Process $dd | Out-Null
    $deadline = (Get-Date).AddSeconds(150)
    while (-not (Quiet "docker info")) {
        if ((Get-Date) -gt $deadline) {
            Write-Host "  Docker engine did not come up within 150s." -ForegroundColor Red
            exit 1
        }
        Start-Sleep -Seconds 3
        Write-Host "  waiting for the engine..."
    }
}
Write-Host "  ok"

# --- 2. Postgres ----------------------------------------------------------------
Write-Host "[2/5] Postgres container"
if (-not (Quiet "docker compose up -d")) {
    Write-Host "  docker compose up failed - run it by hand to see why." -ForegroundColor Red
    exit 1
}
Write-Host "  ok"

# --- 3. Python deps + database reachable ----------------------------------------
Write-Host "[3/5] database connection"
if (-not (Quiet 'python -c "import psycopg"')) {
    Write-Host "  installing psycopg..."
    Quiet 'python -m pip install --quiet -r requirements.txt' | Out-Null
}
python scripts/bootstrap_fixtures.py
if ($LASTEXITCODE -ne 0) { Write-Host "  fixture setup failed." -ForegroundColor Red; exit 1 }
$probe = 'python -c "import psycopg,os; psycopg.connect(os.environ.get(''AGENT_TRACKER_DSN'',''postgresql://agent:agent@localhost:5433/tracker''), connect_timeout=2).close()"'
$deadline = (Get-Date).AddSeconds(90)
while (-not (Quiet $probe)) {
    if ((Get-Date) -gt $deadline) {
        Write-Host "  database not reachable on :5433 after 90s." -ForegroundColor Red
        exit 1
    }
    Start-Sleep -Seconds 2
}
Write-Host "  ok"

# --- 4. Idempotent migrations ----------------------------------------------------
Write-Host "[4/5] migrations"
python -m orchestrator.migrate
if ($LASTEXITCODE -ne 0) { Write-Host "  migration failed." -ForegroundColor Red; exit 1 }

# --- 5. UI server + browser ------------------------------------------------------
Write-Host "[5/5] UI server"
$busy = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue
if ($busy) {
    Write-Host "  something is already listening on :8000 - assuming the UI is up."
    Start-Process "http://localhost:8000"
    exit 0
}
# open the browser once the server has had a moment to bind
Start-Job -ScriptBlock { Start-Sleep -Seconds 2; Start-Process "http://localhost:8000" } | Out-Null
Write-Host "  http://localhost:8000   (Ctrl+C here stops the server)" -ForegroundColor Green
Write-Host ""
python -m ui.server
