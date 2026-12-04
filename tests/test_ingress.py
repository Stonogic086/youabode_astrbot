from enum import Enum
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_youabode.ingress import (
    classify_message,
    resolve_call_id,
    resolve_scope,
    resolve_turn_id,
    sanitize_tool_parameters,
)


class Plain:
    def __init__(self, text):
        self.text = text


class At:
    def __init__(self, qq):
        self.qq = qq


class Reply:
    pass


class Image:
    pass


class File:
    pass


class SegmentKind(Enum):
    TEXT = "Plain"


class IngressTests(unittest.TestCase):
    def classify(self, components, *, private=False, wake=False, self_id="bot"):
        return classify_message(
            components, platform_name="qq_official", is_private=private,
            self_id=self_id, is_at_or_wake=wake,
        )

    def test_official_qq_private_synthetic_at_is_ignored(self):
        self.assertEqual(
            self.classify([At("qq_official"), Plain("/状态")], private=True),
            ("plain", True, "/状态"),
        )
        self.assertEqual(self.classify([At("qq_official")], private=True), ("other", False, ""))

    def test_group_only_accepts_mentions_of_this_bot(self):
        self.assertEqual(
            self.classify([At("bot"), At("bot"), Plain(" /状"), Plain("态 ")]),
            ("addressedPlain", True, "/状态"),
        )
        for mentions in ([At("someone")], [At("bot"), At("someone")], [At("qq_official")]):
            with self.subTest(mentions=mentions):
                self.assertEqual(self.classify([*mentions, Plain("/状态")]), ("other", False, ""))
        self.assertEqual(self.classify([At(""), Plain("/状态")], self_id=""), ("other", False, ""))

    def test_mixed_messages_and_missing_components_are_other(self):
        for extra in (Reply(), Image(), File(), SimpleNamespace(type="AtAll")):
            with self.subTest(extra=type(extra).__name__):
                self.assertEqual(self.classify([Plain("/状态"), extra]), ("other", False, ""))
        self.assertEqual(self.classify([]), ("other", False, ""))

    def test_component_type_accepts_strings_and_enums(self):
        components = [
            SimpleNamespace(type="At", qq="42"),
            SimpleNamespace(type=SegmentKind.TEXT, text=" /状态 "),
        ]
        self.assertEqual(self.classify(components, self_id=42), ("addressedPlain", True, "/状态"))
        self.assertEqual(self.classify([Plain("/状态")]), ("plain", False, "/状态"))
        self.assertEqual(self.classify([Plain("/状态")], wake=True), ("plain", True, "/状态"))

    def test_scope_uses_native_group_or_private_origin_then_fallbacks(self):
        event = SimpleNamespace(
            unified_msg_origin=" qq:GroupMessage:42 ",
            session_id=" local ",
            get_session_id=lambda: " legacy ",
        )
        self.assertEqual(resolve_scope(event), "qq:GroupMessage:42")
        self.assertEqual(resolve_scope(SimpleNamespace(unified_msg_origin="qq:FriendMessage:42")),
                         "qq:FriendMessage:42")
        event.unified_msg_origin = " "
        self.assertEqual(resolve_scope(event), "local")
        event.session_id = None
        self.assertEqual(resolve_scope(event), "legacy")
        self.assertEqual(resolve_scope(SimpleNamespace()), "default")

    def test_turn_id_caches_platform_or_generated_id(self):
        storage = {}
        event = SimpleNamespace(
            get_extra=storage.get, set_extra=storage.__setitem__,
            message_obj=SimpleNamespace(message_id=" msg-1 "),
        )
        self.assertEqual(resolve_turn_id(event), "msg-1")
        event.message_obj.message_id = "changed"
        self.assertEqual(resolve_turn_id(event), "msg-1")
        without_id = SimpleNamespace(message_obj=SimpleNamespace(message_id=None))
        generated = resolve_turn_id(without_id)
        self.assertRegex(generated, r"^[0-9a-f]{32}$")
        self.assertEqual(resolve_turn_id(without_id), generated)
        self.assertNotEqual(resolve_turn_id(SimpleNamespace()), generated)

    def test_move_call_ids_use_latest_assistant_and_are_consumed_once(self):
        older = {"role": "assistant", "tool_calls": [
            {"id": "old", "function": {"name": "position_move"}},
        ]}
        recent = SimpleNamespace(role="assistant", tool_calls=[
            {"id": "other", "function": {"name": "another_tool"}},
            {"id": "call-1", "function": {"name": "position_move"}},
            SimpleNamespace(id="call-2", function=SimpleNamespace(name="position_move")),
        ])
        run_context = SimpleNamespace(messages=[older, recent])
        event = SimpleNamespace()
        self.assertEqual(resolve_call_id(run_context, event, "turn"), "call-1")
        self.assertEqual(resolve_call_id(run_context, event, "turn"), "call-2")
        self.assertEqual(resolve_call_id(run_context, event, "turn"), "turn:move:1")
        self.assertEqual(resolve_call_id(None, event, "turn"), "turn:move:2")

    def test_move_call_id_does_not_reuse_completed_historical_calls(self):
        messages = [
            {"role": "assistant", "tool_calls": [
                {"id": "finished", "function": {"name": "position_move"}},
            ]},
            SimpleNamespace(role="tool", tool_call_id="finished"),
            {"role": "user", "content": "请换个房间"},
        ]
        context = SimpleNamespace(messages=messages)
        self.assertEqual(resolve_call_id(context, SimpleNamespace(), "new"), "new:move:1")

    def test_tool_schema_is_copied_and_has_strict_fallback(self):
        schema = {"$schema": "https://json-schema.org/draft/2020-12/schema",
                  "type": "object", "properties": {"room": {"type": "string"}}}
        clean = sanitize_tool_parameters(schema)
        self.assertNotIn("$schema", clean)
        self.assertIn("$schema", schema)
        clean["properties"]["room"]["type"] = "number"
        self.assertEqual(schema["properties"]["room"]["type"], "string")
        fallback = sanitize_tool_parameters(None)
        self.assertEqual(set(fallback["properties"]), {"room", "anchor", "activity"})
        self.assertFalse(fallback["additionalProperties"])
