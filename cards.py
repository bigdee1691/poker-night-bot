"""Card display utilities -- converts treys card integers to emoji strings."""

from treys import Card

SUIT_EMOJI = {
    "s": "\u2660\ufe0f",  # spades
    "h": "\u2665\ufe0f",  # hearts
    "d": "\u2666\ufe0f",  # diamonds
    "c": "\u2663\ufe0f",  # clubs
}

RANK_DISPLAY = {
    "2": "2",
    "3": "3",
    "4": "4",
    "5": "5",
    "6": "6",
    "7": "7",
    "8": "8",
    "9": "9",
    "T": "10",
    "J": "J",
    "Q": "Q",
    "K": "K",
    "A": "A",
}


def card_to_str(card_int: int) -> str:
    """Convert a treys card integer to a display string like 'A spade'."""
    s = Card.int_to_str(card_int)
    rank, suit = s[0], s[1]
    return f"**{RANK_DISPLAY[rank]}**{SUIT_EMOJI[suit]}"


def hand_to_str(cards: list[int]) -> str:
    """Convert a list of treys card integers to a spaced display string."""
    return "  ".join(card_to_str(c) for c in cards)
