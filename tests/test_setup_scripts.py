"""Smoke tests for the web installers (setup.ps1 / setup.sh)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _bash_candidates() -> list[str]:
    """Bash executables that can see the Windows tree, Git Bash first.

    ``shutil.which("bash")`` is not enough on Windows: with the WSL optional
    component installed it resolves to ``C:\\Windows\\System32\\bash.exe``. That
    binary launches a real bash, so a ``bash --version`` probe looks healthy, but
    its filesystem is the Linux VM's, where this checkout does not exist -- the
    parse then fails with exit 127 and "C:/.../setup.sh: No such file or
    directory". Git Bash ships its own binary and understands drive-letter paths,
    so try it before whatever PATH offers.
    """
    found: list[str] = []
    for base in (os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles"),
                 os.environ.get("ProgramFiles(x86)")):
        if not base:
            continue
        for rel in (("Git", "bin", "bash.exe"), ("Git", "usr", "bin", "bash.exe")):
            candidate = Path(base).joinpath(*rel)
            if candidate.is_file() and str(candidate) not in found:
                found.append(str(candidate))
    on_path = shutil.which("bash")
    if on_path and on_path not in found:
        found.append(on_path)
    return found


def test_setup_ps1_exists_and_parses():
    path = REPO_ROOT / "setup.ps1"
    assert path.is_file()
    # Sanity-check the public parameters are documented.
    content = path.read_text(encoding="utf-8")
    assert "InstallDir" in content
    assert "RepoUrl" in content
    assert "azagor/perun" in content

    ps = shutil.which("powershell")
    if not ps:
        pytest.skip("powershell not available")

    # Parse the script without executing it.
    cmd = (
        f"try {{ [scriptblock]::Create((Get-Content -Raw '{path}')) }} "
        "catch { Write-Output $_.Exception.Message; exit 1 }"
    )
    res = subprocess.run(
        [ps, "-NoProfile", "-Command", cmd],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr


def test_setup_sh_exists_and_parses():
    path = REPO_ROOT / "setup.sh"
    assert path.is_file()
    content = path.read_text(encoding="utf-8")
    assert "--install-dir" in content
    assert "azagor/perun" in content

    candidates = _bash_candidates()
    if not candidates:
        pytest.skip("bash not available")

    # A POSIX path: Git Bash maps a drive letter, and it survives being handed to
    # bash as argv (a Windows backslash path is read as an escape sequence by some
    # of these binaries).
    script = path.as_posix()
    blind: list[str] = []
    errors: list[str] = []
    for bash in candidates:
        probe = subprocess.run([bash, "--version"], capture_output=True, text=True,
                               timeout=10, check=False)
        if probe.returncode != 0 or "bash" not in (probe.stdout + probe.stderr).lower():
            blind.append(f"{bash}: does not launch a usable bash")
            continue
        res = subprocess.run([bash, "-n", script], capture_output=True, text=True,
                             timeout=30, check=False)
        if res.returncode == 0:
            return
        detail = (res.stdout + res.stderr).strip()
        if res.returncode == 127 and "No such file" in detail:
            # WSL's bash: real, but its root is not this drive.
            blind.append(f"{bash}: cannot see {script} ({detail})")
        else:
            errors.append(f"{bash}: {detail}")

    if errors:
        pytest.fail("setup.sh does not parse:\n" + "\n".join(errors))
    pytest.skip("no bash here can see the Windows tree: " + "; ".join(blind))


# --------------------------------------------------------------------------- #
# Perun.cmd: the double-click launcher
# --------------------------------------------------------------------------- #
def test_launcher_never_puts_the_interpreter_in_a_for_f_backtick():
    """cmd strips the outer quotes of a `for /f` backtick command.

    A machine-wide install runs "C:\\Program Files\\Python312\\python.exe"; inside
    ``for /f ... in (`%PY% ...`)`` that line reaches cmd as C:\\Program and the
    window prints "'C:\\Program' is not recognized as an internal or external
    command" on every launch. Direct calls keep the quotes, so the launcher must
    only use exit codes for those probes.
    """
    content = (REPO_ROOT / "Perun.cmd").read_text(encoding="utf-8")
    offenders = [
        line.strip()
        for line in content.splitlines()
        if "for /f" in line.lower()
        and "%PY%" in line
        and not line.lstrip().lower().startswith("rem")
    ]
    assert not offenders, offenders


def test_launcher_repairs_missing_python_dependencies():
    content = (REPO_ROOT / "Perun.cmd").read_text(encoding="utf-8")

    assert "PERUN_SKIP_DEP_CHECK" in content
    assert "requirements.txt" in content
    assert "-m pip install" in content
    # A failed system install must be retried per-user before giving up.
    assert "--user" in content


def test_launcher_dependency_check_covers_requirements():
    """Keep the launcher's hardcoded package list in step with requirements.txt."""
    import re

    requirements = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")
    names = [
        re.split(r"[<>=!;\[ ]", line.strip(), maxsplit=1)[0]
        for line in requirements.splitlines()
        if line.strip() and not line.strip().startswith(("#", "-"))
    ]
    content = (REPO_ROOT / "Perun.cmd").read_text(encoding="utf-8")
    check_line = next(line for line in content.splitlines() if "ns='" in line)
    declared = check_line.split("ns='", 1)[1].split("'", 1)[0].split()

    assert names == declared, "update the package list in Perun.cmd"


def test_launcher_honours_an_explicit_perun_port():
    content = (REPO_ROOT / "Perun.cmd").read_text(encoding="utf-8")
    port_block = content.split('set "PORT=8760"', 1)[1].split('set "URL=', 1)[0]

    assert port_block.index("if defined PERUN_PORT") < port_block.index("if exist")


def test_installer_verifies_python_dependencies():
    content = (REPO_ROOT / "installer" / "install-prereqs.ps1").read_text(encoding="utf-8")

    assert "Test-PerunDependencies" in content
    assert "--user" in content
    assert "requirements.txt" in content
    # pip output must reach installer.log, not disappear into a hidden console.
    assert "pip: $line" in content


def test_installer_dependency_check_covers_requirements():
    """Keep the installer's hardcoded package list in step with requirements.txt."""
    import re

    requirements = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")
    names = [
        re.split(r"[<>=!;\[ ]", line.strip(), maxsplit=1)[0]
        for line in requirements.splitlines()
        if line.strip() and not line.strip().startswith(("#", "-"))
    ]
    content = (REPO_ROOT / "installer" / "install-prereqs.ps1").read_text(encoding="utf-8")
    check_line = next(line for line in content.splitlines() if 'ns="' in line)
    declared = check_line.split('ns="', 1)[1].split('"', 1)[0].split()

    assert names == declared, "update the package list in install-prereqs.ps1"


# --------------------------------------------------------------------------- #
# The OpenCode app and Perun's plugin (the wizard ships both)
# --------------------------------------------------------------------------- #
def _parse_ps1(path: Path) -> None:
    ps = shutil.which("powershell")
    if not ps:
        pytest.skip("powershell not available")
    cmd = (
        f"try {{ [scriptblock]::Create((Get-Content -Raw '{path}')) }} "
        "catch { Write-Output $_.Exception.Message; exit 1 }"
    )
    res = subprocess.run(
        [ps, "-NoProfile", "-Command", cmd],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr


def test_app_installer_script_parses():
    path = REPO_ROOT / "installer" / "install-app.ps1"
    assert path.is_file()
    _parse_ps1(path)


def test_app_installer_pins_a_verified_download():
    """A setup that installs whatever the stable channel serves cannot be verified."""
    content = (REPO_ROOT / "installer" / "install-app.ps1").read_text(encoding="utf-8")

    # A versioned URL and its SHA256, not the moving /update/ redirect.
    assert "opencode-desktop-win-x64.exe" in content
    url = next(line for line in content.splitlines() if line.strip().startswith("$Url"))
    assert "files/bin/" in url, "pin the release the hash belongs to"
    assert "api/latest" not in url
    pinned = next(line for line in content.splitlines() if line.strip().startswith("$Sha256"))
    assert re.search(r"[0-9A-F]{64}", pinned), "pin the SHA256 of the exact bytes"

    # The app's own silent switches: --silent installs without a window and
    # neither launches the app nor adds a desktop shortcut unless asked.
    assert "--silent" in content
    assert "--log" in content


def test_app_installer_leaves_an_installed_copy_alone():
    """The app updates itself; setup must not replace a newer build."""
    content = (REPO_ROOT / "installer" / "install-app.ps1").read_text(encoding="utf-8")
    assert "already installed" in content
    # Same lookup order as perun/chat_surface.py, or Perun and the wizard
    # disagree about whether the app is there.
    assert "PERUN_APP_EXE" in content
    assert "ai.opencode.desktop" in content


def test_wizard_runs_the_app_installer_as_the_original_user():
    """Per user, so elevated it would land in whichever profile UAC resolved."""
    content = (REPO_ROOT / "installer" / "PerunSetup.iss").read_text(encoding="utf-8")

    components = content.split("[Components]", 1)[1].split("[", 1)[0]
    assert "opencodeapp" in components

    run = content.split("[Run]", 1)[1].split("[", 1)[0]
    line = next(l for l in run.splitlines() if "install-app.ps1" in l)
    assert "runasoriginaluser" in line
    assert "Components: opencodeapp" in line

    files = content.split("[Files]", 1)[1].split("[", 1)[0]
    assert "install-app.ps1" in files, "the wizard cannot run a script it does not ship"


def test_installer_installs_the_v2_cli():
    """V1 ignores `plugins[]`, so Perun's plugin would never load."""
    content = (REPO_ROOT / "installer" / "install-prereqs.ps1").read_text(encoding="utf-8")

    assert "@opencode/cli" in content
    assert "npm install -g opencode-ai" not in content
    assert "releases/download/v2." in content, "the standalone fallback follows the same line"


# --------------------------------------------------------------------------- #
# Hex dictation (the composer needs no protocol, only a shortcut that exists)
# --------------------------------------------------------------------------- #
def test_hex_installer_script_parses():
    path = REPO_ROOT / "installer" / "install-hex.ps1"
    assert path.is_file()
    _parse_ps1(path)


def test_hex_installer_pins_a_content_addressed_download():
    """The release service names each file after its hash, so pin both of them."""
    content = (REPO_ROOT / "installer" / "install-hex.ps1").read_text(encoding="utf-8")

    pinned = re.search(r"\$Sha256\s*=\s*'([0-9a-f]{64})'", content)
    assert pinned, "pin the SHA256 of the exact bytes"
    url = next(line for line in content.splitlines() if line.strip().startswith("$Url"))
    assert "anoma.ly/release/hex/files/" in url
    assert url.count("$Sha256") == 1, "the URL is the hash, so it cannot drift from it"
    assert "$HexVersion" in content

    # Inno Setup 6.7 with asInvoker: Inno's silent switches, not the OpenCode
    # app's --silent, and no /NORESTART-less run that could prompt behind a
    # hidden window.
    for switch in ("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/LOG="):
        assert switch in content, switch


def test_hex_installer_leaves_an_installed_copy_alone():
    """Hex updates itself from %APPDATA%\\hex; setup must not replace a newer build."""
    content = (REPO_ROOT / "installer" / "install-hex.ps1").read_text(encoding="utf-8")

    assert "already installed" in content
    assert "current-version" in content, "the receipt Hex's own updater reads"
    assert "PERUN_HEX_ROOT" in content, "same override as perun/dictation.py"
    assert "PERUN_APP_EXE" not in content, "Hex is not the OpenCode app"


def test_wizard_offers_hex_as_the_original_user():
    """Per user (%APPDATA%, HKCU PATH), so elevated it could land in another profile."""
    content = (REPO_ROOT / "installer" / "PerunSetup.iss").read_text(encoding="utf-8")

    components = content.split("[Components]", 1)[1].split("[", 1)[0]
    assert 'Name: "hex"' in components

    run = content.split("[Run]", 1)[1].split("[", 1)[0]
    line = next(l for l in run.splitlines() if "install-hex.ps1" in l)
    assert "runasoriginaluser" in line
    assert "Components: hex" in line

    files = content.split("[Files]", 1)[1].split("[", 1)[0]
    assert "install-hex.ps1" in files


# --------------------------------------------------------------------------- #
# Installers: what counts as success, and which CLI is really V2
# --------------------------------------------------------------------------- #
def test_app_installer_trusts_the_folder_over_the_exit_code():
    """A setup can exit non-zero after installing anyway (Inno: /NORESTART, a moved
    file), so the folder decides - the exit code only decorates the log."""
    content = (REPO_ROOT / "installer" / "install-app.ps1").read_text(encoding="utf-8")
    body = content.split("$proc = Start-Process", 1)[1]

    assert body.index("$app = Get-InstalledApp") < body.index("throw"), \
        "an exit code on its own must not be a failure"
    assert "and installed nothing" in body
    assert "but the app is installed" in body, "a non-zero code that did install is a warning"


def test_the_cli_install_rechecks_the_version_not_just_the_path():
    """npm can leave an older V1 shim earlier on PATH; a V1 here is the silent no-op."""
    content = (REPO_ROOT / "installer" / "install-prereqs.ps1").read_text(encoding="utf-8")
    after_npm = content.split("$npm install -g '@opencode/cli'", 1)[1]
    before_fallback = after_npm.split("# Fallback", 1)[0]

    assert "$oc = Test-Opencode" in before_fallback, before_fallback
    assert "Find-OnPath 'opencode'" not in before_fallback, \
        "presence is not the question: the version is"
