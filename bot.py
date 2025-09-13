import os
import asyncio
import logging
import asyncpg
from datetime import date, timedelta
from collections import defaultdict, deque

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
)

# ================== НАСТРОЙКИ ==================
BOT_TOKEN = os.environ.get("BOT_TOKEN")            # токен от BotFather
OWNER_ID = int(os.environ.get("OWNER_ID") or 0)    # твой Telegram ID
DATABASE_URL = os.environ.get("DATABASE_URL")      # Heroku Postgres URL

BASE_COINS = 1            # монет за клик
DAILY_BASE = 50           # ежедневный бонус
DAILY_STEP = 10           # +к бонусу за каждый день стрика
SHOP_BASE_COST = 100      # базовая цена апгрейда
SHOP_COST_MULT = 2        # множитель стоимости
RATE_LIMIT_COUNT = 6      # максимум кликов
RATE_LIMIT_WINDOW = 10    # секунд

# ================== ЛОГИ ==================
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ================== РАТЕ-ЛИМИТЕР (в памяти) ==================
_clicks = defaultdict(lambda: deque(maxlen=RATE_LIMIT_COUNT))

def rate_limited(user_id: int) -> bool:
    now = asyncio.get_event_loop().time()
    dq = _clicks[user_id]
    dq.append(now)
    while dq and now - dq[0] > RATE_LIMIT_WINDOW:
        dq.popleft()
    return len(dq) >= RATE_LIMIT_COUNT

# ================== КЛАСС БД ==================
class DB:
    def __init__(self, url):
        self.url = url
        self.pool = None

    async def connect(self):
        self.pool = await asyncpg.create_pool(self.url)
        async with self.pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                username TEXT,
                coins BIGINT DEFAULT 0,
                multiplier REAL DEFAULT 1.0,
                clicks BIGINT DEFAULT 0,
                daily_claimed DATE,
                streak INT DEFAULT 0,
                ref_by BIGINT
            );
            """)
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS referrals (
                inviter BIGINT,
                invited BIGINT UNIQUE
            );
            """)

    async def get_user(self, uid, uname):
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM users WHERE user_id=$1;", uid)
            if not row:
                await conn.execute("INSERT INTO users(user_id, username) VALUES($1, $2);", uid, uname)
                row = await conn.fetchrow("SELECT * FROM users WHERE user_id=$1;", uid)
            return row

    async def add_coins(self, uid, amount):
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE users SET coins=coins+$1 WHERE user_id=$2;", amount, uid)

    async def get_balance(self, uid):
        async with self.pool.acquire() as conn:
            row = await conn.fetchval("SELECT coins FROM users WHERE user_id=$1;", uid)
            return row or 0

    async def increment_click(self, uid):
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE users SET clicks=clicks+1 WHERE user_id=$1;", uid)

    async def update_multiplier(self, uid, mult):
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE users SET multiplier=$1 WHERE user_id=$2;", mult, uid)

    async def buy_upgrade(self, uid):
        async with self.pool.acquire() as conn:
            user = await conn.fetchrow("SELECT coins, multiplier FROM users WHERE user_id=$1;", uid)
            coins, mult = user["coins"], user["multiplier"]
            # цена = базовая * (множитель стоимости ^ (уровень-1))
            level = int(mult)
            cost = SHOP_BASE_COST * (SHOP_COST_MULT ** (level-1))
            if coins >= cost:
                new_mult = mult + 1
                await conn.execute(
                    "UPDATE users SET coins=coins-$1, multiplier=$2 WHERE user_id=$3;",
                    cost, new_mult, uid
                )
                return True, new_mult, cost
            return False, mult, cost

    async def top(self, n=10):
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT username, coins FROM users ORDER BY coins DESC LIMIT $1;", n)
            return rows

    async def claim_daily(self, uid):
        async with self.pool.acquire() as conn:
            user = await conn.fetchrow("SELECT daily_claimed, streak FROM users WHERE user_id=$1;", uid)
            today = date.today()
            if user["daily_claimed"] == today:
                return None, user["streak"]

            streak = user["streak"]
            if user["daily_claimed"] == today - timedelta(days=1):
                streak += 1
            else:
                streak = 1
            reward = DAILY_BASE + DAILY_STEP * (streak-1)
            await conn.execute(
                "UPDATE users SET coins=coins+$1, daily_claimed=$2, streak=$3 WHERE user_id=$4;",
                reward, today, streak, uid
            )
            return reward, streak

    async def add_referral(self, inviter, invited):
        async with self.pool.acquire() as conn:
            exists = await conn.fetchrow("SELECT * FROM referrals WHERE invited=$1;", invited)
            if exists: return False
            await conn.execute("INSERT INTO referrals(inviter, invited) VALUES($1,$2);", inviter, invited)
            await conn.execute("UPDATE users SET ref_by=$1 WHERE user_id=$2;", inviter, invited)
            await conn.execute("UPDATE users SET coins=coins+100 WHERE user_id=$1;", inviter)  # бонус
            return True

    async def reset(self):
        async with self.pool.acquire() as conn:
            await conn.execute("TRUNCATE users, referrals;")

# ================== КНОПКИ ==================
def kb_click():
    return InlineKeyboardMarkup([[InlineKeyboardButton("Клик! 💥", callback_data="click")]])

def kb_shop():
    return InlineKeyboardMarkup([[InlineKeyboardButton("Улучшить множитель", callback_data="shop")]])

# ================== ОБРАБОТЧИКИ ==================
db = DB(DATABASE_URL)

async def start(update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    await db.get_user(user.id, user.username or user.first_name)
    text = (
        "👋 Привет! Это кликер-бот.\n\n"
        "Жми кнопку «Клик!» и зарабатывай монеты.\n\n"
        "Команды:\n"
        "/balance — баланс\n"
        "/leaderboard — лидеры\n"
        "/shop — магазин\n"
        "/daily — ежедневный бонус\n"
        "/ref <id друга> — ввести ID пригласившего\n"
    )
    await update.message.reply_text(text, reply_markup=kb_click())

async def click(update, context):
    q = update.callback_query
    user = q.from_user
    if rate_limited(user.id):
        await q.answer("Слишком быстро! Подожди пару секунд.", show_alert=True)
        return
    rec = await db.get_user(user.id, user.username or user.first_name)
    gain = int(BASE_COINS * rec["multiplier"])
    await db.add_coins(user.id, gain)
    await db.increment_click(user.id)
    bal = await db.get_balance(user.id)
    await q.edit_message_text(
        f"Ты получил {gain} монет (×{rec['multiplier']}). Баланс: {bal}",
        reply_markup=kb_click()
    )

async def balance(update, context):
    user = update.effective_user
    bal = await db.get_balance(user.id)
    await update.message.reply_text(f"💰 Твой баланс: {bal} монет.")

async def leaderboard(update, context):
    top = await db.top()
    text = "🏆 Таблица лидеров:\n"
    for i, row in enumerate(top, 1):
        name = row["username"] or "Безымянный"
        text += f"{i}. {name} — {row['coins']} монет\n"
    await update.message.reply_text(text)

async def shop(update, context):
    await update.message.reply_text("🛒 Магазин улучшений:", reply_markup=kb_shop())

async def shop_cb(update, context):
    q = update.callback_query
    user = q.from_user
    ok, mult, cost = await db.buy_upgrade(user.id)
    if ok:
        bal = await db.get_balance(user.id)
        await q.edit_message_text(
            f"✅ Улучшение куплено! Новый множитель: ×{mult}. Баланс: {bal}",
            reply_markup=kb_click()
        )
    else:
        bal = await db.get_balance(user.id)
        await q.answer(f"Не хватает монет (нужно {cost}, у тебя {bal})", show_alert=True)

async def daily(update, context):
    user = update.effective_user
    reward, streak = await db.claim_daily(user.id)
    if reward is None:
        await update.message.reply_text("❌ Бонус уже получен сегодня!")
    else:
        bal = await db.get_balance(user.id)
        await update.message.reply_text(
            f"🎁 Ты получил {reward} монет! Стрик: {streak} дней. Баланс: {bal}"
        )

async def ref(update, context):
    user = update.effective_user
    if not context.args:
        await update.message.reply_text("Использование: /ref <ID пригласившего>")
        return
    inviter = int(context.args[0])
    if inviter == user.id:
        await update.message.reply_text("Нельзя пригласить самого себя!")
        return
    ok = await db.add_referral(inviter, user.id)
    if ok:
        await update.message.reply_text("✅ Реферал успешно добавлен!")
    else:
        await update.message.reply_text("❌ Ты уже вводил ID или был кем-то приглашён.")

async def resetdb(update, context):
    if update.effective_user.id != OWNER_ID:
        return
    await db.reset()
    await update.message.reply_text("База очищена.")

# ================== MAIN ==================
async def main():
    await db.connect()
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("balance", balance))
    app.add_handler(CommandHandler("leaderboard", leaderboard))
    app.add_handler(CommandHandler("shop", shop))
    app.add_handler(CommandHandler("daily", daily))
    app.add_handler(CommandHandler("ref", ref))
    app.add_handler(CommandHandler("resetdb", resetdb))
    app.add_handler(CallbackQueryHandler(click, pattern="^click$"))
    app.add_handler(CallbackQueryHandler(shop_cb, pattern="^shop$"))
    await app.run_polling()

if __name__ == "__main__":
    asyncio.run(main())