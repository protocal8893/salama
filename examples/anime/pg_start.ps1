# Start a local PostgreSQL 16 for the anime test site and the benchmarks, as a normal user
# process (no Windows service, no admin) listening on 127.0.0.1:5432 only.
#
# First run: unpacks nothing by itself; expects the official EnterpriseDB "zip archive" build
# unpacked so that .pg\pgsql\bin\pg_ctl.exe exists (see README.md). It then creates .pg\data,
# the superuser postgres (password postgres), the user bench (password bench), the databases
# bench (bench\setup_db.sql) and anime (with pg_trgm). Test-only passwords: local use only.
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$pg = Join-Path $here ".pg"
$bin = Join-Path $pg "pgsql\bin"
$data = Join-Path $pg "data"
$log = Join-Path $pg "postgres.log"
if (-not (Test-Path (Join-Path $bin "pg_ctl.exe"))) { throw "PostgreSQL binaries not found in $bin (see README.md)" }
$env:PGPASSWORD = "postgres"
$fresh = -not (Test-Path (Join-Path $data "PG_VERSION"))
if ($fresh) {
    $pw = Join-Path $pg "pwfile.txt"
    Set-Content -Path $pw -Value "postgres" -NoNewline -Encoding ascii
    & (Join-Path $bin "initdb.exe") -D $data -U postgres -E UTF8 --locale=C --auth=scram-sha-256 --pwfile=$pw | Out-Null
    Remove-Item $pw
    Add-Content -Path (Join-Path $data "postgresql.conf") -Encoding ascii -Value @"

# --- anime / bench test settings ---
listen_addresses = '127.0.0.1'
port = 5432
max_connections = 300
shared_buffers = 256MB
work_mem = 8MB
synchronous_commit = off
"@
}
& (Join-Path $bin "pg_ctl.exe") -D $data -l $log -w start
if ($LASTEXITCODE -ne 0) { throw "pg_ctl start failed, see $log" }
if ($fresh) {
    $psql = Join-Path $bin "psql.exe"
    $setup = Join-Path $here "..\..\bench\setup_db.sql"
    & $psql -h 127.0.0.1 -U postgres -d postgres -v ON_ERROR_STOP=1 -q -f $setup
    & $psql -h 127.0.0.1 -U postgres -d postgres -v ON_ERROR_STOP=1 -q -c "CREATE DATABASE anime OWNER bench"
    & $psql -h 127.0.0.1 -U postgres -d anime -v ON_ERROR_STOP=1 -q -c "CREATE EXTENSION IF NOT EXISTS pg_trgm"
    Write-Host "created databases bench and anime (user bench / password bench)"
}
Write-Host "PostgreSQL running on 127.0.0.1:5432  (ANIME_DB=postgresql://bench:bench@127.0.0.1:5432/anime)"
