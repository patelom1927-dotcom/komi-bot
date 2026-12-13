import os
import re
import time
import html
import random
import string
import asyncio
from collections import defaultdict, deque
import aiohttp
from aiohttp import web
import discord
from discord.ext import commands
import yt_dlp

# --- ENVIRONMENT CONFIG ---
TOKEN = os.environ["DISCORD_TOKEN"]

# Set ALLOWED_USERS="*" (or leave blank) to allow all server members; otherwise comma-separated IDs
raw_users = os.environ.get("ALLOWED_USERS", "*").strip()
ALLOWED_USERS = None if raw_users in ("", "*") else {int(u.strip()) for u in raw_users.split(",") if u.strip()}

# Set GUILD_IDS="*" to allow any server; otherwise comma-separated Server IDs
raw_guilds = os.environ.get("GUILD_IDS", "*").strip()
ALLOWED_GUILDS = None if raw_guilds in ("", "*") else {int(g.strip()) for g in raw_guilds.split(",") if g.strip()}

# Optional: Master admin IDs who can always override any DJ lock (defaults to first ID in ALLOWED_USERS if set)
raw_owners = os.environ.get("OWNER_IDS", "").strip()
if raw_owners:
    OWNER_IDS = {int(o.strip()) for o in raw_owners.split(",") if o.strip()}
elif ALLOWED_USERS:
    OWNER_IDS = set(ALLOWED_USERS)
else:
    OWNER_IDS = set()

# Optional secret token for future Rust/Tauri Remote App API
REMOTE_SECRET = os.environ.get("REMOTE_SECRET", "").strip()

THEME_COLOR = 0x7C3AED
MAX_QUEUE_SIZE = 50

intents = discord.Intents.default()
intents.presences = True
intents.members = True
intents.voice_states = True
intents.message_content = True

bot = commands.Bot(command_prefix=commands.when_mentioned_or("K!", "k!"), intents=intents)

YDL_OPTS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "default_search": "scsearch1", "no_check_certificate": True, "cookiefile": "/etc/secrets/cookies.txt" if os.path.exists("/etc/secrets/cookies.txt") else None,
    "source_address": "0.0.0.0", "extractor_args": {"youtube": {"player_client": ["tv_embedded", "ios", "mweb"]}},
}

FFMPEG_OPTS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn -bufsize 64k",
}

# --- PER-GUILD STATE ---
queues: dict[int, deque] = defaultdict(deque)
now_playing: dict[int, dict] = {}
idle_tasks: dict[int, asyncio.Task] = {}
sync_sessions: dict[int, dict] = {}
pending_codes: dict[str, dict] = {}
dj_locks: dict[int, dict] = {}          # guild_id -> {"user_id": int, "name": str, "source": str}
active_player_msg: dict[int, int] = {}  # guild_id -> latest Now Playing message_id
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
    """Enforces 3-Tier Priority: Owner > Active DJ > Open Floor."""
    if is_owner(user_id):
        return True, ""
    dj = dj_locks.get(guild_id)
    if dj and dj["user_id"] != user_id:
        return False, f"🔒 Session locked by Active DJ **{dj['name']}** (`{dj['source']}`). You can still queue songs with `K!play`."
    return True, ""


def set_dj(guild_id: int, user_id: int, name: str, source: str):
    dj_locks[guild_id] = {"user_id": user_id, "name": name, "source": source}


def clear_dj(guild_id: int):
    dj_locks.pop(guild_id, None)
    sync_sessions.pop(guild_id, None)


# --- LINK & AUDIO EXTRACTION ---

async def resolve_link(query: str) -> str:
    if ("youtube.com/" in query or "youtu.be/" in query) and not os.path.exists("/etc/secrets/cookies.txt"):
        try:
            oembed = f"https://www.youtube.com/oembed?url={query}&format=json"
            async with aiohttp.ClientSession() as session:
                async with session.get(oembed, timeout=aiohttp.ClientTimeout(total=4)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        title = data.get("title", "")
                        author = data.get("author_name", "").replace(" - Topic", "")
                        if title:
                            return f"{title} {author}".strip()
        except Exception:
            pass
        return query
    if not ("open.spotify.com" in query or "music.apple.com" in query):
        return query
    try:
        async with aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0"}) as session:
            async with session.get(query, timeout=aiohttp.ClientTimeout(total=6)) as resp:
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
                        return cleaned.replace(" - song by ", " ").replace(" by ", " ").strip()
    except Exception:
        pass
    return query


def extract_audio(query: str):
    with yt_dlp.YoutubeDL(YDL_OPTS) as ydl:
        info = ydl.extract_info(query, download=False)
        if "entries" in info:
            entries = [e for e in info["entries"] if e]
            if not entries:
                raise ValueError("No playable results found")
            info = entries[0]
        return info["url"], info.get("title", "Unknown Track"), info.get("webpage_url", "")


# --- INTERACTIVE PLAYER VIEW (STALE-PROOF + DJ-LOCKED) ---

class PlayerControls(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=None)
        self.guild_id = guild_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not check_access(interaction.user.id, interaction.guild_id):
            await interaction.response.send_message("You don't have access to Komi.", ephemeral=True)
            return False

        # Reject clicks on old/expired Now Playing embeds
        latest_id = active_player_msg.get(self.guild_id)
        if latest_id and interaction.message and interaction.message.id != latest_id:
            await interaction.response.send_message("These player controls have expired. Use the latest card.", ephemeral=True)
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
            return await interaction.response.send_message("Not in a voice channel.", ephemeral=True)
        if vc.is_playing():
            vc.pause()
            await interaction.response.send_message("⏸️ Paused.", ephemeral=True)
        elif vc.is_paused():
            vc.resume()
            await interaction.response.send_message("▶️ Resumed.", ephemeral=True)
        else:
            await interaction.response.send_message("Nothing playing.", ephemeral=True)

    @discord.ui.button(label="Skip", style=discord.ButtonStyle.primary, emoji="⏭️")
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        vc = interaction.guild.voice_client
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()
            await interaction.response.send_message("⏭️ Skipped.", ephemeral=True)
        else:
            await interaction.response.send_message("Nothing to skip.", ephemeral=True)

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.danger, emoji="⏹️")
    async def stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        gid = interaction.guild.id
        queues[gid].clear()
        now_playing.pop(gid, None)
        clear_dj(gid)
        vc = interaction.guild.voice_client
        if vc:
            await vc.disconnect()
        await interaction.response.send_message("⏹️ Stopped, unlocked DJ, and disconnected.", ephemeral=True)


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
            await vc.disconnect()

    idle_tasks[guild.id] = asyncio.create_task(_disconnect())


async def play_next(guild: discord.Guild, text_channel=None):
    async with guild_locks[guild.id]:
        vc = guild.voice_client
        if not vc:
            queues[guild.id].clear()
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
        loop = asyncio.get_running_loop()

        try:
            resolved = await resolve_link(query)
            stream_url, title, url = await loop.run_in_executor(None, extract_audio, resolved)
        except Exception as e:
            if text_channel:
                await text_channel.send(f"⚠️ Skipped `{query}` (`{e}`).")
            asyncio.create_task(play_next(guild, text_channel))
            return

        now_playing[guild.id] = {"title": title, "url": url, "requested_by": source_label}

        def after_playback(err):
            fut = asyncio.run_coroutine_threadsafe(play_next(guild, text_channel), bot.loop)
            try:
                fut.result()
            except Exception:
                pass

        source = discord.FFmpegPCMAudio(stream_url, **FFMPEG_OPTS)
        vc.play(source, after=after_playback)

        if text_channel:
            dj = dj_locks.get(guild.id)
            dj_tag = f" • DJ: {dj['name']}" if dj else ""
            embed = discord.Embed(
                title="Now Playing",
                description=f"**[{title}]({url})**" if url else f"**{title}**",
                color=THEME_COLOR,
            )
            embed.set_footer(text=f"Komi • {source_label}{dj_tag} • Queue: {len(queues[guild.id])}")
            msg = await text_channel.send(embed=embed, view=PlayerControls(guild.id))
            active_player_msg[guild.id] = msg.id


async def connect_member_voice(member: discord.Member, guild: discord.Guild) -> tuple[discord.VoiceClient | None, str]:
    if not member.voice or not member.voice.channel:
        return None, "Join a voice channel first!"

    vc = guild.voice_client
    target = member.voice.channel

    if not vc:
        vc = await target.connect()
        return vc, ""

    if vc.channel != target:
        # Prevent cross-channel yanking while Komi is actively playing in another VC
        human_listeners = [m for m in vc.channel.members if not m.bot]
        if (vc.is_playing() or vc.is_paused()) and human_listeners and not is_owner(member.id):
            return None, f"Komi is currently active in **{vc.channel.name}**. Join that VC or wait until the session ends."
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
    # Auto-release DJ & Metrolist sync if the Active DJ leaves the voice channel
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
            else:
                # Default takeover mode: plays synced track immediately
                queues[after.guild.id].appendleft((full_query, label))
                if vc.is_playing() or vc.is_paused():
                    vc.stop()
                else:
                    await play_next(after.guild, tc_channel)


# --- HYBRID COMMANDS (K!command & /command) ---

@bot.hybrid_command(name="play", aliases=["p"], description="Play or queue a song name or YouTube/Spotify/Apple link")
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
        await ctx.send(f"🔎 Fetching `{query}`...")
        await play_next(ctx.guild, ctx.channel)
    else:
        await ctx.send(f"➕ Queued (#{len(queues[ctx.guild.id])}): `{query}`")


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
        await ctx.send("⏭️ Skipped.")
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
        await ctx.send("⏸️ Paused.")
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
        await ctx.send("▶️ Resumed.")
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
        lines.append(f"🎛️ **Active DJ:** {dj['name']} *({dj['source']})*")
    if current:
        lines.append(f"▶️ **Now:** {current['title']} *(by {current['requested_by']})*")
    for i, (item, req) in enumerate(q[:10], start=1):
        lines.append(f"`{i}.` {item} *(by {req})*")
    if len(q) > 10:
        lines.append(f"*...and {len(q) - 10} more*")
    await ctx.send("\n".join(lines))


@bot.hybrid_command(name="stop", aliases=["dc", "leave"], description="Stop music, clear queue, and disconnect")
async def stop(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await ctx.send(reason, ephemeral=True)

    gid = ctx.guild.id
    queues[gid].clear()
    now_playing.pop(gid, None)
    clear_dj(gid)
    vc = ctx.guild.voice_client
    if vc:
        await vc.disconnect()
    await ctx.send("⏹️ Stopped, cleared queue, and released DJ lock.")


@bot.hybrid_command(name="dj", description="Claim or release manual DJ lock for this voice session")
async def dj_command(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    if not ctx.author.voice:
        return await ctx.send("Join a voice channel first!", ephemeral=True)

    gid = ctx.guild.id
    current_dj = dj_locks.get(gid)
    if current_dj:
        if current_dj["user_id"] == ctx.author.id or is_owner(ctx.author.id):
            clear_dj(gid)
            return await ctx.send("🔓 DJ lock released. Open floor for everyone.")
        return await ctx.send(f"🔒 Locked by **{current_dj['name']}** ({current_dj['source']}).", ephemeral=True)

    set_dj(gid, ctx.author.id, ctx.author.display_name, "Manual DJ")
    await ctx.send(f"🎛️ **{ctx.author.display_name}** is now the Active DJ! Other members can still queue songs via `K!play`.")


@bot.hybrid_command(name="room", description="Generate a 4-character room code for Metrolist live sync")
async def room(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    if not ctx.author.voice:
        return await ctx.send("Join a voice channel first!")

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
        title="📡 Komi × Metrolist Sync Room",
        description=f"Room Code: **`{code}`**\nType `K!connect {code}` to bind Metrolist and claim DJ lock.",
        color=THEME_COLOR,
    )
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
        return await ctx.send("Invalid or expired room code (codes expire after 5 minutes).")

    pending_codes.pop(code, None)
    set_dj(ctx.guild.id, ctx.author.id, ctx.author.display_name, "Metrolist Sync")
    sync_sessions[ctx.guild.id] = {
        "user_id": ctx.author.id,
        "vc_id": room_data["vc_id"],
        "tc_id": room_data["tc_id"],
        "last_track": None,
        "last_ts": 0.0,
        "mode": "takeover",  # "takeover" = play immediately | "queue" = append to queue
    }
    await ctx.send(
        f"✅ **Metrolist Live-Sync & DJ Lock active for {ctx.author.display_name}!**\n"
        f"• Song changes in Metrolist play immediately (`K!syncmode queue` to append instead).\n"
        f"• Others can still queue tracks with `K!play`, while Skip/Stop stay locked to you."
    )


@bot.hybrid_command(name="syncmode", description="Switch Metrolist sync between 'takeover' (instant) and 'queue' (append)")
async def syncmode(ctx: commands.Context, mode: str):
    session = sync_sessions.get(ctx.guild.id)
    if not session or (session["user_id"] != ctx.author.id and not is_owner(ctx.author.id)):
        return await ctx.send("Only the active Metrolist sync host can change sync mode.", ephemeral=True)
    mode = mode.strip().lower()
    if mode not in ("takeover", "queue"):
        return await ctx.send("Choose `takeover` or `queue`.", ephemeral=True)
    session["mode"] = mode
    await ctx.send(f"🔄 Metrolist sync mode set to **`{mode}`**.")


@bot.hybrid_command(name="disconnect", description="Turn off Metrolist live sync and release DJ lock")
async def disconnect_sync(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    session = sync_sessions.get(ctx.guild.id)
    if session and session["user_id"] != ctx.author.id and not is_owner(ctx.author.id):
        return await ctx.send("Only the active sync host (or owner) can disconnect sync.", ephemeral=True)
    clear_dj(ctx.guild.id)
    await ctx.send("🔌 Metrolist live-sync disabled & DJ lock released.")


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


