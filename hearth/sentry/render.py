"""Text the sentry hands to a person to install it: an example config, an environment file, and the systemd unit for a bare-metal run
(`python -m hearth.sentry --print-config | --print-env | --print-unit`). The Docker service is written by Lodestone's installer
(`python -m lodestone.installer --docker --vision --with-sentry`); this module is the bare-metal side and the single source of the
example config, so the README, `--print-config` and the tests cannot drift apart. Pure functions, no I/O."""

import json
import re
from typing import Any, Dict, List

# Placeholders only: camera.front_porch is not a camera of anybody's house. Replace the entity ids with your own.
EXAMPLE_CAMERAS: List[Dict[str, Any]] = [
    {"id": "camera.front_porch", "name": "Front porch", "power": "mains", "poll_interval_s": 120,
     "triggers": ["binary_sensor.front_porch_person"]},
    {"id": "camera.garden", "name": "Garden", "power": "battery", "battery_sensor": "sensor.garden_battery",
     "triggers": ["binary_sensor.garden_motion"], "wildlife": True},
    {"id": "camera.driveway", "name": "Driveway", "power": "solar", "battery_sensor": "sensor.driveway_battery",
     "poll_interval_s": 600, "triggers": ["event.driveway_detection"]},
]


def example_config() -> Dict[str, Any]:
    """A complete config with every setting at its default, except the camera list (an example). Optional services are empty = off."""
    return {
        "_help": "Replace the cameras with your own Home Assistant camera entity ids (python -m hearth.sentry --discover lists them). "
                 "The Home Assistant token is NOT here: it is HASS_TOKEN in the environment.",
        "timezone": "UTC",
        "data_dir": "./sentry-data",
        "cameras": EXAMPLE_CAMERAS,
        "vision": {"url": "http://127.0.0.1:8004/v1", "model": "vision", "max_tokens": 180, "timeout_s": 75, "queue_url": ""},
        "coordinator": {"url": ""},
        "wake": {"solar_poll_min_percent": None, "wildlife_cooldown_s": 300, "error_backoff_s": 180},
        "features": {"tapo_clips": "auto", "tapo_push": "auto", "obsidian_dossiers": False},
        "tapo": {"sync_delay_s": 40, "push": {"active_notifications_entity": "", "last_notification_entity": ""}},
        "qdrant": {"url": "", "collection": "agent_memories", "embedder_url": ""},
        "valkey": {"host": "", "port": 6379},
        "assembly": {"url": ""},
        "ha_sensors": {"publish": True, "subject": "sensor.last_subject_detected", "wildlife": "sensor.last_wildlife_sighting"},
        "storage": {"max_clips_per_camera": 15, "max_mb_per_camera": 1024},
    }


def render_example_config() -> str:
    return json.dumps(example_config(), indent=2) + "\n"


def render_env_example() -> str:
    return "\n".join([
        "# Environment of the sentry (systemd EnvironmentFile). Keep this file private: it holds the Home Assistant token.",
        "# A Home Assistant long-lived access token (Profile > Security).",
        "HASS_TOKEN=",
        "# Where Home Assistant is (an address this machine can reach).",
        "HASS_URL=http://homeassistant.local:8123",
        "# A vision-capable OpenAI-compatible endpoint (llama.cpp server with a vision model, the Lodestone gateway, ...).",
        "VISION_URL=http://127.0.0.1:8004/v1",
        "# Only for a gateway that wants a key:",
        "VISION_API_KEY=",
        "# Optional: StoneSage's vision queue, for when the vision engine is lent out (a scoped key that opens three routes).",
        "STONESAGE_URL=",
        "STONESAGE_VISION_KEY=",
        "TZ=UTC",
        ""])


_SAFE = re.compile(r"^[A-Za-z0-9_./@:+=-]+$")


def _check(label: str, value: str) -> str:
    if not _SAFE.match(value):
        raise ValueError("%s %r has characters a unit file cannot take literally" % (label, value))
    return value


def render_unit(python: str = "/opt/hearth/venv/bin/python", user: str = "hearth", config: str = "/etc/hearth/sentry.json",
                env_file: str = "/etc/hearth/sentry.env", state_dir: str = "hearth-sentry") -> str:
    """The systemd unit: runs `python -m hearth.sentry` as an unprivileged user with its data under /var/lib/<state_dir>."""
    python, user, config, env_file, state_dir = (_check(n, v) for n, v in (
        ("python", python), ("user", user), ("config", config), ("env_file", env_file), ("state_dir", state_dir)))
    return "\n".join([
        "[Unit]",
        "Description=Hearth wildlife & presence sentry (Home Assistant cameras)",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        "User=%s" % user,
        "EnvironmentFile=%s" % env_file,
        "Environment=SENTRY_CONFIG=%s" % config,
        "Environment=SENTRY_DATA_DIR=/var/lib/%s" % state_dir,
        "Environment=PYTHONUNBUFFERED=1",
        "StateDirectory=%s" % state_dir,
        "ExecStart=%s -m hearth.sentry" % python,
        "Restart=always",
        "RestartSec=8",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        ""])
