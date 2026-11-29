[CmdletBinding(DefaultParameterSetName = 'SingleProvider')]
param(
    [Parameter(Mandatory)]
    [ValidateSet('MainlandAlibaba', 'OverseasOpenAI')]
    [string]$Profile,
    [Parameter(ParameterSetName = 'SingleProvider')]
    [string]$Region,
    [Parameter(ParameterSetName = 'SingleProvider')]
    [string]$Model,
    [string]$Endpoint,
    [Parameter(ParameterSetName = 'SingleProvider')]
    [ValidateRange(0, 1000)]
    [decimal]$InputUsdPerMillion,
    [Parameter(ParameterSetName = 'SingleProvider')]
    [ValidateRange(0, 1000)]
    [decimal]$OutputUsdPerMillion,
    [System.Security.SecureString]$ApiKey,
    [Parameter(Mandatory, ParameterSetName = 'Failover')]
    [switch]$ExerciseFailover,
    [Parameter(ParameterSetName = 'Failover')]
    [string]$FallbackEndpoint,
    [Parameter(ParameterSetName = 'Failover')]
    [System.Security.SecureString]$FallbackApiKey,
    [switch]$RememberKeys
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$localRoot = Join-Path $repo '.local'
$profileScript = Join-Path $PSScriptRoot 'Set-AgentModelProfile.ps1'
$failoverScript = Join-Path $PSScriptRoot 'Set-AgentNetworkFailover.ps1'
$benchmarkSetup = Join-Path $repo 'benchmarks\Use-NativeBenchmark.ps1'

function Get-AcceptanceExecutable($Name, $Fallback) {
    $command = Get-Command -Name $Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $command) { return $command.Source }
    if (Test-Path -LiteralPath $Fallback -PathType Leaf) { return $Fallback }
    throw "$Name was not found. Install it or add it to PATH before running acceptance."
}

$uvCommand = Get-AcceptanceExecutable 'uv' (Join-Path $env:USERPROFILE '.local\bin\uv.exe')
$psqlCommand = Get-AcceptanceExecutable 'psql' (Join-Path $env:ProgramFiles 'PostgreSQL\17\bin\psql.exe')

$settings = switch ($Profile) {
    'MainlandAlibaba' {
        @{
            Label = 'cn'
            Language = 'zh'
        }
    }
    'OverseasOpenAI' {
        @{
            Label = 'global'
            Language = 'en'
        }
    }
}

$modelArgs = @{ Profile = $Profile; RememberKey = $RememberKeys }
foreach ($name in @('Region', 'Model', 'Endpoint', 'InputUsdPerMillion', 'OutputUsdPerMillion')) {
    if ($PSBoundParameters.ContainsKey($name)) {
        $modelArgs[$name] = $PSBoundParameters[$name]
    }
}
if ($null -ne $ApiKey) { $modelArgs.ApiKey = $ApiKey }

$runType = if ($ExerciseFailover) { 'failover' } else { 'live' }
$runId = "$(Get-Date -Format 'yyyyMMddHHmmss')_$([guid]::NewGuid().ToString('N').Substring(0, 8))"
$runLabel = "$runType-$($settings.Label)-$runId"
$benchmarkDb = "specsync_benchmark_${runType}_$($settings.Label)_$runId"
$reportPath = Join-Path $repo ".local\benchmarks\$runLabel\result.json"
$uvEnvironment = @{
    UV_CACHE_DIR = Join-Path $localRoot 'uv-cache'
    UV_PYTHON_INSTALL_DIR = Join-Path $localRoot 'python'
    UV_PYTHON_BIN_DIR = Join-Path $localRoot 'bin'
    UV_PROJECT_ENVIRONMENT = Join-Path $repo '.venv'
}
$temporaryVariables = @(
    'SPECSYNC_AGENT_PROVIDER', 'SPECSYNC_AGENT_REGION', 'SPECSYNC_AGENT_MODEL',
    'SPECSYNC_AGENT_ENDPOINT', 'SPECSYNC_AGENT_API_KEY', 'SPECSYNC_AGENT_TOOL_CALLING',
    'SPECSYNC_AGENT_INPUT_USD_PER_MILLION', 'SPECSYNC_AGENT_OUTPUT_USD_PER_MILLION',
    'SPECSYNC_BENCHMARK_DATABASE_URL', 'SPECSYNC_AGENT_AUTO_FAILOVER'
) + @($uvEnvironment.Keys)
if ($ExerciseFailover) {
    $temporaryVariables += @(
        'SPECSYNC_AGENT_FALLBACK_PROVIDER', 'SPECSYNC_AGENT_FALLBACK_REGION', 'SPECSYNC_AGENT_FALLBACK_MODEL',
        'SPECSYNC_AGENT_FALLBACK_ENDPOINT', 'SPECSYNC_AGENT_FALLBACK_API_KEY', 'SPECSYNC_AGENT_FALLBACK_TOOL_CALLING',
        'SPECSYNC_AGENT_FALLBACK_INPUT_USD_PER_MILLION', 'SPECSYNC_AGENT_FALLBACK_OUTPUT_USD_PER_MILLION',
        'SPECSYNC_AGENT_FALLBACK_VERIFIED'
    )
}
$savedEnvironment = @{}
foreach ($name in $temporaryVariables) {
    $savedEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}

try {
    $acceptanceOptions = @()
    if ($ExerciseFailover) {
        $pairArgs = @{ PrimaryProfile = $Profile; AllowCrossRegionCatalog = $true; RememberKeys = $RememberKeys }
        $primary = if ($Profile -eq 'MainlandAlibaba') { 'Mainland' } else { 'Overseas' }
        $fallback = if ($Profile -eq 'MainlandAlibaba') { 'Overseas' } else { 'Mainland' }
        if ($PSBoundParameters.ContainsKey('Endpoint')) { $pairArgs["${primary}Endpoint"] = $Endpoint }
        if ($PSBoundParameters.ContainsKey('FallbackEndpoint')) { $pairArgs["${fallback}Endpoint"] = $FallbackEndpoint }
        if ($null -ne $ApiKey) { $pairArgs["${primary}ApiKey"] = $ApiKey }
        if ($null -ne $FallbackApiKey) { $pairArgs["${fallback}ApiKey"] = $FallbackApiKey }
        & $failoverScript @pairArgs
        $acceptanceOptions += '--exercise-failover'
    } else {
        & $profileScript @modelArgs
        $env:SPECSYNC_AGENT_AUTO_FAILOVER = 'disabled'
    }
    . $benchmarkSetup -Database $benchmarkDb -Psql $psqlCommand
    foreach ($name in $uvEnvironment.Keys) {
        Set-Item -LiteralPath "Env:$name" -Value $uvEnvironment[$name]
    }

    $probe = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    try {
        $probe.Start()
        $loopbackPort = $probe.LocalEndpoint.Port
    } finally {
        $probe.Stop()
    }

    Push-Location -LiteralPath $repo
    try {
        & $uvCommand run --locked python benchmarks/live_model_acceptance.py `
            --label $runLabel --port $loopbackPort --timeout 90 --language $settings.Language @acceptanceOptions
        if ($LASTEXITCODE -ne 0) {
            throw "Acceptance did not pass. Check the run output and report at $reportPath if available."
        }
    } finally {
        Pop-Location
    }
} finally {
    foreach ($name in $temporaryVariables) {
        if ($null -eq $savedEnvironment[$name]) {
            Remove-Item -LiteralPath "Env:$name" -ErrorAction SilentlyContinue
        } else {
            Set-Item -LiteralPath "Env:$name" -Value $savedEnvironment[$name]
        }
    }
}
