#requires -Version 5.1
<#
.SYNOPSIS
    Install the OpenCode desktop app for the person running Perun setup.

.DESCRIPTION
    OpenCode's own setup is per user: it unpacks into
    %LOCALAPPDATA%\Programs\ai.opencode.desktop, registers the opencode://
    scheme and the Apps & features entry under HKCU, and works without an
    administrator. Perun's wizard therefore runs this script as the *original*
    user, never elevated: elevated, UAC can resolve to another account and the
    app would land in that account's profile, where the person who launched
    setup would never see it.

    This is the surface Perun's panel lives in (the plugin in
    packages\opencode-perun), which is why the wizard installs it at all.

    A copy that is already installed is left exactly as it is. The app updates
    itself, and Perun must not replace a newer build with the version it pins.

    The app's own command line, from its source:
        opencode-rune-setup.exe [--silent | /S] [--desktop-shortcut] [--launch]
                                [--dir <install folder>] [--log <file>]
    --silent installs without a window and neither launches the app nor writes
    a desktop shortcut unless asked, which is exactly what setup wants.

.PARAMETER LogFile
    Where to append what this script did. Defaults to ~/.perun/install-app.log,
    next to Perun's own runtime data and readable without elevation.

.NOTES
    Exit codes: 0 installed or already present, 1 failed (the reason is logged
    and printed; the rest of Perun setup carries on without the app).
#>
[CmdletBinding()]
param(
    [string]$LogFile = ''
)

$ErrorActionPreference = 'Stop'

$AppId         = 'ai.opencode.desktop'
$ExeName       = 'opencode-desktop.exe'
$AppVersion    = '2.7.0'
$InstallerName = 'opencode-desktop-win-x64.exe'
$Url           = 'https://opencode.ai/files/bin/2.7.0/opencode-desktop-win-x64.exe'
# Pinned to bytes, not to the "latest" redirect: the stable channel moves, and a
# setup that silently installs whatever is current is a setup nobody can verify.
# Verified against the publisher's own update feed
# (https://opencode.ai/update/api/latest/desktop/opencode/latest.yml, same file,
# sha512 DJd5aSvUOXEUzUjIl4gGVWdhKF5saNW3AkCzsebIivmqAiTE4pYhUII0YvxWL2ltbiOl6vmrnTeKqa6pTJgjZQ==).
$Sha256        = 'BA880E36B44B92181AD9F9FCC6A0D6E0899C2F28FE4D5DCAAD211F692CEE22A6'

if (-not $LogFile) {
    $LogFile = Join-Path $env:USERPROFILE '.perun\install-app.log'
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
    elseif ($Level -eq 'WARN') { Write-Host $line -ForegroundColor DarkYellow }
    else { Write-Host $line }
}

function Get-InstalledApp {
    # Same order as perun/chat_surface.py: the explicit override, then the folder
    # the app's own updater installs into, then PATH.
    $explicit = $env:PERUN_APP_EXE
    if ($explicit -and (Test-Path -LiteralPath $explicit)) { return $explicit }
    if ($env:LOCALAPPDATA) {
        $candidate = Join-Path $env:LOCALAPPDATA "Programs\$AppId\$ExeName"
        if (Test-Path -LiteralPath $candidate) { return $candidate }
    }
    $cmd = Get-Command $ExeName -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return ''
}

try {
    Write-Log "Checking for the OpenCode desktop app in $env:USERPROFILE ..."
    $present = Get-InstalledApp
    if ($present) {
        Write-Log "OpenCode desktop app already installed: $present (left as it is)"
        exit 0
    }

    $installer = Join-Path $env:TEMP $InstallerName
    Write-Log "Downloading the OpenCode desktop app $AppVersion ..."
    Invoke-WebRequest -Uri $Url -OutFile $installer -UseBasicParsing

    $actual = (Get-FileHash -Path $installer -Algorithm SHA256).Hash
    if ($actual -ne $Sha256) {
        throw "SHA256 mismatch for $InstallerName`: expected $Sha256, got $actual"
    }
    Write-Log "SHA256 verified for $InstallerName"

    Write-Log "Installing the OpenCode desktop app for $env:USERNAME (per user, no elevation) ..."
    $appLog = Join-Path (Split-Path -Parent $LogFile) 'opencode-setup.log'
    $proc = Start-Process -FilePath $installer -Wait -PassThru -NoNewWindow -ArgumentList @(
        '--silent'
        '--log'
        "`"$appLog`""
    )
    Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue

    # Trust the installed folder, not the exit code: a setup can return non-zero
    # (a restart request, a file it moved aside) after installing anyway, and
    # reporting that as a failure would be wrong twice. The code only decorates
    # the log.
    $app = Get-InstalledApp
    if (-not $app) {
        throw "the app's setup exited with code $($proc.ExitCode) and installed nothing (see $appLog)"
    }
    if ($proc.ExitCode -ne 0) {
        Write-Log "the app's setup exited with code $($proc.ExitCode), but the app is installed" -Level 'WARN'
    }
    Write-Log "OpenCode desktop app installed at $app"
    Write-Log "Perun's panel appears there once the app is trusted (it asks on first launch)."
    exit 0
} catch {
    if ($installer -and (Test-Path -LiteralPath $installer)) {
        Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue
    }
    Write-Log "Could not install the OpenCode desktop app: $($_.Exception.Message)" -Level 'ERROR'
    Write-Log "Install it by hand from https://opencode.ai/download - Perun works without it." -Level 'ERROR'
    exit 1
}
