# =============================================================================
# TRADE WITH SPIDER — TELEGRAM REFERRAL & REWARDS BOT
# Built with aiogram 3.x | SQLite | Single-file, Railway-ready
# =============================================================================

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import aiosqlite
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, Router, F, BaseMiddleware
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

# =============================================================================
# SECTION 1: CONFIGURATION
# =============================================================================

load_dotenv()


@dataclass(frozen=True)
class Config:
    """Central place for every setting the bot needs."""

    bot_token: str
    admin_id: int
    database_path: str = "users.db"
    welcome_image: str = "welcome.jpg"
    bot_name: str = "Trade With Spider"
    register_link: str = "https://trade.equratrade.live/auth/sign-up?inviteCode=EW296757898"
    channel_link: str = "https://t.me/Spiderearningclub"
    support_username: str = "@tradewithspiderman"
    broadcast_delay: float = 0.05  # seconds between sends, avoids Telegram flood limits
    users_page_size: int = 10

    @classmethod
    def load(cls) -> "Config":
        token = os.getenv("BOT_TOKEN")
        if not token:
            raise RuntimeError("BOT_TOKEN not found in .env file")

        return cls(
            bot_token=token,
            admin_id=int(os.getenv("ADMIN_ID", "8899728593")),
        )


config = Config.load()

# =============================================================================
# SECTION 2: LOGGING
# =============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("trade_with_spider_bot")

# =============================================================================
# SECTION 3: BOT & DISPATCHER INITIALIZATION
# =============================================================================

bot = Bot(config.bot_token)
dp = Dispatcher()

# Two routers keep user-facing and admin-only handlers cleanly separated
# while everything still lives in this single file.
user_router = Router(name="user_router")
admin_router = Router(name="admin_router")


# =============================================================================
# SECTION 4: FSM STATES
# =============================================================================

class BroadcastState(StatesGroup):
    """States used while an admin is composing/confirming a broadcast."""
    waiting_message = State()
    confirming = State()


# =============================================================================
# SECTION 5: DATABASE LAYER
# =============================================================================

class Database:
    """All SQLite access lives here, keeping handlers free of raw SQL."""

    def __init__(self, path: str):
        self._path = path

    async def connect_and_init(self) -> None:
        """Create tables if they don't exist yet."""
        async with aiosqlite.connect(self._path) as db:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS users (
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
                CREATE TABLE IF NOT EXISTS rewards (
                    user_id INTEGER PRIMARY KEY,
                    claim_date TEXT
                )
            """)
            await db.commit()
        logger.info("Database Connected")

    # ---- USER RECORDS -------------------------------------------------

    async def save_user(self, user_id: int, first_name: str, username: Optional[str]) -> None:
        """Insert a new user if they don't already exist."""
        async with aiosqlite.connect(self._path) as db:
            cursor = await db.execute("SELECT 1 FROM users WHERE user_id = ?", (user_id,))
            if await cursor.fetchone() is not None:
                return

            await db.execute(
                """
                INSERT INTO users (user_id, first_name, username, joined_date)
                VALUES (?, ?, ?, ?)
                """,
                (user_id, first_name, username, datetime.now().strftime("%d-%m-%Y %H:%M")),
            )
            await db.commit()

    async def total_users(self) -> int:
        async with aiosqlite.connect(self._path) as db:
            cursor = await db.execute("SELECT COUNT(*) FROM users")
            row = await cursor.fetchone()
            return row[0]

    async def get_user(self, user_id: int) -> Optional[Tuple]:
        async with aiosqlite.connect(self._path) as db:
            cursor = await db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
            return await cursor.fetchone()

    async def get_users_page(self, offset: int, limit: int) -> List[Tuple]:
        async with aiosqlite.connect(self._path) as db:
            cursor = await db.execute(
                """
                SELECT user_id, first_name, username FROM users
                ORDER BY user_id LIMIT ? OFFSET ?
                """,
                (limit, offset),
            )
            return await cursor.fetchall()

    async def get_all_user_ids(self) -> List[int]:
        async with aiosqlite.connect(self._path) as db:
            cursor = await db.execute("SELECT user_id FROM users")
            return [row[0] for row in await cursor.fetchall()]

    async def joined_date(self, user_id: int) -> str:
        async with aiosqlite.connect(self._path) as db:
            cursor = await db.execute(
                "SELECT joined_date FROM users WHERE user_id = ?", (user_id,)
            )
            row = await cursor.fetchone()
            return row[0] if row else "-"

    # ---- REFERRAL SYSTEM ------------------------------------------------

    async def set_referral(self, new_user_id: int, referrer_id: int) -> None:
        """Link new_user_id to referrer_id, preventing self- and duplicate referrals."""
        if new_user_id == referrer_id:
            return  # self-referral blocked

        async with aiosqlite.connect(self._path) as db:
            cursor = await db.execute(
                "SELECT referral_by FROM users WHERE user_id = ?", (new_user_id,)
            )
            row = await cursor.fetchone()
            if row is None or row[0] != 0:
                return  # unknown user, or already referred (duplicate blocked)

            cursor = await db.execute(
                "SELECT 1 FROM users WHERE user_id = ?", (referrer_id,)
            )
            if await cursor.fetchone() is None:
                return  # referrer does not exist

            await db.execute(
                "UPDATE users SET referral_by = ? WHERE user_id = ?",
                (referrer_id, new_user_id),
            )
            await db.execute(
                "UPDATE users SET referrals = referrals + 1 WHERE user_id = ?",
                (referrer_id,),
            )
            await db.commit()

    async def get_referrals(self, user_id: int) -> int:
        async with aiosqlite.connect(self._path) as db:
            cursor = await db.execute(
                "SELECT referrals FROM users WHERE user_id = ?", (user_id,)
            )
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def top_referrers(self, limit: int = 10) -> List[Tuple]:
        async with aiosqlite.connect(self._path) as db:
            cursor = await db.execute(
                """
                SELECT first_name, referrals FROM users
                ORDER BY referrals DESC LIMIT ?
                """,
                (limit,),
            )
            return await cursor.fetchall()

    # ---- MODERATION -----------------------------------------------------

    async def set_banned(self, user_id: int, banned: bool) -> None:
        async with aiosqlite.connect(self._path) as db:
            await db.execute(
                "UPDATE users SET banned = ? WHERE user_id = ?", (int(banned), user_id)
            )
            await db.commit()

    async def is_banned(self, user_id: int) -> bool:
        async with aiosqlite.connect(self._path) as db:
            cursor = await db.execute(
                "SELECT banned FROM users WHERE user_id = ?", (user_id,)
            )
            row = await cursor.fetchone()
            return bool(row and row[0] == 1)

    # ---- DAILY REWARD -----------------------------------------------------

    async def claim_daily_reward(self, user_id: int) -> bool:
        """Returns True if reward claimed now, False if already claimed today."""
        today = datetime.now().strftime("%d-%m-%Y")

        async with aiosqlite.connect(self._path) as db:
            cursor = await db.execute(
                "SELECT claim_date FROM rewards WHERE user_id = ?", (user_id,)
            )
            row = await cursor.fetchone()

            if row:
                if row[0] == today:
                    return False
                await db.execute(
                    "UPDATE rewards SET claim_date = ? WHERE user_id = ?", (today, user_id)
                )
            else:
                await db.execute(
                    "INSERT INTO rewards (user_id, claim_date) VALUES (?, ?)",
                    (user_id, today),
                )

            await db.commit()
            return True


db = Database(config.database_path)


def is_admin(user_id: int) -> bool:
    """Checks whether the given Telegram user ID belongs to the bot admin."""
    return user_id == config.admin_id


# =============================================================================
# SECTION 6: KEYBOARDS (INLINE MENUS)
# =============================================================================

NAV_BACK_TO_MENU = "nav:menu"


def main_menu_keyboard() -> InlineKeyboardMarkup:
    """The bot's home screen keyboard."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Register", url=config.register_link)],
            [InlineKeyboardButton(text="📢 Join Channel", url=config.channel_link)],
            [
                InlineKeyboardButton(text="👤 My Profile", callback_data="nav:profile"),
                InlineKeyboardButton(text="🎁 Referral", callback_data="nav:referral"),
            ],
            [
                InlineKeyboardButton(text="📚 Guide", callback_data="nav:guide"),
                InlineKeyboardButton(text="💬 Support", callback_data="nav:support"),
            ],
            [InlineKeyboardButton(text="🎁 Daily Reward", callback_data="nav:daily")],
            [InlineKeyboardButton(text="ℹ️ About", callback_data="nav:about")],
        ]
    )


def back_to_menu_keyboard() -> InlineKeyboardMarkup:
    """Attached to every sub-page so users can always return home."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔙 Back to Menu", callback_data=NAV_BACK_TO_MENU)]
        ]
    )


def broadcast_confirm_keyboard() -> InlineKeyboardMarkup:
    """Shown to the admin before a broadcast is actually sent."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Confirm & Send", callback_data="broadcast:send"),
                InlineKeyboardButton(text="❌ Cancel", callback_data="broadcast:cancel"),
            ]
        ]
    )


def users_page_keyboard(page: int, has_next: bool) -> InlineKeyboardMarkup:
    """Prev / Next pagination for the /users admin command."""
    row = []
    if page > 0:
        row.append(InlineKeyboardButton(text="⬅️ Prev", callback_data=f"users:page:{page - 1}"))
    if has_next:
        row.append(InlineKeyboardButton(text="Next ➡️", callback_data=f"users:page:{page + 1}"))
    return InlineKeyboardMarkup(inline_keyboard=[row] if row else [])


# =============================================================================
# SECTION 7: BAN-CHECK MIDDLEWARE
# Applied globally so a banned user is blocked everywhere, not just /start.
# =============================================================================

BANNED_MESSAGE = (
    "🚫 Aapka account admin ne block kar diya hai.\n\n"
    "Agar lagta hai ye galti se hua hai to support se contact karo."
)


class BanCheckMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")

        if user and not is_admin(user.id) and await db.is_banned(user.id):
            if isinstance(event, Message):
                await event.answer(BANNED_MESSAGE)
            elif isinstance(event, CallbackQuery):
                await event.answer(BANNED_MESSAGE, show_alert=True)
            return  # stop propagation — handler never runs for banned users

        return await handler(event, data)


dp.message.middleware(BanCheckMiddleware())
dp.callback_query.middleware(BanCheckMiddleware())


# =============================================================================
# SECTION 8: TEXT CONTENT (HINGLISH UI COPY)
# Kept separate from handlers so text is easy to review/update.
# =============================================================================

def build_welcome_text(first_name: str) -> str:
    return f"""
🕷️ <b>Welcome {first_name} Bhai ❤️</b>
          Me hoon Spiderman
 <b>Aap bhi Online Paisa Kamana Chahte Ho?</b>

 Jaldi se <b>Register</b> karo.
 <b>Paisa Kamao, Mauj kato Zindagi me</b> 😎
 Neeche buttons ka use karo.
"""


def build_guide_text() -> str:
    return """
📚 <b>Guide</b>

Paisa kamana karna bahut easy hai 😄

1️⃣ Sabse pehle <b>Register</b> button pe click karo.
2️⃣ Apna account banao.
3️⃣ Hamara Telegram Channel join kar lo (optional).
4️⃣ Daily updates aur support yahi milega.

Agar kahin bhi problem aaye to <b>Support</b> button pe click kar dena ❤️
"""


def build_support_text() -> str:
    return f"""
💬 <b>Support Team</b>

Koi bhi dikkat ho, seedha message karo 👇

👉 {config.support_username}

Hum jaldi se jaldi reply karne ki puri koshish karte hain ❤️
"""


async def build_about_text() -> str:
    total = await db.total_users()
    return f"""
🕷️ <b>{config.bot_name}</b>

Hum aapki Financially help karte hain.

✨ <b>Features</b>
✅ Easy Registration
✅ Referral System
✅ Daily Rewards
✅ Fast Support

👥 Aapke Total Users : <b>{total}</b>

Community ka hissa banne ke liye dhanyawad ❤️
"""


async def build_profile_text(user) -> str:
    joined = await db.joined_date(user.id)
    referrals = await db.get_referrals(user.id)
    username = f"@{user.username}" if user.username else "Not Set"

    return f"""
👤 <b>My Profile</b>

🙋 Name : {user.first_name}
🆔 User ID : <code>{user.id}</code>
🌐 Username : {username}
🎁 Hamare Total Referrals : <b>{referrals}</b>
📅 Joined : {joined}

Hamare saath judne ke liye dhanyawad ❤️
"""


async def build_referral_text(user_id: int) -> str:
    bot_info = await bot.get_me()
    referrals = await db.get_referrals(user_id)
    link = f"https://t.me/{bot_info.username}?start={user_id}"

    return f"""
🎁 <b>Referral Center</b>

👥 Total Referrals : <b>{referrals}</b>

━━━━━━━━━━━━━━━
Apna Referral Link 👇

<code>{link}</code>
━━━━━━━━━━━━━━━

Jitne zyada dost invite karoge, utni fast community grow hogi 🚀
"""


def build_daily_reward_text(claimed: bool) -> str:
    if claimed:
        return """
🎉 <b>Congratulations!</b>

Aaj ka Daily Reward successfully claim ho gaya ✅

Kal fir aana ❤️
"""
    return """
😅 Bhai, aaj ka reward already claim kar chuke ho.

Kal fir try karna ❤️
"""


# =============================================================================
# SECTION 9: USER-FACING HANDLERS
# =============================================================================

@user_router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    """Handles /start, including /start <referrer_id> deep links."""
    args = message.text.split()

    await db.save_user(
        message.from_user.id, message.from_user.first_name, message.from_user.username
    )

    if len(args) > 1:
        try:
            referrer_id = int(args[1])
            await db.set_referral(message.from_user.id, referrer_id)
        except ValueError:
            logger.info("Ignored malformed referral payload: %r", args[1])

    caption = build_welcome_text(message.from_user.first_name)

    if os.path.exists(config.welcome_image):
        await message.answer_photo(
            FSInputFile(config.welcome_image),
            caption=caption,
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )
    else:
        await message.answer(caption, parse_mode="HTML", reply_markup=main_menu_keyboard())


@user_router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    """Displays available commands to regular users."""
    await message.answer(
        """
🤖 <b>Available Commands</b>

🏠 /start — Bot Start
❓ /help — Help Menu
📊 /dashboard — Aapke stats
🏆 /leaderboard — Top referrers

Admin Commands
👑 /admin
""",
        parse_mode="HTML",
    )


@user_router.message(Command("dashboard"))
async def cmd_dashboard(message: Message) -> None:
    """Shows the user a quick snapshot of bot-wide and personal stats."""
    total = await db.total_users()
    referrals = await db.get_referrals(message.from_user.id)

    await message.answer(
        f"""
📊 <b>Your Dashboard</b>
━━━━━━━━━━━━━━
👥 Total Users
<b>{total}</b>
━━━━━━━━━━━━━━
🎁 Your Referrals
<b>{referrals}</b>
━━━━━━━━━━━━━━
🚀 Keep Sharing Your Link!
""",
        parse_mode="HTML",
    )


@user_router.message(Command("leaderboard"))
async def cmd_leaderboard(message: Message) -> None:
    """Displays the top 10 referrers."""
    top = await db.top_referrers()

    if not top:
        await message.answer("Abhi tak koi referral nahi hua hai.")
        return

    lines = ["🏆 <b>Top Referrers</b>\n"]
    for rank, (name, referrals) in enumerate(top, start=1):
        lines.append(f"{rank}. {name} — 🎁 {referrals} Referrals")

    await message.answer("\n".join(lines), parse_mode="HTML")


# ---- INLINE MENU NAVIGATION ------------------------------------------------
# =============================================================================
# SECTION 9: INLINE MENU NAVIGATION
# =============================================================================

@user_router.callback_query(F.data == "nav:guide")
async def nav_guide(callback: CallbackQuery) -> None:
    await callback.message.answer(
        build_guide_text(),
        parse_mode="HTML",
        reply_markup=back_to_menu_keyboard(),
    )
    await callback.answer()


@user_router.callback_query(F.data == "nav:support")
async def nav_support(callback: CallbackQuery) -> None:
    await callback.message.answer(
        build_support_text(),
        parse_mode="HTML",
        reply_markup=back_to_menu_keyboard(),
    )
    await callback.answer()


@user_router.callback_query(F.data == "nav:about")
async def nav_about(callback: CallbackQuery) -> None:
    text = await build_about_text()
    await callback.message.answer(
        text,
        parse_mode="HTML",
        reply_markup=back_to_menu_keyboard(),
    )
    await callback.answer()


@user_router.callback_query(F.data == "nav:profile")
async def nav_profile(callback: CallbackQuery) -> None:
    text = await build_profile_text(callback.from_user)
    await callback.message.answer(
        text,
        parse_mode="HTML",
        reply_markup=back_to_menu_keyboard(),
    )
    await callback.answer()


@user_router.callback_query(F.data == "nav:referral")
async def nav_referral(callback: CallbackQuery) -> None:
    text = await build_referral_text(callback.from_user.id)
    await callback.message.answer(
        text,
        parse_mode="HTML",
        reply_markup=back_to_menu_keyboard(),
    )
    await callback.answer()


@user_router.callback_query(F.data == "nav:daily")
async def nav_daily_reward(callback: CallbackQuery) -> None:
    claimed = await db.claim_daily_reward(callback.from_user.id)
    text = build_daily_reward_text(claimed)

    await callback.message.answer(
        text,
        parse_mode="HTML",
        reply_markup=back_to_menu_keyboard(),
    )

    await callback.answer(
        "Reward claimed! 🎉" if claimed else "Aaj already claim ho chuka hai."
    )


@user_router.callback_query(F.data == NAV_BACK_TO_MENU)
async def nav_back_to_menu(callback: CallbackQuery) -> None:
    caption = build_welcome_text(callback.from_user.first_name)

    if os.path.exists(config.welcome_image):
        photo = FSInputFile(config.welcome_image)

        await callback.message.answer_photo(
            photo,
            caption=caption,
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )
    else:
        await callback.message.answer(
            caption,
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )

    await callback.answer()

# =============================================================================
# SECTION 10: ADMIN HANDLERS
# =============================================================================

@admin_router.message(Command("admin"))
async def cmd_admin_panel(message: Message) -> None:
    """Displays the admin command list."""
    if not is_admin(message.from_user.id):
        return

    await message.answer(
        """
👑 <b>Admin Panel</b>

📊 /stats — Bot statistics
📈 /analytics — Quick analytics
👥 /users — Paginated user list
👤 /userinfo USER_ID — Lookup a user
🚫 /ban USER_ID
✅ /unban USER_ID
📢 /broadcast — Message all users
🏆 /leaderboard — Top referrers
""",
        parse_mode="HTML",
    )


@admin_router.message(Command("stats"))
async def cmd_stats(message: Message) -> None:
    """Shows total user count."""
    if not is_admin(message.from_user.id):
        return

    total = await db.total_users()
    await message.answer(
        f"📊 <b>Bot Statistics</b>\n\n👥 Total Users : <b>{total}</b>\n\n🤖 Bot Running Successfully ✅",
        parse_mode="HTML",
    )


@admin_router.message(Command("analytics"))
async def cmd_analytics(message: Message) -> None:
    """Shows a quick analytics snapshot for the admin."""
    if not is_admin(message.from_user.id):
        return

    total = await db.total_users()
    top = await db.top_referrers()
    best_referrer = top[0][0] if top else "None"

    await message.answer(
        f"""
📈 <b>Bot Analytics</b>
━━━━━━━━━━━━━━
👥 Users
{total}
━━━━━━━━━━━━━━
🏆 Top Referrer
{best_referrer}
━━━━━━━━━━━━━━
Bot Status
🟢 Online
""",
        parse_mode="HTML",
    )


async def _render_users_page(page: int) -> Tuple[str, InlineKeyboardMarkup]:
    """Builds the text and keyboard for one page of the /users listing."""
    offset = page * config.users_page_size
    rows = await db.get_users_page(offset, config.users_page_size + 1)
    has_next = len(rows) > config.users_page_size
    rows = rows[: config.users_page_size]

    total = await db.total_users()
    if not rows:
        return "Database empty.", InlineKeyboardMarkup(inline_keyboard=[])

    lines = [f"👥 Total Users : {total} (page {page + 1})\n"]
    for user_id, first_name, username in rows:
        lines.append(f"🆔 {user_id}\n👤 {first_name}\n🌐 @{username or 'None'}\n──────────────")

    return "\n".join(lines), users_page_keyboard(page, has_next)


@admin_router.message(Command("users"))
async def cmd_users(message: Message) -> None:
    """Displays the first page of registered users."""
    if not is_admin(message.from_user.id):
        return

    text, keyboard = await _render_users_page(page=0)
    await message.answer(text, reply_markup=keyboard)


@admin_router.callback_query(F.data.startswith("users:page:"))
async def cb_users_page(callback: CallbackQuery) -> None:
    """Handles Prev/Next pagination for /users."""
    if not is_admin(callback.from_user.id):
        await callback.answer()
        return

    page = int(callback.data.split(":")[-1])
    text, keyboard = await _render_users_page(page)
    await callback.message.edit_text(text, reply_markup=keyboard)
    await callback.answer()


@admin_router.message(Command("userinfo"))
async def cmd_userinfo(message: Message) -> None:
    """Looks up a single user by ID."""
    if not is_admin(message.from_user.id):
        return

    args = message.text.split()
    if len(args) != 2 or not args[1].lstrip("-").isdigit():
        await message.answer("Use:\n/userinfo USER_ID")
        return

    data = await db.get_user(int(args[1]))
    if data is None:
        await message.answer("User not found.")
        return

    await message.answer(
        f"""
👤 <b>User Information</b>

🆔 {data[0]}
🙋 {data[1]}
🌐 @{data[2]}
🎁 Referrals : {data[4]}
🚫 Banned : {"Yes" if data[5] else "No"}
📅 Joined : {data[6]}
""",
        parse_mode="HTML",
    )


@admin_router.message(Command("ban"))
async def cmd_ban(message: Message) -> None:
    """Bans a user by ID."""
    if not is_admin(message.from_user.id):
        return

    args = message.text.split()
    if len(args) != 2 or not args[1].lstrip("-").isdigit():
        await message.answer("Use:\n/ban USER_ID")
        return

    user_id = int(args[1])
    await db.set_banned(user_id, True)
    await message.answer(f"🚫 User Banned Successfully\n\nID : <code>{user_id}</code>", parse_mode="HTML")


@admin_router.message(Command("unban"))
async def cmd_unban(message: Message) -> None:
    """Unbans a user by ID."""
    if not is_admin(message.from_user.id):
        return

    args = message.text.split()
    if len(args) != 2 or not args[1].lstrip("-").isdigit():
        await message.answer("Use:\n/unban USER_ID")
        return

    user_id = int(args[1])
    await db.set_banned(user_id, False)
    await message.answer(f"✅ User Unbanned\n\nID : <code>{user_id}</code>", parse_mode="HTML")


# ---- BROADCAST SYSTEM (text / photo / video / document) -------------------
# copy_message natively forwards whatever type the admin sends, so all four
# content types are supported without duplicating logic per type.

@admin_router.message(Command("broadcast"))
async def cmd_broadcast(message: Message, state: FSMContext) -> None:
    """Starts broadcast mode."""
    if not is_admin(message.from_user.id):
        return

    await message.answer(
        """
📢 <b>Broadcast Mode</b>

Text, Photo, Video ya Document — jo bhi bhejoge, saare users ko jayega.
Bhejne se pehle ek confirmation dikhayenge.

Cancel karne ke liye /cancel
""",
        parse_mode="HTML",
    )
    await state.set_state(BroadcastState.waiting_message)


@admin_router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    """Cancels an in-progress broadcast."""
    if await state.get_state() is None:
        return

    await state.clear()
    await message.answer("✅ Broadcast Cancel Ho Gaya.")


@admin_router.message(BroadcastState.waiting_message)
async def broadcast_receive_content(message: Message, state: FSMContext) -> None:
    """Stores the admin's message and asks for confirmation before sending."""
    await state.update_data(broadcast_message_id=message.message_id)
    await state.set_state(BroadcastState.confirming)

    await message.answer(
        "👆 Yahi message sabko bheja jayega. Confirm karein?",
        reply_markup=broadcast_confirm_keyboard(),
    )


@admin_router.callback_query(BroadcastState.confirming, F.data == "broadcast:cancel")
async def broadcast_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    """Aborts a pending broadcast after review."""
    await state.clear()
    await callback.message.edit_text("❌ Broadcast cancel kar diya gaya.")
    await callback.answer()


@admin_router.callback_query(BroadcastState.confirming, F.data == "broadcast:send")
async def broadcast_send(callback: CallbackQuery, state: FSMContext) -> None:
    """Sends the confirmed broadcast to every registered user."""
    data = await state.get_data()
    source_message_id = data.get("broadcast_message_id")

    if source_message_id is None:
        await callback.answer("Bhejne ke liye kuch nahi mila.", show_alert=True)
        await state.clear()
        return

    user_ids = await db.get_all_user_ids()
    sent, failed = 0, 0

    logger.info("Broadcast Started")
    await callback.message.edit_text(f"📤 {len(user_ids)} users ko bheja ja raha hai...")

    for user_id in user_ids:
        try:
            await bot.copy_message(
                chat_id=user_id,
                from_chat_id=callback.message.chat.id,
                message_id=source_message_id,
            )
            sent += 1
        except TelegramAPIError:
            logger.exception("Broadcast failed for user %s", user_id)
            failed += 1

        await asyncio.sleep(config.broadcast_delay)

    logger.info("Broadcast Finished")

    await callback.message.answer(
        f"""
✅ <b>Broadcast Complete</b>

📤 Successfully Sent : <b>{sent}</b>
❌ Failed : <b>{failed}</b>
👥 Total : <b>{len(user_ids)}</b>
""",
        parse_mode="HTML",
    )
    await state.clear()
    await callback.answer()


# =============================================================================
# SECTION 11: FALLBACK & GLOBAL ERROR HANDLING
# =============================================================================

@user_router.message()
async def fallback_unknown_message(message: Message) -> None:
    """Catches any message that didn't match a specific handler."""
    await message.answer(
        "😅 Sorry, ye command mujhe samajh nahi aayi.\n\n"
        "Please 👉 /start ya 👉 /help use karo ❤️"
    )


@dp.errors()
async def global_error_handler(event: ErrorEvent) -> bool:
    """Catches any unhandled exception so one bad update can't crash the bot."""
    logger.exception("Unhandled error while processing update: %s", event.exception)
    return True


# =============================================================================
# SECTION 12: ENTRYPOINT
# =============================================================================

async def main() -> None:
    """Application entrypoint: wires routers, initializes DB, starts polling."""
    dp.include_router(admin_router)
    dp.include_router(user_router)

    await db.connect_and_init()

    bot_info = await bot.get_me()
    logger.info("Bot Started Successfully (@%s)", bot_info.username)

    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()
        logger.info("Bot Stopped")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Bot Stopped")