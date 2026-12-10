param(
    [string]$ProjectPath = $PSScriptRoot
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path $ProjectPath)) {
    throw "Project path not found: $ProjectPath"
}

$venvPython = Join-Path $ProjectPath ".venv\Scripts\python.exe"
$pythonCmd = if (Test-Path $venvPython) { "`"$venvPython`"" } else { "python" }

Write-Host "Starting Celery cluster from: $ProjectPath"
Write-Host "Python command: $pythonCmd"

# Windows has no prefork pool, so each worker uses --pool=threads to keep -c 4 concurrency
# (--pool=solo would run one task at a time). Caveat: the threads pool does NOT enforce
# CELERY_TASK_SOFT_TIME_LIMIT / CELERY_TASK_TIME_LIMIT, so a hung task is never killed locally.
$publishWorker ="$pythonCmd -m celery -A social_automation worker -l INFO -Q publish --pool=threads -c 4 -n publish@%h"
$insightsWorker = "$pythonCmd -m celery -A social_automation worker -l INFO -Q insights --pool=threads -c 4 -n insights@%h"
$beat = "$pythonCmd -m celery -A social_automation beat -l INFO"

Start-Process powershell -WorkingDirectory $ProjectPath -ArgumentList @("-NoExit", "-Command", $publishWorker) | Out-Null
Start-Sleep -Milliseconds 400
Start-Process powershell -WorkingDirectory $ProjectPath -ArgumentList @("-NoExit", "-Command", $insightsWorker) | Out-Null
Start-Sleep -Milliseconds 400
Start-Process powershell -WorkingDirectory $ProjectPath -ArgumentList @("-NoExit", "-Command", $beat) | Out-Null

Write-Host "Celery publish worker, insights worker, and beat started in separate PowerShell windows."
Write-Host "Run this to verify: python -m celery -A social_automation inspect ping"
