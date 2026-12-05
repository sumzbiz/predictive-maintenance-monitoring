# Weekly retraining as a Windows scheduled task (owner decision 2026-12-05).
#
#   make retrain-task          (= powershell -File scripts/retrain_task.ps1 -Install)
#   make retrain-task-remove   (= ... -Remove)
#
# The task runs `make retrain` in WSL Ubuntu every Sunday at 11:00 for the logged-in user (no
# password is stored, no admin rights needed). If the PC was asleep or off at that time, it runs
# as soon as possible afterwards (StartWhenAvailable). The output goes to data/logs/retrain.log.
# A new model is promoted only if it beats the production model (scripts/cliens_train.py).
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
    -Argument "-d Ubuntu -e bash -lc `"cd '$WslRepo' && make --no-print-directory retrain`""
$Trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At "11:00"
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 2) `
    -MultipleInstances IgnoreNew
$Principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive `
    -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings `
    -Principal $Principal -Description "PMIMS: retrain on the last week of CLIENS data; promote only if better (make retrain)." `
    -Force | Out-Null
$Next = (Get-ScheduledTaskInfo -TaskName $TaskName).NextRunTime
Write-Output "Scheduled task '$TaskName' installed: every Sunday 11:00 (next run: $Next). Log: data/logs/retrain.log"
