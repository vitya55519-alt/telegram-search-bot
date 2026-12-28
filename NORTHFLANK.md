# Запуск на Northflank

Бот — фоновый процесс без сайта: портов и домена не нужно.

## 1. Сервис
1. app.northflank.com → проект → **Create new → Service → Combined service** (сборка и запуск из репозитория).
2. Репозиторий `vitya55519-alt/telegram-search-bot`, ветка `main`.
3. **Build options → Dockerfile**, путь `/Dockerfile`.
4. **Networking**: удалите порт, если Northflank добавил его сам.
5. **Resources**: 0.2 vCPU / 512 MB, 1 инстанс.

## 2. Том
**Volumes → Add volume**, 1 GB, путь монтирования `/data`. Без тома после каждого перезапуска
аккаунт придётся подключать заново, а слова и подписчики пропадут.

## 3. Переменные (Environment → Runtime variables)
Скопируйте значения из Railway → сервис worker → Variables:
`API_ID`, `API_HASH`, `BOT_TOKEN`, `ADMIN_ID`, `NANOGPT_API_KEY`
и остальные, если вы их задавали (`PUBLIC_SEARCH`, `NANOGPT_MODEL`, `SEARCH_SECONDS` …).
`DATA_DIR=/data` уже задан в Dockerfile.

## 4. Переезд без двойных ответов
1. Остановите сервис на старом хостинге — два запущенных бота с одним `BOT_TOKEN` отвечают и шлют уведомления дважды.
2. Запустите сервис на Northflank. В логах должно появиться «Готов к поиску».
3. В боте: /start → «Подключить аккаунт» (код придёт в Telegram).
4. Верните слова («📡 Мониторинг слов» → «➕ Слова») и подписчиков (`/sub ID`).
