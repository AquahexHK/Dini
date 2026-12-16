"""Core music player: queue, voice playback, repeat modes, yt-dlp resolution."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from dataclasses import dataclass
from enum import Enum
from urllib.parse import parse_qs, urlsplit

import discord
import yt_dlp

log = logging.getLogger(__name__)

YDL_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "socket_timeout": 20,
    "retries": 3,
    "ffmpeg_location": "/usr/bin/ffmpeg",
}

URL_RE = re.compile(r"^https?://", re.IGNORECASE)


class RepeatMode(Enum):
    OFF = "off"
    TRACK = "track"
    QUEUE = "queue"


@dataclass
class Track:
    title: str
    url: str  # youtube watch-page URL
    duration: int | None = None
    requester: discord.abc.User | None = None
    thumbnail: str | None = None
    channel: str | None = None

    def duration_str(self) -> str:
        if not self.duration:
            return "LIVE"
        m, s = divmod(int(self.duration), 60)
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


@dataclass
class SearchResult:
    title: str
    url: str
    duration: int | None = None
    channel: str | None = None
    thumbnail: str | None = None

    def duration_str(self) -> str:
        if not self.duration:
            return "LIVE"
        m, s = divmod(int(self.duration), 60)
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def is_url(query: str) -> bool:
    return bool(URL_RE.match(query.strip()))


def is_playlist_url(url: str) -> bool:
    """True for YouTube playlist links (youtube.com/playlist?list=... etc).

    ``watch?v=...&list=...`` deliberately stays a *single* video — that's
    how users normally share one track from inside a playlist, and queueing
    the whole thing would surprise them.
    """
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    qs = parse_qs(parts.query)
    if "list" not in qs:
        return False
    if "/playlist" in parts.path:
        return True
    # watch?v=...&list=... -> single video, not a playlist
    return not (qs.get("v") or "watch" in parts.path)


def _pick_thumbnail(entry: dict) -> "str | None":
    """Thumbnail URL from a (possibly flat-extracted) yt-dlp entry.

    Flat search/playlist entries usually lack the top-level ``thumbnail``
    key — the images live in the ``thumbnails`` list instead. Prefer a
    mid-size variant (>=320px wide): sharp enough for the panel, cheap to
    load, without the multi-MB maxres frames.
    """
    thumb = entry.get("thumbnail")
    if thumb:
        return thumb
    candidates = [
        t
        for t in entry.get("thumbnails") or []
        if isinstance(t, dict) and t.get("url")
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda t: t.get("width") or 0)
    for t in candidates:
        if (t.get("width") or 0) >= 320:
            return t["url"]
    return candidates[0]["url"]


def fetch_playlist(url: str) -> tuple[str, list[SearchResult]]:
    """Expand a playlist URL into (playlist title, entries).

    Uses flat extraction: only per-video metadata is fetched (no stream
    resolution), so this stays quick even for huge playlists. Each entry is
    re-resolved for streaming when its turn comes up, same as /search picks.
    """
    opts = dict(YDL_OPTS, noplaylist=False, extract_flat=True)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False) or {}
    title = info.get("title") or "Playlist"
    entries = []
    for e in info.get("entries") or []:
        if not isinstance(e, dict):
            continue
        eurl = e.get("webpage_url") or e.get("url") or ""
        if not eurl:
            continue
        entries.append(
            SearchResult(
                title=e.get("title") or "Unknown",
                url=eurl,
                duration=e.get("duration"),
                channel=e.get("channel") or e.get("uploader"),
                thumbnail=_pick_thumbnail(e),
            )
        )
    return title, entries


# -- yt-dlp (blocking) helpers, run via executor --

def resolve_stream(query: str) -> dict:
    """Return info dict with direct audio stream URL for a watch/search URL."""
    opts = dict(YDL_OPTS, format="bestaudio[acodec=opus]/bestaudio/best")
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(query, download=False)
    if info and "entries" in info and info["entries"]:
        info = info["entries"][0]
    url = info.get("url")
    if not url:
        # Fallback: pick best audio-only format manually.
        formats = [
            f for f in info.get("formats", [])
            if f.get("acodec") != "none" and f.get("vcodec") in (None, "none")
        ]
        if not formats:
            raise RuntimeError("No audio stream found")
        info["url"] = max(formats, key=lambda f: f.get("abr") or 0)["url"]
    info["title"] = info.get("title") or "Unknown title"
    return info


def search_youtube(query: str, limit: int = 5) -> list[SearchResult]:
    """Flat YouTube search; returns lightweight results."""
    opts = dict(YDL_OPTS, extract_flat=True)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
    results = []
    for e in (info or {}).get("entries") or []:
        results.append(SearchResult(
            title=e.get("title") or "Unknown",
            url=e.get("webpage_url") or e.get("url") or "",
            duration=e.get("duration"),
            channel=e.get("channel") or e.get("uploader"),
            thumbnail=_pick_thumbnail(e),
        ))
    return [r for r in results if r.url]


class MusicPlayer:
    """Owns a single guild's voice connection, queue, and playback."""

    def __init__(self, bot: discord.Client, guild: discord.Guild):
        self.bot = bot
        self.guild = guild
        self.queue: deque[Track] = deque()
        self.current: Track | None = None
        self.repeat = RepeatMode.OFF
        self.volume = 0.5  # 0.0 - 1.0
        self.voice: discord.VoiceClient | None = None
        # Last channel this player connected to, so "Add" can auto-rejoin
        # without the user having to pick it again.
        self.voice_channel: discord.VoiceChannel | None = None
        self.text_channel: discord.TextChannel | None = None
        self._stopping = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._source: object = None  # active PCMVolumeTransformer
        self._prefetched: dict[str, dict] = {}  # track url -> resolved info dict
        self._prefetch_task: asyncio.Task | None = None
        # Playback position tracking (powers the web panel's seek bar).
        self._play_started: float | None = None  # monotonic time source began
        self._seek_base: float = 0.0  # track offset where playback began
        self._paused_at: float | None = None  # frozen position while paused
        self._play_gen: int = 0  # bumped per source start; stale after-cb is dropped
        self._last_info: dict | None = None  # resolved info for current track
        self._last_info_for: str | None = None  # url _last_info was resolved for
        # Recently played tracks (powers "previous"). Bounded, newest last.
        self._history: deque[Track] = deque(maxlen=50)

    # -- connection --

    async def connect(self, channel: discord.VoiceChannel) -> discord.VoiceClient:
        if self.voice and self.voice.is_connected():
            await self.voice.move_to(channel)
        else:
            self.voice = await channel.connect(self_deaf=True)
        self.voice_channel = channel
        self._loop = asyncio.get_running_loop()
        return self.voice

    async def disconnect(self) -> None:
        self._stopping = True
        self._cancel_prefetch()
        if self.voice:
            try:
                if self.voice.is_playing() or self.voice.is_paused():
                    self.voice.stop()
            finally:
                await self.voice.disconnect()
        self.voice = None
        self.current = None
        self._source = None
        self._reset_position()
        self.queue.clear()
        self._history.clear()
        self._stopping = False

    def _cancel_prefetch(self) -> None:
        task, self._prefetch_task = self._prefetch_task, None
        if task is not None and not task.done():
            task.cancel()
        self._prefetched.clear()

    # -- queue helpers --

    def enqueue(self, track: Track) -> None:
        self.queue.append(track)
        self._start_prefetch()

    def qsize(self) -> int:
        return len(self.queue)

    def clear_queue(self) -> int:
        n = len(self.queue)
        self.queue.clear()
        self._prefetched.clear()
        return n

    def remove(self, track_url: str) -> Track | None:
        """Remove the FIRST queued track whose URL matches. Returns it or None."""
        for i, t in enumerate(self.queue):
            if t.url == track_url:
                del self.queue[i]
                # Drop the resolved-stream cache only when nothing queued
                # needs it anymore (the same URL may be queued twice).
                if not any(x.url == track_url for x in self.queue):
                    self._prefetched.pop(track_url, None)
                return t
        return None

    def _peek(self) -> Track | None:
        """Front of the queue without consuming it."""
        return self.queue[0] if self.queue else None

    def _drain(self) -> Track | None:
        return self.queue.popleft() if self.queue else None

    def is_active(self) -> bool:
        return bool(
            self.current
            or (self.voice and (self.voice.is_playing() or self.voice.is_paused()))
            or self.queue
        )

    @property
    def position(self) -> float | None:
        """Seconds into the current track, or None if nothing is playing."""
        if self.current is None or self._play_started is None:
            return None
        if self._paused_at is not None:
            return self._paused_at  # clock frozen while paused
        return self._seek_base + (time.monotonic() - self._play_started)

    def _reset_position(self) -> None:
        self._play_started = None
        self._paused_at = None
        self._seek_base = 0.0
        self._last_info = None
        self._last_info_for = None

    def _next_gen(self) -> int:
        self._play_gen += 1
        return self._play_gen

    # -- prefetch --

    def _start_prefetch(self) -> None:
        """Resolve the front track's stream URL in the background."""
        task = self._prefetch_task
        if task is not None and not task.done():
            return
        if self._stopping or not self.queue:
            return
        front = self.queue[0]
        if front.url in self._prefetched:
            return
        self._prefetch_task = asyncio.create_task(self._prefetch_run(front))
        self._prefetch_task.add_done_callback(self._on_prefetch_done)

    async def _prefetch_run(self, track: Track) -> None:
        try:
            info = await self._run_resolve(track.url)
        except Exception as exc:
            log.debug("Prefetch failed for %s: %r", track.url, exc)
            return
        # Only cache if the track is still in the queue (not skipped/stopped).
        if any(t.url == track.url for t in self.queue):
            self._prefetched[track.url] = info

    @staticmethod
    def _on_prefetch_done(task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception():
            log.debug("Prefetch task error: %r", task.exception())

    def _take_prefetch(self, track: Track) -> dict | None:
        return self._prefetched.pop(track.url, None)

    # -- playback --

    def _build_source(self, stream_url: str, start: float | None = None):
        before = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
        if start:
            # Input seek (-ss before -i): ffmpeg jumps straight to `start`.
            before = f"-ss {start:.2f} " + before
        opts = {
            "before_options": before,
            "options": "-vn",
        }
        raw = discord.FFmpegPCMAudio(stream_url, **opts)
        self._source = discord.PCMVolumeTransformer(raw, volume=self.volume)
        return self._source

    async def play_next(self) -> None:
        """Play the next queued track (loop-based so bad tracks skip cleanly)."""
        if not self.voice or not self.voice.is_connected():
            return
        if self.voice.is_playing() or self.voice.is_paused():
            return
        while True:
            track = self._drain()
            if track is None:
                self.current = None
                self._source = None
                self._reset_position()
                return
            info = self._take_prefetch(track)
            if info is None:
                try:
                    info = await self._run_resolve(track.url)
                except Exception as exc:
                    log.error("Failed to resolve %s: %r", track.url, exc)
                    await self._notify(
                        f"⚠️ Couldn't load **{track.title}** — skipping."
                    )
                    continue  # try the next track
            # Remember what we're leaving for prev(). Skip when the same
            # track loops (repeat track/queue) so history stays meaningful.
            old = self.current
            if old is not None and old.url != track.url:
                if not self._history or self._history[-1].url != old.url:
                    self._history.append(old)
            self.current = track
            self._last_info = info
            self._last_info_for = track.url  # keep for seek()
            source = self._build_source(info["url"])
            gen = self._next_gen()
            self.voice.play(source, after=self._make_after(track, gen))
            self._seek_base = 0.0
            self._play_started = time.monotonic()
            self._paused_at = None
            self._start_prefetch()  # warm up the next track for instant skips
            return

    async def _run_resolve(self, url: str) -> dict:
        loop = self._loop or asyncio.get_running_loop()
        return await loop.run_in_executor(None, resolve_stream, url)

    def _make_after(self, track: Track, gen: int):
        def after(error):
            if error:
                log.warning("Playback error on %r: %r", track.title, error)
            loop = self._loop
            if loop:
                loop.call_soon_threadsafe(self._on_track_end, track, error, gen)
        return after

    def _on_track_end(self, track: Track, error, gen: int) -> None:
        if self._stopping:
            return
        if gen != self._play_gen:
            # Stale player — e.g. stopped by seek(), which already started
            # the replacement source. Don't advance the queue.
            return
        if self.repeat == RepeatMode.TRACK:
            self.queue.appendleft(track)
        elif self.repeat == RepeatMode.QUEUE and self.current:
            self.queue.appendleft(self.current)
        self._start_prefetch()
        task = asyncio.create_task(self.play_next())
        task.add_done_callback(self._on_task_done)

    @staticmethod
    def _on_task_done(task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception():
            log.exception("play_next failed", exc_info=task.exception())

    # -- controls --

    async def stop(self, purge: bool = True) -> int:
        """Stop playback. Returns number of cleared queue entries."""
        self._stopping = True
        self._cancel_prefetch()
        cleared = self.clear_queue() if purge else 0
        if self.voice and (self.voice.is_playing() or self.voice.is_paused()):
            self.voice.stop()  # after-callback sees _stopping and no-ops
        self.current = None
        self._source = None
        self._reset_position()
        self._history.clear()
        self._stopping = False
        return cleared

    def skip(self) -> Track | None:
        """Skip the current track. Returns the skipped track, if any."""
        prev = self.current
        if self.voice and (self.voice.is_playing() or self.voice.is_paused()):
            self.voice.stop()  # after-callback advances the queue
        else:
            asyncio.create_task(self.play_next())
        return prev

    def can_prev(self) -> bool:
        """True when there's a track to go back to."""
        return bool(self._history)

    async def prev(self) -> Track | None:
        """Go back to the last track that was playing. Returns it, or None.

        The current track is pushed back to the front of the queue so it
        isn't lost. Resolving the previous stream works like play_next():
        prefetch cache first, then a fresh resolve.
        """
        if not self._history or not (self.voice and self.voice.is_connected()):
            return None
        track = self._history.pop()
        if self.current is not None:
            self.queue.appendleft(self.current)  # don't lose what's playing
        info = self._take_prefetch(track)
        if info is None:
            try:
                info = await self._run_resolve(track.url)
            except Exception as exc:
                log.error("Failed to resolve previous track %s: %r", track.url, exc)
                self._history.append(track)  # keep it available for another try
                return None
        # Bump the generation before stopping so the running source's
        # after-callback doesn't advance the queue on our behalf.
        gen = self._next_gen()
        if self.voice.is_playing() or self.voice.is_paused():
            self.voice.stop()
        self.voice.play(
            self._build_source(info["url"]),
            after=self._make_after(track, gen),
        )
        self.current = track
        self._last_info = info
        self._last_info_for = track.url
        self._seek_base = 0.0
        self._play_started = time.monotonic()
        self._paused_at = None
        self._start_prefetch()
        return track

    def pause(self) -> bool:
        if self.voice and self.voice.is_playing():
            self._paused_at = self.position  # freeze the clock where it is
            self.voice.pause()
            return True
        return False

    def resume(self) -> bool:
        if self.voice and self.voice.is_paused():
            self.voice.resume()
            if self._paused_at is not None:
                # Continue the clock from where it froze.
                self._seek_base = self._paused_at
                self._play_started = time.monotonic()
                self._paused_at = None
            return True
        return False

    async def seek(self, seconds: float) -> bool:
        """Restart the current track from ``seconds`` into it.

        Returns False when there is nothing seekable (no current track, no
        voice connection, or a live stream). The target is clamped to
        [0, duration - 1s] so seeking never lands on the very last second.
        """
        track = self.current
        if track is None or not (self.voice and self.voice.is_connected()):
            return False
        if not track.duration:
            return False  # live streams have no position to jump to
        try:
            target = max(0.0, min(float(seconds), float(track.duration) - 1.0))
        except (TypeError, ValueError):
            return False
        # Reuse the already-resolved stream when it's for this same track.
        info = self._last_info
        if info is None or self._last_info_for != track.url:
            info = await self._run_resolve(track.url)
        # Bump the generation *before* stopping: the running player's
        # after-callback fires with the old gen and is dropped, so the
        # queue does not advance on our behalf.
        gen = self._next_gen()
        if self.voice.is_playing() or self.voice.is_paused():
            self.voice.stop()
        self.voice.play(
            self._build_source(info["url"], start=target),
            after=self._make_after(track, gen),
        )
        self._seek_base = target
        self._play_started = time.monotonic()
        self._paused_at = None
        return True

    def set_volume(self, level: int) -> None:
        self.volume = max(0, min(100, level)) / 100
        if self._source is not None:
            try:
                self._source.volume = self.volume
            except Exception:  # source may have been torn down
                pass

    def set_repeat(self, mode: RepeatMode) -> None:
        self.repeat = mode

    async def _notify(self, content: str) -> None:
        if self.text_channel:
            try:
                await self.text_channel.send(content)
            except discord.HTTPException:
                pass

