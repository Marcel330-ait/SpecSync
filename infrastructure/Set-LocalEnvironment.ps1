param(
    [ValidateSet('specsync', 'specsync_test', 'specsync_migration_test')]
    [string]$Database = 'specsync'
)

$projectRoot = Split-Path -Parent $PSScriptRoot
$localRoot = Join-Path $projectRoot '.local'

function Get-LocalSecret($Name) {
    $path = Join-Path $localRoot $Name
    if (!(Test-Path -LiteralPath $path -PathType Leaf)) {
        throw 'Run infrastructure/Start-LocalPostgres.ps1 to provision local development credentials.'
    }
    return [IO.File]::ReadAllText($path).Trim()
}

$password = Get-LocalSecret "$Database-password"
$testPassword = Get-LocalSecret 'specsync_test-password'
$env:DATABASE_URL = "postgresql+psycopg://${Database}:${password}@127.0.0.1:55432/$Database"
$env:SPECSYNC_TEST_DATABASE_URL = "postgresql+psycopg://specsync_test:${testPassword}@127.0.0.1:55432/specsync_test"
$env:SPECSYNC_POSTGRES_PASSWORD = Get-LocalSecret 'specsync-password'
$env:SPECSYNC_POSTGRES_ADMIN_PASSWORD = Get-LocalSecret 'postgres-password'
$env:SPECSYNC_JWT_SECRET = Get-LocalSecret 'jwt-secret'
$storageName = if ($Database -eq 'specsync') { 'source-files' } else { "source-files-$Database" }
$env:SPECSYNC_STORAGE_DIR = Join-Path $localRoot $storageName
$env:UV_CACHE_DIR = Join-Path $localRoot 'uv-cache'
$env:UV_PYTHON_INSTALL_DIR = Join-Path $localRoot 'python'
$env:UV_PYTHON_BIN_DIR = Join-Path $localRoot 'bin'
$env:UV_PROJECT_ENVIRONMENT = Join-Path $projectRoot '.venv'
$env:RUFF_CACHE_DIR = Join-Path $localRoot 'ruff-cache'
$env:TEMP = Join-Path $localRoot 'temp'
$env:TMP = $env:TEMP
New-Item -ItemType Directory -Path $env:TEMP,$env:SPECSYNC_STORAGE_DIR -Force | Out-Null
