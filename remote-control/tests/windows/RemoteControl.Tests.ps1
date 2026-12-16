# Installs, runs, restarts and removes the Windows Remote Control launcher (../../windows) on a
# throwaway Windows machine, with a stub claude.exe in place of the real one.
# Run on Windows with Pester 5, from remote-control/: Invoke-Pester tests/windows
# The installer runs under Windows PowerShell 5.1, like a stock Windows PC. It writes one real
# shortcut to the Startup folder of the account running the tests and removes it after each test.

BeforeAll {
  Import-Module (Join-Path $PSScriptRoot 'helpers/TestHelpers.psm1') -Force
  $kit = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
  $script:installer = Join-Path $kit 'windows/Install-ClaudeRemote.ps1'
  $base = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [IO.Path]::GetTempPath() }
  $script:root = Join-Path $base ("claude-rc-tests-" + [guid]::NewGuid().ToString('N').Substring(0, 8))
  $script:stubDir = Join-Path $root 'bin'
  $script:stub = Join-Path $stubDir 'claude.exe'
  New-StubExe -Source (Join-Path $PSScriptRoot 'stubs/claude-stub.cs') -OutFile $stub
  $script:argsFile = Join-Path $root 'claude-args.jsonl'

  # Paths are fixed here, once: an It block can read BeforeAll's variables but can't see ones that a
  # helper function assigns while the test runs. Reset-Sandbox only empties and refills them.
  $script:homeDir = Join-Path $root 'home'
  $script:localDir = Join-Path $root 'local'
  $script:appDir = Join-Path $localDir 'ClaudeRemote'
  New-Item -ItemType Directory -Force -Path (Join-Path $homeDir 'work') | Out-Null
  $script:folder = (Get-Item -LiteralPath (Join-Path $homeDir 'work')).FullName.TrimEnd('\')

  # Ask Windows PowerShell, with the sandbox's environment, where the installer will put its
  # Startup shortcut, so the tests look in the same place.
  $probe = Join-Path $root 'startup-folder.ps1'
  "[Environment]::GetFolderPath('Startup', 'DoNotVerify')" | Set-Content -LiteralPath $probe
  $p = Invoke-PS51 -File $probe -Env @{ USERPROFILE = $homeDir; LOCALAPPDATA = $localDir }
  $script:shortcut = Join-Path $p.Output.Trim() 'Claude Remote Control.lnk'
  Write-Host "Startup shortcut under test: $shortcut"

  function script:Reset-Sandbox([string]$Trust = 'true') {
    foreach ($d in $homeDir, $localDir) { Remove-Item -LiteralPath $d -Recurse -Force -ErrorAction SilentlyContinue }
    New-Item -ItemType Directory -Force -Path $folder, $localDir | Out-Null
    Remove-Item -LiteralPath $argsFile -ErrorAction SilentlyContinue
    if ($Trust -ne 'none') {
      $state = @{ projects = @{ $folder = @{ hasTrustDialogAccepted = ($Trust -eq 'true') } } }
      $state | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $homeDir '.claude.json') -Encoding UTF8
    }
  }

  function script:Invoke-Installer([string[]]$Arguments = @(), [hashtable]$Env = @{}) {
    $e = @{
      USERPROFILE           = $homeDir
      LOCALAPPDATA          = $localDir
      PATH                  = "$stubDir;$env:PATH"
      CLAUDE_STUB_ARGS_FILE = $argsFile
      CLAUDE_STUB_MODE      = 'ok'
      CLAUDE_STUB_VERSION   = '2.1.300'
    }
    foreach ($k in $Env.Keys) { $e[$k] = $Env[$k] }
    $all = @('-Folder', $folder, '-Name', 'Test PC one', '-WaitSeconds', '6') + $Arguments
    $r = Invoke-PS51 -File $installer -Arguments $all -Env $e
    Write-Host $r.Output
    $r
  }

  function script:Get-StubProcess { Get-Process claude -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $stub } }
  function script:Get-WrapperProcess {
    Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe'" | Where-Object { $_.CommandLine -like '*run-claude-rc.ps1*' }
  }
}


Describe 'Install-ClaudeRemote.ps1' {
  AfterEach {
    Invoke-Installer -Arguments @('-Uninstall') | Out-Null
    Get-WrapperProcess | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Get-StubProcess | Stop-Process -Force -ErrorAction SilentlyContinue
  }

  AfterAll {
    Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
  }

  It '-Check passes when everything is in place and changes nothing' {
    Reset-Sandbox
    $r = Invoke-Installer -Arguments @('-Check')
    $r.Code | Should -Be 0
    $r.Output | Should -Match 'Checks passed\. Nothing was changed\.'
    Test-Path -LiteralPath $shortcut | Should -BeFalse
    Test-Path -LiteralPath $appDir | Should -BeFalse
  }

  It 'refuses a Claude Code older than 2.1.273' {
    Reset-Sandbox
    $r = Invoke-Installer -Arguments @('-Check') -Env @{ CLAUDE_STUB_VERSION = '2.1.200' }
    $r.Code | Should -Be 1
    $r.Output | Should -Match 'older than 2\.1\.273'
  }

  It 'refuses an API key in Claude settings and installs nothing' {
    Reset-Sandbox
    New-Item -ItemType Directory -Force -Path (Join-Path $homeDir '.claude') | Out-Null
    '{"env": {"ANTHROPIC_API_KEY": "x"}}' | Set-Content -LiteralPath (Join-Path $homeDir '.claude/settings.json')
    $r = Invoke-Installer
    $r.Code | Should -Be 1
    Test-Path -LiteralPath $shortcut | Should -BeFalse
  }

  It 'installs, starts claude with the right arguments, and keeps the session name whole' {
    Reset-Sandbox
    $r = Invoke-Installer
    $r.Code | Should -Be 0
    $r.Output | Should -Match 'running after 6 seconds'
    Test-Path -LiteralPath $shortcut | Should -BeTrue
    (Get-Content -Raw -LiteralPath (Join-Path $appDir 'config.json') | ConvertFrom-Json).spawn | Should -Be 'same-dir'
    @(Get-StubProcess).Count | Should -Be 1
    $rc = Get-Content -LiteralPath $argsFile | ForEach-Object { , ($_ | ConvertFrom-Json) } | Where-Object { $_[0] -eq 'remote-control' } | Select-Object -Last 1
    ($rc -join '|') | Should -Be 'remote-control|--chrome|--spawn|same-dir|--name|Test PC one'
  }

  It 'starts claude again after it exits' {
    Reset-Sandbox
    (Invoke-Installer).Code | Should -Be 0
    $first = (Get-StubProcess).Id
    Stop-Process -Id $first -Force
    $restarted = Wait-Until -Seconds 40 { Get-StubProcess | Where-Object { $_.Id -ne $first } }
    $restarted | Should -Not -BeNullOrEmpty
    (Get-Content -LiteralPath (Join-Path $appDir 'runs.log') | Select-String '^\S+ \S+  start:').Count | Should -BeGreaterOrEqual 2
  }

  It 'runs only one copy when started twice' {
    Reset-Sandbox
    (Invoke-Installer).Code | Should -Be 0
    $lnk = (New-Object -ComObject WScript.Shell).CreateShortcut($shortcut)
    Start-Process -FilePath $lnk.TargetPath -ArgumentList $lnk.Arguments -WindowStyle Hidden
    Start-Sleep -Seconds 5
    @(Get-StubProcess).Count | Should -Be 1
  }

  It 'enables but does not start when the folder is not trusted yet' {
    Reset-Sandbox -Trust 'false'
    $r = Invoke-Installer
    $r.Code | Should -Be 0
    Test-Path -LiteralPath $shortcut | Should -BeTrue
    @(Get-StubProcess).Count | Should -Be 0
    $r.Output | Should -Match 'Enable Remote Control\?'
  }

  It 'stops and explains when claude says the workspace is not trusted' {
    Reset-Sandbox
    $r = Invoke-Installer -Env @{ CLAUDE_STUB_MODE = 'untrusted' }
    $r.Code | Should -Be 1
    $r.Output | Should -Match 'first-run question'
    @(Get-WrapperProcess).Count | Should -Be 0
  }

  It 'stops and explains when the first-run question got no answer' {
    Reset-Sandbox
    $r = Invoke-Installer -Env @{ CLAUDE_STUB_MODE = 'noanswer' }
    $r.Code | Should -Be 1
    $r.Output | Should -Match 'first-run question'
  }

  It 'stops and explains a sign-in refusal' {
    Reset-Sandbox
    $r = Invoke-Installer -Env @{ CLAUDE_STUB_MODE = 'keyauth' }
    $r.Code | Should -Be 1
    $r.Output | Should -Match 'claude auth login'
    @(Get-WrapperProcess).Count | Should -Be 0
  }

  It 'uses one worktree per session when the folder is a git repo with a commit' {
    Reset-Sandbox
    git -C $folder init -q
    git -C $folder -c user.name=test -c user.email=test@example.invalid commit -q --allow-empty -m init
    (Invoke-Installer).Code | Should -Be 0
    (Get-Content -Raw -LiteralPath (Join-Path $appDir 'config.json') | ConvertFrom-Json).spawn | Should -Be 'worktree'
  }

  It '-Uninstall stops everything and removes the shortcut, leaving the work folder' {
    Reset-Sandbox
    (Invoke-Installer).Code | Should -Be 0
    $r = Invoke-Installer -Arguments @('-Uninstall')
    $r.Code | Should -Be 0
    Test-Path -LiteralPath $shortcut | Should -BeFalse
    Test-Path -LiteralPath $appDir | Should -BeFalse
    Test-Path -LiteralPath $folder | Should -BeTrue
    (Wait-Until -Seconds 10 { -not (Get-StubProcess) -and -not (Get-WrapperProcess) }) | Should -BeTrue
  }
}
