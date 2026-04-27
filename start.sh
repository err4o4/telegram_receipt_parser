#!/bin/sh
set -e

mkdir -p /app/uploads

echo "Starting parser API..."
uvicorn parser_api:app --host 0.0.0.0 --port 8001 &

# Wait for parser API to be ready
until curl -sf http://localhost:8001/health > /dev/null; do
  sleep 1
done
echo "Parser API ready."

echo "Starting Telegram bot..."
exec python3 bot.py
