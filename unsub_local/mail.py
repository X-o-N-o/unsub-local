"""IMAP scanning, unsubscribing and cleanup. Standard library only.

Nothing in this module writes to disk. Credentials live in the Account
object for the lifetime of the process and are dropped on logout.
"""

import email
import email.policy
import email.utils
import imaplib
import ipaddress
import re
import secrets
import smtplib
import socket
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta, timezone
from email.message import EmailMessage

# Large mailboxes produce long SEARCH responses.
imaplib._MAXLINE = 20_000_000

MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
FETCH_ITEMS = (
    "(BODY.PEEK[HEADER.FIELDS "
    "(FROM SUBJECT DATE LIST-UNSUBSCRIBE LIST-UNSUBSCRIBE-POST)])"
)
FOLDER_FALLBACKS = {
    "trash": ("trash", "deleted messages", "deleted items", "papierkorb",
              "gelöschte elemente"),
    "archive": ("archive", "archiv", "all mail", "alle nachrichten"),
}
# Domains shared by many unrelated senders. Their addresses are never grouped.
SHARED_DOMAINS = frozenset("""
gmail.com googlemail.com outlook.com hotmail.com live.com yahoo.com yahoo.de
icloud.com me.com aol.com gmx.de gmx.net gmx.at gmx.ch web.de t-online.de
freenet.de posteo.de mailbox.org proton.me protonmail.com
substack.com beehiiv.com ghost.io buttondown.email buttondown.com
medium.com mailchimpapp.net sendgrid.net convertkit.com kit.com
google.com googlegroups.com github.com
""".split())
SECOND_LEVEL = frozenset("co com org net ac gov edu".split())


def group_key(address):
    """The domain a sender is grouped under, or the address if it stands alone."""
    labels = address.rsplit("@", 1)[-1].split(".")
    two_part = len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in SECOND_LEVEL
    base = ".".join(labels[-3 if two_part else -2:])
    return address if base in SHARED_DOMAINS else base


ADDRESS_RE = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+$")


class MailError(Exception):
    pass


def chunks(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def parse_list_unsubscribe(value, post_value=""):
    """Extract the usable unsubscribe methods from the two list headers."""
    urls = [re.sub(r"\s+", "", u) for u in re.findall(r"<([^>]*)>", value or "")]
    web = next((u for u in urls if u.lower().startswith("https://")), None)
    if web is None:
        web = next((u for u in urls if u.lower().startswith("http://")), None)
    mailto = next((u for u in urls if u.lower().startswith("mailto:")), None)
    post = re.sub(r"\s+", "", post_value or "").lower()
    one_click = bool(web) and web.lower().startswith("https://") \
        and "list-unsubscribe=one-click" in post
    return {"url": web, "one_click": one_click, "mailto": mailto}


def parse_fetch(data):
    """Yield (uid, raw_headers) from an imaplib UID FETCH response."""
    for i, item in enumerate(data):
        if not isinstance(item, tuple):
            continue
        match = re.search(rb"UID (\d+)", item[0])
        if not match and i + 1 < len(data) and isinstance(data[i + 1], bytes):
            match = re.search(rb"UID (\d+)", data[i + 1])
        if match:
            yield match.group(1).decode(), item[1]


def parse_special_folders(list_lines):
    """Find trash and archive folders from an IMAP LIST response."""
    by_flag, by_name = {}, {}
    for line in list_lines:
        if not isinstance(line, bytes):
            continue
        match = re.match(r'\((?P<flags>[^)]*)\) (?P<delim>"[^"]*"|NIL) (?P<name>.+)',
                         line.decode("latin-1"))
        if not match:
            continue
        flags = match.group("flags").lower().split()
        raw = match.group("name").strip()
        if "\\noselect" in flags:
            continue
        if "\\trash" in flags:
            by_flag.setdefault("trash", raw)
        if "\\archive" in flags:
            by_flag.setdefault("archive", raw)
        if "\\all" in flags:
            by_flag.setdefault("all", raw)
        delim = match.group("delim").strip('"')
        plain = raw.strip('"')
        leaf = plain.rsplit(delim, 1)[-1] if delim and delim != "NIL" else plain
        by_name[leaf.lower()] = raw
    folders = {}
    for kind, names in FOLDER_FALLBACKS.items():
        found = by_flag.get(kind)
        if not found and kind == "archive":
            found = by_flag.get("all")
        if not found:
            found = next((by_name[n] for n in names if n in by_name), None)
        if found:
            folders[kind] = found
    return folders


def check_public_host(url):
    """Refuse unsubscribe URLs that point into the local network."""
    host = urllib.parse.urlsplit(url).hostname
    if not host:
        raise MailError("unsubscribe URL has no host")
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise MailError(f"cannot resolve {host}") from exc
    for info in infos:
        if not ipaddress.ip_address(info[4][0]).is_global:
            raise MailError(f"{host} is not a public address")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def post_one_click(url):
    """RFC 8058 one-click unsubscribe. Returns the HTTP status code."""
    check_public_host(url)
    request = urllib.request.Request(
        url,
        data=b"List-Unsubscribe=One-Click",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "unsub-local",
        },
        method="POST",
    )
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=20) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


def connect_imap(host, port):
    return imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(),
                             timeout=30)


def guess_smtp_host(imap_host):
    if imap_host.lower().startswith("imap."):
        return "smtp." + imap_host[5:]
    return imap_host


class Account:
    def __init__(self, host, port, user, password, smtp_host="", smtp_port=465,
                 connect=connect_imap):
        self.id = secrets.token_hex(4)
        self.host, self.user = host, user
        self.smtp_host = smtp_host or guess_smtp_host(host)
        self.smtp_port = smtp_port
        self._password = password
        self.lock = threading.Lock()
        self._logout_lock = threading.Lock()
        self._closed = False
        self.senders = {}
        self.progress = {"state": "idle", "done": 0, "total": 0, "error": ""}
        try:
            self.imap = connect(host, port)
            self.imap.login(user, password)
            _, caps = self.imap.capability()
            self.caps = caps[0].decode().upper().split()
            _, listing = self.imap.list()
            self.folders = parse_special_folders(listing)
        except (imaplib.IMAP4.error, OSError) as exc:
            raise MailError(f"login failed: {_text(exc)}") from exc

    # -- scanning ---------------------------------------------------------

    def scan(self, months=12, folder="INBOX"):
        self.progress = {"state": "running", "done": 0, "total": 0, "error": ""}
        senders = {}
        try:
            with self.lock:
                self._ok(self.imap.select(folder, readonly=True))
                uids = self._search(months)
                self.progress["total"] = len(uids)
                for batch in chunks(uids, 200):
                    _, data = self._ok(
                        self.imap.uid("FETCH", ",".join(batch), FETCH_ITEMS))
                    for uid, raw in parse_fetch(data):
                        _add_message(senders, uid, raw)
                    self.progress["done"] += len(batch)
            self.senders = senders
            self.folder = folder
            self.progress["state"] = "done"
        except (imaplib.IMAP4.error, OSError, MailError) as exc:
            self.progress.update(state="error", error=_text(exc))

    def _search(self, months):
        since = []
        if months:
            day = date.today() - timedelta(days=30 * months)
            since = ["SINCE", f"{day.day:02d}-{MONTHS[day.month - 1]}-{day.year}"]
        try:
            typ, data = self.imap.uid(
                "SEARCH", *since, "HEADER", "List-Unsubscribe", '""')
        except imaplib.IMAP4.error:
            typ = "NO"
        if typ != "OK":
            # Server cannot search by header: fetch everything, filter locally.
            typ, data = self._ok(self.imap.uid("SEARCH", *(since or ["ALL"])))
        return data[0].decode().split() if data and data[0] else []

    # -- unsubscribing ----------------------------------------------------

    def unsubscribe(self, sender_email):
        sender = self.senders[sender_email]
        methods = sender["unsub"]
        notes = []
        result = None
        if methods["one_click"]:
            try:
                status = post_one_click(methods["url"])
                if 200 <= status < 300:
                    result = ("done", "one-click", "")
                else:
                    notes.append(f"one-click request answered HTTP {status}")
            except (MailError, OSError) as exc:
                notes.append(f"one-click request failed: {_text(exc)}")
        if not result and methods["mailto"]:
            try:
                self._send_mailto(methods["mailto"])
                result = ("done", "email", "")
            except (MailError, OSError, smtplib.SMTPException, ValueError) as exc:
                notes.append(f"unsubscribe email failed: {_text(exc)}")
        if not result and methods["url"]:
            notes.append("open the link to finish in your browser")
            result = ("manual", "link", "; ".join(notes))
        if not result:
            result = ("failed", "", "; ".join(notes) or "no usable method")
        sender["status"], sender["method_used"], sender["detail"] = result
        return result

    def _send_mailto(self, mailto):
        parts = urllib.parse.urlsplit(mailto)
        to = urllib.parse.unquote(parts.path).split(",")[0].strip()
        if not ADDRESS_RE.match(to):
            raise MailError("invalid unsubscribe address")
        if not ADDRESS_RE.match(self.user):
            raise MailError("login name is not an email address")
        query = urllib.parse.parse_qs(parts.query)
        message = EmailMessage()
        message["From"] = self.user
        message["To"] = to
        message["Subject"] = query.get("subject", ["unsubscribe"])[0]
        message["Date"] = email.utils.formatdate(localtime=True)
        message["Message-ID"] = email.utils.make_msgid(
            domain=self.user.rsplit("@", 1)[-1])
        message.set_content(query.get("body", ["unsubscribe"])[0])
        context = ssl.create_default_context()
        if self.smtp_port == 465:
            smtp = smtplib.SMTP_SSL(self.smtp_host, 465, context=context, timeout=30)
        else:
            smtp = smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=30)
            smtp.starttls(context=context)
        with smtp as client:
            client.login(self.user, self._password)
            client.send_message(message)

    # -- cleanup ----------------------------------------------------------

    def cleanup(self, sender_email, mode):
        """Move all scanned mails of a sender to the trash or archive folder."""
        sender = self.senders[sender_email]
        target = self.folders.get(mode)
        if not target:
            raise MailError(f"no {mode} folder found on this server")
        try:
            with self.lock:
                self._ok(self.imap.select(self.folder, readonly=False))
                for batch in chunks(sender["uids"], 500):
                    ids = ",".join(batch)
                    if "MOVE" in self.caps:
                        self._ok(self.imap.uid("MOVE", ids, target))
                        continue
                    self._ok(self.imap.uid("COPY", ids, target))
                    self._ok(self.imap.uid("STORE", ids, "+FLAGS", "(\\Deleted)"))
                    if "UIDPLUS" in self.caps:
                        self._ok(self.imap.uid("EXPUNGE", ids))
                    else:
                        self._ok(self.imap.expunge())
        except (imaplib.IMAP4.error, OSError) as exc:
            raise MailError(_text(exc)) from exc
        sender["cleaned"] = mode

    # -- session ----------------------------------------------------------

    def logout(self):
        with self._logout_lock:
            if self._closed:
                return
            self._closed = True
        self._password = None
        self.senders = {}
        # Wait briefly for a running scan; if it does not finish, cut the
        # connection instead of sharing the socket between two threads.
        idle = self.lock.acquire(timeout=2)
        try:
            if idle:
                self.imap.logout()
            else:
                self.imap.shutdown()
        except (imaplib.IMAP4.error, OSError):
            pass
        finally:
            if idle:
                self.lock.release()

    def public_state(self):
        senders = []
        if self.progress["state"] != "running":
            for s in self.senders.values():
                m = s["unsub"]
                senders.append({
                    "email": s["email"], "name": s["name"], "count": len(s["uids"]),
                    "group": group_key(s["email"]),
                    "latest": s["latest"], "subject": s["subject"],
                    "method": "one-click" if m["one_click"]
                              else "email" if m["mailto"] else "link",
                    "url": m["url"] or "", "status": s["status"],
                    "detail": s["detail"], "cleaned": s["cleaned"],
                })
            senders.sort(key=lambda s: -s["count"])
        return {"id": self.id, "user": self.user, "host": self.host,
                "folders": sorted(self.folders), "scan": dict(self.progress),
                "senders": senders}

    @staticmethod
    def _ok(response):
        typ, data = response
        if typ != "OK":
            raise MailError(_text(data[0] if data else typ))
        return typ, data


def _text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _header(message, name):
    try:
        return str(message.get(name, "") or "")
    except Exception:  # malformed headers must never abort a scan
        return ""


def _add_message(senders, uid, raw):
    message = email.message_from_bytes(raw, policy=email.policy.default)
    methods = parse_list_unsubscribe(
        _header(message, "List-Unsubscribe"),
        _header(message, "List-Unsubscribe-Post"))
    if not (methods["url"] or methods["mailto"]):
        return
    name, address = email.utils.parseaddr(_header(message, "From"))
    address = address.lower()
    if "@" not in address:
        return
    try:
        when = email.utils.parsedate_to_datetime(_header(message, "Date"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        stamp = when.timestamp()
    except (TypeError, ValueError):
        stamp = 0
    sender = senders.setdefault(address, {
        "email": address, "name": name, "uids": [], "latest": -1, "subject": "",
        "unsub": methods, "status": "pending", "method_used": "", "detail": "",
        "cleaned": "",
    })
    sender["uids"].append(uid)
    if stamp > sender["latest"]:
        # The newest mail carries the most current unsubscribe link.
        sender.update(latest=stamp, subject=_header(message, "Subject"),
                      unsub=methods, name=name or sender["name"])
