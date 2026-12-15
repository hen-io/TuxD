import asyncio
import hashlib
import json
import queue
import secrets
import ssl
import sys
import threading
import time

from .shared import slugify

try:
    import websockets
except ImportError:
    websockets = None


_MAX_TEXT = 4000

class _FakeMqttClient:
    def __init__(self, backend):
        self._backend = backend

    def subscribe(self, *_args, **_kwargs):
        pass

    def loop_stop(self):
        pass

    def disconnect(self):
        self._backend._shutdown()


class _IncomingMsg:
    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = payload.encode()


class HADirectBase:

    _HEARTBEAT_INTERVAL = 5.0
    _HEARTBEAT_TIMEOUT = 10.0

    def __init__(self, config, version, log_file=None, log_level="all"):
        if websockets is None:
            raise RuntimeError(
                "connection_mode: direct requires the 'websockets' package - "
                "pip install websockets (or apt install python3-websockets)"
            )

        self.config = config
        self.version = version
        self.log_file = log_file
        self.client = _FakeMqttClient(self)

        self.base_topic = f"tuxd/{config['device']['name']}"
        self.device_slug = slugify(config["device"]["name"])

        self.tty_output = config["device"].get("tty_output", False)
        self.refresh_interval = config["device"].get("refresh_entities", 300)

        self.state_cache = {}

        self.device_info = {
            "identifiers": [config["device"]["name"]],
            "name": config["device"]["name"],
            "manufacturer": "Henrik Isefjær Olsen",
            "model": f"TuxD Linux Agent Version {self.version}",
            "sw_version": self.version,
        }

        self._use_color = bool(getattr(sys.stdout, "isatty", lambda: False)())
        self._CLR_GRAY = "\033[90m"
        self._CLR_RESET = "\033[0m"
        self._interactive = self._use_color

        self._state_topic_to_name = {}
        self._cmd_queue = None
        self._known_discovery_topics = set()
        self._stop_event = threading.Event()
        self._broker_lost = False

        self._loop = None
        self._ws = None
        self._send_lock = None
        self._thread = None
        self._connected_event = threading.Event()
        self._auth_error = None
        self._last_activity = 0.0

    def _log(self, msg):
        print(self._gray(msg) if self._use_color else msg)
        if self.log_file is not None:
            try:
                ts = time.strftime("%Y-%m-%d %H:%M:%S")
                self.log_file.write(f"[{ts}] {msg}\n")
                self.log_file.flush()
            except Exception:
                pass

    def _gray(self, text):
        if not self._use_color:
            return str(text)
        return f"{self._CLR_GRAY}{text}{self._CLR_RESET}"


    def connect(self):
        ha_cfg = self.config.get("home-assistant") or {}
        url = (ha_cfg.get("url") or "").strip()
        if not url:
            raise RuntimeError("connection_mode: direct requires home-assistant.url to be set")

        if url.startswith("http://") and not bool(ha_cfg.get("allow_insecure", False)):
            raise RuntimeError(
                "connection_mode: direct requires an https:// home-assistant.url - "
                "http:// would send the pairing key and every command in plaintext. "
                "Set home-assistant.allow_insecure: true only if you specifically "
                "intend to run without encryption (e.g. a fully isolated local network)."
            )

        self._ha_url = url
        self._pairing_key = ha_cfg.get("pairing_key", "")
        self._api_key = ha_cfg.get("api_key", "") or self._own_api_key()
        self._auth_key = self._api_key or self._pairing_key
        self._verify_ssl = bool(ha_cfg.get("verify_ssl", True))
        self._retry_delay = float(ha_cfg.get("retry_delay", 15))

        self._thread = threading.Thread(target=self._thread_main, daemon=True)
        self._thread.start()

        got_result = self._connected_event.wait(timeout=15)
        if self._auth_error:
            raise RuntimeError(f"Home Assistant rejected connection: {self._auth_error}{self._approval_hint()}")
        if not got_result and self.tty_output:
            print(self._gray("Direct: still trying to reach Home Assistant, continuing in background..."))

    def _own_api_key(self):
        save = getattr(self, "save_api_key", None)
        if not self._pairing_key or not callable(save):
            return ""
        key = secrets.token_hex(32)
        try:
            save(key)
        except Exception as e:
            self._log(f"Direct: could not save this agent's own key ({e}) - using the pairing key")
            return ""
        return key

    def _hello(self, model):
        hello = {
            "type": "hello",
            "auth": self._auth_key,
            "device_id": self.config["device"]["name"],
            "sw_version": self.version,
            "model": model,
        }
        if self._pairing_key and self._auth_key != self._pairing_key:
            hello["pairing_key"] = self._pairing_key
        return hello

    def _approval_hint(self):
        if not self._pairing_key:
            return ""
        fingerprint = hashlib.sha256(self._auth_key.encode("utf-8")).hexdigest()[:8]
        return (" - a new agent waits for approval in Home Assistant: TuxD, Configure, "
                f"Review new devices (its key there: {fingerprint})")

    def _thread_main(self):
        try:
            asyncio.run(self._run())
        except Exception as e:
            if self.tty_output:
                print(self._gray(f"Direct: connection thread ended: {e!r}"))

    async def _run(self):
        self._loop = asyncio.get_running_loop()
        self._send_lock = asyncio.Lock()
        ws_url = _to_ws_url(self._ha_url) + "/api/tuxd/ws"
        ssl_ctx = None
        if ws_url.startswith("wss://"):
            ssl_ctx = ssl.create_default_context()
            if not self._verify_ssl:
                ssl_ctx.check_hostname = False
                ssl_ctx.verify_mode = ssl.CERT_NONE

        while not self._stop_event.is_set():
            try:
                async with websockets.connect(ws_url, ssl=ssl_ctx, open_timeout=10) as ws:
                    self._ws = ws
                    await ws.send(json.dumps(self._hello(f"TuxD Linux Agent Version {self.version}")))

                    ack_raw = await asyncio.wait_for(ws.recv(), timeout=10)
                    ack = json.loads(ack_raw)
                    if ack.get("type") == "error":
                        self._auth_error = ack.get("message", "unknown error")
                        self._connected_event.set()
                        return
                    self._auth_error = None
                    self._broker_lost = False

                    self.refresh_discovery()
                    self._resend_all_state()
                    self._connected_event.set()
                    self._last_activity = time.monotonic()
                    self._log("Direct: connected to Home Assistant")

                    heartbeat_task = asyncio.create_task(self._heartbeat_watchdog())
                    try:
                        async for raw in ws:
                            self._last_activity = time.monotonic()
                            self._handle_incoming(raw)
                    finally:
                        heartbeat_task.cancel()
                        try:
                            await heartbeat_task
                        except (asyncio.CancelledError, Exception):
                            pass
            except Exception as e:
                self._log(f"Direct: connection error: {e!r}")
                self._ws = None
                self._broker_lost = True
                self._connected_event.set()
                try:
                    self.close_all_tty_sessions()
                except Exception:
                    pass
                if self._stop_event.is_set():
                    break
                await asyncio.sleep(self._retry_delay)
                if self._stop_event.is_set():
                    break
                self._log(f"Direct: still disconnected after {self._retry_delay:.0f}s - restarting...")
                self._hard_restart()

    async def _heartbeat_watchdog(self):
        try:
            while True:
                await asyncio.sleep(self._HEARTBEAT_INTERVAL)
                if self._ws is None:
                    return
                try:
                    await self._ws.send(json.dumps({"type": "ping"}))
                except Exception:
                    return
                idle = time.monotonic() - self._last_activity
                if idle > self._HEARTBEAT_TIMEOUT:
                    self._log(
                        f"Direct: no response from Home Assistant for over "
                        f"{self._HEARTBEAT_TIMEOUT:.0f}s (connection looked open but "
                        f"was not) - restarting..."
                    )
                    self._hard_restart()
                    return
        except asyncio.CancelledError:
            pass

    def _queue_command(self, key, payload):
        if self._cmd_queue is None:
            self._cmd_queue = queue.Queue()
            threading.Thread(target=self._command_worker, daemon=True).start()
        self._cmd_queue.put((key, payload))

    def _command_worker(self):
        while True:
            key, payload = self._cmd_queue.get()
            self._dispatch_command(key, payload)

    def _dispatch_command(self, key, payload):
        try:
            self.on_message(None, None, _IncomingMsg(key, payload))
        except Exception as e:
            if self.tty_output:
                print(self._gray(f"Direct: on_message failed for {key}: {e!r}"))

    def _handle_incoming(self, raw):
        try:
            msg = json.loads(raw)
        except Exception:
            return
        if not isinstance(msg, dict):
            return
        if msg.get("type") == "command":
            key = msg.get("key", "")
            payload = msg.get("payload", "")
            if "/config/" in key:
                threading.Thread(target=self._dispatch_command, args=(key, payload), daemon=True).start()
            else:
                self._queue_command(key, payload)
        elif msg.get("type") == "ping":
            self._send_nowait({"type": "pong"})
        elif msg.get("type") == "tty_open":
            threading.Thread(target=self.open_tty_session, daemon=True, args=(
                msg.get("session"), msg.get("cols", 80), msg.get("rows", 24), msg.get("password"),
            )).start()
        elif msg.get("type") == "tty_input":
            self.write_tty_session(msg.get("session"), msg.get("data", ""))
        elif msg.get("type") == "tty_resize":
            self.resize_tty_session(msg.get("session"), msg.get("cols", 80), msg.get("rows", 24))
        elif msg.get("type") == "tty_close":
            self.close_tty_session(msg.get("session"))

    def _resend_all_state(self):
        for topic, payload in list(self.state_cache.items()):
            if topic.startswith("homeassistant/") and topic.endswith("/config"):
                continue
            self._send_nowait({"type": "state", "key": topic, "value": payload, "retain": True})

    async def _locked_send(self, payload):
        async with self._send_lock:
            await self._ws.send(payload)

    def _send_nowait(self, obj):
        if self._loop is None or self._ws is None or self._send_lock is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self._locked_send(json.dumps(obj)), self._loop)
        except Exception:
            pass

    def _send_wait(self, obj, timeout):
        if self._loop is None or self._ws is None or self._send_lock is None:
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is self._loop:
            self._send_nowait(obj)
            return
        try:
            future = asyncio.run_coroutine_threadsafe(self._locked_send(json.dumps(obj)), self._loop)
            future.result(timeout=timeout)
        except Exception:
            pass

    def _shutdown(self):
        self._stop_event.set()
        if self._loop is not None and self._ws is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._ws.close(), self._loop)
            except Exception:
                pass


    def publish(self, topic, payload, retain=True):
        if not isinstance(payload, str):
            payload = str(payload)

        is_discovery = topic.startswith("homeassistant/") and topic.endswith("/config")
        if not is_discovery and len(payload) > _MAX_TEXT and not payload.lstrip().startswith(("{", "[")):
            payload = payload[:_MAX_TEXT] + " …"
        if retain and is_discovery:
            self._known_discovery_topics.add(topic)

        self.state_cache[topic] = payload

        if self.tty_output:
            if is_discovery:
                try:
                    data = json.loads(payload) if payload else {}
                    name = data.get("name") or "unknown"
                    st = data.get("state_topic")
                    if st:
                        self._state_topic_to_name[st] = name
                except Exception:
                    pass
            else:
                name = self._state_topic_to_name.get(topic) or topic.rsplit("/", 1)[-1]
                print(self._gray(f"Sent data: {name} = {payload}"))

        if is_discovery:
            domain, object_id = _parse_discovery_topic(topic)
            if domain is None:
                return
            if payload == "":
                self._send_nowait({"type": "discovery_clear", "domain": domain, "object_id": object_id})
            else:
                self._send_nowait({
                    "type": "discovery",
                    "domain": domain,
                    "object_id": object_id,
                    "config": json.loads(payload),
                })
        else:
            self._send_nowait({"type": "state", "key": topic, "value": payload, "retain": retain})

    def get_state(self, topic: str):
        return self.state_cache.get(topic, "")

    def clear_discovery(self, timeout=2.0):
        per_message_timeout = min(float(timeout), 1.0)
        for topic in list(self._known_discovery_topics):
            domain, object_id = _parse_discovery_topic(topic)
            if domain is None:
                continue
            self.state_cache[topic] = ""
            self._send_wait(
                {"type": "discovery_clear", "domain": domain, "object_id": object_id},
                per_message_timeout,
            )


    def _discovery_topic(self, domain, object_id):
        return f"homeassistant/{domain}/{self.config['device']['name']}/{object_id}/config"


def _to_ws_url(http_url: str) -> str:
    if http_url.startswith("https://"):
        return "wss://" + http_url[len("https://"):].rstrip("/")
    if http_url.startswith("http://"):
        return "ws://" + http_url[len("http://"):].rstrip("/")
    return http_url.rstrip("/")


def _parse_discovery_topic(topic: str):
    parts = topic.split("/")
    if len(parts) != 5 or parts[0] != "homeassistant" or parts[4] != "config":
        return None, None
    return parts[1], parts[3]
