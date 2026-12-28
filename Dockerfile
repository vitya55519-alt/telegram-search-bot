# Образ для Northflank и любого хостинга с Docker. Railway собирает по railway.json (Railpack) и этот файл не использует.
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY . .

# Аккаунты, слова, база чатов и подписчики лежат в /data/state.json — подключите сюда постоянный том.
VOLUME ["/data"]
CMD ["python", "bot.py"]
