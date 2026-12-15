"""Entry point: log in, load cogs, start the web control panel."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import discord
from discord.ext import commands

try:
    from aiohttp import web as webmod  # noqa: F401
except ImportError:  # pragma: no cover
    webmod = None  # type: ignore

log = logging.getLogger(__name__)

COGS = ("cogs.music",)

CONFIG_PATH = Path(__file__).resolve().parent / "config.yml"


def load_config() -> dict:
    """Read config.yml next to bot.py. A missing or broken file falls back
    to defaults (safe behaviour: web auth stays on)."""
    try:
        import yaml

        with CONFIG_PATH.open(encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except FileNotFoundError:
        log.warning("%s not found — using defaults", CONFIG_PATH.name)
        return {}
    except Exception as exc:
        log.warning("Could not read %s (%s) — using defaults", CONFIG_PATH.name, exc)
        return {}
    if not isinstance(data, dict):
        log.warning("%s is not a mapping — using defaults", CONFIG_PATH.name)
        return {}
    return data


def config_bool(cfg: dict, key: str, default: bool = True) -> bool:
    """Coerce a config.yml value to bool (accepts true/false, yes/no, on/off, 1/0)."""
    value = cfg.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return default


intents: discord.Intents.default() = discord.Intents.default()


class DiniBot(commands.Bot):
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

        cfg = load_config()
        if not config_bool(cfg, "web_panel_enabled", True):
            log.info("web_panel_enabled is off in %s — web panel disabled", CONFIG_PATH.name)
            return
        auth_enabled = config_bool(cfg, "web_token_auth", True)

        host = os.getenv("WEB_HOST", "0.0.0.0")
        port = int(os.getenv("WEB_PORT", "8080"))

        if auth_enabled:
            token = os.getenv("WEB_TOKEN", "").strip()
            if not token:
                log.warning("WEB_TOKEN not set — refusing to start the web panel (set it in .env)")
                return
        else:
            token = None
            log.warning(
                "web_token_auth is off in %s — the panel at http://%s:%d runs WITHOUT token auth "
                "(Discord account linking still applies)",
                CONFIG_PATH.name,
                host,
                port,
            )

        client_secret = os.getenv("DISCORD_CLIENT_SECRET", "").strip()
        if not client_secret:
            log.warning(
                "DISCORD_CLIENT_SECRET not set — refusing to start the web panel "
                "(Discord account linking needs it; see .env.example)"
            )
            return

        import web as webmod_app

        app = webmod_app.build_app(
            self,
            token,
            client_id=str(self.user.id),
            client_secret=client_secret,
            session_path=webmod_app.SESSIONS_FILE,
        )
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

    bot = DiniBot()

    @bot.event
    async def on_ready() -> None:
        log.info("Logged in as %s (%s)", bot.user, bot.user.id)

    try:
        bot.run(token, reconnect=True)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
