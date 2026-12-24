import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from test_bot import BotTestCase, bot  # test_bot задаёт переменные окружения до импорта bot


def button_rows(call):
    return call.kwargs.get("buttons") or []


def labels(call):
    return [button.text for row in button_rows(call) for button in row]


def data_of(call, label_start):
    for row in button_rows(call):
        for button in row:
            if button.text.startswith(label_start):
                return button.data
    raise AssertionError(f"нет кнопки {label_start!r}: {labels(call)}")


class DeleteButtonsTests(BotTestCase):
    def setUp(self):
        super().setUp()
        self.bot.watch_words = ["ручка", "продам велосипед", "кот"]
        self.storage.set_monitor_chats([
            {"id": -1001, "title": "Барахолка", "username": "baraholka"},
            {"id": -1002, "title": "Соседи"},
        ])

    def callback(self, data: bytes, sender_id: int = 1):
        return SimpleNamespace(
            sender_id=sender_id, is_private=True, data=data,
            answer=AsyncMock(), respond=AsyncMock(), edit=AsyncMock(),
        )

    async def press(self, data: bytes, sender_id: int = 1):
        event = self.callback(data, sender_id)
        await self.bot.on_callback(event)
        return event

    def test_monitor_menu_has_delete_buttons(self):
        flat = [button.data for row in bot.MONITOR_BUTTONS for button in row]
        self.assertIn(b"w:open", flat)
        self.assertIn(b"c:open", flat)

    async def test_word_list_has_delete_button(self):
        await self.bot.show_words(self.event)
        self.assertEqual(data_of(self.event.respond.call_args, "🗑"), b"w:open")

    async def test_chat_list_has_delete_button(self):
        await self.bot.show_chats(self.event)
        self.assertEqual(data_of(self.event.respond.call_args, "🗑"), b"c:open")

    async def test_pressing_a_word_deletes_it_and_saves(self):
        opened = await self.press(b"w:open")
        self.assertIn("❌ продам велосипед", labels(opened.respond.call_args))
        pressed = await self.press(data_of(opened.respond.call_args, "❌ продам велосипед"))
        self.assertEqual(self.bot.watch_words, ["ручка", "кот"])
        self.assertEqual(sorted(self.storage.watch_words), ["кот", "ручка"])
        self.assertIn("Удалено", pressed.edit.call_args.args[0])
        self.assertNotIn("❌ продам велосипед", labels(pressed.edit.call_args))

    async def test_stale_button_never_deletes_another_word(self):
        opened = await self.press(b"w:open")
        stale = data_of(opened.respond.call_args, "❌ кот")
        self.bot.watch_words = ["кот"]  # список изменился: «кот» теперь первый
        await self.press(stale)
        self.assertEqual(self.bot.watch_words, [])
        self.bot.watch_words = ["ручка"]
        pressed = await self.press(stale)
        self.assertEqual(self.bot.watch_words, ["ручка"])
        pressed.answer.assert_awaited_with("Уже удалено.")

    async def test_pressing_a_chat_removes_it_from_base(self):
        opened = await self.press(b"c:open")
        self.assertIn("❌ Барахолка — @baraholka", labels(opened.respond.call_args))
        await self.press(data_of(opened.respond.call_args, "❌ Соседи"))
        self.assertEqual([chat["id"] for chat in self.storage.monitor_chats], [-1001])

    async def test_delete_all_asks_first(self):
        asked = await self.press(b"w:all")
        self.assertIn("Удалить все слова (3)?", asked.edit.call_args.args[0])
        self.assertEqual(len(self.bot.watch_words), 3)
        done = await self.press(data_of(asked.edit.call_args, "Да"))
        self.assertEqual(self.bot.watch_words, [])
        self.assertIn("Список слов пуст", done.edit.call_args.args[0])

    async def test_clear_all_chats(self):
        await self.press(b"c:wipe")
        self.assertEqual(self.storage.monitor_chats, [])

    async def test_long_list_is_paged(self):
        self.bot.watch_words = [f"слово{n}" for n in range(20)]
        opened = await self.press(b"w:open")
        shown = [label for label in labels(opened.respond.call_args) if label.startswith("❌")]
        self.assertEqual(len(shown), bot.DELETE_PAGE)
        self.assertIn("1 / 3", labels(opened.respond.call_args))
        page = await self.press(data_of(opened.respond.call_args, "▶"))
        self.assertIn(f"❌ слово{bot.DELETE_PAGE}", labels(page.edit.call_args))

    async def test_done_removes_buttons(self):
        done = await self.press(b"c:close")
        self.assertIn("Чатов в базе: 2", done.edit.call_args.args[0])
        self.assertIsNone(done.edit.call_args.kwargs["buttons"])

    async def test_strangers_cannot_delete(self):
        pressed = await self.press(b"w:wipe", sender_id=999)
        self.assertEqual(len(self.bot.watch_words), 3)
        pressed.answer.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
