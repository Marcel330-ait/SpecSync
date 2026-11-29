$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $PSScriptRoot
$localRoot = Join-Path $projectRoot '.local'
$dataDirectory = Join-Path $localRoot 'postgres'
$logFile = Join-Path $localRoot 'postgres.log'
$adminPasswordFile = Join-Path $localRoot 'postgres-password'
$port = 55432
$pgCtl = (Get-Command pg_ctl -CommandType Application -ErrorAction Stop).Source
$postgresBin = Split-Path -Parent $pgCtl
$psql = Join-Path $postgresBin 'psql.exe'

function Read-OrCreateSecret($Path, $ByteCount) {
    if (!(Test-Path -LiteralPath $Path -PathType Leaf)) {
        $bytes = New-Object byte[] $ByteCount
        $random = [Security.Cryptography.RandomNumberGenerator]::Create()
        try { $random.GetBytes($bytes) } finally { $random.Dispose() }
        $secret = [BitConverter]::ToString($bytes).Replace('-', '').ToLowerInvariant()
        [IO.File]::WriteAllText($Path, $secret + [Environment]::NewLine)
    }
    return [IO.File]::ReadAllText($Path).Trim()
}

New-Item -ItemType Directory -Path $localRoot -Force | Out-Null
$localDirectory = [IO.DirectoryInfo]::new($localRoot)
$permissions = [IO.FileSystemAclExtensions]::GetAccessControl(
    $localDirectory, [Security.AccessControl.AccessControlSections]::Access
)
$permissions.SetAccessRuleProtection($true, $false)
foreach ($rule in $permissions.Access) { $permissions.RemoveAccessRuleAll($rule) }
$developer = [Security.Principal.WindowsIdentity]::GetCurrent().User
$system = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')
$administrators = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
foreach ($identity in $developer, $system, $administrators) {
    $rule = [Security.AccessControl.FileSystemAccessRule]::new(
        $identity, 'FullControl', 'ContainerInherit, ObjectInherit', 'None', 'Allow'
    )
    $permissions.AddAccessRule($rule)
}
[IO.FileSystemAclExtensions]::SetAccessControl($localDirectory, $permissions)
$initialized = Test-Path -LiteralPath (Join-Path $dataDirectory 'PG_VERSION') -PathType Leaf
if ($initialized -and !(Test-Path -LiteralPath $adminPasswordFile -PathType Leaf)) {
    throw 'The existing SpecSync cluster needs its .local/postgres-password file.'
}
$adminPassword = Read-OrCreateSecret $adminPasswordFile 24
if (!$initialized) {
    & (Join-Path $postgresBin 'initdb.exe') -D $dataDirectory -U postgres --auth=scram-sha-256 --pwfile=$adminPasswordFile --encoding=UTF8 --locale=C
    if ($LASTEXITCODE -ne 0) { throw 'Could not initialize the SpecSync development cluster.' }
}

& $pgCtl -D $dataDirectory status | Out-Null
if ($LASTEXITCODE -ne 0) {
    & $pgCtl -D $dataDirectory -l $logFile -o "-h 127.0.0.1 -p $port" -w -t 180 start
    if ($LASTEXITCODE -ne 0) { throw "Could not start the SpecSync development cluster. See $logFile." }
}

$connection = @('-X', '-v', 'ON_ERROR_STOP=1', '-h', '127.0.0.1', '-p', "$port", '-U', 'postgres', '-d', 'postgres')
$previousAdminPassword = $env:PGPASSWORD
$previousRolePassword = $env:SPECSYNC_DB_ROLE_PASSWORD
try {
    $env:PGPASSWORD = $adminPassword
    $databasePath = & $psql @connection -At -c 'SHOW data_directory'
    if ($LASTEXITCODE -ne 0 -or [IO.Path]::GetFullPath($databasePath) -ne $dataDirectory) {
        throw 'PostgreSQL on port 55432 is not the SpecSync development cluster.'
    }
    foreach ($role in 'specsync', 'specsync_test', 'specsync_migration_test') {
        $env:SPECSYNC_DB_ROLE_PASSWORD = Read-OrCreateSecret (Join-Path $localRoot "$role-password") 24
        $setup = @"
\getenv role_password SPECSYNC_DB_ROLE_PASSWORD
SELECT format('CREATE ROLE %I LOGIN', :'role_name')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'role_name')
\gexec
SELECT format('ALTER ROLE %I PASSWORD %L', :'role_name', :'role_password')
\gexec
SELECT format('CREATE DATABASE %I OWNER %I', :'role_name', :'role_name')
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'role_name')
\gexec
SELECT format('REVOKE CONNECT ON DATABASE %I FROM PUBLIC', :'role_name')
\gexec
"@
        $setup | & $psql @connection -q -v "role_name=$role"
        if ($LASTEXITCODE -ne 0) { throw "Could not provision the $role development database." }
    }
} finally {
    $env:PGPASSWORD = $previousAdminPassword
    $env:SPECSYNC_DB_ROLE_PASSWORD = $previousRolePassword
}

$null = Read-OrCreateSecret (Join-Path $localRoot 'jwt-secret') 32
Write-Output "SpecSync development PostgreSQL is ready on 127.0.0.1:$port."
