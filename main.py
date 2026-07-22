
import asyncio
import logging
import os
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict

import aiosqlite
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message,
    CallbackQuery,
    TelegramObject,
    FSInputFile,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)

# ==========================================
# LOAD ENV
# ==========================================

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise Exception("BOT_TOKEN not found in .env")

# Admin ID can be overridden via .env; falls back to the value below.
ADMIN_ID = int(os.getenv("ADMIN_ID", "8899728593"))

# ==========================================
# CONFIG
# ==========================================

BOT_NAME = "Trade With Spider"
REGISTER_LINK = "https://trade.equratrade.live/auth/sign-up?inviteCode=EW296757898"
CHANNEL_LINK = "https://t.me/Spiderearningclub"
SUPPORT_USERNAME = "@tradewithspiderman"
DATABASE = "users.db"
WELCOME_IMAGE = "welcome.jpg"
BROADCAST_DELAY = 0.05  # seconds between sends, avoids Telegram flood limits

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger(__name__)

bot = Bot(BOT_TOKEN)
dp = Dispatcher()

# ==========================================
# STATES
# ==========================================

class BroadcastState(StatesGroup):
    waiting_message = State()

# ==========================================
# DATABASE SETUP
# ==========================================

async def create_database():
    async with aiosqlite.connect(DATABASE) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users(
                user_id INTEGER PRIMARY KEY,
                first_name TEXT,
                username TEXT,
                referral_by INTEGER DEFAULT 0,
                referrals INTEGER DEFAULT 0,
                banned INTEGER DEFAULT 0,
                joined_date TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS rewards(
                user_id INTEGER PRIMARY KEY,
                claim_date TEXT
            )
        """)
        await db.commit()

# ==========================================
# USER HELPERS
# ==========================================

async def save_user(user):
    async with aiosqlite.connect(DATABASE) as db:
        cursor = await db.execute(
            "SELECT user_id FROM users WHERE user_id=?", (user.id,)
        )
        data = await cursor.fetchone()

        if data is None:
            await db.execute(
                """
                INSERT INTO users(user_id, first_name, username, joined_date)
                VALUES(?, ?, ?, ?)
                """,
                (
                    user.id,
                    user.first_name,
                    user.username,
                    datetime.now().strftime("%d-%m-%Y %H:%M"),
                ),
            )
            await db.commit()


async def total_users() -> int:
    async with aiosqlite.connect(DATABASE) as db:
        cursor = await db.execute("SELECT COUNT(*) FROM users")
        count = await cursor.fetchone()
        return count[0]


async def get_user(user_id: int):
    async with aiosqlite.connect(DATABASE) as db:
        cursor = await db.execute("SELECT * FROM users WHERE user_id=?", (user_id,))
        return await cursor.fetchone()


async def get_all_users():
    async with aiosqlite.connect(DATABASE) as db:
        cursor = await db.execute("SELECT * FROM users")
        return await cursor.fetchall()


async def joined_date(user_id: int) -> str:
    async with aiosqlite.connect(DATABASE) as db:
        cursor = await db.execute(
            "SELECT joined_date FROM users WHERE user_id=?", (user_id,)
        )
        data = await cursor.fetchone()
        return data[0] if data else "-"


# ==========================================
# REFERRAL HELPERS
# ==========================================

async def set_referral(new_user_id: int, referrer_id: int):
    if new_user_id == referrer_id:
        return

    async with aiosqlite.connect(DATABASE) as db:
        cursor = await db.execute(
            "SELECT referral_by FROM users WHERE user_id=?", (new_user_id,)
        )
        data = await cursor.fetchone()
        if data is None or data[0] != 0:
            return  # unknown user, or already referred

        cursor = await db.execute(
            "SELECT user_id FROM users WHERE user_id=?", (referrer_id,)
        )
        if await cursor.fetchone() is None:
            return  # referrer doesn't exist

        await db.execute(
            "UPDATE users SET referral_by=? WHERE user_id=?",
            (referrer_id, new_user_id),
        )
        await db.execute(
            "UPDATE users SET referrals = referrals + 1 WHERE user_id=?",
            (referrer_id,),
        )
        await db.commit()


async def get_referrals(user_id: int) -> int:
    """Single source of truth for a user's referral count."""
    async with aiosqlite.connect(DATABASE) as db:
        cursor = await db.execute(
            "SELECT referrals FROM users WHERE user_id=?", (user_id,)
        )
        data = await cursor.fetchone()
        return data[0] if data else 0


async def top_referrers():
    async with aiosqlite.connect(DATABASE) as db:
        cursor = await db.execute(
            "SELECT first_name, referrals FROM users ORDER BY referrals DESC LIMIT 10"
        )
        return await cursor.fetchall()


# ==========================================
# BAN HELPERS
# ==========================================

async def ban_user(user_id: int):
    async with aiosqlite.connect(DATABASE) as db:
        await db.execute("UPDATE users SET banned=1 WHERE user_id=?", (user_id,))
        await db.commit()


async def unban_user(user_id: int):
    async with aiosqlite.connect(DATABASE) as db:
        await db.execute("UPDATE users SET banned=0 WHERE user_id=?", (user_id,))
        await db.commit()


async def is_banned(user_id: int) -> bool:
    async with aiosqlite.connect(DATABASE) as db:
        cursor = await db.execute(
            "SELECT banned FROM users WHERE user_id=?", (user_id,)
        )
        data = await cursor.fetchone()
        return bool(data and data[0] == 1)


# ==========================================
# DAILY REWARD
# ==========================================

async def claim_reward(user_id: int) -> bool:
    today = datetime.now().strftime("%d-%m-%Y")

    async with aiosqlite.connect(DATABASE) as db:
        cursor = await db.execute(
            "SELECT claim_date FROM rewards WHERE user_id=?", (user_id,)
        )
        data = await cursor.fetchone()

        if data:
            if data[0] == today:
                return False  # already claimed today
            await db.execute(
                "UPDATE rewards SET claim_date=? WHERE user_id=?", (today, user_id)
            )
        else:
            await db.execute(
                "INSERT INTO rewards(user_id, claim_date) VALUES(?, ?)",
                (user_id, today),
            )

        await db.commit()
        return True


# ==========================================
# ADMIN CHECK
# ==========================================

def is_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID


# ==========================================
# BAN MIDDLEWARE
# Enforced globally instead of only inside /start, so a banned user
# can't keep using buttons/commands after being banned mid-session.
# ==========================================

class BanCheckMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")

        if user and not is_admin(user.id) and await is_banned(user.id):
            block_text = (
                "🚫 Aapka account admin ne block kar diya hai.\n\n"
                "Agar lagta hai ye galti se hua hai to support se contact karo."
            )
            if isinstance(event, Message):
                await event.answer(block_text)
            elif isinstance(event, CallbackQuery):
                await event.answer(block_text, show_alert=True)
            return  # stop propagation

        return await handler(event, data)


dp.message.middleware(BanCheckMiddleware())
dp.callback_query.middleware(BanCheckMiddleware())

# ==========================================
# KEYBOARDS
# ==========================================

def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Register", url=REGISTER_LINK)],
            [InlineKeyboardButton(text="📢 Join Channel", url=CHANNEL_LINK)],
            [
                InlineKeyboardButton(text="👤 My Profile", callback_data="profile"),
                InlineKeyboardButton(text="🎁 Referral", callback_data="referral"),
            ],
            [
                InlineKeyboardButton(text="📚 Guide", callback_data="guide"),
                InlineKeyboardButton(text="💬 Support", callback_data="support"),
            ],
            [InlineKeyboardButton(text="🎁 Daily Reward", callback_data="daily")],
            [InlineKeyboardButton(text="ℹ️ About", callback_data="about")],
        ]
    )


# ==========================================
# START
# ==========================================

@dp.message(CommandStart())
async def start(message: Message):
    args = message.text.split()

    await save_user(message.from_user)

    if len(args) > 1:
        try:
            referrer = int(args[1])
            await set_referral(message.from_user.id, referrer)
        except ValueError:
            pass

    caption = (
        f"🕷️ <b>Welcome to {BOT_NAME}</b>\n\n"
        "Online paisa kamana chahte ho?\n"
        "loss recover karna chahte ho?\n\n"
        "Toh sahi jagah pe aaye ho \n"
        "Apna journey start karo 🚀"
    )

    if os.path.exists(WELCOME_IMAGE):
        photo = FSInputFile(WELCOME_IMAGE)
        await message.answer_photo(
            photo, caption=caption, parse_mode="HTML", reply_markup=main_menu()
        )
    else:
        await message.answer(caption, parse_mode="HTML", reply_markup=main_menu())


# ==========================================
# HELP
# ==========================================

@dp.message(Command("help"))
async def help_command(message: Message):
    await message.answer(
        """
🤖 <b>Available Commands</b>

🏠 /start - Bot Start
❓ /help - Help Menu

<b>Admin Commands</b>
📊 /stats
📢 /broadcast

Aur bhi features jaldi add honge 😎
""",
        parse_mode="HTML",
    )


# ==========================================
# GUIDE
# ==========================================

@dp.callback_query(F.data == "guide")
async def guide(callback: CallbackQuery):
    text = """
📚 <b>Guide</b>

Paisa kamana bahut easy hai 😄

1️⃣ Sabse pehle <b>Register</b> button pe click karo.
2️⃣ Apna account create karo.
3️⃣ Hamara Telegram Channel join kar lo.
4️⃣ Daily updates aur support yahi milega.

Agar kahin bhi problem aaye to <b>Support</b> button pe click kar dena ❤️
"""
    await callback.message.answer(text, parse_mode="HTML")
    await callback.answer()


# ==========================================
# SUPPORT
# ==========================================

@dp.callback_query(F.data == "support")
async def support(callback: CallbackQuery):
    text = f"""
💬 <b>Support Team</b>

Koi bhi dikkat ho...
Seedha message karo 👇

👉 {SUPPORT_USERNAME}

Hum jaldi hi reply karte hain ❤️
"""
    await callback.message.answer(text, parse_mode="HTML")
    await callback.answer()


# ==========================================
# ABOUT
# ==========================================

@dp.callback_query(F.data == "about")
async def about(callback: CallbackQuery):
    users_count = await total_users()

    text = f"""
🕷️ <b>{BOT_NAME}</b>

Ye bot specially users ki help ke liye banaya gaya hai.

✨ Features
✅ Easy Registration
✅ Referral System
✅ Daily Updates
✅ Fast Support

👥 Total Users : <b>{users_count}</b>

Thanks for being a part of our community ❤️
"""
    await callback.message.answer(text, parse_mode="HTML")
    await callback.answer()


# ==========================================
# PROFILE
# (Only one handler now — the older, less detailed duplicate is removed)
# ==========================================

@dp.callback_query(F.data == "profile")
async def profile(callback: CallbackQuery):
    user = callback.from_user
    joins = await joined_date(user.id)
    refs = await get_referrals(user.id)
    username = f"@{user.username}" if user.username else "Not Set"

    text = f"""
👤 <b>My Profile</b>

🙋 Name : {user.first_name}
🆔 User ID : <code>{user.id}</code>
🌐 Username : {username}
🎁 Total Referrals : <b>{refs}</b>
📅 Joined : {joins}

Thanks for supporting ❤️
"""
    await callback.message.answer(text, parse_mode="HTML")
    await callback.answer()


# ==========================================
# REFERRAL
# ==========================================

@dp.callback_query(F.data == "referral")
async def referral(callback: CallbackQuery):
    me = await bot.get_me()
    refs = await get_referrals(callback.from_user.id)
    link = f"https://t.me/{me.username}?start={callback.from_user.id}"

    text = f"""
🎁 <b>Referral Center</b>

👥 Total Referrals : <b>{refs}</b>

━━━━━━━━━━━━━━━
Apna Referral Link 👇

<code>{link}</code>
━━━━━━━━━━━━━━━

Jitne zyada dost invite karoge...
Utni fast community grow hogi 🚀
"""
    await callback.message.answer(text, parse_mode="HTML")
    await callback.answer()


# ==========================================
# DAILY REWARD
# ==========================================

@dp.callback_query(F.data == "daily")
async def daily(callback: CallbackQuery):
    claimed = await claim_reward(callback.from_user.id)

    if claimed:
        text = """
🎉 <b>OOPS!</b>

Aaj k saare Daily Reward successfully claim ho chuke hai ✅

Kal fir aana ❤️
"""
    else:
        text = """
😅 Bhai...

Aaj ka reward already claim kar chuke ho.

Kal fir try karna ❤️
"""
    await callback.message.answer(text, parse_mode="HTML")
    await callback.answer()


# ==========================================
# DASHBOARD
# ==========================================

@dp.message(Command("dashboard"))
async def dashboard(message: Message):
    users_count = await total_users()
    refs = await get_referrals(message.from_user.id)

    await message.answer(
        f"""
📊 <b>Your Dashboard</b>
━━━━━━━━━━━━━━
👥 Total Users
<b>{users_count}</b>
━━━━━━━━━━━━━━
🎁 Your Referrals
<b>{refs}</b>
━━━━━━━━━━━━━━
🚀 Keep Sharing Your Link!
""",
        parse_mode="HTML",
    )


# ==========================================
# LEADERBOARD
# ==========================================

@dp.message(Command("leaderboard"))
async def leaderboard(message: Message):
    top = await top_referrers()

    if not top:
        await message.answer("No referrals yet.")
        return

    text = "🏆 <b>Top Referrers</b>\n\n"
    for rank, user in enumerate(top, start=1):
        text += f"{rank}. {user[0]}\n🎁 {user[1]} Referrals\n\n"

    await message.answer(text, parse_mode="HTML")


# ==========================================
# ADMIN: STATS
# ==========================================

@dp.message(Command("stats"))
async def stats(message: Message):
    if not is_admin(message.from_user.id):
        return

    users_count = await total_users()
    await message.answer(
        f"""
📊 <b>Bot Statistics</b>

👥 Total Users : <b>{users_count}</b>

🤖 Bot Running Successfully ✅
""",
        parse_mode="HTML",
    )


# ==========================================
# ADMIN: ANALYTICS
# ==========================================

@dp.message(Command("analytics"))
async def analytics(message: Message):
    if not is_admin(message.from_user.id):
        return

    users_count = await total_users()
    top = await top_referrers()
    best = top[0][0] if top else "None"

    await message.answer(
        f"""
📈 <b>Bot Analytics</b>
━━━━━━━━━━━━━━
👥 Users
{users_count}
━━━━━━━━━━━━━━
🏆 Top Referrer
{best}
━━━━━━━━━━━━━━
Bot Status
🟢 Online
""",
        parse_mode="HTML",
    )


# ==========================================
# ADMIN: USERS LIST
# ==========================================

@dp.message(Command("users"))
async def list_users(message: Message):
    if not is_admin(message.from_user.id):
        return

    all_users = await get_all_users()
    if not all_users:
        await message.answer("Database empty.")
        return

    text = f"👥 Total Users : {len(all_users)}\n\n"
    for user in all_users[:30]:
        text += f"🆔 {user[0]}\n👤 {user[1]}\n🌐 @{user[2] if user[2] else 'None'}\n──────────────\n"

    await message.answer(text)


# ==========================================
# ADMIN: USER INFO
# ==========================================

@dp.message(Command("userinfo"))
async def userinfo(message: Message):
    if not is_admin(message.from_user.id):
        return

    args = message.text.split()
    if len(args) != 2:
        await message.answer("Use:\n/userinfo USER_ID")
        return

    try:
        target = int(args[1])
    except ValueError:
        await message.answer("Invalid User ID")
        return

    data = await get_user(target)
    if data is None:
        await message.answer("User not found.")
        return

    text = f"""
👤 <b>User Information</b>

🆔 {data[0]}
🙋 {data[1]}
🌐 @{data[2]}
🎁 Referrals : {data[4]}
🚫 Banned : {"Yes" if data[5] else "No"}
📅 Joined : {data[6]}
"""
    await message.answer(text, parse_mode="HTML")


# ==========================================
# ADMIN: BAN / UNBAN
# ==========================================

@dp.message(Command("ban"))
async def ban(message: Message):
    if not is_admin(message.from_user.id):
        return

    args = message.text.split()
    if len(args) != 2:
        await message.answer("Use:\n/ban USER_ID")
        return

    try:
        uid = int(args[1])
    except ValueError:
        await message.answer("Invalid User ID")
        return

    await ban_user(uid)
    await message.answer(
        f"🚫 User Banned Successfully\n\nID : <code>{uid}</code>", parse_mode="HTML"
    )


@dp.message(Command("unban"))
async def unban(message: Message):
    if not is_admin(message.from_user.id):
        return

    args = message.text.split()
    if len(args) != 2:
        await message.answer("Use:\n/unban USER_ID")
        return

    try:
        uid = int(args[1])
    except ValueError:
        await message.answer("Invalid User ID")
        return

    await unban_user(uid)
    await message.answer(
        f"✅ User Unbanned\n\nID : <code>{uid}</code>", parse_mode="HTML"
    )


# ==========================================
# ADMIN PANEL
# ==========================================

@dp.message(Command("admin"))
async def admin_panel(message: Message):
    if not is_admin(message.from_user.id):
        return

    await message.answer(
        """
👑 <b>Admin Panel</b>

Available Commands

📊 /stats
👥 /users
📢 /broadcast
🚫 /ban USER_ID
✅ /unban USER_ID
👤 /userinfo USER_ID
🏆 /leaderboard
📈 /analytics
""",
        parse_mode="HTML",
    )


# ==========================================
# BROADCAST
# ==========================================

@dp.message(Command("broadcast"))
async def broadcast(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return

    await message.answer(
        """
📢 <b>Broadcast Mode</b>

Jo bhi message, photo, video ya document bhejoge...
Wo sab users ko forward ho jayega.

Cancel karne ke liye /cancel
""",
        parse_mode="HTML",
    )
    await state.set_state(BroadcastState.waiting_message)


@dp.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    if await state.get_state() is None:
        return

    await state.clear()
    await message.answer("✅ Broadcast Cancel Ho Gaya.")


@dp.message(BroadcastState.waiting_message)
async def send_broadcast(message: Message, state: FSMContext):
    users_list = await get_all_users()
    sent = 0
    failed = 0

    status = await message.answer("📤 Broadcast Start Ho Raha Hai...")

    for user in users_list:
        try:
            if message.text:
                await bot.send_message(user[0], message.text, parse_mode="HTML")
            elif message.photo:
                await bot.send_photo(
                    user[0], photo=message.photo[-1].file_id, caption=message.caption
                )
            elif message.video:
                await bot.send_video(
                    user[0], video=message.video.file_id, caption=message.caption
                )
            elif message.document:
                await bot.send_document(
                    user[0],
                    document=message.document.file_id,
                    caption=message.caption,
                )
            sent += 1
        except Exception:
            logger.exception("Broadcast failed for user %s", user[0])
            failed += 1

        # Throttle to stay under Telegram's rate limits during large broadcasts
        await asyncio.sleep(BROADCAST_DELAY)

    await status.edit_text(
        f"""
✅ <b>Broadcast Complete</b>

📤 Successfully Sent : <b>{sent}</b>
❌ Failed : <b>{failed}</b>
👥 Total : <b>{len(users_list)}</b>
""",
        parse_mode="HTML",
    )
    await state.clear()


# ==========================================
# FALLBACK
# ==========================================

@dp.message()
async def unknown(message: Message):
    await message.answer(
        """
😅 Sorry...

Ye command mujhe samajh nahi aayi.

Please 👉 /start ya 👉 /help use karo ❤️
"""
    )


# ==========================================
# MAIN
# ==========================================

async def main():
    logging.info("🟢 Bot Started Successfully")
    await create_database()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())