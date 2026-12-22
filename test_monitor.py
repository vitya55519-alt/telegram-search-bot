import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon import functions, types, utils
from telethon.errors import FloodWaitError

import monitor
from monitor import ChatMonitor, parse_chat_refs
from storage import Storage


def chat(ident, username=None, *, left=True, title=None):
    return types.Channel(
        id=ident, access_hash=ident, title=title or f"Chat {ident}", photo=types.ChatPhotoEmpty(),
        date=None, username=username, megagroup=True, left=left,
    )


def msg(ident, text="text"):
    return SimpleNamespace(id=ident, message=text)


class FakeClient:
    def __init__(self):
        self.entities = {}
        self.history = {}
        self.invites = {}
        self.calls = []
        self.fail = {}

    async def get_entity(self, value):
        self.calls.append(("entity", value))
        found = self.entities.get(value)
        if found is None:
            raise ValueError("No user has that username")
        if isinstance(found, Exception):
            raise found
        return found

    async def __call__(self, request):
        if isinstance(request, functions.messages.CheckChatInviteRequest):
            return self.invites[request.hash]
        raise AssertionError(request)

    async def get_messages(self, entity, limit=None, min_id=0, reverse=False):
        key = utils.get_peer_id(entity)
        self.calls.append(("history", key, min_id))
        error = self.fail.pop(key, None)
        if error:
            raise error
        items = [m for m in self.history.get(key, []) if m.id > min_id]
        items.sort(key=lambda m: m.id, reverse=not reverse)
        return items[:limit] if limit else items


class ParseTests(unittest.TestCase):
    def test_links_usernames_invites_and_ids(self):
        refs = parse_chat_refs(
            "https://t.me/Baraholka, @other_chat\nt.me/+AbCdEf123 t.me/joinchat/XyZ "
            "t.me/news_chat/123 t.me/c/1234567/9 -1001234567 plainname t.me/s/feed_one привет"
        )
        self.assertEqual(refs, [
            ("username", "baraholka"), ("username", "other_chat"), ("invite", "AbCdEf123"),
            ("invite", "XyZ"), ("username", "news_chat"), ("id", -1001234567),
            ("username", "plainname"), ("username", "feed_one"),
        ])

    def test_duplicates_are_dropped(self):
        self.assertEqual(parse_chat_refs("@chat_one https://t.me/chat_one"), [("username", "chat_one")])


class MonitorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.storage = Storage(self.tmp.name)
        self.client = FakeClient()
        self.on_message = AsyncMock()
        self.busy = False
        self.monitor = ChatMonitor(self.storage, lambda: [self.client], self.on_message, lambda: self.busy)
        patcher = patch("monitor.asyncio.sleep", new_callable=AsyncMock)
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    async def test_add_resolves_public_chat_and_remembers_last_message(self):
        public = chat(10, "baraholka")
        self.client.entities["baraholka"] = public
        self.client.history[utils.get_peer_id(public)] = [msg(1), msg(7)]
        added, existing, failed = await self.monitor.add([("username", "baraholka")])
        self.assertEqual(added, ["Chat 10"])
        saved = Storage(self.tmp.name).monitor_chats
        self.assertEqual(saved, [{"id": utils.get_peer_id(public), "title": "Chat 10",
                                  "username": "baraholka", "last_id": 7}])
        added, existing, failed = await self.monitor.add([("username", "baraholka")])
        self.assertEqual((added, existing), ([], ["Chat 10"]))

    async def test_add_rejects_users_unknown_and_unjoined_invites(self):
        self.client.entities["person"] = types.User(id=5, username="person")
        self.client.invites["closed"] = types.ChatInvite(
            title="Secret", photo=types.PhotoEmpty(id=0), participants_count=3, color=0,
        )
        joined = chat(11, None, left=False, title="Our group")
        self.client.invites["ours"] = types.ChatInviteAlready(chat=joined)
        added, _, failed = await self.monitor.add([
            ("username", "person"), ("username", "missing"), ("invite", "closed"), ("invite", "ours"),
        ])
        self.assertEqual(added, ["Our group"])
        reasons = dict(failed)
        self.assertIn("пользователь", reasons["@person"])
        self.assertEqual(reasons["@missing"], "не найден")
        self.assertIn("вступите", reasons["t.me/+closed"])

    async def test_long_flood_stops_adding_the_rest(self):
        self.client.entities["first"] = FloodWaitError(request=None, capture=300)
        added, _, failed = await self.monitor.add([("username", "first"), ("username", "second")])
        self.assertEqual(added, [])
        self.assertEqual(len(failed), 2)
        self.assertNotIn(("entity", "second"), self.client.calls)

    async def test_poll_sends_only_new_messages_and_saves_progress(self):
        public = chat(20, "market")
        key = utils.get_peer_id(public)
        self.client.entities["market"] = public
        self.storage.set_monitor_chats([{"id": key, "title": "Market", "username": "market", "last_id": 5}])
        self.client.history[key] = [msg(4), msg(5), msg(6, "продам"), msg(7, "куплю")]
        seen = await self.monitor.poll_once()
        self.assertEqual(seen, 2)
        self.assertEqual([c.args[1].id for c in self.on_message.await_args_list], [6, 7])
        self.assertEqual(Storage(self.tmp.name).monitor_chats[0]["last_id"], 7)
        self.on_message.reset_mock()
        self.assertEqual(await self.monitor.poll_once(), 0)
        self.on_message.assert_not_awaited()
        self.assertEqual(self.client.calls.count(("entity", "market")), 1)

    async def test_first_poll_without_last_id_only_sets_baseline(self):
        public = chat(21, "fresh")
        key = utils.get_peer_id(public)
        self.client.entities["fresh"] = public
        self.storage.set_monitor_chats([{"id": key, "title": "Fresh", "username": "fresh", "last_id": 0}])
        self.client.history[key] = [msg(1), msg(2)]
        await self.monitor.poll_once()
        self.on_message.assert_not_awaited()
        self.assertEqual(Storage(self.tmp.name).monitor_chats[0]["last_id"], 2)

    async def test_member_chats_are_left_to_realtime_updates(self):
        joined = chat(22, "joined_chat", left=False)
        key = utils.get_peer_id(joined)
        self.client.entities["joined_chat"] = joined
        self.storage.set_monitor_chats([{"id": key, "title": "J", "username": "joined_chat", "last_id": 1}])
        self.client.history[key] = [msg(2, "продам")]
        await self.monitor.poll_once()
        await self.monitor.poll_once()
        self.on_message.assert_not_awaited()
        self.assertFalse([c for c in self.client.calls if c[0] == "history"])

    async def test_long_flood_pauses_polling_and_busy_search_skips_it(self):
        public = chat(23, "busy_chat")
        key = utils.get_peer_id(public)
        self.client.entities["busy_chat"] = public
        self.storage.set_monitor_chats([{"id": key, "title": "B", "username": "busy_chat", "last_id": 1}])
        self.client.fail[key] = FloodWaitError(request=None, capture=900)
        await self.monitor.poll_once()
        self.assertGreater(self.monitor.paused_until, time.monotonic() + 800)
        calls = len(self.client.calls)
        await self.monitor.poll_once()
        self.assertEqual(len(self.client.calls), calls)
        self.monitor.paused_until = 0
        self.busy = True
        await self.monitor.poll_once()
        self.assertEqual(len(self.client.calls), calls)

    async def test_removed_chat_is_not_restored_by_poll_progress(self):
        public = chat(24, "gone")
        key = utils.get_peer_id(public)
        self.storage.set_monitor_chats([{"id": key, "title": "G", "username": "gone", "last_id": 1}])
        self.monitor.remove(0)
        self.storage.set_monitor_last_ids({key: 9})
        self.assertEqual(Storage(self.tmp.name).monitor_chats, [])

    def test_poll_interval_default(self):
        self.assertEqual(monitor.POLL_SECONDS, 60)


if __name__ == "__main__":
    unittest.main()
