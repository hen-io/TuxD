import threading
import time

from modules.disks import disk_space, read_diskstats, smart_status

from .shared import number, run_every

_SMART_SECONDS = 600


class DisksMixin:
    def init_disks(self):
        self.disk_rates = {}
        self.disk_spaces = {}
        self._smart_failing = set()
        self._smart_lock = threading.Lock()

    def register_disks(self):
        disks = self.config.get("disk") or []
        for d in disks:
            name = d["name"]
            base = f"{self.base_topic}/disk_{name}"

            metrics = {
                "reads": "MB/s",
                "writes": "MB/s",
                "read_writes": "MB/s",
                "used_space_gb": "GB",
                "free_space_gb": "GB",
                "used_space": "%",
            }

            if d.get("smart_enabled", True):
                metrics["smart_errors"] = None

            sensor_names = {
                "used_space_gb": f"{name} Storage Used GB",
                "free_space_gb": f"{name} Storage Free GB",
                "used_space": f"{name} Storage Used %",
            }

            for key, unit in metrics.items():
                if key == "used_space":
                    ha_object_id = f"{self.device_slug}__{name}_storage_used"
                elif key == "used_space_gb":
                    ha_object_id = f"{self.device_slug}_{name}_storage_used_gb"
                else:
                    ha_object_id = None
                self._sensor_discovery(
                    f"disk_{name}_{key}",
                    sensor_names.get(key) or f"{name} {key.replace('_', ' ').title()}",
                    f"{base}/{key}",
                    unit=unit,
                    icon="mdi:harddisk",
                    state_class="measurement",
                    ha_object_id=ha_object_id,
                )

        if len(disks) < 2:
            return

        for object_id, name, unit in (
            ("storage_used_gb", "Storage Used GB", "GB"),
            ("storage_free_gb", "Storage Free GB", "GB"),
            ("storage_used_pct", "Storage Used %", "%"),
            ("i_o_reads", "I/O reads", "MB/s"),
            ("i_o_writes", "I/O writes", "MB/s"),
            ("i_o_rw", "I/O RW", "MB/s"),
        ):
            self._sensor_discovery(
                object_id,
                name,
                f"{self.base_topic}/{object_id}",
                unit=unit,
                icon="mdi:harddisk",
                state_class="measurement",
                ha_object_id=f"{self.device_slug}_{object_id}" if unit == "GB" else None,
            )

    def disk_loop(self, disk_cfg):
        interval = number(disk_cfg.get("update_interval"), 10)
        last = [None]

        def poll():
            self._poll_disk_space(disk_cfg)
            self._poll_disk_rates(disk_cfg, last)
            self.update_global_disk_totals()

        jobs = [(interval, poll)]
        if disk_cfg.get("smart_enabled", True):
            jobs.append((max(_SMART_SECONDS, interval), lambda: self._poll_smart(disk_cfg)))
        run_every(self._stop_event, jobs)

    def _poll_disk_space(self, disk_cfg):
        name, mount = disk_cfg["name"], disk_cfg["mount"]
        space = disk_space(mount)
        if space is None:
            return
        self.disk_spaces[name] = space
        decimals = int(number(disk_cfg.get("accuracy_decimals"), 2))
        base = f"{self.base_topic}/disk_{name}"
        self.publish(f"{base}/used_space_gb", round(space["used_gb"], decimals))
        self.publish(f"{base}/free_space_gb", round(space["free_gb"], decimals))
        self.publish(f"{base}/used_space", round(space["used_pct"], decimals))
        if mount == "/":
            full = round(space["used_pct"], 1) >= 100
            self.set_standing_error("root_full", "Root storage is full" if full else "")

    def _poll_disk_rates(self, disk_cfg, last):
        name, dev = disk_cfg["name"], disk_cfg["dev"]
        stats, now = read_diskstats(dev), time.monotonic()
        before, last[0] = last[0], (stats + (now,) if stats else None)
        rates = (0.0, 0.0)
        if before and stats and stats[0] >= before[0] and stats[1] >= before[1]:
            seconds = max(now - before[2], 0.001)
            rates = tuple((cur - old) / seconds / 1_000_000 for cur, old in zip(stats, before))
        self.disk_rates[dev] = rates
        if not before and stats:
            return
        decimals = int(number(disk_cfg.get("accuracy_decimals"), 2))
        base = f"{self.base_topic}/disk_{name}"
        self.publish(f"{base}/reads", round(rates[0], decimals))
        self.publish(f"{base}/writes", round(rates[1], decimals))
        self.publish(f"{base}/read_writes", round(sum(rates), decimals))

    def _poll_smart(self, disk_cfg):
        name = disk_cfg["name"]
        status = smart_status(f"/dev/{disk_cfg['dev']}")
        if status is None:
            return
        errors, failing = status
        self.publish(f"{self.base_topic}/disk_{name}/smart_errors", errors)
        with self._smart_lock:
            (self._smart_failing.add if failing else self._smart_failing.discard)(name)
            names = ", ".join(sorted(self._smart_failing))
            self.set_standing_error("disk_failing", f"Disk failing (SMART): {names}" if names else "")

    def update_global_disk_totals(self):
        disks = self.config.get("disk") or []
        if len(disks) < 2:
            return
        rates = list(self.disk_rates.values())
        if len(rates) >= 2:
            total_read = sum(r for r, _w in rates)
            total_write = sum(w for _r, w in rates)
            self.publish(f"{self.base_topic}/i_o_reads", round(total_read, 2))
            self.publish(f"{self.base_topic}/i_o_writes", round(total_write, 2))
            self.publish(f"{self.base_topic}/i_o_rw", round(total_read + total_write, 2))

        spaces = list(self.disk_spaces.values())
        if len(spaces) >= 2:
            total_used = sum(s["used_gb"] for s in spaces)
            total_free = sum(s["free_gb"] for s in spaces)
            total = total_used + total_free
            used_pct = round(total_used / total * 100, 2) if total > 0 else 0
            self.publish(f"{self.base_topic}/storage_used_gb", round(total_used, 2))
            self.publish(f"{self.base_topic}/storage_free_gb", round(total_free, 2))
            self.publish(f"{self.base_topic}/storage_used_pct", used_pct)
