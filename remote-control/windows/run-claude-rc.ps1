# Keeps `claude remote-control` running for the signed-in Windows user. Started hidden at logon by
# the Startup-folder shortcut that Install-ClaudeRemote.ps1 makes. Settings come from config.json
# next to this file. Restarts claude whenever it exits, waiting 15 s at first and up to 10 minutes.
$ErrorActionPreference = 'Continue'
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$cfg = Get-Content -Raw -LiteralPath (Join-Path $dir 'config.json') | ConvertFrom-Json
$runsLog = Join-Path $dir 'runs.log'
$outLog = Join-Path $dir 'claude-out.log'
$errLog = Join-Path $dir 'claude-err.log'
$pidFile = Join-Path $dir 'claude.pid'

function Write-Run([string]$msg) {
  if ((Test-Path -LiteralPath $runsLog) -and (Get-Item -LiteralPath $runsLog).Length -gt 1MB) {
    Move-Item -LiteralPath $runsLog -Destination "$runsLog.old" -Force
  }
  Add-Content -LiteralPath $runsLog -Value ("{0:yyyy-MM-dd HH:mm:ss}  {1}" -f (Get-Date), $msg) -Encoding UTF8
}

# One copy per user session.
$created = $false
$mutex = New-Object System.Threading.Mutex($true, "Local\ClaudeRemoteControl-$env:USERNAME", [ref]$created)
if (-not $created) { exit 0 }

# Remote Control and --chrome need the claude.ai sign-in; these would switch claude to key auth.
foreach ($v in 'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN') {
  Remove-Item -LiteralPath "Env:\$v" -ErrorAction SilentlyContinue
}

$claudeArgs = @('remote-control', '--chrome', '--spawn', $cfg.spawn, '--name', ('"{0}"' -f $cfg.name))
$delay = 15
while ($true) {
  Write-Run ("start: {0} {1}  (in {2})" -f $cfg.claude, ($claudeArgs -join ' '), $cfg.folder)
  $started = Get-Date
  try {
    $p = Start-Process -FilePath $cfg.claude -ArgumentList $claudeArgs -WorkingDirectory $cfg.folder `
      -WindowStyle Hidden -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru
    Set-Content -LiteralPath $pidFile -Value $p.Id
    $p.WaitForExit()
    $code = $p.ExitCode
  } catch {
    $code = 'not started: ' + $_.Exception.Message
  }
  Remove-Item -LiteralPath $pidFile -ErrorAction SilentlyContinue
  # A run that lasted 10 minutes or more was healthy, so the next wait starts small again.
  if (((Get-Date) - $started).TotalMinutes -ge 10) { $delay = 15 }
  Write-Run ("exit: {0}; next try in {1}s" -f $code, $delay)
  Start-Sleep -Seconds $delay
  $delay = [Math]::Min($delay * 2, 600)
}
