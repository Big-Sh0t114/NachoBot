"""Offline regression tests for private SEND_POKE across Core and the QQ adapters."""

from __future__ import annotations

import ast
import asyncio
import json
import re
import sys
import time
import unittest
from abc import ABC, abstractmethod
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]

# Import protocol types without starting the router, Core or the plugin registry.
with patch.object(sys, "path", [str(ROOT / "NachoBot/ncnk_message"), *sys.path]), patch.dict(sys.modules):
    from message_base import BaseMessageInfo, FormatInfo, GroupInfo, MessageBase, Seg, UserInfo
    from system_event import build_system_event, build_system_event_route, classify_system_event_route, get_system_event


def definitions(path, *names, **dependencies):
    """Load the selected definitions with explicit stand-ins for external services."""
    source = (ROOT / path).read_text(encoding="utf-8-sig")
    module = ast.parse(source, path)
    module.body = [
        node for node in module.body
        if getattr(node, "name", None) in names
        or (isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) in names)
    ]
    exec(compile(module, path, "exec"), dependencies)
    return dependencies[names[0]]


logger = Mock()
random = Mock()
send_api = NS()
SnowLumaBridge = definitions(
    "NachoBot-SnowLuma-Adapter/src/bridge.py",
    "SnowLumaBridge", "_QQ_RE", "_BASE_ACCEPT_FORMAT", "get_accept_format",
    logger=logger, re=re, random=random, time=time, asyncio=asyncio, json=json, Mapping=Mapping,
    BaseMessageInfo=BaseMessageInfo, FormatInfo=FormatInfo, GroupInfo=GroupInfo, MessageBase=MessageBase, Seg=Seg,
    build_system_event=build_system_event, build_system_event_route=build_system_event_route,
    global_config=NS(chat=NS(enable_poke=True), voice=NS(use_tts=False), nachobot=NS(platform_name="qq")),
    normalize_original_timestamp=lambda ts, received: (ts or received, "test"),
    safe_exception=lambda exc: f"{type(exc).__name__}: {exc}",
)
SendCommandHandleClass = definitions(
    "NachoBot-Napcat-Adapter/src/send_handler/send_command_handler.py", "SendCommandHandleClass",
    CommandType=NS(SEND_POKE=NS(value="send_poke")),
)
routing_peer = definitions(
    "NachoBot/src/chat/message_receive/bot.py", "_routing_user_info_for_system_event",
    UserInfo=UserInfo, classify_system_event_route=classify_system_event_route,
)
ChatStream = definitions("NachoBot/src/chat/message_receive/chat_stream.py", "ChatStream", time=time)
activation = NS(ALWAYS="always", NEVER="never")
BaseAction = definitions(
    "NachoBot/src/plugin_system/base/base_action.py", "BaseAction",
    ABC=ABC, abstractmethod=abstractmethod, logger=logger, ActionActivationType=activation,
    get_system_event=get_system_event,
)
ActivePokeAction = definitions(
    "NachoBot/plugins/poke_plugin/plugin.py", "ActivePokeAction",
    BaseAction=BaseAction, ActionActivationType=activation, logger=logger, re=re, send_api=send_api,
)


class Poke(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        logger.reset_mock()
        random.random.return_value = 0.9
        b = self.bridge = object.__new__(SnowLumaBridge)
        b._notice_allowed = AsyncMock(return_value=True)
        b._get_stranger_info = AsyncMock(return_value={"nickname": "peer"})
        b._get_self_info = AsyncMock(return_value={"nickname": "bot"})
        b.client = NS(call_action=AsyncMock(return_value={}), action_error=lambda result: None)
        b.qqcall_runtime = NS(intercept_outbound=AsyncMock(return_value=False))
        b.router = NS(send_message=AsyncMock(return_value=True))
        self.peer = UserInfo("qq", "12345678", "peer")
        self.stream = ChatStream("test", "qq", self.peer)
        self.commands = []
        send_api.command_to_stream = definitions(
            "NachoBot/src/plugin_system/apis/send_api.py", "command_to_stream",
            Seg=Seg, _send_to_target=self.transport,
        )

    async def transport(self, *, message_segment, stream_id, **kwargs):
        self.assertEqual(stream_id, self.stream.stream_id)
        self.commands.append(message_segment.data)
        info = BaseMessageInfo(platform="qq", group_info=self.stream.group_info, user_info=self.stream.user_info)
        wire = MessageBase(info, message_segment).to_dict()
        await self.bridge.handle_core_message(json.loads(json.dumps(wire)))
        return True  # successful enqueue, independent of adapter result

    async def notice(self, **data):
        await self.bridge._handle_notice(
            dict(notice_type="notify", sub_type="poke", user_id=12345678, self_id=98765432, target_id=98765432)
        )
        incoming = MessageBase.from_dict(self.bridge.router.send_message.await_args.args[0].to_dict())
        self.assertIsNone(incoming.message_info.user_info)
        event = get_system_event(incoming)
        self.stream.user_info = routing_peer(incoming, event)
        message = NS(chat_info=self.stream, user_info=None, additional_config=incoming.message_info.additional_config)
        action = ActivePokeAction(chat_stream=self.stream, action_message=message, action_data=data)
        self.assertIsNone(action.user_id)
        self.assertEqual(action.target_id, "12345678")
        return action

    def check_private(self):
        self.bridge.client.call_action.assert_awaited_once_with("send_poke", {"user_id": 12345678})
        self.assertEqual(self.commands[0]["args"], {"qq_id": "12345678"})
        logger.error.assert_not_called()

    async def test_senderless(self):
        action = await self.notice()
        self.assertTrue((await action.execute())[0])
        self.assertIsNone(action.user_id)
        self.check_private()

    async def test_unmatched_text(self):
        action = await self.notice(poke_keywords="戳了戳")
        action.napcat_get_user_id_by_name = AsyncMock(return_value=None)
        self.assertTrue((await action.execute())[0])
        self.check_private()
        action.napcat_get_user_id_by_name.assert_not_awaited()

    async def test_private_numeric_text_and_group_hint(self):
        action = await self.notice(poke_keywords="55555555", group_id="33333333")
        self.assertTrue((await action.execute())[0])
        self.check_private()

    async def test_ordinary_private(self):
        msg = NS(chat_info=self.stream, user_info=self.peer, additional_config={})
        action = ActivePokeAction(chat_stream=self.stream, action_message=msg)
        self.assertTrue((await action.execute())[0])
        self.check_private()

    async def test_no_action_message(self):
        action = ActivePokeAction(chat_stream=self.stream)
        self.assertTrue((await action.execute())[0])
        self.check_private()

    async def test_missing_or_invalid_peer(self):
        for uid in (None, "", "0", "-2", True, "other"):
            self.stream.user_info = UserInfo("qq", uid) if uid is not None else None
            action = ActivePokeAction(chat_stream=self.stream, action_data={"poke_keywords": "55555555"})
            self.assertFalse((await action.execute())[0])
        self.assertEqual(self.commands, [])

    async def test_self(self):
        action = await self.notice(self_id="12345678")
        self.assertFalse((await action.execute())[0])
        self.assertEqual(self.commands, [])

    async def test_group(self):
        self.stream.group_info = GroupInfo("qq", "33333333")
        msg = NS(chat_info=self.stream, user_info=self.peer, additional_config={})
        action = ActivePokeAction(chat_stream=self.stream, action_message=msg, action_data={"poke_keywords": "55555555"})
        self.assertTrue((await action.execute())[0])
        self.bridge.client.call_action.assert_awaited_once_with("send_poke", {"user_id": 55555555, "group_id": 33333333})

    async def test_group_history(self):
        self.stream.group_info = GroupInfo("qq", "33333333")
        action = ActivePokeAction(chat_stream=self.stream, action_data={"poke_keywords": "hello"})
        action.napcat_get_user_id_from_group_history_by_msg = AsyncMock(return_value="55555555")
        self.assertTrue((await action.execute())[0])
        action.napcat_get_user_id_from_group_history_by_msg.assert_awaited_once_with("hello", "33333333")
        self.bridge.client.call_action.assert_awaited_once_with("send_poke", {"user_id": 55555555, "group_id": 33333333})

    async def test_group_unresolved(self):
        self.stream.group_info = GroupInfo("qq", "33333333")
        action = ActivePokeAction(chat_stream=self.stream)
        self.assertFalse((await action.execute())[0])
        self.assertEqual(self.commands, [])

    async def test_invalid_adapter_commands(self):
        for args in ({}, {"qq_id": None}, {"qq_id": "0"}, {"qq_id": -1}, {"qq_id": True}, {"qq_id": "abc"}):
            await self.transport(message_segment=Seg("command", {"name": "SEND_POKE", "args": args}), stream_id="test")
        self.bridge.client.call_action.assert_not_awaited()
        logger.error.assert_not_called()
        self.assertEqual(logger.warning.call_count, 6)

    async def test_invalid_group_does_not_become_private(self):
        self.stream.group_info = GroupInfo("qq", "0")
        action = ActivePokeAction(chat_stream=self.stream, action_data={"poke_keywords": "55555555"})
        self.assertFalse((await action.execute())[0])
        self.assertEqual(self.commands, [])
        await self.transport(
            message_segment=Seg("command", {"name": "SEND_POKE", "args": {"qq_id": "55555555"}}),
            stream_id="test",
        )
        self.bridge.client.call_action.assert_not_awaited()
        logger.warning.assert_called()
        logger.error.assert_not_called()

    async def test_adapter_failure_is_not_a_platform_ack(self):
        action = await self.notice()
        self.bridge.client.action_error = lambda response: "simulated failure"
        submitted, description = await action.execute()
        self.assertTrue(submitted)
        self.assertIn("未确认", description)
        logger.warning.assert_called()

    async def test_fast_path(self):
        random.random.return_value = 0.1
        action = await self.notice()
        self.bridge.client.call_action.assert_awaited_once_with("send_poke", {"user_id": 12345678})
        self.assertEqual(get_system_event(action.action_message)["data"]["fast_poke"]["result"], "success")
        self.assertEqual(self.commands, [])

    async def test_napcat_mapping(self):
        action = await self.notice()
        self.assertTrue((await action.execute())[0])
        _, params = SendCommandHandleClass.handle_poke_command(self.commands[0]["args"], None)
        self.assertEqual(params["user_id"], 12345678)


if __name__ == "__main__":
    unittest.main(verbosity=2)
