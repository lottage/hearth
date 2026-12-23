"""Where a sighting goes. Always: the activity log and the snapshot, in the data directory (nothing leaves the machine). Optional, each
off until configured: a Home Assistant sensor, Obsidian-style markdown dossiers for wildlife, a Qdrant index, Valkey facts, a message
to an agent channel. A sink that fails never stops the sentry."""

import json
import logging
import os
import uuid
from datetime import datetime, timezone, tzinfo
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

from .config import SentryConfig, embeddings_url
from .ha import HomeAssistant
from .net import Http

logger = logging.getLogger("hearth.sentry")

LOG_HEADER = ("# Wildlife & Perimeter Activity Log\n\nPersistent ledger of animal sightings, re-identifications and perimeter events across "
              "the property cameras.\n\n---\n")


def zone_of(name: str) -> tzinfo:
    """The configured time zone; UTC when the name is unknown or this machine has no time zone database (a bare Windows Python)."""
    try:
        return ZoneInfo(name)
    except Exception:
        logger.warning("Time zone %r is not available here: using UTC (set \"timezone\" or TZ, and on Windows pip install tzdata)", name)
        return timezone.utc


class Sinks:
    def __init__(self, cfg: SentryConfig, ha: HomeAssistant, http: Optional[Http] = None):
        self.cfg = cfg
        self.ha = ha
        self.http = http or Http()
        self.tz = zone_of(cfg.timezone)
        base = cfg.data_dir
        self.dirs = {"base": base, "snapshots": os.path.join(base, "snapshots"), "profiles": os.path.join(base, "profiles"),
                     "footage": os.path.join(base, "footage"), "tmp": os.path.join(base, "tmp_frames")}
        self.log_file = os.path.join(base, "WILDLIFE_ACTIVITY_LOG.md")
        self._redis = None

    def now(self) -> datetime:
        return datetime.now(self.tz)

    def ensure_dirs(self) -> None:
        for d in self.dirs.values():
            os.makedirs(d, exist_ok=True)
        if not os.path.exists(self.log_file):
            with open(self.log_file, "w", encoding="utf-8") as f:
                f.write(LOG_HEADER)

    def save_snapshot(self, prefix: str, img_bytes: bytes, suffix: str = "") -> str:
        name = "%s_%s%s.jpg" % (prefix.replace(" ", "_").lower(), self.now().strftime("%Y%m%d_%H%M%S"), suffix)
        try:
            with open(os.path.join(self.dirs["snapshots"], name), "wb") as f:
                f.write(img_bytes)
        except OSError as e:
            logger.error("Error saving snapshot: %s", e)
        return name

    def _append(self, entry: str) -> None:
        try:
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(entry)
        except OSError as e:
            logger.error("Error updating activity log: %s", e)

    @staticmethod
    def _tail(vision: Dict[str, Any], cam: str, snap: str, clip: Optional[str], motion: Optional[str]) -> Dict[str, str]:
        return {"clip": "- **Footage**: `footage/%s/%s`\n" % (cam, clip) if clip else "",
                "motion": "- **Movement**: %s\n" % motion if motion else "",
                "end": "- **Snapshot**: `snapshots/%s`\n" % snap}

    # -- the activity log (the cockpit's presence view reads it)
    def log_animal(self, animal: Dict[str, Any], vision: Dict[str, Any], cam: str, snap: str, clip: Optional[str], motion: Optional[str]) -> None:
        t = self._tail(vision, cam, snap, clip, motion)
        self._append(
            f"\n### Sighting: **{animal['name']}** ({animal['species']}) — {self.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"- **Location**: {cam}\n- **Behavior**: {vision.get('behavior', 'Observed in frame')}\n"
            f"- **Traits**: {vision.get('anatomy_traits', 'None noted')}\n{t['motion']}{t['end']}{t['clip']}"
            f"- **Summary**: {vision.get('summary', '')}\n---\n")

    def log_person(self, person: Dict[str, Any], vision: Dict[str, Any], cam: str, snap: str, clip: Optional[str], motion: Optional[str]) -> None:
        t = self._tail(vision, cam, snap, clip, motion)
        badge = "👤 Resident" if person.get("is_trusted") else "🚨 Unrecognized Visitor"
        self._append(
            f"\n### Sighting: **{person['name']}** ({badge}) — {self.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"- **Location**: {cam}\n- **Role**: {person.get('role', 'Resident')}\n- **Clothing**: {person.get('clothing', 'Casual')}\n"
            f"- **Hair**: {person.get('hair', 'Not noted')}\n- **Confidence**: {person.get('confidence', 0.5):.0%}\n"
            f"{t['motion']}{t['end']}{t['clip']}- **Summary**: {vision.get('summary', '')}\n---\n")

    def log_pet(self, pet: Dict[str, Any], vision: Dict[str, Any], cam: str, snap: str, clip: Optional[str], motion: Optional[str]) -> None:
        t = self._tail(vision, cam, snap, clip, motion)
        badge = "🐾 Resident Pet" if pet.get("is_resident") else "🐾 Stray / Unknown Pet"
        self._append(
            f"\n### Sighting: **{pet['name']}** ({pet.get('breed') or pet.get('species')}, {badge}) — {self.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"- **Location**: {cam}\n- **Species**: {pet.get('species', 'Pet')}\n- **Coat / Traits**: {pet.get('coat', 'Not noted')}\n"
            f"- **Behavior**: {vision.get('behavior', 'Active')}\n{t['motion']}{t['end']}{t['clip']}"
            f"- **Summary**: {vision.get('summary', '')}\n---\n")

    # -- optional: markdown dossiers for wildlife
    def write_dossier(self, animal: Dict[str, Any], snap: str) -> None:
        if not self.cfg.obsidian_dossiers:
            return
        snaps = animal.get("snapshots", [snap])
        if snap not in snaps:
            snaps.append(snap)
        gallery = "\n".join("![%s](../snapshots/%s)\n*Captured: `%s`*\n" % (animal["name"], s, s) for s in reversed(snaps))
        clip = ("- **Latest Video Clip**: `footage/%s/%s`\n" % (animal.get("last_camera", "camera"), animal["latest_clip"])
                if animal.get("latest_clip") else "")
        move = "- **Movement**: %s\n" % animal["movement"] if animal.get("movement") else ""
        md = (f"# Animal Dossier: {animal['name']}\n\n- **Species**: {animal['species']}\n- **Registry ID**: `{animal['id']}`\n"
              f"- **First Sighted**: {animal['first_sighted']}\n- **Last Sighted**: {animal['last_sighted']} (on {animal.get('last_camera', 'Property')})\n"
              f"- **Total Sighting Count**: {animal['total_sightings']}\n{clip}{move}"
              f"## Distinctive Physical Markers\n{animal.get('traits', 'No specific traits recorded.')}\n\n"
              f"## Photographic Evidence Gallery ({len(snaps)} Photos)\n\n{gallery}\n\n"
              f"## Behavioral Notes & Biography\n{animal.get('notes', 'Regular visitor to the property perimeter.')}\n")
        try:
            with open(os.path.join(self.dirs["profiles"], "%s.md" % animal["name"].replace(" ", "_")), "w", encoding="utf-8") as f:
                f.write(md)
        except OSError as e:
            logger.error("Error writing profile for %s: %s", animal["name"], e)

    # -- optional: Home Assistant sensors, an agent channel
    def _assembly(self, sender: str, message: str) -> None:
        if self.cfg.assembly_url:
            try:
                self.http.post_json(self.cfg.assembly_url, {"sender_name": sender, "message": message}, None, 3.0)
            except Exception:
                pass

    def broadcast_animal(self, animal: Dict[str, Any], cam: str, vision: Dict[str, Any], motion: Optional[str]) -> None:
        self._assembly("FaunaSentinel", (
            f"WILDLIFE SIGHTING: **{animal['name']}** ({animal['species']}) on {cam}! Behavior: {vision.get('behavior', 'active')}. "
            f"Movement: {motion or 'Verified'}. Sighting count: #{animal['total_sightings']}. {vision.get('summary', '')}"))
        if self.cfg.ha_sensors:
            self.ha.set_state(self.cfg.ha_sensor_wildlife, "%s (%s)" % (animal["name"], animal["species"]), {
                "friendly_name": "Last Wildlife Sighting", "camera": cam, "species": animal["species"],
                "total_sightings": animal["total_sightings"], "behavior": vision.get("behavior", ""), "movement_verified": bool(motion)})

    def broadcast_subject(self, kind: str, name: str, cam: str, summary: str, alert: bool = False) -> None:
        if alert:
            self._assembly("PerimeterSentinel", "PERIMETER ALERT: Unrecognized person on %s! Summary: %s" % (cam, summary))
        if self.cfg.ha_sensors:
            self.ha.set_state(self.cfg.ha_sensor_subject, "%s on %s" % (name, cam),
                              {"subject_type": kind, "camera": cam, "details": summary})

    # -- optional: Qdrant
    def index(self, kind: str, text: str, payload: Dict[str, Any]) -> None:
        if not (self.cfg.qdrant_url and self.cfg.embedder_url):
            return
        try:
            emb = self.http.post_json(embeddings_url(self.cfg.embedder_url), {"input": text[:500]}, None, 5.0)
            if emb.status == 200:
                point = {"points": [{"id": str(uuid.uuid4()), "vector": emb.json()["data"][0]["embedding"],
                                     "payload": dict(payload, type=kind, timestamp=self.now().isoformat(), summary=text)}]}
                self.http.put_json("%s/collections/%s/points" % (self.cfg.qdrant_url, self.cfg.qdrant_collection), point, None, 5.0)
        except Exception as e:
            logger.debug("Qdrant indexing skipped: %s", e)

    # -- optional: Valkey / Redis
    def persist_fact(self, kind: str, record: Dict[str, Any]) -> None:
        """kind: 'person' or 'pet'. Short-lived 'last seen' facts for other software to read (two days)."""
        if not self.cfg.valkey_host:
            return
        try:
            if self._redis is None:
                import redis
                self._redis = redis.Redis(host=self.cfg.valkey_host, port=self.cfg.valkey_port, decode_responses=True, socket_timeout=2)
            data = json.dumps(dict(record, timestamp=self.now().isoformat()))
            key = record["name"].lower().replace(" ", "_")
            self._redis.set("amem:sighting:last_%s" % kind, data, ex=172800)
            self._redis.set("amem:sighting:%s:%s" % (kind, key), data, ex=172800)
            self._redis.sadd("amem:recent_%ss" % kind, key)
        except Exception as e:
            logger.debug("Valkey %s persistence skipped: %s", kind, e)
