"""Canvas user ids.

Canvas gives a user's id in two forms: local (56789) and global, the shard
id followed by the local id padded to 13 digits (123450000000056789).
"""

from __future__ import annotations

_SHARD_FACTOR = 10**13


def same_canvas_user(a_id: str | None, b_id: str | None) -> bool:
    """Whether two Canvas user ids name the same person. Either may be in
    either form; an id missing on either side is never a match."""
    a, b = str(a_id or "").strip(), str(b_id or "").strip()
    if not a or not b:
        return False
    if not (a.isdigit() and b.isdigit()):
        return a == b
    x, y = int(a), int(b)
    if (x >= _SHARD_FACTOR) == (y >= _SHARD_FACTOR):
        return x == y
    return x % _SHARD_FACTOR == y % _SHARD_FACTOR
