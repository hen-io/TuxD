import ctypes
import ctypes.util
import datetime
import json
import os
import select
import threading
import time
from collections import deque

from ..files import DB

_IN_MODIFY = 0x00000002
_IN_MOVED_TO = 0x00000080
_IN_CREATE = 0x00000100

_1H = 3600
_15M = 900
_BUCKET = 10
_TAIL_BYTES = (8 * 1024, 256 * 1024)
_MAX_NEW_BYTES = 16 * 1024 * 1024
_PAUSE = 0.25
_SAVE_SECONDS = 10


def _midnight_ts():
    now = datetime.datetime.now()
    return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _slug(sensor):
    return str(sensor["name"]).replace(" ", "_").lower()


def _read_last_line(path, log_type="json"):
    try:
        with open(path, "rb") as f:
            size = f.seek(0, 2)
            if size == 0:
                return None, "file is empty"
            for length in _TAIL_BYTES:
                start = max(0, size - length)
                f.seek(start)
                data = f.read()
                if start:
                    data = data.split(b"\n", 1)[-1]
                for line in reversed(data.decode("utf-8", errors="replace").splitlines()):
                    line = line.strip()
                    if not line:
                        continue
                    if log_type != "json":
                        return line, None
                    try:
                        return json.loads(line), None
                    except json.JSONDecodeError:
                        continue
                if not start:
                    break
            if log_type != "json":
                return None, f"no valid content found in {path}"
            if size > 8 * 1024 * 1024:
                return None, "no JSON record at the end of the file"
            f.seek(0)
            return json.loads(f.read().decode("utf-8", errors="replace")), None
    except json.JSONDecodeError as e:
        return None, f"json parse error: {e}"
    except Exception as e:
        return None, str(e)


class _LogFile:

    def __init__(self, path, log_type="json"):
        self.path = path
        self.log_type = log_type
        self.inode = None
        self._signature = None
        self._offset = 0
        self._tail = b""
        self.changed()

    def changed(self):
        try:
            st = os.stat(self.path)
            if (st.st_ino, st.st_size, st.st_mtime_ns) == self._signature:
                return None
            with open(self.path, "rb") as f:
                return self._read(f)
        except OSError:
            return None

    def _read(self, f):
        st = os.fstat(f.fileno())
        same = self.inode == st.st_ino and st.st_size > self._offset
        if same:
            f.seek(self._offset - len(self._tail))
            same = f.read(len(self._tail)) == self._tail
        if same:
            data = f.read(min(st.st_size - self._offset, _MAX_NEW_BYTES))
            lines = data.split(b"\n")
            if self._tail and not self._tail.endswith(b"\n"):
                lines = lines[1:]
            lines = [line for line in lines if line.strip()]
            hits = len(lines)
            if hits and self.log_type == "json":
                hits = max(1, sum(1 for line in lines if line.lstrip().startswith(b"{")))
            self._offset += len(data)
            self._tail = (self._tail + data)[-64:]
        else:
            hits = 1 if st.st_size else 0
            self._offset = st.st_size
            f.seek(max(0, st.st_size - 64))
            self._tail = f.read(st.st_size - f.tell())
        self.inode = st.st_ino
        self._signature = (st.st_ino, st.st_size, st.st_mtime_ns) if self._offset >= st.st_size else None
        return hits


class _Wake:

    def __init__(self, paths):
        self._libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
        self._libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        self.fd = self._libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1 failed")
        for path in paths:
            self.watch(path)
            self._add(os.path.dirname(os.path.abspath(path)), _IN_CREATE | _IN_MOVED_TO)

    def _add(self, path, events):
        self._libc.inotify_add_watch(self.fd, os.fsencode(path), events)

    def watch(self, path):
        self._add(path, _IN_MODIFY)

    def wait(self, seconds):
        if select.select([self.fd], [], [], seconds)[0]:
            try:
                while os.read(self.fd, 65536):
                    pass
            except BlockingIOError:
                pass

    def close(self):
        os.close(self.fd)


class LogSensorMixin:
    def init_log_sensors(self):
        self.log_sensors = [s for s in self.config.get("logreader") or []
                            if isinstance(s, dict) and s.get("name") and s.get("file")]
        self._log_hits = {}
        self._hits_lock = threading.Lock()
        self._hits_dirty = False

        midnight_today = _midnight_ts()
        now = time.time()
        stored = DB.read().get("logreader_hits") or {}
        for s in self.log_sensors:
            has_today = "enabled" in (s.get("log_hits_sensor_today"), s.get("log_hits_sensor"))
            has_1h = s.get("log_hits_sensor_1h") == "enabled"
            has_15m = s.get("log_hits_sensor_15m") == "enabled"
            if not (has_today or has_1h or has_15m):
                continue
            entry = stored.get(_slug(s)) or {}
            last_reset = entry.get("last_reset") or now
            count_today = entry.get("count_today", 0)
            if last_reset < midnight_today:
                count_today, last_reset = 0, now
            self._log_hits[_slug(s)] = {
                "has_today": has_today,
                "has_1h": has_1h,
                "has_15m": has_15m,
                "count_today": count_today,
                "last_reset": last_reset,
                "window": deque([ts, hits] for ts, hits in entry.get("window") or [] if ts >= now - _1H),
            }

        def start(data):
            data["last_start"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            data["logreader_hits"] = self._hits_to_db_dict()

        try:
            DB.update(start)
        except OSError as e:
            print(self._gray(f"logreader: can't write {DB.path}: {e}"))


    def _hits_to_db_dict(self):
        return {slug: {"count_today": h["count_today"], "last_reset": h["last_reset"],
                       "window": [list(bucket) for bucket in h["window"]]}
                for slug, h in self._log_hits.items()}

    def save_log_hits(self):
        with self._hits_lock:
            if not self._hits_dirty:
                return
            self._hits_dirty = False
            hits = self._hits_to_db_dict()
        try:
            DB.update(lambda data: data.update(logreader_hits=hits))
        except OSError as e:
            if self.tty_output:
                print(self._gray(f"logreader: db write error: {e}"))


    def _reset_hits_today(self):
        with self._hits_lock:
            for h in self._log_hits.values():
                h["count_today"], h["last_reset"] = 0, time.time()
            self._hits_dirty = True
        for slug in self._log_hits:
            self._publish_hits(slug)

    def _count_hits(self, slug, hits):
        h = self._log_hits.get(slug)
        if h is None or hits < 1:
            return
        bucket = int(time.time() // _BUCKET * _BUCKET)
        with self._hits_lock:
            h["count_today"] += hits
            if h["window"] and h["window"][-1][0] == bucket:
                h["window"][-1][1] += hits
            else:
                h["window"].append([bucket, hits])
            self._hits_dirty = True
        self._publish_hits(slug)

    def _publish_hits(self, slug):
        now = time.time()
        with self._hits_lock:
            h = self._log_hits[slug]
            while h["window"] and h["window"][0][0] < now - _1H:
                h["window"].popleft()
                self._hits_dirty = True
            counts = {
                "today": h["count_today"],
                "1h": sum(hits for _, hits in h["window"]),
                "15m": sum(hits for ts, hits in h["window"] if ts >= now - _15M),
            }
        for period, count in counts.items():
            if h[f"has_{period}"]:
                self.publish(f"{self.base_topic}/log_sensor/{slug}_hits_{period}", str(count))


    def register_log_sensors(self):
        for s in self.log_sensors:
            slug = _slug(s)
            self._sensor_discovery(
                object_id=f"log_sensor_{slug}",
                name=s["name"],
                state_topic=f"{self.base_topic}/log_sensor/{slug}",
                unit=s.get("unit_of_measurement"),
                icon=s.get("icon"),
                device_class=s.get("device_class"),
            )
            result, err = _read_last_line(s["file"], s.get("log_type", "json"))
            self.publish(f"{self.base_topic}/log_sensor/{slug}", self._log_value(s, result))
            if err and self.tty_output:
                print(self._gray(f"logreader [{s['name']}]: {err}"))

            h = self._log_hits.get(slug)
            if h is None:
                continue
            for period, name_key, label in (("today", "log_hits_sensor_name", "hits today"),
                                            ("1h", "log_hits_sensor_1h_name", "hits (1h)"),
                                            ("15m", "log_hits_sensor_15m_name", "hits (15m)")):
                if h[f"has_{period}"]:
                    self._sensor_discovery(
                        object_id=f"log_sensor_{slug}_hits_{period}",
                        name=s.get(name_key) or f"{s['name']} {label}",
                        state_topic=f"{self.base_topic}/log_sensor/{slug}_hits_{period}",
                        unit="hits",
                        icon=s.get(f"log_hits_sensor_{period}_icon") or s.get("icon"),
                        state_class="measurement",
                    )
            self._publish_hits(slug)


    @staticmethod
    def _log_value(sensor, result):
        if isinstance(result, dict):
            path = sensor.get("json_value")
            if not path:
                return json.dumps(result, sort_keys=True)
            for key in str(path).split("."):
                result = result.get(key) if isinstance(result, dict) else None
        return "" if result is None else str(result)

    def _check_log_file(self, log, sensors, wake=None):
        inode = log.inode
        hits = log.changed()
        if hits is None:
            return
        if wake is not None and log.inode != inode:
            wake.watch(log.path)
        delay = float(sensors[0].get("read_delay") or 0)
        if delay > 0:
            self._stop_event.wait(delay)
            hits += log.changed() or 0
        result, err = _read_last_line(log.path, log.log_type)
        if result is None:
            if err and self.tty_output:
                print(self._gray(f"logreader [{log.path}]: {err}"))
            return
        for s in sensors:
            value = self._log_value(s, result)
            self.publish(f"{self.base_topic}/log_sensor/{_slug(s)}", value)
            if value:
                self._count_hits(_slug(s), hits)


    def log_sensor_loop(self):
        files = {}
        for s in self.log_sensors:
            files.setdefault(s["file"], []).append(s)
        if not files:
            return
        logs = {path: _LogFile(path, sensors[0].get("log_type", "json")) for path, sensors in files.items()}
        try:
            wake = _Wake(files)
        except Exception:
            wake = None

        midnight = _midnight_ts()
        last_window = last_save = time.monotonic()
        try:
            while not self._stop_event.is_set():
                if wake is not None:
                    wake.wait(1.0)
                else:
                    self._stop_event.wait(1.0)
                if _midnight_ts() > midnight:
                    midnight = _midnight_ts()
                    self._reset_hits_today()
                for path, log in logs.items():
                    try:
                        self._check_log_file(log, files[path], wake)
                    except Exception as e:
                        if self.tty_output:
                            print(self._gray(f"logreader error ({path}): {e}"))
                now = time.monotonic()
                if now - last_window >= 60:
                    last_window = now
                    for slug in self._log_hits:
                        self._publish_hits(slug)
                if now - last_save >= _SAVE_SECONDS:
                    last_save = now
                    self.save_log_hits()
                self._stop_event.wait(_PAUSE)
        finally:
            self.save_log_hits()
            if wake is not None:
                wake.close()
