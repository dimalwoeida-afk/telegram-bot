"""
NordAssist Telegram Bot
Railway + Telegram + OpenRouter
Python 3.10+
"""

import base64
import logging
import os
import re
import sqlite3

from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
)

from telegram.error import Conflict, InvalidToken

from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    PreCheckoutQueryHandler,
    filters,
)


# ==========================================
# LOGGING
# ==========================================

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
)

logging.getLogger("httpx").setLevel(logging.WARNING)

log = logging.getLogger("nordassist")


# ==========================================
# CONFIGURATION
# ==========================================

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

AI_KEY = (
    os.getenv("OPENROUTER_API_KEY", "").strip()
    or os.getenv("OPENAI_API_KEY", "").strip()
)

AI_URL = os.getenv(
    "OPENAI_BASE_URL",
    "https://openrouter.ai/api/v1",
).strip().rstrip("/")

if AI_URL.endswith("/chat/completions"):
    AI_URL = AI_URL[:-len("/chat/completions")].rstrip("/")

AI_ENDPOINT = f"{AI_URL}/chat/completions"

AI_MODEL = os.getenv(
    "OPENAI_MODEL",
    "deepseek/deepseek-chat"
).strip()

SYSTEM_PROMPT = os.getenv(
    "SYSTEM_PROMPT",
    "You are NordAssist, a helpful AI assistant. Answer clearly and accurately."
)

try:
    OWNER_ID = int(os.getenv("OWNER_ID", "0").strip() or "0")
except ValueError:
    OWNER_ID = 0

FREE_LIMIT = max(0, int(os.getenv("FREE_LIMIT", "3")))

HISTORY_LIMIT = max(
    2,
    int(os.getenv("HISTORY_LIMIT", "20"))
)

REQUEST_TIMEOUT = float(os.getenv("AI_TIMEOUT", "90"))

DB_PATH = os.getenv("DB_PATH", "vip_users.db")


BOSS_PROMPT = (
    "Ты — NordAssist, персональный ИИ-ассистент создателя. "
    "Общайся уважительно и дружелюбно. При необходимости можешь "
    "обращаться к пользователю «Босс». "
    "Отвечай ясно, полезно и по существу."
)


# ==========================================
# ACCESS CONTROL
# ==========================================

def parse_ids(raw: str):

    ids = set()
    invalid = []

    for part in raw.replace(",", " ").replace(";", " ").split():

        try:
            ids.add(int(part))

        except ValueError:
            invalid.append(part)

    return ids, invalid


ALLOWED_USER_IDS, INVALID_ALLOWED_IDS = parse_ids(
    os.getenv("ALLOWED_USER_IDS", "")
)

LOCKED = bool(INVALID_ALLOWED_IDS) and not ALLOWED_USER_IDS


if INVALID_ALLOWED_IDS:
    log.warning(
        "Invalid ALLOWED_USER_IDS entries: %s",
        INVALID_ALLOWED_IDS
    )


def is_allowed_user(user_id: int) -> bool:

    if LOCKED:
        return False

    if OWNER_ID and user_id == OWNER_ID:
        return True

    return (
        not ALLOWED_USER_IDS
        or user_id in ALLOWED_USER_IDS
    )


def is_owner(user_id: int) -> bool:

    return bool(OWNER_ID) and user_id == OWNER_ID


# ==========================================
# DATABASE
# ==========================================

def db_connect():

    return sqlite3.connect(
        DB_PATH,
        timeout=20
    )


def init_db():

    with db_connect() as conn:

        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                expires_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                query TEXT NOT NULL,
                timestamp TEXT NOT NULL
            )
        """)

    if OWNER_ID:
        set_vip(OWNER_ID, 3650)


def set_vip(user_id: int, days: int):

    expires_at = (
        datetime.now(timezone.utc)
        + timedelta(days=days)
    )

    with db_connect() as conn:

        conn.execute(
            """
            INSERT OR REPLACE INTO users
            (user_id, expires_at)
            VALUES (?, ?)
            """,
            (
                user_id,
                expires_at.isoformat()
            )
        )


def is_vip(user_id: int):

    if is_owner(user_id):
        return True

    with db_connect() as conn:

        row = conn.execute(
            "SELECT expires_at FROM users WHERE user_id = ?",
            (user_id,)
        ).fetchone()

    if not row:
        return False

    try:

        expires_at = datetime.fromisoformat(row[0])

        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(
                tzinfo=timezone.utc
            )

        return datetime.now(timezone.utc) < expires_at

    except (TypeError, ValueError):

        log.exception(
            "Invalid VIP expiration date for user %s",
            user_id
        )

        return False


def log_query(user_id: int, query: str):

    with db_connect() as conn:

        conn.execute(
            """
            INSERT INTO logs
            (user_id, query, timestamp)
            VALUES (?, ?, ?)
            """,
            (
                user_id,
                query[:1000],
                datetime.now(timezone.utc).isoformat()
            )
        )


def get_stats():

    with db_connect() as conn:

        total_users = conn.execute(
            "SELECT COUNT(DISTINCT user_id) FROM logs"
        ).fetchone()[0]

        active_vips = conn.execute(
            """
            SELECT COUNT(*) FROM users
            WHERE expires_at > ?
            """,
            (
                datetime.now(timezone.utc).isoformat(),
            )
        ).fetchone()[0]

        top_queries = conn.execute(
            """
            SELECT query, COUNT(*) AS amount
            FROM logs
            GROUP BY query
            ORDER BY amount DESC
            LIMIT 5
            """
        ).fetchall()

    return total_users, active_vips, top_queries


init_db()


# ==========================================
# CONVERSATION HISTORY
# ==========================================

history = defaultdict(
    lambda: deque(maxlen=HISTORY_LIMIT)
)

user_message_count = defaultdict(int)


def clean_text(value: str):

    value = re.sub(
        r"\*\*(.*?)\*\*",
        r"\1",
        value,
        flags=re.DOTALL
    )

    value = re.sub(
        r"(?<!\w)\*(.*?)\*(?!\w)",
        r"\1",
        value,
        flags=re.DOTALL
    )

    value = value.replace("#", "")

    return value.strip()


# ==========================================
# OPENROUTER RESPONSE PARSER
# ==========================================

def extract_answer(data: dict):

    if isinstance(data, dict) and data.get("error"):

        error = data["error"]

        if isinstance(error, dict):
            detail = error.get("message") or str(error)
        else:
            detail = str(error)

        raise RuntimeError(
            f"OpenRouter сообщил ошибку: {detail}"
        )

    choices = (
        data.get("choices")
        if isinstance(data, dict)
        else None
    )

    if not choices:

        raise RuntimeError(
            "OpenRouter вернул ответ без choices. "
            + str(data)[:1200]
        )

    message = choices[0].get("message", {})

    content = message.get("content")

    if isinstance(content, str):

        answer = content.strip()

    elif isinstance(content, list):

        pieces = []

        for item in content:

            if (
                isinstance(item, dict)
                and item.get("type") == "text"
            ):
                pieces.append(item.get("text", ""))

        answer = "\n".join(pieces).strip()

    else:
        answer = ""

    if not answer:

        raise RuntimeError(
            "Модель вернула пустой ответ. "
            + str(data)[:1200]
        )

    return answer


# ==========================================
# OPENROUTER AI
# ==========================================

async def ask_ai(
    chat_id: int,
    user_text: str,
    image_base64: Optional[str] = None,
    user_id: int = 0
):

    if not AI_KEY:

        raise RuntimeError(
            "Не задан API-ключ. "
            "Добавь OPENAI_API_KEY в Railway Variables."
        )

    if not AI_MODEL:

        raise RuntimeError(
            "Переменная OPENAI_MODEL пустая."
        )

    system_prompt = (
        BOSS_PROMPT
        if is_owner(user_id)
        else SYSTEM_PROMPT
    )

    # TEXT OR IMAGE

    if image_base64:

        user_content = [

            {
                "type": "text",
                "text": user_text or "Опиши это изображение."
            },

            {
                "type": "image_url",
                "image_url": {
                    "url": (
                        "data:image/jpeg;base64,"
                        + image_base64
                    )
                }
            }

        ]

    else:

        user_content = user_text

    # PREPARE MESSAGES

    messages = [

        {
            "role": "system",
            "content": system_prompt
        },

        *list(history[chat_id]),

        {
            "role": "user",
            "content": user_content
        }

    ]

    headers = {

        "Authorization": f"Bearer {AI_KEY}",

        "Content-Type": "application/json",

        "HTTP-Referer": "https://railway.app",

        "X-OpenRouter-Title": "NordAssist"

    }

    payload = {

        "model": AI_MODEL,

        "messages": messages

    }

    log.info(
        "Sending OpenRouter request: endpoint=%s model=%s chat_id=%s image=%s",
        AI_ENDPOINT,
        AI_MODEL,
        chat_id,
        bool(image_base64)
    )

    # SEND REQUEST

    try:

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(
                REQUEST_TIMEOUT,
                connect=20
            )
        ) as client:

            response = await client.post(

                AI_ENDPOINT,

                headers=headers,

                json=payload

            )

    except httpx.TimeoutException as exc:

        raise RuntimeError(
            "OpenRouter не ответил вовремя. Попробуй ещё раз."
        ) from exc

    except httpx.RequestError as exc:

        log.exception(
            "Network error while contacting OpenRouter"
        )

        raise RuntimeError(
            "Сетевая ошибка при подключении к OpenRouter: "
            + type(exc).__name__
        ) from exc

    # CHECK HTTP STATUS

    if response.status_code < 200 or response.status_code >= 300:

        body = response.text[:1800]

        log.error(
            "OpenRouter HTTP %s at %s. Response body: %s",
            response.status_code,
            AI_ENDPOINT,
            body
        )

        raise RuntimeError(
            f"OpenRouter HTTP {response.status_code}: {body}"
        )

    # PARSE JSON

    try:

        data = response.json()

    except ValueError as exc:

        log.error(
            "OpenRouter returned non-JSON response: %s",
            response.text[:1000]
        )

        raise RuntimeError(
            "OpenRouter вернул ответ не в формате JSON."
        ) from exc

    answer = extract_answer(data)

    # SAVE SUCCESSFUL EXCHANGE

    history[chat_id].append(
        {
            "role": "user",
            "content": user_content
        }
    )

    history[chat_id].append(
        {
            "role": "assistant",
            "content": answer
        }
    )

    return answer


# ==========================================
# START COMMAND
# ==========================================

async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    user = update.effective_user
    message = update.effective_message

    if not user or not message:
        return

    if not is_allowed_user(user.id):

        await message.reply_text(
            "Доступ к NordAssist сейчас ограничен."
        )

        return

    if is_owner(user.id):

        await message.reply_text(
            "Здравствуйте, Босс!\n"
            "У вас безлимитный VIP-доступ.\n\n"
            "/stats — статистика\n"
            "/reset — очистить историю"
        )

    else:

        user_message_count[message.chat_id] = 0

        await message.reply_text(
            "Привет! Я NordAssist.\n"
            "Отправь текст или изображение, и я помогу."
        )


# ==========================================
# USER ID
# ==========================================

async def my_id(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    message = update.effective_message
    user = update.effective_user

    if message and user:

        await message.reply_text(
            f"Твой Telegram ID: {user.id}"
        )


# ==========================================
# STATISTICS
# ==========================================

async def stats(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    user = update.effective_user
    message = update.effective_message

    if (
        not user
        or not message
        or not is_owner(user.id)
    ):
        return

    total, vips, top_queries = get_stats()

    lines = [

        "📊 Панель Босса",

        "",

        f"Уникальных пользователей: {total}",

        f"Активных VIP: {vips}",

        "",

        "🔥 Топ-5 запросов:"

    ]

    if top_queries:

        for index, (query, count) in enumerate(
            top_queries,
            1
        ):

            lines.append(
                f"{index}. {query[:60]} — {count}"
            )

    else:

        lines.append(
            "Пока нет запросов."
        )

    await message.reply_text(
        "\n".join(lines)
    )


# ==========================================
# RESET COMMAND
# ==========================================

async def reset(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    user = update.effective_user
    message = update.effective_message

    if not user or not message:
        return

    chat_id = message.chat_id

    history.pop(chat_id, None)

    user_message_count[chat_id] = 0

    await message.reply_text(
        "История диалога и бесплатный лимит очищены."
    )


# ==========================================
# TEXT AND PHOTO HANDLER
# ==========================================

async def handle_text_and_photo(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    message = update.effective_message
    user = update.effective_user

    if not message or not user:
        return

    chat_id = message.chat_id
    user_id = user.id

    if not is_allowed_user(user_id):

        await message.reply_text(
            "Доступ к NordAssist сейчас ограничен."
        )

        return

    if not AI_KEY:

        await message.reply_text(
            "Не настроен API-ключ OpenRouter. "
            "Проверь OPENAI_API_KEY в Railway Variables."
        )

        return

    user_text = (
        message.text
        or message.caption
        or "Что изображено на этой картинке?"
    )

    image_b64 = None

    # DOWNLOAD PHOTO

    if message.photo:

        try:

            photo_file = await message.photo[-1].get_file()

            photo_bytes = await photo_file.download_as_bytearray()

            image_b64 = base64.b64encode(
                photo_bytes
            ).decode("ascii")

        except Exception:

            log.exception(
                "Could not download Telegram photo"
            )

            await message.reply_text(
                "Не получилось загрузить изображение из Telegram."
            )

            return

    vip = is_vip(user_id)

    # FREE LIMIT

    if (
        not vip
        and FREE_LIMIT
        and user_message_count[chat_id] >= FREE_LIMIT
    ):

        keyboard = InlineKeyboardMarkup([

            [
                InlineKeyboardButton(
                    "⭐ 1 неделя — 700 Stars",
                    callback_data="pay_7"
                )
            ],

            [
                InlineKeyboardButton(
                    "⭐ 1 месяц — 1450 Stars",
                    callback_data="pay_30"
                )
            ],

            [
                InlineKeyboardButton(
                    "⭐ 3 месяца — 3000 Stars",
                    callback_data="pay_90"
                )
            ]

        ])

        await message.reply_text(

            f"Бесплатный лимит ({FREE_LIMIT} сообщения) исчерпан.\n"
            "Выбери VIP-подписку:",

            reply_markup=keyboard

        )

        return

    if not vip:

        user_message_count[chat_id] += 1

    # LOG QUERY

    if not is_owner(user_id):

        try:

            log_query(
                user_id,
                user_text[:100]
            )

        except sqlite3.Error:

            log.exception(
                "Could not save query to database"
            )

    await context.bot.send_chat_action(
        chat_id=chat_id,
        action="typing"
    )

    # ASK AI

    try:

        answer = clean_text(

            await ask_ai(
                chat_id,
                user_text,
                image_b64,
                user_id
            )

        )

    except Exception as exc:

        log.exception(
            "AI request failed"
        )

        answer = (
            "Не удалось получить ответ от ИИ.\n\n"
            + str(exc)[:2500]
        )

    # SEND ANSWER

    if not answer:

        answer = "Модель вернула пустой ответ."

    for start_index in range(
        0,
        len(answer),
        4000
    ):

        await message.reply_text(
            answer[start_index:start_index + 4000]
        )


# ==========================================
# VIP PAYMENTS
# ==========================================

async def buy_vip_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    query = update.callback_query

    if not query:
        return

    await query.answer()

    plans = {

        "pay_7": (
            700,
            "VIP на 1 неделю"
        ),

        "pay_30": (
            1450,
            "VIP на 1 месяц"
        ),

        "pay_90": (
            3000,
            "VIP на 3 месяца"
        )

    }

    selected = plans.get(query.data)

    if not selected or not query.message:
        return

    stars, title = selected

    await context.bot.send_invoice(

        chat_id=query.message.chat_id,

        title=title,

        description="VIP-доступ к NordAssist",

        payload=query.data,

        provider_token="",

        currency="XTR",

        prices=[
            LabeledPrice(
                label=title,
                amount=stars
            )
        ]

    )


# ==========================================
# PRE-CHECKOUT
# ==========================================

async def pre_checkout(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    query = update.pre_checkout_query

    if query:

        await query.answer(
            ok=True
        )


# ==========================================
# SUCCESSFUL PAYMENT
# ==========================================

async def successful_payment(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    user = update.effective_user
    message = update.effective_message

    if (
        not user
        or not message
        or not message.successful_payment
    ):
        return

    payload = (
        message.successful_payment.invoice_payload
    )

    plans = {

        "pay_7": (
            7,
            "1 неделю"
        ),

        "pay_30": (
            30,
            "1 месяц"
        ),

        "pay_90": (
            90,
            "3 месяца"
        )

    }

    selected = plans.get(payload)

    if not selected:

        await message.reply_text(
            "Платёж получен, но тариф не распознан. "
            "Напиши администратору."
        )

        log.error(
            "Unknown successful payment payload: %s",
            payload
        )

        return

    days, period = selected

    set_vip(
        user.id,
        days
    )

    await message.reply_text(
        f"✅ Оплата прошла! VIP-доступ активирован на {period}."
    )


# ==========================================
# ERROR HANDLER
# ==========================================

async def on_error(
    update: object,
    context: ContextTypes.DEFAULT_TYPE
):

    error = context.error

    if isinstance(error, Conflict):

        log.error(
            "Telegram polling conflict: another bot process may be using the same token."
        )

        return

    if isinstance(error, InvalidToken):

        log.critical(
            "Telegram token is invalid. Check TELEGRAM_BOT_TOKEN."
        )

        return

    log.exception(
        "Unhandled Telegram update error",
        exc_info=error
    )


# ==========================================
# MAIN
# ==========================================

def main():

    if not TOKEN:

        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN is missing in Railway Variables."
        )

    if not AI_KEY:

        log.warning(
            "OPENAI_API_KEY / OPENROUTER_API_KEY is missing."
        )

    if not AI_URL.startswith("https://"):

        raise RuntimeError(
            "OPENAI_BASE_URL must start with https://"
        )

    log.info(
        "Starting NordAssist"
    )

    log.info(
        "OpenRouter endpoint: %s",
        AI_ENDPOINT
    )

    log.info(
        "OpenRouter model: %s",
        AI_MODEL
    )

    app = (
        Application
        .builder()
        .token(TOKEN)
        .build()
    )

    # COMMANDS

    app.add_handler(
        CommandHandler("start", start)
    )

    app.add_handler(
        CommandHandler("id", my_id)
    )

    app.add_handler(
        CommandHandler("stats", stats)
    )

    app.add_handler(
        CommandHandler("reset", reset)
    )

    # PAYMENTS

    app.add_handler(
        CallbackQueryHandler(
            buy_vip_callback,
            pattern=r"^pay_"
        )
    )

    app.add_handler(
        PreCheckoutQueryHandler(
            pre_checkout
        )
    )

    app.add_handler(
        MessageHandler(
            filters.SUCCESSFUL_PAYMENT,
            successful_payment
        )
    )

    # TEXT AND PHOTOS

    app.add_handler(
        MessageHandler(
            (filters.TEXT | filters.PHOTO) & ~filters.COMMAND,
            handle_text_and_photo
        )
    )

    app.add_error_handler(
        on_error
    )

    # START BOT

    app.run_polling(
        drop_pending_updates=True
    )


# ==========================================
# ENTRY POINT
# ==========================================

if __name__ == "__main__":

    main()
