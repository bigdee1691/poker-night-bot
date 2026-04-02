"""Persistent storage for user chips, stats, achievements, and clips via aiosqlite."""

import aiosqlite
import os
from datetime import datetime, timedelta

DB_PATH = os.getenv("POKER_DB_PATH", "poker.db")
DEFAULT_CHIPS = 10_000
DAILY_BASE = 500
DAILY_STREAK_BONUS = 100  # extra per streak day
DAILY_MAX_STREAK = 7  # cap streak multiplier
REBUY_CHIPS = 5_000
REBUY_COOLDOWN_HOURS = 1


async def init_db():
    """Create all tables if they don't exist."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id  INTEGER PRIMARY KEY,
                username TEXT    NOT NULL,
                chips    INTEGER NOT NULL DEFAULT 10000,
                games_played INTEGER DEFAULT 0,
                games_won    INTEGER DEFAULT 0,
                biggest_pot  INTEGER DEFAULT 0,
                daily_last_claim TEXT DEFAULT NULL,
                daily_streak INTEGER DEFAULT 0,
                last_rebuy   TEXT DEFAULT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS achievements (
                id       INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id  INTEGER NOT NULL,
                badge    TEXT    NOT NULL,
                earned   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, badge)
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS clips (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id   INTEGER NOT NULL,
                username  TEXT    NOT NULL,
                url       TEXT    NOT NULL,
                submitted TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await db.commit()


async def get_or_create_user(user_id: int, username: str) -> int:
    """Return the user's chip count, creating a new row if needed."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT chips FROM users WHERE user_id = ?", (user_id,)
        )
        row = await cur.fetchone()
        if row:
            return row[0]
        await db.execute(
            "INSERT INTO users (user_id, username, chips) VALUES (?, ?, ?)",
            (user_id, username, DEFAULT_CHIPS),
        )
        await db.commit()
        return DEFAULT_CHIPS


async def set_chips(user_id: int, chips: int):
    """Set the user's chip count to an absolute value."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET chips = ? WHERE user_id = ?", (chips, user_id)
        )
        await db.commit()


async def record_game(user_id: int, won: bool = False):
    """Increment games_played (and games_won if applicable)."""
    async with aiosqlite.connect(DB_PATH) as db:
        if won:
            await db.execute(
                "UPDATE users SET games_played = games_played + 1, "
                "games_won = games_won + 1 WHERE user_id = ?",
                (user_id,),
            )
        else:
            await db.execute(
                "UPDATE users SET games_played = games_played + 1 "
                "WHERE user_id = ?",
                (user_id,),
            )
        await db.commit()


async def update_biggest_pot(user_id: int, pot: int):
    """Update biggest pot won if this one is larger."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET biggest_pot = MAX(biggest_pot, ?) WHERE user_id = ?",
            (pot, user_id),
        )
        await db.commit()


async def get_stats(user_id: int):
    """Return (chips, games_played, games_won, biggest_pot) or None."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT chips, games_played, games_won, biggest_pot "
            "FROM users WHERE user_id = ?",
            (user_id,),
        )
        return await cur.fetchone()


# ── Leaderboard ────────────────────────────────────────────


async def get_leaderboard(order_by: str = "chips", limit: int = 10) -> list[tuple]:
    """Return top players. order_by: 'chips', 'wins', or 'winrate'.

    Returns list of (user_id, username, chips, games_played, games_won).
    """
    valid = {
        "chips": "chips DESC",
        "wins": "games_won DESC",
        "winrate": "CASE WHEN games_played > 0 THEN CAST(games_won AS REAL) / games_played ELSE 0 END DESC",
    }
    order = valid.get(order_by, "chips DESC")
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            f"SELECT user_id, username, chips, games_played, games_won "
            f"FROM users WHERE games_played > 0 ORDER BY {order} LIMIT ?",
            (limit,),
        )
        return await cur.fetchall()


# ── Daily bonus ────────────────────────────────────────────


async def claim_daily(user_id: int, username: str) -> tuple[bool, int, int, str]:
    """Attempt to claim daily bonus.

    Returns (success, amount, streak, message).
    """
    await get_or_create_user(user_id, username)
    now = datetime.utcnow()
    today = now.strftime("%Y-%m-%d")

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT daily_last_claim, daily_streak FROM users WHERE user_id = ?",
            (user_id,),
        )
        row = await cur.fetchone()
        last_claim, streak = row[0], row[1] or 0

        if last_claim == today:
            return False, 0, streak, "You already claimed today! Come back tomorrow."

        # Check if streak continues (claimed yesterday)
        if last_claim:
            last_date = datetime.strptime(last_claim, "%Y-%m-%d").date()
            if (now.date() - last_date).days == 1:
                streak = min(streak + 1, DAILY_MAX_STREAK)
            else:
                streak = 1
        else:
            streak = 1

        bonus = DAILY_BASE + (streak - 1) * DAILY_STREAK_BONUS
        await db.execute(
            "UPDATE users SET chips = chips + ?, daily_last_claim = ?, "
            "daily_streak = ? WHERE user_id = ?",
            (bonus, today, streak, user_id),
        )
        await db.commit()
        return True, bonus, streak, f"Claimed **{bonus:,}** chips! (Day {streak} streak)"


# ── Rebuy ──────────────────────────────────────────────────


async def try_rebuy(user_id: int, username: str) -> tuple[bool, str]:
    """Rebuy chips if at 0 and cooldown has passed."""
    await get_or_create_user(user_id, username)
    now = datetime.utcnow()

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT chips, last_rebuy FROM users WHERE user_id = ?",
            (user_id,),
        )
        row = await cur.fetchone()
        chips, last_rebuy = row

        if chips > 0:
            return False, f"You still have **{chips:,}** chips! No rebuy needed."

        if last_rebuy:
            last_dt = datetime.fromisoformat(last_rebuy)
            cooldown_end = last_dt + timedelta(hours=REBUY_COOLDOWN_HOURS)
            if now < cooldown_end:
                remaining = cooldown_end - now
                mins = int(remaining.total_seconds() // 60)
                return False, f"Rebuy on cooldown. Try again in **{mins}** minutes."

        await db.execute(
            "UPDATE users SET chips = ?, last_rebuy = ? WHERE user_id = ?",
            (REBUY_CHIPS, now.isoformat(), user_id),
        )
        await db.commit()
        return True, f"Rebuy successful! You got **{REBUY_CHIPS:,}** chips. Good luck!"


# ── Achievements ───────────────────────────────────────────

ACHIEVEMENTS = {
    "first_blood": {"name": "First Blood", "emoji": "🩸", "desc": "Win your first hand"},
    "shark": {"name": "Shark", "emoji": "🦈", "desc": "Win 10 hands"},
    "whale": {"name": "Whale", "emoji": "🐋", "desc": "Win 50 hands"},
    "high_roller": {"name": "High Roller", "emoji": "💎", "desc": "Win a pot of 1,000+"},
    "big_fish": {"name": "Big Fish", "emoji": "🐟", "desc": "Win a pot of 5,000+"},
    "jackpot": {"name": "Jackpot", "emoji": "🎰", "desc": "Win a pot of 10,000+"},
    "on_fire": {"name": "On Fire", "emoji": "🔥", "desc": "3-day daily claim streak"},
    "dedicated": {"name": "Dedicated", "emoji": "⭐", "desc": "7-day daily claim streak"},
    "veteran": {"name": "Veteran", "emoji": "🎖️", "desc": "Play 50 hands"},
    "grinder": {"name": "Grinder", "emoji": "⚙️", "desc": "Play 100 hands"},
    "chip_lord": {"name": "Chip Lord", "emoji": "👑", "desc": "Reach 50,000 chips"},
    "all_in_hero": {"name": "All-In Hero", "emoji": "🦸", "desc": "Win an all-in showdown"},
}


async def grant_achievement(user_id: int, badge: str) -> bool:
    """Grant an achievement. Returns True if newly earned (not duplicate)."""
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            await db.execute(
                "INSERT INTO achievements (user_id, badge) VALUES (?, ?)",
                (user_id, badge),
            )
            await db.commit()
            return True
        except aiosqlite.IntegrityError:
            return False


async def get_achievements(user_id: int) -> list[str]:
    """Return list of badge keys the user has earned."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT badge FROM achievements WHERE user_id = ? ORDER BY earned",
            (user_id,),
        )
        rows = await cur.fetchall()
        return [r[0] for r in rows]


async def check_and_grant(user_id: int, chips: int, games_won: int,
                          games_played: int, pot_won: int = 0,
                          streak: int = 0, was_all_in: bool = False) -> list[str]:
    """Check all achievement conditions and grant any newly earned.

    Returns list of newly earned badge keys.
    """
    newly_earned = []

    checks = []
    if games_won >= 1:
        checks.append("first_blood")
    if games_won >= 10:
        checks.append("shark")
    if games_won >= 50:
        checks.append("whale")
    if pot_won >= 1000:
        checks.append("high_roller")
    if pot_won >= 5000:
        checks.append("big_fish")
    if pot_won >= 10000:
        checks.append("jackpot")
    if streak >= 3:
        checks.append("on_fire")
    if streak >= 7:
        checks.append("dedicated")
    if games_played >= 50:
        checks.append("veteran")
    if games_played >= 100:
        checks.append("grinder")
    if chips >= 50000:
        checks.append("chip_lord")
    if was_all_in:
        checks.append("all_in_hero")

    for badge in checks:
        if await grant_achievement(user_id, badge):
            newly_earned.append(badge)

    return newly_earned


# ── Clips ───────────────────────────────────────────────────


async def add_clip(user_id: int, username: str, url: str):
    """Store a clip submission."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO clips (user_id, username, url) VALUES (?, ?, ?)",
            (user_id, username, url),
        )
        await db.commit()


async def get_clips(user_id: int, since: str | None = None) -> list[tuple]:
    """Return clips for a user, optionally filtered by date."""
    async with aiosqlite.connect(DB_PATH) as db:
        if since:
            cur = await db.execute(
                "SELECT url, submitted FROM clips "
                "WHERE user_id = ? AND submitted >= ? ORDER BY submitted DESC",
                (user_id, since),
            )
        else:
            cur = await db.execute(
                "SELECT url, submitted FROM clips "
                "WHERE user_id = ? ORDER BY submitted DESC",
                (user_id,),
            )
        return await cur.fetchall()


async def get_all_clips_since(since: str) -> list[tuple]:
    """Return all clips since a date. For raffle draws."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT user_id, username, url, submitted FROM clips "
            "WHERE submitted >= ? ORDER BY submitted DESC",
            (since,),
        )
        return await cur.fetchall()
