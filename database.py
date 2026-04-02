"""Persistent storage for user chips and stats via aiosqlite."""

import aiosqlite
import os

DB_PATH = os.getenv("POKER_DB_PATH", "poker.db")
DEFAULT_CHIPS = 10_000


async def init_db():
    """Create the users table if it doesn't exist."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id  INTEGER PRIMARY KEY,
                username TEXT    NOT NULL,
                chips    INTEGER NOT NULL DEFAULT 10000,
                games_played INTEGER DEFAULT 0,
                games_won    INTEGER DEFAULT 0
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


async def get_stats(user_id: int):
    """Return (chips, games_played, games_won) or None."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT chips, games_played, games_won FROM users WHERE user_id = ?",
            (user_id,),
        )
        return await cur.fetchone()
