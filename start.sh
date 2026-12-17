#!/usr/bin/env bash
# Сборка и запуск бота в Docker.
# База и сессии хранятся в ./data (volume), токен — в .env.
set -euo pipefail

cd "$(dirname "$0")"

IMAGE="telegram-spy-bot"
NAME="telegram-spy-bot"

if [ ! -f .env ]; then
  echo "❌ Нет файла .env. Создай его:  cp .env.example .env  и впиши BOT_TOKEN"
  exit 1
fi

mkdir -p data

echo "🔨 Сборка образа $IMAGE…"
docker build -t "$IMAGE" .

echo "🧹 Останавливаю старый контейнер (если был)…"
docker rm -f "$NAME" >/dev/null 2>&1 || true

echo "🚀 Запуск…"
docker run -d \
  --name "$NAME" \
  --env-file .env \
  -v "$(pwd)/data:/data" \
  --restart unless-stopped \
  "$IMAGE"

echo "✅ Запущено. Логи:  docker logs -f $NAME"
