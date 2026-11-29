param(
    [string]$Manifest,
    [string]$SourceRoot
)

$ErrorActionPreference = 'Stop'
if ([bool]$Manifest -ne [bool]$SourceRoot) {
    throw 'Pass both -Manifest and -SourceRoot for an authorized evaluation.'
}
$projectRoot = Split-Path -Parent $PSScriptRoot
$arguments = @()
if ($Manifest) {
    $manifestFile = Resolve-Path -LiteralPath $Manifest
    $sourceDirectory = Resolve-Path -LiteralPath $SourceRoot
    $arguments += '--manifest', $manifestFile.Path, '--source-root', $sourceDirectory.Path
} else {
    $arguments += '--corpus', 'pilot'
}

. (Join-Path $PSScriptRoot 'Set-LocalEnvironment.ps1')
. (Join-Path $projectRoot 'benchmarks\Use-NativeBenchmark.ps1') -Database specsync_benchmark_m2_pilot_eval
$env:SPECSYNC_EVAL_DATABASE_URL = $env:SPECSYNC_BENCHMARK_DATABASE_URL
$env:SPECSYNC_VISION_PROVIDER = 'tesseract'
$env:SPECSYNC_TESSERACT_COMMAND_JSON = '["wsl.exe","-d","SpecSync-Docker","--","/usr/bin/tesseract"]'
$env:SPECSYNC_TESSERACT_LANG = 'eng+chi_sim'
$label = (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [guid]::NewGuid().ToString('N').Substring(0, 8)
$output = Join-Path $projectRoot ".local\m2-pilot\evaluations\$label"

Push-Location -LiteralPath $projectRoot
try {
    uv run --locked python benchmarks/apparel_eval.py --output $output @arguments
    if ($LASTEXITCODE -ne 0) { throw 'The M2 evaluation did not complete.' }
} finally {
    Pop-Location
}
Write-Output "M2 evaluation report: $output\results.json"
