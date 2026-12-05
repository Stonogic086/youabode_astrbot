import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

import httpx

import test_plugin as base
from test_plugin import FakeEvent


class L2TransportTests(base.ClientSetup, IsolatedAsyncioTestCase):
    async def test_l2_uses_opaque_routes_and_preserves_event_identity(self):
        origin = "test:FriendMessage:fixture"
        scope = self.client.mailbox_scope(origin)
        self.assertEqual(scope, self.client.mailbox_scope(origin))
        self.assertNotEqual(scope, self.client.mailbox_scope("test:GroupMessage:fixture"))
        self.assertRegex(scope, r"^[0-9a-f]{64}$")

        await self.client.get_l2_state(scope=scope)
        await self.client.hold_l2_message(
            scope=scope, epoch=2, event_id="event", text="睡眠时的留言", actor_label="名" * 127 + "😀",
        )
        await self.client.force_l2_wake(scope=scope, epoch=2, event_id="command", actor_label="某人")
        self.responder.return_value = httpx.Response(200, json={"applied": True})
        self.assertTrue(await self.client.settle_l2_batch(scope=scope, epoch=2, receipt="receipt", outcome="delivered"))
        self.assertEqual([request.url.path for request in self.requests],
                         ["/v1/l2/state", "/v1/l2/ingress", "/v1/l2/wake", "/v1/l2/settle"])
        self.assertEqual(json.loads(self.requests[0].content), {"scope": scope})
        self.assertEqual(json.loads(self.requests[1].content), {
            "scope": scope, "epoch": 2, "eventId": "event", "addressed": True,
            "text": "睡眠时的留言", "actorLabel": "名" * 127,
        })
        self.assertEqual(json.loads(self.requests[2].content), {
            "scope": scope, "epoch": 2, "eventId": "command", "actorLabel": "某人", "claimPending": True,
        })
        self.assertEqual(json.loads(self.requests[3].content), {
            "scope": scope, "epoch": 2, "receipt": "receipt", "outcome": "delivered",
        })

    async def test_l2_never_silently_truncates_an_oversize_message(self):
        self.assertIsNone(await self.client.hold_l2_message(
            scope="scope", epoch=0, event_id="event", text="😀" * 1025, actor_label="某人",
        ))
        self.assertEqual(self.requests, [])

    async def test_http_l2_conflict_logs_path_and_status_only(self):
        self.responder.return_value = httpx.Response(409, json={"code": "mailbox_full"})
        with self.assertLogs("astrbot_plugin_youabode.client", level="DEBUG") as logs:
            self.assertIsNone(await self.client.hold_l2_message(
                scope="test-scope", epoch=0, event_id="event", text="私密正文不写日志", actor_label="某人",
            ))
        self.assertIn("/v1/l2/ingress", str(logs.output))
        self.assertNotIn("私密正文", str(logs.output))
        self.assertNotIn("test-scope", str(logs.output))

    async def test_settle_retries_same_payload_and_requires_applied(self):
        self.responder.side_effect = [
            httpx.Response(200, json={"applied": False}),
            httpx.Response(200, json={"applied": True}),
        ]
        self.assertTrue(await self.client.settle_l2_batch(
            scope="scope", epoch=2, receipt="receipt", outcome="delivered",
        ))
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[0].content, self.requests[1].content)


class L2PluginTests(base.PluginSetup, IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.client.get_meta.return_value = {**self.meta, "features": {**self.meta["features"], "l2": True}}
        await self.plugin._ensure_meta(force=True)
        self.client.mailbox_scope.return_value = "opaque-mailbox"
        self.client.get_l2_state.return_value = {"dnd": True, "epoch": 2}
        self.client.get_context.return_value = {"systemBlock": "全屋说明", "turnBlock": "当前屋况"}
        self.client.settle_l2_batch.return_value = True
        context = self.plugin.context
        context.conversation_manager = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value="fixture-conversation"),
            get_conversation=AsyncMock(return_value=SimpleNamespace(persona_id="fixture-persona")),
        )
        context.persona_manager = SimpleNamespace(
            resolve_selected_persona=AsyncMock(return_value=("fixture-persona", {"prompt": "原人设"}, None, False)),
        )
        context.get_current_chat_provider_id = AsyncMock(return_value="fixture-model")
        context.llm_generate = AsyncMock(return_value=SimpleNamespace(completion_text="模型的自然回复"))

    async def dispatch(self, event):
        replies = [result async for result in self.plugin.intercept_status(event)]
        if not event.stopped:
            await self.plugin.hold_sleep_message(event)
        return replies

    def event(self, text="睡眠来信", *, components=None, private=True):
        event = FakeEvent(text)
        event.is_at_or_wake_command = True
        if components is not None:
            event.get_messages = lambda: components
        event.is_private_chat = lambda: private
        event.message_obj.raw_message = SimpleNamespace(
            author=SimpleNamespace(user_openid="fixture-openid"),
            group_openid="fixture-group",
        )
        event.post_c2c_message = AsyncMock(return_value=SimpleNamespace(id="fixture-message"))
        event.bot = SimpleNamespace(api=SimpleNamespace(post_group_message=AsyncMock(return_value={"id": "fixture-group-message"})))
        return event

    async def test_sleep_holds_before_model_without_reply_and_summarizes_attachments(self):
        event = self.event(components=[
            SimpleNamespace(type="At", qq="qq_official"), SimpleNamespace(type="Reply", id="hidden"),
            SimpleNamespace(type="Plain", text="看看"), SimpleNamespace(type="File", name="本地附件"),
        ])
        self.client.hold_l2_message.return_value = {"decision": "held"}
        self.assertEqual(await self.dispatch(event), [])
        self.assertTrue(event.stopped)
        self.assertEqual(event.sent, [])
        self.client.hold_l2_message.assert_awaited_once_with(
            scope="opaque-mailbox", epoch=2, event_id="m-1", text="［引用］看看［文件］", actor_label="测试用户",
        )
        self.client.get_context.assert_not_awaited()

    async def test_confirmed_suspension_with_failed_write_gives_exact_notice_and_stops(self):
        self.client.hold_l2_message.return_value = None
        event = self.event()
        self.assertEqual(await self.dispatch(event), [])
        self.assertTrue(event.stopped)
        self.assertEqual(event.sent, ["筑由：免打扰拦截信息时，暂存至账本失败，请稍后重试"])

    async def test_awake_unknown_and_schedule_change_pass_through(self):
        self.client.hold_l2_message.return_value = {"decision": "pass"}
        for status in (None, {"dnd": False, "epoch": 2}, {"dnd": True, "epoch": 2}):
            with self.subTest(status=status):
                self.client.get_l2_state.return_value = status
                event = self.event()
                self.assertEqual(await self.dispatch(event), [])
                self.assertFalse(event.stopped)
                self.assertEqual(event.sent, [])
        self.client.hold_l2_message.assert_awaited_once()

    async def test_does_not_hold_unadmitted_self_plugin_request_or_unmatched_prefix(self):
        event = self.event()
        await self.plugin.hold_sleep_message(event)
        self.client.get_l2_state.assert_not_awaited()

        prefixed = self.event("普通聊天")
        self.plugin.context.get_config.return_value = {"wake_prefix": ["/"], "provider_settings": {"wake_prefix": "/模型"}}
        await self.dispatch(prefixed)
        self.assertFalse(prefixed.stopped)

        self.plugin.context.get_config.return_value = {}
        self_event = self.event()
        self_event.get_sender_id = self_event.get_self_id
        await self.dispatch(self_event)
        plugin_request = self.event("/new")
        plugin_request.set_extra("provider_request", object())
        await self.dispatch(plugin_request)
        self.client.get_l2_state.assert_not_awaited()

    async def test_force_wake_is_exact_and_only_requires_one_explicit_bot_mention_in_groups(self):
        self.client.force_l2_wake.return_value = {"triggered": True, "wakeText": "当前会话刚刚唤醒"}
        plain = SimpleNamespace(type="Plain", text=" /强制唤醒")
        at_bot = SimpleNamespace(type="At", qq="qq_official")
        at_other = SimpleNamespace(type="At", qq="另一个对象")
        image = SimpleNamespace(type="Image")
        for segments in ([plain], [at_other, plain], [at_bot, at_other, plain], [at_bot, at_bot, plain]):
            event = self.event(components=segments, private=False)
            self.assertEqual(await self.dispatch(event), [])
            self.assertTrue(event.stopped)
        self.client.hold_l2_message.assert_not_awaited()

        attachment = self.event(components=[at_bot, plain, image], private=False)
        self.assertEqual([result async for result in self.plugin.intercept_status(attachment)], [])
        self.assertFalse(attachment.stopped)
        self.client.force_l2_wake.assert_not_awaited()

        direct = self.event("/强制唤醒")
        group = self.event(components=[at_bot, plain], private=False)
        group.unified_msg_origin = "qq:GroupMessage:fixture"
        group.message_obj.message_id = "m-group"
        for event in (direct, group):
            self.assertEqual(await self.dispatch(event), [])
            self.assertTrue(event.stopped)
        self.assertEqual(self.client.force_l2_wake.await_count, 2)
        direct.post_c2c_message.assert_awaited_once_with(
            openid="fixture-openid", content="模型的自然回复", msg_id="m-1", msg_seq=1, msg_type=0,
        )
        group.bot.api.post_group_message.assert_awaited_once_with(
            group_openid="fixture-group", content="模型的自然回复", msg_id="m-group", msg_seq=1, msg_type=0,
        )
        self.client.hold_l2_message.assert_not_awaited()

    def wake_batch(self):
        return {
            "triggered": True, "wakeText": "本会话刚刚唤醒",
            "batch": {"receipt": "batch-receipt", "messages": [{"text": "睡着时问过的问题", "actorLabel": "发信人"}]},
        }

    async def test_wake_answers_held_messages_once_using_persona_and_current_house(self):
        self.client.force_l2_wake.return_value = self.wake_batch()
        event = self.event("/强制唤醒")
        self.assertEqual(await self.dispatch(event), [])
        self.assertTrue(event.stopped)
        self.assertEqual(event.sent, [])
        generator = self.plugin.context.llm_generate
        generator.assert_awaited_once()
        kwargs = generator.await_args.kwargs
        self.assertEqual(kwargs["chat_provider_id"], "fixture-model")
        self.assertEqual(json.loads(kwargs["prompt"])["尚未回复的留言"][0]["text"], "睡着时问过的问题")
        for context in ("原人设", "当前屋况", "全屋说明"):
            self.assertIn(context, kwargs["system_prompt"])
        self.client.get_context.assert_awaited_once_with(
            scope="opaque-mailbox", turn_id="m-1", snapshot={"touchActivity": False},
        )
        self.client.settle_l2_batch.assert_awaited_once_with(
            scope="opaque-mailbox", epoch=2, receipt="batch-receipt", outcome="delivered",
        )
        repeated = self.event("/强制唤醒")
        self.assertEqual(await self.dispatch(repeated), [])
        self.assertTrue(repeated.stopped)
        repeated.post_c2c_message.assert_not_awaited()
        generator.assert_awaited_once()

    async def test_wake_without_pending_messages_generates_one_model_reply(self):
        self.client.force_l2_wake.return_value = {"triggered": True, "wakeText": "被摇醒", "batch": None}
        event = self.event("/强制唤醒")
        self.assertEqual(await self.dispatch(event), [])
        self.assertTrue(event.stopped)
        self.plugin.context.llm_generate.assert_awaited_once()
        prompt = self.plugin.context.llm_generate.await_args.kwargs["prompt"]
        self.assertEqual(json.loads(prompt), {"唤醒信息": "被摇醒", "尚未回复的留言": []})
        event.post_c2c_message.assert_awaited_once()
        self.client.settle_l2_batch.assert_not_awaited()

    async def test_failed_send_defers_without_suppressing_undelivered_messages(self):
        self.client.force_l2_wake.return_value = self.wake_batch()
        event = self.event("/强制唤醒")
        event.post_c2c_message.return_value = None
        self.assertEqual(await self.dispatch(event), [])
        self.client.settle_l2_batch.assert_awaited_once_with(
            scope="opaque-mailbox", epoch=2, receipt="batch-receipt", outcome="defer",
        )

    async def test_changed_conversation_during_generation_defers_without_sending(self):
        self.client.force_l2_wake.return_value = self.wake_batch()
        self.plugin.context.conversation_manager.get_curr_conversation_id.side_effect = [
            "before", "before", "before", "after",
        ]
        event = self.event("/强制唤醒")
        self.assertEqual(await self.dispatch(event), [])
        event.post_c2c_message.assert_not_awaited()
        self.client.settle_l2_batch.assert_awaited_once_with(
            scope="opaque-mailbox", epoch=2, receipt="batch-receipt", outcome="defer",
        )

    async def test_changed_conversation_between_claim_and_generation_never_replays_old_mail(self):
        self.client.force_l2_wake.return_value = self.wake_batch()
        self.plugin.context.conversation_manager.get_curr_conversation_id.side_effect = ["before", "before", "after"]
        event = self.event("/强制唤醒")
        self.assertEqual(await self.dispatch(event), [])
        self.assertTrue(event.stopped)
        self.plugin.context.llm_generate.assert_not_awaited()
        event.post_c2c_message.assert_not_awaited()
        self.client.settle_l2_batch.assert_awaited_once_with(
            scope="opaque-mailbox", epoch=2, receipt="batch-receipt", outcome="defer",
        )

    async def test_qq_channel_without_group_or_private_route_keeps_existing_behavior(self):
        event = self.event("/强制唤醒", private=False)
        event.message_obj.raw_message = SimpleNamespace()
        self.assertEqual(await self.dispatch(event), [])
        self.assertFalse(event.stopped)
        self.client.get_l2_state.assert_not_awaited()

    async def test_force_wake_preserves_no_need_reply_and_status_stays_zero_model(self):
        self.client.force_l2_wake.return_value = {"triggered": False, "replyText": "无需唤醒"}
        self.assertEqual(await self.dispatch(self.event("/强制唤醒")), [("plain", "无需唤醒")])
        self.client.post_ingress.return_value = {"decision": "reply", "replyText": "正在睡觉"}
        self.assertEqual(await self.dispatch(self.event("/状态")), [("plain", "正在睡觉")])
        self.client.hold_l2_message.assert_not_awaited()

    async def test_opt_out_and_legacy_sidecar_keep_existing_route(self):
        for opt_out in (True, False):
            self.plugin.config["enable_l2"] = not opt_out
            if not opt_out:
                self.client.get_meta.return_value = {"apiMajor": 1, "ready": True, "published": True, "features": {}}
                await self.plugin._ensure_meta(force=True)
            event = self.event()
            await self.dispatch(event)
            self.assertFalse(event.stopped)
        self.client.get_l2_state.assert_not_awaited()
