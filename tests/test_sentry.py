"""The wildlife & presence sentry (hearth.sentry): config, the camera list from config only, power rules, optional Tapo extras, optional
homelab services off by default, neutral defaults, profiles that start empty, and the homelab entry point reproducing the old daemon.

No LAN: every network call goes through a fake `Http`. The "legacy" tests replay inputs through the new package and compare with what the
old single-file daemon did on the same inputs (tests/fixtures/sentry_legacy_golden.json, recorded from it with placeholder names; the old
code's household rules are expressed as `match` rules in tests/fixtures/sentry_homelab_entities.json).
"""

import ast
import base64
import contextlib
import io
import json
import os
import random
import runpy
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "StoneSage", "backend"))

from PIL import Image, ImageDraw  # noqa: E402

from hearth.sentry import config as cfgmod  # noqa: E402
from hearth.sentry import daemon, profiles, render, tapo  # noqa: E402
from hearth.sentry.__main__ import main as sentry_main  # noqa: E402
from hearth.sentry.config import ConfigError, load_config  # noqa: E402
from hearth.sentry.net import Http, NetError, Response  # noqa: E402

FIX = os.path.join(ROOT, "tests", "fixtures")
WRAPPER = os.path.join(ROOT, "deploy", "cluster-bridge", "wildlife_sentry_daemon.py")
TOKEN = "test-token"
T0 = 1_800_000_000.0


def fixture(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return json.load(f)


def jpeg(seed=1):
    rnd = random.Random(seed)
    img = Image.frombytes("RGB", (96, 64), bytes(rnd.randrange(256) for _ in range(96 * 64 * 3)))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


class FakeHttp(Http):
    """Answers like a small Home Assistant + vision server and records every call; anything unexpected is a 404."""

    def __init__(self, vision=None, components=("homeassistant", "camera"), states=None, snapshot=None, vision_down=False):
        self.calls = []
        self.vision = vision
        self.components = list(components)
        self.states = dict(states or {})
        self.snapshot = snapshot if snapshot is not None else jpeg()
        self.vision_down = vision_down
        self.snapshot_down = False

    def request(self, method, url, headers=None, body=None, timeout=5.0):
        self.calls.append((method, url, json.loads(body) if body else None))
        if "/api/camera_proxy/" in url:
            if self.snapshot_down:
                raise NetError("timeout")
            return Response(200, self.snapshot)
        if url.endswith("/api/config"):
            return Response(200, json.dumps({"components": self.components}).encode())
        if "/api/states/" in url and method == "GET":
            eid = url.rsplit("/api/states/", 1)[1]
            return Response(200, json.dumps(self.states[eid]).encode()) if eid in self.states else Response(404)
        if "/api/states/" in url and method == "POST":
            return Response(200, b"{}")
        if url.endswith("/api/vision-queue/frame"):
            return Response(200, b'{"ok": true}')
        if url.endswith("/embeddings"):
            return Response(200, json.dumps({"data": [{"embedding": [0.1, 0.2]}]}).encode())
        if "/collections/" in url:
            return Response(200, b"{}")
        if url.endswith("/chat/completions") and ":8004" in url:
            if self.vision_down:
                raise NetError("refused")
            return Response(200, json.dumps({"choices": [{"message": {"content": json.dumps(self.vision)}}]}).encode())
        return Response(404)

    def urls(self, method=None):
        return [u for m, u, _b in self.calls if method in (None, m)]


class FakeRedis:
    def __init__(self):
        self.keys = {}

    def set(self, key, value, ex=None):
        self.keys[key] = value

    def sadd(self, key, value):
        self.keys.setdefault(key, set()).add(value)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def make_cfg(tmp, cameras=None, env=None, **sections):
    data = dict(sections)
    data["cameras"] = cameras if cameras is not None else []
    e = {"HASS_TOKEN": TOKEN, "SENTRY_DATA_DIR": tmp}
    e.update(env or {})
    return load_config(data=data, env=e)


VISION_DEER = {"detected": True, "subject_type": "wildlife", "animal_details": {"species": "Deer", "breed_or_type": "whitetail",
               "coat_color_pattern": "tan"}, "behavior": "grazing", "summary": "A deer grazes on the lawn."}
VISION_PERSON = {"detected": True, "subject_type": "person", "person_details": {"gender_presentation": "unknown", "hair": "grey",
                 "upper_clothing": "coat", "lower_clothing": "jeans", "legs_bare": False, "footwear": "boots"},
                 "behavior": "walking", "summary": "A person walks up the path."}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sentry-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)


# ------------------------------------------------------------------------------------------------ config
class ConfigTests(Base):
    def test_cameras_come_from_config_only(self):
        c = make_cfg(self.tmp)
        self.assertEqual(c.cameras, ())
        self.assertTrue(any("no cameras" in w for w in c.warnings))
        c = make_cfg(self.tmp, [{"id": "camera.porch", "name": "Porch", "power": "mains"}])
        self.assertEqual([x.id for x in c.cameras], ["camera.porch"])
        self.assertIs(c.camera("camera.porch"), c.cameras[0])
        self.assertIsNone(c.camera("camera.elsewhere"))

    def test_neutral_defaults(self):
        c = make_cfg(self.tmp)
        self.assertEqual(c.ha_url, "http://homeassistant.local:8123")
        self.assertEqual(c.vision_url, "http://127.0.0.1:8004/v1")
        self.assertEqual(cfgmod.chat_url(c.vision_url), "http://127.0.0.1:8004/v1/chat/completions")
        self.assertEqual(c.timezone, "UTC")
        for off in (c.coordinator_url, c.qdrant_url, c.embedder_url, c.valkey_host, c.assembly_url, c.queue_url, c.queue_key):
            self.assertEqual(off, "")
        self.assertFalse(c.obsidian_dossiers)
        self.assertEqual((c.tapo_clips, c.tapo_push), ("auto", "auto"))
        self.assertEqual((c.tapo_active_notifications, c.tapo_last_notification), ("", ""))
        self.assertIsNone(c.solar_poll_min_percent)
        everything = json.dumps(cfgmod.SentryConfig.__dataclass_fields__.keys().__repr__()) + repr(c)
        for word in ("192.168", "America/" + "New_York"):
            self.assertNotIn(word, everything)

    def test_environment_beats_file_and_token_only_from_environment(self):
        c = make_cfg(self.tmp, homeassistant={"url": "http://file.example:8123"}, env={"HASS_URL": "http://env.example:8123/"})
        self.assertEqual(c.ha_url, "http://env.example:8123")
        c = make_cfg(self.tmp, homeassistant={"url": "http://file.example:8123"})
        self.assertEqual(c.ha_url, "http://file.example:8123")
        self.assertEqual(c.ha_token, TOKEN)
        with self.assertRaises(ConfigError) as ctx:
            load_config(data={"homeassistant": {"token": "secret"}}, env={})
        self.assertIn("HASS_TOKEN", str(ctx.exception))

    def test_file_forms_and_discovery(self):
        path = os.path.join(self.tmp, "sentry.json")
        body = {"cameras": [{"id": "camera.a", "power": "mains"}]}
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"sentry": body, "other": 1}, f)
        self.assertEqual([c.id for c in load_config(path, env={"HASS_TOKEN": "t"}).cameras], ["camera.a"])
        with open(path, "w", encoding="utf-8-sig") as f:
            json.dump(body, f)
        self.assertEqual([c.id for c in load_config(None, env={"SENTRY_CONFIG": path}).cameras], ["camera.a"])
        with self.assertRaises(ConfigError):
            load_config(os.path.join(self.tmp, "missing.json"), env={})
        with open(path, "w") as f:
            f.write("{nope")
        with self.assertRaises(ConfigError):
            load_config(path, env={})

    def test_every_problem_is_reported_at_once(self):
        bad = [{"id": "front"}, {"id": "camera.a", "power": "diesel"}, {"id": "camera.a"}, {"id": "camera.b", "triggers": ["nonsense"]},
               {"id": "camera.c", "poll_interval_s": "fast"}, "text"]
        with self.assertRaises(ConfigError) as ctx:
            load_config(data={"cameras": bad}, env={})
        text = " | ".join(ctx.exception.problems)
        for needle in ("front", "power", "listed twice", "triggers", "poll_interval_s", "must be an object"):
            self.assertIn(needle, text)

    def test_unknown_keys_and_unwakeable_cameras_warn(self):
        c = make_cfg(self.tmp, [{"id": "camera.cave", "power": "battery", "colour": "red"}], frobnicate=1)
        text = " ".join(c.warnings)
        self.assertIn("colour", text)
        self.assertIn("frobnicate", text)
        self.assertIn("never be looked at", text)           # a battery camera with no triggers
        quiet = make_cfg(self.tmp, [{"id": "camera.cave", "power": "battery", "triggers": ["binary_sensor.cave_motion"]},
                                    {"id": "camera.porch", "power": "mains"}])
        self.assertEqual(quiet.warnings, ())

    def test_an_unspecified_power_type_is_the_safe_one(self):
        c = make_cfg(self.tmp, [{"id": "camera.mystery"}])
        self.assertEqual(c.cameras[0].power, "battery")
        self.assertIsNone(cfgmod.periodic_interval(c.cameras[0], 100, 10))

    def test_triggers_may_be_ids_or_objects_with_labels(self):
        c = make_cfg(self.tmp, [{"id": "camera.a", "power": "mains", "triggers": [
            "binary_sensor.a_motion", {"entity": "event.a_detection", "label": "A (pet)"}]}])
        t = c.cameras[0].triggers
        self.assertEqual([(x.entity, x.label) for x in t], [("binary_sensor.a_motion", ""), ("event.a_detection", "A (pet)")])

    def test_example_config_is_valid_and_all_defaults(self):
        c = load_config(data=render.example_config(), env={"HASS_TOKEN": "t"})
        self.assertEqual(c.warnings, ())
        self.assertEqual([x.power for x in c.cameras], ["mains", "battery", "solar"])


# ------------------------------------------------------------------------------------------------ power rules
class PowerTests(Base):
    def cam(self, power, **kw):
        return make_cfg(self.tmp, [dict(id="camera.x", power=power, **kw)]).cameras[0]

    def test_wake_limits_by_power_type(self):
        mains, battery, solar = self.cam("mains"), self.cam("battery"), self.cam("solar")
        self.assertEqual((mains.poll_interval_s, mains.trigger_debounce_s), (120.0, 30.0))
        self.assertEqual((battery.poll_interval_s, battery.trigger_debounce_s), (None, 180.0))      # >= 3 minutes between wakes
        self.assertEqual((solar.poll_interval_s, solar.trigger_debounce_s), (300.0, 180.0))
        self.assertEqual(self.cam("battery", trigger_debounce_s=45).trigger_debounce_s, 45.0)       # a house may choose

    def test_battery_cameras_are_never_polled_on_a_timer(self):
        c = self.cam("battery", poll_interval_s=60)
        for level in (None, 3, 50, 100):
            self.assertIsNone(cfgmod.periodic_interval(c, level, 20))

    def test_mains_cameras_follow_their_timer(self):
        self.assertEqual(cfgmod.periodic_interval(self.cam("mains", poll_interval_s=90), None, None), 90.0)
        self.assertEqual(cfgmod.periodic_interval(self.cam("mains"), None, None), 120.0)

    def test_solar_timer_is_off_until_a_threshold_is_set(self):
        c = self.cam("solar", poll_interval_s=300)
        self.assertIsNone(cfgmod.periodic_interval(c, 100, None))
        self.assertEqual(cfgmod.periodic_interval(c, 80, 60), 300.0)
        self.assertEqual(cfgmod.periodic_interval(c, 60, 60), 300.0)
        self.assertIsNone(cfgmod.periodic_interval(c, 59, 60))
        self.assertIsNone(cfgmod.periodic_interval(c, None, 60))       # charge unknown: do not wake it
        with self.assertRaises(ConfigError):
            make_cfg(self.tmp, wake={"solar_poll_min_percent": 150})

    def test_bursts_skip_a_low_battery(self):
        b, m = self.cam("battery"), self.cam("mains")
        self.assertTrue(cfgmod.burst_allowed(b, None))
        self.assertTrue(cfgmod.burst_allowed(b, 15))
        self.assertFalse(cfgmod.burst_allowed(b, 14))
        self.assertTrue(cfgmod.burst_allowed(m, 1))
        self.assertFalse(cfgmod.burst_allowed(self.cam("mains", burst_shots=0), None))
        self.assertFalse(cfgmod.burst_allowed(self.cam("mains", wildlife=False), None))

    def test_the_sentry_reads_the_battery_only_for_solar_timers_and_caches_it(self):
        http = FakeHttp(states={"sensor.sun_battery": {"state": "72"}})
        cfg = make_cfg(self.tmp, [{"id": "camera.sun", "power": "solar", "battery_sensor": "sensor.sun_battery"},
                                  {"id": "camera.bat", "power": "battery", "battery_sensor": "sensor.bat_battery"}],
                       wake={"solar_poll_min_percent": 50})
        clock = Clock()
        s = daemon.Sentry(cfg, http=http, clock=clock)
        self.assertEqual(s.interval_for(cfg.cameras[0]), 300.0)
        self.assertIsNone(s.interval_for(cfg.cameras[1]))
        s.interval_for(cfg.cameras[0])
        self.assertEqual(sum(1 for u in http.urls("GET") if "sun_battery" in u), 1)        # cached
        self.assertFalse(any("bat_battery" in u for u in http.urls()))                      # a battery camera's sensor is not polled for a timer
        clock.t += 700
        s.interval_for(cfg.cameras[0])
        self.assertEqual(sum(1 for u in http.urls("GET") if "sun_battery" in u), 2)


# ------------------------------------------------------------------------------------------------ Tapo extras
class TapoTests(Base):
    def cfg(self, **kw):
        cams = kw.pop("cameras", [{"id": "camera.tapo1", "power": "battery", "tapo_entry_id": "ENTRY", "keywords": ["garden"]}])
        return make_cfg(self.tmp, cams, **kw)

    def ha(self, components):
        return daemon.HomeAssistant("http://ha.example:8123", TOKEN, FakeHttp(components=components))

    both = {"tapo": {"push": {"active_notifications_entity": "sensor.phone_active", "last_notification_entity": "sensor.phone_last"}}}

    def test_off_without_the_tapo_integration(self):
        f = tapo.detect(self.cfg(**self.both), self.ha(["homeassistant", "camera", "generic"]))
        self.assertFalse(f.clips or f.push)
        self.assertTrue(any("tapo_control" in r for r in f.reasons))

    def test_other_brands_get_no_tapo_noise(self):
        cfg = self.cfg(cameras=[{"id": "camera.cam1", "power": "mains"}])
        f = tapo.detect(cfg, self.ha(["homeassistant", "camera"]))
        self.assertEqual((f.clips, f.push, f.reasons), (False, False, []))

    def test_on_when_present_and_asked_for(self):
        ha = self.ha(["homeassistant", "tapo_control"])
        f = tapo.detect(self.cfg(**self.both), ha, which=lambda n: "/usr/bin/" + n)
        self.assertTrue(f.clips and f.push)
        self.assertEqual(f.reasons, [])

    def test_clips_need_ffmpeg_and_an_entry_id(self):
        ha = self.ha(["tapo_control"])
        f = tapo.detect(self.cfg(), ha, which=lambda n: None)
        self.assertFalse(f.clips)
        self.assertTrue(any("ffmpeg" in r for r in f.reasons))
        f = tapo.detect(self.cfg(cameras=[{"id": "camera.t", "power": "battery"}]), ha, which=lambda n: "x")
        self.assertFalse(f.clips)

    def test_push_needs_phone_entities(self):
        f = tapo.detect(self.cfg(), self.ha(["tapo_control"]), which=lambda n: "x")
        self.assertFalse(f.push)
        self.assertTrue(f.clips)

    def test_each_extra_can_be_switched_off(self):
        ha = self.ha(["tapo_control"])
        f = tapo.detect(self.cfg(features={"tapo_clips": False}, **self.both), ha, which=lambda n: "x")
        self.assertEqual((f.clips, f.push), (False, True))
        f = tapo.detect(self.cfg(features={"tapo_push": False}, **self.both), ha, which=lambda n: "x")
        self.assertEqual((f.clips, f.push), (True, False))
        f = tapo.detect(self.cfg(features={"tapo_push": False, "tapo_clips": False}, **self.both), None)
        self.assertEqual((f.clips, f.push, f.reasons), (False, False, []))

    def test_unreadable_home_assistant_means_off(self):
        class Down(FakeHttp):
            def request(self, *a, **k):
                raise NetError("down")
        ha = daemon.HomeAssistant("http://ha.example:8123", TOKEN, Down())
        f = tapo.detect(self.cfg(**self.both), ha)
        self.assertFalse(f.clips or f.push)
        self.assertTrue(f.reasons)
        self.assertEqual(tapo.detect(self.cfg(**self.both), None).clips, False)

    def test_a_sentry_without_tapo_ignores_phone_notifications(self):
        http = FakeHttp(components=["homeassistant"])
        cfg = self.cfg(**self.both)
        s = daemon.Sentry(cfg, http=http, clock=Clock())
        s.setup()
        self.assertFalse(s.features.push)
        self.assertIsNone(s.clips)
        before = len(http.calls)
        with mock.patch.object(daemon.threading, "Timer") as timer:
            s.on_state_change("sensor.phone_last", None, {"state": "Person detected", "attributes": {"title": "Garden", "package": "com.tplink.iot"}})
        timer.assert_not_called()
        self.assertEqual(len(http.calls), before)

    def test_push_texts(self):
        n = {"state": "x", "attributes": {"package": "com.tplink.iot", "title": "Garden", "message": "Person detected"}}
        self.assertIn("garden", tapo.last_notification_text(n))
        self.assertIsNone(tapo.last_notification_text({"state": "x", "attributes": {"package": "com.mail", "title": "Hi", "message": "lunch?"}}))
        seen = {}
        led = {"android.text_com.tapo|1": "Motion", "android.title_com.tapo|1": "Garden", "com.tapo|1_post_time": 5}
        self.assertEqual(len(tapo.active_notifications(led, seen)), 1)
        self.assertEqual(tapo.active_notifications(led, seen), [])                    # already seen
        cams = self.cfg().cameras
        self.assertEqual(tapo.match_camera(cams, "the garden camera").id, "camera.tapo1")
        self.assertIsNone(tapo.match_camera(cams, "the driveway"))

    def test_motion_gate(self):
        def gray(*rects):
            img = Image.new("L", (320, 180), 40)
            d = ImageDraw.Draw(img)
            for x, y, w, h, v in rects:
                d.rectangle([x, y, x + w - 1, y + h - 1], fill=v)
            return {"gray": img}
        still = [gray((10, 10, 40, 40, 200)) for _ in range(5)]
        moving = [gray((20 + 50 * i, 60, 30, 70, 220)) for i in range(5)]
        self.assertFalse(tapo.evaluate_motion(still)[0])
        self.assertTrue(tapo.evaluate_motion(moving)[0])
        self.assertEqual(tapo.evaluate_motion(still[:1]), (False, 0.0, 0.0))


# ------------------------------------------------------------------------------------------------ the loop
class SentryFlowTests(Base):
    def sentry(self, cameras, reply=VISION_PERSON, http=None, clock=None, env=None, **sections):
        cfg = make_cfg(self.tmp, cameras, env=env, **sections)
        self.http = http or FakeHttp(vision=reply)
        self.clock = clock or Clock()
        s = daemon.Sentry(cfg, http=self.http, clock=self.clock)
        s.sinks.ensure_dirs()
        return s

    def test_trigger_fires(self):
        on, off = {"state": "on"}, {"state": "off"}
        self.assertTrue(daemon.trigger_fires("binary_sensor.m", off, on))
        self.assertFalse(daemon.trigger_fires("binary_sensor.m", on, on))          # an attribute change while on
        self.assertFalse(daemon.trigger_fires("binary_sensor.m", on, off))
        self.assertFalse(daemon.trigger_fires("binary_sensor.m", off, {"state": "unavailable"}))
        self.assertFalse(daemon.trigger_fires("binary_sensor.m", off, None))
        self.assertTrue(daemon.trigger_fires("event.d", {"state": "2026-01-01T10:00:00"}, {"state": "2026-01-01T10:05:00"}))
        self.assertFalse(daemon.trigger_fires("event.d", {"state": "x"}, {"state": "x"}))
        self.assertFalse(daemon.trigger_fires("event.d", {"state": "x"}, {"state": "unknown"}))

    def test_motion_entity_of_any_brand_triggers_a_look_and_a_log_entry(self):
        s = self.sentry([{"id": "camera.porch", "name": "Porch", "power": "mains", "triggers": ["binary_sensor.porch_person"]}])
        s.on_state_change("binary_sensor.porch_person", {"state": "off"}, {"state": "on"})
        self.assertTrue(any("camera_proxy/camera.porch" in u for u in self.http.urls("GET")))
        self.assertTrue(any(u.startswith("http://127.0.0.1:8004/v1/chat/completions") for u in self.http.urls("POST")))
        log = open(s.sinks.log_file, encoding="utf-8").read()
        self.assertIn("Unrecognized Visitor", log)                                    # no profiles yet
        self.assertIn("**Location**: Porch", log)
        self.assertEqual(len(os.listdir(s.sinks.dirs["snapshots"])), 1)
        self.assertTrue(os.listdir(s.sinks.dirs["snapshots"])[0].startswith("unrecognized_visitor_"))

    def test_other_entities_and_cameras_are_ignored(self):
        s = self.sentry([{"id": "camera.porch", "power": "mains", "triggers": ["binary_sensor.porch_person"]}])
        s.on_state_change("binary_sensor.elsewhere", {"state": "off"}, {"state": "on"})
        s.on_state_change("sensor.porch_person", {"state": "off"}, {"state": "on"})
        self.assertEqual(self.http.calls, [])

    def test_trigger_label_names_the_sighting(self):
        s = self.sentry([{"id": "camera.porch", "name": "Porch", "power": "mains",
                          "triggers": [{"entity": "binary_sensor.porch_pet", "label": "Porch (pets)"}]}])
        s.on_state_change("binary_sensor.porch_pet", None, {"state": "on"})
        self.assertIn("**Location**: Porch (pets)", open(s.sinks.log_file, encoding="utf-8").read())

    def test_battery_camera_debounce(self):
        s = self.sentry([{"id": "camera.cave", "name": "Cave", "power": "battery", "triggers": ["binary_sensor.cave_motion"]}])
        fire = lambda: s.on_state_change("binary_sensor.cave_motion", {"state": "off"}, {"state": "on"})
        shots = lambda: sum(1 for u in self.http.urls("GET") if "camera_proxy" in u)
        fire()
        self.clock.t += 60
        fire()
        self.assertEqual(shots(), 1)                       # woken once; a minute later it is left alone
        self.clock.t += 130
        fire()
        self.assertEqual(shots(), 2)                       # three minutes after the first wake

    def test_unreachable_camera_backs_off(self):
        s = self.sentry([{"id": "camera.porch", "power": "mains"}])
        self.http.snapshot_down = True
        self.assertIsNone(s.fetch_snapshot("camera.porch"))
        self.http.snapshot_down = False
        n = len(self.http.calls)
        self.assertIsNone(s.fetch_snapshot("camera.porch"))
        self.assertEqual(len(self.http.calls), n)          # still backing off: no request
        self.clock.t += s.cfg.error_backoff_s + 1
        self.assertIsNotNone(s.fetch_snapshot("camera.porch"))

    def test_timer_cycle_wakes_only_mains_cameras(self):
        s = self.sentry([{"id": "camera.wired", "name": "Wired", "power": "mains", "poll_interval_s": 60},
                         {"id": "camera.cell", "name": "Cell", "power": "battery", "battery_sensor": "sensor.cell_battery"},
                         {"id": "camera.sun", "name": "Sun", "power": "solar", "battery_sensor": "sensor.sun_battery"}])
        s.run_cycle()
        woken = [u for u in self.http.urls("GET") if "camera_proxy" in u]
        self.assertEqual(len(woken), 1)
        self.assertIn("camera.wired", woken[0])
        s.run_cycle()
        self.assertEqual(len([u for u in self.http.urls("GET") if "camera_proxy" in u]), 1)       # not due again yet
        self.clock.t += 61
        s.last_frames["camera.wired"] = s.last_frames["camera.wired"]                          # unchanged scene next time
        s.run_cycle()
        self.assertEqual(len([u for u in self.http.urls("GET") if "camera_proxy" in u]), 2)

    def test_wildlife_new_animal_and_optional_services_stay_off(self):
        s = self.sentry([{"id": "camera.yard", "name": "Yard", "power": "mains", "triggers": ["binary_sensor.yard_motion"]}], reply=VISION_DEER)
        s.on_state_change("binary_sensor.yard_motion", None, {"state": "on"})
        animal = s.registry["animals"][0]
        self.assertEqual((animal["name"], animal["species"], animal["total_sightings"]), ("Deer-01", "Deer", 1))
        self.assertIn("Yard", s.active_bursts["camera.yard"]["cam"].name)                      # the follow-up burst started
        self.assertEqual(os.listdir(s.sinks.dirs["profiles"]), [])                             # no dossiers unless asked for
        hosts = {u.split("/")[2] for u in self.http.urls()}
        self.assertEqual(hosts, {"homeassistant.local:8123", "127.0.0.1:8004"})                # nothing else was contacted
        self.assertTrue(any("/api/states/sensor.last_wildlife_sighting" in u for u in self.http.urls("POST")))

    def test_optional_services_are_used_when_configured(self):
        s = self.sentry([{"id": "camera.yard", "name": "Yard", "power": "mains", "triggers": ["binary_sensor.yard_motion"]}], reply=VISION_DEER,
                        features={"obsidian_dossiers": True}, qdrant={"url": "http://qdrant.example:6333", "embedder_url": "http://embed.example:8003/v1"},
                        assembly={"url": "http://hall.example:8766/post"})
        s.on_state_change("binary_sensor.yard_motion", None, {"state": "on"})
        self.assertEqual(os.listdir(s.sinks.dirs["profiles"]), ["Deer-01.md"])
        text = open(os.path.join(s.sinks.dirs["profiles"], "Deer-01.md"), encoding="utf-8").read()
        self.assertIn("**Movement**: Single-frame verified", text)
        hosts = {u.split("/")[2] for u in self.http.urls()}
        self.assertTrue({"qdrant.example:6333", "embed.example:8003", "hall.example:8766"} <= hosts)

    def test_burst_never_runs_on_a_low_battery(self):
        st = {"sensor.cave_battery": {"state": "9"}}
        s = self.sentry([{"id": "camera.cave", "name": "Cave", "power": "battery", "battery_sensor": "sensor.cave_battery",
                          "triggers": ["binary_sensor.cave_motion"]}], reply=VISION_DEER, http=FakeHttp(vision=VISION_DEER, states=st))
        s.on_state_change("binary_sensor.cave_motion", None, {"state": "on"})
        self.assertEqual(len(s.registry["animals"]), 1)
        self.assertEqual(s.active_bursts, {})

    def test_burst_shots_are_taken_on_schedule_and_end(self):
        s = self.sentry([{"id": "camera.yard", "name": "Yard", "power": "mains", "burst_shots": 2, "burst_interval_s": 8,
                          "triggers": ["binary_sensor.yard_motion"]}], reply=VISION_DEER)
        s.on_state_change("binary_sensor.yard_motion", None, {"state": "on"})
        self.assertEqual(s.active_bursts["camera.yard"]["shots_left"], 2)
        for _ in range(2):
            self.clock.t += 9
            s.run_cycle()
        self.assertEqual(s.active_bursts, {})
        self.assertEqual(len(s.registry["animals"][0]["snapshots"]), 3)

    def test_vision_down_is_survivable_and_hands_over_when_a_queue_is_configured(self):
        s = self.sentry([{"id": "camera.porch", "name": "Porch", "power": "mains"}], http=FakeHttp(vision_down=True))
        self.assertIsNone(s.analyze(jpeg(), "Porch"))
        s2 = self.sentry([{"id": "camera.porch", "name": "Porch", "power": "mains"}], http=FakeHttp(vision_down=True),
                         vision={"queue_url": "http://queue.example:8888"}, env={"STONESAGE_VISION_KEY": "k"})
        self.assertEqual(s2.analyze(jpeg(), "Porch"), {"detected": False, "deferred": True})
        self.assertTrue(any(u.endswith("/api/vision-queue/frame") for u in self.http.urls("POST")))
        self.assertIsNone(s2.analyze(jpeg(), "Porch", defer=False))

    def test_profiles_start_empty_and_are_learned(self):
        s = self.sentry([{"id": "camera.porch", "power": "mains"}])
        self.assertFalse(os.path.exists(os.path.join(s.base, "known_entities.json")))
        s.profiles.load()
        self.assertEqual((s.profiles.people, s.profiles.pets), ([], []))
        rec = s.identify_pet({"animal_details": {"species": "cat", "coat_color_pattern": "grey"}, "summary": "a cat"}, jpeg(), "Porch")
        self.assertEqual(rec["name"], "Unknown Cat")
        with open(os.path.join(s.base, "known_entities.json"), "w", encoding="utf-8") as f:
            json.dump({"people": [], "pets": [{"id": "pet-bella", "name": "Bella", "species": "cat"}]}, f)
        os.utime(s.profiles.path, (1, 2 ** 31 - 2))
        s.profiles.reload_if_changed()                           # the cockpit added a profile while we run
        rec = s.identify_pet({"animal_details": {"species": "cat", "coat_color_pattern": "grey"}, "summary": "a cat"}, jpeg(), "Porch")
        self.assertEqual((rec["name"], rec["is_resident"]), ("Bella", True))        # a lone cat is found by being a cat
        two = {"people": [], "pets": [{"name": "Bella", "species": "cat"}, {"name": "Tom", "species": "cat"}]}
        p = profiles.Profiles(os.path.join(self.tmp, "two.json"))
        json.dump(two, open(p.path, "w"))
        p.load()
        self.assertIsNone(p.match_pet("cat", "", "grey", "a cat"))                # ambiguous: not guessed

    def test_unknown_time_zone_falls_back_to_utc(self):
        from hearth.sentry import sinks
        self.assertEqual(str(sinks.zone_of("Nowhere/Land")), "UTC")
        s = self.sentry([{"id": "camera.porch", "power": "mains"}], timezone="Nowhere/Land")
        self.assertIn("UTC", str(s.sinks.tz))

    def test_known_names_are_filed_the_way_the_corrections_tool_expects(self):
        self.assertEqual(daemon.file_prefix("Aunt May", True), "aunt-may")
        self.assertEqual(daemon.file_prefix("Unrecognized Visitor", False), "unrecognized_visitor")

    def test_late_results_are_logged_and_acknowledged(self):
        class Queue(FakeHttp):
            def request(self, method, url, headers=None, body=None, timeout=5.0):
                if url.endswith("/api/vision-queue/results?limit=10"):
                    self.calls.append((method, url, None))
                    import base64
                    row = {"id": 7, "camera": "Porch", "at": 1000.0, "frame_b64": base64.b64encode(b"jpegbytes").decode(),
                           "text": json.dumps(VISION_PERSON)}
                    return Response(200, json.dumps({"results": [row]}).encode())
                if url.endswith("/api/vision-queue/ack"):
                    self.calls.append((method, url, json.loads(body)))
                    return Response(200, b"{}")
                return super().request(method, url, headers, body, timeout)
        s = self.sentry([{"id": "camera.porch", "name": "Porch", "power": "mains"}], http=Queue(vision=VISION_PERSON),
                        vision={"queue_url": "http://queue.example:8888"}, env={"STONESAGE_VISION_KEY": "k"})
        self.clock.t += 120
        self.assertEqual(s.collect_late_results(), 1)
        self.assertIn("LATE result", open(s.sinks.log_file, encoding="utf-8").read())
        self.assertIn(("POST", "http://queue.example:8888/api/vision-queue/ack", {"ids": [7]}), self.http.calls)


# ------------------------------------------------------------------------------------------------ vision lent out (the garden holds the GPU)
class RoutedHttp(Http):
    """The vision server and StoneSage's queue as two functions (url, body, headers) -> Response; raise NetError for 'down'."""

    def __init__(self, vision, queue):
        self.vision, self.queue, self.queue_posts = vision, queue, []

    def request(self, method, url, headers=None, body=None, timeout=5.0):
        data = json.loads(body) if body else None
        if "/vision-queue/" in url:
            if method == "POST":
                self.queue_posts.append((url, data, headers))
            return self.queue(url, data, headers)
        return self.vision(url, data, headers)


def down(*_a):
    raise NetError("refused")


def small_jpeg(shade=100, size=(64, 48)):
    buf = io.BytesIO()
    Image.new("L", size, shade).save(buf, format="JPEG")
    return buf.getvalue()


class VisionHandOffTests(Base):
    """What the old daemon's own tests checked (when the vision engine is lent out the frame goes to StoneSage's queue, a late result is
    logged as late and acknowledged, a working server is used as before), against the package."""

    def sentry(self, http, queue=True):
        cfg = make_cfg(self.tmp, [{"id": "camera.back", "name": "Back Yard", "power": "mains"}],
                       vision={"queue_url": "http://queue.example:8888" if queue else ""}, env={"STONESAGE_VISION_KEY": "scoped-key" if queue else ""})
        s = daemon.Sentry(cfg, http=http, clock=Clock(T0))
        s.sinks.ensure_dirs()
        return s

    def test_a_refused_vision_server_hands_the_frame_to_stonesage_and_logs_no_error(self):
        http = RoutedHttp(down, lambda u, b, h: Response(200, b'{"ok": true, "id": "q1"}'))
        s = self.sentry(http)
        with self.assertLogs("hearth.sentry", level="INFO") as cm:
            res = s.analyze(small_jpeg(size=(640, 360)), "Back Yard")
        self.assertEqual(res, {"detected": False, "deferred": True})
        self.assertFalse([r for r in cm.records if r.levelname in ("WARNING", "ERROR")])
        url, body, headers = http.queue_posts[0]
        self.assertEqual(url, "http://queue.example:8888/api/vision-queue/frame")
        self.assertEqual(headers["Authorization"], "Bearer scoped-key")
        self.assertEqual(body["camera"], "Back Yard")
        self.assertIn("security", body["prompt"])                           # the sentry's own prompt travels with the frame
        self.assertTrue(base64.b64decode(body["frame_b64"]).startswith(b"\xff\xd8"))

    def test_stonesage_unreachable_behaves_as_today(self):
        s = self.sentry(RoutedHttp(down, down))
        with self.assertLogs("hearth.sentry", level="WARNING") as cm:
            self.assertIsNone(s.analyze(small_jpeg(size=(640, 360)), "Back Yard"))
        self.assertIn("Vision inference error", cm.output[0])

    def test_not_configured_behaves_as_today_and_never_posts(self):
        http = RoutedHttp(down, lambda u, b, h: Response(200, b'{"ok": true}'))
        s = self.sentry(http, queue=False)
        with self.assertLogs("hearth.sentry", level="WARNING"):
            self.assertIsNone(s.analyze(small_jpeg(size=(640, 360)), "Back Yard"))
        self.assertEqual(http.queue_posts, [])

    def test_stonesage_refusing_the_frame_counts_as_unreachable(self):
        s = self.sentry(RoutedHttp(down, lambda u, b, h: Response(401, b'{"ok": false}')))
        with self.assertLogs("hearth.sentry", level="WARNING"):
            self.assertIsNone(s.analyze(small_jpeg(size=(640, 360)), "Back Yard"))

    def test_burst_follow_ups_never_defer(self):
        http = RoutedHttp(down, lambda u, b, h: Response(200, b'{"ok": true}'))
        s = self.sentry(http)
        with self.assertLogs("hearth.sentry", level="WARNING"):
            self.assertIsNone(s.analyze(small_jpeg(size=(640, 360)), "Back Yard", defer=False))
        self.assertEqual(http.queue_posts, [])

    def test_a_working_vision_server_is_used_exactly_as_before(self):
        answer = json.dumps({"detected": True, "subject_type": "wildlife", "animal_details": {"species": "Deer", "breed_or_type": "doe"},
                             "summary": "a deer"})
        reply = {"choices": [{"message": {"content": "```json\n" + answer + "\n```"}}]}
        http = RoutedHttp(lambda u, b, h: Response(200, json.dumps(reply).encode()), lambda u, b, h: Response(500))
        res = self.sentry(http).analyze(small_jpeg(size=(640, 360)), "Back Yard")
        self.assertEqual((res["species"], res["wildlife_detected"], res["anatomy_traits"]), ("deer", True, "doe"))
        self.assertEqual(http.queue_posts, [])

    def test_late_results_are_logged_as_late_and_acknowledged(self):
        answer = json.dumps({"detected": True, "subject_type": "wildlife", "animal_details": {"species": "fox"}, "summary": "a fox"})
        frame = base64.b64encode(small_jpeg()).decode()
        rows = [{"id": "r1", "camera": "Back Yard", "at": T0, "text": answer, "frame_b64": frame},
                {"id": "r2", "camera": "Side Yard", "at": T0, "text": "not json", "frame_b64": frame}]
        http = RoutedHttp(down, lambda u, b, h: Response(200, json.dumps({"ok": True, "results": rows}).encode()))
        s = self.sentry(http)
        acted = []
        s.act_on = lambda r, img, cam, clip, note: acted.append((r["species"], cam, note))
        self.assertEqual(s.collect_late_results(), 2)
        self.assertEqual(len(acted), 1)
        self.assertEqual(acted[0][:2], ("fox", "Back Yard"))
        self.assertTrue(acted[0][2].startswith("LATE result"))
        ack = [p for p in http.queue_posts if p[0].endswith("/ack")]
        self.assertEqual(ack[0][1], {"ids": ["r1", "r2"]})                   # the unreadable one is not asked for again either
        self.assertEqual(s.collect_late_results(), 0)                        # throttled: one poll a minute


# ------------------------------------------------------------------------------------------------ the old daemon's behaviour
class LegacyParityTests(Base):
    """The homelab's old daemon, replayed: same inputs, same decisions (the golden file was recorded from the old code)."""

    @classmethod
    def setUpClass(cls):
        cls.g = fixture("sentry_legacy_golden.json")
        cls.sample = fixture("sentry_homelab_sample.json")
        cls.entities = fixture("sentry_homelab_entities.json")
        cls.names = {"{SAM}": "sam", "{ALEX}": "alex", "{BELLA}": "bella", "{REX}": "rex"}

    def new(self, text):
        for k, v in self.names.items():
            text = text.replace(k, v)
        return text

    def newobj(self, obj):
        return json.loads(self.new(json.dumps(obj)))

    def sentry(self, clock=None, http=None):
        cfg = load_config(data=self.sample, env={"HASS_TOKEN": TOKEN, "SENTRY_DATA_DIR": self.tmp})
        s = daemon.Sentry(cfg, http=http or FakeHttp(vision=VISION_PERSON), clock=clock or Clock())
        s.sinks._redis = self.redis = FakeRedis()                       # the sample turns Valkey on: never reach a real one
        with open(s.profiles.path, "w", encoding="utf-8") as f:
            json.dump(self.entities, f)
        s.profiles.load()
        s.sinks.ensure_dirs()
        return s

    def test_timer_intervals_per_camera_and_charge(self):
        for cid, row in self.g["periodic"].items():
            for level, expected in row.items():
                cam = load_config(data=self.sample, env={}).camera(cid)
                sensor = cam.battery_sensor
                states = {sensor: {"state": str(level)}} if (sensor and level != "None") else {}
                s = self.sentry(http=FakeHttp(states=states))
                self.assertEqual(s.interval_for(cam), expected, "%s at %s%%" % (cid, level))

    def push(self, s, case):
        c = self.newobj(case)
        s.on_state_change(s.cfg.tapo_last_notification, None, {"state": c["state"], "attributes": {
            "package": c["package"], "title": c["title"], "message": c["message"]}})

    def test_push_alerts_pick_the_same_camera(self):
        timers = []

        class T:
            def __init__(self, delay, fn, args=None):
                self.delay, self.args, self.daemon = delay, args or [], False

            def start(self):
                timers.append(self.args[0].id)
        with mock.patch.object(daemon.threading, "Timer", T):
            for case, expected in zip(self.g["push_cases"], self.g["push_last"]):
                s = self.sentry()
                s.features.push = True
                timers.clear()
                self.push(s, case)
                self.assertEqual(timers, expected, case)

    def test_push_alert_debounce_and_delay(self):
        fired = []

        class T:
            def __init__(self, delay, fn, args=None):
                fired.append(delay)
                self.daemon = False

            def start(self):
                pass
        clock = Clock()
        s = self.sentry(clock)
        s.features.push = True
        got = []
        with mock.patch.object(daemon.threading, "Timer", T):
            for off in self.g["debounce_offsets"]:
                clock.t = 5000.0 + off
                n = len(fired)
                s.on_state_change(s.cfg.tapo_last_notification, None, {"state": "x", "attributes": {
                    "package": "com.tplink.iot", "title": "back yard", "message": "person"}})
                got.append(len(fired) - n)
        self.assertEqual(got, self.g["debounce_fired"])
        self.assertEqual(fired[0], self.g["sync_delay"])

    def test_notification_drawer_ledger(self):
        timers = []

        class T:
            def __init__(self, delay, fn, args=None):
                self.args, self.daemon = args or [], False

            def start(self):
                timers.append(self.args[0].id)
        with mock.patch.object(daemon.threading, "Timer", T):
            for ledger_key, expect_key in (("ledger", "ledger_first"), ("ledger2", "ledger2_first"), ("ledger3", "ledger3_first")):
                s = self.sentry()
                s.features.push = True
                timers.clear()
                s.on_state_change(s.cfg.tapo_active_notifications, None, {"state": "3", "attributes": self.g[ledger_key]})
                self.assertEqual(timers, self.g[expect_key], ledger_key)
            timers.clear()
            s.on_state_change(s.cfg.tapo_active_notifications, None, {"state": "3", "attributes": self.g["ledger3"]})
            self.assertEqual(timers, [])                                                        # the same post time again

    # The one intended difference: the old rules recognised a name in the description for one resident only; here it works for every
    # profile (a person called Alex in the text is Alex). Index 8 of the recorded cases.
    NAMED_IN_TEXT = {8: {"id": "person-alex", "name": "Alex", "role": "Resident", "is_trusted": True, "confidence": 0.95,
                         "clothing": "casual", "hair": "", "gender": "unknown"}}

    def test_who_is_it(self):
        s = self.sentry()
        for i, (case, expected) in enumerate(zip(self.g["people_cases"], self.g["people"])):
            expected = self.NAMED_IN_TEXT.get(i, expected)
            v = {"person_details": self.newobj(case["d"]), "summary": self.new(case["summary"])}
            r = profiles.identify_person(s.profiles, v, "Back Yard")
            got = {k: r[k] for k in ("id", "name", "role", "is_trusted", "confidence", "clothing", "hair", "gender")}
            self.assertEqual(got, expected, case)

    def test_which_pet_is_it(self):
        s = self.sentry()
        for case, expected in zip(self.g["pet_cases"], self.g["pets"]):
            v = {"animal_details": {"species": case["species"], "breed_or_type": case["breed"], "coat_color_pattern": case["coat"]},
                 "summary": self.new(case["summary"])}
            r = profiles.identify_pet(s.profiles, v, "Back Yard")
            self.assertEqual({k: r[k] for k in ("id", "name", "species", "breed", "is_resident", "coat")}, expected, case)

    def test_what_a_verdict_leads_to(self):
        clock = Clock()
        s = self.sentry(clock)
        calls = []
        s.identify_person = lambda *a, **k: calls.append("person")
        s.identify_pet = lambda *a, **k: calls.append("pet")
        s.register_animal = lambda *a, **k: calls.append("animal")
        for v, dt, expected in zip(self.g["act_cases"], self.g["act_times"], self.g["acts"]):
            clock.t = 20000.0 + dt
            calls.clear()
            s.act_on(self.newobj(v), b"x", "Back Yard", None, "note")
            self.assertEqual(calls, expected, v)

    def test_bursts(self):
        for cid, row in self.g["bursts"].items():
            cam = load_config(data=self.sample, env={}).camera(cid)
            for level, expected in row.items():
                states = {cam.battery_sensor: {"state": level}} if (cam.battery_sensor and level != "None") else {}
                clock = Clock(30000.0)
                s = self.sentry(clock, FakeHttp(states=states))
                s.start_burst(cam.name, {"id": "deer-001", "name": "Pip", "species": "Deer"})
                b = s.active_bursts.get(cid)
                got = {"started": b is not None, "shots": b and b["shots_left"], "interval": b and b["interval"],
                       "next_shot_in": b and b["next_shot"] - 30000.0}
                self.assertEqual(got, expected, "%s at %s%%" % (cid, level))

    def test_parsing_the_models_answer(self):
        from hearth.sentry.vision import parse_vision_text
        for raw, expected in zip(self.g["raws"], self.g["parsed"]):
            self.assertEqual(parse_vision_text(raw), expected)

    def test_pixel_change_of_timer_snapshots(self):
        s = self.sentry()
        got = [s.motion_delta("cam.x", Image.new("RGB", (64, 36), (v, v, v))) for v in self.g["delta_seq"]]
        for a, b in zip(got, self.g["deltas"]):
            self.assertAlmostEqual(a, b, places=6)

    def test_clip_motion_gate(self):
        for name, frames in self.g["clips"].items():
            gray = []
            for spec in frames:
                img = Image.new("L", (320, 180), 40)
                d = ImageDraw.Draw(img)
                for x, y, w, h, v in spec:
                    d.rectangle([x, y, x + w - 1, y + h - 1], fill=v)
                gray.append({"gray": img})
            has, step, span = tapo.evaluate_motion(gray)
            exp = self.g["clip_motion"][name]
            self.assertEqual(has, exp["has_motion"], name)
            self.assertAlmostEqual(step, exp["max_step"], places=4, msg=name)
            self.assertAlmostEqual(span, exp["span"], places=4, msg=name)

    def test_trigger_label_reproduces_the_pet_detector_wake(self):
        s = self.sentry(http=FakeHttp(vision=VISION_PERSON))
        s.on_state_change("binary_sensor.living_room_pet_detection", {"state": "off"}, {"state": "on"})
        with open(s.sinks.log_file, encoding="utf-8") as f:
            self.assertIn("**Location**: Kitchen/Living (Bella)", f.read())
        self.assertIn("amem:sighting:last_person", self.redis.keys)             # Valkey is on in this house's settings

    @unittest.skipUnless(os.path.exists(WRAPPER), "the homelab entry point is not part of the public tree")
    def test_homelab_entry_point_is_a_thin_wrapper_over_the_package(self):
        text = open(WRAPPER, encoding="utf-8").read()
        self.assertLess(len(text.splitlines()), 60)
        self.assertIn("hearth.sentry", text)
        tree = ast.parse(text)
        self.assertEqual([n.name for n in tree.body if isinstance(n, (ast.ClassDef, ast.FunctionDef))], [])
        env = {}
        with mock.patch.dict(os.environ, {}, clear=False):
            for k in ("SENTRY_DATA_DIR", "SENTRY_CONFIG", "WILDLIFE_BASE_DIR"):
                os.environ.pop(k, None)
            runpy.run_path(WRAPPER, run_name="not_main")
            env = {k: os.environ.get(k) for k in ("SENTRY_DATA_DIR", "SENTRY_CONFIG")}
        base = os.path.join(os.path.dirname(WRAPPER), "wildlife")
        self.assertEqual(env["SENTRY_DATA_DIR"], base)                    # the old data directory, next to the script
        self.assertEqual(env["SENTRY_CONFIG"], os.path.join(base, "sentry.json"))

    @unittest.skipUnless(os.path.exists(WRAPPER), "the homelab entry point is not part of the public tree")
    def test_the_sample_config_is_what_the_wrapper_would_run_with(self):
        cfg = load_config(data=self.sample, env={"HASS_TOKEN": "t"})
        self.assertEqual([(c.name, c.power) for c in cfg.cameras], [("Back Yard", "battery"), ("Side Yard", "battery"),
                                                                     ("Driveway/Front", "solar"), ("Kitchen/Living", "mains")])
        self.assertEqual(cfg.warnings, ())
        self.assertTrue(cfg.obsidian_dossiers and cfg.qdrant_url and cfg.valkey_host and cfg.assembly_url and cfg.coordinator_url)


# ------------------------------------------------------------------------------------------------ rendering and the command line
class RenderTests(Base):
    def test_unit_runs_the_module_as_an_unprivileged_user_without_secrets(self):
        u = render.render_unit()
        self.assertIn("ExecStart=/opt/hearth/venv/bin/python -m hearth.sentry", u)
        self.assertIn("EnvironmentFile=/etc/hearth/sentry.env", u)
        self.assertIn("User=hearth", u)
        self.assertIn("NoNewPrivileges=yes", u)
        self.assertIn("StateDirectory=hearth-sentry", u)
        self.assertNotIn("HASS_TOKEN", u)
        self.assertIn("[Install]", u)
        custom = render.render_unit(python="/srv/py/bin/python", user="svc", config="/etc/x/s.json", env_file="/etc/x/s.env", state_dir="sentry-x")
        self.assertIn("User=svc", custom)
        self.assertIn("SENTRY_DATA_DIR=/var/lib/sentry-x", custom)

    def test_unit_refuses_values_that_would_break_the_file(self):
        for bad in ("/opt/py\nExecStartPre=/bin/sh", "a b", "x;y", ""):
            with self.assertRaises(ValueError):
                render.render_unit(python=bad)

    def test_env_example_holds_no_secret(self):
        env = render.render_env_example()
        self.assertIn("HASS_TOKEN=\n", env)
        self.assertNotIn("eyJ", env)
        self.assertIn("VISION_URL=", env)

    def test_example_config_is_json_with_placeholders_only(self):
        text = render.render_example_config()
        data = json.loads(text)
        self.assertEqual(data["cameras"], render.EXAMPLE_CAMERAS)
        self.assertEqual(data["qdrant"]["url"], "")
        self.assertEqual(data["features"]["obsidian_dossiers"], False)
        self.assertNotRegex(text, r"\b(?:192\.168|10\.\d+)\.\d+\.\d+")

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sentry_main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_command_line_prints(self):
        code, out, _ = self.run_main("--print-unit", "--python", "/x/python", "--user", "svc")
        self.assertEqual(code, 0)
        self.assertIn("ExecStart=/x/python -m hearth.sentry", out)
        self.assertEqual(json.loads(self.run_main("--print-config")[1])["cameras"], render.EXAMPLE_CAMERAS)
        self.assertIn("HASS_TOKEN=", self.run_main("--print-env")[1])

    def test_check_describes_without_the_network(self):
        path = os.path.join(self.tmp, "s.json")
        json.dump(fixture("sentry_homelab_sample.json"), open(path, "w"))
        with mock.patch.dict(os.environ, {"HASS_TOKEN": "t"}):
            code, out, _ = self.run_main("--check", "--config", path)
        self.assertEqual(code, 0)
        self.assertIn("camera.yard_back", out)
        self.assertIn("never on a timer", out)
        self.assertIn("no timer (wake.solar_poll_min_percent unset)", out)
        self.assertIn("timer every 90s", out)

    def test_bad_config_and_missing_pieces_exit_nonzero(self):
        path = os.path.join(self.tmp, "bad.json")
        json.dump({"cameras": [{"id": "porch"}]}, open(path, "w"))
        code, _o, err = self.run_main("--check", "--config", path)
        self.assertEqual(code, 2)
        self.assertIn("camera entity id", err)
        with mock.patch.dict(os.environ, {"HASS_TOKEN": ""}):
            self.assertEqual(self.run_main("--config", path.replace("bad", "bad"))[0], 2)


# ------------------------------------------------------------------------------------------------ nothing of a house in the code
class NoHouseInTheCodeTests(unittest.TestCase):
    PKG = os.path.dirname(__import__("hearth.sentry", fromlist=["x"]).__file__)       # wherever the package is installed
    ENTITY = __import__("re").compile(r"^(camera|binary_sensor|sensor|event|switch|light|person|device_tracker)\.[a-z0-9_]+$")
    # the only entity ids that may be spelled out in code: the names of the two sensors the sentry WRITES (settable), and the sample cameras
    ALLOWED = {"sensor.last_subject_detected", "sensor.last_wildlife_sighting"}

    def literals(self, path):
        tree = ast.parse(open(path, encoding="utf-8").read())
        docstrings = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef))
                      and n.body and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        for n in ast.walk(tree):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docstrings:
                yield n.value

    def test_no_entity_ids_in_code_except_the_documented_examples(self):
        for name in sorted(os.listdir(self.PKG)):
            if not name.endswith(".py"):
                continue
            for s in self.literals(os.path.join(self.PKG, name)):
                if self.ENTITY.match(s) and not (name == "render.py" or s in self.ALLOWED):
                    self.fail("%s spells out the entity id %r" % (name, s))

    def test_personal_data_scan_is_clean_for_the_package(self):
        sys.path.insert(0, os.path.join(ROOT, "tests"))
        try:
            import test_personal_data as pd
        except ImportError:
            self.skipTest("the personal-data scanner is not part of this tree")
        finally:
            sys.path.pop(0)
        hits = {k: v for k, v in pd.scan().items() if "hearth/sentry" in k or "test_sentry" in k or "sentry_" in k}
        self.assertEqual(hits, {})

    def test_the_package_imports_nothing_from_the_platform(self):
        for name in sorted(os.listdir(self.PKG)):
            if name.endswith(".py"):
                tree = ast.parse(open(os.path.join(self.PKG, name), encoding="utf-8").read())
                for n in ast.walk(tree):
                    mods = [a.name for a in n.names] if isinstance(n, ast.Import) else ([n.module or ""] if isinstance(n, ast.ImportFrom) and not n.level else [])
                    for m in mods:
                        self.assertNotIn(m.split(".")[0], ("stonesage", "lodestone", "harness", "grove"), "%s imports %s" % (name, m))


if __name__ == "__main__":
    unittest.main()
