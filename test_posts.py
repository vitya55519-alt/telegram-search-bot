import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon import types

from test_bot import BotTestCase, bot_now, fake_client


class PostFilterTests(BotTestCase):
    def setUp(self):
        super().setUp()
        self.bot.watch_words = ["ручк*"]
        self.group = types.Channel(
            id=700, access_hash=1, title="Обсуждение", photo=types.ChatPhotoEmpty(),
            date=bot_now(), username="news_chat", megagroup=True,
        )
        self.channel = types.Channel(
            id=701, access_hash=1, title="Новости", photo=types.ChatPhotoEmpty(),
            date=bot_now(), username="news", broadcast=True,
        )

    def message(self, text="Продам ручку Parker", msg_id=5, fwd_from=None):
        return SimpleNamespace(
            id=msg_id, message=text, date=bot_now(), sender_id=42, fwd_from=fwd_from,
            get_sender=AsyncMock(return_value=types.User(id=42, username="seller")),
        )

    def alerts(self):
        return [call.args[1] for call in self.bot.bot.send_message.await_args_list]

    async def test_channel_post_update_is_skipped_before_any_request(self):
        event = SimpleNamespace(
            out=False, is_private=False, is_channel=True, is_group=False, chat_id=-1000000000701,
            message=self.message(), get_chat=AsyncMock(return_value=self.channel),
        )
        await self.bot.on_group_message(event)
        event.get_chat.assert_not_awaited()
        self.assertEqual(self.alerts(), [])

    async def test_posts_and_their_discussion_copies_are_skipped_comments_alert(self):
        self.assertFalse(await self.bot.alert_message(self.channel, self.message(msg_id=1)))
        copy = self.message(msg_id=2, fwd_from=SimpleNamespace(channel_post=1))
        self.assertFalse(await self.bot.alert_message(self.group, copy))
        self.assertTrue(await self.bot.alert_message(self.group, self.message(msg_id=3)))
        self.assertEqual(len(self.alerts()), 1)

    async def test_group_message_update_still_alerts(self):
        event = SimpleNamespace(
            out=False, is_private=False, is_channel=True, is_group=True, chat_id=-1000000000700,
            message=self.message(), get_chat=AsyncMock(return_value=self.group),
        )
        await self.bot.on_group_message(event)
        self.assertEqual(len(self.alerts()), 1)

    async def test_monitor_posts_setting_brings_posts_back(self):
        with patch("bot.MONITOR_POSTS", True):
            self.assertTrue(await self.bot.alert_message(self.channel, self.message()))

    async def test_connecting_or_removing_an_account_rediscovers_comments(self):
        self.bot.monitor.discovered_at = 123.0
        login = fake_client(me=types.User(id=200, first_name="Second", username="second"))
        await self.bot._finish_add_account(self.event, login)
        self.assertEqual(self.bot.monitor.discovered_at, 0)
        self.assertIn(200, self.bot.clients)
        self.bot.monitor.discovered_at = 123.0
        self.bot.forget_account = AsyncMock()
        self.assertIsNone(await self.bot.remove_account(200))
        self.assertEqual(self.bot.monitor.discovered_at, 0)

    def test_monitor_text_says_posts_are_not_sent(self):
        self.assertIn("Посты каналов не присылаются", self.bot.monitor_text())


if __name__ == "__main__":
    unittest.main()
