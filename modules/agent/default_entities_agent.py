from pathlib import Path

import yaml

from .shared import SENSOR_CMD_TIMEOUT, number, run_cmd, run_every

_BIN = Path(__file__).resolve().parent.parent.parent / "bin"


def _object_id(s):
    return s.get("object_id") or s.get("name", "").lower().replace(" ", "_")


class DefaultEntitiesMixin:
    def init_default_entities(self):
        self._default_entities = []
        try:
            path = _BIN / "default_entities.yaml"
            if path.exists():
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                self._default_entities = [s for s in data.get("sensors") or []
                                          if isinstance(s, dict) and s.get("enabled", True)]
        except Exception:
            pass

    def register_default_entities(self):
        for s in self._default_entities:
            object_id = _object_id(s)
            self._sensor_discovery(
                object_id=f"builtin_{object_id}",
                name=s.get("name", object_id),
                state_topic=f"{self.base_topic}/builtin/{object_id}",
                unit=s.get("unit_of_measurement"),
                icon=s.get("icon"),
                entity_category=s.get("entity_category"),
                device_class=s.get("device_class"),
            )

    def _poll_default_entity(self, s):
        value = run_cmd(s["cmd"], timeout=SENSOR_CMD_TIMEOUT).split("\n")[0]
        self.publish(f"{self.base_topic}/builtin/{_object_id(s)}", value + s.get("suffix", "") if value else value)

    def run_default_entities_loop(self):
        run_every(self._stop_event, [
            (number(s.get("update_interval"), 60), lambda s=s: self._poll_default_entity(s))
            for s in self._default_entities if s.get("cmd")
        ])
