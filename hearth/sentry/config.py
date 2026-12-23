"""The sentry's configuration: one JSON file (or the `sentry` section of a bigger one) plus environment variables.

Nothing about a particular house is written in code: the cameras are Home Assistant camera entity ids from this file, and so are the
motion entities, the battery sensors and the optional services. Precedence for a setting that has an environment variable:
environment, then file, then a neutral default. The Home Assistant TOKEN is read from the environment only (HASS_TOKEN); a file
that carries one is refused, so a config file can be shared or committed.

    {
      "cameras": [
        {"id": "camera.front_porch", "name": "Front porch", "power": "mains", "poll_interval_s": 120,
         "triggers": ["binary_sensor.front_porch_motion"]},
        {"id": "camera.garden", "name": "Garden", "power": "battery", "battery_sensor": "sensor.garden_battery",
         "triggers": ["binary_sensor.garden_person"], "wildlife": true}
      ]
    }

`load_config()` raises ConfigError listing every problem at once; warnings (unknown keys, a battery camera that nothing can wake)
come back in `SentryConfig.warnings`.
"""

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

POWER_TYPES = ("mains", "battery", "solar")
ENTITY_ID = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")

# What each power type may do to the camera. A battery camera sleeps until it is told to wake: the sentry never wakes it on a timer,
# waits at least `trigger_debounce_s` between wakes, and skips follow-up bursts when the charge is low. Why: every wake costs the
# camera seconds of Wi-Fi and encoder power, and a camera that is polled to death is a camera with a dead battery by the weekend.
POWER_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "mains": {"poll_interval_s": 120.0, "trigger_debounce_s": 30.0},
    "battery": {"poll_interval_s": None, "trigger_debounce_s": 180.0},
    "solar": {"poll_interval_s": 300.0, "trigger_debounce_s": 180.0},
}
TOP_KEYS = {"homeassistant", "timezone", "data_dir", "cameras", "vision", "coordinator", "features", "tapo", "qdrant", "valkey", "assembly",
            "ha_sensors", "storage", "wake", "profiles", "_help", "_doc"}
DEFAULT_HA_URL = "http://homeassistant.local:8123"
DEFAULT_VISION_URL = "http://127.0.0.1:8004/v1"


class ConfigError(Exception):
    def __init__(self, problems: List[str]):
        self.problems = problems
        super().__init__("; ".join(problems))


@dataclass(frozen=True)
class Trigger:
    entity: str
    label: str = ""            # what the sighting's camera name says when this trigger fired (default: the camera's name)


@dataclass(frozen=True)
class Camera:
    id: str
    name: str
    power: str
    poll_interval_s: Optional[float]          # timer snapshots; None = never wake it on a timer
    trigger_debounce_s: float                 # minimum seconds between wakes caused by triggers
    battery_sensor: str = ""
    triggers: Tuple[Trigger, ...] = ()
    keywords: Tuple[str, ...] = ()            # words in a phone notification that mean "this camera" (Tapo push alerts only)
    wildlife: bool = True                     # follow-up burst of frames after a confirmed wildlife sighting
    burst_shots: int = 4
    burst_interval_s: float = 8.0
    burst_min_battery: int = 15               # percent; below it a battery / solar camera gets no burst
    motion_threshold_pct: float = 3.5         # timer snapshots: how much of the picture must change before the vision model is asked
    tapo_entry_id: str = ""                   # Tapo only: the tapo_control config entry whose SD card holds the clips


@dataclass(frozen=True)
class SentryConfig:
    ha_url: str
    ha_token: str
    timezone: str
    data_dir: str
    cameras: Tuple[Camera, ...]
    vision_url: str
    vision_model: str
    vision_api_key: str
    vision_max_tokens: int
    vision_timeout_s: float
    queue_url: str                            # StoneSage's vision queue (optional hand-off while the vision engine is lent out)
    queue_key: str
    coordinator_url: str                      # optional: names and re-identifies wildlife; empty = plain "Deer-01" names
    tapo_clips: str                           # "auto" | "off"
    tapo_push: str                            # "auto" | "off"
    tapo_sync_delay_s: float
    tapo_active_notifications: str            # phone entity whose attributes list the notification drawer
    tapo_last_notification: str               # phone entity holding the last notification
    obsidian_dossiers: bool
    qdrant_url: str
    qdrant_collection: str
    embedder_url: str
    valkey_host: str
    valkey_port: int
    assembly_url: str
    ha_sensors: bool
    ha_sensor_subject: str
    ha_sensor_wildlife: str
    solar_poll_min_percent: Optional[int]     # None = solar cameras are never polled on a timer
    wildlife_cooldown_s: float
    error_backoff_s: float
    max_clips_per_camera: int
    max_bytes_per_camera: int
    late_poll_s: float
    warnings: Tuple[str, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict, compare=False)

    def camera(self, camera_id: str) -> Optional[Camera]:
        for c in self.cameras:
            if c.id == camera_id:
                return c
        return None


def _num(d: Mapping[str, Any], key: str, default: Optional[float], where: str, problems: List[str], lo: float = 0.0,
         allow_none: bool = False) -> Optional[float]:
    if key not in d or d[key] is None:
        return default
    v = d[key]
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v < lo:
        problems.append("%s.%s must be a number >= %g" % (where, key, lo))
        return default
    return float(v)


def _str(d: Mapping[str, Any], key: str, default: str = "") -> str:
    v = d.get(key)
    return default if v is None else str(v).strip()


def _tri(v: Any, where: str, problems: List[str]) -> str:
    """'auto' (default; true means the same) or off (false)."""
    if v in (None, "auto", True, "true"):
        return "auto"
    if v in (False, "off", "false"):
        return "off"
    problems.append("%s must be \"auto\" or false" % where)
    return "auto"


def _camera(i: int, d: Any, problems: List[str], warnings: List[str], ids: set) -> Optional[Camera]:
    where = "cameras[%d]" % i
    if not isinstance(d, dict):
        problems.append("%s must be an object" % where)
        return None
    cid = _str(d, "id")
    if not ENTITY_ID.match(cid) or not cid.startswith("camera."):
        problems.append("%s.id must be a Home Assistant camera entity id like camera.front_porch (got %r)" % (where, cid))
        return None
    if cid in ids:
        problems.append("%s: %s is listed twice" % (where, cid))
        return None
    ids.add(cid)
    where = cid
    power = _str(d, "power", "battery").lower()                 # the safe default: a camera of unknown power is never woken on a timer
    if power not in POWER_TYPES:
        problems.append("%s.power must be one of %s (got %r)" % (where, ", ".join(POWER_TYPES), power))
        power = "battery"
    base = POWER_DEFAULTS[power]
    poll = _num(d, "poll_interval_s", base["poll_interval_s"], where, problems, 5.0)
    debounce = _num(d, "trigger_debounce_s", base["trigger_debounce_s"], where, problems)
    triggers: List[Trigger] = []
    for t in d.get("triggers") or []:
        entity, label = (t.get("entity"), t.get("label", "")) if isinstance(t, dict) else (t, "")
        if not isinstance(entity, str) or not ENTITY_ID.match(entity):
            problems.append("%s.triggers: %r is not an entity id like binary_sensor.front_porch_motion" % (where, entity))
            continue
        triggers.append(Trigger(entity, str(label or "")))
    battery_sensor = _str(d, "battery_sensor")
    if battery_sensor and not ENTITY_ID.match(battery_sensor):
        problems.append("%s.battery_sensor %r is not an entity id" % (where, battery_sensor))
    shots = _num(d, "burst_shots", 4, where, problems)
    known = {"id", "name", "power", "poll_interval_s", "trigger_debounce_s", "battery_sensor", "triggers", "keywords", "wildlife",
             "burst_shots", "burst_interval_s", "burst_min_battery", "motion_threshold_pct", "tapo_entry_id"}
    for k in sorted(set(d) - known):
        warnings.append("%s: unknown setting %r ignored" % (where, k))
    cam = Camera(
        id=cid, name=_str(d, "name", cid), power=power, poll_interval_s=poll, trigger_debounce_s=debounce or 0.0,
        battery_sensor=battery_sensor, triggers=tuple(triggers), keywords=tuple(str(k).lower() for k in d.get("keywords") or []),
        wildlife=bool(d.get("wildlife", True)), burst_shots=int(shots or 0), burst_interval_s=_num(d, "burst_interval_s", 8.0, where, problems, 1.0),
        burst_min_battery=int(_num(d, "burst_min_battery", 15, where, problems) or 0),
        motion_threshold_pct=_num(d, "motion_threshold_pct", 3.5, where, problems), tapo_entry_id=_str(d, "tapo_entry_id"))
    if power != "mains" and not cam.triggers and not cam.keywords:
        warnings.append("%s is %s powered and has no triggers: the sentry does not wake it on a timer (solar: only once "
                        "wake.solar_poll_min_percent is set), so it may never be looked at (add a motion entity to its triggers, "
                        "or set power to mains if it is plugged in)" % (cid, power))
    return cam


def find_file(explicit: Optional[str], env: Mapping[str, str]) -> Optional[str]:
    for cand in (explicit, env.get("SENTRY_CONFIG"), "sentry.json", "/config/sentry.json"):
        if cand and os.path.isfile(cand):
            return cand
    return None


def load_config(path: Optional[str] = None, env: Optional[Mapping[str, str]] = None, data: Optional[Mapping[str, Any]] = None) -> SentryConfig:
    """Read the settings. `path`: a JSON file (the sentry object itself, or a bigger config with a "sentry" key); none found = defaults (no
    cameras). `data`: already-parsed settings instead of a file (tests). `env`: the environment (default os.environ)."""
    env = os.environ if env is None else env
    problems: List[str] = []
    warnings: List[str] = []
    if data is None:
        found = find_file(path, env)
        if path and not found:
            raise ConfigError(["config file %s does not exist" % path])
        data = {}
        if found:
            try:
                with open(found, encoding="utf-8-sig") as f:
                    data = json.load(f)
            except (OSError, ValueError) as e:
                raise ConfigError(["cannot read %s: %s" % (found, e)])
            if isinstance(data, dict) and isinstance(data.get("sentry"), dict):
                data = data["sentry"]
    if not isinstance(data, dict):
        raise ConfigError(["the config must be a JSON object"])
    if any(k in data for k in ("token", "hass_token", "access_token")) or "token" in (data.get("homeassistant") or {}):
        raise ConfigError(["a token does not belong in the config file: put the Home Assistant token in HASS_TOKEN (environment)"])

    ha = data.get("homeassistant") or {}
    vision = data.get("vision") or {}
    coord = data.get("coordinator") or {}
    feats = data.get("features") or {}
    tapo = data.get("tapo") or {}
    push = tapo.get("push") or {}
    qd = data.get("qdrant") or {}
    vk = data.get("valkey") or {}
    sensors = data.get("ha_sensors") or {}
    storage = data.get("storage") or {}
    wake = data.get("wake") or {}

    for k in sorted(set(data) - TOP_KEYS):
        warnings.append("unknown setting %r ignored" % k)
    ids: set = set()
    cams = [c for c in (_camera(i, d, problems, warnings, ids) for i, d in enumerate(data.get("cameras") or [])) if c]
    if not cams:
        warnings.append("no cameras are configured: the sentry has nothing to watch (list Home Assistant camera entity ids under "
                        "\"cameras\"; `python -m hearth.sentry --discover` lists yours)")

    solar_min = wake.get("solar_poll_min_percent")
    if solar_min is not None and (isinstance(solar_min, bool) or not isinstance(solar_min, (int, float)) or not 0 <= solar_min <= 100):
        problems.append("wake.solar_poll_min_percent must be 0-100 or null")
        solar_min = None

    def pick(env_name: str, file_value: Any, default: str = "") -> str:
        v = env.get(env_name)
        if v not in (None, ""):
            return str(v).strip()
        return str(file_value).strip() if file_value not in (None, "") else default

    def vurl(u: str) -> str:
        return u.rstrip("/")

    cfg = SentryConfig(
        ha_url=vurl(pick("HASS_URL", ha.get("url"), DEFAULT_HA_URL)), ha_token=env.get("HASS_TOKEN", "").strip(),
        timezone=pick("TZ", data.get("timezone"), "UTC"),
        data_dir=pick("SENTRY_DATA_DIR", None) or pick("WILDLIFE_BASE_DIR", data.get("data_dir"), "./sentry-data"),
        cameras=tuple(cams),
        vision_url=vurl(pick("VISION_URL", vision.get("url"), DEFAULT_VISION_URL)), vision_model=_str(vision, "model", "vision"),
        vision_api_key=pick("VISION_API_KEY", None), vision_max_tokens=int(_num(vision, "max_tokens", 180, "vision", problems, 16) or 180),
        vision_timeout_s=_num(vision, "timeout_s", 75.0, "vision", problems, 1.0) or 75.0,
        queue_url=vurl(pick("STONESAGE_URL", vision.get("queue_url"))), queue_key=pick("STONESAGE_VISION_KEY", None),
        coordinator_url=vurl(pick("COORDINATOR_URL", coord.get("url"))),
        tapo_clips=_tri(feats.get("tapo_clips"), "features.tapo_clips", problems),
        tapo_push=_tri(feats.get("tapo_push"), "features.tapo_push", problems),
        tapo_sync_delay_s=_num(tapo, "sync_delay_s", 40.0, "tapo", problems) or 0.0,
        tapo_active_notifications=_str(push, "active_notifications_entity"), tapo_last_notification=_str(push, "last_notification_entity"),
        obsidian_dossiers=bool(feats.get("obsidian_dossiers", False)),
        qdrant_url=vurl(pick("QDRANT_URL", qd.get("url"))), qdrant_collection=_str(qd, "collection", "agent_memories"),
        embedder_url=vurl(pick("EMBEDDER_URL", qd.get("embedder_url"))),
        valkey_host=pick("VALKEY_HOST", vk.get("host")), valkey_port=int(env.get("VALKEY_PORT") or vk.get("port") or 6379),
        assembly_url=pick("ASSEMBLY_API_URL", (data.get("assembly") or {}).get("url")),
        ha_sensors=bool(sensors.get("publish", True)), ha_sensor_subject=_str(sensors, "subject", "sensor.last_subject_detected"),
        ha_sensor_wildlife=_str(sensors, "wildlife", "sensor.last_wildlife_sighting"),
        solar_poll_min_percent=int(solar_min) if solar_min is not None else None,
        wildlife_cooldown_s=_num(wake, "wildlife_cooldown_s", 300.0, "wake", problems) or 0.0,
        error_backoff_s=_num(wake, "error_backoff_s", 180.0, "wake", problems) or 0.0,
        max_clips_per_camera=int(_num(storage, "max_clips_per_camera", 15, "storage", problems, 1) or 15),
        max_bytes_per_camera=int((_num(storage, "max_mb_per_camera", 1024, "storage", problems, 1) or 1024) * 1024 * 1024),
        late_poll_s=60.0, raw=data)
    for entity_key, value in (("ha_sensors.subject", cfg.ha_sensor_subject), ("ha_sensors.wildlife", cfg.ha_sensor_wildlife),
                              ("tapo.push.active_notifications_entity", cfg.tapo_active_notifications),
                              ("tapo.push.last_notification_entity", cfg.tapo_last_notification)):
        if value and not ENTITY_ID.match(value):
            problems.append("%s %r is not an entity id" % (entity_key, value))
    if cfg.qdrant_url and not cfg.embedder_url:
        warnings.append("qdrant.url is set but there is no embedder_url (EMBEDDER_URL): nothing can be indexed")
    if problems:
        raise ConfigError(problems)
    return _with_warnings(cfg, warnings)


def _with_warnings(cfg: SentryConfig, warnings: List[str]) -> SentryConfig:
    from dataclasses import replace
    return replace(cfg, warnings=tuple(warnings))


def chat_url(base: str) -> str:
    """A base like http://host:8004/v1 (or already the full path) -> the chat completions URL."""
    base = base.rstrip("/")
    return base if base.endswith("/chat/completions") else base + "/chat/completions"


def embeddings_url(base: str) -> str:
    base = base.rstrip("/")
    return base if base.endswith("/embeddings") else base + "/embeddings"


# ------------------------------------------------------------------ the power rules (pure, so they can be tested alone)
def solar_poll_interval(level: Optional[int], base: Optional[float], min_percent: Optional[int]) -> Optional[float]:
    """How often a solar-charged camera may be woken for a timer snapshot: `base` seconds while the charge is at or above
    `min_percent`, never below it, never when the charge is unknown, and never at all until min_percent is set."""
    if min_percent is None or level is None or base is None:
        return None
    return base if level >= min_percent else None


def periodic_interval(cam: Camera, battery_level: Optional[int], solar_min_percent: Optional[int]) -> Optional[float]:
    """Seconds between timer snapshots for this camera, or None to never wake it on a timer."""
    if cam.power == "mains":
        return cam.poll_interval_s
    if cam.power == "battery":
        return None                                    # zero-drain: a plain battery camera wakes only when something tells it to
    return solar_poll_interval(battery_level, cam.poll_interval_s, solar_min_percent)


def burst_allowed(cam: Camera, battery_level: Optional[int]) -> bool:
    """A follow-up burst of frames wakes the camera several times in a minute: not for a battery or solar camera whose charge is known to be low."""
    if not cam.wildlife or cam.burst_shots <= 0:
        return False
    if cam.power != "mains" and battery_level is not None and battery_level < cam.burst_min_battery:
        return False
    return True
