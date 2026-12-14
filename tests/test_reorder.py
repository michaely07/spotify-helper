import bisect
import random
from dataclasses import replace

import pytest

from helpers import items, playlist, track
from spotify_helper.features.reorder import Move, apply_moves, build_reorder_plan, plan_moves, sort_items
from spotify_helper.models import Track


def lis_length(cur, tgt):
    """Length of the longest increasing subsequence of target ranks taken in current order."""
    tails = []
    for r in [tgt.index(x) for x in cur]:
        i = bisect.bisect_left(tails, r)
        tails[i:i + 1] = [r]
    return len(tails)


def test_artist_sort_then_album_then_current_order_casefolded():
    a = items(track("x", ("beta",), album_name="B"), track("y", ("Alpha",), album_name="Z"),
              track("z", ("Beta",), album_name="A"), track("w", ("alpha",), album_name="Z"))
    assert [i.position for i in sort_items(a, "artist", random.Random(0))] == [1, 3, 2, 0]


def test_unavailable_last_and_missing_dates_last_both_ways():
    t1 = replace(track("a"), release_date="1999"); t2 = replace(track("b"), release_date="2001-05")
    t3 = track("c")  # no date
    gone = Track(uri="", name="(unavailable track)")
    its = items(t3, gone, t1, t2)
    assert [i.position for i in sort_items(its, "released_new", random.Random(0))] == [3, 2, 0, 1]
    assert [i.position for i in sort_items(its, "released_old", random.Random(0))] == [2, 3, 0, 1]


def test_added_sorts():
    its = items(track("a"), track("b"), track("c"), added=["2024-02", "", "2024-01"])
    assert [i.position for i in sort_items(its, "added_new", random.Random(0))] == [0, 2, 1]
    assert [i.position for i in sort_items(its, "added_old", random.Random(0))] == [2, 0, 1]


def test_spread_avoids_same_artist_back_to_back_when_possible():
    its = items(*[track(str(i), (artist,)) for i, artist in enumerate("AAAABBBCCD")])
    for seed in range(200):
        out = sort_items(its, "spread", random.Random(seed))
        assert sorted(i.position for i in out) == list(range(10))
        assert all(x.track.artists[0] != y.track.artists[0] for x, y in zip(out, out[1:]))


def test_spread_when_unavoidable_keeps_everything():
    its = items(*[track(str(i), (a,)) for i, a in enumerate("AAAAAB")])
    assert sorted(i.position for i in sort_items(its, "spread", random.Random(1))) == list(range(6))


def test_spread_is_seeded():
    its = items(*[track(str(i), (a,)) for i, a in enumerate("ABCABCABC")])
    assert sort_items(its, "spread", random.Random(5)) == sort_items(its, "spread", random.Random(5))


def test_apply_moves_spotify_semantics():
    assert apply_moves(list("abcdefghij"), [Move(0, 10)]) == list("bcdefghija")
    assert apply_moves(list("abcdefghij"), [Move(9, 0)]) == list("jabcdefghi")
    assert apply_moves(list("abcde"), [Move(1, 4, 2)]) == list("adbce")


def test_plan_moves_reaches_target_with_fewest_moves():
    rng = random.Random(0)
    for n in range(0, 30):
        for _ in range(20):
            cur = list(range(n)); tgt = cur[:]; rng.shuffle(tgt)
            moves = plan_moves(cur, tgt)
            assert apply_moves(cur, moves) == tgt
            assert sum(m.range_length for m in moves) == n - lis_length(cur, tgt)


def test_plan_moves_groups_neighbours_and_skips_noop():
    assert plan_moves([0, 1, 2, 3, 4], [3, 4, 0, 1, 2]) in ([Move(3, 0, 2)], [Move(0, 5, 3)])
    assert plan_moves([0, 1, 2], [0, 1, 2]) == []


def test_build_plan_already_in_order():
    pl = playlist("p", "Mix")
    plan = build_reorder_plan(pl, items(track("a", ("A",)), track("b", ("B",))), "artist", random.Random(0))
    assert plan.changes == [] and any("already in this order" in n for n in plan.notes)


def test_build_plan_has_new_order_and_move_note():
    pl = playlist("p", "Mix")
    its = items(track("b", ("B",)), track("a", ("A",)))
    plan = build_reorder_plan(pl, its, "artist", random.Random(0))
    assert [i.position for i in plan.changes[0].new_order] == [1, 0]
    assert plan.title == "Reorder “Mix”: Artist A–Z" and plan.reshuffle is None
    assert any("1 song will move" in n and "date added" in n for n in plan.notes)
    assert build_reorder_plan(pl, its, "spread", random.Random(0)).reshuffle == "p"


def test_unknown_sort_rejected():
    with pytest.raises(ValueError):
        sort_items([], "nope", random.Random(0))


def test_album_sort_casefolded_and_stable():
    a = items(track("x", album_name="beta"), track("y", album_name="Alpha"), track("z", album_name="Beta"))
    assert [i.position for i in sort_items(a, "album", random.Random(0))] == [1, 0, 2]


def test_title_sort_casefolded_and_stable():
    a = items(track("beta"), track("Alpha"), track("Beta"))
    assert [i.position for i in sort_items(a, "title", random.Random(0))] == [1, 0, 2]
