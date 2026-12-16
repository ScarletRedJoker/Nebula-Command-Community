<#
.SYNOPSIS
  Keep Claude Code Remote Control (with Chrome) running on this Windows PC for the signed-in user.

.DESCRIPTION
  It runs only under the Windows account that installs it, with that person's own Claude sign-in.
  Nothing else connects to this PC: the session is reached through claude.ai and the Claude app.

  Checks, then copies run-claude-rc.ps1 to %LOCALAPPDATA%\ClaudeRemote, adds a shortcut to the
  Startup folder so it starts hidden at logon, starts it now, and watches its log for 25 seconds.
  No administrator rights needed.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\Install-ClaudeRemote.ps1
  powershell -ExecutionPolicy Bypass -File .\Install-ClaudeRemote.ps1 -Check
  powershell -ExecutionPolicy Bypass -File .\Install-ClaudeRemote.ps1 -Uninstall
#>
[CmdletBinding()]
param(
  # Folder Claude works in. Not your home folder: Claude Code never saves trust there.
  [string]$Folder = (Join-Path $env:USERPROFILE 'ClaudeRemote'),
  # Session title shown at claude.ai/code and in the Claude app.
  [string]$Name = "$env:COMPUTERNAME",
  [switch]$Check,
  [switch]$Uninstall,
  [int]$WaitSeconds = 25
)
$ErrorActionPreference = 'Stop'
$MinVersion = [version]'2.1.273'   # --chrome on `claude remote-control`
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$appDir = Join-Path $env:LOCALAPPDATA 'ClaudeRemote'
# DoNotVerify: without it .NET returns an empty string when the folder doesn't exist yet.
$startup = [Environment]::GetFolderPath('Startup', 'DoNotVerify')
if (-not $startup) { $startup = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup' }
$shortcut = Join-Path $startup 'Claude Remote Control.lnk'
$script:problems = 0

function Good([string]$m) { Write-Host "  ok    $m" -ForegroundColor Green }
function Warn([string]$m) { Write-Host "  WARN  $m" -ForegroundColor Yellow }
function Bad([string]$m)  { Write-Host "  FAIL  $m" -ForegroundColor Red; $script:problems++ }

function Stop-ClaudeRemote {
  $ids = @()
  Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe' OR Name = 'pwsh.exe'" |
    Where-Object { $_.CommandLine -like '*ClaudeRemote*run-claude-rc.ps1*' } |
    ForEach-Object { $ids += [int]$_.ProcessId; Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  $pidFile = Join-Path $appDir 'claude.pid'
  if (Test-Path -LiteralPath $pidFile) {
    $claudePid = [int](Get-Content -LiteralPath $pidFile)
    $proc = Get-Process -Id $claudePid -ErrorAction SilentlyContinue
    if ($proc -and $proc.ProcessName -like 'claude*') { $ids += $claudePid; Stop-Process -Id $claudePid -Force }
    Remove-Item -LiteralPath $pidFile -ErrorAction SilentlyContinue
  }
  # Stop-Process returns before the process is gone, and its open log files block removal until then.
  if ($ids) { Wait-Process -Id $ids -Timeout 15 -ErrorAction SilentlyContinue }
}

if ($Uninstall) {
  Stop-ClaudeRemote
  Remove-Item -LiteralPath $shortcut -ErrorAction SilentlyContinue
  for ($i = 0; $i -lt 10 -and (Test-Path -LiteralPath $appDir); $i++) {
    Remove-Item -LiteralPath $appDir -Recurse -Force -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $appDir) { Start-Sleep -Seconds 1 }
  }
  if (Test-Path -LiteralPath $appDir) {
    Warn "couldn't remove $appDir (a file in it is still open); delete it after signing out and back in"
    exit 1
  }
  Write-Host "Removed. Your work folder ($Folder) was left as it is."
  exit 0
}

Write-Host 'Checks'

# 1. claude and its version.
$claude = $null
$cmd = Get-Command claude -ErrorAction SilentlyContinue
if ($cmd) { $claude = $cmd.Source }
if (-not $claude) {
  $c = Join-Path $env:USERPROFILE '.local\bin\claude.exe'
  if (Test-Path -LiteralPath $c) { $claude = $c }
}
if (-not $claude) {
  Bad 'Claude Code not found. Install it first: https://code.claude.com/docs/en/setup'
  exit 1
}
# Native commands' stderr must not stop the script under 'Stop' in Windows PowerShell 5.1.
$ErrorActionPreference = 'Continue'
$verText = (& $claude --version 2>$null | Out-String)
$ErrorActionPreference = 'Stop'
if ($verText -match '(\d+\.\d+\.\d+)') {
  $ver = [version]$Matches[1]
  if ($ver -lt $MinVersion) { Bad "Claude Code $ver is older than $MinVersion, which --chrome needs. Run: claude update" }
  else { Good "Claude Code $ver at $claude" }
} else { Bad "could not read the version from: $claude --version" }

# 2. The work folder.
if ($Name -match '["`]') { Bad 'the -Name value cannot contain quote marks'; exit 1 }
$homeFull = (Resolve-Path -LiteralPath $env:USERPROFILE).Path.TrimEnd('\')
if (-not (Test-Path -LiteralPath $Folder)) {
  if ($Check) { Warn "$Folder doesn't exist yet; the install creates it" }
  else { New-Item -ItemType Directory -Path $Folder | Out-Null; Good "created $Folder" }
}
$folderFull = if (Test-Path -LiteralPath $Folder) { (Resolve-Path -LiteralPath $Folder).Path.TrimEnd('\') } else { $Folder.TrimEnd('\') }
if ($folderFull -ieq $homeFull) { Bad 'the folder is your home folder; Remote Control never saves trust there. Pick a folder inside it.' }
else { Good "work folder $folderFull" }

# Worktree per session needs a git repo with at least one commit; otherwise sessions share the folder.
$spawn = 'same-dir'
if ((Get-Command git -ErrorAction SilentlyContinue) -and (Test-Path -LiteralPath $folderFull)) {
  $ErrorActionPreference = 'Continue'
  $null = & git -C $folderFull rev-parse --verify HEAD 2>$null
  if ($LASTEXITCODE -eq 0) { $spawn = 'worktree' }
  $ErrorActionPreference = 'Stop'
}
Good "sessions: $spawn"

# 3. Sign-in: Remote Control and Chrome need the claude.ai login, not a key or token.
foreach ($v in 'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN') {
  if ([Environment]::GetEnvironmentVariable($v, 'User') -or [Environment]::GetEnvironmentVariable($v, 'Machine')) {
    Warn "$v is set in your Windows environment; the service removes it for itself, but other claude runs will use key auth"
  }
}
foreach ($f in (Join-Path $env:USERPROFILE '.claude\settings.json'), (Join-Path $env:USERPROFILE '.claude\settings.local.json')) {
  if ((Test-Path -LiteralPath $f) -and (Select-String -LiteralPath $f -Pattern '"(ANTHROPIC_API_KEY|ANTHROPIC_AUTH_TOKEN|CLAUDE_CODE_OAUTH_TOKEN|apiKeyHelper)"' -Quiet)) {
    Bad "$f sets an API key, token or apiKeyHelper; Remote Control needs the claude.ai sign-in, so remove it"
  }
}

# 4. First-run trust for the folder (best effort: reads Claude Code's own state file).
$trust = 'unknown'
$stateFile = Join-Path $env:USERPROFILE '.claude.json'
if (Test-Path -LiteralPath $stateFile) {
  try {
    $projects = (Get-Content -Raw -LiteralPath $stateFile | ConvertFrom-Json).projects
    if ($projects) {
      $trust = 'no'
      foreach ($key in $folderFull, ($folderFull -replace '\\', '/')) {
        $p = $projects.PSObject.Properties | Where-Object { $_.Name -ieq $key } | Select-Object -First 1
        if ($p -and $p.Value.hasTrustDialogAccepted -eq $true) { $trust = 'yes' }
      }
    }
  } catch { $trust = 'unknown' }
}
switch ($trust) {
  'yes' { Good "folder trusted" }
  'no'  { Warn "folder not trusted yet (one-time step below)" }
  default { Warn "can't tell whether the folder is trusted; the start check below will" }
}

# 5. Chrome side, written the first time claude runs with --chrome.
$hostKey = 'HKCU:\Software\Google\Chrome\NativeMessagingHosts\com.anthropic.claude_code_browser_extension'
$edgeKey = 'HKCU:\Software\Microsoft\Edge\NativeMessagingHosts\com.anthropic.claude_code_browser_extension'
if ((Test-Path $hostKey) -or (Test-Path $edgeKey)) { Good 'Chrome connection set up' }
else { Warn 'Chrome connection not set up yet; the first run writes it (then restart Chrome)' }

function Show-FirstRun {
  Write-Host ''
  Write-Host 'One-time step, in a PowerShell window (the background copy cannot answer these questions):'
  Write-Host "  cd `"$folderFull`""
  Write-Host "  claude remote-control --chrome --spawn $spawn --name `"$Name`""
  Write-Host 'Answer y to "Trust ...?" and y to "Enable Remote Control?", wait for the link, then press Ctrl+C.'
  Write-Host 'If it says you are not signed in, run: claude auth login   (choose the claude.ai option)'
  Write-Host 'Chrome must be open with the Claude extension signed in to the same Claude account.'
}

if ($Check) {
  if ($trust -ne 'yes') { Show-FirstRun }
  Write-Host ''
  if ($script:problems -eq 0) { Write-Host 'Checks passed. Nothing was changed.'; exit 0 }
  Write-Host "$($script:problems) check(s) failed. Nothing was changed."; exit 1
}
if ($script:problems -gt 0) { Write-Host ''; Write-Host 'Not installing: fix the FAIL lines above first.'; exit 1 }

# Install.
Write-Host ''
Write-Host 'Install'
Stop-ClaudeRemote
New-Item -ItemType Directory -Force -Path $appDir | Out-Null
Copy-Item -LiteralPath (Join-Path $here 'run-claude-rc.ps1') -Destination $appDir -Force
[pscustomobject]@{ claude = $claude; folder = $folderFull; name = $Name; spawn = $spawn } |
  ConvertTo-Json | Set-Content -LiteralPath (Join-Path $appDir 'config.json') -Encoding UTF8
$wrapper = Join-Path $appDir 'run-claude-rc.ps1'
$psExe = Join-Path $PSHOME 'powershell.exe'
if (-not (Test-Path -LiteralPath $psExe)) { $psExe = (Get-Command powershell.exe).Source }
$psArgs = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$wrapper`""
$shell = New-Object -ComObject WScript.Shell
New-Item -ItemType Directory -Force -Path $startup | Out-Null
$lnk = $shell.CreateShortcut($shortcut)
$lnk.TargetPath = $psExe
$lnk.Arguments = $psArgs
$lnk.WorkingDirectory = $appDir
$lnk.WindowStyle = 7   # minimized; the script itself hides its window
$lnk.Description = 'Keeps Claude Code Remote Control running'
$lnk.Save()
Good "starts at logon (shortcut in your Startup folder)"

if ($trust -eq 'no') {
  Show-FirstRun
  Write-Host ''
  Write-Host 'Then run this installer again, or sign out and back in, to start it.'
  exit 0
}

# Start now and watch for the known first-run and sign-in errors.
$errLog = Join-Path $appDir 'claude-err.log'
$outLog = Join-Path $appDir 'claude-out.log'
Remove-Item -LiteralPath $errLog, $outLog -ErrorAction SilentlyContinue
Start-Process -FilePath $psExe -ArgumentList $psArgs -WindowStyle Hidden
Write-Host "Started; watching for $WaitSeconds seconds..."
$pattern = 'Workspace not trusted|got no answer|requires claude\.ai subscription auth|full-scope login token'
$log = ''
for ($i = 0; $i -lt $WaitSeconds; $i++) {
  Start-Sleep -Seconds 1
  $log = ((Get-Content -LiteralPath $outLog, $errLog -ErrorAction SilentlyContinue) -join "`n")
  if ($log -match $pattern) { break }
}
if ($log -match 'Workspace not trusted|got no answer') {
  Bad 'it stopped at a first-run question.'
  Stop-ClaudeRemote
  Show-FirstRun
  Write-Host ''
  Write-Host 'Then run this installer again.'
  exit 1
}
if ($log -match 'requires claude\.ai subscription auth|full-scope login token') {
  Bad 'Claude Code refused the sign-in for Remote Control.'
  Stop-ClaudeRemote
  Write-Host 'Run: claude auth login   (choose the claude.ai option), then run this installer again.'
  exit 1
}
$pidFile = Join-Path $appDir 'claude.pid'
$running = $false
if (Test-Path -LiteralPath $pidFile) {
  $running = [bool](Get-Process -Id ([int](Get-Content -LiteralPath $pidFile)) -ErrorAction SilentlyContinue)
}
if ($running) {
  Good "running after $WaitSeconds seconds"
  Write-Host ''
  Write-Host "Open claude.ai/code or the Claude app and look for the `"$Name`" session."
  Write-Host "Logs: $appDir"
} else {
  Bad 'not running. Last lines of the log:'
  Get-Content -LiteralPath (Join-Path $appDir 'runs.log') -Tail 3 -ErrorAction SilentlyContinue | ForEach-Object { "        $_" }
  if ($log) { ($log -split "`n") | Select-Object -Last 5 | ForEach-Object { "        $_" } }
  exit 1
}
