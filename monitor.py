"""База чатов для мониторинга слов.

Чаты добавляются ссылками. Сообщения из чатов, где подключённый аккаунт состоит,
приходят мгновенно через обновления Telegram (bot.on_group_message). Открытые чаты,
где аккаунт не состоит, бот опрашивает раз в POLL_SECONDS, не вступая в них.
"""

import asyncio
import logging
import os
import re
import time

from telethon import functions, types, utils
from telethon.errors import FloodWaitError, RPCError

logger = logging.getLogger(__name__)

POLL_SECONDS = int(os.getenv("MONITOR_POLL_SECONDS", "60"))
POLL_GAP = 1.0
POLL_BATCH = 200
MAX_CHATS = int(os.getenv("MONITOR_MAX_CHATS", "500"))
FLOOD_SLEEP_MAX = 60

LINK = re.compile(r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(.+)$", re.I)
USERNAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")


def parse_chat_refs(text: str) -> list[tuple[str, object]]:
    """Ссылки на чаты из текста: ("username", имя), ("invite", хеш) или ("id", число)."""
    refs, seen = [], set()
    for token in re.split(r"[\s,;]+", text or ""):
        token = token.strip().strip("<>()[]\"'")
        if not token:
            continue
        ref = None
        match = LINK.match(token)
        if match:
            parts = match.group(1).split("?")[0].strip("/").split("/")
            head = parts[0]
            if head.startswith("+") and len(head) > 1:
                ref = ("invite", head[1:])
            elif head.lower() == "joinchat" and len(parts) > 1:
                ref = ("invite", parts[1])
            elif head.lower() == "c" and len(parts) > 1 and parts[1].isdigit():
                ref = ("id", int("-100" + parts[1]))
            elif head.lower() == "s" and len(parts) > 1 and USERNAME.match(parts[1]):
                ref = ("username", parts[1].lower())
            elif USERNAME.match(head):
                ref = ("username", head.lower())
        elif token.startswith("@") and USERNAME.match(token[1:]):
            ref = ("username", token[1:].lower())
        elif re.fullmatch(r"-?\d{5,20}", token):
            number = int(token)
            ref = ("id", number if number < 0 else int("-100" + token))
        elif USERNAME.match(token):
            ref = ("username", token.lower())
        if ref and ref not in seen:
            seen.add(ref)
            refs.append(ref)
    return refs


def ref_label(ref) -> str:
    kind, value = ref
    if kind == "username":
        return f"@{value}"
    if kind == "invite":
        return f"t.me/+{value}"
    return str(value)


class ChatMonitor:
    def __init__(self, storage, get_clients, on_message, is_busy=lambda: False):
        self.storage = storage
        self.get_clients = get_clients
        self.on_message = on_message
        self.is_busy = is_busy
        self.entities = {}
        self.realtime = set()
        self.failures = {}
        self.paused_until = 0

    @property
    def chats(self) -> list[dict]:
        return self.storage.monitor_chats

    @property
    def ids(self) -> set[int]:
        return {chat["id"] for chat in self.chats}

    def remember(self, client, entity) -> bool:
        """Запоминает чат для этого аккаунта. True — аккаунт в чате состоит."""
        key = (id(client), utils.get_peer_id(entity))
        self.entities[key] = entity
        member = not getattr(entity, "left", False)
        if member:
            self.realtime.add(key)
        else:
            self.realtime.discard(key)
        return member

    async def resolve(self, client, ref):
        kind, value = ref
        if kind == "invite":
            invite = await client(functions.messages.CheckChatInviteRequest(hash=value))
            if isinstance(invite, types.ChatInviteAlready):
                return invite.chat
            raise LookupError("закрытый чат, аккаунт в нём не состоит: вступите и пришлите ссылку снова")
        entity = await client.get_entity(value)
        if isinstance(entity, types.User):
            raise LookupError("это пользователь, а не чат")
        if isinstance(entity, (types.ChatForbidden, types.ChannelForbidden)):
            raise LookupError("нет доступа")
        return entity

    async def add(self, refs) -> tuple[list[str], list[str], list[tuple[str, str]]]:
        """Добавляет чаты в базу. Возвращает (добавлены, уже были, [(ссылка, причина)])."""
        clients = self.get_clients()
        chats = self.chats
        known = {chat["id"] for chat in chats}
        added, existing, failed = [], [], []
        stop_reason = None
        for ref in refs:
            label = ref_label(ref)
            if stop_reason:
                failed.append((label, stop_reason))
                continue
            if len(chats) >= MAX_CHATS:
                failed.append((label, f"в базе уже {MAX_CHATS} чатов"))
                continue
            entity, used, reason = None, None, "не найден"
            for client in clients:
                try:
                    entity, used = await self.resolve(client, ref), client
                    break
                except LookupError as error:
                    reason = str(error)
                    break
                except FloodWaitError as error:
                    if error.seconds <= FLOOD_SLEEP_MAX:
                        await asyncio.sleep(error.seconds + 1)
                        try:
                            entity, used = await self.resolve(client, ref), client
                            break
                        except (LookupError, RPCError, ValueError, TypeError) as retry_error:
                            reason = str(retry_error) if isinstance(retry_error, LookupError) else "не найден"
                            break
                    stop_reason = f"Telegram ограничил запросы на {error.seconds} с, добавьте позже"
                    reason = stop_reason
                    break
                except (RPCError, ValueError, TypeError):
                    continue
            if entity is None:
                failed.append((label, reason))
                continue
            chat_id = utils.get_peer_id(entity)
            title = getattr(entity, "title", None) or label
            if chat_id in known:
                existing.append(title)
                continue
            last_id = 0
            try:
                latest = await used.get_messages(entity, limit=1)
                if latest:
                    last_id = latest[0].id
            except (RPCError, ValueError, TypeError):
                pass
            chats.append({
                "id": chat_id, "title": title,
                "username": getattr(entity, "username", None), "last_id": last_id,
            })
            known.add(chat_id)
            added.append(title)
            self.remember(used, entity)
            await asyncio.sleep(0.3)
        if added:
            self.storage.set_monitor_chats(chats)
        return added, existing, failed

    def remove(self, index: int):
        chats = self.chats
        if not 0 <= index < len(chats):
            return None
        removed = chats.pop(index)
        self.storage.set_monitor_chats(chats)
        return removed

    def clear(self) -> int:
        count = len(self.chats)
        self.storage.set_monitor_chats([])
        return count

    async def poll_once(self) -> int:
        """Один обход чатов, где аккаунт не состоит. Возвращает число новых сообщений."""
        clients = self.get_clients()
        if not clients or self.is_busy() or time.monotonic() < self.paused_until:
            return 0
        last_ids, seen = {}, 0
        for index, item in enumerate(self.chats):
            if self.is_busy():
                break
            client = clients[index % len(clients)]
            key = (id(client), item["id"])
            if key in self.realtime:
                continue
            last_id = item.get("last_id", 0)
            try:
                entity = self.entities.get(key)
                if entity is None:
                    ref = ("username", item["username"]) if item.get("username") else ("id", item["id"])
                    entity = await self.resolve(client, ref)
                    if self.remember(client, entity):
                        continue
                    await asyncio.sleep(POLL_GAP)
                if last_id:
                    messages = await client.get_messages(
                        entity, min_id=last_id, reverse=True, limit=POLL_BATCH
                    )
                else:
                    messages = await client.get_messages(entity, limit=1)
            except FloodWaitError as error:
                if error.seconds > FLOOD_SLEEP_MAX:
                    self.paused_until = time.monotonic() + error.seconds
                    logger.warning("Мониторинг чатов: пауза %s с по лимиту Telegram", error.seconds)
                    break
                await asyncio.sleep(error.seconds + 1)
                continue
            except (LookupError, RPCError, ValueError, TypeError) as error:
                if self.failures.get(item["id"]) != type(error).__name__:
                    self.failures[item["id"]] = type(error).__name__
                    logger.info("Мониторинг чата %s: %s", item.get("title"), type(error).__name__)
                continue
            self.failures.pop(item["id"], None)
            fresh = sorted((m for m in messages if m.id > last_id), key=lambda m: m.id)
            if fresh:
                if last_id:
                    for message in fresh:
                        seen += 1
                        try:
                            await self.on_message(entity, message)
                        except Exception:
                            logger.exception("Ошибка обработки сообщения мониторинга")
                last_ids[item["id"]] = fresh[-1].id
            await asyncio.sleep(POLL_GAP)
        if last_ids:
            self.storage.set_monitor_last_ids(last_ids)
        return seen

    async def run(self) -> None:
        while True:
            started = time.monotonic()
            try:
                await self.poll_once()
            except Exception:
                logger.exception("Ошибка мониторинга чатов")
            await asyncio.sleep(max(5, POLL_SECONDS - (time.monotonic() - started)))
