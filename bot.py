"""
Telegram Link Downloader Bot (private use)

Send the bot a direct download link (and optionally a filename). It downloads
the file on your machine, uploads it to the chat as a Telegram document with a
link back to the original URL, then deletes the local copy.

While working, it shows one status message that updates at 25/50/75/100% for
the download and again for the upload, and removes that message when finished.

Configuration is read from a .env file (see .env.example).
"""

import asyncio
import html
import logging
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx
from dotenv import load_dotenv
from telegram import Update
from telegram.error import TelegramError
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO,
)
# httpx logs every request URL at INFO level, which would leak the bot token
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("downloader-bot")

# ---------------------------------------------------------------- config ----
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ALLOWED_USER_IDS = {
    int(x)
    for x in re.split(r"[,\s]+", os.getenv("ALLOWED_USER_IDS", ""))
    if x.strip().isdigit()
}
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "50"))  # Telegram Bot API upload limit
MAX_BYTES = MAX_FILE_MB * 1024 * 1024

# Small files without a custom name can be handed to Telegram as a plain URL
# (Telegram fetches it itself, no download/upload on your machine).
# Telegram only allows this up to 20 MB. Set to 0 to disable.
DIRECT_URL_MAX_MB = int(os.getenv("DIRECT_URL_MAX_MB", "20"))
DIRECT_URL_MAX_BYTES = DIRECT_URL_MAX_MB * 1024 * 1024

DOWNLOAD_FOLDER = Path(os.getenv("DOWNLOAD_FOLDER", "downloads"))
DOWNLOAD_FOLDER.mkdir(parents=True, exist_ok=True)

API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"

# One queue (and one worker task) per user: a user's jobs run one at a time,
# different users run concurrently.
user_queues: dict[int, asyncio.Queue] = {}


class FileTooLarge(Exception):
    pass


# --------------------------------------------------------------- helpers ----
def is_allowed(update: Update) -> bool:
    user = update.effective_user
    return user is not None and user.id in ALLOWED_USER_IDS


def sanitize_filename(name: str) -> str:
    """Strip path components and unsafe characters from a filename."""
    name = os.path.basename(name.strip().replace("\\", "/"))
    name = re.sub(r"[^\w\s.\-()]", "", name)  # \w keeps unicode letters/digits
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:150]


def filename_from_url(url: str) -> str:
    return unquote(Path(urlparse(url).path).name)


def build_filename(url: str, requested: str | None) -> str | None:
    """Use the requested name if given, else the name from the URL.
    If the requested name has no extension, borrow the one from the URL."""
    url_name = sanitize_filename(filename_from_url(url))
    name = sanitize_filename(requested) if requested else url_name
    if not name:
        return None
    if not Path(name).suffix and Path(url_name).suffix:
        name += Path(url_name).suffix
    return name


def valid_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def build_caption(filename: str, url: str) -> str:
    """HTML caption: filename + a clickable link to the original download URL.
    (The href doesn't count toward Telegram's 1024-character caption limit.)"""
    return f'{html.escape(filename)}\n<a href="{html.escape(url, quote=True)}">Original link</a>'


async def safe_edit(msg, text: str) -> None:
    """Edit a message, never letting a failed edit break the job."""
    try:
        await msg.edit_text(text)
    except TelegramError as e:
        logger.debug("Status edit failed: %s", e)


class StageReporter:
    """Edits one status message at 25 / 50 / 75 / 100 %."""

    def __init__(self, status, title: str, filename: str):
        self.status = status
        self.title = title
        self.filename = filename
        self.last = 0
        self.unknown_shown = False

    def _text(self, body: str) -> str:
        return f"{self.title}\n{self.filename}\n{body}"

    async def start(self) -> None:
        self.last = 0
        await safe_edit(self.status, self._text("Progress: 0%"))

    async def update(self, done: int, total: int | None) -> None:
        if not total:  # server didn't tell us the size, so no percentages
            if not self.unknown_shown:
                self.unknown_shown = True
                await safe_edit(self.status, self._text("Size unknown, please wait..."))
            return
        stage = min(done * 100 // total, 100) // 25 * 25
        if stage > self.last:
            self.last = stage
            await safe_edit(self.status, self._text(f"Progress: {stage}%"))

    async def finish(self) -> None:
        if self.last < 100:
            self.last = 100
            await safe_edit(self.status, self._text("Progress: 100%"))


async def get_remote_size(url: str) -> int | None:
    """Ask the server how big the file is (None if it won't say)."""
    try:
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=httpx.Timeout(10.0)
        ) as client:
            r = await client.head(url)
        length = r.headers.get("content-length")
        if r.status_code < 400 and length and length.isdigit():
            return int(length)
    except httpx.HTTPError:
        pass
    return None


async def download_file(url: str, dest: Path, on_progress) -> None:
    """Stream a URL to disk, enforcing the size limit and reporting progress."""
    timeout = httpx.Timeout(30.0, read=60.0)
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
        async with client.stream("GET", url) as response:
            response.raise_for_status()

            length = response.headers.get("content-length")
            total = int(length) if length and length.isdigit() else None
            if total and total > MAX_BYTES:
                raise FileTooLarge()

            done = 0
            with open(dest, "wb") as f:
                async for chunk in response.aiter_bytes(64 * 1024):
                    done += len(chunk)
                    if done > MAX_BYTES:
                        raise FileTooLarge()
                    f.write(chunk)
                    await on_progress(done, total)


async def upload_document(chat_id: int, path: Path, filename: str, caption: str, on_progress) -> None:
    """Upload a file through the Bot API's sendDocument, streaming the body so
    we can report how many bytes have been sent."""
    boundary = uuid.uuid4().hex

    def field(name: str, value) -> bytes:
        return (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
        ).encode("utf-8")

    fields = field("chat_id", chat_id) + field("caption", caption) + field("parse_mode", "HTML")
    file_head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="document"; '
        f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    size = path.stat().st_size

    async def body():
        yield fields
        yield file_head
        sent = 0
        with open(path, "rb") as f:
            while chunk := f.read(64 * 1024):
                yield chunk
                sent += len(chunk)
                await on_progress(sent, size)
        yield tail

    headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(len(fields) + len(file_head) + size + len(tail)),
    }
    timeout = httpx.Timeout(30.0, read=300.0, write=300.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(f"{API_BASE}/sendDocument", content=body(), headers=headers)

    try:
        data = resp.json()
    except ValueError:
        raise RuntimeError(f"Telegram returned HTTP {resp.status_code}")
    if not data.get("ok"):
        raise RuntimeError(data.get("description", "upload failed"))


# ------------------------------------------------------------------ jobs ----
async def process_job(url: str, requested_name: str | None, update: Update) -> None:
    message = update.message
    workdir: Path | None = None
    status = None

    try:
        if not valid_url(url):
            await message.reply_text("Error: the first line must be a valid http(s) link.")
            return

        filename = build_filename(url, requested_name)
        if not filename:
            await message.reply_text(
                "Error: couldn't work out a filename. Add one on the second line."
            )
            return

        caption = build_caption(filename, url)
        status = await message.reply_text("Preparing your file...")

        # Shortcut: let Telegram fetch small files itself. Telegram uses the
        # URL's own filename, so this is skipped when you asked for a custom name.
        if not requested_name and DIRECT_URL_MAX_BYTES > 0:
            size = await get_remote_size(url)
            if size is not None and size <= DIRECT_URL_MAX_BYTES:
                await safe_edit(status, "Asking Telegram to fetch the file directly...")
                try:
                    await message.reply_document(
                        document=url, caption=caption, parse_mode="HTML"
                    )
                    return
                except TelegramError as e:
                    logger.info("Direct send failed (%s), falling back to download", e)

        workdir = Path(tempfile.mkdtemp(prefix="job_", dir=DOWNLOAD_FOLDER))
        local_path = workdir / filename

        down = StageReporter(status, "Your file is being downloaded...", filename)
        await down.start()
        await download_file(url, local_path, down.update)
        await down.finish()

        up = StageReporter(status, "Your file is being uploaded...", filename)
        await up.start()
        await upload_document(message.chat_id, local_path, filename, caption, up.update)
        await up.finish()

    except FileTooLarge:
        await message.reply_text(
            f"Error: file is larger than the {MAX_FILE_MB} MB limit for bot uploads."
        )
    except httpx.HTTPStatusError as e:
        await message.reply_text(f"Error: the server responded with HTTP {e.response.status_code}.")
    except httpx.HTTPError as e:
        await message.reply_text(f"Error: transfer failed ({type(e).__name__}).")
    except Exception as e:
        logger.exception("Unexpected error while processing %s", url)
        await message.reply_text(f"Error: {e}")
    finally:
        if status is not None:
            try:
                await status.delete()
            except TelegramError:
                pass
        if workdir is not None:
            shutil.rmtree(workdir, ignore_errors=True)


async def queue_worker(user_id: int) -> None:
    queue = user_queues[user_id]
    while True:
        url, name, update = await queue.get()
        try:
            await process_job(url, name, update)
        except Exception:
            logger.exception("Worker error for user %s", user_id)
        finally:
            queue.task_done()


# -------------------------------------------------------------- handlers ----
async def id_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Open to everyone: lets you find the ID to put in ALLOWED_USER_IDS."""
    await update.message.reply_text(f"Your Telegram user ID is: {update.effective_user.id}")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        await update.message.reply_text(
            "You're not authorized to use this bot. "
            "Send /id and add the number to ALLOWED_USER_IDS in .env."
        )
        return

    await update.message.reply_text(
        "Send a message like this:\n\n"
        "<download link>\n"
        "<desired file name>   (optional)\n\n"
        "Example:\n"
        "https://example.com/file.zip\n"
        "My Zip File\n\n"
        "If you skip the name, the one from the link is used. "
        "If your name has no extension, the link's extension is added."
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        await update.message.reply_text("Not authorized. Send /id to get your user ID.")
        return

    lines = [line.strip() for line in update.message.text.splitlines() if line.strip()]
    if not lines:
        return

    url = lines[0]
    name = lines[1] if len(lines) > 1 else None
    user_id = update.effective_user.id

    if user_id not in user_queues:
        user_queues[user_id] = asyncio.Queue()
        asyncio.create_task(queue_worker(user_id))

    queue = user_queues[user_id]
    if not queue.empty():
        await update.message.reply_text(f"Queued (position {queue.qsize() + 1}).")
    await queue.put((url, name, update))


# ------------------------------------------------------------------ main ----
def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit(
            "BOT_TOKEN is missing. Copy .env.example to .env and fill it in."
        )

    if not ALLOWED_USER_IDS:
        logger.warning(
            "ALLOWED_USER_IDS is empty: the bot will only answer /id. "
            "Run it, send /id to your bot, then add the number to .env."
        )

    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("id", id_command))
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info("Bot running... (Ctrl+C to stop)")
    app.run_polling()


if __name__ == "__main__":
    main()
