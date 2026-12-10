"""Emulation of a CRM lead API: accepts leads over HTTP and forwards them to Telegram.

Standard library only (no web frameworks).

Endpoint:  POST /api/leads   (JSON body, access key in the X-API-Key header
                              or "Authorization: Bearer <key>")
Responses: 201 accepted, 400 invalid data, 401 wrong key, 409 duplicate,
           502 Telegram unavailable.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import os
import re
import sqlite3
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
MAX_BODY_BYTES = 16 * 1024

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("crm")


# --------------------------------------------------------------------------- config

def load_env(path: Path) -> None:
    """Minimal .env parser: KEY=VALUE lines, # comments, optional quotes.
    Real environment variables take priority over the file."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


class Config:
    def __init__(self) -> None:
        load_env(BASE_DIR / ".env")
        missing = [k for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "API_KEY")
                   if not os.environ.get(k)]
        if missing:
            raise SystemExit(f"Missing settings in .env: {', '.join(missing)}")
        self.bot_token = os.environ["TELEGRAM_BOT_TOKEN"]
        self.chat_id = os.environ["TELEGRAM_CHAT_ID"]
        self.api_key = os.environ["API_KEY"]
        self.host = os.environ.get("HOST", "127.0.0.1")
        self.port = int(os.environ.get("PORT", "8080"))
        self.db_path = Path(os.environ.get("DB_PATH", str(BASE_DIR / "leads.db")))
        # Overridable so the 502 case can be reproduced and tests can use a fake API.
        self.telegram_api = os.environ.get("TELEGRAM_API_URL", "https://api.telegram.org").rstrip("/")
        self.telegram_timeout = float(os.environ.get("TELEGRAM_TIMEOUT", "10"))


# --------------------------------------------------------------------------- validation

FIELDS = ("name", "phone", "email", "country", "product", "quantity", "comment")
REQUIRED = ("name", "phone", "email", "country", "product", "quantity")

# ISO 3166-1 alpha-2 codes.
COUNTRIES = set("""
AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS
BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE
EG EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM
HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC
LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA
NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW
SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO
TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW
""".split())

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}$")
PHONE_ALLOWED_RE = re.compile(r"^\+?[0-9\s\-().]+$")
NAME_RE = re.compile(r"^[^\W\d_]+(?:[\s'\-.][^\W\d_]+)*\.?$")


def validate(data: object) -> tuple[dict | None, dict]:
    """Returns (clean_lead, errors). errors maps field -> message."""
    if not isinstance(data, dict):
        return None, {"body": "must be a JSON object"}

    errors: dict[str, str] = {}
    unknown = sorted(set(data) - set(FIELDS))
    if unknown:
        errors["body"] = f"unknown fields: {', '.join(unknown)}"
    for field in REQUIRED:
        if data.get(field) in (None, ""):
            errors[field] = "required"

    lead: dict = {}

    name = data.get("name")
    if "name" not in errors:
        if not isinstance(name, str) or not (2 <= len(name.strip()) <= 100) \
                or not NAME_RE.match(name.strip()):
            errors["name"] = "2-100 characters, letters only"
        else:
            lead["name"] = " ".join(name.split())

    phone = data.get("phone")
    if "phone" not in errors:
        digits = re.sub(r"\D", "", phone) if isinstance(phone, str) else ""
        if not isinstance(phone, str) or not PHONE_ALLOWED_RE.match(phone) \
                or not phone.strip().startswith("+") or not (8 <= len(digits) <= 15):
            errors["phone"] = "international format, e.g. +380501234567 (8-15 digits)"
        else:
            lead["phone"] = "+" + digits

    email = data.get("email")
    if "email" not in errors:
        if not isinstance(email, str) or len(email) > 254 or not EMAIL_RE.match(email.strip()) \
                or ".." in email:
            errors["email"] = "invalid email"
        else:
            lead["email"] = email.strip().lower()

    country = data.get("country")
    if "country" not in errors:
        if not isinstance(country, str) or country.strip().upper() not in COUNTRIES:
            errors["country"] = "ISO 3166-1 alpha-2 code, e.g. UA"
        else:
            lead["country"] = country.strip().upper()

    product = data.get("product")
    if "product" not in errors:
        if not isinstance(product, str) or not (1 <= len(product.strip()) <= 200):
            errors["product"] = "1-200 characters"
        else:
            lead["product"] = " ".join(product.split())

    quantity = data.get("quantity")
    if "quantity" not in errors:
        # bool is a subclass of int in Python; reject it explicitly.
        if isinstance(quantity, bool) or not isinstance(quantity, int) or not (1 <= quantity <= 100):
            errors["quantity"] = "integer from 1 to 100"
        else:
            lead["quantity"] = quantity

    comment = data.get("comment")
    if comment is None:
        lead["comment"] = ""
    elif not isinstance(comment, str) or len(comment) > 1000:
        errors["comment"] = "string up to 1000 characters"
    else:
        lead["comment"] = comment.strip()

    return (None, errors) if errors else (lead, {})


def dedup_key(lead: dict) -> str:
    """Same contact ordering the same product = duplicate (case/space insensitive)."""
    raw = "|".join((lead["phone"], lead["email"], lead["product"].lower()))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- storage

class LeadStore:
    """SQLite file, so duplicates are detected after a restart."""

    def __init__(self, path: Path) -> None:
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS leads (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   dedup_key TEXT NOT NULL UNIQUE,
                   payload TEXT NOT NULL,
                   created_at TEXT NOT NULL
               )"""
        )
        self._db.commit()

    def reserve(self, key: str, lead: dict) -> int | None:
        """Atomically claims the key. Returns the new id, or None if it already exists."""
        with self._lock:
            try:
                cur = self._db.execute(
                    "INSERT INTO leads (dedup_key, payload, created_at) VALUES (?, ?, ?)",
                    (key, json.dumps(lead, ensure_ascii=False),
                     datetime.now(timezone.utc).isoformat(timespec="seconds")),
                )
                self._db.commit()
                return cur.lastrowid
            except sqlite3.IntegrityError:
                return None

    def release(self, lead_id: int) -> None:
        """Undo a reservation when delivery failed, so the client can retry."""
        with self._lock:
            self._db.execute("DELETE FROM leads WHERE id = ?", (lead_id,))
            self._db.commit()


# --------------------------------------------------------------------------- telegram

class TelegramError(Exception):
    pass


def format_message(lead_id: int, lead: dict) -> str:
    e = html.escape
    lines = [
        f"<b>New lead #{lead_id}</b>",
        f"<b>Name:</b> {e(lead['name'])}",
        f"<b>Phone:</b> {e(lead['phone'])}",
        f"<b>Email:</b> {e(lead['email'])}",
        f"<b>Country:</b> {e(lead['country'])}",
        f"<b>Product:</b> {e(lead['product'])}",
        f"<b>Quantity:</b> {lead['quantity']}",
    ]
    if lead["comment"]:
        lines.append(f"<b>Comment:</b> {e(lead['comment'])}")
    return "\n".join(lines)


def send_to_telegram(cfg: Config, text: str) -> None:
    url = f"{cfg.telegram_api}/bot{cfg.bot_token}/sendMessage"
    body = json.dumps({"chat_id": cfg.chat_id, "text": text, "parse_mode": "HTML"}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=cfg.telegram_timeout) as resp:
            answer = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        # Do not log the URL: it contains the bot token.
        raise TelegramError(f"Telegram HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise TelegramError(f"Telegram unreachable: {type(exc).__name__}") from None
    if not answer.get("ok"):
        raise TelegramError(f"Telegram rejected the message: {answer.get('description')}")


# --------------------------------------------------------------------------- http

class LeadHandler(BaseHTTPRequestHandler):
    server_version = "CRMEmulator/1.0"
    cfg: Config
    store: LeadStore

    def _reply(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _api_key(self) -> str:
        key = self.headers.get("X-API-Key", "")
        auth = self.headers.get("Authorization", "")
        if not key and auth.lower().startswith("bearer "):
            key = auth[7:].strip()
        return key

    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") != "/api/leads":
            return self._reply(404, {"error": "not_found"})

        if not hmac.compare_digest(self._api_key().encode(), self.cfg.api_key.encode()):
            return self._reply(401, {"error": "invalid_api_key"})

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length <= 0 or length > MAX_BODY_BYTES:
            return self._reply(400, {"error": "invalid_data",
                                     "details": {"body": f"JSON body of 1..{MAX_BODY_BYTES} bytes required"}})
        if "application/json" not in self.headers.get("Content-Type", ""):
            return self._reply(400, {"error": "invalid_data",
                                     "details": {"body": "Content-Type must be application/json"}})
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._reply(400, {"error": "invalid_data", "details": {"body": "malformed JSON"}})

        lead, errors = validate(data)
        if errors:
            return self._reply(400, {"error": "invalid_data", "details": errors})

        lead_id = self.store.reserve(dedup_key(lead), lead)
        if lead_id is None:
            return self._reply(409, {"error": "duplicate",
                                     "message": "lead with this phone, email and product already exists"})

        try:
            send_to_telegram(self.cfg, format_message(lead_id, lead))
        except TelegramError as exc:
            self.store.release(lead_id)
            log.warning("lead not delivered: %s", exc)
            return self._reply(502, {"error": "telegram_unavailable"})

        log.info("lead #%s accepted", lead_id)
        return self._reply(201, {"status": "accepted", "id": lead_id})

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            return self._reply(200, {"status": "ok"})
        return self._reply(404, {"error": "not_found"})

    def log_message(self, fmt: str, *args) -> None:
        log.info("%s %s", self.address_string(), fmt % args)


def make_server(cfg: Config) -> ThreadingHTTPServer:
    handler = type("Handler", (LeadHandler,), {"cfg": cfg, "store": LeadStore(cfg.db_path)})
    return ThreadingHTTPServer((cfg.host, cfg.port), handler)


def main() -> None:
    cfg = Config()
    server = make_server(cfg)
    log.info("listening on http://%s:%s/api/leads", cfg.host, cfg.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
