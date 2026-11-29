[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateSet('MainlandAlibaba', 'OverseasOpenAI')]
    [string]$Profile,
    [ValidatePattern('\A[a-z0-9][a-z0-9-]{0,62}\z')]
    [string]$Region,
    [ValidatePattern('\A[a-zA-Z0-9_.@:/-]{1,96}\z')]
    [string]$Model,
    [string]$Endpoint,
    [ValidateRange(0, 1000)]
    [decimal]$InputUsdPerMillion,
    [ValidateRange(0, 1000)]
    [decimal]$OutputUsdPerMillion,
    [System.Security.SecureString]$ApiKey,
    [switch]$RememberKey
)

$settings = switch ($Profile) {
    'MainlandAlibaba' {
        @{
            Provider = 'chat'
            HostPattern = '\A(?:dashscope\.aliyuncs\.com|[a-z0-9-]+\.cn-beijing\.maas\.aliyuncs\.com)\z'
            RequestPath = '/compatible-mode/v1/chat/completions'
            KeyVariable = 'DASHSCOPE_API_KEY'
            Region = 'cn-beijing'
            Model = 'qwen-plus-2025-04-28'
            Endpoint = 'https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions'
            InputUsdPerMillion = [decimal]0.115
            OutputUsdPerMillion = [decimal]0.287
        }
    }
    'OverseasOpenAI' {
        @{
            Provider = 'responses'
            HostPattern = '\A(?:[a-z0-9-]+\.)?api\.openai\.com\z'
            RequestPath = '/v1/responses'
            KeyVariable = 'OPENAI_API_KEY'
            Region = 'overseas-global'
            Model = 'gpt-5.4-mini'
            Endpoint = 'https://api.openai.com/v1/responses'
            InputUsdPerMillion = [decimal]0.75
            OutputUsdPerMillion = [decimal]4.50
        }
    }
}

if (!$PSBoundParameters.ContainsKey('Region')) { $Region = $settings.Region }
if (!$PSBoundParameters.ContainsKey('Model')) { $Model = $settings.Model }
if (!$PSBoundParameters.ContainsKey('Endpoint')) { $Endpoint = $settings.Endpoint }
if (!$PSBoundParameters.ContainsKey('InputUsdPerMillion')) { $InputUsdPerMillion = $settings.InputUsdPerMillion }
if (!$PSBoundParameters.ContainsKey('OutputUsdPerMillion')) { $OutputUsdPerMillion = $settings.OutputUsdPerMillion }

$requestUri = $null
if ((![uri]::TryCreate($Endpoint, [UriKind]::Absolute, [ref]$requestUri)) -or
    $requestUri.Scheme -ne 'https' -or !$requestUri.IsDefaultPort -or
    $requestUri.Host -notmatch $settings.HostPattern -or $requestUri.AbsolutePath -cne $settings.RequestPath -or
    $requestUri.UserInfo -or $requestUri.Query -or $requestUri.Fragment -or $requestUri.OriginalString -match '\s') {
    throw "Enter the full HTTPS request URL for $Profile using its documented provider host and route."
}

$windowsKeyStore = [Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT
if ($RememberKey -and !$windowsKeyStore) {
    throw 'Saving a model key requires Windows. Use a provider environment variable on this system.'
}
$keyDirectory = Join-Path (Split-Path -Parent $PSScriptRoot) '.local\agent-keys'
$keyPath = Join-Path $keyDirectory "$Profile.dpapi"
$keyValue = $null
$loadedSavedKey = $false
try {
    if ($null -ne $ApiKey) {
        $keyValue = [System.Net.NetworkCredential]::new('', $ApiKey).Password
    } else {
        $keyValue = [Environment]::GetEnvironmentVariable($settings.KeyVariable, 'Process')
        if ([string]::IsNullOrWhiteSpace($keyValue) -and $windowsKeyStore -and [IO.File]::Exists($keyPath)) {
            $savedKey = $null
            try {
                $savedKey = ConvertTo-SecureString -String ([IO.File]::ReadAllText($keyPath).Trim()) -ErrorAction Stop
                $keyValue = [System.Net.NetworkCredential]::new('', $savedKey).Password
                $loadedSavedKey = $true
            } catch {
                throw "Windows could not open the saved $Profile API key. Supply a replacement with -ApiKey and -RememberKey, or load a fresh $($settings.KeyVariable) in this terminal."
            } finally {
                if ($null -ne $savedKey) { $savedKey.Dispose() }
            }
        }
        if ([string]::IsNullOrWhiteSpace($keyValue)) {
            $hiddenKey = Read-Host -Prompt "Enter the $Profile API key" -AsSecureString
            try {
                $keyValue = [System.Net.NetworkCredential]::new('', $hiddenKey).Password
            } finally {
                if ($null -ne $hiddenKey) { $hiddenKey.Dispose() }
            }
        }
    }
    if ($keyValue -cnotmatch '\A[\x21-\x7E]+\z') {
        throw 'Provide a nonempty API key without whitespace.'
    }
    if ($RememberKey -and !$loadedSavedKey) {
        $secret = ConvertTo-SecureString -String $keyValue -AsPlainText -Force
        try {
            $protectedKey = ConvertFrom-SecureString -SecureString $secret -ErrorAction Stop
        } finally {
            $secret.Dispose()
        }
        [void][IO.Directory]::CreateDirectory($keyDirectory)
        $stagedPath = Join-Path $keyDirectory ("$Profile-" + [guid]::NewGuid().ToString('N') + '.tmp')
        try {
            [IO.File]::WriteAllText($stagedPath, $protectedKey)
            if ([IO.File]::Exists($keyPath)) {
                [IO.File]::Replace($stagedPath, $keyPath, [NullString]::Value)
            } else {
                [IO.File]::Move($stagedPath, $keyPath)
            }
        } finally {
            Remove-Item -LiteralPath $stagedPath -ErrorAction SilentlyContinue
        }
        Write-Host "Saved the $Profile API key with Windows user encryption."
    }

    $env:SPECSYNC_AGENT_PROVIDER = $settings.Provider
    $env:SPECSYNC_AGENT_REGION = $Region
    $env:SPECSYNC_AGENT_MODEL = $Model
    $env:SPECSYNC_AGENT_ENDPOINT = $requestUri.AbsoluteUri
    $env:SPECSYNC_AGENT_API_KEY = $keyValue
    $env:SPECSYNC_AGENT_INPUT_USD_PER_MILLION = $InputUsdPerMillion.ToString([CultureInfo]::InvariantCulture)
    $env:SPECSYNC_AGENT_OUTPUT_USD_PER_MILLION = $OutputUsdPerMillion.ToString([CultureInfo]::InvariantCulture)
    $env:SPECSYNC_AGENT_TOOL_CALLING = '0'
} finally {
    $keyValue = $null
}

Write-Host "Loaded $Profile for this PowerShell process and any workers started from it."
