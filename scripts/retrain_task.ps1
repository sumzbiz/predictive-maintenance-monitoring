# Retraining as a Windows scheduled task (weekly: owner decision 2026-12-05; sooner on persistent
# drift: owner request 2026-12-06).
#
#   make retrain-task          (= powershell -File scripts/retrain_task.ps1 -Install)
#   make retrain-task-remove   (= ... -Remove)
#
# Every 3 hours the task runs `make retrain-when-due` in WSL Ubuntu for the logged-in user (no
# password is stored, no admin rights needed). scripts/retrain_when_due.py retrains when a week
# has passed, or when ModelDriftPersistent fires (and the last retrain is a day old); otherwise it
# only logs "not due". A missed run (PC asleep) runs as soon as possible (StartWhenAvailable).
# The output goes to data/logs/retrain.log. A new model is promoted only if it beats the
# production model (scripts/cliens_train.py).
param(
    [switch]$Install,
    [switch]$Remove
)
$ErrorActionPreference = "Stop"
$TaskName = "PMIMS-weekly-retrain"

if ($Remove) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Output "Removed the scheduled task '$TaskName'."
    } else {
        Write-Output "No scheduled task '$TaskName' to remove."
    }
    exit 0
}
if (-not $Install) {
    Write-Output "Usage: retrain_task.ps1 -Install | -Remove"
    exit 1
}

# The repo as WSL sees it (D:\predict -> /mnt/d/predict).
$Repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Drive = $Repo.Substring(0, 1).ToLower()
$WslRepo = "/mnt/$Drive" + ($Repo.Substring(2) -replace "\\", "/")

$Action = New-ScheduledTaskAction -Execute "wsl.exe" `
    -Argument "-d Ubuntu -e bash -lc `"cd '$WslRepo' && make --no-print-directory retrain-when-due`""
$Trigger = New-ScheduledTaskTrigger -Once -At "11:00" -RepetitionInterval (New-TimeSpan -Hours 3)
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 2) `
    -MultipleInstances IgnoreNew
$Principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive `
    -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings `
    -Principal $Principal -Description "PMIMS: retrain weekly or on persistent drift; promote only if better (make retrain-when-due)." `
    -Force | Out-Null
$Next = (Get-ScheduledTaskInfo -TaskName $TaskName).NextRunTime
Write-Output "Scheduled task '$TaskName' installed: checks every 3 hours, retrains weekly or on persistent drift (next check: $Next). Log: data/logs/retrain.log"
