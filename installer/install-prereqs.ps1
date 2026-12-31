#requires -Version 5.1
<#
.SYNOPSIS
    Install Perun prerequisites and finish Perun machine setup.

.DESCRIPTION
    Called by the Inno Setup installer after files are extracted.
    It can install Python, git, the OpenCode CLI, and Ollama if they are
    missing, then install Perun's Python dependencies and run the machine
    installer.

    The OpenCode desktop app is deliberately *not* here: its setup is per user
    and must not be elevated, so it runs from ``install-app.ps1`` as the
    original user while this script runs as the administrator.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$PerunDir,

    [switch]$InstallPython,
    [switch]$InstallGit,
    [switch]$InstallNodeJS,
    [switch]$InstallOpencode,
    [switch]$InstallOllama,
    [switch]$SkipMachineInstall
)

$ErrorActionPreference = 'Stop'

$StateFile = Join-Path $PerunDir '.perun-installer-state.json'
$LogFile   = Join-Path $PerunDir 'installer.log'

function Write-Log {
    param([string]$Message, [string]$Level = 'INFO')
    $line = "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] [$Level] $Message"
    Add-Content -Path $LogFile -Value $line -ErrorAction SilentlyContinue
    if ($Level -eq 'ERROR') { Write-Host $line -ForegroundColor Red }
    elseif ($Level -eq 'WARN') { Write-Host $line -ForegroundColor DarkYellow }
    else { Write-Host $line }
}

$state = @{
    perun_dir = $PerunDir
    python = ''
    git = ''
    node = ''
    opencode = ''
    ollama = ''
}

# SHA256 hashes for installer binaries downloaded by this script.
# Update these whenever the download URL or version changes.
$DownloadHashes = @{
    'python-3.12.10-amd64.exe' = '67B5635E80EA51072B87941312D00EC8927C4DB9BA18938F7AD2D27B328B95FB'
    'Git-2.56.0.2-64-bit.exe'  = '52188F917B378F00C70EC136BCF090005F30D44FBC4EBA0BCE759CC6592D60F6'
    'node-v22.14.0-x64.msi'    = '2c0cc97ec64c1e4111362e1e32e0547fd870e4d9c79ec844c117da583f21b386'
    'opencode-windows-x64.zip' = 'F4C6984BF4C2A1992DDABA521FFB6D2010928257B625A73C503F7F793C0DD7FA'
    'OllamaSetup-v0.40.5.exe'  = 'EA0B50685D382BC0AF164ABDBF9B41BD89ABB98DE14FC51E4890A7176757A519'
}

function Assert-InstallerHash {
    param([string]$FilePath)
    $name = Split-Path -Leaf $FilePath
    $expected = $DownloadHashes[$name]
    if (-not $expected) { return }
    if ($expected -eq 'TBD') {
        Write-Log "No SHA256 recorded for $name; skipping verification" -Level 'WARN'
        return
    }
    $actual = (Get-FileHash -Path $FilePath -Algorithm SHA256).Hash
    if ($actual -ne $expected) {
        throw "SHA256 mismatch for $name`: expected $expected, got $actual"
    }
    Write-Log "SHA256 verified for $name"
}

function Save-State {
    $state | ConvertTo-Json -Depth 4 | Set-Content -Path $StateFile -Encoding UTF8
}

function Add-ToPath {
    param([string]$Dir, [string]$Scope = 'Machine')
    if (-not (Test-Path -LiteralPath $Dir)) { return }
    $key = if ($Scope -eq 'Machine') { 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Environment' } else { 'HKCU:\Environment' }
    $current = (Get-ItemProperty -Path $key -Name 'Path' -ErrorAction SilentlyContinue).Path
    if ($current -like "*$Dir*") { return }
    $new = "$Dir;$current"
    Set-ItemProperty -Path $key -Name 'Path' -Value $new
    # Refresh the current process environment.
    [Environment]::SetEnvironmentVariable('Path', $new, $Scope)
}

function Set-EnvVar {
    param([string]$Name, [string]$Value, [string]$Scope = 'Machine')
    $key = if ($Scope -eq 'Machine') { 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Environment' } else { 'HKCU:\Environment' }
    Set-ItemProperty -Path $key -Name $Name -Value $Value
    [Environment]::SetEnvironmentVariable($Name, $Value, $Scope)
}

function Get-EnvVar {
    param([string]$Name, [string]$Scope = 'Machine')
    $key = if ($Scope -eq 'Machine') { 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Environment' } else { 'HKCU:\Environment' }
    (Get-ItemProperty -Path $key -Name $Name -ErrorAction SilentlyContinue).$Name
}

function Find-OnPath {
    param([string]$Name)
    $cmd = Get-Command $Name -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return ''
}

function Test-Python {
    $py = Find-OnPath 'python'
    if (-not $py) { return '' }
    try {
        $ver = & $py -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($ver -and [version]$ver -ge [version]'3.10') { return $py }
    } catch {}
    return ''
}

function Test-PerunDependencies {
    <#
        Check that every runtime dependency in requirements.txt is importable.
        A failed `pip install` during setup otherwise leaves a service that
        dies at startup with `ModuleNotFoundError` in a hidden console.
    #>
    param([string]$PythonExe)
    if (-not $PythonExe) { return $false }
    $code = 'import importlib.metadata as md,sys; ns="fastapi uvicorn starlette httpx fastmcp numpy pydantic psutil PyYAML cryptography croniter tzdata".split(); miss=[n for n in ns if not any(d.metadata.get("Name","").lower()==n.lower() for d in md.distributions(name=n))]; print(" ".join(miss)); sys.exit(1 if miss else 0)'
    try {
        $missing = & $PythonExe -c $code 2>$null
    } catch {
        Write-Log "Could not run $PythonExe to verify dependencies" -Level 'ERROR'
        return $false
    }
    if ($LASTEXITCODE -eq 0) { return $true }
    Write-Log "Missing Python packages: $missing" -Level 'WARN'
    return $false
}

function Invoke-Pip {
    <#
        Run `pip install` and record its output in the installer log. The
        [Run] entry is hidden, so without this a failure only shows a bare
        exit code.
    #>
    param([string]$PythonExe, [string]$Requirements, [switch]$User)
    $pipArgs = @('-m', 'pip', 'install', '--no-input', '--disable-pip-version-check',
                 '-r', $Requirements)
    if ($User) { $pipArgs += '--user' }
    try {
        $output = & $PythonExe @pipArgs 2>&1
        $rc = $LASTEXITCODE
    } catch {
        Write-Log "Could not run $PythonExe -m pip: $($_.Exception.Message)" -Level 'ERROR'
        return 1
    }
    foreach ($line in @($output)) {
        if ("$line".Trim()) { Write-Log "pip: $line" }
    }
    return $rc
}

function Install-Python {
    $url = 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe'
    $installer = Join-Path $env:TEMP 'python-3.12.10-amd64.exe'

    Write-Log "Downloading Python 3.12.10 ..."
    Invoke-WebRequest -Uri $url -OutFile $installer -UseBasicParsing
    Assert-InstallerHash -FilePath $installer

    Write-Log "Installing Python (all users, default location) ..."
    $args = @(
        '/quiet'
        'InstallAllUsers=1'
        'PrependPath=1'
        'Include_test=0'
        'Include_launcher=0'
    )
    $proc = Start-Process -FilePath $installer -ArgumentList $args -Wait -PassThru -NoNewWindow
    if ($proc.ExitCode -ne 0) { throw "Python installer exited with code $($proc.ExitCode)" }

    # Default install location for Python 3.12 all-users is predictable.
    $py = 'C:\Program Files\Python312\python.exe'
    if (-not (Test-Path -LiteralPath $py)) {
        # Allow for a different default directory by searching PATH.
        $py = Find-OnPath 'python'
        if (-not $py) { throw "python.exe not found after install" }
    }
    Set-EnvVar -Name 'PERUN_PYTHON' -Value $py -Scope 'Machine'
    $state.python = $py
    Write-Log "Python installed at $py"
}

function Test-Git {
    return Find-OnPath 'git'
}

function Install-Git {
    $target = Join-Path $PerunDir 'Git'
    $url = 'https://github.com/git-for-windows/git/releases/download/v2.56.0.windows.2/Git-2.56.0.2-64-bit.exe'
    $installer = Join-Path $env:TEMP 'Git-2.56.0.2-64-bit.exe'

    Write-Log "Downloading Git for Windows ..."
    Invoke-WebRequest -Uri $url -OutFile $installer -UseBasicParsing
    Assert-InstallerHash -FilePath $installer

    Write-Log "Installing Git to $target ..."
    $args = @(
        '/VERYSILENT'
        '/NORESTART'
        '/NOCANCEL'
        '/SP-'
        "/DIR=`"$target`""
    )
    $proc = Start-Process -FilePath $installer -ArgumentList $args -Wait -PassThru -NoNewWindow
    if ($proc.ExitCode -ne 0) { throw "Git installer exited with code $($proc.ExitCode)" }

    $git = Join-Path $target 'bin\git.exe'
    if (-not (Test-Path -LiteralPath $git)) { throw "git.exe not found after install" }
    Add-ToPath -Dir (Join-Path $target 'bin') -Scope 'Machine'
    Add-ToPath -Dir (Join-Path $target 'cmd') -Scope 'Machine'
    $state.git = $git
    Write-Log "Git installed at $git"
}

function Test-NodeJS {
    $node = Find-OnPath 'node'
    if (-not $node) { return '' }
    try {
        $ver = & $node --version 2>$null
        if ($ver) { return $node }
    } catch {}
    return ''
}

function Install-NodeJS {
    $url = 'https://nodejs.org/dist/v22.14.0/node-v22.14.0-x64.msi'
    $installer = Join-Path $env:TEMP 'node-v22.14.0-x64.msi'

    Write-Log "Downloading Node.js 22.14.0 LTS ..."
    Invoke-WebRequest -Uri $url -OutFile $installer -UseBasicParsing
    Assert-InstallerHash -FilePath $installer

    Write-Log "Installing Node.js (all users) ..."
    $proc = Start-Process -FilePath 'msiexec.exe' -ArgumentList @('/i', "`"$installer`"", '/quiet', '/norestart', 'ADDLOCAL=ALL') -Wait -PassThru -NoNewWindow
    if ($proc.ExitCode -ne 0) { throw "Node.js installer exited with code $($proc.ExitCode)" }

    $node = Find-OnPath 'node'
    if (-not $node) { throw "node.exe not found after install" }
    $npm = Find-OnPath 'npm'
    $state.node = $node
    Write-Log "Node.js installed at $node (npm: $npm)"
}

function Test-Opencode {
    <#
        The CLI Perun drives has to be OpenCode V2. V1 ignores the `plugins[]`
        entry, so Perun's plugin, panel and ambient AGENTS.md would be installed
        and never loaded - a success that behaves like nothing happened. A V1
        executable on PATH is therefore reported and replaced, not accepted.
    #>
    $oc = Find-OnPath 'opencode'
    if (-not $oc) { return '' }
    $version = ''
    try {
        $version = (@(& $oc --version 2>$null) | Select-Object -First 1)
    } catch {}
    if (-not $version) { return $oc }  # an unreadable version beats none at all
    if ($version -match '(\d+)\.') {
        if ([int]$Matches[1] -lt 2) {
            Write-Log "OpenCode CLI at $oc is V1 ($version); V2 is required - installing it" -Level 'WARN'
            return ''
        }
    }
    return $oc
}

function Install-Opencode {
    # OpenCode V2 is the `@opencode/cli` package. The old `opencode-ai` package
    # stopped at 1.19.6, and a V1 CLI is not a fallback here but another product:
    # it ignores the `plugins[]` entry, the Perun panel and the ambient AGENTS.md
    # that the global install writes, so installing it would look like success
    # and behave like nothing happened.
    $npm = Find-OnPath 'npm'
    if ($npm) {
        Write-Log "Installing OpenCode CLI via npm (@opencode/cli) ..."
        & $npm install -g '@opencode/cli'
        if ($LASTEXITCODE -ne 0) { throw "npm install -g @opencode/cli failed" }
        # Re-check the *version*, not just the presence: npm can leave an older V1
        # shim earlier on PATH, and a V1 accepted here is the silent no-op above.
        $oc = Test-Opencode
        if ($oc) {
            $state.opencode = $oc
            Write-Log "OpenCode CLI installed at $oc"
            return
        }
    }

    # Fallback to the standalone Windows binary of the same release line.
    $target = Join-Path $PerunDir 'OpenCode'
    $url = 'https://github.com/anomalyco/opencode/releases/download/v2.7.0/opencode-windows-x64.zip'
    $zip = Join-Path $env:TEMP 'opencode-windows-x64.zip'

    Write-Log "Downloading OpenCode CLI standalone binary ..."
    Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing
    Assert-InstallerHash -FilePath $zip

    Write-Log "Extracting OpenCode CLI to $target ..."
    if (Test-Path -LiteralPath $target) { Remove-Item -Recurse -Force -LiteralPath $target }
    Expand-Archive -Path $zip -DestinationPath $target -Force

    $exe = Get-ChildItem -Path $target -Filter 'opencode.exe' -Recurse | Select-Object -First 1
    if (-not $exe) { throw "opencode.exe not found after extraction" }
    Add-ToPath -Dir $exe.DirectoryName -Scope 'Machine'
    $state.opencode = $exe.FullName
    Write-Log "OpenCode CLI installed at $($exe.FullName)"
}

function Test-Ollama {
    return Find-OnPath 'ollama'
}

function Install-Ollama {
    $winget = Find-OnPath 'winget'
    if ($winget) {
        Write-Log "Installing Ollama via winget ..."
        $args = @('install', '-e', '--id', 'Ollama.Ollama', '--accept-source-agreements', '--accept-package-agreements', '--silent')
        $proc = Start-Process -FilePath $winget -ArgumentList $args -Wait -PassThru -NoNewWindow
        if ($proc.ExitCode -eq 0) {
            $ollama = Find-OnPath 'ollama'
            if ($ollama) {
                $state.ollama = $ollama
                Write-Log "Ollama installed at $ollama"
                return
            }
        }
        Write-Log "winget install of Ollama failed or ollama not on PATH; falling back to installer." -Level 'WARN'
    }

    $url = 'https://github.com/ollama/ollama/releases/download/v0.40.5/OllamaSetup.exe'
    $installer = Join-Path $env:TEMP 'OllamaSetup-v0.40.5.exe'

    Write-Log "Downloading Ollama installer ..."
    Invoke-WebRequest -Uri $url -OutFile $installer -UseBasicParsing
    Assert-InstallerHash -FilePath $installer

    Write-Log "Installing Ollama ..."
    $args = @('/VERYSILENT', '/NORESTART', '/NOCANCEL')
    $proc = Start-Process -FilePath $installer -ArgumentList $args -Wait -PassThru -NoNewWindow
    if ($proc.ExitCode -ne 0) { throw "Ollama installer exited with code $($proc.ExitCode)" }

    $ollama = Find-OnPath 'ollama'
    if (-not $ollama) { throw "ollama.exe not found after install" }
    $state.ollama = $ollama
    Write-Log "Ollama installed at $ollama"
}

# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
Write-Log "Starting Perun prerequisite install in $PerunDir"

$py = Test-Python
if ($py) {
    Write-Log "Python already available: $py"
    $state.python = $py
    Set-EnvVar -Name 'PERUN_PYTHON' -Value $py -Scope 'Machine'
} elseif ($InstallPython) {
    Install-Python
} else {
    Write-Log "Python not found and -InstallPython not set; skipping Python install" -Level 'WARN'
}

$git = Test-Git
if ($git) {
    Write-Log "Git already available: $git"
    $state.git = $git
} elseif ($InstallGit) {
    Install-Git
} else {
    Write-Log "Git not found and -InstallGit not set; skipping Git install" -Level 'WARN'
}

$node = Test-NodeJS
if ($node) {
    Write-Log "Node.js already available: $node"
    $state.node = $node
} elseif ($InstallNodeJS) {
    Install-NodeJS
} else {
    Write-Log "Node.js not found and -InstallNodeJS not set; skipping Node.js install" -Level 'WARN'
}

$oc = Test-Opencode
if ($oc) {
    Write-Log "OpenCode CLI already available: $oc"
    $state.opencode = $oc
} elseif ($InstallOpencode) {
    Install-Opencode
} else {
    Write-Log "OpenCode CLI not found and -InstallOpencode not set; skipping" -Level 'WARN'
}

$ollama = Test-Ollama
if ($ollama) {
    Write-Log "Ollama already available: $ollama"
    $state.ollama = $ollama
} elseif ($InstallOllama) {
    Install-Ollama
} else {
    Write-Log "Ollama not found and -InstallOllama not set; skipping" -Level 'WARN'
}

Save-State

if ($SkipMachineInstall) {
    Write-Log 'Skipping Perun machine install.'
    exit 0
}

$pythonExe = $state.python
if (-not $pythonExe) {
    # Try to resolve from PATH or PERUN_PYTHON after refresh.
    $pythonExe = Test-Python
    if (-not $pythonExe) {
        Write-Log "No usable Python found; cannot finish Perun install." -Level 'ERROR'
        exit 1
    }
}

Write-Log "Installing Python dependencies with $pythonExe ..."
$requirements = Join-Path $PerunDir 'requirements.txt'
$pipRc = Invoke-Pip -PythonExe $pythonExe -Requirements $requirements
if ($pipRc -ne 0) {
    Write-Log "pip install failed with exit code $pipRc; retrying for the current user" -Level 'WARN'
    $pipRc = Invoke-Pip -PythonExe $pythonExe -Requirements $requirements -User
}
if (-not (Test-PerunDependencies -PythonExe $pythonExe)) {
    Write-Log "Perun dependencies are still missing. Install them with:" -Level 'ERROR'
    Write-Log "    `"$pythonExe`" -m pip install -r `"$requirements`"" -Level 'ERROR'
    exit 1
}
Write-Log 'Python dependencies verified.'

Write-Log "Running Perun machine installer ..."
Push-Location -LiteralPath $PerunDir
& $pythonExe -m perun install --machine
$rc = $LASTEXITCODE
Pop-Location

if ($rc -ne 0) {
    Write-Log "Perun machine install failed with exit code $rc" -Level 'ERROR'
    exit $rc
}

Write-Log 'Perun installation completed successfully.'
