import os
import re
import html
import random
import string
import asyncio
from collections import defaultdict, deque
import aiohttp
import discord
from discord.ext import commands
import yt_dlp

# Environment Variables (comma-separated IDs supported)
TOKEN = os.environ["DISCORD_TOKEN"]
ALLOWED_USERS = {int(uid.strip()) for uid in os.environ["ALLOWED_USERS"].split(",") if uid.strip()}
ALLOWED_GUILDS = {int(gid.strip()) for gid in os.environ["GUILD_IDS"].split(",") if gid.strip()}

THEME_COLOR = 0x7C3AED  # Deep purple accent

intents = discord.Intents.default()
intents.presences = True
intents.members = True
intents.voice_states = True
intents.message_content = True  # Required for K! prefix commands

# Case-insensitive so both K!play and k!play work smoothly on mobile
bot = commands.Bot(command_prefix=commands.when_mentioned_or("K!", "k!"), intents=intents)

YDL_OPTS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
}

FFMPEG_OPTS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn -bufsize 64k",
}

queues: dict[int, deque] = defaultdict(deque)
now_playing: dict[int, str] = {}
idle_tasks: dict[int, asyncio.Task] = {}
sync_sessions: dict[int, dict] = {}
pending_codes: dict[str, dict] = {}


def check_access(user_id: int, guild_id: int | None) -> bool:
    return user_id in ALLOWED_USERS and guild_id in ALLOWED_GUILDS


async def resolve_link(query: str) -> str:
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
            info = info["entries"][0]
        return info["url"], info.get("title", "Unknown Track"), info.get("webpage_url", "")


class PlayerControls(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id not in ALLOWED_USERS:
            await interaction.response.send_message("Only authorized members can control Komi.", ephemeral=True)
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
        sync_sessions.pop(gid, None)
        vc = interaction.guild.voice_client
        if vc:
            await vc.disconnect()
        await interaction.response.send_message("⏹️ Stopped & disconnected.", ephemeral=True)


async def schedule_idle_disconnect(guild: discord.Guild, delay: int = 180):
    old_task = idle_tasks.pop(guild.id, None)
    if old_task:
        old_task.cancel()

    async def _disconnect():
        await asyncio.sleep(delay)
        vc = guild.voice_client
        if vc and not vc.is_playing() and not queues[guild.id]:
            sync_sessions.pop(guild.id, None)
            now_playing.pop(guild.id, None)
            await vc.disconnect()

    idle_tasks[guild.id] = asyncio.create_task(_disconnect())


async def play_next(guild: discord.Guild, text_channel=None):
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
            await text_channel.send(f"Skipped `{query}` (`{e}`).")
        await play_next(guild, text_channel)
        return

    now_playing[guild.id] = title

    def after_playback(err):
        fut = asyncio.run_coroutine_threadsafe(play_next(guild, text_channel), bot.loop)
        try:
            fut.result()
        except Exception:
            pass

    source = discord.FFmpegPCMAudio(stream_url, **FFMPEG_OPTS)
    vc.play(source, after=after_playback)

    if text_channel:
        embed = discord.Embed(
            title="Now Playing",
            description=f"**[{title}]({url})**" if url else f"**{title}**",
            color=THEME_COLOR,
        )
        embed.set_footer(text=f"Komi • {source_label} • Queue: {len(queues[guild.id])}")
        await text_channel.send(embed=embed, view=PlayerControls())


async def connect_member_voice(member: discord.Member, guild: discord.Guild):
    if not member.voice or not member.voice.channel:
        return None
    vc = guild.voice_client
    target = member.voice.channel
    if not vc:
        vc = await target.connect()
    elif vc.channel != target:
        await vc.move_to(target)
    return vc


@bot.event
async def on_ready():
    await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.listening, name="K!play"))
    for gid in ALLOWED_GUILDS:
        guild_obj = discord.Object(id=gid)
        bot.tree.copy_global_to(guild=guild_obj)
        await bot.tree.sync(guild=guild_obj)
    print(f"Komi online as {bot.user} across {len(ALLOWED_GUILDS)} server(s)")


# --- HYBRID COMMANDS (Work with BOTH K!command and /command) ---

@bot.hybrid_command(name="play", aliases=["p"], description="Play or queue a song name or YouTube/Spotify/Apple link")
async def play(ctx: commands.Context, *, query: str):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return await ctx.send("Komi is private.", ephemeral=True)

    await ctx.defer()
    vc = await connect_member_voice(ctx.author, ctx.guild)
    if not vc:
        return await ctx.send("Join a voice channel first!", ephemeral=True)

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
    vc = ctx.guild.voice_client
    if vc and vc.is_paused():
        vc.resume()
        await ctx.send("▶️ Resumed.")
    else:
        await ctx.send("Playback isn't paused.")


@bot.hybrid_command(name="queue", aliases=["q"], description="Show upcoming tracks")
async def show_queue(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    current = now_playing.get(ctx.guild.id)
    q = list(queues[ctx.guild.id])
    if not current and not q:
        return await ctx.send("Queue is empty.")

    lines = []
    if current:
        lines.append(f"**Now:** {current}")
    for i, (item, req) in enumerate(q[:10], start=1):
        lines.append(f"`{i}.` {item} *(by {req})*")
    await ctx.send("\n".join(lines))


@bot.hybrid_command(name="stop", aliases=["dc", "leave"], description="Stop music, clear queue, and disconnect")
async def stop(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    gid = ctx.guild.id
    queues[gid].clear()
    now_playing.pop(gid, None)
    sync_sessions.pop(gid, None)
    vc = ctx.guild.voice_client
    if vc:
        await vc.disconnect()
    await ctx.send("⏹️ Stopped and cleared queue.")


@bot.hybrid_command(name="room", description="Generate a 4-character room code for Metrolist live sync")
async def room(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    if not ctx.author.voice:
        return await ctx.send("Join a voice channel first!")

    code = "".join(random.choices(string.ascii_uppercase + string.digits, k=4))
    pending_codes[code] = {
        "guild_id": ctx.guild.id,
        "vc_id": ctx.author.voice.channel.id,
        "tc_id": ctx.channel.id,
    }
    embed = discord.Embed(
        title="📡 Komi × Metrolist Sync Room",
        description=f"Room Code: **`{code}`**\nType `K!connect {code}` to mirror every song change from Metrolist into this VC.",
        color=THEME_COLOR,
    )
    await ctx.send(embed=embed)


@bot.hybrid_command(name="connect", description="Bind Metrolist Rich Presence using your room code")
async def connect(ctx: commands.Context, code: str):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    code = code.strip().upper()
    room_data = pending_codes.get(code)
    if not room_data or room_data["guild_id"] != ctx.guild.id:
        return await ctx.send("Invalid or expired room code.")

    pending_codes.pop(code, None)
    sync_sessions[ctx.guild.id] = {
        "user_id": ctx.author.id,
        "vc_id": room_data["vc_id"],
        "tc_id": room_data["tc_id"],
        "last_track": None,
    }
    await ctx.send(
        f"✅ **Metrolist Live-Sync Active for {ctx.author.display_name}!** Change any song in Metrolist and Komi plays it automatically."
    )


@bot.hybrid_command(name="disconnect", description="Turn off Metrolist live sync")
async def disconnect_sync(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    sync_sessions.pop(ctx.guild.id, None)
    await ctx.send("🔌 Metrolist live-sync disabled.")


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

            if full_query and full_query != session["last_track"]:
                session["last_track"] = full_query
                vc_channel = after.guild.get_channel(session["vc_id"])
                tc_channel = after.guild.get_channel(session["tc_id"])
                if not vc_channel:
                    return

                vc = after.guild.voice_client
                if not vc:
                    vc = await vc_channel.connect()
                elif vc.channel != vc_channel:
                    await vc.move_to(vc_channel)

                queues[after.guild.id].appendleft((full_query, f"{after.display_name} via Metrolist"))
                if vc.is_playing() or vc.is_paused():
                    vc.stop()
                else:
                    await play_next(after.guild, tc_channel)


bot.run(TOKEN)
