"""Slash-command surface for the music bot."""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from player import (
    MusicPlayer,
    RepeatMode,
    SearchResult,
    Track,
    fetch_playlist,
    is_playlist_url,
    is_url,
    resolve_stream,
    search_youtube,
)

log = logging.getLogger(__name__)

# How many results /search (and /play's text fallback) offers. Discord caps
# a select menu at 25 options, which is also a comfortable embed size — and
# the same cap the web panel uses (web.WEB_SEARCH_LIMIT).
MAX_RESULTS = 25


def fmt_duration(seconds: int | None) -> str:
    if not seconds:
        return "LIVE"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


class ResultPicker(discord.ui.View):
    """Selection menu for /search previews.

    One dropdown with an option per result — Discord allows up to 25 select
    options (the same cap as MAX_RESULTS), which numbered buttons could never
    scale to (25 buttons would also exhaust the 25-component-per-message
    budget). Each option shows the title plus channel and duration.
    """

    def __init__(
        self,
        cog: "Music",
        results: list[SearchResult],
        requester: discord.User,
        guild: discord.Guild,
    ) -> None:
        super().__init__(timeout=60)
        self.cog = cog
        self.results = results
        self.requester = requester
        self.guild = guild
        self.message: Optional[discord.Message] = None
        options = []
        # Discord allows at most 25 select options; ignore anything past that
        # instead of building a payload it would reject.
        for i, r in enumerate(results[:25]):
            title = r.title or "Unknown"
            if len(title) > 100:
                title = title[:99] + "…"
            options.append(
                discord.SelectOption(
                    label=title,
                    description=self._option_desc(r)[:100],
                    value=str(i),
                )
            )
        select = discord.ui.Select(
            placeholder="🎵 Pick a result…", options=options, min_values=1, max_values=1
        )
        select.callback = self._on_select
        self.add_item(select)

    @staticmethod
    def _option_desc(result: SearchResult) -> str:
        parts = [p for p in (result.channel, result.duration_str()) if p]
        return " · ".join(parts)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if interaction.user is None or interaction.user.id != self.requester.id:
            await interaction.response.send_message(
                "❌ Only the user who ran `/search` can pick a result.",
                ephemeral=True,
            )
            return
        index = int(interaction.data["values"][0])
        result = self.results[index]
        track = Track(
            title=result.title,
            url=result.url,
            duration=result.duration,
            requester=interaction.user,
            thumbnail=result.thumbnail,
            channel=result.channel,
        )
        player, error = await self.cog.ensure_player(interaction)
        if player is None:
            await interaction.response.send_message(error, ephemeral=True)
            return
        await interaction.response.send_message(
            f"➕ Added **{track.title}** to the queue.", ephemeral=True
        )
        await self.cog._start_playback(player, track)

    async def on_timeout(self) -> None:
        if self.message:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass


class Music(commands.Cog):
    """All music slash commands."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._players: dict[int, MusicPlayer] = {}  # guild_id -> MusicPlayer

    # -- helpers --

    def _player(self, guild: discord.Guild) -> MusicPlayer | None:
        return self._players.get(guild.id)

    def _search_embed(self, results: list[SearchResult]) -> discord.Embed:
        """Numbered list of results; titles are clamped so 25 lines stay
        well inside Discord's 4096-char embed description limit."""
        lines = []
        for i, r in enumerate(results, start=1):
            title = r.title if len(r.title) <= 70 else r.title[:69] + "…"
            lines.append(f"`{i}.` [{title}]({r.url}) · {r.duration_str()}")
        return discord.Embed(
            title="🔍 Search results",
            description=(
                "\n".join(lines)
                + "\n\n*Pick a result from the menu below. "
                "This message expires in 60 seconds.*"
            ),
        )

    async def ensure_player(
        self, interaction: discord.Interaction
    ) -> tuple[Optional[MusicPlayer], Optional[str]]:
        """Get (or create) the guild player, joined to the user's voice channel."""
        if interaction.guild is None or interaction.user is None:
            return None, "This command only works in a server."
        assert interaction.guild is not None and interaction.user is not None

        if not interaction.user.voice or not interaction.user.voice.channel:
            return None, "🔇 Join a voice channel first."
        assert interaction.user.voice is not None
        channel = interaction.user.voice.channel
        if channel.user_limit and len(channel.members) >= channel.user_limit:
            return None, f"🔒 **{channel.name}** is full."

        player = self._players.get(interaction.guild.id)
        try:
            if player is None:
                player = MusicPlayer(self.bot, interaction.guild)
                self._players[interaction.guild.id] = player
            await player.connect(channel)
        except discord.ClientException as exc:
            log.warning("Voice connect failed: %r", exc)
            return None, "❌ Couldn't connect to voice."
        player.text_channel = interaction.channel if isinstance(
            interaction.channel, discord.TextChannel
        ) else None
        return player, None

    async def _start_playback(self, player: MusicPlayer, track: Track) -> None:
        """Enqueue a track and kick off playback if idle."""
        player.enqueue(track)
        await self._kick_if_idle(player)

    async def _kick_if_idle(self, player: MusicPlayer) -> None:
        """Start playback if connected and idle (queue may already be filled)."""
        if not (player.voice and player.voice.is_connected()):
            return
        if player.voice.is_playing() or player.voice.is_paused():
            return  # already playing; it'll pick up after the current track
        await player.play_next()

    # -- /play --

    @app_commands.command(name="play", description="Play a YouTube link, playlist, or search query")
    @app_commands.describe(query="YouTube URL, playlist URL, or search terms")
    async def play(self, interaction: discord.Interaction, query: str) -> None:
        await interaction.response.defer()

        player, error = await self.ensure_player(interaction)
        if player is None:
            await interaction.followup.send(str(error), ephemeral=True)
            return

        assert interaction.user is not None
        was_empty = player.qsize() == 0 and not player.is_active()

        if is_url(query):
            url = query.strip()
            loop = asyncio.get_running_loop()
            if is_playlist_url(url):
                try:
                    pl_title, entries = await loop.run_in_executor(
                        None, fetch_playlist, url
                    )
                except Exception as exc:
                    log.warning("Playlist fetch failed for %s: %r", url, exc)
                    await interaction.followup.send(
                        "❌ Couldn't load that playlist. Is it public?",
                        ephemeral=True,
                    )
                    return
                if not entries:
                    await interaction.followup.send(
                        "📭 That playlist is empty (or private).", ephemeral=True
                    )
                    return
                tracks = [
                    Track(
                        title=e.title,
                        url=e.url,
                        duration=e.duration,
                        requester=interaction.user,
                        thumbnail=e.thumbnail,
                        channel=e.channel,
                    )
                    for e in entries
                ]
                for t in tracks:
                    player.enqueue(t)
                await self._kick_if_idle(player)
                await interaction.followup.send(
                    f"📜 Queued playlist **{pl_title}** — {len(tracks)} track(s)."
                )
                return
            try:
                info = await loop.run_in_executor(
                    None, resolve_stream, url
                )
            except Exception as exc:
                log.warning("Resolve failed for %s: %r", url, exc)
                await interaction.followup.send(
                    "❌ Couldn't load that URL. Is it a public YouTube link?",
                    ephemeral=True,
                )
                return
            track = Track(
                title=info["title"],
                url=info.get("webpage_url") or url,
                duration=info.get("duration"),
                requester=interaction.user,
                thumbnail=info.get("thumbnail"),
                channel=info.get("channel") or info.get("uploader"),
            )
        else:
            try:
                results = await asyncio.get_running_loop().run_in_executor(
                    None, search_youtube, query, MAX_RESULTS
                )
            except Exception as exc:
                log.warning("Search failed for %r: %r", query, exc)
                await interaction.followup.send(
                    "❌ Search failed. Try again in a moment.", ephemeral=True
                )
                return
            if not results:
                await interaction.followup.send(
                    f"🔍 No results for **{query}**.", ephemeral=True
                )
                return
            if len(results) == 1:
                r = results[0]
                track = Track(
                    title=r.title,
                    url=r.url,
                    duration=r.duration,
                    requester=interaction.user,
                    thumbnail=r.thumbnail,
                    channel=r.channel,
                )
            else:
                view = ResultPicker(self, results, interaction.user, interaction.guild)
                msg = await interaction.followup.send(
                    embed=self._search_embed(results), view=view
                )
                view.message = msg
                return  # selection happens via the menu

        await self._start_playback(player, track)
        if was_empty:
            await interaction.followup.send(
                f"▶️ Now playing: **{track.title}** (`{track.duration_str()}`)"
            )
        else:
            await interaction.followup.send(
                f"➕ Added **{track.title}** (`{track.duration_str()}`) to the queue "
                f"— position #{player.qsize()}."
            )

    # -- /search --

    @app_commands.command(name="search", description="Search YouTube and pick a result")
    @app_commands.describe(query="Search terms")
    async def search(self, interaction: discord.Interaction, query: str) -> None:
        await interaction.response.defer()

        try:
            results = await asyncio.get_running_loop().run_in_executor(
                None, search_youtube, query, MAX_RESULTS
            )
        except Exception as exc:
            log.warning("Search failed for %r: %r", query, exc)
            await interaction.followup.send(
                "❌ Search failed. Try again in a moment.", ephemeral=True
            )
            return
        if not results:
            await interaction.followup.send(
                f"🔍 No results for **{query}**.", ephemeral=True
            )
            return

        assert interaction.user is not None
        view = ResultPicker(self, results, interaction.user, interaction.guild)
        msg = await interaction.followup.send(
            embed=self._search_embed(results), view=view
        )
        view.message = msg

    # -- /queue --

    @app_commands.command(name="queue", description="Show the current queue")
    async def queue(self, interaction: discord.Interaction) -> None:
        player = self._player(interaction.guild.id) if interaction.guild else None
        if player is None or not player.is_active():
            await interaction.response.send_message("📭 The queue is empty.", ephemeral=True)
            return

        lines: list[str] = []
        if player.current:
            cur = player.current
            lines.append(
                f"▶️ **Now playing:** [{cur.title}]({cur.url}) · `{cur.duration_str()}`"
            )
        for i, track in enumerate(player.queue, start=1):
            lines.append(f"`{i}.` [{track.title}]({track.url}) · `{track.duration_str()}`")
        if not lines:
            lines.append("*(nothing queued)*")

        total = sum(t.duration or 0 for t in player.queue)
        footer = f"Repeat: **{player.repeat.value}** · Volume: **{int(player.volume * 100)}**"
        if player.queue:
            footer += f" · ~{fmt_duration(total)} remaining"
        embed = discord.Embed(
            title="🎶 Queue", description="\n".join(lines[:20]), color=discord.Color.brand_green()
        )
        if len(lines) > 21:
            embed.description += f"\n*…and {len(lines) - 21} more.*"
        embed.set_footer(text=footer)
        await interaction.response.send_message(embed=embed)

    # -- /skip --

    @app_commands.command(name="skip", description="Skip the current track")
    async def skip(self, interaction: discord.Interaction) -> None:
        player = self._player(interaction.guild.id) if interaction.guild else None
        if player is None or not player.is_active():
            await interaction.response.send_message(
                "Nothing is playing to skip.", ephemeral=True
            )
            return
        track = player.skip()
        name = track.title if track else "track"
        await interaction.response.send_message(f"⏭️ Skipped **{name}**.")

    # -- /stop --

    @app_commands.command(name="stop", description="Stop playback, clear the queue, and leave")
    async def stop(self, interaction: discord.Interaction) -> None:
        player = self._player(interaction.guild.id) if interaction.guild else None
        if player is None:
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)
            return
        cleared = await player.stop(purge=True)
        await player.disconnect()
        self._players.pop(interaction.guild.id, None)  # type: ignore[union-attr]
        msg = "⏹️ Stopped"
        if cleared:
            msg += f" and cleared {cleared} queued track(s)"
        await interaction.response.send_message(f"{msg}. 👋")

    # -- /pause --

    @app_commands.command(name="pause", description="Pause playback")
    async def pause(self, interaction: discord.Interaction) -> None:
        player = self._player(interaction.guild.id) if interaction.guild else None
        if player is None or not player.pause():
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)
            return
        await interaction.response.send_message("⏸️ Paused.")

    # -- /resume --

    @app_commands.command(name="resume", description="Resume playback")
    async def resume(self, interaction: discord.Interaction) -> None:
        player = self._player(interaction.guild.id) if interaction.guild else None
        if player is None or not player.resume():
            await interaction.response.send_message("Nothing is paused.", ephemeral=True)
            return
        await interaction.response.send_message("▶️ Resumed.")

    # -- /volume --

    @app_commands.command(name="volume", description="Set playback volume")
    @app_commands.describe(level="Volume level, 0–100")
    async def volume(
        self, interaction: discord.Interaction, level: app_commands.Range[int, 0, 100]
    ) -> None:
        player = self._player(interaction.guild.id) if interaction.guild else None
        if player is None or not player.is_active():
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)
            return
        player.set_volume(level)
        await interaction.response.send_message(f"🔊 Volume set to **{level}**.")

    # -- /loop --

    @app_commands.command(name="loop", description="Set the repeat mode")
    @app_commands.describe(mode="off, track, or queue")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="off", value="off"),
            app_commands.Choice(name="track", value="track"),
            app_commands.Choice(name="queue", value="queue"),
        ]
    )
    async def loop(  # noqa: A001 - name matches the slash command
        self, interaction: discord.Interaction, mode: app_commands.Choice[str]
    ) -> None:
        player = self._player(interaction.guild.id) if interaction.guild else None
        if player is None or not player.is_active():
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)
            return
        player.set_repeat(RepeatMode(mode.value))
        emoji = {"off": "➡️", "track": "🔂", "queue": "🔁"}[mode.value]
        await interaction.response.send_message(f"{emoji} Repeat set to **{mode.value}**.")

    # -- /nowplaying --

    @app_commands.command(name="nowplaying", description="Show details of the current track")
    async def nowplaying(self, interaction: discord.Interaction) -> None:
        player = self._player(interaction.guild.id) if interaction.guild else None
        if player is None or player.current is None:
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)
            return
        track = player.current
        embed = discord.Embed(
            title=f"🎵 {track.title}",
            url=track.url,
            color=discord.Color.brand_red(),
        )
        embed.add_field(name="Duration", value=track.duration_str(), inline=True)
        embed.add_field(name="Channel", value=track.channel or "Unknown", inline=True)
        if track.requester:
            embed.add_field(name="Requested by", value=track.requester.display_name, inline=True)
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        await interaction.response.send_message(embed=embed)

    # -- autocomplete --

    @play.autocomplete("query")
    async def play_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._autocomplete(interaction, current)

    @search.autocomplete("query")
    async def search_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._autocomplete(interaction, current)

    async def _autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        current = current.strip()
        if not current:
            return []
        try:
            results = await asyncio.get_running_loop().run_in_executor(
                None, search_youtube, current, 5
            )
        except Exception:
            return []
        return [
            app_commands.Choice(name=r.title[:100], value=r.url if is_url(current) else r.title)
            for r in results[:5]
        ]

    # -- cleanup --

    async def cog_unload(self) -> None:
        for player in list(self._players.values()):
            await player.disconnect()
        self._players.clear()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Music(bot))


