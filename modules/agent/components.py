import json
import os
import socket

from .shared import number, run_every


class ComponentSensorsMixin:
    def init_components(self):
        self.commands_components = self.config.get("components") or {}
        self._cpu_baseline = {}

    def _component_cfg(self, key):
        cfg = self.commands_components.get(key)
        return cfg if isinstance(cfg, dict) else {}

    def register_component_sensors(self):
        if self._component_cfg("cpu_load").get("enabled", False):
            self._sensor_discovery(
                "cpu_load",
                "CPU load",
                f"{self.base_topic}/cpu_load",
                unit="%",
                icon="mdi:cpu-64-bit",
                state_class="measurement"
            )

            host_cpu_cfg = self._component_cfg("cpu_load").get("host_cpu_load") or {}
            if host_cpu_cfg.get("enabled", False):
                host_name = host_cpu_cfg.get("name") or "Host CPU Load"
                agent_name = str(self.config["device"]["name"])
                if not host_name.lower().startswith(agent_name.lower() + " "):
                    host_name = f"{agent_name} {host_name}"
                attrs_topic = f"{self.base_topic}/host_cpu_load_attrs"
                self._sensor_discovery(
                    "host_cpu_load",
                    host_name,
                    f"{self.base_topic}/host_cpu_load",
                    unit="%",
                    icon="mdi:cpu-64-bit",
                    state_class="measurement",
                    attributes_topic=attrs_topic
                )
                self.publish(attrs_topic, json.dumps({"hostname": self.config["device"]["name"]}))

        if self._component_cfg("memory_used").get("enabled", False):
            self._sensor_discovery(
                "memory_used_percent",
                "Memory used percent",
                f"{self.base_topic}/memory_used_percent",
                unit="%",
                icon="mdi:memory",
                ha_object_id=f"{self.device_slug}_memory_used",
                state_class="measurement"
            )

        if self._component_cfg("iowait").get("enabled", False):
            self._sensor_discovery(
                "iowait_pct",
                "iowait",
                f"{self.base_topic}/iowait",
                unit="%",
                icon="mdi:timer-sand",
                state_class="measurement"
            )

        self._sensor_discovery(
            "update_status",
            "Update status",
            f"{self.base_topic}/update_status",
            icon="mdi:update",
            entity_category="diagnostic"
        )
        self.publish(f"{self.base_topic}/update_status", self._update_status, retain=True)

        self._sensor_discovery(
            "startup_time",
            "Startup time",
            f"{self.base_topic}/startup_time",
            icon="mdi:clock-start",
            entity_category="diagnostic"
        )
        self.publish(f"{self.base_topic}/startup_time", self._startup_time, retain=True)

        mode = str((self.config.get("tuxd") or {}).get("connection_mode", "mqtt")).strip().lower()
        if mode == "direct":
            self.publish(self._discovery_topic("sensor", "mqtt_base_topic"), "", retain=True)
        else:
            self._sensor_discovery(
                "mqtt_base_topic",
                "MQTT Base Topic",
                f"{self.base_topic}/mqtt_base_topic",
                icon="mdi:folder-network",
                entity_category="config"
            )
            self.publish(f"{self.base_topic}/mqtt_base_topic", self.base_topic, retain=True)

        self._sensor_discovery(
            "agent_icon",
            "Agent icon",
            f"{self.base_topic}/agent_icon",
            icon="mdi:image-marker-outline",
            entity_category="diagnostic"
        )
        self.publish(
            f"{self.base_topic}/agent_icon",
            self.config.get("device", {}).get("agent_icon") or "mdi:server",
            retain=True
        )

        if self._component_cfg("system_load").get("enabled", True):
            for minutes in (1, 5, 15):
                self._sensor_discovery(
                    f"load_avg_{minutes}m",
                    f"Load average {minutes}m",
                    f"{self.base_topic}/load_avg_{minutes}m",
                    icon="mdi:gauge",
                    state_class="measurement"
                )

        web_cfg = self._component_cfg("web_check")
        if web_cfg.get("enabled", False):
            self._binary_sensor_discovery(
                "web_check",
                web_cfg.get("name") or "Internet",
                f"{self.base_topic}/web_check",
                device_class="connectivity",
                icon=web_cfg.get("icon") or "mdi:cloud-check"
            )


    def _read_cpu_aggregate(self):
        with open("/proc/stat", "r", encoding="utf-8", errors="replace") as f:
            parts = f.readline().split()
        if not parts or parts[0] != "cpu":
            raise RuntimeError("Unexpected /proc/stat format")
        nums = ([int(x) for x in parts[1:9]] + [0] * 8)[:8]
        return sum(nums), nums[3], nums[4]

    def _cpu_count(self):
        return os.cpu_count() or 1

    @staticmethod
    def _calc_cpu_and_iowait_pct(prev, cur, include_iowait_as_idle=False):
        total, idle, iowait = (c - p for c, p in zip(cur, prev))
        if total <= 0:
            return None, None
        busy = total - idle - (iowait if include_iowait_as_idle else 0)
        return tuple(max(0.0, min(100.0, part / total * 100.0)) for part in (busy, iowait))

    def _cpu_since_last(self, sensor, include_iowait_as_idle=False):
        now = self._read_cpu_aggregate()
        before = self._cpu_baseline.get(sensor)
        self._cpu_baseline[sensor] = now
        if before is None:
            return None, None
        return self._calc_cpu_and_iowait_pct(before, now, include_iowait_as_idle)

    def _poll_web_check(self):
        host = str(self._component_cfg("web_check").get("host") or "1.1.1.1")
        try:
            with socket.create_connection((host, 53), timeout=2):
                ok = True
        except OSError:
            ok = False
        self.publish(f"{self.base_topic}/web_check", "ON" if ok else "OFF", retain=True)

    def _poll_cpu_load(self):
        cfg = self._component_cfg("cpu_load")
        usage, _iowait = self._cpu_since_last("cpu_load", bool(cfg.get("include_iowait_as_idle", False)))
        if usage is None:
            return
        decimals = int(number(cfg.get("accuracy_decimals"), 2))
        scaled = str(cfg.get("scale", "normalized")).strip().lower() == "scaled"
        self.publish(f"{self.base_topic}/cpu_load", round(usage * (self._cpu_count() if scaled else 1), decimals))

        host_cfg = cfg.get("host_cpu_load") or {}
        if host_cfg.get("enabled", False):
            host_cores = max(1, int(number(host_cfg.get("host_cores"), 1)))
            host_load = min(100.0, usage * self._cpu_count() / host_cores)
            self.publish(f"{self.base_topic}/host_cpu_load", round(host_load, decimals))

    def _poll_iowait(self):
        _usage, iowait = self._cpu_since_last("iowait")
        if iowait is not None:
            decimals = int(number(self._component_cfg("iowait").get("accuracy_decimals"), 2))
            self.publish(f"{self.base_topic}/iowait", round(iowait, decimals))

    def _poll_system_load(self):
        for minutes, load in zip((1, 5, 15), os.getloadavg()):
            self.publish(f"{self.base_topic}/load_avg_{minutes}m", round(load, 2))

    def _poll_memory_used(self):
        mem = {}
        with open("/proc/meminfo", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                key, _, value = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    mem[key] = int(value.split()[0])
        used = (mem["MemTotal"] - mem["MemAvailable"]) / mem["MemTotal"] * 100.0
        decimals = int(number(self._component_cfg("memory_used").get("accuracy_decimals"), 2))
        self.publish(f"{self.base_topic}/memory_used_percent", round(used, decimals))

    def component_sensors_loop(self):
        jobs = []
        for key, (seconds, default_on, poll) in {
            "web_check": (3, False, self._poll_web_check),
            "cpu_load": (5, False, self._poll_cpu_load),
            "iowait": (5, False, self._poll_iowait),
            "system_load": (60, True, self._poll_system_load),
            "memory_used": (10, False, self._poll_memory_used),
        }.items():
            cfg = self._component_cfg(key)
            if cfg.get("enabled", default_on):
                jobs.append((number(cfg.get("update_interval"), seconds), poll))

        for sensor in ("cpu_load", "iowait"):
            try:
                self._cpu_since_last(sensor)
            except Exception:
                pass
        self._stop_event.wait(timeout=2)
        run_every(self._stop_event, jobs)
