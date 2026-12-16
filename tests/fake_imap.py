"""A tiny in-process IMAP server, just enough to exercise unsub-local."""

import re
import socketserver
import threading

LIST = [
    b'* LIST (\\HasNoChildren) "/" "INBOX"',
    b'* LIST (\\HasNoChildren \\Trash) "/" "Trash"',
    b'* LIST (\\HasNoChildren \\Archive) "/" "Archive"',
]


class FakeImap(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, messages, capabilities="IMAP4rev1 MOVE UIDPLUS"):
        super().__init__(("127.0.0.1", 0), Handler)
        self.messages = dict(messages)   # uid (str) -> raw header bytes
        self.capabilities = capabilities
        self.moved = {}                  # folder -> [uids]
        self.password = None
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def port(self):
        return self.server_address[1]


class Handler(socketserver.StreamRequestHandler):
    def send(self, *lines):
        for line in lines:
            self.wfile.write(line + b"\r\n")

    def handle(self):
        server = self.server
        self.send(b"* OK fake imap ready")
        for raw in self.rfile:
            tag, _, rest = raw.decode().strip().partition(" ")
            command, _, args = rest.partition(" ")
            command = command.upper()
            if command == "UID":
                sub, _, args = args.partition(" ")
                command = "UID " + sub.upper()
            ok = f"{tag} OK done".encode()
            if command == "CAPABILITY":
                self.send(f"* CAPABILITY {server.capabilities}".encode(), ok)
            elif command == "LOGIN":
                server.password = args.split(" ", 1)[1].strip('"')
                self.send(ok)
            elif command == "LIST":
                self.send(*LIST, ok)
            elif command in ("SELECT", "EXAMINE"):
                self.send(f"* {len(server.messages)} EXISTS".encode(), ok)
            elif command == "UID SEARCH":
                uids = [u for u, m in server.messages.items()
                        if b"list-unsubscribe:" in m.lower() or "HEADER" not in args]
                self.send(("* SEARCH " + " ".join(uids)).encode(), ok)
            elif command == "UID FETCH":
                for n, uid in enumerate(args.split(" ")[0].split(","), 1):
                    body = server.messages[uid]
                    self.wfile.write(
                        f"* {n} FETCH (UID {uid} BODY[HEADER.FIELDS (FROM)] "
                        f"{{{len(body)}}}\r\n".encode() + body + b")\r\n")
                self.send(ok)
            elif command == "UID MOVE":
                ids, folder = args.split(" ", 1)
                for uid in ids.split(","):
                    del server.messages[uid]
                    server.moved.setdefault(folder, []).append(uid)
                self.send(ok)
            elif command == "LOGOUT":
                self.send(b"* BYE", ok)
                return
            else:
                self.send(f"{tag} BAD unknown {command}".encode())


def header(sender, subject, date, unsubscribe=None, one_click=False):
    lines = [f"From: {sender}", f"Subject: {subject}", f"Date: {date}"]
    if unsubscribe:
        lines.append(f"List-Unsubscribe: {unsubscribe}")
    if one_click:
        lines.append("List-Unsubscribe-Post: List-Unsubscribe=One-Click")
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


def sample_messages():
    return {
        "1": header("Shop News <news@shop.example>", "Old deal",
                    "Mon, 02 Nov 2026 10:00:00 +0000",
                    "<https://shop.example/u/old>", True),
        "2": header("Shop News <news@shop.example>", "New deal",
                    "Tue, 01 Dec 2026 10:00:00 +0000",
                    "<mailto:u@shop.example?subject=bye>, <https://shop.example/u/new>",
                    True),
        "3": header("Blog <hello@blog.example>", "Weekly",
                    "Wed, 02 Dec 2026 10:00:00 +0000", "<https://blog.example/unsub>"),
        "4": header("A Friend <friend@mail.example>", "Lunch?",
                    "Thu, 03 Dec 2026 10:00:00 +0000"),
        "5": header("=?utf-8?q?Caf=C3=A9?= <list@cafe.example>", "Menu",
                    "Fri, 04 Dec 2026 10:00:00 +0000", "<mailto:leave@cafe.example>"),
    }
