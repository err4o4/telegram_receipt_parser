"""
Telegram receipt bot.
  - Send a photo/document → parse receipt → review & edit → save to Sure
  - SQLite deduplication by fingerprint
  - Images saved to ./uploads
Usage:
  BOT_TOKEN=<token> python3 bot.py
"""
import json
import logging
import os
import sqlite3
from datetime import datetime
from pathlib import Path

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────

PARSER_URL    = os.getenv("PARSER_URL",    "http://localhost:8001/parse-receipt")
SURE_BASE     = os.getenv("SURE_BASE",     "https://sure.app.com")
SURE_API_KEY  = os.getenv("SURE_API_KEY",  "")
SURE_ACCOUNT_ID = os.getenv("SURE_ACCOUNT_ID", "")
BOT_TOKEN     = os.getenv("BOT_TOKEN",     "")
_raw = os.getenv("ALLOWED_CHAT_IDS", "")
ALLOWED_CHAT_IDS: set[int] = {int(x.strip()) for x in _raw.split(",") if x.strip()}

UPLOADS_DIR = Path("/app/uploads")
UPLOADS_DIR.mkdir(exist_ok=True)
DB_PATH = "/app/receipts.db"

# Category name → Sure category ID (fetched once at startup)
SURE_HEADERS = {"X-Api-Key": SURE_API_KEY, "Content-Type": "application/json"}

CATEGORIES = [
    "Entertainment", "Fees", "Food & Drink", "Gifts & Donations",
    "Glovo", "Groceries", "Healthcare", "Home Improvement", "Income",
    "Insurance", "Investment Contributions", "Loan Payments", "Mortgage / Rent",
    "Personal Care", "Savings & Investments", "Services", "Shopping",
    "Sports & Fitness", "Subscriptions", "Taxes", "Transportation", "Travel", "Utilities",
]



# ── Database ──────────────────────────────────────────────────────────────────

def init_db():
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS receipts (
            fingerprint TEXT PRIMARY KEY,
            shop_name   TEXT,
            category    TEXT,
            date        TEXT,
            total       REAL,
            currency    TEXT,
            saved_at    TEXT NOT NULL,
            raw_json    TEXT NOT NULL
        )
    """)
    con.commit()
    con.close()


def is_duplicate(fingerprint: str) -> bool:
    con = sqlite3.connect(DB_PATH)
    row = con.execute("SELECT 1 FROM receipts WHERE fingerprint = ?", (fingerprint,)).fetchone()
    con.close()
    return row is not None


def save_to_db(receipt: dict):
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        INSERT OR IGNORE INTO receipts
            (fingerprint, shop_name, category, date, total, currency, saved_at, raw_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        receipt.get("fingerprint"),
        receipt.get("shop_name"),
        receipt.get("shop_category"),
        receipt.get("date"),
        receipt.get("total"),
        receipt.get("currency"),
        datetime.utcnow().isoformat(),
        json.dumps(receipt),
    ))
    con.commit()
    con.close()


# ── Sure API ──────────────────────────────────────────────────────────────────

async def fetch_categories() -> dict[str, str]:
    """Fetch categories from Sure and return {name: id} map."""
    async with httpx.AsyncClient() as client:
        resp = await client.get(f"{SURE_BASE}/api/v1/categories", headers=SURE_HEADERS, timeout=15.0)
        resp.raise_for_status()
        return {c["name"]: c["id"] for c in resp.json().get("categories", [])}


async def post_transaction(receipt: dict, category_map: dict[str, str]) -> dict:
    # Convert dd.mm.yyyy → yyyy-mm-dd
    date_str = receipt.get("date", "")
    try:
        d, m, y = date_str.split(".")
        iso_date = f"{y}-{m}-{d}"
    except Exception:
        iso_date = date_str

    category_name = receipt.get("shop_category", "")
    payload = {
        "transaction": {
            "account_id": SURE_ACCOUNT_ID,
            "date": iso_date,
            "amount": receipt.get("total", 0),
            "name": receipt.get("shop_name", ""),
            "category_id": category_map.get(category_name),
            "notes": receipt.get("doc_number") or "",
        }
    }
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"{SURE_BASE}/api/v1/transactions",
            json=payload,
            headers=SURE_HEADERS,
            timeout=30.0,
        )
        resp.raise_for_status()
        return resp.json()


# ── Parser API ────────────────────────────────────────────────────────────────

async def parse_image(image_bytes: bytes, filename: str, categories: dict[str, str]) -> dict:
    cat_str = ", ".join(categories.keys())
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            PARSER_URL,
            files={"file": (filename, image_bytes)},
            data={"categories": cat_str},
            timeout=180.0,
        )
        resp.raise_for_status()
        return resp.json()


# ── UI helpers ────────────────────────────────────────────────────────────────

def format_receipt(r: dict) -> str:
    time_str = f"  {r['time']}" if r.get("time") else ""
    doc = f"\n🧾 `{r['doc_number']}`" if r.get("doc_number") else ""
    return (
        f"🏪 *{r.get('shop_name', '—')}*\n"
        f"📂 {r.get('shop_category', '—')}\n"
        f"📅 {r.get('date', '—')}{time_str}{doc}\n"
        f"💰 *{r.get('total', '—')} {r.get('currency', '')}*"
    )


def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("💰 Amount", callback_data="edit:amount"),
            InlineKeyboardButton("📅 Date/Time", callback_data="edit:date"),
        ],
        [
            InlineKeyboardButton("🏪 Shop", callback_data="edit:shop"),
            InlineKeyboardButton("📂 Category", callback_data="edit:category"),
        ],
        [InlineKeyboardButton("✅ Save to Sure", callback_data="save")],
    ])


def category_keyboard(categories: list[str], card_id: int) -> InlineKeyboardMarkup:
    rows = []
    for i in range(0, len(categories), 2):
        pair = categories[i:i + 2]
        rows.append([InlineKeyboardButton(c, callback_data=f"cat:{card_id}:{c}") for c in pair])
    rows.append([InlineKeyboardButton("« Back", callback_data=f"back:{card_id}")])
    return InlineKeyboardMarkup(rows)


# ── Handlers ──────────────────────────────────────────────────────────────────

def _state(context: ContextTypes.DEFAULT_TYPE, card_id: int) -> dict:
    """Return (and lazily create) per-card state bucket."""
    cards = context.user_data.setdefault("cards", {})
    return cards.setdefault(card_id, {"receipt": None, "waiting": None,
                                      "prompt_msg_id": None, "prompt_chat_id": None,
                                      "source_msg_id": None, "chat_id": None})


async def _delete_prompt(context: ContextTypes.DEFAULT_TYPE, st: dict):
    """Delete the pending prompt message if any."""
    mid = st.pop("prompt_msg_id", None)
    cid = st.pop("prompt_chat_id", None)
    if mid and cid:
        try:
            await context.bot.delete_message(cid, mid)
        except Exception:
            pass


async def photo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ALLOWED_CHAT_IDS and update.effective_chat.id not in ALLOWED_CHAT_IDS:
        return

    msg = await update.message.reply_text("⏳ Fetching categories & parsing receipt…", do_quote=True)

    try:
        category_map = await fetch_categories()
    except Exception as e:
        log.warning("Could not fetch Sure categories: %s", e)
        category_map = {}

    if update.message.photo:
        tg_file = await context.bot.get_file(update.message.photo[-1].file_id)
        ext = "jpg"
    elif update.message.document:
        doc = update.message.document
        tg_file = await context.bot.get_file(doc.file_id)
        ext = doc.file_name.rsplit(".", 1)[-1].lower() if doc.file_name and "." in doc.file_name else "bin"
    else:
        await msg.edit_text("Please send a photo.")
        return

    image_bytes = bytes(await tg_file.download_as_bytearray())
    filename = f"{tg_file.file_id}.{ext}"
    (UPLOADS_DIR / filename).write_bytes(image_bytes)

    try:
        receipt = await parse_image(image_bytes, filename, category_map)
    except httpx.HTTPStatusError as e:
        detail = ""
        try:
            detail = e.response.json().get("detail", "")
        except Exception:
            pass
        if e.response.status_code == 503:
            await msg.edit_text(f"❌ AI models are unreachable.\n`{detail}`", parse_mode="Markdown")
        else:
            await msg.edit_text(f"❌ Parser error {e.response.status_code}.\n`{detail}`", parse_mode="Markdown")
        return
    except Exception as e:
        await msg.edit_text(f"❌ Parse error: {e}")
        return

    if is_duplicate(receipt.get("fingerprint", "")):
        await msg.edit_text("⚠️ This receipt was already saved.")
        return

    await msg.edit_text(format_receipt(receipt), parse_mode="Markdown", reply_markup=main_keyboard())

    # Key all state by the card message ID; anchor replies to original photo
    st = _state(context, msg.message_id)
    st["receipt"] = receipt
    st["category_map"] = category_map
    st["source_msg_id"] = update.message.message_id
    st["chat_id"] = update.message.chat_id


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    # cat: and back: encode the originating card_id in the callback data
    if data.startswith("cat:") or data.startswith("back:"):
        parts = data.split(":", 2)
        card_id = int(parts[1])
        st = context.user_data.get("cards", {}).get(card_id)
        if not st or st.get("receipt") is None:
            await query.answer("This receipt was already saved.", show_alert=True)
            return

        receipt = st["receipt"]

        if data.startswith("cat:"):
            receipt["shop_category"] = parts[2]
        # else: back — just redisplay without changes

        await query.message.delete()  # delete category keyboard
        try:
            await context.bot.delete_message(st["chat_id"], card_id)  # delete old card
        except Exception:
            pass
        new_msg = await context.bot.send_message(
            st["chat_id"],
            format_receipt(receipt),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
            reply_to_message_id=st["source_msg_id"],
        )
        context.user_data["cards"][new_msg.message_id] = st
        context.user_data["cards"].pop(card_id, None)
        return

    # All other buttons: card_id is the message the button lives in
    card_id = query.message.message_id
    st = _state(context, card_id)
    receipt = st.get("receipt")

    if receipt is None:
        await query.answer("This receipt was already saved.", show_alert=True)
        return

    if data.startswith("edit:"):
        await _delete_prompt(context, st)
        field = data[5:]
        st["waiting"] = field
        prompts = {
            "amount":   "Enter new amount (e.g. 12.50):",
            "date":     "Enter new date and optional time (dd.mm.yyyy or dd.mm.yyyy HH:MM:SS):",
            "shop":     "Enter new shop name:",
            "category": None,
        }
        if field == "category":
            st["waiting"] = None
            cats = list(st.get("category_map", {}).keys()) or CATEGORIES
            sent = await query.message.reply_text(
                "Select category:",
                reply_markup=category_keyboard(cats, card_id),
                do_quote=True,
            )
        else:
            sent = await query.message.reply_text(prompts[field], do_quote=True)
        st["prompt_msg_id"] = sent.message_id
        st["prompt_chat_id"] = sent.chat_id

    elif data == "save":
        await _delete_prompt(context, st)
        await query.message.edit_text("💾 Saving…")
        try:
            await post_transaction(receipt, st.get("category_map", {}))
            save_to_db(receipt)
            st["receipt"] = None  # lock out further edits
            await query.message.edit_text(
                format_receipt(receipt) + "\n\n✅ *Saved to Sure!*",
                parse_mode="Markdown",
            )
        except Exception as e:
            await query.message.edit_text(f"❌ Error saving:\n{e}")


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Find which card is waiting for input
    cards = context.user_data.get("cards", {})
    card_id = None
    st = None
    for mid, s in cards.items():
        if s.get("waiting"):
            card_id = mid
            st = s
            break

    if not st:
        return

    receipt = st["receipt"]
    waiting = st["waiting"]
    text = update.message.text.strip()

    if waiting == "amount":
        try:
            receipt["total"] = float(text.replace(",", "."))
        except ValueError:
            sent = await update.message.reply_text("Invalid amount. Try again (e.g. 12.50):")
            # Replace prompt tracking with the new prompt
            await _delete_prompt(context, st)
            st["prompt_msg_id"] = sent.message_id
            st["prompt_chat_id"] = sent.chat_id
            return

    elif waiting == "date":
        parts = text.split(" ", 1)
        receipt["date"] = parts[0]
        if len(parts) > 1:
            receipt["time"] = parts[1]

    elif waiting == "shop":
        receipt["shop_name"] = text

    st["waiting"] = None
    await _delete_prompt(context, st)
    try:
        await update.message.delete()  # delete user's input message
    except Exception:
        pass
    try:
        await context.bot.delete_message(st["chat_id"], card_id)  # delete old card
    except Exception:
        pass

    new_msg = await context.bot.send_message(
        st["chat_id"],
        format_receipt(receipt),
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
        reply_to_message_id=st["source_msg_id"],
    )
    context.user_data["cards"][new_msg.message_id] = st
    context.user_data["cards"].pop(card_id, None)


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    init_db()
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL, photo_handler))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
