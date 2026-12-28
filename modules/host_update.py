import glob
import os
import platform
import shutil
import subprocess


def _run(cmd):
    if not cmd or not str(cmd).strip():
        return None
    from modules.agent.shared import shell_cmd
    try:
        result = subprocess.run(
            shell_cmd(cmd),
            shell=True,
            capture_output=True,
            text=True,
            timeout=300,
        )
        return result.stdout if result.stdout is not None else ""
    except Exception:
        return None


def _pkg_manager():
    for name in ("apt-get", "dnf", "yum", "zypper", "pacman"):
        if shutil.which(name):
            return name
    return None


_CHECK_CMDS = {
    "apt-get": "apt list --upgradable 2>/dev/null | grep -c upgradable",
    "dnf": "dnf -q check-update 2>/dev/null | grep -cE '^[A-Za-z0-9._+-]+\\.[A-Za-z0-9_]+ '",
    "yum": "yum -q check-update 2>/dev/null | grep -cE '^[A-Za-z0-9._+-]+\\.[A-Za-z0-9_]+ '",
    "zypper": "zypper -q -t list-updates 2>/dev/null | grep -c '^v |'",
    "pacman": "pacman -Qu 2>/dev/null | wc -l",
}

_LIST_CMDS = {
    "apt-get": "apt list --upgradable 2>/dev/null | grep upgradable",
    "dnf": "dnf -q check-update 2>/dev/null | awk '/^[A-Za-z0-9._+-]+\\.[A-Za-z0-9_]+ /{print $1 \">\" $2}'",
    "yum": "yum -q check-update 2>/dev/null | awk '/^[A-Za-z0-9._+-]+\\.[A-Za-z0-9_]+ /{print $1 \">\" $2}'",
    "zypper": "zypper -q -t list-updates 2>/dev/null | awk -F'|' '/^v \\|/{gsub(/ /,\"\",$3); gsub(/ /,\"\",$5); print $3 \">\" $5}'",
    "pacman": "pacman -Qu 2>/dev/null | awk '{print $1 \"-\" $2 \">\" $4}'",
}

_INSTALL_CMDS = {
    "apt-get": "sudo apt update && sudo apt upgrade -y",
    "dnf": "sudo dnf -y upgrade",
    "yum": "sudo yum -y update",
    "zypper": "sudo zypper -n update",
    "pacman": "sudo pacman -Syu --noconfirm",
}


_REFRESH_CMDS = {
    "apt-get": "sudo -n apt-get -qq update",
    "zypper": "sudo -n zypper -q -n refresh",
}


def refresh_package_lists():
    cmd = _REFRESH_CMDS.get(_pkg_manager())
    if cmd:
        _run(cmd)


def default_check_cmd():
    return _CHECK_CMDS.get(_pkg_manager()) or _CHECK_CMDS["apt-get"]


def default_list_cmd():
    return _LIST_CMDS.get(_pkg_manager()) or _LIST_CMDS["apt-get"]


def default_install_cmd():
    return _INSTALL_CMDS.get(_pkg_manager()) or _INSTALL_CMDS["apt-get"]


def _boot_time():
    try:
        with open("/proc/stat", encoding="utf-8") as f:
            return next(float(line.split()[1]) for line in f if line.startswith("btime "))
    except (OSError, StopIteration, ValueError, IndexError):
        return None


def reboot_reason():
    for flag in ("/run/reboot-required", "/var/run/reboot-required"):
        if os.path.exists(flag):
            try:
                with open(f"{flag}.pkgs", encoding="utf-8", errors="replace") as f:
                    packages = sorted(set(f.read().split()))
            except OSError:
                packages = []
            return "Updated: " + ", ".join(packages[:10]) if packages else "An updated package asks for it"
    if os.path.exists("/run/systemd/container"):
        return ""
    running = platform.release()
    boot = _boot_time()
    images = [(os.stat(p).st_ctime, p) for p in glob.glob("/boot/vmlinuz-[0-9]*") if os.path.isfile(p)]
    if boot and images:
        installed, newest = max(images)
        newest = os.path.basename(newest).partition("-")[2]
        if installed > boot and newest != running:
            return f"Kernel {newest} is installed, {running} is running"
    modules = "/usr/lib/modules"
    if os.path.isdir(modules) and os.listdir(modules) and not os.path.isdir(f"{modules}/{running}"):
        return f"The running kernel ({running}) has been replaced"
    if shutil.which("needs-restarting"):
        try:
            if subprocess.run(["needs-restarting", "-r"], capture_output=True, timeout=120).returncode == 1:
                return "Core packages have been updated"
        except (OSError, subprocess.SubprocessError):
            pass
    return ""


def parse_leading_int(s):
    if s is None:
        return None
    digits = ""
    for ch in str(s).strip():
        if ch.isdigit():
            digits += ch
        else:
            break
    return int(digits) if digits else None


def update_count(check_cmd=None):
    cmd = check_cmd or default_check_cmd()
    out = _run(cmd)
    if out is None:
        return None

    lines = [l.strip() for l in out.splitlines() if l.strip()]
    if not lines:
        return 0
    try:
        return int(lines[-1])
    except Exception:
        return None


def update_list(list_cmd=None, limit=50):
    cmd = list_cmd or default_list_cmd()
    out = _run(cmd)
    if not out:
        return []

    names = [l.strip() for l in out.splitlines() if l.strip()]
    return names[:limit]
