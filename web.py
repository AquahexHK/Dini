"""Self-contained web control panel for dcmusic.

Serves a single HTML page (vanilla JS, no external assets) plus a JSON API
that drives the Music cog's players. All API calls require a bearer token.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

import aiohttp
import discord
from aiohttp import web

from player import (
    MusicPlayer,
    RepeatMode,
    Track,
    is_url,
    resolve_stream,
    search_youtube,
)

log = logging.getLogger(__name__)

HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>dcmusic — control panel</title>
<style>
:root{--bg:#0f1117;--card:#181b25;--line:#262a38;--tx:#e6e8ef;--mut:#8b90a3;--acc:#6c7bff;--acc2:#8f9bff;--ok:#3ecf8e;--warn:#f5a623;--bad:#ff6b6b}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--tx);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
header{display:flex;align-items:center;gap:12px;padding:14px 20px;border-bottom:1px solid var(--line);background:var(--card)}
header h1{font-size:17px;margin:0;font-weight:650}
header h1 span{color:var(--acc)}
.srv{display:flex;align-items:center;gap:6px;font-size:13px;color:var(--mut)}
#conn{margin-left:auto;font-size:13px;color:var(--mut)}
#conn b{color:var(--ok)}#conn.off b{color:var(--bad)}#conn.idle b{color:var(--warn)}
main{max-width:980px;margin:0 auto;padding:20px;display:grid;gap:18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
.card h2{margin:0 0 10px;font-size:13px;text-transform:uppercase;letter-spacing:.08em;color:var(--mut)}
.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
button{background:#22263a;color:var(--tx);border:1px solid var(--line);border-radius:8px;padding:8px 14px;font:inherit;font-size:14px;cursor:pointer}
button:hover{border-color:var(--acc)}
button:disabled{opacity:.4;cursor:not-allowed}
button.primary{background:var(--acc);border-color:var(--acc);color:#fff}
button.primary:hover{background:var(--acc2)}
button.danger{border-color:#5c2e35;color:#ff8b93}
input,select{background:#11141c;color:var(--tx);border:1px solid var(--line);border-radius:8px;padding:8px 10px;font:inherit;font-size:14px}
input:focus,select:focus{outline:none;border-color:var(--acc)}
.now{display:flex;gap:14px;align-items:center;min-height:72px}
.now img{width:118px;height:66px;object-fit:cover;border-radius:8px;background:#000}
.now .meta{min-width:0}
.now .title{font-weight:650;font-size:16px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.now .sub{color:var(--mut);font-size:13px;margin-top:3px}
.bar{height:5px;background:#0d0f16;border-radius:4px;margin-top:8px;overflow:hidden}
.bar>i{display:block;height:100%;width:0;background:var(--acc);transition:width 1.8s linear}
.q{max-height:260px;overflow:auto}
.q table{width:100%;border-collapse:collapse;font-size:14px}
.q th{text-align:left;color:var(--mut);font-weight:500;font-size:12px;text-transform:uppercase;letter-spacing:.05em;padding:4px 8px}
.q td{padding:6px 8px;border-top:1px solid var(--line)}
.q tr:first-child td{border-top:none}
.q td.num{color:var(--mut);width:28px}
.q td.dur{color:var(--mut);width:56px;text-align:right;white-space:nowrap}
.q td button{padding:3px 8px;font-size:12px}
.pill{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;background:#22263a;border:1px solid var(--line)}
.pill.on{color:var(--acc2);border-color:var(--acc)}
.results{display:grid;gap:6px;margin-top:10px}
.res{display:flex;gap:10px;align-items:center;padding:8px;border:1px solid var(--line);border-radius:8px;background:#141724}
.res img{width:84px;height:48px;object-fit:cover;border-radius:6px;background:#000}
.res .meta{flex:1;min-width:0}
.res .t{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.res .s{color:var(--mut);font-size:12px}
#toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);background:#22263a;border:1px solid var(--line);border-radius:8px;padding:10px 16px;font-size:14px;opacity:0;pointer-events:none;transition:opacity .25s}
#toast.show{opacity:1}
#login{position:fixed;inset:0;background:var(--bg);display:flex;align-items:center;justify-content:center;z-index:10}
#login form{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:26px;width:320px;display:grid;gap:12px}
#login h1{margin:0;font-size:17px;text-align:center}
#login p{margin:0;color:var(--mut);font-size:13px;text-align:center}
.hide{display:none!important}
@media(max-width:640px){.now img{width:88px;height:50px}}
</style>
</head>
<body>
<div id="login" class="hide">
<form id="loginform">
<h1>dcmusic <span style="color:var(--acc)">panel</span></h1>
<p>Enter the panel token to continue.</p>
<input type="password" id="token" placeholder="WEB_TOKEN" autocomplete="current-password" autofocus required>
<button class="primary" type="submit">Unlock</button>
<div id="loginerr" style="color:#ff8b93;font-size:13px;display:none">Invalid token.</div>
</form>
</div>

<header>
<h1>dcmusic <span>· control panel</span></h1>
<div id="conn" class="off">bot: <b id="conntx">offline</b></div>
</header>

<main>

<section class="card">
<h2>Now playing</h2>
<div class="now">
<img id="thumb" class="hide" alt="">
<div class="meta" style="flex:1">
<div class="title" id="ntitle">Nothing playing</div>
<div class="sub" id="nsub"></div>
<div class="bar"><i id="nbar"></i></div>
</div>
</div>
<div class="row" style="margin-top:12px">
<button id="btn-play" class="primary">▶ Resume</button>
<button id="btn-pause">⏸ Pause</button>
<button id="btn-skip">⏭ Skip</button>
<button id="btn-stop" class="danger">⏹ Stop</button>
<span style="margin-left:12px;color:var(--mut);font-size:13px">Volume</span>
<input type="range" id="vol" min="0" max="100" value="50" style="width:130px">
<span id="volt" style="color:var(--mut);font-size:13px;width:38px">50%</span>
<span style="margin-left:12px;color:var(--mut);font-size:13px">Repeat</span>
<select id="repeat">
<option value="off">off</option>
<option value="track">track</option>
<option value="queue">queue</option>
</select>
<span id="qcount" class="pill"></span>
</div>
</section>

<section class="card">
<h2>Search &amp; add</h2>
<div class="row">
<input type="text" id="q" placeholder="Search YouTube or paste a URL" style="flex:1;min-width:220px">
<button id="btn-search" class="primary">Search</button>
<button id="btn-addurl">Add URL</button>
</div>
<div class="results" id="results"></div>
</section>

<section class="card">
<h2>Queue</h2>
<div class="q" id="queuebox"><table><tbody><tr><td style="color:var(--mut)">Queue is empty.</td></tr></tbody></table></div>
<div class="row" style="margin-top:10px">
<button id="btn-clearq" class="danger">Clear queue</button>
</div>
</section>

<section class="card">
<h2>Voice channel</h2>
<div class="row">
<label class="srv" title="Pick which server the panel controls">server<select id="guild" style="max-width:180px"></select></label>
<select id="vchan" style="min-width:220px"></select>
<button id="btn-join" class="primary">Join</button>
<button id="btn-leave" class="danger">Leave</button>
<span id="vc-state" style="color:var(--mut);font-size:13px"></span>
</div>
</section>

</main>
<div id="toast"></div>
</div>
<script>
const $=s=>document.querySelector(s);
let TOKEN=localStorage.getItem('dcmusic_token')||'';
let POLL=null, VOL=50, REPEAT='off', GUILD=localStorage.getItem('dcmusic_guild')||'';

async function api(path, opts={}) {
  const headers=Object.assign({'Content-Type':'application/json'},opts.headers||{});
  if (TOKEN) headers['Authorization']='Bearer '+TOKEN;
  const r=await fetch(path,Object.assign({},opts,{headers}));
  if (r.status===401) { showLogin('Wrong token — please try again.'); throw new Error('unauthorized'); }
  const data=await r.json().catch(()=>({}));
  if (!r.ok) throw new Error(data.error||('HTTP '+r.status));
  return data;
}

function showLogin(msg) {
  $('#loginerr').textContent=msg||'';
  $('#login').classList.remove('hide');
}
function hideLogin() { $('#login').classList.add('hide'); }

function toast(msg) {
  const t=$('#toast'); t.textContent=msg; t.classList.add('show');
  clearTimeout(t._h); t._h=setTimeout(()=>t.classList.remove('show'),2600);
}

function guildQS(){return GUILD?'?guild_id='+encodeURIComponent(GUILD):'';}

async function refresh() {
  try {
    const s=await api('/api/state'+guildQS());
    if (s.connected) { setBadge('on','connected to '+(s.guild||'voice')); document.title='dcmusic — '+(s.guild||'voice'); renderState(s); return; }
    if (s.bot_online) { document.title='dcmusic — online'; renderIdle(s); return; }
    document.title='dcmusic — offline';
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
  rb.textContent=REPEAT==='off'?'repeat: off':(REPEAT==='track'?'repeat: track':'repeat: queue');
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
    localStorage.setItem('dcmusic_token',TOKEN);
    hideLogin(); boot();
  } catch (err) { showLogin('Wrong token — please try again.'); }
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
$('#repeat').addEventListener('click',()=>{
  const next=REPEAT==='off'?'track':(REPEAT==='track'?'queue':'off');
  act('/api/repeat',{mode:next});
});
$('#btn-search').addEventListener('click',doSearch);
$('#q').addEventListener('keydown',e=>{if(e.key==='Enter')doSearch();});
$('#btn-addurl').addEventListener('click',async()=>{
  const u=$('#q').value.trim();
  if (!/^https?:\\/\\//.test(u)) return toast('Enter a YouTube URL or search term');
  await act('/api/add',{url:u});
});
$('#results').addEventListener('click',async e=>{
  const btn=e.target.closest('button[data-add]'); if(!btn)return;
  await act('/api/add',{url:btn.dataset.add});
  btn.disabled=true; btn.textContent='added ✓';
});
$('#btn-clearq').addEventListener('click',async()=>{
  if (!confirm('Clear the whole queue?')) return;
  await act('/api/clear');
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
    const d=await api('/api/search',{q:qv});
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

async function loadGuilds() {
  try {
    const d=await api('/api/guilds');
    const sel=$('#guild');
    const sig=d.guilds.map(g=>g.id+(g.active?'*':'')).join(',');
    if (sel.dataset.sig!==sig) {
      sel.dataset.sig=sig;
      sel.innerHTML='<option value="">— auto —</option>'+
        d.guilds.map(g=>'<option value="'+esc(g.id)+'">'+esc(g.name)+(g.voice_channels?'':' (no VC)')+(g.active?' ♪':'')+'</option>').join('');
    }
    if (GUILD && d.guilds.some(g=>g.id===GUILD)) {
      if (sel.value!==GUILD) sel.value=GUILD;
    } else {
      // Saved server is gone: default to the active one (sorted first), else first.
      GUILD=d.guilds.length?d.guilds[0].id:'';
      sel.value=GUILD;
      localStorage.setItem('dcmusic_guild',GUILD);
    }
  } catch (e) {}
}

$('#guild').addEventListener('change',e=>{
  GUILD=e.target.value;
  localStorage.setItem('dcmusic_guild',GUILD);
  refresh(); loadChannels();
});

function startPoll() {
  clearInterval(POLL);
  POLL=setInterval(()=>{loadGuilds();refresh();loadChannels();},2000);
}

async function boot() {
  await loadGuilds();
  refresh(); loadChannels(); startPoll();
}

if (TOKEN) { boot(); } else { showLogin(); $('#token').focus(); }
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


def _resolved_guild(request: web.Request) -> "Optional[discord.Guild]":
    """The guild the panel drives: one with an active player, else first guild."""
    bot = request.config_dict.get("bot")
    cog = _music_cog(request)
    if cog is not None:
        for player in cog._players.values():
            if player.guild is not None:
                return player.guild
        for guild in bot.guilds:  # type: ignore[union-attr]
            return guild
    return None


def _guild_from(
    request: web.Request, body: Optional[dict] = None
) -> "Optional[discord.Guild]":
    """The guild a request targets.

    An explicit ``guild_id`` (query parameter for GETs, JSON body for POSTs)
    always wins, so the panel's server picker drives the right guild. When
    it's absent (or the id is stale), fall back to :func:`_resolved_guild`.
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
        return bot.get_guild(int(raw))
    except (TypeError, ValueError):
        return None


async def _json_body(request: web.Request) -> dict:
    """Best-effort JSON request body as a dict ({} when empty or invalid)."""
    try:
        data = await request.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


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
    return web.Response(text=HTML_PAGE, content_type="text/html")


# ---------------------------------------------------------------------------
# routes: state
# ---------------------------------------------------------------------------

async def guilds(request: web.Request) -> web.Response:
    """List the guilds the bot is in, for the panel's server picker."""
    bot = request.config_dict.get("bot")
    if bot is None:
        return web.json_response({"guilds": []})
    cog = _music_cog(request)
    out = []
    for g in bot.guilds:
        player = cog._players.get(g.id) if cog is not None else None
        out.append(
            {
                # IDs as strings: snowflakes exceed JS safe-integer range.
                "id": str(g.id),
                "name": g.name,
                "voice_channels": len(g.voice_channels),
                "active": bool(player and player.is_active()),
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
    try:
        info = await loop.run_in_executor(None, resolve_stream, url)
    except Exception as exc:
        log.warning("Web add failed: %r", exc)
        return _json_error("Could not resolve that URL.", 502)

    # Queueing works even when not in voice yet — the track starts as soon
    # as the bot joins a channel (see voice_join's auto-play).
    player = cog._players.get(guild.id)
    if player is None:
        player = MusicPlayer(bot, guild)
        cog._players[guild.id] = player

    track = Track(
        title=info.get("title") or "Unknown title",
        url=info.get("webpage_url") or url,
        duration=info.get("duration"),
        requester=None,
        thumbnail=info.get("thumbnail"),
        channel=info.get("channel") or info.get("uploader"),
    )
    player.enqueue(track)
    voice = player.voice
    connected = bool(voice and voice.is_connected())
    if connected and not (voice.is_playing() or voice.is_paused()):
        await player.play_next()
    suffix = "" if connected else " — it will start when you Join a voice channel"
    return web.json_response({"toast": f"➕ Added **{track.title}** to the queue{suffix}"})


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

    # Prefer the server the panel picked; fall back to scanning every guild
    # (channel IDs are globally unique) when no guild_id was sent or it's stale.
    channel = None
    guild = None
    gid = body.get("guild_id")
    if gid is not None:
        try:
            guild = bot.get_guild(int(gid))
        except (TypeError, ValueError):
            guild = None
    if guild is not None:
        ch = guild.get_channel(channel_id)
        if isinstance(ch, discord.VoiceChannel):
            channel = ch
    if channel is None or guild is None:
        channel, guild = None, None
        for g in bot.guilds:
            ch = g.get_channel(channel_id)
            if isinstance(ch, discord.VoiceChannel):
                channel, guild = ch, g
                break
    if channel is None or guild is None:
        log.warning(
            "Web join: channel %s not found among %d guild(s)",
            channel_id,
            len(bot.guilds),
        )
        return _json_error(
            "That voice channel doesn't exist (or the bot can't see it).", 404
        )

    # Pre-flight permission check so the panel can name exactly what's
    # missing instead of failing with a generic connect error.
    perms = channel.permissions_for(guild.me)
    missing = [
        name
        for name, ok in (
            ("View Channel", perms.view_channel),
            ("Connect", perms.connect),
            ("Speak", perms.speak),
        )
        if not ok
    ]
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
# auth middleware
# ---------------------------------------------------------------------------

@web.middleware
async def auth_middleware(request: web.Request, handler):
    token = request.config_dict.get("token")
    if token and request.path.startswith("/api/"):
        header = request.headers.get("Authorization", "")
        if header != f"Bearer {token}":
            return web.json_response({"error": "Unauthorized"}, status=401)
    return await handler(request)


# ---------------------------------------------------------------------------
# app factory
# ---------------------------------------------------------------------------

def build_app(bot=None, token=None) -> web.Application:
    """Build the aiohttp app. ``bot`` may be None (page/API still served)."""
    app = web.Application(middlewares=[auth_middleware])
    app["bot"] = bot
    app["token"] = token

    app.router.add_get("/", index)
    app.router.add_get("/api/guilds", guilds)
    app.router.add_get("/api/state", get_state)
    app.router.add_post("/api/pause", pause)
    app.router.add_post("/api/resume", resume)
    app.router.add_post("/api/skip", skip)
    app.router.add_post("/api/stop", stop)
    app.router.add_post("/api/volume", set_volume)
    app.router.add_post("/api/repeat", set_repeat)
    app.router.add_post("/api/clear", clear_queue)
    app.router.add_post("/api/search", search)
    app.router.add_post("/api/add", add)
    app.router.add_get("/api/voice/channels", voice_channels)
    app.router.add_post("/api/voice/join", voice_join)
    app.router.add_post("/api/voice/leave", voice_leave)
    # catch-all (registered last so real routes win): JSON 404 for /api/*
    app.router.add_route("*", "/api/{rest:.*}", api_notfound)

    return app
