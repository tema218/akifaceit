"""Helpers for Standoff in-game IDs.

Game IDs are identifiers, not numbers: they may contain letters as well as
numbers. Spaces and Telegram/HTML control characters are intentionally rejected.
"""


def is_valid_game_id(value: str) -> bool:
    """Return True for 3-32 character IDs made of letters, digits, '-', '_' or '.'."""
    if not isinstance(value, str):
        return False
    value = value.strip()
    if not 3 <= len(value) <= 32:
        return False
    if not value[0].isalnum() or not value[-1].isalnum():
        return False
    return all(ch.isalnum() or ch in "-_." for ch in value)
