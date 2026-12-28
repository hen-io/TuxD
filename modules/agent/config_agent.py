import os
import json
import secrets
import threading
import yaml
import time
import datetime

from .base_direct import HADirectBase
from modules.config_sync import write_config
from modules.files import write_atomic
from modules.password import is_password_hash, verify_password


_CONFIG_FILE = "tuxd.conf"
_CONFIG_LOCK = threading.Lock()
_GUESS_LOCK = threading.Lock()


def _unstartable(cfg):
    device = cfg.get("device") if isinstance(cfg.get("device"), dict) else {}
    if not str(device.get("name") or "").strip():
        return "device.name must be set"
    mode = str((cfg.get("tuxd") or {}).get("connection_mode") or "direct").strip().lower()
    ha = cfg.get("home-assistant") if isinstance(cfg.get("home-assistant"), dict) else {}
    if mode == "direct" and not str(ha.get("url") or "").strip():
        return "home-assistant.url must be set (connection_mode: direct)"
    return None


class ConfigAgentMixin:
    _REQUEST_ACTIONS = ("get", "set", "set_password", "terminal", "terminal_stop", "run_action")

    def password_check(self, given):
        device = self.config.get("device", {}) or {}
        stored = str(device.get("password_hash") or "")
        plain = str(device.get("password") or "")
        if not stored and not plain:
            return None
        if not given:
            return "required"
        ok = verify_password(given, stored) if stored else secrets.compare_digest(str(given).encode(), plain.encode())
        if ok:
            return None
        with _GUESS_LOCK:
            time.sleep(1.0)
        return "incorrect"

    def handle_config_request(self, payload):
        try:
            request = json.loads(payload or "{}")
            request_id = str(request.get("request_id") or "")
            action = request.get("action")
            if not request_id or action not in self._REQUEST_ACTIONS:
                return

            denied = self.password_check(request.get("password"))
            if denied:
                self._send_config_response(
                    request_id, False, auth=denied,
                    error="Incorrect password" if denied == "incorrect" else "Password required",
                )
                return

            if action == "set_password":
                self._set_password_hash(str(request.get("content") or ""))
                self._send_config_response(request_id, True)
                return

            if action == "run_action":
                error = self.run_integration_action(str(request.get("content") or ""))
                self._send_config_response(request_id, error is None, error=error)
                return

            if action in ("terminal", "terminal_stop"):
                if not self._terminal_input_enabled():
                    self._send_config_response(request_id, False, error="Terminal input is disabled on this device")
                    return
                if action == "terminal_stop":
                    self.handle_terminal_stop_message()
                else:
                    self.handle_terminal_message(str(request.get("content") or ""))
                self._send_config_response(request_id, True)
                return

            if action == "get":
                with open(_CONFIG_FILE, "r", encoding="utf-8") as f:
                    content = f.read()
                self._send_config_response(request_id, True, content=content)
                return

            content = request.get("content")
            if not isinstance(content, str) or len(content) > 1024 * 1024:
                self._send_config_response(request_id, False, error="Configuration is missing or too large")
                return
            parsed = yaml.safe_load(content)
            if not isinstance(parsed, dict):
                self._send_config_response(request_id, False, error="tuxd.conf must contain a YAML mapping")
                return
            invalid = _unstartable(parsed)
            if invalid:
                self._send_config_response(request_id, False, error=invalid)
                return

            with _CONFIG_LOCK:
                write_atomic(_CONFIG_FILE, content.replace("\r\n", "\n"), private=True)
            self._send_config_response(request_id, True)
        except Exception as e:
            self._send_config_response(request_id, False, error=str(e))

    def edit_config(self, change):
        with _CONFIG_LOCK:
            with open(_CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
            change(cfg)
            write_config(_CONFIG_FILE, cfg)
            self._config_own_write_mtime = os.path.getmtime(_CONFIG_FILE)

    def save_api_key(self, key):
        self.edit_config(lambda cfg: cfg.setdefault("home-assistant", {}).__setitem__("api_key", key))
        self.config.setdefault("home-assistant", {})["api_key"] = key

    def _set_password_hash(self, password_hash):
        if password_hash and not is_password_hash(password_hash):
            raise ValueError("Not a password hash")

        def change(cfg):
            device = cfg.setdefault("device", {})
            device.pop("password", None)
            device["password_hash"] = password_hash
        self.edit_config(change)
        live = self.config.setdefault("device", {})
        live.pop("password", None)
        live["password_hash"] = password_hash
        try:
            self.publish_terminal_lock()
        except Exception:
            pass

    def _send_config_response(self, request_id, ok, content=None, error=None, auth=None):
        sender = getattr(self, "_send_wait", None)
        if not callable(sender):
            return
        message = {"type": "config_response", "request_id": request_id, "ok": bool(ok)}
        if content is not None:
            message["content"] = content
        if error:
            message["error"] = error[:500]
        if auth:
            message["auth"] = auth
        sender(message, timeout=5.0)

    def _config_restart(self):
        print("TuxD: restarting now due to a configuration change...")
        try:
            if self._terminal_output_enabled():
                ts = datetime.datetime.now().strftime("%H:%M:%S")
                self.publish(self.terminal_output_topic, f"{ts}: Restarting TuxD...")
                time.sleep(0.5)
        except Exception:
            pass
        try:
            if not isinstance(self, HADirectBase):
                self.clear_discovery(timeout=5.0)
        except Exception:
            pass
        self._hard_restart()

    def _changed_files(self, seen):
        changed = []
        for path in seen:
            with _CONFIG_LOCK:
                try:
                    mtime = os.path.getmtime(path)
                except OSError:
                    continue
                own = path == _CONFIG_FILE and mtime == getattr(self, "_config_own_write_mtime", None)
            if mtime != seen[path]:
                if not own:
                    changed.append(path)
                seen[path] = mtime
        return changed

    def config_file_watch_loop(self):
        seen = dict.fromkeys([_CONFIG_FILE] + [p for p in [(self.config.get("device") or {}).get("extra_config_path")] if p])
        self._changed_files(seen)

        while not self._stop_event.wait(timeout=5.0):
            changed = self._changed_files(seen)
            if changed:
                msg = f"TuxD: detected external change to {changed[0]} - restarting now"
                print(msg)
                try:
                    if self._terminal_output_enabled():
                        self.publish(self.terminal_output_topic, msg)
                except Exception:
                    pass
                try:
                    self._config_restart()
                except Exception as e:
                    print(f"TuxD: restart after config change FAILED: {e!r}")
