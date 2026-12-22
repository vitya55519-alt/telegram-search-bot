import json
import logging

from telethon import TelegramClient
from telethon.sessions import StringSession

logger = logging.getLogger(__name__)
MARKER = "#account"


def create_client(session_string, api_id, api_hash, **kwargs):
    return TelegramClient(
        StringSession(session_string), api_id, api_hash,
        flood_sleep_threshold=0, request_retries=0, **kwargs,
    )


async def load_accounts(client):
    """Старый формат: доп. аккаунты в «Избранном» сканера. Нужен только для переноса."""
    accounts = []
    try:
        async for message in client.iter_messages("me", search=MARKER, limit=100):
            if not message.message or not message.message.startswith(MARKER):
                continue
            payload = message.message[len(MARKER):].strip()
            try:
                data = json.loads(payload)
                if isinstance(data, dict) and data.get("session"):
                    accounts.append(data)
            except json.JSONDecodeError:
                logger.warning("Пропущена повреждённая запись аккаунта")
    except Exception as error:
        logger.error("Ошибка загрузки аккаунтов: %r", error)
    return accounts
