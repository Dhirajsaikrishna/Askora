<#
.SYNOPSIS
Create an offline backup of Neo4j (neo4j.dump) and SQLite (app.db).

.EXAMPLE
.\scripts\backup_neo4j.ps1
.\scripts\backup_neo4j.ps1 -BackupDir data\backups\manual_2026
#>
[CmdletBinding()]
param(
    [string]$BackupDir = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RepoRoot

if ([string]::IsNullOrWhiteSpace($BackupDir)) {
    $stamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $BackupDir = Join-Path $RepoRoot "data\backups\backup_$stamp"
}

New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null
$AbsBackupDir = (Resolve-Path $BackupDir).Path

Write-Host "Stopping Neo4j for consistent offline dump..."
docker compose stop neo4j
if ($LASTEXITCODE -ne 0) {
    throw "Failed to stop neo4j container."
}

try {
    Write-Host "Dumping Neo4j database 'neo4j' to $AbsBackupDir..."
    docker compose run --rm --no-deps -v "${AbsBackupDir}:/backups" neo4j neo4j-admin database dump neo4j --to-path=/backups --overwrite-destination=true
    if ($LASTEXITCODE -ne 0) {
        throw "neo4j-admin database dump failed with exit code $LASTEXITCODE."
    }
}
finally {
    Write-Host "Restarting Neo4j container..."
    docker compose up -d --wait neo4j
}

$SqlitePath = Join-Path $RepoRoot "data\app.db"
if (Test-Path (Join-Path $RepoRoot ".env")) {
    $match = Select-String -Path (Join-Path $RepoRoot ".env") -Pattern "^SQLITE_DB_PATH=(.+)$" | Select-Object -First 1
    if ($match) {
        $rel = $match.Matches.Groups[1].Value.Trim()
        if ($rel) {
            $SqlitePath = if ([System.IO.Path]::IsPathRooted($rel)) { $rel } else { Join-Path $RepoRoot $rel }
        }
    }
}

if (Test-Path $SqlitePath) {
    Copy-Item -Path $SqlitePath -Destination (Join-Path $AbsBackupDir "app.db") -Force
    Write-Host "Copied SQLite database to $AbsBackupDir\app.db"
}

$DumpFile = Join-Path $AbsBackupDir "neo4j.dump"
if (-not (Test-Path $DumpFile)) {
    throw "Expected backup file not found: $DumpFile"
}
$SizeBytes = (Get-Item $DumpFile).Length
Write-Host "Offline backup completed: $DumpFile ($SizeBytes bytes)"
