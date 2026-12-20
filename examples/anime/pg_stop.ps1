# Stop the local PostgreSQL started by pg_start.ps1.
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$pg = Join-Path $here ".pg"
& (Join-Path $pg "pgsql\bin\pg_ctl.exe") -D (Join-Path $pg "data") -m fast -w stop
