"""Проверка смысла сообщения нейросетью через NanoGPT (OpenAI-совместимый API).

Включается переменной NANOGPT_API_KEY. В нейросеть уходят только сообщения, которые уже
подошли под правило со словом, поэтому запросов немного.
"""

import asyncio
import json
import logging
import os
import re
import urllib.error
import urllib.request
from typing import Optional

logger = logging.getLogger(__name__)

API_URL = "https://nano-gpt.com/api/v1/chat/completions"
DEFAULT_MODEL = "deepseek-chat"
TIMEOUT = 20
MAX_TEXT = 2000
PARALLEL = 3

SYSTEM_PROMPT = (
    "Ты фильтр сообщений из Telegram. Тебе дают описание того, что ищет человек, и сообщение. "
    "Слова в сообщении могут иметь другой смысл (например, дверная ручка вместо ручки для письма). "
    "Ответь одним словом: «да», если сообщение подходит под описание, или «нет», если не подходит."
)

HTTP_REASONS = {
    401: "неверный ключ NanoGPT",
    402: "на балансе NanoGPT закончились деньги",
    429: "NanoGPT ограничил частоту запросов",
}


class SenseFilter:
    def __init__(self, api_key: Optional[str] = None, model: Optional[str] = None,
                 url: Optional[str] = None, timeout: float = TIMEOUT) -> None:
        key = os.getenv("NANOGPT_API_KEY", "") if api_key is None else api_key
        self.api_key = key.strip()
        self.model = model or os.getenv("NANOGPT_MODEL", "").strip() or DEFAULT_MODEL
        self.url = url or os.getenv("NANOGPT_URL", "").strip() or API_URL
        self.timeout = timeout
        self._semaphore = None
        self.accepted = 0
        self.rejected = 0
        self.failed = 0

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def messages(self, sense: str, term: str, text: str) -> list[dict]:
        text = text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "…"
        return [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"Что ищет человек: {sense}\n"
                    f"Ключевое слово: {term}\n\n"
                    f"Сообщение:\n«{text}»\n\n"
                    "Подходит? Ответь «да» или «нет»."
                ),
            },
        ]

    def post(self, payload: dict) -> dict:
        request = urllib.request.Request(
            self.url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    @staticmethod
    def parse_answer(content) -> Optional[bool]:
        words = re.findall(r"[a-zа-яё]+", str(content or "").lower())
        if not words:
            return None
        if words[0] in ("да", "yes"):
            return True
        if words[0] in ("нет", "no"):
            return False
        return None

    async def check(self, sense: str, term: str, text: str) -> tuple[Optional[bool], str]:
        """True или False — ответ нейросети; None — проверить не удалось, вторым — причина."""
        if not self.enabled:
            return None, "нет ключа NANOGPT_API_KEY"
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(PARALLEL)
        payload = {
            "model": self.model,
            "messages": self.messages(sense, term, text),
            "temperature": 0,
            "max_tokens": 10,
            "stream": False,
        }
        try:
            async with self._semaphore:
                data = await asyncio.wait_for(asyncio.to_thread(self.post, payload), self.timeout + 5)
            content = data["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as error:
            reason = HTTP_REASONS.get(error.code, f"NanoGPT ответил ошибкой {error.code}")
            return self.fail(reason)
        except (urllib.error.URLError, TimeoutError, asyncio.TimeoutError, OSError):
            return self.fail("NanoGPT не ответил")
        except (KeyError, IndexError, TypeError, ValueError):
            return self.fail("непонятный ответ NanoGPT")
        verdict = self.parse_answer(content)
        if verdict is None:
            return self.fail("нейросеть не ответила «да» или «нет»")
        if verdict:
            self.accepted += 1
        else:
            self.rejected += 1
        return verdict, ""

    def fail(self, reason: str) -> tuple[None, str]:
        self.failed += 1
        logger.warning("ИИ-фильтр: %s (модель %s)", reason, self.model)
        return None, reason
