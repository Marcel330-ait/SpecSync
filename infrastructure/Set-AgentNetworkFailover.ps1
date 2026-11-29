[CmdletBinding()]
param(
    [ValidateSet('MainlandAlibaba', 'OverseasOpenAI')]
    [string]$PrimaryProfile = 'MainlandAlibaba',
    [switch]$AllowCrossRegionCatalog,
    [string]$MainlandEndpoint,
    [string]$OverseasEndpoint,
    [System.Security.SecureString]$MainlandApiKey,
    [System.Security.SecureString]$OverseasApiKey,
    [switch]$RememberKeys
)

$ErrorActionPreference = 'Stop'
if (!$AllowCrossRegionCatalog) {
    throw 'Use -AllowCrossRegionCatalog when this deployment permits catalog requests to reach both configured regions.'
}

$profileScript = Join-Path $PSScriptRoot 'Set-AgentModelProfile.ps1'
$fields = @('PROVIDER', 'REGION', 'ENDPOINT', 'MODEL', 'API_KEY', 'INPUT_USD_PER_MILLION', 'OUTPUT_USD_PER_MILLION', 'TOOL_CALLING')
$profileArguments = @{
    MainlandAlibaba = @{ Profile = 'MainlandAlibaba'; RememberKey = $RememberKeys }
    OverseasOpenAI = @{ Profile = 'OverseasOpenAI'; RememberKey = $RememberKeys }
}
if ($PSBoundParameters.ContainsKey('MainlandEndpoint')) { $profileArguments.MainlandAlibaba.Endpoint = $MainlandEndpoint }
if ($PSBoundParameters.ContainsKey('OverseasEndpoint')) { $profileArguments.OverseasOpenAI.Endpoint = $OverseasEndpoint }
if ($null -ne $MainlandApiKey) { $profileArguments.MainlandAlibaba.ApiKey = $MainlandApiKey }
if ($null -ne $OverseasApiKey) { $profileArguments.OverseasOpenAI.ApiKey = $OverseasApiKey }

$original = @{}
$newProfiles = @{}
foreach ($field in $fields) {
    $original[$field] = [Environment]::GetEnvironmentVariable("SPECSYNC_AGENT_$field", 'Process')
}

try {
    foreach ($profile in @('MainlandAlibaba', 'OverseasOpenAI')) {
        $profileArgs = $profileArguments[$profile]
        & $profileScript @profileArgs
        $values = @{}
        foreach ($field in $fields) {
            $values[$field] = [Environment]::GetEnvironmentVariable("SPECSYNC_AGENT_$field", 'Process')
        }
        $newProfiles[$profile] = $values
    }
} finally {
    foreach ($field in $fields) {
        [Environment]::SetEnvironmentVariable("SPECSYNC_AGENT_$field", $original[$field], 'Process')
    }
}

$fallbackProfile = if ($PrimaryProfile -eq 'MainlandAlibaba') { 'OverseasOpenAI' } else { 'MainlandAlibaba' }
foreach ($field in $fields) {
    [Environment]::SetEnvironmentVariable("SPECSYNC_AGENT_$field", $newProfiles[$PrimaryProfile][$field], 'Process')
    [Environment]::SetEnvironmentVariable("SPECSYNC_AGENT_FALLBACK_$field", $newProfiles[$fallbackProfile][$field], 'Process')
}
$env:SPECSYNC_AGENT_FALLBACK_VERIFIED = '1'
$env:SPECSYNC_AGENT_AUTO_FAILOVER = 'catalog_cross_region'

Write-Host "Catalog model routing is configured for this PowerShell process. Primary $PrimaryProfile, fallback $fallbackProfile."
