$ErrorActionPreference = 'Stop'
# A session without the profile's `dev` function (a host started with -Command or -File skips it) can still run
# `dev set <name>`: the script it prints only sets $env: variables and the location, which outlive this script.
if ($args.Count -ge 2 -and $args[0] -eq 'set' -and "$($args[1])" -notlike '-*' -and $args -notcontains '--shell') {
    $Script = & "$PSScriptRoot\runtime.ps1" --dev @args --shell pwsh
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
    if ($Script) {
        Invoke-Expression (@($Script) -join "`n")
    }
    exit 0
}
if ($MyInvocation.ExpectingInput) {
    $input | & "$PSScriptRoot\runtime.ps1" --dev @args
}
else {
    & "$PSScriptRoot\runtime.ps1" --dev @args
}
exit $LASTEXITCODE
