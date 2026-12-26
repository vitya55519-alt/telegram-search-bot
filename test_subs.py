import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telethon import types
from telethon.errors import UserIsBlockedError

from test_bot import BotTestCase, bot  # test_bot задаёт переменные окружения до импорта bot

NEWCOMER = 8781358387


def buttons_of(call):
    return [button for row in (call.kwargs.get("buttons") or []) for button in row]


class SubscriberTests(BotTestCase):
    def setUp(self):
        super().setUp()
        self.person = types.User(id=NEWCOMER, first_name="Иван", username="ivan_p", access_hash=1)
        self.bot.bot.get_entity = AsyncMock(return_value=self.person)

    def stranger_start(self):
        return SimpleNamespace(
            sender_id=NEWCOMER, is_private=True, respond=AsyncMock(),
            message=SimpleNamespace(text="/start", media=None),
            get_sender=AsyncMock(return_value=self.person),
        )

    def callback(self, data: bytes, sender_id: int = 1):
        return SimpleNamespace(
            sender_id=sender_id, is_private=True, data=data,
            answer=AsyncMock(), respond=AsyncMock(), edit=AsyncMock(),
        )

    def sent_to(self, user_id):
        return [call.args[1] for call in self.bot.bot.send_message.call_args_list if call.args[0] == user_id]

    async def test_newcomer_start_asks_admin_once(self):
        await self.bot.cmd_start(self.stranger_start())
        await self.bot.cmd_start(self.stranger_start())
        calls = [c for c in self.bot.bot.send_message.call_args_list if c.args[0] == bot.ADMIN_ID]
        self.assertEqual(len(calls), 1)
        self.assertIn(str(NEWCOMER), calls[0].args[1])
        self.assertIn("@ivan_p", calls[0].args[1])
        self.assertIn(f"sub:add:{NEWCOMER}".encode(), [b.data for b in buttons_of(calls[0])])

    async def test_approve_button_subscribes_and_tells_him(self):
        await self.bot.cmd_start(self.stranger_start())
        pressed = self.callback(f"sub:add:{NEWCOMER}".encode())
        await self.bot.on_callback(pressed)
        self.assertEqual(self.storage.subscribers, {NEWCOMER: "@ivan_p"})
        self.assertIn("включили уведомления", self.sent_to(NEWCOMER)[0])
        self.assertIn("подписан", pressed.edit.call_args.args[0])

    async def test_he_gets_the_same_alert_as_admin(self):
        self.storage.add_subscriber(NEWCOMER, "@ivan_p")
        self.bot.watch_words = ["ручк*"]
        message = SimpleNamespace(
            id=5, message="продам ручку паркер", date=bot_date(), sender_id=42,
            get_sender=AsyncMock(return_value=None), fwd_from=None, post=False,
        )
        sent = await self.bot.alert_message(None, message, chat_id=-1001, title="Барахолка")
        self.assertTrue(sent)
        self.assertEqual(self.sent_to(bot.ADMIN_ID), self.sent_to(NEWCOMER))
        self.assertIn("ручку", self.sent_to(NEWCOMER)[0])

    async def test_blocked_subscriber_is_removed(self):
        self.storage.add_subscriber(NEWCOMER, "@ivan_p")

        async def send(user_id, *args, **kwargs):
            if user_id == NEWCOMER:
                raise UserIsBlockedError(request=None)

        self.bot.bot.send_message = AsyncMock(side_effect=send)
        await self.bot.send_alert("⚠️ слово")
        self.assertEqual(self.storage.subscribers, {})
        self.assertIn("заблокировал бота", self.bot.bot.send_message.call_args_list[-1].args[1])

    async def test_sub_command_by_id(self):
        self.event.message = SimpleNamespace(text=f"/sub {NEWCOMER}", media=None)
        await self.bot.cmd_sub(self.event)
        self.assertIn(NEWCOMER, self.storage.subscribers)
        self.assertIn("подписан", self.responses()[-1])

    async def test_sub_command_for_someone_who_never_started_the_bot(self):
        self.bot.bot.get_entity = AsyncMock(side_effect=ValueError("not found"))
        self.event.message = SimpleNamespace(text="/sub 123456789", media=None)
        await self.bot.cmd_sub(self.event)
        self.assertEqual(self.storage.subscribers, {})
        self.assertIn("/start", self.responses()[-1])

    async def test_subs_panel_unsubscribes_on_tap(self):
        self.storage.add_subscriber(NEWCOMER, "@ivan_p")
        opened = self.callback(b"s:open")
        await self.bot.on_callback(opened)
        rows = buttons_of(opened.respond.call_args)
        tap = next(b for b in rows if b.text.startswith("❌ @ivan_p"))
        await self.bot.on_callback(self.callback(tap.data))
        self.assertEqual(self.storage.subscribers, {})

    async def test_subscriber_start_says_alerts_are_on(self):
        self.storage.add_subscriber(NEWCOMER, "@ivan_p")
        event = self.stranger_start()
        await self.bot.cmd_start(event)
        self.assertIn("Уведомления по словам включены", event.respond.call_args.args[0])
        self.assertEqual(self.sent_to(bot.ADMIN_ID), [])

    async def test_stranger_cannot_approve(self):
        await self.bot.on_callback(self.callback(f"sub:add:{NEWCOMER}".encode(), sender_id=NEWCOMER))
        self.assertEqual(self.storage.subscribers, {})

    def test_monitor_menu_has_subscribers(self):
        self.assertIn(b"s:open", [b.data for row in bot.MONITOR_BUTTONS for b in row])


def bot_date():
    from datetime import datetime, timezone
    return datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)


if __name__ == "__main__":
    unittest.main()
