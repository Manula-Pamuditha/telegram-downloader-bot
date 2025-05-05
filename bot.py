import os
import requests
import asyncio
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes, filters

BOT_TOKEN = 'YOUR_BOT_TOKEN'
DOWNLOAD_FOLDER = 'downloads'
os.makedirs(DOWNLOAD_FOLDER, exist_ok=True)

user_queues = {}

async def process_link(user_id, url, filename, update, context):
    try:
        if not filename:
            await update.message.reply_text("Error: Please provide a filename after the URL.")
            return

        # Ensure safe filename
        safe_filename = ''.join(c for c in filename if c.isalnum() or c in (' ', '.', '_')).rstrip()
        local_path = os.path.join(DOWNLOAD_FOLDER, safe_filename)

        await update.message.reply_text(f"Downloading and saving as `{safe_filename}`...", parse_mode='Markdown')

        # Download file
        with requests.get(url, stream=True, timeout=30) as r:
            r.raise_for_status()
            with open(local_path, 'wb') as f:
                for chunk in r.iter_content(chunk_size=8192):
                    f.write(chunk)

        # Upload to Telegram
        await update.message.reply_document(document=open(local_path, 'rb'), caption=safe_filename)

    except Exception as e:
        await update.message.reply_text(f"Error: {e}")
    finally:
        if os.path.exists(local_path):
            os.remove(local_path)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Send a message like this:\n\n<download link>\n<desired file name>\n\nExample:\nhttps://example.com/file.zip\nMy Zip File"
    )

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    lines = update.message.text.strip().split('\n')

    if len(lines) < 2:
        await update.message.reply_text("Error: You must provide the link and the filename (on two lines).")
        return

    url = lines[0].strip()
    filename = lines[1].strip()

    if user_id not in user_queues:
        user_queues[user_id] = asyncio.Queue()
        asyncio.create_task(queue_worker(user_id, context))

    await user_queues[user_id].put((url, filename, update))

async def queue_worker(user_id, context):
    while True:
        url, filename, update = await user_queues[user_id].get()
        await process_link(user_id, url, filename, update, context)
        user_queues[user_id].task_done()

if __name__ == '__main__':
    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    print("Bot running...")
    app.run_polling()
