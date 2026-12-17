# unsub-local

Log in to your mailbox, see every newsletter sender, unsubscribe with one
click (or all at once), log out. It runs on your own computer, stores nothing,
and has no dependencies beyond Python.

| Light | Dark |
|---|---|
| ![Light mode](docs/light.png) | ![Dark mode](docs/dark.png) |

## Run it

```bash
uvx --from git+https://github.com/X-o-N-o/unsub-local unsub-local
```

Or without installing anything:

```bash
git clone https://github.com/X-o-N-o/unsub-local
cd unsub-local
python3 -m unsub_local
```

Your browser opens a page served from `127.0.0.1`. It follows your system's
light or dark mode and has a button to switch. Add one or more accounts,
scan, unsubscribe, then press **Log out & quit**.

## Logging in

unsub-local speaks plain IMAP, so it works with any provider. Use an **app
password**, not your main password:

| Provider | IMAP server | Where to create an app password |
|---|---|---|
| Gmail | `imap.gmail.com` | Google Account → Security → App passwords (needs 2-step verification) |
| iCloud | `imap.mail.me.com` | account.apple.com → Sign-In and Security → App-Specific Passwords |
| Outlook.com | `outlook.office365.com` | Often blocks password logins; may not work |
| Others | see your provider's help | usually in the security settings |

Delete the app password afterwards if you want to be thorough.

## What it does

1. Searches the inbox for mails with a `List-Unsubscribe` header and groups
   them by sender domain, so `jane@acme.com` and `joe@news.acme.com` appear as
   one `acme.com` row that you can unfold. Unsubscribing a row unsubscribes
   every address in it. Shared domains such as `gmail.com` or `substack.com`
   are never merged. Only headers are fetched, never mail bodies, and mails are
   not marked as read.
2. For each sender you choose, it unsubscribes using the newest mail:
   - **one-click**: an RFC 8058 `POST` to the sender's unsubscribe URL.
   - **email**: sends the `mailto:` unsubscribe message through your
     provider's SMTP server.
   - **link**: the sender only offers a web page. unsub-local shows the link
     and you finish in your browser; it never clicks links for you.
3. Optionally moves that sender's scanned mails to the trash or the archive.

## Privacy and safety

- No server, no telemetry, no analytics. The only network connections are to
  your mail provider, to the unsubscribe URLs of senders you pick, and for
  sender logos (see below).
- Sender logos are loaded by your browser straight from each sender's own
  website (`apple-touch-icon.png` or `favicon.ico`), never through a
  third-party logo service. The sender's web server sees an anonymous icon
  request from your IP address. Untick **Sender logos** before scanning if
  you do not want that; senders then show a coloured initial instead.
- Passwords are held in memory only and dropped on logout. Nothing is written
  to disk: no config file, no cache, no log.
- The local page listens on `127.0.0.1` only and is protected by a random
  per-run token, so other websites and other local users cannot call it.
- Unsubscribe URLs must be public `https` addresses; redirects are not
  followed.
- The code is a few hundred lines of standard-library Python. Read it:
  `unsub_local/mail.py` and `unsub_local/server.py`.

## Limits

- Only the inbox is scanned.
- Senders without a `List-Unsubscribe` header (mostly spam) are not listed.
  Do not unsubscribe from real spam anyway; it confirms your address.
- A successful request means the sender accepted it. Some take a few days to
  stop sending.

## Development

```bash
python3 -m unittest discover -s tests -t .
```

The tests run against a small fake IMAP server and need no network.

## License

MIT
