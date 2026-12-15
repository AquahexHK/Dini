"""Entry point: log in, load cogs, start the web control panel."""

from __future__ import annotations

import logging
import os

import discord
from discord.ext import commands

try:
    from aiohttp import web as webmod  # noqa: F401
except ImportError:  # pragma: no cover
    webmod = None  # type: ignore

log = logging.getLogger(__name__)

COGS = ("cogs.music",)

intents: discord.Intents.default() = discord.Intents.default()


class DCMusicBot(commands.Bot):
    def __init__(self) -> None:
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            help_command=None,
            status=discord.Status.online,
            activity=discord.Activity(type=discord.ActivityType.listening, name="/play"),
        )
        self.web_runner: "webmod.AppRunner | None" = None

    async def setup_hook(self) -> None:
        for cog in COGS:
            await self.load_extension(cog)
            log.info("Loaded extension %s", cog)

        guild_id = os.getenv("GUILD_ID", "").strip()
        try:
            if guild_id:
                synced = await self.tree.sync(guild=discord.Object(id=int(guild_id)))
                log.info("Slash commands synced to guild %s (%d commands)", guild_id, len(synced))
            else:
                synced = await self.tree.sync()
                log.info("Slash commands synced globally (%d commands; may take up to an hour to appear)", len(synced))
        except discord.HTTPException as exc:
            # Rate limits or transient API hiccups must not kill the bot.
            log.warning("Slash command sync failed (continuing anyway): %s", exc)

        await self.start_web()

    async def start_web(self) -> None:
        """Start the aiohttp control panel on the bot's event loop."""
        if webmod is None:
            log.warning("aiohttp not installed — web panel disabled (pip install aiohttp)")
            return

        token = os.getenv("WEB_TOKEN", "").strip()
        if not token:
            log.warning("WEB_TOKEN not set — refusing to start the web panel (set it in .env)")
            return

        import web as webmod_app

        host = os.getenv("WEB_HOST", "0.0.0.0")
        port = int(os.getenv("WEB_PORT", "8080"))

        app = webmod_app.build_app(self, token)
        runner = webmod.AppRunner(app)
        await runner.setup()
        site = webmod.TCPSite(runner, host, port)
        await site.start()
        self.web_runner = runner
        log.info("Web control panel listening on http://%s:%d", host, port)

    async def close(self) -> None:
        if self.web_runner is not None:
            await self.web_runner.cleanup()
            self.web_runner = None
        await super().close()


def main() -> None:
    from dotenv import load_dotenv

    load_dotenv()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )

    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise SystemExit("DISCORD_TOKEN is not set. Copy .env.example to .env and fill it in.")

    bot = DCMusicBot()

    @bot.event
    async def on_ready() -> None:
        log.info("Logged in as %s (%s)", bot.user, bot.user.id)

    try:
        bot.run(token, reconnect=True)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
