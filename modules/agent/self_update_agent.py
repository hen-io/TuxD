import json
import threading


class SelfUpdateMixin:
    def init_self_update(self):
        device_cfg = self.config.get("device", {}) or {}
        self._self_update_interval = float(device_cfg.get("self_update_check_interval", 300))
        self._self_update_allow_install = bool(device_cfg.get("self_update_allow_install", True))
        self._self_update_installing = False
        self._self_update_last_state = None

    def register_self_update(self):
        base = f"{self.base_topic}/self_update"

        command_topic = f"{base}/set" if self._self_update_allow_install else None

        self._update_discovery(
            "self_update",
            "TuxD Agent Update",
            f"{base}/state",
            command_topic=command_topic,
            icon="mdi:linux",
            entity_category="diagnostic",
        )

        self._button_discovery(
            "self_update_check",
            "Check for TuxD Agent Updates",
            f"{base}/check/set",
            icon="mdi:cloud-refresh",
            entity_category="diagnostic",
        )

        if not self._self_update_installing and self._self_update_last_state is None:
            self.publish(
                f"{base}/state",
                json.dumps({
                    "installed_version": self.version,
                    "latest_version": self.version,
                    "title": "TuxD Agent",
                    "in_progress": False,
                }),
                retain=True,
            )

    def _self_update_check(self, force=False):
        if not callable(self._update_checker):
            return None, None, None, None
        try:
            return self._update_checker(force=force)
        except Exception:
            return None, None, None, None

    def _publish_self_update_state(self, force=False):
        base = f"{self.base_topic}/self_update"
        new_version, src_type, src_val, release_notes = self._self_update_check(force=force)

        state = {
            "installed_version": self.version,
            "latest_version": new_version if new_version else self.version,
            "title": "TuxD Agent",
        }
        if new_version and src_type:
            summary = (release_notes or {}).get("summary") or ""
            if len(summary) > 4000:
                summary = summary[:4000].rstrip() + "..."
            state["release_summary"] = summary or f"{new_version} available via the {src_type} update source."
            release_url = (release_notes or {}).get("url")
            if release_url:
                state["release_url"] = release_url

        self._self_update_last_state = dict(state)
        if self._self_update_installing:
            state["in_progress"] = True
        self.publish(f"{base}/state", json.dumps(state), retain=True)

        if new_version and not (release_notes or {}).get("failed_recently"):
            self._update_status = "Update available"
        elif not new_version:
            self._update_status = "Up to date"
        self.publish(f"{self.base_topic}/update_status", self._update_status, retain=True)
        return new_version, release_notes or {}

    def _set_self_update_progress(self, in_progress):
        if not self._self_update_last_state:
            return
        state = dict(self._self_update_last_state)
        state["in_progress"] = in_progress
        self.publish(f"{self.base_topic}/self_update/state", json.dumps(state), retain=True)

    def handle_self_update_check(self):
        threading.Thread(target=lambda: self._publish_self_update_state(force=True), daemon=True).start()

    def self_update_loop(self):
        auto_update = bool((self.config.get("device") or {}).get("auto_update", False))
        while not self._stop_event.is_set():
            try:
                new_version, notes = self._publish_self_update_state()
                if (auto_update and new_version and not notes.get("failed_recently")
                        and not getattr(self, "_busy_count", 0)):
                    self.handle_self_update_install()
            except Exception:
                pass
            self._stop_event.wait(timeout=max(30.0, self._self_update_interval))

    def handle_self_update_install(self):
        if self._self_update_allow_install:
            self._start_self_update_install()

    def _start_self_update_install(self):
        if self._self_update_installing or not callable(self._update_applier):
            return
        self._self_update_installing = True
        threading.Thread(target=self._run_self_update_install, daemon=True).start()

    def _run_self_update_install(self):
        try:
            new_version, src_type, src_val, _release_notes = self._self_update_check(force=True)
            if not new_version or not src_type or not src_val:
                return
            self._set_self_update_progress(True)
            if self._terminal_output_enabled():
                self.publish(self.terminal_output_topic, f"Installing TuxD {new_version}...")
            self._update_applier(new_version, src_type, src_val)
            self._self_update_failed()
        except Exception as e:
            self._self_update_failed(e)
        finally:
            self._self_update_installing = False
            self._set_self_update_progress(False)

    def _self_update_failed(self, error=None):
        self._update_status = "Update failed"
        self.publish(f"{self.base_topic}/update_status", self._update_status, retain=True)
        if self._terminal_output_enabled():
            self.publish(self.terminal_output_topic,
                         f"[TuxD update failed{f': {error}' if error else ''} - still on {self.version}]")

    def handle_self_update_install_from_url(self, url):
        if not self._self_update_allow_install or self._self_update_installing:
            return
        if not callable(self._update_applier):
            return
        url = (url or "").strip()
        if not url.lower().startswith(("https://", "http://")):
            return
        device = self.config.get("device", {}) or {}
        if device.get("password_hash") or device.get("password"):
            if self._terminal_output_enabled():
                self.publish(self.terminal_output_topic,
                             "[Install from URL refused: this device has a password. Update from GitHub instead.]")
            return

        self._self_update_installing = True
        threading.Thread(target=self._run_self_update_install_from_url, args=(url,), daemon=True).start()

    def _run_self_update_install_from_url(self, url):
        try:
            self._set_self_update_progress(True)
            if self._terminal_output_enabled():
                self.publish(self.terminal_output_topic, f"Installing TuxD from {url}...")
            self._update_applier("offline-tarball", "url", url)
            self._self_update_failed()
        except Exception as e:
            self._self_update_failed(e)
        finally:
            self._self_update_installing = False
            self._set_self_update_progress(False)
