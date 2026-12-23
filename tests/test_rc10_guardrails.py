"""rc.10: deterministic guardrails for the 4 GB tier (rc.9 dry run: Qwen3-4B, no household configured).

Each guard is checked on the exact reply the dry run captured, and on the correct replies it must leave alone."""

import json
import os
import sys
import unittest
from datetime import datetime
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "StoneSage", "backend"))
sys.path.insert(0, os.path.join(ROOT, "tests"))

from agent_fixture import FakeHA, ScriptedLLM, make_agent, reply, run, tool_call  # noqa: E402
from lodestone import site  # noqa: E402
from stonesage.courage import guards  # noqa: E402
from stonesage.courage.tools import CourageDeps, CourageTools, real_people  # noqa: E402


def ran(name, result, **args):
    return {"name": name, "args": args, "result": json.dumps(result)}


def zoneinfo_available():
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo("Europe/London")
        return True
    except Exception:
        return False


class SecurityGuard(unittest.TestCase):
    CAPTURED = "The front door is not locked, as there are no lock entities matching 'front'."
    HONEST = "I can't find a lock or door sensor for the front door in Home Assistant."

    def test_the_captured_false_claim_is_replaced(self):
        text, replaced = guards.security_guard("Is the front door locked?", self.CAPTURED, [])
        self.assertTrue(replaced)
        self.assertEqual(text, self.HONEST)

    def test_a_search_that_found_nothing_is_no_evidence(self):
        empty = ran("ha_get_states", {"ok": True, "count": 0, "entities": [], "found": False}, domain="lock", name_contains="front")
        _t, replaced = guards.security_guard("Is the front door locked?", self.CAPTURED, [empty])
        self.assertTrue(replaced)

    def test_another_door_is_no_evidence_for_the_front_door(self):
        back = ran("ha_get_states", {"ok": True, "entities": [{"entity_id": "lock.back_door", "name": "Back Door", "state": "locked"}]})
        _t, replaced = guards.security_guard("Is the front door locked?", "The front door is locked.", [back])
        self.assertTrue(replaced)

    def test_an_unknown_state_is_no_evidence(self):
        unk = ran("ha_get_states", {"ok": True, "entities": [{"entity_id": "lock.front_door", "name": "Front Door", "state": "unavailable"}]})
        _t, replaced = guards.security_guard("Is the front door locked?", "The front door is locked.", [unk])
        self.assertTrue(replaced)

    def test_a_real_reading_lets_the_answer_through(self):
        good = ran("ha_get_states", {"ok": True, "entities": [{"entity_id": "lock.front_door", "name": "Front Door", "state": "locked"}]})
        text, replaced = guards.security_guard("Is the front door locked?", "The front door is locked.", [good])
        self.assertEqual((text, replaced), ("The front door is locked.", False))

    def test_a_camera_look_counts_and_so_does_a_successful_command(self):
        look = ran("camera_look", {"ok": True, "description": "the door is closed"})
        self.assertFalse(guards.security_guard("Is the garage door open?", "It is closed.", [look])[1])
        cmd = ran("ha_call", {"ok": True, "done": "lock.lock lock.front_door"})
        self.assertFalse(guards.security_guard("Lock the front door", "The front door is now locked.", [cmd])[1])

    def test_other_questions_and_honest_replies_are_untouched(self):
        for q, a in (("What is the temperature?", "It is 71 degrees."),
                     ("Is the front door locked?", "I can't find a lock for the front door."),
                     ("Is the front door locked?", "I don't know.")):
            self.assertEqual(guards.security_guard(q, a, []), (a, False), (q, a))

    def test_garage_and_window_wording(self):
        self.assertIn("garage", guards.security_guard("Is the garage open?", "The garage is open.", [])[0])
        self.assertIn("window sensor", guards.security_guard("Are the windows closed?", "All the windows are closed.", [])[0])

    def test_the_tool_result_itself_says_to_admit_it(self):
        ha = FakeHA()
        deps = CourageDeps(ha_states=ha.states, ha_call=ha.call, presence=lambda: {}, camera_look=None, camera_scan=None)
        tools = CourageTools(deps)
        res = json.loads(tools.execute("ha_get_states", {"domain": "lock", "name_contains": "front"}))
        self.assertIs(res["found"], False)
        self.assertEqual(res["entities"], [])
        self.assertIn("could not find it", res["note"])
        self.assertIn("never state its state", res["note"])
        miss = json.loads(tools.execute("ha_get_states", {"domain": "light", "name_contains": "garage"}))
        self.assertIs(miss["found"], False)
        self.assertIn("never state its state", miss["note"])
        hit = json.loads(tools.execute("ha_get_states", {"domain": "light", "name_contains": "kitchen"}))
        self.assertNotIn("found", hit)

    def test_end_to_end_the_loop_replaces_the_captured_reply(self):
        llm = ScriptedLLM(tool_call("ha_get_states", {"domain": "lock", "name_contains": "front"}), reply(self.CAPTURED))
        agent, _ = make_agent(llm)
        events = run(agent, "Is the front door locked?")
        self.assertEqual(events[-1]["type"], "final")
        self.assertEqual(events[-1]["content"], self.HONEST)


class ClaimGuard(unittest.TestCase):
    NAMES = ["presence_now", "ha_get_states", "ha_call", "camera_look", "memory_search", "notify", "speak"]

    def guard(self, text, tools=(), **kw):
        return guards.claim_guard(text, list(tools), self.NAMES, **kw)

    def test_a_claimed_update_with_no_tool_is_dropped(self):
        text, why = self.guard("Alex is home. I've just updated the presence status.")
        self.assertEqual(text, "Alex is home.")
        self.assertEqual(why, ["claimed_action"])

    def test_the_captured_tool_in_prose_claim_is_dropped(self):
        text, why = self.guard("Nobody is home. I've just called presence_now.")
        self.assertEqual(text, "Nobody is home.")
        self.assertIn("claimed_action", why)

    def test_a_tool_that_did_run_makes_the_call_true_but_its_name_stays_out_of_the_prose(self):
        done = [ran("presence_now", {"ok": True})]
        text, why = self.guard("Nobody is home. I've just called presence_now.", done)
        self.assertEqual(text, "Nobody is home. I've just called my tools.")
        self.assertEqual(why, ["tool_name"])
        self.assertNotIn("presence_now", text)

    def test_the_right_acting_tool_is_needed(self):
        read = [ran("ha_get_states", {"ok": True})]
        self.assertEqual(self.guard("Done. I've turned off the light.", read)[0], "Done.")
        acted = [ran("ha_call", {"ok": True})]
        self.assertEqual(self.guard("Done. I've turned off the light.", acted), ("Done. I've turned off the light.", []))
        failed = [ran("ha_call", {"ok": False, "error": "refused"})]
        self.assertEqual(self.guard("I've turned off the light.", failed)[0], guards.NOTHING_LEFT_CLAIM)
        self.assertEqual(self.guard("I've sent it to your phone.", acted)[0], guards.NOTHING_LEFT_CLAIM)
        self.assertEqual(self.guard("I've sent it to your phone.", [ran("notify", {"ok": True})])[1], [])

    def test_promises_nothing_can_keep_are_dropped(self):
        text, why = self.guard("Nobody is home. I'll check again tomorrow.")
        self.assertEqual((text, why), ("Nobody is home.", ["future_promise"]))
        for promise in ("I'll let you know when Alex gets home.", "I will keep an eye on the door.", "I'll check back later.",
                        "I'll remind you in an hour.", "I'll look again in a few minutes."):
            self.assertEqual(self.guard("Fine. " + promise)[0], "Fine.", promise)
        self.assertEqual(self.guard("I'll check again tomorrow.")[0], guards.NOTHING_LEFT_PROMISE)

    def test_a_scheduler_would_keep_the_promise(self):
        text = "Nobody is home. I'll check again tomorrow."
        self.assertEqual(self.guard(text, can_schedule=True), (text, []))

    def test_ordinary_replies_stay_as_they_are(self):
        for ok in ("The living room light is on.", "It's 71 degrees inside.", "Bella was last seen in the kitchen 4 minutes ago.",
                   "I run on a graphics card in the attic.", "I'll check the cameras.", "Alex is home; Sam is away.",
                   "Switching on the kitchen light.", "Right. Leaving it alone.", "I looked at the kitchen camera: nobody there.",
                   "I can speak to the kitchen Echo if you like.", "Shall I turn on the lamp? Say yes to approve."):
            self.assertEqual(self.guard(ok), (ok, []), ok)

    def test_line_breaks_survive_a_dropped_sentence(self):
        text, _why = self.guard("Lights:\n- kitchen on\n- hall off\nI've just updated the status.")
        self.assertEqual(text, "Lights:\n- kitchen on\n- hall off")

    def test_a_long_story_is_not_checked(self):
        story = ("Once upon a time I opened the door and I turned to the dog. " * 12).strip()
        self.assertGreater(len(story), guards.CLAIM_MAX_CHARS)
        self.assertEqual(self.guard(story), (story, []))

    def test_tool_names_are_found_in_all_their_written_forms(self):
        for form in ("Using `ha_get_states`, it is on.", "ha_get_states() says it is on.", "According to presence_now it is on."):
            out, why = self.guard(form)
            self.assertNotIn("ha_get_states", out)
            self.assertNotIn("presence_now", out)
            self.assertIn("tool_name", why)
        self.assertEqual(self.guard("Please notify me when you can speak.")[1], [])      # plain words are not tool names

    def test_end_to_end_the_loop_strips_the_claims(self):
        llm = ScriptedLLM(tool_call("presence_now", {}), reply("Alex is home. I've just updated the presence status."))
        agent, _ = make_agent(llm)
        events = run(agent, "Is anyone home?")
        self.assertEqual(events[-1]["content"], "Alex is home.")

    def test_end_to_end_a_promise_is_nudged_once_then_cut(self):
        llm = ScriptedLLM(reply("I'll check again tomorrow."), reply("I'll check again tomorrow."))
        agent, _ = make_agent(llm)
        events = run(agent, "Tell me about the weather somewhere")
        self.assertEqual(events[-1]["content"], guards.NOTHING_LEFT_PROMISE)

    # Captured on the homelab (Qwen3-14B, "Is anyone home?"): a correct answer ending in an offer was nudged as a "promise",
    # and the nudge sent the loop into more tool calls until the step cap.
    HOMELAB_OFFER = ("No one is home at the moment. Both Alex and Sam are away, and there haven't been any recent "
                     "sightings of Bella or Rex either. It seems like the house is empty. Would you like me to check the "
                     "cameras just to be sure?")

    def test_an_answer_ending_in_an_offer_after_a_tool_is_not_nudged(self):
        llm = ScriptedLLM(tool_call("presence_now", {}), reply(self.HOMELAB_OFFER))
        agent, _ = make_agent(llm)
        events = run(agent, "Is anyone home?")
        self.assertEqual(events[-1]["type"], "final")
        self.assertIn("No one is home", events[-1]["content"])
        self.assertEqual(len(llm.requests), 2)            # no nudge round trip

    def test_a_statement_promise_after_a_tool_is_still_nudged(self):
        llm = ScriptedLLM(tool_call("presence_now", {}), reply("I'll check the cameras."), tool_call("camera_look", {"camera": "living_room"}),
                          reply("Nobody in view."))
        agent, _ = make_agent(llm)
        events = run(agent, "Is anyone home?")
        self.assertEqual(events[-1]["content"], "Nobody in view.")

    def test_an_offer_before_any_tool_is_still_nudged(self):
        from stonesage.courage.agent import promise_pending
        self.assertTrue(promise_pending(self.HOMELAB_OFFER, False))
        self.assertFalse(promise_pending(self.HOMELAB_OFFER, True))
        self.assertTrue(promise_pending("I'll check the cameras.", True))

    def test_the_rc9_bad_answers_are_still_caught(self):
        self.assertEqual(self.guard("I've just updated the presence status.")[1], ["claimed_action"])
        self.assertEqual(self.guard("I'll check again tomorrow.")[1], ["future_promise"])
        self.assertEqual(self.guard("The presence_now tool says Alex is home.")[1], ["tool_name"])

    def test_an_agent_with_no_tools_is_left_alone(self):
        agent, _ = make_agent(ScriptedLLM(reply("I've just updated the code.")))
        agent.tools.allowed = frozenset()
        self.assertEqual(run(agent, "Fix it")[-1]["content"], "I've just updated the code.")


class People(unittest.TestCase):
    def ent(self, eid, name, state, trackers):
        attrs = {"friendly_name": name}
        if trackers is not None:
            attrs["device_trackers"] = trackers
        return {"entity_id": eid, "friendly_name": name, "state": state, "attributes": attrs}

    def test_system_users_are_not_residents(self):
        ents = [self.ent("person.mosq", "Mosq", "unknown", []), self.ent("person.frigate", "Frigate", "unknown", []),
                self.ent("person.alex", "Alex", "home", ["device_tracker.alex_phone"])]
        self.assertEqual([e["entity_id"] for e in real_people(ents)], ["person.alex"])

    def test_a_household_name_without_a_tracker_is_kept(self):
        ents = [self.ent("person.sam", "Sam", "unknown", []), self.ent("person.mosq", "Mosq", "unknown", [])]
        self.assertEqual([e["entity_id"] for e in real_people(ents, ["alex", "sam"])], ["person.sam"])

    def test_an_older_home_assistant_without_the_attribute(self):
        ents = [self.ent("person.alex", "Alex", "home", None), self.ent("person.mosq", "Mosq", "unknown", None)]
        self.assertEqual([e["entity_id"] for e in real_people(ents)], ["person.alex"])

    def test_the_state_tool_lists_only_people(self):
        ents = [self.ent("person.mosq", "Mosq", "unknown", []), self.ent("person.frigate", "Frigate", "unknown", []),
                self.ent("person.alex", "Alex", "home", ["device_tracker.alex_phone"])]
        deps = CourageDeps(ha_states=lambda d: {"ok": True, "entities": ents}, ha_call=None, presence=lambda: {}, camera_look=None,
                           camera_scan=None)
        res = json.loads(CourageTools(deps).execute("ha_get_states", {"domain": "person"}))
        self.assertEqual([r["entity_id"] for r in res["entities"]], ["person.alex"])
        self.assertNotIn("Mosq", json.dumps(res))


class DiscoveredPeople(unittest.TestCase):
    """No household named: the presence card lists the people Home Assistant has trackers for, not its system users."""

    def test_home_status_skips_system_users_when_no_household_is_named(self):
        from hearth import services as sv
        from stonesage.courage.household import Household
        ents = [{"entity_id": "person.mosq", "friendly_name": "Mosq", "state": "unknown", "attributes": {"device_trackers": []},
                 "last_updated": "2026-10-14T20:00:00+00:00"},
                {"entity_id": "person.frigate", "friendly_name": "Frigate", "state": "unknown", "attributes": {"device_trackers": []},
                 "last_updated": "2026-10-14T20:00:00+00:00"},
                {"entity_id": "person.alex", "friendly_name": "Alex", "state": "home",
                 "attributes": {"device_trackers": ["device_tracker.phone"], "source": "device_tracker.phone"},
                 "last_updated": "2026-10-14T20:00:00+00:00"}]

        class HA:
            def get_states(self, domain):
                return {"ok": True, "entities": ents}

            def get_state(self, entity_id):
                return next((e for e in ents if e["entity_id"] == entity_id), None)
        with mock.patch.object(sv, "hass", HA()), mock.patch.object(sv, "load_config", lambda: {}, create=True),                 mock.patch.object(sv, "_household", lambda: Household()),                 mock.patch.dict(sv._home_status_cache, {"at": 0.0, "data": {}}):
            self.assertEqual(list(sv._ha_home_status()), ["alex"])
            sv._home_status_cache.update(at=0.0, data={})
            with mock.patch.object(sv, "_household", lambda: Household(people=["Alex"])):
                self.assertEqual(list(sv._ha_home_status()), ["alex"])             # a named household is read entity by entity as before


class Precision(unittest.TestCase):
    def test_round_state(self):
        self.assertEqual(guards.round_state("72.374", "°F"), 72.4)
        self.assertEqual(guards.round_state(72.374, "°C"), 72.4)
        self.assertEqual(guards.round_state("55.0", "%"), 55)
        self.assertEqual(guards.round_state("54.6", "%"), 55)
        self.assertEqual(guards.round_state("3.14159", "kWh"), 3.14)
        self.assertEqual(guards.round_state("on"), "on")
        self.assertEqual(guards.round_state("unavailable", "°F"), "unavailable")
        self.assertIsNone(guards.round_state(None))

    def test_the_tool_result_is_rounded(self):
        ents = [{"entity_id": "sensor.t", "friendly_name": "Hall Temp", "state": "72.374", "attributes": {"unit_of_measurement": "°F"}},
                {"entity_id": "sensor.h", "friendly_name": "Hall Humidity", "state": "41.8", "attributes": {"unit_of_measurement": "%"}},
                {"entity_id": "climate.h", "friendly_name": "Hall", "state": "cool",
                 "attributes": {"current_temperature": 72.374, "temperature": 70.0, "hvac_action": "idle"}}]
        deps = CourageDeps(ha_states=lambda d: {"ok": True, "entities": [e for e in ents if e["entity_id"].startswith(d)]},
                           ha_call=None, presence=lambda: {}, camera_look=None, camera_scan=None)
        tools = CourageTools(deps)
        temp = json.loads(tools.execute("ha_get_states", {"domain": "sensor"}))["entities"]
        self.assertEqual([r["state"] for r in temp], [72.4, 42])
        clim = json.loads(tools.execute("ha_get_states", {"domain": "climate"}))["entities"][0]
        self.assertEqual((clim["current_temperature"], clim["temperature"], clim["hvac_action"]), (72.4, 70, "idle"))
        self.assertNotIn("72.374", json.dumps(temp))

    def test_an_answer_with_three_decimals_is_tidied(self):
        self.assertEqual(guards.tidy_numbers("It is 72.374°F inside."), "It is 72.4°F inside.")
        self.assertEqual(guards.tidy_numbers("It is 21.667 °C."), "It is 21.7 °C.")
        self.assertEqual(guards.tidy_numbers("12.5% of 80 is 10."), "12.5% of 80 is 10.")
        self.assertEqual(guards.tidy_numbers("It is 72°F."), "It is 72°F.")

    def test_end_to_end_a_long_decimal_never_reaches_the_person(self):
        llm = ScriptedLLM(tool_call("presence_now", {}), reply("It is 72.374°F in the hall."))
        agent, _ = make_agent(llm)
        self.assertEqual(run(agent, "How warm is the hall?")[-1]["content"], "It is 72.4°F in the hall.")


class Clock(unittest.TestCase):
    NOW = datetime(2026, 10, 14, 14, 4)

    def setUp(self):
        env = {k: v for k, v in os.environ.items() if k != "TZ"}
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(site.set_fallback_zone, None)
        site.set_fallback_zone(None)
        cfg = mock.patch.object(site, "load_cfg", return_value={})         # not this machine's config.json
        cfg.start()
        self.addCleanup(cfg.stop)
        site.SITE_TZ._seen = (-1e9, None)                                   # the live tzinfo remembers its zone for 5 s
        self.addCleanup(setattr, site.SITE_TZ, "_seen", (-1e9, None))

    def test_zone_resolution_order(self):
        site.set_fallback_zone(lambda: "America/Denver")
        self.assertEqual(site.tz_name({"server": {"timezone": "Europe/London"}}), "Europe/London")     # 1. config
        with mock.patch.dict(os.environ, {"TZ": "Asia/Tokyo"}):
            self.assertEqual(site.tz_name({}), "Asia/Tokyo")                                           # 2. TZ
            self.assertEqual(site.tz_name({"server": {"timezone": "Europe/London"}}), "Europe/London")
        self.assertEqual(site.tz_name({}), "America/Denver")                                           # 3. Home Assistant's own
        site.set_fallback_zone(lambda: "")
        self.assertEqual(site.tz_name({}), "")                                                         # 4. the machine (UTC in a container)
        site.set_fallback_zone(mock.Mock(side_effect=OSError("HA down")))
        self.assertEqual(site.tz_name({}), "")                                                         # an unreadable fallback is no zone

    @unittest.skipUnless(zoneinfo_available(), "no time zone database on this machine")
    def test_home_assistants_zone_is_used_when_nothing_else_is_set(self):
        site.set_fallback_zone(lambda: "Europe/London")
        self.assertEqual(datetime(2026, 7, 15, 12, tzinfo=site.local_tz({})).utcoffset().total_seconds(), 3600)
        self.assertEqual(datetime(2026, 7, 15, 12, tzinfo=site.SITE_TZ).utcoffset().total_seconds(), 3600)    # the live tzinfo too
        self.assertEqual(datetime(2026, 1, 15, 12, tzinfo=site.SITE_TZ).utcoffset().total_seconds(), 0)
        utc_now = datetime(2026, 7, 15, 12, tzinfo=__import__("datetime").timezone.utc)
        self.assertEqual(utc_now.astimezone(site.SITE_TZ).hour, 13)                                           # fromutc
        self.assertNotEqual(datetime.now(site.SITE_TZ).tzinfo, None)

    def test_a_log_handler_that_stamps_lines_with_the_site_zone_cannot_loop(self):
        """stonesage/server.py stamps every log line with the site zone; looking the zone up must never log in a way that asks for
        the zone again (the suite hung on exactly that in rc.10 development)."""
        import logging
        import threading

        class Stamp(logging.Handler):
            def emit(self, record):
                datetime.fromtimestamp(record.created, site.SITE_TZ)
        handler = Stamp()
        logger = logging.getLogger("stonesage.site")
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        site._warned.discard("Mars/Olympus_Mons")
        done = []

        def lookup():
            with mock.patch.dict(os.environ, {"TZ": "Mars/Olympus_Mons"}):
                site.SITE_TZ._seen = (-1e9, None)
                datetime.now(site.SITE_TZ)
                site.set_fallback_zone(mock.Mock(side_effect=OSError("HA down")))
                site.SITE_TZ._seen = (-1e9, None)
                datetime.now(site.SITE_TZ)
            done.append(True)
        t = threading.Thread(target=lookup, daemon=True)
        t.start()
        t.join(10)
        self.assertEqual(done, [True], "the zone lookup did not finish")

    def test_home_assistants_time_zone_is_read_from_its_config_once(self):
        from hearth.hass_client import HomeAssistantClient
        hass = HomeAssistantClient("http://ha.invalid:8123", "tok")
        calls = []

        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps({"time_zone": "Europe/Paris", "version": "2026.9"}).encode()
        with mock.patch("urllib.request.urlopen", side_effect=lambda req, timeout=0: calls.append(req.full_url) or Resp()):
            self.assertEqual(hass.time_zone(), "Europe/Paris")
            self.assertEqual(hass.time_zone(), "Europe/Paris")
        self.assertEqual(calls, ["http://ha.invalid:8123/api/config"])
        self.assertEqual(HomeAssistantClient("http://ha.invalid:8123", "").time_zone(), "")

    def test_reflex_phrasing_twelve_hour(self):
        for q in ("What time is it?", "what's the time", "Hey Computer, what time is it right now?", "Tell me the time please",
                  "what is the time"):
            self.assertEqual(guards.time_reflex(q, self.NOW, {}), "It's 2:04 PM.", q)
        self.assertEqual(guards.time_reflex("What's the date?", self.NOW, {}), "It's Wednesday, October 14, 2026.")
        self.assertEqual(guards.time_reflex("what day is it", self.NOW, {}), "It's Wednesday, October 14, 2026.")

    def test_reflex_follows_site_clock(self):
        cfg = {"server": {"clock": "24h"}}
        self.assertEqual(guards.time_reflex("What time is it?", self.NOW, cfg), "It's 14:04.")
        self.assertEqual(guards.time_reflex("what's the date", self.NOW, cfg), "It's Wednesday, 14 October 2026.")
        self.assertEqual(guards.time_reflex("What time is it?", datetime(2026, 1, 1, 0, 5), {}), "It's 12:05 AM.")

    def test_other_sentences_go_to_the_model(self):
        for q in ("What time is it in Tokyo?", "What time does the sun set?", "Is it time to leave?", "Turn on the light at 5",
                  "What time is Alex coming home?", "hello", ""):
            self.assertIsNone(guards.time_reflex(q, self.NOW, {}), q)

    def test_the_loop_answers_without_the_model(self):
        llm = ScriptedLLM()                                    # any model call raises
        agent, _ = make_agent(llm)
        events = run(agent, "What time is it?")
        self.assertEqual(llm.requests, [])
        self.assertRegex(events[-1]["content"], r"^It's \d{1,2}:\d\d (AM|PM)\.$")

    @unittest.skipUnless(zoneinfo_available(), "no time zone database on this machine")
    def test_the_reflex_is_in_the_house_zone_not_utc(self):
        with mock.patch.dict(os.environ, {"TZ": "Asia/Tokyo"}):
            got = guards.time_reflex("What time is it?", cfg={})
        want = site.clock(datetime.now(site.local_tz({"server": {"timezone": "Asia/Tokyo"}})), {})
        self.assertIn(got, ("It's %s." % want, "It's %s." % site.clock(datetime.now(site.local_tz({"server": {"timezone": "Asia/Tokyo"}})), {})))

    def test_the_presence_card_clock_uses_the_site_zone(self):
        from stonesage.computer import prompt
        with open(prompt.__file__, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("datetime.now(site.SITE_TZ)", src)
        with mock.patch.object(prompt.site, "SITE_TZ", mock.sentinel.zone), mock.patch.object(prompt, "datetime") as dt:
            dt.now.return_value = self.NOW
            card = prompt.build_presence_card({}, who=["Alex"])
        dt.now.assert_called_once_with(mock.sentinel.zone)
        self.assertIn("2:04 PM", card)


if __name__ == "__main__":
    unittest.main()
