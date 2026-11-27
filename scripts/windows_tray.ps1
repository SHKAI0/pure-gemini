# Pure-Gemini Lightweight Windows System Tray Companion (Zero External Dependencies)
# Uses built-in .NET System.Windows.Forms.NotifyIcon so Windows users get 1-click access
# to Plan Mode, Web Dashboard, Skill ZIP export, Resume Prompt, and ag-workspaces Explorer.

param(
    [string]$WorkspacesRoot = (Join-Path $env:USERPROFILE "ag-workspaces"),
    [string]$StateRoot = (Join-Path $env:USERPROFILE "ag-runner-state"),
    [int]$DashboardPort = 8765,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

# Clipboard & WinForms require STA apartment (PowerShell 7 defaults to MTA on some hosts).
if (-not $DryRun -and [System.Threading.Thread]::CurrentThread.ApartmentState -ne "STA") {
    $shellExe = (Get-Process -Id $PID).Path
    $relaunch = @("-STA", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $PSCommandPath,
                  "-WorkspacesRoot", $WorkspacesRoot, "-StateRoot", $StateRoot, "-DashboardPort", "$DashboardPort")
    Start-Process $shellExe -ArgumentList $relaunch -WindowStyle Hidden
    exit 0
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$UserHome = $env:USERPROFILE

function Resolve-PureGeminiPython {
    foreach ($candidate in @("python", "python3", "py")) {
        $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -notmatch "WindowsApps") {
            if ($candidate -eq "py") {
                return @{ Exe = $cmd.Source; Prefix = @("-3", "-B") }
            }
            return @{ Exe = $cmd.Source; Prefix = @("-B") }
        }
    }
    return $null
}

function Resolve-SupervisorScript {
    $installed = Join-Path $UserHome "pure_gemini_supervisor.py"
    if (Test-Path $installed) { return $installed }
    return (Join-Path $RepoRoot "pure_gemini_supervisor.py")
}

function Get-PureGeminiTrayCommands {
    param($PyInfo, [string]$SupScript)
    $supDir = Split-Path -Parent $SupScript
    $pkgScript = Join-Path $RepoRoot "scripts\package_release.py"
    return @{
        python_exe   = $PyInfo.Exe
        python_prefix = $PyInfo.Prefix
        supervisor_script = $SupScript
        dashboard_cwd = $supDir
        dashboard_args = @($PyInfo.Prefix + @("-m", "ag_v4_lib.dashboard", "--port", "$DashboardPort", "--workspaces-root", $WorkspacesRoot, "--state-root", $StateRoot))
        dashboard_url  = "http://127.0.0.1:$DashboardPort"
        plan_lock_args = @($PyInfo.Prefix + @($SupScript, "call", "--workspaces-root", $WorkspacesRoot, "--state-root", $StateRoot, "--action", "plan_lock"))
        plan_unlock_30m_args = @($PyInfo.Prefix + @($SupScript, "call", "--workspaces-root", $WorkspacesRoot, "--state-root", $StateRoot, "--action", "plan_unlock", "--payload", '{"ttl_minutes": 30}'))
        skill_export_args = @($PyInfo.Prefix + @($pkgScript, "--output-dir", ([Environment]::GetFolderPath("Desktop")), "--skill-only"))
    }
}

$PyInfo = Resolve-PureGeminiPython
if ($null -eq $PyInfo) {
    $errMsg = "Python 3.9+ was not found outside WindowsApps. Install Python from python.org or winget first."
    if ($DryRun) {
        Write-Error $errMsg
        exit 1
    }
    Add-Type -AssemblyName System.Windows.Forms
    [System.Windows.Forms.MessageBox]::Show($errMsg, "Pure-Gemini", [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Error) | Out-Null
    exit 1
}

$SupScript = Resolve-SupervisorScript
$Cmds = Get-PureGeminiTrayCommands -PyInfo $PyInfo -SupScript $SupScript

if ($DryRun) {
    $Cmds | ConvertTo-Json -Depth 4
    exit 0
}

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

function Invoke-PGArgs {
    param([string[]]$ArgList)
    $out = & $PyInfo.Exe @ArgList 2>&1
    return ($out | Out-String).Trim()
}

$tray = New-Object System.Windows.Forms.NotifyIcon
$tray.Icon = [System.Drawing.SystemIcons]::Shield
$tray.Text = "Pure-Gemini Harness (Windows)"
$tray.Visible = $true

$menu = New-Object System.Windows.Forms.ContextMenuStrip

$itemDash = $menu.Items.Add("Open Web Dashboard")
$itemDash.Add_Click({
    Start-Process $PyInfo.Exe -ArgumentList $Cmds.dashboard_args -WorkingDirectory $Cmds.dashboard_cwd -WindowStyle Hidden
    Start-Sleep -Milliseconds 600
    Start-Process $Cmds.dashboard_url
})

$menu.Items.Add("-") | Out-Null

$itemLock = $menu.Items.Add("Lock All Active Projects (Plan Mode)")
$itemLock.Add_Click({
    $msg = Invoke-PGArgs $Cmds.plan_lock_args
    $tray.ShowBalloonTip(3000, "Pure-Gemini Plan Mode", $msg, [System.Windows.Forms.ToolTipIcon]::Info)
})

$itemUnlock = $menu.Items.Add("Unlock All Projects (30m Timed Window)")
$itemUnlock.Add_Click({
    $msg = Invoke-PGArgs $Cmds.plan_unlock_30m_args
    $tray.ShowBalloonTip(3000, "Pure-Gemini Plan Mode", $msg, [System.Windows.Forms.ToolTipIcon]::Info)
})

$itemPrompt = $menu.Items.Add("Copy Multi-Project Resume Prompt")
$itemPrompt.Add_Click({
    $ledger = Join-Path $WorkspacesRoot "_supervisor\ctl\SESSION_LEDGER.md"
    $handoff = Join-Path $WorkspacesRoot "_supervisor\ctl\HANDOFF.md"
    $text = "Please attach to Pure-Gemini.`nConnected Folder: $WorkspacesRoot`nFirst read: $handoff and $ledger, then wait for instructions."
    [System.Windows.Forms.Clipboard]::SetText($text)
    $tray.ShowBalloonTip(2500, "Pure-Gemini", "Resume prompt copied to clipboard.", [System.Windows.Forms.ToolTipIcon]::Info)
})

$menu.Items.Add("-") | Out-Null

$itemSkill = $menu.Items.Add("Export Core Skill ZIP to Desktop")
$itemSkill.Add_Click({
    $desktop = [Environment]::GetFolderPath("Desktop")
    Invoke-PGArgs $Cmds.skill_export_args | Out-Null
    Start-Process explorer.exe $desktop
})

$itemWs = $menu.Items.Add("Open ag-workspaces in Explorer")
$itemWs.Add_Click({
    if (-not (Test-Path $WorkspacesRoot)) { New-Item -ItemType Directory -Path $WorkspacesRoot -Force | Out-Null }
    Start-Process explorer.exe $WorkspacesRoot
})

$menu.Items.Add("-") | Out-Null

$itemExit = $menu.Items.Add("Exit Tray Companion")
$itemExit.Add_Click({
    $tray.Visible = $false
    $tray.Dispose()
    [System.Windows.Forms.Application]::Exit()
})

$tray.ContextMenuStrip = $menu
$tray.ShowBalloonTip(2500, "Pure-Gemini Ready", "Right-click tray icon for Plan Mode, Dashboard, and Skill export.", [System.Windows.Forms.ToolTipIcon]::Info)
[System.Windows.Forms.Application]::Run()
