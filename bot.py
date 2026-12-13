import os
import re
import time
import html
import random
import string
import asyncio
from urllib.parse import quote_plus
import aiohttp
from aiohttp import web
import discord
from discord.ext import commands
import wavelink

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

THEME_COLOR = 0x7C3AED
MAX_QUEUE_SIZE = 50

# Verified Public Lavalink v4 Pool (optional custom node via Render env vars takes priority)
PUBLIC_NODES = [
    ("cratehost", "https://lavalink-free.cratehost.in:443", "https://cratehost.in"),
    ("vinster", "https://freelavalinkvinster.in:443", "youshallnotpass"),
    ("serenetia", "https://lavalinkv4.serenetia.com:443", "https://seretia.link/discord"),
    ("heavencloud", "http://free-lava.heavencloud.in:4000", "heavencloud.in"),
]

# --- PER-GUILD STATE ---
sync_sessions: dict[int, dict] = {}
pending_codes: dict[str, dict] = {}
dj_locks: dict[int, dict] = {}
active_player_msg: dict[int, tuple[int, int]] = {}  # guild_id -> (channel_id, message_id)
guild_text_channels: dict[int, int] = {}


# --- BOT SUBCLASS (Wavelink Pool + Health/Remote API) ---

class KomiBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.presences = True
        intents.members = True
        intents.voice_states = True
        intents.message_content = True
        super().__init__(command_prefix=commands.when_mentioned_or("K!", "k!"), intents=intents)

    async def setup_hook(self):
        await start_web_server()
        self.loop.create_task(self._connect_nodes())

    async def _connect_single(self, ident: str, uri: str, pw: str):
        try:
            node = wavelink.Node(identifier=ident, uri=uri, password=pw, retries=2)
            await asyncio.wait_for(
                wavelink.Pool.connect(nodes=[node], client=self, cache_capacity=100),
                timeout=10,
            )
        except Exception as e:
            print(f"[Lavalink] Node '{ident}' skipped: {e}")

    async def _connect_nodes(self):
        await self.wait_until_ready()
        specs = []
        custom_uri = os.environ.get("LAVALINK_URI", "").strip()
        custom_pw = os.environ.get("LAVALINK_PASSWORD", "").strip()
        if custom_uri and custom_pw:
            specs.append(("custom", custom_uri, custom_pw))
        specs.extend(PUBLIC_NODES)

        await asyncio.gather(*(self._connect_single(i, u, p) for i, u, p in specs), return_exceptions=True)


bot = KomiBot()


# --- ACCESS & DJ HELPERS ---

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
        return False, f"Locked by **{dj['name']}** — you can still queue tracks with `K!play`."
    return True, ""


def set_dj(guild_id: int, user_id: int, name: str, source: str):
    dj_locks[guild_id] = {"user_id": user_id, "name": name, "source": source}


def clear_dj(guild_id: int):
    dj_locks.pop(guild_id, None)
    sync_sessions.pop(guild_id, None)


def format_ms(ms: int | None) -> str:
    if not ms or ms <= 0:
        return "Live"
    total = int(ms // 1000)
    mins, secs = divmod(total, 60)
    hrs, mins = divmod(mins, 60)
    return f"{hrs}:{mins:02d}:{secs:02d}" if hrs else f"{mins}:{secs:02d}"


def build_player_embed(guild_id: int, track: wavelink.Playable, queue_len: int) -> discord.Embed:
    title = track.title or "Unknown Track"
    artist = track.author or "Unknown Artist"
    dur = format_ms(track.length)
    requester = getattr(track.extras, "requester", None) or "Komi"
    dj = dj_locks.get(guild_id)

    headline = f"**[{title}]({track.uri})**" if track.uri else f"**{title}**"
    embed = discord.Embed(
        description=f"{headline}\n{artist}  ·  `{dur}`",
        color=THEME_COLOR,
    )
    if track.artwork:
        embed.set_thumbnail(url=track.artwork)

    footer_parts = [requester]
    if dj:
        footer_parts.append(f"DJ: {dj['name']}")
    if queue_len > 0:
        footer_parts.append(f"{queue_len} queued")
    embed.set_footer(text="  ·  ".join(footer_parts))
    return embed


async def clear_old_card_buttons(guild: discord.Guild):
    prev = active_player_msg.pop(guild.id, None)
    if not prev:
        return
    ch_id, msg_id = prev
    ch = guild.get_channel(ch_id)
    if not ch:
        return
    try:
        old_msg = await ch.fetch_message(msg_id)
        await old_msg.edit(view=None)
    except Exception:
        pass


# --- FALLBACK METADATA RESOLVER (If a node lacks Spotify/Apple LavaSrc) ---

async def fallback_resolve_text(query: str) -> str:
    q = query.strip()
    if "youtube.com/" in q or "youtu.be/" in q:
        norm = q.replace("music.youtube.com", "www.youtube.com")
        try:
            async with aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0"}) as session:
                url = f"https://www.youtube.com/oembed?url={quote_plus(norm)}&format=json"
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=4)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        t = data.get("title", "").strip()
                        a = data.get("author_name", "").replace(" - Topic", "").strip()
                        if t:
                            return f"{t} {a}".strip()
        except Exception:
            pass
    if "open.spotify.com" in q or "music.apple.com" in q:
        try:
            async with aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0"}) as session:
                async with session.get(q, timeout=aiohttp.ClientTimeout(total=4)) as resp:
                    if resp.status == 200:
                        page = await resp.text()
                        m = re.search(r"<title>(.*?)</title>", page, re.IGNORECASE | re.DOTALL)
                        if m:
                            raw = html.unescape(m.group(1))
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


async def search_playable_mirror(query: str) -> list[wavelink.Playable] | None:
    for source in (wavelink.TrackSource.YouTubeMusic, wavelink.TrackSource.SoundCloud):
        try:
            res = await wavelink.Playable.search(query, source=source)
            if res:
                return res
        except Exception:
            continue
    return None


async def search_tracks(query: str) -> list[wavelink.Playable] | wavelink.Playlist | None:
    q = query.strip()
    is_url = q.startswith(("http://", "https://"))
    is_spotify_or_apple = ("open.spotify.com" in q) or ("music.apple.com" in q)

    if is_url and not is_spotify_or_apple:
        try:
            res = await wavelink.Playable.search(q)
            if res:
                return res
        except Exception:
            pass
        q = await fallback_resolve_text(q)
        return await search_playable_mirror(q)

    if is_spotify_or_apple:
        try:
            res = await wavelink.Playable.search(q)
            if isinstance(res, wavelink.Playlist):
                return res
            if res:
                meta = res[0]
                mirrored = await search_playable_mirror(f"{meta.title} {meta.author}".strip())
                if mirrored:
                    return mirrored
        except Exception:
            pass
        q = await fallback_resolve_text(q)

    return await search_playable_mirror(q)


# --- MINIMALIST PLAYER CONTROLS ---

class PlayerControls(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=None)
        self.guild_id = guild_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not check_access(interaction.user.id, interaction.guild_id):
            await interaction.response.send_message("No access.", ephemeral=True)
            return False

        allowed, reason = can_control_playback(interaction.user.id, self.guild_id)
        if not allowed:
            await interaction.response.send_message(reason, ephemeral=True)
            return False
        return True

    @discord.ui.button(style=discord.ButtonStyle.secondary, emoji="⏯️")
    async def pause_resume(self, interaction: discord.Interaction, button: discord.ui.Button):
        player: wavelink.Player | None = interaction.guild.voice_client
        if not player or not player.current:
            return await interaction.response.send_message("Nothing playing.", ephemeral=True)
        await player.pause(not player.paused)
        await interaction.response.send_message("Paused" if player.paused else "Resumed", ephemeral=True)

    @discord.ui.button(style=discord.ButtonStyle.secondary, emoji="⏭️")
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        player: wavelink.Player | None = interaction.guild.voice_client
        if player and player.current:
            await player.skip(force=True)
            await interaction.response.send_message("Skipped", ephemeral=True)
        else:
            await interaction.response.send_message("Nothing to skip.", ephemeral=True)

    @discord.ui.button(style=discord.ButtonStyle.danger, emoji="⏹️")
    async def stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        gid = interaction.guild.id
        clear_dj(gid)
        player: wavelink.Player | None = interaction.guild.voice_client
        if player:
            player.queue.clear()
            await player.disconnect()
        await clear_old_card_buttons(interaction.guild)
        await interaction.response.send_message("Disconnected", ephemeral=True)


# --- VOICE CONNECTION HELPER ---

async def connect_member_voice(member: discord.Member, guild: discord.Guild) -> tuple[wavelink.Player | None, str]:
    if not member.voice or not member.voice.channel:
        return None, "Join a voice channel first."

    player: wavelink.Player | None = guild.voice_client
    target = member.voice.channel

    if not player:
        try:
            player = await target.connect(cls=wavelink.Player)
            player.autoplay = wavelink.AutoPlayMode.partial
            player.inactive_timeout = 180
            return player, ""
        except Exception as e:
            return None, f"Voice connect failed: `{e}`"

    if player.channel != target:
        human_listeners = [m for m in player.channel.members if not m.bot]
        if player.playing and human_listeners and not is_owner(member.id):
            return None, f"Active in **{player.channel.name}**."
        await player.move_to(target)

    return player, ""


# --- BOT & WAVELINK EVENTS ---

@bot.event
async def on_ready():
    await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.listening, name="K!play"))
    if ALLOWED_GUILDS:
        for gid in ALLOWED_GUILDS:
            try:
                guild_obj = discord.Object(id=gid)
                bot.tree.copy_global_to(guild=guild_obj)
                await bot.tree.sync(guild=guild_obj)
            except discord.Forbidden:
                print(f"[Sync] Skipped guild {gid} (Missing Access)")
    else:
        await bot.tree.sync()
    print(f"Komi online as {bot.user}")


@bot.event
async def on_wavelink_node_ready(payload: wavelink.NodeReadyEventPayload):
    print(f"[Lavalink] Node '{payload.node.identifier}' connected (resumed={payload.resumed})")


@bot.event
async def on_wavelink_track_start(payload: wavelink.TrackStartEventPayload):
    player = payload.player
    if not player or not player.guild:
        return

    guild = player.guild
    ch_id = guild_text_channels.get(guild.id)
    if not ch_id:
        return
    channel = guild.get_channel(ch_id)
    if not channel:
        return

    await clear_old_card_buttons(guild)
    embed = build_player_embed(guild.id, payload.track, len(player.queue))
    msg = await channel.send(embed=embed, view=PlayerControls(guild.id))
    active_player_msg[guild.id] = (channel.id, msg.id)


@bot.event
async def on_wavelink_track_exception(payload: wavelink.TrackExceptionEventPayload):
    print(f"[Lavalink Track Error] {payload.track.title}: {payload.exception}")
    player = payload.player
    if not player:
        return
    if not getattr(payload.track.extras, "fallback_tried", False):
        mirrored = await search_playable_mirror(f"{payload.track.title} {payload.track.author}".strip())
        if mirrored:
            t = mirrored[0]
            req = getattr(payload.track.extras, "requester", None) or "Komi"
            t.extras = {"requester": req, "fallback_tried": True}
            await player.play(t)
            return
    if not player.queue.is_empty:
        await player.skip(force=True)


@bot.event
async def on_wavelink_inactive_player(player: wavelink.Player):
    if player.guild:
        clear_dj(player.guild.id)
        await clear_old_card_buttons(player.guild)
    await player.disconnect()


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
            track_name = getattr(activity, "details", None) or getattr(activity, "name", "")
            artist = getattr(activity, "state", "")
            full_query = f"{track_name} {artist}".strip()

            now_ts = time.monotonic()
            if not full_query or full_query == session["last_track"]:
                return
            if now_ts - session.get("last_ts", 0) < 1.5:
                return

            session["last_track"] = full_query
            session["last_ts"] = now_ts

            vc_channel = after.guild.get_channel(session["vc_id"])
            if not vc_channel:
                return

            guild_text_channels[after.guild.id] = session["tc_id"]
            player: wavelink.Player | None = after.guild.voice_client
            if not player:
                player = await vc_channel.connect(cls=wavelink.Player)
                player.autoplay = wavelink.AutoPlayMode.partial
                player.inactive_timeout = 180
            elif player.channel != vc_channel:
                await player.move_to(vc_channel)

            results = await search_tracks(full_query)
            if not results:
                return
            track = results.tracks[0] if isinstance(results, wavelink.Playlist) else results[0]
            track.extras = {"requester": f"{after.display_name} · Metrolist"}

            if session.get("mode") == "queue" and (player.playing or player.paused):
                if len(player.queue) < MAX_QUEUE_SIZE:
                    await player.queue.put_wait(track)
            else:
                await player.play(track)


# --- HYBRID COMMANDS ---

@bot.hybrid_command(name="play", aliases=["p"], description="Play or queue a song name or link")
async def play(ctx: commands.Context, *, query: str):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return await ctx.send("Private to authorized servers.", ephemeral=True)

    if ctx.interaction:
        await ctx.defer(ephemeral=True)

    player, err = await connect_member_voice(ctx.author, ctx.guild)
    if not player:
        return await ctx.send(err, ephemeral=True)

    guild_text_channels[ctx.guild.id] = ctx.channel.id

    async with ctx.typing():
        results = await search_tracks(query)

    if not results:
        return await ctx.send(f"No playable match found for `{query}`.", delete_after=8, ephemeral=True)

    if isinstance(results, wavelink.Playlist):
        added = 0
        for t in results.tracks:
            if len(player.queue) >= MAX_QUEUE_SIZE:
                break
            t.extras = {"requester": ctx.author.display_name}
            await player.queue.put_wait(t)
            added += 1
        if not player.playing and not player.paused and not player.queue.is_empty:
            await player.play(player.queue.get())
        embed = discord.Embed(description=f"Queued **{added}** tracks from **{results.name}**", color=THEME_COLOR)
        return await ctx.send(embed=embed, delete_after=10)

    track = results[0]
    track.extras = {"requester": ctx.author.display_name}

    if not player.playing and not player.paused:
        await player.play(track)
        if ctx.interaction:
            await ctx.send(f"Playing **{track.title}**", ephemeral=True)
    else:
        if len(player.queue) >= MAX_QUEUE_SIZE:
            return await ctx.send(f"Queue full ({MAX_QUEUE_SIZE} max).", ephemeral=True)
        await player.queue.put_wait(track)
        pos = len(player.queue)
        embed = discord.Embed(description=f"Queued **#{pos}**  ·  **{track.title}**", color=THEME_COLOR)
        await ctx.send(embed=embed, delete_after=10)


@bot.hybrid_command(name="skip", aliases=["s"], description="Skip current track")
async def skip(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await ctx.send(reason, ephemeral=True)

    player: wavelink.Player | None = ctx.guild.voice_client
    if player and player.current:
        await player.skip(force=True)
        await ctx.send("Skipped.", delete_after=5)
    else:
        await ctx.send("Nothing playing.", delete_after=5)


@bot.hybrid_command(name="pause", description="Pause playback")
async def pause(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await ctx.send(reason, ephemeral=True)

    player: wavelink.Player | None = ctx.guild.voice_client
    if player and player.playing and not player.paused:
        await player.pause(True)
        await ctx.send("Paused.", delete_after=5)
    else:
        await ctx.send("Nothing playing.", delete_after=5)


@bot.hybrid_command(name="resume", description="Resume playback")
async def resume(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await ctx.send(reason, ephemeral=True)

    player: wavelink.Player | None = ctx.guild.voice_client
    if player and player.paused:
        await player.pause(False)
        await ctx.send("Resumed.", delete_after=5)
    else:
        await ctx.send("Not paused.", delete_after=5)


@bot.hybrid_command(name="queue", aliases=["q"], description="Show upcoming tracks")
async def show_queue(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    player: wavelink.Player | None = ctx.guild.voice_client
    if not player or (not player.current and player.queue.is_empty):
        return await ctx.send("Queue is empty.", delete_after=8)

    lines = []
    if player.current:
        lines.append(f"**Now:** {player.current.title}  ·  `{format_ms(player.current.length)}`")
    dj = dj_locks.get(ctx.guild.id)
    if dj:
        lines.append(f"*DJ: {dj['name']}*")
    upcoming = list(player.queue)
    if upcoming:
        lines.append("")
    for i, t in enumerate(upcoming[:10], start=1):
        req = getattr(t.extras, "requester", None) or "Komi"
        lines.append(f"`{i:02d}`  {t.title}  ·  *{req}*")
    if len(upcoming) > 10:
        lines.append(f"*+{len(upcoming) - 10} more*")

    await ctx.send(embed=discord.Embed(description="\n".join(lines), color=THEME_COLOR))


@bot.hybrid_command(name="stop", aliases=["dc", "leave"], description="Stop music and disconnect")
async def stop(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await ctx.send(reason, ephemeral=True)

    clear_dj(ctx.guild.id)
    player: wavelink.Player | None = ctx.guild.voice_client
    if player:
        player.queue.clear()
        await player.disconnect()
    await clear_old_card_buttons(ctx.guild)
    await ctx.send("Disconnected.", delete_after=5)


@bot.hybrid_command(name="nodes", aliases=["node"], description="Check Lavalink audio node status")
async def nodes_status(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    lines = []
    for ident, node in wavelink.Pool.nodes.items():
        dot = "🟢" if node.status == wavelink.NodeStatus.CONNECTED else "🔴"
        ping = f"`online ({len(node.players)} active)`" if node.status == wavelink.NodeStatus.CONNECTED else "`offline`"
        lines.append(f"{dot} **{ident}**  ·  {ping}")
    embed = discord.Embed(description="\n".join(lines) or "No nodes configured.", color=THEME_COLOR)
    await ctx.send(embed=embed)


@bot.hybrid_command(name="dj", description="Toggle DJ lock for this voice session")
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
            return await ctx.send("DJ lock released.", delete_after=6)
        return await ctx.send(f"Locked by **{current_dj['name']}**.", ephemeral=True)

    set_dj(gid, ctx.author.id, ctx.author.display_name, "Manual DJ")
    await ctx.send(f"DJ lock claimed by **{ctx.author.display_name}**.", delete_after=8)


@bot.hybrid_command(name="room", description="Generate a 4-character Metrolist sync code")
async def room(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    if not ctx.author.voice:
        return await ctx.send("Join a voice channel first.", ephemeral=True)

    current_dj = dj_locks.get(ctx.guild.id)
    if current_dj and current_dj["user_id"] != ctx.author.id and not is_owner(ctx.author.id):
        return await ctx.send(f"Locked by **{current_dj['name']}**.", ephemeral=True)

    code = "".join(random.choices(string.ascii_uppercase + string.digits, k=4))
    pending_codes[code] = {
        "guild_id": ctx.guild.id,
        "vc_id": ctx.author.voice.channel.id,
        "tc_id": ctx.channel.id,
        "created": time.monotonic(),
    }
    embed = discord.Embed(
        description=f"Metrolist Room Code: **`{code}`**\nType `K!connect {code}` to sync.",
        color=THEME_COLOR,
    )
    await ctx.send(embed=embed)


@bot.hybrid_command(name="connect", description="Bind Metrolist live sync using your room code")
async def connect(ctx: commands.Context, code: str):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return

    current_dj = dj_locks.get(ctx.guild.id)
    if current_dj and current_dj["user_id"] != ctx.author.id and not is_owner(ctx.author.id):
        return await ctx.send(f"Locked by **{current_dj['name']}**.", ephemeral=True)

    code = code.strip().upper()
    room_data = pending_codes.get(code)
    if not room_data or room_data["guild_id"] != ctx.guild.id or (time.monotonic() - room_data["created"] > 300):
        pending_codes.pop(code, None)
        return await ctx.send("Invalid or expired code.", ephemeral=True)

    pending_codes.pop(code, None)
    set_dj(ctx.guild.id, ctx.author.id, ctx.author.display_name, "Metrolist")
    sync_sessions[ctx.guild.id] = {
        "user_id": ctx.author.id,
        "vc_id": room_data["vc_id"],
        "tc_id": room_data["tc_id"],
        "last_track": None,
        "last_ts": 0.0,
        "mode": "takeover",
    }
    embed = discord.Embed(
        description=f"Synced with **{ctx.author.display_name}** (`takeover` mode · `K!syncmode queue` to append).",
        color=THEME_COLOR,
    )
    await ctx.send(embed=embed)


@bot.hybrid_command(name="syncmode", description="Switch Metrolist sync between 'takeover' and 'queue'")
async def syncmode(ctx: commands.Context, mode: str):
    session = sync_sessions.get(ctx.guild.id)
    if not session or (session["user_id"] != ctx.author.id and not is_owner(ctx.author.id)):
        return await ctx.send("Only the active sync host can change mode.", ephemeral=True)
    mode = mode.strip().lower()
    if mode not in ("takeover", "queue"):
        return await ctx.send("Choose `takeover` or `queue`.", ephemeral=True)
    session["mode"] = mode
    await ctx.send(f"Sync mode: **`{mode}`**", delete_after=6)


@bot.hybrid_command(name="disconnect", description="Disable Metrolist live sync")
async def disconnect_sync(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    session = sync_sessions.get(ctx.guild.id)
    if session and session["user_id"] != ctx.author.id and not is_owner(ctx.author.id):
        return await ctx.send("Only the active sync host can disconnect.", ephemeral=True)
    clear_dj(ctx.guild.id)
    await ctx.send("Metrolist sync disconnected.", delete_after=6)


# --- HTTP HEALTH + TAURI REMOTE API ---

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
    guild = bot.get_guild(gid)
    player: wavelink.Player | None = guild.voice_client if guild else None

    np_data = None
    q_data = []
    if player and player.current:
        t = player.current
        np_data = {
            "title": t.title,
            "artist": t.author,
            "url": t.uri,
            "thumbnail": t.artwork,
            "duration_ms": t.length,
            "position_ms": player.position,
            "paused": player.paused,
            "requested_by": getattr(t.extras, "requester", None) or "Komi",
        }
    if player:
        q_data = [
            {
                "title": t.title,
                "artist": t.author,
                "duration_ms": t.length,
                "requested_by": getattr(t.extras, "requester", None) or "Komi",
            }
            for t in player.queue
        ]

    return web.json_response({
        "guild_id": gid,
        "now_playing": np_data,
        "queue": q_data,
        "dj": dj_locks.get(gid),
    })


async def handle_remote_control(request: web.Request):
    if not check_remote_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=401)
    data = await request.json()
    gid = int(data.get("guild_id", 0))
    action = data.get("action", "")
    guild = bot.get_guild(gid)
    player: wavelink.Player | None = guild.voice_client if guild else None
    if not player:
        return web.json_response({"error": "Not connected to voice"}, status=400)

    if action == "pause" and not player.paused:
        await player.pause(True)
    elif action == "resume" and player.paused:
        await player.pause(False)
    elif action == "skip" and player.current:
        await player.skip(force=True)
    elif action == "stop":
        clear_dj(gid)
        player.queue.clear()
        await player.disconnect()
        await clear_old_card_buttons(guild)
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


bot.run(TOKEN)


