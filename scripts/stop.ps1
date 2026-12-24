<#
.SYNOPSIS
Stop background FastAPI and Vite servers started by scripts\start.ps1.

.EXAMPLE
.\scripts\stop.ps1
.\scripts\stop.ps1 -StopNeo4j
#>
[CmdletBinding()]
param(
    [switch]$StopNeo4j
)

$ErrorActionPreference = "Continue"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PidFile = Join-Path $RepoRoot "logs\pids.json"

if (Test-Path $PidFile) {
    $pids = Get-Content $PidFile -Raw | ConvertFrom-Json
    foreach ($prop in @("frontend_pid", "backend_pid")) {
        $procId = $pids.$prop
        if ($procId) {
            try {
                & taskkill.exe /PID ([int]$procId) /T /F 2>$null | Out-Null
                Stop-Process -Id ([int]$procId) -Force -ErrorAction SilentlyContinue
                Write-Host "Stopped $prop ($procId)"
            }
            catch {
                # Process may already be stopped.
            }
        }
    }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
}
else {
    Write-Host "No logs\pids.json file found; nothing to stop."
}

if ($StopNeo4j) {
    Set-Location $RepoRoot
    docker compose stop neo4j
}
