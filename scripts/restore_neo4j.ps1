<#
.SYNOPSIS
Restore Neo4j (neo4j.dump) and SQLite (app.db) from an offline backup directory.

.EXAMPLE
.\scripts\restore_neo4j.ps1 -BackupDir data\backups\backup_20261218_120000
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$BackupDir
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RepoRoot

if (-not (Test-Path $BackupDir)) {
    throw "Backup directory not found: $BackupDir"
}
$AbsBackupDir = (Resolve-Path $BackupDir).Path
$DumpFile = Join-Path $AbsBackupDir "neo4j.dump"
if (-not (Test-Path $DumpFile)) {
    throw "neo4j.dump not found in $AbsBackupDir"
}

Write-Host "Stopping Neo4j for offline restore..."
docker compose stop neo4j
if ($LASTEXITCODE -ne 0) {
    throw "Failed to stop neo4j container."
}

try {
    Write-Host "Loading Neo4j database 'neo4j' from $AbsBackupDir\neo4j.dump..."
    docker compose run --rm --no-deps -v "${AbsBackupDir}:/backups" neo4j neo4j-admin database load neo4j --from-path=/backups --overwrite-destination=true
    if ($LASTEXITCODE -ne 0) {
        throw "neo4j-admin database load failed with exit code $LASTEXITCODE."
    }
}
finally {
    Write-Host "Starting Neo4j container..."
    docker compose up -d --wait neo4j
}

$SqliteBackup = Join-Path $AbsBackupDir "app.db"
if (Test-Path $SqliteBackup) {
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
        Copy-Item -Path $SqlitePath -Destination "$SqlitePath.pre_restore.bak" -Force
    }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $SqlitePath) | Out-Null
    Copy-Item -Path $SqliteBackup -Destination $SqlitePath -Force
    Write-Host "Restored SQLite database to $SqlitePath"
}

Write-Host "Verifying Neo4j indexes..."
.\.venv\Scripts\python.exe scripts\init_neo4j.py
if ($LASTEXITCODE -ne 0) {
    throw "init_neo4j.py verification failed after restore."
}
Write-Host "Restore completed and verified."
