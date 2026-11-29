param(
    [switch]$Initialize,
    [ValidateRange(1024, 65535)] [int]$WebPort = 5173,
    [ValidateRange(1024, 65535)] [int]$ApiPort = 18083
)

$projectRoot = Split-Path -Parent $PSScriptRoot
$pilotRoot = Join-Path $projectRoot '.local\m2-pilot'
$databaseName = 'specsync_benchmark_m2_pilot'
$secretFile = Join-Path $projectRoot ".local\$databaseName-password"
$workspaceFile = Join-Path $pilotRoot 'workspace.json'

if ($Initialize) {
    & (Join-Path $PSScriptRoot 'Start-LocalPostgres.ps1')
}
. (Join-Path $PSScriptRoot 'Set-LocalEnvironment.ps1')
if ($Initialize) {
    . (Join-Path $projectRoot 'benchmarks\Use-NativeBenchmark.ps1') -Database $databaseName
}
if (!(Test-Path -LiteralPath $secretFile -PathType Leaf)) {
    throw 'Initialize the M2 pilot first with Set-M2PilotEnvironment.ps1 -Initialize.'
}
$databasePassword = [IO.File]::ReadAllText($secretFile).Trim()
if ($databasePassword -notmatch '^[a-f0-9]{48}$') { throw 'The saved M2 pilot database password has an unexpected format.' }
$env:DATABASE_URL = "postgresql+psycopg://${databaseName}:${databasePassword}@127.0.0.1:55432/$databaseName"
$env:SPECSYNC_STORAGE_DIR = Join-Path $pilotRoot 'original-storage'

if ($Initialize) {
    Push-Location -LiteralPath $projectRoot
    try {
        uv sync --locked --managed-python --python 3.12
        if ($LASTEXITCODE -ne 0) { throw 'Could not install the locked backend dependencies.' }
        uv run --locked alembic upgrade head
        if ($LASTEXITCODE -ne 0) { throw 'Could not migrate the dedicated M2 pilot database.' }
        uv run --locked python infrastructure/prepare_m2_pilot.py
        if ($LASTEXITCODE -ne 0) { throw 'Could not provision the M2 pilot workspace.' }
    } finally {
        Pop-Location
    }
}
if (!(Test-Path -LiteralPath $workspaceFile -PathType Leaf)) {
    throw 'Initialize the M2 pilot first with Set-M2PilotEnvironment.ps1 -Initialize.'
}
$workspace = Get-Content -LiteralPath $workspaceFile -Raw | ConvertFrom-Json -ErrorAction Stop
$env:SPECSYNC_LOCAL_PILOT = '1'
$env:SPECSYNC_LOCAL_PILOT_COMPANY_ID = [guid]$workspace.company_id
$env:SPECSYNC_LOCAL_PILOT_USER_ID = [guid]$workspace.user_id
$env:SPECSYNC_LOCAL_PILOT_ORIGIN = "http://127.0.0.1:$WebPort"
$env:SPECSYNC_API_ORIGIN = "http://127.0.0.1:$ApiPort"
$env:SPECSYNC_VISION_PROVIDER = 'tesseract'
$env:SPECSYNC_TESSERACT_COMMAND_JSON = '["wsl.exe","-d","SpecSync-Docker","--","/usr/bin/tesseract"]'
$env:SPECSYNC_TESSERACT_LANG = 'eng+chi_sim'
$env:NPM_CONFIG_CACHE = Join-Path $projectRoot '.local\npm-cache'
