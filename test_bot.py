import os
import stat
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

with patch.dict(os.environ, {"API_ID": "1", "API_HASH": "test", "BOT_TOKEN": "test", "ADMIN_ID": "1"}), patch("dotenv.load_dotenv"):
    import bot

from telethon import types
from telethon.errors import (
    FloodWaitError, PasswordHashInvalidError, PhoneCodeInvalidError,
    SessionPasswordNeededError,
)
from telethon.extensions import html
from telethon.tl.types.auth import SentCodeTypeApp

from monitor import ChatMonitor
from sense_filter import SenseFilter
from storage import Storage


def fake_client(connected=True, authorized=True, me=None):
    client = MagicMock()
    client.is_connected = MagicMock(return_value=connected)
    client.connect = AsyncMock()
    client.disconnect = AsyncMock()
    client.log_out = AsyncMock()
    client.is_user_authorized = AsyncMock(return_value=authorized)
    client.get_me = AsyncMock(return_value=me)
    client.send_code_request = AsyncMock()
    client.sign_in = AsyncMock()
    client.session = SimpleNamespace(save=lambda: "session-string")
    return client


class BotTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.storage = Storage(self.tmp.name)
        self.bot = bot.DeepSearchBot.__new__(bot.DeepSearchBot)
        self.bot.storage = self.storage
        self.bot.bot = SimpleNamespace(send_message=AsyncMock())
        self.bot.busy = False
        self.bot.owner_ids = {1}
        self.bot.next_search_at = 0
        self.bot.clients = {}
        self.bot.names = {}
        self.bot.env_account_id = None
        self.bot.watch_words = []
        self.bot.pending_logins = {}
        self.bot.pending_input = {}
        self.bot.search_cooldowns = {}
        self.bot.recent_alerts = {}
        self.bot.newcomers = {}
        self.bot.sense = SenseFilter(api_key="")
        self.bot.monitor = ChatMonitor(
            self.storage, lambda: self.bot.all_user_clients, self.bot.alert_message, lambda: self.bot.busy,
        )
        self.user = types.User(id=100, first_name="Test", username="testuser")
        self.scanner = fake_client(me=self.user)
        self.bot.clients[100] = self.scanner
        self.bot.names[100] = "@testuser"
        self.result = {
            "user": self.user, "chats": [], "public": [], "private": [],
            "total_messages": 0, "discovered": [], "external_found": 2,
            "checked": 2, "external_checked": 2, "mentions": [],
            "notes": [], "retry_after": 0,
        }
        self.status = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())
        self.event = SimpleNamespace(
            sender_id=1, is_private=True, respond=AsyncMock(return_value=self.status),
            message=SimpleNamespace(text="@testuser", media=None),
            delete=AsyncMock(), edit=AsyncMock(), answer=AsyncMock(),
        )

    def responses(self):
        return [call.args[0] for call in self.event.respond.call_args_list]


class BotTests(BotTestCase):
    def test_session_string_is_optional(self):
        with patch("bot.USER_SESSION_STRING", ""), patch("bot.TelegramClient") as client:
            instance = bot.DeepSearchBot(storage=self.storage)
        self.assertEqual(instance.clients, {})
        self.assertEqual(client.call_count, 1)

    async def test_start_without_accounts_offers_connect_button(self):
        self.bot.clients = {}
        await self.bot.cmd_start(self.event)
        call = self.event.respond.call_args
        self.assertIn("подключите свой Telegram-аккаунт", call.args[0])
        self.assertIn(bot.ADD_BUTTON, call.kwargs["buttons"][0])

    async def test_start_text_with_accounts(self):
        await self.bot.cmd_start(self.event)
        text = html.parse(self.event.respond.call_args.args[0])[0]
        self.assertIn("Пришлите @ник, ID или телефон", text)
        self.assertIn("Подключено аккаунтов: 1, на связи: 1", text)

    async def test_group_cannot_receive_private_search_results(self):
        self.event.is_private = False
        self.bot.run_search = AsyncMock()
        await self.bot.cmd_any(self.event)
        self.bot.run_search.assert_not_awaited()
        self.assertFalse(self.bot.is_admin(self.event))

    async def test_unauthorized_user_when_public_search_is_off(self):
        self.event.sender_id = 22
        self.bot.run_search = AsyncMock()
        with patch("bot.PUBLIC_SEARCH", False):
            await self.bot.cmd_any(self.event)
        self.bot.run_search.assert_not_awaited()
        self.assertIn("Доступ к поиску не выдан", self.event.respond.call_args.args[0])

    async def test_search_without_accounts_offers_connect_button(self):
        self.bot.clients = {}
        self.bot.resolve_user = AsyncMock()
        await self.bot.run_search(self.event, "@testuser")
        self.bot.resolve_user.assert_not_awaited()
        self.assertIn("подключите Telegram-аккаунт", self.responses()[-1])

    async def test_search_while_accounts_offline_triggers_reconnect(self):
        self.scanner.is_connected.return_value = False
        self.bot.check_clients = AsyncMock()
        self.bot.resolve_user = AsyncMock()
        await self.bot.run_search(self.event, "@testuser")
        await bot.asyncio.sleep(0)
        self.bot.resolve_user.assert_not_awaited()
        self.bot.check_clients.assert_awaited()
        self.assertIn("переподключаю", self.responses()[-1])

    async def test_cooldown_prevents_calls(self):
        self.bot.next_search_at = time.monotonic() + 100
        self.bot.resolve_user = AsyncMock()
        await self.bot.run_search(self.event, "@testuser")
        self.bot.resolve_user.assert_not_awaited()
        self.assertIn("ограничил", self.event.respond.call_args.args[0])

    async def test_busy_search_is_not_started_twice(self):
        self.bot.busy = True
        self.bot.resolve_user = AsyncMock()
        await self.bot.run_search(self.event, "@testuser")
        self.bot.resolve_user.assert_not_awaited()

    async def test_floodwait_during_resolution_releases_busy_and_sets_cooldown(self):
        self.bot.resolve_user = AsyncMock(side_effect=FloodWaitError(request=None, capture=75))
        await self.bot.run_search(self.event, "@testuser")
        self.assertFalse(self.bot.busy)
        self.assertGreater(self.bot.next_search_at, time.monotonic() + 70)

    async def test_connection_error_tells_user_to_retry_and_reconnects(self):
        self.bot.check_clients = AsyncMock()
        self.bot.resolve_user = AsyncMock(side_effect=ConnectionError("Cannot send requests while disconnected"))
        await self.bot.run_search(self.event, "@testuser")
        await bot.asyncio.sleep(0)
        self.assertFalse(self.bot.busy)
        self.assertIn("переподключаю", self.status.edit.call_args.args[0])
        self.bot.check_clients.assert_awaited()

    async def test_handler_delivers_partial_report_and_mentions(self):
        self.result["notes"] = ["Поиск публикаций недоступен."]
        self.result["mentions"] = [{"chat": "<channel>", "text": "someone said @testuser & <b>hi</b>", "link": None}]
        self.bot.resolve_user = AsyncMock(return_value=self.user)
        self.bot.deep_search = AsyncMock(return_value=self.result)
        with patch("bot.asyncio.sleep", new=AsyncMock()):
            await self.bot.run_search(self.event, "@testuser")
        self.assertFalse(self.bot.busy)
        texts = self.responses()
        self.assertIn("с ограничениями", texts[-1])
        report = "\n".join(texts)
        self.assertIn("Упоминания — не сообщения этого автора", report)
        self.assertIn("&lt;channel&gt;", report)
        self.assertIn("&lt;b&gt;hi&lt;/b&gt;", report)
        self.assertIn("Всего сообщений: <b>0</b>", report)
        self.assertIn("Из них вне подписок: <b>2</b>", report)

    async def test_unknown_user_releases_busy(self):
        self.bot.resolve_user = AsyncMock(return_value=None)
        await self.bot.run_search(self.event, "@unknown")
        self.assertFalse(self.bot.busy)
        self.assertIn("Пользователь не найден", self.status.edit.call_args.args[0])

    async def test_request_too_long_never_resolves(self):
        self.bot.resolve_user = AsyncMock()
        await self.bot.run_search(self.event, "a" * 201)
        self.bot.resolve_user.assert_not_awaited()

    async def test_one_dead_account_does_not_break_search(self):
        dead = fake_client()
        self.bot.clients[200] = dead
        runner_ok = SimpleNamespace(run=AsyncMock(return_value={"notes": [], "chats": []}))
        runner_dead = SimpleNamespace(run=AsyncMock(side_effect=ConnectionError()))
        self.bot.check_clients = AsyncMock()
        runners = {id(self.scanner): runner_ok, id(dead): runner_dead}
        results = await self.bot.run_on_clients(lambda client: runners[id(client)], AsyncMock())
        self.assertEqual(len(results), 1)
        self.assertIn("Аккаунтов не на связи: 1", results[0]["notes"][0])

    async def test_all_dead_accounts_raise_connection_error(self):
        self.bot.check_clients = AsyncMock()
        runner = SimpleNamespace(run=AsyncMock(side_effect=ConnectionError()))
        with self.assertRaises(ConnectionError):
            await self.bot.run_on_clients(lambda client: runner, AsyncMock())

    async def test_words_survive_restart_and_long_lists_are_split(self):
        self.event.message = SimpleNamespace(text="/addwords " + " ".join(f"слово{i}" for i in range(600)), document=None)
        await self.bot.cmd_addwords(self.event)
        self.assertEqual(len(Storage(self.tmp.name).watch_words), 600)
        self.event.respond.reset_mock()
        await self.bot.cmd_words(self.event)
        self.assertGreater(self.event.respond.await_count, 1)
        for text in self.responses():
            self.assertLess(len(text), 4096)


class ExportTests(BotTestCase):
    def big_result(self, count):
        from datetime import datetime
        messages = [
            {"id": n, "date": datetime(2026, 12, 1, 10, 0), "text": f"сообщение {n} <b>",
             "link": f"https://t.me/talk/{n}"}
            for n in range(count, 0, -1)
        ]
        chat = {"name": "Talk", "count": count, "messages": messages, "source": "discussion"}
        self.result.update(chats=[chat], public=[chat], total_messages=count)
        return self.result

    async def test_full_list_is_sent_as_html_file_when_report_is_truncated(self):
        result = self.big_result(300)
        self.bot.resolve_user = AsyncMock(return_value=self.user)
        self.bot.deep_search = AsyncMock(return_value=result)
        await self.bot.run_search(self.event, "@testuser")
        files = [c for c in self.event.respond.call_args_list if c.kwargs.get("file")]
        self.assertEqual(len(files), 1)
        file = files[0].kwargs["file"]
        self.assertEqual(file.name, "poisk_testuser.html")
        content = file.getvalue().decode("utf-8")
        self.assertEqual(content.count("<li>"), 300)
        self.assertIn("https://t.me/talk/1", content)
        self.assertIn("сообщение 1 &lt;b&gt;", content)
        self.assertTrue(any("+200 ещё" in text for text in self.responses()))

    async def test_short_report_sends_no_file(self):
        result = self.big_result(40)
        self.bot.resolve_user = AsyncMock(return_value=self.user)
        self.bot.deep_search = AsyncMock(return_value=result)
        await self.bot.run_search(self.event, "@testuser")
        self.assertFalse([c for c in self.event.respond.call_args_list if c.kwargs.get("file")])

    def test_per_chat_cap_default_is_raised(self):
        self.assertGreaterEqual(bot.MAX_PER_CHAT, 1000)


class WatchdogTests(BotTestCase):
    async def test_disconnected_account_is_reconnected(self):
        self.scanner.is_connected.return_value = False
        await self.bot.check_clients()
        self.scanner.connect.assert_awaited()
        self.assertIn(100, self.bot.clients)

    async def test_revoked_account_is_forgotten_and_admin_notified(self):
        self.storage.upsert_account({"id": 100, "session": "x", "name": "@testuser"})
        self.scanner.is_connected.return_value = False
        self.scanner.is_user_authorized.return_value = False
        await self.bot.check_clients()
        self.assertNotIn(100, self.bot.clients)
        self.assertEqual(Storage(self.tmp.name).accounts, [])
        self.assertIn("завершена", self.bot.bot.send_message.call_args.args[1])

    async def test_network_error_keeps_account(self):
        self.scanner.is_connected.return_value = False
        self.scanner.connect.side_effect = OSError("network down")
        await self.bot.check_clients()
        self.assertIn(100, self.bot.clients)

    async def test_stale_login_is_dropped(self):
        login = fake_client()
        self.bot.pending_logins[1] = {"step": "code", "client": login, "started": time.monotonic() - 3600}
        await self.bot.check_clients()
        self.assertEqual(self.bot.pending_logins, {})
        login.disconnect.assert_awaited()

    async def test_bot_disconnect_exits_with_error(self):
        self.bot.bot = SimpleNamespace(
            start=AsyncMock(), get_me=AsyncMock(return_value=SimpleNamespace(username="b", id=5)),
            add_event_handler=MagicMock(), run_until_disconnected=AsyncMock(),
            send_message=AsyncMock(),
        )
        self.bot.connect_accounts = AsyncMock(return_value=[])
        self.bot.watchdog = AsyncMock()
        with self.assertRaises(RuntimeError):
            await self.bot.start()


class StartupTests(BotTestCase):
    async def test_revoked_stored_account_is_removed(self):
        self.bot.clients = {}
        self.storage.upsert_account({"id": 300, "session": "old", "name": "@old"})
        revoked_client = fake_client(authorized=False)
        with patch("bot.create_client", return_value=revoked_client), patch("bot.USER_SESSION_STRING", ""):
            revoked = await self.bot.connect_accounts()
        self.assertEqual(revoked, ["@old"])
        self.assertEqual(self.storage.accounts, [])

    async def test_stored_account_connects(self):
        self.bot.clients = {}
        self.storage.upsert_account({"id": 300, "session": "s", "name": "@acc"})
        me = types.User(id=300, username="acc")
        with patch("bot.create_client", return_value=fake_client(me=me)), patch("bot.USER_SESSION_STRING", ""):
            await self.bot.connect_accounts()
        self.assertIn(300, self.bot.clients)
        self.assertIn(300, self.bot.owner_ids)

    async def test_offline_stored_account_is_kept_for_watchdog(self):
        self.bot.clients = {}
        self.storage.upsert_account({"id": 300, "session": "s", "name": "@acc"})
        offline = fake_client(connected=False)
        offline.connect.side_effect = OSError("down")
        with patch("bot.create_client", return_value=offline), patch("bot.USER_SESSION_STRING", ""):
            await self.bot.connect_accounts()
        self.assertIs(self.bot.clients[300], offline)
        self.assertEqual(len(self.storage.accounts), 1)


class LoginTests(BotTestCase):
    def test_normalize_phone(self):
        self.assertEqual(bot.normalize_phone("+7 999 123-45-67"), "+79991234567")
        self.assertEqual(bot.normalize_phone("89991234567"), "+79991234567")
        self.assertEqual(bot.normalize_phone("79991234567"), "+79991234567")
        self.assertIsNone(bot.normalize_phone("привет"))

    async def test_addaccount_shows_share_phone_button(self):
        await self.bot.cmd_addaccount(self.event)
        self.assertEqual(self.bot.pending_logins[1]["step"], "phone")
        buttons = self.event.respond.call_args.kwargs["buttons"]
        self.assertIsInstance(buttons[0][0].button, types.KeyboardButtonRequestPhone)

    async def test_shared_contact_requests_code_and_shows_keypad(self):
        self.bot.pending_logins[1] = {"step": "phone", "started": time.monotonic()}
        login = fake_client(connected=False)
        login.send_code_request.return_value = SimpleNamespace(
            type=SentCodeTypeApp(length=5), phone_code_hash="hash",
        )
        self.event.message = SimpleNamespace(
            text="", media=types.MessageMediaContact("79990000000", "A", "", "", 1),
        )
        with patch("bot.create_client", return_value=login):
            await self.bot.cmd_any(self.event)
        login.send_code_request.assert_awaited_with("+79990000000")
        pending = self.bot.pending_logins[1]
        self.assertEqual(pending["step"], "code")
        self.assertEqual(pending["length"], 5)
        self.assertIn("кнопками ниже", self.responses()[-1])

    async def test_typed_code_is_refused(self):
        self.bot.pending_logins[1] = {"step": "code", "client": fake_client()}
        self.event.message = SimpleNamespace(text="12345", media=None)
        self.bot.run_search = AsyncMock()
        await self.bot.cmd_any(self.event)
        self.bot.run_search.assert_not_awaited()
        self.assertIn("кнопками", self.responses()[-1])

    async def test_keypad_masks_digits_and_autosubmits(self):
        login = fake_client(me=types.User(id=500, username="main"))
        self.bot.pending_logins[1] = {
            "step": "code", "client": login, "phone": "+79990000000",
            "phone_code_hash": "hash", "digits": "", "length": 3, "started": time.monotonic(),
        }
        for digit in "12":
            await self.bot.on_keypad(self.event, digit)
        edited = self.event.edit.call_args.args[0]
        self.assertNotIn("12", edited)
        self.assertIn("● ●", edited)
        login.sign_in.assert_not_awaited()
        await self.bot.on_keypad(self.event, "3")
        login.sign_in.assert_awaited_with("+79990000000", "123", phone_code_hash="hash")
        self.assertIn(500, self.bot.clients)
        self.assertEqual(Storage(self.tmp.name).accounts[0]["id"], 500)
        self.assertNotIn(1, self.bot.pending_logins)

    async def test_wrong_code_resets_keypad(self):
        login = fake_client()
        login.sign_in.side_effect = PhoneCodeInvalidError(request=None)
        pending = {"step": "code", "client": login, "phone": "+7", "phone_code_hash": "h", "digits": "9", "length": 0}
        self.bot.pending_logins[1] = pending
        await self.bot.on_keypad(self.event, "ok")
        self.assertEqual(pending["digits"], "")
        self.assertIn("Код неверный", self.event.edit.call_args.args[0])

    async def test_password_message_is_deleted_before_use(self):
        login = fake_client()
        login.sign_in.side_effect = SessionPasswordNeededError(request=None)
        pending = {"step": "code", "client": login, "phone": "+7", "phone_code_hash": "h", "digits": "1", "length": 0}
        self.bot.pending_logins[1] = pending
        await self.bot.on_keypad(self.event, "ok")
        self.assertEqual(pending["step"], "password")

        login.sign_in.side_effect = PasswordHashInvalidError(request=None)
        self.event.message = SimpleNamespace(text="secret", media=None)
        await self.bot.cmd_any(self.event)
        self.event.delete.assert_awaited()
        self.assertIn("Пароль неверный", self.responses()[-1])

        login.sign_in.side_effect = None
        login.get_me.return_value = types.User(id=600, username="two")
        await self.bot.cmd_any(self.event)
        login.sign_in.assert_awaited_with(password="secret")
        self.assertIn(600, self.bot.clients)

    async def test_relogin_replaces_old_client(self):
        login = fake_client(me=self.user)
        self.bot.pending_logins[1] = {"step": "code", "client": login}
        await self.bot._finish_add_account(self.event, login)
        self.assertIs(self.bot.clients[100], login)
        self.scanner.disconnect.assert_awaited()

    async def test_cancel_drops_login(self):
        login = fake_client()
        self.bot.pending_logins[1] = {"step": "phone", "client": login}
        self.event.message = SimpleNamespace(text="Отмена", media=None)
        await self.bot.cmd_any(self.event)
        self.assertEqual(self.bot.pending_logins, {})
        login.disconnect.assert_awaited()

    async def test_delaccount_logs_out_and_forgets(self):
        self.storage.upsert_account({"id": 100, "session": "x"})
        self.event.message = SimpleNamespace(text="/delaccount 1")
        await self.bot.cmd_delaccount(self.event)
        self.scanner.log_out.assert_awaited()
        self.assertEqual(self.bot.clients, {})
        self.assertEqual(self.storage.accounts, [])

    async def test_env_account_cannot_be_deleted_from_bot(self):
        self.bot.env_account_id = 100
        self.event.message = SimpleNamespace(text="/delaccount 1")
        await self.bot.cmd_delaccount(self.event)
        self.scanner.log_out.assert_not_awaited()
        self.assertIn("USER_SESSION_STRING", self.responses()[-1])


class StorageTests(unittest.TestCase):
    def test_roundtrip_and_private_file(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = Storage(directory)
            storage.upsert_account({"id": 1, "session": "s"})
            storage.set_watch_words(["b", "a", "a"])
            again = Storage(directory)
            self.assertEqual(again.accounts, [{"id": 1, "session": "s"}])
            self.assertEqual(again.watch_words, ["a", "b"])
            mode = stat.S_IMODE(os.stat(os.path.join(directory, "state.json")).st_mode)
            self.assertEqual(mode, 0o600)

    def test_corrupt_file_starts_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            with open(os.path.join(directory, "state.json"), "w") as file:
                file.write("{broken")
            self.assertEqual(Storage(directory).accounts, [])


if __name__ == "__main__":
    unittest.main()


class MonitorTests(BotTestCase):
    def setUp(self):
        super().setUp()
        self.bot.watch_words = ["продам"]
        self.chat = types.Channel(
            id=700, access_hash=1, title="Барахолка", photo=types.ChatPhotoEmpty(),
            date=bot_now(), username="baraholka", megagroup=True,
        )
        self.chat_id = -1000000000700

    def group_event(self, text, chat_id=None, msg_id=5):
        message = SimpleNamespace(
            id=msg_id, message=text, date=bot_now(), sender_id=42,
            get_sender=AsyncMock(return_value=types.User(id=42, username="seller")),
        )
        return SimpleNamespace(
            out=False, is_private=False, chat_id=chat_id or self.chat_id, message=message,
            get_chat=AsyncMock(return_value=self.chat),
        )

    def alerts(self):
        return [call.args[1] for call in self.bot.bot.send_message.await_args_list]

    async def test_word_in_any_group_alerts_while_base_is_empty(self):
        await self.bot.on_group_message(self.group_event("Продам велосипед"))
        self.assertEqual(len(self.alerts()), 1)
        alert = self.alerts()[0]
        self.assertIn("<b>Продам</b> велосипед", alert)
        self.assertIn("https://t.me/baraholka/5", alert)
        self.assertIn("@seller", alert)

    async def test_with_base_only_base_chats_alert(self):
        self.storage.set_monitor_chats([{"id": self.chat_id, "title": "Барахолка", "username": "baraholka"}])
        await self.bot.on_group_message(self.group_event("продам диван", chat_id=-1000000000999))
        self.assertEqual(self.alerts(), [])
        await self.bot.on_group_message(self.group_event("продам диван"))
        self.assertEqual(len(self.alerts()), 1)

    async def test_same_message_alerts_once_and_unmatched_text_is_ignored(self):
        await self.bot.on_group_message(self.group_event("продам"))
        await self.bot.on_group_message(self.group_event("продам"))
        await self.bot.on_group_message(self.group_event("куплю", msg_id=6))
        self.assertEqual(len(self.alerts()), 1)

    async def test_alert_escapes_html(self):
        await self.bot.on_group_message(self.group_event("продам <script> & всё"))
        self.assertIn("&lt;script&gt; &amp; всё", self.alerts()[0])

    async def test_menu_button_then_links_add_chats_to_base(self):
        self.bot.monitor.add = AsyncMock(return_value=(["Барахолка"], [], [("@nope", "не найден")]))
        callback = SimpleNamespace(
            sender_id=1, is_private=True, data=b"mon:addchats", answer=AsyncMock(),
            respond=AsyncMock(),
        )
        await self.bot.on_callback(callback)
        self.assertEqual(self.bot.pending_input[1], "chats")
        self.event.message = SimpleNamespace(text="https://t.me/baraholka @nope", media=None, document=None)
        await self.bot.cmd_any(self.event)
        refs = self.bot.monitor.add.await_args.args[0]
        self.assertEqual(refs, [("username", "baraholka"), ("username", "nope")])
        reply = self.responses()[-1]
        self.assertIn("Добавлено в базу: <b>1</b>", reply)
        self.assertIn("@nope — не найден", reply)
        self.assertNotIn(1, self.bot.pending_input)

    async def test_words_mode_adds_words_instead_of_searching(self):
        self.bot.pending_input[1] = "words"
        self.bot.run_search = AsyncMock()
        self.event.message = SimpleNamespace(text="куплю, обмен", media=None, document=None)
        await self.bot.cmd_any(self.event)
        self.bot.run_search.assert_not_awaited()
        self.assertEqual(Storage(self.tmp.name).watch_words, ["куплю", "обмен", "продам"])

    async def test_cancel_leaves_input_mode(self):
        self.bot.pending_input[1] = "chats"
        await self.bot.cmd_cancel(self.event)
        self.assertNotIn(1, self.bot.pending_input)
        self.assertEqual(self.responses()[-1], "Отменено.")

    async def test_delchat_by_number(self):
        self.storage.set_monitor_chats([
            {"id": 1, "title": "A", "username": "a_chat"}, {"id": 2, "title": "B", "username": None},
        ])
        self.event.message = SimpleNamespace(text="/delchat 2", media=None)
        await self.bot.cmd_delchat(self.event)
        self.assertEqual([c["id"] for c in Storage(self.tmp.name).monitor_chats], [1])
        self.event.message = SimpleNamespace(text="/delchat @a_chat", media=None)
        await self.bot.cmd_delchat(self.event)
        self.assertEqual(Storage(self.tmp.name).monitor_chats, [])


def bot_now():
    from datetime import datetime, timezone
    return datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)


def answer(text):
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


class RuleTests(BotTestCase):
    def setUp(self):
        super().setUp()
        self.chat = types.Channel(
            id=700, access_hash=1, title="Барахолка", photo=types.ChatPhotoEmpty(),
            date=bot_now(), username="baraholka", megagroup=True,
        )
        self.chat_id = -1000000000700

    group_event = MonitorTests.group_event
    alerts = MonitorTests.alerts

    def test_rules_parse_with_context_exclusions_and_sense(self):
        entries = self.bot.parse_word_entries(
            "Ручк* + паркер* parker*, перо* - двер* замок*\n"
            "кот, пёс\n"
            "ручк* ? Ручка для письма,  например Parker, а не дверная"
        )
        self.assertEqual(entries, [
            "ручк* + паркер* parker* перо* - двер* замок*",
            "кот", "пёс",
            "ручк* ? Ручка для письма, например Parker, а не дверная",
        ])
        main, plus, minus = self.bot.parse_rule(entries[3])
        self.assertEqual((main, plus, minus), ("ручк*", [], []))
        self.assertEqual(self.bot.rule_sense(entries[3]), "Ручка для письма, например Parker, а не дверная")

    def test_rule_tells_pen_from_door_handle(self):
        self.bot.watch_words = ["ручк* + паркер* parker* перо* пишет* - двер* замок* фурнитур*"]
        self.assertTrue(self.bot.match_words("Продам ручку Паркер, пишет отлично"))
        self.assertTrue(self.bot.match_words("Подарили ручку Parker"))
        self.assertIsNone(self.bot.match_words("Сломалась дверная ручка паркер"))
        self.assertIsNone(self.bot.match_words("Ручка от двери"))
        self.bot.watch_words = ["кот", "ёлка"]
        self.assertIsNone(self.bot.match_words("который час"))
        self.assertEqual(self.bot.match_words("Продаю елку"), None)
        self.bot.watch_words = ["ёлк*"]
        self.assertEqual(self.bot.match_words("Продаю елку"), "ёлк*")

    async def test_new_rule_replaces_old_one_and_delword_removes_it_by_word(self):
        self.bot.watch_words = ["ручк* + перо*"]
        await self.bot.add_words(self.event, "ручк* ? ручка для письма")
        self.assertEqual(self.bot.watch_words, ["ручк* ? ручка для письма"])
        self.assertIn("NANOGPT_API_KEY", self.responses()[-1])
        self.event.message = SimpleNamespace(text="/delword ручк*", media=None)
        await self.bot.cmd_delword(self.event)
        self.assertEqual(Storage(self.tmp.name).watch_words, [])

    async def test_alert_highlights_the_rule_word(self):
        self.bot.watch_words = ["ручк* + паркер*"]
        await self.bot.on_group_message(self.group_event("Продам ручку Паркер"))
        self.assertIn("Продам <b>ручку</b> Паркер", self.alerts()[0])

    async def test_ai_yes_alerts_and_no_skips(self):
        self.bot.watch_words = ["ручк* ? ручка для письма, не дверная"]
        self.bot.sense = SenseFilter(api_key="key")
        self.bot.sense.post = MagicMock(return_value=answer("Да."))
        await self.bot.on_group_message(self.group_event("Ищу ручку Parker", msg_id=1))
        self.assertEqual(len(self.alerts()), 1)
        self.assertIn("ИИ: подходит по смыслу", self.alerts()[0])
        payload = self.bot.sense.post.call_args.args[0]
        self.assertEqual(payload["model"], "deepseek-chat")
        self.assertIn("ручка для письма, не дверная", payload["messages"][1]["content"])
        self.assertIn("Ищу ручку Parker", payload["messages"][1]["content"])
        self.bot.sense.post.return_value = answer("нет")
        await self.bot.on_group_message(self.group_event("Поменял ручку на двери", msg_id=2))
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual((self.bot.sense.accepted, self.bot.sense.rejected), (1, 1))

    async def test_ai_failure_still_alerts_with_a_note(self):
        import urllib.error
        self.bot.watch_words = ["ручк* ? ручка для письма"]
        self.bot.sense = SenseFilter(api_key="key")
        self.bot.sense.post = MagicMock(side_effect=urllib.error.URLError("down"))
        await self.bot.on_group_message(self.group_event("Ищу ручку"))
        self.assertIn("ИИ не проверил (NanoGPT не ответил)", self.alerts()[0])

    async def test_without_key_sense_rules_alert_with_a_note(self):
        self.bot.watch_words = ["ручк* ? ручка для письма"]
        await self.bot.on_group_message(self.group_event("Ищу ручку"))
        self.assertIn("ИИ-проверка выключена", self.alerts()[0])

    async def test_plain_word_needs_no_ai_and_rejected_rule_falls_through(self):
        self.bot.sense = SenseFilter(api_key="key")
        self.bot.sense.post = MagicMock(return_value=answer("нет"))
        self.bot.watch_words = ["паркер", "ручк* ? ручка для письма"]
        await self.bot.on_group_message(self.group_event("ручка паркер", msg_id=1))
        self.bot.sense.post.assert_not_called()
        self.bot.watch_words = ["перо* ? перо для письма", "ручк*"]
        await self.bot.on_group_message(self.group_event("перо и ручка", msg_id=2))
        self.assertEqual(self.bot.sense.post.call_count, 1)
        self.assertEqual(len(self.alerts()), 2)
        self.assertIn("<code>ручк*</code>", self.alerts()[1])

    async def test_comment_alert_uses_comment_link_and_channel_title(self):
        self.bot.watch_words = ["продам"]
        event = self.group_event("продам ручку")
        sent = await self.bot.alert_message(
            self.chat, event.message, link="https://t.me/news/50?comment=7", title="Комментарии: Новости",
        )
        self.assertTrue(sent)
        self.assertIn("Комментарии: Новости", self.alerts()[0])
        self.assertIn("https://t.me/news/50?comment=7", self.alerts()[0])

    def test_monitor_text_shows_comments_and_ai_status(self):
        self.bot.monitor.discussions = {1: {}, 2: {}}
        text = self.bot.monitor_text()
        self.assertIn("обсуждений без вступления <b>2</b>", text)
        self.assertIn("нет ключа NANOGPT_API_KEY", text)
        self.bot.sense = SenseFilter(api_key="key")
        self.assertIn("ИИ-проверка включена (deepseek-chat)", self.bot.monitor_text())


class PublicAccessTests(BotTestCase):
    def setUp(self):
        super().setUp()
        self.event.sender_id = 22

    async def test_stranger_start_gets_only_the_greeting(self):
        await self.bot.cmd_start(self.event)
        call = self.event.respond.call_args
        text = html.parse(call.args[0])[0]
        self.assertIn("Пришлите одно из", text)
        for part in ("ID", "@username", "телефон"):
            self.assertIn(part, text)
        self.assertNotIn("Привет", text)
        self.assertNotIn("/web", text)
        self.assertNotIn("buttons", call.kwargs)
        self.assertNotIn("Подключено аккаунтов", text)

    async def test_stranger_text_runs_search(self):
        self.bot.run_search = AsyncMock()
        self.event.message = SimpleNamespace(text="@someone", media=None)
        await self.bot.cmd_any(self.event)
        self.bot.run_search.assert_awaited_once_with(self.event, "@someone")

    async def test_stranger_web_and_search_commands_work(self):
        self.bot.run_phrase_search = AsyncMock()
        self.bot.run_search = AsyncMock()
        self.event.message = SimpleNamespace(text="/web ручка паркер", media=None)
        await self.bot.cmd_web(self.event)
        self.bot.run_phrase_search.assert_awaited_once_with(self.event, "ручка паркер")
        self.event.message = SimpleNamespace(text="/search @someone", media=None)
        await self.bot.cmd_search(self.event)
        self.bot.run_search.assert_awaited_once_with(self.event, "@someone")

    async def test_admin_features_answer_strangers_with_the_greeting(self):
        self.event.message = SimpleNamespace(text="/addwords аккаунт", media=None, document=None)
        await self.bot.cmd_addwords(self.event)
        await self.bot.cmd_accounts(self.event)
        await self.bot.cmd_help(self.event)
        await self.bot.cmd_bulk(self.event)
        self.assertEqual(self.bot.watch_words, [])
        self.assertTrue(all("Пришлите одно из" in text for text in self.responses()))
        self.assertEqual(len(self.responses()), 4)
        callback = SimpleNamespace(sender_id=22, is_private=True, data=b"login:start", answer=AsyncMock())
        self.bot.begin_login = AsyncMock()
        await self.bot.on_callback(callback)
        self.bot.begin_login.assert_not_awaited()
        callback.answer.assert_awaited_once_with("Доступ не выдан.", alert=True)

    async def test_stranger_contact_does_not_start_login(self):
        self.bot.run_search = AsyncMock()
        self.bot._handle_login_phone = AsyncMock()
        self.event.message = SimpleNamespace(
            text="", media=types.MessageMediaContact("79990000000", "A", "B", "", 22),
        )
        await self.bot.cmd_any(self.event)
        self.bot._handle_login_phone.assert_not_awaited()
        self.bot.run_search.assert_not_awaited()
        self.assertIn("Пришлите одно из", self.responses()[-1])

    async def test_groups_get_no_reply(self):
        self.event.is_private = False
        self.bot.run_search = AsyncMock()
        await self.bot.cmd_any(self.event)
        await self.bot.cmd_start(self.event)
        await self.bot.cmd_search(self.event)
        self.bot.run_search.assert_not_awaited()
        self.event.respond.assert_not_awaited()

    async def test_stranger_waits_between_searches_admin_does_not(self):
        self.bot.resolve_user = AsyncMock(return_value=None)
        await self.bot.run_search(self.event, "@nobody")
        self.assertEqual(self.bot.resolve_user.await_count, 1)
        await self.bot.run_search(self.event, "@nobody")
        self.assertEqual(self.bot.resolve_user.await_count, 1)
        self.assertIn("Следующий поиск можно через", self.responses()[-1])
        self.event.sender_id = 1
        await self.bot.run_search(self.event, "@nobody")
        await self.bot.run_search(self.event, "@nobody")
        self.assertEqual(self.bot.resolve_user.await_count, 3)

    async def test_stranger_without_accounts_gets_no_connect_button(self):
        self.bot.clients = {}
        await self.bot.run_search(self.event, "@someone")
        call = self.event.respond.call_args
        self.assertEqual(call.args[0], "Поиск временно недоступен. Попробуйте позже.")
        self.assertNotIn("buttons", call.kwargs)
