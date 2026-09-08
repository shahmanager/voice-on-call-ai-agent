"""Offline tests for the Gemini Live S2S path — no network, no google-genai, fake provider only.

These are the automated acceptance tests for the S2S build (handoff §7 Slice 1/2/3): tool allowlist
and fail-closed grounding, the danger override, the native system instruction, the event controller,
and the text checkpoint / handover. The real live call is tested by a human; everything decidable
without audio is decided here.
"""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import oncall_kb
import grounded_tools
import gemini_live
from context_checkpoint import CallCheckpoint, handover_payload, ready_for_handover, update_summary
from gemini_live import GeminiLiveController, GeminiLiveConfig, build_system_instruction
from grounded_tools import GroundedToolDispatcher, ToolDispatchError
from oncall_session import CallSession


def _seed(db: Path, tenant: str = "bop") -> None:
    oncall_kb.initialize_kb_schema(db)
    oncall_kb.ingest_text(
        db, tenant_id=tenant, device_family="bentsai", doc_title="BENTSAI B10 manual",
        text=("Faded or patchy print\n"
              "If the print is faded, clean the cartridge nozzles by wiping them gently with a "
              "lint free cloth, then run a test print before adjusting anything else.\n"))
    oncall_kb.register_device(db, tenant_id=tenant, model="BENTSAI B10",
                              display_name="BENTSAI B10", device_family="bentsai")


class ToolSchemaTests(unittest.TestCase):
    def test_allowlist_matches_schemas_and_is_read_only(self):
        names = {t["name"] for t in grounded_tools.TOOL_SCHEMAS}
        self.assertEqual(names, grounded_tools.ALLOWED_TOOLS)
        self.assertEqual(names, {"search_printer_knowledge", "diagnose_printer"})
        # Phase 1 is read-only: no order/ticket write tool is exposed to the model.
        self.assertNotIn("log_order", names)
        self.assertNotIn("raise_ticket", names)


class DispatcherTests(unittest.TestCase):
    def test_search_hit_returns_cited_passages(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "kb.db"; _seed(db)
            d = GroundedToolDispatcher(db, tenant_id="bop", device_family="bentsai")
            out = asyncio.run(d.dispatch("search_printer_knowledge", {"query": "faded print"}))
            self.assertTrue(out["found"])
            self.assertTrue(out["passages"] and out["passages"][0]["text"])
            self.assertTrue(out["evidence_ids"])

    def test_search_miss_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "kb.db"; _seed(db)
            d = GroundedToolDispatcher(db, tenant_id="bop", device_family="bentsai")
            out = asyncio.run(d.dispatch("search_printer_knowledge",
                                         {"query": "quantum flux capacitor replacement"}))
            self.assertFalse(out["found"])
            self.assertIn("not in the manuals", out["say"].lower())
            self.assertNotIn("passages", out)          # nothing invented

    def test_search_is_tenant_scoped(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "kb.db"; _seed(db, tenant="bop")
            d_other = GroundedToolDispatcher(db, tenant_id="other", device_family="bentsai")
            out = asyncio.run(d_other.dispatch("search_printer_knowledge", {"query": "faded print"}))
            self.assertFalse(out["found"])            # another tenant sees nothing

    def test_diagnose_danger_bypasses_kb(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "kb.db"; _seed(db)
            d = GroundedToolDispatcher(db, tenant_id="bop", device_family="bentsai")
            out = asyncio.run(d.dispatch("diagnose_printer",
                                         {"symptom": "there is smoke and a burning smell"}))
            self.assertTrue(out.get("danger"))
            self.assertIn("unplug", out["next_step"].lower())

    def test_unknown_tool_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "kb.db"; _seed(db)
            d = GroundedToolDispatcher(db, tenant_id="bop")
            with self.assertRaises(ToolDispatchError):
                asyncio.run(d.dispatch("delete_all_orders", {}))


class SystemInstructionTests(unittest.TestCase):
    def test_native_instruction_uses_tools_not_tags(self):
        text = build_system_instruction(device="BENTSAI B10")
        self.assertIn("Shubh", text)
        self.assertIn("search_printer_knowledge", text)     # native tool guidance
        self.assertNotIn("[[ACTION", text)                  # no cascade tag protocol
        self.assertIn("unplug", text.lower())               # safety survives
        self.assertIn("Never guess", text)

    def test_cascade_instruction_still_has_tags(self):
        from oncall_persona import DEFAULT_PERSONA
        cascade = DEFAULT_PERSONA.system_prompt(native_tools=False)
        self.assertIn("[[ACTION", cascade)                  # cascade path unchanged


class ConfigTests(unittest.TestCase):
    def test_from_env_reads_knobs(self):
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "k", "GEMINI_LIVE_MODEL": "m",
                                     "GEMINI_LIVE_VOICE": "Puck", "ONCALL_CONTEXT_MODE": "text_only_strict"},
                        clear=False):
            c = GeminiLiveConfig.from_env()
            self.assertTrue(c.configured)
            self.assertEqual(c.voice, "Puck")
            self.assertEqual(c.context_mode, "text_only_strict")

    def test_unconfigured_without_key(self):
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "", "GEMINI_API_KEY": ""}, clear=False):
            self.assertFalse(GeminiLiveConfig.from_env().configured)

    def test_gemini_api_key_alias_configures_live(self):
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "", "GEMINI_API_KEY": "k"}, clear=False):
            self.assertTrue(GeminiLiveConfig.from_env().configured)

    def test_cycle_knob_defaults_and_reads(self):
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "k", "ONCALL_CONTEXT_MODE": "cycle"},
                        clear=False):
            os.environ.pop("ONCALL_CYCLE_TOKENS", None)
            self.assertEqual(GeminiLiveConfig.from_env().cycle_tokens, 2500)  # sweep-best default
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "k", "ONCALL_CYCLE_TOKENS": "3000"},
                        clear=False):
            self.assertEqual(GeminiLiveConfig.from_env().cycle_tokens, 3000)


class CycleDecisionTests(unittest.IsolatedAsyncioTestCase):
    """Guard the CYCLE trigger: a mis-set threshold either never recycles (cost never drops, the
    ~Rs 4.5/min bug we built this to fix) or recycles every turn (audio dropped so aggressively the
    call stutters). Exercises the real pipecat subclass with the socket + metrics stubbed, so the
    decision — and clearing the resume handle so the reseed is TEXT, not a resumed AUDIO session —
    is asserted without a live call."""

    def _service(self):
        # The subclass only exists on the live path (pipecat[google]); skip cleanly if absent.
        try:
            import pipecat.services.google.gemini_live.llm  # noqa: F401
        except Exception as exc:  # pragma: no cover - offline dev box without voice deps
            self.skipTest(f"pipecat[google] not installed: {exc}")
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "dummy-no-connect",
                                     "ONCALL_CONTEXT_MODE": "cycle", "ONCALL_CYCLE_TOKENS": "2500"},
                        clear=False):
            cfg = GeminiLiveConfig.from_env()
            svc = gemini_live.build_live_service(cfg, build_system_instruction(device="W108"))
        self.reconnects = []

        async def _fake_reconnect():
            # Record the handle value AT reconnect time — cycling must have cleared it to None so a
            # FRESH (text-seeded) session opens instead of resuming the audio one.
            self.reconnects.append(svc._session_resumption_handle)

        async def _noop_metrics(_tokens):
            return None

        svc._reconnect = _fake_reconnect
        svc.start_llm_usage_metrics = _noop_metrics
        svc.create_task = lambda coro, *a, **k: asyncio.ensure_future(coro)
        svc._session = object()          # truthy: "connected"
        svc._disconnecting = False
        svc._session_resumption_handle = "resume-handle-abc"
        return svc

    @staticmethod
    def _usage(prompt_tokens):
        import types as _t
        return _t.SimpleNamespace(usage_metadata=_t.SimpleNamespace(
            prompt_token_count=prompt_tokens, response_token_count=10, total_token_count=prompt_tokens + 10,
            cached_content_token_count=0, thoughts_token_count=0,
            prompt_tokens_details=None, response_tokens_details=None, cache_tokens_details=None))

    async def test_below_threshold_does_not_cycle(self):
        svc = self._service()
        await svc._handle_msg_usage_metadata(self._usage(1000))
        await asyncio.sleep(0.02)
        self.assertEqual(self.reconnects, [])
        self.assertFalse(svc._cycling)

    async def test_crossing_threshold_recycles_with_handle_cleared(self):
        svc = self._service()
        await svc._handle_msg_usage_metadata(self._usage(2600))
        await asyncio.sleep(0.02)
        self.assertEqual(len(self.reconnects), 1)          # cycled exactly once
        self.assertIsNone(self.reconnects[0])              # fresh session, not a resumed audio one
        self.assertEqual(svc._cycles, 1)
        self.assertFalse(svc._cycling)                     # flag reset so the next turn can cycle again

    async def test_reentrancy_guard_blocks_double_cycle(self):
        svc = self._service()
        svc._cycling = True                                # a cycle already in flight
        await svc._handle_msg_usage_metadata(self._usage(9999))
        await asyncio.sleep(0.02)
        self.assertEqual(self.reconnects, [])              # no second, overlapping recycle


class ControllerTests(unittest.TestCase):
    def _controller(self, db):
        session = CallSession(tenant_id="bop", call_id="c1", device_family="bentsai")
        disp = GroundedToolDispatcher(db, tenant_id="bop", device_family="bentsai")
        cp = CallCheckpoint(tenant_id="bop", call_id="c1")
        return GeminiLiveController(session, disp, cp), session, cp

    def test_function_call_records_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "kb.db"; _seed(db)
            ctrl, _, cp = self._controller(db)
            out = asyncio.run(ctrl.handle_function_call("search_printer_knowledge",
                                                        {"query": "faded print"}))
            self.assertTrue(out["found"])
            self.assertTrue(cp.evidence_ids)               # evidence flowed into the checkpoint

    def test_interruption_advances_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "kb.db"; _seed(db)
            ctrl, session, _ = self._controller(db)
            before = session.generation
            ctrl.handle_interruption()
            self.assertNotEqual(session.generation, before)

    def test_danger_transcript_forces_safety_reply(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "kb.db"; _seed(db)
            ctrl, _, _ = self._controller(db)
            self.assertIsNone(ctrl.on_input_transcript("my print is a bit ", final=False))
            reply = ctrl.on_input_transcript("faded, and now there is smoke", final=True)
            self.assertIsNotNone(reply)
            self.assertIn("unplug", reply.lower())

    def test_records_turn_into_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "kb.db"; _seed(db)
            ctrl, _, cp = self._controller(db)
            ctrl.on_input_transcript("my b ten print is faded", final=True)
            ctrl.on_output_transcript("Try wiping the nozzles gently.", final=True)
            self.assertEqual(len(cp.recent_turns), 1)
            self.assertEqual(cp.recent_turns[0][0], "my b ten print is faded")


class CheckpointTests(unittest.TestCase):
    def test_recent_turns_bounded(self):
        cp = CallCheckpoint(tenant_id="bop", call_id="c1")
        for i in range(6):
            cp.record_turn(f"q{i}", f"a{i}", max_turns=4)
        self.assertEqual(len(cp.recent_turns), 4)
        self.assertEqual(cp.recent_turns[0][0], "q2")      # oldest dropped

    def test_handover_payload_continues_without_regreeting(self):
        cp = CallCheckpoint(tenant_id="bop", call_id="c1", device_model="BENTSAI B10",
                            problem="faded print", evidence_ids=["BENTSAI B10 manual p1"])
        cp.record_turn("my print is faded", "Try cleaning the nozzles.")
        text = handover_payload(build_system_instruction(), cp)
        self.assertIn("do NOT greet again", text)
        self.assertIn("BENTSAI B10", text)
        self.assertIn("faded print", text)

    def test_ready_for_handover_guard(self):
        self.assertTrue(ready_for_handover(tool_running=False, audio_queued=False, transcripts_final=True))
        self.assertFalse(ready_for_handover(tool_running=True, audio_queued=False, transcripts_final=True))
        self.assertFalse(ready_for_handover(tool_running=False, audio_queued=True, transcripts_final=True))

    def test_update_summary_is_bounded(self):
        turns = [(f"caller line {i}", f"agent line {i}") for i in range(50)]
        s = update_summary("", turns, max_chars=300)
        self.assertLessEqual(len(s), 301)


class FakeProviderTests(unittest.TestCase):
    """A fake Live provider replays a scripted event stream into the controller (no audio, no API)."""

    def test_scripted_call_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "kb.db"; _seed(db)
            session = CallSession(tenant_id="bop", call_id="c1", device_family="bentsai")
            disp = GroundedToolDispatcher(db, tenant_id="bop", device_family="bentsai")
            cp = CallCheckpoint(tenant_id="bop", call_id="c1")
            ctrl = GeminiLiveController(session, disp, cp)

            async def run():
                spoken = []
                # caller speaks
                danger = ctrl.on_input_transcript("my BENTSAI B ten is printing faded", final=True)
                self.assertIsNone(danger)
                # Gemini proposes a grounded search, gets a compact result
                result = await ctrl.handle_function_call("search_printer_knowledge",
                                                         {"query": "faded print", "device_family": "bentsai"})
                self.assertTrue(result["found"])
                # Gemini speaks the grounded answer
                ctrl.on_output_transcript("Sure — wipe the cartridge nozzles gently, then test print.",
                                          final=True)
                spoken.append("answer")
                # caller barges in
                token_before = session.generation
                ctrl.handle_interruption()
                self.assertNotEqual(session.generation, token_before)
                return spoken

            spoken = asyncio.run(run())
            self.assertEqual(spoken, ["answer"])
            self.assertEqual(len(cp.recent_turns), 1)
            self.assertTrue(cp.evidence_ids)


if __name__ == "__main__":
    unittest.main()
