param(
    [ValidatePattern('^specsync_benchmark(?:_[a-z0-9_]+)?$')]
    [ValidateLength(17, 63)]
    [string]$Database = 'specsync_benchmark',
    [string]$Psql = 'psql',
    [int]$Port = 55432
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$local = Join-Path $projectRoot '.local'
$adminSecret = Join-Path $local 'postgres-password'
$dbSecret = Join-Path $local "$Database-password"
if (!(Test-Path -LiteralPath $adminSecret -PathType Leaf)) {
    throw 'Start the SpecSync native PostgreSQL cluster before provisioning a benchmark database.'
}

$previousAdminPassword = $env:PGPASSWORD
$previousBenchPassword = $env:SPECSYNC_BENCHMARK_PASSWORD
$connection = @('-X', '-v', 'ON_ERROR_STOP=1', '-h', '127.0.0.1', '-p', "$Port", '-U', 'postgres', '-d', 'postgres')
try {
    $env:PGPASSWORD = [IO.File]::ReadAllText($adminSecret).Trim()
    $serverDirectory = & $Psql @connection -At -c 'SHOW data_directory'
    if ($LASTEXITCODE -ne 0) {
        throw 'The local PostgreSQL connection failed. Check that the SpecSync cluster is accepting connections.'
    }
    if ([IO.Path]::GetFullPath($serverDirectory) -ne (Join-Path $local 'postgres')) {
        throw 'The selected PostgreSQL instance does not belong to the SpecSync project.'
    }
    if (!(Test-Path -LiteralPath $dbSecret -PathType Leaf)) {
        $randomBytes = [byte[]]::new(24)
        $generator = [Security.Cryptography.RandomNumberGenerator]::Create()
        try {
            $generator.GetBytes($randomBytes)
        } finally {
            $generator.Dispose()
        }
        $password = [BitConverter]::ToString($randomBytes).Replace('-', '').ToLowerInvariant()
        [IO.File]::WriteAllText($dbSecret, $password)
    }
    $env:SPECSYNC_BENCHMARK_PASSWORD = [IO.File]::ReadAllText($dbSecret).Trim()
    $setup = @"
\getenv role_password SPECSYNC_BENCHMARK_PASSWORD
SELECT format('CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD %L', :'identifier', :'role_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'identifier')
\gexec
SELECT format('CREATE DATABASE %I OWNER %I', :'identifier', :'identifier')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'identifier')
\gexec
SELECT format('REVOKE CONNECT ON DATABASE %I FROM PUBLIC', :'identifier')
\gexec
"@
    $setup | & $Psql @connection -q -v "identifier=$Database"
    if ($LASTEXITCODE -ne 0) { throw "Could not provision $Database." }

    $env:SPECSYNC_BENCHMARK_DATABASE_URL = "postgresql+psycopg://$($Database):$($env:SPECSYNC_BENCHMARK_PASSWORD)@127.0.0.1:$Port/$Database"
} finally {
    $env:PGPASSWORD = $previousAdminPassword
    $env:SPECSYNC_BENCHMARK_PASSWORD = $previousBenchPassword
}
