[CmdletBinding()]
param([switch]$ShowLogin, [switch]$EnablePublicAgentSearch)

$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$local = Join-Path $project '.local'
$pilot = Join-Path $local 'enterprise-pilot'
$workspace = Join-Path $pilot 'workspace.json'
$ownerSecret = Join-Path $pilot 'owner-password.dpapi'
$processState = Join-Path $pilot 'services.json'
$web = 'http://127.0.0.1:5188'
$api = 'http://127.0.0.1:18088'

function Get-PilotSecret([string]$Path, [switch]$Create) {
    if (!(Test-Path -LiteralPath $Path -PathType Leaf)) {
        if (!$Create) { throw 'The saved pilot credential is unavailable.' }
        $value = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(24)).ToLowerInvariant()
        $secure = ConvertTo-SecureString -String $value -AsPlainText -Force
        try {
            [IO.File]::WriteAllText($Path, (ConvertFrom-SecureString -SecureString $secure))
        } finally { $secure.Dispose() }
    }
    $secure = ConvertTo-SecureString -String ([IO.File]::ReadAllText($Path).Trim())
    try {
        return [Net.NetworkCredential]::new('', $secure).Password
    } finally { $secure.Dispose() }
}

function Start-PilotService([string]$Executable, [string[]]$Command, [string]$Directory, [string]$Name) {
    $start = @{
        FilePath = $Executable
        ArgumentList = $Command
        WorkingDirectory = $Directory
        WindowStyle = 'Hidden'
        PassThru = $true
        RedirectStandardOutput = Join-Path $pilot "$Name.stdout.log"
        RedirectStandardError = Join-Path $pilot "$Name.stderr.log"
    }
    return Start-Process @start
}

if ($ShowLogin) {
    if (!(Test-Path -LiteralPath $workspace -PathType Leaf)) { throw 'Start the SpecSync pilot first.' }
    $account = Get-Content -LiteralPath $workspace -Raw | ConvertFrom-Json
    Write-Host "Pilot $web"
    Write-Host "Company ID $($account.company_id)"
    Write-Host "Username $($account.username)"
    Write-Host "Initial password $(Get-PilotSecret $ownerSecret)"
    return
}

$listener = Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
    Where-Object { $_.LocalPort -in @(5188, 18088) }
if ($listener) {
    if (Test-Path -LiteralPath $processState -PathType Leaf) {
        $known = Get-Content -LiteralPath $processState -Raw | ConvertFrom-Json
        $apiOwner = ($listener | Where-Object LocalPort -eq 18088 | Select-Object -First 1).OwningProcess
        $webOwner = ($listener | Where-Object LocalPort -eq 5188 | Select-Object -First 1).OwningProcess
        $apiParent = if ($apiOwner) { (Get-CimInstance Win32_Process -Filter "ProcessId = $apiOwner").ParentProcessId }
        if (($known.api_pid -eq $apiOwner -or $known.api_pid -eq $apiParent) -and $known.web_pid -eq $webOwner -and
            (Get-Process -Id $known.worker_pid -ErrorAction SilentlyContinue)) {
            if ($EnablePublicAgentSearch -and !$known.public_agent_search_enabled) {
                throw 'The pilot is running. Restart its services to turn on public Agent search.'
            }
            Invoke-RestMethod "$web/healthz" -TimeoutSec 5 | Out-Null
            Write-Host "SpecSync pilot is already running at $web"
            return
        }
    }
    throw 'The SpecSync pilot ports are in use. Verify the existing processes before restarting.'
}

$variables = @(
    'DATABASE_URL', 'SPECSYNC_BENCHMARK_DATABASE_URL', 'UV_CACHE_DIR', 'UV_PYTHON_INSTALL_DIR', 'TEMP', 'TMP',
    'SPECSYNC_STORAGE_DIR', 'SPECSYNC_JWT_SECRET', 'SPECSYNC_LOCAL_PILOT', 'SPECSYNC_AGENT_PROVIDER',
    'SPECSYNC_AGENT_AUTO_FAILOVER', 'SPECSYNC_VISION_PROVIDER', 'SPECSYNC_API_ORIGIN', 'SPECSYNC_TESSERACT_COMMAND_JSON',
    'SPECSYNC_TESSERACT_LANG', 'SPECSYNC_PILOT_INITIAL_OWNER_PASSWORD', 'DASHSCOPE_API_KEY', 'OPENAI_API_KEY',
    'SPECSYNC_AGENT_API_KEY', 'SPECSYNC_AGENT_FALLBACK_API_KEY', 'SPECSYNC_VISION_API_KEY',
    'SPECSYNC_GMAIL_PILOT_DIRECTORY', 'SPECSYNC_GMAIL_PILOT_COMPANY_ID', 'SPECSYNC_GMAIL_PILOT_OWNER_ID',
    'SPECSYNC_GMAIL_AUTO_POLL', 'SPECSYNC_GMAIL_AUTO_SOURCING',
    'SPECSYNC_PUBLIC_SOURCING_OPENAI_KEY', 'SPECSYNC_PUBLIC_SOURCING_OPENAI_MODEL'
)
$originalEnvironment = @{}
foreach ($name in $variables) { $originalEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, 'Process') }
Push-Location -LiteralPath $project
try {
    & pg_isready -h 127.0.0.1 -p 55432 -q
    if ($LASTEXITCODE -ne 0) { & (Join-Path $PSScriptRoot 'Start-LocalPostgres.ps1') }
    New-Item -ItemType Directory -Path $pilot -Force | Out-Null
    . (Join-Path $project 'benchmarks\Use-NativeBenchmark.ps1') -Database specsync_benchmark_enterprise_pilot
    $env:DATABASE_URL = $env:SPECSYNC_BENCHMARK_DATABASE_URL
    $env:UV_CACHE_DIR = Join-Path $local 'uv-cache'
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $local 'python'
    $env:TEMP = Join-Path $local 'temp'
    $env:TMP = $env:TEMP
    $env:SPECSYNC_STORAGE_DIR = Join-Path $pilot 'originals'
    $env:SPECSYNC_JWT_SECRET = Get-PilotSecret (Join-Path $pilot 'jwt.dpapi') -Create
    $env:SPECSYNC_LOCAL_PILOT = '0'
    $env:SPECSYNC_AGENT_PROVIDER = 'disabled'
    $env:SPECSYNC_AGENT_AUTO_FAILOVER = 'disabled'
    $env:SPECSYNC_VISION_PROVIDER = 'disabled'
    if (Get-Command wsl.exe -ErrorAction SilentlyContinue) {
        & wsl.exe -d SpecSync-Docker -- test -x /usr/bin/tesseract 2>$null
        if ($LASTEXITCODE -eq 0) {
            $env:SPECSYNC_VISION_PROVIDER = 'tesseract'
            $env:SPECSYNC_TESSERACT_COMMAND_JSON = '["wsl.exe","-d","SpecSync-Docker","--","/usr/bin/tesseract"]'
            $env:SPECSYNC_TESSERACT_LANG = 'eng+chi_sim'
        }
    }
    foreach ($name in @('DASHSCOPE_API_KEY','OPENAI_API_KEY','SPECSYNC_AGENT_API_KEY','SPECSYNC_AGENT_FALLBACK_API_KEY','SPECSYNC_VISION_API_KEY')) {
        [Environment]::SetEnvironmentVariable($name, $null, 'Process')
    }
    $env:SPECSYNC_API_ORIGIN = $api

    uv run --locked alembic upgrade head
    if ($LASTEXITCODE -ne 0) { throw 'The pilot database could not be migrated.' }
    $env:SPECSYNC_PILOT_INITIAL_OWNER_PASSWORD = Get-PilotSecret $ownerSecret -Create
    try {
        uv run --locked python infrastructure/prepare_enterprise_pilot.py
        if ($LASTEXITCODE -ne 0) { throw 'The pilot Owner could not be prepared.' }
    } finally {
        Remove-Item Env:SPECSYNC_PILOT_INITIAL_OWNER_PASSWORD -ErrorAction SilentlyContinue
    }
    $account = Get-Content -LiteralPath $workspace -Raw | ConvertFrom-Json
    $env:SPECSYNC_GMAIL_PILOT_DIRECTORY = Join-Path $pilot 'gmail'
    $env:SPECSYNC_GMAIL_PILOT_COMPANY_ID = ([guid]$account.company_id).ToString()
    $env:SPECSYNC_GMAIL_PILOT_OWNER_ID = ([guid]$account.user_id).ToString()
    $env:SPECSYNC_GMAIL_AUTO_POLL = '1'
    $env:SPECSYNC_GMAIL_AUTO_SOURCING = '1'

    if (!(Test-Path -LiteralPath (Join-Path $project 'frontend\dist\index.html'))) {
        throw 'Build the frontend with npm run build before starting the pilot.'
    }
    [Environment]::SetEnvironmentVariable('SPECSYNC_PUBLIC_SOURCING_OPENAI_KEY', $null, 'Process')
    if ($EnablePublicAgentSearch) {
        $env:SPECSYNC_PUBLIC_SOURCING_OPENAI_KEY = Get-PilotSecret (Join-Path $local 'agent-keys\OverseasOpenAI.dpapi')
        $env:SPECSYNC_PUBLIC_SOURCING_OPENAI_MODEL = 'gpt-5.4-mini'
    }
    $python = Join-Path $project '.venv\Scripts\python.exe'
    $node = (Get-Command node -CommandType Application | Select-Object -First 1).Source
    $children = @()
    try {
        $server = Start-PilotService $python @('-m','uvicorn','specsync.main:app','--host','127.0.0.1','--port','18088','--no-access-log') $project 'api'
        $children += $server
        $worker = Start-PilotService $python @('-m','specsync.worker') $project 'worker'
        $children += $worker
        foreach ($name in @(
            'DATABASE_URL', 'SPECSYNC_BENCHMARK_DATABASE_URL', 'SPECSYNC_JWT_SECRET',
            'SPECSYNC_GMAIL_PILOT_DIRECTORY', 'SPECSYNC_GMAIL_PILOT_COMPANY_ID', 'SPECSYNC_GMAIL_PILOT_OWNER_ID',
            'SPECSYNC_GMAIL_AUTO_POLL', 'SPECSYNC_GMAIL_AUTO_SOURCING',
            'SPECSYNC_PUBLIC_SOURCING_OPENAI_KEY', 'SPECSYNC_PUBLIC_SOURCING_OPENAI_MODEL'
        )) {
            [Environment]::SetEnvironmentVariable($name, $null, 'Process')
        }
        $frontend = Start-PilotService $node @('node_modules/vite/bin/vite.js','preview','--host','127.0.0.1','--port','5188','--strictPort') (Join-Path $project 'frontend') 'web'
        $children += $frontend
        $until = (Get-Date).AddSeconds(25)
        while ($true) {
            if ($children.Where({ $_.HasExited })) { throw 'A pilot service stopped during startup. Check the pilot logs.' }
            try {
                Invoke-RestMethod "$web/healthz" -TimeoutSec 2 | Out-Null
                break
            } catch {
                if ((Get-Date) -ge $until) { throw }
                Start-Sleep -Milliseconds 400
            }
        }
        [IO.File]::WriteAllText($processState, (@{
            api_pid = $server.Id; worker_pid = $worker.Id; web_pid = $frontend.Id
            public_agent_search_enabled = [bool]$EnablePublicAgentSearch
            gmail_auto_sync_enabled = $true
        } | ConvertTo-Json))
    } catch {
        $children | Where-Object { !$_.HasExited } | Stop-Process
        throw
    }
    Write-Host "SpecSync pilot is running at $web"
    Write-Host 'Run this script with -ShowLogin in your local PowerShell to view the initial Owner sign-in.'
} finally {
    Pop-Location
    foreach ($name in $variables) { [Environment]::SetEnvironmentVariable($name, $originalEnvironment[$name], 'Process') }
}

