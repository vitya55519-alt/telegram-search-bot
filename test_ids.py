import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon import types

import bot
from test_bot import BotTestCase, bot_now, fake_client


def known_client(*known):
    """Аккаунт, который знает только перечисленных людей (по ID и нику)."""
    client = fake_client()
    people = {}
    for user in known:
        people[user.id] = user
        if user.username:
            people[user.username] = user

    async def get_entity(target):
        if target in people:
            return people[target]
        raise ValueError("Could not find the input entity")

    client.get_entity = AsyncMock(side_effect=get_entity)
    client.side_effect = None
    return client


class IdSearchTests(BotTestCase):
    def setUp(self):
        super().setUp()
        self.hidden = types.User(id=555000111, first_name="Скрытый", access_hash=1)

    def use_clients(self, *clients):
        self.bot.clients = {index: client for index, client in enumerate(clients, 1)}

    async def test_id_is_found_through_the_account_that_knows_the_person(self):
        first, second = known_client(), known_client(self.hidden)
        self.use_clients(first, second)
        self.assertIs(await self.bot.resolve_user("555000111"), self.hidden)
        first.get_entity.assert_awaited_once_with(555000111)
        second.get_entity.assert_awaited_once_with(555000111)

    async def test_unknown_id_explains_why_and_suggests_username(self):
        self.use_clients(known_client())
        self.assertIsNone(await self.bot.resolve_user("555000111"))
        text = self.bot.not_found_text("555000111")
        self.assertIn("общий чат", text)
        self.assertIn("@username", text)
        self.assertIn("контактах", self.bot.not_found_text("+79990001122"))

    async def test_stranger_gets_the_reason_when_id_is_unknown(self):
        self.use_clients(known_client())
        self.event.sender_id = 22
        await self.bot.run_search(self.event, "555000111")
        self.assertIn("общий чат", self.status.edit.call_args.args[0])

    async def test_username_is_resolved_once_not_on_every_account(self):
        first, second = known_client(), known_client()
        self.use_clients(first, second)
        self.assertIsNone(await self.bot.resolve_user("@nobody_here"))
        first.get_entity.assert_awaited_once_with("@nobody_here")
        second.get_entity.assert_not_awaited()

    async def test_each_account_searches_with_its_own_copy_and_unknown_ones_are_noted(self):
        mine = types.User(id=555000111, first_name="Скрытый", access_hash=2)
        first, second = known_client(), known_client(mine)
        self.use_clients(first, second)
        runners = []

        def make_runner(client, user, **kwargs):
            runners.append((client, user))
            return SimpleNamespace(run=AsyncMock(return_value=dict(self.result, user=user, notes=[])))

        with patch("bot.SearchRunner", side_effect=make_runner):
            result = await self.bot.deep_search(self.hidden)
        self.assertEqual(runners, [(second, mine)])
        self.assertTrue(any("не знаком: 1" in note for note in result["notes"]))



class LinkAndForwardTests(BotTestCase):
    def setUp(self):
        super().setUp()
        self.person = types.User(id=555000111, first_name="Скрытый", access_hash=3)
        self.event.sender_id = 22

    def test_message_links_are_parsed(self):
        self.assertEqual(bot.parse_message_link("https://t.me/news/12?comment=345"),
                         {"chat": "news", "msg": 12, "comment": 345})
        self.assertEqual(bot.parse_message_link("t.me/market_chat/77"),
                         {"chat": "market_chat", "msg": 77, "comment": None})
        self.assertEqual(bot.parse_message_link("https://t.me/c/1234567/89"),
                         {"chat": 1234567, "msg": 89, "comment": None})
        self.assertEqual(bot.parse_message_link("https://t.me/forum_chat/5/678")["msg"], 678)
        self.assertIsNone(bot.parse_message_link("@someone"))
        self.assertIsNone(bot.parse_message_link("555000111"))

    def test_forward_author_kinds(self):
        def message(**fwd):
            return SimpleNamespace(fwd_from=SimpleNamespace(**fwd))
        self.assertEqual(bot.forward_author(message(from_id=types.PeerUser(5))), ("user", 5))
        self.assertEqual(bot.forward_author(message(from_id=None, from_name="Вася")), ("hidden", "Вася"))
        self.assertEqual(bot.forward_author(message(from_id=types.PeerChannel(7))), ("channel", None))
        self.assertIsNone(bot.forward_author(SimpleNamespace(fwd_from=None)))

    async def test_forwarded_comment_shows_id_and_searches_it(self):
        self.bot.run_search = AsyncMock()
        self.event.message = SimpleNamespace(
            text="продам ручку", media=None,
            fwd_from=SimpleNamespace(from_id=types.PeerUser(555000111), from_name=None),
        )
        await self.bot.cmd_any(self.event)
        self.assertIn("555000111", self.responses()[0])
        self.bot.run_search.assert_awaited_once_with(self.event, "555000111")

    async def test_hidden_forward_asks_for_a_link(self):
        self.bot.run_search = AsyncMock()
        self.event.message = SimpleNamespace(
            text="продам ручку", media=None, fwd_from=SimpleNamespace(from_id=None, from_name="Вася"),
        )
        await self.bot.cmd_any(self.event)
        self.bot.run_search.assert_not_awaited()
        self.assertIn("Копировать ссылку", self.responses()[0])

    async def test_comment_link_gives_the_author_with_this_accounts_key(self):
        channel = types.Channel(id=10, title="News", photo=types.ChatPhotoEmpty(), date=None,
                                access_hash=1, username="news", broadcast=True)
        group = types.Channel(id=11, title="News chat", photo=types.ChatPhotoEmpty(), date=None,
                              access_hash=1, megagroup=True)
        client = known_client()
        client.get_entity = AsyncMock(return_value=channel)
        client.side_effect = AsyncMock(return_value=SimpleNamespace(
            messages=[SimpleNamespace(peer_id=types.PeerChannel(11))], chats=[group],
        ))
        client.get_messages = AsyncMock(return_value=SimpleNamespace(sender=self.person))
        self.bot.clients = {1: client}
        user = await self.bot.user_from_link(bot.parse_message_link("https://t.me/news/12?comment=345"))
        self.assertIs(user, self.person)
        client.get_messages.assert_awaited_once_with(group, ids=345)

    async def test_account_that_does_not_know_the_person_learns_him_from_found_message(self):
        first_copy = types.User(id=555000111, first_name="Скрытый", access_hash=1)
        second_copy = types.User(id=555000111, first_name="Скрытый", access_hash=2)
        first, second = known_client(first_copy), known_client()
        public = types.Channel(id=20, title="Market", photo=types.ChatPhotoEmpty(), date=None,
                               access_hash=1, username="market_chat", megagroup=True)
        second.get_entity = AsyncMock(side_effect=lambda target: public if target == "market_chat"
                                      else (_ for _ in ()).throw(ValueError("unknown")))
        second.get_messages = AsyncMock(return_value=SimpleNamespace(sender=second_copy))
        self.bot.clients = {1: first, 2: second}
        found = {"name": "Market", "public": True, "source": "dialogs", "count": 1, "limited": False,
                 "messages": [{"id": 77, "date": bot_now(), "text": "ручка",
                               "link": "https://t.me/market_chat/77"}]}
        runners = []

        def make_runner(client, user, **kwargs):
            runners.append((client, user))
            chats = [found] if client is first else []
            return SimpleNamespace(run=AsyncMock(return_value=dict(self.result, user=user, chats=chats, notes=[])))

        with patch("bot.SearchRunner", side_effect=make_runner):
            result = await self.bot.deep_search(first_copy)
        self.assertEqual(runners, [(first, first_copy), (second, second_copy)])
        self.assertFalse(any("не знаком" in note for note in result["notes"]))



if __name__ == "__main__":
    unittest.main()
