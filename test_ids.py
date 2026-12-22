import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon import types

from test_bot import BotTestCase, fake_client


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



if __name__ == "__main__":
    unittest.main()
