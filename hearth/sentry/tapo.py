"""Tapo extras: optional, and switched on only when they can work. Every other brand uses snapshots (`camera_proxy`) and Home Assistant's
motion entities and never touches this module.

  * SD-card clip sync: a Tapo camera records to its own SD card; Home Assistant's `tapo_control` integration exposes the clips as a
    media source. After an alert the sentry waits for the card write to finish, downloads the newest clip, takes five frames from it,
    checks that something really moved (a pixel-difference gate) and only then asks the vision model about each frame. Needs: the
    `tapo_control` integration loaded in Home Assistant, ffmpeg + ffprobe on the machine, and the camera's `tapo_entry_id`.
  * Tapo push alerts: the Tapo app's notification on the phone running Home Assistant's companion app is a free, battery-friendly
    wake-up (the phone hears the camera's push, the sentry hears the phone). Needs: `tapo_control` loaded and the phone's notification
    entities named under `tapo.push`.

`detect()` decides which of the two are on and says why not, in plain words, for the log and for `--check`."""

import asyncio
import io
import json
import logging
import os
import shutil
import subprocess
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import Camera, SentryConfig
from .ha import HomeAssistant, ws_url

logger = logging.getLogger("hearth.sentry")

COMPONENT = "tapo_control"
MIN_STEP_PCT = 1.5       # a clip counts as having motion when one step changes >= this % of the picture ...
MIN_SPAN_PCT = 1.8       # ... or the first and last frame differ by >= this %


@dataclass
class TapoFeatures:
    clips: bool = False
    push: bool = False
    reasons: List[str] = field(default_factory=list)       # why a feature is off (nothing when it is on or was never asked for)


def detect(cfg: SentryConfig, ha: Optional[HomeAssistant], which=shutil.which) -> TapoFeatures:
    """Which Tapo extras can work right now. `ha` None = Home Assistant not asked (everything off)."""
    f = TapoFeatures()
    tapo_cams = [c for c in cfg.cameras if c.tapo_entry_id]
    comps = ha.components() if ha is not None else None
    present = comps is not None and COMPONENT in comps
    if cfg.tapo_clips == "off" and cfg.tapo_push == "off":
        return f
    if comps is None:
        f.reasons.append("Tapo extras are off: Home Assistant's integrations could not be read")
        return f
    if not present:
        if tapo_cams or cfg.tapo_active_notifications or cfg.tapo_last_notification:
            f.reasons.append("Tapo extras are off: the %s integration is not loaded in Home Assistant" % COMPONENT)
        return f
    if cfg.tapo_clips != "off":
        if not tapo_cams:
            pass                                            # nobody asked for clips: nothing to explain
        elif not (which("ffmpeg") and which("ffprobe")):
            f.reasons.append("Tapo clip sync is off: ffmpeg and ffprobe are not installed on this machine")
        else:
            f.clips = True
    if cfg.tapo_push != "off" and (cfg.tapo_active_notifications or cfg.tapo_last_notification):
        f.push = True
    return f


# ------------------------------------------------------------------ push alerts
def match_camera(cams, text: str) -> Optional[Camera]:
    """The first camera with a keyword in the notification text."""
    text = text.lower()
    for cam in cams:
        if any(kw in text for kw in cam.keywords):
            return cam
    return None


def active_notifications(attrs: Dict[str, Any], seen: Dict[str, int]) -> List[str]:
    """New Tapo/TP-Link entries in the phone's notification-drawer ledger (the active-notification-count sensor's attributes), as
    'title text' strings. `seen` (prefix -> post time) is updated, so an entry that stays in the drawer is not reported twice."""
    out = []
    for k, text in attrs.items():
        if not (k.startswith("android.text_") and ("tplink" in k.lower() or "tapo" in k.lower())):
            continue
        prefix = k[len("android.text_"):]
        title = str(attrs.get("android.title_%s" % prefix, ""))
        post_time = attrs.get("%s_post_time" % prefix, 0)
        if post_time and post_time <= seen.get(prefix, 0):
            continue
        if post_time:
            seen[prefix] = post_time
        out.append(("%s %s" % (title, text)).lower())
    return out


def last_notification_text(new_state: Dict[str, Any]) -> Optional[str]:
    """The text of the phone's last notification when it is a Tapo / motion alert, else None."""
    attrs = new_state.get("attributes") or {}
    package = str(attrs.get("package", "")).lower()
    title = str(attrs.get("title", "")).lower()
    message = str(attrs.get("message", "")).lower()
    full = ("%s %s %s" % (new_state.get("state", ""), title, message)).lower()
    is_tapo = "tplink" in package or "tapo" in package or "tapo" in full
    is_motion = any(w in full for w in ("motion", "movement", "person", "pet", "vehicle", "detected"))
    return full if (is_tapo or is_motion) else None


# ------------------------------------------------------------------ SD-card clips
def clip_dir_name(cam_name: str) -> str:
    return cam_name.replace(" ", "_").replace("/", "_").lower()


def difference_pct(a, b, threshold: int = 30) -> float:
    """Percent of pixels whose grey level differs by more than `threshold` between two same-size L images."""
    from PIL import ImageChops
    hist = ImageChops.difference(a, b).histogram()
    total = sum(hist)
    return sum(hist[threshold + 1:]) * 100.0 / total if total else 0.0


def evaluate_motion(frames: List[Dict[str, Any]]) -> Tuple[bool, float, float]:
    """(has_motion, largest step %, first-to-last %) over a clip's frames."""
    if len(frames) < 2:
        return False, 0.0, 0.0
    steps = [difference_pct(frames[i]["gray"], frames[i + 1]["gray"]) for i in range(len(frames) - 1)]
    span = difference_pct(frames[0]["gray"], frames[-1]["gray"])
    biggest = max(steps)
    return biggest >= MIN_STEP_PCT or span >= MIN_SPAN_PCT, biggest, span


class TapoClips:
    def __init__(self, cfg: SentryConfig, dirs: Dict[str, str], tz, runner=subprocess.run, opener=urllib.request.urlopen):
        self.cfg = cfg
        self.dirs = dirs
        self.tz = tz
        self.run = runner
        self.open = opener

    async def latest_recording_url(self, entry_id: str, cam_name: str) -> Optional[str]:
        """Ask Home Assistant's media source for today's recordings and resolve the newest clip's URL."""
        import websockets
        date_str = datetime.now(self.tz).strftime("%Y%m%d")
        try:
            async with websockets.connect(ws_url(self.cfg.ha_url), max_size=20_000_000) as ws:
                await ws.recv()
                await ws.send(json.dumps({"type": "auth", "access_token": self.cfg.ha_token}))
                if json.loads(await ws.recv()).get("type") != "auth_ok":
                    logger.error("Home Assistant refused the token during the clip fetch")
                    return None
                content = "media-source://tapo_control/tapo_control/?entry=%s&title=%s&date=%s" % (entry_id, date_str, date_str)
                await ws.send(json.dumps({"id": 10, "type": "media_source/browse_media", "media_content_id": content}))
                children = (json.loads(await ws.recv()).get("result") or {}).get("children") or []
                if not children:
                    logger.info("No recordings found for %s on %s.", cam_name, date_str)
                    return None
                newest = children[-1]
                logger.info("Found latest recording on %s: %s", cam_name, newest.get("title", "clip"))
                await ws.send(json.dumps({"id": 11, "type": "media_source/resolve_media", "media_content_id": newest.get("media_content_id")}))
                return (json.loads(await ws.recv()).get("result") or {}).get("url")
        except Exception as e:
            logger.error("Error fetching recording URL for %s: %s", cam_name, e)
        return None

    def enforce_quota(self, cam_dir: str) -> None:
        """Newest-first FIFO: at most max_clips_per_camera clips and max_bytes_per_camera bytes per camera."""
        if not os.path.isdir(cam_dir):
            return
        clips, total = [], 0
        for f in os.listdir(cam_dir):
            p = os.path.join(cam_dir, f)
            if os.path.isfile(p) and f.endswith(".mp4"):
                try:
                    st = os.stat(p)
                    clips.append((p, st.st_mtime, st.st_size))
                    total += st.st_size
                except OSError:
                    pass
        clips.sort(key=lambda c: c[1])
        while clips and (len(clips) > self.cfg.max_clips_per_camera or total > self.cfg.max_bytes_per_camera):
            path, _, size = clips.pop(0)
            try:
                os.remove(path)
                total -= size
                logger.info("[FIFO] Pruned old footage: %s (%.1f MB)", os.path.basename(path), size / (1024 * 1024))
            except OSError as e:
                logger.warning("Failed to delete %s: %s", path, e)

    def download(self, url_path: str, cam_name: str) -> Optional[str]:
        cam_dir = os.path.join(self.dirs["footage"], clip_dir_name(cam_name))
        os.makedirs(cam_dir, exist_ok=True)
        out = os.path.join(cam_dir, "%s_%s.mp4" % (clip_dir_name(cam_name), datetime.now(self.tz).strftime("%Y%m%d_%H%M%S")))
        full = "%s%s" % (self.cfg.ha_url, url_path) if url_path.startswith("/") else url_path
        try:
            with self.open(full, timeout=60) as r, open(out, "wb") as f:
                shutil.copyfileobj(r, f, 65536)
            logger.info("Downloaded footage clip: %s (%.2f MB)", os.path.basename(out), os.path.getsize(out) / (1024 * 1024))
            self.enforce_quota(cam_dir)
            return out
        except Exception as e:
            logger.error("Failed to download footage clip from %s: %s", full, e)
            try:
                os.remove(out)
            except OSError:
                pass
        return None

    def duration(self, path: str) -> float:
        try:
            r = self.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path],
                         capture_output=True, text=True, timeout=30)
            return float(r.stdout.strip())
        except Exception:
            return 15.0

    def frames(self, path: str, count: int = 5) -> List[Dict[str, Any]]:
        """`count` frames evenly spaced from 15 % to 90 % of the clip: [{timestamp, bytes, gray, index}]."""
        from PIL import Image
        length = self.duration(path)
        stamps = [length * (0.15 + (0.75 / (count - 1)) * i) for i in range(count)]
        out = []
        tmp = self.dirs["tmp"]
        os.makedirs(tmp, exist_ok=True)
        for idx, ts in enumerate(stamps):
            target = os.path.join(tmp, "frame_extract_%d.jpg" % idx)
            self.run(["ffmpeg", "-y", "-ss", "%.2f" % ts, "-i", path, "-vframes", "1", "-q:v", "2", target],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
            if os.path.exists(target):
                with open(target, "rb") as f:
                    raw = f.read()
                try:
                    out.append({"timestamp": ts, "bytes": raw, "index": idx,
                                "gray": Image.open(io.BytesIO(raw)).convert("L").resize((320, 180))})
                except Exception:
                    pass
                try:
                    os.remove(target)
                except OSError:
                    pass
        return out

    def sync(self, sentry: Any, cam: Camera) -> None:
        """After an alert: newest clip -> five frames -> motion gate -> the vision model on each -> a sighting needs >= 2 frames.
        `sentry` provides analyze(), identify_person/pet(), register_animal() and snapshot_fallback()."""
        name = cam.name
        try:
            url = asyncio.run(self.latest_recording_url(cam.tapo_entry_id, name))
            if not url:
                logger.warning("Could not resolve a recording clip for %s. Using a snapshot instead.", name)
                return sentry.snapshot_fallback(cam)
            clip = self.download(url, name)
            if not clip:
                return
            frames = self.frames(clip)
            if len(frames) < 2:
                logger.warning("Too few frames from %s. Using a snapshot instead.", clip)
                return sentry.snapshot_fallback(cam)
            has_motion, step, span = evaluate_motion(frames)
            logger.info("[MotionGate] %s: max step %.2f%%, span %.2f%%", name, step, span)
            if not has_motion:
                logger.info("[MotionGate] no physical movement across the frames: shadows or equipment. Rejected.")
                return
            people, pets, wild = [], [], []
            for fr in frames:
                v = sentry.analyze(fr["bytes"], name)
                if v and v.get("deferred"):
                    break                  # vision is lent out: this one frame is queued, the rest of the clip is not worth the queue
                if not v or not v.get("detected"):
                    continue
                subj = str(v.get("subject_type", "")).lower()
                logger.info("Sighting at t=%.1fs: %s (%s)", fr["timestamp"], subj, v.get("summary", ""))
                if subj == "person" or v.get("person_detected"):
                    people.append((fr, v))
                elif subj == "pet" or v.get("pet_detected"):
                    pets.append((fr, v))
                elif subj == "wildlife" or (v.get("wildlife_detected") and v.get("species") not in ("none", None)):
                    wild.append((fr, v))
            clip_name = os.path.basename(clip)

            def note(kind: str, hits) -> str:
                return "Active %s movement verified across %d frames (t=%.1fs - %.1fs, motion delta: %.1f%%)" % (
                    kind, len(hits), hits[0][0]["timestamp"], hits[-1][0]["timestamp"], step)
            handled = False
            if len(people) >= 2:
                fr, v = people[len(people) // 2]
                sentry.identify_person(v, fr["bytes"], name, clip_name, note("person", people))
                handled = True
            if len(pets) >= 2:
                fr, v = pets[len(pets) // 2]
                sentry.identify_pet(v, fr["bytes"], name, clip_name, note("pet", pets))
                handled = True
            if handled:
                return
            if len(wild) >= 2:
                fr, v = wild[len(wild) // 2]
                sentry.register_animal(v, fr["bytes"], name, clip_name, note("wildlife", wild))
                return
            logger.info("The frames were read: the motion was environmental (wind, branches, light) or brief. No persistent subject.")
        except Exception as e:
            logger.error("Error in footage sync for %s: %s", name, e, exc_info=True)
