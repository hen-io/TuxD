import os
import re
import subprocess


def read_diskstats(dev):
    try:
        with open("/proc/diskstats") as f:
            for line in f:
                parts = line.split()
                if parts[2] == dev:
                    return int(parts[5]) * 512, int(parts[9]) * 512
    except (OSError, ValueError, IndexError):
        pass
    return None


def disk_space(mount):
    try:
        st = os.statvfs(mount)
    except OSError:
        return None
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    used = total - free
    return {
        "used_gb": round(used / 1_000_000_000, 2),
        "free_gb": round(free / 1_000_000_000, 2),
        "used_pct": round((used / total) * 100, 2) if total > 0 else 0,
    }


_ATA_ERRORS = ("Reallocated_Sector_Ct", "Current_Pending_Sector", "Offline_Uncorrectable")
_REPORT_ERRORS = re.compile(r"^(?:Media and Data Integrity Errors|Elements in grown defect list):\s*([\d,.]+)", re.M)
_COMMAND_FAILED = 0b011
_DISK_FAILING = 0b1000


def parse_smart(exit_code, report):
    if exit_code & _COMMAND_FAILED:
        return None
    errors, seen = 0, False
    for line in report.splitlines():
        parts = line.split()
        if len(parts) >= 10 and parts[1] in _ATA_ERRORS and parts[9].isdigit():
            errors += int(parts[9])
            seen = True
    for count in _REPORT_ERRORS.findall(report):
        errors += int(re.sub(r"\D", "", count) or 0)
        seen = True
    failing = bool(exit_code & _DISK_FAILING)
    return (errors, failing) if seen or failing else None


def smart_status(dev_path):
    try:
        result = subprocess.run(
            ["smartctl", "-n", "standby", "-H", "-A", dev_path],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_smart(result.returncode, result.stdout)
