# Export & Reorder Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the user download playlists as CSV (one or all), and sort a playlist's real order by a chosen key while keeping every song's "date added".

**Architecture:** Export is a read-only module (`export.py`) plus two download routes. Reorder is pure logic in `features/reorder.py` (sorts, spread shuffle, fewest-moves planner) that produces a normal `ChangePlan` whose `PlaylistChange.new_order` is applied by `apply.py` through Spotify's reorder call, in a background job with progress, after the existing snapshot check and backup.

**Tech Stack:** Python 3.11, FastAPI + Jinja2, httpx, SQLite, pytest (existing).

**Spec:** `docs/superpowers/specs/2026-12-14-export-and-reorder-design.md`

## Global Constraints

- Reorder must never reset "date added": only `PUT /playlists/{id}/items` with `range_start`, `insert_before`, `range_length`, `snapshot_id` (verified 2026-12-14: path is `/items`; `insert_before` is an index in the playlist *before* the move; response `{"snapshot_id": ...}`; reorder and replace are mutually exclusive in one request). Never the replace call.
- Every reorder goes preview → confirm → snapshot unchanged check → backup → writes (existing `apply_plan` phase 1).
- All Spotify calls stay in `spotify_client.py`.
- Text sorts compare `str.casefold()`; all sorts are stable (ties keep current relative order).
- Unavailable tracks (`not track.available`) go to the end of every sort, in their current relative order. Local files sort like other tracks.
- Missing release date / missing date added sort last in both directions.
- CSV: UTF-8 with BOM; columns exactly `position, title, artists, album, release_date, duration, added_at, isrc, spotify_url`.
- Export is read-only (no preview, no backup). Followed (non-editable) playlists are not exported.
- Run tests with `.venv\Scripts\python -m pytest`.

## Review Focus

- A playlist containing the same song twice: reorder must move entries by position, not by URI, and both copies must survive with their own dates. (Task 4 test `test_apply_reorder_with_duplicate_uris_keeps_both_dates`.)
- A move fails partway (network, rate-limit exhaustion): the job stops at once, reports "Stopped after N of M moves", makes no further calls, and the backup exists. (Task 4 test `test_apply_reorder_interrupted_reports_progress`.)
- Playlist names Windows can't use as filenames, or non-ASCII names (`AC/DC: Live?`, emoji, `CON`-style trailing dots): the download still works and the filename is sane. (Task 2 tests `test_export_filename_*`, `test_export_route_non_ascii_name`.)
- The playlist is edited in Spotify between preview and Apply: no moves are made and the user sees the existing "changed since this preview" message. (Task 5 test `test_reorder_stale_preview_makes_no_moves`.)
- Cached playlists from before this change have no `release_date`: release-date sorts must not silently treat everything as "missing". (Task 1 test `test_cache_drops_entries_from_older_version`.)

---

### Task 1: Release date on tracks, and invalidate old cached playlists

**Files:**
- Modify: `src/spotify_helper/models.py` (`Track`)
- Modify: `src/spotify_helper/spotify_client.py` (`parse_track`)
- Modify: `src/spotify_helper/cache.py` (`Cache.__init__`)
- Test: `tests/test_spotify_client.py`, `tests/test_cache.py` (create)

**Interfaces:**
- Produces: `Track.release_date: str = ""` (raw Spotify `album.release_date`: `"1981"`, `"1981-12"` or `"1981-12-03"`); `Cache.SCHEMA_VERSION = 2`.

- [ ] **Step 0: Set up the environment** (this checkout has no venv): `python -m venv .venv` then `.venv\Scripts\python -m pip install -e ".[dev]"`. Run `.venv\Scripts\python -m pytest -q`; expected: all existing tests pass.

- [ ] **Step 1: Write failing tests**

```python
# tests/test_spotify_client.py
def test_parse_track_reads_release_date():
    raw = {**RAW_TRACK, "album": {**RAW_TRACK["album"], "release_date": "1981-12"}}
    assert spotify_client.parse_track(raw).release_date == "1981-12"
    assert spotify_client.parse_track(RAW_TRACK).release_date == ""

# tests/test_cache.py
def test_track_from_old_dict_has_empty_release_date():
    d = track("Song").to_dict(); d.pop("release_date")
    assert Track.from_dict(d).release_date == ""

def test_cache_drops_entries_from_older_version(tmp_path):
    db = tmp_path / "c.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE playlist_items (playlist_id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL, items_json TEXT NOT NULL)")
    conn.execute("INSERT INTO playlist_items VALUES ('p', 's', '[]')"); conn.commit(); conn.close()
    assert Cache(db).get_items("p", "s") is None          # pre-version cache discarded
    c = Cache(db); c.put_items("p", "s", []); assert Cache(db).get_items("p", "s") == []  # current version kept
```

- [ ] **Step 2: Run** `.venv\Scripts\python -m pytest tests/test_spotify_client.py tests/test_cache.py -q` — expected FAIL (no `release_date`).

- [ ] **Step 3: Implement.** Add `release_date: str = ""` to `Track` (after `image_url`). In `parse_track` set `release_date=album.get("release_date") or ""`. In `Cache.__init__`, after creating tables: read `PRAGMA user_version`; if `< SCHEMA_VERSION` then `DELETE FROM playlist_items` and `PRAGMA user_version = 2`, commit. (Liked-songs cache and Last.fm tags are kept; backups are untouched and still load via the default.)

- [ ] **Step 4: Run** full suite — expected PASS.

- [ ] **Step 5: Commit** `feat: read album release dates and refresh older cached playlists`

---

### Task 2: CSV export (one playlist, or all as a zip)

**Files:**
- Create: `src/spotify_helper/export.py`
- Modify: `src/spotify_helper/app.py` (two routes), `src/spotify_helper/templates/index.html`, `README.md` (feature table row)
- Test: `tests/test_export.py` (create), `tests/test_app.py`

**Interfaces:**
- Consumes: `Track.release_date` (Task 1).
- Produces:
  - `CSV_COLUMNS: tuple[str, ...]`
  - `playlist_csv(items: list[PlaylistItem]) -> bytes`
  - `export_filename(name: str, today: date, ext: str = "csv") -> str`
  - `zip_csvs(files: list[tuple[str, bytes]]) -> bytes`
  - Routes `GET /playlists/{pid}/export` (CSV download) and `GET /export-all` (zip download).

- [ ] **Step 1: Write failing tests** (`tests/test_export.py`)

```python
def test_playlist_csv_rows():
    t = Track(uri="spotify:track:abc", name="Song", artists=("A", "B"), album_name="LP",
              release_date="1981-12", isrc="US1", duration_ms=185_000)
    local = Track(uri="spotify:local:x", name="Demo", artists=("Me",), is_local=True)
    gone = Track(uri="", name="(unavailable track)")
    data = playlist_csv(items(t, local, gone))
    assert data.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
    assert rows[0] == ["position", "title", "artists", "album", "release_date", "duration", "added_at", "isrc", "spotify_url"]
    assert rows[1] == ["1", "Song", "A, B", "LP", "1981-12", "3:05", "2024-01-01T00:00:00Z", "US1",
                       "https://open.spotify.com/track/abc"]
    assert rows[2][8] == "" and rows[3][1] == "(unavailable track)" and len(rows) == 4

def test_episode_url():
    ep = Track(uri="spotify:episode:e1", name="Ep")
    assert list(csv.reader(io.StringIO(playlist_csv(items(ep)).decode("utf-8-sig"))))[1][8] == \
        "https://open.spotify.com/episode/e1"

def test_export_filename_strips_forbidden_characters():
    assert export_filename('AC/DC: Live?', date(2026, 12, 14)) == "ACDC Live 2026-12-14.csv"

def test_export_filename_keeps_unicode_and_falls_back():
    assert export_filename("Café 🎧", date(2026, 12, 14)) == "Café 🎧 2026-12-14.csv"
    assert export_filename(' ?.. ', date(2026, 12, 14)) == "playlist 2026-12-14.csv"

def test_zip_csvs_dedupes_names():
    z = zipfile.ZipFile(io.BytesIO(zip_csvs([("Mix.csv", b"a"), ("Mix.csv", b"b")])))
    assert z.namelist() == ["Mix.csv", "Mix (2).csv"] and z.read("Mix (2).csv") == b"b"
```

App tests (`tests/test_app.py`):

```python
def test_export_route_downloads_csv(env):
    fake, http = env
    fake.put(playlist("p", "Mix"), [track("Song")])
    r = http.get("/playlists/p/export")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"] and "Song" in r.content.decode("utf-8-sig")

def test_export_route_non_ascii_name(env):
    fake, http = env
    fake.put(playlist("p", "Café/Mix"), [])
    r = http.get("/playlists/p/export")
    assert r.status_code == 200 and "filename*=UTF-8''Caf%C3%A9Mix" in r.headers["content-disposition"]

def test_export_refuses_followed_playlist(env):
    fake, http = env
    fake.put(playlist("t", "Theirs", owner="someone"), [])
    assert http.get("/playlists/t/export").status_code == 400

def test_export_all_zips_editable_only(env):
    fake, http = env
    fake.put(playlist("a", "A"), [track()]); fake.put(playlist("b", "B"), [])
    fake.put(playlist("t", "Theirs", owner="someone"), [])
    r = http.get("/export-all")
    names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert r.headers["content-type"] == "application/zip" and len(names) == 2 and not any("Theirs" in n for n in names)

def test_home_has_export_links(env):
    fake, http = env
    fake.put(playlist("p", "Mix"), [])
    page = http.get("/").text
    assert 'href="/playlists/p/export"' in page and 'href="/export-all"' in page
```

- [ ] **Step 2: Run** `.venv\Scripts\python -m pytest tests/test_export.py tests/test_app.py -q` — expected FAIL (module/routes missing).

- [ ] **Step 3: Implement `export.py`.** Use `csv.writer` on a `StringIO`, encode `"utf-8-sig"`. `duration` = `m:ss` (empty when `duration_ms` is 0). `spotify_url`: for non-local available URIs `spotify:<type>:<id>` → `https://open.spotify.com/<type>/<id>`, else `""`. `artists` = `track.artist_line`. `position` is 1-based `item.position + 1`. `export_filename`: remove `<>:"/\|?*` and control chars, collapse whitespace, strip spaces and dots from both ends, fall back to `"playlist"`, then `f"{clean} {today.isoformat()}.{ext}"`. `zip_csvs`: `ZIP_DEFLATED`; a repeated name `X.csv` becomes `X (2).csv`, `X (3).csv`, ….

- [ ] **Step 4: Implement routes** in `app.py`. Both use `by_id` / `editable_playlists()`; a non-editable `pid` raises `UserFacingError("You can only export playlists you own or collaborate on.")`. Return `Response(content, media_type=..., headers={"Content-Disposition": ...})` where the header is `attachment; filename="<ASCII fallback>"; filename*=UTF-8''<urllib.parse.quote(name)>` (ASCII fallback: non-ASCII chars dropped). Zip name: `export_filename("Spotify playlists", today, "zip")`. Media types `text/csv; charset=utf-8` and `application/zip`.

- [ ] **Step 5: Index page.** In each editable card's `.links` add `<a href="/playlists/{{ p.id }}/export" download>Export CSV</a>` (no `data-modal`). In the header next to Log out add `<a class="btn secondary" href="/export-all" download>Export all</a>`. README feature table: add an **Export** row ("Downloads a playlist, or all of them as a zip, as a CSV file you can open in Excel or Google Sheets.").

- [ ] **Step 6: Run** full suite — expected PASS.

- [ ] **Step 7: Commit** `feat: export playlists to CSV`

---

### Task 3: Reorder logic (sorts, spread shuffle, fewest moves, plan)

**Files:**
- Create: `src/spotify_helper/features/reorder.py`
- Modify: `src/spotify_helper/models.py` (`PlaylistChange.new_order`, `ChangePlan.reshuffle`)
- Test: `tests/test_reorder.py` (create)

**Interfaces:**
- Consumes: `Track.release_date` (Task 1).
- Produces:
  - `PlaylistChange.new_order: list[PlaylistItem] | None = None` — the full playlist in its new order (items keep their *original* `position`).
  - `ChangePlan.reshuffle: str | None = None` — playlist id when the plan came from the spread shuffle (preview shows Reshuffle).
  - `SORTS: dict[str, str]` — key → label, in menu order: `artist` "Artist A–Z", `album` "Album A–Z", `title` "Title A–Z", `released_new` "Release date, newest first", `released_old` "Release date, oldest first", `added_new` "Date added, newest first", `added_old` "Date added, oldest first", `spread` "Shuffle, spread out".
  - `sort_items(items: list[PlaylistItem], key: str, rng: random.Random) -> list[PlaylistItem]` (raises `ValueError` for an unknown key)
  - `@dataclass(frozen=True) class Move: range_start: int; insert_before: int; range_length: int = 1`
  - `plan_moves(current: list[int], target: list[int]) -> list[Move]` — both are the same ids (original positions) in current and desired order.
  - `apply_moves(seq: list, moves: list[Move]) -> list` — applies moves with Spotify's semantics (used by tests and the fake client).
  - `build_reorder_plan(playlist: Playlist, items: list[PlaylistItem], key: str, rng: random.Random) -> ChangePlan`

- [ ] **Step 1: Write failing tests** (`tests/test_reorder.py`)

```python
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
            assert sum(m.range_length for m in moves) == n - lis_length(cur, tgt)  # helper in the test file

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
```

`lis_length(cur, tgt)` in the test file: length of the longest increasing subsequence of `[tgt.index(x) for x in cur]`.

- [ ] **Step 2: Run** `.venv\Scripts\python -m pytest tests/test_reorder.py -q` — expected FAIL (module missing).

- [ ] **Step 3: Implement sorts.** Split items into available (sorted) and unavailable (appended in current order). Keys use Python's stable `sorted` on the input order (which is current order):
  - `artist`: `(artists[0].casefold() if artists else "", album_name.casefold())`; `album`: `album_name.casefold()`; `title`: `name.casefold()`.
  - `released_*` / `added_*`: sort the items that have a value by that string (reverse for `_new` — use `sorted(..., reverse=True)` on a key that is only the string, which keeps stability for equal keys), then append those with an empty value in current order.

- [ ] **Step 4: Implement spread shuffle** (`spread`):

```text
group available items by artists[0].casefold() (or "" if none); rng.shuffle each group's queue
prev = None; remaining = total
loop while remaining:
    forced = an artist with 2 * count > remaining   # it must go now or a back-to-back pair becomes unavoidable
                                                     # (at most one can exist; in a feasible state it is never prev)
    if forced: pick = forced
    else: candidates = artists with count > 0 and != prev (fall back to prev if none);
          pick = rng.choices(sorted(candidates), weights=[count of each])[0]
    take next item from pick's queue; prev = pick; remaining -= 1
append unavailable items at the end
```

  (Sort `candidates` before `rng.choices` so the result depends only on the seed.)

- [ ] **Step 5: Implement `apply_moves` and `plan_moves`.**

`apply_moves`: for each move, `block = seq[s:s+l]`; delete it; insert at `ib if ib <= s else ib - l`.

`plan_moves` algorithm:

```text
rank = {id: i for i, id in enumerate(target)}
keep = ids on a longest increasing subsequence of [rank[id] for id in current]   # O(n log n) patience sort with back-pointers
seq = list(current); moves = []
k = 0
while k < n:
    x = target[k]
    if x in keep: k += 1; continue
    run = [x]; then extend run with target[k+1], target[k+2], … while that id is not in keep
        AND sits immediately after the previous run member in seq
    start = seq.index(x)
    insert_before = 0 if k == 0 else seq.index(target[k-1]) + 1
    if insert_before not in (start, start + len(run)):      # skip no-ops
        moves.append(Move(start, insert_before, len(run))); seq = apply_moves(seq, [moves[-1]])
    k += len(run)
```

Invariant (why it's correct): before handling `target[k]`, the kept ids plus already-placed ids sit in `seq` in target order, so inserting directly after `target[k-1]` keeps it.

- [ ] **Step 6: Implement `build_reorder_plan`.** `new_order = sort_items(items, key, rng)`. If `[i.position for i in new_order] == [i.position for i in items]`: no change, note `"“{name}” is already in this order."`. Otherwise one `PlaylistChange(playlist, new_order=new_order)` and the note `f"{m} song{'s' if m != 1 else ''} will move. Every song keeps its “date added”."` where `m = sum(move.range_length for move in plan_moves(...))`. Title `f"Reorder “{playlist.name}”: {SORTS[key]}"`. `reshuffle = playlist.id if key == "spread" else None`.

- [ ] **Step 7: Run** full suite — expected PASS.

- [ ] **Step 8: Commit** `feat: reorder sorting, spread shuffle and fewest-moves planner`

---

### Task 4: Apply reorders through Spotify's move call

**Files:**
- Modify: `src/spotify_helper/spotify_client.py` (`reorder_items`)
- Modify: `src/spotify_helper/apply.py` (protocol, `apply_plan(..., progress=None)`, reorder branch, `ReorderInterrupted`, `_summary`)
- Modify: `tests/fake_spotify.py` (per-entry `added_at`, `reorder_items`, failure injection)
- Test: `tests/test_spotify_client.py`, `tests/test_apply.py`

**Interfaces:**
- Consumes: `Move`, `plan_moves`, `apply_moves`, `PlaylistChange.new_order` (Task 3).
- Produces:
  - `SpotifyClient.reorder_items(pid: str, range_start: int, insert_before: int, range_length: int = 1, snapshot_id: str | None = None) -> str` (returns the new snapshot id).
  - `apply_plan(plan, client, backups, progress: Callable[[int, int], None] | None = None) -> ApplyResult`
  - `class ReorderInterrupted(Exception)` with message `f"Stopped after {done} of {total} moves: {cause}. Nothing was removed; the playlist is partly sorted. Run Reorder again to finish."`
  - Fake: `FakeSpotifyClient.added: dict[str, list[str]]`, `fail_reorder_after: int | None`.

- [ ] **Step 1: Update the fake first** (it's test infrastructure). Keep a parallel `self.added[pid]` list: `put` fills `f"2024-01-01T00:00:{i:02d}Z"` (same values as today); `add_uris` inserts `"2026-01-01T00:00:00Z"` for new entries at the same index; `remove_uris` drops the matching entries; `replace_uris` sets all to `"2026-01-01T00:00:00Z"`. `get_playlist_items` returns `self.added[pid][i]`. Add `reorder_items` that records `("reorder_items", pid, range_start, insert_before, range_length, snapshot_id)`, raises `SpotifyError(502, "boom")` when `fail_reorder_after` reorders have already succeeded, applies `apply_moves` to both `tracks[pid]` and `added[pid]`, then `_touch` and returns the new snapshot id. Run the suite: still PASS.

- [ ] **Step 2: Write failing tests**

```python
# tests/test_spotify_client.py
def test_reorder_items_sends_body_and_returns_snapshot():
    seen = {}
    def handler(req):
        seen["method"], seen["path"], seen["body"] = req.method, req.url.path, json.loads(req.content)
        return httpx.Response(200, json={"snapshot_id": "s2"})
    assert make_client(handler).reorder_items("p", 3, 0, 2, "s1") == "s2"
    assert seen == {"method": "PUT", "path": "/v1/playlists/p/items",
                    "body": {"range_start": 3, "insert_before": 0, "range_length": 2, "snapshot_id": "s1"}}

# tests/test_apply.py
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
```

- [ ] **Step 3: Run** `.venv\Scripts\python -m pytest tests/test_spotify_client.py tests/test_apply.py -q` — expected FAIL.

- [ ] **Step 4: Implement `reorder_items`** in `SpotifyClient`: `PUT /playlists/{pid}/items` with JSON `{"range_start", "insert_before", "range_length"}` plus `snapshot_id` when given; return `resp["snapshot_id"]`. Add it to the `PlaylistWriter` protocol.

- [ ] **Step 5: Implement the reorder branch** in `apply_plan` phase 2 (checked before the existing replace/remove branch, mutually exclusive with them): `moves = plan_moves([i.position for i in current_items[pid]], [i.position for i in change.new_order])`; `snap = change.playlist.snapshot_id`; for each move call `snap = client.reorder_items(pid, m.range_start, m.insert_before, m.range_length, snap)` then `progress(n, len(moves))` if given; on any exception raise `ReorderInterrupted(done, len(moves), exc)` from it. `_summary` for a reorder change: `f"“{name}”: reordered ({moves} move{'s' if moves != 1 else ''})."` (pass the count, or store it on the result).

- [ ] **Step 6: Run** full suite — expected PASS.

- [ ] **Step 7: Commit** `feat: apply reorders with Spotify's move call, keeping date added`

---

### Task 5: Reorder pages, background apply, and links

**Files:**
- Modify: `src/spotify_helper/app.py` (routes, background apply)
- Create: `src/spotify_helper/templates/reorder.html`, `src/spotify_helper/templates/apply_progress.html`
- Modify: `src/spotify_helper/templates/plan.html`, `src/spotify_helper/templates/index.html`, `README.md`
- Test: `tests/test_app.py`

**Interfaces:**
- Consumes: `SORTS`, `build_reorder_plan` (Task 3); `apply_plan(..., progress)`, `ReorderInterrupted` (Task 4); existing `jobs.start(label, fn)`, `fresh()`, `store_plan()`.
- Produces: `GET /reorder/{pid}`, `POST /reorder/{pid}` (form: `snapshot_id`, `sort`), `GET /plans/jobs/{job_id}`.

- [ ] **Step 1: Write failing tests** (`tests/test_app.py`; `_wait_for_job(http, url)` helper polls `url` until the page no longer contains `data-poll`, max ~5 s)

```python
def test_reorder_flow_end_to_end(env):
    fake, http = env
    b, a = track("b", ("B",)), track("a", ("A",))
    pl = fake.put(playlist("p", "Mix"), [b, a])
    page = http.get("/reorder/p").text
    assert "Artist A–Z" in page and "Shuffle, spread out" in page
    resp = http.post("/reorder/p", data={"snapshot_id": pl.snapshot_id, "sort": "artist"})
    plan_id = _plan_id(resp)
    assert "1 song will move" in resp.text and "was #2" in resp.text
    started = http.post(f"/plans/{plan_id}/apply")
    done = _wait_for_job(http, started.url)
    assert "Done" in done and "reordered" in done
    assert fake.uris("p") == [a.uri, b.uri] and "Mix" in http.get("/backups").text

def test_reorder_already_sorted_disables_apply(env):
    fake, http = env
    pl = fake.put(playlist("p", "Mix"), [track("a", ("A",)), track("b", ("B",))])
    resp = http.post("/reorder/p", data={"snapshot_id": pl.snapshot_id, "sort": "artist"})
    assert "already in this order" in resp.text and re.search(r"<button class=\"btn\"\s+disabled", resp.text)

def test_reorder_spread_preview_has_reshuffle(env):
    fake, http = env
    pl = fake.put(playlist("p", "Mix"), [track(str(i), (a,)) for i, a in enumerate("AABBC")])
    resp = http.post("/reorder/p", data={"snapshot_id": pl.snapshot_id, "sort": "spread"})
    assert "Reshuffle" in resp.text and 'action="/reorder/p"' in resp.text

def test_reorder_stale_preview_makes_no_moves(env):
    fake, http = env
    pl = fake.put(playlist("p", "Mix"), [track("b", ("B",)), track("a", ("A",))])
    plan_id = _plan_id(http.post("/reorder/p", data={"snapshot_id": pl.snapshot_id, "sort": "artist"}))
    fake.add_uris("p", [track("c").uri])
    done = _wait_for_job(http, http.post(f"/plans/{plan_id}/apply").url)
    assert "changed in Spotify" in done and not any(c[0] == "reorder_items" for c in fake.calls)

def test_reorder_rejects_unknown_sort_and_followed(env):
    fake, http = env
    pl = fake.put(playlist("p", "Mix"), [track()])
    fake.put(playlist("t", "Theirs", owner="someone"), [])
    assert http.post("/reorder/p", data={"snapshot_id": pl.snapshot_id, "sort": "nope"}).status_code == 400
    assert http.get("/reorder/t").status_code == 400

def test_home_has_reorder_link(env):
    fake, http = env
    fake.put(playlist("p", "Mix"), [])
    assert 'href="/reorder/p" data-modal' in http.get("/").text
```

- [ ] **Step 2: Run** `.venv\Scripts\python -m pytest tests/test_app.py -q` — expected FAIL.

- [ ] **Step 3: Routes.**
  - `GET /reorder/{pid}`: the playlist must be editable (else `UserFacingError("You can only reorder playlists you own or collaborate on.")`); render `reorder.html` with `playlist`, `sorts=SORTS`.
  - `POST /reorder/{pid}`: `pl = fresh(pid, form.get("snapshot_id"))`; unknown `sort` → `UserFacingError("Pick a sort.")`; `store_plan(build_reorder_plan(pl, lib().items(pl), sort, random.Random()))`.
  - `POST /plans/{plan_id}/apply`: if any change has `new_order is not None`, start `jobs.start(plan.title, lambda progress: apply_plan(plan, lib().client, backups, progress))` and redirect 303 to `/plans/jobs/{job_id}`; otherwise unchanged.
  - `GET /plans/jobs/{job_id}`: unknown → `UserFacingError("That change has expired (the app may have restarted).")`; running → `apply_progress.html`; error → `UserFacingError(job.error)` (`StalePlanError`/`ReorderInterrupted` messages pass through as the job's error string); finished → call `lib().remember_write(before, after)` for each updated pair **once per job** (track handled job ids in a set), then render `result.html` exactly as the synchronous path does.
  - Note: `apply_plan` failing in a job with `StalePlanError` happens before any write; the error page shows its message.

- [ ] **Step 4: Templates.**
  - `reorder.html`: heading `Reorder “{{ playlist.name }}”`; a radio list of `sorts` (first checked); hidden `snapshot_id`; button "Preview"; a muted line: "Changes the playlist's real order, which is what people see on your profile. Every song keeps its date added. You'll see a preview first."
  - `apply_progress.html`: same shape as `genres_progress.html` (`meta refresh 1`, `data-poll="/plans/jobs/{{ job.id }}"`, `<progress>`), heading `Reordering…`, text `{{ job.done }} of {{ job.total }} moves`, plus "Keep this open until it finishes."
  - `plan.html`: for a change with `new_order`, count it in `ns.count` and render a table: new position (`loop.index`), the track cell, and `was #{{ i.position + 1 }}` (muted) when `loop.index0 != i.position`. If `plan.reshuffle`, add a second form posting `snapshot_id` (from `plan.changes[0].playlist.snapshot_id`) and `sort=spread` to `/reorder/{{ plan.reshuffle }}`, button "Reshuffle" (class `btn secondary`).
  - `index.html`: in each card's `.links` add `<a href="/reorder/{{ p.id }}" data-modal>Reorder</a>`.
  - README: add a **Reorder** row ("Sorts a playlist's real order — by artist, album, title, release date, date added, or a shuffle that spreads out artists. Every song keeps its date added; big reshuffles take a few minutes.").

- [ ] **Step 5: Run** full suite — expected PASS.

- [ ] **Step 6: Manual check** (needs the user's `.env` and login, so ask the user to run it): `.venv\Scripts\python -m spotify_helper`; on a throwaway playlist, Reorder → Title A–Z → Apply; confirm in Spotify the order changed and "Date added" values are unchanged; Export CSV opens correctly in Excel.

- [ ] **Step 7: Commit** `feat: reorder page with preview, background apply and progress`
