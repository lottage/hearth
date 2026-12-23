"""The vision model: one frame in, one JSON verdict out (person / pet / wildlife / none), and the optional hand-off to StoneSage's vision
queue while the vision engine is lent out. The model sits behind an OpenAI-compatible /v1/chat/completions endpoint (llama.cpp's
server, the Lodestone gateway, LM Studio ...) that accepts images."""

import base64
import io
import json
import logging
import time
from typing import Any, Dict, Optional, Tuple

from .config import SentryConfig, chat_url
from .net import Http, NetError

logger = logging.getLogger("hearth.sentry")


def build_prompt(cam_name: str) -> str:
    return (
        f"You are a strict security, resident, and wildlife perception analyzer for camera '{cam_name}'.\n"
        "CRITICAL RULES:\n"
        "1. Never mistake inanimate yard equipment, carts, tools, rakes, shovels, or shadows for living beings.\n"
        "2. Classify any living subject into:\n"
        "   - 'person': adult male, adult female, child\n"
        "   - 'pet': domestic cat or dog (NOTE: pets NEVER wear clothes)\n"
        "   - 'wildlife': wild animal (deer, fox, rabbit, squirrel, bird, etc.)\n"
        "   - 'none': empty scene / inanimate yard equipment only\n"
        "3. For people, look specifically at their legs: distinguish SHORTS from PANTS/JEANS by checking if knees and calves are bare.\n\n"
        "Return valid raw JSON:\n"
        "{\n"
        '  "detected": true/false,\n'
        '  "subject_type": "person" / "pet" / "wildlife" / "none",\n'
        '  "person_details": {\n'
        '    "gender_presentation": "male" / "female" / "unknown",\n'
        '    "hair": "short dark / brunette curly / etc.",\n'
        '    "upper_clothing": "hoodie / shirt / jacket / etc.",\n'
        '    "lower_clothing": "shorts / pants / jeans / etc.",\n'
        '    "legs_bare": true/false,\n'
        '    "footwear": "barefoot / shoes / boots"\n'
        '  },\n'
        '  "animal_details": {\n'
        '    "species": "cat" / "dog" / "deer" / "fox" / "etc",\n'
        '    "breed_or_type": "dachshund" / "domestic shorthair" / "none",\n'
        '    "coat_color_pattern": "tuxedo black and white / black with tan points / etc."\n'
        '  },\n'
        '  "behavior": "walking / standing / running / resting",\n'
        '  "security_anomaly": "none" or description,\n'
        '  "summary": "1 objective sentence description"\n'
        "}\n"
        "Output ONLY valid raw JSON."
    )


def prepare_frame(img_bytes: bytes, longest: int = 448) -> Tuple[bytes, str]:
    """Shrink a frame (multiples of 28 px, the vision model's patch size) and return (jpeg, base64). Resize before vision: a full camera
    frame costs seconds and memory for no gain in what the model can tell."""
    from PIL import Image
    raw = Image.open(io.BytesIO(img_bytes))
    w, h = raw.size
    scale = min(longest / max(w, h), 1.0)
    nw = max(28, (int(w * scale) // 28) * 28)
    nh = max(28, (int(h * scale) // 28) * 28)
    buf = io.BytesIO()
    raw.convert("RGB").resize((nw, nh), Image.Resampling.LANCZOS).save(buf, format="JPEG", quality=80)
    jpeg = buf.getvalue()
    return jpeg, base64.b64encode(jpeg).decode("utf-8")


def parse_vision_text(raw: str) -> Dict[str, Any]:
    """The model's JSON answer -> the dict the rest of the sentry works with (detection flags and species normalised)."""
    clean = raw.strip()
    if "```json" in clean:
        clean = clean.split("```json")[1].split("```")[0].strip()
    elif "```" in clean:
        clean = clean.split("```")[1].split("```")[0].strip()
    parsed = json.loads(clean)
    subj = str(parsed.get("subject_type", "none")).lower()
    anim = parsed.get("animal_details") or {}
    parsed["wildlife_detected"] = subj == "wildlife"
    parsed["person_detected"] = subj == "person"
    parsed["pet_detected"] = subj == "pet"
    if subj == "wildlife":
        parsed["species"] = anim.get("species", "animal").lower()
    elif subj == "pet":
        parsed["species"] = anim.get("species", "pet").lower()
    else:
        parsed["species"] = "none"
    parsed["anatomy_traits"] = f"{anim.get('breed_or_type', '')} {anim.get('coat_color_pattern', '')}".strip()
    return parsed


class Vision:
    def __init__(self, cfg: SentryConfig, http: Optional[Http] = None, clock=time.time):
        self.cfg = cfg
        self.http = http or Http()
        self.clock = clock

    def analyze(self, img_bytes: bytes, cam_name: str, defer: bool = True) -> Optional[Dict[str, Any]]:
        """The verdict for one frame, or None. If the model cannot be reached and StoneSage's queue is configured, the frame is handed over
        and {"detected": False, "deferred": True} comes back; the result arrives later (collect_late). defer=False: never (follow-up burst
        shots are not worth reading late)."""
        try:
            small_jpeg, b64 = prepare_frame(img_bytes)
        except Exception as e:
            logger.error("Failed to prepare image for vision: %s", e)
            return None
        prompt = build_prompt(cam_name)
        payload = {"model": self.cfg.vision_model, "max_tokens": self.cfg.vision_max_tokens, "temperature": 0.1,
                   "messages": [{"role": "user", "content": [
                       {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                       {"type": "text", "text": prompt}]}]}
        headers = {"Authorization": "Bearer %s" % self.cfg.vision_api_key} if self.cfg.vision_api_key else {}
        unreachable = None
        try:
            resp = self.http.post_json(chat_url(self.cfg.vision_url), payload, headers, self.cfg.vision_timeout_s)
            if resp.status == 200:
                return parse_vision_text(resp.json()["choices"][0]["message"]["content"])
            unreachable = "HTTP %d" % resp.status
        except NetError as e:                                   # refused, timed out, reset: the engine is not there
            unreachable = str(e).split(":")[0]
        except Exception as e:
            logger.warning("Vision inference error or JSON parse failure: %s", e)
            return None
        if defer and self.hand_to_queue(small_jpeg, cam_name, prompt, payload["max_tokens"]):
            return {"detected": False, "deferred": True}
        logger.warning("Vision inference error or JSON parse failure: vision unreachable (%s)", unreachable)
        return None

    # -- vision lent out: StoneSage keeps the frame, the result comes back later
    def _queue_headers(self) -> Optional[Dict[str, str]]:
        if not self.cfg.queue_url or not self.cfg.queue_key:
            return None
        return {"Authorization": "Bearer %s" % self.cfg.queue_key}

    def hand_to_queue(self, jpeg: bytes, cam_name: str, prompt: str, max_tokens: int) -> bool:
        headers = self._queue_headers()
        if not headers:
            return False
        try:
            r = self.http.post_json("%s/api/vision-queue/frame" % self.cfg.queue_url, {
                "camera": cam_name, "prompt": prompt, "max_tokens": max_tokens, "at": self.clock(),
                "frame_b64": base64.b64encode(jpeg).decode("ascii")}, headers, 8.0)
            ok = r.status == 200 and bool(r.json().get("ok"))
        except Exception:
            ok = False
        if ok:
            logger.info("[%s] vision is not available (lent out?): frame handed to StoneSage's queue", cam_name)
        return ok

    def late_results(self):
        """The frames StoneSage has read since: [(row, parsed or None)]. Call ack() with the ids afterwards."""
        headers = self._queue_headers()
        if not headers:
            return []
        try:
            r = self.http.get("%s/api/vision-queue/results?limit=10" % self.cfg.queue_url, headers, 8.0)
            rows = (r.json().get("results") or []) if r.status == 200 else []
        except Exception:
            return []
        out = []
        for row in rows:
            try:
                out.append((row, parse_vision_text(row.get("text") or "")))
            except Exception as e:
                logger.warning("Late vision result %s could not be used: %s", row.get("id"), e)
                out.append((row, None))
        return out

    def ack(self, ids) -> None:
        headers = self._queue_headers()
        if headers and ids:
            try:
                self.http.post_json("%s/api/vision-queue/ack" % self.cfg.queue_url, {"ids": list(ids)}, headers, 8.0)
            except Exception:
                pass
