# Keep Windows from idle-sleeping while a long PMIMS run (container pmims-datagen) is active.
# Sleep suspends Docker Desktop and leaves hours-long gaps in the dataset.
#
#   Start-Process powershell -WindowStyle Hidden -ArgumentList '-NoProfile','-File','scripts\keep_awake.ps1'
#
# Uses SetThreadExecutionState: no power settings are changed, and normal sleep behaviour
# returns as soon as this script ends (container gone, or after -MaxHours). The display may
# still turn off; closing the laptop lid can still sleep the machine.
param(
    [string]$Container = "pmims-datagen",
    [double]$MaxHours = 6
)

$signature = '[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint esFlags);'
$kernel = Add-Type -MemberDefinition $signature -Name PmimsKeepAwake -Namespace Win32 -PassThru
$ES_CONTINUOUS = [uint32]2147483648        # 0x80000000
$ES_SYSTEM_REQUIRED = [uint32]1            # 0x00000001

[void]$kernel::SetThreadExecutionState($ES_CONTINUOUS -bor $ES_SYSTEM_REQUIRED)
$deadline = (Get-Date).AddHours($MaxHours)
Start-Sleep -Seconds 60   # give `docker compose run` time to create the container
try {
    while ((Get-Date) -lt $deadline) {
        $running = docker ps --filter "name=^$Container$" --format "{{.Names}}" 2>$null
        if (-not $running) { break }
        Start-Sleep -Seconds 60
    }
}
finally {
    [void]$kernel::SetThreadExecutionState($ES_CONTINUOUS)   # back to normal
}
