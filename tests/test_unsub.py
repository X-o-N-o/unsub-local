import imaplib
import json
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

from unsub_local import mail
from unsub_local.server import App

from .fake_imap import FakeImap, sample_messages


def plain_connect(host, port):
    return imaplib.IMAP4(host, port, timeout=5)


class ParsingTests(unittest.TestCase):
    def test_one_click_needs_https_and_post_header(self):
        parsed = mail.parse_list_unsubscribe(
            "<mailto:a@b.example>,\r\n <https://x.example/u?id=1\r\n 23>",
            "List-Unsubscribe=One-Click")
        self.assertEqual(parsed["url"], "https://x.example/u?id=123")
        self.assertTrue(parsed["one_click"])
        self.assertEqual(parsed["mailto"], "mailto:a@b.example")
        self.assertFalse(mail.parse_list_unsubscribe("<https://x.example/u>")["one_click"])
        self.assertFalse(mail.parse_list_unsubscribe(
            "<http://x.example/u>", "List-Unsubscribe=One-Click")["one_click"])

    def test_group_key(self):
        self.assertEqual(mail.group_key("janine@news.wiso.de"), "wiso.de")
        self.assertEqual(mail.group_key("jonas@wiso.de"), "wiso.de")
        self.assertEqual(mail.group_key("deals@mail.shop.co.uk"), "shop.co.uk")
        self.assertEqual(mail.group_key("a@substack.com"), "a@substack.com")
        self.assertEqual(mail.group_key("someone@gmail.com"), "someone@gmail.com")

    def test_special_folders(self):
        folders = mail.parse_special_folders([
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Trash"',
            b'(\\HasNoChildren \\All) "/" "[Gmail]/All Mail"',
        ])
        self.assertEqual(folders, {"trash": '"[Gmail]/Trash"',
                                   "archive": '"[Gmail]/All Mail"'})
        by_name = mail.parse_special_folders([b'(\\HasNoChildren) "." "INBOX.Papierkorb"'])
        self.assertEqual(by_name, {"trash": '"INBOX.Papierkorb"'})

    def test_private_hosts_are_refused(self):
        for url in ("https://127.0.0.1/u", "https://192.168.1.1/u", "https://localhost/u"):
            with self.assertRaises(mail.MailError):
                mail.check_public_host(url)


class AccountTests(unittest.TestCase):
    def setUp(self):
        self.imap = FakeImap(sample_messages())
        self.addCleanup(self.imap.server_close)
        self.addCleanup(self.imap.shutdown)
        self.addCleanup(lambda: self.account.logout())
        self.account = mail.Account("127.0.0.1", self.imap.port, "me@mail.example",
                                    "app-pass", connect=plain_connect)
        self.account.scan(months=0)

    def test_scan_groups_by_sender(self):
        self.assertEqual(self.account.progress["state"], "done")
        senders = self.account.senders
        self.assertEqual(set(senders), {"news@shop.example", "hello@blog.example",
                                        "list@cafe.example"})
        shop = senders["news@shop.example"]
        self.assertEqual(shop["uids"], ["1", "2"])
        self.assertEqual(shop["subject"], "New deal")
        self.assertEqual(shop["unsub"]["url"], "https://shop.example/u/new")
        self.assertEqual(senders["list@cafe.example"]["name"], "Café")
        methods = {s["email"]: s["method"] for s in self.account.public_state()["senders"]}
        self.assertEqual(methods, {"news@shop.example": "one-click",
                                   "hello@blog.example": "link",
                                   "list@cafe.example": "email"})

    def test_one_click_then_trash(self):
        with mock.patch.object(mail, "post_one_click", return_value=200) as post:
            result = self.account.unsubscribe("news@shop.example")
        post.assert_called_once_with("https://shop.example/u/new")
        self.assertEqual(result[:2], ("done", "one-click"))
        self.account.cleanup("news@shop.example", "trash")
        self.assertEqual(self.imap.moved, {'"Trash"': ["1", "2"]})
        self.assertEqual(set(self.imap.messages), {"3", "4", "5"})

    def test_failed_one_click_falls_back_to_email(self):
        with mock.patch.object(mail, "post_one_click", return_value=500), \
                mock.patch.object(self.account, "_send_mailto") as send:
            result = self.account.unsubscribe("news@shop.example")
        send.assert_called_once_with("mailto:u@shop.example?subject=bye")
        self.assertEqual(result[:2], ("done", "email"))

    def test_plain_link_is_left_to_the_user(self):
        with mock.patch.object(mail, "post_one_click") as post:
            status, _, detail = self.account.unsubscribe("hello@blog.example")
        post.assert_not_called()
        self.assertEqual(status, "manual")
        self.assertIn("browser", detail)

    def test_mailto_message(self):
        with mock.patch.object(mail.smtplib, "SMTP_SSL") as smtp:
            self.account.unsubscribe("list@cafe.example")
        client = smtp.return_value.__enter__.return_value
        client.login.assert_called_once_with("me@mail.example", "app-pass")
        message = client.send_message.call_args[0][0]
        self.assertEqual(message["To"], "leave@cafe.example")
        self.assertEqual(message["Subject"], "unsubscribe")

    def test_logout_drops_password(self):
        self.account.logout()
        self.assertIsNone(self.account._password)
        self.assertEqual(self.account.senders, {})


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.imap = FakeImap(sample_messages())
        self.addCleanup(self.imap.server_close)
        self.addCleanup(self.imap.shutdown)
        self.addCleanup(lambda: self.account.logout())
        self.app = App()
        self.thread = threading.Thread(target=self.app.serve, daemon=True)
        self.thread.start()
        self.addCleanup(self.app.httpd.shutdown)
        account = mail.Account("127.0.0.1", self.imap.port, "me@mail.example",
                               "app-pass", connect=plain_connect)
        self.app.accounts[account.id] = account
        self.account = account

    def call(self, path, body=None, token=None, host=None):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.app.port}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            headers={"X-Token": self.app.token if token is None else token})
        if host:
            request.add_header("Host", host)
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read())

    def test_api_requires_token_and_local_host(self):
        for kwargs in ({"token": "wrong"}, {"host": "evil.example"}):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.call("/api/state", **kwargs)
            self.assertEqual(caught.exception.code, 404)

    def test_scan_unsubscribe_logout(self):
        self.call("/api/scan", {"account": self.account.id, "months": 0})
        for _ in range(100):
            state = self.call("/api/state")["accounts"][0]
            if state["scan"]["state"] != "running":
                break
            threading.Event().wait(0.05)
        self.assertEqual(state["scan"]["state"], "done")
        self.assertEqual(len(state["senders"]), 3)
        self.assertNotIn("app-pass", json.dumps(state))
        with mock.patch.object(mail, "post_one_click", return_value=202):
            result = self.call("/api/unsubscribe", {
                "account": self.account.id, "sender": "news@shop.example",
                "cleanup": "archive"})
        self.assertEqual(result["status"], "done")
        self.assertEqual(self.imap.moved, {'"Archive"': ["1", "2"]})
        self.call("/api/logout", {})
        self.thread.join(timeout=5)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual(self.app.accounts, {})


if __name__ == "__main__":
    unittest.main()
