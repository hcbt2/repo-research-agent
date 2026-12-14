[CmdletBinding(DefaultParameterSetName = 'Run')]
param(
    [Parameter(Mandatory, ParameterSetName = 'Configure')]
    [switch]$Configure,
    [Parameter(ParameterSetName = 'Configure')]
    [switch]$Replace,
    [Parameter(Mandatory, ParameterSetName = 'Probe')]
    [switch]$Probe,
    [Parameter(Mandatory, ParameterSetName = 'CacheCheck')]
    [switch]$CacheCheck,
    [Parameter(Mandatory, ParameterSetName = 'ExternalDsh')]
    [switch]$ExternalDsh,
    [Parameter(ParameterSetName = 'ExternalDsh')]
    [switch]$Benchmark,
    [Parameter(Mandatory, ParameterSetName = 'Batch')]
    [string]$Job,
    [Parameter(Mandatory, ParameterSetName = 'Batch')]
    [string[]]$Cases,
    [Parameter(Mandatory, ParameterSetName = 'Batch')]
    [string]$GoldDir,
    [Parameter(ParameterSetName = 'Batch')]
    [Parameter(ParameterSetName = 'CrossVersion')]
    [int]$Seed = 42,
    [Parameter(Mandatory, ParameterSetName = 'CrossVersion')]
    [string]$CrossVersionJob,
    [Parameter(Mandatory, ParameterSetName = 'CrossVersion')]
    [string]$Corpus,
    [Parameter(ParameterSetName = 'CrossVersion')]
    [string]$Plan,
    [Parameter(ParameterSetName = 'CrossVersion')]
    [switch]$CalibratedPrior,
    [Parameter(Mandatory, ParameterSetName = 'Run')]
    [string]$Case,
    [Parameter(ParameterSetName = 'Run')]
    [string]$Gold,
    [Parameter(ParameterSetName = 'Run')]
    [ValidateSet('raw_capped', 'offload_only', 'offload_reset', 'incremental', 'full_research')]
    [string]$Variant = 'offload_reset',
    [Parameter(ParameterSetName = 'Run')]
    [string]$BaselineRunId
)

$ErrorActionPreference = 'Stop'
$project = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$directory = Join-Path $project '.data\eval-secrets'
$credential = Join-Path $directory 'API_KEY.dpapi'

if ($Configure) {
    if ((Test-Path -LiteralPath $credential) -and -not $Replace) {
        throw 'A local encrypted credential already exists. Use -Replace to rotate it.'
    }
    $secret = Read-Host 'New evaluation API key' -AsSecureString
    try {
        if ($secret.Length -eq 0) { throw 'No API key was entered.' }
        New-Item -ItemType Directory -Path $directory -Force | Out-Null
        $encrypted = ConvertFrom-SecureString -SecureString $secret
        Set-Content -LiteralPath $credential -Value $encrypted -Encoding Ascii -NoNewline
        Write-Information 'Saved the encrypted credential for this Windows user.' -InformationAction Continue
    } finally {
        $secret.Dispose()
    }
    exit 0
}

if (-not (Test-Path -LiteralPath $credential -PathType Leaf)) {
    throw 'No local encrypted credential. Run Invoke-Eval.ps1 -Configure in a local PowerShell terminal.'
}

if ($Probe) {
    $evalArgs = @('-m', 'repo_research', 'eval', 'probe')
} elseif ($CacheCheck) {
    $evalArgs = @((Join-Path $PSScriptRoot 'run_cache_check.py'))
} elseif ($ExternalDsh) {
    $evalArgs = @((Join-Path $PSScriptRoot 'run_external_eval.py'), 'dsh', 'holdout-pressure-v1', '--live-deepseek', '--dsh-host-user')
    if ($Benchmark) { $evalArgs += '--dsh-benchmark' }
} elseif ($CrossVersionJob) {
    $evalArgs = @((Join-Path $PSScriptRoot 'run_cross_version.py'), $CrossVersionJob,
        '--corpus', (Resolve-Path -LiteralPath $Corpus).Path, '--seed', [string]$Seed)
    if ($Plan) { $evalArgs += @('--plan', (Resolve-Path -LiteralPath $Plan).Path) }
    if ($CalibratedPrior) { $evalArgs += '--calibrated-prior' }
} elseif ($Job) {
    $casePaths = @($Cases | ForEach-Object { (Resolve-Path -LiteralPath $_).Path })
    $evalArgs = @('-m', 'repo_research', 'eval', 'batch', $Job, (Resolve-Path -LiteralPath $GoldDir).Path)
    $evalArgs += $casePaths + @('--seed', [string]$Seed)
} else {
    $casePath = (Resolve-Path -LiteralPath $Case).Path
    $evalArgs = @('-m', 'repo_research', 'eval', 'run', $casePath, '--variant', $Variant)
    if ($Gold) { $evalArgs += @('--gold', (Resolve-Path -LiteralPath $Gold).Path) }
    if ($BaselineRunId) { $evalArgs += @('--baseline-run-id', $BaselineRunId) }
}
$credentialVariable = if ($ExternalDsh) { 'EVAL_UPSTREAM_CREDENTIAL' } else { 'API_KEY' }
$previousApiKey = [Environment]::GetEnvironmentVariable($credentialVariable, 'Process')
$previousPythonPath = [Environment]::GetEnvironmentVariable('PYTHONPATH', 'Process')
$secret = Get-Content -LiteralPath $credential -Raw | ConvertTo-SecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secret)
try {
    $plaintext = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    [Environment]::SetEnvironmentVariable($credentialVariable, $plaintext, 'Process')
    [Environment]::SetEnvironmentVariable('PYTHONPATH', (Join-Path $project 'src'), 'Process')
    Push-Location -LiteralPath $project
    try {
        & (Join-Path $project '.venv\Scripts\python.exe') @evalArgs
        $result = $LASTEXITCODE
    } finally {
        Pop-Location
    }
} finally {
    [Environment]::SetEnvironmentVariable($credentialVariable, $previousApiKey, 'Process')
    [Environment]::SetEnvironmentVariable('PYTHONPATH', $previousPythonPath, 'Process')
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    $secret.Dispose()
}
exit $result
