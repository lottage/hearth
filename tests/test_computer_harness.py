import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_BACKEND = os.path.join(os.path.dirname(_HERE), "StoneSage", "backend")
for _cand in (_REPO_BACKEND, os.path.dirname(_HERE), "/opt/stonesage/backend"):
    if os.path.isdir(os.path.join(_cand, "stonesage")) and _cand not in sys.path:
        sys.path.insert(0, _cand)

import stonesage.agents as agents
import stonesage.computer as computer
import stonesage.courage as courage
from stonesage.computer.harness_state import TurnState, TurnStateMachine, validate_tool_args
from stonesage.computer.prestage import build_house_snapshot, read_prestage, write_prestage


class TestComputerHarness(unittest.TestCase):
    def test_rename_and_shims(self):
        self.assertEqual(agents.COMPUTER_ID, "courage-computer")
        self.assertIn("computer", agents.COMPUTER.aliases)
        self.assertIn("courage", agents.COMPUTER.aliases)
        self.assertIs(computer.ComputerAgent, courage.CourageAgent)
        self.assertIs(computer.ComputerTools, courage.CourageTools)

    def test_state_machine_blocks_question_action(self):
        fsm = TurnStateMachine()
        self.assertEqual(
            fsm.gate_tool("ha_get_states", {"ha_call"}, asked_question=True, direct_command=False, needs_approval=False),
            "allow",
        )
        self.assertEqual(fsm.state, TurnState.OBSERVE)
        self.assertEqual(
            fsm.gate_tool("ha_call", {"ha_call"}, asked_question=True, direct_command=False, needs_approval=True),
            "block_question",
        )
        self.assertEqual(fsm.state, TurnState.OBSERVE)

    def test_state_machine_approval_and_illegal_transition(self):
        fsm = TurnStateMachine()
        self.assertEqual(
            fsm.gate_tool("ha_call", {"ha_call"}, asked_question=False, direct_command=False, needs_approval=True),
            "require_approval",
        )
        self.assertEqual(fsm.state, TurnState.AWAITING_APPROVAL)
        with self.assertRaises(ValueError):
            fsm.transition(TurnState.EXECUTE)

    def test_validate_tool_args_coercion_and_missing(self):
        spec = {
            "function": {
                "name": "ha_call",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "domain": {"type": "string"},
                        "limit": {"type": "integer"},
                        "force": {"type": "boolean"},
                    },
                    "required": ["domain"],
                },
            }
        }
        cleaned, err = validate_tool_args("ha_call", {"domain": "light", "limit": "5", "force": "true"}, spec)
        self.assertIsNone(err)
        self.assertEqual(cleaned["limit"], 5)
        self.assertIs(cleaned["force"], True)

        _, err_missing = validate_tool_args("ha_call", {"limit": 5}, spec)
        self.assertIn("missing required argument", err_missing)

    def test_prestage_graceful_when_unavailable(self):
        self.assertFalse(write_prestage("redis://127.0.0.1:6399", "k", {"a": 1}, ttl_s=10))
        self.assertIsNone(read_prestage("redis://127.0.0.1:6399", "k"))


    def test_build_house_snapshot(self):
        snap = build_house_snapshot([
            {"entity_id": "light.porch", "state": "on", "attributes": {"friendly_name": "Porch Light"}},
            {"entity_id": "light.kitchen_unused", "state": "off", "attributes": {"friendly_name": "Unused"}},
            {"entity_id": "climate.nest", "state": "heat", "attributes": {"friendly_name": "Nest", "current_temperature": 69, "temperature": 71}},
            {"entity_id": "person.alex", "state": "home", "attributes": {"friendly_name": "Alex"}},
        ])
        self.assertEqual(len(snap["active_devices"]), 1)
        self.assertIn("Porch Light", snap["active_devices"][0])
        self.assertIn("Alex=home", snap["people"])
        self.assertIn("cur=69", snap["climate"][0])


    def test_web_search_tool(self):
        import json
        deps = computer.ComputerDeps(
            ha_states=lambda d=None: {"ok": True, "entities": []},
            ha_call=lambda d, s, data: {"ok": True},
            presence=lambda: {},
            camera_look=lambda *a, **kw: None,
            camera_scan=lambda *a, **kw: None,
            web_search=lambda q, n=5: {"ok": True, "source": "stub", "query": q, "results": [{"title": "T", "url": "https://example.com", "snippet": "S"}]},
        )
        tools = computer.ComputerTools(deps)
        names = [t["function"]["name"] for t in tools.openai_tools()]
        self.assertIn("web_search", names)
        out = json.loads(tools.execute("web_search", {"query": "llama.cpp release"}))
        self.assertTrue(out["ok"])
        self.assertEqual(out["results"][0]["title"], "T")


    def test_chunk_structured(self):
        from stonesage.computer.web_rag import chunk_structured
        doc = "# Intro\n\n" + ("Alpha paragraph. " * 20) + "\n\n# Details\n\n" + ("Beta paragraph. " * 20)
        chunks = chunk_structured(doc, max_chars=2400)
        self.assertEqual(len(chunks), 2)
        self.assertTrue(chunks[0].startswith("# Intro"))
        self.assertTrue(chunks[1].startswith("# Details"))


    def test_code_tools_and_compaction(self):
        import tempfile, pathlib as _pl
        from stonesage.computer.code_tools import code_edit, code_outline, code_read, code_search, resolve_safe_path
        from stonesage.computer.compaction import compact_messages
        from stonesage.computer.tool_router import DeferredToolState, keyword_tool_search

        with tempfile.TemporaryDirectory() as td:
            p = _pl.Path(td) / "sample.py"
            p.write_text("def hello():\n    return 1\n", encoding="utf-8")
            self.assertIsNone(resolve_safe_path("/etc/passwd", [td]))
            out = code_outline(str(p), [td])
            self.assertTrue(out["ok"])
            self.assertEqual(out["symbols"][0]["name"], "hello")
            rd = code_read(str(p), [td], 1, 10)
            self.assertIn("def hello():", rd["content"])
            sr = code_search("hello", [td])
            self.assertTrue(sr["ok"] and len(sr["matches"]) == 1)
            ed = code_edit(str(p), "return 1", "return 2", [td])
            self.assertTrue(ed["ok"])
            self.assertIn("return 2", p.read_text(encoding="utf-8"))

        msgs = [{"role": "system", "content": "sys"}] + [
            {"role": "user" if i % 2 == 0 else "assistant", "content": "x" * 2000}
            for i in range(10)
        ]
        compacted = compact_messages(msgs, threshold_chars=5000, keep_recent=4)
        self.assertLess(len(compacted), len(msgs))
        self.assertIn("[Compacted earlier conversation]", compacted[1]["content"])

        dt = DeferredToolState()
        dt.unlock(["code_outline"])
        self.assertIn("code_outline", dt.active_names(["ha_call", "code_outline", "code_edit"]))
        self.assertNotIn("code_edit", dt.active_names(["ha_call", "code_outline", "code_edit"]))
        kw = keyword_tool_search("outline", {"code_outline": {"description": "List AST symbols"}, "ha_call": {"description": "Toggle light"}})
        self.assertEqual(kw[0]["name"], "code_outline")


    def test_anti_punt_and_weather(self):
        from stonesage.computer.agent import ANTI_PUNT_RE
        self.assertIsNotNone(ANTI_PUNT_RE.search("The temperature is not explicitly listed in the search results. You can check AccuWeather."))
        self.assertIsNotNone(ANTI_PUNT_RE.search("Would you like me to look up the current temperature?"))
        self.assertIsNone(ANTI_PUNT_RE.search("It is 32 degrees in Murphy, NC."))


    def test_run_command_and_skills_mem(self):
        import json, tempfile, pathlib as _pl
        from stonesage.computer.code_tools import is_readonly_command
        from stonesage.computer.skills_mem import SkillMemory, TurnScratchpad

        self.assertTrue(is_readonly_command("python3 -m unittest -v tests/test_computer_harness.py"))
        self.assertTrue(is_readonly_command("git status"))
        self.assertFalse(is_readonly_command("systemctl restart stonesage.service"))

        with tempfile.TemporaryDirectory() as td:
            sp = str(_pl.Path(td) / "skills.json")
            deps = computer.ComputerDeps(
                ha_states=lambda d=None: {"ok": True, "entities": []},
                ha_call=lambda d, s, data: {"ok": True},
                presence=lambda: {},
                camera_look=lambda *a, **kw: None,
                camera_scan=lambda *a, **kw: None,
                workspace_roots=[td],
                skills_path=sp,
            )
            tools = computer.ComputerTools(deps)
            self.assertFalse(tools.needs_approval("run_command", {"command": "ls -la"}))
            self.assertTrue(tools.needs_approval("run_command", {"command": "systemctl restart stonesage"}))
            res = json.loads(tools.execute("run_command", {"command": "ls"}))
            self.assertTrue(res["ok"])

            p_res = json.loads(tools.execute("plan_update", {"steps": [{"title": "Read file", "status": "done"}]}))
            self.assertTrue(p_res["ok"])
            s_res = json.loads(tools.execute("save_runbook", {"trigger": "run stonesage tests", "procedure": "python3 -m unittest -v"}))
            self.assertTrue(s_res["ok"])
            sm = SkillMemory(sp)
            self.assertIn("python3 -m unittest", sm.format_card("how to run stonesage tests"))


    def test_diff_undo_scheduler_and_vision(self):
        import json, tempfile, pathlib as _pl
        from stonesage.computer.code_tools import code_edit, code_undo, preview_diff, workspace_context_card
        from stonesage.computer.scheduler import TaskScheduler

        with tempfile.TemporaryDirectory() as td:
            p = _pl.Path(td) / "mod.py"
            p.write_text("def f():\n    return 1\n", encoding="utf-8")
            diff = preview_diff(str(p), "return 1", "return 2", [td])
            self.assertIn("-    return 1", diff)
            self.assertIn("+    return 2", diff)
            ed = code_edit(str(p), "return 1", "return 2", [td], checkpoint_dir=str(_pl.Path(td) / "cp"))
            self.assertTrue(ed["ok"] and ed["syntax_ok"])
            un = code_undo(str(p), [td])
            self.assertTrue(un["ok"])
            self.assertIn("return 1", p.read_text(encoding="utf-8"))

            (_pl.Path(td) / "AGENTS.md").write_text("Always run pytest.", encoding="utf-8")
            wc = workspace_context_card([td])
            self.assertIn("Always run pytest.", wc)

            sched = TaskScheduler(str(_pl.Path(td) / "sched.json"))
            add = sched.add("check filter", delay_minutes=0.0001)
            self.assertTrue(add["ok"])
            delivered = []
            import time as _time
            _time.sleep(0.02)
            count = sched.tick(lambda msg, tgt: delivered.append(msg))
            self.assertEqual(count, 1)
            self.assertEqual(delivered, ["check filter"])

        deps = computer.ComputerDeps(
            ha_states=lambda d=None: {"ok": True, "entities": []},
            ha_call=lambda d, s, data: {"ok": True},
            presence=lambda: {},
            camera_look=lambda *a, **kw: None,
            camera_scan=lambda *a, **kw: None,
        )
        ag = computer.ComputerAgent(
            computer.ComputerTools(deps),
            "http://127.0.0.1:8001/v1",
            post=lambda url, body, to: {"choices": [{"message": {"content": "red error banner"}}]},
            vision_url="http://127.0.0.1:8004/v1",
        )
        norm = ag._normalize_message({"role": "user", "content": [
            {"type": "text", "text": "what is this?"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
        ]})
        self.assertIn("[Attached image 1: red error banner]", norm["content"])
        norm2 = ag._normalize_message({"role": "user", "content": "what does this image say?", "images": ["data:image/png;base64,BBB"]})
        self.assertIn("[Attached image 1: red error banner]", norm2["content"])
        self.assertNotIn("images", norm2)


    def test_agent_run_end_to_end(self):
        import tempfile, pathlib as _pl
        with tempfile.TemporaryDirectory() as td:
            sp = str(_pl.Path(td) / "skills.json")
            deps = computer.ComputerDeps(
                ha_states=lambda d=None: {"ok": True, "entities": []},
                ha_call=lambda d, s, data: {"ok": True},
                presence=lambda: {},
                camera_look=lambda *a, **kw: None,
                camera_scan=lambda *a, **kw: None,
                workspace_roots=[td],
                skills_path=sp,
            )
            ag = computer.ComputerAgent(
                computer.ComputerTools(deps),
                "http://127.0.0.1:8001/v1",
                post=lambda url, body, to: {"choices": [{"message": {"content": "Hey there!"}}], "usage": {"completion_tokens": 3}},
                prestage_fn=lambda: "LIVE PRESTAGED STATE (Valkey):\nActive devices: none on",
            )
            events = list(ag.run([{"role": "user", "content": "hi"}], session_id="test"))
            finals = [e for e in events if e.get("type") == "final"]
            self.assertEqual(len(finals), 1)
            self.assertEqual(finals[0]["content"], "Hey there!")


    def test_screenshot_camera_guard(self):
        from stonesage.computer.agent import CAMERA_HINT_RE, SCREENSHOT_QUERY_RE
        self.assertTrue(SCREENSHOT_QUERY_RE.search("do you see anything in this screenshot"))
        self.assertFalse(CAMERA_HINT_RE.search("do you see anything in this screenshot"))
        self.assertTrue(CAMERA_HINT_RE.search("check the kitchen camera screenshot"))


    def test_followup_and_history_image_skip(self):
        from stonesage.computer.agent import FRESH_FACTS, fresh_facts
        self.assertIn("follow-up about the previous reply", FRESH_FACTS)
        self.assertIn("follow-up about the previous reply", fresh_facts(["memory_search"]))

        vision_calls = []
        deps = computer.ComputerDeps(
            ha_states=lambda d=None: {"ok": True, "entities": []},
            ha_call=lambda d, s, data: {"ok": True},
            presence=lambda: {},
            camera_look=lambda *a, **kw: None,
            camera_scan=lambda *a, **kw: None,
        )
        ag = computer.ComputerAgent(
            computer.ComputerTools(deps),
            "http://127.0.0.1:8001/v1",
            post=lambda url, body, to: vision_calls.append(url) or {"choices": [{"message": {"content": "ok"}}]},
            vision_url="http://127.0.0.1:8004/v1",
        )
        msgs = ag._build_messages([
            {"role": "user", "content": "", "images": ["data:image/png;base64,AAA"]},
            {"role": "assistant", "content": "It shows a backend error."},
            {"role": "user", "content": "what do you think it is"},
        ])
        self.assertEqual(vision_calls, [])
        self.assertTrue(any(m.get("content") == "It shows a backend error." for m in msgs))


    def test_pronoun_continuity_and_recall(self):
        from stonesage.computer.agent import FRESH_FACTS, fresh_facts
        from stonesage.computer.prompt import PERSONA
        self.assertNotIn("not from earlier replies", FRESH_FACTS)
        self.assertNotIn("not from earlier replies", fresh_facts(["ha_get_states"]))
        self.assertIn("Resolve", PERSONA.replace("resolve", "Resolve"))


    def test_web_chat_preserves_code_blocks(self):
        deps = computer.ComputerDeps(
            ha_states=lambda d=None: {"ok": True, "entities": []},
            ha_call=lambda d, s, data: {"ok": True},
            presence=lambda: {},
            camera_look=lambda *a, **kw: None,
            camera_scan=lambda *a, **kw: None,
        )
        code_reply = "Here:\n\n```python\n# comment\nprint(1)\n```"
        ag = computer.ComputerAgent(
            computer.ComputerTools(deps),
            "http://127.0.0.1:8001/v1",
            post=lambda url, body, to: {"choices": [{"message": {"content": code_reply}}], "usage": {"completion_tokens": 5}},
        )
        evs = list(ag.run([{"role": "user", "content": "script"}], session_id="owner:session_1"))
        finals = [e for e in evs if e.get("type") == "final"]
        self.assertIn("```python", finals[0]["content"])
        self.assertIn("# comment", finals[0]["content"])


    def test_bitemporal_memory_and_ws_snapshot(self):
        from stonesage.computer.memory import ConversationMemory, WorkingMemoryBlocks
        from stonesage.computer.prestage import build_house_snapshot

        snap = build_house_snapshot(
            [{"entity_id": "light.porch", "state": "on", "attributes": {"friendly_name": "Porch"}}],
            recent_events=["Porch: off->on"],
        )
        self.assertEqual(snap["recent_changes"], ["Porch: off->on"])

        mem = ConversationMemory(None, embed=lambda ts: [[1.0, 0.0] for _ in ts], llm=lambda p: '{"notes": []}')
        mem.notes = [
            {"id": "1", "text": "Old fact", "at": 1.0, "vec": [1.0, 0.0], "invalidated_at": 2.0},
            {"id": "2", "text": "Current fact", "at": 3.0, "vec": [1.0, 0.0]},
        ]
        recalled = mem.recall("fact")
        self.assertEqual([n["text"] for n in recalled], ["Current fact"])

        wm = WorkingMemoryBlocks("redis://127.0.0.1:6399")
        self.assertEqual(wm.list_blocks(), {})

    def test_background_worker_and_specs(self):
        from stonesage.computer.bg_worker import BackgroundWorker
        from stonesage.computer.tools import ComputerDeps, ComputerTools

        deps = ComputerDeps(ha_states=lambda *a: [], ha_call=lambda *a: {}, presence=lambda *a: {}, camera_look=lambda *a: {}, camera_scan=lambda *a: {}, worker_url="http://127.0.0.1:8002/v1")
        bg = BackgroundWorker("http://127.0.0.1:8002/v1")
        deps.bg_worker = bg
        tools = ComputerTools(deps)
        bg.tools = tools
        names = {t["function"]["name"] for t in tools.openai_tools()}
        self.assertIn("background_task", names)
        self.assertIn("background_status", names)
        bad = bg.enqueue("")
        self.assertFalse(bad["ok"])
        self.assertEqual(bg.format_card(), "")

    def test_rolling_context_compilation(self):
        from stonesage.computer.compaction import compile_older_history
        older = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"Turn {i} details"} for i in range(6)]
        s1 = compile_older_history(older, llm_url="")
        self.assertIn("Turn 0", s1)
        s2 = compile_older_history(older, llm_url="")
        self.assertEqual(s1, s2)

    def test_hybrid_bm25_html_archive_and_agent_md(self):
        from stonesage.computer.sparse_bm25 import encode_bm25, encode_bm25_query
        from stonesage.computer.rerank import rerank_items
        from stonesage.archive_ingest import parse_html_sections, generate_context_header
        from stonesage.computer.agent import load_agent_md

        d = encode_bm25("BMW VIN WBA3B3C51EJ981681 light.living_room_lamp")
        q = encode_bm25_query("WBA3B3C51EJ981681")
        self.assertTrue(set(q["indices"]).issubset(set(d["indices"])))

        items = [{"text": "a"}, {"text": "b"}]
        self.assertEqual(len(rerank_items("q", items, rerank_url="")), 2)

        html = "<html><head><title>Saved Guide</title><script>bad()</script></head><body><nav>menu</nav><h1>Setup</h1><p>Use port 8005 for reranking.</p></body></html>"
        title, secs = parse_html_sections(html)
        self.assertEqual(title, "Saved Guide")
        self.assertTrue(any("8005" in body and "bad()" not in body and "menu" not in body for _, body in secs))
        self.assertIn("Source: Saved Guide", generate_context_header("Saved Guide", "Setup", "body"))

        amd = load_agent_md()
        self.assertGreater(len(amd), 100)
        self.assertLessEqual(len(amd), 1000)
        # Also verify explicit missing path still falls back cleanly on any workstation/CI runner
        amd_fallback = load_agent_md("/nonexistent/workstation/path/AGENT.md")
        self.assertGreater(len(amd_fallback), 100)
        self.assertLessEqual(len(amd_fallback), 1000)
        self.assertEqual(load_agent_md("/nonexistent/workstation/path/AGENT.md", fallback=False), "")

    def test_compaction_atomic_tool_call_boundary_and_tool_digest(self):
        from stonesage.computer.compaction import _deterministic_summary, compact_messages

        # Build a conversation where naive messages[-4:] lands right inside a 3-tool call batch
        assistant_batch = {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "tc_1", "type": "function", "function": {"name": "ha_get_states", "arguments": '{"domain":"light"}'}},
                {"id": "tc_2", "type": "function", "function": {"name": "presence_now", "arguments": "{}"}},
                {"id": "tc_3", "type": "function", "function": {"name": "weather_now", "arguments": '{"location":"TestCity"}'}},
            ],
        }
        earlier_batch = {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "tc_0", "type": "function", "function": {"name": "memory_search", "arguments": '{"query":"car"}'}},
            ],
        }
        msgs = [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "check my notes " + ("a" * 2000)},
            earlier_batch,
            {"role": "tool", "tool_call_id": "tc_0", "content": "Vehicle VIN 123456 stored in archive " + ("b" * 2000)},
            {"role": "assistant", "content": "Found your car note. " + ("c" * 1500)},
            {"role": "user", "content": "now check lights, presence, and weather"},
            assistant_batch,
            {"role": "tool", "tool_call_id": "tc_1", "content": '{"ok": true, "entities": ["light.porch=on"]}'},
            {"role": "tool", "tool_call_id": "tc_2", "content": '{"ok": true, "gps": {"alex": "home"}}'},
            {"role": "tool", "tool_call_id": "tc_3", "content": '{"ok": true, "temp_f": 64}'},
            {"role": "assistant", "content": "Porch is on, Alex is home, 64F."},
        ]
        # Naive messages[-4:] would start at tc_1 ('role': 'tool'), orphaning tc_1..tc_3 from assistant_batch!
        compacted = compact_messages(msgs, llm_url="", threshold_chars=3000, keep_recent=4)
        self.assertEqual(compacted[0]["role"], "system")
        self.assertIn("[Compacted earlier conversation]", compacted[1]["content"])
        # Tool findings from earlier_batch MUST appear in the deterministic summary instead of being dropped
        self.assertIn("- tool(memory_search): Vehicle VIN 123456", compacted[1]["content"])
        # tail[0] (compacted[2]) MUST be the parent assistant[tool_calls], NEVER an orphaned role=='tool'
        self.assertNotEqual(compacted[2].get("role"), "tool")
        self.assertEqual(compacted[2], assistant_batch)
        tail_roles = [m["role"] for m in compacted[2:]]
        self.assertEqual(tail_roles, ["assistant", "tool", "tool", "tool", "assistant"])

        # Direct _deterministic_summary check with named and tool_call_id tool messages
        digest = _deterministic_summary([
            earlier_batch,
            {"role": "tool", "tool_call_id": "tc_0", "content": "<think>hidden</think>Found 3 sensors online"},
        ])
        self.assertIn("- tool(memory_search): Found 3 sensors online", digest)
        self.assertNotIn("<think>", digest)

    def test_prompt_cache_core_tool_ordering_and_it_is_question_guard(self):
        from hearth import reflex
        from stonesage.computer.tool_router import CORE_TOOL_ORDER, DeferredToolState, order_openai_tools
        from stonesage.computer.tools import is_question

        # 1. Canonical CORE_TOOL_ORDER first, then unlocked deferred tools sorted alphabetically
        dt = DeferredToolState()
        dt.unlock(["proxmox_status", "code_outline", "archive_search"])
        universe = [
            "proxmox_status",
            "tool_search",
            "code_outline",
            "ha_call",
            "web_search",
            "ha_get_states",
            "code_edit",
            "memory_search",
            "camera_look",
            "presence_now",
        ]
        ordered = dt.active_names(universe)
        expected_core = [n for n in CORE_TOOL_ORDER if n in universe]
        self.assertEqual(ordered[: len(expected_core)], expected_core)
        self.assertEqual(ordered[len(expected_core) :], ["code_outline", "proxmox_status"])

        schemas = [{"type": "function", "function": {"name": n}} for n in universe]
        ordered_schemas = [s["function"]["name"] for s in order_openai_tools(schemas, dt)]
        self.assertEqual(ordered_schemas, expected_core + ["code_outline", "proxmox_status"])

        # 2. Parakeet STT "It is ..." question-guard hardening
        for q in (
            "It is Alex home",
            "It is Alex home?",
            "It's Bella outside",
            "It is Sam awake",
            "It is anyone in the kitchen",
            "It is the cat outside",
            "It is the kitchen light on",
            "It is the front door locked?",
            "It's the garage door closed",
            "It is the porch switch off",
            "It is the gate open",
            "It is the back door unlocked",
        ):
            self.assertTrue(is_question(q), f"Expected question: {q!r}")
            self.assertIsNone(reflex.parse(q), f"Reflex must not fire on STT question: {q!r}")

        for non_q in (
            "It is cold in here",
            "It is hot outside",
            "It is dark in the kitchen",
            "It's freezing in the bedroom",
            "turn on the light",
            "switch off the porch light",
            "Can you turn on the kitchen light",
            "It is the kitchen light on, please turn it off",
        ):
            self.assertFalse(is_question(non_q), f"Must NOT classify as question: {non_q!r}")

    def test_heavy_mode_default_model_watchdog_and_voice_fallback(self):
        from stonesage.routes.cluster_discovery import (
            DEFAULT_HEAVY_MODEL,
            FALLBACK_CPU_MODEL,
            HeavyModeManager,
        )

        clock_now = [1000.0]
        unit_calls = []
        running_models = [[DEFAULT_HEAVY_MODEL]]

        mgr = HeavyModeManager(
            config_fn=lambda: {"cluster": {"coordinator_url": "http://10.0.0.5:8001/v1", "llama_swap_url": "http://10.0.0.5:8090"}},
            systemctl_fn=lambda verb, unit: (unit_calls.append((verb, unit)) or {"ok": True}),
            http_ok_fn=lambda url: False,
            agent_if_built_fn=lambda: None,
            get_agent_fn=lambda: None,
            lease_if_any_fn=lambda: None,
            clock=lambda: clock_now[0],
            sleep=lambda s: None,
        )
        mgr.running_swap_models = lambda: list(running_models[0])

        self.assertEqual(mgr.status()["model"], "qwen35-35b-opus-abliterated")
        self.assertNotEqual(mgr.status()["model"], "qwen4-35b-a3b-abliterated")

        # Simulate active Heavy Mode and verify CPU fallback brain + idle auto-revert
        mgr.state.update(enabled=True, started_at=1000.0, expires_at=2800.0, model=DEFAULT_HEAVY_MODEL)
        fb = mgr.fallback_brain(prefer_cpu=True)
        self.assertIsNotNone(fb)
        self.assertEqual(fb["model"], FALLBACK_CPU_MODEL)
        self.assertEqual(fb["url"], "http://10.0.0.5:8090/v1")

        # Idle unload after grace period auto-reverts engines
        clock_now[0] = 1120.0
        running_models[0] = []
        reason = mgr.watchdog_tick()
        self.assertEqual(reason, "idle_unloaded")
        self.assertFalse(mgr.status()["enabled"])
        self.assertIn(("start", "llama-coordinator.service"), unit_calls)


if __name__ == "__main__":
    unittest.main()
