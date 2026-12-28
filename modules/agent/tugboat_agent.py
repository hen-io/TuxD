import base64
import json
import os
import threading
import time
from datetime import datetime, timezone

from .shared import slugify as _slug
from modules.tugboat import ACTIONS, HOST_ACTIONS, ONE_STACK_ACTIONS, list_backups, read_status, run_command, stack_names, status_file_path

LOCAL_ICON_TYPES = {".png": "image/png", ".svg": "image/svg+xml", ".webp": "image/webp",
                    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif"}
LOCAL_ICON_MAX_BYTES = 128 * 1024
_LOCAL_ICONS = {}


def _local_icon(folder, rel):
    if not folder or not isinstance(rel, str) or not rel.strip():
        return ""
    root = os.path.realpath(folder)
    path = os.path.realpath(os.path.join(root, rel.strip()))
    kind = LOCAL_ICON_TYPES.get(os.path.splitext(path)[1].lower())
    if not kind or os.path.commonpath([root, path]) != root:
        return ""
    try:
        st = os.stat(path)
    except OSError:
        return ""
    if st.st_size > LOCAL_ICON_MAX_BYTES:
        return ""
    cached = _LOCAL_ICONS.get(path)
    if cached and cached[0] == (st.st_mtime, st.st_size):
        return cached[1]
    try:
        with open(path, "rb") as f:
            data = f.read(LOCAL_ICON_MAX_BYTES + 1)
    except OSError:
        return ""
    uri = f"data:{kind};base64,{base64.b64encode(data).decode()}" if len(data) <= LOCAL_ICON_MAX_BYTES else ""
    _LOCAL_ICONS[path] = ((st.st_mtime, st.st_size), uri)
    return uri


class TugboatMixin:

    def init_tugboat(self):
        cfg = self.config.get("tugboat", {}) or {}
        self._tugboat_enabled = bool(cfg.get("enabled", False))
        self._tugboat_path = str(cfg.get("path") or "").strip()
        self._tugboat_python_bin = str(cfg.get("python_bin") or "python3").strip() or "python3"
        self._tugboat_interval = 300.0
        self._tugboat_known_stacks = []
        self._tugboat_stack_placeholder = self.tr("Select stack...")
        self._tugboat_action_placeholder = self.tr("Select action...")
        self._tugboat_all_stacks = self.tr("All stacks")
        self._tugboat_actions = {self.tr(label): flag for label, flag in ACTIONS.items()}
        self._tugboat_selected_stack = self._tugboat_stack_placeholder
        self._tugboat_selected_action = self._tugboat_action_placeholder
        self._tugboat_running = False
        self._tugboat_run_lock = threading.Lock()
        self._tugboat_backup_default = self.tr("Newest backup")
        self._tugboat_selected_backup = self._tugboat_backup_default
        self._tugboat_backups = []
        self._tugboat_images = {}
        self._tugboat_ages = set()

    def _tugboat_claim(self):
        with self._tugboat_run_lock:
            if self._tugboat_running:
                return False
            self._tugboat_running = True
            return True

    def _tugboat_active(self):
        if not self._tugboat_enabled or not self._tugboat_path:
            return False
        return os.path.isfile(os.path.join(self._tugboat_path, "TugBoat.py"))

    def register_tugboat(self):
        active = self._tugboat_active()

        self._binary_sensor_discovery(
            "tugboat_enabled",
            "TugBoat enabled",
            f"{self.base_topic}/tugboat/enabled",
            icon="mdi:ferry",
            entity_category="diagnostic",
            ha_object_id=f"{self.device_slug}_tugboat_enabled",
        )
        self.publish(f"{self.base_topic}/tugboat/enabled", "ON" if active else "OFF")

        self.forget_stack_alerts("tugboat")
        if not active:
            self.sync_stack_alerts("tugboat", {})
            return

        status = read_status(self._tugboat_path)
        self._tugboat_known_stacks = stack_names(status)
        for name in self._tugboat_known_stacks:
            self._register_tugboat_stack(name)
        self._register_tugboat_selects()
        self._sensor_discovery(
            "tugboat_version",
            "TugBoat version",
            f"{self.base_topic}/tugboat/version",
            icon="mdi:ferry",
            attributes_topic=f"{self.base_topic}/tugboat/version_attributes",
            entity_category="diagnostic",
            ha_object_id=f"{self.device_slug}_tugboat_version",
        )
        self._update_discovery(
            "tugboat_self_update",
            "TugBoat",
            f"{self.base_topic}/tugboat/self_update/state",
            command_topic=f"{self.base_topic}/tugboat/self_update/set",
            icon="mdi:ferry",
            ha_object_id=f"{self.device_slug}_tugboat",
        )
        self._tugboat_self_update_state = None
        self._tugboat_images = {}
        self._tugboat_ages = set()
        if status:
            self._publish_tugboat_status(status)

    def _register_tugboat_stack(self, name):
        slug = _slug(name)
        self._sensor_discovery(
            f"tugboat_{slug}_health",
            f"{name} {self.tr('Health')}",
            f"{self.base_topic}/tugboat/{slug}/health",
            icon="mdi:ferry",
            attributes_topic=f"{self.base_topic}/tugboat/{slug}/health_attributes",
            entity_category="diagnostic",
            ha_object_id=f"{self.device_slug}_tugboat_{slug}_health",
        )

    def _tugboat_stack_options(self):
        options = [self._tugboat_stack_placeholder]
        if len(self._tugboat_known_stacks) > 1:
            options.append(self._tugboat_all_stacks)
        return options + self._tugboat_known_stacks

    def _tugboat_default_stack(self):
        if len(self._tugboat_known_stacks) == 1:
            return self._tugboat_known_stacks[0]
        return self._tugboat_stack_placeholder

    def _register_tugboat_selects(self):
        stack_options = self._tugboat_stack_options()
        if self._tugboat_selected_stack not in stack_options or self._tugboat_selected_stack == self._tugboat_stack_placeholder:
            default = self._tugboat_default_stack()
            if default != self._tugboat_selected_stack:
                self._tugboat_selected_stack = default
                self._refresh_tugboat_backups(default)
        stack_state_topic = f"{self.base_topic}/tugboat/select_stack"
        self.publish(self._discovery_topic("select", "tugboat_select_stack"), json.dumps({
            "name": self.tr("TugBoat Stack"),
            "state_topic": stack_state_topic,
            "command_topic": f"{stack_state_topic}/set",
            "json_attributes_topic": f"{stack_state_topic}/attributes",
            "options": stack_options,
            "unique_id": f"{self.config['device']['name']}_tugboat_select_stack",
            "device": self.device_info,
            "icon": "mdi:ferry",
            "entity_category": "config",
            "default_entity_id": f"select.{self.device_slug}_tugboat_stack",
        }), retain=True)
        self.publish(stack_state_topic, self._tugboat_selected_stack, retain=True)
        self.publish(f"{stack_state_topic}/attributes", json.dumps({"stacks": self._tugboat_known_stacks}), retain=True)

        action_options = [self._tugboat_action_placeholder] + list(self._tugboat_actions)
        action_state_topic = f"{self.base_topic}/tugboat/select_action"
        self.publish(self._discovery_topic("select", "tugboat_select_action"), json.dumps({
            "name": self.tr("TugBoat Action"),
            "state_topic": action_state_topic,
            "command_topic": f"{action_state_topic}/set",
            "options": action_options,
            "unique_id": f"{self.config['device']['name']}_tugboat_select_action",
            "device": self.device_info,
            "icon": "mdi:cog-play-outline",
            "entity_category": "config",
            "default_entity_id": f"select.{self.device_slug}_tugboat_action",
        }), retain=True)
        self.publish(action_state_topic, self._tugboat_selected_action, retain=True)

        self._register_tugboat_backup_select()

        self.publish(self._discovery_topic("button", "tugboat_execute"), json.dumps({
            "name": self.tr("TugBoat Execute"),
            "command_topic": f"{self.base_topic}/tugboat/execute/set",
            "unique_id": f"{self.config['device']['name']}_tugboat_execute",
            "device": self.device_info,
            "icon": "mdi:play-circle-outline",
            "entity_category": "config",
            "default_entity_id": f"button.{self.device_slug}_tugboat_execute",
        }), retain=True)
        self.publish(self._discovery_topic("button", "tugboat_check_updates"), json.dumps({
            "name": self.tr("Check for TugBoat Updates"),
            "command_topic": f"{self.base_topic}/tugboat/check_updates/set",
            "unique_id": f"{self.config['device']['name']}_tugboat_check_updates",
            "device": self.device_info,
            "icon": "mdi:cloud-search-outline",
            "entity_category": "diagnostic",
            "default_entity_id": f"button.{self.device_slug}_tugboat_check_updates",
        }), retain=True)

    def _rollback_label(self):
        return next((label for label, flag in self._tugboat_actions.items() if flag == "--rollback"), "")

    def _register_tugboat_backup_select(self):
        topic = f"{self.base_topic}/tugboat/select_backup"
        options = [self._tugboat_backup_default] + self._tugboat_backups
        if self._tugboat_selected_backup not in options:
            self._tugboat_selected_backup = self._tugboat_backup_default
        self.publish(self._discovery_topic("select", "tugboat_select_backup"), json.dumps({
            "name": self.tr("TugBoat Backup"),
            "state_topic": topic,
            "command_topic": f"{topic}/set",
            "json_attributes_topic": f"{topic}/attributes",
            "options": options,
            "unique_id": f"{self.config['device']['name']}_tugboat_select_backup",
            "device": self.device_info,
            "icon": "mdi:backup-restore",
            "entity_category": "config",
            "default_entity_id": f"select.{self.device_slug}_tugboat_backup",
        }), retain=True)
        self.publish(topic, self._tugboat_selected_backup, retain=True)
        self.publish(f"{topic}/attributes", json.dumps({"for_action": self._rollback_label()}), retain=True)

    def _refresh_tugboat_backups(self, stack):
        def work():
            real = stack in self._tugboat_known_stacks
            self._tugboat_backups = list_backups(self._tugboat_python_bin, self._tugboat_path, stack) if real else []
            self._tugboat_selected_backup = self._tugboat_backup_default
            self._register_tugboat_backup_select()
        threading.Thread(target=work, daemon=True).start()

    def _tugboat_publish(self, topic, payload):
        payload = str(payload)
        if getattr(self, "state_cache", {}).get(topic) != payload:
            self.publish(topic, payload)

    def _tugboat_icon_folder(self):
        try:
            return os.path.dirname(status_file_path(self._tugboat_path))
        except Exception:
            return ""

    def _publish_tugboat_status(self, status):
        stacks = status.get("stacks", {})
        folder = self._tugboat_icon_folder()
        new_names = sorted(stacks.keys())
        if new_names != self._tugboat_known_stacks:
            added = [n for n in new_names if n not in self._tugboat_known_stacks]
            removed = [n for n in self._tugboat_known_stacks if n not in new_names]
            self._tugboat_known_stacks = new_names
            for name in added:
                self._register_tugboat_stack(name)
            for name in removed:
                slug = _slug(name)
                self.publish(self._discovery_topic("sensor", f"tugboat_{slug}_health"), "", retain=True)
                self._forget_tugboat_states(f"{self.base_topic}/tugboat/{slug}/")
            self._register_tugboat_selects()
            if hasattr(self, "publish_action_catalog"):
                self.publish_action_catalog()

        for name, info in stacks.items():
            if not isinstance(info, dict):
                continue
            slug = _slug(name)
            base = f"{self.base_topic}/tugboat/{slug}"
            self._tugboat_publish(f"{base}/health", str(info.get("health") or "unknown"))
            self._tugboat_publish(f"{base}/health_attributes", json.dumps({
                "summary": info.get("summary", ""),
                "problems": info.get("problems", []),
                "checked_at": info.get("checked_at", ""),
                "containers": [self._tugboat_container(c) for c in (info.get("containers") or []) if isinstance(c, dict)],
                "path": info.get("path", ""),
                "last_action": info.get("last_action", {}),
                "last_update": info.get("last_update", ""),
                "last_backup": info.get("last_backup", ""),
                "updates_available": info.get("updates_available", 0),
                "images_checked_at": info.get("images_checked_at", ""),
                "icon_url": self._tugboat_icon_url(info, folder),
            }))

        self._publish_tugboat_version(status)
        self._publish_tugboat_images(stacks)
        self.sync_stack_alerts("tugboat", {
            name: str(info.get("health") or "") in ("unhealthy", "unknown")
            for name, info in stacks.items() if isinstance(info, dict)
        })

    @staticmethod
    def _tugboat_container(c):
        out = {k: c.get(k) for k in ("name", "state", "health", "status")}
        out.update({k: c[k] for k in ("service", "image", "exit_code", "error", "image_version",
                                      "update_available", "latest_version") if k in c})
        url = c.get("icon_url")
        if isinstance(url, str) and url.startswith(("https://", "http://")):
            out["icon_url"] = url
        return out

    def _publish_tugboat_version(self, status):
        block = status.get("tugboat") if isinstance(status.get("tugboat"), dict) else {}
        check = status.get("release_check") if isinstance(status.get("release_check"), dict) else {}
        version = str(block.get("version") or status.get("tugboat_version") or "").strip()
        latest = str(block.get("latest_version") or check.get("latest") or "").strip()
        if "update_available" in block:
            newer = bool(block["update_available"] and version and latest)
        else:
            newer = bool(version and latest and self._version_key(latest) > self._version_key(version))
        url = str(block.get("release_url") or "").strip()
        url = url if url.startswith(("https://", "http://")) else "https://github.com/hen-io/TugBoat/releases"
        error = str(block.get("check_error") or "").strip()
        self._tugboat_publish(f"{self.base_topic}/tugboat/version", version or "unknown")
        self._tugboat_publish(f"{self.base_topic}/tugboat/version_attributes", json.dumps({
            "latest_version": latest,
            "update_available": newer,
            "checked_at": block.get("checked_at") or check.get("checked_at", ""),
            "release_url": url,
            "release_date": block.get("release_date", ""),
            "check_error": error,
        }))
        self._tugboat_self_update_state = {
            "installed_version": version or "unknown",
            "latest_version": latest if newer else (version or "unknown"),
            "title": "TugBoat",
            "release_url": url,
            "in_progress": False,
        }
        if error:
            self._tugboat_self_update_state["release_summary"] = f"Release check failed: {error}"[:255]
        self._tugboat_publish(f"{self.base_topic}/tugboat/self_update/state", json.dumps(self._tugboat_self_update_state))

    @staticmethod
    def _version_key(text):
        return tuple(int(p) for p in str(text).lstrip("v").split(".") if p.isdigit())

    def _publish_tugboat_images(self, stacks):
        seen = {}
        ages = set()
        folder = self._tugboat_icon_folder()
        for name, info in stacks.items():
            if not isinstance(info, dict) or not isinstance(info.get("images"), list):
                continue
            stack_slug = _slug(name)
            oid = f"tugboat_stack_{stack_slug}"
            topic = f"{self.base_topic}/tugboat/image/{stack_slug}"
            if oid not in self._tugboat_images:
                self._update_discovery(
                    oid,
                    f"{name} {self.tr('image updates')}",
                    f"{topic}/state",
                    command_topic=f"{topic}/set",
                    icon="mdi:ferry",
                    entity_category="diagnostic",
                    ha_object_id=f"{self.device_slug}_tugboat_{stack_slug}",
                )
            state = self._tugboat_stack_state(name, info["images"], self._tugboat_icon_url(info, folder))
            seen[oid] = (name, f"{topic}/state", state)
            self._tugboat_publish(f"{topic}/state", json.dumps(state))
            ages.update(self._publish_tugboat_ages(name, stack_slug, info["images"]))

        for oid in set(self._tugboat_images) - set(seen):
            self.publish(self._discovery_topic("update", oid), "", retain=True)
            self._forget_tugboat_states(f"{self.base_topic}/tugboat/image/{oid[len('tugboat_stack_'):]}/")
        self._tugboat_images = seen
        gone = self._tugboat_ages - ages
        for oid in gone:
            self.publish(self._discovery_topic("sensor", oid), "", retain=True)
        if gone:
            released = f"{self.base_topic}/tugboat/released/"
            cache = getattr(self, "state_cache", {})
            for topic in [t for t in cache if t.startswith(released)]:
                parts = topic[len(released):].split("/")
                if len(parts) == 3 and f"tugboat_released_{parts[0]}_{parts[1]}" in gone:
                    cache.pop(topic, None)
        self._tugboat_ages = ages

    def _forget_tugboat_states(self, prefix):
        cache = getattr(self, "state_cache", None)
        if cache is None:
            return
        for topic in [t for t in cache if t.startswith(prefix)]:
            cache.pop(topic, None)

    @staticmethod
    def _days_since(iso):
        try:
            when = datetime.fromisoformat(str(iso).strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0, (datetime.now(timezone.utc) - when).days)

    def _publish_tugboat_ages(self, stack, stack_slug, images):
        ids, used = set(), set()
        for img in images:
            if not isinstance(img, dict) or not img.get("image"):
                continue
            ref = str(img["image"]).split("@", 1)[0]
            short = _slug(ref.rsplit("/", 1)[-1].split(":", 1)[0]) or "image"
            slug, n = short, 2
            while slug in used:
                slug, n = f"{short}_{n}", n + 1
            used.add(slug)
            oid = f"tugboat_released_{stack_slug}_{slug}"
            topic = f"{self.base_topic}/tugboat/released/{stack_slug}/{slug}"
            if oid not in self._tugboat_ages:
                self._sensor_discovery(
                    oid,
                    f"{short} {self.tr('since released')}",
                    f"{topic}/state",
                    unit="d",
                    icon="mdi:calendar-clock",
                    attributes_topic=f"{topic}/attributes",
                    entity_category="diagnostic",
                    state_class="measurement",
                    ha_object_id=f"{self.device_slug}_tugboat_{stack_slug}_{slug}_released",
                )
            date = img.get("local_release_date") or ""
            days = self._days_since(date) if date else None
            self._tugboat_publish(f"{topic}/state", "None" if days is None else days)
            self._tugboat_publish(f"{topic}/attributes", json.dumps({
                "stack": stack, "image": ref, "released": date,
                "version": img.get("local_version") or "",
            }))
            ids.add(oid)
        return ids

    @staticmethod
    def _tugboat_icon_url(info, folder=""):
        def web(url):
            return url.strip() if isinstance(url, str) and url.strip().startswith(("https://", "http://")) else ""
        return (web(info.get("icon_url")) or _local_icon(folder, info.get("icon"))
                or next((u for u in (web(i.get("icon_url")) for i in info.get("images") or [] if isinstance(i, dict)) if u), ""))

    @staticmethod
    def _tugboat_stack_state(name, images, icon_url=""):
        lines = []
        for img in images:
            if not isinstance(img, dict) or not img.get("image"):
                continue
            if str(img.get("status") or "") not in ("update_available", "not_pulled"):
                continue
            ref = str(img["image"]).split("@", 1)[0]
            tail = ref.rsplit("/", 1)[-1]
            tag = tail.split(":", 1)[1] if ":" in tail else "latest"
            installed = str(img.get("local_version") or "").strip() or tag
            latest = str(img.get("remote_version") or "").strip() or tag
            if latest == installed:
                latest = f"{installed} (new image)"

            services = ", ".join(str(s) for s in (img.get("services") or []))
            line = f"- {services or '?'}: {ref}, {installed} -> {latest}"
            detail = str(img.get("detail") or "").strip()
            if detail:
                line += f" ({detail})"
            source = str(img.get("source_url") or "").strip()
            if source:
                github = source.startswith("https://github.com/") and source.rstrip("/").count("/") == 4
                line += f" - {source.rstrip('/') + '/releases' if github else source}"
            lines.append(line)

        state = {
            "installed_version": "0",
            "latest_version": str(len(lines)),
            "title": name,
            "in_progress": False,
        }
        if lines:
            state["release_summary"] = "\n".join(lines)
        if icon_url:
            state["entity_picture"] = icon_url
        return state

    def handle_tugboat_image_install(self, topic):
        try:
            stack_slug = topic.split("/tugboat/image/", 1)[1].split("/", 1)[0]
        except Exception:
            return
        stack = next((n for n in self._tugboat_known_stacks if _slug(n) == stack_slug), None)
        action = next((label for label, flag in self._tugboat_actions.items() if flag == "--update"), None)
        if not stack or not action or not self._tugboat_claim():
            return
        for name, state_topic, state in list(self._tugboat_images.values()):
            if name == stack:
                self.publish(state_topic, json.dumps(dict(state, in_progress=True)))
        threading.Thread(
            target=self._run_tugboat_action,
            args=(stack, action, False),
            daemon=True,
        ).start()

    def handle_tugboat_self_update(self, wait=False):
        return self.run_tugboat_host_action("Update TugBoat", wait)

    def handle_tugboat_check_updates(self, wait=False):
        return self.run_tugboat_host_action("Check for updates", wait)

    def run_tugboat_host_action(self, label, wait=False):
        runs = HOST_ACTIONS[label]
        if not self._tugboat_active() or not self._tugboat_claim():
            return False
        self_update = label == "Update TugBoat"
        state = getattr(self, "_tugboat_self_update_state", None)
        if self_update and state:
            self.publish(f"{self.base_topic}/tugboat/self_update/state", json.dumps(dict(state, in_progress=True)))

        def work():
            show = self._terminal_output_enabled()
            on_line = (lambda line: line and self.publish(self.terminal_output_topic, line)) if show else None
            name = self.tr(label)
            try:
                with self.busy(f"tugboat: {name}"):
                    if show:
                        self.publish(self.terminal_output_topic, f'{time.strftime("%H:%M:%S")}: TugBoat {name}')
                    for i, args in enumerate(runs):
                        quiet = i > 0 and args == ("--healthcheck",)
                        run_command(self._tugboat_python_bin, self._tugboat_path, args[0], None,
                                    extra=args[1:], on_line=None if quiet else on_line, auto=False)
                if "--prune" in runs[0] and self._tugboat_selected_stack in self._tugboat_known_stacks:
                    self._refresh_tugboat_backups(self._tugboat_selected_stack)
                status = read_status(self._tugboat_path)
                if status:
                    self._publish_tugboat_status(status)
            finally:
                self._tugboat_running = False
                state = getattr(self, "_tugboat_self_update_state", None)
                if self_update and state:
                    self.publish(f"{self.base_topic}/tugboat/self_update/state", json.dumps(state))
        if wait:
            work()
        else:
            threading.Thread(target=work, daemon=True).start()
        return True

    def handle_tugboat_stack_select(self, payload):
        value = payload.strip()
        if value not in self._tugboat_stack_options():
            return
        self._tugboat_selected_stack = value
        self.publish(f"{self.base_topic}/tugboat/select_stack", value, retain=True)
        self._refresh_tugboat_backups(value)

    def handle_tugboat_backup_select(self, payload):
        value = payload.strip()
        if value not in [self._tugboat_backup_default] + self._tugboat_backups:
            return
        self._tugboat_selected_backup = value
        self.publish(f"{self.base_topic}/tugboat/select_backup", value, retain=True)

    def handle_tugboat_action_select(self, payload):
        value = payload.strip()
        if value not in ([self._tugboat_action_placeholder] + list(self._tugboat_actions)):
            return
        self._tugboat_selected_action = value
        self.publish(f"{self.base_topic}/tugboat/select_action", value, retain=True)

    def handle_tugboat_execute(self):
        if self._tugboat_selected_stack == self._tugboat_stack_placeholder:
            return
        if self._tugboat_selected_action == self._tugboat_action_placeholder:
            return
        extra = ()
        flag = self._tugboat_actions.get(self._tugboat_selected_action)
        if flag in ONE_STACK_ACTIONS and self._tugboat_selected_stack not in self._tugboat_known_stacks:
            return
        if flag == "--rollback" and self._tugboat_selected_backup != self._tugboat_backup_default:
            extra = ("--to", self._tugboat_selected_backup)
        if not self._tugboat_claim():
            return
        threading.Thread(
            target=self._run_tugboat_action,
            args=(self._tugboat_selected_stack, self._tugboat_selected_action, True, extra),
            daemon=True,
        ).start()

    def _run_tugboat_action(self, stack, action, reset_selects=True, extra=()):
        flag = self._tugboat_actions.get(action)
        targets = list(self._tugboat_known_stacks) if stack == self._tugboat_all_stacks else [stack]
        if flag in ONE_STACK_ACTIONS and stack == self._tugboat_all_stacks:
            self._tugboat_running = False
            return
        show = self._terminal_output_enabled()

        def on_line(line):
            if line:
                self.publish(self.terminal_output_topic, line)

        try:
            for target in targets:
                with self.busy(f"tugboat: {action} {target}"):
                    if show:
                        self.publish(self.terminal_output_topic, f'{time.strftime("%H:%M:%S")}: TugBoat {action} {target}')
                    run_command(self._tugboat_python_bin, self._tugboat_path, flag, target, extra=extra,
                                on_line=on_line if show else None)
                    if flag == "--prune":
                        if not reset_selects and target == self._tugboat_selected_stack:
                            self._refresh_tugboat_backups(target)
                    elif flag != "--healthcheck":
                        run_command(self._tugboat_python_bin, self._tugboat_path, "--healthcheck", target)
            status = read_status(self._tugboat_path)
            if status:
                self._publish_tugboat_status(status)
            else:
                for _name, state_topic, state in list(self._tugboat_images.values()):
                    self.publish(state_topic, json.dumps(state))
        finally:
            if reset_selects:
                self._tugboat_selected_stack = self._tugboat_default_stack()
                self._tugboat_selected_action = self._tugboat_action_placeholder
                self.publish(f"{self.base_topic}/tugboat/select_stack", self._tugboat_selected_stack, retain=True)
                self.publish(f"{self.base_topic}/tugboat/select_action", self._tugboat_action_placeholder, retain=True)
                self._tugboat_backups = []
                self._register_tugboat_backup_select()
            self._tugboat_running = False

    def tugboat_loop(self):
        waited = False
        while not self._tugboat_active():
            waited = True
            if not self._tugboat_path or self._stop_event.wait(timeout=60):
                return
        if waited:
            self.register_tugboat()
        last_sig = None
        last_read = 0.0
        path = ""
        path_at = 0.0
        while not self._stop_event.is_set():
            try:
                now = time.monotonic()
                if not path or now - path_at > 60:
                    path, path_at = status_file_path(self._tugboat_path), now
                try:
                    st = os.stat(path)
                    sig = (st.st_mtime_ns, st.st_size)
                except OSError:
                    sig = None
                due = now - last_read >= max(self._tugboat_interval, 1.0)
                if not self._tugboat_running and (sig != last_sig or due):
                    status = read_status(self._tugboat_path)
                    last_read = now
                    if status:
                        last_sig = sig
                        self._publish_tugboat_status(status)
            except Exception:
                pass
            self._stop_event.wait(timeout=1.0)
