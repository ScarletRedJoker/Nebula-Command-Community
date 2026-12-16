# Shared helpers for the Windows script tests (tests/windows). Windows only.

# Compile a C# file into a console .exe, so a test can stand in for a real program (claude.exe,
# ollama.exe, ...) with a process name that scripts can find and stop like the real one.
function New-StubExe {
  param([Parameter(Mandatory)][string]$Source, [Parameter(Mandatory)][string]$OutFile)
  New-Item -ItemType Directory -Force -Path (Split-Path -Parent $OutFile) | Out-Null
  # The .NET Framework compiler ships with every Windows; PowerShell 7's Add-Type can't build an .exe.
  $csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
  if (-not (Test-Path -LiteralPath $csc)) { throw "csc.exe not found at $csc" }
  $log = & $csc /nologo /target:exe "/out:$OutFile" /reference:System.Core.dll $Source 2>&1 | Out-String
  if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $OutFile)) { throw "stub build failed: $log" }
}

# Run a script under Windows PowerShell 5.1 (what a stock Windows 10/11 PC has) in a child process,
# with extra environment variables. Returns @{ Code; Output }.
function Invoke-PS51 {
  param([Parameter(Mandatory)][string]$File, [string[]]$Arguments = @(), [hashtable]$Env = @{})
  $saved = @{}
  foreach ($k in $Env.Keys) { $saved[$k] = [Environment]::GetEnvironmentVariable($k); [Environment]::SetEnvironmentVariable($k, $Env[$k]) }
  try {
    $out = & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $File @Arguments 2>&1 | Out-String
    $code = $LASTEXITCODE
  } finally {
    foreach ($k in $saved.Keys) { [Environment]::SetEnvironmentVariable($k, $saved[$k]) }
  }
  [pscustomobject]@{ Code = $code; Output = $out }
}

# Wait until a condition is true or the time runs out. Returns the last result.
function Wait-Until {
  param([Parameter(Mandatory)][scriptblock]$Condition, [int]$Seconds = 30)
  $deadline = (Get-Date).AddSeconds($Seconds)
  do { $r = & $Condition; if ($r) { return $r }; Start-Sleep -Milliseconds 500 } while ((Get-Date) -lt $deadline)
  return $r
}

Export-ModuleMember -Function New-StubExe, Invoke-PS51, Wait-Until
