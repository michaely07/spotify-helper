"""Executes a reviewed ChangePlan against Spotify: verify nothing changed, back up, then write."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Protocol

from .backup import BackupStore
from .features.reorder import plan_moves
from .models import ChangePlan, Playlist, PlaylistItem


class PlaylistWriter(Protocol):
    def get_playlist(self, pid: str) -> Playlist: ...
    def get_playlist_items(self, pid: str) -> list[PlaylistItem]: ...
    def remove_uris(self, pid: str, uris: list[str]) -> None: ...
    def add_uris(self, pid: str, uris: list[str], position: int | None = None) -> None: ...
    def replace_uris(self, pid: str, uris: list[str]) -> None: ...
    def reorder_items(self, pid: str, range_start: int, insert_before: int, range_length: int = 1,
                      snapshot_id: str | None = None) -> str: ...
    def create_playlist(self, name: str, description: str = "") -> Playlist: ...


class StalePlanError(Exception):
    """The playlist changed in Spotify after the plan was previewed."""


class ReorderInterrupted(Exception):
    def __init__(self, done: int, total: int, cause: Exception):
        super().__init__(f"Stopped after {done} of {total} moves: {cause}. Nothing was removed; "
                         "the playlist is partly sorted. Run Reorder again to finish.")


@dataclass
class ApplyResult:
    backup_ids: list[int] = field(default_factory=list)
    updated: list[tuple[Playlist, Playlist]] = field(default_factory=list)  # (as previewed, as now)
    created: list[Playlist] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)


def plan_removal(items: list[PlaylistItem], remove_positions: set[int]) -> tuple[list[str], list[tuple[int, list[str]]]]:
    """Translate "remove these positions" into API calls.

    Spotify's remove endpoint deletes every occurrence of a URI, so to drop only some copies we
    remove the URI entirely and re-insert the copies we keep. Returns (uris_to_delete, reinserts)
    where reinserts are (position, uris) runs to apply in order, positions in the final playlist.
    """
    ordered = sorted(items, key=lambda i: i.position)
    doomed = [i for i in ordered if i.position in remove_positions]
    if any(i.track.is_local for i in doomed):
        raise ValueError("Spotify's API cannot remove local files")
    delete = list(dict.fromkeys(i.track.uri for i in doomed if i.track.available))
    deleted = set(delete)

    reinserts: list[tuple[int, list[str]]] = []
    final = [i for i in ordered if i.position not in remove_positions]
    for idx, it in enumerate(final):
        if it.track.uri not in deleted:
            continue
        # Inserting in ascending final position works because every earlier final entry is already present.
        if reinserts and reinserts[-1][0] + len(reinserts[-1][1]) == idx:
            reinserts[-1][1].append(it.track.uri)
        else:
            reinserts.append((idx, [it.track.uri]))
    return delete, reinserts


def apply_plan(plan: ChangePlan, client: PlaylistWriter, backups: BackupStore,
               progress: Callable[[int, int], None] | None = None) -> ApplyResult:
    result = ApplyResult()

    # Phase 1: verify every playlist is unchanged and back it up. No writes until all pass.
    current_items: dict[str, list[PlaylistItem]] = {}
    for change in plan.changes:
        live = client.get_playlist(change.playlist.id)
        if live.snapshot_id != change.playlist.snapshot_id:
            raise StalePlanError(f"“{live.name}” changed in Spotify since this preview. Re-scan and try again.")
        current_items[live.id] = client.get_playlist_items(live.id)
    for change in plan.changes:
        result.backup_ids.append(backups.snapshot(change.playlist, current_items[change.playlist.id], plan.title))

    # Phase 2: write.
    for change in plan.changes:
        pid = change.playlist.id
        move_count = None
        if change.new_order is not None:
            moves = plan_moves([i.position for i in current_items[pid]], [i.position for i in change.new_order])
            move_count = len(moves)
            snap = change.playlist.snapshot_id
            for done, m in enumerate(moves):
                try:
                    snap = client.reorder_items(pid, m.range_start, m.insert_before, m.range_length, snap)
                except Exception as exc:
                    raise ReorderInterrupted(done, len(moves), exc) from exc
                if progress:
                    progress(done + 1, len(moves))
        elif change.replace_with is not None:
            uris = [t.uri for t in change.replace_with if t.available and not t.is_local]
            skipped = len(change.replace_with) - len(uris)
            client.replace_uris(pid, uris)
            if skipped:
                result.messages.append(f"{skipped} local/unavailable track(s) could not be restored to "
                                       f"“{change.playlist.name}”.")
        else:
            delete, reinserts = plan_removal(current_items[pid], {i.position for i in change.remove})
            if delete:
                client.remove_uris(pid, delete)
            for position, uris in reinserts:
                client.add_uris(pid, uris, position=position)
        if change.add:
            client.add_uris(pid, [t.uri for t in change.add if t.available and not t.is_local])
        if change.new_order is not None and [i.track.uri for i in client.get_playlist_items(pid)] != \
                [i.track.uri for i in change.new_order]:
            result.messages.append(f"“{change.playlist.name}”: the order didn't come out exactly as previewed (the "
                                   "playlist may have been edited in Spotify while it was being reordered). "
                                   "Run Reorder again to finish.")
        else:
            result.messages.append(_summary(change, move_count))
        result.updated.append((change.playlist, client.get_playlist(pid)))

    for new in plan.creates:
        created = client.create_playlist(new.name, new.description)
        uris = [t.uri for t in new.tracks if t.available and not t.is_local]
        if uris:
            client.add_uris(created.id, uris)
        result.created.append(client.get_playlist(created.id))
        result.messages.append(f"Created “{created.name}” with {len(uris)} tracks.")
    return result


def _summary(change, move_count: int | None = None) -> str:
    name = change.playlist.name
    if move_count is not None:
        return f"“{name}”: reordered ({move_count} move{'s' if move_count != 1 else ''})."
    if change.replace_with is not None:
        return f"Restored “{name}” to {len(change.replace_with)} tracks."
    parts = []
    if change.remove:
        parts.append(f"removed {len(change.remove)}")
    if change.add:
        parts.append(f"added {len(change.add)}")
    return f"“{name}”: {', '.join(parts) or 'no changes'}."
