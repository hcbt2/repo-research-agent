[CmdletBinding()]
param(
    [ValidateSet('dsh')]
    [string]$Client = 'dsh',
    [switch]$ThenLiveDeepSeek,
    [ValidatePattern('^[0-9.]+-(alpha|rc)\.[0-9]+$')]
    [string]$DshCandidate,
    [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_-]{0,99}$')]
    [string]$Workspace = 'holdout-pressure-v1'
)

$ErrorActionPreference = 'Stop'
$project = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$env:PYTHONPATH = Join-Path $project 'src'
$python = Join-Path $project '.venv\Scripts\python.exe'
$runner = Join-Path $PSScriptRoot 'run_external_eval.py'
$artifactDirectory = Join-Path $project '.data\eval-artifacts'
New-Item -ItemType Directory -Path $artifactDirectory -Force | Out-Null
$arguments = @(('"' + $runner + '"'), $Client, $Workspace)
$label = $Client
if ($DshCandidate) {
    $arguments += @('--dsh-candidate', $DshCandidate)
    $label = "dsh-$DshCandidate"
}
if ($Workspace -ne 'holdout-pressure-v1') { $label = "$label-$Workspace" }
$log = Join-Path $artifactDirectory "$label-isolation-smoke.log"
$process = Start-Process -FilePath $python -WorkingDirectory $project -WindowStyle Hidden `
    -ArgumentList $arguments `
    -RedirectStandardOutput $log -RedirectStandardError "$log.stderr" -Wait -PassThru
$failed = $process.ExitCode -ne 0
if ($ThenLiveDeepSeek -and -not $DshCandidate -and -not $failed) {
    $entry = Join-Path $PSScriptRoot 'Invoke-Eval.ps1'
    $liveLog = Join-Path $artifactDirectory 'dsh-live-protocol-smoke.log'
    $live = Start-Process -FilePath powershell.exe -WorkingDirectory $project -WindowStyle Hidden `
        -ArgumentList @('-NoProfile', '-File', ('"' + $entry + '"'), '-ExternalDsh') `
        -RedirectStandardOutput $liveLog -RedirectStandardError "$liveLog.stderr" -Wait -PassThru
    $failed = $live.ExitCode -ne 0
}
exit [int]$failed
