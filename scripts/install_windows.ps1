<#
.SYNOPSIS
  One-Time Windows Zero-Popup Autonomy Bootstrapper for Pure-Gemini V4.2.2+.
  Works in BOTH normal (non-Administrator) PowerShell and elevated PowerShell:
  - Elevated PowerShell : registers a logon Scheduled Task (`PureGeminiSupervisor`).
  - Standard PowerShell : automatically falls back to user-level `HKCU\...\Run` logon autostart + hidden `Start-Process`.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1
  powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1 -Policy standard
  powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [ValidateSet("turbo", "standard")]
    [string]$Policy = "turbo",
    [switch]$V4Only,
    [switch]$IncludeLegacyPosix,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

$TaskName = "PureGeminiSupervisor"
$RunRegPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
$UserHome = $env:USERPROFILE
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$WsRoot = Join-Path $UserHome "ag-workspaces"
$StRoot = Join-Path $UserHome "ag-runner-state"
$LogDir = Join-Path $StRoot "_supervisor\logs"

function Stop-ExistingSupervisor {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    try {
        $procs = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue | Where-Object {
            $_.CommandLine -and ($_.CommandLine -like "*pure_gemini_supervisor.py*")
        }
        foreach ($p in $procs) {
            Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        }
        if ($procs) { Start-Sleep -Milliseconds 300 }
    } catch {
        # Best-effort cleanup of prior supervisor processes
    }
}

function Resolve-RealPython {
    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        try {
            $exePath = (& $pyLauncher.Source -3 -c "import sys; print(sys.executable if sys.version_info >= (3, 9) else '')").Trim()
            if ($exePath -and (Test-Path $exePath) -and ($exePath -notlike "*\WindowsApps\*")) {
                $pyw = Join-Path (Split-Path $exePath -Parent) "pythonw.exe"
                if (Test-Path $pyw) { return $pyw }
                return $exePath
            }
        } catch {}
    }

    foreach ($name in @("pythonw.exe", "python.exe")) {
        $cmds = Get-Command $name -All -ErrorAction SilentlyContinue | Where-Object {
            $_.Source -and ($_.Source -notlike "*\WindowsApps\*") -and (Test-Path $_.Source)
        }
        foreach ($c in $cmds) {
            return $c.Source
        }
    }
    throw "Real Python 3.9+ (outside WindowsApps) was not found. Install Python from python.org or winget."
}

if ($Uninstall) {
    Write-Host ">>> Stopping and removing '$TaskName' autostart entries ..."
    Stop-ExistingSupervisor
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Remove-ItemProperty -Path $RunRegPath -Name $TaskName -ErrorAction SilentlyContinue
    Write-Host ">>> Stopped and removed '$TaskName'. Workspace data in '$WsRoot' was preserved."
    exit 0
}

$PyBin = Resolve-RealPython

Write-Host ">>> [1/3] Syncing Pure-Gemini V4.3 runtime to $UserHome (Policy=$Policy, Python=$PyBin) ..."
Stop-ExistingSupervisor
New-Item -ItemType Directory -Force -Path (Join-Path $UserHome "ag_v4_lib"), $WsRoot, $LogDir | Out-Null

Copy-Item -Force (Join-Path $RepoRoot "pure_gemini_mcp.py") (Join-Path $UserHome "pure_gemini_mcp.py")
Copy-Item -Force (Join-Path $RepoRoot "pure_gemini_supervisor.py") (Join-Path $UserHome "pure_gemini_supervisor.py")
Copy-Item -Force (Join-Path $RepoRoot "pure_gemini_v4.py") (Join-Path $UserHome "pure_gemini_v4.py")
Copy-Item -Force (Join-Path $RepoRoot "ag_v4_lib\*.py") (Join-Path $UserHome "ag_v4_lib\")

if ($IncludeLegacyPosix -and (-not $V4Only)) {
    Copy-Item -Force (Join-Path $RepoRoot "pure_gemini_v3.py") (Join-Path $UserHome "pure_gemini_v3.py")
    Copy-Item -Force (Join-Path $RepoRoot "pure_gemini_runner.py") (Join-Path $UserHome "pure_gemini_runner.py")
    New-Item -ItemType Directory -Force -Path (Join-Path $UserHome "ag_v3_lib") | Out-Null
    Copy-Item -Force (Join-Path $RepoRoot "ag_v3_lib\*.py") (Join-Path $UserHome "ag_v3_lib\")
}

$SupScript = Join-Path $UserHome "pure_gemini_supervisor.py"
$ActionArgs = "`"$SupScript`" watch --policy $Policy --quiet"
$StartTime = Get-Date

$IsAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)
$RegisteredViaTask = $false

if ($IsAdmin) {
    try {
        Write-Host ">>> [2/3] Registering Windows Task Scheduler logon daemon ($TaskName) ..."
        $Action = New-ScheduledTaskAction -Execute $PyBin -Argument $ActionArgs -WorkingDirectory $UserHome
        $UserId = if ($env:USERDOMAIN) { "$env:USERDOMAIN\$env:USERNAME" } else { $env:USERNAME }
        $Trigger = New-ScheduledTaskTrigger -AtLogOn -User $UserId
        $Settings = New-ScheduledTaskSettingsSet `
            -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries `
            -StartWhenAvailable `
            -RestartCount 3 `
            -RestartInterval (New-TimeSpan -Minutes 1) `
            -ExecutionTimeLimit ([TimeSpan]::Zero) `
            -Hidden

        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
        Remove-ItemProperty -Path $RunRegPath -Name $TaskName -ErrorAction SilentlyContinue
        Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Description "Pure-Gemini V4.3 Global Host Supervisor" | Out-Null
        Start-ScheduledTask -TaskName $TaskName
        $RegisteredViaTask = $true
    } catch {
        Write-Warning "Task Scheduler registration failed ($($_.Exception.Message)); falling back to user HKCU Run autostart."
    }
}

if (-not $RegisteredViaTask) {
    Write-Host ">>> [2/3] Registering user-level logon autostart ($RunRegPath\$TaskName, no Administrator required) ..."
    New-Item -Path $RunRegPath -Force | Out-Null
    $RunValue = "`"$PyBin`" $ActionArgs"
    Set-ItemProperty -Path $RunRegPath -Name $TaskName -Value $RunValue
    Start-Process -FilePath $PyBin -ArgumentList @($SupScript, "watch", "--policy", $Policy, "--quiet") -WorkingDirectory $UserHome -WindowStyle Hidden
}

$Handoff = Join-Path $WsRoot "_supervisor\ctl\HANDOFF.md"
$Ready = $false
for ($i = 0; $i -lt 50; $i++) {
    if ((Test-Path $Handoff) -and ((Get-Item $Handoff).LastWriteTime -ge $StartTime.AddSeconds(-2))) {
        $Ready = $true
        break
    }
    Start-Sleep -Milliseconds 150
}

if (-not $Ready -and $RegisteredViaTask) {
    Write-Warning "Scheduled task did not refresh HANDOFF.md within 7.5s; starting background supervisor directly."
    Start-Process -FilePath $PyBin -ArgumentList @($SupScript, "watch", "--policy", $Policy, "--quiet") -WorkingDirectory $UserHome -WindowStyle Hidden
    for ($i = 0; $i -lt 50; $i++) {
        if ((Test-Path $Handoff) -and ((Get-Item $Handoff).LastWriteTime -ge $StartTime.AddSeconds(-2))) {
            $Ready = $true
            break
        }
        Start-Sleep -Milliseconds 150
    }
}

if (-not $Ready) {
    Write-Warning "Supervisor process started, but HANDOFF.md was not refreshed within 15s."
}

$PyConsole = Join-Path (Split-Path $PyBin -Parent) "python.exe"
if (-not (Test-Path $PyConsole)) { $PyConsole = $PyBin }
$McpScript = Join-Path $UserHome "pure_gemini_mcp.py"

Write-Host ">>> [3/3] Setup complete!"
Write-Host "  - Autostart mode     : $(if ($RegisteredViaTask) { 'Task Scheduler (PureGeminiSupervisor)' } else { 'HKCU\...\Run (non-admin user logon)' })"
Write-Host "  - Native MCP Server  : `"$PyConsole`" `"$McpScript`""
Write-Host "  - Supervisor HANDOFF : $Handoff"
Write-Host "  - Connected Folders  : $WsRoot"
Write-Host "  - Note: For untrusted repos, pass isolation='docker' (network-none container) or '-Policy standard'."
Write-Host "  - To uninstall later : powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1 -Uninstall"
