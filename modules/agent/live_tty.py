import base64
import fcntl
import os
import pty
import queue
import select
import signal
import struct
import termios
import threading
import time


class LiveTtyMixin:

    _MAX_TTY_SESSIONS = 2
    _TTY_CHUNK = 32 * 1024

    def init_live_tty(self):
        self._tty_sessions = {}
        self._tty_sessions_lock = threading.Lock()


    def open_tty_session(self, session_id, cols, rows, password=None):
        if not self._terminal_input_enabled():
            self.publish_tty_exit(session_id, -1)
            return

        info = {"input": queue.Queue(maxsize=1000), "closed": False}
        with self._tty_sessions_lock:
            if session_id in self._tty_sessions:
                return
            full = len(self._tty_sessions) >= self._MAX_TTY_SESSIONS
            if not full:
                self._tty_sessions[session_id] = info
        if full:
            self.publish_tty_exit(session_id, -1, reason="Too many terminals are open on this device")
            return

        denied = self.password_check(password)
        if denied:
            self._tty_forget(session_id)
            self.publish_tty_exit(
                session_id, -2,
                reason="Incorrect password" if denied == "incorrect" else "Password required"
            )
            return

        shell = os.environ.get("SHELL") or "/bin/bash"

        home_dir = os.path.expanduser("~")
        child_env = dict(os.environ)
        child_env["TERM"] = self._tty_pick_term()

        try:
            pid, master_fd = pty.fork()
        except Exception:
            self._tty_forget(session_id)
            self.publish_tty_exit(session_id, -1)
            return

        if pid == 0:
            try:
                os.chdir(home_dir)
                os.execvpe(shell, [shell], child_env)
            finally:
                os._exit(1)

        self._tty_set_size(master_fd, cols, rows)

        with self._tty_sessions_lock:
            info.update(master_fd=master_fd, pid=pid)
            closed = info["closed"]

        writer = threading.Thread(target=self._tty_writer_loop, args=(info,), daemon=True)
        writer.start()
        threading.Thread(
            target=self._tty_reader_loop, args=(session_id, info, writer), daemon=True
        ).start()
        if closed:
            self._tty_hang_up(session_id, info)

    def _tty_forget(self, session_id):
        with self._tty_sessions_lock:
            self._tty_sessions.pop(session_id, None)

    def _tty_writer_loop(self, info):
        while True:
            data = info["input"].get()
            while data and not info.get("done"):
                try:
                    data = data[os.write(info["master_fd"], data):]
                except Exception:
                    return
            if data is None or info.get("done"):
                return

    def _tty_reader_loop(self, session_id, info, writer):
        master_fd, pid = info["master_fd"], info["pid"]
        poller = select.poll()
        poller.register(master_fd, select.POLLIN)
        status = None
        gone_at = 0.0
        try:
            while True:
                ready = poller.poll(500)
                if status is None:
                    status = self._tty_reap(pid)
                    gone_at = time.monotonic()
                elif not ready or time.monotonic() - gone_at > 2:
                    break
                if not ready:
                    continue
                chunk, ended = b"", False
                try:
                    while len(chunk) < self._TTY_CHUNK and (not chunk or poller.poll(0)):
                        piece = os.read(master_fd, 4096)
                        if not piece:
                            ended = True
                            break
                        chunk += piece
                except OSError:
                    ended = True
                if chunk:
                    self.publish_tty_data(session_id, chunk)
                if ended:
                    break
        finally:
            self._tty_finish_session(session_id, info, writer, status)

    @staticmethod
    def _tty_reap(pid, flags=os.WNOHANG):
        try:
            done, status = os.waitpid(pid, flags)
        except OSError:
            return -1
        if not done:
            return None
        return os.WEXITSTATUS(status) if os.WIFEXITED(status) else -1

    def _tty_finish_session(self, session_id, info, writer, status):
        self._tty_forget(session_id)
        info["done"] = True
        try:
            info["input"].put_nowait(None)
        except queue.Full:
            pass
        writer.join(timeout=1)
        try:
            os.close(info["master_fd"])
        except Exception:
            pass
        deadline = time.monotonic() + 3
        while status is None and time.monotonic() < deadline:
            status = self._tty_reap(info["pid"])
            if status is None:
                time.sleep(0.05)
        if status is None:
            self._tty_signal(info, signal.SIGKILL)
            status = self._tty_reap(info["pid"], 0)
        self.publish_tty_exit(session_id, status)

    @staticmethod
    def _tty_signal(info, sig):
        for send in (os.killpg, os.kill):
            try:
                send(info["pid"], sig)
                return
            except Exception:
                continue

    def _tty_hang_up(self, session_id, info):
        self._tty_signal(info, signal.SIGHUP)

        def force():
            with self._tty_sessions_lock:
                still_open = self._tty_sessions.get(session_id) is info
            if still_open:
                self._tty_signal(info, signal.SIGKILL)
        timer = threading.Timer(3.0, force)
        timer.daemon = True
        timer.start()

    def close_tty_session(self, session_id):
        with self._tty_sessions_lock:
            info = self._tty_sessions.get(session_id)
            if not info:
                return
            info["closed"] = True
            opened = "pid" in info
        if opened:
            self._tty_hang_up(session_id, info)

    def close_all_tty_sessions(self):
        with self._tty_sessions_lock:
            session_ids = list(self._tty_sessions.keys())
        for session_id in session_ids:
            self.close_tty_session(session_id)

    def write_tty_session(self, session_id, data_b64):
        with self._tty_sessions_lock:
            info = self._tty_sessions.get(session_id)
        if not info:
            return
        try:
            info["input"].put_nowait(base64.b64decode(data_b64))
        except (queue.Full, ValueError, TypeError):
            pass

    def resize_tty_session(self, session_id, cols, rows):
        with self._tty_sessions_lock:
            info = self._tty_sessions.get(session_id) or {}
            if "master_fd" in info:
                self._tty_set_size(info["master_fd"], cols, rows)

    def _tty_pick_term(self):
        try:
            import curses
            curses.setupterm("xterm-256color")
            return "xterm-256color"
        except Exception:
            return "xterm"

    def _tty_set_size(self, master_fd, cols, rows):
        try:
            fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", int(rows), int(cols), 0, 0))
        except Exception:
            pass


    def publish_tty_data(self, session_id, chunk: bytes):
        self._send_wait({
            "type": "tty_data",
            "session": session_id,
            "data": base64.b64encode(chunk).decode("ascii"),
        }, timeout=2.0)

    def publish_tty_exit(self, session_id, code, reason=None):
        payload = {"type": "tty_exit", "session": session_id, "code": code}
        if reason:
            payload["reason"] = reason
        self._send_wait(payload, timeout=2.0)
