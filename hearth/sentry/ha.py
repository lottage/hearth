"""Home Assistant for the sentry: camera snapshots (`/api/camera_proxy/<entity>`, the same for every brand), entity states, the
list of loaded integrations, and the state-change event stream that the motion / trigger entities arrive on."""

import asyncio
import json
from typing import Any, Callable, Dict, List, Optional, Set

from .net import Http, NetError


def ws_url(url: str) -> str:
    return url.rstrip("/").replace("http://", "ws://", 1).replace("https://", "wss://", 1) + "/api/websocket"


class HomeAssistant:
    def __init__(self, url: str, token: str, http: Optional[Http] = None):
        self.url = url.rstrip("/")
        self.token = token
        self.http = http or Http()

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": "Bearer %s" % self.token}

    def get_state(self, entity_id: str, timeout: float = 3.0) -> Optional[Dict[str, Any]]:
        try:
            r = self.http.get("%s/api/states/%s" % (self.url, entity_id), self._headers(), timeout)
            return r.json() if r.status == 200 else None
        except (NetError, ValueError):
            return None

    def all_states(self, timeout: float = 10.0) -> Optional[List[Dict[str, Any]]]:
        try:
            r = self.http.get("%s/api/states" % self.url, self._headers(), timeout)
            return r.json() if r.status == 200 else None
        except (NetError, ValueError):
            return None

    def components(self) -> Optional[Set[str]]:
        """The integrations Home Assistant has loaded (/api/config). None when it could not be read: 'unknown' is not 'absent'."""
        try:
            r = self.http.get("%s/api/config" % self.url, self._headers(), 8.0)
            if r.status != 200:
                return None
            return {str(c).split(".")[0] for c in r.json().get("components") or []}
        except (NetError, ValueError):
            return None

    def camera_snapshot(self, entity_id: str, timeout: float = 5.0) -> Optional[bytes]:
        """A still from the camera entity. NetError propagates (the caller backs off); a small or failed answer is None."""
        r = self.http.get("%s/api/camera_proxy/%s" % (self.url, entity_id), self._headers(), timeout)
        return r.content if r.status == 200 and len(r.content) > 1000 else None

    def set_state(self, entity_id: str, state: str, attributes: Dict[str, Any]) -> bool:
        try:
            r = self.http.post_json("%s/api/states/%s" % (self.url, entity_id), {"state": state, "attributes": attributes},
                                    self._headers(), 3.0)
            return r.status in (200, 201)
        except NetError:
            return False

    def camera_entities(self) -> List[Dict[str, Any]]:
        """Every camera.* entity (for --discover): id, friendly name, state."""
        out = []
        for s in self.all_states() or []:
            eid = str(s.get("entity_id", ""))
            if eid.startswith("camera."):
                out.append({"id": eid, "name": (s.get("attributes") or {}).get("friendly_name") or eid, "state": s.get("state")})
        return sorted(out, key=lambda c: c["id"])

    def sensor_candidates(self) -> List[str]:
        """binary_sensor / event / sensor entities that look like camera motion or battery readings (for --discover)."""
        words = ("motion", "person", "pet", "animal", "vehicle", "package", "detect", "doorbell", "battery")
        out = []
        for s in self.all_states() or []:
            eid = str(s.get("entity_id", ""))
            if eid.split(".")[0] in ("binary_sensor", "event", "sensor") and any(w in eid for w in words):
                out.append(eid)
        return sorted(out)


async def listen_state_changes(url: str, token: str, on_change: Callable[[str, Optional[dict], Optional[dict]], None],
                               running: Callable[[], bool], log: Callable[[str], None] = lambda m: None) -> None:
    """Subscribe to Home Assistant's state_changed events and call on_change(entity_id, old_state, new_state) for each. Returns when the
    socket drops (the caller reconnects) or running() turns false."""
    import websockets
    async with websockets.connect(ws_url(url), max_size=20_000_000) as ws:
        await ws.recv()
        await ws.send(json.dumps({"type": "auth", "access_token": token}))
        if json.loads(await ws.recv()).get("type") != "auth_ok":
            log("Home Assistant refused the token for the event stream")
            return
        await ws.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}))
        await ws.recv()
        log("subscribed to Home Assistant's event stream")
        while running():
            try:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=30))
            except asyncio.TimeoutError:
                continue                                  # nothing happened for a while: look at running() again
            if msg.get("type") == "event":
                data = (msg.get("event") or {}).get("data") or {}
                try:
                    on_change(str(data.get("entity_id", "")), data.get("old_state"), data.get("new_state"))
                except Exception as e:                    # a bad handler must not drop the stream
                    log("handler error: %s" % e)
