"""Telegram media downloader with isolated private chats and optional public access."""
import contextlib
import hashlib
import hmac
import http.client
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit, urlunsplit
from urllib.request import Request, urlopen

LOG = logging.getLogger("mosaedi")
APP_VERSION = "1.2"
URL_RE = re.compile(r"https://[^\s<>]+", re.I)
HELP = ("أرسل رابط فيديو من تيك توك أو يوتيوب أو إنستغرام أو تويتر (X).\n"
        "رابط واحد لكل رسالة. الملفات حتى 45 ميجابايت، والفيديو حتى 10 دقائق.\n"
        "التنزيل للمقاطع العامة المتاحة دون تسجيل دخول. /help للمساعدة.")


class DownloadError(Exception):
    pass


class TelegramError(Exception):
    pass


def normalise_url(text):
    urls = URL_RE.findall(text)
    if len(urls) != 1:
        raise DownloadError("أرسل رابط فيديو واحدًا من المنصات المدعومة.")
    raw = urls[0].rstrip(".,!؟،؛)\"]}")
    if len(raw) > 2048:
        raise DownloadError("الرابط طويل جدًا.")
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or parts.username or parts.password or parts.port:
            raise ValueError()
    except ValueError:
        raise DownloadError("أرسل رابط HTTPS صالحًا من المنصات المدعومة.")
    path = parts.path
    query = ""
    valid = False
    if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}:
        if path == "/watch":
            video = parse_qs(parts.query).get("v", [""])[0]
            valid = bool(re.fullmatch(r"[\w-]{11}", video, re.ASCII))
            query = "v=" + video if valid else ""
        else:
            valid = bool(re.fullmatch(r"/(shorts|live)/[\w-]{11}/?", path, re.ASCII))
    elif host == "youtu.be":
        valid = bool(re.fullmatch(r"/[\w-]{11}/?", path, re.ASCII))
    elif host in {"tiktok.com", "www.tiktok.com", "m.tiktok.com"}:
        valid = bool(re.fullmatch(r"/@[\w.-]+/video/\d+/?|/t/[A-Za-z0-9]+/?", path))
    elif host in {"vm.tiktok.com", "vt.tiktok.com"}:
        valid = bool(re.fullmatch(r"/[A-Za-z0-9]+/?", path))
    elif host in {"instagram.com", "www.instagram.com"}:
        valid = bool(re.fullmatch(r"/(p|reel|reels)/[A-Za-z0-9_-]+/?", path))
    elif host in {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}:
        valid = bool(re.fullmatch(r"/[A-Za-z0-9_]+/status/\d+(/video/\d+)?/?|/i/status/\d+/?", path))
    if not valid:
        raise DownloadError("هذا ليس رابط فيديو مدعومًا. أرسل رابط المقطع نفسه.")
    return urlunsplit(("https", host, path, query, ""))


class Config:
    def __init__(self, environ=None):
        env = os.environ if environ is None else environ
        self.token = env.get("TELEGRAM_BOT_TOKEN", "")
        self.hook_key = env.get("WEBHOOK_PATH_SECRET", "")
        self.signing_secret = env.get("UPLOAD_POST_WEBHOOK_SECRET", "")
        self.profile = env.get("UPLOAD_POST_PROFILE", "default")
        self.owners = {int(x.strip()) for x in env.get("ALLOWED_TELEGRAM_USER_IDS", "").split(",") if x.strip()}
        self.public_access = env.get("PUBLIC_ACCESS", "false").lower() in {"true", "1", "yes"}
        self.public_downloads_per_hour = int(env.get("PUBLIC_DOWNLOADS_PER_HOUR", "3"))
        self.ad_smartlink = env.get("AD_SMARTLINK", "").strip()
        self.data_dir = Path(env.get("DATA_DIR", "data")).resolve()
        self.ytdlp = env.get("YTDLP_BIN", "yt-dlp")
        self.max_bytes = 45 * 1024 * 1024
        self.max_seconds = 600
        self.job_timeout = 240
        self.max_queue = 8
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", self.token):
            raise ValueError("Set TELEGRAM_BOT_TOKEN in the hosting service's secret settings")
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", self.hook_key):
            raise ValueError("Set WEBHOOK_PATH_SECRET to a random secret of at least 32 characters")
        if not self.owners or any(x <= 0 for x in self.owners):
            raise ValueError("Set ALLOWED_TELEGRAM_USER_IDS to the bot owner's numeric Telegram ID")
        if not 1 <= self.public_downloads_per_hour <= 20:
            raise ValueError("PUBLIC_DOWNLOADS_PER_HOUR must be between 1 and 20")
        if self.ad_smartlink:
            ad = urlsplit(self.ad_smartlink)
            if len(self.ad_smartlink) > 2048 or ad.scheme != "https" or not ad.hostname or ad.username or ad.password:
                raise ValueError("AD_SMARTLINK must be an HTTPS advertising URL without embedded credentials")
        self.bot_id = self.token.split(":", 1)[0]


def valid_signature(secret, headers, body, now=None):
    """Verify Upload-Post's documented signature using Python's standard library."""
    if not secret:
        return True  # The independently generated secret URL still authenticates every request.
    timestamp = headers.get("X-Upload-Post-Timestamp", "")
    try:
        if abs((time.time() if now is None else now) - int(timestamp)) > 300:
            return False
    except (ValueError, TypeError):
        return False
    signature = headers.get("X-Upload-Post-Signature", "")
    expected = "sha256=" + hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected)


class Telegram:
    def __init__(self, token):
        self.token = token

    def call(self, method, fields):
        request = Request("https://api.telegram.org/bot" + self.token + "/" + method,
                          data=json.dumps(fields).encode(), headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=30) as response:
                data = json.load(response)
            if not data.get("ok"):
                raise TelegramError("Telegram rejected the request")
            return data["result"]
        except Exception:
            # urllib exception text can contain the token-bearing URL; never expose it.
            raise TelegramError("Telegram request failed") from None

    def text(self, chat_id, text):
        return self.call("sendMessage", {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}})

    def advertisement(self, chat_id, url):
        return self.call("sendMessage", {
            "chat_id": chat_id,
            "text": "إعلان لدعم البوت. سيبدأ إرسال الفيديو بعد 5 ثوانٍ.",
            "link_preview_options": {"is_disabled": True},
            "reply_markup": {"inline_keyboard": [[{"text": "عرض الإعلان", "url": url}]]},
        })

    def file(self, chat_id, path, source):
        video = path.suffix.lower() == ".mp4"
        field = "video" if video else "document"
        boundary = "mosaedi-" + os.urandom(16).hex()
        fields = {"chat_id": str(chat_id), "caption": "تم التنزيل\n" + source}
        if video:
            fields["supports_streaming"] = "true"
        prefix = b""
        for key, value in fields.items():
            prefix += ("--" + boundary + '\r\nContent-Disposition: form-data; name="' + key + '"\r\n\r\n' + value + "\r\n").encode()
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        filename = "video" + path.suffix.lower()
        prefix += ("--" + boundary + '\r\nContent-Disposition: form-data; name="' + field + '"; filename="' + filename + '"\r\nContent-Type: ' + mime + "\r\n\r\n").encode()
        suffix = ("\r\n--" + boundary + "--\r\n").encode()
        connection = http.client.HTTPSConnection("api.telegram.org", timeout=120)
        try:
            method = "sendVideo" if video else "sendDocument"
            connection.putrequest("POST", "/bot" + self.token + "/" + method)
            connection.putheader("Content-Type", "multipart/form-data; boundary=" + boundary)
            connection.putheader("Content-Length", str(len(prefix) + path.stat().st_size + len(suffix)))
            connection.endheaders()
            connection.send(prefix)
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(65536), b""):
                    connection.send(chunk)
            connection.send(suffix)
            response = connection.getresponse()
            body = response.read(1024 * 1024)
            if response.status != 200 or not json.loads(body).get("ok"):
                raise TelegramError("Telegram file delivery failed")
        except Exception:
            # Do not retry an ambiguous file send automatically: Telegram has no send idempotency key.
            raise TelegramError("Telegram file delivery could not be confirmed") from None
        finally:
            connection.close()


def terminate(process):
    if process.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=3)


def download(config, url, folder):
    command = [config.ytdlp, "--ignore-config", "--no-playlist", "--playlist-items", "1",
               "--no-cache-dir", "--no-progress", "--no-warnings", "--no-colors",
               "--no-remote-components", "--js-runtimes", "node",
               "--retries", "1", "--fragment-retries", "1", "--socket-timeout", "20",
               "--max-filesize", str(config.max_bytes),
               "--match-filter", "!is_live & duration <=? " + str(config.max_seconds),
               "--format", "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[ext=mp4]/b",
               "--merge-output-format", "mp4", "--restrict-filenames",
               "--output", str(folder / "video.%(ext)s"), "--", url]
    log_path = folder / "extractor.log"
    started = time.monotonic()
    try:
        with log_path.open("wb") as log:
            process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=log, start_new_session=True)
            try:
                while process.poll() is None:
                    if time.monotonic() - started > config.job_timeout:
                        raise DownloadError("استغرق التنزيل وقتًا طويلًا. جرّب مقطعًا أقصر.")
                    used = sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())
                    if used > config.max_bytes * 3:
                        raise DownloadError("حجم المقطع أكبر من الحد المتاح. جرّب مقطعًا أصغر.")
                    time.sleep(0.25)
            finally:
                terminate(process)
        if process.returncode:
            raise DownloadError("تعذر تنزيل هذا الرابط. قد يكون خاصًا أو يحتاج تسجيل دخول، أو تغيّر دعم المنصة.")
        files = [p for p in folder.iterdir() if p.suffix.lower() in {".mp4", ".webm", ".mkv", ".mov"} and not p.is_symlink()]
        if len(files) != 1:
            raise DownloadError("لم يظهر فيديو قابل للإرسال. جرّب مقطعًا عامًا أقصر من 10 دقائق.")
        path = files[0]
        if not 0 < path.stat().st_size <= config.max_bytes:
            raise DownloadError("حجم الفيديو يتجاوز 45 ميجابايت. جرّب مقطعًا أصغر.")
        return path
    except FileNotFoundError:
        raise DownloadError("خدمة التنزيل غير جاهزة بعد.") from None


class Store:
    def __init__(self, folder):
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / "jobs.sqlite3"
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, chat_id INTEGER, kind TEXT, content TEXT, state TEXT DEFAULT 'queued', created REAL)")
            db.execute("UPDATE jobs SET state='queued' WHERE state='running'")

    def connect(self):
        return sqlite3.connect(str(self.path), timeout=10)

    def insert(self, key, chat_id, kind, content, maximum, user_limit=0):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT state FROM jobs WHERE id=?", (key,)).fetchone()
            if existing:
                return existing[0]
            now = time.time()
            if user_limit and kind == "download":
                active = db.execute("SELECT COUNT(*) FROM jobs WHERE chat_id=? AND kind='download' AND state IN ('queued','running')", (chat_id,)).fetchone()[0]
                recent = db.execute("SELECT COUNT(*) FROM jobs WHERE chat_id=? AND kind='download' AND created>?", (chat_id, now - 3600)).fetchone()[0]
                if active:
                    kind, content = "text", "لديك تنزيل قيد التنفيذ. انتظر وصوله ثم أرسل الرابط التالي."
                elif recent >= user_limit:
                    kind, content = "text", "وصلت إلى حد {} طلبات تنزيل خلال ساعة. جرّب لاحقًا.".format(user_limit)
            if user_limit and kind == "text":
                notices = db.execute("SELECT COUNT(*) FROM jobs WHERE chat_id=? AND kind='text' AND created>?", (chat_id, now - 60)).fetchone()[0]
                if notices >= 3:
                    db.execute("INSERT INTO jobs(id,chat_id,kind,content,state,created) VALUES (?,?,?,?,?,?)", (key, chat_id, "ignored", "", "ignored", now))
                    return "ignored"
            count = db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('queued','running')").fetchone()[0]
            if count >= maximum:
                return "full"
            db.execute("INSERT INTO jobs(id,chat_id,kind,content,created) VALUES (?,?,?,?,?)", (key, chat_id, kind, content, now))
            db.execute("DELETE FROM jobs WHERE state IN ('done','uncertain','ignored') AND created<?", (now - 7 * 86400,))
            return "queued"

    def claim(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id,chat_id,kind,content FROM jobs WHERE state='queued' ORDER BY created LIMIT 1").fetchone()
            if row:
                db.execute("UPDATE jobs SET state='running' WHERE id=?", (row[0],))
            return row

    def state(self, key):
        with self.connect() as db:
            row = db.execute("SELECT state FROM jobs WHERE id=?", (key,)).fetchone()
            return row[0] if row else None

    def finish(self, key, state="done"):
        with self.connect() as db:
            db.execute("UPDATE jobs SET state=? WHERE id=?", (state, key))


class Service:
    def __init__(self, config, telegram=None, downloader=download, start_worker=True, delay=time.sleep):
        self.config = config
        self.telegram = telegram or Telegram(config.token)
        self.downloader = downloader
        self.delay = delay
        self.store = Store(config.data_dir)
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.worker = None
        if start_worker:
            self.worker = threading.Thread(target=self.run, daemon=True)
            self.worker.start()

    def accept(self, payload, wait=6):
        config = self.config
        if payload.get("test") or payload.get("event") != "dm_received" or payload.get("platform") != "telegram":
            return 200
        if payload.get("profile_username") != config.profile or str(payload.get("account_id")) != config.bot_id or payload.get("business_connection_id"):
            return 200
        sender = payload.get("sender")
        message = payload.get("message")
        if not isinstance(sender, dict) or not isinstance(message, dict):
            return 400
        try:
            chat_id = int(sender.get("id", ""))
        except (ValueError, TypeError):
            return 400
        if chat_id <= 0:
            return 400
        if not config.public_access and chat_id not in config.owners:
            return 200
        message_id = str(message.get("id", ""))
        if not re.fullmatch(r"\d+", message_id):
            return 400
        text = message.get("text") or ""
        if not isinstance(text, str) or len(text) > 4096:
            return 400
        kind = "text"
        if text.split(" ", 1)[0].split("@", 1)[0] in {"/start", "/help"}:
            content = HELP
            if config.public_access:
                content += "\nالحد لكل مستخدم: {} طلبات تنزيل خلال ساعة، وتنزيل واحد قيد التنفيذ. تصل ملفاتك هنا في الخاص.".format(config.public_downloads_per_hour)
        else:
            try:
                content = normalise_url(text)
                kind = "download"
            except DownloadError as error:
                content = str(error)
        key = "{}:{}:{}".format(config.bot_id, chat_id, message_id)
        state = self.store.insert(key, chat_id, kind, content, config.max_queue,
                                  user_limit=config.public_downloads_per_hour if config.public_access else 0)
        if state == "full":
            return 429
        self.wake.set()
        if config.public_access or state == "ignored":
            # Acknowledge queued public requests promptly. Slow downloads must not
            # accumulate provider failures and pause all users' webhook deliveries.
            return 200
        end = time.monotonic() + wait
        while state not in {"done", "uncertain"} and time.monotonic() < end:
            time.sleep(0.05)
            state = self.store.state(key)
        # Upload-Post retries 503 deliveries. A completed retry is acknowledged without resending.
        return 200 if state in {"done", "uncertain"} else 503

    def run(self):
        while not self.stop.is_set():
            row = self.store.claim()
            if row is None:
                self.wake.wait(0.5)
                self.wake.clear()
                continue
            key, chat_id, kind, content = row
            state = "done"
            try:
                if kind == "text":
                    self.telegram.text(chat_id, content)
                else:
                    jobs_dir = self.config.data_dir / "temporary"
                    jobs_dir.mkdir(exist_ok=True)
                    with tempfile.TemporaryDirectory(prefix="job-", dir=str(jobs_dir)) as directory:
                        path = self.downloader(self.config, content, Path(directory))
                        if not 0 < path.stat().st_size <= self.config.max_bytes:
                            raise DownloadError("حجم الفيديو يتجاوز 45 ميجابايت. جرّب مقطعًا أصغر.")
                        if self.config.ad_smartlink:
                            self.telegram.advertisement(chat_id, self.config.ad_smartlink)
                            self.delay(5)
                        self.telegram.file(chat_id, path, content)
            except DownloadError as error:
                try:
                    self.telegram.text(chat_id, str(error))
                except TelegramError:
                    state = "uncertain"
            except TelegramError:
                state = "uncertain"
                LOG.warning("Telegram delivery outcome uncertain; automatic resend suppressed")
            except Exception:
                state = "uncertain"
                LOG.error("Job stopped after an internal error; no credentials or message contents logged")
                with contextlib.suppress(TelegramError):
                    self.telegram.text(chat_id, "حدث خطأ أثناء التنزيل. جرّب الرابط مجددًا بعد قليل.")
            self.store.finish(key, state)

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.worker:
            self.worker.join(timeout=self.config.job_timeout + 130)


def make_server(service, host="0.0.0.0", port=10000):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass  # Secret webhook paths must not enter access logs.

        def respond(self, status, payload):
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if status in {429, 503}:
                self.send_header("Retry-After", "30")
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(data)

        def do_GET(self):
            if self.path == "/healthz":
                ready = bool(shutil.which(service.config.ytdlp))
                self.respond(200 if ready else 503, {"ok": ready, "service": "mosaedi-downloader", "version": APP_VERSION, "access": "public" if service.config.public_access else "owner"})
            elif self.path == "/":
                self.respond(200, {"service": "mosaedi-downloader", "platforms": ["YouTube", "TikTok", "Instagram", "X"], "usage": "Send a video link to your Telegram bot", "access": "public" if service.config.public_access else "owner"})
            else:
                self.respond(404, {"ok": False})

        def do_POST(self):
            self.connection.settimeout(10)
            expected = "/hooks/" + service.config.hook_key
            if not hmac.compare_digest(self.path, expected):
                self.respond(404, {"ok": False})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.respond(400, {"ok": False})
                return
            if not 0 < length <= 65536:
                self.respond(413, {"ok": False})
                return
            if self.headers.get_content_type() != "application/json":
                self.respond(415, {"ok": False})
                return
            try:
                body = self.rfile.read(length)
                if len(body) != length or not valid_signature(service.config.signing_secret, self.headers, body):
                    self.respond(401, {"ok": False})
                    return
                payload = json.loads(body)
                if not isinstance(payload, dict):
                    raise ValueError()
                status = service.accept(payload)
                self.respond(status, {"ok": status == 200})
            except (ValueError, UnicodeError):
                self.respond(400, {"ok": False})
            except Exception:
                LOG.error("Webhook processing error; request content omitted")
                self.respond(503, {"ok": False})

    return ThreadingHTTPServer((host, port), Handler)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    config = Config()
    config.data_dir.mkdir(parents=True, exist_ok=True)
    # Old partial downloads are never reused after a service restart.
    shutil.rmtree(config.data_dir / "temporary", ignore_errors=True)
    service = Service(config)
    server = make_server(service, port=int(os.environ.get("PORT", "10000")))
    def stop(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    LOG.info("Downloader ready; access=%s; no user directory is exposed", "public" if config.public_access else "owner")
    try:
        server.serve_forever()
    finally:
        server.server_close()
        service.close()


if __name__ == "__main__":
    main()
