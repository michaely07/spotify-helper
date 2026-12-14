"""FastAPI web UI. Routes stay thin: load data via Library, compute via features/, write via apply.py."""

from __future__ import annotations

import os
import random
import re
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import FormData

from .apply import StalePlanError, apply_plan
from .auth import Auth, NotLoggedIn
from .backup import BackupStore
from .cache import Cache
from .export import export_filename, playlist_csv, zip_csvs
from .features import new_plan_id
from .features.dedupe import build_dedupe_plan, find_duplicates
from .features.genre_split import build_genre_plan, default_name, summarize
from .features.merge_move import build_merge_plan, build_move_plan
from .features.orphans import find_orphans
from .features.reorder import SORTS, build_reorder_plan
from .features.overlap import overlap_matrix, shared_tracks
from .features.split import analyze_split, build_split_plan
from .genres import GenreTagger
from .jobs import Jobs
from .lastfm import LastFmClient
from .library import Library
from .matching import SongIndex
from .models import ChangePlan, Playlist, PlaylistChange
from .spotify_client import SpotifyClient, SpotifyError

PKG = Path(__file__).parent
DEFAULT_REDIRECT = "http://127.0.0.1:8000/callback"
MIN_GROUP = 3  # genre-split rows with fewer tracks are tucked under "Smaller subgenres"


class NotConfigured(Exception):
    pass


class UserFacingError(Exception):
    pass


async def _form(request: Request) -> FormData:
    return await request.form()


Form = Annotated[FormData, Depends(_form)]


def _ints(values) -> set[int]:
    return {int(v) for v in values}


def create_app(client=None, data_dir: str | Path | None = None, tag_source=None) -> FastAPI:
    """Pass `client` / `tag_source` to run against a fake Spotify / Last.fm (tests); otherwise configured from .env."""
    load_dotenv()
    data_dir = Path(data_dir or os.environ.get("SPOTIFY_HELPER_DATA", "data"))
    auth: Auth | None = None
    if client is None:
        client_id = os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
        if client_id and client_id != "your-client-id":
            redirect = os.environ.get("SPOTIFY_REDIRECT_URI", DEFAULT_REDIRECT)
            auth = Auth(client_id, redirect, str(data_dir / "token_cache.json"))
            client = SpotifyClient(auth.access_token)

    cache = Cache(data_dir / "spotify_helper.db")
    library = Library(client, cache) if client else None
    if tag_source is None and os.environ.get("LASTFM_API_KEY", "").strip():
        tag_source = LastFmClient(os.environ["LASTFM_API_KEY"].strip())
    tagger = GenreTagger(tag_source, cache) if tag_source else None
    jobs = Jobs()
    backups = BackupStore(data_dir / "spotify_helper.db")
    plans: dict[str, ChangePlan] = {}
    job_plans: dict[str, ChangePlan] = {}  # apply job id -> the plan it is applying, for the result page

    app = FastAPI(title="Spotify Helper")
    app.mount("/static", StaticFiles(directory=PKG / "static"), name="static")
    templates = Jinja2Templates(directory=PKG / "templates")

    @app.middleware("http")
    async def no_store(request: Request, call_next):
        response = await call_next(request)
        if not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"  # pages reflect live Spotify data; never reuse them
        return response

    def render(request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
        return templates.TemplateResponse(request, name, ctx, status_code=status_code)

    def lib() -> Library:
        if library is None:
            raise NotConfigured()
        return library

    def store_plan(plan: ChangePlan) -> RedirectResponse:
        plans[plan.id] = plan
        return RedirectResponse(f"/plans/{plan.id}", status_code=303)

    def fresh(pid: str, expected_snapshot: str | None) -> Playlist:
        """Current playlist; refuse if it changed since the page the user is submitting was rendered."""
        pl = lib().playlist(pid)
        if expected_snapshot is not None and pl.snapshot_id != expected_snapshot:
            raise StalePlanError(f"“{pl.name}” changed in Spotify since you loaded that page. Reload and try again.")
        return pl

    def by_id(ids: list[str]) -> list[Playlist]:
        editable = {p.id: p for p in lib().editable_playlists()}
        return [editable[i] for i in dict.fromkeys(ids) if i in editable]

    # --- error handling --------------------------------------------------
    @app.exception_handler(NotConfigured)
    def _not_configured(request: Request, exc: NotConfigured):
        return render(request, "setup.html", redirect_uri=os.environ.get("SPOTIFY_REDIRECT_URI", DEFAULT_REDIRECT))

    @app.exception_handler(NotLoggedIn)
    def _not_logged_in(request: Request, exc: NotLoggedIn):
        return RedirectResponse("/", status_code=303)

    @app.exception_handler(StalePlanError)
    @app.exception_handler(SpotifyError)
    @app.exception_handler(UserFacingError)
    def _user_error(request: Request, exc: Exception):
        return render(request, "error.html", status_code=400, message=str(exc))

    # --- auth & home -----------------------------------------------------
    @app.get("/")
    def index(request: Request):
        library = lib()
        if auth and not auth.is_logged_in():
            return render(request, "login.html")
        pls = library.playlists()
        uid = library.user_id
        return render(request, "index.html",
                      editable=[p for p in pls if p.editable_by(uid)],
                      others=[p for p in pls if not p.editable_by(uid)])

    @app.get("/login")
    def login():
        if auth is None:
            return RedirectResponse("/", status_code=303)
        return RedirectResponse(auth.login_url(), status_code=303)

    @app.get("/callback")
    def callback(code: str | None = None, state: str | None = None, error: str | None = None):
        if auth is None:
            return RedirectResponse("/", status_code=303)
        if error or not code:
            raise UserFacingError(f"Spotify login was cancelled or failed ({error or 'no code'}).")
        try:
            auth.finish_login(code, state)
        except ValueError as e:
            raise UserFacingError(str(e)) from e
        lib().forget_user()
        return RedirectResponse("/", status_code=303)

    @app.post("/logout")
    def logout():
        if auth:
            auth.logout()
            lib().forget_user()
        return RedirectResponse("/", status_code=303)

    # --- export ----------------------------------------------------------
    def download(content: bytes, media_type: str, filename: str) -> Response:
        stem, dot, ext = filename.rpartition(".")
        ascii_stem = " ".join(stem.encode("ascii", "ignore").decode().replace('"', "").split())
        if not ascii_stem or re.fullmatch(r"\d{4}-\d{2}-\d{2}", ascii_stem):  # nothing left of the name but the date
            ascii_stem = f"playlist {ascii_stem}".strip()
        ascii_name = f"{ascii_stem}{dot}{ext}"
        disposition = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8\'\'{quote(filename)}"
        return Response(content, media_type=media_type, headers={"Content-Disposition": disposition})

    @app.get("/playlists/{pid}/export")
    def export_playlist(pid: str):
        found = by_id([pid])
        if not found:
            raise UserFacingError("You can only export playlists you own or collaborate on.")
        pl = found[0]
        return download(playlist_csv(lib().items(pl)), "text/csv; charset=utf-8", export_filename(pl.name, date.today()))

    @app.get("/export-all")
    def export_all():
        today = date.today()
        files = [(export_filename(p.name, today), playlist_csv(lib().items(p))) for p in lib().editable_playlists()]
        return download(zip_csvs(files), "application/zip", export_filename("Spotify playlists", today, "zip"))

    # --- plans (preview / apply) ----------------------------------------
    @app.get("/plans/{plan_id}")
    def plan_preview(request: Request, plan_id: str):
        plan = plans.get(plan_id)
        if plan is None:
            raise UserFacingError("That preview has expired (the app may have restarted). Please start again.")
        return render(request, "plan.html", plan=plan)

    def render_result(request: Request, plan: ChangePlan, result):
        return render(request, "result.html", plan=plan, result=result, created=bool(result.created),
                      totals={after.id: after.total for _, after in result.updated})

    def remember(result) -> None:
        for before, after in result.updated:
            lib().remember_write(before, after)
        for created in result.created:
            lib().remember_write(None, created)

    @app.post("/plans/{plan_id}/apply")
    def plan_apply(request: Request, plan_id: str):
        plan = plans.pop(plan_id, None)
        if plan is None:
            raise UserFacingError("That preview has expired or was already applied.")
        if any(c.new_order is not None for c in plan.changes):  # many API calls: run in the background
            def run(progress):
                result = apply_plan(plan, lib().client, backups, progress)
                remember(result)
                return result

            job_id = jobs.start(plan.title, run)
            job_plans[job_id] = plan
            return RedirectResponse(f"/plans/jobs/{job_id}", status_code=303)
        result = apply_plan(plan, lib().client, backups)
        remember(result)
        return render_result(request, plan, result)

    @app.get("/plans/jobs/{job_id}")
    def plan_job(request: Request, job_id: str):
        job = jobs.get(job_id)
        if job is None:
            raise UserFacingError("That change has expired (the app may have restarted).")
        if not job.finished:
            return render(request, "apply_progress.html", job=job)
        if job.error:
            raise UserFacingError(job.error)
        return render_result(request, job_plans[job_id], job.result)

    # --- reorder ---------------------------------------------------------
    @app.get("/reorder/{pid}")
    def reorder_page(request: Request, pid: str):
        found = by_id([pid])
        if not found:
            raise UserFacingError("You can only reorder playlists you own or collaborate on.")
        return render(request, "reorder.html", playlist=found[0], sorts=SORTS)

    @app.post("/reorder/{pid}")
    def reorder_submit(pid: str, form: Form):
        pl = fresh(pid, form.get("snapshot_id"))
        key = form.get("sort", "")
        if key not in SORTS:
            raise UserFacingError("Pick a sort.")
        return store_plan(build_reorder_plan(pl, lib().items(pl), key, random.Random()))

    # --- dedupe ----------------------------------------------------------
    @app.get("/dedupe/{pid}")
    def dedupe_page(request: Request, pid: str):
        pl = lib().playlist(pid)
        groups = find_duplicates(lib().items(pl))
        return render(request, "dedupe.html", playlist=pl, groups=groups)

    @app.post("/dedupe/{pid}")
    def dedupe_submit(pid: str, form: Form):
        pl = fresh(pid, form.get("snapshot_id"))
        groups = find_duplicates(lib().items(pl))
        include = _ints(form.getlist("include"))
        keep = {gi: int(form[f"keep_{gi}"]) for gi in include if f"keep_{gi}" in form}
        return store_plan(build_dedupe_plan(pl, groups, keep, include))

    # --- split -----------------------------------------------------------
    @app.get("/split")
    def split_page(request: Request, big: str | None = None, targets: Annotated[list[str], Query()] = []):
        editable = lib().editable_playlists()
        result = big_pl = None
        chosen = by_id([t for t in targets if t != big])
        if big:
            big_pl = next((p for p in editable if p.id == big), None)
            if big_pl is None:
                raise UserFacingError("You can only split a playlist you own or collaborate on.")
        if big_pl and chosen:
            result = analyze_split(lib().items(big_pl), [(p, lib().items(p)) for p in chosen])
        return render(request, "split.html", editable=editable, big=big_pl, targets=chosen,
                      target_ids={p.id for p in chosen}, result=result)

    @app.post("/split")
    def split_submit(form: Form):
        pl = fresh(form["big"], form.get("snapshot_id"))
        return store_plan(build_split_plan(pl, lib().items(pl), _ints(form.getlist("positions"))))

    # --- orphans ---------------------------------------------------------
    @app.get("/orphans")
    def orphans_page(request: Request, refresh: bool = False):
        fetched_at, liked = lib().liked(refresh=refresh)
        editable = lib().editable_playlists()
        orphans = find_orphans(liked, (lib().items(p) for p in editable))
        return render(request, "orphans.html", orphans=orphans, liked_count=len(liked),
                      playlist_count=len(editable), fetched_at=fetched_at)

    # --- overlap ---------------------------------------------------------
    @app.get("/overlap")
    def overlap_page(request: Request, ids: Annotated[list[str], Query()] = []):
        editable = lib().editable_playlists()
        chosen = by_id(ids)
        matrix = overlap_matrix([(p, lib().items(p)) for p in chosen]) if len(chosen) >= 2 else None
        return render(request, "overlap.html", editable=editable, chosen=chosen,
                      chosen_ids={p.id for p in chosen}, matrix=matrix)

    @app.get("/overlap/pair")
    def overlap_pair(request: Request, a: str, b: str):
        pa, pb = lib().playlist(a), lib().playlist(b)
        return render(request, "overlap_pair.html", a=pa, b=pb, shared=shared_tracks(lib().items(pa), lib().items(pb)))

    # --- merge / move ----------------------------------------------------
    @app.get("/merge")
    def merge_page(request: Request):
        return render(request, "merge.html", editable=lib().editable_playlists())

    @app.post("/merge")
    def merge_submit(form: Form):
        sources = by_id(form.getlist("ids"))
        name = (form.get("name") or "").strip()
        if len(sources) < 2 or not name:
            raise UserFacingError("Pick at least two playlists and give the new playlist a name.")
        return store_plan(build_merge_plan(name, [(p, lib().items(p)) for p in sources]))

    @app.get("/move")
    def move_page(request: Request, src: str | None = None, dst: str | None = None):
        editable = lib().editable_playlists()
        rows = src_pl = dst_pl = None
        if src and dst and src != dst:
            found = by_id([src, dst])
            if len(found) != 2:
                raise UserFacingError("You can only move tracks between playlists you own or collaborate on.")
            src_pl, dst_pl = found
            dst_index = SongIndex(i.track for i in lib().items(dst_pl))
            rows = [(it, dst_index.find(it.track)) for it in lib().items(src_pl) if it.track.available]
        return render(request, "move.html", editable=editable, src=src_pl, dst=dst_pl, rows=rows)

    @app.post("/move")
    def move_submit(form: Form):
        src = fresh(form["src"], form.get("snapshot_id"))
        dst = lib().playlist(form["dst"])
        positions = _ints(form.getlist("positions"))
        if not positions:
            raise UserFacingError("Tick at least one track to move.")
        return store_plan(build_move_plan(src, lib().items(src), positions, dst, lib().items(dst)))

    # --- genre split -----------------------------------------------------
    @app.get("/genres")
    def genres_page(request: Request, big: str | None = None):
        if tagger is None:
            return render(request, "genres_setup.html")
        editable = lib().editable_playlists()
        return render(request, "genres.html", editable=editable, big=next((p for p in editable if p.id == big), None))

    @app.post("/genres/scan")
    def genres_scan(form: Form):
        if tagger is None:
            raise UserFacingError("Add LASTFM_API_KEY to .env first.")
        pl = next((p for p in lib().editable_playlists() if p.id == form.get("big")), None)
        if pl is None:
            raise UserFacingError("Pick one of your own playlists to split.")

        def scan(progress):
            progress(0, 0)
            items = [i for i in lib().items(pl) if i.track.available]
            memo: dict[str, list[str]] = {}
            for n, it in enumerate(items, 1):
                if it.track.uri not in memo:
                    memo[it.track.uri] = tagger.genres_for(it.track)
                progress(n, len(items))
            return summarize(pl, items, lambda t: memo[t.uri])

        return RedirectResponse(f"/genres/scan/{jobs.start(pl.name, scan)}", status_code=303)

    @app.get("/genres/scan/{job_id}")
    def genres_status(request: Request, job_id: str):
        job = jobs.get(job_id)
        if job is None:
            raise UserFacingError("That scan has expired (the app may have restarted). Please scan again.")
        if not job.finished:
            return render(request, "genres_progress.html", job=job)
        if job.error:
            raise UserFacingError(job.error)
        scan = job.result
        rows = list(enumerate(scan.groups))
        return render(request, "genres_results.html", job=job, scan=scan,
                      main_rows=[r for r in rows if len(r[1].items) >= MIN_GROUP],
                      small_rows=[r for r in rows if len(r[1].items) < MIN_GROUP],
                      names={g.genre: default_name(scan.playlist.name, g.genre) for g in scan.groups})

    @app.post("/genres/preview")
    def genres_preview(form: Form):
        job = jobs.get(form.get("job_id", ""))
        if job is None or not job.finished or job.error:
            raise UserFacingError("That scan has expired. Please scan again.")
        scan = job.result
        selections = {}
        for i in _ints(form.getlist("include")):
            if 0 <= i < len(scan.groups):
                selections[scan.groups[i].genre] = form.get(f"name_{i}", "")
        if not selections:
            raise UserFacingError("Tick at least one subgenre.")
        names = {n.strip() for n in selections.values()}
        existing = [(p, lib().items(p)) for p in lib().editable_playlists() if p.name in names]
        try:
            plan = build_genre_plan(scan, selections, existing)
        except ValueError as e:
            raise UserFacingError(str(e)) from e
        return store_plan(plan)

    # --- backups ---------------------------------------------------------
    @app.get("/backups")
    def backups_page(request: Request):
        return render(request, "backups.html", backups=backups.list())

    @app.get("/backups/{backup_id}")
    def backup_detail(request: Request, backup_id: int):
        try:
            meta, items = backups.get(backup_id)
        except KeyError:
            raise UserFacingError("No such backup.") from None
        return render(request, "backup_detail.html", meta=meta, items=items)

    @app.post("/backups/{backup_id}/restore")
    def backup_restore(backup_id: int):
        try:
            meta, saved = backups.get(backup_id)
        except KeyError:
            raise UserFacingError("No such backup.") from None
        current = lib().playlist(meta.playlist_id)
        then = [i.track for i in saved if i.track.available]
        now_counts = Counter(i.track.uri for i in lib().items(current) if i.track.available)
        then_counts = Counter(t.uri for t in then)
        back = sum((then_counts - now_counts).values())
        gone = sum((now_counts - then_counts).values())
        plan = ChangePlan(
            id=new_plan_id(),
            title=f"Restore “{current.name}” from backup of {meta.created_at}",
            changes=[PlaylistChange(playlist=current, replace_with=then)],
            notes=[f"{back} track(s) will come back; {gone} track(s) not in the backup will be removed.",
                   "Spotify resets the “date added” of every track when a playlist is restored.",
                   "The current version is backed up first, so this restore can be undone too."],
        )
        return store_plan(plan)

    return app


def app() -> FastAPI:  # factory for `uvicorn --factory spotify_helper.app:app`
    return create_app()
