[CmdletBinding()]
param(
    [ValidateRange(30, 3600)]
    [int]$TimeoutSeconds = 300,
    [string[]]$Tasks = @(),
    [ValidateSet('pilot', 'transfer')]
    [string]$Suite = 'pilot',
    [ValidateRange(1, 10)]
    [int]$Repeats = 1,
    [int]$Seed = 0,
    [string]$PythonPath = '',
    [string]$OutputPath = '',
    [switch]$Diagnostic,
    [switch]$BatchDiagnostic,
    [switch]$ContextAB,
    [switch]$CheckOnly,
    [switch]$SelfCheckOnly
)

$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
if ($CheckOnly -and $SelfCheckOnly) { throw 'Choose CheckOnly or SelfCheckOnly.' }
if (@(@($Diagnostic, $BatchDiagnostic, $ContextAB) | Where-Object { $_ }).Count -gt 1) {
    throw 'Choose one diagnostic preset.'
}
if ($Diagnostic -or $BatchDiagnostic -or $ContextAB) {
    foreach ($argumentName in @('Suite', 'Tasks', 'Repeats', 'TimeoutSeconds')) {
        if ($PSBoundParameters.ContainsKey($argumentName)) { throw "The diagnostic preset sets $argumentName automatically." }
    }
    $Suite = 'transfer'
    $Repeats = 2
    if ($ContextAB) { $Repeats = 1 }
    if ($BatchDiagnostic -or $ContextAB) {
        $Tasks = @('transfer-fix-window-expiry', 'transfer-tests-field-selection', 'transfer-feature-retry-delays')
    } else {
        $Tasks = @('transfer-fix-window-expiry', 'transfer-tests-csv-escaping', 'transfer-feature-duration')
    }
}
if (-not $PythonPath) { $PythonPath = Join-Path $projectRoot '.venv/Scripts/python.exe' }
if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
    throw 'Python not found. Run uv sync --all-extras --group dev, or specify -PythonPath.'
}
$pythonExe = (Resolve-Path -LiteralPath $PythonPath).Path
if (-not $OutputPath) {
    $runName = 'local_' + (Get-Date -Format 'yyyyMMdd_HHmmss') + '_' + ([guid]::NewGuid().ToString('N').Substring(0, 6))
    $OutputPath = Join-Path $projectRoot ('evals/reports/dev_acceptance/' + $runName)
} elseif (-not [IO.Path]::IsPathRooted($OutputPath)) {
    $OutputPath = Join-Path $projectRoot $OutputPath
}
$runDirectory = [IO.Path]::GetFullPath($OutputPath)
if (Test-Path -LiteralPath $runDirectory) { throw "Output already exists; choose a new folder: $runDirectory" }
New-Item -ItemType Directory -Path $runDirectory | Out-Null

function Invoke-LoggedPython([string[]]$Arguments, [string]$LogPath) {
    $savedPreference = $ErrorActionPreference
    try {
        # Native stderr is diagnostic output; the process exit code determines failure.
        $ErrorActionPreference = 'Continue'
        & $pythonExe @Arguments 2>&1 | Tee-Object -FilePath $LogPath | Out-Host
        return $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $savedPreference
    }
}

$savedEncoding = $env:PYTHONIOENCODING
$savedPythonPath = $env:PATH
$savedConfigPath = $env:LLM_CONFIG_PATH
Push-Location -LiteralPath $projectRoot
try {
    $env:PYTHONIOENCODING = 'utf-8'
    $env:PATH = (Split-Path -Parent $pythonExe) + [IO.Path]::PathSeparator + $savedPythonPath
    $env:LLM_CONFIG_PATH = Join-Path $projectRoot 'config.yaml'
    $catalogText = & $pythonExe -m evals.dev_acceptance.run --suite $Suite --list
    if ($LASTEXITCODE -ne 0) { throw 'Unable to load the task catalog.' }
    $catalog = ($catalogText -join "`n") | ConvertFrom-Json
    $knownTasks = @($catalog.tasks | ForEach-Object { $_.id })
    foreach ($taskName in $Tasks) {
        if ($taskName -notin $knownTasks) { throw "Unknown task for suite ${Suite}: $taskName" }
    }
    $selectedCount = $knownTasks.Count
    if ($Tasks.Count -gt 0) { $selectedCount = @($Tasks | Select-Object -Unique).Count }
    $attemptCount = $selectedCount * $Repeats
    if ($ContextAB) { $attemptCount *= 2 }
    Write-Host "Results: $runDirectory"
    Write-Host "Suite: $Suite; tasks: $selectedCount; repeats: $Repeats; planned attempts: $attemptCount"
    if ($ContextAB) { Write-Host 'Paired public-context experiment: control and preload.' }
    Write-Host "Model wall budget: at most $($attemptCount * $TimeoutSeconds) seconds, plus offline controls and grading."
    Write-Host 'Configuration check only checks local settings; it does not test the special-IP connection.'
    $preflightArgs = @('-u', '-m', 'evals.dev_acceptance.preflight')
    if (-not $CheckOnly -and -not $SelfCheckOnly) { $preflightArgs += '--require-key' }
    $preflightExit = Invoke-LoggedPython -Arguments $preflightArgs -LogPath (Join-Path $runDirectory 'preflight.log')
    if ($preflightExit -ne 0) { throw "Preflight failed (exit $preflightExit). See preflight.log." }
    if ($CheckOnly) {
        Write-Host 'Local configuration check passed. No model request was sent.'
    } else {
        $runArgs = @('-u', '-m', 'evals.dev_acceptance.run', '--output', $runDirectory,
                     '--suite', $Suite, '--repeats', [string]$Repeats, '--seed', [string]$Seed)
        if ($SelfCheckOnly) { $runArgs += '--self-check' }
        else { $runArgs += @('--run', '--timeout', [string]$TimeoutSeconds) }
        foreach ($taskName in $Tasks) { $runArgs += @('--task', $taskName) }
        if ($ContextAB) { $runArgs += @('--public-context', 'ab') }
        Write-Host 'Running offline grader controls first. This can take about a minute.'
        if (-not $SelfCheckOnly) {
            Write-Host "Then running model tasks sequentially, at most $TimeoutSeconds seconds per task."
            Write-Host 'Per-task agent.log, progress.json and model requests.jsonl are written under this results directory.'
        }
        $runExit = Invoke-LoggedPython -Arguments $runArgs -LogPath (Join-Path $runDirectory 'launcher.log')
        if ($runExit -ne 0) { throw "Evaluation stopped (exit $runExit). Keep the results directory for diagnosis." }
        $resultsPath = Join-Path $runDirectory 'results.json'
        if (Test-Path -LiteralPath $resultsPath) {
            $report = Get-Content -LiteralPath $resultsPath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($ContextAB) {
                $report.pairs | ForEach-Object {
                    [PSCustomObject]@{
                        Task = $_.id
                        Comparable = $_.comparable
                        ControlDone = $_.joint_success.control
                        PreloadDone = $_.joint_success.preload
                        FirstWriteRequestDelta = $_.first_write_requests_preload_minus_control
                        FirstWriteSecondsDelta = $_.first_write_seconds_preload_minus_control
                    }
                } | Format-Table -AutoSize | Out-Host
            } else {
                $report.by_kind.PSObject.Properties | ForEach-Object {
                    [PSCustomObject]@{ Kind = $_.Name; Artifacts = $_.Value.artifact_passed; WorkflowDone = $_.Value.workflow_done; Joint = $_.Value.joint_passed; BudgetExits = $_.Value.budget_exhausted; Evaluated = $_.Value.evaluated; Attempted = $_.Value.attempted }
                } | Format-Table -AutoSize | Out-Host
            }
            if ($report.repeats -gt 1) {
                $report.by_kind.PSObject.Properties | ForEach-Object {
                    [PSCustomObject]@{ Kind = $_.Name; StableTasks = $_.Value.stable_tasks; StabilityEvaluated = $_.Value.stability_evaluated_tasks; UnknownTasks = $_.Value.stability_unknown_tasks }
                } | Format-Table -AutoSize | Out-Host
            }
            Write-Host "Observed input tokens: $($report.cost.input_tokens.sum); output tokens: $($report.cost.output_tokens.sum)"
            Write-Host "Missing token records: $($report.cost.tokens_missing_attempts); partial records: $($report.cost.tokens_partial_attempts)."
            Write-Host "Completed measurement. Individual failures are recorded in: $resultsPath"
        }
    }
Write-Host "Send the results directory path back for analysis: $runDirectory"
} finally {
    Pop-Location
    $env:PYTHONIOENCODING = $savedEncoding
    $env:PATH = $savedPythonPath
    $env:LLM_CONFIG_PATH = $savedConfigPath
}
