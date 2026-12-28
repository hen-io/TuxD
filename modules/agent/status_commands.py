import json
import os
import re

from .shared import SENSOR_CMD_TIMEOUT, number, run_cmd, run_every

_DEFAULT_SUFFIXES = {
    "updates_available": " new updates",
}

_PLAIN = re.compile(r"[A-Za-z0-9_.,:/+@%= -]*")


class StatusCommandsMixin:
    def init_status(self):
        self.commands_status = (self.config.get("commands") or {}).get("status") or {}
        self._status_env = {}

    def _active_status_commands(self):
        return {key: cfg for key, cfg in self.commands_status.items()
                if isinstance(cfg, dict) and cfg.get("enabled", False)}

    def register_status_commands(self):
        for key, cfg in self._active_status_commands().items():
            self._sensor_discovery(
                object_id=f"status_{key}",
                name=cfg.get("name") or key.replace("_", " ").title(),
                state_topic=f"{self.base_topic}/{key}",
                icon=cfg.get("icon") or "mdi:information-outline",
                attributes_topic=f"{self.base_topic}/{key}_attributes",
                device_class=cfg.get("device_class"),
            )

    def run_status_commands_loop(self):
        run_every(self._stop_event, [
            (number(cfg.get("update_interval"), 10), lambda key=key, cfg=cfg: self._run_status_command(key, cfg))
            for key, cfg in self._active_status_commands().items() if cfg.get("cmd")
        ])

    def _run_status_command(self, key, cfg):
        expanded = cfg.get("cmd", "")
        env = dict(os.environ)
        for var, val in sorted(self._status_env.items(), key=lambda kv: -len(kv[0])):
            if _PLAIN.fullmatch(val):
                expanded = expanded.replace(f"${var}", val)
            elif re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", var):
                env[var] = val

        output = run_cmd(expanded, env=env, timeout=SENSOR_CMD_TIMEOUT)

        lines = output.split("\n")
        value = lines[0] if lines else ""
        attrs = {"lines": lines[1:]} if len(lines) > 1 else {}

        self._status_env[key] = value.replace("\0", "")

        suffix = cfg.get("suffix") or _DEFAULT_SUFFIXES.get(key, "")
        self.publish(f"{self.base_topic}/{key}", value + suffix if value else value)
        self.publish(f"{self.base_topic}/{key}_attributes", json.dumps(attrs))

    def refresh_status_command(self, key):
        cfg = self._active_status_commands().get(key)
        if not cfg or not cfg.get("cmd"):
            return False
        self._run_status_command(key, cfg)
        return True
