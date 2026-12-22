import asyncio
import html
import logging
import os
import re
import time
from urllib.error import URLError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import Request, urlopen

from telethon import functions, types, utils
from telethon.errors import (
    ChannelPrivateError, ChatAdminRequiredError, FloodWaitError, RPCError,
)

logger = logging.getLogger(__name__)
# Флуд-лимиты Telegram (обычно 3–30 с) пережидаем и продолжаем поиск, если пауза не длиннее этого.
FLOOD_PAUSE_MAX = int(os.getenv("FLOOD_WAIT_MAX", "120"))
# Поиск без общего срока (по фразе, массовый) ждёт суммарно не больше 4 минут.
# Глубокий поиск ждёт, пока пауза помещается в его срок SEARCH_SECONDS.
FLOOD_PAUSE_TOTAL = 240
# Если один и тот же запрос упирается в лимит столько раз подряд — Telegram просит остановиться.
FLOOD_RETRIES = 5
# Закрытое обсуждение читаем через комментарии к последним постам канала.
COMMENT_POSTS = 20
COMMENTS_PER_POST = 500
# Сколько чатов проверяем одновременно: быстрее, но без лишних флуд-лимитов.
SCAN_WORKERS = 4
# Обсуждения ищем у всех каналов из подписок, а у найденных вне подписок — у первых N.
EXTERNAL_DISCUSSIONS = 40
SEARCH_SECONDS = int(os.getenv("SEARCH_SECONDS", "600"))
clock = time.monotonic
PUBLIC_PATH = re.compile(r"/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})(?:/([0-9]+))?/?")
RESERVED = {"joinchat", "share", "proxy", "socks", "addstickers", "addemoji", "invoice"}


def public_references(text):
    found = {}
    for token in re.findall(r"https?://[^\s<>\"')\]]+", html.unescape(text), re.IGNORECASE):
        try:
            url = urlsplit(token)
            if url.netloc.lower() in {"duckduckgo.com", "www.duckduckgo.com", "lite.duckduckgo.com", "html.duckduckgo.com"}:
                target = parse_qs(url.query).get("uddg", [""])[0]
                url = urlsplit(target)
            if url.scheme.lower() not in {"http", "https"} or url.netloc.lower() != "t.me":
                continue
            match = PUBLIC_PATH.fullmatch(url.path)
            if not match or match[1].lower() in RESERVED:
                continue
            key = (match[1].lower(), int(match[2]) if match[2] else None)
            found.setdefault(key, key)
        except ValueError:
            continue
    return list(found.values())


def indexed_references(username):
    query = quote(f'"@{username}" site:t.me', safe="")
    return _duckduckgo_references(query)


def indexed_references_query(query):
    return _duckduckgo_references(quote(query, safe=""))


def _duckduckgo_references(query):
    url = "https://r.jina.ai/https://lite.duckduckgo.com/lite/?q=" + query
    request = Request(url, headers={"User-Agent": "TelegramSearchBot/1.0"})
    with urlopen(request, timeout=20) as response:
        body = response.read(1_000_000).decode("utf-8", errors="replace")
    return public_references(body)[:40]


def message_link(entity, message):
    if not isinstance(entity, types.Channel):
        return None
    if entity.username:
        return f"https://t.me/{entity.username}/{message.id}"
    return f"https://t.me/c/{entity.id}/{message.id}"


def is_authored(message, user_id):
    return (
        isinstance(message.from_id, types.PeerUser)
        and message.from_id.user_id == user_id
        and message.fwd_from is None
    )


def is_mention(message, user):
    if any(
        isinstance(entity, types.MessageEntityMentionName) and entity.user_id == user.id
        for entity in (message.entities or [])
    ):
        return True
    return bool(user.username and re.search(
        rf"(?<!\w)@{re.escape(user.username)}(?!\w)",
        message.message or "", re.IGNORECASE,
    ))


def fmt_user(user):
    if getattr(user, "username", None):
        return f"@{user.username}"
    name = " ".join(part for part in (user.first_name, user.last_name) if part).strip()
    return name or str(user.id)


class BaseRunner:
    def __init__(self, client, progress=None):
        self.client = client
        self.progress = progress
        self.notes = []
        self.retry_after = 0
        self.last_progress = 0
        self.paused = 0
        self.elapsed = 0
        self.deadline = None
        self.pause_until = 0.0

    @staticmethod
    def minutes(seconds):
        return f"{max(seconds, 60) // 60} мин"

    def note(self, text):
        if text not in self.notes:
            self.notes.append(text)

    async def notify(self, text):
        if not self.progress or time.monotonic() - self.last_progress < 4:
            return
        self.last_progress = time.monotonic()
        await self.progress(text)

    async def pause(self, error):
        """Пережидает флуд-лимит. False — лимит не переждать, поиск надо остановить.

        Пауза общая для всех параллельных проверок: пока один поток ждёт, остальные
        не шлют запросы, а одновременные лимиты считаются по реальному времени, а не суммой.
        """
        seconds = max(int(error.seconds), 0)
        now = clock()
        end = now + seconds + 1
        added = max(0.0, end - max(now, self.pause_until))
        if seconds > FLOOD_PAUSE_MAX:
            reason = f"Telegram остановил запросы на {seconds} с. Показана уже найденная часть."
        elif self.deadline is not None and end > self.deadline:
            reason = (
                f"Telegram попросил подождать {seconds} с — это уже не помещается в "
                f"{self.minutes(SEARCH_SECONDS)} поиска. Показана уже найденная часть."
            )
        elif self.deadline is None and self.paused + added > FLOOD_PAUSE_TOTAL:
            reason = f"Telegram остановил запросы на {seconds} с. Показана уже найденная часть."
        else:
            reason = None
        if reason:
            self.retry_after = max(self.retry_after, seconds)
            self.note(reason)
            return False
        self.paused += added
        self.pause_until = max(self.pause_until, end)
        self.last_progress = 0
        await self.notify(f"Telegram попросил подождать {seconds} с — жду и продолжаю…")
        await asyncio.sleep(end - now)
        return True

    async def wait_pause(self):
        """Не шлёт запросы, пока идёт общая пауза из-за флуд-лимита."""
        wait = self.pause_until - clock()
        if wait > 0:
            await asyncio.sleep(wait)

    async def call(self, make, timeout):
        """Выполняет запрос, пережидая флуд-лимиты; непереждаемый пробрасывает."""
        attempts = 0
        while True:
            await self.wait_pause()
            try:
                return await asyncio.wait_for(make(), timeout=timeout)
            except FloodWaitError as error:
                attempts += 1
                if attempts > FLOOD_RETRIES:
                    self.retry_after = max(self.retry_after, int(error.seconds))
                    self.note("Telegram раз за разом ограничивает запросы. Показана уже найденная часть.")
                    raise
                if not await self.pause(error):
                    raise

    async def parallel(self, items, handle, workers=SCAN_WORKERS, deadline=None):
        """Обрабатывает items в несколько потоков. handle возвращает True, чтобы остановить всё."""
        queue = list(items)
        state = {"next": 0, "stop": False}

        async def worker():
            while not state["stop"] and state["next"] < len(queue):
                if deadline is not None and clock() > deadline:
                    self.note(f"Достигнут предел {self.minutes(SEARCH_SECONDS)}; показана уже найденная часть.")
                    state["stop"] = True
                    break
                index = state["next"]
                state["next"] += 1
                if await handle(index, queue[index]):
                    state["stop"] = True

        await asyncio.gather(*(worker() for _ in range(max(1, workers))))

    async def request(self, request, label):
        try:
            return await self.call(lambda: self.client(request), 25)
        except FloodWaitError:
            return None
        except (RPCError, asyncio.TimeoutError, ValueError) as error:
            logger.info("%s: %s", label, type(error).__name__)
            self.note(f"{label}: источник недоступен, охват неполный.")
            return None


class SearchRunner(BaseRunner):
    def __init__(self, client, user, max_chats=300, per_chat=300, progress=None):
        super().__init__(client, progress)
        self.user = user
        self.max_chats = max_chats
        self.per_chat = per_chat
        self.chats = {}
        self.joined = set()
        self.mentions = {}
        self.checked = 0
        self.external_checked = 0
        self.skipped = 0
        self.closed = []

    def add_chat(self, entity, source, known=False, followed=False):
        if not isinstance(entity, (types.Channel, types.Chat)):
            return None
        key = utils.get_peer_id(entity)
        if known and not getattr(entity, "left", False):
            self.joined.add(key)
        is_joined = key in self.joined
        if key in self.chats:
            if followed:
                self.chats[key]["followed"] = True
            return self.chats[key]
        if is_joined:
            if len(self.joined) > self.max_chats:
                self.note("Достигнут предел ваших групп.")
                return None
        else:
            external_count = len(self.chats) - len(self.joined)
            if external_count >= self.max_chats:
                self.note("Достигнут предел найденных источников вне подписок.")
                return None
        if len(self.chats) >= self.max_chats * 2:
            self.note("Достигнут общий предел источников.")
            return None
        public = isinstance(entity, types.Channel) and bool(entity.username)
        # Закрытое обсуждение канала, на который аккаунт подписан, тоже пробуем.
        if not public and not is_joined and not followed:
            return None
        chat = {
            "entity": entity, "name": entity.title, "public": public,
            "source": source, "messages": {}, "limited": False,
            "followed": followed,
        }
        self.chats[key] = chat
        return chat

    def priority(self, key, chat):
        """Сначала свои группы и обсуждения каналов из подписок, потом внешние, каналы в конце."""
        entity = chat["entity"]
        broadcast = isinstance(entity, types.Channel) and bool(entity.broadcast)
        if chat["source"] == "profile":
            return 1
        if key in self.joined:
            return 3 if broadcast else 0
        if chat.get("followed"):
            return 0
        if broadcast or chat["source"] == "recommendations":
            return 4
        if chat["source"] in ("public_posts", "web"):
            return 1
        return 2

    def remember(self, chat, message):
        if not isinstance(message, types.Message):
            return
        key = (utils.get_peer_id(chat["entity"]), message.id)
        item = {
            "id": message.id, "date": message.date,
            "text": message.message or "[медиа/стикер/файл]",
            "link": message_link(chat["entity"], message), "chat": chat["name"],
        }
        if is_authored(message, self.user.id):
            if len(chat["messages"]) < self.per_chat or message.id in chat["messages"]:
                chat["messages"][message.id] = item
            else:
                chat["limited"] = True
            self.mentions.pop(key, None)
        elif is_mention(message, self.user):
            self.mentions[key] = item

    async def discover(self):
        await self.notify("Собираю ваши группы и каналы…")
        while True:
            try:
                async for dialog in self.client.iter_dialogs():
                    self.add_chat(dialog.entity, "dialogs", known=True)
                break
            except FloodWaitError as error:
                if not await self.pause(error):
                    break
            except RPCError as error:
                logger.info("Диалоги: %s", type(error).__name__)
                self.note("Не удалось полностью прочитать список ваших групп.")
                break

        # Комментарии под постами каналов из подписок — самое вероятное место, ищем их первыми.
        await self.discussions(followed=True)

        if self.user.username:
            await self.public_posts()
            await self.web_sources()
            response = await self.request(
                functions.contacts.SearchRequest(q=self.user.username, limit=100),
                "Поиск открытых групп",
            )
            if response:
                for entity in response.chats:
                    self.add_chat(entity, "public_search")
        else:
            self.note("У пользователя нет ника: поиск упоминаний в интернете недоступен.")

        full = await self.request(
            functions.users.GetFullUserRequest(id=self.user), "Открытый канал профиля"
        )
        if full:
            channel_id = getattr(full.full_user, "personal_channel_id", None)
            for entity in full.chats:
                if entity.id == channel_id:
                    self.add_chat(entity, "profile")

        seeds = [chat["entity"] for chat in self.chats.values()
                 if chat["public"] and getattr(chat["entity"], "broadcast", False)]
        for entity in seeds[:3]:
            response = await self.request(
                functions.channels.GetChannelRecommendationsRequest(channel=entity),
                "Похожие открытые каналы",
            )
            if response:
                for channel in response.chats:
                    self.add_chat(channel, "recommendations")

        await self.discussions(followed=False)

    async def discussions(self, followed):
        """Добавляет группы обсуждений каналов: из подписок или найденных вне них."""
        channels = []
        for key, chat in list(self.chats.items()):
            entity = chat["entity"]
            if not isinstance(entity, types.Channel) or not entity.broadcast:
                continue
            if (key in self.joined) != followed or chat.get("linked_checked"):
                continue
            chat["linked_checked"] = True
            channels.append(entity)
        if not followed:
            channels = channels[:EXTERNAL_DISCUSSIONS]

        async def handle(index, entity):
            await self.notify(
                f"Ищу обсуждения каналов: {index + 1}/{len(channels)}. Источников: {len(self.chats)}…"
            )
            full = await self.request(
                functions.channels.GetFullChannelRequest(channel=entity),
                "Обсуждения каналов",
            )
            if full:
                linked_id = full.full_chat.linked_chat_id
                for linked in full.chats:
                    if linked.id == linked_id:
                        found = self.add_chat(linked, "discussion", followed=followed)
                        if found is not None:
                            found.setdefault("parent", entity)
            return bool(self.retry_after)

        await self.parallel(channels, handle)

    async def public_posts(self):
        query = f"@{self.user.username}"
        quota = await self.request(
            functions.channels.CheckSearchPostsFloodRequest(query=query),
            "Поиск публикаций Telegram",
        )
        if quota is None:
            return
        if not quota.query_is_free and quota.remains <= 0:
            self.note("Бесплатный поиск публикаций Telegram исчерпан; платные запросы отключены.")
            return
        offset_rate, offset_peer, offset_id = 0, types.InputPeerEmpty(), 0
        seen_cursors = set()
        for page in range(5):
            response = await self.request(
                functions.channels.SearchPostsRequest(
                    query=query, offset_rate=offset_rate, offset_peer=offset_peer,
                    offset_id=offset_id, limit=100, allow_paid_stars=None,
                ), "Поиск публикаций Telegram",
            )
            if response is None:
                break
            entities = {utils.get_peer_id(e): e for e in response.chats}
            for entity in response.chats:
                self.add_chat(entity, "public_posts")
            messages = [m for m in response.messages if isinstance(m, types.Message)]
            for message in messages:
                chat = self.chats.get(utils.get_peer_id(message.peer_id))
                if chat:
                    self.remember(chat, message)
            if not messages:
                break
            last = messages[-1]
            peer_id = utils.get_peer_id(last.peer_id)
            entity = entities.get(peer_id)
            if entity is None:
                self.note("Не удалось продолжить список открытых публикаций.")
                break
            next_rate = getattr(response, "next_rate", None)
            offset_rate = next_rate if next_rate is not None else int(last.date.timestamp())
            cursor = (offset_rate, peer_id, last.id)
            if cursor in seen_cursors:
                self.note("Telegram повторил страницу публикаций; повторный обход остановлен.")
                break
            seen_cursors.add(cursor)
            offset_peer = utils.get_input_peer(entity)
            offset_id = last.id
            if page == 4:
                self.note("Проверены первые 500 открытых публикаций с упоминанием ника.")

    async def web_sources(self):
        try:
            references = await asyncio.wait_for(
                asyncio.to_thread(indexed_references, self.user.username), timeout=22,
            )
        except (URLError, OSError, asyncio.TimeoutError, ValueError):
            self.note("Интернет-поиск недоступен; поиск через Telegram продолжается.")
            return
        resolved = {}
        for username, message_id in references:
            if self.retry_after:
                break
            if username not in resolved:
                try:
                    resolved[username] = await self.call(
                        lambda: self.client.get_entity("@" + username), 15,
                    )
                except FloodWaitError:
                    break
                except (RPCError, ValueError, asyncio.TimeoutError):
                    resolved[username] = None
            entity = resolved[username]
            chat = self.add_chat(entity, "web")
            if not chat or message_id is None:
                continue
            try:
                message = await self.call(
                    lambda: self.client.get_messages(entity, ids=message_id), 15,
                )
                self.remember(chat, message)
            except FloodWaitError:
                break
            except (RPCError, ValueError, asyncio.TimeoutError):
                self.note("Часть публикаций из интернет-поиска недоступна в Telegram.")

    async def scan_chat(self, chat):
        count = 0
        try:
            async for message in self.client.iter_messages(
                chat["entity"], from_user=self.user, limit=self.per_chat + 1,
            ):
                count += 1
                self.remember(chat, message)
        except ChatAdminRequiredError:
            # В некоторых публичных каналах поиск по автору доступен только админам;
            # читаем последние сообщения и фильтруем вручную.
            async for message in self.client.iter_messages(
                chat["entity"], limit=self.per_chat * 3,
            ):
                if is_authored(message, self.user.id) or is_mention(message, self.user):
                    count += 1
                    self.remember(chat, message)
        if count > self.per_chat:
            chat["limited"] = True

    async def scan_comments(self, chat):
        """Читает комментарии к последним постам канала — так видно закрытое обсуждение без вступления."""
        channel = chat["parent"]
        posts = [
            post async for post in self.client.iter_messages(channel, limit=COMMENT_POSTS)
            if getattr(getattr(post, "replies", None), "replies", 0)
        ]
        for post in posts:
            async for message in self.client.iter_messages(
                channel, reply_to=post.id, limit=COMMENTS_PER_POST,
            ):
                if not isinstance(message, types.Message):
                    continue
                if not (is_authored(message, self.user.id) or is_mention(message, self.user)):
                    continue
                self.remember(chat, message)
                key = (utils.get_peer_id(chat["entity"]), message.id)
                item = chat["messages"].get(message.id) or self.mentions.get(key)
                if item is not None and channel.username:
                    item["link"] = f"https://t.me/{channel.username}/{post.id}?comment={message.id}"

    async def scan_closed_discussion(self, key, chat):
        """True — можно продолжать, False — длинный лимит Telegram, поиск останавливается."""
        self.closed.append(chat["name"])
        try:
            await self.call(lambda: self.scan_comments(chat), 120)
            self.checked += 1
            self.external_checked += int(key not in self.joined)
        except FloodWaitError:
            return False
        except (RPCError, ValueError, asyncio.TimeoutError) as error:
            logger.info("Комментарии канала: %s", type(error).__name__)
        return True

    def result(self):
        found = []
        for key, chat in self.chats.items():
            if not chat["messages"]:
                continue
            found.append({
                "name": chat["name"], "public": chat["public"],
                "source": "dialogs" if key in self.joined else chat["source"],
                "messages": sorted(chat["messages"].values(), key=lambda m: m["date"], reverse=True),
                "count": len(chat["messages"]), "limited": chat["limited"],
            })
        if any(chat["limited"] for chat in self.chats.values()):
            self.note(f"В отдельных группах достигнут предел {self.per_chat} сообщений; показаны не все.")
        return {
            "user": self.user, "chats": found,
            "total_messages": sum(chat["count"] for chat in found),
            "public": [chat for chat in found if chat["public"]],
            "private": [chat for chat in found if not chat["public"]],
            "discovered": [chat for chat in found if chat["source"] != "dialogs"],
            "external_found": len(set(self.chats) - self.joined),
            "checked": self.checked, "external_checked": self.external_checked,
            "skipped": self.skipped, "mentions": list(self.mentions.values()),
            "notes": list(self.notes), "retry_after": self.retry_after,
        }

    def scannable(self, chat):
        """В постах канала нет автора-пользователя, если канал не показывает профили авторов."""
        entity = chat["entity"]
        if not (isinstance(entity, types.Channel) and entity.broadcast):
            return True
        return chat["source"] == "profile" or bool(getattr(entity, "signature_profiles", False))

    async def scan_one(self, key, chat):
        """Проверяет один чат. True — длинный лимит Telegram, поиск надо остановить."""
        try:
            # 100 сообщений — один запрос; на большой предел даём больше времени.
            await self.call(lambda: self.scan_chat(chat), max(30, self.per_chat // 40))
            self.checked += 1
            self.external_checked += int(key not in self.joined)
        except FloodWaitError:
            return True
        except ChannelPrivateError:
            logger.info("Проверка группы: ChannelPrivateError")
            if chat.get("followed") and chat.get("parent") is not None:
                return not await self.scan_closed_discussion(key, chat)
            self.skipped += 1
        except (RPCError, ValueError, asyncio.TimeoutError) as error:
            self.skipped += 1
            logger.info("Проверка группы: %s", type(error).__name__)
        await asyncio.sleep(0.2)
        return False

    async def run(self):
        started = clock()
        deadline = started + SEARCH_SECONDS
        self.deadline = deadline
        try:
            async with asyncio.timeout(SEARCH_SECONDS + 60):
                try:
                    async with asyncio.timeout(180):
                        await self.discover()
                except asyncio.TimeoutError:
                    self.note("Время обнаружения источников истекло; проверяю уже найденные.")
                items = sorted(
                    ((key, chat) for key, chat in self.chats.items() if self.scannable(chat)),
                    key=lambda item: self.priority(*item),
                )
                if len(items) > self.max_chats:
                    self.note(f"За один поиск проверяется не более {self.max_chats} групп; охват неполный.")
                items = items[:self.max_chats]

                async def handle(index, item):
                    await self.notify(
                        f"Проверяю группы: {index + 1}/{len(items)}. "
                        f"Найдено сообщений: {sum(len(c['messages']) for c in self.chats.values())}."
                    )
                    return await self.scan_one(*item)

                await self.parallel(items, handle, deadline=deadline)
        except asyncio.TimeoutError:
            self.note(f"Достигнут предел {self.minutes(SEARCH_SECONDS)}; показана уже найденная часть.")
        self.elapsed = int(clock() - started)
        if self.skipped:
            self.note(f"Не удалось проверить групп: {self.skipped}.")
        if self.closed:
            names = ", ".join(self.closed[:3]) + ("…" if len(self.closed) > 3 else "")
            self.note(
                f"Закрытые обсуждения каналов из подписок: {len(self.closed)} ({names}). "
                f"Там проверены комментарии к последним {COMMENT_POSTS} постам. "
                "Вступите в группу обсуждения, чтобы бот искал по всей истории."
            )
        result = self.result()
        logger.info(
            "Поиск %s: источников %d (своих %d, обсуждений подписок %d), проверено %d, "
            "пропущено %d, закрытых %d, ожидание лимитов %d с, стоп %d с, найдено %d в %d чатах за %d с",
            self.user.id, len(self.chats), len(self.joined),
            sum(1 for c in self.chats.values() if c.get("followed")),
            self.checked, self.skipped, len(self.closed), self.paused, self.retry_after,
            result["total_messages"], len(result["chats"]), self.elapsed,
        )
        return result


class PhraseSearchRunner(BaseRunner):
    def __init__(self, client, phrase, max_chats=300, per_chat=300, progress=None):
        super().__init__(client, progress)
        self.phrase = phrase
        self.phrase_lower = phrase.lower()
        self.max_chats = max_chats
        self.per_chat = per_chat
        self.chats = {}
        self.checked = 0
        self.skipped = 0

    def add_chat(self, entity, source):
        if not isinstance(entity, types.Channel):
            return None
        key = utils.get_peer_id(entity)
        if key in self.chats:
            return self.chats[key]
        if len(self.chats) >= self.max_chats:
            self.note("Достигнут предел источников.")
            return None
        if not entity.username:
            return None
        chat = {
            "entity": entity, "name": entity.title,
            "source": source, "messages": {}, "limited": False,
        }
        self.chats[key] = chat
        return chat

    def matches(self, message):
        if not isinstance(message, types.Message):
            return False
        return self.phrase_lower in (message.message or "").lower()

    def remember(self, chat, message):
        if not isinstance(message, types.Message):
            return
        if not self.matches(message):
            return
        if len(chat["messages"]) >= self.per_chat and message.id not in chat["messages"]:
            chat["limited"] = True
            return
        chat["messages"][message.id] = {
            "id": message.id, "date": message.date,
            "text": message.message or "[медиа/стикер/файл]",
            "link": message_link(chat["entity"], message), "chat": chat["name"],
        }

    async def discover(self):
        await self.notify("Ищу публикации с этой фразой в открытых источниках…")
        await self.web_sources()
        await self.public_posts()

    async def public_posts(self):
        quota = await self.request(
            functions.channels.CheckSearchPostsFloodRequest(query=self.phrase),
            "Поиск публикаций Telegram",
        )
        if quota is None:
            return
        if not quota.query_is_free and quota.remains <= 0:
            self.note("Бесплатный поиск публикаций Telegram исчерпан; платные запросы отключены.")
            return
        offset_rate, offset_peer, offset_id = 0, types.InputPeerEmpty(), 0
        seen_cursors = set()
        for page in range(5):
            response = await self.request(
                functions.channels.SearchPostsRequest(
                    query=self.phrase, offset_rate=offset_rate, offset_peer=offset_peer,
                    offset_id=offset_id, limit=100, allow_paid_stars=None,
                ), "Поиск публикаций Telegram",
            )
            if response is None:
                break
            entities = {utils.get_peer_id(e): e for e in response.chats}
            for entity in response.chats:
                self.add_chat(entity, "public_posts")
            messages = [m for m in response.messages if isinstance(m, types.Message)]
            for message in messages:
                chat = self.chats.get(utils.get_peer_id(message.peer_id))
                if chat:
                    self.remember(chat, message)
            if not messages:
                break
            last = messages[-1]
            peer_id = utils.get_peer_id(last.peer_id)
            entity = entities.get(peer_id)
            if entity is None:
                self.note("Не удалось продолжить список открытых публикаций.")
                break
            next_rate = getattr(response, "next_rate", None)
            offset_rate = next_rate if next_rate is not None else int(last.date.timestamp())
            cursor = (offset_rate, peer_id, last.id)
            if cursor in seen_cursors:
                self.note("Telegram повторил страницу публикаций; повторный обход остановлен.")
                break
            seen_cursors.add(cursor)
            offset_peer = utils.get_input_peer(entity)
            offset_id = last.id
            if page == 4:
                self.note("Проверены первые 500 открытых публикаций с этой фразой.")

    async def web_sources(self):
        try:
            references = await asyncio.wait_for(
                asyncio.to_thread(indexed_references_query, f'"{self.phrase}" site:t.me'),
                timeout=22,
            )
        except (URLError, OSError, asyncio.TimeoutError, ValueError):
            self.note("Интернет-поиск недоступен; поиск через Telegram продолжается.")
            return
        resolved = {}
        for username, message_id in references:
            if self.retry_after:
                break
            if username not in resolved:
                try:
                    resolved[username] = await self.call(
                        lambda: self.client.get_entity("@" + username), 15,
                    )
                except FloodWaitError:
                    break
                except (RPCError, ValueError, asyncio.TimeoutError):
                    resolved[username] = None
            entity = resolved[username]
            chat = self.add_chat(entity, "web")
            if not chat or message_id is None:
                continue
            try:
                message = await self.call(
                    lambda: self.client.get_messages(entity, ids=message_id), 15,
                )
                self.remember(chat, message)
            except FloodWaitError:
                break
            except (RPCError, ValueError, asyncio.TimeoutError):
                self.note("Часть публикаций из интернет-поиска недоступна в Telegram.")

    async def scan_chat(self, chat):
        count = 0
        try:
            async for message in self.client.iter_messages(
                chat["entity"], search=self.phrase, limit=self.per_chat + 1,
            ):
                count += 1
                self.remember(chat, message)
        except FloodWaitError:
            raise
        except (ChatAdminRequiredError, RPCError, ValueError, asyncio.TimeoutError):
            try:
                async for message in self.client.iter_messages(
                    chat["entity"], limit=self.per_chat * 3,
                ):
                    if self.matches(message):
                        count += 1
                        self.remember(chat, message)
            except FloodWaitError:
                raise
            except Exception:
                pass
        if count > self.per_chat:
            chat["limited"] = True

    def result(self):
        found = []
        for chat in self.chats.values():
            if not chat["messages"]:
                continue
            found.append({
                "name": chat["name"], "source": chat["source"],
                "messages": sorted(chat["messages"].values(), key=lambda m: m["date"], reverse=True),
                "count": len(chat["messages"]), "limited": chat["limited"],
            })
        if any(chat["limited"] for chat in self.chats.values()):
            self.note(f"В отдельных группах достигнут предел {self.per_chat} сообщений; показаны не все.")
        return {
            "phrase": self.phrase, "chats": found,
            "total_messages": sum(chat["count"] for chat in found),
            "checked": self.checked, "skipped": self.skipped,
            "notes": list(self.notes), "retry_after": self.retry_after,
        }

    async def run(self):
        try:
            async with asyncio.timeout(600):
                try:
                    async with asyncio.timeout(180):
                        await self.discover()
                except asyncio.TimeoutError:
                    self.note("Время обнаружения источников истекло; проверяю уже найденные.")
                items = list(self.chats.items())
                if len(items) > self.max_chats:
                    self.note(f"За один поиск проверяется не более {self.max_chats} групп; охват неполный.")
                for index, (key, chat) in enumerate(items[:self.max_chats], 1):
                    await self.notify(
                        f"Проверяю группы: {index}/{min(len(items), self.max_chats)}."
                    )
                    try:
                        await self.call(lambda: self.scan_chat(chat), 30)
                        self.checked += 1
                    except FloodWaitError:
                        break
                    except (RPCError, ValueError, asyncio.TimeoutError) as error:
                        self.skipped += 1
                        logger.info("Проверка группы: %s", type(error).__name__)
                    await asyncio.sleep(0.2)
        except asyncio.TimeoutError:
            self.note("Достигнут предел 10 минут; показана уже найденная часть.")
        if self.skipped:
            self.note(f"Не удалось проверить групп: {self.skipped}.")
        return self.result()


class BulkSearchRunner(BaseRunner):
    def __init__(self, client, users, max_chats=300, per_chat=100, scan_limit=5000, progress=None):
        super().__init__(client, progress)
        self.users = users
        self.target_ids = set(users.keys())
        self.max_chats = max_chats
        self.per_chat = per_chat
        self.scan_limit = scan_limit
        self.chats = {}
        self.checked = 0
        self.skipped = 0
        self.user_counts = {user_id: 0 for user_id in users}

    def add_chat(self, entity, source):
        if not isinstance(entity, (types.Channel, types.Chat)):
            return None
        key = utils.get_peer_id(entity)
        if key in self.chats:
            return self.chats[key]
        if len(self.chats) >= self.max_chats:
            self.note("Достигнут предел групп для проверки.")
            return None
        chat = {
            "entity": entity, "name": entity.title, "source": source,
            "messages": {}, "counts": {}, "limited": False,
        }
        self.chats[key] = chat
        return chat

    def remember(self, chat, message):
        if not isinstance(message, types.Message):
            return
        peer = message.from_id
        if not isinstance(peer, types.PeerUser) or peer.user_id not in self.target_ids:
            return
        if message.fwd_from is not None:
            return
        if len(chat["messages"]) >= self.per_chat and message.id not in chat["messages"]:
            chat["limited"] = True
            return
        user = self.users[peer.user_id]
        item = {
            "id": message.id, "date": message.date,
            "text": message.message or "[медиа/стикер/файл]",
            "link": message_link(chat["entity"], message),
            "chat": chat["name"], "user": fmt_user(user),
            "user_id": user.id,
        }
        chat["messages"][message.id] = item
        self.user_counts[user.id] = self.user_counts.get(user.id, 0) + 1

    async def discover(self):
        await self.notify("Собираю список ваших групп…")
        while True:
            try:
                async for dialog in self.client.iter_dialogs():
                    if isinstance(dialog.entity, types.User):
                        continue
                    self.add_chat(dialog.entity, "dialogs")
                break
            except FloodWaitError as error:
                if not await self.pause(error):
                    break
            except RPCError as error:
                logger.info("Диалоги: %s", type(error).__name__)
                self.note("Не удалось полностью прочитать список ваших групп.")
                break

    async def scan_chat(self, chat):
        try:
            async for message in self.client.iter_messages(
                chat["entity"], limit=self.scan_limit,
            ):
                self.remember(chat, message)
        except ChatAdminRequiredError:
            for user_id in self.target_ids:
                try:
                    async for message in self.client.iter_messages(
                        chat["entity"], from_user=user_id, limit=self.per_chat,
                    ):
                        self.remember(chat, message)
                except FloodWaitError:
                    raise
                except (ChatAdminRequiredError, RPCError, ValueError, asyncio.TimeoutError):
                    continue
        except FloodWaitError:
            raise
        except (RPCError, ValueError, asyncio.TimeoutError):
            pass

    def result(self):
        found = []
        for chat in self.chats.values():
            if not chat["messages"]:
                continue
            found.append({
                "name": chat["name"], "source": chat["source"],
                "messages": sorted(chat["messages"].values(), key=lambda m: m["date"], reverse=True),
                "count": len(chat["messages"]), "limited": chat["limited"],
            })
        if any(chat["limited"] for chat in self.chats.values()):
            self.note(f"В отдельных группах достигнут предел {self.per_chat} сообщений; показаны не все.")
        found_users = [user_id for user_id, count in self.user_counts.items() if count > 0]
        return {
            "users": self.users, "resolved": len(self.users),
            "found_users": len(found_users), "chats": found,
            "total_messages": sum(chat["count"] for chat in found),
            "checked": self.checked, "skipped": self.skipped,
            "notes": list(self.notes), "retry_after": self.retry_after,
        }

    async def run(self):
        try:
            async with asyncio.timeout(600):
                try:
                    async with asyncio.timeout(180):
                        await self.discover()
                except asyncio.TimeoutError:
                    self.note("Время сбора групп истекло; проверяю уже собранные.")
                items = list(self.chats.items())
                if len(items) > self.max_chats:
                    self.note(f"За один поиск проверяется не более {self.max_chats} групп; охват неполный.")
                for index, (key, chat) in enumerate(items[:self.max_chats], 1):
                    await self.notify(
                        f"Проверяю группы: {index}/{min(len(items), self.max_chats)}. "
                        f"Найдено сообщений: {sum(self.user_counts.values())}."
                    )
                    try:
                        await self.call(lambda: self.scan_chat(chat), 30)
                        self.checked += 1
                    except FloodWaitError:
                        break
                    except (RPCError, ValueError, asyncio.TimeoutError) as error:
                        self.skipped += 1
                        logger.info("Проверка группы: %s", type(error).__name__)
                    await asyncio.sleep(0.2)
        except asyncio.TimeoutError:
            self.note("Достигнут предел 10 минут; показана уже найденная часть.")
        if self.skipped:
            self.note(f"Не удалось проверить групп: {self.skipped}.")
        return self.result()
