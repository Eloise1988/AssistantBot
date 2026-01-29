from __future__ import annotations

import os
from datetime import time as dtime
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    Defaults,
    filters,
)

from db import init_db, ct_today_str, ct_now
from agent import parse_user_message
from fitbit import build_fitbit_from_env

CT = ZoneInfo("America/Chicago")

YESNO = InlineKeyboardMarkup([
    [InlineKeyboardButton("Yes", callback_data="yn:1"), InlineKeyboardButton("No", callback_data="yn:0")]
])

SCALE_0_5 = InlineKeyboardMarkup([[
    InlineKeyboardButton(str(i), callback_data=f"sc:{i}") for i in range(0, 6)
]])

MENTAL = InlineKeyboardMarkup([[
    InlineKeyboardButton("groggy", callback_data="ms:groggy"),
    InlineKeyboardButton("neutral", callback_data="ms:neutral"),
    InlineKeyboardButton("moody", callback_data="ms:moody"),
    InlineKeyboardButton("anxious", callback_data="ms:anxious"),
    InlineKeyboardButton("depressed", callback_data="ms:depressed"),
]])


def env(name: str) -> str:
    v = os.getenv(name)
    if not v:
        raise RuntimeError(f"Missing env var: {name}")
    return v


async def upsert_today(db, chat_id: int, updates: dict):
    today = ct_today_str()
    await db.daily_logs.update_one(
        {"chat_id": chat_id, "date": today},
        {"$set": {**updates, "updated_at": ct_now()}},
        upsert=True,
    )


async def push_pending(db, chat_id: int, pending: list[dict]):
    await db.chat_state.update_one(
        {"chat_id": chat_id},
        {"$set": {"pending": pending, "last_question_key": (pending[0]["key"] if pending else None)}},
        upsert=True,
    )


async def pop_pending(db, chat_id: int):
    st = await db.chat_state.find_one({"chat_id": chat_id}) or {}
    pending = st.get("pending", [])
    if not pending:
        return None, []
    head = pending[0]
    rest = pending[1:]
    await push_pending(db, chat_id, rest)
    return head, rest


async def ask_next_question(db, update: Update, chat_id: int):
    q, _ = await pop_pending(db, chat_id)
    if not q:
        await update.effective_chat.send_message("All set for today.")
        return

    key = q["key"]
    qtype = q["type"]

    if key == "gym.trained":
        await update.effective_chat.send_message("Did you train today?", reply_markup=YESNO)
    elif key == "gym.hardness_0_5":
        await update.effective_chat.send_message("How hard was it? (0–5)", reply_markup=SCALE_0_5)
    elif key == "gym.soreness_0_5":
        await update.effective_chat.send_message("Soreness level? (0–5)", reply_markup=SCALE_0_5)
    elif key == "mood.mental_state":
        await update.effective_chat.send_message("Mental state?", reply_markup=MENTAL)
    elif key.startswith("supplements.") or key.startswith("nutrition."):
        label = key.split(".", 1)[1].replace("_", " ")
        await update.effective_chat.send_message(f"{label}?", reply_markup=YESNO)
    else:
        await update.effective_chat.send_message(f"Answer needed: {key} (reply with a message)")


def default_evening_questions() -> list[dict]:
    return [
        {"key": "gym.trained", "type": "yn"},
        {"key": "gym.hardness_0_5", "type": "scale_0_5"},
        {"key": "gym.soreness_0_5", "type": "scale_0_5"},
        {"key": "mood.mental_state", "type": "mental"},
        {"key": "supplements.vitamins", "type": "yn"},
        {"key": "supplements.creatine", "type": "yn"},
        {"key": "supplements.magnesium", "type": "yn"},
        {"key": "supplements.d3", "type": "yn"},
        {"key": "nutrition.water_ok", "type": "yn"},
        {"key": "nutrition.fiber_ok", "type": "yn"},
    ]


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db = context.application.bot_data["db"]
    chat_id = update.effective_chat.id
    await db.chat_state.update_one({"chat_id": chat_id}, {"$set": {"chat_id": chat_id}}, upsert=True)
    await update.message.reply_text(
        "Ready. Send: 'trained good', 'vitamins yes', 'add butter to shopping', 'new shopping list', 'invention: ...'."
    )


async def run_evening_job(context: ContextTypes.DEFAULT_TYPE):
    db = context.application.bot_data["db"]
    chat_id = context.job.chat_id
    await push_pending(db, chat_id, default_evening_questions())
    await context.bot.send_message(chat_id=chat_id, text="Evening check-in.")
    # Ask first question
    fake_update = Update(update_id=0, message=None)
    fake_update._effective_chat = type("C", (), {"id": chat_id, "send_message": context.bot.send_message})()
    await ask_next_question(db, fake_update, chat_id)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db = context.application.bot_data["db"]
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id

    st = await db.chat_state.find_one({"chat_id": chat_id}) or {}
    pending = st.get("pending", [])
    if not pending:
        await query.message.reply_text("No pending question.")
        return

    current = pending[0]
    key = current["key"]
    data = query.data

    updates = {}

    if data.startswith("yn:"):
        val = (data.split(":")[1] == "1")
        updates[key] = val
        # If trained=no, set hardness/soreness to 0 and skip them
        if key == "gym.trained" and not val:
            updates["gym.hardness_0_5"] = 0
            updates["gym.soreness_0_5"] = 0
            pending = [p for p in pending if p["key"] not in ("gym.hardness_0_5", "gym.soreness_0_5")]

    elif data.startswith("sc:"):
        val = int(data.split(":")[1])
        updates[key] = val

    elif data.startswith("ms:"):
        updates[key] = data.split(":", 1)[1]

    else:
        await query.message.reply_text("Unknown selection.")
        return

    await upsert_today(db, chat_id, updates)

    # pop current
    pending = pending[1:]
    await push_pending(db, chat_id, pending)
    await ask_next_question(db, update, chat_id)


async def apply_list_ops(db, chat_id: int, parsed: dict):
    intent = parsed["intent"]
    items = [i.strip() for i in parsed.get("shopping_items", []) if i.strip()]
    now = ct_now()

    # ISO week period like "2026-W02"
    year, week, _ = now.isocalendar()
    period = f"{year}-W{week:02d}"

    if intent == "shopping_reset":
        await db.lists.delete_many({"chat_id": chat_id, "type": "shopping_week", "period": period})
        await db.lists.insert_one({"chat_id": chat_id, "type": "shopping_week", "period": period, "items": [], "updated_at": now})
        return "Shopping list reset."

    if intent in ("shopping_add", "shopping_remove"):
        doc = await db.lists.find_one({"chat_id": chat_id, "type": "shopping_week", "period": period})
        if not doc:
            doc = {"chat_id": chat_id, "type": "shopping_week", "period": period, "items": [], "updated_at": now}
            await db.lists.insert_one(doc)
            doc = await db.lists.find_one({"chat_id": chat_id, "type": "shopping_week", "period": period})

        current = doc.get("items", [])
        if intent == "shopping_add":
            for it in items:
                current.append({"text": it, "done": False, "added_at": now})
            await db.lists.update_one({"_id": doc["_id"]}, {"$set": {"items": current, "updated_at": now}})
            return f"Added: {', '.join(items)}"

        if intent == "shopping_remove":
            lowered = {i.lower() for i in items}
            current = [x for x in current if x.get("text", "").lower() not in lowered]
            await db.lists.update_one({"_id": doc["_id"]}, {"$set": {"items": current, "updated_at": now}})
            return f"Removed: {', '.join(items)}"

    return None


async def apply_invention(db, chat_id: int, parsed: dict):
    if parsed["intent"] != "invention_add":
        return None
    text = (parsed.get("invention_text") or "").strip()
    if not text:
        return "No invention text found."

    now = ct_now()
    doc = await db.lists.find_one({"chat_id": chat_id, "type": "inventions"})
    if not doc:
        await db.lists.insert_one({"chat_id": chat_id, "type": "inventions", "items": [], "updated_at": now})
        doc = await db.lists.find_one({"chat_id": chat_id, "type": "inventions"})

    items = doc.get("items", [])
    items.append({"text": text, "added_at": now})
    await db.lists.update_one({"_id": doc["_id"]}, {"$set": {"items": items, "updated_at": now}})
    return "Invention saved."


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db = context.application.bot_data["db"]
    chat_id = update.effective_chat.id
    text = (update.message.text or "").strip()
    if not text:
        return

    # If we’re mid-question and user types text, store as comment if relevant
    st = await db.chat_state.find_one({"chat_id": chat_id}) or {}
    pending = st.get("pending", [])
    if pending and pending[0]["key"] == "gym.comment":
        await upsert_today(db, chat_id, {"gym.comment": text})
        await push_pending(db, chat_id, pending[1:])
        await ask_next_question(db, update, chat_id)
        return

    parsed = parse_user_message(text)

    # 1) lists
    msg = await apply_list_ops(db, chat_id, parsed)
    if msg:
        await update.message.reply_text(msg)
        return

    msg = await apply_invention(db, chat_id, parsed)
    if msg:
        await update.message.reply_text(msg)
        return

    # 2) daily updates
    updates = parsed.get("updates", {}) or {}
    if updates:
        await upsert_today(db, chat_id, updates)

    # 3) If user implied gym training, start question flow for missing gym fields + basics
    implied_trained = updates.get("gym.trained") is True or "gym.hardness_0_5" in updates
    if implied_trained:
        needed = []
        # If soreness missing, we rely on agent defaulting it; but enforce it anyway:
        if "gym.soreness_0_5" not in updates:
            await upsert_today(db, chat_id, {"gym.soreness_0_5": 0})

        # Ask anything not present yet today
        today = ct_today_str()
        doc = await db.daily_logs.find_one({"chat_id": chat_id, "date": today}) or {}

        def missing(path: str) -> bool:
            cur = doc
            for part in path.split("."):
                if not isinstance(cur, dict) or part not in cur:
                    return True
                cur = cur[part]
            return cur is None

        for q in default_evening_questions():
            if missing(q["key"]):
                needed.append(q)

        await push_pending(db, chat_id, needed)
        await ask_next_question(db, update, chat_id)
        return

    # Otherwise: just ack minimal
    await update.message.reply_text("Saved.")


async def pull_fitbit_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db = context.application.bot_data["db"]
    chat_id = update.effective_chat.id

    fb = build_fitbit_from_env()
    if not fb:
        await update.message.reply_text("No FITBIT_ACCESS_TOKEN set.")
        return

    date = ct_today_str()
    updates = {}

    steps = fb.get_steps(date)
    if steps is not None:
        updates["fitbit.steps"] = steps

    # TODO: parse resting HR, zones => min/max HR (or compute from intraday HR if you want)
    # TODO: parse sleep stages deep/rem/total
    # TODO: parse HRV fields

    if updates:
        await upsert_today(db, chat_id, updates)
        await update.message.reply_text(f"Fitbit pulled for {date}.")
    else:
        await update.message.reply_text("Fitbit returned nothing usable.")


def main():
    load_dotenv()

    token = env("TELEGRAM_BOT_TOKEN")
    mongo_uri = env("MONGODB_URI")
    db_name = env("DB_NAME")

    defaults = Defaults(tzinfo=CT)
    app = Application.builder().token(token).defaults(defaults).build()

    async def _post_init(application: Application):
        application.bot_data["db"] = await init_db(mongo_uri, db_name)

        # Schedule daily 6pm CT check-in (JobQueue uses app defaults tzinfo when time has no tzinfo) :contentReference[oaicite:3]{index=3}
        application.job_queue.run_daily(
            run_evening_job,
            time=dtime(hour=16, minute=39, tzinfo=CT),
            name="evening_checkin",
            chat_id=None,  # set per user after /start? see note below
        )

    app.post_init = _post_init

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("fitbit", pull_fitbit_today))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))

    # NOTE: JobQueue run_daily needs a chat_id. For multi-user, schedule per-chat on /start.
    # This template runs, but doesn't know who to message until you adapt scheduling below.

    app.run_polling()


if __name__ == "__main__":
    main()
