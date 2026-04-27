# Receipt Parser

A two-step receipt parsing pipeline with a Telegram bot frontend and [Sure](https://github.com/we-promise/sure) integration.

## How it works

1. **OCR** — `Maternion/LightOnOCR-2:1b` extracts raw text from the receipt image
2. **Structuring** — `gemma4:26b` converts raw text into structured JSON
3. **Telegram bot** — lets you review, correct, and save the parsed receipt to Sure

## Stack

- [Ollama](https://ollama.com) — runs LLM and OCR models locally
- [FastAPI](https://fastapi.tiangolo.com) — parser API (`parser_api.py`)
- [python-telegram-bot](https://python-telegram-bot.org) — Telegram bot (`bot.py`)
- SQLite — local deduplication by receipt fingerprint
- [Sure](https://github.com/we-promise/sure) — expense tracking app

## Setup

### 1. Configure

Copy and fill in `.env`:

```
BOT_TOKEN=          # Telegram bot token from @BotFather
ALLOWED_CHAT_IDS=   # Comma-separated Telegram chat IDs allowed to use the bot
OLLAMA_URL=         # e.g. http://192.168.1.100:11434/api/generate
OCR_MODEL=Maternion/LightOnOCR-2:1b
LLM_MODEL=gemma4:26b
PARSER_URL=http://localhost:8001/parse-receipt
SURE_BASE=https://your-sure-instance.com
SURE_API_KEY=       # Sure API key
SURE_ACCOUNT_ID=    # Sure account ID to post transactions to
```

### 2. Pull Ollama models

```bash
ollama pull Maternion/LightOnOCR-2:1b
ollama pull gemma4:26b
```

### 3. Run with Docker

```bash
docker build -t receipt-parser .

docker run -d \
  --name receipt-parser \
  --restart unless-stopped \
  --env-file .env \
  -v $(pwd)/uploads:/app/uploads \
  -v $(pwd)/receipts.db:/app/receipts.db \
  receipt-parser
```

## Bot usage

1. Send a receipt photo (or document — supports HEIC, JPG, PNG, DNG, etc.)
2. Review the parsed result
3. Edit any field if needed — amount, date/time, shop name, or category
4. Press **Save to Sure** to post the transaction

Duplicate receipts (same date, time, total, and currency) are detected and rejected automatically.

## API

`POST /parse-receipt` — multipart form with `file` and optional `categories` (comma-separated list)

`GET /health` — returns 200 if Ollama is reachable, 503 otherwise
