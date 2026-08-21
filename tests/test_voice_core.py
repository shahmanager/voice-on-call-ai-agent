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
import agent_toolkit
from agent_runtime import ApprovalRequired
from oncall_session import CallCapacityError, CallSession, SessionRegistry
from reasoner import ClauseAggregator, ReasonerConfig, extract_actions, normalize_for_speech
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


if __name__ == "__main__":
    unittest.main()
