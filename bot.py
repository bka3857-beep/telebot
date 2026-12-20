import asyncio
import logging
import os
import re
from datetime import datetime, timezone

import httpx
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorClient
from pyrogram import Client, filters
from pyrogram.errors import UserNotParticipant
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("MovieVaultBot")

# --- Config (all from environment variables) ---
API_ID = int(os.environ.get("API_ID", "0"))
API_HASH = os.environ.get("API_HASH", "").strip()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()

DUMP_CHANNEL_ID = int(os.environ.get("DUMP_CHANNEL_ID", "0"))
ADMIN_IDS = {
    int(x.strip())
    for x in os.environ.get("ADMIN_IDS", "").split(",")
    if x.strip().lstrip("-").isdigit()
}
FORCE_SUB_CHANNEL = os.environ.get("FORCE_SUB_CHANNEL", "").strip()
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()
MONGO_URI = os.environ.get("MONGO_URI", "").strip()
AUTO_DELETE_SECONDS = int(os.environ.get("AUTO_DELETE_SECONDS", "600"))

missing = [
    name
    for name, val in [
        ("API_ID", API_ID),
        ("API_HASH", API_HASH),
        ("BOT_TOKEN", BOT_TOKEN),
        ("DUMP_CHANNEL_ID", DUMP_CHANNEL_ID),
        ("MONGO_URI", MONGO_URI),
    ]
    if not val
]
if missing:
    raise RuntimeError(f"Missing required environment variables: {', '.join(missing)}")

app = Client(
    "MovieVaultBot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
)

mongo = AsyncIOMotorClient(MONGO_URI)
files_col = mongo["MovieVault"]["files"]
requests_col = mongo["MovieVault"]["requests"]

SEASON_EP_RE = re.compile(r"[sS](\d{1,2})[eE](\d{1,2})")
RES_RE = re.compile(r"\b(2160p|4k|1080p|720p|480p|web-?dl|bluray|hdrip)\b", re.I)


def parse_media_meta(raw_name: str) -> dict:
    cleaned = re.sub(r"[._]+", " ", raw_name).strip()
    se_match = SEASON_EP_RE.search(cleaned)
    res_match = RES_RE.search(cleaned)

    season = int(se_match.group(1)) if se_match else None
    episode = int(se_match.group(2)) if se_match else None
    quality = res_match.group(1).upper() if res_match else "HD"

    series_title = cleaned[: se_match.start()].strip(" -") if se_match else cleaned
    return {
        "clean_title": cleaned,
        "series_title": series_title.lower(),
        "season": season,
        "episode": episode,
        "quality": quality,
    }


async def fetch_tmdb(query: str) -> dict | None:
    if not TMDB_API_KEY:
        return None
    clean_q = SEASON_EP_RE.split(query)[0]
    clean_q = RES_RE.split(clean_q)[0].strip()
    if not clean_q:
        return None
    url = "https://api.themoviedb.org/3/search/multi"
    params = {"api_key": TMDB_API_KEY, "query": clean_q, "include_adult": "false"}
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(url, params=params)
            resp.raise_for_status()
            results = [
                r
                for r in resp.json().get("results", [])
                if r.get("media_type") in ("movie", "tv")
            ]
            if not results:
                return None
            top = results[0]
            return {
                "title": top.get("title") or top.get("name") or clean_q,
                "year": (top.get("release_date") or top.get("first_air_date") or "")[:4],
                "rating": top.get("vote_average"),
                "overview": (top.get("overview") or "")[:240],
            }
    except Exception as exc:
        logger.warning("TMDB lookup failed: %s", exc)
        return None


async def is_force_sub_ok(client: Client, user_id: int) -> bool:
    if not FORCE_SUB_CHANNEL or user_id in ADMIN_IDS:
        return True
    try:
        await client.get_chat_member(FORCE_SUB_CHANNEL, user_id)
        return True
    except UserNotParticipant:
        return False
    except Exception:
        return True


async def auto_delete_later(msg: Message, delay: int) -> None:
    await asyncio.sleep(delay)
    try:
        await msg.delete()
    except Exception:
        pass


@app.on_message(filters.command("start") & filters.private)
async def start_cmd(_: Client, message: Message) -> None:
    await message.reply(
        "Send a **movie or series name** to search the vault.\n"
        "Commands: `/stats`, `/requests` (admin)"
    )


@app.on_message(filters.command("stats") & filters.private)
async def stats_cmd(_: Client, message: Message) -> None:
    total_files = await files_col.count_documents({})
    pending_reqs = await requests_col.count_documents({"status": "pending"})
    await message.reply(
        f"Indexed files: **{total_files}**\nPending requests: **{pending_reqs}**"
    )


@app.on_message(filters.command("requests") & filters.private)
async def requests_cmd(_: Client, message: Message) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    docs = await requests_col.find({"status": "pending"}).sort("_id", -1).to_list(length=15)
    if not docs:
        await message.reply("No pending requests.")
        return
    lines = [f"- `{d['query']}` (by `{d['user_id']}`)" for d in docs]
    await message.reply("**Pending Requests:**\n" + "\n".join(lines))


@app.on_message(filters.chat(DUMP_CHANNEL_ID) & (filters.video | filters.document))
async def index_dump_channel(client: Client, message: Message) -> None:
    media = message.video or message.document
    raw_name = (message.caption or getattr(media, "file_name", None) or "untitled").strip()
    meta = parse_media_meta(raw_name)
    size_mb = round((media.file_size or 0) / (1024 * 1024), 1)

    doc = {
        "file_id": media.file_id,
        "file_unique_id": media.file_unique_id,
        "title": meta["clean_title"],
        "series_title": meta["series_title"],
        "season": meta["season"],
        "episode": meta["episode"],
        "quality": meta["quality"],
        "size_mb": size_mb,
        "indexed_at": datetime.now(timezone.utc),
    }
    await files_col.update_one(
        {"file_unique_id": media.file_unique_id},
        {"$set": doc},
        upsert=True,
    )
    logger.info("Indexed: %s (%s MB)", meta["clean_title"], size_mb)

    escaped = re.escape(meta["series_title"][:25])
    if escaped:
        matched_reqs = await requests_col.find(
            {"status": "pending", "query": {"$regex": escaped, "$options": "i"}}
        ).to_list(length=25)
        for req in matched_reqs:
            try:
                await client.send_message(
                    req["user_id"],
                    f"Requested title is now in the vault: **{meta['clean_title']}**. Search it to download.",
                )
                await requests_col.update_one({"_id": req["_id"]}, {"$set": {"status": "fulfilled"}})
            except Exception:
                pass


@app.on_message(filters.text & filters.private & ~filters.command(["start", "stats", "requests"]))
async def search_vault(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    user_id = message.from_user.id
    if not await is_force_sub_ok(client, user_id):
        channel_url = (
            f"https://t.me/{FORCE_SUB_CHANNEL.lstrip('@')}"
            if FORCE_SUB_CHANNEL.startswith("@")
            else "https://t.me/"
        )
        await message.reply(
            "Join the required channel first to access files.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Join Channel", url=channel_url)]]
            ),
        )
        return

    query = message.text.strip()
    tokens = [re.escape(t) for t in query.split() if t]
    regex_filter = {"$and": [{"title": {"$regex": t, "$options": "i"}} for t in tokens]} if tokens else {}
    results = await files_col.find(regex_filter).limit(12).to_list(length=12)

    if not results:
        req_doc = await requests_col.find_one_and_update(
            {"user_id": user_id, "query": query.lower(), "status": "pending"},
            {"$setOnInsert": {"user_id": user_id, "query": query.lower(), "status": "pending"}},
            upsert=True,
            return_document=True,
        )
        await message.reply(
            f"No match for **{query}**.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Notify Admin (Request)", callback_data=f"req:{req_doc['_id']}")]]
            ),
        )
        return

    tmdb = await fetch_tmdb(query)
    header = f"Results for **{query}**"
    if tmdb:
        rating_str = f" | TMDB {tmdb['rating']}" if tmdb.get("rating") else ""
        year_str = f" ({tmdb['year']})" if tmdb.get("year") else ""
        header = f"**{tmdb['title']}**{year_str}{rating_str}\n{tmdb['overview']}\n\nResults:"

    rows = []
    for item in results:
        se_tag = (
            f"S{item['season']:02d}E{item['episode']:02d} "
            if item.get("season") is not None and item.get("episode") is not None
            else ""
        )
        label = f"{se_tag}[{item['quality']}] {item['title'][:28]} ({item['size_mb']} MB)"
        rows.append([InlineKeyboardButton(label, callback_data=f"dl:{item['_id']}")])

    await message.reply(header, reply_markup=InlineKeyboardMarkup(rows))


@app.on_callback_query(filters.regex(r"^dl:"))
async def deliver_file(client: Client, callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        return
    if not await is_force_sub_ok(client, callback.from_user.id):
        await callback.answer("Join the required channel first.", show_alert=True)
        return

    oid_str = callback.data.split(":", 1)[1]
    if not ObjectId.is_valid(oid_str):
        await callback.answer("Invalid file ID.", show_alert=True)
        return

    doc = await files_col.find_one({"_id": ObjectId(oid_str)})
    if not doc:
        await callback.answer("File not found.", show_alert=True)
        return

    await callback.answer("Sending...")
    sent = await client.send_cached_media(
        chat_id=callback.message.chat.id,
        file_id=doc["file_id"],
        caption=(
            f"**{doc['title']}** [{doc['quality']}]\n"
            f"Auto-deletes in {AUTO_DELETE_SECONDS // 60} min. Forward to Saved Messages to keep."
        ),
    )
    asyncio.create_task(auto_delete_later(sent, AUTO_DELETE_SECONDS))


@app.on_callback_query(filters.regex(r"^req:"))
async def notify_admins(client: Client, callback: CallbackQuery) -> None:
    oid_str = callback.data.split(":", 1)[1]
    req = await requests_col.find_one({"_id": ObjectId(oid_str)}) if ObjectId.is_valid(oid_str) else None
    if not req:
        await callback.answer("Request already logged.", show_alert=True)
        return

    sender_id = callback.from_user.id if callback.from_user else 0
    for admin_id in ADMIN_IDS:
        try:
            await client.send_message(
                admin_id,
                f"New media request from `{sender_id}`: **{req['query']}**",
            )
        except Exception:
            pass
    await callback.answer("Admin notified.", show_alert=True)


if __name__ == "__main__":
    logger.info("Starting MovieVaultBot...")
    app.run()