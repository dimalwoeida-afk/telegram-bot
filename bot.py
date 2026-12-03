"""
NordAssist Telegram Bot
Railway deployment
Dependencies: python-telegram-bot>=20,<23, httpx>=0.25
"""
import base64
import html
import logging
import os
import re
import sqlite3
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
import httpx
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice
from telegram.constants import ParseMode
from telegram.error import Conflict, Forbidden, InvalidToken, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, PreCheckoutQueryHandler, filters

logging.basicConfig(format='%(asctime)s %(levelname)s %(name)s: %(message)s', level=os.getenv('LOG_LEVEL', 'INFO').upper())
logging.getLogger('httpx').setLevel(logging.WARNING)
log = logging.getLogger('nordassist')

TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
AI_KEY = os.getenv('OPENROUTER_API_KEY', '').strip() or os.getenv('OPENAI_API_KEY', '').strip()
AI_URL = os.getenv('OPENAI_BASE_URL', 'https://openrouter.ai/api/v1').strip().rstrip('/')

if AI_URL.endswith('/chat/completions'):
    AI_URL = AI_URL[:-len('/chat/completions')].rstrip('/')

AI_ENDPOINT = f'{AI_URL}/chat/completions'
AI_MODEL = os.getenv('OPENAI_MODEL', 'deepseek/deepseek-chat').strip()
SYSTEM_PROMPT = os.getenv('SYSTEM_PROMPT', 'You are NordAssist, a helpful AI assistant. Answer clearly and accurately.')
BOSS_PROMPT = 'Ты — NordAssist, персональный ИИ-ассистент создателя. Общайся уважительно и дружелюбно, можешь обращаться к нему «Босс». Отвечай ясно, полезно и по существу.'

try:
    OWNER_ID = int(os.getenv('OWNER_ID', '0').strip() or '0')
except ValueError:
    OWNER_ID = 0

DB_PATH = os.getenv('DB_PATH', 'vip_users.db')
FREE_LIMIT = max(0, int(os.getenv('FREE_LIMIT', '3')))
HISTORY_LIMIT = max(2, int(os.getenv('HISTORY_LIMIT', '8')))
AI_TIMEOUT = float(os.getenv('AI_TIMEOUT', '90'))
VIP_BRAND = os.getenv('VIP_BRAND', 'NordAssist').strip() or 'NordAssist'
VIP_SUPPORT_TEXT = os.getenv('VIP_SUPPORT_TEXT', 'Если возникнут вопросы, напишите администрации.').strip()


def parse_ids(raw):
    valid, invalid = set(), []
    for item in raw.replace(',', ' ').replace(';', ' ').split():
        try:
            valid.add(int(item))
        except ValueError:
            invalid.append(item)
    return valid, invalid


ALLOWED_USER_IDS, INVALID_IDS = parse_ids(os.getenv('ALLOWED_USER_IDS', ''))
LOCKED = bool(INVALID_IDS) and not ALLOWED_USER_IDS

if INVALID_IDS:
    log.warning('Invalid ALLOWED_USER_IDS entries ignored: %s', INVALID_IDS)


def is_owner(user_id):
    return bool(OWNER_ID) and user_id == OWNER_ID


def is_allowed(user_id):
    if LOCKED:
        return False
    return is_owner(user_id) or not ALLOWED_USER_IDS or user_id in ALLOWED_USER_IDS


def db():
    return sqlite3.connect(DB_PATH, timeout=20)


def init_db():
    with db() as conn:
        conn.execute('''
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                expires_at TEXT NOT NULL
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                query TEXT,
                timestamp TEXT
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS known_users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                last_seen TEXT
            )
        ''')
    if OWNER_ID:
        set_vip(OWNER_ID, 3650)


def remember_user(user):
    if not user:
        return
    with db() as conn:
        conn.execute('''
            INSERT INTO known_users (user_id, username, first_name, last_seen)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                first_name=excluded.first_name,
                last_seen=excluded.last_seen
        ''', (user.id, user.username or '', user.first_name or '', datetime.now(timezone.utc).isoformat()))


def set_vip(user_id, days):
    expires = datetime.now(timezone.utc) + timedelta(days=days)
    with db() as conn:
        conn.execute('''
            INSERT OR REPLACE INTO users (user_id, expires_at)
            VALUES (?, ?)
        ''', (user_id, expires.isoformat()))
    return expires


def get_vip_expiry(user_id):
    with db() as conn:
        row = conn.execute('SELECT expires_at FROM users WHERE user_id=?', (user_id,)).fetchone()

    if not row:
        return None

    try:
        expiry = datetime.fromisoformat(row[0])
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        return expiry
    except (TypeError, ValueError):
        log.exception('Invalid VIP expiry for user %s', user_id)
        return None


def is_vip(user_id):
    if is_owner(user_id):
        return True
    expiry = get_vip_expiry(user_id)
    return bool(expiry and datetime.now(timezone.utc) < expiry)


def remove_vip(user_id):
    with db() as conn:
        cursor = conn.execute('DELETE FROM users WHERE user_id=?', (user_id,))
    return cursor.rowcount > 0


def add_log(user_id, query):
    with db() as conn:
        conn.execute(
            'INSERT INTO logs (user_id, query, timestamp) VALUES (?, ?, ?)',
            (user_id, query[:1000], datetime.now(timezone.utc).isoformat())
        )


def get_stats():
    with db() as conn:
        total = conn.execute('SELECT COUNT(DISTINCT user_id) FROM logs').fetchone()[0]
        vip_count = conn.execute(
            'SELECT COUNT(*) FROM users WHERE expires_at > ?',
            (datetime.now(timezone.utc).isoformat(),)
        ).fetchone()[0]
        top = conn.execute('''
            SELECT query, COUNT(*) AS amount
            FROM logs GROUP BY query
            ORDER BY amount DESC LIMIT 5
        ''').fetchall()
    return total, vip_count, top


def get_vip_list():
    now = datetime.now(timezone.utc).isoformat()
    with db() as conn:
        return conn.execute('''
            SELECT users.user_id, users.expires_at,
                   known_users.username, known_users.first_name
            FROM users
            LEFT JOIN known_users ON users.user_id=known_users.user_id
            WHERE users.expires_at > ?
            ORDER BY users.expires_at ASC
        ''', (now,)).fetchall()


init_db()

history = defaultdict(lambda: deque(maxlen=HISTORY_LIMIT))
user_message_count = defaultdict(int)


def clean_text(text):
    text = re.sub(r'\*\*(.*?)\*\*', r'\1', text, flags=re.DOTALL)
    text = re.sub(r'(?<!\w)\*(.*?)\*(?!\w)', r'\1', text, flags=re.DOTALL)
    text = re.sub(r'^\s*[-•]\s*', '', text, flags=re.MULTILINE)
    return text.replace('#', '').strip()


def format_date(value):
    return value.astimezone(timezone.utc).strftime('%d.%m.%Y в %H:%M UTC')


def vip_message(days, expiry, granted_by='администрации'):
    safe_brand = html.escape(VIP_BRAND)
    safe_support = html.escape(VIP_SUPPORT_TEXT)

    return f'''💜 <b>✦ VIP ДОСТУП АКТИВИРОВАН ✦</b>
━━━━━━━━━━━━━━━━━━

🎉 <b>Поздравляем!</b>
Вам предоставлен эксклюзивный доступ к <b>{safe_brand}</b>.

👑 <b>ВАША ПОДПИСКА</b>
┊ Тариф: <b>VIP PREMIUM</b>
┊ Срок: <b>{days} дн.</b>
┊ Действует до: <b>{format_date(expiry)}</b>
┊ Статус: <b>🟢 АКТИВЕН</b>

━━━━━━━━━━━━━━━━━━
✨ Доступ выдан {html.escape(granted_by)}.

💬 <i>{safe_support}</i>
Спасибо, что выбираете нас! 💜'''


async def notify_vip_recipient(context, user_id, days, expiry, granted_by):
    try:
        await context.bot.send_message(
            chat_id=user_id,
            text=vip_message(days, expiry, granted_by),
            parse_mode=ParseMode.HTML
        )
        return True
    except Forbidden:
        return False
    except TelegramError:
        log.exception('Could not send VIP notification to %s', user_id)
        return False


async def require_owner(update):
    user = update.effective_user
    message = update.effective_message

    if not user or not message:
        return False

    if not is_owner(user.id):
        await message.reply_text('⛔ Эта команда доступна только владельцу бота.')
        return False

    return True


def parse_ai_answer(data):
    if isinstance(data, dict) and data.get('error'):
        error = data['error']
        detail = error.get('message', str(error)) if isinstance(error, dict) else str(error)
        raise RuntimeError(f'OpenRouter: {detail}')

    choices = data.get('choices') if isinstance(data, dict) else None

    if not choices:
        raise RuntimeError('OpenRouter не вернул choices: ' + str(data)[:1000])

    content = choices[0].get('message', {}).get('content')

    if isinstance(content, str):
        answer = content.strip()
    elif isinstance(content, list):
        answer = '\n'.join(
            part.get('text', '')
            for part in content
            if isinstance(part, dict) and part.get('type') == 'text'
        ).strip()
    else:
        answer = ''

    if not answer:
        raise RuntimeError('Модель вернула пустой ответ.')

    return answer


async def ask_ai(chat_id, user_text, image_base64=None, user_id=0):
    if not AI_KEY:
        raise RuntimeError('Не задан OPENAI_API_KEY в Railway Variables.')

    if not AI_MODEL:
        raise RuntimeError('OPENAI_MODEL пустая.')

    prompt = BOSS_PROMPT if is_owner(user_id) else SYSTEM_PROMPT

    if image_base64:
        user_content = [
            {'type': 'text', 'text': user_text or 'Опиши изображение.'},
            {
                'type': 'image_url',
                'image_url': {
                    'url': f'data:image/jpeg;base64,{image_base64}'
                }
            }
        ]
    else:
        user_content = user_text

    messages = [
        {'role': 'system', 'content': prompt},
        *list(history[chat_id]),
        {'role': 'user', 'content': user_content}
    ]

    headers = {
        'Authorization': f'Bearer {AI_KEY}',
        'Content-Type': 'application/json',
        'HTTP-Referer': 'https://railway.app',
        'X-Title': VIP_BRAND
    }

    payload = {
        'model': AI_MODEL,
        'messages': messages
    }

    log.info('OpenRouter request: endpoint=%s model=%s', AI_ENDPOINT, AI_MODEL)

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(AI_TIMEOUT, connect=20)
        ) as client:
            response = await client.post(
                AI_ENDPOINT,
                headers=headers,
                json=payload
            )
    except httpx.TimeoutException as exc:
        raise RuntimeError('OpenRouter не ответил вовремя. Попробуйте ещё раз.') from exc
    except httpx.RequestError as exc:
        log.exception('OpenRouter network error')
        raise RuntimeError(f'Ошибка сети OpenRouter: {type(exc).__name__}') from exc

    if not response.is_success:
        body = response.text[:1800]
        log.error('OpenRouter HTTP %s: %s', response.status_code, body)
        raise RuntimeError(f'OpenRouter HTTP {response.status_code}: {body}')

    try:
        data = response.json()
    except ValueError as exc:
        raise RuntimeError('OpenRouter вернул не JSON.') from exc

    answer = parse_ai_answer(data)

    history[chat_id].append({'role': 'user', 'content': user_content})
    history[chat_id].append({'role': 'assistant', 'content': answer})

    return answer


async def handle_menu_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    await query.answer()

    if query.data == 'pay_menu':
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton('⭐ 1 неделя — 700 Stars', callback_data='pay_7')],
            [InlineKeyboardButton('⭐ 1 месяц — 1450 Stars', callback_data='pay_30')],
            [InlineKeyboardButton('⭐ 3 месяца — 3000 Stars', callback_data='pay_90')],
            [InlineKeyboardButton('↩️ Назад', callback_data='back_to_start')]
        ])
        await query.edit_message_text(
            '💳 <b>Выбери тариф:</b>\n\nОплата проходит через Telegram Stars.',
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML
        )
    elif query.data == 'my_profile':
        expiry = get_vip_expiry(query.from_user.id)
        status = "🟢 VIP Активен" if is_vip(query.from_user.id) else "🔴 Бесплатный доступ"
        date_text = f"До: {format_date(expiry)}" if expiry else "Купи VIP, чтобы снять лимиты."
        
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton('↩️ Назад', callback_data='back_to_start')]])
        
        await query.edit_message_text(
            f'👤 <b>Твой профиль</b>\n\n'
            f'🆔 ID: <code>{query.from_user.id}</code>\n'
            f'📊 Статус: <b>{status}</b>\n'
            f'{date_text}',
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard
        )
    elif query.data == 'help_menu':
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton('↩️ Назад', callback_data='back_to_start')]])
        await query.edit_message_text(
            '📖 <b>Помощь</b>\n\n'
            'Отправь мне текст или картинку, и я постараюсь помочь.\n'
            'Я умею программировать, искать инфу, делать схемы и многое другое.\n\n'
            'По вопросам работы бота пиши сюда: @NordAssistSup',
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard
        )
    elif query.data == 'admin_stats' and is_owner(query.from_user.id):
        total, vips, top = get_stats()
        lines = [
            '📊 <b>ПАНЕЛЬ NORDAssIST</b>',
            f'👥 Уникальных: <b>{total}</b>',
            f'👑 Активных VIP: <b>{vips}</b>',
            '🔥 <b>Топ запросов:</b>'
        ]
        if top:
            for idx, (q, c) in enumerate(top, 1):
                lines.append(f'{idx}. {html.escape(q[:40])} — {c}')
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton('↩️ Назад', callback_data='back_to_start')]])
        await query.edit_message_text('\n'.join(lines), parse_mode=ParseMode.HTML, reply_markup=keyboard)
    elif query.data == 'admin_viplist' and is_owner(query.from_user.id):
        rows = get_vip_list()
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton('↩️ Назад', callback_data='back_to_start')]])
        if not rows:
            await query.edit_message_text('👑 Активных VIP-подписок нет.', reply_markup=keyboard)
            return
        lines = ['👑 <b>АКТИВНЫЕ VIP</b>\n']
        for uid, exp, uname, fname in rows:
            name = html.escape(fname or uname or 'Пользователь')
            expiry_dt = datetime.fromisoformat(exp)
            lines.append(f'• <b>{name}</b> (ID: <code>{uid}</code>) До: {format_date(expiry_dt)}')
        await query.edit_message_text('\n\n'.join(lines), parse_mode=ParseMode.HTML, reply_markup=keyboard)
    elif query.data == 'back_to_start':
        await start(update, context)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    message = update.effective_message
    query = update.callback_query

    if not user:
        return

    if not query:
        remember_user(user)

    if not is_allowed(user.id):
        if query:
            await query.edit_message_text('⛔ Доступ к NordAssist ограничен.')
        else:
            await message.reply_text('⛔ Доступ к NordAssist ограничен.')
        return

    if is_owner(user.id):
        text = '''💜 <b>Добро пожаловать, Босс!</b>

👑 У вас безлимитный VIP-доступ. Я готов к работе.

⚙️ <b>Команды управления:</b>
/stats — статистика
/givevip ID ДНИ — выдать VIP
/removevip ID — забрать VIP
/viplist — список VIP
/reset — очистить историю'''

        owner_keyboard = [
            [InlineKeyboardButton('📊 Статистика', callback_data='admin_stats')],
            [InlineKeyboardButton('👑 Список VIP', callback_data='admin_viplist')],
            [InlineKeyboardButton('💳 Меню оплаты', callback_data='pay_menu')]
        ]
        reply_markup = InlineKeyboardMarkup(owner_keyboard)
    else:
        if not query:
            user_message_count[message.chat_id] = 0
        text = (
            '💜 Привет! Я <b>NordAssist</b>.\n'
            'Я умею писать код, искать информацию, обходить блокировки и решать сложные задачи.\n\n'
            'Выбери действие на панели ниже 👇'
        )
        keyboard = [
            [InlineKeyboardButton('💳 Купить VIP', callback_data='pay_menu')],
            [InlineKeyboardButton('👤 Мой профиль', callback_data='my_profile')],
            [InlineKeyboardButton('📖 Помощь', callback_data='help_menu')]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)

    if query:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
    else:
        await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)


async def my_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    message = update.effective_message

    if user and message:
        remember_user(user)
        await message.reply_text(
            f'🆔 Твой Telegram ID: <code>{user.id}</code>',
            parse_mode=ParseMode.HTML
        )


async def ip_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message

    if message:
        await message.reply_text(
            '🔒 <b>IP-адрес пользователя</b>\n\n'
            'Telegram не передаёт ботам IP-адреса людей. '
            'Поэтому NordAssist не может узнать реальный IP человека '
            'по сообщению или команде /ip.',
            parse_mode=ParseMode.HTML
        )


async def reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user

    if not message or not user:
        return

    history.pop(message.chat_id, None)
    user_message_count[message.chat_id] = 0

    await message.reply_text('🧹 История диалога и бесплатный лимит очищены.')


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_owner(update):
        return

    message = update.effective_message
    total, vips, top = get_stats()

    lines = [
        '📊 <b>ПАНЕЛЬ NORDAssIST</b>',
        '',
        f'👥 Уникальных пользователей: <b>{total}</b>',
        f'👑 Активных VIP: <b>{vips}</b>',
        '',
        '🔥 <b>Популярные запросы:</b>'
    ]

    if top:
        for index, (query, count) in enumerate(top, 1):
            lines.append(f'{index}. {html.escape(query[:70])} — {count}')
    else:
        lines.append('Пока нет запросов.')

    await message.reply_text('\n'.join(lines), parse_mode=ParseMode.HTML)


async def give_vip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_owner(update):
        return

    message = update.effective_message

    try:
        target_id = int(context.args[0])
        days = int(context.args[1])

        if target_id <= 0 or not 1 <= days <= 3650:
            raise ValueError

    except (IndexError, ValueError):
        await message.reply_text(
            '⚙️ <b>Выдача VIP</b>\n\n'
            'Использование:\n'
            '<code>/givevip ID ДНИ</code>\n\n'
            'Пример:\n'
            '<code>/givevip 123456789 30</code>',
            parse_mode=ParseMode.HTML
        )
        return

    expiry = set_vip(target_id, days)

    delivered = await notify_vip_recipient(
        context,
        target_id,
        days,
        expiry,
        'администрацией NordAssist'
    )

    status = (
        '📨 Уведомление отправлено пользователю.'
        if delivered
        else '⚠️ VIP выдан, но сообщение не доставлено. Пользователь должен открыть бота через /start.'
    )

    await message.reply_text(
        f'💜 <b>VIP УСПЕШНО ВЫДАН</b>\n'
        f'━━━━━━━━━━━━━━━━━━\n'
        f'🆔 ID: <code>{target_id}</code>\n'
        f'👑 Тариф: <b>VIP PREMIUM</b>\n'
        f'📅 Срок: <b>{days} дней</b>\n'
        f'⏳ До: <b>{format_date(expiry)}</b>\n\n'
        f'{status}',
        parse_mode=ParseMode.HTML
    )


async def remove_vip_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_owner(update):
        return

    message = update.effective_message

    try:
        target_id = int(context.args[0])
        if target_id <= 0:
            raise ValueError
    except (IndexError, ValueError):
        await message.reply_text(
            'Использование: <code>/removevip ID</code>',
            parse_mode=ParseMode.HTML
        )
        return

    removed = remove_vip(target_id)

    if not removed:
        await message.reply_text('ℹ️ У этого пользователя нет активной VIP-записи.')
        return

    try:
        await context.bot.send_message(
            chat_id=target_id,
            text='ℹ️ <b>ИЗМЕНЕНИЕ ПОДПИСКИ</b>\n\nВаш VIP-доступ NordAssist был отключён администрацией.',
            parse_mode=ParseMode.HTML
        )
        notified = 'Пользователь уведомлён.'
    except TelegramError:
        notified = 'Не удалось отправить уведомление пользователю.'

    await message.reply_text(
        f'✅ VIP удалён у <code>{target_id}</code>.\n{notified}',
        parse_mode=ParseMode.HTML
    )


async def vip_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_owner(update):
        return

    message = update.effective_message

    try:
        target_id = int(context.args[0])
        if target_id <= 0:
            raise ValueError
    except (IndexError, ValueError):
        await message.reply_text(
            'Использование: <code>/vipinfo ID</code>',
            parse_mode=ParseMode.HTML
        )
        return

    expiry = get_vip_expiry(target_id)

    if not expiry or datetime.now(timezone.utc) >= expiry:
        await message.reply_text(
            f'ℹ️ У <code>{target_id}</code> нет активного VIP.',
            parse_mode=ParseMode.HTML
        )
        return

    await message.reply_text(
        f'👑 <b>ИНФОРМАЦИЯ О VIP</b>\n\n'
        f'🆔 ID: <code>{target_id}</code>\n'
        f'🟢 Статус: <b>АКТИВЕН</b>\n'
        f'📅 Действует до: <b>{format_date(expiry)}</b>',
        parse_mode=ParseMode.HTML
    )


async def vip_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_owner(update):
        return

    message = update.effective_message
    rows = get_vip_list()

    if not rows:
        await message.reply_text('👑 Активных VIP-подписок пока нет.')
        return

    lines = ['👑 <b>АКТИВНЫЕ VIP-ПОДПИСКИ</b>\n']

    for user_id, expires_at, username, first_name in rows:
        name = html.escape(first_name or username or 'Пользователь')

        if username:
            name += ' (@' + html.escape(username) + ')'

        expiry = datetime.fromisoformat(expires_at)

        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)

        lines.append(
            f'• <b>{name}</b>\n'
            f'  ID: <code>{user_id}</code>\n'
            f'  До: {format_date(expiry)}'
        )

    text = '\n\n'.join(lines)

    for offset in range(0, len(text), 3900):
        await message.reply_text(
            text[offset:offset + 3900],
            parse_mode=ParseMode.HTML
        )


async def handle_text_and_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user

    if not message or not user:
        return

    remember_user(user)

    chat_id = message.chat_id
    user_id = user.id

    if not is_allowed(user_id):
        await message.reply_text('⛔ Доступ к NordAssist ограничен.')
        return

    if not AI_KEY:
        await message.reply_text('⚠️ Не настроен OPENAI_API_KEY в Railway Variables.')
        return

    user_text = message.text or message.caption or 'Что изображено на этой картинке?'
    
    payment_words = ['оплатить', 'купить', 'подписк', 'тариф', 'оплата', 'вип', 'vip', 'звезд', 'купить доступ']
    if any(word in user_text.lower() for word in payment_words):
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton('⭐ 1 неделя — 700 Stars', callback_data='pay_7')],
            [InlineKeyboardButton('⭐ 1 месяц — 1450 Stars', callback_data='pay_30')],
            [InlineKeyboardButton('⭐ 3 месяца — 3000 Stars', callback_data='pay_90')]
        ])
        await message.reply_text(
            '💳 Выберите подходящий тариф для оплаты:',
            reply_markup=keyboard
        )
        return

    image_b64 = None

    if message.photo:
        try:
            photo_file = await message.photo[-1].get_file()
            photo_bytes = await photo_file.download_as_bytearray()
            image_b64 = base64.b64encode(photo_bytes).decode('ascii')
        except Exception:
            log.exception('Could not download Telegram photo')
            await message.reply_text('Не получилось загрузить изображение.')
            return

    vip = is_vip(user_id)

    if not vip and FREE_LIMIT and user_message_count[chat_id] >= FREE_LIMIT:
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton('⭐ 1 неделя — 700 Stars', callback_data='pay_7')],
            [InlineKeyboardButton('⭐ 1 месяц — 1450 Stars', callback_data='pay_30')],
            [InlineKeyboardButton('⭐ 3 месяца — 3000 Stars', callback_data='pay_90')]
        ])

        await message.reply_text(
            f'🛑 Бесплатный лимит ({FREE_LIMIT} сообщения) исчерпан.\n'
            'Выберите VIP-подписку:',
            reply_markup=keyboard
        )
        return

    if not vip:
        user_message_count[chat_id] += 1

    if not is_owner(user_id):
        try:
            add_log(user_id, user_text[:100])
        except sqlite3.Error:
            log.exception('Could not write query log')

    await context.bot.send_chat_action(
        chat_id=chat_id,
        action='typing'
    )

    try:
        answer = clean_text(
            await ask_ai(chat_id, user_text, image_b64, user_id)
        )
    except Exception as exc:
        log.exception('AI request failed')
        answer = (
            '⚠️ <b>Не удалось получить ответ от ИИ.</b>\n\n'
            + html.escape(str(exc)[:2200])
        )
        await message.reply_text(answer, parse_mode=ParseMode.HTML)
        return

    if not answer:
        answer = 'Модель вернула пустой ответ.'

    for start in range(0, len(answer), 4000):
        await message.reply_text(answer[start:start + 4000])


async def buy_vip_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if not query:
        return

    await query.answer()

    plans = {
        'pay_7': (700, 'VIP на 1 неделю'),
        'pay_30': (1450, 'VIP на 1 месяц'),
        'pay_90': (3000, 'VIP на 3 месяца')
    }

    selected = plans.get(query.data)

    if not selected or not query.message:
        return

    stars, title = selected

    await context.bot.send_invoice(
        chat_id=query.message.chat_id,
        title=title,
        description='VIP-доступ к NordAssist',
        payload=query.data,
        provider_token='',
        currency='XTR',
        prices=[LabeledPrice(label=title, amount=stars)]
    )


async def pre_checkout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.pre_checkout_query:
        await update.pre_checkout_query.answer(ok=True)


async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    message = update.effective_message

    if not user or not message or not message.successful_payment:
        return

    plans = {
        'pay_7': (7, '1 неделю'),
        'pay_30': (30, '1 месяц'),
        'pay_90': (90, '3 месяца')
    }

    payload = message.successful_payment.invoice_payload
    selected = plans.get(payload)

    if not selected:
        await message.reply_text(
            'Платёж получен, но тариф не распознан. Обратитесь к администрации.'
        )
        log.error('Unknown payment payload: %s', payload)
        return

    days, period = selected
    expiry = set_vip(user.id, days)

    await message.reply_text(
        vip_message(days, expiry, 'покупкой в Telegram Stars'),
        parse_mode=ParseMode.HTML
    )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    error = context.error

    if isinstance(error, Conflict):
        log.error('Telegram polling conflict: another process is using this bot token.')
        return

    if isinstance(error, InvalidToken):
        log.critical('Invalid TELEGRAM_BOT_TOKEN.')
        return

    log.error('Unhandled Telegram error', exc_info=error)


def main():
    if not TOKEN:
        raise RuntimeError('TELEGRAM_BOT_TOKEN is missing in Railway Variables.')

    if not AI_URL.startswith('https://'):
        raise RuntimeError('OPENAI_BASE_URL must start with https://')

    log.info('Starting %s', VIP_BRAND)
    log.info('OpenRouter endpoint: %s', AI_ENDPOINT)
    log.info('OpenRouter model: %s', AI_MODEL)

    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler('start', start))
    app.add_handler(CommandHandler('id', my_id))
    app.add_handler(CommandHandler('ip', ip_info))
    app.add_handler(CommandHandler('stats', stats))
    app.add_handler(CommandHandler('reset', reset))
    app.add_handler(CommandHandler('givevip', give_vip))
    app.add_handler(CommandHandler('removevip', remove_vip_command))
    app.add_handler(CommandHandler('vipinfo', vip_info))
    app.add_handler(CommandHandler('viplist', vip_list))

    app.add_handler(
        CallbackQueryHandler(
            buy_vip_callback,
            pattern='^pay_'
        )
    )

        app.add_handler(
        CallbackQueryHandler(
            handle_menu_callbacks,
            pattern='^(my_profile|help_menu|pay_menu|admin_stats|admin_viplist|back_to_start)$'
        )
    )

    app.add_handler(PreCheckoutQueryHandler(pre_checkout))
    app.add_handler(
        MessageHandler(
            filters.SUCCESSFUL_PAYMENT,
            successful_payment
        )
    )

    app.add_handler(
        MessageHandler(
            (filters.TEXT | filters.PHOTO) & ~filters.COMMAND,
            handle_text_and_photo
        )
    )

    app.add_error_handler(on_error)

    app.run_polling(drop_pending_updates=True)


if __name__ == '__main__':
    main()
