from modules.network import NetworkMonitor

from .shared import number, run_every


class NetworkMixin:
    def init_network(self):
        self.net_samples = {}

        self._ha_metric_names = {
            "rx_mbps": "in",
            "tx_mbps": "out",
            "combined_mbps": "in/out",
        }

        self._ha_total_names = {
            "network_in_mbps": "Network in",
            "network_out_mbps": "Network out",
            "network_combined_mbps": "Network in/out",
        }

    def _ha_iface_friendly_name(self, iface, key):
        metric = self._ha_metric_names.get(key, key)
        return f"{iface} {metric}"

    def register_network(self):
        interfaces = self.config.get("network") or []
        for n in interfaces:
            iface = n["iface"]
            base = f"{self.base_topic}/network_{iface}"
            for key in self._ha_metric_names:
                self._sensor_discovery(
                    f"net_{iface}_{key}",
                    self._ha_iface_friendly_name(iface, key),
                    f"{base}/{key}",
                    unit="Mbit/s",
                    icon="mdi:lan",
                    state_class="measurement"
                )

        if not interfaces:
            return

        self._sensor_discovery(
            "network_in_mbps",
            self._ha_total_names["network_in_mbps"],
            f"{self.base_topic}/network_in_mbps",
            unit="Mbit/s",
            icon="mdi:download-network",
            state_class="measurement"
        )
        self._sensor_discovery(
            "network_out_mbps",
            self._ha_total_names["network_out_mbps"],
            f"{self.base_topic}/network_out_mbps",
            unit="Mbit/s",
            icon="mdi:upload-network",
            state_class="measurement"
        )
        self._sensor_discovery(
            "network_in_out",
            self._ha_total_names["network_combined_mbps"],
            f"{self.base_topic}/network_in_out",
            unit="Mbit/s",
            icon="mdi:lan",
            state_class="measurement"
        )

    def network_loop(self, net_cfg):
        iface = net_cfg["iface"]
        decimals = int(number(net_cfg.get("accuracy_decimals"), 2))
        base = f"{self.base_topic}/network_{iface}"
        monitor = NetworkMonitor(iface)

        def poll():
            rx, tx = monitor.sample() or (0.0, 0.0)
            self.net_samples[iface] = (rx, tx)
            self.publish(f"{base}/rx_mbps", round(rx, decimals))
            self.publish(f"{base}/tx_mbps", round(tx, decimals))
            self.publish(f"{base}/combined_mbps", round(rx + tx, decimals))
            self.update_global_network_totals()

        monitor.sample()
        self._stop_event.wait(timeout=2)
        run_every(self._stop_event, [(number(net_cfg.get("update_interval"), 5), poll)])

    def update_global_network_totals(self):
        samples = list(self.net_samples.values())
        total_rx = sum(rx for rx, _tx in samples)
        total_tx = sum(tx for _rx, tx in samples)
        self.publish(f"{self.base_topic}/network_in_mbps", round(total_rx, 2))
        self.publish(f"{self.base_topic}/network_out_mbps", round(total_tx, 2))
        self.publish(f"{self.base_topic}/network_in_out", round(total_rx + total_tx, 2))
