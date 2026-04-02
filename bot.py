"""
Poker Night Bot -- Discord interface layer.

Translates game-logic results from ``game.py`` into Discord messages,
manages turn timers, and persists chip balances via ``database.py``.
"""

from __future__ import annotations

import asyncio
import os

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

import database
from cards import hand_to_str
from game import GameState, PokerGame

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)

# ── In-memory state ──────────────────────────────────────────

games: dict[int, PokerGame] = {}  # channel_id -> game
player_games: dict[int, int] = {}  # user_id -> channel_id
turn_timers: dict[int, asyncio.Task] = {}  # channel_id -> timer task

TURN_TIMEOUT = 60  # seconds


# ── Helpers ──────────────────────────────────────────────────


def _game_for(user_id: int, channel_id: int) -> PokerGame | None:
    """Return the game a player is in, but only if it's in this channel."""
    cid = player_games.get(user_id)
    if cid is not None and cid == channel_id:
        return games.get(cid)
    return None


async def _sync_chips(game: PokerGame):
    """Write every player's in-memory chip count back to the DB."""
    for p in game.players:
        await database.set_chips(p.user_id, p.chips)


def _cleanup(game: PokerGame):
    """Remove a finished game from all tracking structures."""
    for p in game.players:
        player_games.pop(p.user_id, None)
    games.pop(game.channel_id, None)
    _cancel_timer(game.channel_id)


def _cancel_timer(channel_id: int):
    task = turn_timers.pop(channel_id, None)
    if task:
        task.cancel()


async def _start_timer(channel_id: int, expected_uid: int):
    """Start a 60-second auto-fold timer for the expected player."""
    _cancel_timer(channel_id)

    async def _timeout():
        try:
            await asyncio.sleep(TURN_TIMEOUT)
            game = games.get(channel_id)
            if not game:
                return
            cur = game.get_current_player()
            if not cur or cur.user_id != expected_uid:
                return
            result = game.fold(expected_uid)
            ch = bot.get_channel(channel_id)
            if ch:
                await ch.send(
                    f"**\u23f0 {cur.name} timed out!** {result.message}"
                )
                await _handle_result(ch, game, result)
        except asyncio.CancelledError:
            pass

    turn_timers[channel_id] = asyncio.create_task(_timeout())


async def _prompt_turn(channel: discord.abc.Messageable, game: PokerGame):
    """Send a turn prompt tagging the current player, then start a timer."""
    player = game.get_current_player()
    if not player:
        return

    to_call = game.current_bet - player.bet_this_round
    min_raise = game.current_bet + game.last_raise_size

    parts = [
        f"**{player.name}'s turn** (<@{player.user_id}>)",
        (
            f"\U0001fa99 Pot: **{game.pot}** \u00b7 "
            f"Bet: **{game.current_bet}** \u00b7 "
            f"Your bet: **{player.bet_this_round}** \u00b7 "
            f"Chips: **{player.chips}**"
        ),
    ]

    actions: list[str] = []
    if to_call > 0:
        actions.append(f"`/call` ({to_call})")
    else:
        actions.append("`/check`")
    actions.append(f"`/raise` (min {min_raise})")
    actions.append("`/fold`")
    parts.append(" \u00b7 ".join(actions))
    parts.append(f"\u23f0 {TURN_TIMEOUT}s")

    await channel.send("\n".join(parts))
    await _start_timer(channel.id, player.user_id)


async def _handle_result(
    channel: discord.abc.Messageable,
    game: PokerGame,
    result,
):
    """Process an ActionResult: show cards, showdown, or prompt next turn."""
    if result.hand_over:
        _cancel_timer(game.channel_id)

        if result.showdown:
            if result.advance_phase and result.new_cards:
                await channel.send(
                    "**All-in! Running out the board\u2026**\n"
                    f"{hand_to_str(game.community_cards)}"
                )
            await _send_showdown(channel, game, result.showdown)
        # else: everyone folded -- winner message already in result.message

        await _sync_chips(game)

        # Record stats
        for p in game.players:
            if result.showdown:
                won = result.showdown["winnings"].get(p.user_id, 0) > 0
            else:
                won = p.user_id == result.winner_id
            await database.record_game(p.user_id, won=won)

        # Clean up busted players from tracking
        alive = [p for p in game.players if p.chips > 0]
        if len(alive) < 2:
            winner_name = alive[0].name if alive else "Nobody"
            await channel.send(
                f"**\U0001f3c1 Game over!** {winner_name} is the last one standing!"
            )
            _cleanup(game)
        else:
            # Remove busted players from tracking (dealer rotates in start_hand)
            for p in game.players:
                if p.chips <= 0:
                    player_games.pop(p.user_id, None)
            standings = " \u00b7 ".join(
                f"{p.name}: {p.chips}" for p in game.players if p.chips > 0
            )
            await channel.send(
                f"**Hand complete!** Chips: {standings}\n"
                "Host can `/poker start` for the next hand."
            )

    elif result.advance_phase:
        phase_labels = {
            "flop": "\U0001f0cf FLOP",
            "turn": "\U0001f0cf TURN",
            "river": "\U0001f0cf RIVER",
        }
        label = phase_labels.get(result.new_phase, result.new_phase.upper())
        await channel.send(
            f"**{label}**\n{hand_to_str(game.community_cards)}"
        )
        await _prompt_turn(channel, game)

    else:
        # Normal turn advance
        await _prompt_turn(channel, game)


async def _send_showdown(
    channel: discord.abc.Messageable,
    game: PokerGame,
    showdown: dict,
):
    lines = [
        "**\U0001f3c6 SHOWDOWN \U0001f3c6**",
        f"Board: {hand_to_str(showdown['community_cards'])}",
        "",
    ]

    for uid, (hand, desc, _rank) in showdown["hands"].items():
        lines.append(f"<@{uid}>: {hand_to_str(hand)} \u2014 **{desc}**")

    lines.append("")
    for pot_info in showdown["pots"]:
        names = ", ".join(f"**{n}**" for _, n in pot_info["winners"])
        amt = pot_info["amount"]
        hd = pot_info["winning_hand"]
        if len(pot_info["winners"]) > 1:
            lines.append(f"\U0001f3c6 {names} split **{amt}** chips ({hd})")
        else:
            lines.append(
                f"\U0001f3c6 {names} wins **{amt}** chips with **{hd}**!"
            )

    await channel.send("\n".join(lines))


# ── Action-command helper ────────────────────────────────────


async def _run_action(
    interaction: discord.Interaction,
    game: PokerGame,
    action_fn,
    *args,
):
    """Shared boilerplate for /fold, /check, /call, /raise."""
    result = action_fn(*args)
    if not result.success:
        await interaction.response.send_message(
            result.message, ephemeral=True
        )
        return
    _cancel_timer(game.channel_id)
    await interaction.response.send_message(result.message)
    await _handle_result(interaction.channel, game, result)


# ── Slash commands -- /poker group ───────────────────────────

poker = app_commands.Group(name="poker", description="Texas Hold'em Poker")


@poker.command(name="host", description="Host a poker table")
@app_commands.describe(players="Number of seats (2\u20138)")
async def poker_host(
    interaction: discord.Interaction,
    players: app_commands.Range[int, 2, 8],
):
    if interaction.channel_id in games:
        await interaction.response.send_message(
            "A game is already running in this channel!", ephemeral=True
        )
        return
    if interaction.user.id in player_games:
        await interaction.response.send_message(
            "You're already in a game!", ephemeral=True
        )
        return

    game = PokerGame(interaction.channel_id, interaction.user.id, players)
    chips = await database.get_or_create_user(
        interaction.user.id, interaction.user.display_name
    )
    game.add_player(interaction.user.id, interaction.user.display_name, chips)

    games[interaction.channel_id] = game
    player_games[interaction.user.id] = interaction.channel_id

    await interaction.response.send_message(
        f"**\U0001f3b0 Poker Night!**\n"
        f"**{interaction.user.display_name}** is hosting a "
        f"{players}-player table!\n"
        f"Blinds: {game.small_blind}/{game.big_blind}\n"
        f"Use `/poker join` to take a seat. (1/{players})"
    )


@poker.command(
    name="join", description="Join the poker table in this channel"
)
async def poker_join(interaction: discord.Interaction):
    game = games.get(interaction.channel_id)
    if not game:
        await interaction.response.send_message(
            "No game here. Use `/poker host` first.", ephemeral=True
        )
        return
    if interaction.user.id in player_games:
        await interaction.response.send_message(
            "You're already in a game!", ephemeral=True
        )
        return

    chips = await database.get_or_create_user(
        interaction.user.id, interaction.user.display_name
    )
    ok, msg = game.add_player(
        interaction.user.id, interaction.user.display_name, chips
    )
    if not ok:
        await interaction.response.send_message(msg, ephemeral=True)
        return

    player_games[interaction.user.id] = interaction.channel_id
    await interaction.response.send_message(msg)

    if game.is_full():
        await interaction.channel.send(
            "**Table is full!** Host can `/poker start` to deal."
        )


@poker.command(name="start", description="Deal the cards (host only)")
async def poker_start(interaction: discord.Interaction):
    game = games.get(interaction.channel_id)
    if not game:
        await interaction.response.send_message(
            "No game in this channel.", ephemeral=True
        )
        return
    if game.host_id != interaction.user.id:
        await interaction.response.send_message(
            "Only the host can start.", ephemeral=True
        )
        return
    if game.state not in (GameState.LOBBY, GameState.FINISHED):
        await interaction.response.send_message(
            "A hand is already in progress!", ephemeral=True
        )
        return
    if len(game.players) < 2:
        await interaction.response.send_message(
            "Need at least 2 players.", ephemeral=True
        )
        return

    deal, err = game.start_hand()
    if err:
        await interaction.response.send_message(err, ephemeral=True)
        return

    # Clean up busted players from tracking
    active_ids = {p.user_id for p in game.players}
    for uid in list(player_games):
        if player_games.get(uid) == game.channel_id and uid not in active_ids:
            del player_games[uid]

    # DM hole cards
    dm_fails: list[str] = []
    for p in game.players:
        try:
            user = await bot.fetch_user(p.user_id)
            await user.send(
                f"\U0001f0cf **Hand #{game.hand_number}** -- Your cards: "
                f"{hand_to_str(deal['hands'][p.user_id])}"
            )
        except (discord.Forbidden, discord.HTTPException):
            dm_fails.append(p.name)

    lines = [
        f"**\U0001f3b0 Hand #{game.hand_number} -- DEAL!**",
        f"\U0001fa91 Dealer: **{deal['dealer'].name}**",
        f"\U0001f539 SB: **{deal['sb'].name}** ({deal['sb_amount']})",
        f"\U0001f538 BB: **{deal['bb'].name}** ({deal['bb_amount']})",
        f"\U0001fa99 Pot: **{game.pot}**",
    ]
    if dm_fails:
        lines.append(
            f"\u26a0\ufe0f Could not DM: {', '.join(dm_fails)} "
            "-- enable DMs from server members!"
        )

    await interaction.response.send_message("\n".join(lines))

    # Auto-advance if nobody can bet (rare: all-in from blinds)
    if not game.can_anyone_act():
        result = game.force_advance()
        await interaction.channel.send(
            "**Everyone is all-in from the blinds!**"
        )
        await _handle_result(interaction.channel, game, result)
    else:
        await _prompt_turn(interaction.channel, game)


@poker.command(
    name="end", description="End the current game (host only)"
)
async def poker_end(interaction: discord.Interaction):
    game = games.get(interaction.channel_id)
    if not game:
        await interaction.response.send_message(
            "No game in this channel.", ephemeral=True
        )
        return
    if game.host_id != interaction.user.id:
        await interaction.response.send_message(
            "Only the host can end the game.", ephemeral=True
        )
        return

    # Refund current bets if mid-hand
    if game.state not in (GameState.LOBBY, GameState.FINISHED):
        for p in game.players:
            p.chips += p.total_bet
        await _sync_chips(game)
        await interaction.response.send_message(
            "**Game cancelled.** All bets have been refunded."
        )
    else:
        await _sync_chips(game)
        await interaction.response.send_message("**Game ended.** Thanks for playing!")

    _cleanup(game)


bot.tree.add_command(poker)


# ── Slash commands -- action commands ────────────────────────


@bot.tree.command(name="fold", description="Fold your hand")
async def fold_cmd(interaction: discord.Interaction):
    game = _game_for(interaction.user.id, interaction.channel_id)
    if game:
        return await _run_action(interaction, game, game.fold, interaction.user.id)
    await interaction.response.send_message(
        "You're not in a game in this channel.", ephemeral=True
    )


@bot.tree.command(name="check", description="Check (pass without betting)")
async def check_cmd(interaction: discord.Interaction):
    game = _game_for(interaction.user.id, interaction.channel_id)
    if game:
        return await _run_action(interaction, game, game.check, interaction.user.id)
    await interaction.response.send_message(
        "You're not in a game in this channel.", ephemeral=True
    )


@bot.tree.command(name="call", description="Call the current bet")
async def call_cmd(interaction: discord.Interaction):
    game = _game_for(interaction.user.id, interaction.channel_id)
    if game:
        return await _run_action(interaction, game, game.call, interaction.user.id)
    await interaction.response.send_message(
        "You're not in a game in this channel.", ephemeral=True
    )


@bot.tree.command(name="raise", description="Raise your bet")
@app_commands.describe(
    amount="Your TOTAL bet for this round (e.g. current bet is 50 -> /raise 150)"
)
async def raise_cmd(interaction: discord.Interaction, amount: int):
    game = _game_for(interaction.user.id, interaction.channel_id)
    if game:
        return await _run_action(
            interaction, game, game.raise_bet, interaction.user.id, amount
        )
    await interaction.response.send_message(
        "You're not in a game in this channel.", ephemeral=True
    )


@bot.tree.command(name="points", description="Check your chip balance")
async def points_cmd(interaction: discord.Interaction):
    stats = await database.get_stats(interaction.user.id)
    if stats:
        chips, played, won = stats
        await interaction.response.send_message(
            f"\U0001fa99 **{chips:,}** chips \u00b7 "
            f"Games: {played} \u00b7 Wins: {won}",
            ephemeral=True,
        )
    else:
        chips = await database.get_or_create_user(
            interaction.user.id, interaction.user.display_name
        )
        await interaction.response.send_message(
            f"\U0001fa99 **{chips:,}** chips (welcome bonus!)",
            ephemeral=True,
        )


@bot.tree.command(name="help", description="How to play Poker Night Bot")
async def help_cmd(interaction: discord.Interaction):
    embed = discord.Embed(
        title="\U0001f0cf Poker Night Bot",
        description="Texas Hold'em with virtual chips!",
        color=0x2ECC71,
    )
    embed.add_field(
        name="Setup",
        value=(
            "`/poker host <players>` -- Create a table (2\u20138)\n"
            "`/poker join` -- Join the lobby\n"
            "`/poker start` -- Deal (host only)\n"
            "`/poker end` -- Cancel game (host only)"
        ),
        inline=False,
    )
    embed.add_field(
        name="Actions",
        value=(
            "`/fold` -- Forfeit your hand\n"
            "`/check` -- Pass (no bet to call)\n"
            "`/call` -- Match the current bet\n"
            "`/raise <amount>` -- Raise to *amount* total"
        ),
        inline=False,
    )
    embed.add_field(
        name="Other",
        value="`/points` -- Check your chip balance",
        inline=False,
    )
    embed.set_footer(
        text=(
            "\u26a0\ufe0f DISCLAIMER: This bot uses virtual chips only. "
            "No real money is involved. For entertainment purposes only."
        )
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


# ── Bot lifecycle ────────────────────────────────────────────


@bot.event
async def on_ready():
    await database.init_db()
    await bot.tree.sync()
    print(f"\u2705 {bot.user} is online -- slash commands synced.")


def main():
    if not TOKEN:
        print("ERROR: Set DISCORD_TOKEN in your .env file.")
        return
    bot.run(TOKEN)


if __name__ == "__main__":
    main()
