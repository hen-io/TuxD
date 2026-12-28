import hashlib
import json
import re
import yaml
from pathlib import Path

from modules.files import write_atomic

_SEP_BAR = '#' * 33


def _compute_samples_hash(section_samples: dict) -> str:
    payload = json.dumps({k: v for k, v in sorted(section_samples.items())})
    return hashlib.md5(payload.encode()).hexdigest()


def _read_meta(config_path: str) -> dict:
    try:
        data = json.loads(Path(config_path).with_suffix('.ksync').read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_meta(config_path: str, **values):
    data = _read_meta(config_path)
    if all(data.get(k) == v for k, v in values.items()):
        return
    data.update(values)
    try:
        write_atomic(Path(config_path).with_suffix('.ksync'), json.dumps(data))
    except Exception:
        pass


def _read_samples_hash(config_path: str) -> str:
    return _read_meta(config_path).get('samples_hash', '')


def _write_samples_hash(config_path: str, hash_val: str):
    _write_meta(config_path, samples_hash=hash_val)


_RETIRED = [
    ("tugboat", "update_interval"),
    ("device", "sampling_interval"),
]


def _remove_retired(config: dict) -> bool:
    changed = False
    for section, key in _RETIRED:
        node = config.get(section)
        if isinstance(node, dict) and key in node:
            del node[key]
            changed = True
    return changed


_REWRITES = [
    ("2026-10-11-tugboat-defaults", [
        (("tugboat", "stack_alerts", "enabled"), True),
        (("docker", "stack_alerts", "enabled"), True),
    ]),
    ("2026-10-14-install-reboot-if-needed", [
        (("host_update", "install_button_name"), "Update and reboot if needed", "Update and reboot"),
    ]),
    ("2026-10-21-language-quote", [
        (("device", "language"), "nb", 'nb"'),
    ]),
    ("2026-10-25-tugboat-stack-error", [
        (("tugboat", "stack_alerts", "default"), "error", "warning"),
    ]),
]


def _apply_rewrites(config: dict, config_path: str) -> bool:
    done = set(_read_meta(config_path).get('rewrites') or [])
    changed = False
    for rid, values in _REWRITES:
        if rid in done:
            continue
        for path, value, *only_from in values:
            node = config
            for key in path[:-1]:
                node = node.get(key) if isinstance(node, dict) else None
            if only_from and isinstance(node, dict) and node.get(path[-1]) != only_from[0]:
                continue
            if isinstance(node, dict) and node.get(path[-1]) != value:
                node[path[-1]] = value
                changed = True
        done.add(rid)
    _write_meta(config_path, rewrites=sorted(done))
    return changed


def _make_separator(title: str) -> str:
    return f'{_SEP_BAR}\n# {title:<30}#\n{_SEP_BAR}'


def _parse_conf_vars(text: str) -> tuple:
    section_labels = {}
    section_samples = {}
    lines = text.splitlines(keepends=True)
    n = len(lines)
    pending_title = None
    current_key = None
    i = 0

    while i < n:
        raw = lines[i].rstrip('\n').rstrip('\r')
        stripped = raw.strip()

        if stripped == _SEP_BAR and i + 2 < n:
            title_raw = lines[i + 1].rstrip('\n').rstrip('\r').strip()
            third_raw = lines[i + 2].rstrip('\n').rstrip('\r').strip()
            if third_raw == _SEP_BAR and title_raw.startswith('# ') and title_raw.endswith('#'):
                pending_title = title_raw[2:-1].strip()
                i += 3
                continue

        if pending_title is not None and raw and not raw[0].isspace() and not raw.startswith('#'):
            current_key = raw.split(':')[0].strip()
            section_labels[current_key] = pending_title
            pending_title = None

        if current_key is not None and raw.startswith('# Example'):
            sample_lines = []
            j = i
            while j < n:
                raw_j = lines[j].rstrip('\n').rstrip('\r')
                if raw_j.startswith('#'):
                    sample_lines.append(lines[j])
                    j += 1
                else:
                    break
            if sample_lines:
                section_samples[current_key] = ''.join(sample_lines)
            i = j
            continue

        i += 1

    return section_labels, section_samples


_KEY_LINE = re.compile(r'^( *)([A-Za-z0-9_.\-]+):(\s|$)')


def _parse_option_comments(text: str) -> dict:
    comments = {}
    stack = []
    pending = []
    in_example = False
    lines = text.splitlines()
    for i, raw in enumerate(lines):
        stripped = raw.strip()
        if in_example:
            if raw.startswith('#'):
                continue
            in_example = False
        if raw.startswith('# Example'):
            in_example, pending = True, []
            continue
        if stripped == _SEP_BAR or (stripped.startswith('# ') and stripped.endswith('#') and i and lines[i - 1].strip() == _SEP_BAR):
            pending = []
            continue
        if stripped.startswith('#'):
            pending.append(stripped)
            continue
        if not stripped:
            pending = []
            continue
        m = _KEY_LINE.match(raw)
        if not m:
            pending = []
            continue
        indent = len(m.group(1))
        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack.append((indent, m.group(2)))
        if pending:
            comments[tuple(k for _, k in stack)] = pending
        pending = []
    return comments


def _option_comments_missing(text: str, comments: dict) -> bool:
    present = {line.strip() for line in text.splitlines()}
    return any(block[0] not in present for block in comments.values())


def _inject_option_comments(yaml_text: str, comments: dict) -> str:
    out = []
    stack = []
    list_indent = None
    for line in yaml_text.splitlines(keepends=True):
        body = line.rstrip('\n')
        indent = len(body) - len(body.lstrip(' '))
        if body.lstrip().startswith('- ') or body.lstrip() == '-':
            list_indent = indent
            out.append(line)
            continue
        if list_indent is not None and indent > list_indent:
            out.append(line)
            continue
        list_indent = None
        m = _KEY_LINE.match(body)
        if m:
            while stack and stack[-1][0] >= indent:
                stack.pop()
            stack.append((indent, m.group(2)))
            for comment in comments.get(tuple(k for _, k in stack), []):
                out.append(' ' * indent + comment + '\n')
        out.append(line)
    return ''.join(out)


def _migrate_interval_keys(config: dict) -> bool:
    changed = False

    def _rename(d: dict) -> bool:
        if isinstance(d, dict) and 'interval' in d and 'update_interval' not in d:
            d['update_interval'] = d.pop('interval')
            return True
        return False

    for sub in (config.get('components') or {}).values():
        if _rename(sub):
            changed = True

    if _rename(config.get('lag-monitor') or {}):
        changed = True

    for task in (config.get('tasks') or []):
        if isinstance(task, dict) and _rename(task):
            changed = True

    for entry in ((config.get('commands') or {}).get('status') or {}).values():
        if isinstance(entry, dict) and _rename(entry):
            changed = True

    for sensor in ((config.get('lm_sensors') or {}).get('sensors') or {}).values():
        if isinstance(sensor, dict) and _rename(sensor):
            changed = True

    return changed


def _migrate_update_buttons(config: dict) -> bool:
    buttons = config.get('button')
    host_update = config.get('host_update')
    if not isinstance(buttons, list) or not isinstance(host_update, dict):
        return False
    if not host_update.get('enabled', False):
        return False

    targets = {'update': 'update_cmd', 'update and reboot': 'update_reboot_cmd', 'update & reboot': 'update_reboot_cmd'}
    kept = []
    changed = False
    for entry in buttons:
        key = targets.get(str(entry.get('name', '')).strip().lower()) if isinstance(entry, dict) else None
        if key is None:
            kept.append(entry)
            continue
        cmd = entry.get('command') or entry.get('cmd') or ''
        if cmd and not host_update.get(key):
            host_update[key] = cmd
        changed = True
    if changed:
        config['button'] = kept
    return changed


def _migrate_password(config: dict) -> bool:
    device = config.get('device')
    if not isinstance(device, dict) or 'password' not in device:
        return False
    plain = device.pop('password')
    if plain and not device.get('password_hash'):
        from modules.password import hash_password
        device['password_hash'] = hash_password(str(plain))
    return True


def _migrate_failed_alert(config: dict) -> bool:
    systemd = config.get('systemd')
    if not isinstance(systemd, dict) or 'failed_alert' not in systemd:
        return False
    level = systemd.pop('failed_alert')
    alerts = systemd.setdefault('service_alerts', {})
    if isinstance(alerts, dict) and 'default' not in alerts:
        alerts['default'] = level
    return True


def _migrate_power_buttons(config: dict) -> bool:
    buttons = config.get('button')
    device = config.get('device')
    if not isinstance(buttons, list) or not isinstance(device, dict):
        return False

    targets = {'reboot': 'reboot_cmd', 'shutdown': 'shutdown_cmd'}
    kept = []
    changed = False
    for entry in buttons:
        key = targets.get(str(entry.get('name', '')).strip().lower()) if isinstance(entry, dict) else None
        if key is None:
            kept.append(entry)
            continue
        cmd = entry.get('command') or entry.get('cmd') or ''
        if cmd and not device.get(key):
            device[key] = cmd
        changed = True
    if changed:
        config['button'] = kept
    return changed


def _reorder_like_defaults(config, defaults):
    if not isinstance(config, dict) or not isinstance(defaults, dict):
        return config
    reordered = {}
    for key in defaults:
        if key in config:
            reordered[key] = _reorder_like_defaults(config[key], defaults[key])
    for key in config:
        if key not in reordered:
            reordered[key] = config[key]
    return reordered


def _key_order_paths(d, prefix=()):
    if not isinstance(d, dict):
        return
    for key, value in d.items():
        path = prefix + (key,)
        yield path
        yield from _key_order_paths(value, path)


def _deep_merge_defaults(config: dict, defaults: dict) -> bool:
    changed = False
    for key, default_val in defaults.items():
        if key not in config:
            config[key] = default_val
            changed = True
        elif isinstance(default_val, dict) and isinstance(config.get(key), dict):
            if _deep_merge_defaults(config[key], default_val):
                changed = True
    return changed


def merge_extra_config(main_config: dict, extra_config: dict) -> None:
    for key, extra_val in extra_config.items():
        if key not in main_config:
            main_config[key] = extra_val
            continue

        main_val = main_config[key]
        if isinstance(extra_val, dict) and isinstance(main_val, dict):
            merge_extra_config(main_val, extra_val)
            continue

        if key == "enabled" and isinstance(extra_val, bool) and isinstance(main_val, bool):
            main_config[key] = main_val or extra_val
            continue

        if isinstance(main_val, str) and main_val == "" and isinstance(extra_val, str) and extra_val != "":
            main_config[key] = extra_val


def _extract_header_comments(text: str) -> str:
    lines = text.splitlines(keepends=True)
    header = []
    for line in lines:
        stripped = line.strip()
        if stripped == _SEP_BAR:
            break
        if stripped.startswith('#') or stripped == '':
            header.append(line)
        else:
            break
    return ''.join(header)


def _separators_present(text: str, section_labels: dict) -> set:
    return {key for key, title in section_labels.items() if f'# {title}' in text}


def _samples_present(text: str, sample_markers: dict) -> set:
    return {key for key, marker in sample_markers.items() if marker in text}



def _inject_separators_and_samples(yaml_text: str, keys_in_config: set,
                                    section_labels: dict, section_samples: dict) -> str:
    lines = yaml_text.splitlines(keepends=True)
    output = []
    current_section = None

    def _flush_sample():
        if current_section and current_section in section_samples:
            while output and output[-1].strip() == '':
                output.pop()
            output.append('\n')
            output.append(section_samples[current_section].rstrip('\n') + '\n')

    for line in lines:
        rstripped = line.rstrip('\n').rstrip('\r')
        if rstripped and not rstripped[0].isspace() and ':' in rstripped:
            key = rstripped.split(':')[0]
            if key in section_labels and key in keys_in_config:
                _flush_sample()
                while output and output[-1].strip() == '':
                    output.pop()
                if output:
                    output.append('\n')
                output.append(_make_separator(section_labels[key]) + '\n\n')
                current_section = key
        output.append(line)

    _flush_sample()
    return ''.join(output)


def _apply_item_defaults(config: dict, item_defaults: dict) -> bool:
    changed = False
    for section, defaults in item_defaults.items():
        if not isinstance(defaults, dict):
            continue
        items = config.get(section)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict):
                if _deep_merge_defaults(item, defaults):
                    changed = True
    return changed


def sync_config(config_path: str, conf_vars_path: str, item_defaults_path: str = None) -> bool:
    config_file = Path(config_path)
    conf_vars_file = Path(conf_vars_path)
    if not conf_vars_file.exists():
        return False

    conf_vars_text = conf_vars_file.read_text(encoding='utf-8')
    section_labels, section_samples = _parse_conf_vars(conf_vars_text)
    option_comments = _parse_option_comments(conf_vars_text)
    sample_markers = {key: sample.splitlines()[0] for key, sample in section_samples.items()}

    original_text = config_file.read_text(encoding='utf-8') if config_file.exists() else ''
    _make_private(config_file)
    try:
        config = yaml.safe_load(original_text) or {}
    except yaml.YAMLError:
        return False
    try:
        defaults = yaml.safe_load(conf_vars_text) or {}
    except yaml.YAMLError:
        return False
    if not isinstance(config, dict) or not isinstance(defaults, dict):
        return False

    item_defaults = {}
    if item_defaults_path:
        item_defaults_file = Path(item_defaults_path)
        if item_defaults_file.exists():
            try:
                item_defaults = yaml.safe_load(item_defaults_file.read_text(encoding='utf-8')) or {}
            except yaml.YAMLError:
                item_defaults = {}

    migration_changed = _migrate_interval_keys(config)
    if _migrate_failed_alert(config):
        migration_changed = True
    if _remove_retired(config):
        migration_changed = True
    yaml_changed = _deep_merge_defaults(config, defaults)
    if _migrate_update_buttons(config):
        migration_changed = True
    if _migrate_power_buttons(config):
        migration_changed = True
    if _migrate_password(config):
        migration_changed = True
    if _apply_rewrites(config, config_path):
        migration_changed = True
    item_defaults_changed = _apply_item_defaults(config, item_defaults)

    reordered_config = _reorder_like_defaults(config, defaults)
    order_changed = list(_key_order_paths(config)) != list(_key_order_paths(reordered_config))
    config = reordered_config

    current_hash = _compute_samples_hash(section_samples)
    samples_changed = (_read_samples_hash(config_path) != current_hash)

    present_seps = _separators_present(original_text, section_labels)
    needed_seps = {k for k in config if k in section_labels} - present_seps

    present_samples = _samples_present(original_text, sample_markers)
    needed_samples = {k for k in config if k in section_samples} - present_samples

    comments_missing = _option_comments_missing(original_text, option_comments)

    if not migration_changed and not yaml_changed and not item_defaults_changed and not order_changed and not needed_seps and not needed_samples and not samples_changed and not comments_missing:
        return False

    header = _extract_header_comments(original_text)
    body = yaml.dump(config, default_flow_style=False, allow_unicode=True, sort_keys=False)
    body = _inject_option_comments(body, option_comments)
    body = _inject_separators_and_samples(body, set(config.keys()), section_labels, section_samples)
    write_atomic(config_file, header + body, private=True)
    _write_samples_hash(config_path, current_hash)
    return True


def write_config(config_path: str, config: dict) -> None:
    config_file = Path(config_path)
    header = _extract_header_comments(config_file.read_text(encoding='utf-8')) if config_file.exists() else ''
    body = yaml.dump(config, default_flow_style=False, allow_unicode=True, sort_keys=False)
    write_atomic(config_file, header + body, private=True)
    bin_dir = Path(__file__).resolve().parent.parent / 'bin'
    sync_config(config_path, str(bin_dir / 'conf_vars_defaults.yaml'), str(bin_dir / 'conf_object_defaults.yaml'))
    _make_private(Path(config_path))


def _make_private(config_file):
    try:
        if config_file.exists() and config_file.stat().st_mode & 0o077:
            config_file.chmod(0o600)
    except OSError:
        pass


