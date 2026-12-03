"""Telegram bot starter for Railway: python-telegram-bot, long polling."""

import logging
import os
import time
from collections import defaultdict, deque

import httpx
from telegram import Update
from telegram.error import Conflict, InvalidToken, NetworkError
from telegram.ext import (Application, CommandHandler, ContextTypes,
                          MessageHandler, filters)

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=os.getenv("LOG_LEVEL", "INFO"))
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
AI_KEY = os.getenv("OPENAI_API_KEY", "").strip()
AI_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
AI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
SYSTEM_PROMPT = os.getenv("SYSTEM_PROMPT", "You are a helpful assistant in a Telegram chat. Keep answers short.")

def parse_ids(raw: str) -> tuple[set[int], list[str]]:
    ids, bad = set(), []
    for part in raw.replace(",", " ").replace(";", " ").split():
        try:
            ids.add(int(part))
        except ValueError:
            bad.append(part)
    return ids, bad

ALLOWED, BAD_IDS = parse_ids(os.getenv("ALLOWED_USER_IDS", ""))
LOCKED = bool(BAD_IDS) and not ALLOWED

history: dict[int, deque] = defaultdict(lambda: deque(maxlen=20))

# --- НОВОЕ: СЧЕТЧИК БЕСПЛАТНЫХ СООБЩЕНИЙ ---
user_msg_count = defaultdict(int)
FREE_LIMIT = 3
# -------------------------------------------

def allowed(update: Update) -> bool:
    if LOCKED:
        return False
    return not ALLOWED or (update.effective_user and update.effective_user.id in ALLOWED)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Сбрасываем счетчик при команде /start
    user_msg_count[update.effective_chat.id] = 0
    await update.message.reply_text("Привет! Я NordAssist. Опиши свою проблему с возвратом (магазин, сумма, что случилось).")

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("/start - перезапустить бота\n/reset - очистить историю и лимиты\n/help - помощь")

async def reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    history.pop(update.effective_chat.id, None)
    user_msg_count[update.effective_chat.id] = 0
    await update.effective_message.reply_text("История и лимит сообщений очищены.")

async def ask_ai(chat_id: int, text: str) -> str:
    history[chat_id].append({"role": "user", "content": text})
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(f"{AI_URL}/chat/completions", headers={"Authorization": f"Bearer {AI_KEY}"},
                              json={"model": AI_MODEL, "messages": [{"role": "system", "content": SYSTEM_PROMPT}, *history[chat_id]]})
    r.raise_for_status()
    answer = r.json()["choices"][0]["message"]["content"]
    history[chat_id].append({"role": "assistant", "content": answer})
    return answer

async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    
    if not allowed(update):
        await update.message.reply_text(f"Not allowed. Ask the owner to add your ID ({update.effective_user.id}) to ALLOWED_USER_IDS.")
        return
        
    if not AI_KEY:
        await update.message.reply_text(update.message.text)
        return

    # --- ПРОВЕРКА ЛИМИТА ---
    if user_msg_count[chat_id] >= FREE_LIMIT:
        await update.message.reply_text(
            "Бесплатный лимит консультаций (3 сообщения) исчерпан. 🛑\n\n"
            "Чтобы получить полный разбор твоего кейса, скрипт для поддержки и инструкцию, как дожать магазин, напиши моему создателю: @Твой_Ник_Тут"
        )
        return
    
    user_msg_count[chat_id] += 1
    # -----------------------

    await context.bot.send_chat_action(chat_id, "typing")
    try:
        answer = await ask_ai(chat_id, update.message.text)
    except Exception as e:
        log.warning("AI request failed: %s", e)
        answer = f"AI request failed: {e}"
    for i in range(0, len(answer), 4096):
        await update.message.reply_text(answer[i:i + 4096])

async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    if isinstance(context.error, Conflict):
        log.error("Another copy of this bot is polling the same token. Stop it, or give this one its own token.")
        return
    log.error("Update failed", exc_info=context.error)

def idle(reason: str) -> None:
    log.error("%s Set TELEGRAM_BOT_TOKEN (from @BotFather) in the Variables tab; Railway redeploys.", reason)
    while True:
        time.sleep(3600)

def main() -> None:
    if BAD_IDS:
        log.error("ALLOWED_USER_IDS takes numeric IDs; ignoring %s. Send /id to the bot for yours.%s",
                  ", ".join(BAD_IDS), " Nobody can chat until it holds one." if LOCKED else "")
    if not TOKEN:
        idle("TELEGRAM_BOT_TOKEN is empty.")
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("reset", reset))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    app.add_error_handler(on_error)
    log.info("Starting (%s, %s)", f"AI: {AI_MODEL}" if AI_KEY else "echo mode",
             "locked" if LOCKED else f"{len(ALLOWED)} allowed users" if ALLOWED else "open to everyone")
    delay = 5
    while True:
        try:
            app.run_polling(drop_pending_updates=True, close_loop=False)
            return
        except InvalidToken:
            idle("Telegram rejected TELEGRAM_BOT_TOKEN.")
        except NetworkError as e:
            log.warning("Can't reach Telegram (%s); retrying in %d s.", e, delay)
            time.sleep(delay)
            delay = min(delay * 2, 300)

if __name__ == "__main__":
    main()
