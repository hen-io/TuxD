import threading


class UpdateCheckMixin:

    def init_update_check(self):
        self._update_check_lock = threading.Lock()

    def register_update_check(self):
        self._button_discovery(
            "check_all_updates",
            "Check for All Updates",
            f"{self.base_topic}/check_updates/set",
            icon="mdi:cloud-refresh",
            entity_category="diagnostic",
        )

    def _update_checks(self):
        return (
            ("TuxD", lambda: self._publish_self_update_state(force=True)),
            ("TugBoat", lambda: self.handle_tugboat_check_updates(wait=True)),
            ("Docker", self.check_docker_images_now),
            ("host", self.check_host_updates_now),
        )

    def handle_check_all_updates(self, wait=False):
        if not self._update_check_lock.acquire(blocking=False):
            return False

        def work():
            try:
                with self.busy(self.tr("Check for all updates")):
                    for name, check in self._update_checks():
                        if self._stop_event.is_set():
                            return
                        try:
                            check()
                        except Exception as e:
                            if self._terminal_output_enabled():
                                self.publish(self.terminal_output_topic, f"[{name} update check failed: {e}]")
            finally:
                self._update_check_lock.release()

        if wait:
            work()
        else:
            threading.Thread(target=work, daemon=True).start()
        return True
