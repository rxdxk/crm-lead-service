# CRM Lead API → Telegram

Python 3.10+, standard library only.

## Run

```bash
cp .env.example .env   # fill in the bot token, chat id, API key, port
python server.py
```

## Request

```bash
curl -i -X POST http://127.0.0.1:8080/api/leads \
  -H "Content-Type: application/json" -H "X-API-Key: <API_KEY>" \
  -d @examples/lead.json
```

Responses: `201` accepted · `400` invalid data · `401` wrong key · `409` duplicate · `502` Telegram unavailable.

Tests: `python -m unittest`
