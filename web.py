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
import secrets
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
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Roboto:wght@400;500;700&display=swap" media="print" onload="this.media='all'">
<script>
// Material Design 3 theme bootstrap: derives a full M3 color scheme from the
// saved accent color and applies it before first paint (no flash of wrong
// colors). Exposed as window.dcmTheme for the settings tab.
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
  --md-font:'Roboto',system-ui,-apple-system,'Segoe UI',sans-serif;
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
::selection{background:var(--md-primary-container);color:var(--md-on-primary-container)}
:focus-visible{outline:2px solid var(--md-primary);outline-offset:2px}
.mut{color:var(--md-on-surface-variant)}
.hide{display:none!important}
[hidden]{display:none!important}

/* -- top app bar -- */
.appbar{position:sticky;top:0;z-index:20;display:flex;align-items:center;gap:12px;min-height:64px;padding:10px 20px;background:var(--md-surface)}
.appbar h1{margin:0;font-size:22px;line-height:28px;font-weight:400;letter-spacing:0;white-space:nowrap}
.appbar h1 .accent{color:var(--md-primary);font-weight:500}
.appbar .spacer{flex:1}

/* -- status chip (assist chip) -- */
.chip{display:inline-flex;align-items:center;gap:8px;height:32px;padding:0 14px;border:1px solid var(--md-outline-variant);border-radius:8px;font-size:13px;line-height:1;color:var(--md-on-surface-variant);white-space:nowrap}
.chip .dot{width:8px;height:8px;border-radius:50%;background:var(--md-on-surface-variant);flex:none}
#conn b{font-weight:500}
#conn.on .dot{background:var(--md-ok)}#conn.on b{color:var(--md-ok)}
#conn.off .dot{background:var(--md-error)}#conn.off b{color:var(--md-error)}
#conn.idle .dot{background:var(--md-warn)}#conn.idle b{color:var(--md-warn)}

/* -- tabs -- */
.tabs{position:sticky;top:64px;z-index:19;display:flex;padding:0 12px;background:var(--md-surface);border-bottom:1px solid var(--md-outline-variant)}
.tab{position:relative;flex:1;max-width:280px;display:flex;align-items:center;justify-content:center;gap:8px;height:48px;padding:0 16px;border:0;border-radius:0;background:transparent;color:var(--md-on-surface-variant);font-size:14px;font-weight:500;letter-spacing:.1px;cursor:pointer;transition:background .15s,color .15s}
.tab svg{width:22px;height:22px;fill:currentColor;flex:none}
.tab:hover{background:color-mix(in srgb,var(--md-on-surface) 6%,transparent)}
.tab.active{color:var(--md-primary)}
.tab::after{content:'';position:absolute;left:20%;right:20%;bottom:0;height:3px;border-radius:3px 3px 0 0;background:var(--md-primary);transform:scaleX(0);transition:transform .25s cubic-bezier(.2,0,0,1)}
.tab.active::after{transform:scaleX(1)}

/* -- layout & cards -- */
main{max-width:1000px;margin:0 auto;padding:20px 20px 56px}
.tabpanel{display:grid;gap:16px}
.card{background:var(--md-surface-container);border-radius:12px;padding:18px 20px;box-shadow:var(--md-e1)}
.card h2{margin:0 0 12px;font-size:14px;line-height:20px;font-weight:500;letter-spacing:.1px;color:var(--md-on-surface-variant)}
.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}

/* -- buttons (M3: pill, label-large, state layers) -- */
button{display:inline-flex;align-items:center;justify-content:center;gap:8px;height:40px;padding:0 20px;border:1px solid color-mix(in srgb,var(--md-outline) 35%,transparent);border-radius:999px;background:transparent;color:var(--md-primary);font:500 14px/20px var(--md-font);letter-spacing:.1px;cursor:pointer;white-space:nowrap;transition:background .15s,box-shadow .15s,border-color .15s,color .15s;-webkit-tap-highlight-color:transparent}
button:hover{background:color-mix(in srgb,var(--md-primary) 8%,transparent)}
button:active{background:color-mix(in srgb,var(--md-primary) 12%,transparent)}
button:disabled{opacity:.38;cursor:not-allowed;background:transparent;box-shadow:none}
button.primary{background:var(--md-primary);border-color:transparent;color:var(--md-on-primary)}
button.primary:hover{background:color-mix(in srgb,var(--md-primary) 92%,var(--md-on-primary));box-shadow:var(--md-e1)}
button.primary:active{background:color-mix(in srgb,var(--md-primary) 86%,var(--md-on-primary))}
button.primary:disabled{background:var(--md-on-surface);color:var(--md-surface-container);opacity:.38}
button.tonal{background:var(--md-secondary-container);border-color:transparent;color:var(--md-on-secondary-container)}
button.tonal:hover{background:color-mix(in srgb,var(--md-secondary-container) 90%,var(--md-on-secondary-container));box-shadow:var(--md-e1)}
button.tonal:active{background:color-mix(in srgb,var(--md-secondary-container) 80%,var(--md-on-secondary-container))}
button.danger{color:var(--md-error);border-color:color-mix(in srgb,var(--md-error) 35%,transparent)}
button.danger:hover{background:color-mix(in srgb,var(--md-error) 8%,transparent)}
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

/* -- now playing -- */
.now{display:flex;gap:16px;align-items:center;min-height:76px}
.now img{width:124px;height:70px;object-fit:cover;border-radius:12px;background:var(--md-surface-container-high);flex:none}
.now .meta{min-width:0;flex:1}
.now .title{font-size:20px;line-height:26px;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.now .sub{color:var(--md-on-surface-variant);font-size:13px;margin-top:4px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bar{height:4px;background:var(--md-surface-variant);border-radius:2px;margin-top:10px;overflow:hidden}
.bar>i{display:block;height:100%;width:0;background:var(--md-primary);border-radius:2px;transition:width 1.8s linear}
.ctl-label{margin-left:10px;color:var(--md-on-surface-variant);font-size:13px;font-weight:500}
.ctl-val{color:var(--md-on-surface-variant);font-size:13px;min-width:40px;font-variant-numeric:tabular-nums}
.vc-state{color:var(--md-on-surface-variant);font-size:13px}

/* -- queue table (M3 data table) -- */
.q{max-height:300px;overflow:auto;margin:0 -8px}
.q table{width:100%;border-collapse:collapse;font-size:14px}
.q th{text-align:left;color:var(--md-on-surface-variant);font-weight:500;font-size:12px;letter-spacing:.4px;padding:6px 8px;border-bottom:1px solid var(--md-outline-variant);position:sticky;top:0;background:var(--md-surface-container)}
.q td{padding:8px;border-top:1px solid var(--md-outline-variant);vertical-align:middle}
.q tbody tr:first-child td{border-top:0}
.q tbody tr:hover td{background:color-mix(in srgb,var(--md-on-surface) 4%,transparent)}
.q td:nth-child(2){color:var(--md-on-surface-variant);width:64px;text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
.q td button{height:32px;width:32px;padding:0;border:0;border-radius:999px;color:var(--md-error)}
.q td button:hover{background:color-mix(in srgb,var(--md-error) 8%,transparent)}
.q::-webkit-scrollbar{width:8px}
.q::-webkit-scrollbar-thumb{background:var(--md-outline-variant);border-radius:4px}
.q::-webkit-scrollbar-thumb:hover{background:var(--md-outline)}

/* -- chips & pills -- */
.pill{display:inline-flex;align-items:center;height:28px;padding:0 12px;border-radius:8px;background:var(--md-surface-container-high);color:var(--md-on-surface-variant);font-size:13px;font-weight:500}
.pill.on{background:var(--md-primary-container);color:var(--md-on-primary-container)}

/* -- search results (M3 list items) -- */
.results{display:grid;gap:4px;margin-top:12px}
.res{display:flex;gap:12px;align-items:center;padding:8px;border-radius:12px;transition:background .15s}
.res:hover{background:color-mix(in srgb,var(--md-on-surface) 4%,transparent)}
.res>div{flex:1;min-width:0}
.res img{width:84px;height:48px;object-fit:cover;border-radius:8px;background:var(--md-surface-container-high);flex:none}
.res .rt{font-size:15px;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.res .rs{color:var(--md-on-surface-variant);font-size:13px;margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.res button{height:36px;padding:0 16px}

/* -- snackbar -- */
#toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%) translateY(8px);max-width:min(560px,92vw);background:var(--md-inverse-surface);color:var(--md-inverse-on-surface);border-radius:8px;padding:13px 16px;font-size:14px;line-height:20px;opacity:0;pointer-events:none;transition:opacity .2s,transform .2s;box-shadow:var(--md-e2);z-index:50}
#toast.show{opacity:1;transform:translateX(-50%) translateY(0)}

/* -- login & link gate (M3 dialog) -- */
#login,#gate{position:fixed;inset:0;background:var(--md-surface);display:flex;align-items:center;justify-content:center;z-index:100;padding:20px}
#login form,#gate form{background:var(--md-surface-container);border-radius:28px;padding:28px 24px 24px;width:min(360px,100%);display:grid;gap:14px;box-shadow:var(--md-e2)}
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

/* -- settings tab -- */
.set-row{display:flex;flex-wrap:wrap;gap:14px;align-items:center;padding:12px 0}
.set-row+.set-row{border-top:1px solid var(--md-outline-variant)}
.set-label{width:70px;flex:none;font-size:13px;font-weight:500;color:var(--md-on-surface-variant)}
.seg{display:inline-flex;border:1px solid var(--md-outline);border-radius:999px;overflow:hidden}
.seg .seg-btn{height:40px;padding:0 18px;border:0;border-radius:0;background:transparent;color:var(--md-on-surface);font:500 14px/20px var(--md-font);cursor:pointer}
.seg .seg-btn+.seg-btn{border-left:1px solid var(--md-outline)}
.seg .seg-btn:hover{background:color-mix(in srgb,var(--md-on-surface) 6%,transparent)}
.seg .seg-btn.sel{background:var(--md-secondary-container);color:var(--md-on-secondary-container)}
.seg .seg-btn.sel::before{content:'✓';margin-right:6px;font-size:13px}
.swatches{display:flex;flex-wrap:wrap;gap:12px}
.swatches button{width:36px;height:36px;min-width:0;padding:0;border:0;border-radius:50%;box-shadow:inset 0 0 0 1px rgba(0,0,0,.12);transition:transform .12s}
.swatches button:hover{transform:scale(1.1);background:inherit}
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
.srv-menu{position:absolute;z-index:60;top:calc(100% + 6px);left:0;min-width:100%;width:max-content;max-width:320px;max-height:320px;overflow:auto;background:var(--md-surface-container);border:1px solid var(--md-outline);border-radius:12px;box-shadow:var(--md-e2);padding:6px}
.srv-item{display:flex;align-items:center;gap:10px;width:100%;padding:8px 10px;border:0;border-radius:8px;background:transparent;color:var(--md-on-surface);font:400 14px/20px var(--md-font);cursor:pointer;text-align:left}
.srv-item:hover{background:color-mix(in srgb,var(--md-on-surface) 6%,transparent)}
.srv-item.sel{background:var(--md-secondary-container);color:var(--md-on-secondary-container)}
.srv-item .nm{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.srv-item .st{flex:none;font-size:12px;color:var(--md-on-surface-variant)}

@media(max-width:640px){
  .appbar{padding:10px 14px}
  .appbar h1{font-size:18px}
  main{padding:14px 12px 48px}
  .card{padding:14px}
  .now img{width:92px;height:52px}
  .tab{padding:0 8px}
  .set-label{width:100%}
}
@media(prefers-reduced-motion:reduce){
  *,*::before,*::after{transition:none!important;animation:none!important}
}

</style>
</head>
<body>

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
<h1>Dini <span class="accent">· control panel</span></h1>
<div class="spacer"></div>
<div id="conn" class="chip off" title="Bot connection status"><span class="dot"></span>bot: <b id="conntx">offline</b></div>
</header>

<nav class="tabs" role="tablist" aria-label="Panel sections">
<button class="tab active" type="button" role="tab" id="tabbtn-player" data-tab="player" aria-selected="true" aria-controls="tab-player"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5v14l11-7z"/></svg>Player</button>
<button class="tab" type="button" role="tab" id="tabbtn-settings" data-tab="settings" aria-selected="false" aria-controls="tab-settings"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19.14 12.94c.04-.3.06-.61.06-.94 0-.32-.02-.64-.07-.94l2.03-1.58a.49.49 0 0 0 .12-.61l-1.92-3.32a.49.49 0 0 0-.59-.22l-2.39.96c-.5-.38-1.03-.7-1.62-.94l-.36-2.54a.484.484 0 0 0-.48-.41h-3.84c-.24 0-.43.17-.47.41l-.36 2.54c-.59.24-1.13.57-1.62.94l-2.39-.96a.49.49 0 0 0-.59.22L2.74 8.87c-.12.21-.08.47.12.61l2.03 1.58c-.05.3-.09.63-.09.94s.02.64.07.94l-2.03 1.58a.49.49 0 0 0-.12.61l1.92 3.32c.12.22.37.29.59.22l2.39-.96c.5.38 1.03.7 1.62.94l.36 2.54c.05.24.24.41.48.41h3.84c.24 0 .44-.17.47-.41l.36-2.54c.59-.24 1.13-.56 1.62-.94l2.39.96c.22.08.47 0 .59-.22l1.92-3.32a.49.49 0 0 0-.12-.61l-2.03-1.58zM12 15.5a3.5 3.5 0 1 1 0-7 3.5 3.5 0 0 1 0 7z"/></svg>Settings</button>
</nav>

<main>

<div id="tab-player" class="tabpanel" role="tabpanel" aria-labelledby="tabbtn-player">

<section class="card">
<h2>Now playing</h2>
<div class="now">
<img id="thumb" class="hide" alt="">
<div class="meta">
<div class="title" id="ntitle">Nothing playing</div>
<div class="sub" id="nsub"></div>
<div class="bar"><i id="nbar"></i></div>
</div>
</div>
<div class="row" style="margin-top:14px">
<button id="btn-play" class="primary">▶ Resume</button>
<button id="btn-pause" class="tonal">⏸ Pause</button>
<button id="btn-skip" class="tonal">⏭ Skip</button>
<button id="btn-stop" class="danger">⏹ Stop</button>
<span class="ctl-label">Volume</span>
<input type="range" id="vol" min="0" max="100" value="50" style="width:140px">
<span id="volt" class="ctl-val">50%</span>
<span class="ctl-label">Repeat</span>
<select id="repeat">
<option value="off">off</option>
<option value="track">track</option>
<option value="queue">queue</option>
</select>
<span id="qcount" class="pill">0 in queue</span>
</div>
</section>

<section class="card">
<h2>Search &amp; add</h2>
<div class="row">
<input type="text" id="q" placeholder="Search YouTube or paste a video/playlist URL" style="flex:1;min-width:220px">
<button id="btn-search" class="primary">Search</button>
<button id="btn-addurl">Add URL</button>
</div>
<div class="results" id="results"></div>
</section>

<section class="card">
<h2>Queue</h2>
<div class="q">
<table>
<thead><tr><th>Track</th><th>Length</th><th>Channel</th><th>Added by</th><th></th></tr></thead>
<tbody id="queuebox"><tr><td colspan="5" class="mut">Queue is empty — search above or drop a URL.</td></tr></tbody>
</table>
</div>
<div class="row" style="margin-top:12px">
<button id="btn-clearq" class="danger">Clear queue</button>
</div>
</section>

<section class="card">
<h2>Voice channel</h2>
<div class="row">
<label class="srv" title="Pick which server the panel controls">server</label>
<div class="srvpick" id="guildpick">
<button type="button" id="guildbtn" class="srv-btn" aria-haspopup="listbox" aria-expanded="false">
<span id="guild-icowrap" class="gico-wrap"></span>
<span id="guild-label" class="srv-label">— auto —</span>
<span class="caret" aria-hidden="true">▾</span>
</button>
<div id="guild-menu" class="srv-menu hide" role="listbox" aria-label="Servers"></div>
</div>
<select id="vchan" style="min-width:220px"></select>
<button id="btn-join" class="primary">Join</button>
<button id="btn-leave" class="danger">Leave</button>
<span id="vc-state" class="vc-state"></span>
</div>
</section>

</div>

<div id="tab-settings" class="tabpanel hide" role="tabpanel" aria-labelledby="tabbtn-settings">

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

</main>
<div id="toast" role="status"></div>
<script>
const $=s=>document.querySelector(s);
const AUTH_REQUIRED=__AUTH_REQUIRED__;
let TOKEN=localStorage.getItem('dini_token')||localStorage.getItem('dcmusic_token')||'';
let POLL=null, VOL=50, REPEAT='off', GATED=false, GUILDS=[], GUILD=localStorage.getItem('dini_guild')||localStorage.getItem('dcmusic_guild')||'';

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
  $('#ntitle').textContent='Bot is not running';
  $('#nsub').textContent=''; $('#thumb').removeAttribute('src'); $('#nbar').style.width='0%';
  $('#qcount').textContent='0 in queue';
  $('#queuebox').innerHTML='<tr><td colspan="5">Nothing queued.</td></tr>';
}

function renderIdle(s) {
  setBadge('idle','online · not in voice');
  $('#ntitle').textContent=(s&&s.guild)?('Bot online in '+s.guild+' — nothing playing'):'Bot online — not in a voice channel';
  $('#nsub').textContent='Join one from the Voice section, then search or drop a URL.';
  $('#thumb').removeAttribute('src'); $('#nbar').style.width='0%';
  $('#qcount').textContent='0 in queue';
  $('#queuebox').innerHTML='<tr><td colspan="5">Nothing queued.</td></tr>';
  $('#vc-state').textContent='not connected';
}

function fmtDur(sec) {
  if (!sec && sec!==0) return 'live';
  sec=Math.floor(sec);
  const h=Math.floor(sec/3600), m=Math.floor((sec%3600)/60), s2=sec%60;
  const p=n=>String(n).padStart(2,'0');
  return h?h+':'+p(m)+':'+p(s2):m+':'+p(s2);
}

function renderState(s) {
  const cur=s.current;
  if (cur) {
    $('#ntitle').textContent=cur.title;
    $('#nsub').textContent=[cur.channel,fmtDur(cur.duration)].filter(Boolean).join('  ·  ');
    if (cur.thumbnail) $('#thumb').src=cur.thumbnail; else $('#thumb').removeAttribute('src');
    const pct=cur.duration?Math.min(100,100*(cur.position||0)/cur.duration):0;
    $('#nbar').style.width=pct+'%';
  } else {
    $('#ntitle').textContent='Nothing playing';
    $('#nsub').textContent='';
    $('#thumb').removeAttribute('src');
    $('#nbar').style.width='0%';
  }
  $('#qcount').textContent=s.queue.length+' in queue';
  const qb=$('#queuebox');
  if (!s.queue.length) {
    qb.innerHTML='<tr><td colspan="5">Queue is empty — search above or drop a URL.</td></tr>';
  } else {
    qb.innerHTML=s.queue.map(t=>
      '<tr><td title="'+esc(t.url)+'">'+esc(t.title)+'</td><td>'+fmtDur(t.duration)+'</td>'+
      '<td>'+esc(t.channel||'—')+'</td><td>'+
      (t.requester?'<span class="mut">'+esc(t.requester)+'</span>':'<span class="mut">web</span>')+'</td>'+
      '<td><button class="danger" data-rm="'+esc(t.url)+'">✕</button></td></tr>').join('');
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
  const rb=$('#repeat');
  if (rb.value!==REPEAT) rb.value=REPEAT;
  rb.classList.toggle('on',REPEAT!=='off');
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

$('#btn-play').addEventListener('click',()=>act('/api/resume'));
$('#btn-pause').addEventListener('click',()=>act('/api/pause'));
$('#btn-skip').addEventListener('click',()=>act('/api/skip'));
$('#btn-stop').addEventListener('click',async()=>{
  if (!confirm('Stop playback and clear the queue?')) return;
  await act('/api/stop');
});
$('#vol').addEventListener('input',e=>{$('#volt').textContent=e.target.value+'%';});
$('#vol').addEventListener('change',e=>act('/api/volume',{volume:+e.target.value}));
$('#repeat').addEventListener('change',e=>act('/api/repeat',{mode:e.target.value}));
$('#btn-search').addEventListener('click',doSearch);
$('#q').addEventListener('keydown',e=>{if(e.key==='Enter')doSearch();});
$('#btn-addurl').addEventListener('click',async()=>{
  const u=$('#q').value.trim();
  if (!/^https?:\\/\\//.test(u)) return toast('Enter a YouTube URL or search term');
  // Send the selected voice channel so /api/add can auto-join and play.
  await act('/api/add',{url:u,channel_id:$('#vchan').value||null});
});
$('#results').addEventListener('click',async e=>{
  const btn=e.target.closest('button[data-add]'); if(!btn)return;
  await act('/api/add',{url:btn.dataset.add,channel_id:$('#vchan').value||null});
  btn.disabled=true; btn.textContent='added ✓';
});
$('#btn-clearq').addEventListener('click',async()=>{
  if (!confirm('Clear the whole queue?')) return;
  await act('/api/clear');
});
$('#queuebox').addEventListener('click',async e=>{
  const btn=e.target.closest('button[data-rm]'); if(!btn)return;
  btn.disabled=true;
  await act('/api/remove',{url:btn.dataset.rm});
});
$('#btn-join').addEventListener('click',async()=>{
  const ch=$('#vchan').value;
  if (!ch) return toast('Pick a voice channel first');
  await act('/api/voice/join',{channel_id:ch});
});
$('#btn-leave').addEventListener('click',()=>act('/api/voice/leave'));

async function doSearch() {
  const qv=$('#q').value.trim();
  if (!qv) return toast('Type something to search for');
  const box=$('#results');
  box.innerHTML='<div class="mut">Searching…</div>';
  try {
    const d=await api('/api/search',{method:'POST',body:JSON.stringify({q:qv})});
    if (!d.results.length) { box.innerHTML='<div class="mut">No results.</div>'; return; }
    box.innerHTML=d.results.map((r,i)=>
      '<div class="res"><div><div class="rt">'+esc(r.title)+'</div>'+
      '<div class="rs">'+esc(r.channel||'')+(r.duration?'  ·  '+fmtDur(r.duration):'')+'</div></div>'+
      '<button class="primary" data-add="'+esc(r.url)+'">Add</button></div>').join('');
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
    sel.innerHTML='<option value="">— choose channel —</option>'+
      d.channels.map(c=>'<option value="'+esc(c.id)+'">'+esc(c.name)+'</option>').join('');
    if (cur && [...sel.options].some(o=>o.value===cur)) sel.value=cur;
  } catch (e) {}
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
    $('#link-name').textContent=d.global_name||d.username||'Linked account';
    $('#link-sub').textContent='@'+(d.username||'');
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
document.addEventListener('click',e=>{ if (!e.target.closest('#guildpick')) closeGuildMenu(); });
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

// ---- tabs ----
function showTab(name) {
  $('#tab-player').classList.toggle('hide', name!=='player');
  $('#tab-settings').classList.toggle('hide', name!=='settings');
  document.querySelectorAll('.tab').forEach(b=>{
    const on=b.dataset.tab===name;
    b.classList.toggle('active',on);
    b.setAttribute('aria-selected',on?'true':'false');
  });
}
document.querySelectorAll('.tab').forEach(b=>b.addEventListener('click',()=>showTab(b.dataset.tab)));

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

// ---- Discord account linking ----
$('#btn-gate-link').addEventListener('click',()=>{ location.href='/auth/discord'; });
$('#btn-link').addEventListener('click',()=>{ location.href='/auth/discord'; });
$('#btn-unlink').addEventListener('click',async()=>{
  if (!confirm('Unlink your Discord account? You will need to link again to use the panel.')) return;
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
        })

    current = player.current
    return web.json_response({
        "connected": True,
        "bot_online": bot_online,
        "guild": guild.name if guild else "",
        "current": _track_json(current) if current else None,
        "queue": [_track_json(t) for t in player.queue],
        "repeat": player.repeat.value if hasattr(player.repeat, "value") else str(player.repeat or RepeatMode.OFF.value),
        "volume": float(player.volume),
        "voice": _voice_state(player),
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
        results = await loop.run_in_executor(None, search_youtube, query)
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
    app.router.add_post("/api/stop", stop)
    app.router.add_post("/api/volume", set_volume)
    app.router.add_post("/api/repeat", set_repeat)
    app.router.add_post("/api/clear", clear_queue)
    app.router.add_post("/api/remove", remove_track)
    app.router.add_post("/api/search", search)
    app.router.add_post("/api/add", add)
    app.router.add_get("/api/voice/channels", voice_channels)
    app.router.add_post("/api/voice/join", voice_join)
    app.router.add_post("/api/voice/leave", voice_leave)
    # catch-all (registered last so real routes win): JSON 404 for /api/*
    app.router.add_route("*", "/api/{rest:.*}", api_notfound)

    return app
