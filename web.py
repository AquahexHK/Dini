"""Self-contained web control panel for Dini.

Serves a single HTML page (vanilla JS, no external assets) plus a JSON API
that drives the Music cog's players. API calls require a bearer token unless
``web_token_auth`` is disabled in config.yml, and a linked Discord session
on top of that: users only ever see servers they share with the bot.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
from collections import OrderedDict
from pathlib import Path
from typing import Optional

import aiohttp
import discord
from aiohttp import web
from yarl import URL

from player import (
    MusicPlayer,
    RepeatMode,
    Track,
    fetch_playlist,
    is_playlist_url,
    is_url,
    resolve_stream,
    search_youtube,
)

log = logging.getLogger(__name__)

# --- Discord OAuth2 account linking ---------------------------------------
OAUTH_AUTHORIZE_URL = "https://discord.com/oauth2/authorize"
OAUTH_TOKEN_URL = "https://discord.com/api/oauth2/token"
DISCORD_API = "https://discord.com/api/v10"
SESSION_COOKIE = "dini_session"
OAUTH_STATE_COOKIE = "dini_oauth_state"
SESSION_MAX_AGE = 30 * 24 * 3600  # linked sessions last 30 days
SESSIONS_FILE = Path(__file__).resolve().parent / ".panel_sessions.json"
# How many YouTube results one web search returns. yt-dlp's `ytsearchN`
# prefix needs an explicit N, so this is the practical "show all" cap; the
# panel renders them in a scrollable list.
WEB_SEARCH_LIMIT = 25

# --- Lyrics (lrclib.net) ------------------------------------------------------
# Free/open lyrics database. Their docs ask clients to identify themselves
# via the User-Agent and to keep request rates modest; we look a track up
# once and cache the result in memory, so that's never a concern.
LRCLIB_GET = "https://lrclib.net/api/get"
LRCLIB_SEARCH = "https://lrclib.net/api/search"
LRCLIB_UA = "Dini-Music-Panel/1.0 (Discord music bot web panel)"
LRCLIB_TIMEOUT = 8.0  # seconds for the whole upstream lookup
LYRICS_CACHE_MAX = 256  # tracks kept in the LRU cache
# Cache: track URL -> payload dict ("no lyrics" misses are cached too, so
# reopening a lyric-less track doesn't hammer lrclib). LRU-ordered.
_lyrics_cache: "OrderedDict[str, dict]" = OrderedDict()


class SessionStore:
    """Linked Discord sessions, persisted as JSON so they survive restarts.

    Maps a random session id (the browser cookie value) to the linked user's
    profile and the guild ids they were a member of at link time.
    """

    def __init__(self, path: "str | Path" = SESSIONS_FILE) -> None:
        self.path = Path(path)
        self._sessions: dict = {}
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception as exc:
            log.warning("Could not read %s (%s) — starting with no sessions", self.path.name, exc)
            return
        if isinstance(data, dict):
            self._sessions = {str(k): v for k, v in data.items() if isinstance(v, dict)}

    def _save(self) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(self._sessions), encoding="utf-8")
            os.chmod(tmp, 0o600)  # sessions grant panel access
            tmp.replace(self.path)
        except Exception as exc:
            log.warning("Could not save %s: %r", self.path.name, exc)

    def get(self, session_id: str) -> Optional[dict]:
        return self._sessions.get(session_id)

    def create(self, user: dict, guild_ids: "list[str]") -> str:
        session_id = secrets.token_urlsafe(32)
        self._sessions[session_id] = {"user": user, "guild_ids": [str(g) for g in guild_ids]}
        self._save()
        return session_id

    def delete(self, session_id: str) -> None:
        if self._sessions.pop(session_id, None) is not None:
            self._save()

HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#fef7ff">
<title>Dini — control panel</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Google+Sans:wght@400;500;700&display=swap" media="print" onload="this.media='all'">
<script>
// Material Design 3 theme bootstrap: derives a full M3 color scheme from the
// saved accent color and applies it before first paint (no flash of wrong
// colors). Exposed as window.dcmTheme for the settings dialog.
window.dcmTheme=(function(){
  // Approximate M3 tonal palette: tone -> [HSL lightness, saturation factor].
  // Calibrated against the M3 baseline purple palette (#6750A4 = tone 40).
  const TONES=[[10,.182,2.9],[20,.282,1.7],[30,.380,1.26],[40,.478,1],[50,.575,.86],[60,.686,.74],[70,.794,.63],[80,.867,.44],[90,.933,.39],[95,.965,.15],[100,1,0]];
  const clamp=(v,a,b)=>Math.max(a,Math.min(b,v));
  function hsl(h,s,l){return 'hsl('+Math.round(h)+','+(clamp(s,0,1)*100).toFixed(1)+'%,'+(l*100).toFixed(1)+'%)';}
  function tone(h,s,t){
    for(let i=0;i<TONES.length;i++){const r=TONES[i];if(r[0]===t)return hsl(h,s*r[2],r[1]);}
    return hsl(h,s,.5);
  }
  function hexToHueSat(hex){
    const m=/^#?([0-9a-f]{6})$/i.exec(String(hex||'').trim());
    if(!m)return [256,.35];
    const n=parseInt(m[1],16),r=(n>>16&255)/255,g=(n>>8&255)/255,b=(n&255)/255;
    const mx=Math.max(r,g,b),mn=Math.min(r,g,b),d=mx-mn,l=(mx+mn)/2;
    let h=0,s=0;
    if(d>0){
      s=l<.5?d/(mx+mn):d/(2-mx-mn);
      if(mx===r)h=(g-b)/d+(g<b?6:0);
      else if(mx===g)h=(b-r)/d+2;
      else h=(r-g)/d+4;
      h*=60;
    }
    return [h,s];
  }
  let accent=localStorage.getItem('dini_accent')||localStorage.getItem('dcmusic_accent')||'#6750A4';
  let mode=localStorage.getItem('dini_theme')||localStorage.getItem('dcmusic_theme')||'system';
  function apply(hex,themeMode){
    if(hex)accent=hex;
    if(themeMode)mode=themeMode;
    const el=document.documentElement;
    const dark=mode==='dark'||(mode!=='light'&&window.matchMedia('(prefers-color-scheme: dark)').matches);
    el.dataset.theme=dark?'dark':'light';
    el.style.colorScheme=dark?'dark':'light';
    const hv=hexToHueSat(accent),h=hv[0],s=clamp(hv[1],.14,.62);
    const t3=(h+60)%360; // M3 tertiary hue is a +60deg rotation
    const set=(k,v)=>el.style.setProperty('--md-'+k,v);
    if(dark){
      set('primary',tone(h,s,80));set('on-primary',tone(h,s,20));
      set('primary-container',tone(h,s*.75,30));set('on-primary-container',tone(h,s,90));
      set('secondary',hsl(h,s*.32,.80));set('on-secondary',hsl(h,s*.30,.16));
      set('secondary-container',tone(h,s*.5,30));set('on-secondary-container',tone(h,s*.3,90));
      set('tertiary',tone(t3,s*.6,80));set('tertiary-container',tone(t3,s*.4,30));set('on-tertiary-container',tone(t3,s*.3,90));
      set('error','#f2b8b5');set('on-error','#601410');set('error-container','#8c1d18');set('on-error-container','#f9dedc');
      set('surface',hsl(h,clamp(s*.14,.02,.14),.095));set('on-surface',hsl(h,.06,.90));
      set('surface-variant',hsl(h,clamp(s*.12,.03,.16),.28));set('on-surface-variant',hsl(h,.08,.78));
      set('surface-container',hsl(h,clamp(s*.12,.02,.14),.135));set('surface-container-high',hsl(h,clamp(s*.12,.02,.14),.175));
      set('outline',hsl(h,.06,.55));set('outline-variant',hsl(h,.06,.30));
      set('inverse-surface',hsl(h,clamp(s*.10,.02,.12),.90));set('inverse-on-surface',hsl(h,.05,.18));set('inverse-primary',tone(h,s,40));
      set('ok','#6dd58c');set('warn','#ffb95e');
    }else{
      set('primary',tone(h,s,40));set('on-primary','#ffffff');
      set('primary-container',tone(h,s*.39,90));set('on-primary-container',tone(h,s,10));
      set('secondary',hsl(h,s*.32,.42));set('on-secondary','#ffffff');
      set('secondary-container',tone(h,s*.20,90));set('on-secondary-container',tone(h,s*.4,20));
      set('tertiary',tone(t3,s*.55,.45));set('tertiary-container',tone(t3,s*.22,90));set('on-tertiary-container',tone(t3,s*.35,15));
      set('error','#b3261e');set('on-error','#ffffff');set('error-container','#f9dedc');set('on-error-container','#410e0b');
      set('surface',hsl(h,clamp(s*.14,.02,.14),.985));set('on-surface',hsl(h,.10,.11));
      set('surface-variant',hsl(h,clamp(s*.18,.03,.20),.90));set('on-surface-variant',hsl(h,.10,.30));
      set('surface-container',hsl(h,clamp(s*.14,.02,.14),.962));set('surface-container-high',hsl(h,clamp(s*.14,.02,.14),.94));
      set('outline',hsl(h,.08,.52));set('outline-variant',hsl(h,.10,.80));
      set('inverse-surface',hsl(h,clamp(s*.08,.02,.10),.20));set('inverse-on-surface',hsl(h,.04,.95));set('inverse-primary',tone(h,s*.55,80));
      set('ok','#146c2e');set('warn','#8c5000');
    }
    const meta=document.querySelector('meta[name=theme-color]');
    if(meta)meta.setAttribute('content',dark?hsl(h,.08,.095):hsl(h,.08,.985));
  }
  // Follow OS theme changes while in "system" mode.
  try{
    window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change',()=>{
      if(((localStorage.getItem('dini_theme')||localStorage.getItem('dcmusic_theme'))||'system')==='system')apply(null,null);
    });
  }catch(e){}
  // navbar layout is applied before first paint too (no bottom-bar flash)
  try{document.documentElement.dataset.layout=localStorage.getItem('dini_layout')==='navbar'?'navbar':'menu';}catch(e){}
  apply(null,null);
  return {apply:apply};
})();
</script>
<style>
/* ================= Material Design 3 =================
   Color roles come from window.dcmTheme (set as inline --md-* vars on
   <html>); the blocks below are no-JS fallbacks using the M3 baseline
   purple palette. Components follow M3: pill buttons, 12dp cards,
   state layers, tonal elevation, Roboto type scale. */
:root{
  color-scheme:light;
  --md-primary:#6750a4;--md-on-primary:#ffffff;
  --md-primary-container:#eaddff;--md-on-primary-container:#21005d;
  --md-secondary:#625b71;--md-on-secondary:#ffffff;
  --md-secondary-container:#e8def8;--md-on-secondary-container:#1d192b;
  --md-tertiary:#7d5260;--md-tertiary-container:#ffd8e4;--md-on-tertiary-container:#31111d;
  --md-error:#b3261e;--md-on-error:#ffffff;
  --md-error-container:#f9dedc;--md-on-error-container:#410e0b;
  --md-surface:#fef7ff;--md-on-surface:#1d1b20;
  --md-surface-variant:#cac4d0;--md-on-surface-variant:#49454f;
  --md-surface-container:#f5eff7;--md-surface-container-high:#ece6f0;
  --md-outline:#79747e;--md-outline-variant:#cac4d0;
  --md-inverse-surface:#322f35;--md-inverse-on-surface:#f5eff7;--md-inverse-primary:#d0bcff;
  --md-ok:#146c2e;--md-warn:#8c5000;
  --md-e1:0 1px 2px rgba(0,0,0,.30),0 1px 3px 1px rgba(0,0,0,.10);
  --md-e2:0 1px 2px rgba(0,0,0,.30),0 2px 6px 2px rgba(0,0,0,.15);
  --md-font:'Google Sans',system-ui,-apple-system,'Segoe UI',sans-serif;
}
:root[data-theme=dark]{
  color-scheme:dark;
  --md-primary:#d0bcff;--md-on-primary:#381e72;
  --md-primary-container:#4f378b;--md-on-primary-container:#eaddff;
  --md-secondary:#cbc2db;--md-on-secondary:#332d41;
  --md-secondary-container:#4a4458;--md-on-secondary-container:#e8def8;
  --md-tertiary:#efb8c8;--md-tertiary-container:#4d2532;--md-on-tertiary-container:#ffd8e4;
  --md-error:#f2b8b5;--md-on-error:#601410;
  --md-error-container:#8c1d18;--md-on-error-container:#f9dedc;
  --md-surface:#141218;--md-on-surface:#e6e0e9;
  --md-surface-variant:#49454f;--md-on-surface-variant:#cac4d0;
  --md-surface-container:#211f26;--md-surface-container-high:#2b2930;
  --md-outline:#938f99;--md-outline-variant:#49454f;
  --md-inverse-surface:#e6e0e9;--md-inverse-on-surface:#322f35;--md-inverse-primary:#6750a4;
  --md-ok:#6dd58c;--md-warn:#ffb95e;
  --md-e1:0 1px 3px rgba(0,0,0,.5),0 1px 2px rgba(0,0,0,.3);
  --md-e2:0 2px 6px rgba(0,0,0,.5),0 1px 2px rgba(0,0,0,.3);
}
*{box-sizing:border-box}
body{margin:0;background:var(--md-surface);color:var(--md-on-surface);font:400 14px/20px var(--md-font);letter-spacing:.2px;min-height:100vh}
/* -- ambient color wash: soft radial gradients pinned behind everything so
   the frosted-glass surfaces below have something colorful to blur (on a
   flat background backdrop-filter is a no-op). Uses theme vars, so it
   follows the accent + light/dark mode automatically. -- */
body::before{content:'';position:fixed;inset:0;z-index:-1;pointer-events:none;background:radial-gradient(900px 620px at 8% -10%,color-mix(in srgb,var(--md-primary-container) 60%,transparent),transparent 65%),radial-gradient(820px 560px at 102% 10%,color-mix(in srgb,var(--md-tertiary-container) 45%,transparent),transparent 65%),radial-gradient(920px 700px at 45% 115%,color-mix(in srgb,var(--md-secondary-container) 50%,transparent),transparent 65%)}
::selection{background:var(--md-primary-container);color:var(--md-on-primary-container)}
:focus-visible{outline:2px solid var(--md-primary);outline-offset:2px}
.mut{color:var(--md-on-surface-variant)}
.hide{display:none!important}
[hidden]{display:none!important}

/* -- top app bar -- */
.appbar{position:sticky;top:0;z-index:20;display:flex;align-items:center;gap:12px;min-height:64px;padding:10px 20px;background:color-mix(in srgb,var(--md-surface) 78%,transparent);backdrop-filter:blur(16px) saturate(1.5);-webkit-backdrop-filter:blur(16px) saturate(1.5)}
.appbar .spacer{flex:1}

/* -- status chip (assist chip): dead-center of the app bar, full pill -- */
.chip{display:inline-flex;align-items:center;gap:8px;height:32px;padding:0 14px;border:1px solid var(--md-outline-variant);border-radius:999px;font-size:13px;line-height:1;color:var(--md-on-surface-variant);white-space:nowrap}
.chip .dot{width:8px;height:8px;border-radius:50%;background:var(--md-on-surface-variant);flex:none}
#conn{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);max-width:46vw;overflow:hidden}
#conn b{font-weight:500;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#conn.on .dot{background:var(--md-ok)}#conn.on b{color:var(--md-ok)}
#conn.off .dot{background:var(--md-error)}#conn.off b{color:var(--md-error)}
#conn.idle .dot{background:var(--md-warn)}#conn.idle b{color:var(--md-warn)}

/* -- appbar right side: gear button + profile avatar -- */
.icobtn{width:40px;height:40px;flex:none;padding:0;border:0;border-radius:999px;background:transparent;color:var(--md-on-surface-variant);transition:background .15s,color .15s}
.icobtn svg{width:22px;height:22px;fill:currentColor}
.icobtn.on{background:var(--md-secondary-container);color:var(--md-on-secondary-container)}
.profwrap{position:relative;flex:none}
.profbtn{width:34px;height:34px;padding:0;border:0;border-radius:50%;background:var(--md-surface-container-high);color:var(--md-on-surface-variant);overflow:hidden}
.profbtn img{width:100%;height:100%;object-fit:cover;border-radius:50%}
.profbtn svg{width:20px;height:20px;fill:currentColor}
.proftip{position:absolute;top:calc(100% + 8px);right:0;z-index:70;display:flex;align-items:center;gap:10px;padding:8px 14px 8px 8px;background:color-mix(in srgb,var(--md-surface-container) 90%,transparent);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);border:1px solid var(--md-outline);border-radius:14px;box-shadow:var(--md-e2);opacity:0;transform:translateY(-4px);pointer-events:none;transition:opacity .15s,transform .15s;white-space:nowrap}
.proftip img{width:36px;height:36px;border-radius:50%;object-fit:cover;flex:none}
.proftip .nm{display:grid;gap:1px}
.proftip b{font-size:14px;line-height:18px;font-weight:500}
.proftip .un{font-size:12px;line-height:16px;color:var(--md-on-surface-variant)}
.profwrap.linked:hover .proftip,.profwrap.linked:focus-within .proftip,.profwrap.open .proftip{opacity:1;transform:none;pointer-events:auto}

/* -- overlay dialogs (settings + queue + search sheets) --
   the sheet centres itself with margin:auto and sizes to its content: a longer
   result list simply grows the dialog, which re-centres on every change — no
   inner scroller, nothing gets trapped behind a scrollbar. margin:auto is
   safe centring: while the sheet fits it floats in the middle, and once it
   outgrows the viewport the margins collapse to 0 and the overlay scrolls it
   from the top (plain align-items:center would clip the top instead).
   height:var(--vvp,auto): phone keyboards draw over fixed elements instead of
   shrinking the layout viewport (Chrome/Android keeps it at full height), so a
   plain inset:0 overlay grows behind the keys and the results load out of
   sight. While a keyboard is up JS pins --vvp to the visual viewport — the
   strip actually visible above the keys — so the sheet resizes inside the
   visible area. auto = the old full-viewport stretch everywhere else. */
.ovl{position:fixed;inset:0;height:var(--vvp,auto);z-index:90;display:flex;padding:24px 16px;overflow:auto;overscroll-behavior:contain;background:color-mix(in srgb,var(--md-surface) 55%,transparent);backdrop-filter:blur(10px) saturate(1.2);-webkit-backdrop-filter:blur(10px) saturate(1.2)}
.sheet{width:min(600px,100%);margin:auto;display:grid;gap:16px;background:color-mix(in srgb,var(--md-surface-container) 84%,transparent);backdrop-filter:blur(24px);-webkit-backdrop-filter:blur(24px);border:1px solid color-mix(in srgb,var(--md-outline) 25%,transparent);border-radius:28px;padding:22px;box-shadow:var(--md-e2)}
.ovl:not(.hide) .sheet{animation:setdrop .22s cubic-bezier(.2,0,0,1)}
@keyframes setdrop{from{opacity:0;transform:translateY(-14px) scale(.98)}to{opacity:1;transform:none}}
.sheet-head{display:flex;align-items:center;justify-content:space-between;padding:0 4px}
.sheet-head h2{margin:0;font-size:22px;line-height:28px;font-weight:400}
#settings .card{background:color-mix(in srgb,var(--md-surface-container-high) 55%,transparent);box-shadow:none}
/* the search sheet (navbar layout) hosts the search card the same flatter way:
   the sheet head already carries the title, so the card's own heading steps aside */
#search-ovl .card{background:color-mix(in srgb,var(--md-surface-container-high) 55%,transparent);box-shadow:none}
#search-ovl .card>h2{display:none}
/* the search sheet sizes to its content on the width axis too: long titles and
   channel names grow the dialog instead of being squeezed into a fixed 600px
   column with ellipses. fit-content grows to the longest text and stops at the
   viewport edge (max-width:100%), where the shrinkable .res>div column takes
   over and truncates again; the 600px floor (full-bleed on phones) keeps short
   results looking like the old dialog. margin:auto re-centres at every width.
   the marquee's hidden second copy is display:none until .roll lands, so it
   never doubles the sheet's intrinsic width */
#search-ovl .sheet{width:fit-content;min-width:min(600px,100%);max-width:100%}
/* the settings cards are reparented between the overlay sheet and the navbar's
   settings page; the wrapper needs its own grid so the cards keep a 16px gap —
   otherwise they stack flush and read as overlapping */
#settings-body{display:grid;gap:16px}
#search-body{display:grid;gap:16px}

/* -- confirm dialogues (M3: dark scrim + elevated card, 28px radius) -- */
#dlg-ovl{position:fixed;inset:0;z-index:95;display:flex;align-items:center;justify-content:center;padding:24px;background:color-mix(in srgb,#000 40%,transparent)}
.dlg{width:min(560px,100%);background:color-mix(in srgb,var(--md-surface-container-high) 90%,transparent);backdrop-filter:blur(24px);-webkit-backdrop-filter:blur(24px);border:1px solid color-mix(in srgb,var(--md-outline) 25%,transparent);border-radius:28px;padding:24px;box-shadow:var(--md-e2)}
#dlg-ovl:not(.hide) .dlg{animation:dlgpop .2s cubic-bezier(.2,0,0,1)}
@keyframes dlgpop{from{opacity:0;transform:scale(.92)}to{opacity:1;transform:none}}
.dlg h2{margin:0;font-size:24px;line-height:32px;font-weight:400;color:var(--md-on-surface)}
.dlg p{margin:16px 0 0;font-size:14px;line-height:20px;color:var(--md-on-surface-variant)}
.dlg-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:24px}
/* M3 text buttons: no border, 12px side padding; destructive = error colour */
.dlg-act{border:0;padding:0 12px;color:var(--md-on-surface-variant)}
.dlg-act.danger{color:var(--md-error)}
.dlg-act.danger:active{background:color-mix(in srgb,var(--md-error) 12%,transparent)}

/* -- layout & cards -- */
main{max-width:1000px;margin:0 auto;padding:20px 20px 56px}
/* search tab: the island floats in the middle of the viewport (main's auto
   margins already centre it horizontally). min-height — not height — so a long
   result list grows the page and scrolls from the top instead of clipping.
   dvh re-computes on every resize, so the island re-centres automatically
   (vh line kept as the fallback for engines without dynamic viewport units) */
body.tab-search main{display:flex;flex-direction:column;justify-content:center;min-height:calc(100vh - 64px);min-height:calc(100dvh - 64px)}
.tabpanel{display:grid;gap:16px}
.card{background:color-mix(in srgb,var(--md-surface-container) 75%,transparent);backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px);border-radius:12px;padding:18px 20px;box-shadow:var(--md-e1)}
.card h2{margin:0 0 12px;font-size:14px;line-height:20px;font-weight:500;letter-spacing:.1px;color:var(--md-on-surface-variant)}
.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
/* search row: fluid input + square icon buttons (Search / Add URL) */
#q{flex:1;min-width:220px}
.sqbtn{width:40px;padding:0;border-radius:12px;flex:none}
.sqbtn svg{width:20px;height:20px;fill:currentColor}

/* -- buttons (M3: pill, label-large, state layers) -- */
button{display:inline-flex;align-items:center;justify-content:center;gap:8px;height:40px;padding:0 20px;border:1px solid color-mix(in srgb,var(--md-outline) 35%,transparent);border-radius:999px;background:transparent;color:var(--md-primary);font:500 14px/20px var(--md-font);letter-spacing:.1px;cursor:pointer;white-space:nowrap;transition:background .15s,box-shadow .15s,border-color .15s,color .15s;-webkit-tap-highlight-color:transparent}
/* press-only state layer: a soft on-surface wash fades in while held and back
   out on release (no hover state anywhere); the base transition above animates it */
button:active{background:color-mix(in srgb,var(--md-on-surface) 12%,transparent)}
button:disabled{opacity:.38;cursor:not-allowed;background:transparent;box-shadow:none}
button.primary{background:var(--md-primary);border-color:transparent;color:var(--md-on-primary)}
button.primary:active{background:color-mix(in srgb,var(--md-primary) 86%,var(--md-on-primary))}
button.primary:disabled{background:var(--md-on-surface);color:var(--md-surface-container);opacity:.38}
button.tonal{background:var(--md-secondary-container);border-color:transparent;color:var(--md-on-secondary-container)}
button.tonal:active{background:color-mix(in srgb,var(--md-secondary-container) 80%,var(--md-on-secondary-container))}
button.danger{color:var(--md-error);border-color:color-mix(in srgb,var(--md-error) 35%,transparent)}
button.danger:active{background:color-mix(in srgb,var(--md-error) 12%,transparent)}

/* -- text fields & selects (M3 outlined) -- */
input:not([type=range]),select{height:40px;padding:0 14px;border:1px solid var(--md-outline);border-radius:8px;background:transparent;color:var(--md-on-surface);font:400 14px/20px var(--md-font);letter-spacing:.2px;transition:border-color .15s,box-shadow .15s}
input::placeholder{color:var(--md-on-surface-variant);opacity:.9}
input:not([type=range]):hover,select:hover{border-color:var(--md-on-surface-variant)}
input:not([type=range]):focus,select:focus{outline:none;border-color:var(--md-primary);box-shadow:inset 0 0 0 1px var(--md-primary)}
select{cursor:pointer}
select.on{border-color:var(--md-primary);color:var(--md-primary)}
input[type=range]{accent-color:var(--md-primary);height:20px;padding:0;border:0;background:transparent;cursor:pointer}
input[type=color]{width:48px;height:40px;padding:3px;border:1px solid var(--md-outline);border-radius:8px;background:transparent;cursor:pointer}

/* -- now playing: hero card with ambient glass art -- */
/* content sits slightly inset vertically: the block gaps below are tightened (14->10px,
   -12px total) and this padding compensates (+12px), so the island keeps its height and
   the content stays vertically centered */
.np{position:relative;overflow:hidden;padding:24px 20px}
/* the art's own image, blown up and blurred behind the card (glass tint) */
.np::before{content:'';position:absolute;inset:-48px;background-image:var(--art,none);background-size:cover;background-position:center;filter:blur(52px) saturate(1.35) brightness(1.12);opacity:0;transition:opacity .5s;pointer-events:none}
.np.art-on::before{opacity:.55}
.np>*{position:relative}
.art{position:relative;aspect-ratio:16/9;border-radius:16px;overflow:hidden;background:var(--md-surface-container-high);box-shadow:var(--md-e1);display:flex;align-items:center;justify-content:center}
.art img{width:100%;height:100%;object-fit:cover;display:block}
/* slightly brighter rim so the pane reads as glass */
.art::after{content:'';position:absolute;inset:0;border-radius:16px;box-shadow:inset 0 0 0 1px color-mix(in srgb,#fff 22%,transparent),inset 0 1px 0 color-mix(in srgb,#fff 18%,transparent);pointer-events:none}
.art .ph{width:64px;height:64px;fill:color-mix(in srgb,var(--md-on-surface) 22%,transparent)}
.np .meta{margin-top:10px;min-width:0}
.np .title{font-size:20px;line-height:26px;font-weight:500;overflow:hidden;white-space:nowrap}
/* rolling (marquee) text: two copies scroll seamlessly when the text overflows (JS adds .roll).
   Shared by the now-playing title (#ntitle) and long channel names in search results (.rs-ch). */
.rollable .mt{display:inline-flex;gap:40px}
.rollable .mt>span{flex:none}
/* hide the loop copy while not rolling, so short text doesn't show twice */
.rollable:not(.roll) .mt>span[aria-hidden="true"]{display:none}
.rollable.roll .mt{animation:marq var(--rolldur,12s) linear infinite;will-change:transform}
@keyframes marq{to{transform:translateX(var(--roll,-50%))}}
.np .sub{color:var(--md-on-surface-variant);font-size:13px;margin-top:4px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* icon-only transport row */
.transport{display:flex;align-items:center;justify-content:center;gap:16px;margin-top:10px}
.tp{width:44px;height:44px;padding:0;border:0;border-radius:999px;background:transparent;color:var(--md-on-surface-variant);position:relative}
.tp svg{width:24px;height:24px;fill:currentColor}
.tp:disabled{opacity:.32;cursor:not-allowed;background:transparent}
.tp.on{color:var(--md-primary)}
.tp.danger:active:not(:disabled){background:color-mix(in srgb,var(--md-error) 12%,transparent);color:var(--md-error)}
.tp .badge{position:absolute;top:3px;right:1px;font-size:9px;line-height:1;font-weight:700;letter-spacing:.2px;color:var(--md-on-primary);background:var(--md-primary);border-radius:999px;padding:2px 4px;display:none}
.tp.all .badge{display:block}
.pp{width:62px;height:62px;padding:0;border:0;border-radius:50%;background:var(--md-primary);color:var(--md-on-primary);box-shadow:var(--md-e1)}
.pp svg{width:28px;height:28px;fill:currentColor}
.pp:active{background:color-mix(in srgb,var(--md-primary) 86%,var(--md-on-primary))}
/* volume row */
.volrow{display:flex;flex-wrap:wrap;align-items:center;gap:12px;margin-top:10px}
.volrow>svg{width:20px;height:20px;fill:var(--md-on-surface-variant);flex:none}
.volrow input[type=range]{flex:1;min-width:80px}
.volrow .qpill{flex:none}
/* -- lyrics island (toggled by the button in the volume row) -- */
.lyrtog{display:inline-flex;align-items:center;justify-content:center;width:32px;height:32px;padding:0;border:0;border-radius:10px;background:var(--md-surface-container-high);color:var(--md-on-surface-variant);cursor:pointer;flex:none;transition:background .15s,color .15s}
.lyrtog svg{width:18px;height:18px;fill:currentColor}
.lyrtog.on{background:var(--md-secondary-container);color:var(--md-on-secondary-container)}
/* while open on the player tab, main widens so the np card keeps its width */
body.lyr-on.tab-player main{max-width:1500px}
.lyr{display:flex;flex-direction:column;min-height:0;overflow:hidden}
.lyr-head{display:flex;align-items:center;gap:8px;margin-bottom:6px}
.lyr-head h2{margin:0;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.lyr-head .icobtn{width:32px;height:32px}
.lyr-head .icobtn svg{width:18px;height:18px}
.lyr-body{position:relative;flex:1;min-height:0;overflow-y:auto;overscroll-behavior:contain;padding-right:4px}
/* lines double as seek buttons; .cur is the line being sung right now */
.ll{display:block;width:100%;text-align:left;border:0;border-radius:8px;background:transparent;color:var(--md-on-surface-variant);font:400 14px/1.6 var(--md-font);padding:5px 8px;cursor:pointer;transition:background .15s,color .15s}
.ll.cur{color:var(--md-primary);font-weight:600;background:color-mix(in srgb,var(--md-primary) 10%,transparent)}
.ll-note{margin:0;padding:6px 8px;color:var(--md-on-surface-variant);font-size:14px;line-height:1.6}
.ll-plain{margin:0;padding:4px 8px;color:var(--md-on-surface);font-size:14px;line-height:1.7;white-space:pre-wrap}
/* shimmer while /api/lyrics is in flight */
.lyr-skel{height:14px;margin:8px;border-radius:6px;background:color-mix(in srgb,var(--md-on-surface) 8%,transparent);animation:lyrpulse 1.2s ease-in-out infinite}
@keyframes lyrpulse{50%{opacity:.4}}
@media(min-width:900px){
  body.lyr-on.tab-player #page-player{grid-template-columns:minmax(0,1fr) clamp(320px,30vw,420px);align-items:start}
  .lyr{max-height:calc(100vh - 130px)}
}
@media(max-width:899px){
  /* no room for side-by-side: the island stacks below the card, own scroll */
  .lyr{height:42vh;min-height:240px}
}
/* seek bar: rail + fill + draggable dot (M3 slider-ish) */
.seekrow{display:flex;align-items:center;gap:10px;margin-top:6px}
.seek{flex:1;position:relative;padding:9px 0;cursor:default;touch-action:none}
.seek.seekable{cursor:pointer}
.seek:focus-visible{outline:2px solid var(--md-primary);outline-offset:2px;border-radius:6px}
.seek .rail{position:relative;height:4px;background:var(--md-surface-variant);border-radius:2px}
.seek .rail>i{position:absolute;left:0;top:0;display:block;height:100%;width:0;background:var(--md-primary);border-radius:2px;transition:width .45s linear}
.seek .rail>b{position:absolute;top:50%;left:0;width:12px;height:12px;margin:-6px 0 0 -6px;border-radius:50%;background:var(--md-primary);box-shadow:var(--md-e1);transform:scale(0);transition:left .45s linear,transform .15s}
.seek.seekable .rail>b{transform:scale(1)}
.seek.drag .rail>i,.seek.drag .rail>b{transition:none}
.times{flex:none;min-width:86px;text-align:right;color:var(--md-on-surface-variant);font-size:12px;font-variant-numeric:tabular-nums}
.times:empty{display:none}
.ctl-val{color:var(--md-on-surface-variant);font-size:13px;min-width:40px;font-variant-numeric:tabular-nums}
.vc-state{color:var(--md-on-surface-variant);font-size:13px}

/* -- queue table (M3 data table) -- */
.q{max-height:300px;overflow:auto;margin:0 -8px}
.q table{width:100%;border-collapse:collapse;font-size:14px;table-layout:fixed}
.q th:nth-child(1){width:auto}
.q th:nth-child(2){width:56px}
.q th:nth-child(3){width:34%}
.q th:nth-child(4){width:26%}
.q th:nth-child(5){width:44px}
.q th{text-align:left;color:var(--md-on-surface-variant);font-weight:500;font-size:12px;letter-spacing:.4px;padding:6px 8px;border-bottom:1px solid var(--md-outline-variant);position:sticky;top:0;background:color-mix(in srgb,var(--md-surface-container) 85%,transparent);backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px)}
.q td{padding:8px;border-top:1px solid var(--md-outline-variant);vertical-align:middle}
.q tbody tr:first-child td{border-top:0}
.q td:nth-child(2){color:var(--md-on-surface-variant);text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
.q td:nth-child(3),.q td:nth-child(4){overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.qtrack{display:flex;align-items:center;gap:10px}
.qthumb{width:56px;height:32px;object-fit:cover;border-radius:6px;background:var(--md-surface-container-high);flex:none}
.qthumb.ph{display:flex;align-items:center;justify-content:center}
.qthumb.ph::before{content:'♪';color:var(--md-on-surface-variant);opacity:.55;font-size:15px}
.qtitle{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.q td button{height:32px;width:32px;padding:0;border:0;border-radius:999px;color:var(--md-error)}
.q td button:active{background:color-mix(in srgb,var(--md-error) 12%,transparent)}
.q::-webkit-scrollbar{width:8px}
.q::-webkit-scrollbar-thumb{background:var(--md-outline-variant);border-radius:4px}
.q::-webkit-scrollbar-thumb:hover{background:var(--md-outline)}

/* -- chips & pills -- */
.pill{display:inline-flex;align-items:center;height:28px;padding:0 12px;border-radius:8px;background:var(--md-surface-container-high);color:var(--md-on-surface-variant);font-size:13px;font-weight:500}
.pill.on{background:var(--md-primary-container);color:var(--md-on-primary-container)}
/* queue-count pill is a button: opens the queue sheet */
.qpill{display:inline-flex;align-items:center;gap:6px;height:28px;padding:0 12px;border:0;border-radius:8px;background:var(--md-surface-container-high);color:var(--md-on-surface-variant);font:500 13px/20px var(--md-font);cursor:pointer;flex:none;transition:background .15s,color .15s}
.qpill svg{width:16px;height:16px;fill:currentColor;flex:none}
.qpill:active{background:color-mix(in srgb,var(--md-on-surface) 14%,var(--md-surface-container-high))}

/* -- search results (M3 list items) -- the list owns no box of its own: it
   grows with every hit and the surrounding page (menu mode) or the .ovl
   overlay (navbar sheet — the grown sheet itself scrolls there only when it
   outgrows the viewport) does the scrolling, so nothing traps results in a
   fixed-height scroller */
/* the minmax(0,1fr) track keeps a long nowrap title from stretching the row
   past the sheet: an auto track would floor itself at the row's min-content
   (the whole title, since it can't wrap) and push out of the capped dialog —
   with a 0-floored 1fr track the row follows the container and .rt truncates */
.results{display:grid;grid-template-columns:minmax(0,1fr);gap:4px;margin-top:12px}
.res{display:flex;gap:12px;align-items:center;padding:8px;border-radius:12px;transition:background .15s}
.res:active{background:color-mix(in srgb,var(--md-on-surface) 8%,transparent)}
.res>div{flex:1;min-width:0}
.res img{width:84px;height:48px;object-fit:cover;border-radius:8px;background:var(--md-surface-container-high);flex:none}
.res .rt{font-size:15px;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* tap-to-expand: shows the full title at full width (overrides the 1-line rule and the mobile clamp) */
.res .rt.exp{display:block;white-space:normal;-webkit-line-clamp:none;overflow-wrap:break-word;max-width:none}
/* channel · duration row: the channel sits in a shrinkable box, so names that
   don't fit roll (marquee, JS adds .roll) instead of being cut off */
.res .rs{color:var(--md-on-surface-variant);font-size:13px;margin-top:2px;display:flex;gap:6px;align-items:baseline;min-width:0}
.res .rs-ch{min-width:0;overflow:hidden}
.res .rs-d{flex:none}
/* add button: rounded-square icon button ("+"), same on all platforms */
.res button{width:36px;height:36px;padding:0;border-radius:12px;display:inline-flex;align-items:center;justify-content:center;flex:none}
.res button svg{width:20px;height:20px;fill:currentColor}
.res button:disabled{opacity:.55;cursor:default}

/* -- snackbar -- */
#toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%) translateY(8px);max-width:min(560px,92vw);background:color-mix(in srgb,var(--md-inverse-surface) 90%,transparent);backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);color:var(--md-inverse-on-surface);border-radius:8px;padding:13px 16px;font-size:14px;line-height:20px;opacity:0;pointer-events:none;transition:opacity .2s,transform .2s;box-shadow:var(--md-e2);z-index:50}
#toast.show{opacity:1;transform:translateX(-50%) translateY(0)}

/* -- login & link gate (M3 dialog) -- */
#login,#gate{position:fixed;inset:0;background:color-mix(in srgb,var(--md-surface) 55%,transparent);backdrop-filter:blur(10px) saturate(1.2);-webkit-backdrop-filter:blur(10px) saturate(1.2);display:flex;align-items:center;justify-content:center;z-index:100;padding:20px}
#login form,#gate form{background:color-mix(in srgb,var(--md-surface-container) 82%,transparent);backdrop-filter:blur(24px);-webkit-backdrop-filter:blur(24px);border:1px solid color-mix(in srgb,var(--md-outline) 25%,transparent);border-radius:28px;padding:28px 24px 24px;width:min(360px,100%);display:grid;gap:14px;box-shadow:var(--md-e2)}
#login h1,#gate h1{margin:0;font-size:24px;line-height:32px;font-weight:400;text-align:center}
#login h1 .accent,#gate h1 .accent{color:var(--md-primary)}
#login p,#gate p{margin:0;color:var(--md-on-surface-variant);font-size:14px;text-align:center}
#login button,#gate button{width:100%}
#loginerr{color:var(--md-error);font-size:12px;line-height:16px;text-align:center}
#loginerr:empty{display:none}
/* -- linked Discord account card -- */
.linkrow{display:flex;align-items:center;gap:12px}
.linkrow img{width:40px;height:40px;border-radius:50%;flex:none}
.linkrow .who{flex:1;min-width:0}
.linkrow .who b{display:block;font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.linkrow .who span{display:block;font-size:12px;color:var(--md-on-surface-variant);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}

/* -- settings dialog rows -- */
.set-row{display:flex;flex-wrap:wrap;gap:14px;align-items:center;padding:12px 0}
.set-row+.set-row{border-top:1px solid var(--md-outline-variant)}
.set-label{width:70px;flex:none;font-size:13px;font-weight:500;color:var(--md-on-surface-variant)}
.seg{display:inline-flex;border:1px solid var(--md-outline);border-radius:999px;overflow:hidden}
.seg .seg-btn{height:40px;padding:0 18px;border:0;border-radius:0;background:transparent;color:var(--md-on-surface);font:500 14px/20px var(--md-font);cursor:pointer}
.seg .seg-btn+.seg-btn{border-left:1px solid var(--md-outline)}
.seg .seg-btn:active{background:color-mix(in srgb,var(--md-on-surface) 10%,transparent)}
.seg .seg-btn.sel{background:var(--md-secondary-container);color:var(--md-on-secondary-container)}
.seg .seg-btn.sel::before{content:'✓';margin-right:6px;font-size:13px}
.swatches{display:flex;flex-wrap:wrap;gap:12px}
.swatches button{width:36px;height:36px;min-width:0;padding:0;border:0;border-radius:50%;box-shadow:inset 0 0 0 1px rgba(0,0,0,.12);transition:transform .12s}
.swatches button:active{transform:scale(.9)}
.swatches button.sel{outline:2px solid var(--md-on-surface);outline-offset:3px}
.mono{font-family:ui-monospace,'Cascadia Mono','Roboto Mono',monospace;font-size:13px;color:var(--md-on-surface-variant)}
.about{margin:0;color:var(--md-on-surface-variant);font-size:13px;line-height:20px}
.srv{display:flex;align-items:center;gap:6px;font-size:13px;color:var(--md-on-surface-variant)}
.srvpick{position:relative}
.srv-btn{display:flex;align-items:center;gap:8px;height:40px;min-width:170px;max-width:230px;padding:0 10px;border:1px solid var(--md-outline);border-radius:8px;background:transparent;color:var(--md-on-surface);font:400 14px/20px var(--md-font);letter-spacing:.2px;cursor:pointer;transition:border-color .15s,box-shadow .15s}
.srv-btn:hover{border-color:var(--md-on-surface-variant)}
.srv-btn.open{border-color:var(--md-primary);box-shadow:inset 0 0 0 1px var(--md-primary)}
.srv-label{flex:1;text-align:left;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.caret{font-size:11px;color:var(--md-on-surface-variant)}
.gico-wrap{display:flex;flex:none}
.gico{width:24px;height:24px;border-radius:6px;object-fit:cover;flex:none}
.gico.ini{display:inline-flex;align-items:center;justify-content:center;background:var(--md-primary-container);color:var(--md-on-primary-container);font-size:12px;font-weight:600}
.srv-menu{position:absolute;z-index:70;top:calc(100% + 6px);left:0;min-width:100%;width:max-content;max-width:320px;max-height:320px;overflow:auto;background:color-mix(in srgb,var(--md-surface-container) 88%,transparent);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);border:1px solid var(--md-outline);border-radius:12px;box-shadow:var(--md-e2);padding:6px}
.srv-item{display:flex;align-items:center;gap:10px;width:100%;padding:8px 10px;border:0;border-radius:8px;background:transparent;color:var(--md-on-surface);font:400 14px/20px var(--md-font);cursor:pointer;text-align:left}
.srv-item.sel{background:var(--md-secondary-container);color:var(--md-on-secondary-container)}
.srv-item .nm{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.srv-item .st{flex:none;font-size:12px;color:var(--md-on-surface-variant)}

/* -- nav drawer (slide-out menu) + scrim -- */
/* menu backdrop: a frosted blur (not a black dim) — same idiom as .ovl/#login,
   and the ambient colour wash behind it gives the backdrop-filter something to blur */
#scrim{position:fixed;inset:0;z-index:80;background:color-mix(in srgb,var(--md-surface) 55%,transparent);backdrop-filter:blur(10px) saturate(1.2);-webkit-backdrop-filter:blur(10px) saturate(1.2);opacity:0;visibility:hidden;transition:opacity .2s,visibility .2s}
#scrim.show{opacity:1;visibility:visible}
#drawer{position:fixed;top:0;left:0;bottom:0;z-index:85;width:min(320px,86vw);display:flex;flex-direction:column;gap:12px;padding:14px;background:color-mix(in srgb,var(--md-surface-container) 92%,transparent);backdrop-filter:blur(24px) saturate(1.4);-webkit-backdrop-filter:blur(24px) saturate(1.4);border-right:1px solid var(--md-outline-variant);box-shadow:var(--md-e2);transform:translateX(-100%);visibility:hidden;transition:transform .25s cubic-bezier(.2,0,0,1),visibility .25s;overflow-y:auto}
#drawer.open{transform:none;visibility:visible}
.drawer-head{display:flex;align-items:center;justify-content:space-between;padding:2px 4px}
.drawer-title{font-size:18px;line-height:24px;font-weight:500}
.drawer-tabs{display:grid;gap:6px}
.dtab{display:flex;align-items:center;gap:12px;width:100%;height:48px;padding:0 16px;border:0;border-radius:999px;background:transparent;color:var(--md-on-surface);font:500 14px/20px var(--md-font);cursor:pointer;text-align:left;transition:background .15s,color .15s}
.dtab svg{width:22px;height:22px;fill:currentColor;flex:none}
.dtab.sel{background:var(--md-secondary-container);color:var(--md-on-secondary-container)}
.drawer-sep{height:1px;background:var(--md-outline-variant);margin:2px 4px}
.drawer-voice{display:grid;gap:10px;padding:4px}
.drawer-voice .srv{font-size:12px;letter-spacing:.4px;text-transform:uppercase}
.drawer-voice .srv-btn{width:100%;max-width:none}
.drawer-voice select{width:100%}

/* -- navbar layout (mobile M3 bottom navigation) -- */
#navbar{display:none}
html[data-layout=navbar] #navbar{position:fixed;left:0;right:0;bottom:0;z-index:60;display:flex;justify-content:center;height:calc(80px + env(safe-area-inset-bottom));padding-bottom:env(safe-area-inset-bottom);background:color-mix(in srgb,var(--md-surface-container) 90%,transparent);backdrop-filter:blur(16px) saturate(1.3);-webkit-backdrop-filter:blur(16px) saturate(1.3);border-top:1px solid color-mix(in srgb,var(--md-outline-variant) 45%,transparent)}
.nbar{display:flex;width:min(600px,100%)}
/* M3 nav-bar destination: icon over label; the selected one gets the pill indicator.
   height:auto overrides the global button{height:40px} so each destination fills
   the 80px bar and centres its icon+label (keeping the gap to the bar borders) */
.nitem{flex:1;min-width:0;height:auto;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:4px;padding:10px 4px 12px;border:0;background:transparent;color:var(--md-on-surface-variant);font:500 12px/16px var(--md-font);letter-spacing:.4px;cursor:pointer;-webkit-tap-highlight-color:transparent}
.nitem .nic{position:relative;display:flex;align-items:center;justify-content:center;width:64px;height:36px;border-radius:18px;transition:background .2s cubic-bezier(.2,0,0,1)}
.nitem .nic svg{width:28px;height:28px;fill:currentColor;position:relative;z-index:1}
.nitem .lbl{max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* M3 state layer: a soft on-surface shade that fades in ONLY while pressed
   (stacks over the pill or the bare icon via ::after, fades back out on
   release — no hover state on the nav destinations) */
.nitem .nic::after{content:'';position:absolute;inset:0;border-radius:inherit;background:var(--md-on-surface);opacity:0;transition:opacity .2s cubic-bezier(.2,0,0,1);pointer-events:none}
.nitem:active .nic::after{opacity:.12}
/* the global button:active wash would paint a rectangle around the whole item —
   the navbar keeps its pill-shaped press layer only */
#navbar .nitem:active{background:transparent}
.nitem.sel{color:var(--md-on-surface)}
.nitem.sel .nic{background:var(--md-secondary-container)}
.nitem.sel .nic svg{color:var(--md-on-secondary-container)}
/* search is not a destination anywhere: a Material You rounded-square FAB
   floats at the bottom-right corner of the media-control tab — navbar layout
   only, since menu mode searches from the drawer. It lives inside
   #page-player, so switching tabs hides it with the page. Tonal + elevated,
   press-only state layer; z-40 keeps it under toasts (50), the navbar (60),
   the drawer scrim (80) and the overlays (90+) */
.nfab{position:fixed;right:16px;bottom:calc(16px + env(safe-area-inset-bottom));z-index:40;display:flex;align-items:center;justify-content:center;width:48px;height:48px;border:0;border-radius:16px;background:var(--md-surface-container-high);color:var(--md-on-surface-variant);box-shadow:var(--md-e2);cursor:pointer;-webkit-tap-highlight-color:transparent;transition:background .2s cubic-bezier(.2,0,0,1)}
.nfab svg{width:24px;height:24px;fill:currentColor;position:relative;z-index:1}
.nfab::after{content:'';position:absolute;inset:0;border-radius:inherit;background:var(--md-on-surface);opacity:0;transition:opacity .2s cubic-bezier(.2,0,0,1);pointer-events:none}
.nfab:active::after{opacity:.12}
/* the global button:active wash would repaint the square — keep the tonal
   background; the ::after layer is the only press feedback */
.nfab:active{background:var(--md-surface-container-high)}
/* navbar layout: a proper M3-sized FAB — 56dp square with a 32px icon so it
   reads clearly at the foot of the bar — floating above the 80px bottom bar
   instead of the viewport corner */
html[data-layout=navbar] .nfab{width:56px;height:56px;bottom:calc(96px + env(safe-area-inset-bottom))}
html[data-layout=navbar] .nfab svg{width:32px;height:32px}
/* menu layout: search already has a home — the drawer's Search tab — so the
   FAB hides there entirely */
html[data-layout=menu] .nfab{display:none}
/* navbar mode: the top app bar and drawer are gone; content clears the bar */
html[data-layout=navbar] .appbar{display:none}
html[data-layout=navbar] #drawer,html[data-layout=navbar] #scrim{display:none!important}
html[data-layout=navbar] main{padding-bottom:calc(112px + env(safe-area-inset-bottom))}
/* toasts float above the bar instead of hiding behind it */
html[data-layout=navbar] #toast{bottom:calc(96px + env(safe-area-inset-bottom));z-index:70}
/* the voice block becomes a card at the foot of the media-control page */
html[data-layout=navbar] #vcblock{padding:18px 20px;background:color-mix(in srgb,var(--md-surface-container) 75%,transparent);backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px);border-radius:12px;box-shadow:var(--md-e1)}
@media(max-width:640px){
  .appbar{padding:10px 14px}
  main{padding:14px 12px 48px}
  .card{padding:14px}
  /* keep the np island height: +12px vertical padding offsets the tightened block gaps
     (must come after .card{padding:14px} to win the cascade) */
  .np{padding:20px 14px}
  .transport{gap:10px}
  .pp{width:54px;height:54px}
  #conn{max-width:38vw}
  .set-label{width:100%}
  #q{min-width:0} /* narrow phones: shrink the input instead of overflowing the row */
  /* search results on mobile: slimmer thumb + tighter row, titles wrap in a
     ~20-ch-wide box (≈20 chars per line), 2 lines max (…) — tap expands */
  .res{gap:10px;padding:6px;cursor:pointer}
  .res img{width:64px;height:36px}
  .res .rt{white-space:normal;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow-wrap:break-word;cursor:pointer;max-width:20ch}
}
@media(prefers-reduced-motion:reduce){
  *,*::before,*::after{transition:none!important;animation:none!important}
}

</style>
</head>
<body class="tab-player">

<div id="login" class="hide">
<form id="loginform">
<h1>Dini <span class="accent">panel</span></h1>
<p>Enter the panel token to continue.</p>
<input type="password" id="token" placeholder="WEB_TOKEN" autocomplete="current-password" autofocus required>
<button class="primary" type="submit">Unlock</button>
<div id="loginerr"></div>
</form>
</div>

<div id="gate" class="hide">
<form onsubmit="return false">
<h1>Dini <span class="accent">panel</span></h1>
<p>Link your Discord account to use the panel. You'll only see servers you share with the bot.</p>
<button class="primary" type="button" id="btn-gate-link">Link Discord</button>
</form>
</div>

<header class="appbar">
<button id="btn-menu" class="icobtn" type="button" aria-label="Open menu" aria-haspopup="true" aria-expanded="false" title="Menu"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 18h18v-2H3v2zm0-5h18v-2H3v2zm0-7v2h18V6H3z"/></svg></button>
<div class="spacer"></div>
<div id="conn" class="chip off" title="Bot connection status"><span class="dot"></span>bot: <b id="conntx">offline</b></div>
<button id="btn-gear" class="icobtn" type="button" aria-label="Settings" aria-haspopup="dialog" aria-expanded="false" title="Settings"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19.14 12.94c.04-.3.06-.61.06-.94 0-.32-.02-.64-.07-.94l2.03-1.58a.49.49 0 0 0 .12-.61l-1.92-3.32a.49.49 0 0 0-.59-.22l-2.39.96c-.5-.38-1.03-.7-1.62-.94l-.36-2.54a.484.484 0 0 0-.48-.41h-3.84c-.24 0-.43.17-.47.41l-.36 2.54c-.59.24-1.13.57-1.62.94l-2.39-.96a.49.49 0 0 0-.59.22L2.74 8.87c-.12.21-.08.47.12.61l2.03 1.58c-.05.3-.09.63-.09.94s.02.64.07.94l-2.03 1.58a.49.49 0 0 0-.12.61l1.92 3.32c.12.22.37.29.59.22l2.39-.96c.5.38 1.03.7 1.62.94l.36 2.54c.05.24.24.41.48.41h3.84c.24 0 .44-.17.47-.41l.36-2.54c.59-.24 1.13-.56 1.62-.94l2.39.96c.22.08.47 0 .59-.22l1.92-3.32a.49.49 0 0 0-.12-.61l-2.03-1.58zM12 15.5a3.5 3.5 0 1 1 0-7 3.5 3.5 0 0 1 0 7z"/></svg></button>
<div class="profwrap" id="profwrap">
<button id="profbtn" class="profbtn" type="button" aria-label="Linked Discord account"><svg id="prof-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 12c2.21 0 4-1.79 4-4s-1.79-4-4-4-4 1.79-4 4 1.79 4 4 4zm0 2c-2.67 0-8 1.34-8 4v2h16v-2c0-2.66-5.33-4-8-4z"/></svg><img id="prof-avatar" class="hide" alt=""></button>
<div class="proftip" id="proftip" aria-hidden="true"><img id="proftip-avatar" class="hide" alt=""><span class="nm"><b id="proftip-name"></b><span class="un" id="proftip-user"></span></span></div>
</div>
</header>

<div id="scrim"></div>
<aside id="drawer" aria-label="Menu" aria-hidden="true">
<div class="drawer-head">
<span class="drawer-title">Dini</span>
<button id="btn-drawer-close" class="icobtn" type="button" aria-label="Close menu" title="Close"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19 6.41 17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z"/></svg></button>
</div>
<nav class="drawer-tabs" role="tablist" aria-label="Pages">
<button class="dtab sel" type="button" data-tab="player" role="tab" aria-selected="true"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v10.55A4 4 0 1 0 14 17V7h4V3h-6z"/></svg>Media control</button>
<button class="dtab" type="button" data-tab="search" role="tab" aria-selected="false"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m19.6 21l-6.3-6.3q-.75.6-1.725.95T9.5 16q-2.725 0-4.612-1.888T3 9.5t1.888-4.612T9.5 3t4.613 1.888T16 9.5q0 1.1-.35 2.075T14.7 13.3l6.3 6.3zM9.5 14q1.875 0 3.188-1.312T14 9.5t-1.312-3.187T9.5 5T6.313 6.313T5 9.5t1.313 3.188T9.5 14"/></svg>Search</button>
</nav>
<div class="drawer-sep"></div>
<div class="drawer-voice" id="vcblock">
<label class="srv" title="Pick which server the panel controls">server</label>
<div class="srvpick" id="guildpick">
<button type="button" id="guildbtn" class="srv-btn" aria-haspopup="listbox" aria-expanded="false">
<span id="guild-icowrap" class="gico-wrap"></span>
<span id="guild-label" class="srv-label">— auto —</span>
<span class="caret" aria-hidden="true">▾</span>
</button>
<div id="guild-menu" class="srv-menu hide" role="listbox" aria-label="Servers"></div>
</div>
<select id="vchan" aria-label="Voice channel"></select>
<div class="row">
<button id="btn-join" class="primary">Join</button>
<button id="btn-leave" class="danger">Leave</button>
</div>
<div id="vc-state" class="vc-state"></div>
</div>
</aside>

<main>

<div id="page-player" class="tabpanel">

<section class="card np" id="npcard">
<div class="art" id="art">
<img id="thumb" class="hide" alt="">
<svg id="artph" class="ph" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v10.55A4 4 0 1 0 14 17V7h4V3h-6z"/></svg>
</div>
<div class="meta">
<div class="title rollable" id="ntitle">Nothing playing</div>
<div class="sub" id="nsub"></div>
<div class="seekrow">
<div class="seek" id="seekbar" role="slider" tabindex="0" aria-label="Seek position" aria-valuemin="0" aria-valuemax="0" aria-disabled="true"><div class="rail"><i id="nbar"></i><b id="knob"></b></div></div>
<span class="times" id="ntimes"></span>
</div>
</div>
<div class="transport">
<button id="btn-stop" class="tp danger" type="button" title="Stop" aria-label="Stop"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6h12v12H6z"/></svg></button>
<button id="btn-prev" class="tp" type="button" title="Previous" aria-label="Previous" disabled><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6h2v12H6zm3.5 6 8.5 6V6z"/></svg></button>
<button id="btn-pp" class="pp" type="button" title="Play" aria-label="Play"><svg id="ic-play" viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5v14l11-7z"/></svg><svg id="ic-pause" class="hide" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 19h4V5H6v14zm8-14v14h4V5h-4z"/></svg></button>
<button id="btn-skip" class="tp" type="button" title="Skip" aria-label="Skip"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 18l8.5-6L6 6v12zM16 6v12h2V6h-2z"/></svg></button>
<button id="btn-repeat" class="tp" type="button" title="Repeat: off" aria-label="Repeat: off"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 7h10v3l4-4-4-4v3H5v6h2V7zm10 10H7v-3l-4 4 4 4v-3h12v-6h-2v4z"/></svg><span class="badge" aria-hidden="true">all</span></button>
</div>
<div class="volrow">
<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 9v6h4l5 5V4L7 9H3zm13.5 3A4.5 4.5 0 0 0 14 7.97v8.05c1.48-.73 2.5-2.25 2.5-4.02zM14 3.23v2.06c2.89.86 5 3.54 5 6.71s-2.11 5.85-5 6.71v2.06c4.01-.91 7-4.49 7-8.77s-2.99-7.86-7-8.77z"/></svg>
<input type="range" id="vol" min="0" max="100" value="50" aria-label="Volume">
<span id="volt" class="ctl-val">50%</span>
<button id="qcount" class="qpill" type="button" title="View queue" aria-haspopup="dialog"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 6h10v2H4zm0 5h10v2H4zm0 5h7v2H4zm12.5-7v6.27A3.5 3.5 0 1 0 18 17V9h3V7h-4.5z"/></svg><span id="qcount-n">0</span>&nbsp;in queue</button>
<button id="btn-lyrics" class="lyrtog" type="button" title="Lyrics" aria-label="Lyrics" aria-pressed="false" aria-controls="lyricscard"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 14h4v-2H6zm10.875-2.875Q16 10.25 16 9t.875-2.125T19 6q.275 0 .513.05t.487.125V1h4v2h-2v6q0 1.25-.875 2.125T19 12t-2.125-.875M6 11h7V9H6zm0-3h7V6H6zm0 10l-4 4V4q0-.825.588-1.412T4 2h11q.825 0 1.413.588T17 4v.425q-1.375.6-2.187 1.838T14 9t.813 2.738T17 13.575V16q0 .825-.587 1.413T15 18z"/></svg></button>
</div>
</section>

<section class="card lyr hide" id="lyricscard" aria-label="Lyrics">
<div class="lyr-head"><h2>Lyrics</h2><button id="btn-lyr-close" class="icobtn" type="button" title="Close lyrics" aria-label="Close lyrics"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6.4 19L5 17.6l5.6-5.6L5 6.4L6.4 5l5.6 5.6L17.6 5L19 6.4L13.4 12l5.6 5.6l-1.4 1.4l-5.6-5.6z"/></svg></button></div>
<div class="lyr-body" id="lyrbody"><p class="ll-note">Play something to see lyrics.</p></div>
</section>

<button id="btn-search-fab" class="nfab" type="button" title="Search" aria-label="Search"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m19.6 21l-6.3-6.3q-.75.6-1.725.95T9.5 16q-2.725 0-4.612-1.888T3 9.5t1.888-4.612T9.5 3t4.613 1.888T16 9.5q0 1.1-.35 2.075T14.7 13.3l6.3 6.3zM9.5 14q1.875 0 3.188-1.312T14 9.5t-1.312-3.187T9.5 5T6.313 6.313T5 9.5t1.313 3.188T9.5 14"/></svg></button>

</div>

<div id="page-search" class="tabpanel hide">

<div id="search-body">
<section class="card">
<h2>Search &amp; add</h2>
<div class="row">
<input type="text" id="q" placeholder="Search YouTube or paste a video/playlist URL">
<button id="btn-search" class="primary sqbtn" type="button" title="Search" aria-label="Search"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15.5 14h-.79l-.28-.27C15.41 12.59 16 11.11 16 9.5 16 5.91 13.09 3 9.5 3S3 5.91 3 9.5 5.91 16 9.5 16c1.61 0 3.09-.59 4.23-1.57l.27.28v.79l5 4.99L20.49 19l-4.99-5zm-6 0C7.01 14 5 11.99 5 9.5S7.01 5 9.5 5 14 7.01 14 9.5 11.99 14 9.5 14z"/></svg></button>
<button id="btn-addurl" class="sqbtn" type="button" title="Add URL" aria-label="Add URL"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M17 20v-3h-3v-2h3v-3h2v3h3v2h-3v3zm-6-3H7q-2.075 0-3.537-1.463T2 12t1.463-3.537T7 7h4v2H7q-1.25 0-2.125.875T4 12t.875 2.125T7 15h4zm-3-4v-2h8v2zm14-1h-2q0-1.25-.875-2.125T17 9h-4V7h4q2.075 0 3.538 1.463T22 12"/></svg></button>
</div>
<div class="results" id="results"></div>
</section>
</div>

</div>

<div id="page-settings" class="tabpanel hide"></div>

</main>

<nav id="navbar" aria-label="Primary">
<div class="nbar" role="tablist" aria-label="Pages">
<button class="nitem sel" type="button" data-tab="player" role="tab" aria-selected="true"><span class="nic"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v10.55A4 4 0 1 0 14 17V7h4V3h-6z"/></svg></span><span class="lbl">Media control</span></button>
<button class="nitem" type="button" data-tab="settings" role="tab" aria-selected="false"><span class="nic"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19.14 12.94c.04-.3.06-.61.06-.94 0-.32-.02-.64-.07-.94l2.03-1.58a.49.49 0 0 1 .12-.61l-1.92-3.32a.49.49 0 0 0-.59-.22l-2.39.96c-.5-.38-1.03-.7-1.62-.94l-.36-2.54a.484.484 0 0 0-.48-.41h-3.84c-.24 0-.43.17-.47.41l-.36 2.54c-.59.24-1.13.57-1.62.94l-2.39-.96a.49.49 0 0 0-.59.22L2.74 8.87c-.12.21-.08.47.12.61l2.03 1.58c-.05.3-.09.63-.09.94s.02.64.07.94l-2.03 1.58a.49.49 0 0 0-.12.61l1.92 3.32c.12.22.37.29.59.22l2.39-.96c.5.38 1.03.7 1.62.94l.36 2.54c.05.24.24.41.48.41h3.84c.24 0 .44-.17.47-.41l.36-2.54c.59-.24 1.13-.56 1.62-.94l2.39.96c.22.08.47 0 .59-.22l1.92-3.32a.49.49 0 0 0-.12-.61l-2.03-1.58zM12 15.5a3.5 3.5 0 1 1 0-7 3.5 3.5 0 0 1 0 7z"/></svg></span><span class="lbl">Settings</span></button>
</div>
</nav>

<div id="settings" class="ovl hide" role="dialog" aria-modal="true" aria-label="Settings">
<div class="sheet">
<div class="sheet-head">
<h2>Settings</h2>
<button id="btn-settings-close" class="icobtn" type="button" aria-label="Close settings" title="Close"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19 6.41 17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z"/></svg></button>
</div>

<div id="settings-body">
<section class="card">
<h2>Discord Account</h2>
<div id="link-box" class="hide">
<div class="linkrow">
<img id="link-avatar" class="hide" alt="">
<div class="who"><b id="link-name">…</b><span id="link-sub"></span></div>
<button type="button" id="btn-unlink" class="danger">Unlink</button>
</div>
</div>
<div id="link-cta" class="hide">
<p class="about">Link your Discord account to use the panel. You'll only see servers you share with the bot.</p>
<button type="button" id="btn-link" class="primary">Link Discord</button>
</div>
</section>

<section class="card">
<h2>Appearance</h2>
<div class="set-row">
<span class="set-label">Theme</span>
<div class="seg" id="theme-seg" role="group" aria-label="Theme">
<button type="button" class="seg-btn" data-theme-mode="system">System</button>
<button type="button" class="seg-btn" data-theme-mode="light">Light</button>
<button type="button" class="seg-btn" data-theme-mode="dark">Dark</button>
</div>
</div>
<div class="set-row">
<span class="set-label">Layout</span>
<div class="seg" id="layout-seg" role="group" aria-label="Layout">
<button type="button" class="seg-btn sel" data-layout-mode="menu">Menu</button>
<button type="button" class="seg-btn" data-layout-mode="navbar">Navbar</button>
</div>
</div>
<div class="set-row">
<span class="set-label">Accent</span>
<div class="swatches" id="swatches"></div>
</div>
<div class="set-row">
<span class="set-label">Custom</span>
<div class="row">
<input type="color" id="accent-custom" value="#6750a4" title="Pick any accent color">
<span id="accent-hex" class="mono">#6750A4</span>
<button type="button" id="accent-reset">Reset to default</button>
</div>
</div>
</section>

<section class="card">
<h2>About</h2>
<p class="about">Dini control panel — Material Design 3. Appearance settings are stored in this browser only.</p>
</section>
</div>

</div>
</div>

<!-- navbar layout: the search FAB opens this frosted sheet instead of the
     search page — #search-body (the card) is reparented in here by applyLayout,
     exactly like the settings dialog does with #settings-body in menu mode -->
<div id="search-ovl" class="ovl hide" role="dialog" aria-modal="true" aria-label="Search">
<div class="sheet">
<div class="sheet-head">
<h2>Search</h2>
<button id="btn-search-close" class="icobtn" type="button" aria-label="Close search" title="Close"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19 6.41 17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z"/></svg></button>
</div>
</div>
</div>

<div id="queue-sheet" class="ovl hide" role="dialog" aria-modal="true" aria-label="Queue">
<div class="sheet">
<div class="sheet-head">
<h2>Queue</h2>
<button id="btn-queue-close" class="icobtn" type="button" aria-label="Close queue" title="Close"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19 6.41 17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z"/></svg></button>
</div>
<div class="q">
<table>
<thead><tr><th>Track</th><th>Length</th><th>Channel</th><th>Added by</th><th></th></tr></thead>
<tbody id="queuebox"><tr><td colspan="5" class="mut">Queue is empty — add something from Search.</td></tr></tbody>
</table>
</div>
<div class="row" style="margin-top:12px">
<button id="btn-clearq" class="danger">Clear queue</button>
</div>
</div>
</div>

<div id="toast" role="status"></div>

<div id="dlg-ovl" class="hide" role="dialog" aria-modal="true" aria-labelledby="dlg-title" aria-describedby="dlg-text">
<div class="dlg">
<h2 id="dlg-title"></h2>
<p id="dlg-text"></p>
<div class="dlg-actions">
<button type="button" class="dlg-act" id="dlg-cancel">Cancel</button>
<button type="button" class="dlg-act danger" id="dlg-ok">Confirm</button>
</div>
</div>
</div>
<script>
const $=s=>document.querySelector(s);
const AUTH_REQUIRED=__AUTH_REQUIRED__;
let TOKEN=localStorage.getItem('dini_token')||localStorage.getItem('dcmusic_token')||'';
let POLL=null, VOL=50, REPEAT='off', GATED=false, GUILDS=[], GUILD=localStorage.getItem('dini_guild')||localStorage.getItem('dcmusic_guild')||'';
let POS=null, POS_AT=0, DUR=0, PAUSED=false, SEEK_DRAG=null, PLAYING=false;
// lyrics island state: LYR_KEY = url the island currently shows, LYR_DATA = payload,
// LYR_LINES/LYR_CUR = synced lines + highlighted index, LYR_HOLD = follow-scroll pause
// (set when the user scrolls manually), LYR_AUTO = window marking our own scrolls.
let LYR_ON=localStorage.getItem('dini_lyrics')==='1', LAST_CUR=null, LYR_KEY=null, LYR_DATA=null, LYR_LINES=[], LYR_CUR=-1, LYR_HOLD=0, LYR_AUTO=0;

async function api(path, opts={}) {
  const headers=Object.assign({'Content-Type':'application/json'},opts.headers||{});
  if (TOKEN) headers['Authorization']='Bearer '+TOKEN;
  const r=await fetch(path,Object.assign({},opts,{headers}));
  if (r.status===401) {
    const d=await r.json().catch(()=>({}));
    if (d.error==='link_required') { showGate(); throw new Error('link_required'); }
    showLogin('Wrong token — please try again.'); throw new Error('unauthorized');
  }
  const data=await r.json().catch(()=>({}));
  if (!r.ok) throw new Error(data.error||('HTTP '+r.status));
  return data;
}

function showLogin(msg) {
  $('#loginerr').textContent=msg||'';
  $('#login').classList.remove('hide');
}
function hideLogin() { $('#login').classList.add('hide'); }

function showGate() { GATED=true; $('#gate').classList.remove('hide'); }
function hideGate() { GATED=false; $('#gate').classList.add('hide'); }

function toast(msg) {
  const t=$('#toast'); t.textContent=msg; t.classList.add('show');
  clearTimeout(t._h); t._h=setTimeout(()=>t.classList.remove('show'),2600);
}

// ---- confirm dialogues (M3) — replaces the browser's native confirm ----
// askConfirm({title, text, confirm, cancel, danger}) -> Promise<boolean>.
// Destructive by default (error-coloured action); Cancel is the focused,
// safest choice. Esc and scrim-click cancel; Tab is trapped between the
// two actions; focus returns to the triggering control on close.
let DLG_DONE=null, DLG_RET=null;
function askConfirm(opts) {
  if (DLG_DONE) return Promise.resolve(false);  // one dialogue at a time
  opts=opts||{};
  return new Promise(resolve=>{
    DLG_RET=document.activeElement;
    $('#dlg-title').textContent=opts.title||'Are you sure?';
    $('#dlg-text').textContent=opts.text||'';
    $('#dlg-text').classList.toggle('hide',!opts.text);
    $('#dlg-ok').textContent=opts.confirm||'Confirm';
    $('#dlg-cancel').textContent=opts.cancel||'Cancel';
    $('#dlg-ok').classList.toggle('danger',opts.danger!==false);
    $('#dlg-ovl').classList.remove('hide');
    const done=v=>{
      DLG_DONE=null;
      $('#dlg-ovl').classList.add('hide');
      document.removeEventListener('keydown',dlgKey,true);
      if (DLG_RET&&DLG_RET.focus) { try { DLG_RET.focus(); } catch (e) {} }
      resolve(v);
    };
    DLG_DONE=done;
    $('#dlg-ok').onclick=()=>done(true);
    $('#dlg-cancel').onclick=()=>done(false);
    $('#dlg-ovl').onclick=e=>{ if (e.target===$('#dlg-ovl')) done(false); };
    document.addEventListener('keydown',dlgKey,true);
    $('#dlg-cancel').focus();
  });
}
function dlgKey(e) {
  if (!DLG_DONE) return;
  if (e.key==='Escape') { e.preventDefault(); e.stopImmediatePropagation(); DLG_DONE(false); }
  else if (e.key==='Tab') {  // focus trap: cycle Cancel <-> Confirm only
    e.preventDefault(); e.stopImmediatePropagation();
    (document.activeElement===$('#dlg-cancel')?$('#dlg-ok'):$('#dlg-cancel')).focus();
  }
}

function guildQS(){return GUILD?'?guild_id='+encodeURIComponent(GUILD):'';}

async function refresh() {
  try {
    const s=await api('/api/state'+guildQS());
    if (s.connected) { setBadge('on','connected to '+(s.guild||'voice')); document.title='Dini — '+(s.guild||'voice'); renderState(s); return; }
    if (s.bot_online) { document.title='Dini — online'; renderIdle(s); return; }
    document.title='Dini — offline';
    renderOffline();
  } catch (e) { if (String(e.message).includes('unauthorized')) return; renderOffline(); }
}

function setBadge(cls,text) {
  const c=$('#conn');
  c.classList.remove('on','off','idle');
  if (cls) c.classList.add(cls);
  $('#conntx').textContent=text;
}

function renderOffline() {
  setBadge('off','bot offline');
  setRollText('Bot is not running');
  $('#nsub').textContent=''; paintArt(null); setPos(null,0);
  $('#qcount-n').textContent='0';
  $('#queuebox').innerHTML='<tr><td colspan="5">Nothing queued.</td></tr>';
  PLAYING=false; paintPP(); $('#btn-prev').disabled=true;
  LAST_CUR=null; if (LYR_ON) loadLyrics();
}

function renderIdle(s) {
  setBadge('idle','online · not in voice');
  setRollText((s&&s.guild)?('Bot online in '+s.guild+' — nothing playing'):'Bot online — not in a voice channel');
  $('#nsub').textContent=(LAYOUT==='navbar')
    ?'Join one below, then search or drop a URL.'
    :'Join one from the menu (☰), then search or drop a URL.';
  paintArt(null); setPos(null,0);
  $('#qcount-n').textContent='0';
  $('#queuebox').innerHTML='<tr><td colspan="5">Nothing queued.</td></tr>';
  $('#vc-state').textContent='not connected';
  PLAYING=false; paintPP(); $('#btn-prev').disabled=true;
  LAST_CUR=null; if (LYR_ON) loadLyrics();
}

function fmtDur(sec) {
  if (!sec && sec!==0) return 'live';
  sec=Math.floor(sec);
  const h=Math.floor(sec/3600), m=Math.floor((sec%3600)/60), s2=sec%60;
  const p=n=>String(n).padStart(2,'0');
  return h?h+':'+p(m)+':'+p(s2):m+':'+p(s2);
}

// -- seek bar state & painting --
// POS = seconds into the track as of POS_AT (performance.now ms); the bar
// glides between server polls with a local ticker instead of jumping.
function setPos(p,d) {
  POS=(typeof p==='number'&&isFinite(p))?Math.max(0,p):null;
  DUR=(typeof d==='number'&&isFinite(d)&&d>0)?d:0;
  POS_AT=performance.now();
  paintBar(POS);
}
function posNow() {
  if (POS==null) return null;
  return DUR>0?Math.min(DUR,POS+(performance.now()-POS_AT)/1000):POS;
}
function paintBar(p) {
  const seekable=!!(DUR>0&&p!=null);
  const sb=$('#seekbar');
  sb.classList.toggle('seekable',seekable);
  sb.setAttribute('aria-disabled',seekable?'false':'true');
  if (p==null||!DUR) {
    $('#nbar').style.width='0%'; $('#knob').style.left='0%';
    $('#ntimes').textContent='';
    sb.removeAttribute('aria-valuenow'); sb.removeAttribute('aria-valuetext');
    return;
  }
  const pct=Math.max(0,Math.min(100,100*p/DUR));
  $('#nbar').style.width=pct+'%';
  $('#knob').style.left=pct+'%';
  $('#ntimes').textContent=fmtDur(p)+' / '+fmtDur(DUR);
  sb.setAttribute('aria-valuemax',String(Math.floor(DUR)));
  sb.setAttribute('aria-valuenow',String(Math.floor(p)));
  sb.setAttribute('aria-valuetext',fmtDur(p)+' of '+fmtDur(DUR));
}
// Smooth the bar between the 2s state polls; freeze while paused or dragging.
// Also advances the lyrics highlight (cheap; no-ops when nothing is synced).
setInterval(()=>{ if (POS!=null&&!PAUSED&&SEEK_DRAG==null) paintBar(posNow()); if (LYR_ON) paintLyricCur(false); },500);

// -- now-playing card painting (art + glass tint, play/pause, repeat) --
function paintArt(url) {
  const card=$('#npcard'), img=$('#thumb'), ph=$('#artph');
  if (url) {
    img.src=url; img.classList.remove('hide'); ph.classList.add('hide');
    card.style.setProperty('--art','url("'+url+'")');
    card.classList.add('art-on');
  } else {
    img.removeAttribute('src'); img.classList.add('hide'); ph.classList.remove('hide');
    card.classList.remove('art-on');
    card.style.removeProperty('--art');
  }
}
function paintPP() {
  const playing=PLAYING&&!PAUSED;
  $('#ic-play').classList.toggle('hide',playing);
  $('#ic-pause').classList.toggle('hide',!playing);
  const b=$('#btn-pp');
  b.title=playing?'Pause':'Play'; b.setAttribute('aria-label',b.title);
}
function paintRepeat() {
  const b=$('#btn-repeat');
  b.classList.toggle('on',REPEAT!=='off');
  b.classList.toggle('all',REPEAT==='queue');
  const label='Repeat: '+REPEAT+(REPEAT==='track'?' (one track)':'');
  b.title=label; b.setAttribute('aria-label',label);
}

// -- rolling (marquee) text: now-playing title + long channel names in results --
// renderState runs every 2s, so only touch the DOM when the text actually
// changes — otherwise the CSS animation would restart on every poll.
let LAST_TITLE=null;
function fitRollOne(el) {
  const mt=el.firstElementChild;
  // hidden page (display:none) measures 0 — keep whatever state it had
  if (!mt || (!el.offsetWidth&&!el.clientWidth)) return;
  el.classList.remove('roll');
  const w=mt.firstElementChild.offsetWidth; // one copy — always visible, safe to measure
  if (w>el.clientWidth+8) {
    const dist=w+40; // one copy + the gap → seamless loop point
    el.style.setProperty('--roll','-'+dist+'px');
    el.style.setProperty('--rolldur',Math.min(30,Math.max(6,Math.round(dist/30)))+'s');
    el.classList.add('roll');
  } else {
    el.style.removeProperty('--roll');
    el.style.removeProperty('--rolldur');
  }
}
function fitRoll() {
  fitRollOne($('#ntitle'));
  document.querySelectorAll('#results .rs-ch').forEach(fitRollOne);
}
function setRollText(text) {
  if (text===LAST_TITLE) return;
  LAST_TITLE=text;
  const el=$('#ntitle');
  el.classList.remove('roll');
  el.style.removeProperty('--roll');
  el.style.removeProperty('--rolldur');
  el.innerHTML='<span class="mt"><span>'+esc(text)+'</span><span aria-hidden="true">'+esc(text)+'</span></span>';
  requestAnimationFrame(fitRoll);
}
window.addEventListener('resize',fitRoll);

function renderState(s) {
  const cur=s.current;
  LAST_CUR=cur||null;
  PLAYING=!!(s.voice&&s.voice.playing);
  PAUSED=!!(s.voice&&s.voice.paused);
  if (cur) {
    setRollText(cur.title);
    $('#nsub').textContent=cur.channel||'';
    paintArt(cur.thumbnail||null);
    setPos(cur.position,cur.duration);
  } else {
    setRollText('Nothing playing');
    $('#nsub').textContent='';
    paintArt(null);
    setPos(null,0);
  }
  $('#qcount-n').textContent=s.queue.length;
  const qb=$('#queuebox');
  if (!s.queue.length) {
    qb.innerHTML='<tr><td colspan="5" class="mut">Queue is empty — add something from Search.</td></tr>';
  } else {
    qb.innerHTML=s.queue.map(t=>
      '<tr><td title="'+esc(t.url)+'"><div class="qtrack">'+
      (t.thumbnail?'<img class="qthumb" src="'+esc(t.thumbnail)+'" alt="" loading="lazy">':'<span class="qthumb ph" aria-hidden="true"></span>')+
      '<span class="qtitle">'+esc(t.title)+'</span></div></td>'+
      '<td>'+fmtDur(t.duration)+'</td>'+
      '<td>'+esc(t.channel||'—')+'</td><td>'+
      (t.requester?'<span class="mut">'+esc(t.requester)+'</span>':'<span class="mut">web</span>')+'</td>'+
      '<td><button class="danger" data-rm="'+esc(t.url)+'" aria-label="Remove">✕</button></td></tr>').join('');
  }
  if (s.voice) {
    const st=[s.voice.playing?'▶ playing':(s.voice.paused?'⏸ paused':'connected')];
    if (s.voice.channel) st.push('#'+s.voice.channel);
    $('#vc-state').textContent=st.join('  ·  ');
  } else {
    $('#vc-state').textContent='not connected';
  }
  VOL=Math.round((s.volume||0)*100);
  $('#vol').value=VOL; $('#volt').textContent=VOL+'%';
  REPEAT=s.repeat||'off';
  paintRepeat();
  paintPP();
  $('#btn-prev').disabled=!s.can_prev;
  // lyrics island follows the track: refetch only when the url changed
  if (LYR_ON&&((cur&&cur.url)||null)!==LYR_KEY) loadLyrics();
}

function esc(s) {
  return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

async function act(path, body) {
  const payload=Object.assign({},body||{});
  if (GUILD) payload.guild_id=GUILD;
  try { const d=await api(path,{method:'POST',body:JSON.stringify(payload)}); if (d&&d.toast) toast(d.toast); }
  catch (e) { toast('⚠ '+e.message); }
  refresh();
}

// ---- lyrics island (toggled by the button in the volume row) ----
// shared by every WAAPI entrance animation in the panel
const REDUCED_MOTION=matchMedia('(prefers-reduced-motion: reduce)');
let lyrAnim=null;
// User toggles animate; boot passes animate=false so a page load never
// slides the island in. The card slides/fades via the Web Animations API —
// the exit waits for the animation before hiding, so the space it occupied
// collapses only once it is gone (no reflow jump mid-fade).
function setLyrics(on, animate=true) {
  LYR_ON=!!on;
  localStorage.setItem('dini_lyrics',LYR_ON?'1':'0');
  const card=$('#lyricscard');
  const b=$('#btn-lyrics');
  b.classList.toggle('on',LYR_ON);
  b.setAttribute('aria-pressed',LYR_ON?'true':'false');
  if (lyrAnim) { lyrAnim.cancel(); lyrAnim=null; }
  // the island docks as a side column on desktop and a bottom sheet on
  // mobile — it slides in from whichever edge it lives on
  const from=matchMedia('(min-width:900px)').matches?'translateX(28px)':'translateY(28px)';
  const canAnimate=animate&&!REDUCED_MOTION.matches&&!!card.animate;
  if (LYR_ON) {
    document.body.classList.add('lyr-on');
    card.classList.remove('hide');
    if (canAnimate) {
      lyrAnim=card.animate([{opacity:0,transform:from},{opacity:1,transform:'none'}],
        {duration:280,easing:'cubic-bezier(.05,.7,.1,1)'});  // emphasized-decelerate
      lyrAnim.onfinish=()=>{lyrAnim=null;};
    }
    if (LYR_DATA&&LYR_DATA.error) LYR_KEY=null;  // reopening retries a failed lookup
    loadLyrics();
  } else if (canAnimate) {
    lyrAnim=card.animate([{opacity:1,transform:'none'},{opacity:0,transform:from}],
      {duration:200,easing:'cubic-bezier(.3,0,.8,.15)'});
    lyrAnim.onfinish=()=>{
      card.classList.add('hide');
      document.body.classList.remove('lyr-on');
      lyrAnim=null;
    };
  } else {
    document.body.classList.remove('lyr-on');
    card.classList.add('hide');
  }
}
$('#btn-lyrics').addEventListener('click',()=>setLyrics(!LYR_ON));
$('#btn-lyr-close').addEventListener('click',()=>setLyrics(false));

const LYR_SKEL='<div class="lyr-skel" style="width:64%"></div><div class="lyr-skel" style="width:92%"></div><div class="lyr-skel" style="width:81%"></div><div class="lyr-skel" style="width:88%"></div><div class="lyr-skel" style="width:57%"></div><div class="lyr-skel" style="width:74%"></div>';

async function loadLyrics() {
  if (!LYR_ON) return;
  const cur=LAST_CUR;
  const key=(cur&&cur.url)||null;
  if (key===LYR_KEY) {           // already showing — or fetching — this track
    if (LYR_DATA) renderLyrics();
    return;
  }
  LYR_KEY=key; LYR_DATA=null; LYR_LINES=[]; LYR_CUR=-1;
  const body=$('#lyrbody');
  if (!key) { body.innerHTML='<p class="ll-note">Play something to see lyrics.</p>'; return; }
  body.innerHTML=LYR_SKEL;
  try {
    const p=new URLSearchParams({url:cur.url,title:cur.title||''});
    if (cur.duration) p.set('duration',String(Math.floor(cur.duration)));
    LYR_DATA=await api('/api/lyrics?'+p);
  } catch (e) { LYR_DATA={error:String((e&&e.message)||e)}; }
  if (LYR_KEY===key) renderLyrics();  // track may have changed while fetching
}

function renderLyrics() {
  const body=$('#lyrbody'), d=LYR_DATA;
  LYR_LINES=[]; LYR_CUR=-1;
  if (!d) return;
  if (d.synced&&Array.isArray(d.lines)&&d.lines.length) {
    LYR_LINES=d.lines;
    body.innerHTML=d.lines.map((ln,i)=>
      '<button type="button" class="ll" data-i="'+i+'" data-t="'+ln.t+'" title="Seek here">'+esc(ln.text)+'</button>').join('');
    paintLyricCur(true);
    return;
  }
  if (d.text) { body.innerHTML='<div class="ll-plain">'+esc(d.text)+'</div>'; return; }
  body.innerHTML='<p class="ll-note">'+(d.error?'Lyrics are unavailable right now.':'No lyrics found for this track.')+'</p>';
}

// Highlight the line being sung (last stamp <= position) and scroll it into
// view — unless the user scrolled manually recently (LYR_HOLD).
function paintLyricCur(force) {
  if (!LYR_ON||!LYR_LINES.length||$('#lyricscard').classList.contains('hide')) return;
  const p=posNow();
  if (p==null) return;
  let idx=-1;
  for (let i=0;i<LYR_LINES.length;i++) { if (LYR_LINES[i].t<=p+0.25) idx=i; else break; }
  if (idx===LYR_CUR&&!force) return;
  const prev=$('#lyrbody .ll.cur'); if (prev) prev.classList.remove('cur');
  LYR_CUR=idx;
  if (idx<0) return;
  const body=$('#lyrbody'), el=body.children[idx];
  if (!el||!el.classList||!el.classList.contains('ll')) return;
  el.classList.add('cur');
  // highlight always follows; the scroll-along pauses after manual scrolling
  if (!force&&Date.now()<LYR_HOLD) return;
  LYR_AUTO=Date.now()+150;  // mark the scroll event we're about to cause as ours
  body.scrollTop=Math.max(0,el.offsetTop-body.clientHeight/2+el.clientHeight/2);
}
// A manual scroll (wheel / touch / scrollbar) pauses auto-follow for 6s.
$('#lyrbody').addEventListener('scroll',()=>{ if (Date.now()>LYR_AUTO) LYR_HOLD=Date.now()+6000; },{passive:true});
// Tapping a line seeks the player there (live streams have no position).
$('#lyrbody').addEventListener('click',e=>{
  const b=e.target.closest('button.ll'); if (!b||!(DUR>0)) return;
  LYR_HOLD=0; LYR_CUR=-1;  // recentre on the (new) current line after seeking
  act('/api/seek',{seconds:+b.dataset.t});
});
setLyrics(LYR_ON,false);  // boot: apply stored state instantly, no slide-in

$('#loginform').addEventListener('submit',async e=>{
  e.preventDefault();
  TOKEN=$('#token').value.trim();
  if (!TOKEN) return;
  try {
    await api('/api/state');
    localStorage.setItem('dini_token',TOKEN);
    hideLogin(); boot();
  } catch (err) {
    if (String(err.message)==='link_required') { hideLogin(); return; }  // gate already shown
    showLogin('Wrong token — please try again.');
  }
});

// merged play/pause toggle: pauses while playing, resumes otherwise
$('#btn-pp').addEventListener('click',()=>act((PLAYING&&!PAUSED)?'/api/pause':'/api/resume'));
$('#btn-prev').addEventListener('click',()=>act('/api/prev'));
$('#btn-skip').addEventListener('click',()=>act('/api/skip'));
$('#btn-stop').addEventListener('click',async()=>{
  const ok=await askConfirm({title:'Stop playback?',text:'This stops the current track and clears the whole queue.',confirm:'Stop'});
  if (!ok) return;
  await act('/api/stop');
});
$('#btn-repeat').addEventListener('click',()=>{
  const next={off:'track',track:'queue',queue:'off'}[REPEAT]||'track';
  REPEAT=next; paintRepeat();
  act('/api/repeat',{mode:next});
});
$('#vol').addEventListener('input',e=>{$('#volt').textContent=e.target.value+'%';});
$('#vol').addEventListener('change',e=>act('/api/volume',{volume:+e.target.value}));
$('#btn-search').addEventListener('click',doSearch);
$('#q').addEventListener('keydown',e=>{if(e.key==='Enter')doSearch();});
$('#btn-addurl').addEventListener('click',async()=>{
  const u=$('#q').value.trim();
  if (!/^https?:\\/\\//.test(u)) return toast('Enter a YouTube URL or search term');
  // Send the selected voice channel (auto resolves to the user's VC first)
  // so /api/add can auto-join and play.
  await act('/api/add',{url:u,channel_id:await pickedChannel()});
});
$('#results').addEventListener('click',async e=>{
  const btn=e.target.closest('button[data-add]'); if(!btn)return;
  await act('/api/add',{url:btn.dataset.add,channel_id:await pickedChannel()});
  btn.disabled=true; btn.title='Added';
  btn.innerHTML='<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 16.17 4.83 12l-1.42 1.41L9 19 21 7l-1.41-1.41z"/></svg>';
});
// tap a result row (anywhere except its button) to expand/collapse the title
$('#results').addEventListener('click',e=>{
  if (e.target.closest('button')) return;
  const row=e.target.closest('.res'); if(!row) return;
  const t=row.querySelector('.rt'); if(!t) return;
  t.classList.toggle('exp');
});
$('#btn-clearq').addEventListener('click',async()=>{
  const ok=await askConfirm({title:'Clear the queue?',text:'This removes every upcoming track from the queue.',confirm:'Clear'});
  if (!ok) return;
  await act('/api/clear');
});
$('#queuebox').addEventListener('click',async e=>{
  const btn=e.target.closest('button[data-rm]'); if(!btn)return;
  btn.disabled=true;
  await act('/api/remove',{url:btn.dataset.rm});
});
$('#vchan').addEventListener('change',()=>{ if ($('#vchan').value==='auto') resolveAutoChannel(); });
$('#btn-join').addEventListener('click',async()=>{
  const wasAuto=$('#vchan').value==='auto';
  const ch=await pickedChannel();
  // auto already toasted why it could not pick; keep that message visible
  if (!ch) { if (!wasAuto) toast('Pick a voice channel first'); return; }
  await act('/api/voice/join',{channel_id:ch});
});
$('#btn-leave').addEventListener('click',()=>act('/api/voice/leave'));

// -- seek bar interaction: click/tap to jump, drag the dot, arrow keys --
const SEEK=$('#seekbar');
function seekFrac(e) {
  const r=SEEK.querySelector('.rail').getBoundingClientRect();
  return r.width?Math.max(0,Math.min(1,(e.clientX-r.left)/r.width)):0;
}
async function commitSeek(p) {
  p=Math.max(0,Math.min(p,DUR-0.25));
  POS=p; POS_AT=performance.now(); paintBar(p);  // optimistic: bar follows finger
  await act('/api/seek',{seconds:Math.round(p*10)/10});
}
SEEK.addEventListener('pointerdown',e=>{
  if (!(DUR>0)||POS==null) return;
  SEEK_DRAG=seekFrac(e)*DUR;
  SEEK.classList.add('drag');
  try { SEEK.setPointerCapture(e.pointerId); } catch (_) {}
  paintBar(SEEK_DRAG);
  e.preventDefault();
});
SEEK.addEventListener('pointermove',e=>{
  if (SEEK_DRAG==null) return;
  SEEK_DRAG=seekFrac(e)*DUR;
  paintBar(SEEK_DRAG);
});
function endSeek(commit) {
  if (SEEK_DRAG==null) return;
  const p=SEEK_DRAG; SEEK_DRAG=null; SEEK.classList.remove('drag');
  if (commit) commitSeek(p); else paintBar(posNow());
}
SEEK.addEventListener('pointerup',()=>endSeek(true));
SEEK.addEventListener('pointercancel',()=>endSeek(false));
SEEK.addEventListener('keydown',e=>{
  if (!(DUR>0)||POS==null) return;
  const step={'ArrowLeft':-5,'ArrowRight':5,'ArrowDown':-10,'ArrowUp':10,'PageDown':-30,'PageUp':30}[e.key];
  let p=null;
  if (step!=null) p=(posNow()||0)+step;
  else if (e.key==='Home') p=0;
  else if (e.key==='End') p=DUR-1;
  if (p==null) return;
  e.preventDefault();
  commitSeek(p);
});

async function doSearch() {
  const qv=$('#q').value.trim();
  if (!qv) return toast('Type something to search for');
  const box=$('#results');
  box.innerHTML='<div class="mut">Searching…</div>';
  try {
    const d=await api('/api/search',{method:'POST',body:JSON.stringify({q:qv})});
    $('#search-ovl').scrollTop=0;  // a fresh list starts at the top — the overlay scrolls the grown sheet
    if (!d.results.length) { box.innerHTML='<div class="mut">No results.</div>'; return; }
    box.innerHTML='<div class="mut" style="padding:2px 8px 4px;font-size:12px">'+d.results.length+' result'+(d.results.length===1?'':'s')+'</div>'+
      d.results.map(r=>
      '<div class="res">'+(r.thumbnail?'<img src="'+esc(r.thumbnail)+'" alt="" loading="lazy">':'')+
      '<div><div class="rt" title="'+esc(r.title)+'">'+esc(r.title)+'</div>'+
      '<div class="rs"><span class="rs-ch rollable" title="'+esc(r.channel||'')+'"><span class="mt"><span>'+esc(r.channel||'')+'</span><span aria-hidden="true">'+esc(r.channel||'')+'</span></span></span>'+
      (r.duration?'<span class="rs-d">· '+fmtDur(r.duration)+'</span>':'')+'</div></div>'+
      '<button class="primary" data-add="'+esc(r.url)+'" title="Add to queue" aria-label="Add to queue"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19 13h-6v6h-2v-6H5v-2h6V5h2v6h6v2z"/></svg></button></div>').join('');
    requestAnimationFrame(fitRoll); // rows are in the DOM — measure which channels overflow
  } catch (e) { box.innerHTML='<div class="mut">⚠ '+esc(e.message)+'</div>'; }
}

async function loadChannels() {
  try {
    const d=await api('/api/voice/channels'+guildQS());
    const sel=$('#vchan');
    const sig=(d.guild_id||'')+'|'+d.channels.map(c=>c.id).join(',');
    if (sel.dataset.sig===sig) return; // list unchanged — keep user's selection
    sel.dataset.sig=sig;
    const cur=sel.value;
    // "auto" replaces the old empty placeholder option: picking it resolves
    // to the voice channel the user is currently in, or the first channel
    // when they are in none (see resolveAutoChannel).
    sel.innerHTML='<option value="auto">auto</option>'+
      d.channels.map(c=>'<option value="'+esc(c.id)+'">'+esc(c.name)+'</option>').join('');
    if (cur && [...sel.options].some(o=>o.value===cur)) sel.value=cur;
  } catch (e) {}
}

// -- "auto" channel option ---------------------------------------------------
// resolveAutoChannel() turns the auto option into a real channel: the voice
// channel the linked user is currently in when possible, else the first one
// in the list (with a toast saying so). Returns true when a real channel
// ended up selected. The lookup is a dedicated endpoint (not part of the
// polled /api/voice/channels) so it only runs when auto is actually picked.
async function resolveAutoChannel() {
  const sel=$('#vchan');
  let mine=null;
  try { mine=(await api('/api/voice/user-channel'+guildQS())).channel; } catch (e) {}
  if (mine) {
    if ([...sel.options].some(o=>o.value===mine.id)) {
      sel.value=mine.id;
      toast('🎧 You are in #'+mine.name+' — selecting it');
      return true;
    }
    toast('#'+mine.name+' is not a channel the bot can join — pick one');
    return false;
  }
  const first=[...sel.options].find(o=>o.value&&o.value!=='auto');
  if (!first) { toast('No voice channels in this server'); return false; }
  toast('You are not connected to any voice channel — selecting #'+first.textContent);
  sel.value=first.value;
  return true;
}
// The channel id an add/join should use: resolves the auto option first.
// Returns null when nothing could be selected (the reason is already toasted).
async function pickedChannel() {
  const sel=$('#vchan');
  if (sel.value==='auto') { await resolveAutoChannel(); return sel.value==='auto'?null:sel.value; }
  return sel.value||null;
}

function gIcon(g) {
  const ini='<span class="gico ini" hidden>'+esc(((g.name||'?').trim().charAt(0)||'?').toUpperCase())+'</span>';
  if (!g.icon) return ini.replace(' hidden','');
  return '<img class="gico" src="'+esc(g.icon)+'" alt="" loading="lazy"'+
    ' onerror="this.remove();this.nextElementSibling.hidden=false">'+ini;
}

function paintGuildBtn() {
  const cur=GUILDS.find(g=>g.id===GUILD)||null;
  $('#guild-label').textContent=cur?cur.name+(cur.voice_channels?'':' (no VC)')+(cur.active?' ♪':''):'— auto —';
  $('#guild-icowrap').innerHTML=cur?gIcon(cur):'<span class="gico ini">⚙</span>';
}

function markGuildSel() {
  document.querySelectorAll('#guild-menu .srv-item').forEach(b=>b.classList.toggle('sel',b.dataset.gid===GUILD));
}

function openGuildMenu() {
  $('#guild-menu').classList.remove('hide');
  $('#guildbtn').classList.add('open');
  $('#guildbtn').setAttribute('aria-expanded','true');
}

function closeGuildMenu() {
  $('#guild-menu').classList.add('hide');
  $('#guildbtn').classList.remove('open');
  $('#guildbtn').setAttribute('aria-expanded','false');
}

async function loadGuilds() {
  try {
    const d=await api('/api/guilds');
    GUILDS=d.guilds;
    const menu=$('#guild-menu');
    const sig=d.guilds.map(g=>g.id+(g.active?'*':'')).join(',');
    if (menu.dataset.sig!==sig) {
      menu.dataset.sig=sig;
      menu.innerHTML=
        '<button type="button" class="srv-item'+(GUILD===''?' sel':'')+'" data-gid="" role="option">'+
          '<span class="gico ini">⚙</span><span class="nm">— auto —</span></button>'+
        d.guilds.map(g=>'<button type="button" class="srv-item'+(g.id===GUILD?' sel':'')+'" data-gid="'+esc(g.id)+'" role="option">'+
          gIcon(g)+
          '<span class="nm">'+esc(g.name)+(g.voice_channels?'':' (no VC)')+'</span>'+
          (g.active?'<span class="st">♪ playing</span>':'')+'</button>').join('');
    }
    if (!GUILD || !d.guilds.some(g=>g.id===GUILD)) {
      // Saved server is gone (or not ours to see): default to the active one
      // (sorted first), else first.
      GUILD=d.guilds.length?d.guilds[0].id:'';
      localStorage.setItem('dini_guild',GUILD);
      markGuildSel();
    }
    paintGuildBtn();
  } catch (e) {}
}

async function loadAccount() {
  try {
    const d=await api('/api/me');
    $('#link-box').classList.remove('hide');
    $('#link-cta').classList.add('hide');
    const av=$('#link-avatar');
    if (d.avatar_url) { av.src=d.avatar_url; av.classList.remove('hide'); }
    else { av.removeAttribute('src'); av.classList.add('hide'); }
    const disp=d.global_name||d.username||'Linked account';
    $('#link-name').textContent=disp;
    $('#link-sub').textContent='@'+(d.username||'');
    // app-bar avatar: photo when available, else the neutral person icon
    const pa=$('#prof-avatar'), pi=$('#prof-icon');
    if (d.avatar_url) { pa.src=d.avatar_url; pa.classList.remove('hide'); pi.classList.add('hide'); }
    else { pa.removeAttribute('src'); pa.classList.add('hide'); pi.classList.remove('hide'); }
    const ta=$('#proftip-avatar');
    if (d.avatar_url) { ta.src=d.avatar_url; ta.classList.remove('hide'); }
    else { ta.removeAttribute('src'); ta.classList.add('hide'); }
    $('#proftip-name').textContent=disp;
    $('#proftip-user').textContent='@'+(d.username||'');
    $('#profwrap').classList.add('linked');
    $('#proftip').setAttribute('aria-hidden','false');
  } catch (e) {
    $('#link-box').classList.add('hide');
    $('#link-cta').classList.remove('hide');
  }
}

$('#guildbtn').addEventListener('click',e=>{
  e.stopPropagation();
  if ($('#guild-menu').classList.contains('hide')) openGuildMenu(); else closeGuildMenu();
});
$('#guild-menu').addEventListener('click',e=>{
  const b=e.target.closest('.srv-item'); if(!b)return;
  closeGuildMenu();
  if (b.dataset.gid===GUILD) return;
  GUILD=b.dataset.gid;
  localStorage.setItem('dini_guild',GUILD);
  markGuildSel(); paintGuildBtn();
  refresh(); loadChannels();
});
document.addEventListener('click',e=>{ if (!(e.target.closest && e.target.closest('#guildpick'))) closeGuildMenu(); });
document.addEventListener('keydown',e=>{ if (e.key==='Escape') closeGuildMenu(); });

function startPoll() {
  clearInterval(POLL);
  POLL=setInterval(()=>{loadGuilds();refresh();loadChannels();},2000);
}

async function boot() {
  loadAccount();
  await loadGuilds();
  if (GATED) return;  // Discord link required — the gate overlay is showing
  refresh(); loadChannels(); startPoll();
}

// ---- settings dialog (gear button) ----
function openSettings() {
  $('#settings').classList.remove('hide');
  $('#btn-gear').classList.add('on');
  $('#btn-gear').setAttribute('aria-expanded','true');
}
function closeSettings() {
  $('#settings').classList.add('hide');
  $('#btn-gear').classList.remove('on');
  $('#btn-gear').setAttribute('aria-expanded','false');
}
function settingsOpen() { return !$('#settings').classList.contains('hide'); }
$('#btn-gear').addEventListener('click',()=>settingsOpen()?closeSettings():openSettings());
$('#btn-settings-close').addEventListener('click',closeSettings);
$('#settings').addEventListener('click',e=>{ if (e.target.id==='settings') closeSettings(); });
document.addEventListener('keydown',e=>{
  if (e.key==='Escape' && settingsOpen()) closeSettings();
});

// ---- search overlay sheet (navbar layout only: the FAB opens this frosted
// sheet instead of the search page — the same idiom the settings dialog uses
// in menu mode). Closes via its X, a backdrop tap, or Escape. ----
// phone keyboards: Chrome/Android draws the keyboard over fixed elements
// instead of shrinking the layout viewport, so an inset:0 overlay grows behind
// the keys and results load out of sight. Pin the overlays to the visual
// viewport — the strip actually visible above the keyboard — while one is up.
// scale>1 is a pinch-zoom, not a keyboard, so it must not trigger this.
if (window.visualViewport) {
  const fitVvp=()=>{
    const vv=window.visualViewport;
    const kb=vv.scale<=1.05 && vv.height<innerHeight-1;
    if (kb) document.documentElement.style.setProperty('--vvp',Math.round(vv.height)+'px');
    else document.documentElement.style.removeProperty('--vvp');
  };
  visualViewport.addEventListener('resize',fitVvp);
  visualViewport.addEventListener('scroll',fitVvp);
  fitVvp();
}
function openSearchSheet() { $('#search-ovl').classList.remove('hide'); }
function closeSearchSheet() { $('#search-ovl').classList.add('hide'); }
function searchSheetOpen() { return !$('#search-ovl').classList.contains('hide'); }
$('#btn-search-close').addEventListener('click',closeSearchSheet);
$('#search-ovl').addEventListener('click',e=>{ if (e.target.id==='search-ovl') closeSearchSheet(); });
document.addEventListener('keydown',e=>{ if (e.key==='Escape' && searchSheetOpen()) closeSearchSheet(); });

// ---- nav drawer (slide-out menu) + tabs ----
let ACTIVE_TAB='player';
let tabAnims=[];
function showTab(name) {
  const prev=ACTIVE_TAB;
  ACTIVE_TAB=name;
  // main only widens for the lyrics island while the player tab is showing;
  // tab-search lets the CSS float the search island in the viewport's middle
  document.body.classList.toggle('tab-player',name==='player');
  document.body.classList.toggle('tab-search',name==='search');
  $('#page-player').classList.toggle('hide',name!=='player');
  $('#page-search').classList.toggle('hide',name!=='search');
  $('#page-settings').classList.toggle('hide',name!=='settings');
  document.querySelectorAll('.dtab').forEach(b=>{
    const on=b.dataset.tab===name;
    b.classList.toggle('sel',on);
    b.setAttribute('aria-selected',on?'true':'false');
  });
  document.querySelectorAll('#navbar .nitem').forEach(b=>{
    const on=b.dataset.tab===name;
    b.classList.toggle('sel',on);
    b.setAttribute('aria-selected',on?'true':'false');
  });
  // arriving at the media-control or search tab pops its cards in — slide up
  // + fade, the lyrics island trailing 60ms behind when it is open (same
  // idiom as its own toggle animation). Re-tapping the current tab never
  // re-pops; Settings is a static page and does not pop.
  tabAnims.forEach(a=>a.cancel()); tabAnims=[];
  const popSel=name==='player'?'#page-player':(name==='search'?'#page-search':'');
  if (popSel&&prev!==name&&!REDUCED_MOTION.matches&&$('#npcard').animate) {
    document.querySelectorAll(popSel+' .card:not(.hide)').forEach((c,i)=>{
      tabAnims.push(c.animate(
        [{opacity:0,transform:'translateY(18px)'},{opacity:1,transform:'none'}],
        {duration:280,delay:i*60,easing:'cubic-bezier(.05,.7,.1,1)',fill:'backwards'}));
    });
  }
}
function drawerOpen() { return $('#drawer').classList.contains('open'); }
function openDrawer() {
  $('#drawer').classList.add('open');
  $('#drawer').setAttribute('aria-hidden','false');
  $('#scrim').classList.add('show');
  $('#btn-menu').setAttribute('aria-expanded','true');
}
function closeDrawer() {
  $('#drawer').classList.remove('open');
  $('#drawer').setAttribute('aria-hidden','true');
  $('#scrim').classList.remove('show');
  $('#btn-menu').setAttribute('aria-expanded','false');
}
$('#btn-menu').addEventListener('click',()=>drawerOpen()?closeDrawer():openDrawer());
$('#btn-drawer-close').addEventListener('click',closeDrawer);
$('#scrim').addEventListener('click',closeDrawer);
document.querySelectorAll('.dtab').forEach(b=>
  b.addEventListener('click',()=>{ showTab(b.dataset.tab); closeDrawer(); }));
// the bottom navbar drives the remaining tabs (plus Settings, which is a page there)
document.querySelectorAll('#navbar .nitem').forEach(b=>
  b.addEventListener('click',()=>showTab(b.dataset.tab)));
// the search FAB (navbar layout only — menu mode searches from the drawer):
// opens the frosted overlay sheet and focuses the bar
$('#btn-search-fab').addEventListener('click',()=>{ openSearchSheet(); $('#q').focus(); });
document.addEventListener('keydown',e=>{ if (e.key==='Escape' && drawerOpen()) closeDrawer(); });

// ---- queue sheet (opened by the queue-count pill) ----
function openQueue() { $('#queue-sheet').classList.remove('hide'); }
function closeQueue() { $('#queue-sheet').classList.add('hide'); }
function queueOpen() { return !$('#queue-sheet').classList.contains('hide'); }
$('#qcount').addEventListener('click',openQueue);
$('#btn-queue-close').addEventListener('click',closeQueue);
$('#queue-sheet').addEventListener('click',e=>{ if (e.target.id==='queue-sheet') closeQueue(); });
document.addEventListener('keydown',e=>{ if (e.key==='Escape' && queueOpen()) closeQueue(); });

// ---- profile avatar: hover tooltip, tap to pin on touch ----
$('#profbtn').addEventListener('click',e=>{
  e.stopPropagation();
  if ($('#profwrap').classList.contains('linked')) $('#profwrap').classList.toggle('open');
});
document.addEventListener('click',e=>{
  if (!$('#profwrap').contains(e.target)) $('#profwrap').classList.remove('open');
});

// ---- settings: theme & accent (Material You style) ----
const PRESETS=[
  ['M3 Purple','#6750A4'],['Indigo','#6C7BFF'],['Blue','#4285F4'],['Cyan','#00ACC1'],
  ['Teal','#00897B'],['Green','#2E7D32'],['Orange','#EF6C00'],['Pink','#D81B60'],
];
const DEFAULT_ACCENT='#6750A4';
let ACCENT=localStorage.getItem('dini_accent')||localStorage.getItem('dcmusic_accent')||DEFAULT_ACCENT;
let THEME_MODE=localStorage.getItem('dini_theme')||localStorage.getItem('dcmusic_theme')||'system';

function buildSwatches() {
  $('#swatches').innerHTML=PRESETS.map(p=>
    '<button type="button" data-hex="'+p[1]+'" title="'+p[0]+'" aria-label="Accent: '+p[0]+'" style="background:'+p[1]+'"></button>'
  ).join('');
}
function syncSettingsUI() {
  document.querySelectorAll('#swatches button').forEach(b=>
    b.classList.toggle('sel',b.dataset.hex.toUpperCase()===ACCENT.toUpperCase()));
  document.querySelectorAll('#theme-seg .seg-btn').forEach(b=>
    b.classList.toggle('sel',b.dataset.themeMode===THEME_MODE));
  $('#accent-custom').value=ACCENT;
  $('#accent-hex').textContent=ACCENT.toUpperCase();
}
function setAccent(hex) {
  ACCENT=hex;
  localStorage.setItem('dini_accent',hex);
  window.dcmTheme.apply(ACCENT,THEME_MODE);
  syncSettingsUI();
}
function setThemeMode(m) {
  THEME_MODE=m;
  localStorage.setItem('dini_theme',m);
  window.dcmTheme.apply(ACCENT,THEME_MODE);
  syncSettingsUI();
}
$('#swatches').addEventListener('click',e=>{
  const b=e.target.closest('button[data-hex]'); if(b) setAccent(b.dataset.hex);
});
$('#accent-custom').addEventListener('input',e=>setAccent(e.target.value));
$('#accent-reset').addEventListener('click',()=>setAccent(DEFAULT_ACCENT));
$('#theme-seg').addEventListener('click',e=>{
  const b=e.target.closest('[data-theme-mode]'); if(b) setThemeMode(b.dataset.themeMode);
});
buildSwatches();
syncSettingsUI();

// ---- layout: menu (top bar + drawer) vs navbar (M3 bottom bar) ----
let LAYOUT=localStorage.getItem('dini_layout')==='navbar'?'navbar':'menu';
function applyLayout(m) {
  LAYOUT=(m==='navbar')?'navbar':'menu';
  document.documentElement.dataset.layout=LAYOUT;
  localStorage.setItem('dini_layout',LAYOUT);
  const navbar=(LAYOUT==='navbar');
  // single source of truth: the voice block, the settings cards and the search
  // card live in exactly one place at a time — drawer / overlay sheets in menu
  // mode, pages + the search sheet in navbar mode (ids and listeners survive
  // the move)
  const vb=$('#vcblock');
  (navbar?$('#page-player'):$('#drawer')).appendChild(vb);
  const sb=$('#settings-body');
  (navbar?$('#page-settings'):document.querySelector('#settings .sheet')).appendChild(sb);
  const shb=$('#search-body');
  (navbar?document.querySelector('#search-ovl .sheet'):$('#page-search')).appendChild(shb);
  if (navbar && settingsOpen()) { closeSettings(); showTab('settings'); }
  // search is a sheet in navbar mode, never a page: never leave the search
  // island showing on the main stage when the layout flips
  else if (navbar && ACTIVE_TAB==='search') showTab('player');
  if (!navbar && ACTIVE_TAB==='settings') showTab('player');
  document.querySelectorAll('#layout-seg .seg-btn').forEach(b=>
    b.classList.toggle('sel',b.dataset.layoutMode===LAYOUT));
}
$('#layout-seg').addEventListener('click',e=>{
  const b=e.target.closest('[data-layout-mode]'); if(b) applyLayout(b.dataset.layoutMode);
});
applyLayout(LAYOUT);

// ---- Discord account linking ----
$('#btn-gate-link').addEventListener('click',()=>{ location.href='/auth/discord'; });
$('#btn-link').addEventListener('click',()=>{ location.href='/auth/discord'; });
$('#btn-unlink').addEventListener('click',async()=>{
  const ok=await askConfirm({title:'Unlink Discord?',text:'You will need to link your account again to use the panel.',confirm:'Unlink'});
  if (!ok) return;
  try { await fetch('/auth/unlink',{method:'POST'}); } catch (e) {}
  location.href='/';
});
const _linkState=new URLSearchParams(location.search).get('link');
if (_linkState) {
  toast(_linkState==='denied'?'Discord authorization was cancelled.':'Discord linking failed — check the bot log.');
  history.replaceState(null,'','/');
}

if (!AUTH_REQUIRED) { boot(); } else if (TOKEN) { boot(); } else { showLogin(); $('#token').focus(); }
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _music_cog(request: web.Request):
    """The Music cog, or None when running without a bot (smoke tests)."""
    bot = request.config_dict.get("bot")
    if bot is None:
        return None
    return bot.get_cog("Music")


def _allowed_guild_ids(request: web.Request) -> "Optional[set[str]]":
    """Guild ids the linked session may drive.

    ``None`` means the linking gate is off (no store — e.g. smoke tests),
    so every guild the bot is in is fair game.
    """
    sess = request.get("session")
    if sess is None:
        return None
    return {str(g) for g in sess.get("guild_ids", [])}


def _guild_ok(request: web.Request, guild: "discord.Guild") -> bool:
    allowed = _allowed_guild_ids(request)
    return allowed is None or str(guild.id) in allowed


def _resolved_guild(request: web.Request) -> "Optional[discord.Guild]":
    """The guild the panel drives: one with an active player, else first guild.

    Restricted to the guilds the linked user shares with the bot.
    """
    bot = request.config_dict.get("bot")
    cog = _music_cog(request)
    if cog is not None:
        for player in cog._players.values():
            if player.guild is not None and _guild_ok(request, player.guild):
                return player.guild
        for guild in bot.guilds:  # type: ignore[union-attr]
            if _guild_ok(request, guild):
                return guild
    return None


def _guild_from(
    request: web.Request, body: Optional[dict] = None
) -> "Optional[discord.Guild]":
    """The guild a request targets.

    An explicit ``guild_id`` (query parameter for GETs, JSON body for POSTs)
    always wins, so the panel's server picker drives the right guild. When
    it's absent (or the id is stale), fall back to :func:`_resolved_guild`.
    Guilds the linked user isn't a member of are never returned.
    """
    raw = None
    if body is not None and body.get("guild_id") is not None:
        raw = body.get("guild_id")
    elif request.query.get("guild_id"):
        raw = request.query.get("guild_id")
    if raw is None:
        return _resolved_guild(request)
    bot = request.config_dict.get("bot")
    if bot is None:
        return None
    try:
        guild = bot.get_guild(int(raw))
    except (TypeError, ValueError):
        return None
    if guild is not None and not _guild_ok(request, guild):
        return None
    return guild


async def _json_body(request: web.Request) -> dict:
    """Best-effort JSON request body as a dict ({} when empty or invalid)."""
    try:
        data = await request.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _missing_voice_perms(
    channel: discord.VoiceChannel, guild: discord.Guild
) -> list[str]:
    """Voice permissions the bot would be missing in ``channel``."""
    perms = channel.permissions_for(guild.me)
    return [
        name
        for name, ok in (
            ("View Channel", perms.view_channel),
            ("Connect", perms.connect),
            ("Speak", perms.speak),
        )
        if not ok
    ]


def _track_json(track: Track) -> dict:
    return {
        "title": track.title,
        "url": track.url,
        "duration": track.duration,
        "channel": track.channel,
        "thumbnail": track.thumbnail,
        "requester": getattr(track.requester, "display_name", None) or None,
    }


def _result_json(result) -> dict:
    return {
        "title": result.title,
        "url": result.url,
        "duration": result.duration,
        "channel": result.channel,
        "thumbnail": result.thumbnail,
    }


def _json_error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status)


async def _get_player(request: web.Request, body: Optional[dict] = None):
    """Resolve (player, error_response) for the request's target guild.

    Player is None when no guild/player exists for it.
    """
    cog = _music_cog(request)
    guild = _guild_from(request, body)
    if cog is None or guild is None:
        return None, _json_error("Bot is offline.", 503)
    player = cog._players.get(guild.id)
    if player is None:
        return None, _json_error(
            f"Nothing is playing in **{guild.name}** — use Voice → Join first.",
            409,
        )
    return player, None


def _voice_state(player: MusicPlayer) -> dict:
    voice = player.voice
    channel = None
    if voice is not None and voice.channel is not None:
        channel = voice.channel.name
    return {
        "playing": bool(voice and voice.is_playing()),
        "paused": bool(voice and voice.is_paused()),
        "channel": channel,
    }


# ---------------------------------------------------------------------------
# routes: page
# ---------------------------------------------------------------------------

async def index(request: web.Request) -> web.Response:
    auth_required = "true" if request.config_dict.get("token") else "false"
    return web.Response(
        text=HTML_PAGE.replace("__AUTH_REQUIRED__", auth_required),
        content_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


# ---------------------------------------------------------------------------
# routes: state
# ---------------------------------------------------------------------------

async def guilds(request: web.Request) -> web.Response:
    """List the guilds the panel user may drive, for the server picker.

    Only servers where the bot *and* the linked Discord user overlap.
    """
    bot = request.config_dict.get("bot")
    if bot is None:
        return web.json_response({"guilds": []})
    cog = _music_cog(request)
    out = []
    for g in bot.guilds:
        if not _guild_ok(request, g):
            continue
        player = cog._players.get(g.id) if cog is not None else None
        icon = getattr(g, "icon", None)
        out.append(
            {
                # IDs as strings: snowflakes exceed JS safe-integer range.
                "id": str(g.id),
                "name": g.name,
                "voice_channels": len(g.voice_channels),
                "active": bool(player and player.is_active()),
                # CDN icon URL (downsized for a small avatar); None if no icon.
                "icon": icon.url.replace("size=1024", "size=64") if icon else None,
            }
        )
    # Servers with an active player first, then alphabetical.
    out.sort(key=lambda g: (not g["active"], g["name"].lower()))
    return web.json_response({"guilds": out})


async def get_state(request: web.Request) -> web.Response:
    bot = request.config_dict.get("bot")
    cog = _music_cog(request)
    guild = _guild_from(request)
    player = cog._players.get(guild.id) if cog is not None and guild else None
    bot_online = bot is not None and bot.is_ready()

    if player is None:
        return web.json_response({
            "connected": False,
            "bot_online": bot_online,
            "guild": guild.name if guild else "",
            "current": None,
            "queue": [],
            "repeat": RepeatMode.OFF.value,
            "volume": 0.0,
            "voice": None,
            "can_prev": False,
        })

    current = player.current
    cur_json = _track_json(current) if current else None
    if cur_json is not None:
        # Position lets the panel draw (and seek) the progress bar.
        pos = player.position
        cur_json["position"] = round(pos, 1) if pos is not None else None
    return web.json_response({
        "connected": True,
        "bot_online": bot_online,
        "guild": guild.name if guild else "",
        "current": cur_json,
        "queue": [_track_json(t) for t in player.queue],
        "repeat": player.repeat.value if hasattr(player.repeat, "value") else str(player.repeat or RepeatMode.OFF.value),
        "volume": float(player.volume),
        "voice": _voice_state(player),
        "can_prev": player.can_prev(),
    })


# ---------------------------------------------------------------------------
# routes: playback actions
# ---------------------------------------------------------------------------

async def pause(request: web.Request) -> web.Response:
    body = await _json_body(request)
    player, err = await _get_player(request, body)
    if err:
        return err
    ok = player.pause()
    return web.json_response(
        {"toast": "⏸ Paused" if ok else "Nothing to pause"},
        status=200 if ok else 409,
    )


async def resume(request: web.Request) -> web.Response:
    body = await _json_body(request)
    player, err = await _get_player(request, body)
    if err:
        return err
    ok = player.resume()
    return web.json_response(
        {"toast": "▶ Resumed" if ok else "Nothing to resume"},
        status=200 if ok else 409,
    )


async def skip(request: web.Request) -> web.Response:
    body = await _json_body(request)
    player, err = await _get_player(request, body)
    if err:
        return err
    track = player.skip()
    if track is None:
        return _json_error("Nothing to skip.", 409)
    return web.json_response({"toast": f"⏭ Skipped **{track.title}**"})


async def prev(request: web.Request) -> web.Response:
    body = await _json_body(request)
    player, err = await _get_player(request, body)
    if err:
        return err
    track = await player.prev()
    if track is None:
        return _json_error("Nothing to go back to.", 409)
    return web.json_response({"toast": f"⏮ Back to **{track.title}**"})


async def seek(request: web.Request) -> web.Response:
    """Jump the current track to a position (the panel's seek bar)."""
    body = await _json_body(request)
    player, err = await _get_player(request, body)
    if err:
        return err
    try:
        seconds = float(body.get("seconds"))
    except (TypeError, ValueError):
        return _json_error("Expected {seconds: <number>}.")
    ok = await player.seek(seconds)
    if not ok:
        return _json_error("Can't seek — nothing playing, or it's a live stream.", 409)
    # Report the clamped position the player actually landed on.
    pos = int(player.position or 0)
    m, s = divmod(pos, 60)
    return web.json_response({"toast": f"⏩ Jumped to {m}:{s:02d}"})


async def stop(request: web.Request) -> web.Response:
    body = await _json_body(request)
    cog = _music_cog(request)
    guild = _guild_from(request, body)
    player = cog._players.get(guild.id) if cog is not None and guild else None
    if player is None:
        return _json_error("Nothing is playing.", 409)
    cleared = await player.stop(purge=True)
    await player.disconnect()
    cog._players.pop(guild.id, None)  # type: ignore[union-attr]
    toast = "⏹ Stopped"
    if cleared:
        toast += f" and cleared {cleared} queued track(s)"
    return web.json_response({"toast": f"{toast}. 👋"})


async def set_volume(request: web.Request) -> web.Response:
    body = await _json_body(request)
    player, err = await _get_player(request, body)
    if err:
        return err
    try:
        level = int(body.get("volume"))
    except (ValueError, TypeError):
        return _json_error("Expected {volume: 0-100}.")
    level = max(0, min(100, level))
    player.set_volume(level)
    return web.json_response({"toast": f"🔊 Volume {level}%"})


async def set_repeat(request: web.Request) -> web.Response:
    body = await _json_body(request)
    player, err = await _get_player(request, body)
    if err:
        return err
    try:
        mode = RepeatMode(str(body.get("mode")))
    except ValueError:
        return _json_error("Mode must be off, track, or queue.")
    player.set_repeat(mode)
    return web.json_response({"toast": f"🔁 Repeat: {mode.value}"})


async def clear_queue(request: web.Request) -> web.Response:
    body = await _json_body(request)
    player, err = await _get_player(request, body)
    if err:
        return err
    cleared = player.clear_queue()
    return web.json_response({"toast": f"🧹 Cleared {cleared} track(s)"})


async def remove_track(request: web.Request) -> web.Response:
    """Remove one queued track (the queue row's ✕ button)."""
    body = await _json_body(request)
    url = str(body.get("url") or "").strip()
    if not url:
        return _json_error("Missing url.")
    player, err = await _get_player(request, body)
    if err:
        return err
    track = player.remove(url)
    if track is None:
        return _json_error("That track is no longer in the queue.", 404)
    return web.json_response({"toast": f"🗑️ Removed **{track.title}**"})


# ---------------------------------------------------------------------------
# routes: search & add
# ---------------------------------------------------------------------------

async def search(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        query = str(data.get("q") or "").strip()
    except Exception:
        return _json_error("Expected {q: ...}.")
    if not query:
        return _json_error("Search query is empty.")
    loop = asyncio.get_running_loop()
    try:
        results = await loop.run_in_executor(None, search_youtube, query, WEB_SEARCH_LIMIT)
    except Exception as exc:
        log.warning("Web search failed: %r", exc)
        return _json_error("Search failed — try again later.", 502)
    return web.json_response({"results": [_result_json(r) for r in results]})


async def add(request: web.Request) -> web.Response:
    """Queue a track — and auto-join voice so it actually starts playing.

    Accepts an optional ``channel_id`` (the panel's selected voice channel):
    when the bot isn't connected yet it joins that channel and starts
    playback, falling back to the last channel this player was in. Only if
    there's no channel to join at all does the track wait in the queue.
    """
    bot = request.config_dict.get("bot")
    cog = _music_cog(request)
    if bot is None or cog is None:
        return _json_error("Bot is offline.", 503)
    body = await _json_body(request)
    url = str(body.get("url") or "").strip()
    if not url:
        return _json_error("URL is empty.")
    guild = _guild_from(request, body)
    if guild is None:
        return _json_error("No server found for the bot.", 409)
    loop = asyncio.get_running_loop()

    player = cog._players.get(guild.id)
    connected = bool(player and player.voice and player.voice.is_connected())

    # Not in voice yet? Work out *where* to join before the slow URL
    # resolve, so a bad channel or missing permission fails fast.
    target: Optional[discord.VoiceChannel] = None
    if not connected:
        if body.get("channel_id") is not None:
            try:
                cid = int(body.get("channel_id"))
            except (TypeError, ValueError):
                cid = -1
            target = guild.get_channel(cid)
            if not isinstance(target, discord.VoiceChannel):
                return _json_error(
                    "That voice channel doesn't exist (or the bot can't see it).",
                    404,
                )
            missing = _missing_voice_perms(target, guild)
            if missing:
                log.warning(
                    "Web add: bot missing %s in #%s",
                    ", ".join(missing),
                    target.name,
                )
                return _json_error(
                    f"The bot is missing {' and '.join(missing)} permission in "
                    f"**#{target.name}**. Grant them to the bot's role and try again.",
                    403,
                )
        elif (
            player is not None
            and isinstance(player.voice_channel, discord.VoiceChannel)
            and player.voice_channel in guild.voice_channels
        ):
            # No explicit pick: rejoin the last channel this player used.
            target = player.voice_channel

    # Resolve the URL into a list of tracks (a playlist URL expands into
    # all its videos; everything else is a single track).
    if is_playlist_url(url):
        try:
            pl_title, entries = await loop.run_in_executor(
                None, fetch_playlist, url
            )
        except Exception as exc:
            log.warning("Web playlist fetch failed for %s: %r", url, exc)
            return _json_error("Could not load that playlist.", 502)
        if not entries:
            return _json_error("That playlist is empty or private.", 502)
        tracks = [
            Track(
                title=e.title,
                url=e.url,
                duration=e.duration,
                requester=None,
                thumbnail=e.thumbnail,
                channel=e.channel,
            )
            for e in entries
        ]
        verb = "Queued playlist"
        label = f"{pl_title} ({len(tracks)} track{'s' if len(tracks) != 1 else ''})"
    else:
        try:
            info = await loop.run_in_executor(None, resolve_stream, url)
        except Exception as exc:
            log.warning("Web add failed: %r", exc)
            return _json_error("Could not resolve that URL.", 502)
        tracks = [
            Track(
                title=info.get("title") or "Unknown title",
                url=info.get("webpage_url") or url,
                duration=info.get("duration"),
                requester=None,
                thumbnail=info.get("thumbnail"),
                channel=info.get("channel") or info.get("uploader"),
            )
        ]
        verb = "Added"
        label = tracks[0].title

    if player is None:
        player = MusicPlayer(bot, guild)
        cog._players[guild.id] = player

    for track in tracks:
        player.enqueue(track)

    voice = player.voice
    if voice and voice.is_connected():
        # Already in voice: just queue it (and kick off if idle).
        if not (voice.is_playing() or voice.is_paused()):
            await player.play_next()
        return web.json_response({"toast": f"➕ {verb} **{label}** to the queue"})

    if target is not None:
        try:
            await player.connect(target)
        except discord.ClientException as exc:
            log.warning("Web add: connect to #%s failed: %r", target.name, exc)
            return _json_error(
                f"{verb} **{label}** to the queue, but couldn't connect to "
                f"**#{target.name}**: {exc}",
                500,
            )
        await player.play_next()
        return web.json_response(
            {"toast": f"▶ {verb} **{label}** — playing in **#{target.name}**"}
        )

    return web.json_response({
        "toast": (
            f"➕ {verb} **{label}** to the queue"
            " — it will start when you Join a voice channel"
        )
    })


# ---------------------------------------------------------------------------
# routes: voice control
# ---------------------------------------------------------------------------

async def voice_channels(request: web.Request) -> web.Response:
    guild = _guild_from(request)
    if guild is None:
        return web.json_response({"guild_id": None, "channels": []})
    channels = [
        # IDs go as strings: Discord snowflakes exceed JS's safe integer
        # range, and JSON numbers would lose precision in the browser.
        {"id": str(c.id), "name": c.name}
        for c in guild.voice_channels
    ]
    return web.json_response({"guild_id": str(guild.id), "channels": channels})


async def voice_user_channel(request: web.Request) -> web.Response:
    """The voice channel the linked panel user is currently in.

    Powers the channel picker's "auto" option. Deliberately a separate
    endpoint: /api/voice/channels is polled every couple of seconds and must
    stay cache-only, while this is only hit when the user actually picks
    "auto" — so one fetch_member round-trip for an uncached member is fine.
    """
    sess = request.get("session") or {}
    uid = str((sess.get("user") or {}).get("id") or "")
    channel = None
    if uid.isdigit():
        guild = _guild_from(request)
        if guild is not None:
            member = guild.get_member(int(uid))
            if member is None:
                try:
                    member = await guild.fetch_member(int(uid))
                except discord.HTTPException as exc:
                    log.debug("Web auto channel: member lookup failed: %r", exc)
                    member = None
            vs = member.voice if member is not None else None
            if vs is not None and vs.channel is not None:
                channel = {"id": str(vs.channel.id), "name": vs.channel.name}
    return web.json_response({"channel": channel})


async def voice_join(request: web.Request) -> web.Response:
    bot = request.config_dict.get("bot")
    cog = _music_cog(request)
    if bot is None or cog is None:
        return _json_error("Bot is offline.", 503)

    body = await _json_body(request)
    try:
        channel_id = int(body.get("channel_id"))
    except (ValueError, TypeError):
        return _json_error("Expected {channel_id: ...}.")

    # Prefer the server the panel picked; fall back to scanning the guilds
    # the linked user shares with the bot (channel IDs are globally unique)
    # when no guild_id was sent or it's stale.
    candidates = [g for g in bot.guilds if _guild_ok(request, g)]
    channel = None
    guild = None
    gid = body.get("guild_id")
    if gid is not None:
        try:
            guild = bot.get_guild(int(gid))
        except (TypeError, ValueError):
            guild = None
        if guild is not None and not _guild_ok(request, guild):
            guild = None
    if guild is not None:
        ch = guild.get_channel(channel_id)
        if isinstance(ch, discord.VoiceChannel):
            channel = ch
    if channel is None or guild is None:
        channel, guild = None, None
        for g in candidates:
            ch = g.get_channel(channel_id)
            if isinstance(ch, discord.VoiceChannel):
                channel, guild = ch, g
                break
    if channel is None or guild is None:
        log.warning(
            "Web join: channel %s not found among %d guild(s)",
            channel_id,
            len(candidates),
        )
        return _json_error(
            "That voice channel doesn't exist (or the bot can't see it).", 404
        )

    # Pre-flight permission check so the panel can name exactly what's
    # missing instead of failing with a generic connect error.
    missing = _missing_voice_perms(channel, guild)
    if missing:
        log.warning(
            "Web join: bot missing %s in #%s", ", ".join(missing), channel.name
        )
        return _json_error(
            f"The bot is missing {' and '.join(missing)} permission in "
            f"**#{channel.name}**. Grant them to the bot's role and try again.",
            403,
        )

    player = cog._players.get(guild.id)
    try:
        if player is None:
            player = MusicPlayer(bot, guild)
            cog._players[guild.id] = player
        await player.connect(channel)
    except discord.ClientException as exc:
        log.warning("Web voice connect failed: %r", exc)
        return _json_error(
            f"Couldn't connect to voice: {exc}",
            500,
        )

    # If tracks were queued before joining, start playback right away.
    v = player.voice
    if player.queue and v and not (v.is_playing() or v.is_paused()):
        await player.play_next()

    return web.json_response({"toast": f"🔊 Joined **{channel.name}**"})


async def voice_leave(request: web.Request) -> web.Response:
    body = await _json_body(request)
    cog = _music_cog(request)
    guild = _guild_from(request, body)
    player = cog._players.get(guild.id) if cog is not None and guild else None
    if player is None:
        return _json_error("Not connected to voice.", 409)
    await player.stop(purge=True)
    await player.disconnect()
    cog._players.pop(guild.id, None)  # type: ignore[union-attr]
    return web.json_response({"toast": "👋 Left the voice channel"})


# ---------------------------------------------------------------------------
# routes: lyrics (lrclib.net)
# ---------------------------------------------------------------------------

_LRC_STAMP = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
# Decorative chunks YouTube music titles commonly carry around the real name.
_TITLE_JUNK = re.compile(
    r"[\(\[][^\)\]]*\b(?:official|video|audio|lyrics?|visuali[sz]er|mv|m/v|hq|hd|4k|"
    r"remaster(?:ed)?|explicit|topic|extended)\b[^\)\]]*[\)\]]",
    re.I,
)


def _split_artist_title(title: str) -> tuple[Optional[str], str]:
    """Best-effort 'Artist - Title' split for lyrics lookups.

    Strips decorations like '(Official Video)', then splits a leading
    'Artist - Song' segment off when present. Falls back to (None, title):
    the caller can still search by title alone.
    """
    t = re.sub(r"\s{2,}", " ", _TITLE_JUNK.sub(" ", title)).strip().strip("-–— \t")
    for sep in (" - ", " – ", " — "):
        if sep in t:
            artist, _, rest = t.partition(sep)
            if artist.strip() and rest.strip():
                return artist.strip(), rest.strip()
            break
    return None, (t or title.strip())


def parse_lrc(text: str) -> list[dict]:
    """Parse LRC lyrics into [{'t': seconds, 'text': line}].

    Handles multiple stamps per line ('[00:12.3][01:02]chorus') and 1-3
    digit fractions; metadata tags ('[ar:...]', '[ti:...]') are ignored.
    Returns [] for plain (unsynced) lyrics so the caller can fall back to
    text rendering.
    """
    out: list[dict] = []
    for raw in (text or "").splitlines():
        stamps = list(_LRC_STAMP.finditer(raw))
        if not stamps:
            continue
        body = _LRC_STAMP.sub("", raw).strip()
        if not body:
            continue
        for m in stamps:
            t = int(m.group(1)) * 60 + int(m.group(2))
            if m.group(3):
                t += int(m.group(3)) / 10 ** len(m.group(3))
            out.append({"t": round(t, 3), "text": body})
    out.sort(key=lambda ln: ln["t"])
    return out


def _norm_name(s: Optional[str]) -> str:
    """Canonical form for comparing song/artist names across sources.

    Lowercases, drops bracketed decorations (ASCII and CJK) and punctuation,
    and collapses whitespace, so 'You (feat. UMI)' and 'YOU!' both reduce to
    'you'. Used to vet fuzzy-search hits before trusting them.
    """
    s = re.sub(r"[\(\[（【][^）】\)\]]*[）】\)\]]", " ", s or "")
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    return re.sub(r"\s+", " ", s).strip().lower()


def _hit_matches(hit: dict, artist: Optional[str], title: str) -> bool:
    """True when a fuzzy-search hit is plausibly the very track being played.

    lrclib's search ranks loosely: for 'Fujii Kaze - You' its top hit was a
    *different* artist's Cantonese song whose title merely name-dropped both
    words ('Just you and me (and Fujii Kaze)'). Requiring the normalized
    artist and track names to agree keeps unrelated songs out.
    """
    if _norm_name(hit.get("trackName")) != _norm_name(title):
        return False
    if artist and _norm_name(hit.get("artistName")) != _norm_name(artist):
        return False
    return True


async def _lrclib_lookup(
    artist: Optional[str], title: str, duration: Optional[int]
) -> Optional[dict]:
    """Query lrclib.net for a track; return the raw JSON record or None.

    Tries the exact endpoint (with duration for a precise match), retries it
    without the duration — YouTube runtimes drift from studio cuts, so a MV
    with an intro can 404 the qualified lookup — then falls back to the
    fuzzy search, accepting only hits whose artist and track name actually
    match. Raises aiohttp.ClientError / asyncio.TimeoutError when the
    service is unreachable; the handler turns those into a clean JSON error.
    """
    timeout = aiohttp.ClientTimeout(total=LRCLIB_TIMEOUT)
    async with aiohttp.ClientSession(
        headers={"User-Agent": LRCLIB_UA}, timeout=timeout
    ) as http:
        params: dict = {"track_name": title}
        if artist:
            params["artist_name"] = artist
        if duration:
            params["duration"] = int(duration)
        async with http.get(LRCLIB_GET, params=params) as r:
            if r.status == 200:
                return await r.json(content_type=None)
            if r.status != 404:
                r.raise_for_status()
        # The runtime-qualified lookup can miss purely because the YouTube
        # edit is longer than the studio cut; retry without the duration.
        if duration:
            loose = {k: v for k, v in params.items() if k != "duration"}
            async with http.get(LRCLIB_GET, params=loose) as r:
                if r.status == 200:
                    return await r.json(content_type=None)
                if r.status != 404:
                    r.raise_for_status()
        # Fuzzy fallback — only hits that are genuinely this song are
        # accepted; anything else would mean showing another track's words.
        q = f"{artist} {title}".strip() if artist else title
        async with http.get(LRCLIB_SEARCH, params={"q": q}) as r:
            if r.status != 200:
                return None
            hits = await r.json(content_type=None)
        for hit in hits if isinstance(hits, list) else []:
            if not isinstance(hit, dict):
                continue
            if not (hit.get("syncedLyrics") or hit.get("plainLyrics")):
                continue
            if _hit_matches(hit, artist, title):
                return hit
        return None


def _cache_lyrics(key: str, payload: dict) -> None:
    """Store a lookup result, evicting the least-recently-used entry."""
    _lyrics_cache[key] = payload
    _lyrics_cache.move_to_end(key)
    while len(_lyrics_cache) > LYRICS_CACHE_MAX:
        _lyrics_cache.popitem(last=False)


async def lyrics(request: web.Request) -> web.Response:
    """Lyrics for the track the panel shows: GET /api/lyrics?url=&title=[&duration=].

    The frontend already has the track metadata from /api/state, so no player
    lookup is needed. Results (including misses) are cached per URL; network
    failures are NOT cached so reopening can retry.
    """
    q = request.query
    url = (q.get("url") or "").strip()
    title = (q.get("title") or "").strip()
    if not title:
        return _json_error("Expected ?title= (and ideally ?url=) for the track.")
    duration: Optional[int] = None
    try:
        if q.get("duration"):
            duration = int(float(q["duration"])) or None
    except (TypeError, ValueError):
        duration = None

    key = url or f"{title}|{duration or 0}"
    cached = _lyrics_cache.get(key)
    if cached is not None:
        _lyrics_cache.move_to_end(key)
        return web.json_response(cached)

    artist, clean = _split_artist_title(title)
    try:
        hit = await _lrclib_lookup(artist, clean, duration)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        # ValueError also covers malformed JSON from the upstream service.
        return _json_error("Lyrics service is unreachable right now.", 502)

    payload: dict = {"synced": False, "text": "", "source": "none"}
    if hit:
        lines = parse_lrc((hit.get("syncedLyrics") or "").strip())
        if lines:
            payload = {"synced": True, "lines": lines, "source": "lrclib"}
        else:
            plain = (hit.get("plainLyrics") or "").strip()
            if plain:
                payload = {"synced": False, "text": plain, "source": "lrclib"}
    _cache_lyrics(key, payload)
    return web.json_response(payload)


# ---------------------------------------------------------------------------
# 404 for unknown API routes (JSON instead of plain text)
# ---------------------------------------------------------------------------

async def api_notfound(request: web.Request) -> web.Response:
    return _json_error("Unknown endpoint.", 404)


# ---------------------------------------------------------------------------
# Discord OAuth2 account linking
# ---------------------------------------------------------------------------

def _public_base(request: web.Request) -> str:
    """Base URL Discord should redirect back to (reverse-proxy aware)."""
    override = (request.config_dict.get("public_url") or "").strip()
    if override:
        return override.rstrip("/")
    return f"{request.scheme}://{request.host}"


async def auth_discord(request: web.Request) -> web.Response:
    """Kick off the OAuth2 dance: bounce the browser to Discord."""
    client_id = request.config_dict.get("client_id")
    store = request.config_dict.get("store")
    if not client_id or store is None:
        return _json_error("Discord account linking is not configured on this panel.", 500)
    state = secrets.token_urlsafe(24)
    url = URL(OAUTH_AUTHORIZE_URL).update_query(
        {
            "client_id": client_id,
            "redirect_uri": _public_base(request) + "/auth/callback",
            "response_type": "code",
            "scope": "identify guilds",
            "state": state,
        }
    )
    resp = web.HTTPFound(str(url))
    resp.set_cookie(
        OAUTH_STATE_COOKIE, state, max_age=600, httponly=True, samesite="lax", path="/"
    )
    return resp


async def auth_callback(request: web.Request) -> web.Response:
    """OAuth2 redirect target: swap the code for a session, then back home."""
    if request.query.get("error"):
        return web.HTTPFound("/?link=denied")
    code = request.query.get("code", "")
    state = request.query.get("state", "")
    expected = request.cookies.get(OAUTH_STATE_COOKIE, "")
    client_id = request.config_dict.get("client_id")
    client_secret = request.config_dict.get("client_secret")
    store = request.config_dict.get("store")
    if (
        not code
        or not state
        or not expected
        or state != expected
        or not client_id
        or not client_secret
        or store is None
    ):
        log.warning("Discord OAuth callback rejected (missing/mismatched state, code, or config)")
        return web.HTTPFound("/?link=error")

    try:
        async with aiohttp.ClientSession() as http:
            async with http.post(
                OAUTH_TOKEN_URL,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": _public_base(request) + "/auth/callback",
                },
            ) as r:
                tok = await r.json(content_type=None)
            access = (tok or {}).get("access_token")
            if not access:
                log.warning("Discord token exchange failed: %s", tok)
                return web.HTTPFound("/?link=error")
            hdrs = {"Authorization": f"Bearer {access}"}
            async with http.get(f"{DISCORD_API}/users/@me", headers=hdrs) as r:
                user = await r.json(content_type=None)
            async with http.get(f"{DISCORD_API}/users/@me/guilds", headers=hdrs) as r:
                user_guilds = await r.json(content_type=None)
    except Exception as exc:
        log.warning("Discord OAuth exchange failed: %r", exc)
        return web.HTTPFound("/?link=error")

    guild_ids = [
        str(g["id"]) for g in (user_guilds or []) if isinstance(g, dict) and g.get("id")
    ]
    sid = store.create(
        {
            "id": str(user.get("id", "")),
            "username": user.get("username", ""),
            "global_name": user.get("global_name"),
            "avatar": user.get("avatar"),
        },
        guild_ids,
    )
    resp = web.HTTPFound("/")
    resp.set_cookie(
        SESSION_COOKIE, sid, max_age=SESSION_MAX_AGE, httponly=True, samesite="lax", path="/"
    )
    resp.del_cookie(OAUTH_STATE_COOKIE, path="/")
    return resp


async def auth_unlink(request: web.Request) -> web.Response:
    """Drop the caller's session (the settings card's Unlink button)."""
    store = request.config_dict.get("store")
    sid = request.cookies.get(SESSION_COOKIE, "")
    if store is not None and sid:
        store.delete(sid)
    resp = web.json_response({"ok": True})
    resp.del_cookie(SESSION_COOKIE, path="/")
    return resp


async def api_me(request: web.Request) -> web.Response:
    """The linked Discord user (session guaranteed by the middleware)."""
    sess = request.get("session")
    if not sess:
        # Linking gate is off (no store): nothing is linked.
        return web.json_response({"linked": False}, status=404)
    user = sess["user"]
    avatar = user.get("avatar")
    avatar_url = (
        f"https://cdn.discordapp.com/avatars/{user['id']}/{avatar}.png"
        if avatar and user.get("id")
        else None
    )
    return web.json_response(
        {
            "id": user.get("id"),
            "username": user.get("username", ""),
            "global_name": user.get("global_name"),
            "avatar_url": avatar_url,
        }
    )


# ---------------------------------------------------------------------------
# auth middleware
# ---------------------------------------------------------------------------

@web.middleware
async def auth_middleware(request: web.Request, handler):
    token = request.config_dict.get("token")
    if token and request.path.startswith("/api/"):
        header = request.headers.get("Authorization", "")
        if header != f"Bearer {token}":
            return web.json_response({"error": "Unauthorized"}, status=401)
    store = request.config_dict.get("store")
    if store is not None and request.path.startswith("/api/"):
        sid = request.cookies.get(SESSION_COOKIE, "")
        sess = store.get(sid) if sid else None
        if sess is None:
            return web.json_response(
                {
                    "error": "link_required",
                    "message": "Link your Discord account to use the panel.",
                },
                status=401,
            )
        request["session"] = sess
    return await handler(request)


# ---------------------------------------------------------------------------
# app factory
# ---------------------------------------------------------------------------

def build_app(
    bot=None,
    token=None,
    client_id=None,
    client_secret=None,
    session_path=None,
) -> web.Application:
    """Build the aiohttp app. ``bot`` may be None (page/API still served).

    Discord account linking is enforced when ``session_path`` is given (the
    bot always passes one); without it the linking gate stays off, which
    keeps headless smoke tests simple.
    """
    app = web.Application(middlewares=[auth_middleware])
    app["bot"] = bot
    app["token"] = token
    app["client_id"] = client_id
    app["client_secret"] = client_secret
    app["public_url"] = os.getenv("WEB_PUBLIC_URL", "").strip()
    app["store"] = SessionStore(session_path) if session_path is not None else None

    app.router.add_get("/", index)
    app.router.add_get("/auth/discord", auth_discord)
    app.router.add_get("/auth/callback", auth_callback)
    app.router.add_post("/auth/unlink", auth_unlink)
    app.router.add_get("/api/guilds", guilds)
    app.router.add_get("/api/me", api_me)
    app.router.add_get("/api/state", get_state)
    app.router.add_post("/api/pause", pause)
    app.router.add_post("/api/resume", resume)
    app.router.add_post("/api/skip", skip)
    app.router.add_post("/api/prev", prev)
    app.router.add_post("/api/seek", seek)
    app.router.add_post("/api/stop", stop)
    app.router.add_post("/api/volume", set_volume)
    app.router.add_post("/api/repeat", set_repeat)
    app.router.add_post("/api/clear", clear_queue)
    app.router.add_post("/api/remove", remove_track)
    app.router.add_post("/api/search", search)
    app.router.add_post("/api/add", add)
    app.router.add_get("/api/voice/channels", voice_channels)
    app.router.add_get("/api/voice/user-channel", voice_user_channel)
    app.router.add_post("/api/voice/join", voice_join)
    app.router.add_post("/api/voice/leave", voice_leave)
    app.router.add_get("/api/lyrics", lyrics)
    # catch-all (registered last so real routes win): JSON 404 for /api/*
    app.router.add_route("*", "/api/{rest:.*}", api_notfound)

    return app
