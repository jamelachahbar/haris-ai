<#
.SYNOPSIS
    Local dev launcher for the Haris AI FinOps harness (backend + UI).

.DESCRIPTION
    DEFAULT MODE ("honest demo"): no external dependencies, no Azure/LLM credentials
    required, nothing leaves this machine.
    - Ensures demo data exists (generates it if missing).
    - Sets HARIS_DEMO_MODE=true (demo dataset + demo tools) and HARIS_DEMO_CHAT=true
      (chat is answered by the deterministic, offline demo-chat adapter in
      services/harness/demo_chat.py -- NOT a real LLM. Every reply is clearly labeled
      "[DEMO MODE]" and any dollar figures are labeled simulated, never real spend).
    - Selects the offline digest executor and file-backed job-run/insight stores, isolated
      under .dev-state even when ambient environment enables Cosmos.
    - Sets AUTH_DISABLED=true so you can use the UI without an Entra sign-in. This is a
      local-only convenience flag (see core/config.py), never enabled in production, and
      is paired with binding the backend to 127.0.0.1 only (see -Host below) so nothing
      on your network can reach the auth-disabled instance.
    - Starts the backend (uvicorn via `uv`, from src/backend) bound to 127.0.0.1:8080.
    - Starts the UI (`npm run dev` in frontend) with VITE_AUTH_DISABLED=true and the
      dev proxy pointed at the backend.

    OPT-IN LIVE MODE (-Live): talks to a real Azure OpenAI / Azure AI Foundry agent.
    Requires you to have already filled in src/backend/.env (see .env.local.example /
    README for AZURE_AI_PROJECT_ENDPOINT + a model deployment, or run `az login` first if
    your endpoint uses AAD / DefaultAzureCredential). This script does NOT disable auth
    or demo-mode flags for you in -Live mode -- it leaves them as configured in your .env
    (production auth defaults apply) so you are not accidentally running a live agent
    with auth bypassed. It still binds to 127.0.0.1 unless you pass -BindHost.

.PARAMETER SkipUi
    Only start the backend.

.PARAMETER SkipBackend
    Only start the UI.

.PARAMETER BackendPort
    Port for the backend (default 8080, matches README + frontend/vite.config.ts proxy default).

.PARAMETER Live
    Opt-in to the real Azure OpenAI / Azure AI Foundry agent instead of the honest,
    credential-free demo chat adapter. Does NOT set HARIS_DEMO_MODE/HARIS_DEMO_CHAT/
    AUTH_DISABLED -- it uses whatever is already in src/backend/.env or your process
    environment, so production auth defaults are preserved. Script-scoped offline
    digest/storage overrides are cleared so explicit .env or ambient backend settings
    can take effect. You are responsible for providing real credentials (az login or
    API keys) in that case.

.PARAMETER BindHost
    Interface to bind the backend/UI to. Defaults to 127.0.0.1 (localhost-only). Do not
    change this to 0.0.0.0 unless you understand you are exposing the harness (and, in
    default mode, an auth-disabled API) to your network.

.EXAMPLE
    pwsh scripts/dev.ps1
    # Honest demo mode: no creds, no network calls, deterministic demo chat.

.EXAMPLE
    pwsh scripts/dev.ps1 -Live
    # Real agent mode: requires Azure OpenAI/Foundry credentials in src/backend/.env.
#>
[CmdletBinding()]
param(
    [switch]$SkipUi,
    [switch]$SkipBackend,
    [int]$BackendPort = 8080,
    [int]$UiPort = 5173,
    [switch]$Live,
    [string]$BindHost = '127.0.0.1'
)

$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$backendDir = Join-Path $repoRoot 'src\backend'
$uiDir = Join-Path $repoRoot 'frontend'
$logDir = Join-Path $repoRoot '.dev-logs'
$stateDir = Join-Path $repoRoot '.dev-state'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
New-Item -ItemType Directory -Force -Path $stateDir | Out-Null
$backendOutLog = Join-Path $logDir 'backend.out.log'
$backendErrLog = Join-Path $logDir 'backend.err.log'
$uiOutLog = Join-Path $logDir 'ui.out.log'
$uiErrLog = Join-Path $logDir 'ui.err.log'

# Corporate network note: files.pythonhosted.org is unreachable from this network in some
# environments (TLS handshake failures) and `uv` does not read pip.conf automatically. If a
# proxy index is already configured for pip (see `pip config list`) and UV_INDEX_URL is not
# already set, mirror it for uv. Also bump uv's HTTP timeout — some large wheels (pyarrow,
# etc.) are served from a redirect to Azure blob storage that can be slow/flaky.
# NOTE: pip is optional here (uv does not require it); only probe it if present, and never
# print the index URL itself (corporate index URLs can embed auth tokens/credentials) — only
# report whether one was found and mirrored.
if (-not $env:UV_INDEX_URL -and (Get-Command pip -ErrorAction SilentlyContinue)) {
    $pipIndex = (pip config list 2>$null | Select-String 'global.index-url' | ForEach-Object {
        ($_ -replace ".*=\s*'?", '') -replace "'?\s*$", ''
    } | Select-Object -First 1)
    if ($pipIndex) {
        Write-Host "==> No UV_INDEX_URL set; mirroring pip's configured package index for uv (URL redacted)." -ForegroundColor Cyan
        $env:UV_INDEX_URL = $pipIndex
        $env:UV_DEFAULT_INDEX = $pipIndex
    }
}
if (-not $env:UV_HTTP_TIMEOUT) { $env:UV_HTTP_TIMEOUT = '300' }

function Write-Step($msg) {
    Write-Host "`n==> $msg" -ForegroundColor Cyan
}

function Test-Command($name) {
    return [bool](Get-Command $name -ErrorAction SilentlyContinue)
}

function Get-ExecutableCommand($name) {
    $command = Get-Command $name -All -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandType -eq 'Application' } |
        Select-Object -First 1
    if (-not $command) {
        throw "$name is not installed or no executable $name.cmd/$name.exe is on PATH."
    }
    return $command.Source
}

function Invoke-CheckedNative($FilePath, [string[]]$ArgumentList, $WorkingDirectory) {
    Push-Location $WorkingDirectory
    try {
        & $FilePath @ArgumentList
        if ($LASTEXITCODE -ne 0) {
            throw "Command failed with exit code ${LASTEXITCODE}: $FilePath $($ArgumentList -join ' ')"
        }
    } finally {
        Pop-Location
    }
}

function Get-ListenAddress($hostName) {
    switch ($hostName) {
        'localhost' { return [System.Net.IPAddress]::Loopback }
        '127.0.0.1' { return [System.Net.IPAddress]::Loopback }
        '::1' { return [System.Net.IPAddress]::IPv6Loopback }
        '0.0.0.0' { return [System.Net.IPAddress]::Any }
        default {
            try { return [System.Net.IPAddress]::Parse($hostName) }
            catch { throw "Bind host '$hostName' must be an IP address or localhost." }
        }
    }
}

function Test-PortAvailable($hostName, [int]$port) {
    $listener = $null
    try {
        $listener = [System.Net.Sockets.TcpListener]::new((Get-ListenAddress $hostName), $port)
        $listener.Start()
        return $true
    } catch {
        return $false
    } finally {
        if ($listener) { $listener.Stop() }
    }
}

function Assert-PortAvailable($name, $hostName, [int]$port) {
    if (-not (Test-PortAvailable $hostName $port)) {
        throw "$name port $port on $hostName is already in use. Stop the process using it or choose another port."
    }
}

function Get-ChildProcessIds([int]$ParentId) {
    $children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId=$ParentId" -ErrorAction SilentlyContinue)
    foreach ($child in $children) {
        Get-ChildProcessIds -ParentId ([int]$child.ProcessId)
        [int]$child.ProcessId
    }
}

function Stop-OwnedProcessTree($process, $name) {
    if (-not $process) { return }
    $ids = @()
    try {
        $ids += @(Get-ChildProcessIds -ParentId ([int]$process.Id))
        if (-not $process.HasExited) { $ids += [int]$process.Id }
    } catch {
        Write-Warning "Could not enumerate child processes for ${name} PID $($process.Id): $($_.Exception.Message)"
    }
    foreach ($id in ($ids | Select-Object -Unique | Sort-Object -Descending)) {
        try {
            $target = Get-Process -Id $id -ErrorAction Stop
            Stop-Process -Id $target.Id -Force -ErrorAction Stop
            Write-Host "Stopped ${name} owned process PID $($target.Id)" -ForegroundColor DarkGray
        } catch [Microsoft.PowerShell.Commands.ProcessCommandException] {
            # Already exited.
        } catch {
            Write-Warning "Could not stop ${name} owned process PID ${id}: $($_.Exception.Message)"
        }
    }
}

function Wait-ForHttpReady($name, $url, $process, [int]$timeoutSeconds) {
    Write-Step "Waiting for $name to become ready on $url ..."
    $deadline = (Get-Date).AddSeconds($timeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if ($process -and $process.HasExited) {
            throw "$name process exited before readiness (exit code $($process.ExitCode))."
        }
        try {
            $resp = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 3 -ErrorAction Stop
            if ($resp.StatusCode -ge 200 -and $resp.StatusCode -lt 500) {
                return $resp
            }
        } catch {
            Start-Sleep -Milliseconds 750
        }
    }
    throw "$name did not become ready within ${timeoutSeconds}s. Check its logs."
}

# ---------------------------------------------------------------------------
# 0. Sanity checks
# ---------------------------------------------------------------------------
Write-Step "Repo root: $repoRoot"

if (-not (Test-Path $backendDir)) {
    throw "Backend directory not found at $backendDir"
}
if (-not $SkipUi -and -not (Test-Path $uiDir)) {
    throw "UI directory not found at $uiDir. Check out the frontend directory before running the dev harness."
}

# Refuse to bind non-loopback in default (honest demo, auth-disabled) mode. Demo mode sets
# AUTH_DISABLED=true; exposing that beyond localhost would put an unauthenticated API on the
# network. -Live mode preserves production auth defaults, so it may legitimately need a
# non-loopback bind (e.g. testing from another device) and is not restricted here.
$loopbackHosts = @('127.0.0.1', 'localhost', '::1')
if (-not $Live -and ($loopbackHosts -notcontains $BindHost)) {
    throw "Refusing to bind -BindHost '$BindHost' in default demo mode: AUTH_DISABLED=true would be exposed beyond localhost. Use 127.0.0.1/localhost (default), or pass -Live with real credentials and production auth if you need a non-loopback bind."
}

$uvCmd = $null
if (-not $SkipBackend -or -not (Test-Path (Join-Path $backendDir 'demo\data\focus-1.2.parquet'))) {
    $uvCmd = Get-ExecutableCommand 'uv'
}
$npmCmd = $null
if (-not $SkipUi) {
    $npmCmd = Get-ExecutableCommand 'npm'
}

if (-not $SkipBackend) {
    Assert-PortAvailable "Backend" $BindHost $BackendPort
}
if (-not $SkipUi) {
    Assert-PortAvailable "UI" $BindHost $UiPort
}

# ---------------------------------------------------------------------------
# 1. Backend .env
# ---------------------------------------------------------------------------
$backendEnvPath = Join-Path $backendDir '.env'
if (-not (Test-Path $backendEnvPath)) {
    $examplePath = Join-Path $backendDir '.env.local.example'
    Write-Step "No src/backend/.env found — copying from .env.local.example (fill in LLM creds before chatting)"
    if (Test-Path $examplePath) {
        Copy-Item $examplePath $backendEnvPath
    } else {
        Write-Warning "No .env.local.example found either; backend will rely on process env vars only."
    }
} else {
    Write-Step "Using existing src/backend/.env"
}

# ---------------------------------------------------------------------------
# 2. Demo data
# ---------------------------------------------------------------------------
Write-Step "Checking demo data"
# The demo FOCUS 1.2 snapshot lives at src/backend/demo/data/focus-1.2.parquet and is
# generated by `python -m demo.generate` (src/backend/demo/generate.py).
$demoDataParquet = Join-Path $backendDir 'demo\data\focus-1.2.parquet'
$demoGenModuleDir = Join-Path $backendDir 'demo'
$demoGenScript = Join-Path $demoGenModuleDir 'generate.py'

if (-not (Test-Path $demoDataParquet)) {
    if (Test-Path $demoGenScript) {
        Write-Step "No demo data found — generating via 'python -m demo.generate'"
        Invoke-CheckedNative $uvCmd @('run', 'python', '-m', 'demo.generate') $backendDir
    } else {
        Write-Warning "No demo data generator found at $demoGenScript. Skipping — some demo tools/insights may return empty results."
    }
} else {
    Write-Step "Demo data found at $demoDataParquet"
}

# ---------------------------------------------------------------------------
# 3. Environment flags (process-scoped, do not persist)
# ---------------------------------------------------------------------------
# Windows console defaults to cp1252, which cannot encode the emoji characters used in
# core/config.py's startup print statements (e.g. "🔧 Loaded .env file from: ..."). Without
# this, uvicorn crashes at import time with UnicodeEncodeError before it can bind the port.
$env:PYTHONUTF8 = '1'
$env:DEBUG = if ($env:DEBUG) { $env:DEBUG } else { 'true' }

if ($Live) {
    Remove-Item Env:HARIS_DEMO_MODE,Env:HARIS_DEMO_CHAT,Env:AUTH_DISABLED,Env:VITE_AUTH_DISABLED,`
        Env:HARIS_DIGEST_EXECUTOR,Env:HARIS_JOB_RUNS_BACKEND,Env:HARIS_JOB_RUNS_FILE,`
        Env:HARIS_INSIGHTS_BACKEND,Env:HARIS_INSIGHTS_FILE,Env:HARIS_ACTIONS_FILE,Env:HARIS_HOME `
        -ErrorAction SilentlyContinue
    Write-Step "LIVE MODE requested (-Live): cleared process-scoped demo/auth-bypass flags before launch"
    Write-Host "Live mode still reads src/backend/.env. If that file explicitly sets demo-chat or" -ForegroundColor Yellow
    Write-Host "AUTH_DISABLED, startup will refuse after /health reports the unsafe flags." -ForegroundColor Yellow
    Write-Host "You must have real Azure OpenAI / Azure AI Foundry credentials configured." -ForegroundColor Yellow
} else {
    $env:HARIS_DEMO_MODE = 'true'
    $env:HARIS_DEMO_CHAT = 'true'
    $env:AUTH_DISABLED = 'true'
    $env:HARIS_HOME = $stateDir
    $env:HARIS_ACTIONS_FILE = Join-Path $stateDir 'actions.json'
    $env:HARIS_DIGEST_EXECUTOR = 'demo'
    $env:HARIS_JOB_RUNS_BACKEND = 'file'
    $env:HARIS_JOB_RUNS_FILE = Join-Path $stateDir 'job-runs.json'
    $env:HARIS_INSIGHTS_BACKEND = 'file'
    $env:HARIS_INSIGHTS_FILE = Join-Path $stateDir 'insights.json'
    Write-Step "HONEST DEMO MODE (default): demo chat/tools/digest, file-backed local state, AUTH_DISABLED=true"
    Write-Host "No Azure/LLM credentials are used or required. Chat is answered by the" -ForegroundColor Green
    Write-Host "deterministic, offline demo-chat adapter (services/harness/demo_chat.py) against" -ForegroundColor Green
    Write-Host "the local demo dataset only -- every reply is labeled [DEMO MODE] and any dollar" -ForegroundColor Green
    Write-Host "figures are simulated, never real spend. Nothing here calls out to Azure." -ForegroundColor Green
    Write-Host "AUTH_DISABLED bypasses the app login for local testing only; the backend is bound" -ForegroundColor Yellow
    Write-Host "to $BindHost so it is not reachable from your network. Pass -Live to use a real" -ForegroundColor Yellow
    Write-Host "agent (requires credentials; production auth defaults are preserved in that mode)." -ForegroundColor Yellow
    Write-Host "Demo action/insight state is isolated under $stateDir." -ForegroundColor Yellow
}

# ---------------------------------------------------------------------------
# 4. Start backend
# ---------------------------------------------------------------------------
$backendJob = $null
if (-not $SkipBackend) {
    Write-Step "Starting backend: uv run uvicorn main:app --reload --host $BindHost --port $BackendPort (src/backend)"
    Write-Host "Backend logs: $backendOutLog (stdout) / $backendErrLog (stderr)" -ForegroundColor DarkGray
    $backendJob = Start-Process -FilePath $uvCmd `
        -ArgumentList @('run', 'uvicorn', 'main:app', '--reload', '--host', "$BindHost", '--port', "$BackendPort") `
        -WorkingDirectory $backendDir `
        -RedirectStandardOutput $backendOutLog `
        -RedirectStandardError $backendErrLog `
        -PassThru -NoNewWindow
    Write-Host "Backend PID: $($backendJob.Id)"
}

# ---------------------------------------------------------------------------
# 5. Start UI
# ---------------------------------------------------------------------------
$uiJob = $null
if (-not $SkipUi) {
    if (-not (Test-Path (Join-Path $uiDir 'node_modules'))) {
        Write-Step "Installing UI dependencies (npm install)"
        Invoke-CheckedNative $npmCmd @('install') $uiDir
    }

    $uiEnvPath = Join-Path $uiDir '.env.local'
    if (-not (Test-Path $uiEnvPath)) {
        $uiExamplePath = Join-Path $uiDir '.env.local.example'
        if (Test-Path $uiExamplePath) {
            Write-Step "No frontend/.env.local found — copying from .env.local.example"
            Copy-Item $uiExamplePath $uiEnvPath
        }
    }

    if ($Live) {
        Write-Step "LIVE MODE: leaving VITE_AUTH_DISABLED unset (UI will require real sign-in)"
    } else {
        $env:VITE_AUTH_DISABLED = 'true'
    }
    $env:VITE_BACKEND_URL = "http://${BindHost}:$BackendPort"
    $env:VITE_API_URL = "http://${BindHost}:$BackendPort"

    Write-Step "Starting UI: npm run dev -- --host $BindHost --port $UiPort --strictPort (frontend), proxying to backend on $BackendPort"
    Write-Host "UI logs: $uiOutLog (stdout) / $uiErrLog (stderr)" -ForegroundColor DarkGray
    $uiJob = Start-Process -FilePath $npmCmd `
        -ArgumentList @('run', 'dev', '--', '--host', "$BindHost", '--port', "$UiPort", '--strictPort') `
        -WorkingDirectory $uiDir `
        -RedirectStandardOutput $uiOutLog `
        -RedirectStandardError $uiErrLog `
        -PassThru -NoNewWindow
    Write-Host "UI PID: $($uiJob.Id)"
}

# ---------------------------------------------------------------------------
# 6. Readiness checks and foreground supervision.
# ---------------------------------------------------------------------------
$startupSucceeded = $false
try {
    if (-not $SkipBackend) {
        $healthUrl = "http://${BindHost}:${BackendPort}/health"
        $backendHealth = Wait-ForHttpReady "backend" $healthUrl $backendJob 240
        if ($Live) {
            try {
                $healthJson = $backendHealth.Content | ConvertFrom-Json -ErrorAction Stop
                if ($healthJson.auth_disabled -or $healthJson.demo_chat_mode) {
                    throw "Live mode refused because backend /health reports auth_disabled=$($healthJson.auth_disabled), demo_chat_mode=$($healthJson.demo_chat_mode). Remove AUTH_DISABLED/HARIS_DEMO_CHAT from src/backend/.env or your environment before using -Live."
                }
                if ($healthJson.demo_mode) {
                    Write-Warning "Live mode is running with HARIS_DEMO_MODE=true from .env/environment: live agent may use demo data. This is explicit config, not inherited from this script."
                }
            } catch {
                if ($_.Exception.Message -like "Live mode refused*") { throw }
                Write-Warning "Could not parse backend /health flags for -Live safety check: $($_.Exception.Message)"
            }
        }
    }

    if (-not $SkipUi) {
        [void](Wait-ForHttpReady "UI" "http://${BindHost}:${UiPort}/" $uiJob 60)
    }

    $startupSucceeded = $true
    if ($Live) {
        $modeText = 'LIVE (real agent, credentials required)'
        $modeColor = 'Yellow'
    } else {
        $modeText = 'HONEST DEMO (offline, deterministic, no credentials)'
        $modeColor = 'Green'
    }
    Write-Step "Done. Backend: http://${BindHost}:$BackendPort  |  UI: http://${BindHost}:$UiPort"
    Write-Host "Mode: $modeText" -ForegroundColor $modeColor
    if ($backendJob -or $uiJob) {
        Write-Host "Supervising child processes. Press Ctrl+C to stop backend/UI cleanly." -ForegroundColor Green
        while ($true) {
            Start-Sleep -Seconds 2
            if ($backendJob -and $backendJob.HasExited) {
                throw "Backend process exited unexpectedly (exit code $($backendJob.ExitCode))."
            }
            if ($uiJob -and $uiJob.HasExited) {
                throw "UI process exited unexpectedly (exit code $($uiJob.ExitCode))."
            }
        }
    }
} catch {
    Write-Host "`n==> STARTUP/SUPERVISION FAILED: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host "Logs: $backendOutLog / $backendErrLog / $uiOutLog / $uiErrLog" -ForegroundColor Red
    exit 1
} finally {
    if ($backendJob -or $uiJob) {
        Write-Step "Stopping owned child processes"
        Stop-OwnedProcessTree $uiJob "UI"
        Stop-OwnedProcessTree $backendJob "backend"
    }
}
