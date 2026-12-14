"""Reorder a playlist: choose a new order, then the fewest Spotify moves that produce it."""

from __future__ import annotations

import bisect
import random
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass

from ..models import ChangePlan, Playlist, PlaylistChange, PlaylistItem
from . import new_plan_id

SORTS: dict[str, str] = {
    "artist": "Artist A–Z",
    "album": "Album A–Z",
    "title": "Title A–Z",
    "released_new": "Release date, newest first",
    "released_old": "Release date, oldest first",
    "added_new": "Date added, newest first",
    "added_old": "Date added, oldest first",
    "spread": "Shuffle, spread out",
}


def _artist(item: PlaylistItem) -> str:
    return item.track.artists[0].casefold() if item.track.artists else ""


def _by_value(items: list[PlaylistItem], value: Callable[[PlaylistItem], str], newest_first: bool) -> list[PlaylistItem]:
    """Items with a value sorted by it (ties keep current order), then those without, in current order."""
    have = sorted((i for i in items if value(i)), key=value, reverse=newest_first)
    return have + [i for i in items if not value(i)]


def _spread(items: list[PlaylistItem], rng: random.Random) -> list[PlaylistItem]:
    """Shuffle so the same (first) artist never plays twice in a row, whenever that's possible."""
    queues: dict[str, deque[PlaylistItem]] = {}
    for it in items:
        queues.setdefault(_artist(it), deque()).append(it)
    for q in queues.values():
        rng.shuffle(q)
    counts = Counter({a: len(q) for a, q in queues.items()})
    out: list[PlaylistItem] = []
    prev = None
    remaining = len(items)
    while remaining:
        # An artist holding more than half of what's left must go now, or a back-to-back pair becomes unavoidable.
        forced = next((a for a, c in counts.items() if 2 * c > remaining), None)
        if forced is not None:
            pick = forced
        else:
            candidates = sorted(a for a, c in counts.items() if c > 0 and a != prev) or [prev]
            pick = rng.choices(candidates, weights=[counts[a] for a in candidates])[0]
        out.append(queues[pick].popleft())
        counts[pick] -= 1
        prev = pick
        remaining -= 1
    return out


def sort_items(items: list[PlaylistItem], key: str, rng: random.Random) -> list[PlaylistItem]:
    """The playlist in a new order. Unavailable entries go last, in their current order."""
    if key not in SORTS:
        raise ValueError(f"Unknown sort: {key}")
    available = [i for i in items if i.track.available]
    unavailable = [i for i in items if not i.track.available]
    if key == "artist":
        ordered = sorted(available, key=lambda i: (_artist(i), i.track.album_name.casefold()))
    elif key == "album":
        ordered = sorted(available, key=lambda i: i.track.album_name.casefold())
    elif key == "title":
        ordered = sorted(available, key=lambda i: i.track.name.casefold())
    elif key in ("released_new", "released_old"):
        ordered = _by_value(available, lambda i: i.track.release_date, key == "released_new")
    elif key in ("added_new", "added_old"):
        ordered = _by_value(available, lambda i: i.added_at, key == "added_new")
    else:  # spread
        ordered = _spread(available, rng)
    return ordered + unavailable


@dataclass(frozen=True)
class Move:
    """One Spotify reorder call. insert_before is an index in the playlist as it is before the move."""

    range_start: int
    insert_before: int
    range_length: int = 1


def apply_moves(seq: list, moves: list[Move]) -> list:
    seq = list(seq)
    for m in moves:
        s, ib, n = m.range_start, m.insert_before, m.range_length
        block = seq[s:s + n]
        del seq[s:s + n]
        at = ib if ib <= s else ib - n
        seq[at:at] = block
    return seq


def _longest_increasing(values: list[int]) -> set[int]:
    """Indexes of one longest strictly increasing subsequence (patience sorting, O(n log n))."""
    tails: list[int] = []  # tails[L] = values index ending the best increasing run of length L+1
    tail_values: list[int] = []
    back: list[int | None] = [None] * len(values)
    for i, v in enumerate(values):
        L = bisect.bisect_left(tail_values, v)
        back[i] = tails[L - 1] if L else None
        if L == len(tails):
            tails.append(i)
            tail_values.append(v)
        else:
            tails[L] = i
            tail_values[L] = v
    out = set()
    i = tails[-1] if tails else None
    while i is not None:
        out.add(i)
        i = back[i]
    return out


def plan_moves(current: list[int], target: list[int]) -> list[Move]:
    """The fewest moved songs that turn current into target (both are the same ids, in two orders).

    Songs on a longest run already in target order stay put; every other song moves once, straight to
    just after its target predecessor. Neighbours that belong together travel in a single move.
    """
    rank = {x: i for i, x in enumerate(target)}
    keep = {current[i] for i in _longest_increasing([rank[x] for x in current])}
    seq = list(current)
    moves: list[Move] = []
    n = len(target)
    k = 0
    while k < n:
        x = target[k]
        if x in keep:
            k += 1
            continue
        start = seq.index(x)
        length = 1
        while (k + length < n and target[k + length] not in keep
               and start + length < len(seq) and seq[start + length] == target[k + length]):
            length += 1
        insert_before = 0 if k == 0 else seq.index(target[k - 1]) + 1
        if insert_before not in (start, start + length):
            moves.append(Move(start, insert_before, length))
            seq = apply_moves(seq, [moves[-1]])
        k += length
    return moves


def build_reorder_plan(playlist: Playlist, items: list[PlaylistItem], key: str, rng: random.Random) -> ChangePlan:
    new_order = sort_items(items, key, rng)
    current = [i.position for i in items]
    target = [i.position for i in new_order]
    changes, notes = [], []
    if target == current:
        notes.append(f"“{playlist.name}” is already in this order.")
    else:
        changes.append(PlaylistChange(playlist=playlist, new_order=new_order))
        m = sum(move.range_length for move in plan_moves(current, target))
        notes.append(f"{m} song{'s' if m != 1 else ''} will move. Every song keeps its “date added”.")
    return ChangePlan(
        id=new_plan_id(),
        title=f"Reorder “{playlist.name}”: {SORTS[key]}",
        changes=changes, notes=notes,
        reshuffle=playlist.id if key == "spread" else None,
    )
