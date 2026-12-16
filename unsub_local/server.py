"""Local web server. Binds to 127.0.0.1 only and requires a per-run token."""

import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .mail import Account, MailError

UI_FILE = Path(__file__).with_name("ui.html")
MAX_BODY = 64 * 1024
# The page may talk to this server and load sender logos over https, nothing else.
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
       "img-src https:; connect-src 'self'; base-uri 'none'; form-action 'none'")


class App:
    def __init__(self, port=0):
        self.token = secrets.token_urlsafe(24)
        self.accounts = {}
        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), self._handler())
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/#{self.token}"

    def serve(self):
        try:
            self.httpd.serve_forever()
        finally:
            self.logout_all()
            self.httpd.server_close()

    def logout_all(self):
        for account in list(self.accounts.values()):
            account.logout()
        self.accounts.clear()

    # -- API --------------------------------------------------------------

    def api_login(self, body):
        host = str(body.get("host", "")).strip()
        user = str(body.get("user", "")).strip()
        password = str(body.get("password", ""))
        if not (host and user and password):
            raise MailError("host, user and password are required")
        account = Account(
            host, int(body.get("port") or 993), user, password,
            smtp_host=str(body.get("smtp_host", "")).strip(),
            smtp_port=int(body.get("smtp_port") or 465))
        self.accounts[account.id] = account
        return {"id": account.id}

    def api_scan(self, body):
        account = self._account(body)
        if account.progress["state"] == "running":
            raise MailError("scan already running")
        months = int(body.get("months") or 0)
        account.progress["state"] = "running"
        threading.Thread(target=account.scan, args=(months,), daemon=True).start()
        return {}

    def api_unsubscribe(self, body):
        account = self._account(body)
        sender = str(body.get("sender", ""))
        if sender not in account.senders:
            raise MailError("unknown sender")
        status, method, detail = account.unsubscribe(sender)
        mode = body.get("cleanup")
        if status == "done" and mode in ("trash", "archive"):
            try:
                account.cleanup(sender, mode)
            except MailError as exc:
                detail = f"unsubscribed, but cleanup failed: {exc}"
                account.senders[sender]["detail"] = detail
        return {"status": status, "method": method, "detail": detail}

    def api_logout(self, body):
        self.logout_all()
        threading.Thread(target=self.httpd.shutdown, daemon=True).start()
        return {}

    def api_state(self):
        return {"accounts": [a.public_state() for a in self.accounts.values()]}

    def _account(self, body):
        account = self.accounts.get(str(body.get("account", "")))
        if not account:
            raise MailError("unknown account")
        return account

    # -- HTTP -------------------------------------------------------------

    def _handler(app):
        class Handler(BaseHTTPRequestHandler):
            server_version = "unsub-local"

            def log_message(self, *args):
                pass

            def _send(self, status, payload, content_type="application/json"):
                data = payload if isinstance(payload, bytes) \
                    else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Security-Policy", CSP)
                self.end_headers()
                self.wfile.write(data)

            def _authorized(self):
                # Host check blocks DNS rebinding, token blocks other local pages.
                host_ok = self.headers.get("Host") in (
                    f"127.0.0.1:{app.port}", f"localhost:{app.port}")
                token = self.headers.get("X-Token", "")
                return host_ok and secrets.compare_digest(token, app.token)

            def do_GET(self):
                if self.path == "/":
                    self._send(200, UI_FILE.read_bytes(), "text/html; charset=utf-8")
                elif self.path == "/api/state" and self._authorized():
                    self._send(200, app.api_state())
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):
                routes = {"/api/login": app.api_login, "/api/scan": app.api_scan,
                          "/api/unsubscribe": app.api_unsubscribe,
                          "/api/logout": app.api_logout}
                route = routes.get(self.path)
                if not route or not self._authorized():
                    return self._send(404, {"error": "not found"})
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    if length > MAX_BODY:
                        raise ValueError("request too large")
                    body = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(body, dict):
                        raise ValueError("expected a JSON object")
                    self._send(200, route(body))
                except (MailError, ValueError) as exc:
                    self._send(400, {"error": str(exc)})

        return Handler
