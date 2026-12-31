#requires -Version 5.1
<#
.SYNOPSIS
    Install Hex, the local dictation app, for the person running Perun setup.

.DESCRIPTION
    Hex (anoma.ly/hex, MIT licensed) is free, offline voice dictation: hold a
    shortcut, speak, and it types into whichever field has focus. That is
    exactly why Perun ships it and has no code that calls it - the orchestrator
    chat's composer is a textarea, so dictation already works there, and the
    dashboard only has to say that the shortcut exists.

    Hex's own install is per user and self-updating: %APPDATA%\hex holds
    current-version, versions\<version>\hex.exe, bin\hex.com and install.json,
    and the app keeps itself current from the Anomaly release service after
    checking a manifest and the executable's Authenticode signature. Perun's
    wizard therefore runs this script as the *original* user (the same reason as
    the OpenCode app: HKCU and the user's PATH, and UAC can resolve to another
    account), installs one pinned version, and leaves an installed copy alone.

    The download is pinned to bytes rather than to the moving stable channel, and
    the publisher makes that easy: the release service is content addressed, so
    the URL *is* the SHA256 (anoma.ly/release/hex/files/<sha256>/HexSetup.exe) and
    the bytes cannot change under the same URL. 3.9.1 was the stable release in
    that manifest when this was pinned.

    HexSetup.exe is an Inno Setup 6.7 installer requesting asInvoker, so its
    silent switches are Inno's own, not the OpenCode app's:
        /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /LOG="<file>"
    It installs into %APPDATA%\hex, adds a Start Menu shortcut and puts
    %APPDATA%\hex\bin on the user's PATH, and under /VERYSILENT it starts nothing.

.PARAMETER LogFile
    Where to append what this script did. Defaults to ~/.perun/install-hex.log,
    next to Perun's own runtime data and readable without elevation.

.NOTES
    Exit codes: 0 installed or already present, 1 failed (the reason is logged
    and printed; the rest of Perun setup carries on without dictation).
#>
[CmdletBinding()]
param(
    [string]$LogFile = ''
)

$ErrorActionPreference = 'Stop'

$HexVersion    = '3.9.1'
$Sha256        = '3c32fbaf076421272056e8e99f5c5b9d7a02e34b38e813858f7b66b408ce95ad'
$Url           = "https://anoma.ly/release/hex/files/$Sha256/HexSetup.exe"
$InstallerName = 'HexSetup.exe'

if (-not $LogFile) {
    $LogFile = if ($env:USERPROFILE) {
        Join-Path $env:USERPROFILE '.perun\install-hex.log'
    } else {
        Join-Path $env:TEMP 'install-hex.log'
    }
}

function Write-Log {
    param([string]$Message, [string]$Level = 'INFO')
    $line = "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] [$Level] $Message"
    try {
        $dir = Split-Path -Parent $LogFile
        if ($dir -and -not (Test-Path -LiteralPath $dir)) {
            New-Item -ItemType Directory -Force -Path $dir | Out-Null
        }
        Add-Content -Path $LogFile -Value $line -ErrorAction SilentlyContinue
    } catch {}
    if ($Level -eq 'ERROR') { Write-Host $line -ForegroundColor Red }
    elseif ($Level -eq 'WARN') { Write-Host $line -ForegroundColor Yellow }
    else { Write-Host $line }
}

function Get-LogDir {
    $dir = Split-Path -Parent $LogFile
    if ($dir) { return $dir }
    return $env:TEMP
}

function Get-HexRoot {
    # Same lookup as perun/dictation.py: the override, then Hex's own support
    # folder, so the wizard and Perun never disagree about whether it is there.
    if ($env:PERUN_HEX_ROOT) { return $env:PERUN_HEX_ROOT }
    if ($env:APPDATA) { return (Join-Path $env:APPDATA 'hex') }
    return ''
}

function Get-InstalledHex {
    # The receipt Hex's own updater reads, *and* the executable it names: a
    # current-version left behind by a manual delete is not an install.
    $root = Get-HexRoot
    if (-not $root) { return '' }
    $pointer = Join-Path $root 'current-version'
    if (-not (Test-Path -LiteralPath $pointer)) { return '' }
    $version = ''
    try {
        $version = (@(Get-Content -LiteralPath $pointer -ErrorAction Stop) | Select-Object -First 1)
    } catch { return '' }
    if (-not $version) { return '' }
    $version = $version.Trim()
    # The same shape Hex's installer accepts before it names a directory with it.
    if ($version -notmatch '^[0-9A-Za-z][0-9A-Za-z.+_-]{0,127}$') { return '' }
    $exe = Join-Path $root "versions\$version\hex.exe"
    if (Test-Path -LiteralPath $exe) { return $exe }
    return ''
}

try {
    Write-Log "Checking for Hex in $(Get-HexRoot) ..."
    $present = Get-InstalledHex
    if ($present) {
        Write-Log "Hex already installed: $present (left as it is)"
        exit 0
    }

    $installer = Join-Path $env:TEMP $InstallerName
    Write-Log "Downloading Hex $HexVersion ..."
    Invoke-WebRequest -Uri $Url -OutFile $installer -UseBasicParsing -TimeoutSec 600

    $actual = (Get-FileHash -Path $installer -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $Sha256) {
        throw "SHA256 mismatch for $InstallerName`: expected $Sha256, got $actual"
    }
    Write-Log "SHA256 verified for $InstallerName"

    $setupLog = Join-Path (Get-LogDir) 'hex-setup.log'
    Write-Log "Installing Hex for $env:USERNAME (per user, no elevation) ..."
    $proc = Start-Process -FilePath $installer -Wait -PassThru -NoNewWindow -ArgumentList @(
        '/VERYSILENT'
        '/SUPPRESSMSGBOXES'
        '/NORESTART'
        "/LOG=`"$setupLog`""
    )
    Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue

    # Trust the installed folder, not the exit code: Inno can return non-zero
    # (a restart request, a locked file it moved aside) after installing anyway,
    # and reporting that as a failure would be wrong twice.
    $app = Get-InstalledHex
    if (-not $app) {
        throw "Hex setup exited with code $($proc.ExitCode) and installed nothing (see $setupLog)"
    }
    if ($proc.ExitCode -ne 0) {
        Write-Log "Hex setup exited with code $($proc.ExitCode), but the app is installed" -Level 'WARN'
    }
    Write-Log "Hex installed: $app (version $HexVersion)"
    Write-Log "Hold your Hex shortcut in Perun's orchestrator chat to dictate into the composer."
    exit 0
} catch {
    if ($installer -and (Test-Path -LiteralPath $installer)) {
        Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue
    }
    Write-Log "Could not install Hex: $($_.Exception.Message)" -Level 'ERROR'
    Write-Log "Install it by hand from https://anoma.ly/hex - Perun works without it." -Level 'ERROR'
    exit 1
}
