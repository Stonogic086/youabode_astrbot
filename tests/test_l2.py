import asyncio
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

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

    async def test_http_l2_conflict_logs_request_id_and_safe_fields(self):
        scope = "test-scope"
        self.responder.return_value = httpx.Response(409, json={"code": "mailbox_full"},
            headers={"X-Request-Id": "a1b2c3d4-1234-4567-8901-123456789abc"})
        self.assertIsNone(await self.client.hold_l2_message(
            scope=scope, epoch=0, event_id="event", text="私密正文不写日志", actor_label="某人",
        ))
        entry, = self.client.logs.snapshot()
        self.assertEqual(entry["req"], "a1b2c3d4")
        self.assertEqual(entry["scope"], self.client.mailbox_scope(scope)[:8])
        self.assertEqual(entry["msg"], "Sidecar 返回非预期状态")
        elapsed = entry["meta"].pop("elapsedMs")
        self.assertGreaterEqual(elapsed, 0)
        self.assertEqual(entry["meta"], {"route": "/v1/l2/ingress", "status": 409, "code": "mailbox_full"})
        self.assertNotIn("私密正文", str(entry))
        self.assertNotIn(scope, str(entry))
        self.assertNotIn("某人", str(entry))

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
        self.client.get_meta.return_value = {
            **self.meta, "features": {**self.meta["features"], "l2": True}, "snapshotDefaults": {},
        }
        await self.plugin._ensure_meta(force=True)
        self.client.mailbox_scope.return_value = "opaque-mailbox"
        self.client.get_l2_state.return_value = {"dnd": True, "epoch": 2}
        self.client.get_context.return_value = {"systemBlock": "全屋说明", "turnBlock": "当前屋况"}
        self.client.settle_l2_batch.return_value = True
        self.client.claim_l2_batch.return_value = None
        context = self.plugin.context
        context.conversation_manager = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value="fixture-conversation"),
            get_conversation=AsyncMock(return_value=SimpleNamespace(cid="fixture-conversation")),
            new_conversation=AsyncMock(return_value="fixture-conversation"),
        )
        self.requests = []

    async def test_background_release_uses_the_adapter_id_for_session_and_plugin_set(self):
        origin = "qq:FriendMessage:31"
        self.plugin._routes.routes["opaque-mailbox"] = {"route": {"origin": origin}, "conversation": "other"}
        current_conversation = self.plugin.context.conversation_manager.get_curr_conversation_id
        with patch.object(self.main.SessionPluginManager, "is_plugin_enabled_for_session", AsyncMock(return_value=True)) as enabled:
            self.plugin.context.get_config.return_value = {"plugin_set": ["other_plugin"]}
            ready = {"scope": "opaque-mailbox", "epoch": 2}
            await self.plugin._release_mailbox(self.client, ready)
            enabled.assert_awaited_once_with(origin, "youabode_astrbot")
            current_conversation.assert_not_awaited()

            self.plugin.context.get_config.return_value = {"plugin_set": ["youabode_astrbot"]}
            await self.plugin._release_mailbox(self.client, ready)
            current_conversation.assert_awaited_once_with(origin)

    async def dispatch(self, event):
        replies = []
        async for result in self.plugin.intercept_status(event):
            if isinstance(result, SimpleNamespace):
                await self.model_turn(event, result)
            else:
                replies.append(result)
        if not event.stopped:
            await self.plugin.hold_sleep_message(event)
            if event.get_extra(self.main.MAIL_TURN):
                conversation = self.plugin.context.conversation_manager.get_conversation.return_value
                await self.model_turn(event, event.request_llm(prompt=event._text, conversation=conversation))
        return replies

    async def model_turn(self, event, request):
        await self.plugin.inject_house_context(event, request)
        if not event.stopped:
            self.requests.append(request)
            if callback := getattr(event, "during_generation", None):
                callback()
            text = getattr(event, "model_text", "模型的自然回复")
            event.result = SimpleNamespace(is_llm_result=lambda: True, get_plain_text=lambda: text)
            await self.plugin.deliver_mail(event)
            if event.result is not None and not event.stopped:
                for segment in getattr(event, "native_segments", [text]):
                    await event._post_send_one(segment)
                await self.plugin.confirm_mail_reply(event)
                event.clear_result()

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

        async def post_one(text):
            payload = {
                "content": text, "msg_type": 0, "msg_id": event.message_obj.message_id,
                "msg_seq": 1,
            }
            if private:
                return await event.post_c2c_message(openid="fixture-openid", **payload)
            return await event.bot.api.post_group_message(group_openid="fixture-group", **payload)

        event._post_send_one = post_one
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
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        self.assertEqual(request.conversation.cid, "fixture-conversation")
        messages, command = request.prompt.split("\n\n")
        self.assertEqual(json.loads(messages), self.wake_batch()["batch"]["messages"])
        self.assertEqual(command, "本会话触发了强制唤醒。")
        self.assertEqual([part.text for part in request.extra_user_content_parts], ["当前屋况", "本会话刚刚唤醒"])
        self.assertTrue(all(part._no_save for part in request.extra_user_content_parts))
        self.assertEqual(request.system_prompt, "原人设\n\n全屋说明")
        self.client.get_context.assert_awaited_once_with(
            scope=event.unified_msg_origin, turn_id="m-1", mode="snapshot", layout="split",
            snapshot={"touchActivity": False, "maxRecentEvents": 0, "recentWindowHours": 12},
        )
        self.client.settle_l2_batch.assert_awaited_once_with(
            scope="opaque-mailbox", epoch=2, receipt="batch-receipt", outcome="delivered",
        )
        repeated = self.event("/强制唤醒")
        self.assertEqual(await self.dispatch(repeated), [])
        self.assertTrue(repeated.stopped)
        repeated.post_c2c_message.assert_not_awaited()
        self.assertEqual(len(self.requests), 1)

    async def test_wake_without_pending_messages_generates_one_model_reply(self):
        self.client.force_l2_wake.return_value = {"triggered": True, "wakeText": "被摇醒", "batch": None}
        event = self.event("/强制唤醒")
        self.assertEqual(await self.dispatch(event), [])
        self.assertTrue(event.stopped)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].prompt, "本会话触发了强制唤醒。")
        self.assertEqual([part.text for part in self.requests[0].extra_user_content_parts], ["当前屋况", "被摇醒"])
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

    async def test_wake_waits_for_every_native_segment_before_settling(self):
        self.client.force_l2_wake.return_value = self.wake_batch()
        event = self.event("/强制唤醒")
        event.model_text = "第一段。第二段。"
        event.native_segments = ["第一段", "第二段"]
        original = event._post_send_one

        async def acknowledge(**payload):
            self.client.settle_l2_batch.assert_not_awaited()
            return {"id": payload["content"]}

        event.post_c2c_message.side_effect = acknowledge
        await self.dispatch(event)
        self.assertEqual(
            [call.kwargs["content"] for call in event.post_c2c_message.await_args_list],
            ["第一段", "第二段"],
        )
        self.assertIs(event._post_send_one, original)
        self.client.settle_l2_batch.assert_awaited_once_with(
            scope="opaque-mailbox", epoch=2, receipt="batch-receipt", outcome="delivered",
        )

    async def test_partial_native_reply_keeps_mail_pending(self):
        self.client.force_l2_wake.return_value = self.wake_batch()
        event = self.event("/强制唤醒")
        event.native_segments = ["第一段", "第二段", "第三段"]
        event.post_c2c_message.side_effect = [{"id": "first-part"}, None]
        await self.dispatch(event)
        self.assertEqual(
            [call.kwargs["content"] for call in event.post_c2c_message.await_args_list],
            ["第一段", "第二段"],
        )
        self.client.settle_l2_batch.assert_awaited_once_with(
            scope="opaque-mailbox", epoch=2, receipt="batch-receipt", outcome="defer",
        )

    async def test_new_conversation_blocks_later_native_segments(self):
        self.client.force_l2_wake.return_value = self.wake_batch()
        event = self.event("/强制唤醒")
        event.native_segments = ["第一段", "第二段"]

        async def switch_after_first_send(**kwargs):
            self.plugin.context.conversation_manager.get_curr_conversation_id.return_value = "after"
            return {"id": "first-part"}

        event.post_c2c_message.side_effect = switch_after_first_send
        await self.dispatch(event)
        event.post_c2c_message.assert_awaited_once()
        self.client.settle_l2_batch.assert_awaited_once_with(
            scope="opaque-mailbox", epoch=2, receipt="batch-receipt", outcome="defer",
        )

    async def test_changed_conversation_during_generation_defers_without_sending(self):
        self.client.force_l2_wake.return_value = self.wake_batch()
        event = self.event("/强制唤醒")
        def switch_conversation():
            self.plugin.context.conversation_manager.get_curr_conversation_id.return_value = "after"
        event.during_generation = switch_conversation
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
        self.assertEqual(self.requests, [])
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

    async def test_renamed_commands_take_effect_on_the_first_message_and_reset(self):
        self.client.force_l2_wake.return_value = {"triggered": False, "replyText": "无需唤醒"}
        self.client.post_ingress.return_value = {"decision": "reply", "replyText": "正在睡觉"}
        old = self.client.get_meta.return_value
        self.client.get_meta.return_value = {
            **old, "commands": [{"name": "/看看", "kind": "status"}, {"name": "/叫醒", "kind": "force_wake"}],
        }

        wake = self.event("/叫醒")
        self.assertEqual(await self.dispatch(wake), [("plain", "无需唤醒")])
        self.assertTrue(wake.stopped)
        self.client.force_l2_wake.assert_awaited_once()
        status = self.event("/看看")
        self.assertEqual(await self.dispatch(status), [("plain", "正在睡觉")])
        self.assertTrue(status.stopped)
        self.assertEqual(self.client.post_ingress.await_args.kwargs["text"], "/看看")
        self.assertEqual(self.requests, [])
        for name in ("/状态", "/强制唤醒"):
            event = self.event(name)
            self.assertEqual([result async for result in self.plugin.intercept_status(event)], [])
            self.assertFalse(event.stopped)

        self.client.get_meta.return_value = {
            **old, "commands": [{"name": "/状态", "kind": "status"}, {"name": "/强制唤醒", "kind": "force_wake"}],
        }
        self.assertEqual(await self.dispatch(self.event("/状态")), [("plain", "正在睡觉")])
        wake_after_reset = self.event("/强制唤醒")
        wake_after_reset.message_obj.message_id = "wake-after-reset"
        self.assertEqual(await self.dispatch(wake_after_reset), [("plain", "无需唤醒")])
        self.assertEqual(self.client.force_l2_wake.await_count, 2)

    async def test_offline_metadata_uses_default_names_and_drops_stale_aliases(self):
        self.assertEqual(self.main._advertised_commands(None), {"status": "/状态", "force_wake": "/强制唤醒"})
        self.client.get_meta.return_value = None
        self.client.post_ingress.return_value = None
        self.assertEqual([result async for result in self.plugin.intercept_status(self.event("/状态"))], [])
        self.assertEqual(self.client.post_ingress.await_args.kwargs["text"], "/状态")
        self.assertEqual([result async for result in self.plugin.intercept_status(self.event("/看看"))], [])
        self.client.post_ingress.assert_awaited_once()

    async def test_legacy_sidecar_keeps_existing_route(self):
        self.client.get_meta.return_value = {"apiMajor": 1, "ready": True, "published": True, "features": {}}
        await self.plugin._ensure_meta(force=True)
        event = self.event()
        await self.dispatch(event)
        self.assertFalse(event.stopped)
        self.client.get_l2_state.assert_not_awaited()

    async def test_awake_real_inbound_merges_deferred_mail_and_current_message(self):
        self.client.hold_l2_message.return_value = {"decision": "held"}
        await self.dispatch(self.event())
        self.client.get_l2_state.return_value = {"epoch": 2, "dnd": False}
        self.client.get_meta.return_value["l2Options"] = {"claimLimit": True}
        await self.plugin._ensure_meta(force=True)
        self.client.claim_l2_batch.return_value = self.wake_batch()["batch"]
        incoming = self.event("用户下一条来信")
        incoming.message_obj.message_id = "m-next"
        await self.dispatch(incoming)
        self.assertEqual(len(self.requests), 1)
        self.assertIn("用户下一条来信", self.requests[0].prompt)
        self.assertIn("睡着时问过的问题", self.requests[0].prompt)
        self.client.claim_l2_batch.assert_awaited_once_with(
            scope="opaque-mailbox", epoch=2, request_id="m-next", trigger="inbound", limit=24,
        )
        incoming.post_c2c_message.assert_awaited_once()

    async def test_background_releases_to_stored_route_without_inbound_message_id(self):
        self.client.hold_l2_message.return_value = {"decision": "held"}
        await self.dispatch(self.event())
        self.client.claim_l2_batch.return_value = self.wake_batch()["batch"]
        outbound = self.event("")

        def submit(event):
            asyncio.create_task(self.dispatch(event))

        adapter = SimpleNamespace(
            meta=lambda: SimpleNamespace(name="qq_official"),
            create_event=lambda raw: outbound,
            commit_event=submit,
        )
        self.plugin.context.get_platform_inst = lambda platform_id: adapter
        await asyncio.wait_for(
            self.plugin._release_mailbox(self.client, {"scope": "opaque-mailbox", "epoch": 2}),
            timeout=1,
        )
        self.assertEqual(len(self.requests), 1)
        outbound.post_c2c_message.assert_awaited_once_with(
            openid="fixture-openid", content="模型的自然回复", msg_type=0,
        )
        self.client.settle_l2_batch.assert_awaited_once_with(
            scope="opaque-mailbox", epoch=2, receipt="batch-receipt", outcome="delivered",
        )

    async def test_new_reanchors_only_after_native_confirmation_and_switches_context_scope(self):
        command = self.event("/new")
        self.client.reanchor_l2.return_value = {"epoch": 3, "anchorText": "当前屋况"}
        self.assertEqual([result async for result in self.plugin.intercept_status(command)], [])
        self.assertFalse(command.stopped)
        self.assertEqual(self.plugin.house_scope(command), command.unified_msg_origin)
        self.client.reanchor_l2.assert_not_awaited()

        manager = self.plugin.context.conversation_manager
        manager.get_curr_conversation_id.return_value = "new-conversation"
        command.set_extra("_clean_group_context_session", True)
        await self.plugin.deliver_mail(command)
        self.client.reanchor_l2.assert_awaited_once_with(
            scope="opaque-mailbox", epoch=2, change_id="new-conversation",
        )
        self.assertEqual(self.plugin.house_scope(command), "opaque-mailbox")
        self.plugin._routes.routes = {}
        await self.plugin._routes.load()
        self.assertEqual(self.plugin.house_scope(command), "opaque-mailbox")

    async def test_failed_sidecar_confirmation_retries_receipt_without_resending(self):
        self.client.force_l2_wake.return_value = self.wake_batch()
        self.client.settle_l2_batch.side_effect = [False, True]
        wake = self.event("/强制唤醒")
        await self.dispatch(wake)
        self.assertIsNotNone(self.plugin._routes.get("opaque-mailbox")["settled"])
        self.assertTrue(await self.plugin._retry_settlement(self.client, "opaque-mailbox"))
        self.assertIsNone(self.plugin._routes.get("opaque-mailbox")["settled"])
        wake.post_c2c_message.assert_awaited_once()
