"""Download queue (parallel downloads, retries, ETA) for the spotDL lava UI."""

from __future__ import annotations

import itertools
import logging
import os
import random
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

FINISHED = ("done", "skipped", "error")


def bundled_js_runtime() -> Optional[Path]:
    """QuickJS shipped next to the packaged app; yt-dlp needs a JavaScript runtime for YouTube."""
    if not getattr(sys, "frozen", False):
        return None
    exe = Path(sys.executable).parent / ("qjs.exe" if sys.platform == "win32" else "qjs")
    return exe if exe.exists() else None


def resolve_ffmpeg(configured: str) -> str:
    """Full path to ffmpeg. yt-dlp treats `ffmpeg_location` as a path, so a bare
    "ffmpeg" (spotDL's setting when ffmpeg is on PATH) must be resolved first."""
    from spotdl.utils.ffmpeg import download_ffmpeg, get_ffmpeg_path

    path = Path(configured)
    if path.is_absolute() and path.is_file():
        return str(path)
    found = shutil.which(configured) or get_ffmpeg_path()
    if found:
        return str(found)
    log.info("ffmpeg not found, downloading it")
    return str(download_ffmpeg())


def js_runtimes() -> dict:
    """yt-dlp `js_runtimes` option: a system-wide deno if installed, else the bundled QuickJS."""
    runtimes: dict = {"deno": {}}
    qjs = bundled_js_runtime()
    if qjs:
        runtimes["quickjs"] = {"path": str(qjs)}
    return runtimes


@dataclass
class Item:
    id: int
    title: str
    artist: str
    duration: int
    cover: Optional[str]
    url: str
    status: str = "queued"  # queued | downloading | done | skipped | error
    progress: float = 0.0  # 0-100
    error: Optional[str] = None
    attempts: int = 0
    path: Optional[Path] = None
    song: Any = field(default=None, repr=False)

    def public(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "artist": self.artist,
            "duration": self.duration,
            "cover": self.cover,
            "status": self.status,
            "progress": round(self.progress, 1),
            "error": self.error,
            "has_file": self.path is not None,
        }


# ---------------------------------------------------------------- engines


class SpotdlEngine:
    """Downloads Spotify links with spotDL and YouTube / YouTube Music links with yt-dlp.

    Everything is saved as MP3. Must be created and used from a single thread:
    spotDL binds an asyncio event loop to the thread that creates it.
    """

    def __init__(self, output_dir: Path):
        from spotdl import Spotdl
        from spotdl.download.downloader import DownloaderError
        from spotdl.utils.config import SPOTIFY_OPTIONS

        output_dir.mkdir(parents=True, exist_ok=True)
        self._output_dir = output_dir
        settings = {
            "output": str(output_dir / "{artists} - {title}.{output-ext}"),
            "format": "mp3",
            "simple_tui": True,
        }
        qjs = bundled_js_runtime()
        if qjs:
            # spotDL also downloads its audio from YouTube through yt-dlp
            settings["yt_dlp_args"] = f"--js-runtimes deno --js-runtimes 'quickjs:{qjs.as_posix()}'"
        kwargs = dict(
            client_id=SPOTIFY_OPTIONS["client_id"],
            client_secret=SPOTIFY_OPTIONS["client_secret"],
            downloader_settings=settings,
        )
        try:
            self._spotdl = Spotdl(**kwargs)
        except DownloaderError as exc:
            if "ffmpeg" not in str(exc).lower():
                raise
            # Same as `spotdl --download-ffmpeg`: fetch spotDL's own ffmpeg build.
            from spotdl.utils.ffmpeg import download_ffmpeg
            from spotdl.utils.spotify import SpotifyClient

            log.info("ffmpeg not found, downloading it")
            download_ffmpeg()
            SpotifyClient._instance = None  # allow the client to be initialised again
            self._spotdl = Spotdl(**kwargs)

        self._on_progress: Optional[Callable[[float, str], None]] = None
        self._last_message = ""
        self._spotdl.downloader.progress_handler.update_callback = self._on_update

    def _on_update(self, tracker: Any, message: str) -> None:
        if message:
            self._last_message = message
        if self._on_progress:
            self._on_progress(float(tracker.progress), message)

    def search(self, link: str) -> list[dict]:
        from . import youtube

        from . import spotify

        if youtube.is_youtube_link(link):
            return youtube.search(link)
        if spotify.is_spotify_link(link):
            try:
                return spotify.search(link)
            except Exception:
                log.warning("reading %s from Spotify's player page failed; trying spotDL", link, exc_info=True)
        songs = self._spotdl.search([link])
        return [
            {
                "title": song.name,
                "artist": song.artist,
                "duration": int(song.duration or 0),
                "cover": song.cover_url,
                "url": song.url,
                "song": song,
            }
            for song in songs
        ]

    def download(self, song: Any, on_progress: Callable[[float, str], None]) -> tuple[str, Optional[Path]]:
        """Returns ("done" | "skipped", path of the MP3)."""
        if isinstance(song, dict) and song.get("source") in ("youtube", "spotify"):
            from . import youtube

            if song["source"] == "spotify":  # find it on YouTube Music first
                on_progress(1.0, "Searching")
                match = youtube.find_on_ytmusic(song["title"], song["artist"], song.get("duration") or 0)
                song = {**song, "source": "youtube",
                        "url": f"https://music.youtube.com/watch?v={match['video_id']}",
                        "album": song.get("album") or match["album"],
                        "cover": song.get("cover") or match.get("cover")}
            return youtube.download(song, self._output_dir,
                                    resolve_ffmpeg(self._spotdl.downloader.ffmpeg),
                                    js_runtimes(), on_progress)
        self._on_progress = on_progress
        self._last_message = ""
        try:
            _, path = self._spotdl.download(song)
        finally:
            self._on_progress = None
        if self._last_message == "Skipped":
            return "skipped", Path(path) if path else None
        if path is None:
            raise RuntimeError("No match found or download failed")
        return "done", Path(path)


class DemoEngine:
    """Fake engine for trying the UI without downloading anything."""

    SONGS = [
        ("Midnight City", "M83", 243),
        ("Electric Feel", "MGMT", 229),
        ("Rattlesnake", "King Gizzard & The Lizard Wizard", 467),
        ("Lost in Yesterday (Live at Glastonbury 2019 Remaster)", "Tame Impala", 250),
        ("Let It Happen", "Tame Impala", 467),
        ("Time to Pretend", "MGMT", 261),
        ("Wait", "M83", 343),
        ("Kids", "MGMT", 302),
    ]

    def search(self, link: str) -> list[dict]:
        time.sleep(1.2)
        return [
            {"title": t, "artist": a, "duration": d, "cover": None,
             "url": f"{link}#{i}-{time.time()}", "song": None}
            for i, (t, a, d) in enumerate(self.SONGS)
        ]

    def download(self, song: Any, on_progress: Callable[[float, str], None]) -> tuple[str, Optional[Path]]:
        total = random.uniform(5, 10)
        start = time.monotonic()
        while (elapsed := time.monotonic() - start) < total:
            on_progress(min(99.0, elapsed / total * 100), "Downloading")
            time.sleep(0.2)
        on_progress(100.0, "Done")
        return "done", None


# ---------------------------------------------------------------- manager



def open_in_file_manager(path: Path) -> None:
    """Show `path` in Explorer / Finder (selected if it is a file), or open the folder."""
    if sys.platform == "win32":
        if path.is_file():
            subprocess.Popen(f'explorer /select,"{path}"')
        else:
            os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)] if path.is_file() else ["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path.parent if path.is_file() else path)])


class Manager:
    """Owns the queue.

    One worker thread reads links (and creates the engine). Songs then download in
    parallel, up to PARALLEL at a time, each on its own thread under a watchdog: a song
    that stops making progress is abandoned and retried, so one stuck song never holds
    up the rest.
    """

    PARALLEL = 6          # songs downloading at the same time
    STALL_SECONDS = 180   # no progress for this long counts as stuck
    AUTO_RETRIES = 1      # extra attempts for a failed or stuck song

    def __init__(self, engine_factory: Callable[[], Any], output_dir: Optional[Path] = None):
        self._engine_factory = engine_factory
        self._output_dir = output_dir
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._ids = itertools.count(1)
        self._items: list[Item] = []
        self._links: list[str] = []
        self._looking_up = False
        self._message = ""
        self._engine: Any = None
        self._active: dict[int, dict] = {}   # item id -> {"thread", "started", "last_progress", "last_change"}
        self._batch_started: Optional[float] = None
        self._batch_finished = 0
        threading.Thread(target=self._link_worker, name="links", daemon=True).start()
        threading.Thread(target=self._scheduler, name="downloads", daemon=True).start()

    # -- called from the UI

    def add(self, link: str) -> dict:
        link = (link or "").strip()
        if not link:
            return {"ok": False, "message": "Paste a Spotify or YouTube Music link first"}
        with self._lock:
            self._links.append(link)
        self._wake.set()
        return {"ok": True}

    def retry(self, item_id: int) -> dict:
        with self._lock:
            item = self._find(item_id)
            if item is None or item.status != "error":
                return {"ok": False}
            self._requeue(item, reset_attempts=True)
        return {"ok": True}

    def retry_failed(self) -> dict:
        with self._lock:
            failed = [i for i in self._items if i.status == "error"]
            for item in failed:
                self._requeue(item, reset_attempts=True)
        return {"ok": True, "count": len(failed)}

    def open_location(self, item_id: Optional[int] = None) -> dict:
        """Show a song's MP3 in the file manager; the download folder if it isn't there yet."""
        with self._lock:
            item = self._find(item_id) if item_id is not None else None
            path = item.path if item and item.path else None
        if path is None or not path.exists():
            if self._output_dir is None:
                return {"ok": False, "message": "No download folder in demo mode"}
            path = self._output_dir
            path.mkdir(parents=True, exist_ok=True)
        try:
            open_in_file_manager(path)
        except Exception as exc:
            log.warning("could not open %s: %s", path, exc)
            return {"ok": False, "message": f"Couldn't open {path}"}
        return {"ok": True}

    def state(self) -> dict:
        with self._lock:
            items = [i.public() for i in self._items]
            finished = sum(i.status in FINISHED for i in self._items)
            failed = sum(i.status == "error" for i in self._items)
            downloading = [i for i in self._items if i.status == "downloading"]
            total = len(self._items)
            overall = (finished + sum(i.progress / 100 for i in downloading)) / total if total else 0.0
            return {
                "items": items,
                "finished": finished,
                "failed": failed,
                "downloading": len(downloading),
                "overall": overall,
                "eta": self._eta_locked(),
                "busy": self._looking_up or bool(self._links),
                "message": self._message,
            }

    # -- internals (call with the lock held)

    def _find(self, item_id: Optional[int]) -> Optional[Item]:
        return next((i for i in self._items if i.id == item_id), None)

    def _requeue(self, item: Item, reset_attempts: bool = False) -> None:
        item.status, item.progress, item.error = "queued", 0.0, None
        if reset_attempts:
            item.attempts = 0

    def _eta_locked(self) -> Optional[int]:
        queued = sum(i.status == "queued" for i in self._items)
        downloading = [i for i in self._items if i.status == "downloading"]
        if not queued and not downloading:
            return None
        remaining = queued + sum(1 - i.progress / 100 for i in downloading)
        elapsed = time.monotonic() - (self._batch_started or time.monotonic())
        done = self._batch_finished + sum(i.progress / 100 for i in downloading)
        if done >= 0.5 and elapsed > 5:
            rate = done / elapsed          # songs per second across all parallel downloads
            return round(remaining / rate)
        return round(remaining * 40 / max(1, min(self.PARALLEL, queued + len(downloading))))

    # -- link worker: reads links, creates the engine, downloads spotDL-only songs

    def _link_worker(self) -> None:
        while True:
            with self._lock:
                link = self._links.pop(0) if self._links else None
                if link:
                    self._looking_up = True
                spotdl_item = None
                if link is None and self._engine is not None:
                    spotdl_item = next((i for i in self._items
                                        if i.status == "queued" and not isinstance(i.song, (dict, type(None)))
                                        ), None)
                    if spotdl_item:
                        self._start_locked(spotdl_item, thread=None)
            if link is None and spotdl_item is None:
                self._wake.wait(1.0)
                self._wake.clear()
                continue
            if not self._ensure_engine():
                continue
            if link:
                self._lookup(link)
            else:
                # spotDL Song objects must stay on the thread that created the engine
                self._run_song(spotdl_item)

    def _ensure_engine(self) -> bool:
        if self._engine is not None:
            return True
        try:
            self._set_message("Starting…")
            engine = self._engine_factory()
        except Exception as exc:
            log.exception("could not start the downloader")
            with self._lock:
                self._message = f"Could not start the downloader: {exc}"
                self._looking_up = False
                self._links.clear()
            return False
        with self._lock:
            self._engine = engine
            self._message = ""
        return True

    def _lookup(self, link: str) -> None:
        self._set_message("Looking up link…")
        log.info("looking up %s", link)
        started = time.monotonic()
        try:
            found = self._engine.search(link)
            log.info("found %d songs in %.0fs", len(found), time.monotonic() - started)
        except Exception as exc:
            log.exception("search failed for %s", link)
            with self._lock:
                self._looking_up = False
                self._message = f"Couldn't read that link: {exc}"
            return
        with self._lock:
            known = {i.url for i in self._items if i.status != "error"}
            new = [f for f in found if f["url"] not in known]
            for f in new:
                self._items.append(Item(id=next(self._ids), **f))
            self._looking_up = False
            if not found:
                self._message = "No songs found for that link"
            elif not new:
                self._message = "Those songs are already in the queue"
            else:
                self._message = f"Added {len(new)} song{'s' if len(new) != 1 else ''}"
            if getattr(found, "note", ""):
                self._message = f"{found.note}. {self._message}"

    # -- scheduler: keeps up to PARALLEL songs downloading and watches for stuck ones

    def _scheduler(self) -> None:
        while True:
            time.sleep(0.5)
            now = time.monotonic()
            with self._lock:
                # watchdog
                for item_id, slot in list(self._active.items()):
                    item = self._find(item_id)
                    if item is None or slot["thread"] is None:
                        continue
                    if item.progress != slot["last_progress"]:
                        slot["last_progress"], slot["last_change"] = item.progress, now
                    elif now - slot["last_change"] > self.STALL_SECONDS:
                        log.error("%s - %s stuck at %d%% for %ds; giving up on this attempt",
                                  item.artist, item.title, item.progress, self.STALL_SECONDS)
                        del self._active[item_id]
                        self._finish_locked(item, "error", None,
                                            f"Stuck at {item.progress:.0f}% for {self.STALL_SECONDS // 60} minutes")
                if self._engine is None:
                    continue
                # start more songs
                free = self.PARALLEL - sum(1 for s in self._active.values() if s["thread"] is not None)
                for item in self._items:
                    if free <= 0:
                        break
                    if item.status == "queued" and isinstance(item.song, (dict, type(None))):
                        thread = threading.Thread(target=self._run_song, args=(item,), name=f"song-{item.id}",
                                                  daemon=True)
                        self._start_locked(item, thread)
                        thread.start()
                        free -= 1
                if not self._active and not any(i.status == "queued" for i in self._items):
                    self._batch_started, self._batch_finished = None, 0

    def _start_locked(self, item: Item, thread: Optional[threading.Thread]) -> None:
        item.status, item.progress, item.error = "downloading", 0.0, None
        item.attempts += 1
        now = time.monotonic()
        if self._batch_started is None:
            self._batch_started, self._batch_finished = now, 0
        self._active[item.id] = {"thread": thread, "attempt": item.attempts, "started": now,
                                 "last_progress": -1.0, "last_change": now}

    def _run_song(self, item: Item) -> None:
        with self._lock:
            attempt = item.attempts
        last_step = [""]

        def on_progress(progress: float, message: str) -> None:
            with self._lock:
                if self._active.get(item.id, {}).get("attempt") != attempt:
                    return  # this attempt was abandoned as stuck
                item.progress = max(item.progress, min(progress, 100.0))
            if message and message != last_step[0]:
                last_step[0] = message
                log.info("  %s - %s: %s (%d%%)", item.artist, item.title, message, progress)

        log.info("downloading %s - %s (attempt %d)", item.artist, item.title, attempt)
        started = time.monotonic()
        try:
            result, path = self._engine.download(item.song, on_progress)
            error = None
        except Exception as exc:
            log.exception("download failed: %s - %s", item.artist, item.title)
            result, path, error = "error", None, str(exc)
        log.info("%s: %s - %s after %.0fs%s", result, item.artist, item.title,
                 time.monotonic() - started, f" ({error})" if error else "")
        with self._lock:
            if self._active.get(item.id, {}).get("attempt") != attempt:
                return  # abandoned as stuck; a retry owns the item now
            del self._active[item.id]
            self._finish_locked(item, result, path, error)

    def _finish_locked(self, item: Item, result: str, path: Optional[Path], error: Optional[str]) -> None:
        if result == "error" and item.attempts <= self.AUTO_RETRIES:
            log.info("retrying %s - %s", item.artist, item.title)
            self._requeue(item)
            return
        item.status, item.error, item.path = result, error, path
        item.progress = 100.0
        self._batch_finished += 1

    def _set_message(self, message: str) -> None:
        with self._lock:
            self._message = message
