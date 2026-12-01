# Generic PowerShell environment. Sourced from ~/.psrc.ps1 (written by `dev init`).
# Work-specific setup lives in a private hook sourced at the very end, if present.

$DevScripts = Split-Path $PSScriptRoot -Parent
$SETUP = Join-Path $DevScripts "setup"
$env:PATH = "$DevScripts;$env:PATH"
$DevPrivateRoot = $HOME
$DevStartupDirectory = "$PWD"
$DevSuperproject = $null
$DevCanonicalRoots = @()
foreach ($DevCanonical in @((Join-Path $HOME '.dev_cli'), (Join-Path $HOME 'dev_cli'))) {
  if (Test-Path -LiteralPath $DevCanonical) {
    $DevCanonicalRoots += (Resolve-Path -LiteralPath $DevCanonical).Path
  }
}
$DevContextual = (Resolve-Path -LiteralPath $DevScripts).Path -notin $DevCanonicalRoots -or
  $env:DEV_CONFIG_OVERRIDE
if (-not $DevContextual) {
  $DevSuperproject = $null | & git -C "$DevScripts" rev-parse --show-superproject-working-tree 2>$null
  if ($LASTEXITCODE -eq 0 -and $DevSuperproject) {
    $DevPrivateRoot = (Resolve-Path -LiteralPath $DevSuperproject).Path
  }
  $DevCwdRoot = $null | & git -C "$PWD" rev-parse --show-toplevel 2>$null
  if ($DevCwdRoot -and
      (Resolve-Path -LiteralPath $DevCwdRoot).Path -notin @($HOME, $DevPrivateRoot, $DevScripts)) {
    $DevCwdCommon = $null | & git -C "$PWD" rev-parse --path-format=absolute --git-common-dir 2>$null
    foreach ($DevAnchor in @($DevScripts, $DevPrivateRoot, $HOME)) {
      $DevAnchorCommon = $null | & git -C $DevAnchor rev-parse --path-format=absolute --git-common-dir 2>$null
      if ($DevCwdCommon -and $DevCwdCommon -eq $DevAnchorCommon) {
        $DevContextual = $true
        break
      }
    }
  }
}
if ($DevContextual) {
  $DevPrivateRoot = & "$DevScripts\dev.ps1" config context --field privateRoot
  if ($LASTEXITCODE -ne 0) {
    throw 'Could not resolve the private checkout'
  }
}
Remove-Variable DevCanonical, DevCanonicalRoots, DevSuperproject

# Startup answers from `dev` are cached until DEVCONFIG or a config file changes,
# so warm shells start without launching Python.
$DevCacheFile = Join-Path $HOME '.dev_temp\dev_cli\profile-cache.json'
$DevCache = @{}
if (Test-Path -LiteralPath $DevCacheFile) {
  try {
    (Get-Content -LiteralPath $DevCacheFile -Raw | ConvertFrom-Json).PSObject.Properties |
      ForEach-Object { $DevCache[$_.Name] = $_.Value }
  }
  catch {}
}
function Invoke-DevCached {
  param([Parameter(Mandatory)][string[]]$Arguments, [string]$ErrorMessage)
  if ($DevContextual -or $env:DEV_CONFIG_OVERRIDE -or "$PWD" -ne $DevStartupDirectory) {
    $Value = & "$DevScripts\dev.ps1" @Arguments
    if ($LASTEXITCODE -ne 0) {
      throw $ErrorMessage
    }
    return $Value
  }
  $Stamp = foreach ($File in @((Join-Path $DevScripts 'dev_config.json'),
                               (Join-Path $DevPrivateRoot 'dev_config.json'))) {
    if (Test-Path -LiteralPath $File) { (Get-Item -LiteralPath $File).LastWriteTimeUtc.Ticks }
  }
  $Key = (@($DevScripts, $env:DEVCONFIG) + $Arguments + $Stamp) -join '|'
  if ($DevCache.ContainsKey($Key)) {
    return $DevCache[$Key]
  }
  $Value = & "$DevScripts\dev.ps1" @Arguments
  if ($LASTEXITCODE -ne 0) {
    throw $ErrorMessage
  }
  $DevCache[$Key] = $Value
  New-Item -ItemType Directory -Force -Path (Split-Path $DevCacheFile) | Out-Null
  $DevCache | ConvertTo-Json -Compress | Set-Content -LiteralPath $DevCacheFile -Encoding utf8
  return $Value
}

# `dev set <name>` prints PowerShell that must run in this session, so the
# `dev` function evaluates it; every other command goes straight to dev.ps1.
function dev {
  if ($args.Count -ge 2 -and $args[0] -eq 'set' -and "$($args[1])" -notlike '-*') {
    $Script = Invoke-DevCached (@($args) + '--shell', 'pwsh') -ErrorMessage "dev set $($args[1]) failed"
    if ($Script) {
      Invoke-Expression (@($Script) -join "`n")
    }
    return
  }
  if ($MyInvocation.ExpectingInput) {
    $input | & "$DevScripts\dev.ps1" @args
  }
  else {
    & "$DevScripts\dev.ps1" @args
  }
}

. $SETUP\install_winget.ps1
. $SETUP\install_prompt.ps1
. $SETUP\install_ghcli.ps1
. $SETUP\install_golang.ps1
. $SETUP\install_llvm.ps1
. $SETUP\install_chocolatey.ps1
. $SETUP\install_zoxide.ps1
. $SETUP\install_fzf.ps1
. $SETUP\install_pwsh.ps1

$DevPython = Invoke-DevCached python, path -ErrorMessage "Could not provision the configured Python runtime"
if (-not (Test-Path -LiteralPath $DevPython)) {
  $DevCache.Clear()
  $DevPython = Invoke-DevCached python, path -ErrorMessage "Could not provision the configured Python runtime"
}
$env:PATH = "$DevPython;$DevScripts;$env:PATH"

if (-not $env:DEVCONFIG) {
  $env:DEVCONFIG = "example-machine"
}
$env:DEV = Invoke-DevCached repo, root -ErrorMessage "Could not read workspaceRoots for DEVCONFIG=$env:DEVCONFIG"
if (-not $env:DEV_PROMPT_USER) {
  $ConfiguredUsername = Invoke-DevCached config, get, identity.username -ErrorMessage "Could not read identity.username"
  if ($ConfiguredUsername) {
    $env:DEV_PROMPT_USER = $ConfiguredUsername
  }
}

# Skills and instructions in the default AI profile load in every Copilot session;
# `ai --profile <name>` replaces them for that launch.
$DevAiDefault = Join-Path $DevPrivateRoot 'dev_ai\default'
if (Test-Path -LiteralPath $DevAiDefault -PathType Container) {
  $env:COPILOT_SKILLS_DIRS = Join-Path $DevAiDefault 'skills'
  $env:COPILOT_CUSTOM_INSTRUCTIONS_DIRS = $DevAiDefault
}

# Private, work-specific setup -- runs last so it can override anything above.
$WorkEnv = "$DevPrivateRoot\dev_env\env_windows.ps1"
if (Test-Path $WorkEnv) {
  . $WorkEnv
}
