# ASCII-only for Windows PowerShell 5.1.
param([switch]$NoBrowser)
$ErrorActionPreference = 'Stop'

try {
    Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
    $docker = Get-Command docker.exe -CommandType Application -ErrorAction SilentlyContinue
    if (-not $docker) { throw 'Install Docker Desktop for Windows, open it once, then try again.' }
    $docker = $docker.Source
    & $docker compose version --short | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Docker Compose v2 is required.' }

    function Test-Docker {
        # Native stderr is expected while the daemon is starting.
        $ErrorActionPreference = 'Continue'
        & $docker info --format '{{.OSType}}' 2>$null | Where-Object { $_ -eq 'linux' }
    }
    if (-not (Test-Docker)) {
        $desktop = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
        if (-not (Test-Path -LiteralPath $desktop)) { throw 'Open Docker Desktop in Linux containers mode, then try again.' }
        Write-Host '[1/3] Starting Docker Desktop...'
        Start-Process -FilePath $desktop
        $deadline = (Get-Date).AddMinutes(3)
        do { Start-Sleep -Seconds 3; $ready = Test-Docker } until ($ready -or (Get-Date) -ge $deadline)
        if (-not $ready) { throw 'Docker did not become ready. Check Docker Desktop and Linux containers mode.' }
    }

    Write-Host '[2/3] Preparing local settings and starting the app. The first build can take a few minutes.'
    $envFile = Join-Path (Get-Location).Path '.env'
    if (-not (Test-Path -LiteralPath $envFile)) { Copy-Item -LiteralPath '.env.example' -Destination $envFile }
    function Read-ComposeApp {
        $json = & $docker compose config --format json
        if ($LASTEXITCODE -ne 0) { throw 'Invalid Docker Compose or .env configuration.' }
        ($json | Out-String | ConvertFrom-Json).services.app
    }
    $app = Read-ComposeApp
    if ([string]::IsNullOrWhiteSpace($app.environment.UI_ACCESS_TOKEN)) {
        $bytes = New-Object byte[] 24
        $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
        try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
        $created = [BitConverter]::ToString($bytes).Replace('-', '').ToLowerInvariant()
        $text = [IO.File]::ReadAllText($envFile)
        $text = [regex]::Replace($text, '(?m)^[ \t]*(?:export[ \t]+)?UI_ACCESS_TOKEN[ \t]*[=:][^\r\n]*\r?\n?', '')
        [IO.File]::WriteAllText($envFile, $text.TrimEnd("`r", "`n") + "`r`nUI_ACCESS_TOKEN=$created`r`n", (New-Object System.Text.UTF8Encoding($false)))
        $app = Read-ComposeApp
    }
    $port = @($app.ports | Where-Object { $_.host_ip -eq '127.0.0.1' -and $_.target -eq 8890 })
    if ($port.Count -ne 1 -or $port[0].published -notmatch '^\d{1,5}$') { throw 'The app needs one fixed loopback port. Check APP_PORT and docker-compose.yml.' }
    $url = 'http://127.0.0.1:' + $port[0].published + '/'
    & $docker compose up -d --build
    if ($LASTEXITCODE -ne 0) { throw 'Docker Compose could not start the app. See the output above.' }

    Write-Host '[3/3] Waiting for the local web page...'
    $client = New-Object System.Net.WebClient
    $client.Proxy = $null
    $healthy = $false
    try {
        for ($i = 0; $i -lt 45; $i++) {
            try {
                $response = $client.DownloadString($url + 'api/health') | ConvertFrom-Json
                if ($response.data.trading_mode) { $healthy = $true; break }
            } catch { }
            Start-Sleep -Seconds 2
        }
    } finally { $client.Dispose() }
    if (-not $healthy) { throw 'The app did not become ready. Run docker compose logs --tail 30 app for details.' }
    if (-not $NoBrowser) {
        $fragment = [Uri]::EscapeDataString([string]$app.environment.UI_ACCESS_TOKEN)
        try { Start-Process ($url + '#token=' + $fragment) }
        catch { Write-Host 'Could not open the browser. Open the URL below and enter UI_ACCESS_TOKEN from .env.' }
    }
    Write-Host ('Ready: ' + $url)
    exit 0
} catch {
    Write-Host ('[start] ERROR: ' + $_.Exception.Message) -ForegroundColor Red
    exit 1
}
