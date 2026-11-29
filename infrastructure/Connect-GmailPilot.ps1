[CmdletBinding(DefaultParameterSetName = 'Connect')]
param(
    [Parameter(Mandatory, ParameterSetName = 'Connect')]
    [string]$ClientFile,
    [Parameter(Mandatory, ParameterSetName = 'Disconnect')]
    [switch]$Disconnect
)

$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$local = Join-Path $project '.local'
$pilot = Join-Path $local 'enterprise-pilot'
$gmail = Join-Path $pilot 'gmail'
$command = @('run', '--locked', 'python', '-m', 'specsync.agents.gmail_client', '--directory', $gmail)
if ($Disconnect) {
    $command += '--disconnect'
} else {
    if (!(Test-Path -LiteralPath (Join-Path $pilot 'workspace.json') -PathType Leaf)) {
        throw 'Start the signed-in enterprise pilot before connecting Gmail.'
    }
    if (!(Test-Path -LiteralPath $ClientFile -PathType Leaf)) {
        throw 'Choose the downloaded Google Desktop OAuth client JSON file.'
    }
    $command += @('--client-file', (Resolve-Path -LiteralPath $ClientFile).Path)
}

$cacheNames = @('UV_CACHE_DIR', 'UV_PYTHON_INSTALL_DIR', 'TEMP', 'TMP')
$previous = @{}
foreach ($name in $cacheNames) { $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process') }
Push-Location -LiteralPath $project
try {
    $env:UV_CACHE_DIR = Join-Path $local 'uv-cache'
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $local 'python'
    $env:TEMP = Join-Path $local 'temp'
    $env:TMP = $env:TEMP
    New-Item -ItemType Directory -Path $env:TEMP -Force | Out-Null
    uv @command
    if ($LASTEXITCODE -ne 0) { throw 'Gmail pilot setup did not complete.' }
} finally {
    Pop-Location
    foreach ($name in $cacheNames) { [Environment]::SetEnvironmentVariable($name, $previous[$name], 'Process') }
}
