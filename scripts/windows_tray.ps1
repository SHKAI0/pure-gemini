# Pure-Gemini Lightweight Windows System Tray Companion (Zero External Dependencies)
# Uses built-in .NET System.Windows.Forms.NotifyIcon so Windows users get 1-click access
# to Plan Mode, Web Dashboard, Skill ZIP export, Resume Prompt, and ag-workspaces Explorer.

param(
    [string]$WorkspacesRoot = (Join-Path $env:USERPROFILE "ag-workspaces"),
    [string]$StateRoot = (Join-Path $env:USERPROFILE "ag-runner-state")
)

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonCmd = if (Get-Command py -ErrorAction SilentlyContinue) { "py" } elseif (Get-Command python -ErrorAction SilentlyContinue) { "python" } else { "python3" }

function Invoke-PGSupervisor {
    param([string[]]$CliArgs)
    $fullArgs = @("-B", (Join-Path $RepoRoot "pure_gemini_supervisor.py"), "call", "--workspaces-root", $WorkspacesRoot, "--state-root", $StateRoot) + $CliArgs
    $out = & $PythonCmd @fullArgs 2>&1
    return ($out | Out-String).Trim()
}

$tray = New-Object System.Windows.Forms.NotifyIcon
$tray.Icon = [System.Drawing.SystemIcons]::Shield
$tray.Text = "Pure-Gemini Harness (Windows)"
$tray.Visible = $true

$menu = New-Object System.Windows.Forms.ContextMenuStrip

$itemDash = $menu.Items.Add("Open Web Dashboard")
$itemDash.Add_Click({
    Start-Process $PythonCmd -ArgumentList @("-B", "-m", "ag_v4_lib.dashboard", "--workspaces-root", $WorkspacesRoot, "--state-root", $StateRoot, "--open") -WindowStyle Hidden
})

$menu.Items.Add("-") | Out-Null

$itemLock = $menu.Items.Add("Lock All Active Projects (Plan Mode)")
$itemLock.Add_Click({
    $msg = Invoke-PGSupervisor @("--action", "plan_lock")
    $tray.ShowBalloonTip(3000, "Pure-Gemini Plan Mode", $msg, [System.Windows.Forms.ToolTipIcon]::Info)
})

$itemUnlock = $menu.Items.Add("Unlock All Projects (30m Timed Window)")
$itemUnlock.Add_Click({
    $msg = Invoke-PGSupervisor @("--action", "plan_unlock", "--ttl-minutes", "30")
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
    & $PythonCmd "-B" (Join-Path $RepoRoot "scripts\package_release.py") "--output-dir" $desktop | Out-Null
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
