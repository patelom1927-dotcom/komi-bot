import os
import re
import time
import html
import random
import string
import asyncio
from urllib.parse import quote_plus
from collections import defaultdict, deque
import aiohttp
from aiohttp import web
import discord
from discord.ext import commands
import yt_dlp

# --- ENVIRONMENT CONFIG ---
TOKEN = os.environ["DISCORD_TOKEN"]

raw_users = os.environ.get("ALLOWED_USERS", "*").strip()
ALLOWED_USERS = None if raw_users in ("", "*") else {int(u.strip()) for u in raw_users.split(",") if u.strip()}

raw_guilds = os.environ.get("GUILD_IDS", "*").strip()
ALLOWED_GUILDS = None if raw_guilds in ("", "*") else {int(g.strip()) for g in raw_guilds.split(",") if g.strip()}

raw_owners = os.environ.get("OWNER_IDS", "").strip()
if raw_owners:
    OWNER_IDS = {int(o.strip()) for o in raw_owners.split(",") if o.strip()}
elif ALLOWED_USERS:
    OWNER_IDS = set(ALLOWED_USERS)
else:
    OWNER_IDS = set()

REMOTE_SECRET = os.environ.get("REMOTE_SECRET", "").strip()
COOKIE_PATH = "/etc/secrets/cookies.txt"

THEME_COLOR = 0x7C3AED
MAX_QUEUE_SIZE = 50

intents = discord.Intents.default()
intents.presences = True
intents.members = True
intents.voice_states = True
intents.message_content = True

bot = commands.Bot(command_prefix=commands.when_mentioned_or("K!", "k!"), intents=intents)


def build_ydl_opts() -> dict:
    opts = {
        # Prefer direct progressive HTTP audio over HLS .m3u8 (which causes silent FFmpeg streams)
        "format": "http_mp3_128/bestaudio[protocol^=http][protocol!=m3u8_native]/bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "no_check_certificate": True,
        "default_search": "scsearch3",
        "source_address": "0.0.0.0",
        "socket_timeout": 10,
    }
    if os.path.exists(COOKIE_PATH):
        opts["cookiefile"] = COOKIE_PATH
    return opts


# Clean PCM stereo 48kHz output for Discord Opus without HLS reconnect bugs
FFMPEG_OPTS = {
    "before_options": "-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn -ar 48000 -ac 2",
}

# --- PER-GUILD STATE ---
queues: dict[int, deque] = defaultdict(deque)
prefetched: dict[int, dict] = {}
now_playing: dict[int, dict] = {}
idle_tasks: dict[int, asyncio.Task] = {}
sync_sessions: dict[int, dict] = {}
pending_codes: dict[str, dict] = {}
dj_locks: dict[int, dict] = {}
active_player_msg: dict[int, int] = {}
guild_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


# --- ACCESS & PRIORITY HELPERS ---

def is_owner(user_id: int) -> bool:
    return user_id in OWNER_IDS


def check_access(user_id: int, guild_id: int | None) -> bool:
    if guild_id is None:
        return False
    user_ok = ALLOWED_USERS is None or user_id in ALLOWED_USERS or is_owner(user_id)
    guild_ok = ALLOWED_GUILDS is None or guild_id in ALLOWED_GUILDS
    return user_ok and guild_ok


def can_control_playback(user_id: int, guild_id: int) -> tuple[bool, str]:
    if is_owner(user_id):
        return True, ""
    dj = dj_locks.get(guild_id)
    if dj and dj["user_id"] != user_id:
        return False, f"🔒 Session locked by **{dj['name']}** (`{dj['source']}`). You can still queue tracks with `K!play`."
    return True, ""


def set_dj(guild_id: int, user_id: int, name: str, source: str):
    dj_locks[guild_id] = {"user_id": user_id, "name": name, "source": source}


def clear_dj(guild_id: int):
    dj_locks.pop(guild_id, None)
    sync_sessions.pop(guild_id, None)


def format_duration(seconds: int | float | None) -> str:
    if not seconds or seconds <= 0:
        return "LIVE"
    total = int(seconds)
    mins, secs = divmod(total, 60)
    hrs, mins = divmod(mins, 60)
    return f"{hrs}:{mins:02d}:{secs:02d}" if hrs else f"{mins}:{secs:02d}"


def build_now_playing_embed(guild_id: int, track: dict) -> discord.Embed:
    dj = dj_locks.get(guild_id)
    q_len = len(queues[guild_id])
    title_link = f"[{track['title']}]({track['url']})" if track.get("url") else track["title"]

    meta_parts = [f"`{track['duration']}`"]
    if track.get("artist"):
        meta_parts.append(track["artist"])
    meta_parts.append(f"via **{track['requested_by']}**")

    desc = f"### {title_link}\n{' • '.join(meta_parts)}"
    if dj:
        desc += f"\n\n🎛️ **DJ Lock:** `{dj['name']}`"

    embed = discord.Embed(
        description=desc,
        color=THEME_COLOR,
    )
    embed.set_author(name="KOMI  •  NOW PLAYING")
    if track.get("thumbnail"):
        embed.set_thumbnail(url=track["thumbnail"])
    embed.set_footer(text=f"Queue: {q_len} upcoming" if q_len else "Queue empty • Auto-idle in 3m")
    return embed


# --- UNIVERSAL LINK RESOLVER & AUDIO EXTRACTOR ---

async def resolve_link(query: str) -> str:
    q = query.strip()
    has_cookies = os.path.exists(COOKIE_PATH)

    if ("youtube.com/" in q or "youtu.be/" in q) and not has_cookies:
        norm_url = q.replace("music.youtube.com", "www.youtube.com")
        try:
            oembed = f"https://www.youtube.com/oembed?url={quote_plus(norm_url)}&format=json"
            async with aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0"}) as session:
                async with session.get(oembed, timeout=aiohttp.ClientTimeout(total=4)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        title = data.get("title", "").strip()
                        author = data.get("author_name", "").replace(" - Topic", "").strip()
                        if title:
                            return f"{title} {author}".strip()
        except Exception:
            pass

        try:
            async with aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0"}) as session:
                async with session.get(norm_url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status == 200:
                        page = await resp.text()
                        match = re.search(r"<title>(.*?)</title>", page, re.IGNORECASE | re.DOTALL)
                        if match:
                            raw = html.unescape(match.group(1))
                            cleaned = re.sub(r"\s*-\s*YouTube\s*$", "", raw, flags=re.IGNORECASE).strip()
                            if cleaned and cleaned.lower() != "youtube":
                                return cleaned
        except Exception:
            pass
        return q

    if "open.spotify.com" in q or "music.apple.com" in q:
        try:
            async with aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0"}) as session:
                async with session.get(q, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status == 200:
                        page = await resp.text()
                        match = re.search(r"<title>(.*?)</title>", page, re.IGNORECASE | re.DOTALL)
                        if match:
                            raw = html.unescape(match.group(1))
                            cleaned = re.sub(
                                r"\s*(\||-|—)\s*(Spotify|Apple Music|song and lyrics by).*$",
                                "",
                                raw,
                                flags=re.IGNORECASE,
                            )
                            cleaned = cleaned.replace(" - song by ", " ").replace(" by ", " ").strip()
                            if cleaned:
                                return cleaned
        except Exception:
            pass

    return q


def _pick_progressive_url(info: dict) -> str:
    """Finds a direct progressive HTTP audio stream URL, avoiding silent HLS .m3u8 playlists."""
    formats = info.get("formats") or []
    progressive = [
        f for f in formats
        if f.get("url")
        and f.get("acodec") != "none"
        and f.get("protocol", "").startswith("http")
        and "m3u8" not in f.get("protocol", "")
        and ".m3u8" not in f.get("url", "")
    ]
    if progressive:
        progressive.sort(key=lambda f: f.get("abr") or f.get("tbr") or 0, reverse=True)
        return progressive[0]["url"]
    return info["url"]


PIPED_APIS = [
    "https://pipedapi.kavin.rocks",
    "https://pipedapi.adminforge.de",
    "https://api.piped.yt",
]


async def extract_via_piped(query: str) -> dict | None:
    """Fallback to Piped public YouTube audio mirrors when SoundCloud tracks are DRM-locked."""
    clean_q = query
    for api in PIPED_APIS:
        try:
            async with aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0"}) as session:
                search_url = f"{api}/search?q={quote_plus(clean_q)}&filter=music_songs"
                async with session.get(search_url, timeout=aiohttp.ClientTimeout(total=4)) as resp:
                    if resp.status != 200:
                        continue
                    data = await resp.json()
                    items = data.get("items") or []
                    if not items:
                        continue
                    vid_path = items[0].get("url", "")
                    vid_id = vid_path.split("v=")[-1] if "v=" in vid_path else vid_path.strip("/")
                    if not vid_id:
                        continue

                stream_api = f"{api}/streams/{vid_id}"
                async with session.get(stream_api, timeout=aiohttp.ClientTimeout(total=5)) as sresp:
                    if sresp.status != 200:
                        continue
                    sdata = await sresp.json()
                    audio_streams = [
                        s for s in (sdata.get("audioStreams") or [])
                        if s.get("url") and not s.get("videoOnly", True)
                    ]
                    if not audio_streams:
                        continue
                    audio_streams.sort(key=lambda s: s.get("bitrate") or 0, reverse=True)
                    return {
                        "stream_url": audio_streams[0]["url"],
                        "title": sdata.get("title") or items[0].get("title", "Unknown Track"),
                        "artist": sdata.get("uploader") or items[0].get("uploaderName", ""),
                        "duration": format_duration(sdata.get("duration") or items[0].get("duration")),
                        "thumbnail": sdata.get("thumbnailUrl") or items[0].get("thumbnail", ""),
                        "url": f"https://www.youtube.com/watch?v={vid_id}",
                    }
        except Exception:
            continue
    return None


def extract_audio(query: str) -> dict:
    opts = build_ydl_opts()
    opts["default_search"] = "scsearch5"
    opts["ignoreerrors"] = True
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(query, download=False)
        if not info:
            raise ValueError("Track unavailable or DRM protected")
        if "entries" in info:
            entries = [
                e for e in info["entries"]
                if e and e.get("url") and not e.get("drm")
            ]
            if not entries:
                raise ValueError("All SoundCloud matches are DRM protected")
            full_tracks = [e for e in entries if (e.get("duration") or 0) > 45]
            info = full_tracks[0] if full_tracks else entries[0]

        if info.get("drm"):
            raise ValueError("DRM protected track")

        stream_url = _pick_progressive_url(info)
        return {
            "stream_url": stream_url,
            "title": info.get("title", "Unknown Track"),
            "artist": info.get("uploader") or info.get("artist") or "",
            "duration": format_duration(info.get("duration")),
            "thumbnail": info.get("thumbnail") or "",
            "url": info.get("webpage_url", ""),
        }


async def resolve_and_extract(query: str) -> dict:
    resolved = await resolve_link(query)
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(None, extract_audio, resolved)
    except Exception:
        piped_res = await extract_via_piped(resolved)
        if piped_res:
            return piped_res
        raise


async def prefetch_next(guild_id: int):
    if not queues[guild_id]:
        prefetched.pop(guild_id, None)
        return
    next_query, _ = queues[guild_id][0]
    if prefetched.get(guild_id, {}).get("query") == next_query:
        return
    try:
        result = await resolve_and_extract(next_query)
        prefetched[guild_id] = {"query": next_query, "result": result}
    except Exception:
        prefetched.pop(guild_id, None)


# --- INTERACTIVE PLAYER VIEW ---

class PlayerControls(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=None)
        self.guild_id = guild_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not check_access(interaction.user.id, interaction.guild_id):
            await interaction.response.send_message("You don't have access to Komi.", ephemeral=True)
            return False

        latest_id = active_player_msg.get(self.guild_id)
        if latest_id and interaction.message and interaction.message.id != latest_id:
            await interaction.response.send_message("Controls expired — use the latest player card.", ephemeral=True)
            return False

        allowed, reason = can_control_playback(interaction.user.id, self.guild_id)
        if not allowed:
            await interaction.response.send_message(reason, ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Pause / Resume", style=discord.ButtonStyle.secondary, emoji="⏯️")
    async def pause_resume(self, interaction: discord.Interaction, button: discord.ui.Button):
        vc = interaction.guild.voice_client
        if not vc:
            return await interaction.response.send_message("Not connected to voice.", ephemeral=True)
        if vc.is_playing():
            vc.pause()
            await interaction.response.send_message("⏸️ Paused", ephemeral=True)
        elif vc.is_paused():
            vc.resume()
            await interaction.response.send_message("▶️ Resumed", ephemeral=True)
        else:
            await interaction.response.send_message("Nothing playing.", ephemeral=True)

    @discord.ui.button(label="Skip", style=discord.ButtonStyle.primary, emoji="⏭️")
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        vc = interaction.guild.voice_client
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()
            await interaction.response.send_message("⏭️ Skipped", ephemeral=True)
        else:
            await interaction.response.send_message("Nothing to skip.", ephemeral=True)

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.danger, emoji="⏹️")
    async def stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        gid = interaction.guild.id
        queues[gid].clear()
        prefetched.pop(gid, None)
        now_playing.pop(gid, None)
        clear_dj(gid)
        vc = interaction.guild.voice_client
        if vc:
            await vc.disconnect()
        await interaction.response.send_message("⏹️ Session ended", ephemeral=True)


# --- PLAYBACK ENGINE ---

async def schedule_idle_disconnect(guild: discord.Guild, delay: int = 180):
    old_task = idle_tasks.pop(guild.id, None)
    if old_task:
        old_task.cancel()

    async def _disconnect():
        await asyncio.sleep(delay)
        vc = guild.voice_client
        if vc and not vc.is_playing() and not queues[guild.id]:
            clear_dj(guild.id)
            now_playing.pop(guild.id, None)
            prefetched.pop(guild.id, None)
            await vc.disconnect()

    idle_tasks[guild.id] = asyncio.create_task(_disconnect())


async def play_next(guild: discord.Guild, text_channel=None, status_msg: discord.Message | None = None):
    async with guild_locks[guild.id]:
        vc = guild.voice_client
        if not vc:
            queues[guild.id].clear()
            prefetched.pop(guild.id, None)
            now_playing.pop(guild.id, None)
            return

        if not queues[guild.id]:
            now_playing.pop(guild.id, None)
            await schedule_idle_disconnect(guild)
            return

        old_task = idle_tasks.pop(guild.id, None)
        if old_task:
            old_task.cancel()

        query, source_label = queues[guild.id].popleft()

        try:
            cached = prefetched.pop(guild.id, None)
            if cached and cached.get("query") == query:
                meta = cached["result"]
            else:
                meta = await resolve_and_extract(query)
        except Exception as e:
            err_embed = discord.Embed(
                description=f"⚠️ Could not load `{query}` — skipping.\n`{e}`",
                color=0xEF4444,
            )
            if status_msg:
                await status_msg.edit(embed=err_embed)
            elif text_channel:
                await text_channel.send(embed=err_embed)
            asyncio.create_task(play_next(guild, text_channel))
            return

        track_data = {**meta, "requested_by": source_label}
        now_playing[guild.id] = track_data

        def after_playback(err):
            fut = asyncio.run_coroutine_threadsafe(play_next(guild, text_channel), bot.loop)
            try:
                fut.result()
            except Exception:
                pass

        # Use PCMVolumeTransformer at 1.0x gain for clean, audible Discord Opus output
        raw_audio = discord.FFmpegPCMAudio(meta["stream_url"], **FFMPEG_OPTS)
        audio_source = discord.PCMVolumeTransformer(raw_audio, volume=1.0)
        vc.play(audio_source, after=after_playback)

        if queues[guild.id]:
            asyncio.create_task(prefetch_next(guild.id))

        embed = build_now_playing_embed(guild.id, track_data)
        view = PlayerControls(guild.id)

        if status_msg:
            await status_msg.edit(embed=embed, view=view)
            active_player_msg[guild.id] = status_msg.id
        elif text_channel:
            msg = await text_channel.send(embed=embed, view=view)
            active_player_msg[guild.id] = msg.id


async def connect_member_voice(member: discord.Member, guild: discord.Guild) -> tuple[discord.VoiceClient | None, str]:
    if not member.voice or not member.voice.channel:
        return None, "Join a voice channel first."

    vc = guild.voice_client
    target = member.voice.channel

    if not vc:
        vc = await target.connect()
        return vc, ""

    if vc.channel != target:
        human_listeners = [m for m in vc.channel.members if not m.bot]
        if (vc.is_playing() or vc.is_paused()) and human_listeners and not is_owner(member.id):
            return None, f"Komi is currently active in **{vc.channel.name}**."
        await vc.move_to(target)

    return vc, ""


# --- EVENTS ---

@bot.event
async def on_ready():
    await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.listening, name="K!play"))
    if ALLOWED_GUILDS:
        for gid in ALLOWED_GUILDS:
            guild_obj = discord.Object(id=gid)
            bot.tree.copy_global_to(guild=guild_obj)
            await bot.tree.sync(guild=guild_obj)
    else:
        await bot.tree.sync()
    print(f"Komi online as {bot.user}")


@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    if member.bot:
        return
    gid = member.guild.id
    dj = dj_locks.get(gid)
    if dj and dj["user_id"] == member.id and before.channel and after.channel != before.channel:
        clear_dj(gid)


@bot.event
async def on_presence_update(before: discord.Member, after: discord.Member):
    session = sync_sessions.get(after.guild.id)
    if not session or after.id != session["user_id"]:
        return

    for activity in after.activities:
        if activity.type == discord.ActivityType.listening or (
            getattr(activity, "name", "").lower() == "metrolist"
        ):
            track = getattr(activity, "details", None) or getattr(activity, "name", "")
            artist = getattr(activity, "state", "")
            full_query = f"{track} {artist}".strip()

            now_ts = time.monotonic()
            if not full_query or full_query == session["last_track"]:
                return
            if now_ts - session.get("last_ts", 0) < 1.5:
                return

            session["last_track"] = full_query
            session["last_ts"] = now_ts

            vc_channel = after.guild.get_channel(session["vc_id"])
            tc_channel = after.guild.get_channel(session["tc_id"])
            if not vc_channel:
                return

            vc = after.guild.voice_client
            if not vc:
                vc = await vc_channel.connect()
            elif vc.channel != vc_channel:
                await vc.move_to(vc_channel)

            label = f"{after.display_name} via Metrolist"
            if session.get("mode") == "queue":
                if len(queues[after.guild.id]) < MAX_QUEUE_SIZE:
                    queues[after.guild.id].append((full_query, label))
                if not vc.is_playing() and not vc.is_paused():
                    await play_next(after.guild, tc_channel)
                elif len(queues[after.guild.id]) == 1:
                    asyncio.create_task(prefetch_next(after.guild.id))
            else:
                queues[after.guild.id].appendleft((full_query, label))
                if vc.is_playing() or vc.is_paused():
                    vc.stop()
                else:
                    await play_next(after.guild, tc_channel)


# --- HYBRID COMMANDS (K!command & /command) ---

@bot.hybrid_command(name="play", aliases=["p"], description="Play or queue a song name or YouTube/Spotify/Apple/Metrolist link")
async def play(ctx: commands.Context, *, query: str):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return await ctx.send("Komi is private to authorized servers.", ephemeral=True)

    await ctx.defer()
    vc, err = await connect_member_voice(ctx.author, ctx.guild)
    if not vc:
        return await ctx.send(err, ephemeral=True)

    if len(queues[ctx.guild.id]) >= MAX_QUEUE_SIZE:
        return await ctx.send(f"Queue is full (max {MAX_QUEUE_SIZE} tracks).", ephemeral=True)

    queues[ctx.guild.id].append((query, ctx.author.display_name))
    if not vc.is_playing() and not vc.is_paused():
        loading_embed = discord.Embed(
            description=f"Searching **`{query}`**...",
            color=THEME_COLOR,
        )
        loading_embed.set_author(name="KOMI  •  LOADING")
        status_msg = await ctx.send(embed=loading_embed)
        await play_next(ctx.guild, ctx.channel, status_msg=status_msg)
    else:
        pos = len(queues[ctx.guild.id])
        queued_embed = discord.Embed(
            description=f"**`{query}`** added to queue at **`#{pos}`**",
            color=THEME_COLOR,
        )
        queued_embed.set_author(name="KOMI  •  QUEUED")
        await ctx.send(embed=queued_embed)
        if pos == 1:
            asyncio.create_task(prefetch_next(ctx.guild.id))


@bot.hybrid_command(name="skip", aliases=["s"], description="Skip the current track")
async def skip(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await ctx.send(reason, ephemeral=True)

    vc = ctx.guild.voice_client
    if vc and (vc.is_playing() or vc.is_paused()):
        vc.stop()
        await ctx.send("⏭️ Skipped")
    else:
        await ctx.send("Nothing is playing right now.")


@bot.hybrid_command(name="pause", description="Pause playback")
async def pause(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await ctx.send(reason, ephemeral=True)

    vc = ctx.guild.voice_client
    if vc and vc.is_playing():
        vc.pause()
        await ctx.send("⏸️ Paused")
    else:
        await ctx.send("Nothing is playing.")


@bot.hybrid_command(name="resume", description="Resume playback")
async def resume(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await ctx.send(reason, ephemeral=True)

    vc = ctx.guild.voice_client
    if vc and vc.is_paused():
        vc.resume()
        await ctx.send("▶️ Resumed")
    else:
        await ctx.send("Playback isn't paused.")


@bot.hybrid_command(name="queue", aliases=["q"], description="Show upcoming tracks and current DJ status")
async def show_queue(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    current = now_playing.get(ctx.guild.id)
    q = list(queues[ctx.guild.id])
    dj = dj_locks.get(ctx.guild.id)

    if not current and not q:
        return await ctx.send("Queue is empty.")

    lines = []
    if dj:
        lines.append(f"🎛️ **DJ Lock:** `{dj['name']}` *({dj['source']})*")
    if current:
        lines.append(f"▶️ **Now:** **{current['title']}** `{current['duration']}`")
    for i, (item, req) in enumerate(q[:10], start=1):
        lines.append(f"`{i:02d}` {item} — *{req}*")
    if len(q) > 10:
        lines.append(f"*+{len(q) - 10} more tracks*")

    embed = discord.Embed(description="\n".join(lines), color=THEME_COLOR)
    embed.set_author(name="KOMI  •  QUEUE")
    await ctx.send(embed=embed)


@bot.hybrid_command(name="stop", aliases=["dc", "leave"], description="Stop music, clear queue, and disconnect")
async def stop(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await ctx.send(reason, ephemeral=True)

    gid = ctx.guild.id
    queues[gid].clear()
    prefetched.pop(gid, None)
    now_playing.pop(gid, None)
    clear_dj(gid)
    vc = ctx.guild.voice_client
    if vc:
        await vc.disconnect()
    await ctx.send("⏹️ Disconnected")


@bot.hybrid_command(name="dj", description="Claim or release manual DJ lock for this voice session")
async def dj_command(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    if not ctx.author.voice:
        return await ctx.send("Join a voice channel first.", ephemeral=True)

    gid = ctx.guild.id
    current_dj = dj_locks.get(gid)
    if current_dj:
        if current_dj["user_id"] == ctx.author.id or is_owner(ctx.author.id):
            clear_dj(gid)
            return await ctx.send("🔓 DJ lock released.")
        return await ctx.send(f"🔒 Locked by **{current_dj['name']}** ({current_dj['source']}).", ephemeral=True)

    set_dj(gid, ctx.author.id, ctx.author.display_name, "Manual DJ")
    await ctx.send(f"🎛️ **{ctx.author.display_name}** is now Active DJ.")


@bot.hybrid_command(name="room", description="Generate a 4-character room code for Metrolist live sync")
async def room(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    if not ctx.author.voice:
        return await ctx.send("Join a voice channel first.")

    current_dj = dj_locks.get(ctx.guild.id)
    if current_dj and current_dj["user_id"] != ctx.author.id and not is_owner(ctx.author.id):
        return await ctx.send(f"🔒 Session currently locked by **{current_dj['name']}**.", ephemeral=True)

    code = "".join(random.choices(string.ascii_uppercase + string.digits, k=4))
    pending_codes[code] = {
        "guild_id": ctx.guild.id,
        "vc_id": ctx.author.voice.channel.id,
        "tc_id": ctx.channel.id,
        "created": time.monotonic(),
    }
    embed = discord.Embed(
        description=f"Room Code: **`{code}`**\nRun `K!connect {code}` to link Metrolist and claim DJ lock.",
        color=THEME_COLOR,
    )
    embed.set_author(name="KOMI  ×  METROLIST SYNC")
    await ctx.send(embed=embed)


@bot.hybrid_command(name="connect", description="Bind Metrolist Rich Presence using your room code")
async def connect(ctx: commands.Context, code: str):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return

    current_dj = dj_locks.get(ctx.guild.id)
    if current_dj and current_dj["user_id"] != ctx.author.id and not is_owner(ctx.author.id):
        return await ctx.send(f"🔒 Session currently locked by **{current_dj['name']}**.", ephemeral=True)

    code = code.strip().upper()
    room_data = pending_codes.get(code)
    if not room_data or room_data["guild_id"] != ctx.guild.id or (time.monotonic() - room_data["created"] > 300):
        pending_codes.pop(code, None)
        return await ctx.send("Invalid or expired room code.")

    pending_codes.pop(code, None)
    set_dj(ctx.guild.id, ctx.author.id, ctx.author.display_name, "Metrolist Sync")
    sync_sessions[ctx.guild.id] = {
        "user_id": ctx.author.id,
        "vc_id": room_data["vc_id"],
        "tc_id": room_data["tc_id"],
        "last_track": None,
        "last_ts": 0.0,
        "mode": "takeover",
    }
    embed = discord.Embed(
        description=f"Live-sync bound to **{ctx.author.display_name}** (`takeover` mode).\nUse `K!syncmode queue` to append instead of interrupting.",
        color=THEME_COLOR,
    )
    embed.set_author(name="KOMI  ×  METROLIST CONNECTED")
    await ctx.send(embed=embed)


@bot.hybrid_command(name="syncmode", description="Switch Metrolist sync between 'takeover' (instant) and 'queue' (append)")
async def syncmode(ctx: commands.Context, mode: str):
    session = sync_sessions.get(ctx.guild.id)
    if not session or (session["user_id"] != ctx.author.id and not is_owner(ctx.author.id)):
        return await ctx.send("Only the active Metrolist sync host can change sync mode.", ephemeral=True)
    mode = mode.strip().lower()
    if mode not in ("takeover", "queue"):
        return await ctx.send("Choose `takeover` or `queue`.", ephemeral=True)
    session["mode"] = mode
    await ctx.send(f"🔄 Sync mode set to **`{mode}`**")


@bot.hybrid_command(name="disconnect", description="Turn off Metrolist live sync and release DJ lock")
async def disconnect_sync(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    session = sync_sessions.get(ctx.guild.id)
    if session and session["user_id"] != ctx.author.id and not is_owner(ctx.author.id):
        return await ctx.send("Only the active sync host can disconnect sync.", ephemeral=True)
    clear_dj(ctx.guild.id)
    await ctx.send("🔌 Metrolist sync disconnected")


# --- HTTP HEALTH + FUTURE TAURI REMOTE API ---

def check_remote_auth(request: web.Request) -> bool:
    if not REMOTE_SECRET:
        return False
    return request.headers.get("Authorization") == f"Bearer {REMOTE_SECRET}"


async def handle_health(_: web.Request):
    return web.Response(text="Komi is alive")


async def handle_remote_status(request: web.Request):
    if not check_remote_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=401)
    gid = int(request.query.get("guild_id", 0))
    return web.json_response({
        "guild_id": gid,
        "now_playing": now_playing.get(gid),
        "queue": [{"query": q, "requested_by": u} for q, u in queues.get(gid, [])],
        "dj": dj_locks.get(gid),
    })


async def handle_remote_control(request: web.Request):
    if not check_remote_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=401)
    data = await request.json()
    gid = int(data.get("guild_id", 0))
    action = data.get("action", "")
    guild = bot.get_guild(gid)
    if not guild or not guild.voice_client:
        return web.json_response({"error": "Not connected to voice"}, status=400)

    vc = guild.voice_client
    if action == "pause" and vc.is_playing():
        vc.pause()
    elif action == "resume" and vc.is_paused():
        vc.resume()
    elif action == "skip" and (vc.is_playing() or vc.is_paused()):
        vc.stop()
    elif action == "stop":
        queues[gid].clear()
        prefetched.pop(gid, None)
        now_playing.pop(gid, None)
        clear_dj(gid)
        await vc.disconnect()
    return web.json_response({"ok": True, "action": action})


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", handle_health)
    app.router.add_get("/api/status", handle_remote_status)
    app.router.add_post("/api/control", handle_remote_control)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()


async def main():
    await start_web_server()
    await bot.start(TOKEN)


asyncio.run(main())

