import asyncio
import logging
import os
import re
import secrets
import sys
from threading import Thread

from dotenv import load_dotenv
from flask import Flask
from pymongo import MongoClient
from pymongo.errors import PyMongoError
from pyrogram import Client, enums, filters
from pyrogram.errors import MessageNotModified, UserNotParticipant
from pyrogram.types import (CallbackQuery, InlineKeyboardButton,
                            InlineKeyboardMarkup, LinkPreviewOptions, Message)

# --- Basic Logging ---
logging.basicConfig(level=logging.INFO)

# --- Load Environment Variables ---
load_dotenv()


# --- Configuration (galat value ho to saaf error dikhao) ---
def require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value or "<" in value:
        sys.exit(f"Config error: {name} is missing or still has a <placeholder>.")
    return value


def require_int(name: str) -> int:
    try:
        return int(require(name))
    except ValueError:
        sys.exit(f"Config error: {name} must be a number.")


API_ID = require_int("API_ID")
API_HASH = require("API_HASH")
BOT_TOKEN = require("BOT_TOKEN")
MONGO_URI = require("MONGO_URI")
LOG_CHANNEL = require_int("LOG_CHANNEL")

if not 0 < API_ID < 2**31:
    sys.exit("Config error: API_ID is wrong. Get it from my.telegram.org "
             "(it is not the number in the bot token).")
if not re.fullmatch(r"[0-9a-fA-F]{32}", API_HASH):
    sys.exit("Config error: API_HASH must be the 32-character hash from "
             "my.telegram.org (it is not part of the bot token).")
if not str(LOG_CHANNEL).startswith("-100"):
    sys.exit("Config error: LOG_CHANNEL must start with -100.")

# "name", "@name" aur "https://t.me/name" teeno chalenge. Khali = force-join band.
UPDATE_CHANNEL = re.sub(r"^(https?://)?(t\.me/)?@?", "",
                        os.environ.get("UPDATE_CHANNEL", "").strip()).rstrip("/")

# Admin configuration
ADMINS = {int(x) for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip()}

# --- Database Setup ---
try:
    mongo = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)
    mongo.admin.command("ping")  # MongoClient lazy hai, ping se asli check hota hai
except PyMongoError as e:
    sys.exit(f"MongoDB connection failed: {e}")
db = mongo["file_link_bot"]
files_collection = db["files"]
settings_collection = db["settings"]
logging.info("MongoDB Connected Successfully!")

# --- Flask Web Server (Render ke health check ke liye) ---
flask_app = Flask(__name__)


@flask_app.route("/")
def index():
    return "Bot is alive!", 200


def run_flask():
    port = int(os.environ.get("PORT", 8080))
    flask_app.run(host="0.0.0.0", port=port)


# --- Pyrogram Client ---
app = Client("FileLinkBot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN)


# --- Helper Functions ---
def join_keyboard(file_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔗 Join Channel", url=f"https://t.me/{UPDATE_CHANNEL}")],
        [InlineKeyboardButton("✅ I Have Joined", callback_data=f"check_join_{file_id}")],
    ])


def settings_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🌍 Public (Anyone)", callback_data="set_mode_public")],
        [InlineKeyboardButton("🔒 Private (Admins Only)", callback_data="set_mode_private")],
    ])


async def is_user_member(client: Client, user_id: int) -> bool:
    if not UPDATE_CHANNEL:
        return True
    try:
        member = await client.get_chat_member(UPDATE_CHANNEL, user_id)
    except UserNotParticipant:
        return False
    except Exception:
        # Sabse common reason: bot update channel me admin nahi hai
        logging.exception("Membership check failed for %s", user_id)
        return False
    if member.status == enums.ChatMemberStatus.RESTRICTED:
        return bool(member.is_member)
    return member.status not in (enums.ChatMemberStatus.LEFT,
                                 enums.ChatMemberStatus.BANNED)


async def find_file(file_id: str):
    return await asyncio.to_thread(files_collection.find_one, {"_id": file_id})


async def send_file(client: Client, chat_id: int, record: dict) -> bool:
    try:
        sent = await client.copy_message(chat_id=chat_id, from_chat_id=LOG_CHANNEL,
                                         message_id=record["message_id"])
    except Exception:
        logging.exception("Could not send file %s", record["_id"])
        return False
    return sent is not None  # None = log channel se message delete ho chuka hai


async def get_bot_mode() -> str:
    setting = await asyncio.to_thread(settings_collection.find_one, {"_id": "bot_mode"})
    return setting.get("mode", "public") if setting else "public"


# --- Bot Command Handlers ---
@app.on_message(filters.command("start") & filters.private)
async def start_handler(client: Client, message: Message):
    if len(message.command) < 2:
        await message.reply(
            "**Hello! Mai ek File-to-Link bot hu.**\n\n"
            "Mujhe koi bhi file bhejo, aur mai aapko uska ek shareable link dunga."
        )
        return

    file_id = message.command[1]
    record = await find_file(file_id)
    if not record:
        await message.reply("🤔 File not found! Ho sakta hai link galat ya expire ho gaya ho.")
        return

    if not await is_user_member(client, message.from_user.id):
        await message.reply(
            f"👋 **Hello, {message.from_user.first_name}!**\n\n"
            "Ye file access karne ke liye, aapko hamara update channel join karna hoga.",
            reply_markup=join_keyboard(file_id),
        )
        return

    if not await send_file(client, message.chat.id, record):
        await message.reply("❌ Sorry, file bhejte waqt ek error aa gaya.")


@app.on_message(filters.private & (filters.document | filters.video | filters.photo
                                   | filters.audio | filters.animation
                                   | filters.voice | filters.video_note))
async def file_handler(client: Client, message: Message):
    if await get_bot_mode() == "private" and message.from_user.id not in ADMINS:
        await message.reply("😔 **Sorry!** Abhi sirf Admins hi files upload kar sakte hain.")
        return

    status_msg = await message.reply("⏳ Please wait, file upload kar raha hu...")
    try:
        forwarded = await message.forward(LOG_CHANNEL)
        file_id = secrets.token_urlsafe(8)  # guess karna mushkil
        await asyncio.to_thread(files_collection.insert_one,
                                {"_id": file_id, "message_id": forwarded.id})
        bot_username = (await client.get_me()).username
        share_link = f"https://t.me/{bot_username}?start={file_id}"
        await status_msg.edit_text(
            f"✅ **Link Generated Successfully!**\n\n🔗 Your Link: `{share_link}`",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except Exception:
        logging.exception("File handling error")
        await status_msg.edit_text("❌ **Error!**\n\nKuch galat ho gaya. Please try again.")


@app.on_message(filters.command("settings") & filters.private)
async def settings_handler(client: Client, message: Message):
    if message.from_user.id not in ADMINS:
        await message.reply("❌ Aapke paas is command ko use karne ki permission nahi hai.")
        return

    current_mode = await get_bot_mode()
    await message.reply(
        "⚙️ **Bot Settings**\n\n"
        f"Abhi bot ka file upload mode **{current_mode.upper()}** hai.\n\n"
        "**Public:** Koi bhi file bhej kar link bana sakta hai.\n"
        "**Private:** Sirf admins hi file bhej sakte hain.\n\n"
        "Naya mode select karein:",
        reply_markup=settings_keyboard(),
    )


@app.on_callback_query(filters.regex(r"^set_mode_(public|private)$"))
async def set_mode_callback(client: Client, callback_query: CallbackQuery):
    if callback_query.from_user.id not in ADMINS:
        await callback_query.answer("Permission Denied!", show_alert=True)
        return

    new_mode = callback_query.data.removeprefix("set_mode_")
    await asyncio.to_thread(settings_collection.update_one, {"_id": "bot_mode"},
                            {"$set": {"mode": new_mode}}, upsert=True)
    await callback_query.answer(f"Mode successfully {new_mode.upper()} par set ho gaya hai!",
                                show_alert=True)
    try:
        await callback_query.message.edit_text(
            "⚙️ **Bot Settings**\n\n"
            f"✅ Bot ka file upload mode ab **{new_mode.upper()}** hai.\n\n"
            "Naya mode select karein:",
            reply_markup=settings_keyboard(),
        )
    except MessageNotModified:
        pass  # same button dobara dabaya


@app.on_callback_query(filters.regex(r"^check_join_"))
async def check_join_callback(client: Client, callback_query: CallbackQuery):
    user_id = callback_query.from_user.id
    file_id = callback_query.data.removeprefix("check_join_")

    if not await is_user_member(client, user_id):
        await callback_query.answer(
            "Aapne abhi tak channel join nahi kiya hai. Please join karke dobara try karein.",
            show_alert=True,
        )
        return

    await callback_query.answer("Thanks for joining! File bhej raha hu...")
    record = await find_file(file_id)
    if not record:
        await callback_query.message.edit_text("🤔 File not found!")
    elif await send_file(client, user_id, record):
        await callback_query.message.delete()
    else:
        await callback_query.message.edit_text("❌ File bhejte waqt error aa gaya.")


# --- Bot ko Start Karo ---
if __name__ == "__main__":
    if not ADMINS:
        logging.warning("ADMIN_IDS is not set. Settings command kaam nahi karega.")
    if not UPDATE_CHANNEL:
        logging.warning("UPDATE_CHANNEL is not set. Force-join band hai.")

    logging.info("Starting Flask web server...")
    # daemon=True: bot crash ho to process bhi band ho, taaki Render restart kare
    Thread(target=run_flask, daemon=True).start()

    logging.info("Bot is starting...")
    app.run()
    logging.info("Bot has stopped.")
