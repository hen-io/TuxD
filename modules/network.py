import time


class NetworkMonitor:

    def __init__(self, iface):
        self.iface = iface
        self.last = None

    def _read_stat(self, name):
        try:
            with open(f"/sys/class/net/{self.iface}/statistics/{name}") as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            return None

    def sample(self):
        now = time.monotonic()
        rx, tx = self._read_stat("rx_bytes"), self._read_stat("tx_bytes")
        before, self.last = self.last, (None if rx is None or tx is None else (rx, tx, now))
        if not before or not self.last or rx < before[0] or tx < before[1]:
            return None
        seconds = max(now - before[2], 0.001)
        return tuple((cur - old) * 8 / seconds / 1_000_000 for cur, old in ((rx, before[0]), (tx, before[1])))
