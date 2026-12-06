# Telegram Link Downloader Bot (private use)
# Configuration is read from a .env file as in .env.example).

import asyncio
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx
from dotenv import load_dotenv
from telegram import Update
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
# httpx logs every request URL at INFO level, which can leak tokens in URLs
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

DOWNLOAD_FOLDER = Path(os.getenv("DOWNLOAD_FOLDER", "downloads"))
DOWNLOAD_FOLDER.mkdir(parents=True, exist_ok=True)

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


async def download_file(url: str, dest: Path) -> None:
    """Stream a URL to disk, enforcing the size limit."""
    timeout = httpx.Timeout(30.0, read=60.0)
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
        async with client.stream("GET", url) as response:
            response.raise_for_status()

            length = response.headers.get("content-length")
            if length and length.isdigit() and int(length) > MAX_BYTES:
                raise FileTooLarge()

            total = 0
            with open(dest, "wb") as f:
                async for chunk in response.aiter_bytes(64 * 1024):
                    total += len(chunk)
                    if total > MAX_BYTES:
                        raise FileTooLarge()
                    f.write(chunk)


# ------------------------------------------------------------------ jobs ----
async def process_job(url: str, requested_name: str | None, update: Update) -> None:
    message = update.message
    workdir: Path | None = None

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

        # A private temp folder per job avoids filename collisions
        workdir = Path(tempfile.mkdtemp(prefix="job_", dir=DOWNLOAD_FOLDER))
        local_path = workdir / filename

        await message.reply_text(f"Downloading as: {filename}")
        await download_file(url, local_path)

        await message.reply_text("Download finished. Uploading to Telegram...")
        with open(local_path, "rb") as f:
            await message.reply_document(
                document=f,
                filename=filename,
                caption=filename,
                read_timeout=300,
                write_timeout=300,
                connect_timeout=30,
            )

    except FileTooLarge:
        await message.reply_text(
            f"Error: file is larger than the {MAX_FILE_MB} MB limit for bot uploads."
        )
    except httpx.HTTPStatusError as e:
        await message.reply_text(f"Error: the server responded with HTTP {e.response.status_code}.")
    except httpx.HTTPError as e:
        await message.reply_text(f"Error: download failed ({type(e).__name__}).")
    except Exception as e:
        logger.exception("Unexpected error while processing %s", url)
        await message.reply_text(f"Error: {e}")
    finally:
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
