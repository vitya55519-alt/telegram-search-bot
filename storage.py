"""Хранение аккаунтов, слов и чатов мониторинга в JSON-файле на томе Railway."""

import json
import logging
import os
import tempfile

logger = logging.getLogger(__name__)


def default_data_dir() -> str:
    return (
        os.getenv("DATA_DIR")
        or os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
        or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    )


class Storage:
    def __init__(self, directory: str | None = None) -> None:
        self.directory = directory or default_data_dir()
        self.path = os.path.join(self.directory, "state.json")
        self.data = {"accounts": [], "watch_words": [], "migrated": False}
        self.load()

    @property
    def persistent(self) -> bool:
        return bool(os.getenv("DATA_DIR") or os.getenv("RAILWAY_VOLUME_MOUNT_PATH"))

    def load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as file:
                loaded = json.load(file)
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as error:
            logger.error("Не удалось прочитать %s: %s", self.path, error)
            return
        if isinstance(loaded, dict):
            self.data.update(loaded)

    def save(self) -> None:
        os.makedirs(self.directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.directory, prefix=".state-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(self.data, file, ensure_ascii=False, indent=1)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ------------------------------------------------------------ аккаунты
    @property
    def accounts(self) -> list[dict]:
        return list(self.data.get("accounts", []))

    def upsert_account(self, account: dict) -> None:
        accounts = [a for a in self.data.get("accounts", []) if a.get("id") != account["id"]]
        accounts.append(account)
        self.data["accounts"] = accounts
        self.save()

    def remove_account(self, account_id: int) -> bool:
        accounts = self.data.get("accounts", [])
        kept = [a for a in accounts if a.get("id") != account_id]
        if len(kept) == len(accounts):
            return False
        self.data["accounts"] = kept
        self.save()
        return True

    # --------------------------------------------------------------- слова
    @property
    def watch_words(self) -> list[str]:
        return list(self.data.get("watch_words", []))

    def set_watch_words(self, words: list[str]) -> None:
        self.data["watch_words"] = sorted(set(words))
        self.save()

    # ---------------------------------------------------- чаты мониторинга
    @property
    def monitor_chats(self) -> list[dict]:
        return [dict(chat) for chat in self.data.get("monitor_chats", [])]

    def set_monitor_chats(self, chats: list[dict]) -> None:
        self.data["monitor_chats"] = [dict(chat) for chat in chats]
        self.save()

    def set_monitor_last_ids(self, last_ids: dict[int, int]) -> None:
        """Обновляет последние прочитанные сообщения, не трогая состав базы."""
        for chat in self.data.get("monitor_chats", []):
            if chat.get("id") in last_ids:
                chat["last_id"] = max(chat.get("last_id", 0), last_ids[chat["id"]])
        self.save()

    @property
    def discussion_last_ids(self) -> dict[int, int]:
        return {int(k): v for k, v in self.data.get("discussion_last_ids", {}).items()}

    def set_discussion_last_ids(self, last_ids: dict[int, int]) -> None:
        saved = self.data.setdefault("discussion_last_ids", {})
        for key, value in last_ids.items():
            saved[str(key)] = max(saved.get(str(key), 0), value)
        self.save()

    # ---------------------------------------------------------- подписчики
    @property
    def subscribers(self) -> dict[int, str]:
        """Кому кроме админа приходят уведомления по словам: {ID: имя}."""
        return {int(k): v for k, v in self.data.get("subscribers", {}).items()}

    def add_subscriber(self, user_id: int, name: str) -> bool:
        saved = self.data.setdefault("subscribers", {})
        new = str(user_id) not in saved
        saved[str(user_id)] = name
        self.save()
        return new

    def remove_subscriber(self, user_id: int) -> bool:
        if self.data.get("subscribers", {}).pop(str(user_id), None) is None:
            return False
        self.save()
        return True

    # ------------------------------------------------------------ миграция
    @property
    def migrated(self) -> bool:
        return bool(self.data.get("migrated"))

    def mark_migrated(self) -> None:
        self.data["migrated"] = True
        self.save()
