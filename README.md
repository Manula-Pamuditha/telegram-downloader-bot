# Telegram Link Downloader Bot

A small private Telegram bot you run on your own computer. Send it a direct download link, and it downloads the file on your machine and uploads it back to you in Telegram as a document, so you don't have to download and re-upload files by hand.

It only works while the script is running, so you start it when you need it and stop it when you're done.

## How it works

1. You message your bot a link (and optionally a filename).
2. The script downloads the file to a temporary folder on your computer.
3. It uploads the file to the chat, then deletes the local copy.

Only the Telegram user IDs you list in `.env` can use the bot, so nobody else can use your bot (or your internet connection) even if they find it.

## Requirements

- Python 3.10 or newer
- A Telegram account

## Setup

### 1. Create your own bot

1. In Telegram, open a chat with [@BotFather](https://t.me/BotFather).
2. Send `/newbot` and follow the prompts (pick a name and a username ending in `bot`).
3. BotFather replies with a **bot token** that looks like `123456789:ABC...`. Keep it secret: anyone with it can control your bot.

### 2. Install the project

Put these files in a folder (`bot.py`, `requirements.txt`, `.env.example`), then open a terminal in it.

Create a virtual environment and install the dependencies:

**Windows (PowerShell):**
```powershell
python -m venv venv
venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

**macOS / Linux:**
```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 3. Configure

Copy the example config:

```bash
cp .env.example .env          # Windows: copy .env.example .env
```

Open `.env` and paste your token:

```
BOT_TOKEN=123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ
```

### 4. Find your Telegram user ID

1. Leave `ALLOWED_USER_IDS` empty for now and start the bot:
   ```bash
   python bot.py
   ```
2. In Telegram, open your new bot and send `/id`. It replies with your numeric ID.
3. Stop the bot (`Ctrl+C`), put the number in `.env`:
   ```
   ALLOWED_USER_IDS=123456789
   ```
   You can list several people, separated by commas.

### 5. Run it

```bash
python bot.py
```

When you see `Bot running...`, it's live. Leave the terminal open while you use it, and press `Ctrl+C` to stop.

Next time, you only need to activate the virtual environment again and run `python bot.py`.

## Usage

Send your bot a message with the link on the first line and an optional name on the second:

```
https://example.com/file.zip
My Zip File
```

- **With a name:** the file is sent as `My Zip File.zip`. If your name has no extension, the link's extension is added automatically.
- **Without a name:** just send the link, and the filename from the URL is used.
- **Several links:** send them one message at a time. They're queued and processed in order.

**Progress:** while a file is processed, the bot shows one status message that updates at 25%, 50%, 75% and 100% for the download, then again for the upload. The message is deleted when the upload finishes. If the server doesn't report a file size, it shows "Size unknown" instead of percentages.

**Original link:** every uploaded file has a clickable "Original link" in its caption.

**Direct mode:** for small files (up to `DIRECT_URL_MAX_MB`) sent without a custom name, the bot just hands Telegram the URL and Telegram fetches it, with no download or upload on your machine. Telegram keeps the URL's own filename in this mode, and if Telegram can't fetch the link the bot falls back to the normal download and upload.

Commands: `/start` or `/help` for instructions, `/id` to see your user ID.

## Settings (`.env`)

| Variable | Default | Description |
|---|---|---|
| `BOT_TOKEN` | (required) | Token from @BotFather |
| `ALLOWED_USER_IDS` | (empty) | Comma-separated Telegram user IDs allowed to use the bot |
| `MAX_FILE_MB` | `50` | Reject files larger than this |
| `DOWNLOAD_FOLDER` | `downloads` | Temporary folder, emptied after each upload |
| `DIRECT_URL_MAX_MB` | `20` | Files up to this size (with no custom name) are sent to Telegram as a plain URL; `0` disables |

## Limitations

- **50 MB limit:** Telegram's standard bot API only allows bots to upload files up to 50 MB. Larger files are rejected with an error. Raising this limit requires running your own Telegram Bot API server, which isn't covered here.
- **Direct links only:** the URL must point straight to the file. Pages that need a login, or links that open a download page first (e.g. many file-sharing sites), won't work.
- **Your computer must be on:** the bot runs only while the script is running.

## Troubleshooting

| Problem | Fix |
|---|---|
| `BOT_TOKEN is missing` | Make sure `.env` exists (not just `.env.example`) and contains your token |
| Bot says "Not authorized" | Send `/id`, add that number to `ALLOWED_USER_IDS`, and restart the bot |
| `InvalidToken` / unauthorized error on startup | The token is wrong or was revoked. Re-check it in @BotFather (`/mybots`) |
| "HTTP 403/404" error | The link is wrong, expired, or needs a login |
| Upload times out | Large files on slow connections can take a while. Try again, or check your upload speed |
| Bot doesn't respond at all | Check that the script is still running, and that you're messaging the right bot |

## Security notes

- Never share or commit your `.env` file (it's already in `.gitignore`). If your token leaks, revoke it in @BotFather with `/revoke`.
- Keep `ALLOWED_USER_IDS` set. Anyone on the list can make your computer fetch any URL, including addresses on your local network.
