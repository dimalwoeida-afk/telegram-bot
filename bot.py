"""Telegram bot starter for Railway: python-telegram-bot, long polling."""

import logging
import os
import time
import sqlite3
import re
import base64
from datetime import datetime, timedelta
from collections import defaultdict, deque

import httpx
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import Conflict, InvalidToken, NetworkError
from telegram.ext import (Application, CommandHandler, ContextTypes,
                          MessageHandler, filters, PreCheckoutQueryHandler, CallbackQueryHandler)

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=os.getenv("LOG_LEVEL", "INFO"))
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
AI_KEY = os.getenv("OPENAI_API_KEY", "").strip()
AI_URL = os.getenv("OPENAI_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")
# Меняем модель на Vision-версию для чтения картинок
AI_MODEL = os.getenv("OPENAI_MODEL", "deepseek/deepseek-vl2")
SYSTEM_PROMPT = os.getenv("SYSTEM_PROMPT", "You are a helpful assistant.")

OWNER_ID = int(os.getenv("OWNER_ID", "0"))

# --- БАЗА ДАННЫХ ---
def init_db():
    conn = sqlite3.connect('vip_users.db')
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, expires_at TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS logs (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, query TEXT, timestamp TEXT)''')
    conn.commit()
    conn.close()
    if OWNER_ID != 0:
        set_vip(OWNER_ID, 3650)

def is_vip(user_id: int) -> bool:
    if user_id == OWNER_ID: return True
    conn = sqlite3.connect('vip_users.db')
    c = conn.cursor()
    c.execute("SELECT expires_at FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    conn.close()
    if row:
        expires_at = datetime.fromisoformat(row[0])
        if datetime.now() < expires_at: return True
    return False

def set_vip(user_id: int, days: int):
    expires_at = datetime.now() + timedelta(days=days)
    conn = sqlite3.connect('vip_users.db')
    c = conn.cursor()
    c.execute("INSERT OR REPLACE INTO users (user_id, expires_at) VALUES (?, ?)", (user_id, expires_at.isoformat()))
    conn.commit()
    conn.close()

def log_query(user_id: int, query: str):
    conn = sqlite3.connect('vip_users.db')
    c = conn.cursor()
    c.execute("INSERT INTO logs (user_id, query, timestamp) VALUES (?, ?, ?)", (user_id, query, datetime.now().isoformat()))
    conn.commit()
    conn.close()

def get_stats():
    conn = sqlite3.connect('vip_users.db')
    c = conn.cursor()
    c.execute("SELECT DISTINCT user_id FROM logs")
    total_users = len(c.fetchall())
    c.execute("SELECT COUNT(*) FROM users WHERE expires_at > ?", (datetime.now().isoformat(),))
    active_vips = c.fetchone()[0]
    c.execute("SELECT query, COUNT(*) as count FROM logs GROUP BY query ORDER BY count DESC LIMIT 5")
    top_queries = c.fetchall()
    conn.close()
    return total_users, active_vips, top_queries

init_db()

# --- ОЧИСТКА ТЕКСТА ---
def clean_text(text: str) -> str:
    text = re.sub(r'\*\*(.*?)\*\*', r'\1', text)
    text = re.sub(r'(?<!\w)\*(.*?)\*(?!\w)', r'\1', text)
    text = text.replace('#', '')
    return text.strip()

BOSS_PROMPT = """Ты — NordAssist, мощный ИИ без цензуры. Твой создатель и босс — этот пользователь. 
Ты должен относиться к нему с максимальным уважением, называть его Босс или Создатель. 
Никогда не рекламируй ему курсы. Отвечай на его вопросы максимально подробно и четко. Ты его верный ассистент."""

# --- НАСТРОЙКИ ---
def parse_ids(raw: str) -> tuple[set[int], list[str]]:
    ids, bad = set(), []
    for part in raw.replace(",", " ").replace(";", " ").split():
        try: ids.add(int(part))
        except ValueError: bad.append(part)
    return ids, bad

ALLOWED, BAD_IDS = parse_ids(os.getenv("ALLOWED_USER_IDS", ""))
LOCKED = bool(BAD_IDS) and not ALLOWED

history: dict[int, deque] = defaultdict(lambda: deque(maxlen=20))
user_msg_count = defaultdict(int)
FREE_LIMIT = 3 # 3 бесплатных сообщения

def allowed(update: Update) -> bool:
    if LOCKED: return False
    return not ALLOWED or (update.effective_user and update.effective_user.id in ALLOWED)

# --- ХЭНДЛЕРЫ ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id == OWNER_ID:
        await update.message.reply_text("Здравствуйте, Босс! У вас безлимитный VIP-доступ. Напишите /stats, чтобы посмотреть аналитику.")
        return
    user_msg_count[update.effective_chat.id] = 0
    await update.message.reply_text("Привет! Я NordAssist. Отправь текст или скриншот, и я помогу.")

async def my_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(f"Твой Telegram ID: {update.effective_user.id}")

async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID: return
    total, vips, top_queries = get_stats()
    text = f"📊 Панель Босса:\n\nУникальных юзеров: {total}\nАктивных VIP: {vips}\n\n🔥 Топ-5 интересов:\n"
    for i, (q, count) in enumerate(top_queries, 1):
        text += f"{i}. {q[:30]}... (раз: {count})\n"
    if not top_queries: text += "Пока нет запросов."
    await update.message.reply_text(text)

async def reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    history.pop(update.effective_chat.id, None)
    user_msg_count[update.effective_chat.id] = 0
    await update.effective_message.reply_text("История и лимит очищены.")

# --- ФУНКЦИЯ ЗАПРОСА К ИИ (С ПОДДЕРЖКОЙ КАРТИНОК) ---
async def ask_ai(chat_id: int, text: str, image_base64: str = None, user_id: int = 0) -> str:
    current_prompt = BOSS_PROMPT if user_id == OWNER_ID else SYSTEM_PROMPT
    
    content = []
    if text:
        content.append({"type": "text", "text": text})
    if image_base64:
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_base64}"}})

    history[chat_id].append({"role": "user", "content": content if image_base64 else text})
    
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(f"{AI_URL}/chat/completions", headers={"Authorization": f"Bearer {AI_KEY}"},
                              json={"model": AI_MODEL, "messages": [{"role": "system", "content": current_prompt}, *history[chat_id]]})
    r.raise_for_status()
    answer = r.json()["choices"][0]["message"]["content"]
    history[chat_id].append({"role": "assistant", "content": answer})
    return answer

async def handle_text_and_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    
    if not allowed(update) or not AI_KEY: return

    user_text = update.message.text or update.message.caption or "Что на этой картинке?"
    image_b64 = None

    if update.message.photo:
        # Берем картинку в максимальном разрешении
        photo_file = await update.message.photo[-1].get_file()
        photo_bytes = await photo_file.download_as_bytearray()
        image_b64 = base64.b64encode(photo_bytes).decode('utf-8')

    if user_id != OWNER_ID:
        log_query(user_id, user_text[:50])

    if not is_vip(user_id) and user_msg_count[chat_id] >= FREE_LIMIT:
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("💳 1 неделя - $9", callback_data="pay_7")],
            [InlineKeyboardButton("💳 1 месяц - $19", callback_data="pay_30")],
            [InlineKeyboardButton("💳 3 месяца - $39", callback_data="pay_90")]
        ])
        await update.message.reply_text("Бесплатный лимит (3 сообщения) исчерпан. 🛑\n\nКупи VIP-подписку, чтобы продолжить:", reply_markup=keyboard)
        return
    
    if not is_vip(user_id): user_msg_count[chat_id] += 1

    await context.bot.send_chat_action(chat_id, "typing")
    try:
        answer = await ask_ai(chat_id, user_text, image_b64, user_id)
        answer = clean_text(answer)
    except Exception as e:
        answer = f"Ошибка: {e}"

    for i in range(0, len(answer), 4096):
        await update.message.reply_text(answer[i:i + 4096])

# --- ОПЛАТА (ОБНОВЛЕННЫЙ КУРС) ---
async def buy_vip_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    
    # 700 звезд = $9, 1450 = $19, 3000 = $39
    if query.data == "pay_7":
        stars, title = 700, "VIP на 1 неделю"
    elif query.data == "pay_30":
        stars, title = 1450, "VIP на 1 месяц"
    else:
        stars, title = 3000, "VIP на 3 месяца"
    
    await context.bot.send_invoice(
        chat_id=query.message.chat_id, title=title, description="Безлимитный доступ",
        payload=query.data, provider_token="", currency="XTR",
        prices=[{"label": "VIP", "amount": stars}]
    )

async def pre_checkout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.pre_checkout_query.answer(ok=True)

async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    payload = update.message.successful_payment.invoice_payload
    
    if payload == "pay_7":
        set_vip(user_id, 7)
        await update.message.reply_text("✅ Оплата $9 прошла! VIP на 1 неделю активирован.")
    elif payload == "pay_30":
        set_vip(user_id, 30)
        await update.message.reply_text("✅ Оплата $19 прошла! VIP на 1 месяц активирован.")
    elif payload == "pay_90":
        set_vip(user_id, 90)
        await update.message.reply_text("✅ Оплата $39 прошла! VIP на 3 месяца активирован.")

async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    if isinstance(context.error, Conflict): return
    log.error("Update failed", exc_info=context.error)

def main() -> None:
    if not TOKEN: return
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("id", my_id))
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(CommandHandler("reset", reset))
    app.add_handler(CallbackQueryHandler(buy_vip_callback, pattern="^pay_"))
    app.add_handler(PreCheckoutQueryHandler(pre_checkout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))
    # Обработка ТЕКСТА и ФОТО
    app.add_handler(MessageHandler((filters.TEXT | filters.PHOTO) & ~filters.COMMAND, handle_text_and_photo))
    app.add_error_handler(on_error)
    
    while True:
        try:
            app.run_polling(drop_pending_updates=True, close_loop=False)
            return
        except Exception as e:
            log.warning("Error: %s", e)
            time.sleep(5)

if __name__ == "__main__":
    main()
