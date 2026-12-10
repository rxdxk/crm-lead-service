"""End-to-end tests with a fake Telegram API. Run: python -m unittest -v"""

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import server

LEAD = {
    "name": "Inês Carvalho Matos",
    "phone": "+351 936 218 407",
    "email": "ines.matos.porto@sapo.pt",
    "country": "PT",
    "product": "Marta corner sofa, grey velvet",
    "quantity": 1,
    "comment": "Is delivery possible to the 4th floor without a lift?",
}


class FakeTelegram(BaseHTTPRequestHandler):
    sent: list = []

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeTelegram.sent.append(body)
        out = json.dumps({"ok": True, "result": {"message_id": len(FakeTelegram.sent)}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


def start(srv):
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tg = start(ThreadingHTTPServer(("127.0.0.1", 0), FakeTelegram))
        FakeTelegram.sent = []
        os.environ.update({
            "TELEGRAM_BOT_TOKEN": "123:test",
            "TELEGRAM_CHAT_ID": "42",
            "API_KEY": "secret-key",
            "PORT": "0",
            "DB_PATH": str(Path(self.tmp.name) / "leads.db"),
            "TELEGRAM_API_URL": f"http://127.0.0.1:{self.tg.server_address[1]}",
            "TELEGRAM_TIMEOUT": "2",
        })
        self.api = self._start_api()

    def _start_api(self):
        srv = start(server.make_server(server.Config()))
        self.url = f"http://127.0.0.1:{srv.server_address[1]}/api/leads"
        return srv

    def tearDown(self):
        self.api.shutdown()
        self.api.server_close()
        self.tg.shutdown()
        self.tg.server_close()
        self.api.RequestHandlerClass.store._db.close()
        self.tmp.cleanup()

    def post(self, payload, key="secret-key", raw=None):
        data = raw if raw is not None else json.dumps(payload).encode()
        req = urllib.request.Request(self.url, data=data, method="POST",
                                     headers={"Content-Type": "application/json", "X-API-Key": key})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_201_and_message_sent(self):
        status, body = self.post(LEAD)
        self.assertEqual(status, 201, body)
        self.assertEqual(len(FakeTelegram.sent), 1)
        self.assertEqual(FakeTelegram.sent[0]["chat_id"], "42")
        self.assertIn("Marta corner sofa", FakeTelegram.sent[0]["text"])

    def test_bearer_auth(self):
        req = urllib.request.Request(self.url, data=json.dumps(LEAD).encode(), method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer secret-key"})
        with urllib.request.urlopen(req) as r:
            self.assertEqual(r.status, 201)

    def test_401_wrong_or_missing_key(self):
        self.assertEqual(self.post(LEAD, key="wrong")[0], 401)
        self.assertEqual(self.post(LEAD, key="")[0], 401)
        self.assertEqual(FakeTelegram.sent, [])

    def test_400_invalid_fields(self):
        cases = [
            {**LEAD, "email": "valentina.rojas.cl@gmail"},
            {**LEAD, "phone": "12345"},
            {**LEAD, "country": "XX"},
            {**LEAD, "quantity": 0},
            {**LEAD, "quantity": "2"},
            {**LEAD, "quantity": True},
            {**LEAD, "name": "<script>"},
            {k: v for k, v in LEAD.items() if k != "product"},
            {**LEAD, "extra": 1},
            [LEAD],
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                self.assertEqual(self.post(payload)[0], 400)
        self.assertEqual(self.post(None, raw=b"{not json")[0], 400)
        self.assertEqual(FakeTelegram.sent, [])

    def test_409_duplicate_survives_restart(self):
        self.assertEqual(self.post(LEAD)[0], 201)
        # Same lead written differently is still a duplicate.
        variant = {**LEAD, "phone": "+351936218407", "email": "INES.MATOS.PORTO@sapo.pt",
                   "product": "marta corner sofa,  grey velvet", "comment": "again"}
        self.assertEqual(self.post(variant)[0], 409)
        # Restart the service on the same database file.
        self.api.shutdown()
        self.api.server_close()
        self.api.RequestHandlerClass.store._db.close()
        self.api = self._start_api()
        self.assertEqual(self.post(LEAD)[0], 409)
        self.assertEqual(len(FakeTelegram.sent), 1)

    def test_502_when_telegram_down_and_retry_allowed(self):
        self.tg.shutdown()
        self.tg.server_close()
        self.assertEqual(self.post(LEAD)[0], 502)
        # Failed delivery must not be stored, otherwise a retry would be a false 409.
        self.tg = start(ThreadingHTTPServer(("127.0.0.1", 0), FakeTelegram))
        self.api.RequestHandlerClass.cfg.telegram_api = f"http://127.0.0.1:{self.tg.server_address[1]}"
        self.assertEqual(self.post(LEAD)[0], 201)


if __name__ == "__main__":
    unittest.main()
