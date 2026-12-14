import pytest

from fake_spotify import FakeSpotifyClient
from helpers import playlist, track
from spotify_helper.apply import ReorderInterrupted, StalePlanError, apply_plan, plan_removal
from spotify_helper.backup import BackupStore
from spotify_helper.models import ChangePlan, NewPlaylist, PlaylistChange


@pytest.fixture
def backups(tmp_path):
    return BackupStore(tmp_path / "test.db")


def test_plan_removal_distinct_uris_needs_no_reinserts():
    fake = FakeSpotifyClient()
    a, b, c = track("A"), track("B"), track("C")
    pl = fake.put(playlist(), [a, b, c])
    delete, reinserts = plan_removal(fake.get_playlist_items(pl.id), {1})
    assert delete == [b.uri]
    assert reinserts == []


def test_plan_removal_exact_duplicate_reinserts_kept_copy():
    a, b, c = track("A"), track("B"), track("C")
    fake = FakeSpotifyClient()
    pl = fake.put(playlist(), [a, b, a, c, a])
    # keep the copy at position 2, drop positions 0 and 4
    delete, reinserts = plan_removal(fake.get_playlist_items(pl.id), {0, 4})
    assert delete == [a.uri]
    assert reinserts == [(1, [a.uri])]  # final list: b, a, c


def test_plan_removal_groups_consecutive_reinserts():
    a, b, x = track("A"), track("B"), track("X")
    fake = FakeSpotifyClient()
    pl = fake.put(playlist(), [x, a, b, a, b])
    delete, reinserts = plan_removal(fake.get_playlist_items(pl.id), {3, 4})
    assert sorted(delete) == sorted([a.uri, b.uri])
    assert reinserts == [(1, [a.uri, b.uri])]


def test_plan_removal_refuses_local_files():
    fake = FakeSpotifyClient()
    pl = fake.put(playlist(), [track("L", uri="spotify:local:x", is_local=True)])
    with pytest.raises(ValueError):
        plan_removal(fake.get_playlist_items(pl.id), {0})


def _change(fake, pid, remove_positions=(), add=()):
    pl = fake.get_playlist(pid)
    its = fake.get_playlist_items(pid)
    return PlaylistChange(playlist=pl, remove=[i for i in its if i.position in remove_positions], add=list(add))


def test_apply_removes_one_copy_and_preserves_order(backups):
    a, b, c = track("A"), track("B"), track("C")
    fake = FakeSpotifyClient()
    pl = fake.put(playlist(), [a, b, a, c, a])
    plan = ChangePlan(id="x", title="dedupe", changes=[_change(fake, pl.id, {0, 4})])

    apply_plan(plan, fake, backups)

    assert fake.uris(pl.id) == [b.uri, a.uri, c.uri]


def test_apply_backs_up_every_playlist_before_any_write(backups):
    fake = FakeSpotifyClient()
    p1 = fake.put(playlist("p1"), [track("A"), track("B")])
    p2 = fake.put(playlist("p2"), [track("C")])
    new = track("N")
    plan = ChangePlan(id="x", title="move", changes=[_change(fake, p1.id, {0}), _change(fake, p2.id, add=[new])])

    result = apply_plan(plan, fake, backups)

    first_write = next(i for i, c in enumerate(fake.calls) if c[0] in {"remove_uris", "add_uris", "replace_uris"})
    reads_before = {c[1] for c in fake.calls[:first_write] if c[0] == "get_playlist_items"}
    assert reads_before == {"p1", "p2"}
    assert len(result.backup_ids) == 2
    saved = {backups.get(bid)[0].playlist_id for bid in result.backup_ids}
    assert saved == {"p1", "p2"}
    assert fake.uris("p2")[-1] == new.uri


def test_apply_refuses_stale_plan_without_writing(backups):
    fake = FakeSpotifyClient()
    pl = fake.put(playlist(), [track("A"), track("B")])
    plan = ChangePlan(id="x", title="dedupe", changes=[_change(fake, pl.id, {0})])
    fake.add_uris(pl.id, [track("Z").uri])  # someone edits the playlist in Spotify meanwhile
    fake.calls.clear()

    with pytest.raises(StalePlanError):
        apply_plan(plan, fake, backups)
    assert not any(c[0] in {"remove_uris", "add_uris", "replace_uris"} for c in fake.calls)
    assert backups.list() == []


def test_restore_round_trip(backups):
    a, b, c = track("A"), track("B"), track("C")
    fake = FakeSpotifyClient()
    pl = fake.put(playlist(), [a, b, c])
    apply_plan(ChangePlan(id="1", title="remove b", changes=[_change(fake, pl.id, {1})]), fake, backups)
    assert fake.uris(pl.id) == [a.uri, c.uri]

    backup_id = backups.list()[0].id
    meta, saved_items = backups.get(backup_id)
    restore = ChangePlan(id="2", title="restore", changes=[
        PlaylistChange(playlist=fake.get_playlist(pl.id), replace_with=[i.track for i in saved_items])])
    result = apply_plan(restore, fake, backups)

    assert fake.uris(pl.id) == [a.uri, b.uri, c.uri]
    assert len(result.backup_ids) == 1  # restoring is itself undoable
    assert len(backups.list()) == 2


def test_apply_creates_several_playlists(backups):
    fake = FakeSpotifyClient()
    a, b = [track("A")], [track("B"), track("C")]
    plan = ChangePlan(id="x", title="split", creates=[NewPlaylist(name="One", description="", tracks=a),
                                                      NewPlaylist(name="Two", description="", tracks=b)])
    result = apply_plan(plan, fake, backups)
    assert [p.name for p in result.created] == ["One", "Two"]
    assert [fake.uris(p.id) for p in result.created] == [[t.uri for t in a], [t.uri for t in b]]


def test_apply_reorder_moves_and_keeps_dates(backups):
    fake = FakeSpotifyClient(); a, b, c = track("a"), track("b"), track("c")
    pl = fake.put(playlist("p"), [a, b, c]); before = fake.get_playlist_items("p")
    new_order = [before[2], before[0], before[1]]
    seen = []
    result = apply_plan(ChangePlan(id="x", title="t", changes=[PlaylistChange(pl, new_order=new_order)]),
                        fake, backups, progress=lambda d, t: seen.append((d, t)))
    assert fake.uris("p") == [c.uri, a.uri, b.uri]
    assert [i.added_at for i in fake.get_playlist_items("p")] == [before[2].added_at, before[0].added_at, before[1].added_at]
    assert not any(call[0] in ("replace_uris", "remove_uris", "add_uris") for call in fake.calls)
    assert seen[-1] == (1, 1) and result.backup_ids and "reordered" in result.messages[0]


def test_apply_reorder_with_duplicate_uris_keeps_both_dates(backups):
    fake = FakeSpotifyClient(); a, b = track("a"), track("b")
    pl = fake.put(playlist("p"), [a, b, a]); before = fake.get_playlist_items("p")
    apply_plan(ChangePlan(id="x", title="t", changes=[PlaylistChange(pl, new_order=[before[1], before[2], before[0]])]),
               fake, backups)
    assert [(i.track.uri, i.added_at) for i in fake.get_playlist_items("p")] == \
        [(b.uri, before[1].added_at), (a.uri, before[2].added_at), (a.uri, before[0].added_at)]


def test_apply_reorder_passes_latest_snapshot(backups):
    fake = FakeSpotifyClient(); ts = [track(str(i)) for i in range(4)]
    pl = fake.put(playlist("p"), ts); before = fake.get_playlist_items("p")
    apply_plan(ChangePlan(id="x", title="t", changes=[PlaylistChange(pl, new_order=before[::-1])]), fake, backups)
    snaps = [c[5] for c in fake.calls if c[0] == "reorder_items"]
    assert snaps[0] == pl.snapshot_id and len(set(snaps)) == len(snaps)


def test_apply_reorder_interrupted_reports_progress(backups):
    fake = FakeSpotifyClient(); ts = [track(str(i)) for i in range(4)]
    pl = fake.put(playlist("p"), ts); before = fake.get_playlist_items("p")
    fake.fail_reorder_after = 1
    with pytest.raises(ReorderInterrupted, match="Stopped after 1 of 3 moves"):
        apply_plan(ChangePlan(id="x", title="t", changes=[PlaylistChange(pl, new_order=before[::-1])]), fake, backups)
    assert sum(1 for c in fake.calls if c[0] == "reorder_items") == 2   # one success, one failure, then stop
    assert len(backups.list()) == 1 and sorted(fake.uris("p")) == sorted(t.uri for t in ts)


def test_apply_reorder_reports_mismatch_after_moves(backups):
    class Racy(FakeSpotifyClient):
        def reorder_items(self, pid, *args, **kw):
            snap = super().reorder_items(pid, *args, **kw)
            if self._reorders_done == 2:  # last move: someone adds a track meanwhile
                self.add_uris(pid, ["spotify:track:extra"])
                snap = self.meta[pid].snapshot_id
            return snap

    fake = Racy(); ts = [track(str(i)) for i in range(4)]
    pl = fake.put(playlist("p"), ts); before = fake.get_playlist_items("p")
    result = apply_plan(ChangePlan(id="x", title="t", changes=[PlaylistChange(pl, new_order=before[::-1])]), fake, backups)
    assert any("didn't come out exactly as previewed" in m for m in result.messages)
    assert not any(": reordered (" in m for m in result.messages)
