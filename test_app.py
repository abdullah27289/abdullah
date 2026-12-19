import hashlib
import hmac
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app import Config, DownloadError, Service, TelegramError, make_server, normalise_url, valid_signature


def make_config(folder):
    return Config({
        "TELEGRAM_BOT_TOKEN": "123456:example_token_for_offline_tests",
        "ALLOWED_TELEGRAM_USER_IDS": "42",
        "WEBHOOK_PATH_SECRET": "a" * 48,
        "DATA_DIR": str(folder),
        "YTDLP_BIN": "python3",
    })


def event(message_id="1", sender="42", text="https://youtu.be/abcdefghijk"):
    return {"event": "dm_received", "platform": "telegram", "profile_username": "default",
            "account_id": "123456", "sender": {"id": sender}, "message": {"id": message_id, "text": text}}


class FakeTelegram:
    def __init__(self):
        self.messages = []
        self.files = []
        self.advertisements = []
        self.fail_upload = False

    def text(self, chat_id, text):
        self.messages.append((chat_id, text))

    def file(self, chat_id, path, source):
        self.files.append((chat_id, path.read_bytes(), source))
        if self.fail_upload:
            raise TelegramError("ambiguous upload")

    def advertisement(self, chat_id, url):
        self.advertisements.append((chat_id, url))


def fake_download(config, source, folder):
    path = folder / "video.mp4"
    path.write_bytes(b"small-test-video")
    return path


class URLTests(unittest.TestCase):
    def test_four_platforms_and_short_links(self):
        urls = [
            "https://www.youtube.com/watch?v=abcdefghijk&tracking=private",
            "https://youtu.be/abcdefghijk?si=tracking",
            "https://m.youtube.com/shorts/abcdefghijk",
            "https://www.tiktok.com/@example/video/123456789",
            "https://vm.tiktok.com/ABC123/",
            "https://www.instagram.com/reel/ABC123_xyz/",
            "https://x.com/example/status/123456789",
            "https://twitter.com/example/status/123456789/video/1",
        ]
        for url in urls:
            with self.subTest(url=url):
                result = normalise_url(url)
                self.assertNotIn("tracking", result)

    def test_rejects_arbitrary_urls_and_misleading_domains(self):
        urls = [
            "http://www.youtube.com/watch?v=abcdefghijk",
            "https://youtube.com.evil.invalid/watch?v=abcdefghijk",
            "https://youtube.com@evil.invalid/watch?v=abcdefghijk",
            "https://user@youtube.com/watch?v=abcdefghijk",
            "https://www.youtube.com:443/watch?v=abcdefghijk",
            "https://127.0.0.1/private",
            "https://instagram.com/accounts/login",
            "https://x.com/settings/password",
            "https://youtu.be/not-a-video-id",
            "https://www.youtube.com/watch?v=abcdefghijk https://x.com/example/status/123",
            "no link",
        ]
        for url in urls:
            with self.subTest(url=url):
                with self.assertRaises(DownloadError):
                    normalise_url(url)


class SignatureTests(unittest.TestCase):
    def test_signature_and_timestamp(self):
        body = b'{"event":"dm_received"}'
        stamp = "1000"
        sig = "sha256=" + hmac.new(b"secret", stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        headers = {"X-Upload-Post-Timestamp": stamp, "X-Upload-Post-Signature": sig}
        self.assertTrue(valid_signature("secret", headers, body, now=1001))
        self.assertFalse(valid_signature("wrong", headers, body, now=1001))
        self.assertFalse(valid_signature("secret", headers, body + b" ", now=1001))
        self.assertFalse(valid_signature("secret", headers, body, now=1400))
        self.assertFalse(valid_signature("secret", {}, body, now=1001))


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        self.config = make_config(self.folder)
        self.telegram = FakeTelegram()
        self.service = Service(self.config, self.telegram, fake_download)

    def tearDown(self):
        self.service.close()
        self.tmp.cleanup()

    def test_download_and_duplicate_delivery_upload_once(self):
        self.assertEqual(self.service.accept(event(), wait=2), 200)
        self.assertEqual(self.service.accept(event(), wait=2), 200)
        self.assertEqual(len(self.telegram.files), 1)
        self.assertEqual(self.telegram.files[0][0], 42)
        self.assertEqual(self.telegram.files[0][1], b"small-test-video")
        self.assertEqual(list((self.folder / "temporary").iterdir()), [])

    def test_unknown_user_and_other_profile_do_nothing(self):
        self.assertEqual(self.service.accept(event(sender="999"), wait=0), 200)
        other = event()
        other["profile_username"] = "another_profile"
        self.assertEqual(self.service.accept(other, wait=0), 200)
        other = event()
        other["account_id"] = "999999"
        self.assertEqual(self.service.accept(other, wait=0), 200)
        business = event()
        business["business_connection_id"] = "not-a-private-bot-chat"
        self.assertEqual(self.service.accept(business, wait=0), 200)
        self.assertEqual(self.telegram.files, [])
        self.assertEqual(self.telegram.messages, [])

    def test_start_and_invalid_links_have_explanatory_replies(self):
        self.assertEqual(self.service.accept(event(text="/start"), wait=2), 200)
        self.assertIn("تويتر", self.telegram.messages[-1][1])
        self.assertEqual(self.service.accept(event(message_id="2", text="https://evil.invalid/video"), wait=2), 200)
        self.assertIn("رابط", self.telegram.messages[-1][1])
        self.assertEqual(self.telegram.files, [])

    def test_over_limit_download_is_not_uploaded_and_is_cleaned(self):
        self.config.max_bytes = 4
        self.assertEqual(self.service.accept(event(), wait=2), 200)
        self.assertEqual(self.telegram.files, [])
        self.assertIn("45", self.telegram.messages[-1][1])
        self.assertEqual(list((self.folder / "temporary").iterdir()), [])

    def test_ambiguous_upload_is_not_repeated_on_retry(self):
        self.telegram.fail_upload = True
        self.assertEqual(self.service.accept(event(), wait=2), 200)
        self.assertEqual(self.service.accept(event(), wait=2), 200)
        self.assertEqual(len(self.telegram.files), 1)
        self.assertEqual(self.service.store.state("123456:42:1"), "uncertain")
        self.assertEqual(list((self.folder / "temporary").iterdir()), [])

    def test_pending_jobs_request_webhook_retry_then_acknowledge(self):
        self.service.close()
        self.service = Service(self.config, self.telegram, fake_download, start_worker=False)
        self.assertEqual(self.service.accept(event(), wait=0), 503)
        self.assertEqual(self.service.accept(event(), wait=0), 503)
        row = self.service.store.claim()
        self.assertIsNotNone(row)
        self.assertIsNone(self.service.store.claim())
        self.service.store.finish(row[0])
        self.assertEqual(self.service.accept(event(), wait=0), 200)

    def test_bounded_queue(self):
        self.service.close()
        self.service = Service(self.config, self.telegram, fake_download, start_worker=False)
        self.config.max_queue = 1
        self.assertEqual(self.service.accept(event(), wait=0), 503)
        self.assertEqual(self.service.accept(event(message_id="2"), wait=0), 429)


class HTTPTests(unittest.TestCase):
    def test_private_webhook_round_trip_and_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            config = make_config(Path(directory))
            telegram = FakeTelegram()
            service = Service(config, telegram, fake_download)
            server = make_server(service, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = "http://127.0.0.1:" + str(server.server_port)
            try:
                with urlopen(base + "/healthz") as response:
                    self.assertTrue(json.load(response)["ok"])
                data = json.dumps(event()).encode()
                for _ in range(2):
                    request = Request(base + "/hooks/" + config.hook_key, data=data, headers={"Content-Type": "application/json"})
                    with urlopen(request) as response:
                        self.assertEqual(response.status, 200)
                self.assertEqual(len(telegram.files), 1)
                with self.assertRaises(HTTPError) as error:
                    urlopen(Request(base + "/hooks/wrong", data=data, headers={"Content-Type": "application/json"}))
                self.assertEqual(error.exception.code, 404)
                config.signing_secret = "now-required"
                with self.assertRaises(HTTPError) as error:
                    urlopen(Request(base + "/hooks/" + config.hook_key, data=data, headers={"Content-Type": "application/json"}))
                self.assertEqual(error.exception.code, 401)
            finally:
                server.shutdown()
                server.server_close()
                service.close()
                thread.join(timeout=2)


class PublicAccessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = make_config(Path(self.tmp.name))
        self.config.public_access = True
        self.telegram = FakeTelegram()
        self.service = Service(self.config, self.telegram, fake_download)

    def tearDown(self):
        self.service.close()
        self.tmp.cleanup()

    def completed(self, chat_id, message_id, timeout=3):
        deadline = time.monotonic() + timeout
        key = "123456:{}:{}".format(chat_id, message_id)
        while time.monotonic() < deadline:
            if self.service.store.state(key) in {"done", "uncertain", "ignored"}:
                return
            time.sleep(0.02)
        self.fail("The test job did not finish")

    def test_other_users_receive_only_their_own_files(self):
        first = "https://youtu.be/abcdefghijk"
        second = "https://youtu.be/lmnopqrstuv"
        self.assertEqual(self.service.accept(event(sender="43", text=first)), 200)
        self.assertEqual(self.service.accept(event(sender="44", text=second)), 200)
        self.completed(43, 1)
        self.completed(44, 1)
        sent = {chat_id: source for chat_id, _, source in self.telegram.files}
        self.assertEqual(sent, {43: first, 44: second})
        self.assertEqual(self.telegram.messages, [])
        self.assertEqual(list((self.config.data_dir / "temporary").iterdir()), [])

    def test_public_redelivery_is_acknowledged_without_duplicate_upload(self):
        payload = event(sender="43")
        self.assertEqual(self.service.accept(payload), 200)
        self.assertEqual(self.service.accept(payload), 200)
        self.completed(43, 1)
        self.assertEqual(len(self.telegram.files), 1)

    def test_only_one_pending_download_per_person(self):
        self.service.close()
        self.service = Service(self.config, self.telegram, fake_download, start_worker=False)
        self.assertEqual(self.service.accept(event(sender="43", message_id="1")), 200)
        self.assertEqual(self.service.accept(event(sender="43", message_id="2")), 200)
        download_job = self.service.store.claim()
        self.assertEqual(download_job[2], "download")
        self.service.store.finish(download_job[0])
        notice_job = self.service.store.claim()
        self.assertEqual(notice_job[2], "text")
        self.assertIn("قيد التنفيذ", notice_job[3])

    def test_hourly_limit_applies_separately_to_each_user(self):
        self.config.public_downloads_per_hour = 2
        for message_id in ["1", "2", "3"]:
            self.assertEqual(self.service.accept(event(sender="43", message_id=message_id)), 200)
            self.completed(43, message_id)
        self.assertEqual(len(self.telegram.files), 2)
        self.assertIn("حد 2", self.telegram.messages[-1][1])
        self.service.accept(event(sender="44", message_id="1"))
        self.completed(44, 1)
        self.assertEqual(self.telegram.files[-1][0], 44)

    def test_help_spam_is_bounded(self):
        self.service.close()
        self.service = Service(self.config, self.telegram, fake_download, start_worker=False)
        for message_id in ["1", "2", "3", "4"]:
            self.assertEqual(self.service.accept(event(sender="43", message_id=message_id, text="/help")), 200)
        self.assertEqual(self.service.store.state("123456:43:4"), "ignored")

    def test_five_second_ad_is_before_the_file_and_stays_in_its_chat(self):
        self.service.close()
        self.config.ad_smartlink = "https://example.org/sponsored-offer"
        order = []
        telegram = self.telegram
        original_file = telegram.file
        def advertisement(chat_id, url):
            order.append(("advertisement", chat_id, url))
        def deliver(chat_id, path, source):
            order.append(("file", chat_id))
            original_file(chat_id, path, source)
        telegram.advertisement = advertisement
        telegram.file = deliver
        self.service = Service(self.config, telegram, fake_download, delay=lambda seconds: order.append(("delay", seconds)))
        self.service.accept(event(sender="43"))
        self.completed(43, 1)
        self.assertEqual(order, [("advertisement", 43, self.config.ad_smartlink), ("delay", 5), ("file", 43)])
        self.assertEqual(telegram.files[0][0], 43)

    def test_no_ad_or_delay_without_publisher_link(self):
        waits = []
        self.service.delay = lambda seconds: waits.append(seconds)
        self.service.accept(event(sender="43"))
        self.completed(43, 1)
        self.assertEqual(self.telegram.advertisements, [])
        self.assertEqual(waits, [])

    def test_http_status_exposes_no_user_directory(self):
        server = make_server(self.service, host="127.0.0.1", port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = "http://127.0.0.1:" + str(server.server_port)
        try:
            with urlopen(base + "/") as response:
                body = json.load(response)
                self.assertEqual(body["access"], "public")
                self.assertTrue(set(body).isdisjoint({"users", "members", "owners", "names", "chat_ids"}))
            with self.assertRaises(HTTPError) as error:
                urlopen(base + "/users")
            self.assertEqual(error.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
