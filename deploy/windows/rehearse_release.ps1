# Runs a localhost-only rehearsal against an explicitly named disposable database.
# Does not configure Caddy, DNS, scheduled tasks, or real mail.
[CmdletBinding()]
param(
    [string]$PythonPath,
    [switch]$ApplyMigrations
)

$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)

# Parse and reject possible redirection before any process opens a database connection.
[Uri]$db = $null
if (-not [Uri]::TryCreate($env:QRBANK_DATABASE_URL, [UriKind]::Absolute, [ref]$db) -or
    $db.Scheme -ne 'postgresql+psycopg' -or
    $db.Host -ne '127.0.0.1' -or
    $db.AbsolutePath -cnotmatch '^/qrbank_rehearsal_[a-z0-9_]{1,40}$' -or
    -not $db.UserInfo -or $db.Query -or $db.Fragment) {
    throw 'Expected a loopback QRBANK_DATABASE_URL for a disposable qrbank_rehearsal_* database. No connection was attempted.'
}

if (-not $PythonPath) {
    $PythonPath = Join-Path $repoRoot '.venv\Scripts\python.exe'
}
$PythonPath = (Resolve-Path -LiteralPath $PythonPath).Path
if (Get-NetTCPConnection -LocalPort 8001 -State Listen -ErrorAction SilentlyContinue) {
    throw 'Port 8001 is already in use. No rehearsal or migration was attempted.'
}

$isolated = @{
    QRBANK_ENVIRONMENT            = 'production'
    QRBANK_PUBLIC_BASE_URL        = 'https://qrbank-rehearsal.example.test'
    QRBANK_EMAIL_DELIVERY_MODE    = 'smtp'
    QRBANK_SMTP_HOST              = 'smtp.example.test'
    QRBANK_SMTP_PORT              = '587'
    QRBANK_SMTP_SECURITY          = 'starttls'
    QRBANK_SMTP_USERNAME          = 'unused'
    QRBANK_SMTP_PASSWORD          = 'unused'
    QRBANK_SMTP_FROM_ADDRESS      = 'no-reply@example.test'
    QRBANK_SESSION_COOKIE_SECURE  = 'true'
    QRBANK_REGISTRATION_ENABLED   = 'false'
    QRBANK_AUTH_RATE_LIMIT_SECRET = [Guid]::NewGuid().ToString('N') + [Guid]::NewGuid().ToString('N')
}

function Stop-RehearsalProcess {
    param([System.Diagnostics.Process]$OwnedProcess)
    if ($null -eq $OwnedProcess) { return }
    $processId = $OwnedProcess.Id
    try {
        if (-not $OwnedProcess.HasExited) { $OwnedProcess.Kill() }
    } catch {
        # A wrapper may exit by itself when its Python child is stopped.
        # Never reissue a kill by PID after that race.
        if (Get-Process -Id $processId -ErrorAction SilentlyContinue) { throw }
        return
    }
    for ($attempt = 0; $attempt -lt 50; $attempt++) {
        if (-not (Get-Process -Id $processId -ErrorAction SilentlyContinue)) { return }
        Start-Sleep -Milliseconds 100
    }
    throw 'Rehearsal process did not stop.'
}

$previous = @{}
$server = $null
$webProcess = $null
Push-Location -LiteralPath $repoRoot
try {
    foreach ($name in $isolated.Keys) {
        $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
        [Environment]::SetEnvironmentVariable($name, $isolated[$name], 'Process')
    }

    if ($ApplyMigrations) {
        & $PythonPath -m alembic upgrade head
        if ($LASTEXITCODE -ne 0) { throw 'Disposable database migration failed.' }
    }
    & $PythonPath -m deploy.start_production --check-only
    if ($LASTEXITCODE -ne 0) { throw 'Production startup checks failed.' }

    $server = Start-Process -FilePath $PythonPath -ArgumentList '-m','deploy.start_production' -PassThru -NoNewWindow
    $listening = $false
    for ($attempt = 0; $attempt -lt 30; $attempt++) {
        if ($server.HasExited) { throw 'QRBank exited before the rehearsal checks.' }
        $listeners = @(Get-NetTCPConnection -LocalPort 8001 -State Listen -ErrorAction SilentlyContinue)
        if ($listeners.Count -eq 1 -and $listeners[0].LocalAddress -eq '127.0.0.1') {
            $owner = $listeners[0].OwningProcess
            if ($owner -eq $server.Id) {
                $listening = $true
                break
            }
            # A Windows virtualenv executable may launch the real Python as a child.
            $child = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId = $owner"
            if ($child -and $child.ParentProcessId -eq $server.Id) {
                $webProcess = Get-Process -Id $owner -ErrorAction SilentlyContinue
                if ($webProcess -and -not $webProcess.HasExited) {
                    $listening = $true
                    break
                }
            }
        }
        Start-Sleep -Milliseconds 300
    }
    if (-not $listening) { throw 'The rehearsal process did not establish an exclusive loopback listener.' }

    $base = 'http://127.0.0.1:8001'
    if ((Invoke-RestMethod "$base/health" -TimeoutSec 5).status -ne 'ok') {
        throw 'Unexpected health result.'
    }
    if ((Invoke-RestMethod "$base/ready" -TimeoutSec 5).status -ne 'ready') {
        throw 'Unexpected readiness result.'
    }

    # PowerShell 5.1 doesn't offer -SkipHttpErrorCheck.
    $registrationStatus = 0
    try {
        $registration = Invoke-WebRequest "$base/auth/register" -UseBasicParsing -TimeoutSec 5
        $registrationStatus = [int]$registration.StatusCode
    } catch {
        if ($null -eq $_.Exception.Response) { throw }
        $registrationStatus = [int]$_.Exception.Response.StatusCode
    }
    if ($registrationStatus -ne 403) { throw 'Teacher registration was not closed.' }

    & $PythonPath -m app.tasks.integrity_audit
    if ($LASTEXITCODE -ne 0) { throw 'Disposable database integrity audit did not pass.' }
    Write-Host 'Rehearsal passed: loopback startup, health, readiness, closed signup, and ledger audit.'
} finally {
    try {
        try {
            Stop-RehearsalProcess -OwnedProcess $webProcess
        } finally {
            Stop-RehearsalProcess -OwnedProcess $server
        }
    } finally {
        foreach ($name in $previous.Keys) {
            [Environment]::SetEnvironmentVariable($name, $previous[$name], 'Process')
        }
        Pop-Location
    }
}
