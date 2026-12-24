<#
.SYNOPSIS
One-command local startup for University Student FAQ System (Neo4j, Ollama check, FastAPI, React).

.EXAMPLE
.\scripts\start.ps1
.\scripts\start.ps1 -CheckOnly
#>
[CmdletBinding()]
param(
    [switch]$CheckOnly,
    [int]$BackendPort = 8000,
    [int]$FrontendPort = 5173
)

function Assert-PortFree {
    param([int]$Port, [string]$ServiceName)
    $existing = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($existing) {
        throw "$ServiceName port $Port is already in use by PID $($existing.OwningProcess). Stop the existing process (or run .\scripts\stop.ps1) before starting."
    }
}

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RepoRoot

$EnvPath = Join-Path $RepoRoot ".env"
if (-not (Test-Path $EnvPath)) {
    throw "Missing .env file. Run: Copy-Item .env.example .env, then set a strong NEO4J_PASSWORD."
}

$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    throw "Python virtual environment not found at $PythonExe. Run: python -m venv .venv"
}

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "Docker CLI not found. Start Docker Desktop first."
}
if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
    throw "Ollama CLI not found. Install and start Ollama first."
}
if (-not (Get-Command npm.cmd -ErrorAction SilentlyContinue)) {
    throw "npm.cmd not found. Install Node.js first."
}

$FrontendDir = Join-Path $RepoRoot "frontend"
if (-not (Test-Path (Join-Path $FrontendDir "node_modules"))) {
    throw "Frontend dependencies missing. Run: npm.cmd --prefix frontend install --save-exact"
}

Write-Host "[1/5] Starting Neo4j via Docker Compose..."
docker compose up -d --wait
if ($LASTEXITCODE -ne 0) {
    throw "Failed to start Neo4j container. Confirm Docker Desktop is running."
}

Write-Host "[2/5] Verifying Neo4j constraints and indexes..."
& $PythonExe scripts\init_neo4j.py
if ($LASTEXITCODE -ne 0) {
    throw "Neo4j schema initialization failed."
}

Write-Host "[3/5] Checking Ollama local models..."
$tags = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 5
$modelNames = @($tags.models | ForEach-Object { $_.name })
$hasLlm = ($modelNames | Where-Object { $_ -like "qwen2.5:3b*" }).Count -gt 0
$hasEmbed = ($modelNames | Where-Object { $_ -like "nomic-embed-text*" }).Count -gt 0
if (-not $hasLlm -or -not $hasEmbed) {
    throw "Missing Ollama model(s). Run: ollama pull qwen2.5:3b; ollama pull nomic-embed-text"
}
Write-Host "  Ollama models verified: qwen2.5:3b, nomic-embed-text"

$adminCountRaw = & $PythonExe -c "import sqlite3, pathlib, sys; sys.path.insert(0, 'backend'); from app.core.config import get_settings; p = pathlib.Path(get_settings().sqlite_db_path); print(sqlite3.connect(p).execute('SELECT count(*) FROM admin_users').fetchone()[0] if p.exists() else 0)"
if ([int]$adminCountRaw -eq 0) {
    Write-Host "  NOTE: No admin user found yet. Create one anytime with:" -ForegroundColor Yellow
    Write-Host "    .\.venv\Scripts\python.exe scripts\create_admin.py --username admin" -ForegroundColor Yellow
}

if ($CheckOnly) {
    Write-Host "Pre-flight check passed (-CheckOnly). Not launching background servers."
    exit 0
}

$LogsDir = Join-Path $RepoRoot "logs"
New-Item -ItemType Directory -Force -Path $LogsDir | Out-Null

Assert-PortFree -Port $BackendPort -ServiceName "FastAPI backend"
Assert-PortFree -Port $FrontendPort -ServiceName "React frontend"

Write-Host "[4/5] Starting FastAPI backend on http://127.0.0.1:$BackendPort ..."
$BackendProc = Start-Process -FilePath $PythonExe `
    -ArgumentList "-m", "uvicorn", "app.main:app", "--app-dir", "backend", "--host", "127.0.0.1", "--port", "$BackendPort" `
    -WorkingDirectory $RepoRoot `
    -RedirectStandardOutput (Join-Path $LogsDir "backend.out.log") `
    -RedirectStandardError (Join-Path $LogsDir "backend.err.log") `
    -PassThru -WindowStyle Hidden

Write-Host "[5/5] Starting React frontend on http://127.0.0.1:$FrontendPort ..."
$ViteCli = Join-Path $FrontendDir "node_modules\vite\bin\vite.js"
$NodeExe = (Get-Command node -ErrorAction SilentlyContinue).Source
$ExtraViteFlags = @()
if ($FrontendPort -ne 5173) {
    $ExtraViteFlags += "--bypass-lock"
}
if ($NodeExe -and (Test-Path $ViteCli)) {
    $ViteArgs = @("`"$ViteCli`"", "--host", "127.0.0.1", "--port", "$FrontendPort") + $ExtraViteFlags
    $FrontendProc = Start-Process -FilePath $NodeExe `
        -ArgumentList $ViteArgs `
        -WorkingDirectory $FrontendDir `
        -RedirectStandardOutput (Join-Path $LogsDir "frontend.out.log") `
        -RedirectStandardError (Join-Path $LogsDir "frontend.err.log") `
        -PassThru -WindowStyle Hidden
}
else {
    $NpmArgs = @("--prefix", "frontend", "run", "dev", "--", "--host", "127.0.0.1", "--port", "$FrontendPort") + $ExtraViteFlags
    $FrontendProc = Start-Process -FilePath "npm.cmd" `
        -ArgumentList $NpmArgs `
        -WorkingDirectory $RepoRoot `
        -RedirectStandardOutput (Join-Path $LogsDir "frontend.out.log") `
        -RedirectStandardError (Join-Path $LogsDir "frontend.err.log") `
        -PassThru -WindowStyle Hidden
}

@{
    backend_pid  = $BackendProc.Id
    frontend_pid = $FrontendProc.Id
    started_at   = (Get-Date).ToString("o")
} | ConvertTo-Json | Set-Content -Path (Join-Path $LogsDir "pids.json") -Encoding UTF8

$backendReady = $false
$frontendReady = $false
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Milliseconds 750
    if (-not $backendReady) {
        try {
            $health = Invoke-RestMethod -Uri "http://127.0.0.1:$BackendPort/health/ready" -TimeoutSec 3
            if ($health.status -eq "ready") {
                $backendReady = $true
            }
        }
        catch {
            # Still starting up.
        }
    }
    if (-not $frontendReady) {
        try {
            $feResp = Invoke-WebRequest -Uri "http://127.0.0.1:$FrontendPort" -UseBasicParsing -TimeoutSec 3
            if ($feResp.StatusCode -eq 200) {
                $frontendReady = $true
            }
        }
        catch {
            # Still starting up.
        }
    }
    if ($backendReady -and $frontendReady) {
        break
    }
}

if (-not $backendReady -or -not $frontendReady) {
    if (-not $backendReady) {
        Write-Host "WARNING: Backend /health/ready did not report ready within 22s. Check logs\backend.err.log" -ForegroundColor Yellow
    }
    if (-not $frontendReady) {
        Write-Host "WARNING: Frontend did not respond HTTP 200 on port $FrontendPort within 22s. Check logs\frontend.err.log" -ForegroundColor Yellow
    }
    exit 1
}
else {
    Write-Host ""
    Write-Host "System is READY:" -ForegroundColor Green
    Write-Host "  Student & Admin UI : http://127.0.0.1:$FrontendPort"
    Write-Host "  FastAPI OpenAPI    : http://127.0.0.1:$BackendPort/docs"
    Write-Host "  Neo4j Browser      : http://127.0.0.1:7474"
    Write-Host "  Stop servers later : .\scripts\stop.ps1"
}
