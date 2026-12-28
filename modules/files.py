import json
import os
import threading


def write_atomic(path, text, private=False):
    path = os.path.realpath(str(path))
    try:
        st = os.stat(path)
    except OSError:
        st = None
    mode = (st.st_mode & 0o7777) if st else (0o600 if private else 0o644)
    if private:
        mode &= 0o700
    data = text.encode("utf-8")
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if st and (st.st_uid, st.st_gid) != (os.geteuid(), os.getegid()):
            os.chown(tmp, st.st_uid, st.st_gid)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        return
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    with open(path, "wb") as f:
        f.write(data)
    if private:
        try:
            os.chmod(path, mode)
        except OSError:
            pass


class RotatingLog:

    def __init__(self, path, max_bytes=1024 * 1024):
        self.path = str(path)
        self.max_bytes = max_bytes
        self._lock = threading.Lock()
        self._file = open(self.path, "a", encoding="utf-8", errors="replace")

    def write(self, text):
        with self._lock:
            if self._file is None:
                return
            self._file.write(text)
            self._file.flush()
            if self._file.tell() > self.max_bytes:
                self._file.close()
                self._file = None
                os.replace(self.path, f"{self.path}.1")
                self._file = open(self.path, "a", encoding="utf-8", errors="replace")

    def flush(self):
        pass

    def close(self):
        with self._lock:
            if self._file is not None:
                self._file.close()
                self._file = None


class JsonStore:

    def __init__(self, path):
        self.path = str(path)
        self._lock = threading.RLock()

    def read(self):
        with self._lock:
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                return {}
            return data if isinstance(data, dict) else {}

    def update(self, change):
        with self._lock:
            data = self.read()
            change(data)
            write_atomic(self.path, json.dumps(data, indent=2))
            return data


DB = JsonStore("database.json")
