import os
import re
import shutil
import signal
import subprocess
import threading
import time


def slugify(s):
    s = re.sub(r"[^a-z0-9]+", "_", str(s).lower())
    return s.strip("_")


_ENTITY_COMPONENT_PREFIXES = (
    "builtin_", "custom_button_", "custom_sensor_", "disk_", "docker_",
    "lag_monitor_", "log_sensor_", "net_", "select_",
    "self_update_", "status_", "system_", "tugboat_",
)


def entity_object_id(object_id):
    object_id = str(object_id)
    for prefix in _ENTITY_COMPONENT_PREFIXES:
        if object_id.startswith(prefix):
            object_id = object_id[len(prefix):]
            break
    return re.sub(
        r"_(?:bytes?|gb|kb|mb|mbps|pct|percent|ms|seconds?|minutes?|hours?)$",
        "",
        object_id,
    )


_SUDO_SHIM = (
    'sudo() { while [ $# -gt 0 ]; do case "$1" in -u|-g|-p|-C|-h|-U) shift 2;; --) shift; break;; '
    '-*) shift;; *) break;; esac; done; "$@"; }; '
)
_NEEDS_SHIM = None


def shell_cmd(cmd):
    global _NEEDS_SHIM
    if _NEEDS_SHIM is None:
        _NEEDS_SHIM = os.geteuid() == 0 and shutil.which("sudo") is None
    if _NEEDS_SHIM and isinstance(cmd, str) and re.search(r"\bsudo\b", cmd):
        return _SUDO_SHIM + cmd
    return cmd


SENSOR_CMD_TIMEOUT = 60


def stream_cmd(cmd, on_line=None, env=None, timeout=None):
    if not cmd or not str(cmd).strip():
        return ""
    lines = []

    def emit(line):
        lines.append(line)
        if on_line:
            try:
                on_line(line)
            except Exception:
                pass

    try:
        proc = subprocess.Popen(
            shell_cmd(cmd), shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", bufsize=1, env=env,
            start_new_session=bool(timeout),
        )
    except Exception as e:
        emit(f"ERR: {e}")
        return lines[0]
    timer = None
    timed_out = []

    def stop():
        timed_out.append(True)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            proc.kill()

    if timeout:
        timer = threading.Timer(timeout, stop)
        timer.daemon = True
        timer.start()
    try:
        for line in proc.stdout:
            emit(line.rstrip("\r\n"))
        proc.wait()
    finally:
        if timer:
            timer.cancel()
    if timed_out:
        emit(f"ERR: timed out after {timeout}s")
    return "\n".join(lines).strip()


def run_cmd(cmd: str, env=None, timeout=None):
    if not cmd or cmd.strip() == "":
        return ""
    try:
        with subprocess.Popen(
            shell_cmd(cmd),
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            env=env,
            start_new_session=bool(timeout),
        ) as proc:
            try:
                return (proc.communicate(timeout=timeout)[0] or "").strip()
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                return f"ERR: timed out after {timeout}s"
    except Exception as e:
        return f"ERR: {e}"


def number(value, default):
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def run_every(stop_event, jobs):
    jobs = [(max(1.0, seconds), job) for seconds, job in jobs]
    due = [0.0] * len(jobs)
    while jobs and not stop_event.is_set():
        for i, (seconds, job) in enumerate(jobs):
            if time.monotonic() < due[i]:
                continue
            if stop_event.is_set():
                return
            due[i] = time.monotonic() + seconds
            try:
                job()
            except Exception:
                pass
        stop_event.wait(timeout=max(0.05, min(due) - time.monotonic()))
