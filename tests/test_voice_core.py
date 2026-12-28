import asyncio
import base64
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import oncall_kb
import oncall_engineer
import oncall_reranker
import agent_toolkit
import voice_pipecat
from agent_runtime import ApprovalRequired
from oncall_persona import AcknowledgementPolicy, DEFAULT_PERSONA, action_confirmation_line
from oncall_session import CallCapacityError, CallSession, SessionRegistry
from reasoner import (ClauseAggregator, OpenAICompatibleReasoner, ReasonerConfig, SpokenTurnStream,
                      extract_actions, normalize_for_speech)
from vobiz_serializer import VobizProtocol, VobizProtocolError


class VobizProtocolTests(unittest.TestCase):
    def test_start_media_play_checkpoint_and_clear(self):
        protocol = VobizProtocol(input_sample_rate=16000, output_sample_rate=24000)
        start = protocol.decode(json.dumps({
            "event": "start", "streamId": "stream-1",
            "start": {"mediaFormat": {"encoding": "audio/x-l16", "sampleRate": 16000}},
        }))
        self.assertEqual(start["event"], "start")
        audio = b"\x01\x02" * 160
        media = protocol.decode(json.dumps({
            "event": "media", "streamId": "stream-1",
            "media": {"payload": base64.b64encode(audio).decode()},
        }))
        self.assertEqual(media["audio"], audio)
        played = json.loads(protocol.play_audio(audio))
        self.assertEqual(played["media"]["contentType"], "audio/x-l16")
        self.assertEqual(played["media"]["sampleRate"], 24000)
        self.assertEqual(json.loads(protocol.checkpoint("turn-7"))["name"], "turn-7")
        self.assertEqual(json.loads(protocol.clear_audio())["event"], "clearAudio")

    def test_rejects_media_before_start_and_bad_base64(self):
        protocol = VobizProtocol()
        with self.assertRaises(VobizProtocolError):
            protocol.decode(json.dumps({"event": "media", "media": {"payload": "AAAA"}}))
        protocol.decode(json.dumps({"event": "start", "streamId": "s"}))
        with self.assertRaises(VobizProtocolError):
            protocol.decode(json.dumps({
                "event": "media", "streamId": "s", "media": {"payload": "%%%"}
            }))


class SessionTests(unittest.TestCase):
    def test_capacity_and_isolation(self):
        registry = SessionRegistry(max_calls=3)
        sessions = [registry.open(CallSession("tenant", f"call-{i}")) for i in range(3)]
        self.assertEqual(registry.active_count, 3)
        sessions[0].device_model = "B10"
        self.assertEqual(sessions[1].device_model, "")
        with self.assertRaises(CallCapacityError):
            registry.open(CallSession("tenant", "call-4"))
        registry.close("tenant", "call-0", reason="hangup_webhook")
        self.assertEqual(registry.active_count, 2)

    def test_interruption_advances_generation(self):
        session = CallSession("tenant", "call")
        token = session.generation
        session.interrupt()
        self.assertFalse(session.is_current(token))

    def test_action_is_proposed_then_resolved_by_a_distinct_caller_turn(self):
        session = CallSession("tenant", "call")
        session.propose_action("log_order", {"product": "B10 ink", "quantity": "2"})

        status, action = session.resolve_pending_action("yes, please do that")

        self.assertEqual(status, "confirmed")
        self.assertEqual(action["key"], "log_order")
        self.assertIsNone(session.pending_action)

    def test_negative_cancels_and_ambiguous_confirmation_does_not_execute(self):
        session = CallSession("tenant", "call")
        session.propose_action("raise_ticket", {"summary": "won't power on"})
        status, action = session.resolve_pending_action("maybe later")
        self.assertEqual((status, action), ("ambiguous", None))
        self.assertIsNotNone(session.pending_action)

        status, action = session.resolve_pending_action("no, don't create it")
        self.assertEqual(status, "declined")
        self.assertEqual(action["key"], "raise_ticket")
        self.assertIsNone(session.pending_action)

    def test_weak_acknowledgement_is_not_action_approval(self):
        session = CallSession("tenant", "call")
        session.propose_action("log_order", {"product": "ink"})
        status, action = session.resolve_pending_action("okay, first tell me the price please")
        self.assertEqual((status, action), ("ambiguous", None))
        self.assertIsNotNone(session.pending_action)

    def test_structured_context_remembers_completed_step(self):
        session = CallSession("tenant", "call", device_model="B10")
        session.problem = "ink is not printing"
        session.remember_instruction("Wipe the cartridge contacts with a dry cloth.")
        session.observe_caller("Done, I cleaned it")

        context = session.prompt_context()
        self.assertIn("Wipe the cartridge contacts", context["completed_checks"][0])
        self.assertEqual(context["problem"], "ink is not printing")

    def test_hinglish_action_confirmation_is_understood(self):
        session = CallSession("tenant", "call")
        session.propose_action("raise_ticket", {"summary": "power issue"})
        status, action = session.resolve_pending_action("haan, kar do please")
        self.assertEqual(status, "confirmed")
        self.assertEqual(action["key"], "raise_ticket")

        session.propose_action("raise_ticket", {"summary": "power issue"})
        status, _ = session.resolve_pending_action("nahi, rehne do")
        self.assertEqual(status, "declined")

    def test_greeting_is_not_mistaken_for_the_problem(self):
        session = CallSession("tenant", "call")
        self.assertFalse(session.capture_problem("Hi, how are you today?"))
        self.assertEqual(session.problem, "")
        self.assertTrue(session.capture_problem("My printer is not printing black ink"))
        self.assertEqual(session.problem, "My printer is not printing black ink")


class ReasonerTests(unittest.TestCase):
    def test_provider_configuration_is_interchangeable(self):
        cases = {
            "openrouter": ("OPENROUTER_API_KEY", "https://openrouter.ai/api/v1"),
            "nvidia": ("NVIDIA_API_KEY", "https://integrate.api.nvidia.com/v1"),
            "gemini": ("GEMINI_API_KEY", "https://generativelanguage.googleapis.com/v1beta/openai"),
            "local": ("LOCAL_LLM_API_KEY", "http://127.0.0.1:8000/v1"),
        }
        for provider, (key_name, expected_base) in cases.items():
            with self.subTest(provider=provider), patch.dict(os.environ, {
                "ONCALL_REASONER_PROVIDER": provider, key_name: "test-key",
            }, clear=True):
                config = ReasonerConfig.from_env()
                self.assertEqual(config.provider, provider)
                self.assertEqual(config.base_url, expected_base)

    def test_clause_aggregation_and_spoken_normalization(self):
        agg = ClauseAggregator(min_chars=8, max_chars=80)
        emitted = []
        for token in ["Okay, ", "I found it. ", "Please wipe the contacts ", "with a dry cloth."]:
            emitted.extend(agg.feed(token))
        emitted.extend(agg.flush())
        self.assertEqual(emitted, ["Okay, I found it.", "Please wipe the contacts with a dry cloth."])
        spoken = normalize_for_speech("Use USB-C at 3:30. **Do not** open JSON.")
        self.assertNotIn("**", spoken)
        self.assertIn("three thirty", spoken)

    def test_spoken_stream_emits_complete_sentences_before_generation_finishes(self):
        stream = SpokenTurnStream(min_chars=5, max_chars=100)
        self.assertEqual(stream.feed("Right. "), ["Right."])
        self.assertEqual(stream.feed("Please clean the contacts"), [])
        self.assertEqual(stream.feed(" gently. "), ["Please clean the contacts gently."])

        tail, actions = stream.finish()
        self.assertEqual(tail, [])
        self.assertEqual(actions, [])

    def test_spoken_stream_never_speaks_action_tags(self):
        stream = SpokenTurnStream(min_chars=5, max_chars=100)
        spoken = stream.feed("I'll record that. [[ACTION:log_order ")
        spoken.extend(stream.feed('product="B10 ink" quantity="2"]]'))
        tail, actions = stream.finish()
        spoken.extend(tail)

        self.assertEqual(spoken, ["I'll record that."])
        self.assertEqual(actions, [{"key": "log_order",
                                    "fields": {"product": "B10 ink", "quantity": "2"}}])


class ReasonerCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_closing_stream_stops_the_transport_producer(self):
        stopped = __import__("threading").Event()

        class FakeReasoner(OpenAICompatibleReasoner):
            def _stream_sync(self, system, user, *, max_tokens, stop_event=None,
                             response_holder=None):
                yield "first"
                stop_event.wait(1)
                if stop_event.is_set():
                    stopped.set()

        config = ReasonerConfig("local", "http://127.0.0.1:8000/v1", "", "fake")
        stream = FakeReasoner(config).stream("system", "user")
        self.assertEqual(await anext(stream), "first")
        await stream.aclose()
        self.assertTrue(await asyncio.to_thread(stopped.wait, 0.5))


class ConversationStyleTests(unittest.TestCase):
    def test_acknowledgement_is_latency_triggered_and_not_repeated(self):
        policy = AcknowledgementPolicy(threshold_ms=350, min_turn_gap=3)
        self.assertFalse(policy.should_speak(turn=1, elapsed_ms=220, grounded=True))
        self.assertTrue(policy.should_speak(turn=1, elapsed_ms=400, grounded=True))
        self.assertFalse(policy.should_speak(turn=2, elapsed_ms=700, grounded=True))
        self.assertTrue(policy.should_speak(turn=4, elapsed_ms=700, grounded=True))
        self.assertFalse(policy.should_speak(turn=5, elapsed_ms=700, grounded=False))

    def test_persona_uses_native_script_for_hindi_tts_words(self):
        prompt = DEFAULT_PERSONA.system_prompt()
        self.assertIn("Devanagari", prompt)
        self.assertIn("Romanized", prompt)

    def test_action_proposal_always_ends_with_a_confirmation_question(self):
        self.assertEqual(action_confirmation_line("I can create a ticket for this."),
                         "Should I record that for you?")
        self.assertEqual(action_confirmation_line("Should I create that ticket?"), "")


class VoiceGatewaySecurityTests(unittest.TestCase):
    def test_browser_demo_never_embeds_the_vobiz_webhook_secret(self):
        with patch.dict(os.environ, {
            "ONCALL_ENABLE_BROWSER_DEMO": "1",
            "ONCALL_BROWSER_TOKEN": "browser-only-token",
            "VOBIZ_WEBHOOK_SECRET": "carrier-webhook-secret",
        }, clear=True):
            html = voice_pipecat.browser_demo_html()
        self.assertIn("browser-only-token", html)
        self.assertNotIn("carrier-webhook-secret", html)

    def test_browser_demo_is_disabled_without_an_explicit_token(self):
        with patch.dict(os.environ, {"ONCALL_ENABLE_BROWSER_DEMO": "0"}, clear=True):
            self.assertIsNone(voice_pipecat.browser_demo_html())


class TenantKnowledgeTests(unittest.TestCase):
    def test_tenant_documents_do_not_leak(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "kb.db"
            common = "Cartridge fault procedure: wipe the gold contacts with a dry lint free cloth."
            oncall_kb.ingest_text(db, tenant_id="a", device_family="b10",
                                  doc_title="A manual", text=common)
            miss = oncall_kb.kb_search(db, "gold contacts", tenant_id="b", device_family="b10")
            hit = oncall_kb.kb_search(db, "gold contacts", tenant_id="a", device_family="b10")
            self.assertFalse(miss["found"])
            self.assertTrue(hit["found"])

    def test_old_device_schema_migrates_to_tenant_unique(self):
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "old.db"
            # closing(): `with sqlite3.connect(...)` commits but does NOT close the connection,
            # and on Windows the lingering handle locks old.db so TemporaryDirectory cleanup
            # fails with WinError 32. Close it explicitly before the migration runs.
            with closing(sqlite3.connect(db_path)) as db:
                db.execute("""CREATE TABLE oncall_devices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    model_key TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL,
                    device_family TEXT NOT NULL, consumables_json TEXT NOT NULL DEFAULT '[]',
                    notes TEXT NOT NULL DEFAULT '', registered_at TEXT NOT NULL)""")
                db.commit()
            oncall_kb.initialize_kb_schema(db_path)
            oncall_kb.register_device(db_path, tenant_id="a", model="B10",
                                      display_name="B10 A", device_family="bentsai")
            oncall_kb.register_device(db_path, tenant_id="b", model="B10",
                                      display_name="B10 B", device_family="bentsai")
            self.assertEqual(oncall_kb.resolve_device(db_path, "B10", tenant_id="a")["display_name"],
                             "B10 A")
            self.assertEqual(oncall_kb.resolve_device(db_path, "B10", tenant_id="b")["display_name"],
                             "B10 B")


class ControllerTests(unittest.TestCase):
    def test_danger_bypasses_retrieval_and_model(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(
            oncall_engineer, "_t_diagnose", side_effect=AssertionError("retrieval must not run")
        ):
            turn = oncall_engineer.prepare_turn(
                Path(temp) / "agent.db", "There are sparks and a burning smell",
                actor="test", permissions=frozenset(), tenant_id="tenant-a", call_id="call-a",
            )
            self.assertIn("unplug", turn.immediate_reply.lower())
            self.assertEqual(turn.retrieval["mode"], "safety_bypass")

    def test_call_history_is_tenant_scoped(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "agent.db"
            oncall_engineer.initialize_oncall_schema(db)
            base = {"found": False, "results": []}
            oncall_engineer._log_turn(db, "a", "same-call", "", "test", "secret a", base,
                                      "reply a", "test")
            oncall_engineer._log_turn(db, "b", "same-call", "", "test", "secret b", base,
                                      "reply b", "test")
            self.assertEqual(oncall_engineer._history(db, "a", "same-call"),
                             [("secret a", "reply a")])

    def test_actions_require_approval_and_are_idempotent(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "agent.db"
            with self.assertRaises(ApprovalRequired):
                oncall_engineer.record_agent_action(
                    db, kind="ticket", summary="needs service", tenant_id="a", call_id="c")
            first = oncall_engineer.record_agent_action(
                db, kind="ticket", summary="needs service", tenant_id="a", call_id="c",
                approval_id=7, idempotency_key="action-c-1")
            second = oncall_engineer.record_agent_action(
                db, kind="ticket", summary="needs service", tenant_id="a", call_id="c",
                approval_id=7, idempotency_key="action-c-1")
            self.assertEqual(first["action_id"], second["action_id"])
            self.assertTrue(second["duplicate"])

    def test_orders_require_approval(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(oncall_engineer.OncallError):
                oncall_engineer.record_order(Path(temp) / "agent.db", product="ink")


class ActionTagTests(unittest.TestCase):
    def test_tag_is_extracted_and_stripped_from_speech(self):
        reply = ('You are all set, I will place that order now. '
                 '[[ACTION:log_order product="B10 black ink" quantity="2"]]')
        clean, actions = extract_actions(reply)
        self.assertNotIn("ACTION", clean)
        self.assertNotIn("[[", clean)
        self.assertEqual(clean.strip(), "You are all set, I will place that order now.")
        self.assertEqual(actions, [{"key": "log_order",
                                    "fields": {"product": "B10 black ink", "quantity": "2"}}])

    def test_no_tag_leaves_text_untouched(self):
        clean, actions = extract_actions("Please wipe the nozzles gently.")
        self.assertEqual(clean, "Please wipe the nozzles gently.")
        self.assertEqual(actions, [])

    def test_extracted_action_logs_through_the_toolkit(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "a.db"
            _, actions = extract_actions('Done. [[ACTION:raise_ticket summary="wont power on" '
                                         'severity="high"]]')
            act = actions[0]
            out = agent_toolkit.log_action(db, act["key"], act["fields"], tenant_id="bop",
                                           approval_id=1)          # caller-confirmed => approved
            self.assertEqual(out["target"], "ticket")
            self.assertFalse(out["duplicate"])


class ToolkitTests(unittest.TestCase):
    def test_config_customizes_the_action_set(self):
        reg = agent_toolkit.ToolkitRegistry.from_config({"actions": [
            {"key": "warranty_claim", "label": "Warranty claim", "description": "x",
             "target": "record", "fields": [{"name": "serial", "required": True}]},
            {"key": "log_complaint", "disabled": True},
        ]})
        keys = [a["key"] for a in reg.manifest()]
        self.assertIn("warranty_claim", keys)          # client added
        self.assertNotIn("log_complaint", keys)         # client disabled
        self.assertIn("log_order", keys)                # default kept

    def test_side_effect_requires_approval_then_logs_and_dedupes(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "tk.db"
            with self.assertRaises(ApprovalRequired):
                agent_toolkit.log_action(db, "log_order", {"product": "B10 ink"}, tenant_id="a")
            first = agent_toolkit.log_action(db, "schedule_callback",
                {"phone": "99", "window": "5pm"}, tenant_id="a", approval_id=1,
                idempotency_key="cb-1")
            second = agent_toolkit.log_action(db, "schedule_callback",
                {"phone": "99", "window": "5pm"}, tenant_id="a", approval_id=1,
                idempotency_key="cb-1")
            self.assertEqual(first["record_id"], second["record_id"])
            self.assertTrue(second["duplicate"])

    def test_number_field_rejects_boolean(self):
        field = agent_toolkit.Field("count", type="number")
        with self.assertRaises(agent_toolkit.ToolkitError):
            field.coerce(True)            # bool is a subclass of int; must not satisfy a number
        self.assertEqual(field.coerce("3"), 3)
        self.assertEqual(field.coerce("2.5"), 2.5)

    def test_records_and_counts_are_tenant_scoped(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "tk.db"
            agent_toolkit.log_action(db, "log_order", {"product": "ink"}, tenant_id="a",
                                     approval_id=1)
            agent_toolkit.log_action(db, "schedule_callback", {"phone": "1", "window": "now"},
                                     tenant_id="a", approval_id=1)
            self.assertEqual(agent_toolkit.list_records(db, tenant_id="b"), [])
            wb_a = agent_toolkit.workbench(db, tenant_id="a")
            wb_b = agent_toolkit.workbench(db, tenant_id="b")
            self.assertEqual(wb_a["counts"]["orders"], 1)
            self.assertEqual(wb_a["counts"]["records"], 1)
            self.assertEqual(wb_b["counts"]["orders"], 0)
            self.assertEqual(wb_b["counts"]["records"], 0)


class RerankerSeamTests(unittest.TestCase):
    """The second retrieval stage: it may improve the order, never cost the answer."""

    ENV = ("ONCALL_RERANKER", "ONCALL_RERANKER_POOL", "ONCALL_RERANKER_ALPHA",
           "ONCALL_RERANKER_MIN_SCORE")

    def setUp(self):
        self._saved = {key: os.environ.pop(key, None) for key in self.ENV}
        oncall_reranker.reset()

    def tearDown(self):
        oncall_reranker.reset()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    @staticmethod
    def _pool():
        return [{"body": "battery light", "score": 9.0},
                {"body": "clean the nozzles", "score": 5.0},
                {"body": "print density", "score": 1.0}]

    def test_closed_seam_keeps_first_stage_order_and_leaves_inputs_untouched(self):
        pool = self._pool()
        results, mode = oncall_reranker.rerank("q", pool, limit=2)
        self.assertEqual(mode, "bm25")
        self.assertEqual([hit["body"] for hit in results], ["battery light", "clean the nozzles"])
        self.assertNotIn("bm25_rank", pool[0])           # the caller's dicts are not mutated

    def test_scorer_reorders_on_raw_scores_not_rounded_display_values(self):
        # 0.12341 and 0.12344 both display as 0.1234; sorting on the rounded value would tie
        # and fall back to first-stage order, hiding a real (if small) model preference.
        oncall_reranker.set_scorer(lambda q, p: [0.12341, 0.12344, 0.0], name="t")
        results, mode = oncall_reranker.rerank("q", self._pool(), limit=3)
        self.assertEqual(mode, "t")
        self.assertEqual(results[0]["body"], "clean the nozzles")
        self.assertEqual(results[0]["bm25_rank"], 2)

    def test_failing_scorer_degrades_to_first_stage_order(self):
        def boom(query, passages):
            raise RuntimeError("model unavailable")
        oncall_reranker.set_scorer(boom, name="t")
        results, mode = oncall_reranker.rerank("q", self._pool(), limit=3)
        self.assertEqual(mode, "bm25_fallback:RuntimeError")
        self.assertEqual(results[0]["body"], "battery light")

    def test_alpha_one_reproduces_first_stage_and_alpha_blends(self):
        oncall_reranker.set_scorer(lambda q, p: [0.0, 1.0, 0.9], name="t")
        only_bm25, _ = oncall_reranker.rerank("q", self._pool(), limit=3, alpha=1.0)
        self.assertEqual([h["body"] for h in only_bm25],
                         ["battery light", "clean the nozzles", "print density"])
        only_model, _ = oncall_reranker.rerank("q", self._pool(), limit=3, alpha=0.0)
        self.assertEqual(only_model[0]["body"], "clean the nozzles")
        self.assertEqual(only_model[-1]["body"], "battery light")
        blended, _ = oncall_reranker.rerank("q", self._pool(), limit=3, alpha=0.5)
        # Normalised: bm25 (1.0, .5, 0) and model (0, 1, .9) -> fused (.5, .75, .45).
        self.assertEqual([h["body"] for h in blended],
                         ["clean the nozzles", "battery light", "print density"])

    def test_low_confidence_abstains_and_kb_search_reports_an_honest_miss(self):
        oncall_reranker.set_scorer(lambda q, p: [-3.0] * len(p), name="t")
        results, mode = oncall_reranker.rerank("q", self._pool(), limit=3, min_score=0.0)
        self.assertEqual(results, [])
        self.assertEqual(mode, "t:abstained")
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "kb.db"
            oncall_engineer.seed_demo_knowledge(db)
            os.environ["ONCALL_RERANKER_MIN_SCORE"] = "0"
            out = oncall_kb.kb_search(db, "faded patchy print nozzles", device_family="bentsai")
            self.assertFalse(out["found"])
            self.assertEqual(out["rerank"], "t:abstained")
            self.assertIn("threshold", out["reason"])

    def test_pool_size_comes_from_the_environment_and_latency_is_reported(self):
        os.environ["ONCALL_RERANKER_POOL"] = "40"
        oncall_reranker.set_scorer(lambda q, p: [1.0] * len(p), name="t")
        self.assertEqual(oncall_reranker.candidate_pool(3), 40)
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "kb.db"
            oncall_engineer.seed_demo_knowledge(db)
            out = oncall_kb.kb_search(db, "faded patchy print nozzles", device_family="bentsai")
            self.assertTrue(out["found"])
            self.assertGreaterEqual(out["rerank_ms"], 0.0)


if __name__ == "__main__":
    unittest.main()
