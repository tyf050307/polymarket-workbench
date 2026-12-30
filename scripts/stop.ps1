# One-click stop for the local Polymarket platform (ASCII-only).
param(
    [string]$ProjectDir = (Split-Path -Parent $PSScriptRoot)
)
Set-Location $ProjectDir
Write-Host "[stop] Stopping container..."
& docker compose -f (Join-Path $ProjectDir "docker-compose.yml") down
Write-Host "[stop] Done."
exit 0
