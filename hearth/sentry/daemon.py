"""The sentry loop: watch Home Assistant cameras, wake them only as their power type allows, ask a vision model what is in frame, and
record who and what it was.

What wakes a look at a camera:
  * a timer, for mains cameras (and for solar ones once `wake.solar_poll_min_percent` is set): a cheap pixel comparison first, the vision
    model only when the picture changed;
  * a Home Assistant entity listed in the camera's `triggers` (a camera's own motion / person / pet binary_sensor, an `event` entity,
    any other brand's detection), whichever integration provides it;
  * optional, only when present: a Tapo push alert on the phone, which also pulls the clip from the camera's SD card (hearth.sentry.tapo).
A confirmed wildlife sighting starts a short burst of follow-up frames on that camera (never on a low battery).
"""

import asyncio
import io
import json
import logging
import os
import re
import signal
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import tapo as tapo_mod
from .config import Camera, SentryConfig, burst_allowed, chat_url, periodic_interval
from .ha import HomeAssistant, listen_state_changes
from .net import Http, NetError
from .profiles import Profiles, identify_person, identify_pet
from .sinks import Sinks
from .vision import Vision, parse_vision_text

logger = logging.getLogger("hearth.sentry")

GENERIC_PET_WORDS = ("cat", "dog", "feline", "canine")


def trigger_fires(entity_id: str, old: Optional[Dict[str, Any]], new: Optional[Dict[str, Any]]) -> bool:
    """Does this state change count as 'something happened'? binary_sensor (and any other on/off entity): it turned on. event entities:
    their state is the time of the last event, so any new value is an event. unavailable / unknown never count."""
    if not new:
        return False
    state = str(new.get("state", ""))
    previous = str((old or {}).get("state", ""))
    if state in ("", "unavailable", "unknown"):
        return False
    if entity_id.split(".")[0] == "event":
        return state != previous
    return state == "on" and previous != "on"


def file_prefix(name: str, known: bool) -> str:
    """The snapshot file's name prefix. A known profile gets the form the corrections tool uses (spaces as '-', since the presence view
    splits file names on '_'); the built-in unknown names keep underscores."""
    if known:
        return re.sub(r"[^a-z0-9-]", "", name.strip().lower().replace(" ", "-").replace("'", "")) or "unknown"
    return name.replace(" ", "_").lower()


def describe(cfg: SentryConfig, features: Optional["tapo_mod.TapoFeatures"] = None) -> List[str]:
    """What this configuration will do, in plain lines (the startup log and `--check`)."""
    feats = features or tapo_mod.TapoFeatures()
    lines = ["Home Assistant: %s (token %s)" % (cfg.ha_url, "set" if cfg.ha_token else "NOT SET: set HASS_TOKEN"),
             "Vision model: %s (%s)%s" % (chat_url(cfg.vision_url), cfg.vision_model,
                                          ", StoneSage queue hand-off on" if cfg.queue_url and cfg.queue_key else ""),
             "Data directory: %s   time zone: %s" % (cfg.data_dir, cfg.timezone)]
    for c in cfg.cameras:
        if c.power == "mains":
            wake = "timer every %gs" % c.poll_interval_s if c.poll_interval_s else "no timer"
        elif c.power == "solar":
            wake = ("timer every %gs at >= %d%% charge" % (c.poll_interval_s, cfg.solar_poll_min_percent)
                    if cfg.solar_poll_min_percent is not None and c.poll_interval_s else "no timer (wake.solar_poll_min_percent unset)")
        else:
            wake = "never on a timer"
        lines.append("Camera %s \"%s\" [%s]: %s; %d trigger(s), >= %gs between trigger wakes%s" % (
            c.id, c.name, c.power, wake, len(c.triggers), c.trigger_debounce_s,
            "; Tapo clips" if c.tapo_entry_id else ""))
    lines.append("Tapo clip sync: %s   Tapo push alerts: %s" % ("on" if feats.clips else "off", "on" if feats.push else "off"))
    lines += feats.reasons
    off = "off"
    lines.append("Optional services: dossiers %s, Qdrant %s, Valkey %s, agent channel %s, HA sensors %s" % (
        "on" if cfg.obsidian_dossiers else off, cfg.qdrant_url or off, cfg.valkey_host or off, cfg.assembly_url or off,
        "on" if cfg.ha_sensors else off))
    lines += ["warning: " + w for w in cfg.warnings]
    return lines


class Sentry:
    def __init__(self, cfg: SentryConfig, http: Optional[Http] = None, ha: Optional[HomeAssistant] = None,
                 clock: Callable[[], float] = time.time):
        self.cfg = cfg
        self.http = http or Http()
        self.ha = ha or HomeAssistant(cfg.ha_url, cfg.ha_token, self.http)
        self.clock = clock
        self.vision = Vision(cfg, self.http, clock)
        self.sinks = Sinks(cfg, self.ha, self.http)
        self.base = cfg.data_dir
        self.registry_file = os.path.join(self.base, "wildlife_registry.json")
        self.profiles = Profiles(os.path.join(self.base, "known_entities.json"))
        self.running = True
        self.registry: Dict[str, Any] = {"animals": []}
        self.features = tapo_mod.TapoFeatures()
        self.clips: Optional[tapo_mod.TapoClips] = None
        self.last_frames: Dict[str, Any] = {}
        self.last_sightings: Dict[str, float] = {}
        self.last_polled: Dict[str, float] = {}
        self.battery_cache: Dict[str, Tuple[float, Optional[int]]] = {}
        self.backoffs: Dict[str, float] = {}
        self.last_triggers: Dict[str, float] = {}
        self.post_times: Dict[str, int] = {}
        self.active_bursts: Dict[str, Dict[str, Any]] = {}
        self._late_polled = 0.0
        self._timers: List[threading.Timer] = []
        self.trigger_map: Dict[str, List[Tuple[Camera, str]]] = {}
        for cam in cfg.cameras:
            for t in cam.triggers:
                self.trigger_map.setdefault(t.entity, []).append((cam, t.label or cam.name))

    # ------------------------------------------------------------------ start up
    def setup(self) -> None:
        self.sinks.ensure_dirs()
        self._load_registry()
        self.profiles.load()
        logger.info("Loaded %d known people and %d known pets.", len(self.profiles.people), len(self.profiles.pets))
        self.features = tapo_mod.detect(self.cfg, self.ha)
        if self.features.clips:
            self.clips = tapo_mod.TapoClips(self.cfg, self.sinks.dirs, self.sinks.tz)
        if self.features.push:
            self._init_notification_baseline()
        for line in describe(self.cfg, self.features):
            logger.info(line)

    def _load_registry(self) -> None:
        try:
            with open(self.registry_file, encoding="utf-8") as f:
                self.registry = json.load(f)
            logger.info("Loaded wildlife registry with %d known animals.", len(self.registry.get("animals", [])))
        except FileNotFoundError:
            self._save_registry()
        except (OSError, ValueError) as e:
            logger.error("Failed to load registry: %s. Starting fresh.", e)
            self.registry = {"animals": []}

    def _save_registry(self) -> None:
        try:
            with open(self.registry_file, "w", encoding="utf-8") as f:
                json.dump(self.registry, f, indent=2)
        except OSError as e:
            logger.error("Failed to save registry: %s", e)

    def _init_notification_baseline(self) -> None:
        """What is already in the phone's notification drawer must not trigger anything when the sentry starts."""
        st = self.ha.get_state(self.cfg.tapo_active_notifications, 5.0) if self.cfg.tapo_active_notifications else None
        for k, v in ((st or {}).get("attributes") or {}).items():
            if "post_time" in k:
                self.post_times[k.replace("_post_time", "")] = v
        logger.info("Initialized the notification baseline with %d existing items.", len(self.post_times))

    # ------------------------------------------------------------------ cameras
    def battery_level(self, sensor: str) -> Optional[int]:
        st = self.ha.get_state(sensor, 3.0) if sensor else None
        try:
            return int(float(st.get("state"))) if st else None
        except (TypeError, ValueError):
            return None

    def battery_cached(self, sensor: str, max_age: float = 600) -> Optional[int]:
        """The level at most once per max_age seconds per sensor (the main loop ticks every few seconds)."""
        if not sensor:
            return None
        read_at, level = self.battery_cache.get(sensor, (0.0, None))
        if self.clock() - read_at > max_age:
            level = self.battery_level(sensor)
            self.battery_cache[sensor] = (self.clock(), level)
        return level

    def interval_for(self, cam: Camera) -> Optional[float]:
        level = self.battery_cached(cam.battery_sensor) if cam.power == "solar" else None
        return periodic_interval(cam, level, self.cfg.solar_poll_min_percent)

    def fetch_snapshot(self, cam_id: str) -> Optional[bytes]:
        if self.clock() < self.backoffs.get(cam_id, 0):
            return None
        try:
            data = self.ha.camera_snapshot(cam_id)
        except NetError as e:
            self.backoffs[cam_id] = self.clock() + self.cfg.error_backoff_s
            logger.warning("Camera %s unreachable/timeout (%s). Backing off for %gs.", cam_id, e, self.cfg.error_backoff_s)
            return None
        if data:
            self.backoffs.pop(cam_id, None)
        return data

    def motion_delta(self, cam_id: str, img) -> float:
        """Percent change of a 160x90 grey thumbnail against the camera's previous frame (the first frame always counts)."""
        from PIL import Image
        thumb = img.convert("L").resize((160, 90), Image.Resampling.BILINEAR)
        old = self.last_frames.get(cam_id)
        self.last_frames[cam_id] = thumb
        if old is None:
            return 10.0
        a, b = old.tobytes(), thumb.tobytes()
        return sum(abs(x - y) for x, y in zip(a, b)) / len(a) / 255.0 * 100.0

    # ------------------------------------------------------------------ vision and identity
    def analyze(self, img_bytes: bytes, cam_name: str, defer: bool = True) -> Optional[Dict[str, Any]]:
        return self.vision.analyze(img_bytes, cam_name, defer)

    def pet_words(self) -> List[str]:
        words = list(GENERIC_PET_WORDS)
        for p in self.profiles.pets:
            words.append(str(p["name"]).lower())
            words += [str(w).lower() for w in (p.get("match") or {}).get("any") or []]
        return words

    def process_frame(self, img_bytes: bytes, cam_name: str, clip: Optional[str] = None) -> None:
        v = self.analyze(img_bytes, cam_name)
        if v and v.get("detected"):
            self.act_on(v, img_bytes, cam_name, clip, "Single-frame verified")

    def act_on(self, v: Dict[str, Any], img: bytes, cam_name: str, clip: Optional[str], motion_note: str) -> None:
        """Log and broadcast what one frame's verdict says (a person, a pet, wildlife). motion_note is what the log shows under Movement."""
        subj = v.get("subject_type", "none")
        logger.info("[%s] VLM output: Subject=%s | Summary: %s", cam_name, subj, v.get("summary"))
        has_person = subj == "person" or v.get("person_detected")
        summary = str(v.get("summary", "")).lower()
        species = (v.get("animal_details") or {}).get("species")
        has_pet = (subj == "pet" or v.get("pet_detected") or species in ("cat", "dog")
                   or any(w in summary for w in self.pet_words()))
        if has_person:
            self.identify_person(v, img, cam_name, clip, motion_note)
        if has_pet:
            self.identify_pet(v, img, cam_name, clip, motion_note)
        if not has_person and not has_pet and v.get("wildlife_detected") and v.get("species") not in ("none", None):
            kind = v.get("species", "").lower()
            key = "%s_%s" % (cam_name, kind)
            if self.clock() - self.last_sightings.get(key, 0) > self.cfg.wildlife_cooldown_s:
                self.last_sightings[key] = self.clock()
                self.register_animal(v, img, cam_name, clip, motion_note)
            else:
                logger.info("Cooldown active for %s on %s.", kind, cam_name)

    def identify_person(self, v, img, cam_name, clip=None, motion_note=None) -> Dict[str, Any]:
        rec = identify_person(self.profiles, v, cam_name, motion_note)
        known = rec["id"] != "unknown-visitor"
        snap = self.sinks.save_snapshot(file_prefix(rec["name"], known), img)
        rec.update(snapshot=snap, clip=clip)
        self.sinks.log_person(rec, v, cam_name, snap, clip, motion_note)
        if rec["is_trusted"]:
            logger.info("RECOGNIZED: %s on %s (%s)", rec["name"], cam_name, rec.get("clothing", ""))
        else:
            logger.warning("UNRECOGNIZED PERSON on %s: %s", cam_name, rec.get("summary", ""))
        self.sinks.broadcast_subject("person", rec["name"], cam_name, rec.get("summary", ""), alert=not rec["is_trusted"])
        text = "Person sighting: %s (%s) on camera %s. Clothing: %s. Hair: %s. Summary: %s" % (
            rec["name"], rec.get("role", "Resident"), cam_name, rec.get("clothing", ""), rec.get("hair", ""), v.get("summary", ""))
        self.sinks.index("person_sighting", text, {"person_id": rec.get("id"), "name": rec["name"], "role": rec.get("role"),
                                                   "is_trusted": rec.get("is_trusted", False), "camera": cam_name})
        self.sinks.persist_fact("person", {"name": rec["name"], "role": rec.get("role", "Resident"),
                                           "is_trusted": "true" if rec.get("is_trusted") else "false",
                                           "clothing": rec.get("clothing", ""), "camera": cam_name, "summary": v.get("summary", "")})
        return rec

    def identify_pet(self, v, img, cam_name, clip=None, motion_note=None) -> Dict[str, Any]:
        rec = identify_pet(self.profiles, v, cam_name, motion_note)
        snap = self.sinks.save_snapshot(file_prefix(rec["name"], rec["id"] != "unknown-pet"), img)
        rec.update(snapshot=snap, clip=clip)
        self.sinks.log_pet(rec, v, cam_name, snap, clip, motion_note)
        logger.info("PET: %s (%s) on %s", rec["name"], rec["species"], cam_name)
        self.sinks.broadcast_subject("pet", rec["name"], cam_name, rec.get("summary", ""))
        text = "Pet sighting: %s the %s on camera %s. Coat: %s. Summary: %s" % (
            rec["name"], rec.get("breed") or rec.get("species"), cam_name, rec.get("coat", ""), v.get("summary", ""))
        self.sinks.index("pet_sighting", text, {"pet_id": rec.get("id"), "name": rec["name"], "species": rec.get("species"),
                                                "breed": rec.get("breed"), "is_resident": rec.get("is_resident", False), "camera": cam_name})
        self.sinks.persist_fact("pet", {"name": rec["name"], "species": rec.get("species", "Pet"), "breed": rec.get("breed", ""),
                                        "is_resident": "true" if rec.get("is_resident") else "false", "coat": rec.get("coat", ""),
                                        "camera": cam_name, "summary": v.get("summary", "")})
        return rec

    def register_animal(self, v, img, cam_name, clip=None, motion_note=None) -> Dict[str, Any]:
        """Name a wild animal: match it against the registry (the coordinator model compares traits) or register a new individual."""
        species = v.get("species", "animal").lower()
        traits = v.get("anatomy_traits", "")
        if traits and any(p in traits for p in ("Antler points/spread", "fawn spots", "ear notches, coat patterns", "concise description")):
            traits = ""                                    # the model echoed the prompt's example back
        stamp = self.sinks.now().strftime("%Y-%m-%d %H:%M:%S")
        known = [a for a in self.registry.get("animals", []) if a.get("species", "").lower() == species]
        match = {"match_found": False, "matched_id": None, "animal_name": "%s-%02d" % (species.title(), len(known) + 1),
                 "confidence": 0.5, "rationale": "Initial observation"}
        if self.cfg.coordinator_url:
            prompt = (
                f"You are the wildlife taxonomist for a home property. An animal was just spotted on the {cam_name} camera.\n"
                f"- Sighted Species: {species}\n- Observed Anatomical Traits: {traits}\n"
                f"- Known Registered {species.title()} Profiles:\n{json.dumps(known, indent=2)}\n\n"
                "Analyze whether this matches any known registered individual, or represents a distinct new animal.\n"
                "Return raw JSON with:\n{\n"
                '  "match_found": true/false,\n  "matched_id": "id of animal or null",\n'
                '  "animal_name": "Existing name if matched, OR an inventive, charming new name (e.g. Bramble, Barnaby, Thumper, Pip, Hazel, Clover)",\n'
                '  "confidence": 0.0 to 1.0,\n'
                '  "rationale": "Why this matches or why it is a new individual based on antlers/notches/size"\n}')
            try:
                r = self.http.post_json(chat_url(self.cfg.coordinator_url), {
                    "model": "coordinator", "messages": [{"role": "user", "content": prompt}], "max_tokens": 200, "temperature": 0.2},
                    None, 20.0)
                if r.status == 200:
                    text = r.json()["choices"][0]["message"]["content"].strip()
                    if "```json" in text:
                        text = text.split("```json")[1].split("```")[0].strip()
                    elif "```" in text:
                        text = text.split("```")[1].split("```")[0].strip()
                    match = json.loads(text)
            except Exception as e:
                logger.warning("Re-ID model unavailable, using the plain name: %s", e)
        name = match.get("animal_name", "%s-01" % species.title())
        snap = self.sinks.save_snapshot(name, img)
        entry = None
        if match.get("match_found") and match.get("matched_id"):
            entry = next((a for a in self.registry["animals"] if a["id"] == match["matched_id"]), None)
        if entry:
            entry["total_sightings"] = entry.get("total_sightings", 1) + 1
            entry.update(last_sighted=stamp, last_camera=cam_name, latest_snapshot=snap)
            if clip:
                entry["latest_clip"] = clip
            if motion_note:
                entry["movement"] = motion_note
            entry.setdefault("snapshots", []).append(snap)
            if len(entry["snapshots"]) > 10:
                entry["snapshots"].pop(0)
            logger.info("Re-identified %s (%s) on %s. Sighting #%d", entry["name"], species, cam_name, entry["total_sightings"])
        else:
            new_id = "%s-%03d" % (species[:4], len(self.registry["animals"]) + 1)
            entry = {"id": new_id, "name": name, "species": species.title(), "traits": traits, "first_sighted": stamp, "last_sighted": stamp,
                     "last_camera": cam_name, "total_sightings": 1, "latest_snapshot": snap, "latest_clip": clip,
                     "movement": motion_note or "Verified multi-frame motion", "snapshots": [snap], "notes": match.get("rationale", "")}
            self.registry["animals"].append(entry)
            logger.info("NEW WILDLIFE REGISTERED: %s (%s). ID: %s", name, species.title(), new_id)
        self._save_registry()
        self.sinks.write_dossier(entry, snap)
        self.sinks.log_animal(entry, v, cam_name, snap, clip, motion_note)
        self.sinks.broadcast_animal(entry, cam_name, v, motion_note)
        text = "Wildlife observation: %s the %s on %s. %s. %s. Motion: %s" % (
            entry["name"], entry["species"], cam_name, v.get("anatomy_traits", ""), v.get("behavior", ""), motion_note or "Verified")
        self.sinks.index("wildlife_sighting", text, {"animal_name": entry["name"], "species": entry["species"], "camera": cam_name,
                                                     "movement_verified": bool(motion_note)})
        self.start_burst(cam_name, entry)
        return entry

    # ------------------------------------------------------------------ bursts
    def start_burst(self, cam_name: str, animal: Dict[str, Any]) -> None:
        """A few follow-up frames, a few seconds apart, right after wildlife is confirmed, to catch more angles while it is still there."""
        cam = next((c for c in self.cfg.cameras if c.name == cam_name), None)
        if not cam:
            return
        if cam.id in self.active_bursts:
            logger.info("Burst already active for %s. Refreshing shot count.", cam_name)
            self.active_bursts[cam.id]["shots_left"] = cam.burst_shots
            return
        level = self.battery_level(cam.battery_sensor) if cam.power != "mains" else None
        if not burst_allowed(cam, level):
            if cam.wildlife and cam.burst_shots > 0:
                logger.warning("[%s] Battery low (%s%% < %d%%). Skipping the wildlife burst.", cam_name, level, cam.burst_min_battery)
            return
        logger.info("WILDLIFE CONFIRMED: follow-up burst for %s on %s (%d shots, %gs apart).", animal["name"], cam_name,
                    cam.burst_shots, cam.burst_interval_s)
        self.active_bursts[cam.id] = {"cam": cam, "animal_id": animal["id"], "animal_name": animal["name"], "species": animal["species"],
                                      "shots_left": cam.burst_shots, "interval": cam.burst_interval_s,
                                      "next_shot": self.clock() + cam.burst_interval_s}

    def burst_shot(self, cam: Camera, burst: Dict[str, Any]) -> None:
        name = burst["animal_name"]
        logger.info("[Burst %d/%d] follow-up photo of %s on %s", cam.burst_shots - burst["shots_left"], cam.burst_shots, name, cam.name)
        img = self.fetch_snapshot(cam.id)
        if not img:
            logger.warning("Burst snapshot failed for %s (no image returned).", cam.name)
            return
        v = self.analyze(img, cam.name, defer=False)
        if not v or not v.get("detected"):
            logger.info("Burst shot on %s: scene empty or the animal moved out of view.", cam.name)
            return
        subj = str(v.get("subject_type", "")).lower()
        if subj != "wildlife" and not v.get("wildlife_detected"):
            logger.info("Burst shot on %s: the subject changed to %s.", cam.name, subj)
            return
        snap = self.sinks.save_snapshot(name, img, "_burst")
        entry = next((a for a in self.registry["animals"] if a["id"] == burst["animal_id"]), None)
        if entry:
            entry.setdefault("snapshots", []).append(snap)
            if len(entry["snapshots"]) > 10:
                entry["snapshots"].pop(0)
            entry["latest_snapshot"] = snap
            self._save_registry()
            self.sinks.write_dossier(entry, snap)

    # ------------------------------------------------------------------ triggers
    def on_state_change(self, entity_id: str, old: Optional[dict], new: Optional[dict]) -> None:
        """Called for every Home Assistant state change (from the event stream)."""
        for cam, label in self.trigger_map.get(entity_id, ()):
            if trigger_fires(entity_id, old, new):
                logger.info("%s fired: looking at %s", entity_id, cam.name)
                self.handle_trigger(cam, label)
        if new and self.features.push:
            if entity_id == self.cfg.tapo_active_notifications:
                for text in tapo_mod.active_notifications(new.get("attributes") or {}, self.post_times):
                    logger.info("Tapo notification in the phone's drawer: %r", text)
                    self.handle_push_text(text)
            elif entity_id == self.cfg.tapo_last_notification:
                text = tapo_mod.last_notification_text(new)
                if text:
                    self.handle_push_text(text)

    def debounced(self, cam: Camera) -> bool:
        """True (and the wake is recorded) when this camera may be woken now; False when it was woken too recently."""
        now = self.clock()
        if now - self.last_triggers.get(cam.id, 0) < cam.trigger_debounce_s:
            logger.info("Debounce active for %s (>= %gs between wakes). Skipping.", cam.name, cam.trigger_debounce_s)
            return False
        self.last_triggers[cam.id] = now
        return True

    def handle_trigger(self, cam: Camera, label: str) -> None:
        """A motion entity fired: one snapshot, straight to the vision model."""
        if not self.debounced(cam):
            return
        img = self.fetch_snapshot(cam.id)
        if img:
            self.process_frame(img, label)

    def handle_push_text(self, text: str) -> None:
        cam = tapo_mod.match_camera(self.cfg.cameras, text)
        if not cam or not self.debounced(cam):
            return
        logger.info("Matched the alert to %s: footage sync in %gs (the camera is writing its SD card).", cam.name, self.cfg.tapo_sync_delay_s)
        timer = threading.Timer(self.cfg.tapo_sync_delay_s, self.footage_sync, args=[cam])
        timer.daemon = True
        timer.start()
        self._timers.append(timer)

    def footage_sync(self, cam: Camera) -> None:
        if self.clips and cam.tapo_entry_id:
            self.clips.sync(self, cam)
        else:
            self.snapshot_fallback(cam)

    def snapshot_fallback(self, cam: Camera) -> None:
        img = self.fetch_snapshot(cam.id)
        if img:
            self.process_frame(img, cam.name)

    # ------------------------------------------------------------------ the cycle
    def collect_late_results(self) -> int:
        """Frames the vision queue has read since the vision server came back: log them as LATE sightings, then acknowledge them."""
        if not (self.cfg.queue_url and self.cfg.queue_key) or self.clock() - self._late_polled < self.cfg.late_poll_s:
            return 0
        self._late_polled = self.clock()
        rows = self.vision.late_results()
        done = []
        for row, result in rows:
            try:
                import base64
                frame = base64.b64decode(row.get("frame_b64") or "")
                if result and result.get("detected") and frame:
                    when = datetime.fromtimestamp(float(row.get("at") or self.clock()), self.sinks.tz).strftime("%H:%M")
                    self.act_on(result, frame, row.get("camera") or "Unknown", None,
                                "LATE result: the frame is from %s, read after the vision server was lent out" % when)
            except Exception as e:
                logger.warning("Late vision result %s could not be used: %s", row.get("id"), e)
            done.append(row.get("id"))
        self.vision.ack(done)
        return len(done)

    def run_cycle(self) -> None:
        now = self.clock()
        for cam_id in list(self.active_bursts):
            burst = self.active_bursts.get(cam_id)
            if burst and now >= burst.get("next_shot", 0):
                burst["shots_left"] -= 1
                burst["next_shot"] = now + burst["interval"]
                try:
                    self.burst_shot(burst["cam"], burst)
                except Exception as e:
                    logger.error("Error during burst snapshot on %s: %s", cam_id, e)
                if burst["shots_left"] <= 0:
                    logger.info("Burst completed for %s on %s.", burst["animal_name"], burst["cam"].name)
                    self.active_bursts.pop(cam_id, None)
        self.profiles.reload_if_changed()
        try:
            self.collect_late_results()
        except Exception as e:
            logger.warning("Collecting late vision results failed: %s", e)
        for cam in self.cfg.cameras:
            if not self.running:
                break
            interval = self.interval_for(cam)
            if interval is None or now - self.last_polled.get(cam.id, 0) < interval:
                continue
            self.last_polled[cam.id] = now
            img = self.fetch_snapshot(cam.id)
            if not img:
                continue
            try:
                from PIL import Image
                raw = Image.open(io.BytesIO(img))
            except Exception:
                continue
            delta = self.motion_delta(cam.id, raw)
            if delta < cam.motion_threshold_pct:
                continue
            logger.info("Periodic motion on %s (delta=%.1f%% >= %g%%). Inspecting.", cam.name, delta, cam.motion_threshold_pct)
            self.process_frame(img, cam.name)

    # ------------------------------------------------------------------ running
    def stop(self, *_args) -> None:
        logger.info("Stopping the sentry.")
        self.running = False

    def _listen_forever(self) -> None:
        while self.running:
            try:
                asyncio.run(listen_state_changes(self.cfg.ha_url, self.cfg.ha_token, self.on_state_change, lambda: self.running, logger.info))
            except Exception as e:
                logger.warning("Event stream disconnected (%s). Reconnecting in 10s...", e)
            if self.running:
                time.sleep(10)

    def run(self) -> None:
        self.setup()
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, self.stop)
            signal.signal(signal.SIGTERM, self.stop)
        if self.trigger_map or self.features.push:
            threading.Thread(target=self._listen_forever, daemon=True, name="HA-events").start()
        logger.info("Sentry online, watching %d camera(s).", len(self.cfg.cameras))
        while self.running:
            try:
                self.run_cycle()
            except Exception as e:
                logger.error("Unexpected error in the sentry cycle: %s", e)
            time.sleep(2.0 if self.active_bursts else 5.0)
