"""
Texas Hold'em game logic -- pure state machine, no Discord dependencies.

All poker rules live here: dealing, blinds, betting rounds, side-pot
calculation, and showdown evaluation (via the ``treys`` library).
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from enum import Enum

from treys import Deck, Evaluator


# ── Data types ───────────────────────────────────────────────


class GameState(Enum):
    LOBBY = "lobby"
    PREFLOP = "preflop"
    FLOP = "flop"
    TURN = "turn"
    RIVER = "river"
    SHOWDOWN = "showdown"
    FINISHED = "finished"


@dataclass
class Player:
    user_id: int
    name: str
    chips: int
    hand: list = field(default_factory=list)
    bet_this_round: int = 0
    total_bet: int = 0  # cumulative for the whole hand (side-pot math)
    folded: bool = False
    all_in: bool = False
    acted: bool = False

    def reset_for_round(self):
        """Reset per-street betting state."""
        self.bet_this_round = 0
        self.acted = False


@dataclass
class ActionResult:
    """Returned by every player action; the bot layer inspects these fields
    to decide what messages to send."""
    success: bool
    message: str
    advance_phase: bool = False
    new_phase: str | None = None
    new_cards: list | None = None
    hand_over: bool = False
    winner_id: int | None = None
    showdown: dict | None = None


# ── Main game class ──────────────────────────────────────────


class PokerGame:
    """Manages one Texas Hold'em table (lobby through showdown)."""

    def __init__(
        self,
        channel_id: int,
        host_id: int,
        max_players: int,
        small_blind: int = 25,
        big_blind: int = 50,
    ):
        self.channel_id = channel_id
        self.host_id = host_id
        self.max_players = max_players
        self.small_blind = small_blind
        self.big_blind = big_blind

        self.state = GameState.LOBBY
        self.players: list[Player] = []
        self.deck_cards: list[int] = []
        self.community_cards: list[int] = []
        self.pot = 0
        self.current_bet = 0
        self.last_raise_size = big_blind
        self.current_player_idx = 0
        self.dealer_idx = 0
        self.hand_number = 0
        self._prev_dealer_uid: int | None = None  # for stable rotation

        self._evaluator = Evaluator()

    # ── Lobby ────────────────────────────────────────────────

    def add_player(
        self, user_id: int, name: str, chips: int
    ) -> tuple[bool, str]:
        if self.state not in (GameState.LOBBY, GameState.FINISHED):
            return False, "A hand is in progress -- wait for the next one."
        if len(self.players) >= self.max_players:
            return False, "Table is full."
        if any(p.user_id == user_id for p in self.players):
            return False, "You're already at this table."
        if chips < self.big_blind:
            return False, f"You need at least {self.big_blind} chips to sit."
        self.players.append(Player(user_id=user_id, name=name, chips=chips))
        return True, f"**{name}** joined! ({len(self.players)}/{self.max_players})"

    def is_full(self) -> bool:
        return len(self.players) >= self.max_players

    # ── Dealing ──────────────────────────────────────────────

    def start_hand(self) -> tuple[dict | None, str | None]:
        """Begin a new hand: shuffle, deal hole cards, post blinds.

        Returns ``(deal_info_dict, None)`` on success, or
        ``(None, error_string)`` on failure.
        """
        # Remove busted players
        self.players = [p for p in self.players if p.chips > 0]
        if len(self.players) < 2:
            return None, "Not enough players with chips to continue."

        self.hand_number += 1
        n = len(self.players)

        # Rotate dealer (stable across player removals)
        if self._prev_dealer_uid is not None:
            found_idx = next(
                (i for i, p in enumerate(self.players)
                 if p.user_id == self._prev_dealer_uid),
                None,
            )
            if found_idx is not None:
                # Previous dealer is still playing — advance to next seat
                self.dealer_idx = (found_idx + 1) % n
            else:
                # Previous dealer busted — their seat collapsed so the
                # next surviving player already sits at the old index.
                self.dealer_idx = self.dealer_idx % n
        else:
            self.dealer_idx = 0  # first hand
        self._prev_dealer_uid = self.players[self.dealer_idx].user_id

        self.state = GameState.PREFLOP
        self.community_cards = []
        self.pot = 0
        self.current_bet = 0
        self.last_raise_size = self.big_blind

        for p in self.players:
            p.hand = []
            p.bet_this_round = 0
            p.total_bet = 0
            p.folded = False
            p.all_in = False
            p.acted = False

        # Fresh shuffled deck
        deck = Deck()
        self.deck_cards = list(deck.cards)
        random.shuffle(self.deck_cards)

        # Deal two hole cards per player
        for p in self.players:
            p.hand = [self.deck_cards.pop(), self.deck_cards.pop()]

        if n == 2:
            # Heads-up: dealer is SB, other is BB
            sb_idx = self.dealer_idx
            bb_idx = (self.dealer_idx + 1) % n
        else:
            sb_idx = (self.dealer_idx + 1) % n
            bb_idx = (self.dealer_idx + 2) % n

        self._post_blind(sb_idx, self.small_blind)
        self._post_blind(bb_idx, self.big_blind)
        self.current_bet = max(
            self.players[sb_idx].bet_this_round,
            self.players[bb_idx].bet_this_round,
        )

        # First to act pre-flop
        if n == 2:
            self.current_player_idx = sb_idx  # dealer/SB acts first HU
        else:
            self.current_player_idx = (bb_idx + 1) % n
        self._skip_to_active()

        return (
            {
                "hands": {p.user_id: p.hand for p in self.players},
                "dealer": self.players[self.dealer_idx],
                "sb": self.players[sb_idx],
                "bb": self.players[bb_idx],
                "sb_amount": self.players[sb_idx].bet_this_round,
                "bb_amount": self.players[bb_idx].bet_this_round,
            },
            None,
        )

    def _post_blind(self, idx: int, amount: int):
        p = self.players[idx]
        actual = min(amount, p.chips)
        p.chips -= actual
        p.bet_this_round = actual
        p.total_bet = actual
        self.pot += actual
        if p.chips == 0:
            p.all_in = True

    # ── Queries ──────────────────────────────────────────────

    def get_current_player(self) -> Player | None:
        if self.state in (
            GameState.LOBBY,
            GameState.SHOWDOWN,
            GameState.FINISHED,
        ):
            return None
        if not self.players:
            return None
        return self.players[self.current_player_idx]

    def can_anyone_act(self) -> bool:
        """True if at least one non-folded, non-all-in player exists."""
        return any(not p.folded and not p.all_in for p in self.players)

    # ── Player actions ───────────────────────────────────────

    def fold(self, user_id: int) -> ActionResult:
        if err := self._validate(user_id):
            return err

        player = self.players[self.current_player_idx]
        player.folded = True
        player.acted = True

        active = [p for p in self.players if not p.folded]
        if len(active) == 1:
            winner = active[0]
            winner.chips += self.pot
            self.state = GameState.FINISHED
            return ActionResult(
                success=True,
                message=(
                    f"**{player.name}** folds. "
                    f"**{winner.name}** wins **{self.pot}** chips!"
                ),
                hand_over=True,
                winner_id=winner.user_id,
            )

        return self._advance(f"**{player.name}** folds.")

    def check(self, user_id: int) -> ActionResult:
        if err := self._validate(user_id):
            return err

        player = self.players[self.current_player_idx]
        if player.bet_this_round < self.current_bet:
            gap = self.current_bet - player.bet_this_round
            return ActionResult(
                False,
                f"Can't check -- you owe **{gap}** to call. "
                "Use `/call` or `/raise`.",
            )

        player.acted = True
        return self._advance(f"**{player.name}** checks.")

    def call(self, user_id: int) -> ActionResult:
        if err := self._validate(user_id):
            return err

        player = self.players[self.current_player_idx]
        to_call = self.current_bet - player.bet_this_round

        if to_call <= 0:
            return ActionResult(False, "Nothing to call. Use `/check`.")

        actual = min(to_call, player.chips)
        player.chips -= actual
        player.bet_this_round += actual
        player.total_bet += actual
        self.pot += actual
        player.acted = True

        if player.chips == 0:
            player.all_in = True
            return self._advance(
                f"**{player.name}** calls {actual} -- **ALL IN!**"
            )

        return self._advance(f"**{player.name}** calls {actual}.")

    def raise_bet(self, user_id: int, amount: int) -> ActionResult:
        """Raise.  *amount* is the desired **total** bet for this round.

        Example: current bet is 50 -> ``/raise 150`` means a total round-bet
        of 150 (calling 50 + raising by 100).
        """
        if err := self._validate(user_id):
            return err

        player = self.players[self.current_player_idx]
        min_raise_to = self.current_bet + self.last_raise_size

        if amount <= self.current_bet:
            return ActionResult(
                False,
                f"Must raise above the current bet of **{self.current_bet}**. "
                f"Minimum raise: **{min_raise_to}**.",
            )

        # Allow all-in below the minimum raise
        max_possible = player.bet_this_round + player.chips
        if amount < min_raise_to and amount != max_possible:
            return ActionResult(
                False,
                f"Minimum raise is to **{min_raise_to}**. "
                f"Or go all-in for **{max_possible}**.",
            )

        needed = amount - player.bet_this_round
        if needed <= 0:
            return ActionResult(False, "Invalid raise amount.")

        going_all_in = needed >= player.chips
        if going_all_in:
            needed = player.chips
            amount = player.bet_this_round + needed

        player.chips -= needed
        player.total_bet += needed
        self.pot += needed

        raise_increment = amount - self.current_bet
        if raise_increment > self.last_raise_size:
            self.last_raise_size = raise_increment

        player.bet_this_round = amount

        if amount > self.current_bet:
            self.current_bet = amount
            for p in self.players:
                if p is not player and not p.folded and not p.all_in:
                    p.acted = False

        player.acted = True

        if going_all_in:
            player.all_in = True
            return self._advance(
                f"**{player.name}** raises to {amount} -- **ALL IN!**"
            )

        return self._advance(f"**{player.name}** raises to **{amount}**.")

    # ── Force-advance (everyone all-in before flop) ──────────

    def force_advance(self) -> ActionResult:
        """Auto-advance when no player can act (e.g. all-in from blinds)."""
        return self._advance_phase("")

    # ── Internal: turn / round management ────────────────────

    def _validate(self, user_id: int) -> ActionResult | None:
        if self.state in (
            GameState.LOBBY,
            GameState.SHOWDOWN,
            GameState.FINISHED,
        ):
            return ActionResult(False, "No active betting round.")
        cur = self.players[self.current_player_idx]
        if cur.user_id != user_id:
            return ActionResult(False, "It's not your turn.")
        return None

    def _advance(self, message: str) -> ActionResult:
        if self._is_round_over():
            return self._advance_phase(message)
        nxt = self._next_active_idx(self.current_player_idx)
        if nxt is None:
            return self._advance_phase(message)
        self.current_player_idx = nxt
        return ActionResult(success=True, message=message)

    def _next_active_idx(self, from_idx: int) -> int | None:
        n = len(self.players)
        for i in range(1, n + 1):
            idx = (from_idx + i) % n
            p = self.players[idx]
            if not p.folded and not p.all_in and not p.acted:
                return idx
        return None

    def _is_round_over(self) -> bool:
        active = [p for p in self.players if not p.folded and not p.all_in]
        if not active:
            return True
        return all(
            p.acted and p.bet_this_round == self.current_bet for p in active
        )

    def _skip_to_active(self):
        p = self.players[self.current_player_idx]
        if not p.folded and not p.all_in:
            return
        nxt = self._next_active_idx(self.current_player_idx)
        if nxt is not None:
            self.current_player_idx = nxt

    def _find_first_active_from(self, start_idx: int) -> bool:
        n = len(self.players)
        for i in range(n):
            idx = (start_idx + i) % n
            p = self.players[idx]
            if not p.folded and not p.all_in:
                self.current_player_idx = idx
                return True
        return False

    # ── Phase transitions ────────────────────────────────────

    def _advance_phase(self, message: str) -> ActionResult:
        # Reset per-round state
        for p in self.players:
            p.reset_for_round()
        self.current_bet = 0
        self.last_raise_size = self.big_blind

        if self.state == GameState.RIVER:
            return self._do_showdown(message)

        # Deal community cards for the next street
        if self.state == GameState.PREFLOP:
            new_state = GameState.FLOP
            new_cards = [self.deck_cards.pop() for _ in range(3)]
        elif self.state == GameState.FLOP:
            new_state = GameState.TURN
            new_cards = [self.deck_cards.pop()]
        elif self.state == GameState.TURN:
            new_state = GameState.RIVER
            new_cards = [self.deck_cards.pop()]
        else:
            return ActionResult(success=True, message=message)

        self.community_cards.extend(new_cards)
        self.state = new_state

        # If 0-1 players can bet, run out the remaining board
        can_act = sum(
            1 for p in self.players if not p.folded and not p.all_in
        )
        if can_act <= 1:
            run_out: list[int] = []
            while len(self.community_cards) < 5:
                c = self.deck_cards.pop()
                self.community_cards.append(c)
                run_out.append(c)
            result = self._do_showdown(message)
            result.new_cards = new_cards + run_out
            result.advance_phase = True
            result.new_phase = "showdown"
            return result

        # Normal: set action to first active player left of dealer
        self._find_first_active_from(
            (self.dealer_idx + 1) % len(self.players)
        )

        return ActionResult(
            success=True,
            message=message,
            advance_phase=True,
            new_phase=new_state.value,
            new_cards=new_cards,
        )

    # ── Showdown ─────────────────────────────────────────────

    def _do_showdown(self, message: str) -> ActionResult:
        self.state = GameState.SHOWDOWN
        active = [p for p in self.players if not p.folded]

        if len(active) == 1:
            w = active[0]
            w.chips += self.pot
            self.state = GameState.FINISHED
            return ActionResult(
                success=True,
                message=f"{message}\n**{w.name}** wins **{self.pot}** chips!",
                hand_over=True,
                winner_id=w.user_id,
            )

        # Evaluate hands
        pots = self._calculate_pots()
        hand_ranks: dict[int, int] = {}
        hand_descs: dict[int, str] = {}
        for p in active:
            rank = self._evaluator.evaluate(self.community_cards, p.hand)
            hand_ranks[p.user_id] = rank
            rc = self._evaluator.get_rank_class(rank)
            hand_descs[p.user_id] = self._evaluator.class_to_string(rc)

        # Distribute each pot to the best hand(s)
        winnings: dict[int, int] = {p.user_id: 0 for p in self.players}
        pot_results: list[dict] = []

        for pot_amount, eligible in pots:
            contenders = [p for p in eligible if not p.folded]
            if not contenders:
                continue
            best = min(hand_ranks[p.user_id] for p in contenders)
            winners = [
                p for p in contenders if hand_ranks[p.user_id] == best
            ]
            share = pot_amount // len(winners)
            remainder = pot_amount % len(winners)
            for i, w in enumerate(winners):
                award = share + (1 if i < remainder else 0)
                w.chips += award
                winnings[w.user_id] += award
            pot_results.append(
                {
                    "amount": pot_amount,
                    "winners": [(w.user_id, w.name) for w in winners],
                    "winning_hand": hand_descs[winners[0].user_id],
                }
            )

        self.state = GameState.FINISHED

        return ActionResult(
            success=True,
            message=message,
            hand_over=True,
            showdown={
                "hands": {
                    p.user_id: (
                        p.hand,
                        hand_descs[p.user_id],
                        hand_ranks[p.user_id],
                    )
                    for p in active
                },
                "pots": pot_results,
                "winnings": winnings,
                "community_cards": list(self.community_cards),
            },
        )

    def _calculate_pots(self) -> list[tuple[int, list[Player]]]:
        """Calculate main pot and any side pots.

        Uses a contribution-level algorithm: for every unique bet level among
        non-folded players, collect each player's marginal contribution up to
        that level and record who is eligible to win that slice.
        """
        active_bets = sorted(
            set(
                p.total_bet
                for p in self.players
                if not p.folded and p.total_bet > 0
            )
        )
        if not active_bets:
            return [(self.pot, [p for p in self.players if not p.folded])]

        pots: list[tuple[int, list[Player]]] = []
        prev = 0
        for level in active_bets:
            pot_amount = 0
            eligible: list[Player] = []
            for p in self.players:
                contrib = min(p.total_bet, level) - min(p.total_bet, prev)
                pot_amount += contrib
                if not p.folded and p.total_bet >= level:
                    eligible.append(p)
            if pot_amount > 0 and eligible:
                pots.append((pot_amount, eligible))
            prev = level
        return pots
