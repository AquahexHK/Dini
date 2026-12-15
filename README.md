a vibe coded music bot

installation step

```
git clone https://github.com/AquahexHK/dcmusic.git
cd dcmusic
python -m venv .venv
.venv/bin/pip install -r requirements.txt
chmod +x start
```

The default port for web control panel is 8443 and it can be changed in .env

The web panel can be turned off entirely in `config.yml` (`web_panel_enabled`, default `true`) — the bot then runs on Discord commands only and opens no port.

Web panel token auth can be toggled in `config.yml` (`web_token_auth`, default `true`). Turning it off removes the token login — keep `WEB_HOST` local if you do.

The panel also requires linking a Discord account (OAuth2): set `DISCORD_CLIENT_SECRET` in `.env` and add your panel's callback URL (e.g. `http://localhost:8080/auth/callback`) under **OAuth2 → Redirects** in the [Discord developer portal](https://discord.com/developers/applications). Linked users only see servers they share with the bot; sessions persist in `.panel_sessions.json`.

Playlists are supported: paste a `youtube.com/playlist?list=...` link into `/play` or the panel's Add URL and every video gets queued. (`watch?v=...&list=...` links still play just the single video.)
