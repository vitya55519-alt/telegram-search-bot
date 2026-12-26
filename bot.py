#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Поиск сообщений через отдельный авторизованный аккаунт Telegram."""

import asyncio
import logging
import os
import re
import sys
import time
import zlib
from html import escape as html_escape
from io import BytesIO
from typing import Optional

from dotenv import load_dotenv
from telethon import Button, TelegramClient, events, functions, utils
from telethon.errors import (
    AuthKeyDuplicatedError, AuthKeyNotFound, AuthKeyUnregisteredError,
    FloodWaitError, InputUserDeactivatedError, PasswordHashInvalidError, PhoneCodeExpiredError,
    PhoneCodeInvalidError, PhoneNumberBannedError, PhoneNumberInvalidError,
    RPCError, SessionPasswordNeededError, SessionRevokedError,
    UserDeactivatedBanError, UserDeactivatedError, UserIsBlockedError,
)
from telethon.sessions import StringSession
from telethon.tl import types as tl_types
from telethon.tl.types import Channel, MessageMediaContact, User
from telethon.tl.types.auth import (
    SentCodeTypeApp, SentCodeTypeCall, SentCodeTypeEmailCode,
    SentCodeTypeFlashCall, SentCodeTypeFragmentSms, SentCodeTypeMissedCall,
    SentCodeTypeSetUpEmailRequired,
)

from accounts import create_client, load_accounts
from monitor import MONITOR_POSTS, ChatMonitor, parse_chat_refs
from search_service import SearchRunner, PhraseSearchRunner, BulkSearchRunner, message_link
from sense_filter import SenseFilter
from storage import Storage

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)

load_dotenv()

API_ID = int(os.getenv("API_ID", 0))
API_HASH = os.getenv("API_HASH", "")
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", 0))
USER_SESSION_STRING = os.getenv("USER_SESSION_STRING", "")
MAX_PER_CHAT = int(os.getenv("MAX_PER_CHAT", "3000"))
# Сколько сообщений на чат показываем в чате; полный список уходит файлом.
SHOWN_PER_CHAT = 100
MAX_CHATS = int(os.getenv("MAX_CHATS", "300"))
BULK_SCAN_LIMIT = int(os.getenv("BULK_SCAN_LIMIT", "5000"))
WATCHDOG_SECONDS = int(os.getenv("WATCHDOG_SECONDS", "30"))
LOGIN_TTL = 600
# Поиск для всех в личке бота; аккаунты, мониторинг и /bulk — только админу. PUBLIC_SEARCH=0 — только админу.
PUBLIC_SEARCH = os.getenv("PUBLIC_SEARCH", "1").strip().lower() not in ("0", "false", "no", "")
PUBLIC_COOLDOWN_SECONDS = int(os.getenv("PUBLIC_COOLDOWN_SECONDS", "120"))

if not all([API_ID, API_HASH, BOT_TOKEN, ADMIN_ID]):
    raise ValueError("Заполните API_ID, API_HASH, BOT_TOKEN и ADMIN_ID!")

# Ошибки, после которых сессия аккаунта больше не действует.
AUTH_ERRORS = (
    AuthKeyUnregisteredError, AuthKeyDuplicatedError, AuthKeyNotFound,
    SessionRevokedError, UserDeactivatedError, UserDeactivatedBanError,
)

NO_ACCESS = "Ваш ID: <code>{}</code>\nДоступ к поиску не выдан."
ADD_BUTTON = Button.inline("➕ Подключить аккаунт", b"login:start")
MENU_BUTTONS = [
    [ADD_BUTTON, Button.inline("👥 Аккаунты", b"acc:list")],
    [Button.inline("📡 Мониторинг слов", b"mon:menu")],
    [Button.inline("❓ Все команды", b"help")],
]
MONITOR_BUTTONS = [
    [Button.inline("➕ Чаты в базу", b"mon:addchats"), Button.inline("➕ Слова", b"mon:addwords")],
    [Button.inline("📋 База чатов", b"mon:chats"), Button.inline("📋 Слова", b"mon:words")],
    [Button.inline("🗑 Удалить чаты", b"c:open"), Button.inline("🗑 Удалить слова", b"w:open")],
    [Button.inline("👥 Подписчики", b"s:open")],
]
DELETE_PAGE = 8


def short_label(text: str, limit: int = 40) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def word_tag(word: str) -> str:
    """Короткий отпечаток слова: кнопка не удалит другое слово, если список успел измениться."""
    return format(zlib.crc32(word.encode()) & 0xFFFFFF, "x")

HELP_TEXT = (
    "Отправьте одно из значений:\n"
    "• <code>@nickname</code> — по нику\n"
    "• <code>123456789</code> — по id\n"
    "• <code>+7 999 123-45-67</code> — по телефону\n\n"
    "Команды:\n"
    "• <code>/web фраза</code> — поиск по фразе в открытых группах/каналах\n"
    "• <code>/addwords слова</code> — добавить слова для мониторинга (или .txt файл)\n"
    "• <code>/words</code> — показать список слов\n"
    "  Правило со смыслом: <code>ручк* + паркер* перо* - двер*</code> (* — любые окончания)\n"
    "  С ИИ-проверкой: <code>ручк* ? ручка для письма, не дверная</code>\n"
    "• <code>/delword слово</code> — удалить слово (или кнопка «🗑 Удалить слова»)\n"
    "• <code>/clearwords</code> — очистить список\n"
    "• <code>/addchats ссылки</code> — добавить чаты в базу мониторинга (или .txt файл)\n"
    "• <code>/chats</code> — база чатов\n"
    "• <code>/delchat номер</code> — убрать чат из базы (или кнопка «🗑 Удалить чаты»)\n"
    "• <code>/clearchats</code> — очистить базу чатов\n"
    "• <code>/subs</code> — подписчики: кому ещё приходят уведомления по словам\n"
    "• <code>/sub ID</code> — подписать человека (он должен нажать /start у бота)\n"
    "• <code>/bulk</code> — загрузить .txt со списком @username / телефон / ID (до 500)\n"
    "• <code>/addaccount</code> — подключить Telegram-аккаунт для поиска по его группам\n"
    "• <code>/accounts</code> — подключённые аккаунты\n"
    "• <code>/delaccount номер</code> — отключить аккаунт\n"
    "• <code>/cancel</code> — отменить подключение аккаунта"
)


def normalize_phone(text: str) -> Optional[str]:
    digits = re.sub(r"\D", "", text or "")
    if len(digits) == 11 and digits.startswith("8") and not text.strip().startswith("+"):
        digits = "7" + digits[1:]
    if not 10 <= len(digits) <= 15:
        return None
    return "+" + digits


def code_destination(sent_type) -> str:
    if isinstance(sent_type, SentCodeTypeApp):
        return "в Telegram — в чат «Telegram» на этом аккаунте"
    if isinstance(sent_type, (SentCodeTypeCall, SentCodeTypeFlashCall, SentCodeTypeMissedCall)):
        return "звонком на этот номер"
    if isinstance(sent_type, SentCodeTypeEmailCode):
        return "на почту, привязанную к аккаунту"
    if isinstance(sent_type, SentCodeTypeFragmentSms):
        return "в Fragment"
    return "по SMS"


async def safe_disconnect(client) -> None:
    try:
        await client.disconnect()
    except Exception:
        pass


def fmt_user(user: User) -> str:
    if getattr(user, "username", None):
        return f"@{user.username}"
    name = " ".join(
        part for part in (user.first_name, user.last_name) if part
    ).strip()
    return name or str(user.id)


MESSAGE_LINK = re.compile(
    r"^(?:https?://)?(?:t\.me|telegram\.me)/(?:c/(?P<internal>\d+)|(?P<username>[A-Za-z][A-Za-z0-9_]{3,31}))"
    r"/(?:\d+/)?(?P<msg>\d+)/?(?:\?(?P<query>\S*))?$"
)


def parse_message_link(text: str) -> Optional[dict]:
    """Ссылка на сообщение или комментарий: t.me/chat/123, t.me/chat/123?comment=456, t.me/c/1/2."""
    match = MESSAGE_LINK.match((text or "").strip())
    if not match:
        return None
    comment = re.search(r"(?:^|&)comment=(\d+)", match.group("query") or "")
    chat = match.group("username") or int(match.group("internal"))
    return {"chat": chat, "msg": int(match.group("msg")), "comment": int(comment.group(1)) if comment else None}


def forward_author(message) -> Optional[tuple[str, object]]:
    """Автор пересланного сообщения: ("user", id), ("channel", None) или ("hidden", имя)."""
    forward = getattr(message, "fwd_from", None)
    if forward is None:
        return None
    peer = getattr(forward, "from_id", None)
    if isinstance(peer, tl_types.PeerUser):
        return "user", peer.user_id
    if isinstance(peer, (tl_types.PeerChannel, tl_types.PeerChat)):
        return "channel", None
    return "hidden", getattr(forward, "from_name", None)


class DeepSearchBot:
    def __init__(self, storage: Optional[Storage] = None) -> None:
        self.storage = storage or Storage()
        self.bot = TelegramClient(StringSession(), API_ID, API_HASH)
        self.busy = False
        self.next_search_at = 0
        self.owner_ids = {ADMIN_ID}
        self.clients: dict[int, TelegramClient] = {}
        self.names: dict[int, str] = {}
        self.env_account_id = None
        self.watch_words = self.storage.watch_words
        self.pending_logins = {}
        self.pending_input = {}
        self.search_cooldowns = {}
        self.recent_alerts = {}
        self.newcomers = {}
        self.sense = SenseFilter()
        self.watchdog_task = None
        self.monitor = ChatMonitor(
            self.storage, lambda: self.all_user_clients, self.alert_message, lambda: self.busy,
        )
        self.monitor_task = None

    @property
    def all_user_clients(self):
        return [client for client in self.clients.values() if client.is_connected()]

    # ------------------------------------------------------------- аккаунты
    def attach(self, client: TelegramClient, me: User) -> None:
        self.clients[me.id] = client
        self.names[me.id] = fmt_user(me)
        self.owner_ids.add(me.id)
        client.add_event_handler(self.on_group_message, events.NewMessage(incoming=True))

    async def open_account(self, session: str):
        """Подключает сохранённую сессию. Возвращает (client, me, revoked)."""
        client = create_client(session, API_ID, API_HASH)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                await safe_disconnect(client)
                return None, None, True
            me = await client.get_me()
            return client, me, False
        except AUTH_ERRORS:
            await safe_disconnect(client)
            return None, None, True
        except Exception as error:
            logger.warning("Не удалось подключить аккаунт: %r", error)
            return client, None, False

    async def connect_accounts(self) -> list[str]:
        """Подключает аккаунты из хранилища и USER_SESSION_STRING. Возвращает список отключённых."""
        revoked = []
        for data in self.storage.accounts:
            account_id = data.get("id")
            name = data.get("name") or data.get("username") or str(account_id)
            client, me, is_revoked = await self.open_account(data.get("session", ""))
            if is_revoked:
                logger.warning("Сессия аккаунта %s завершена, удаляю", name)
                self.storage.remove_account(account_id)
                revoked.append(name)
                continue
            if me is None:
                # Нет сети — оставляем клиент, сторож переподключит его.
                self.clients[account_id] = client
                self.names[account_id] = name
                self.owner_ids.add(account_id)
                client.add_event_handler(self.on_group_message, events.NewMessage(incoming=True))
                continue
            self.attach(client, me)
            logger.info("Аккаунт подключён: %s", fmt_user(me))

        if USER_SESSION_STRING:
            client, me, is_revoked = await self.open_account(USER_SESSION_STRING)
            if me is None:
                if client:
                    await safe_disconnect(client)
                logger.warning(
                    "USER_SESSION_STRING %s — пропускаю. Подключите аккаунт через бота.",
                    "отозван" if is_revoked else "не подключился",
                )
            else:
                if not self.storage.migrated:
                    await self.migrate_legacy(client)
                if me.id in self.clients:
                    await safe_disconnect(client)
                else:
                    self.env_account_id = me.id
                    self.attach(client, me)
                    logger.info("Аккаунт из USER_SESSION_STRING: %s", fmt_user(me))
        return revoked

    async def migrate_legacy(self, client: TelegramClient) -> None:
        """Переносит аккаунты и слова из «Избранного» старого сканера в хранилище."""
        try:
            known = {a.get("id") for a in self.storage.accounts}
            for data in await load_accounts(client):
                if data.get("id") in known:
                    continue
                self.storage.upsert_account({
                    "id": data["id"], "username": data.get("username", ""),
                    "name": "@" + data["username"] if data.get("username") else str(data["id"]),
                    "session": data["session"],
                })
                extra, me, _ = await self.open_account(data["session"])
                if me and me.id not in self.clients:
                    self.attach(extra, me)
                    logger.info("Перенесён доп. аккаунт: %s", fmt_user(me))
                elif extra:
                    await safe_disconnect(extra)
            if not self.storage.watch_words:
                words = await self.load_legacy_watch_words(client)
                if words:
                    self.storage.set_watch_words(words)
                    self.watch_words = self.storage.watch_words
            self.storage.mark_migrated()
        except Exception:
            logger.exception("Перенос старых данных не удался")

    async def check_clients(self) -> None:
        now = time.monotonic()
        for sender_id, pending in list(self.pending_logins.items()):
            if now - pending.get("started", now) > LOGIN_TTL:
                self.pending_logins.pop(sender_id, None)
                if pending.get("client"):
                    await safe_disconnect(pending["client"])
        for account_id, client in list(self.clients.items()):
            if client.is_connected():
                continue
            name = self.names.get(account_id, str(account_id))
            try:
                await client.connect()
                authorized = await client.is_user_authorized()
            except AUTH_ERRORS:
                authorized = False
            except Exception as error:
                logger.warning("Аккаунт %s: переподключение не удалось (%r)", name, error)
                continue
            if authorized:
                logger.info("Аккаунт %s снова на связи", name)
                continue
            await self.forget_account(account_id)
            await self.notify_admin(
                f"⚠️ Сессия аккаунта <b>{html_escape(name)}</b> завершена в Telegram. "
                "Подключите его заново.",
                buttons=[[ADD_BUTTON]],
            )

    async def forget_account(self, account_id: int, log_out: bool = False) -> None:
        client = self.clients.pop(account_id, None)
        self.names.pop(account_id, None)
        if account_id != ADMIN_ID:
            self.owner_ids.discard(account_id)
        self.storage.remove_account(account_id)
        if client:
            if log_out:
                try:
                    await client.log_out()
                    return
                except Exception:
                    pass
            await safe_disconnect(client)

    async def watchdog(self) -> None:
        while True:
            await asyncio.sleep(WATCHDOG_SECONDS)
            try:
                await self.check_clients()
            except Exception:
                logger.exception("Ошибка проверки аккаунтов")

    async def notify_admin(self, text: str, buttons=None) -> None:
        try:
            await self.bot.send_message(ADMIN_ID, text, parse_mode="html", buttons=buttons)
        except Exception as error:
            logger.warning("Не удалось написать админу: %r", error)

    # ---------------------------------------------------------------- запуск
    async def start(self) -> None:
        if not self.storage.persistent:
            logger.warning(
                "Том не подключён: аккаунты сохраняются в %s и пропадут после перезапуска.",
                self.storage.directory,
            )
        await self.bot.start(bot_token=BOT_TOKEN)
        bot_me = await self.bot.get_me()
        logger.info("Бот: @%s (ID: %s)", bot_me.username, bot_me.id)

        revoked = await self.connect_accounts()
        logger.info("Аккаунтов на связи: %s из %s", len(self.all_user_clients), len(self.clients))
        logger.info(
            "Слов для мониторинга: %s, чатов в базе: %s", len(self.watch_words), len(self.monitor.chats)
        )
        if self.sense.enabled:
            logger.info("ИИ-фильтр: включён, модель %s", self.sense.model)
        else:
            logger.info("ИИ-фильтр: выключен, нет NANOGPT_API_KEY")

        self.bot.add_event_handler(self.cmd_start, events.NewMessage(pattern=r"^/start"))
        self.bot.add_event_handler(self.cmd_help, events.NewMessage(pattern=r"^/help"))
        self.bot.add_event_handler(self.cmd_cancel, events.NewMessage(pattern=r"^/cancel$"))
        self.bot.add_event_handler(
            self.cmd_search, events.NewMessage(pattern=r"^/(?:search|find)(?:\s|$)")
        )
        self.bot.add_event_handler(self.cmd_web, events.NewMessage(pattern=r"^/web(?:\s|$)"))
        self.bot.add_event_handler(self.cmd_addwords, events.NewMessage(pattern=r"^/addwords(?:\s|$)"))
        self.bot.add_event_handler(self.cmd_words, events.NewMessage(pattern=r"^/words$"))
        self.bot.add_event_handler(self.cmd_delword, events.NewMessage(pattern=r"^/delword(?:\s|$)"))
        self.bot.add_event_handler(self.cmd_clearwords, events.NewMessage(pattern=r"^/clearwords$"))
        self.bot.add_event_handler(self.cmd_addchats, events.NewMessage(pattern=r"^/addchats(?:\s|$)"))
        self.bot.add_event_handler(self.cmd_chats, events.NewMessage(pattern=r"^/chats$"))
        self.bot.add_event_handler(self.cmd_delchat, events.NewMessage(pattern=r"^/delchat(?:\s|$)"))
        self.bot.add_event_handler(self.cmd_clearchats, events.NewMessage(pattern=r"^/clearchats$"))
        self.bot.add_event_handler(self.cmd_bulk, events.NewMessage(pattern=r"^/bulk(?:\s|$)"))
        self.bot.add_event_handler(self.cmd_subs, events.NewMessage(pattern=r"^/subs$"))
        self.bot.add_event_handler(self.cmd_sub, events.NewMessage(pattern=r"^/sub(?:\s|$)"))
        self.bot.add_event_handler(self.cmd_addaccount, events.NewMessage(pattern=r"^/addaccount$"))
        self.bot.add_event_handler(self.cmd_accounts, events.NewMessage(pattern=r"^/accounts$"))
        self.bot.add_event_handler(self.cmd_delaccount, events.NewMessage(pattern=r"^/delaccount(?:\s|$)"))
        self.bot.add_event_handler(self.cmd_any, events.NewMessage(incoming=True))
        self.bot.add_event_handler(self.on_callback, events.CallbackQuery())

        for name in revoked:
            await self.notify_admin(
                f"⚠️ Сессия аккаунта <b>{html_escape(name)}</b> завершена в Telegram. "
                "Подключите его заново.",
                buttons=[[ADD_BUTTON]],
            )
        if not self.clients:
            await self.notify_admin(
                "Бот запущен, но Telegram-аккаунт для поиска не подключён.\n"
                "Нажмите кнопку — это займёт минуту.",
                buttons=[[ADD_BUTTON]],
            )

        self.watchdog_task = asyncio.create_task(self.watchdog())
        self.monitor_task = asyncio.create_task(self.monitor.run())
        logger.info("Готов к поиску")
        await self.bot.run_until_disconnected()
        raise RuntimeError("Соединение бота с Telegram потеряно")

    # ------------------------------------------------------------ обработчики
    def start_text(self) -> str:
        if not self.clients:
            return (
                "Чтобы искать сообщения, подключите свой Telegram-аккаунт: "
                "бот ищет по группам, где этот аккаунт состоит.\n\n"
                "Нажмите «Подключить аккаунт» — это займёт минуту."
            )
        online = len(self.all_user_clients)
        return (
            "Пришлите <code>@ник</code>, ID или телефон — найду сообщения этого человека в группах.\n"
            "Поиск по фразе: <code>/web фраза</code>\n\n"
            f"Подключено аккаунтов: <b>{len(self.clients)}</b>, на связи: <b>{online}</b>."
        )

    @staticmethod
    def public_text() -> str:
        return (
            "Пришлите одно из:\n"
            "• <code>123456789</code> — ID\n"
            "• <code>@username</code> — юзернейм\n"
            "• <code>+79991234567</code> — телефон"
        )

    def can_search(self, event) -> bool:
        """Искать можно только в личке бота: админу всегда, остальным — если PUBLIC_SEARCH."""
        return self.is_admin(event) or (bool(event.is_private) and PUBLIC_SEARCH)

    async def deny(self, event) -> None:
        if not event.is_private:
            return
        text = self.public_text() if PUBLIC_SEARCH else NO_ACCESS.format(event.sender_id)
        if event.sender_id in self.storage.subscribers:
            text += "\n\n🔔 Уведомления по словам включены — они приходят сюда."
        await event.respond(text, parse_mode="html")

    async def cmd_start(self, event: events.NewMessage.Event) -> None:
        logger.info("Входящее /start от ID %s", event.sender_id)
        if not self.is_admin(event):
            await self.deny(event)
            await self.announce_newcomer(event)
            return
        await event.respond(self.start_text(), parse_mode="html", buttons=MENU_BUTTONS)

    async def cmd_help(self, event: events.NewMessage.Event) -> None:
        if not self.is_admin(event):
            await self.deny(event)
            return
        await event.respond(HELP_TEXT, parse_mode="html")

    async def cmd_search(self, event: events.NewMessage.Event) -> None:
        logger.info("Входящее /search от ID %s", event.sender_id)
        if not self.can_search(event):
            await self.deny(event)
            return
        parts = (event.message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await event.respond(
                "Напишите так: <code>/search @nickname</code>", parse_mode="html"
            )
            return
        await self.run_search(event, parts[1].strip())

    async def cmd_any(self, event: events.NewMessage.Event) -> None:
        text = (event.message.text or "").strip()
        logger.info("Входящее от ID %s", event.sender_id)
        if text.startswith("/"):
            return
        media = getattr(event.message, "media", None)
        is_contact = isinstance(media, MessageMediaContact)
        waiting = self.pending_input.get(event.sender_id)
        has_file = bool(getattr(event.message, "document", None))
        forwarded = forward_author(event.message)
        if not text and not is_contact and not (waiting and has_file) and not forwarded:
            return
        if not self.is_admin(event):
            if not event.is_private:
                return
            if forwarded and self.can_search(event):
                await self.search_forward(event, forwarded)
            elif text and self.can_search(event):
                await self.run_search(event, text)
            else:
                await self.deny(event)
            return
        if text.lower() in {"отмена", "отменить", "cancel"}:
            if self.pending_input.pop(event.sender_id, None):
                await event.respond("Отменено.")
                return
            await self.cancel_login(event)
            return
        if waiting:
            self.pending_input.pop(event.sender_id, None)
            if waiting == "chats":
                await self.add_chats(event, text)
            elif waiting == "sub":
                await self.subscribe_from_text(event, text)
            else:
                await self.add_words(event, text)
            return
        pending = self.pending_logins.get(event.sender_id)
        if pending:
            step = pending.get("step")
            if step == "phone":
                phone = "+" + re.sub(r"\D", "", media.phone_number) if is_contact else text
                await self._handle_login_phone(event, phone)
            elif step == "code":
                await event.respond(
                    "Наберите код кнопками под сообщением с кодом — "
                    "если прислать его текстом, Telegram его отменит."
                )
            elif step == "password":
                await self._handle_login_password(event, text)
            return
        if forwarded:
            await self.search_forward(event, forwarded)
            return
        if not text:
            return
        await self.run_search(event, text)

    async def search_forward(self, event, forwarded) -> None:
        """Пересланное сообщение: показывает ID автора и ищет его сообщения."""
        kind, value = forwarded
        if kind == "channel":
            await event.respond(
                "Это пост канала, а не сообщение человека. Перешлите комментарий или пришлите ссылку на него."
            )
            return
        if kind == "hidden":
            name = f" ({html_escape(value)})" if value else ""
            await event.respond(
                f"Автор{name} скрыл свой аккаунт в пересылке — Telegram не показывает его ID.\n\n"
                "Пришлите ссылку на это сообщение: зажмите его → «Копировать ссылку».",
                parse_mode="html",
            )
            return
        await event.respond(f"👤 Автор пересланного сообщения: ID <code>{value}</code>", parse_mode="html")
        await self.run_search(event, str(value))

    def is_admin(self, event) -> bool:
        return bool(event.is_private) and event.sender_id in self.owner_ids

    async def reply_no_accounts(self, event) -> bool:
        """Сообщает, если искать нечем. Возвращает True, когда поиск невозможен."""
        if self.all_user_clients:
            return False
        if not self.is_admin(event):
            await event.respond("Поиск временно недоступен. Попробуйте позже.")
            if self.clients:
                asyncio.create_task(self.check_clients())
            return True
        if self.clients:
            asyncio.create_task(self.check_clients())
            await event.respond(
                "Аккаунты сейчас не на связи с Telegram — переподключаю. Повторите через минуту."
            )
        else:
            await event.respond(
                "Сначала подключите Telegram-аккаунт — бот ищет по его группам.",
                buttons=[[ADD_BUTTON]],
            )
        return True

    # --------------------------------------------------------------- сервис
    async def resolve_user(self, query: str) -> Optional[User]:
        """Ищет человека по нику, ID или телефону.

        По ID и телефону Telegram отдаёт только знакомых аккаунту людей (общий чат, контакты),
        поэтому пробуем каждый подключённый аккаунт по очереди.
        """
        clients = self.all_user_clients
        if query.startswith("+"):
            digits = "".join(ch for ch in query if ch.isdigit())
            for client in clients:
                try:
                    contacts = await client(functions.contacts.GetContactsRequest(hash=0))
                except FloodWaitError:
                    raise
                except RPCError:
                    continue
                for candidate in getattr(contacts, "users", []):
                    if candidate.phone and candidate.phone == digits:
                        return candidate
            return None
        target = int(query) if query.isdigit() else query
        for client in (clients if query.isdigit() else clients[:1]):
            try:
                entity = await client.get_entity(target)
            except FloodWaitError:
                raise
            except (ValueError, RPCError):
                continue
            if isinstance(entity, User):
                return entity
        return None

    async def user_on(self, client, user: User) -> Optional[User]:
        """Тот же человек глазами этого аккаунта: ключ доступа у каждого аккаунта свой."""
        for target in (user.id, user.username):
            if not target:
                continue
            try:
                entity = await client.get_entity(target)
            except FloodWaitError:
                return None
            except (ValueError, RPCError):
                continue
            if isinstance(entity, User):
                return entity
        return None

    async def fetch_linked(self, client, link: dict):
        """Открывает сообщение по ссылке глазами этого аккаунта."""
        chat = link["chat"]
        entity = await client.get_entity(chat if isinstance(chat, str) else tl_types.PeerChannel(chat))
        if not link.get("comment"):
            return await client.get_messages(entity, ids=link["msg"])
        found = await client(functions.messages.GetDiscussionMessageRequest(peer=entity, msg_id=link["msg"]))
        if not found.messages:
            return None
        group_id = utils.get_peer_id(found.messages[0].peer_id)
        group = next((c for c in found.chats if utils.get_peer_id(c) == group_id), None)
        if group is None:
            return None
        return await client.get_messages(group, ids=link["comment"])

    async def author_on(self, client, link: dict, user_id: Optional[int] = None) -> Optional[User]:
        """Автор сообщения по ссылке — со своим для этого аккаунта ключом доступа."""
        try:
            message = await self.fetch_linked(client, link)
            if message is None:
                return None
            sender = getattr(message, "sender", None) or await message.get_sender()
        except FloodWaitError:
            raise
        except (ValueError, TypeError, RPCError):
            return None
        if not isinstance(sender, User) or getattr(sender, "min", False) or sender.bot:
            return None
        if user_id is not None and sender.id != user_id:
            return None
        return sender

    async def user_from_link(self, link: dict) -> Optional[User]:
        for client in self.all_user_clients:
            user = await self.author_on(client, link)
            if user is not None:
                return user
        return None

    async def learn_user(self, client, user_id: int, links: list[dict]) -> Optional[User]:
        """Аккаунт, не знакомый с человеком, узнаёт его по сообщению, которое нашёл другой аккаунт."""
        for link in links[:5]:
            try:
                user = await self.author_on(client, link, user_id)
            except FloodWaitError:
                return None
            if user is not None:
                return user
        return None

    @staticmethod
    def result_links(result: dict) -> list[dict]:
        """Ссылки на сообщения автора из отчёта — сначала открытые чаты."""
        links = []
        for chat in result.get("chats", []):
            for message in chat.get("messages", [])[:2]:
                link = parse_message_link(message.get("link") or "")
                if link:
                    links.append(link)
        links.sort(key=lambda link: not isinstance(link["chat"], str))
        return links[:10]

    @staticmethod
    def not_found_text(query: str) -> str:
        if parse_message_link(query):
            return (
                "❌ <b>Не удалось определить автора по ссылке</b>\n\n"
                "Чат закрыт для аккаунтов поиска, сообщение удалено или это пост канала."
            )
        if query.startswith("+"):
            why = "Этого номера нет в контактах аккаунта поиска, или человек его скрыл."
        elif query.isdigit():
            why = (
                "По ID Telegram показывает только тех, с кем у аккаунта поиска есть общий чат. "
                "Пришлите @username, если он есть."
            )
        else:
            why = "Проверьте юзернейм."
        return f"❌ <b>Пользователь не найден</b>\n\n{why}"

    async def run_on_clients(self, make_runner, progress, clients=None) -> list[dict]:
        """Запускает поиск на каждом аккаунте; недоступный аккаунт пропускается."""
        clients = self.all_user_clients if clients is None else clients
        results = []
        failed = 0
        for index, client in enumerate(clients, 1):
            await progress(f"Сканирую аккаунт {index}/{len(clients)}…")
            try:
                results.append(await make_runner(client).run())
            except (ConnectionError, *AUTH_ERRORS) as error:
                failed += 1
                logger.warning("Аккаунт пропущен в поиске: %r", error)
        if failed:
            asyncio.create_task(self.check_clients())
        if not results:
            raise ConnectionError("Ни один аккаунт не на связи с Telegram")
        if failed:
            results[0].setdefault("notes", []).append(
                f"Аккаунтов не на связи: {failed} — их группы не проверены."
            )
        return results

    async def deep_search(self, user: User, status=None, hints=()) -> dict:
        """Ищет на всех аккаунтах как в одной базе.

        Ключ доступа к человеку у каждого аккаунта свой. Аккаунт, который его не знает,
        узнаёт его по ссылке на сообщение: присланной или найденной другим аккаунтом.
        """
        async def progress(text):
            if status:
                try:
                    await status.edit(text, parse_mode=None)
                except RPCError:
                    pass

        clients = self.all_user_clients
        links = list(hints)
        known, unknown = [], []
        for client in clients:
            seen = await self.user_on(client, user)
            if seen is not None:
                known.append((client, seen))
            else:
                unknown.append(client)
        results = []
        failed = 0
        unseen = 0

        async def run(client, person):
            nonlocal failed
            await progress(f"Сканирую аккаунт {len(results) + failed + 1}/{len(clients)}…")
            try:
                result = await SearchRunner(
                    client, person, max_chats=MAX_CHATS, per_chat=MAX_PER_CHAT, progress=progress,
                ).run()
            except (ConnectionError, *AUTH_ERRORS) as error:
                failed += 1
                logger.warning("Аккаунт пропущен в поиске: %r", error)
                return
            results.append(result)
            links.extend(self.result_links(result))

        for client, person in known:
            await run(client, person)
        for client in unknown:
            person = await self.learn_user(client, user.id, links)
            if person is None:
                unseen += 1
                continue
            await run(client, person)
        if not results and not failed and clients:
            # Никто не узнал человека заново — ищем с тем, что нашли при распознавании.
            unseen = 0
            await run(clients[0], user)
        if failed:
            asyncio.create_task(self.check_clients())
        if not results:
            raise ConnectionError("Ни один аккаунт не на связи с Telegram")
        if failed:
            results[0].setdefault("notes", []).append(
                f"Аккаунтов не на связи: {failed} — их группы не проверены."
            )
        if unseen:
            results[0].setdefault("notes", []).append(
                f"Аккаунтов, которым этот человек не знаком: {unseen} — их группы не проверены."
            )
        merged = self.merge_user_results(results)
        self.next_search_at = time.monotonic() + merged.get("retry_after", 0)
        return merged

    @staticmethod
    def merge_user_results(results: list[dict]) -> dict:
        if not results:
            return {}
        chats = {}
        mentions = {}
        notes = []
        retry_after = 0
        checked = 0
        external_checked = 0
        skipped = 0
        external_found = 0
        for result in results:
            retry_after = max(retry_after, result.get("retry_after", 0))
            checked += result.get("checked", 0)
            external_checked += result.get("external_checked", 0)
            skipped += result.get("skipped", 0)
            external_found += result.get("external_found", 0)
            for note in result.get("notes", []):
                if note not in notes:
                    notes.append(note)
            for chat in result.get("chats", []):
                key = chat["name"]
                existing = chats.setdefault(key, {
                    "name": chat["name"], "public": chat.get("public"),
                    "source": chat.get("source"), "messages": {}, "limited": False,
                })
                for message in chat["messages"]:
                    existing["messages"][message["id"]] = message
                existing["limited"] = existing["limited"] or chat.get("limited", False)
            for item in result.get("mentions", []):
                mentions[(item["chat"], item["id"])] = item
        found = []
        for chat in chats.values():
            chat["messages"] = sorted(chat["messages"].values(), key=lambda m: m["date"], reverse=True)
            chat["count"] = len(chat["messages"])
            found.append(chat)
        return {
            "user": results[0]["user"], "chats": found,
            "total_messages": sum(chat["count"] for chat in found),
            "public": [chat for chat in found if chat.get("public")],
            "private": [chat for chat in found if not chat.get("public")],
            "discovered": [chat for chat in found if chat.get("source") != "dialogs"],
            "external_found": external_found, "checked": checked,
            "external_checked": external_checked, "skipped": skipped,
            "mentions": list(mentions.values()), "notes": notes,
            "retry_after": retry_after,
        }

    @staticmethod
    def merge_chat_results(results: list[dict]) -> dict:
        chats = {}
        notes = []
        retry_after = 0
        checked = 0
        skipped = 0
        for result in results:
            retry_after = max(retry_after, result.get("retry_after", 0))
            checked += result.get("checked", 0)
            skipped += result.get("skipped", 0)
            for note in result.get("notes", []):
                if note not in notes:
                    notes.append(note)
            for chat in result.get("chats", []):
                key = chat["name"]
                existing = chats.setdefault(key, {
                    "name": chat["name"], "source": chat.get("source"),
                    "messages": {}, "limited": False,
                })
                for message in chat["messages"]:
                    existing["messages"][message["id"]] = message
                existing["limited"] = existing["limited"] or chat.get("limited", False)
        found = []
        for chat in chats.values():
            chat["messages"] = sorted(chat["messages"].values(), key=lambda m: m["date"], reverse=True)
            chat["count"] = len(chat["messages"])
            found.append(chat)
        return {
            "chats": found, "total_messages": sum(chat["count"] for chat in found),
            "checked": checked, "skipped": skipped, "notes": notes,
            "retry_after": retry_after,
        }

    async def cmd_web(self, event: events.NewMessage.Event) -> None:
        logger.info("Входящее /web от ID %s", event.sender_id)
        if not self.can_search(event):
            await self.deny(event)
            return
        parts = (event.message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await event.respond(
                "Напишите так: <code>/web Дзин Пиня</code>", parse_mode="html"
            )
            return
        await self.run_phrase_search(event, parts[1].strip())

    # ------------------------------------------------------ мониторинг слов
    @staticmethod
    def parse_words(text: str) -> list[str]:
        if not text:
            return []
        words = []
        for line in text.splitlines():
            for token in re.split(r"[,\s]+", line):
                token = token.strip().lower()
                if token:
                    words.append(token)
        return words

    @staticmethod
    def parse_word_entries(text: str) -> list[str]:
        """Слова и правила из текста.

        Строка без «+» и «-» — отдельные слова через пробел или запятую.
        Строка с ними — одно правило: «ручк* + паркер* перо* - двер*»: слово (или фраза),
        после «+» — слова, одно из которых должно быть рядом, после «-» — слова-исключения.
        После «?» — описание смысла для ИИ-проверки: «ручк* ? ручка для письма, не дверная».
        """
        entries = []
        for raw in (text or "").splitlines():
            rule_part, _, sense = raw.partition("?")
            line = rule_part.lower().replace(",", " ").strip()
            sense = " ".join(sense.split())[:300]
            if not line:
                continue
            if sense or re.search(r"(?:^|\s)[+-]", line):
                main, plus, minus = DeepSearchBot.parse_rule(line)
                if main:
                    entries.append(DeepSearchBot.format_rule(main, plus, minus, sense))
                continue
            entries.extend(token for token in line.split() if token)
        return entries

    @staticmethod
    def rule_sense(entry: str) -> str:
        """Описание смысла после «?» или пустая строка."""
        return entry.partition("?")[2].strip()

    @staticmethod
    def parse_rule(entry: str) -> tuple[str, list[str], list[str]]:
        main, plus, minus = [], [], []
        target = main
        for token in entry.partition("?")[0].split():
            if token in ("+", "-"):
                target = plus if token == "+" else minus
                continue
            if token[0] in "+-":
                target = plus if token[0] == "+" else minus
                token = token[1:]
            target.append(token)
        return " ".join(main), plus, minus

    @staticmethod
    def format_rule(main: str, plus: list[str], minus: list[str], sense: str = "") -> str:
        text = main
        if plus:
            text += " + " + " ".join(dict.fromkeys(plus))
        if minus:
            text += " - " + " ".join(dict.fromkeys(minus))
        if sense:
            text += " ? " + sense
        return text

    @staticmethod
    def term_regex(term: str) -> str:
        """«ручк*» — любые окончания, фраза — слова подряд, е и ё не различаются."""
        parts = []
        for word in term.split():
            body = re.escape(word.rstrip("*"))
            body = re.sub("[её]", "[её]", body)
            parts.append(body + (r"\w*" if word.endswith("*") else ""))
        return r"(?<!\w)" + r"\s+".join(parts) + r"(?!\w)"

    def term_found(self, term: str, text: str) -> bool:
        cache = self.__dict__.setdefault("_term_cache", {})
        pattern = cache.get(term)
        if pattern is None:
            pattern = cache[term] = re.compile(self.term_regex(term), re.IGNORECASE)
        return bool(pattern.search(text))

    def matching_entries(self, text: str):
        """Слова и правила из списка, которые подходят к тексту (без ИИ-проверки)."""
        if not text or not self.watch_words:
            return
        for entry in self.watch_words:
            main, plus, minus = self.parse_rule(entry)
            if not main or not self.term_found(main, text):
                continue
            if plus and not any(self.term_found(word, text) for word in plus):
                continue
            if any(self.term_found(word, text) for word in minus):
                continue
            yield entry

    def match_words(self, text: str) -> Optional[str]:
        """Первое слово или правило из списка, которое подходит к тексту."""
        return next(self.matching_entries(text), None)

    async def confirm_sense(self, entries: list[str], text: str) -> tuple[Optional[str], str]:
        """Первое правило, подходящее по смыслу, и пометка для уведомления.

        Правила без «?» подходят сразу. С «?» — спрашиваем ИИ; если ИИ не ответил,
        уведомление всё равно приходит, с пометкой.
        """
        for entry in entries:
            sense = self.rule_sense(entry)
            if not sense:
                return entry, ""
            if not self.sense.enabled:
                return entry, "🤖 ИИ-проверка выключена: нет ключа NANOGPT_API_KEY"
            verdict, reason = await self.sense.check(sense, self.parse_rule(entry)[0], text)
            logger.info(
                "ИИ-фильтр: %s — %s",
                self.parse_rule(entry)[0],
                {True: "подходит", False: "не подходит", None: reason}[verdict],
            )
            if verdict:
                return entry, "🤖 ИИ: подходит по смыслу"
            if verdict is None:
                return entry, f"🤖 ИИ не проверил ({reason}) — посмотрите сами"
        return None, ""

    async def load_legacy_watch_words(self, client) -> list[str]:
        """Старый формат: список слов в «Избранном» аккаунта-сканера."""
        try:
            async for message in client.iter_messages("me", search="#watchwords", limit=1):
                if message.message and message.message.startswith("#watchwords"):
                    return self.parse_words(message.message[len("#watchwords"):].strip())
        except Exception as error:
            logger.error("Ошибка загрузки списка слов: %r", error)
        return []

    async def save_watch_words(self) -> None:
        try:
            self.storage.set_watch_words(self.watch_words)
        except OSError:
            logger.exception("Ошибка сохранения списка слов")

    async def read_text_document(self, event) -> Optional[str]:
        """Текст прикреплённого .txt. "" — файла нет, None — ошибка (ответ уже отправлен)."""
        document = getattr(event.message, "document", None)
        if not document or not getattr(document, "mime_type", "").startswith("text/"):
            return ""
        if getattr(document, "size", 0) > 1024 * 1024:
            await event.respond("Файл слишком большой. Максимум 1 МБ.")
            return None
        try:
            buffer = BytesIO()
            await event.message.download_media(file=buffer)
            return buffer.getvalue().decode("utf-8", errors="replace")
        except Exception as error:
            logger.error("Ошибка чтения файла: %s", error)
            await event.respond("Не удалось прочитать файл.")
            return None

    async def cmd_addwords(self, event: events.NewMessage.Event) -> None:
        if not self.is_admin(event):
            await self.deny(event)
            return
        parts = (event.message.text or "").split(maxsplit=1)
        await self.add_words(event, parts[1] if len(parts) > 1 else "")

    async def add_words(self, event, text: str) -> None:
        content = await self.read_text_document(event)
        if content is None:
            return
        words = self.parse_word_entries(f"{text}\n{content}")
        if not words:
            await event.respond(
                "Не найдены слова.\n"
                "Отправьте так: <code>/addwords слово1 слово2</code>\n"
                "или прикрепите .txt файл с словами.",
                parse_mode="html",
            )
            return
        # Новое правило для того же слова заменяет старое.
        by_main = {self.parse_rule(entry)[0]: entry for entry in self.watch_words}
        added = []
        for entry in words:
            main = self.parse_rule(entry)[0]
            if by_main.get(main) != entry:
                added.append(entry)
            by_main[main] = entry
        self.watch_words = sorted(set(by_main.values()))
        await self.save_watch_words()
        note = ""
        if any(self.rule_sense(entry) for entry in added) and not self.sense.enabled:
            note = "\n\n⚠️ Для правил с «?» нужен ключ NANOGPT_API_KEY. Пока его нет, придут все сообщения со словом."
        await event.respond(
            f"Добавлено слов: <b>{len(added)}</b>.\n"
            f"Всего в списке: <b>{len(self.watch_words)}</b>.{note}",
            parse_mode="html",
        )

    async def cmd_words(self, event: events.NewMessage.Event) -> None:
        if not self.is_admin(event):
            await self.deny(event)
            return
        await self.show_words(event)

    async def show_words(self, event) -> None:
        if not self.watch_words:
            await event.respond(
                "Список слов пуст.", buttons=[[Button.inline("➕ Слова", b"mon:addwords")]]
            )
            return
        header = f"📋 <b>Слова для мониторинга ({len(self.watch_words)}):</b>\n"
        blocks = [f"• <code>{html_escape(word)}</code>\n" for word in self.watch_words]
        parts = self.split(header, blocks)
        for number, part in enumerate(parts, 1):
            buttons = [[Button.inline("🗑 Удалить слова", b"w:open")]] if number == len(parts) else None
            await event.respond(part, parse_mode="html", buttons=buttons)

    async def cmd_delword(self, event: events.NewMessage.Event) -> None:
        if not self.is_admin(event):
            await self.deny(event)
            return
        parts = (event.message.text or "").split(maxsplit=1)
        if len(parts) < 2:
            await event.respond("Напишите так: <code>/delword слово</code>", parse_mode="html")
            return
        word = parts[1].strip().lower()
        kept = [e for e in self.watch_words if e != word and self.parse_rule(e)[0] != word]
        if len(kept) != len(self.watch_words):
            self.watch_words = kept
            await self.save_watch_words()
            await event.respond(f"Слово <code>{html_escape(word)}</code> удалено.", parse_mode="html")
        else:
            await event.respond("Такого слова в списке нет.", parse_mode="html")

    async def cmd_clearwords(self, event: events.NewMessage.Event) -> None:
        if not self.is_admin(event):
            await self.deny(event)
            return
        self.watch_words = []
        await self.save_watch_words()
        await event.respond("Список слов очищен.")

    # ------------------------------------------------------- база чатов
    def sense_status(self) -> str:
        if not self.sense.enabled:
            return "ИИ-проверка выключена, нет ключа NANOGPT_API_KEY"
        return f"ИИ-проверка включена ({html_escape(self.sense.model)})"

    def monitor_text(self) -> str:
        chats, words = len(self.monitor.chats), len(self.watch_words)
        lines = [
            "📡 <b>Мониторинг слов</b>\n",
            f"Слов: <b>{words}</b> · Чатов в базе: <b>{chats}</b>\n",
            "Когда в чате из базы появляется сообщение со словом из списка, бот присылает его сюда "
            "со ссылкой. Чаты, где ваш аккаунт состоит, — сразу; открытые чаты, где не состоит, — "
            "в течение минуты, без вступления.",
            f"\n💬 Комментарии каналов, на которые подписан аккаунт: обсуждений без вступления "
            f"<b>{len(self.monitor.discussions)}</b>, проверяются каждые 2–10 минут.",
            "\nПосты каналов не присылаются — только сообщения людей в группах и комментарии."
            if not MONITOR_POSTS else "\nПосты каналов тоже присылаются (MONITOR_POSTS=1).",
            f"\n🤖 {self.sense_status()}.",
        ]
        if not words:
            lines.append("\n⚠️ Список слов пуст — пока бот ничего не присылает.")
        if not chats:
            lines.append("\nБаза пуста — сейчас бот следит за всеми группами подключённых аккаунтов.")
        return "\n".join(lines)

    async def show_monitor(self, event) -> None:
        await event.respond(self.monitor_text(), parse_mode="html", buttons=MONITOR_BUTTONS)

    async def ask_input(self, event, kind: str) -> None:
        self.pending_input[event.sender_id] = kind
        if kind == "sub":
            text = (
                "Пришлите ID человека, например <code>8781358387</code>.\n"
                "Он должен хотя бы раз нажать /start у бота — иначе бот не сможет ему писать.\n\n"
                "Отмена — /cancel"
            )
        elif kind == "chats":
            text = (
                "Пришлите ссылки на чаты — одну или списком, можно .txt файлом:\n"
                "<code>https://t.me/chatname</code>, <code>@chatname</code>, "
                "<code>t.me/+приглашение</code> (если аккаунт уже в чате).\n\n"
                "Отмена — /cancel"
            )
        else:
            text = (
                "Пришлите слова — через пробел, запятую или с новой строки, можно .txt файлом.\n\n"
                "<b>*</b> в конце — любые окончания: <code>ручк*</code> найдёт «ручка», «ручку», «ручки».\n\n"
                "<b>Чтобы отличать смысл</b>, напишите правило одной строкой: слово, после <b>+</b> — "
                "слова, одно из которых должно быть в сообщении, после <b>-</b> — слова, при которых "
                "сообщение не нужно:\n"
                "<code>ручк* + паркер* parker* перо* пишет* чернил* стержн* - двер* замок* фурнитур*</code>\n"
                "Так придут сообщения о ручке-паркере и не придут о дверной ручке.\n\n"
                "<b>Смысл проверит ИИ</b>, если после <b>?</b> описать словами, что нужно:\n"
                "<code>ручк* ? ручка для письма, например Parker, а не дверная</code>\n"
                "Каждое сообщение со словом «ручк*» нейросеть прочитает и пропустит только подходящие. "
                f"Сейчас: {self.sense_status()}.\n\n"
                "Отмена — /cancel"
            )
        await event.respond(text, parse_mode="html")

    async def add_chats(self, event, text: str) -> None:
        content = await self.read_text_document(event)
        if content is None:
            return
        refs = parse_chat_refs(f"{text}\n{content}")
        if not refs:
            await event.respond(
                "Не нашёл ссылок на чаты. Пришлите так: <code>/addchats https://t.me/chatname @other</code>",
                parse_mode="html",
            )
            return
        if not self.all_user_clients:
            await self.reply_no_accounts(event)
            return
        status = None
        if len(refs) > 3:
            status = await event.respond(f"Добавляю чаты: {len(refs)}…")
        added, existing, failed = await self.monitor.add(refs)
        lines = [f"Добавлено в базу: <b>{len(added)}</b>. Всего в базе: <b>{len(self.monitor.chats)}</b>."]
        lines += [f"• {html_escape(title)}" for title in added[:20]]
        if len(added) > 20:
            lines.append(f"… и ещё {len(added) - 20}")
        if existing:
            lines.append(f"Уже были в базе: {len(existing)}.")
        if failed:
            lines.append(f"\nНе добавлены ({len(failed)}):")
            lines += [f"• {html_escape(label)} — {html_escape(reason)}" for label, reason in failed[:20]]
            if len(failed) > 20:
                lines.append(f"… и ещё {len(failed) - 20}")
        if not self.watch_words:
            lines.append("\n⚠️ Список слов пуст — добавьте слова, иначе бот ничего не пришлёт.")
        if status:
            try:
                await status.delete()
            except Exception:
                pass
        for part in self.split("", [line + "\n" for line in lines]):
            await event.respond(part, parse_mode="html", link_preview=False)

    async def cmd_addchats(self, event: events.NewMessage.Event) -> None:
        if not self.is_admin(event):
            await self.deny(event)
            return
        parts = (event.message.text or "").split(maxsplit=1)
        await self.add_chats(event, parts[1] if len(parts) > 1 else "")

    async def show_chats(self, event) -> None:
        chats = self.monitor.chats
        if not chats:
            await event.respond(
                "База чатов пуста. Добавьте чаты кнопкой или так: "
                "<code>/addchats https://t.me/chatname</code>",
                parse_mode="html", buttons=[[Button.inline("➕ Чаты в базу", b"mon:addchats")]],
            )
            return
        header = f"📋 <b>База чатов ({len(chats)}):</b>\n"
        blocks = []
        for number, chat in enumerate(chats, 1):
            name = html_escape(chat.get("title") or str(chat["id"]))
            if chat.get("username"):
                name += f" — @{html_escape(chat['username'])}"
            blocks.append(f"{number}. {name}\n")
        parts = self.split(header, blocks)
        for number, part in enumerate(parts, 1):
            buttons = [[Button.inline("🗑 Удалить чаты", b"c:open")]] if number == len(parts) else None
            await event.respond(part, parse_mode="html", link_preview=False, buttons=buttons)

    async def cmd_chats(self, event: events.NewMessage.Event) -> None:
        if not self.is_admin(event):
            await self.deny(event)
            return
        await self.show_chats(event)

    async def cmd_delchat(self, event: events.NewMessage.Event) -> None:
        if not self.is_admin(event):
            await self.deny(event)
            return
        parts = (event.message.text or "").split(maxsplit=1)
        target = parts[1].strip().lstrip("@").lower() if len(parts) > 1 else ""
        chats = self.monitor.chats
        index = None
        if target.isdigit() and 1 <= int(target) <= len(chats):
            index = int(target) - 1
        else:
            for number, chat in enumerate(chats):
                if target and (chat.get("username") or "").lower() == target:
                    index = number
                    break
        if index is None:
            await event.respond(
                "Напишите номер из списка <code>/chats</code>: <code>/delchat 1</code>", parse_mode="html"
            )
            return
        removed = self.monitor.remove(index)
        await event.respond(
            f"Чат <b>{html_escape(removed.get('title') or str(removed['id']))}</b> убран из базы.",
            parse_mode="html",
        )

    async def cmd_clearchats(self, event: events.NewMessage.Event) -> None:
        if not self.is_admin(event):
            await self.deny(event)
            return
        count = self.monitor.clear()
        await event.respond(f"База чатов очищена ({count}). Бот снова следит за всеми группами аккаунтов.")

    # ------------------------------------------------- удаление кнопками
    def chat_label(self, chat: dict) -> str:
        name = chat.get("title") or str(chat["id"])
        return f"{name} — @{chat['username']}" if chat.get("username") else name

    def delete_items(self, kind: str) -> list[tuple[str, str]]:
        """[(подпись, отпечаток)] для слов или чатов базы."""
        if kind == "w":
            return [(word, word_tag(word)) for word in self.watch_words]
        if kind == "s":
            return [(f"{name} · {user_id}", str(user_id)) for user_id, name in self.storage.subscribers.items()]
        return [(self.chat_label(chat), str(chat["id"])) for chat in self.monitor.chats]

    def delete_page(self, kind: str, page: int, note: str = "") -> tuple[str, list]:
        items = self.delete_items(kind)
        what = {"w": "слов", "s": "подписчиков"}.get(kind, "чатов")
        add = {
            "w": Button.inline("➕ Слова", b"mon:addwords"),
            "s": Button.inline("➕ Подписать по ID", b"mon:addsub"),
        }.get(kind) or Button.inline("➕ Чаты в базу", b"mon:addchats")
        if not items:
            empty = {
                "w": "Список слов пуст.",
                "s": "Подписчиков нет. Когда кто-то нажмёт /start, вам придёт кнопка «✅ Подписать на слова».",
            }.get(kind, "База чатов пуста — бот следит за всеми группами аккаунтов.")
            return "\n\n".join(filter(None, [note, empty])), [[add]]
        pages = (len(items) + DELETE_PAGE - 1) // DELETE_PAGE
        page = max(0, min(page, pages - 1))
        start = page * DELETE_PAGE
        buttons = [
            [Button.inline(f"❌ {short_label(label)}", f"{kind}:del:{index}:{tag}".encode())]
            for index, (label, tag) in enumerate(items[start:start + DELETE_PAGE], start)
        ]
        if pages > 1:
            nav = []
            if page > 0:
                nav.append(Button.inline("◀", f"{kind}:page:{page - 1}".encode()))
            nav.append(Button.inline(f"{page + 1} / {pages}", b"noop"))
            if page < pages - 1:
                nav.append(Button.inline("▶", f"{kind}:page:{page + 1}".encode()))
            buttons.append(nav)
        if kind == "s":
            buttons.append([add])
        buttons.append([
            Button.inline(f"🧹 Удалить все ({len(items)})", f"{kind}:all".encode()),
            Button.inline("✔ Готово", f"{kind}:close".encode()),
        ])
        if kind == "s":
            text = (
                f"👥 <b>Подписчики</b> — всего: {len(items)}\n"
                "Им приходят те же уведомления по словам, что и вам. "
                "Нажмите на строку — подписка отключится."
            )
        else:
            title = "Удаление слов" if kind == "w" else "Удаление чатов из базы"
            text = (
                f"🗑 <b>{title}</b> — всего {what}: {len(items)}\n"
                "Нажмите на строку — она удалится сразу."
            )
        return "\n\n".join(filter(None, [note, text])), buttons

    @staticmethod
    async def edit_quietly(event, text: str, buttons) -> None:
        try:
            await event.edit(text, parse_mode="html", buttons=buttons, link_preview=False)
        except RPCError:  # сообщение не изменилось или устарело
            pass

    async def on_delete_button(self, event, data: str) -> None:
        kind, _, rest = data.partition(":")
        action, _, arg = rest.partition(":")
        if action == "open":
            await event.answer()
            text, buttons = self.delete_page(kind, 0)
            await event.respond(text, parse_mode="html", buttons=buttons, link_preview=False)
            return
        if action == "page":
            await event.answer()
            await self.edit_quietly(event, *self.delete_page(kind, int(arg or 0)))
            return
        if action == "close":
            await event.answer()
            count = len(self.delete_items(kind))
            text = {"w": f"✔ Слов в списке: {count}", "s": f"✔ Подписчиков: {count}"}.get(
                kind, f"✔ Чатов в базе: {count}")
            await self.edit_quietly(event, text, None)
            return
        if action == "all":
            count = len(self.delete_items(kind))
            await event.answer()
            what = {"w": f"все слова ({count})", "s": f"всех подписчиков ({count})"}.get(
                kind, f"все чаты из базы ({count})")
            await self.edit_quietly(
                event, f"Удалить {what}?",
                [[Button.inline("Да, удалить все", f"{kind}:wipe".encode()),
                  Button.inline("Назад", f"{kind}:page:0".encode())]],
            )
            return
        if action == "wipe":
            if kind == "w":
                count = len(self.watch_words)
                self.watch_words = []
                await self.save_watch_words()
                note = f"Удалены все слова ({count})."
            elif kind == "s":
                subscribers = self.storage.subscribers
                for user_id in subscribers:
                    self.storage.remove_subscriber(user_id)
                note = f"Подписка отключена у всех ({len(subscribers)})."
            else:
                note = f"База чатов очищена ({self.monitor.clear()})."
            await event.answer("Готово")
            await self.edit_quietly(event, *self.delete_page(kind, 0, note))
            return
        if action == "del":
            index_text, _, tag = arg.partition(":")
            items = self.delete_items(kind)
            index = int(index_text) if index_text.isdigit() else -1
            if not (0 <= index < len(items) and items[index][1] == tag):
                index = next((i for i, (_, t) in enumerate(items) if t == tag), -1)
            if index < 0:
                await event.answer("Уже удалено.")
                await self.edit_quietly(event, *self.delete_page(kind, 0))
                return
            label = items[index][0]
            if kind == "w":
                del self.watch_words[index]
                await self.save_watch_words()
            elif kind == "s":
                self.storage.remove_subscriber(int(items[index][1]))
            else:
                self.monitor.remove(index)
            await event.answer(f"Удалено: {short_label(label, 60)}")
            note = f"Удалено: <code>{html_escape(label)}</code>"
            await self.edit_quietly(event, *self.delete_page(kind, index // DELETE_PAGE, note))
            return
        await event.answer()

    # ------------------------------------------------------- подписчики
    async def announce_newcomer(self, event) -> None:
        """Новый человек нажал /start — админу приходит кнопка «Подписать на слова»."""
        user_id = event.sender_id
        if not event.is_private or user_id in self.storage.subscribers or user_id in self.newcomers:
            return
        try:
            sender = await event.get_sender()
        except Exception:
            sender = None
        username = f"@{sender.username}" if getattr(sender, "username", None) else ""
        full_name = " ".join(
            part for part in (getattr(sender, "first_name", None), getattr(sender, "last_name", None)) if part
        )
        self.newcomers[user_id] = username or full_name or str(user_id)
        who = " ".join(filter(None, [html_escape(full_name), html_escape(username)])) or "без имени"
        await self.notify_admin(
            f"🆕 <b>Новый человек нажал /start</b>\n👤 {who}\nID: <code>{user_id}</code>\n\n"
            "Подписать его на уведомления по вашим словам? Ему будут приходить те же сообщения, что и вам.",
            buttons=[[
                Button.inline("✅ Подписать на слова", f"sub:add:{user_id}".encode()),
                Button.inline("✖ Нет", f"sub:no:{user_id}".encode()),
            ]],
        )

    async def subscribe(self, user_id: int, name: Optional[str] = None) -> Optional[str]:
        """Подписывает человека. Возвращает имя или None, если бот не может ему писать."""
        if name is None:
            try:
                entity = await self.bot.get_entity(user_id)
            except (ValueError, TypeError, RPCError):
                return None
            if not isinstance(entity, User):
                return None
            name = fmt_user(entity)
        new = self.storage.add_subscriber(user_id, name)
        logger.info("Подписчик %s: %s", "добавлен" if new else "обновлён", user_id)
        if new:
            try:
                await self.bot.send_message(
                    user_id, "🔔 Вам включили уведомления: сюда будут приходить сообщения из групп "
                    "со словами из списка.",
                )
            except (ValueError, RPCError) as error:
                logger.warning("Не удалось написать подписчику %s: %r", user_id, error)
        return name

    async def on_newcomer_button(self, event, data: str) -> None:
        _, action, user_text = data.split(":", 2)
        user_id = int(user_text)
        if action == "no":
            await event.answer()
            await self.edit_quietly(event, f"✖ ID <code>{user_id}</code> — без подписки.", None)
            return
        name = await self.subscribe(user_id, self.newcomers.get(user_id))
        if name is None:
            await event.answer("Бот не может ему писать — пусть нажмёт /start ещё раз.", alert=True)
            return
        await event.answer("Подписан")
        await self.edit_quietly(
            event,
            f"✅ <b>{html_escape(name)}</b> (ID <code>{user_id}</code>) подписан: "
            "ему приходят те же уведомления по словам, что и вам.\nОтключить — /subs",
            None,
        )

    async def subscribe_from_text(self, event, text: str) -> None:
        ids = [int(part) for part in re.findall(r"\d{5,}", text or "")]
        if not ids:
            await event.respond("Нужен числовой ID, например <code>/sub 8781358387</code>", parse_mode="html")
            return
        lines = []
        for user_id in ids:
            name = await self.subscribe(user_id)
            if name is None:
                lines.append(
                    f"❌ <code>{user_id}</code> — бот не может ему писать. Пусть нажмёт /start у бота, "
                    "и вам придёт кнопка «✅ Подписать на слова»."
                )
            else:
                lines.append(f"✅ {html_escape(name)} (<code>{user_id}</code>) — подписан.")
        await event.respond("\n".join(lines), parse_mode="html")

    async def cmd_sub(self, event: events.NewMessage.Event) -> None:
        if not self.is_admin(event):
            await self.deny(event)
            return
        parts = (event.message.text or "").split(maxsplit=1)
        await self.subscribe_from_text(event, parts[1] if len(parts) > 1 else "")

    async def cmd_subs(self, event: events.NewMessage.Event) -> None:
        if not self.is_admin(event):
            await self.deny(event)
            return
        text, buttons = self.delete_page("s", 0)
        await event.respond(text, parse_mode="html", buttons=buttons)

    async def send_alert(self, alert: str) -> None:
        """Уведомление по слову: админу и всем подписчикам."""
        await self.bot.send_message(ADMIN_ID, alert, parse_mode="html", link_preview=False)
        for user_id, name in self.storage.subscribers.items():
            if user_id == ADMIN_ID:
                continue
            try:
                await self.bot.send_message(user_id, alert, parse_mode="html", link_preview=False)
            except (UserIsBlockedError, InputUserDeactivatedError):
                self.storage.remove_subscriber(user_id)
                logger.warning("Подписчик %s заблокировал бота — подписка снята", user_id)
                await self.notify_admin(
                    f"👥 {html_escape(name)} (ID <code>{user_id}</code>) заблокировал бота — подписка снята."
                )
            except (ValueError, RPCError) as error:
                logger.warning("Уведомление подписчику %s не доставлено: %r", user_id, error)

    async def cmd_bulk(self, event: events.NewMessage.Event) -> None:
        if not self.is_admin(event):
            await self.deny(event)
            return
        document = getattr(event.message, "document", None)
        if not document:
            await event.respond(
                "Отправьте файл <code>.txt</code> с подписью <code>/bulk</code>.\n\n"
                "В файле по одному значению на строку:\n"
                "• <code>@username</code>\n"
                "• <code>+79991234567</code>\n"
                "• <code>123456789</code>",
                parse_mode="html",
            )
            return
        if not getattr(document, "mime_type", "").startswith("text/"):
            await event.respond("Нужен текстовый файл <code>.txt</code>.", parse_mode="html")
            return
        if getattr(document, "size", 0) > 1024 * 1024:
            await event.respond("Файл слишком большой. Максимум 1 МБ.", parse_mode="html")
            return
        try:
            buffer = BytesIO()
            await event.message.download_media(file=buffer)
            buffer.seek(0)
            content = buffer.read().decode("utf-8", errors="replace")
        except Exception as error:
            logger.error("Ошибка чтения файла: %s", error)
            await event.respond("Не удалось прочитать файл.", parse_mode="html")
            return
        queries = [
            line.strip() for line in content.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        queries = [q for q in queries if q.startswith(("@", "+")) or q.isdigit()]
        queries = list(dict.fromkeys(queries))
        if len(queries) > 500:
            await event.respond("Максимум <b>500</b> значений за раз.", parse_mode="html")
            return
        if not queries:
            await event.respond("В файле не найдены ники, телефоны или ID.", parse_mode="html")
            return
        await self.run_bulk_search(event, queries)

    async def resolve_users(self, queries: list[str], progress=None) -> tuple[dict[int, User], list[str]]:
        users: dict[int, User] = {}
        failed: list[str] = []
        total = len(queries)
        for index, query in enumerate(queries, 1):
            if progress and index % 10 == 0:
                await progress(f"Распознаю пользователей: {index}/{total}…")
            try:
                user = await asyncio.wait_for(self.resolve_user(query), timeout=15)
            except FloodWaitError:
                raise
            except Exception:
                user = None
            if user:
                users[user.id] = user
            else:
                failed.append(query)
            await asyncio.sleep(0.1)
        return users, failed

    async def deep_bulk_search(self, users: dict[int, User], status=None) -> dict:
        async def progress(text):
            if status:
                try:
                    await status.edit(text, parse_mode=None)
                except RPCError:
                    pass

        results = await self.run_on_clients(
            lambda client: BulkSearchRunner(
                client, users, max_chats=MAX_CHATS, per_chat=MAX_PER_CHAT,
                scan_limit=BULK_SCAN_LIMIT, progress=progress,
            ),
            progress,
        )
        merged = self.merge_chat_results(results)
        merged["users"] = users
        merged["resolved"] = len(users)
        found_user_ids = {
            message["user_id"]
            for chat in merged["chats"]
            for message in chat["messages"]
        }
        merged["found_users"] = len(found_user_ids)
        self.next_search_at = time.monotonic() + merged.get("retry_after", 0)
        return merged

    async def run_bulk_search(self, event: events.NewMessage.Event, queries: list[str]) -> None:
        if await self.reply_no_accounts(event):
            return
        if self.busy:
            await event.respond("⏳ Уже ищу, подождите.")
            return

        remaining = self.next_search_at - time.monotonic()
        if remaining > 0:
            await event.respond(
                f"Telegram временно ограничил запросы. Повторите через {int(remaining) + 1} с."
            )
            return

        self.busy = True
        status = None
        try:
            status = await event.respond(
                f"🔍 <b>Массовый поиск:</b> {len(queries)} значений\n\n"
                "Распознаю пользователей… ⏳",
                parse_mode="html",
            )

            async def progress(text):
                if status:
                    try:
                        await status.edit(text, parse_mode=None)
                    except RPCError:
                        pass

            try:
                users, failed = await self.resolve_users(queries, progress=progress)
            except FloodWaitError as error:
                self.next_search_at = time.monotonic() + error.seconds
                await event.respond(
                    f"Telegram временно ограничил запросы при распознавании. "
                    f"Повторите через {error.seconds} с."
                )
                return

            if not users:
                await status.edit(
                    "❌ Ни одного пользователя не удалось распознать.\n"
                    "Проверьте формат: @username, +телефон или ID.",
                    parse_mode="html",
                )
                return

            await status.edit(
                f"✅ Распознано пользователей: <b>{len(users)}</b> из <b>{len(queries)}</b>\n\n"
                "Сканирую группы… ⏳",
                parse_mode="html",
            )

            result = await self.deep_bulk_search(users, status)
            result["failed"] = failed
            result["total_queries"] = len(queries)
            parts = self.format_bulk_results(result)

            try:
                await status.delete()
            except Exception:
                pass

            for index, part in enumerate(parts, 1):
                prefix = (
                    f"📄 <b>Часть {index}/{len(parts)}</b>\n\n"
                    if len(parts) > 1
                    else ""
                )
                await event.respond(prefix + part, parse_mode="html")
                await asyncio.sleep(0.4)

            await self.send_export(event, result, "Массовый поиск", "bulk")

            conclusion = "Поиск завершён с ограничениями." if result["notes"] else "Поиск завершён!"
            await event.respond(
                f"<b>{conclusion}</b>\n\n"
                f"Найдено <b>{result['total_messages']}</b> сообщений "
                f"от <b>{result['found_users']}</b> пользователей "
                f"в <b>{len(result['chats'])}</b> чатах.",
                parse_mode="html",
            )

            if failed:
                failed_text = "<b>Не удалось распознать:</b>\n" + "\n".join(
                    f"• <code>{html_escape(q)}</code>" for q in failed[:50]
                )
                if len(failed) > 50:
                    failed_text += f"\n… и ещё {len(failed) - 50}."
                await event.respond(failed_text, parse_mode="html")

        except FloodWaitError as error:
            self.next_search_at = time.monotonic() + error.seconds
            await event.respond(f"Telegram временно ограничил запросы. Повторите через {error.seconds} с.")
        except Exception as error:
            logger.exception("Ошибка массового поиска")
            text = self.failure_text(error)
            try:
                if status:
                    await status.edit(text, parse_mode="html")
                else:
                    await event.respond(text, parse_mode="html")
            except Exception:
                pass
        finally:
            self.busy = False

    # ------------------------------------------------- подключение аккаунта
    async def cmd_addaccount(self, event: events.NewMessage.Event) -> None:
        if not self.is_admin(event):
            await self.deny(event)
            return
        await self.begin_login(event)

    async def cmd_cancel(self, event: events.NewMessage.Event) -> None:
        if not self.is_admin(event):
            await self.deny(event)
            return
        if self.pending_input.pop(event.sender_id, None):
            await event.respond("Отменено.")
            return
        await self.cancel_login(event)

    async def begin_login(self, event) -> None:
        await self.drop_login(event.sender_id)
        self.pending_logins[event.sender_id] = {"step": "phone", "started": time.monotonic()}
        await event.respond(
            "Нажмите кнопку <b>«📱 Отправить мой номер»</b> внизу — подключу этот аккаунт.\n\n"
            "Чтобы подключить другой аккаунт, пришлите его номер: <code>+79991234567</code>.",
            parse_mode="html",
            buttons=[
                [Button.request_phone("📱 Отправить мой номер", resize=True, single_use=True)],
                [Button.text("Отмена", resize=True, single_use=True)],
            ],
        )

    async def drop_login(self, sender_id: int) -> bool:
        pending = self.pending_logins.pop(sender_id, None)
        if pending and pending.get("client"):
            await safe_disconnect(pending["client"])
        return pending is not None

    async def cancel_login(self, event) -> None:
        had = await self.drop_login(event.sender_id)
        await event.respond(
            "Подключение отменено." if had else "Нечего отменять.",
            buttons=Button.clear(),
        )

    @staticmethod
    def keypad_text(pending: dict, note: str = "") -> str:
        length = pending.get("length") or 0
        digits = pending.get("digits", "")
        shown = " ".join("●" for _ in digits)
        if length > len(digits):
            shown = (shown + " " + " ".join("_" for _ in range(length - len(digits)))).strip()
        text = (
            f"🔐 Код входа отправлен {pending.get('where', 'в Telegram')}.\n"
            "Наберите его <b>кнопками ниже</b>. Не пишите код сообщением — "
            "Telegram сразу его отменит.\n\n"
            f"Код: <code>{shown or '…'}</code>"
        )
        return f"{note}\n\n{text}" if note else text

    @staticmethod
    def keypad_buttons():
        def key(label, data):
            return Button.inline(label, data.encode())
        return [
            [key("1", "kp:1"), key("2", "kp:2"), key("3", "kp:3")],
            [key("4", "kp:4"), key("5", "kp:5"), key("6", "kp:6")],
            [key("7", "kp:7"), key("8", "kp:8"), key("9", "kp:9")],
            [key("⌫", "kp:del"), key("0", "kp:0"), key("✅ Готово", "kp:ok")],
            [key("🔁 Новый код", "login:resend"), key("✖ Отмена", "login:cancel")],
        ]

    async def _handle_login_phone(self, event, text: str) -> None:
        phone = normalize_phone(text)
        if not phone:
            await event.respond(
                "Не похоже на номер. Нажмите кнопку «📱 Отправить мой номер» "
                "или пришлите номер в формате <code>+79991234567</code>.",
                parse_mode="html",
            )
            return
        pending = self.pending_logins[event.sender_id]
        status = await event.respond("Запрашиваю код входа…", buttons=Button.clear())
        client = pending.get("client") or create_client(
            "", API_ID, API_HASH, device_model="Поиск-бот (Railway)",
        )
        pending["client"] = client
        error_text = None
        sent = None
        try:
            if not client.is_connected():
                await client.connect()
            sent = await client.send_code_request(phone)
        except FloodWaitError as error:
            error_text = f"Telegram просит подождать {error.seconds} с перед новой попыткой."
        except (PhoneNumberInvalidError, PhoneNumberBannedError):
            error_text = "Telegram не принял этот номер. Проверьте его и нажмите «Подключить аккаунт» ещё раз."
        except Exception as error:
            logger.exception("Ошибка отправки кода")
            error_text = f"Не удалось запросить код ({type(error).__name__}). Попробуйте ещё раз."
        if sent is not None and isinstance(sent.type, SentCodeTypeSetUpEmailRequired):
            error_text = (
                "Telegram требует сначала привязать почту для входа: "
                "Настройки → Конфиденциальность → Почта для входа. Потом попробуйте снова."
            )
        try:
            await status.delete()
        except Exception:
            pass
        if error_text:
            await self.drop_login(event.sender_id)
            await event.respond(error_text, buttons=[[ADD_BUTTON]])
            return
        pending.update({
            "step": "code", "phone": phone, "phone_code_hash": sent.phone_code_hash,
            "digits": "", "length": getattr(sent.type, "length", 0) or 0,
            "where": code_destination(sent.type), "started": time.monotonic(),
        })
        await event.respond(
            self.keypad_text(pending), parse_mode="html", buttons=self.keypad_buttons(),
        )

    async def on_callback(self, event: events.CallbackQuery.Event) -> None:
        if not self.is_admin(event):
            await event.answer("Доступ не выдан.", alert=True)
            return
        data = event.data.decode(errors="ignore")
        if data == "login:start":
            await event.answer()
            await self.begin_login(event)
        elif data == "acc:list":
            await event.answer()
            await self.show_accounts(event)
        elif data == "help":
            await event.answer()
            await event.respond(HELP_TEXT, parse_mode="html")
        elif data == "mon:menu":
            await event.answer()
            await self.show_monitor(event)
        elif data in ("mon:addchats", "mon:addwords"):
            await event.answer()
            await self.ask_input(event, "chats" if data == "mon:addchats" else "words")
        elif data == "mon:chats":
            await event.answer()
            await self.show_chats(event)
        elif data == "mon:words":
            await event.answer()
            await self.show_words(event)
        elif data.startswith(("w:", "c:", "s:")):
            await self.on_delete_button(event, data)
        elif data == "mon:addsub":
            await event.answer()
            await self.ask_input(event, "sub")
        elif data.startswith(("sub:add:", "sub:no:")):
            await self.on_newcomer_button(event, data)
        elif data.startswith("acc:del:"):
            await self.delete_account_from_button(event, int(data.split(":")[2]))
        elif data == "login:cancel":
            await event.answer()
            await self.drop_login(event.sender_id)
            await event.edit("Подключение отменено.", buttons=None)
        elif data == "login:resend":
            await self.resend_code(event)
        elif data.startswith("kp:"):
            await self.on_keypad(event, data[3:])
        else:
            await event.answer()

    async def on_keypad(self, event, key: str) -> None:
        pending = self.pending_logins.get(event.sender_id)
        if not pending or pending.get("step") != "code":
            await event.answer("Подключение устарело. Начните заново.", alert=True)
            return
        digits = pending.get("digits", "")
        if key == "del":
            digits = digits[:-1]
        elif key.isdigit() and len(digits) < 10:
            digits += key
        pending["digits"] = digits
        length = pending.get("length") or 0
        if key == "ok" or (length and len(digits) >= length):
            if not digits:
                await event.answer("Сначала наберите код.")
                return
            await event.answer("Проверяю…")
            await self.submit_code(event, pending)
            return
        await event.answer()
        try:
            await event.edit(self.keypad_text(pending), parse_mode="html", buttons=self.keypad_buttons())
        except RPCError:
            pass

    async def resend_code(self, event) -> None:
        pending = self.pending_logins.get(event.sender_id)
        if not pending or not pending.get("phone"):
            await event.answer("Подключение устарело. Начните заново.", alert=True)
            return
        try:
            sent = await pending["client"].send_code_request(pending["phone"])
        except FloodWaitError as error:
            await event.answer(f"Подождите {error.seconds} с.", alert=True)
            return
        except Exception as error:
            logger.exception("Ошибка повторной отправки кода")
            await event.answer(f"Не удалось: {type(error).__name__}", alert=True)
            return
        pending.update({
            "step": "code", "phone_code_hash": sent.phone_code_hash, "digits": "",
            "length": getattr(sent.type, "length", 0) or 0,
            "where": code_destination(sent.type), "started": time.monotonic(),
        })
        await event.answer("Новый код отправлен.")
        await event.edit(
            self.keypad_text(pending, "Отправил новый код."),
            parse_mode="html", buttons=self.keypad_buttons(),
        )

    async def submit_code(self, event, pending: dict) -> None:
        client = pending["client"]
        try:
            await event.edit("Проверяю код…", buttons=None)
        except RPCError:
            pass
        try:
            await client.sign_in(
                pending["phone"], pending["digits"],
                phone_code_hash=pending["phone_code_hash"],
            )
        except SessionPasswordNeededError:
            pending["step"] = "password"
            await event.edit(
                "🔑 У аккаунта включён облачный пароль (двухэтапная защита).\n"
                "Пришлите его сообщением — я сразу удалю его из чата.",
                buttons=[[Button.inline("✖ Отмена", b"login:cancel")]],
            )
            return
        except PhoneCodeInvalidError:
            pending["digits"] = ""
            await event.edit(
                self.keypad_text(pending, "❌ Код неверный, наберите ещё раз."),
                parse_mode="html", buttons=self.keypad_buttons(),
            )
            return
        except PhoneCodeExpiredError:
            pending["digits"] = ""
            await event.edit(
                self.keypad_text(pending, "⌛ Код устарел. Нажмите «Новый код»."),
                parse_mode="html", buttons=self.keypad_buttons(),
            )
            return
        except FloodWaitError as error:
            await self.drop_login(event.sender_id)
            await event.edit(f"Слишком много попыток. Повторите через {error.seconds} с.", buttons=None)
            return
        except Exception as error:
            logger.exception("Ошибка ввода кода")
            await self.drop_login(event.sender_id)
            await event.edit(
                f"Не удалось войти ({type(error).__name__}). Попробуйте снова.",
                buttons=[[ADD_BUTTON]],
            )
            return
        await self._finish_add_account(event, client)

    async def _handle_login_password(self, event, text: str) -> None:
        pending = self.pending_logins.get(event.sender_id)
        if not pending:
            return
        try:
            await event.delete()
        except Exception:
            logger.warning("Не удалось удалить сообщение с паролем")
        try:
            await pending["client"].sign_in(password=text)
        except PasswordHashInvalidError:
            await event.respond(
                "❌ Пароль неверный. Пришлите ещё раз или нажмите «Отмена».",
                buttons=[[Button.inline("✖ Отмена", b"login:cancel")]],
            )
            return
        except FloodWaitError as error:
            await self.drop_login(event.sender_id)
            await event.respond(f"Слишком много попыток. Повторите через {error.seconds} с.")
            return
        except Exception as error:
            logger.exception("Ошибка ввода пароля")
            await self.drop_login(event.sender_id)
            await event.respond(
                f"Не удалось войти ({type(error).__name__}). Попробуйте снова.",
                buttons=[[ADD_BUTTON]],
            )
            return
        await self._finish_add_account(event, pending["client"])

    async def _finish_add_account(self, event, client: TelegramClient) -> None:
        self.pending_logins.pop(event.sender_id, None)
        try:
            me = await client.get_me()
        except Exception as error:
            logger.exception("Ошибка получения аккаунта")
            await safe_disconnect(client)
            await event.respond(f"Не удалось завершить вход ({type(error).__name__}).", buttons=[[ADD_BUTTON]])
            return
        old = self.clients.pop(me.id, None)
        if old is not None and old is not client:
            await safe_disconnect(old)
        if self.env_account_id == me.id:
            self.env_account_id = None
        saved = True
        try:
            self.storage.upsert_account({
                "id": me.id, "username": me.username or "", "name": fmt_user(me),
                "session": client.session.save(),
            })
        except OSError:
            logger.exception("Не удалось сохранить аккаунт")
            saved = False
        self.attach(client, me)
        self.monitor.rediscover()
        logger.info("Аккаунт подключён через бота: %s (сохранён: %s)", fmt_user(me), saved)
        text = (
            f"✅ Аккаунт <b>{html_escape(fmt_user(me))}</b> подключён.\n\n"
            "Теперь просто пришлите <code>@ник</code>, ID или телефон — я найду сообщения."
        )
        if not saved or not self.storage.persistent:
            text += "\n\n⚠️ Хранилище не подключено: после перезапуска аккаунт придётся подключить снова."
        await event.respond(text, parse_mode="html", buttons=Button.clear())

    # ----------------------------------------------------- список аккаунтов
    def account_rows(self) -> list[tuple[int, str]]:
        return [(account_id, self.names.get(account_id, str(account_id))) for account_id in self.clients]

    async def show_accounts(self, event) -> None:
        rows = self.account_rows()
        if not rows:
            await event.respond("Аккаунтов пока нет.", buttons=[[ADD_BUTTON]])
            return
        lines = []
        buttons = []
        for index, (account_id, name) in enumerate(rows, 1):
            state = "на связи" if self.clients[account_id].is_connected() else "переподключается"
            line = f"{index}. {html_escape(name)} (ID: <code>{account_id}</code>) — {state}"
            if account_id == self.env_account_id:
                line += ", из USER_SESSION_STRING"
            else:
                buttons.append([Button.inline(f"🗑 Отключить {name}", f"acc:del:{account_id}".encode())])
            lines.append(line)
        buttons.append([ADD_BUTTON])
        await event.respond(
            "👥 <b>Подключённые аккаунты:</b>\n" + "\n".join(lines),
            parse_mode="html", buttons=buttons,
        )

    async def cmd_accounts(self, event: events.NewMessage.Event) -> None:
        if not self.is_admin(event):
            await self.deny(event)
            return
        await self.show_accounts(event)

    async def remove_account(self, account_id: int) -> Optional[str]:
        """Отключает аккаунт и завершает его сессию. Возвращает текст ошибки или None."""
        if account_id == self.env_account_id:
            return "Этот аккаунт задан переменной USER_SESSION_STRING в Railway — уберите её там."
        if account_id not in self.clients:
            return "Такого аккаунта нет."
        await self.forget_account(account_id, log_out=True)
        self.monitor.rediscover()
        return None

    async def delete_account_from_button(self, event, account_id: int) -> None:
        name = self.names.get(account_id, str(account_id))
        error = await self.remove_account(account_id)
        await event.answer(error or "Аккаунт отключён.", alert=bool(error))
        if not error:
            await event.respond(f"Аккаунт <b>{html_escape(name)}</b> отключён.", parse_mode="html")

    async def cmd_delaccount(self, event: events.NewMessage.Event) -> None:
        if not self.is_admin(event):
            await self.deny(event)
            return
        parts = (event.message.text or "").split(maxsplit=1)
        rows = self.account_rows()
        try:
            index = int(parts[1].strip()) - 1 if len(parts) > 1 else -1
            if index < 0 or index >= len(rows):
                raise ValueError
        except ValueError:
            await event.respond(
                "Напишите номер аккаунта из списка <code>/accounts</code>: <code>/delaccount 1</code>",
                parse_mode="html",
            )
            return
        account_id, name = rows[index]
        error = await self.remove_account(account_id)
        await event.respond(error or f"Аккаунт <b>{html_escape(name)}</b> отключён.", parse_mode="html")

    async def on_group_message(self, event: events.NewMessage.Event) -> None:
        """Мгновенные сообщения из чатов, где состоит подключённый аккаунт."""
        if event.out or event.is_private or not self.watch_words:
            return
        if not MONITOR_POSTS and getattr(event, "is_channel", False) and not getattr(event, "is_group", False):
            return  # пост канала, а не комментарий
        chat_id = getattr(event, "chat_id", None)
        if chat_id is None:
            return
        base = self.monitor.ids
        if base and chat_id not in base:
            return
        if not self.match_words(event.message.message or ""):
            return
        try:
            chat = await event.get_chat()
            await self.alert_message(chat, event.message, chat_id=chat_id)
        except Exception:
            logger.exception("Ошибка мониторинга сообщения")

    @staticmethod
    def is_post(chat, message) -> bool:
        """Пост канала или его автоматическая копия в группе обсуждения."""
        broadcast = isinstance(chat, Channel) and bool(getattr(chat, "broadcast", False))
        return broadcast or ChatMonitor.is_channel_copy(message)

    @staticmethod
    def highlight(text: str, term: str) -> str:
        """Экранирует текст и выделяет жирным найденное слово правила."""
        regex = DeepSearchBot.term_regex(html_escape(term))
        return re.sub("(" + regex + ")", r"<b>\1</b>", html_escape(text), flags=re.IGNORECASE)

    async def alert_message(
        self, chat, message, chat_id: Optional[int] = None,
        link: Optional[str] = None, title: Optional[str] = None,
    ) -> bool:
        """Присылает админу сообщение со словом из списка. True — уведомление отправлено."""
        text = (getattr(message, "message", None) or "").strip()
        if not text or not self.watch_words:
            return False
        if not MONITOR_POSTS and self.is_post(chat, message):
            return False
        entries = list(self.matching_entries(text))
        if not entries:
            return False
        chat_id = chat_id if chat_id is not None else utils.get_peer_id(chat)
        alert_key = (chat_id, message.id)
        now = time.monotonic()
        if self.recent_alerts.get(alert_key, 0) > now - 600:
            return False
        self.recent_alerts[alert_key] = now
        if len(self.recent_alerts) > 2000:
            self.recent_alerts = {k: v for k, v in self.recent_alerts.items() if now - v < 600}
        matched, note = await self.confirm_sense(entries, text)
        if not matched:
            return False
        try:
            sender = await message.get_sender()
        except Exception:
            sender = None
        sender_id = getattr(message, "sender_id", None)
        chat_name = title or getattr(chat, "title", None) or (fmt_user(chat) if chat else "неизвестно")
        sender_name = fmt_user(sender) if sender else str(sender_id or "—")
        if link is None and isinstance(chat, Channel):
            link = message_link(chat, message)
        short = text[:600] + ("…" if len(text) > 600 else "")
        alert = (
            f"⚠️ <b>Слово из списка:</b> <code>{html_escape(matched)}</code>\n"
            f"💬 <b>Чат:</b> {html_escape(chat_name)}\n"
            f"👤 <b>Автор:</b> {html_escape(sender_name)}"
            + (f" (ID: <code>{sender_id}</code>)" if sender_id else "") + "\n"
            f"🕐 <b>Время:</b> <code>{message.date.strftime('%d.%m.%Y %H:%M')}</code>\n\n"
            f"{self.highlight(short, self.parse_rule(matched)[0])}"
        )
        if note:
            alert += f"\n\n<i>{html_escape(note)}</i>"
        if link:
            alert += f'\n\n<a href="{html_escape(link, quote=True)}">→ Перейти к сообщению</a>'
        await self.send_alert(alert)
        return True

    # ------------------------------------------------------------ оформление
    def needs_export(self, result: dict) -> bool:
        chats = result.get("chats", [])
        return (
            len(chats) > 15
            or any(chat["count"] > SHOWN_PER_CHAT for chat in chats)
            or len(result.get("mentions", [])) > 10
        )

    def export_html(self, title: str, result: dict) -> bytes:
        rows = [
            "<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">",
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">",
            f"<title>{html_escape(title)}</title><style>",
            "body{font:16px/1.45 system-ui,sans-serif;margin:16px;max-width:860px}",
            "h2{font-size:18px;margin-top:28px}li{margin:6px 0}time{color:#777;font-size:14px}",
            "</style></head><body>",
            f"<h1>{html_escape(title)}</h1>",
            f"<p>Всего сообщений: {result.get('total_messages', 0)}, "
            f"чатов: {len(result.get('chats', []))}.</p>",
        ]
        for chat in result.get("chats", []):
            rows.append(f"<h2>{html_escape(chat['name'])} — {chat['count']}</h2><ol>")
            for message in chat["messages"]:
                date = message["date"].strftime("%d.%m.%Y %H:%M")
                text = html_escape(message["text"]).replace("\n", "<br>")
                who = f"<b>{html_escape(message['user'])}</b> " if message.get("user") else ""
                link = (
                    f' <a href="{html_escape(message["link"], quote=True)}">перейти</a>'
                    if message.get("link") else ""
                )
                rows.append(f"<li><time>{date}</time> {who}{text}{link}</li>")
            rows.append("</ol>")
        mentions = result.get("mentions", [])
        if mentions:
            rows.append(f"<h2>Упоминания — не сообщения автора ({len(mentions)})</h2><ol>")
            for item in mentions:
                link = (
                    f' <a href="{html_escape(item["link"], quote=True)}">перейти</a>'
                    if item.get("link") else ""
                )
                rows.append(
                    f"<li><b>{html_escape(item['chat'])}</b>: "
                    f"{html_escape(item['text']).replace(chr(10), '<br>')}{link}</li>"
                )
            rows.append("</ol>")
        rows.append("</body></html>")
        return "\n".join(rows).encode("utf-8")

    async def send_export(self, event, result: dict, title: str, name: str) -> None:
        """Если отчёт в чате урезан, присылает полный список сообщений HTML-файлом."""
        if not self.needs_export(result):
            return
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_")[:40] or "poisk"
        try:
            file = BytesIO(self.export_html(title, result))
            file.name = f"poisk_{safe}.html"
            await event.respond(
                f"📄 Все найденные сообщения ({result.get('total_messages', 0)}) — в файле. "
                "Откройте его, ссылки «перейти» ведут к сообщениям.",
                file=file, force_document=True,
            )
        except Exception:
            logger.exception("Не удалось отправить файл с результатами")

    def format_results(self, result: dict, per_chat: int = 100) -> list[str]:
        user = result["user"]
        header = (
            f"🔍 <b>Результаты глубокого поиска для {html_escape(fmt_user(user))}</b>\n"
            f"👤 User ID: <code>{user.id}</code>\n\n"
            f"📊 <b>Статистика:</b>\n"
            f"• Всего сообщений: <b>{result['total_messages']}</b>\n"
            f"• Всего чатов: <b>{len(result['chats'])}</b>\n"
            f"• Публичных: <b>{len(result['public'])}</b>\n"
            f"• Приватных: <b>{len(result['private'])}</b>\n"
            f"• Найдено источников вне подписок: <b>{result['external_found']}</b>\n"
            f"• Проверено групп: <b>{result['checked']}</b>\n"
            f"• Из них вне подписок: <b>{result['external_checked']}</b>\n"
            f"• Вне подписок с сообщениями автора: <b>{len(result['discovered'])}</b>\n"
            f"• Упоминаний отдельно: <b>{len(result['mentions'])}</b>\n\n"
        )
        blocks = []
        if result["notes"]:
            blocks.append("<b>Ограничения поиска:</b>\n" + "\n".join(
                "• " + html_escape(note) for note in result["notes"]
            ) + "\n\n")
        if not result["chats"]:
            blocks.append("Сообщения с подтверждённым авторством в проверенных источниках не найдены.\n\n")
        sections = [
            ("🔓 <b>ПУБЛИЧНЫЕ ГРУППЫ/КАНАЛЫ:</b>", result["public"]),
            ("🔒 <b>ПРИВАТНЫЕ ГРУППЫ:</b>", result["private"]),
        ]
        for title, chats in sections:
            if not chats:
                continue
            blocks.append(title + "\n")
            for chat in chats[:15]:
                badge = "🆕 " if chat["source"] != "dialogs" else ""
                lines = [
                    f"{badge}<b>{html_escape(chat['name'])}</b>",
                    f"📝 Сообщений: {chat['count']}",
                ]
                for message in chat["messages"][:per_chat]:
                    date = message["date"].strftime("%d.%m.%Y %H:%M")
                    text = html_escape(message["text"][:70])
                    if len(message["text"]) > 70:
                        text += "…"
                    lines.append(f"• <code>{date}</code> {text}")
                    if message["link"]:
                        lines.append(f'  <a href="{message["link"]}">→ Перейти</a>')
                if chat["count"] > per_chat:
                    lines.append(f"… +{chat['count'] - per_chat} ещё — полный список в файле ниже")
                blocks.append("\n".join(lines) + "\n\n")
            if len(chats) > 15:
                blocks.append(f"Ещё {len(chats) - 15} групп с результатами не показаны в кратком отчёте.\n\n")

        if result["mentions"]:
            blocks.append("<b>Упоминания — не сообщения этого автора:</b>\n\n")
            for item in result["mentions"][:10]:
                text = html_escape(item["text"][:180])
                block = f"<b>{html_escape(item['chat'])}</b>\n{text}\n"
                if item["link"]:
                    block += f'<a href="{html_escape(item["link"], quote=True)}">Открыть</a>\n'
                blocks.append(block + "\n")
            if len(result["mentions"]) > 10:
                blocks.append(f"Ещё упоминаний: {len(result['mentions']) - 10}.\n")

        return self.split(header, blocks)

    def format_phrase_results(self, result: dict, per_chat: int = 100) -> list[str]:
        phrase = html_escape(result["phrase"])
        header = (
            f"🔍 <b>Результаты поиска по фразе:</b> <code>{phrase}</code>\n\n"
            f"📊 <b>Статистика:</b>\n"
            f"• Найдено сообщений: <b>{result['total_messages']}</b>\n"
            f"• Чатов с результатами: <b>{len(result['chats'])}</b>\n"
            f"• Проверено групп: <b>{result['checked']}</b>\n"
            f"• Пропущено/недоступно: <b>{result['skipped']}</b>\n\n"
        )
        blocks = []
        if result["notes"]:
            blocks.append("<b>Ограничения поиска:</b>\n" + "\n".join(
                "• " + html_escape(note) for note in result["notes"]
            ) + "\n\n")
        if not result["chats"]:
            blocks.append("Сообщения с такой фразой в открытых источниках не найдены.\n\n")
        else:
            blocks.append("🔓 <b>ОТКРЫТЫЕ ГРУППЫ/КАНАЛЫ:</b>\n")
            for chat in result["chats"][:15]:
                lines = [
                    f"<b>{html_escape(chat['name'])}</b>",
                    f"📝 Сообщений: {chat['count']} ({chat['source']})",
                ]
                for message in chat["messages"][:per_chat]:
                    date = message["date"].strftime("%d.%m.%Y %H:%M")
                    text = html_escape(message["text"][:70])
                    if len(message["text"]) > 70:
                        text += "…"
                    lines.append(f"• <code>{date}</code> {text}")
                    if message["link"]:
                        lines.append(f'  <a href="{message["link"]}">→ Перейти</a>')
                if chat["count"] > per_chat:
                    lines.append(f"… +{chat['count'] - per_chat} ещё — полный список в файле ниже")
                blocks.append("\n".join(lines) + "\n\n")
            if len(result["chats"]) > 15:
                blocks.append(f"Ещё {len(result['chats']) - 15} групп с результатами не показаны.\n\n")

        return self.split(header, blocks)

    def format_bulk_results(self, result: dict, per_chat: int = 100) -> list[str]:
        header = (
            f"🔍 <b>Результаты массового поиска</b>\n\n"
            f"📊 <b>Статистика:</b>\n"
            f"• Загружено значений: <b>{result.get('total_queries', 0)}</b>\n"
            f"• Распознано пользователей: <b>{result['resolved']}</b>\n"
            f"• Пользователей с сообщениями: <b>{result['found_users']}</b>\n"
            f"• Найдено сообщений: <b>{result['total_messages']}</b>\n"
            f"• Проверено групп: <b>{result['checked']}</b>\n"
            f"• Пропущено/недоступно: <b>{result['skipped']}</b>\n\n"
        )
        blocks = []
        if result["notes"]:
            blocks.append("<b>Ограничения поиска:</b>\n" + "\n".join(
                "• " + html_escape(note) for note in result["notes"]
            ) + "\n\n")
        if not result["chats"]:
            blocks.append("Сообщения в ваших группах не найдены.\n\n")
        else:
            blocks.append("💬 <b>ГРУППЫ/КАНАЛЫ С КОММЕНТАРИЯМИ:</b>\n")
            for chat in result["chats"][:15]:
                lines = [
                    f"<b>{html_escape(chat['name'])}</b>",
                    f"📝 Сообщений: {chat['count']}",
                ]
                for message in chat["messages"][:per_chat]:
                    date = message["date"].strftime("%d.%m.%Y %H:%M")
                    text = html_escape(message["text"][:70])
                    if len(message["text"]) > 70:
                        text += "…"
                    lines.append(
                        f"• <code>{date}</code> <b>{html_escape(message['user'])}</b>: {text}"
                    )
                    if message["link"]:
                        lines.append(f'  <a href="{message["link"]}">→ Перейти</a>')
                if chat["count"] > per_chat:
                    lines.append(f"… +{chat['count'] - per_chat} ещё — полный список в файле ниже")
                blocks.append("\n".join(lines) + "\n\n")
            if len(result["chats"]) > 15:
                blocks.append(f"Ещё {len(result['chats']) - 15} групп с результатами не показаны.\n\n")

        return self.split(header, blocks)

    @staticmethod
    def split(header: str, blocks: list[str], limit: int = 3600) -> list[str]:
        parts = []
        current = header

        def flush():
            nonlocal current
            if current.strip():
                parts.append(current)
                current = ""

        for block in blocks:
            if len(block) <= limit:
                if len(current) + len(block) > limit:
                    flush()
                current += block
                continue

            flush()
            for line in block.splitlines(keepends=True):
                if len(line) > limit:
                    flush()
                    for i in range(0, len(line), limit):
                        parts.append(line[i:i + limit])
                    continue
                if current.strip() and len(current) + len(line) > limit:
                    flush()
                current += line

        flush()
        return parts

    async def deep_phrase_search(self, phrase: str, status=None) -> dict:
        async def progress(text):
            if status:
                try:
                    await status.edit(text, parse_mode=None)
                except RPCError:
                    pass

        results = await self.run_on_clients(
            lambda client: PhraseSearchRunner(
                client, phrase, max_chats=MAX_CHATS, per_chat=MAX_PER_CHAT,
                progress=progress,
            ),
            progress,
        )
        merged = self.merge_chat_results(results)
        merged["phrase"] = phrase
        self.next_search_at = time.monotonic() + merged.get("retry_after", 0)
        return merged

    # -------------------------------------------------------------- сценарий
    def failure_text(self, error: Exception) -> str:
        if isinstance(error, (ConnectionError, *AUTH_ERRORS)):
            asyncio.create_task(self.check_clients())
            return "Аккаунт потерял связь с Telegram — переподключаю. Повторите через минуту."
        return "Не удалось завершить поиск. Попробуйте позже."

    async def reply_cooldown(self, event) -> bool:
        """Пауза между поисками для всех, кроме админа. True — ответ уже отправлен."""
        if self.is_admin(event):
            return False
        left = self.search_cooldowns.get(event.sender_id, 0) - time.monotonic()
        if left <= 0:
            return False
        await event.respond(f"Следующий поиск можно через {int(left) + 1} с.")
        return True

    def start_cooldown(self, event) -> None:
        if self.is_admin(event) or PUBLIC_COOLDOWN_SECONDS <= 0:
            return
        now = time.monotonic()
        self.search_cooldowns = {k: v for k, v in self.search_cooldowns.items() if v > now}
        self.search_cooldowns[event.sender_id] = now + PUBLIC_COOLDOWN_SECONDS

    async def run_search(self, event: events.NewMessage.Event, query: str) -> None:
        if await self.reply_no_accounts(event):
            return
        if self.busy:
            await event.respond("⏳ Уже ищу, подождите.")
            return
        if await self.reply_cooldown(event):
            return

        remaining = self.next_search_at - time.monotonic()
        if remaining > 0:
            await event.respond(f"Telegram временно ограничил запросы. Повторите через {int(remaining) + 1} с.")
            return
        if len(query) > 200:
            await event.respond("Запрос слишком длинный. Отправьте ник, id или телефон.")
            return

        self.busy = True
        status = None
        try:
            status = await event.respond(
                f"🔍 <b>Запускаю глубокий поиск…</b>\n\n"
                f"Запрос: <code>{html_escape(query)}</code>",
                parse_mode="html",
            )

            link = parse_message_link(query)
            if link:
                user = await asyncio.wait_for(self.user_from_link(link), timeout=45)
            else:
                user = await asyncio.wait_for(self.resolve_user(query), timeout=30)
            if not user:
                await status.edit(self.not_found_text(query), parse_mode="html")
                return

            await status.edit(
                f"✅ <b>Пользователь найден:</b> {html_escape(fmt_user(user))}\n"
                f"👤 ID: <code>{user.id}</code>\n\n"
                "Сканирую чаты… ⏳",
                parse_mode="html",
            )

            result = await self.deep_search(user, status, hints=[link] if link else [])
            parts = self.format_results(result)

            try:
                await status.delete()
            except Exception:
                pass

            for index, part in enumerate(parts, 1):
                prefix = (
                    f"📄 <b>Часть {index}/{len(parts)}</b>\n\n"
                    if len(parts) > 1
                    else ""
                )
                await event.respond(prefix + part, parse_mode="html")
                await asyncio.sleep(0.4)

            await self.send_export(event, result, f"Сообщения {fmt_user(user)}", user.username or str(user.id))

            conclusion = "Поиск завершён с ограничениями." if result["notes"] else "Поиск завершён!"
            await event.respond(
                f"<b>{conclusion}</b>\n\n"
                f"Найдено <b>{result['total_messages']}</b> сообщений "
                f"в <b>{len(result['chats'])}</b> чатах.",
                parse_mode="html",
            )
        except FloodWaitError as error:
            self.next_search_at = time.monotonic() + error.seconds
            await event.respond(f"Telegram временно ограничил запросы. Повторите через {error.seconds} с.")
        except Exception as error:
            logger.exception("Ошибка поиска")
            text = self.failure_text(error)
            try:
                if status:
                    await status.edit(text, parse_mode="html")
                else:
                    await event.respond(text, parse_mode="html")
            except Exception:
                pass
        finally:
            self.busy = False
            self.start_cooldown(event)

    async def run_phrase_search(self, event: events.NewMessage.Event, phrase: str) -> None:
        if await self.reply_no_accounts(event):
            return
        if self.busy:
            await event.respond("⏳ Уже ищу, подождите.")
            return
        if await self.reply_cooldown(event):
            return

        remaining = self.next_search_at - time.monotonic()
        if remaining > 0:
            await event.respond(
                f"Telegram временно ограничил запросы. Повторите через {int(remaining) + 1} с."
            )
            return
        if len(phrase) > 200:
            await event.respond("Фраза слишком длинная. Максимум 200 символов.")
            return

        self.busy = True
        status = None
        try:
            status = await event.respond(
                f"🔍 <b>Ищу по фразе:</b> <code>{html_escape(phrase)}</code>\n\n"
                "Сканирую открытые группы… ⏳",
                parse_mode="html",
            )

            result = await self.deep_phrase_search(phrase, status)
            parts = self.format_phrase_results(result)

            try:
                await status.delete()
            except Exception:
                pass

            for index, part in enumerate(parts, 1):
                prefix = (
                    f"📄 <b>Часть {index}/{len(parts)}</b>\n\n"
                    if len(parts) > 1
                    else ""
                )
                await event.respond(prefix + part, parse_mode="html")
                await asyncio.sleep(0.4)

            await self.send_export(event, result, f"Фраза: {phrase}", "phrase")

            conclusion = "Поиск завершён с ограничениями." if result["notes"] else "Поиск завершён!"
            await event.respond(
                f"<b>{conclusion}</b>\n\n"
                f"Найдено <b>{result['total_messages']}</b> сообщений "
                f"в <b>{len(result['chats'])}</b> чатах.",
                parse_mode="html",
            )
        except FloodWaitError as error:
            self.next_search_at = time.monotonic() + error.seconds
            await event.respond(f"Telegram временно ограничил запросы. Повторите через {error.seconds} с.")
        except Exception as error:
            logger.exception("Ошибка поиска по фразе")
            text = self.failure_text(error)
            try:
                if status:
                    await status.edit(text, parse_mode="html")
                else:
                    await event.respond(text, parse_mode="html")
            except Exception:
                pass
        finally:
            self.busy = False
            self.start_cooldown(event)


async def main() -> None:
    bot = DeepSearchBot()
    try:
        await bot.start()
    except KeyboardInterrupt:
        logger.info("Остановлено")
    except Exception:
        logger.exception("Критическая ошибка — процесс завершается, Railway перезапустит его")
        raise


if __name__ == "__main__":
    asyncio.run(main())
