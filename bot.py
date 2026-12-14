import os
import io
import json
import re
import time
import html
import random
import string
import secrets
import asyncio
from urllib.parse import quote_plus
import aiohttp
from aiohttp import web
import discord
from discord.ext import commands
import wavelink
from now_playing_card import render_now_playing_banner

_banner_http: aiohttp.ClientSession | None = None


def get_banner_http() -> aiohttp.ClientSession:
    global _banner_http
    if _banner_http is None or _banner_http.closed:
        _banner_http = aiohttp.ClientSession()
    return _banner_http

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

# VIP_KEYS format in Render: "Zeryn:pass1,Khushi:pass2" (REMOTE_SECRET also works as fallback VIP)
VIP_KEYS: dict[str, str] = {}
raw_vips = os.environ.get("VIP_KEYS", "").strip()
if raw_vips:
    for entry in raw_vips.split(","):
        if ":" in entry:
            name, key = entry.split(":", 1)
            if name.strip() and key.strip():
                VIP_KEYS[key.strip()] = name.strip()
if REMOTE_SECRET and REMOTE_SECRET not in VIP_KEYS:
    VIP_KEYS[REMOTE_SECRET] = "Owner"
if "ZerynxHappi" not in VIP_KEYS:
    VIP_KEYS["ZerynxHappi"] = "ZerynxHappi"

THEME_COLOR = 0x7C3AED

HISTORY_FILE = os.environ.get("KOMI_HISTORY_FILE", "komi_history.json")
played_ledger: dict[str, dict] = {}


def _load_played_ledger():
    global played_ledger
    try:
        if os.path.exists(HISTORY_FILE):
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    played_ledger = data
    except Exception as e:
        print(f"[History] Load skipped: {e}")


def _save_played_ledger():
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(played_ledger, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[History] Save skipped: {e}")


def record_played_track(title: str | None, artist: str | None, artwork: str | None = None, uri: str | None = None):
    clean_t = (title or "").strip()
    clean_a = (artist or "Unknown Artist").strip()
    if not clean_t:
        return
    key = f"{clean_t.lower()}::{clean_a.lower()}"
    now_epoch = int(time.time())
    cur_hour = time.localtime(now_epoch).tm_hour
    entry = played_ledger.get(key)
    if entry:
        entry["plays"] = int(entry.get("plays", 1)) + 1
        entry["last_played"] = now_epoch
        entry["last_hour"] = cur_hour
        if artwork and artwork.startswith(("http://", "https://")):
            entry["artwork"] = artwork
        if uri:
            entry["uri"] = uri
    else:
        played_ledger[key] = {
            "title": clean_t,
            "artist": clean_a,
            "query": f"{clean_t} {clean_a}".strip(),
            "artwork": artwork if (artwork and artwork.startswith(("http://", "https://"))) else "",
            "uri": uri or "",
            "plays": 1,
            "first_played": now_epoch,
            "last_played": now_epoch,
            "last_hour": cur_hour,
        }
    _save_played_ledger()


_load_played_ledger()
MAX_QUEUE_SIZE = 100
GUEST_QUEUE_CAP = 5

PUBLIC_NODES = [
    ("cratehost", "https://lavalink-free.cratehost.in:443", "https://cratehost.in"),
    ("vinster", "https://freelavalinkvinster.in:443", "youshallnotpass"),
    ("serenetia", "https://lavalinkv4.serenetia.com:443", "https://seretia.link/discord"),
    ("heavencloud", "http://free-lava.heavencloud.in:4000", "heavencloud.in"),
]

# --- PER-GUILD STATE ---
sync_sessions: dict[int, dict] = {}
dj_locks: dict[int, dict] = {}
active_player_msg: dict[int, dict] = {}
guild_text_channels: dict[int, int] = {}
guild_fx: dict[int, str] = {}
guild_247: set[int] = set()
guild_autoplay: set[int] = set()

# Unified Room & Remote Session State
active_rooms: dict[str, dict] = {}      # code -> {guild_id, vc_id, tc_id, host_token, host_name, vip_active, created}
guild_room_code: dict[int, str] = {}    # guild_id -> code
remote_sessions: dict[str, dict] = {}   # token -> {guild_id, name, role, code, is_vip}


# --- BOT SUBCLASS ---

class KomiBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.presences = True
        intents.members = True
        intents.voice_states = True
        intents.message_content = True
        super().__init__(
            command_prefix=commands.when_mentioned_or("K! ", "k! ", "K!", "k!"),
            intents=intents,
            help_command=None,
        )

    async def setup_hook(self):
        await start_web_server()
        self.loop.create_task(self._connect_nodes())

    async def _connect_single(self, ident: str, uri: str, pw: str):
        try:
            node = wavelink.Node(identifier=ident, uri=uri, password=pw, retries=2)
            await asyncio.wait_for(
                wavelink.Pool.connect(nodes=[node], client=self, cache_capacity=150),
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


# --- ACCESS, DJ & ROOM HELPERS ---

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
        return False, f"\u25c8  **{dj['name']}** holds the deck \u2014 queue with `K!play`."
    return True, ""


def set_dj(guild_id: int, user_id: int, name: str, source: str):
    dj_locks[guild_id] = {"user_id": user_id, "name": name, "source": source}


def clear_dj(guild_id: int):
    dj_locks.pop(guild_id, None)
    sync_sessions.pop(guild_id, None)


def close_guild_room(guild_id: int):
    code = guild_room_code.pop(guild_id, None)
    if code:
        active_rooms.pop(code, None)
    stale = [tok for tok, s in remote_sessions.items() if s["guild_id"] == guild_id and not s["is_vip"]]
    for tok in stale:
        remote_sessions.pop(tok, None)


def trigger_vip_takeover(guild_id: int, vip_name: str):
    """Demote any Temp Host to Guest and auto-downgrade non-VIP Metrolist to queue mode."""
    code = guild_room_code.get(guild_id)
    if code and code in active_rooms:
        room = active_rooms[code]
        old_host_tok = room.get("host_token")
        if old_host_tok and old_host_tok in remote_sessions and not remote_sessions[old_host_tok]["is_vip"]:
            remote_sessions[old_host_tok]["role"] = "guest"
        room["host_token"] = None
        room["host_name"] = vip_name
        room["vip_active"] = True

    dj = dj_locks.get(guild_id)
    if dj and not is_owner(dj["user_id"]):
        dj_locks.pop(guild_id, None)

    ms = sync_sessions.get(guild_id)
    if ms and not is_owner(ms["user_id"]):
        ms["mode"] = "queue"


def format_ms(ms: int | None) -> str:
    if not ms or ms <= 0:
        return "live"
    total = int(ms // 1000)
    mins, secs = divmod(total, 60)
    hrs, mins = divmod(mins, 60)
    return f"{hrs}:{mins:02d}:{secs:02d}" if hrs else f"{mins}:{secs:02d}"


def parse_timestamp(raw: str) -> int | None:
    raw = raw.strip()
    if raw.isdigit():
        return int(raw) * 1000
    parts = raw.split(":")
    if not all(p.isdigit() for p in parts):
        return None
    if len(parts) == 2:
        return (int(parts[0]) * 60 + int(parts[1])) * 1000
    if len(parts) == 3:
        return (int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])) * 1000
    return None


def make_progress_bar(position: int, length: int, width: int = 14) -> str:
    if not length or length <= 0:
        return "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501  `live`"
    ratio = max(0.0, min(1.0, position / length))
    idx = min(width - 1, int(ratio * width))
    bar = "\u2501" * idx + "â\u2014" + "\u2500" * (width - idx - 1)
    return f"`{format_ms(position)}`  {bar}  `{format_ms(length)}`"


def loop_label(mode: wavelink.QueueMode) -> str:
    if mode == wavelink.QueueMode.loop:
        return "track"
    if mode == wavelink.QueueMode.loop_all:
        return "queue"
    return "off"


# --- COMPONENTS V2 UI ENGINE ---

class SubtleReply(discord.ui.LayoutView):
    def __init__(self, text: str):
        super().__init__(timeout=None)
        self.add_item(discord.ui.TextDisplay(f"-# {text}"))


class AccentPanel(discord.ui.LayoutView):
    def __init__(self, header: str, body: str, footer: str | None = None):
        super().__init__(timeout=None)
        container = discord.ui.Container(accent_color=THEME_COLOR)
        container.add_item(discord.ui.TextDisplay(f"-# {header}\n{body}"))
        if footer:
            container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
            container.add_item(discord.ui.TextDisplay(f"-# {footer}"))
        self.add_item(container)


class ArchivedTrackView(discord.ui.LayoutView):
    def __init__(self, title: str, artist: str, uri: str | None):
        super().__init__(timeout=None)
        ref = f"[{title}]({uri})" if uri else title
        self.add_item(discord.ui.TextDisplay(f"-# \u25c8  played  \u00b7  {ref} \u2014 {artist}"))


class PlayerPanel(discord.ui.LayoutView):
    def __init__(
        self,
        guild_id: int,
        track: wavelink.Playable,
        player: wavelink.Player,
        show_progress: bool = False,
        interactive: bool = True,
        has_banner: bool = False,
    ):
        super().__init__(timeout=None)
        self.guild_id = guild_id

        title = track.title or "Unknown Track"
        artist = track.author or "Unknown Artist"
        dur = format_ms(track.length)
        requester = getattr(track.extras, "requester", None) or "komi"
        dj = dj_locks.get(guild_id)

        state_tag = "\u25c7  PAUSED" if player.paused else "\u25c8  NOW PLAYING"
        headline = f"### [{title}]({track.uri})" if track.uri else f"### {title}"
        subline = f"{artist}  \u00b7  `{dur}`"
        if show_progress:
            subline += f"\n\n{make_progress_bar(player.position, track.length)}"

        container = discord.ui.Container(accent_color=THEME_COLOR)

        thumb_url = track.artwork if (track.artwork and track.artwork.startswith(("http://", "https://"))) else os.environ.get("DEFAULT_ARTWORK_URL", "").strip()
        if has_banner:
            container.add_item(
                discord.ui.MediaGallery(
                    discord.MediaGalleryItem(
                        media="attachment://komi-nowplaying.png",
                        description=f"{title} — {artist}",
                    )
                )
            )
            if show_progress:
                container.add_item(discord.ui.TextDisplay(f"-# {make_progress_bar(player.position, track.length)}"))
        else:
            header_text = discord.ui.TextDisplay(f"-# {state_tag}\n{headline}\n{subline}")
            if thumb_url.startswith(("http://", "https://")):
                container.add_item(
                    discord.ui.Section(header_text, accessory=discord.ui.Thumbnail(thumb_url))
                )
            else:
                container.add_item(header_text)

        if interactive:
            container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
            row = discord.ui.ActionRow()

            btn_play = discord.ui.Button(
                label="\u25b6" if player.paused else "\u23f8",
                style=discord.ButtonStyle.secondary,
            )
            btn_play.callback = self._on_pause_resume

            btn_skip = discord.ui.Button(label="\u23ed", style=discord.ButtonStyle.secondary)
            btn_skip.callback = self._on_skip

            if player.queue.mode == wavelink.QueueMode.loop:
                loop_txt, loop_style = "\u21bb 1", discord.ButtonStyle.primary
            elif player.queue.mode == wavelink.QueueMode.loop_all:
                loop_txt, loop_style = "\u21bb \u221e", discord.ButtonStyle.primary
            else:
                loop_txt, loop_style = "\u21bb", discord.ButtonStyle.secondary

            btn_loop = discord.ui.Button(label=loop_txt, style=loop_style)
            btn_loop.callback = self._on_loop

            btn_shuffle = discord.ui.Button(label="\u21c4", style=discord.ButtonStyle.secondary)
            btn_shuffle.callback = self._on_shuffle

            btn_stop = discord.ui.Button(label="\u23f9", style=discord.ButtonStyle.secondary)
            btn_stop.callback = self._on_stop

            for b in (btn_play, btn_skip, btn_loop, btn_shuffle, btn_stop):
                row.add_item(b)
            container.add_item(row)

        meta = [f"[{title}]({track.uri})" if track.uri else title, requester.lower()]
        if dj:
            meta.append(f"dj {dj['name'].lower()}")
        fx = guild_fx.get(guild_id)
        if fx:
            meta.append(fx.lower())
        if guild_id in guild_autoplay:
            meta.append("radio")
        if guild_id in guild_247:
            meta.append("24/7")
        if len(player.queue) > 0:
            meta.append(f"{len(player.queue)} queued")

        container.add_item(discord.ui.TextDisplay(f"-# {('  ' + chr(0x00b7) + '  ').join(meta)}"))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not check_access(interaction.user.id, interaction.guild_id):
            await interaction.response.send_message(view=SubtleReply("private deck."), ephemeral=True)
            return False

        allowed, reason = can_control_playback(interaction.user.id, self.guild_id)
        if not allowed:
            await interaction.response.send_message(view=SubtleReply(reason), ephemeral=True)
            return False
        return True

    async def _on_pause_resume(self, interaction: discord.Interaction):
        player: wavelink.Player | None = interaction.guild.voice_client
        if not player or not player.current:
            return await interaction.response.send_message(view=SubtleReply("silence in the room."), ephemeral=True)
        await interaction.response.defer()
        await player.pause(not player.paused)
        view, banner_file = await build_player_panel_payload(self.guild_id, player.current, player)
        await interaction.edit_original_response(view=view, attachments=[banner_file] if banner_file else [])

    async def _on_skip(self, interaction: discord.Interaction):
        player: wavelink.Player | None = interaction.guild.voice_client
        if player and player.current:
            await interaction.response.defer()
            await player.skip(force=True)
        else:
            await interaction.response.send_message(view=SubtleReply("nothing to skip."), ephemeral=True)

    async def _on_loop(self, interaction: discord.Interaction):
        player: wavelink.Player | None = interaction.guild.voice_client
        if not player or not player.current:
            return await interaction.response.send_message(view=SubtleReply("silence in the room."), ephemeral=True)
        await interaction.response.defer()
        order = [wavelink.QueueMode.normal, wavelink.QueueMode.loop, wavelink.QueueMode.loop_all]
        player.queue.mode = order[(order.index(player.queue.mode) + 1) % len(order)]
        view, banner_file = await build_player_panel_payload(self.guild_id, player.current, player)
        await interaction.edit_original_response(view=view, attachments=[banner_file] if banner_file else [])

    async def _on_shuffle(self, interaction: discord.Interaction):
        player: wavelink.Player | None = interaction.guild.voice_client
        if not player or len(player.queue) < 2:
            return await interaction.response.send_message(view=SubtleReply("need at least 2 tracks queued."), ephemeral=True)
        player.queue.shuffle()
        await interaction.response.send_message(
            view=SubtleReply(f"\u21c4  shuffled **{len(player.queue)}** tracks"),
            ephemeral=True,
        )
        asyncio.create_task(refresh_active_panel(interaction.guild, player))

    async def _on_stop(self, interaction: discord.Interaction):
        gid = interaction.guild.id
        clear_dj(gid)
        close_guild_room(gid)
        guild_fx.pop(gid, None)
        player: wavelink.Player | None = interaction.guild.voice_client
        await interaction.response.defer()
        if player:
            player.queue.clear()
            await player.disconnect()
        await archive_old_panel(interaction.guild)


async def build_player_panel_payload(
    guild_id: int,
    track: wavelink.Playable,
    player: wavelink.Player,
    *,
    show_progress: bool = False,
    interactive: bool = True,
) -> tuple[PlayerPanel, discord.File | None]:
    thumb_url = (
        track.artwork
        if (track.artwork and track.artwork.startswith(("http://", "https://")))
        else os.environ.get("DEFAULT_ARTWORK_URL", "").strip()
    )
    requester = getattr(track.extras, "requester", None) or "komi"
    fx_mode = guild_fx.get(guild_id, "off")
    is_radio = guild_id in guild_autoplay
    is_247 = guild_id in guild_247

    banner_file: discord.File | None = None
    try:
        png_bytes = await render_now_playing_banner(
            get_banner_http(),
            title=track.title or "Unknown Track",
            artist=track.author or "Unknown Artist",
            duration=format_ms(track.length),
            thumbnail_url=thumb_url or None,
            requester=requester,
            fx_mode=fx_mode,
            is_paused=player.paused,
            is_radio=is_radio,
            is_247=is_247,
            queue_count=len(player.queue),
        )
        banner_file = discord.File(io.BytesIO(png_bytes), filename="komi-nowplaying.png")
    except Exception as exc:
        print(f"[Banner Render Error] {exc}")

    view = PlayerPanel(
        guild_id,
        track,
        player,
        show_progress=show_progress,
        interactive=interactive,
        has_banner=banner_file is not None,
    )
    return view, banner_file


async def refresh_active_panel(guild: discord.Guild | None, player: wavelink.Player | None):
    if not guild or not player or not player.current:
        return
    prev = active_player_msg.get(guild.id)
    if not prev:
        return
    ch = guild.get_channel(prev["channel_id"])
    if not ch:
        return
    try:
        msg = await ch.fetch_message(prev["message_id"])
        view, banner_file = await build_player_panel_payload(guild.id, player.current, player)
        await msg.edit(view=view, attachments=[banner_file] if banner_file else [])
    except Exception:
        pass


async def send_reply(ctx: commands.Context, text: str, delete_after: float | None = 8, ephemeral: bool = False):
    kwargs = {"view": SubtleReply(text)}
    if ctx.interaction and ephemeral:
        kwargs["ephemeral"] = True
    elif delete_after is not None:
        kwargs["delete_after"] = delete_after
    await ctx.send(**kwargs)


async def archive_old_panel(guild: discord.Guild):
    prev = active_player_msg.pop(guild.id, None)
    if not prev:
        return
    ch = guild.get_channel(prev["channel_id"])
    if not ch:
        return
    try:
        old_msg = await ch.fetch_message(prev["message_id"])
        await old_msg.edit(view=ArchivedTrackView(prev["title"], prev["artist"], prev["uri"]), attachments=[])
    except Exception:
        pass


# --- AUDIO FILTERS ---

async def apply_fx_preset(player: wavelink.Player, preset: str) -> str | None:
    preset = preset.strip().lower()
    filters: wavelink.Filters = player.filters
    filters.reset()

    if preset in ("off", "clear", "none", "reset"):
        await player.set_filters(filters)
        guild_fx.pop(player.guild.id, None)
        return "off"
    elif preset in ("bass", "bassboost"):
        filters.equalizer.set(bands=[
            {"band": 0, "gain": 0.28},
            {"band": 1, "gain": 0.22},
            {"band": 2, "gain": 0.14},
            {"band": 3, "gain": 0.05},
        ])
        name = "bass boost"
    elif preset == "nightcore":
        filters.timescale.set(speed=1.2, pitch=1.2, rate=1.0)
        name = "nightcore"
    elif preset in ("slowed", "slow", "reverb"):
        filters.timescale.set(speed=0.85, pitch=0.85, rate=1.0)
        filters.equalizer.set(bands=[{"band": 0, "gain": 0.12}, {"band": 1, "gain": 0.08}])
        name = "slowed"
    elif preset == "8d":
        filters.rotation.set(rotation_hz=0.2)
        name = "8d audio"
    elif preset == "vaporwave":
        filters.timescale.set(speed=0.85, pitch=0.8, rate=1.0)
        filters.equalizer.set(bands=[{"band": 0, "gain": 0.15}, {"band": 1, "gain": 0.10}])
        name = "vaporwave"
    elif preset == "karaoke":
        filters.karaoke.set(level=1.0, mono_level=1.0, filter_band=220.0, filter_width=100.0)
        name = "karaoke"
    else:
        return None

    await player.set_filters(filters)
    guild_fx[player.guild.id] = name
    return name


# --- UNIVERSAL SEARCH & MIRROR ENGINE ---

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
                                r"\s*(\||-|\u2014)\s*(Spotify|Apple Music|song and lyrics by).*$",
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


async def fetch_lyrics_lrclib(query: str) -> dict | None:
    try:
        async with aiohttp.ClientSession(headers={"User-Agent": "KomiBot/1.0"}) as session:
            url = f"https://lrclib.net/api/search?q={quote_plus(query)}"
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=6)) as resp:
                if resp.status != 200:
                    return None
                items = await resp.json()
        return next((i for i in items if i.get("plainLyrics")), None)
    except Exception:
        return None


# --- VOICE CONNECTION HELPER ---

async def connect_member_voice(member: discord.Member, guild: discord.Guild) -> tuple[wavelink.Player | None, str]:
    if not member.voice or not member.voice.channel:
        return None, "step into a voice channel first."

    player: wavelink.Player | None = guild.voice_client
    target = member.voice.channel

    if not player:
        try:
            player = await target.connect(cls=wavelink.Player)
            player.autoplay = (
                wavelink.AutoPlayMode.enabled if guild.id in guild_autoplay else wavelink.AutoPlayMode.partial
            )
            player.inactive_timeout = None if guild.id in guild_247 else 180
            return player, ""
        except Exception as e:
            return None, f"voice handshake failed \u00b7 `{e}`"

    if player.channel != target:
        human_listeners = [m for m in player.channel.members if not m.bot]
        if player.playing and human_listeners and not is_owner(member.id):
            return None, f"already spinning in **{player.channel.name}**."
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
async def on_command_error(ctx: commands.Context, error: Exception):
    if isinstance(error, commands.CommandNotFound):
        return
    print(f"[Command Error] {error}")
    try:
        await send_reply(ctx, f"something slipped \u00b7 `{error}`", delete_after=8)
    except Exception:
        pass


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

    await archive_old_panel(guild)
    view, banner_file = await build_player_panel_payload(guild.id, payload.track, player)
    msg = await channel.send(view=view, file=banner_file) if banner_file else await channel.send(view=view)
    active_player_msg[guild.id] = {
        "channel_id": channel.id,
        "message_id": msg.id,
        "title": payload.track.title or "Unknown Track",
        "artist": payload.track.author or "Unknown Artist",
        "uri": payload.track.uri,
    }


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
            req = getattr(payload.track.extras, "requester", None) or "komi"
            t.extras = {"requester": req, "fallback_tried": True}
            await player.play(t)
            return
    if not player.queue.is_empty:
        await player.skip(force=True)


@bot.event
async def on_wavelink_inactive_player(player: wavelink.Player):
    if player.guild and player.guild.id in guild_247:
        return
    if player.guild:
        clear_dj(player.guild.id)
        close_guild_room(player.guild.id)
        guild_fx.pop(player.guild.id, None)
        await archive_old_panel(player.guild)
    await player.disconnect()


@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    if member.bot:
        return
    gid = member.guild.id

    # VIP joins VC -> auto-takeover if a room is open
    if is_owner(member.id) and after.channel and before.channel != after.channel:
        player: wavelink.Player | None = member.guild.voice_client
        if player and player.channel == after.channel:
            trigger_vip_takeover(gid, member.display_name)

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
                player.autoplay = (
                    wavelink.AutoPlayMode.enabled if after.guild.id in guild_autoplay else wavelink.AutoPlayMode.partial
                )
                player.inactive_timeout = None if after.guild.id in guild_247 else 180
            elif player.channel != vc_channel:
                await player.move_to(vc_channel)

            results = await search_tracks(full_query)
            if not results:
                return
            track = results.tracks[0] if isinstance(results, wavelink.Playlist) else results[0]
            track.extras = {"requester": f"{after.display_name} \u00b7 metrolist"}

            if session.get("mode") == "queue" and (player.playing or player.paused):
                if not is_owner(after.id):
                    user_queued = sum(
                        1 for t in player.queue
                        if (getattr(t.extras, "requester", "") or "").startswith(after.display_name)
                    )
                    if user_queued >= GUEST_QUEUE_CAP:
                        return
                if len(player.queue) < MAX_QUEUE_SIZE:
                    await player.queue.put_wait(track)
            else:
                await player.play(track)


# --- CORE PLAYBACK COMMANDS ---

@bot.hybrid_command(name="play", aliases=["p"], description="Play or queue a song name or link")
async def play(ctx: commands.Context, *, query: str):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return await send_reply(ctx, "private deck.", ephemeral=True)

    if ctx.interaction:
        await ctx.defer(ephemeral=True)

    player, err = await connect_member_voice(ctx.author, ctx.guild)
    if not player:
        return await send_reply(ctx, err, ephemeral=True)

    guild_text_channels[ctx.guild.id] = ctx.channel.id

    async with ctx.typing():
        results = await search_tracks(query)

    if not results:
        return await send_reply(ctx, f"couldn't find `{query}`.", delete_after=8, ephemeral=True)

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
        return await send_reply(ctx, f"\u25c8  queued **{added}** tracks from **{results.name}**", delete_after=10)

    track = results[0]
    track.extras = {"requester": ctx.author.display_name}

    if not player.playing and not player.paused:
        await player.play(track)
        if ctx.interaction:
            await send_reply(ctx, f"\u25c8  spinning **{track.title}**", ephemeral=True)
    else:
        if len(player.queue) >= MAX_QUEUE_SIZE:
            return await send_reply(ctx, f"queue capped at {MAX_QUEUE_SIZE}.", ephemeral=True)
        await player.queue.put_wait(track)
        pos = len(player.queue)
        await send_reply(ctx, f"\u25c8  queued **#{pos}**  \u00b7  **{track.title}** \u2014 {track.author}", delete_after=10)


@bot.hybrid_command(name="np", aliases=["nowplaying"], description="Show the current track with a live progress bar")
async def now_playing_cmd(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    player: wavelink.Player | None = ctx.guild.voice_client
    if not player or not player.current:
        return await send_reply(ctx, "silence in the room.", delete_after=6)
    view, banner_file = await build_player_panel_payload(
        ctx.guild.id, player.current, player, show_progress=True, interactive=False
    )
    await ctx.send(view=view, file=banner_file) if banner_file else await ctx.send(view=view)


@bot.hybrid_command(name="skip", aliases=["s"], description="Skip current track")
async def skip(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await send_reply(ctx, reason, ephemeral=True)

    player: wavelink.Player | None = ctx.guild.voice_client
    if player and player.current:
        await player.skip(force=True)
        await send_reply(ctx, "\u23ed  moved on", delete_after=5)
    else:
        await send_reply(ctx, "silence in the room.", delete_after=5)


@bot.hybrid_command(name="pause", description="Pause playback")
async def pause(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await send_reply(ctx, reason, ephemeral=True)

    player: wavelink.Player | None = ctx.guild.voice_client
    if player and player.playing and not player.paused:
        await player.pause(True)
        await refresh_active_panel(ctx.guild, player)
        await send_reply(ctx, "\u25c7  paused", delete_after=5)
    else:
        await send_reply(ctx, "silence in the room.", delete_after=5)


@bot.hybrid_command(name="resume", description="Resume playback")
async def resume(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await send_reply(ctx, reason, ephemeral=True)

    player: wavelink.Player | None = ctx.guild.voice_client
    if player and player.paused:
        await player.pause(False)
        await refresh_active_panel(ctx.guild, player)
        await send_reply(ctx, "\u25c8  resumed", delete_after=5)
    else:
        await send_reply(ctx, "already rolling.", delete_after=5)


@bot.hybrid_command(name="replay", description="Restart the current track from 0:00")
async def replay(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await send_reply(ctx, reason, ephemeral=True)

    player: wavelink.Player | None = ctx.guild.voice_client
    if player and player.current:
        await player.seek(0)
        await send_reply(ctx, "\u21bb  back to `0:00`", delete_after=5)
    else:
        await send_reply(ctx, "silence in the room.", delete_after=5)


@bot.hybrid_command(name="seek", description="Jump to a timestamp (e.g. 1:30 or 90)")
async def seek(ctx: commands.Context, timestamp: str):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await send_reply(ctx, reason, ephemeral=True)

    player: wavelink.Player | None = ctx.guild.voice_client
    if not player or not player.current:
        return await send_reply(ctx, "silence in the room.", delete_after=5)

    ms = parse_timestamp(timestamp)
    if ms is None or ms > player.current.length:
        return await send_reply(ctx, "use `1:30` or seconds.", delete_after=6)
    await player.seek(ms)
    await send_reply(ctx, f"\u25c8  jumped to `{format_ms(ms)}`", delete_after=5)


@bot.hybrid_command(name="volume", aliases=["vol", "v"], description="Set playback volume (0 to 150)")
async def volume(ctx: commands.Context, level: int):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await send_reply(ctx, reason, ephemeral=True)

    player: wavelink.Player | None = ctx.guild.voice_client
    if not player:
        return await send_reply(ctx, "not in voice.", delete_after=5)

    clamped = max(0, min(150, level))
    await player.set_volume(clamped)
    await send_reply(ctx, f"\u25c8  volume **{clamped}%**", delete_after=5)


@bot.hybrid_command(name="loop", aliases=["l"], description="Set loop mode: off, track, or queue (or omit to cycle)")
async def loop_cmd(ctx: commands.Context, mode: str | None = None):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await send_reply(ctx, reason, ephemeral=True)

    player: wavelink.Player | None = ctx.guild.voice_client
    if not player:
        return await send_reply(ctx, "not in voice.", delete_after=5)

    if mode is None:
        order = [wavelink.QueueMode.normal, wavelink.QueueMode.loop, wavelink.QueueMode.loop_all]
        nxt = order[(order.index(player.queue.mode) + 1) % len(order)]
    else:
        mapping = {
            "off": wavelink.QueueMode.normal,
            "normal": wavelink.QueueMode.normal,
            "track": wavelink.QueueMode.loop,
            "song": wavelink.QueueMode.loop,
            "queue": wavelink.QueueMode.loop_all,
            "all": wavelink.QueueMode.loop_all,
        }
        nxt = mapping.get(mode.strip().lower())
        if nxt is None:
            return await send_reply(ctx, "pick `off`, `track`, or `queue`.", delete_after=6)

    player.queue.mode = nxt
    lbl = loop_label(nxt)
    await refresh_active_panel(ctx.guild, player)
    await send_reply(ctx, f"\u21bb  loop **{lbl}**" if lbl == "off" else f"\u21bb  looping **{lbl}**", delete_after=6)


# --- STUDIO AUDIO FX, RADIO & 24/7 ---

@bot.hybrid_command(name="fx", aliases=["filter"], description="Apply audio FX: slowed, nightcore, bass, 8d, vaporwave, karaoke, off")
async def fx_cmd(ctx: commands.Context, preset: str):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await send_reply(ctx, reason, ephemeral=True)

    player: wavelink.Player | None = ctx.guild.voice_client
    if not player:
        return await send_reply(ctx, "not in voice.", delete_after=5)

    applied = await apply_fx_preset(player, preset)
    if applied is None:
        return await send_reply(ctx, "presets: `slowed` `nightcore` `bass` `8d` `vaporwave` `karaoke` `off`", delete_after=8)
    await refresh_active_panel(ctx.guild, player)
    msg = "\u2726  filters **cleared**" if applied == "off" else f"\u2726  filter **{applied}** active"
    await send_reply(ctx, msg, delete_after=6)


@bot.hybrid_command(name="autoplay", aliases=["radio"], description="Toggle infinite radio autoplay when the queue ends")
async def autoplay_cmd(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await send_reply(ctx, reason, ephemeral=True)

    gid = ctx.guild.id
    enabled = gid not in guild_autoplay
    guild_autoplay.add(gid) if enabled else guild_autoplay.discard(gid)

    player: wavelink.Player | None = ctx.guild.voice_client
    if player:
        player.autoplay = wavelink.AutoPlayMode.enabled if enabled else wavelink.AutoPlayMode.partial
        await refresh_active_panel(ctx.guild, player)

    await send_reply(ctx, "\u2726  **radio** engaged" if enabled else "\u2726  **radio** off", delete_after=6)


@bot.hybrid_command(name="247", description="Toggle 24/7 mode (stay in voice channel indefinitely)")
async def stay_247(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await send_reply(ctx, reason, ephemeral=True)

    gid = ctx.guild.id
    enabled = gid not in guild_247
    guild_247.add(gid) if enabled else guild_247.discard(gid)

    player: wavelink.Player | None = ctx.guild.voice_client
    if player:
        player.inactive_timeout = None if enabled else 180
        await refresh_active_panel(ctx.guild, player)

    await send_reply(ctx, "\u221e  **24/7** locked in" if enabled else "\u221e  **24/7** released", delete_after=6)


# --- QUEUE MANAGEMENT & LYRICS ---

@bot.hybrid_command(name="queue", aliases=["q", "list", "playlist"], description="Show upcoming tracks")
async def show_queue(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    player: wavelink.Player | None = ctx.guild.voice_client
    if not player or (not player.current and player.queue.is_empty):
        return await send_reply(ctx, "nothing lined up.", delete_after=8)

    lines = []
    if player.current:
        lines.append(f"**{player.current.title}**  \u00b7  `{format_ms(player.current.length)}`")
    upcoming = list(player.queue)
    if upcoming:
        lines.append("")
    for i, t in enumerate(upcoming[:12], start=1):
        lines.append(f"`{i:02d}`  {t.title}  \u00b7  *{t.author}*")
    if len(upcoming) > 12:
        lines.append(f"-# +{len(upcoming) - 12} more")

    footer = f"{len(upcoming)} upcoming  \u00b7  loop {loop_label(player.queue.mode)}"
    await ctx.send(view=AccentPanel("\u25c8  UP NEXT", "\n".join(lines), footer=footer))


@bot.hybrid_command(name="shuffle", description="Shuffle the upcoming queue")
async def shuffle_cmd(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await send_reply(ctx, reason, ephemeral=True)

    player: wavelink.Player | None = ctx.guild.voice_client
    if not player or len(player.queue) < 2:
        return await send_reply(ctx, "need at least 2 tracks queued.", delete_after=6)
    player.queue.shuffle()
    await refresh_active_panel(ctx.guild, player)
    await send_reply(ctx, f"\u21c4  shuffled **{len(player.queue)}** tracks", delete_after=5)


@bot.hybrid_command(name="remove", aliases=["rm"], description="Remove a track from the queue by position number")
async def remove_cmd(ctx: commands.Context, position: int):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await send_reply(ctx, reason, ephemeral=True)

    player: wavelink.Player | None = ctx.guild.voice_client
    if not player or position < 1 or position > len(player.queue):
        return await send_reply(ctx, "that slot doesn't exist.", delete_after=6)

    track = player.queue[position - 1]
    del player.queue[position - 1]
    await refresh_active_panel(ctx.guild, player)
    await send_reply(ctx, f"\u25c8  dropped **{track.title}**", delete_after=6)


@bot.hybrid_command(name="clear", description="Clear all upcoming tracks without stopping the current song")
async def clear_cmd(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await send_reply(ctx, reason, ephemeral=True)

    player: wavelink.Player | None = ctx.guild.voice_client
    if not player or player.queue.is_empty:
        return await send_reply(ctx, "already empty.", delete_after=5)
    player.queue.clear()
    await refresh_active_panel(ctx.guild, player)
    await send_reply(ctx, "\u25c8  queue wiped", delete_after=5)


@bot.hybrid_command(name="lyrics", aliases=["ly"], description="Fetch lyrics for the current track or a song name")
async def lyrics_cmd(ctx: commands.Context, *, query: str | None = None):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return

    if not query:
        player: wavelink.Player | None = ctx.guild.voice_client
        if not player or not player.current:
            return await send_reply(ctx, "name a song or play one first.", delete_after=6)
        clean_title = re.sub(r"\(.*?\)|\[.*?\]", "", player.current.title).strip()
        query = f"{clean_title} {player.current.author}".strip()

    async with ctx.typing():
        match = await fetch_lyrics_lrclib(query)

    if not match:
        return await send_reply(ctx, f"no lyrics found for `{query}`.", delete_after=6)

    text = match["plainLyrics"].strip()
    if len(text) > 3600:
        text = text[:3600] + "\n..."

    header = f"\u25c8  LYRICS  \u00b7  {match.get('trackName', query).upper()} \u2014 {match.get('artistName', '').upper()}"
    await ctx.send(view=AccentPanel(header, text))


@bot.hybrid_command(name="stop", aliases=["dc", "leave"], description="Stop music and disconnect")
async def stop(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    allowed, reason = can_control_playback(ctx.author.id, ctx.guild.id)
    if not allowed:
        return await send_reply(ctx, reason, ephemeral=True)

    clear_dj(ctx.guild.id)
    close_guild_room(ctx.guild.id)
    guild_fx.pop(ctx.guild.id, None)
    player: wavelink.Player | None = ctx.guild.voice_client
    if player:
        player.queue.clear()
        await player.disconnect()
    await archive_old_panel(ctx.guild)
    await send_reply(ctx, "â\u2013   session closed", delete_after=5)


# --- UNIFIED ROOM, DJ, METROLIST SYNC, NODES & HELP ---

@bot.hybrid_command(name="nodes", aliases=["node"], description="Check Lavalink audio node status")
async def nodes_status(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    lines = []
    for ident, node in wavelink.Pool.nodes.items():
        if node.status == wavelink.NodeStatus.CONNECTED:
            lines.append(f"\u25c8  **{ident}**  \u00b7  `online ({len(node.players)} active)`")
        else:
            lines.append(f"\u25c7  {ident}  \u00b7  `offline`")
    await ctx.send(view=AccentPanel("\u25c8  AUDIO NODES", "\n".join(lines) or "no nodes configured."))


@bot.hybrid_command(name="dj", description="Toggle DJ lock for this voice session")
async def dj_command(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    if not ctx.author.voice:
        return await send_reply(ctx, "step into a voice channel first.", ephemeral=True)

    gid = ctx.guild.id
    current_dj = dj_locks.get(gid)
    if current_dj:
        if current_dj["user_id"] == ctx.author.id or is_owner(ctx.author.id):
            clear_dj(gid)
            return await send_reply(ctx, "\u25c7  deck unlocked", delete_after=6)
        return await send_reply(ctx, f"\u25c8  **{current_dj['name']}** holds the deck.", ephemeral=True)

    set_dj(gid, ctx.author.id, ctx.author.display_name, "Manual DJ")
    await send_reply(ctx, f"\u25c8  **{ctx.author.display_name}** took the deck", delete_after=8)


@bot.hybrid_command(name="room", aliases=["remote"], description="Open a unified room code for Metrolist & Komi Remote")
async def room_cmd(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    if not ctx.author.voice:
        return await send_reply(ctx, "step into a voice channel first.", ephemeral=True)

    gid = ctx.guild.id
    existing = guild_room_code.get(gid)
    if existing and existing in active_rooms:
        code = existing
    else:
        code = "".join(random.choices(string.ascii_uppercase + string.digits, k=4))
        guild_room_code[gid] = code
        active_rooms[code] = {
            "guild_id": gid,
            "vc_id": ctx.author.voice.channel.id,
            "tc_id": ctx.channel.id,
            "host_token": None,
            "host_name": None,
            "vip_active": False,
            "created": time.monotonic(),
        }

    await ctx.send(
        view=AccentPanel(
            "\u25c8  SESSION ROOM",
            f"Room code  **`{code}`**\nUse `K!connect {code}` for Metrolist or enter **`{code}`** in Komi Remote.",
            footer="first in holds the deck  \u00b7  vips override automatically",
        )
    )


@bot.hybrid_command(name="connect", description="Bind Metrolist live sync using the room code")
async def connect(ctx: commands.Context, code: str):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return

    code = code.strip().upper()
    room_data = active_rooms.get(code)
    if not room_data or room_data["guild_id"] != ctx.guild.id:
        return await send_reply(ctx, "room code invalid or closed.", ephemeral=True)

    gid = ctx.guild.id
    if is_owner(ctx.author.id):
        trigger_vip_takeover(gid, ctx.author.display_name)
        set_dj(gid, ctx.author.id, ctx.author.display_name, "Metrolist")
        mode = "takeover"
    else:
        current_dj = dj_locks.get(gid)
        if room_data["vip_active"] or room_data["host_token"] or (current_dj and current_dj["user_id"] != ctx.author.id):
            mode = "queue"
        else:
            set_dj(gid, ctx.author.id, ctx.author.display_name, "Metrolist")
            room_data["host_name"] = ctx.author.display_name
            mode = "takeover"

    sync_sessions[gid] = {
        "user_id": ctx.author.id,
        "vc_id": room_data["vc_id"],
        "tc_id": room_data["tc_id"],
        "last_track": None,
        "last_ts": 0.0,
        "mode": mode,
    }
    await ctx.send(
        view=AccentPanel(
            "\u25c8  METROLIST LINKED",
            f"Bound to **{ctx.author.display_name}** (`{mode}` mode).",
            footer="K!syncmode queue to append  \u00b7  K!disconnect to unlink",
        )
    )


@bot.hybrid_command(name="syncmode", description="Switch Metrolist sync between 'takeover' and 'queue'")
async def syncmode(ctx: commands.Context, mode: str):
    session = sync_sessions.get(ctx.guild.id)
    if not session or (session["user_id"] != ctx.author.id and not is_owner(ctx.author.id)):
        return await send_reply(ctx, "only the sync host can switch modes.", ephemeral=True)
    mode = mode.strip().lower()
    if mode not in ("takeover", "queue"):
        return await send_reply(ctx, "pick `takeover` or `queue`.", ephemeral=True)
    if mode == "takeover" and not is_owner(ctx.author.id):
        code = guild_room_code.get(ctx.guild.id)
        if code and active_rooms.get(code, {}).get("vip_active"):
            return await send_reply(ctx, "vip holds the deck \u2014 staying in `queue` mode.", ephemeral=True)
    session["mode"] = mode
    await send_reply(ctx, f"\u25c8  sync mode **{mode}**", delete_after=6)


@bot.hybrid_command(name="disconnect", description="Disable Metrolist live sync")
async def disconnect_sync(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    session = sync_sessions.get(ctx.guild.id)
    if session and session["user_id"] != ctx.author.id and not is_owner(ctx.author.id):
        return await send_reply(ctx, "only the sync host can unlink.", ephemeral=True)
    clear_dj(ctx.guild.id)
    await send_reply(ctx, "\u25c7  metrolist unlinked", delete_after=6)


@bot.hybrid_command(name="help", aliases=["h"], description="Show Komi's command list")
async def help_cmd(ctx: commands.Context):
    if not check_access(ctx.author.id, ctx.guild.id if ctx.guild else None):
        return
    body = (
        "`play`     `K!play` \u00b7 `K!np` \u00b7 `K!seek` \u00b7 `K!replay` \u00b7 `K!vol` \u00b7 `K!loop`\n"
        "`deck`     `K!pause` \u00b7 `K!resume` \u00b7 `K!skip` \u00b7 `K!stop`\n"
        "`queue`    `K!q` (`K!list`) \u00b7 `K!shuffle` \u00b7 `K!rm` \u00b7 `K!clear` \u00b7 `K!lyrics`\n"
        "`vibe`     `K!fx` \u00b7 `K!radio` \u00b7 `K!247`\n"
        "`room`     `K!room` \u00b7 `K!connect` \u00b7 `K!syncmode` \u00b7 `K!disconnect` \u00b7 `K!dj` \u00b7 `K!nodes`"
    )
    await ctx.send(view=AccentPanel("\u25c8  KOMI  \u00b7  COMMANDS", body, footer="prefix K! or /slash"))


# --- HTTP HEALTH + UNIFIED TAURI REMOTE API ---

def resolve_session(request: web.Request) -> tuple[str | None, dict | None]:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None, None
    tok = auth[7:].strip()
    if tok in remote_sessions:
        return tok, remote_sessions[tok]
    if tok in VIP_KEYS:
        gid = _pick_active_guild()
        if gid:
            return tok, {"guild_id": gid, "name": VIP_KEYS[tok], "role": "vip", "code": None, "is_vip": True}
    return None, None


def _pick_active_guild(preferred: int = 0) -> int:
    if preferred and bot.get_guild(preferred):
        return preferred
    for g in bot.guilds:
        if g.voice_client:
            return g.id
    if ALLOWED_GUILDS:
        return next(iter(ALLOWED_GUILDS))
    return bot.guilds[0].id if bot.guilds else 0


async def handle_health(request: web.Request):
    return web.Response(status=200, text=None if request.method == "HEAD" else "komi-bot alive")


async def handle_remote_join(request: web.Request):
    data = await request.json()
    key = str(data.get("key", "")).strip()
    code = str(data.get("code", "")).strip().upper()
    name = str(data.get("name", "Guest")).strip()[:24] or "Guest"

    # 1. VIP Login (Auto-connect + VIP Takeover)
    if key and key in VIP_KEYS:
        vip_name = VIP_KEYS[key]
        gid = _pick_active_guild(int(data.get("guild_id", 0) or 0))
        if not gid:
            return web.json_response({"error": "No active server found"}, status=404)
        tok = secrets.token_urlsafe(24)
        remote_sessions[tok] = {"guild_id": gid, "name": vip_name, "role": "vip", "code": None, "is_vip": True}
        trigger_vip_takeover(gid, vip_name)
        return web.json_response({"token": tok, "role": "vip", "name": vip_name, "guild_id": gid})

    # 2. Room Code Login (1st user = Temp Host, others = Guest)
    if code and code in active_rooms:
        room = active_rooms[code]
        gid = room["guild_id"]
        tok = secrets.token_urlsafe(24)
        dj = dj_locks.get(gid)
        if not room["vip_active"] and room["host_token"] is None and dj is None:
            role = "host"
            room["host_token"] = tok
            room["host_name"] = name
            set_dj(gid, 0, name, "Komi Remote")
        else:
            role = "guest"
        remote_sessions[tok] = {"guild_id": gid, "name": name, "role": role, "code": code, "is_vip": False}
        return web.json_response({"token": tok, "role": role, "name": name, "guild_id": gid})

    return web.json_response({"error": "Invalid room code or VIP key"}, status=401)


async def handle_remote_status(request: web.Request):
    tok, sess = resolve_session(request)
    if not sess:
        return web.json_response({"error": "Unauthorized"}, status=401)

    gid = sess["guild_id"]
    if sess["is_vip"]:
        gid = _pick_active_guild(gid)
        sess["guild_id"] = gid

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
            "volume": player.volume,
            "requested_by": getattr(t.extras, "requester", None) or "komi",
        }
    if player:
        for idx, t in enumerate(player.queue):
            req_tok = getattr(t.extras, "requester_token", None)
            q_data.append({
                "index": idx,
                "title": t.title,
                "artist": t.author,
                "duration_ms": t.length,
                "requested_by": getattr(t.extras, "requester", None) or "komi",
                "is_mine": bool(req_tok and req_tok == tok),
            })

    code = guild_room_code.get(gid)
    host_name = None
    if code and code in active_rooms:
        host_name = active_rooms[code].get("host_name")
    elif gid in dj_locks:
        host_name = dj_locks[gid]["name"]

    return web.json_response({
        "guild_id": gid,
        "guild_name": guild.name if guild else "",
        "role": sess["role"],
        "user_name": sess["name"],
        "room_code": code,
        "host_name": host_name,
        "connected": player is not None,
        "now_playing": np_data,
        "queue": q_data,
        "loop": loop_label(player.queue.mode) if player else "off",
        "fx": guild_fx.get(gid, "off"),
        "autoplay": gid in guild_autoplay,
        "stay_247": gid in guild_247,
    })


async def handle_remote_control(request: web.Request):
    tok, sess = resolve_session(request)
    if not sess:
        return web.json_response({"error": "Unauthorized"}, status=401)

    data = await request.json()
    action = str(data.get("action", "")).strip().lower()
    gid = sess["guild_id"]
    role = sess["role"]

    guild = bot.get_guild(gid)
    player: wavelink.Player | None = guild.voice_client if guild else None
    if not player:
        return web.json_response({"error": "Komi is not in a voice channel"}, status=400)

    # Guest-allowed actions: play (with 5-track cap) & remove_own (Self-Undo)
    if action == "play" and data.get("query"):
        if role == "guest":
            mine = sum(1 for t in player.queue if getattr(t.extras, "requester_token", None) == tok)
            if mine >= GUEST_QUEUE_CAP:
                return web.json_response({"error": f"Guest queue limit ({GUEST_QUEUE_CAP}) reached"}, status=403)
        results = await search_tracks(str(data["query"]))
        if not results:
            return web.json_response({"error": "Track not found"}, status=404)
        track = results.tracks[0] if isinstance(results, wavelink.Playlist) else results[0]
        track.extras = {"requester": sess["name"], "requester_token": tok}
        if not player.playing and not player.paused:
            await player.play(track)
        else:
            await player.queue.put_wait(track)
            asyncio.create_task(refresh_active_panel(guild, player))
        return web.json_response({"ok": True, "action": "play", "title": track.title})

    if action == "remove_own" and "index" in data:
        idx = int(data["index"])
        if 0 <= idx < len(player.queue):
            t = player.queue[idx]
            if role in ("vip", "host") or getattr(t.extras, "requester_token", None) == tok:
                del player.queue[idx]
                asyncio.create_task(refresh_active_panel(guild, player))
                return web.json_response({"ok": True, "action": "remove_own"})
        return web.json_response({"error": "Cannot remove that track"}, status=403)

    # Host & VIP only actions
    if role not in ("vip", "host"):
        return web.json_response({"error": "Host or VIP required"}, status=403)

    if action == "pause" and not player.paused:
        await player.pause(True)
        asyncio.create_task(refresh_active_panel(guild, player))
    elif action == "resume" and player.paused:
        await player.pause(False)
        asyncio.create_task(refresh_active_panel(guild, player))
    elif action == "skip":
        if player.current:
            await player.skip(force=True)
    elif action in ("jump", "skip_to") and "index" in data:
        idx = int(data["index"])
        q_items = list(player.queue)
        if not (0 <= idx < len(q_items)):
            return web.json_response({"error": "Queue index out of range"}, status=400)
        chosen = q_items[idx]
        player.queue.clear()
        for i, t in enumerate(q_items):
            if i != idx:
                await player.queue.put_wait(t)
        if player.current:
            await player.play(chosen, populate=False)
        else:
            await player.play(chosen)
        return web.json_response({"ok": True, "action": "skip_to", "index": idx, "title": chosen.title})
    elif action == "shuffle" and len(player.queue) >= 2:
        player.queue.shuffle()
        asyncio.create_task(refresh_active_panel(guild, player))
    elif action == "clear":
        player.queue.clear()
        asyncio.create_task(refresh_active_panel(guild, player))
    elif action == "volume" and "value" in data:
        await player.set_volume(max(0, min(150, int(data["value"]))))
    elif action == "seek" and "ms" in data and player.current:
        await player.seek(int(data["ms"]))
    elif action == "fx" and "preset" in data:
        await apply_fx_preset(player, str(data["preset"]))
        asyncio.create_task(refresh_active_panel(guild, player))
    elif action == "loop":
        order = [wavelink.QueueMode.normal, wavelink.QueueMode.loop, wavelink.QueueMode.loop_all]
        player.queue.mode = order[(order.index(player.queue.mode) + 1) % len(order)]
        asyncio.create_task(refresh_active_panel(guild, player))
    elif action in ("autoplay", "radio"):
        enabled = gid not in guild_autoplay
        guild_autoplay.add(gid) if enabled else guild_autoplay.discard(gid)
        player.autoplay = wavelink.AutoPlayMode.enabled if enabled else wavelink.AutoPlayMode.partial
        asyncio.create_task(refresh_active_panel(guild, player))
    elif action == "247":
        enabled = gid not in guild_247
        guild_247.add(gid) if enabled else guild_247.discard(gid)
        player.inactive_timeout = None if enabled else 180
        asyncio.create_task(refresh_active_panel(guild, player))
    elif action == "stop":
        clear_dj(gid)
        close_guild_room(gid)
        guild_fx.pop(gid, None)
        player.queue.clear()
        await player.disconnect()
        await archive_old_panel(guild)

    return web.json_response({"ok": True, "action": action})


async def handle_remote_history(request: web.Request):
    _, sess = resolve_session(request)
    if not sess:
        return web.json_response({"error": "Unauthorized"}, status=401)
    items = sorted(
        played_ledger.values(),
        key=lambda x: (int(x.get("plays", 1)), int(x.get("last_played", 0))),
        reverse=True,
    )[:80]
    return web.json_response({"tracks": items})


async def handle_remote_lyrics(request: web.Request):
    _, sess = resolve_session(request)
    if not sess:
        return web.json_response({"error": "Unauthorized"}, status=401)
    guild = bot.get_guild(sess["guild_id"])
    player: wavelink.Player | None = guild.voice_client if guild else None
    if not player or not player.current:
        return web.json_response({"error": "Nothing playing"}, status=404)
    clean_title = re.sub(r"\(.*?\)|\[.*?\]", "", player.current.title).strip()
    match = await fetch_lyrics_lrclib(f"{clean_title} {player.current.author}".strip())
    if not match:
        return web.json_response({"error": "No lyrics found"}, status=404)
    return web.json_response({
        "title": match.get("trackName", player.current.title),
        "artist": match.get("artistName", player.current.author),
        "lyrics": match["plainLyrics"].strip(),
    })


@web.middleware
async def cors_middleware(request: web.Request, handler):
    if request.method == "OPTIONS":
        resp = web.Response(status=204)
    else:
        resp = await handler(request)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, HEAD, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
    return resp


async def start_web_server():
    app = web.Application(middlewares=[cors_middleware])
    for route in ("/", "/health"):
        app.router.add_route("GET", route, handle_health)
        app.router.add_route("HEAD", route, handle_health)
    app.router.add_post("/api/join", handle_remote_join)
    app.router.add_get("/api/status", handle_remote_status)
    app.router.add_post("/api/control", handle_remote_control)
    app.router.add_get("/api/lyrics", handle_remote_lyrics)
    app.router.add_get("/api/history", handle_remote_history)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()



@bot.command(name="join")
async def join(ctx):
    if not ctx.author.voice or not ctx.author.voice.channel:
        return await ctx.send("\u25c8  join a voice channel first")
    channel = ctx.author.voice.channel
    vc = ctx.voice_client
    if vc:
        if getattr(vc, "channel", None) and vc.channel.id == channel.id:
            return await ctx.send(f"\u25c8  already in **{channel.name}**")
        await vc.move_to(channel)
        return await ctx.send(f"\u25c8  moved to **{channel.name}**")
    vc = await channel.connect(cls=wavelink.Player, self_deaf=True)
    if hasattr(vc, "home"):
        vc.home = ctx.channel
    await ctx.send(f"\u25c8  joined **{channel.name}**")

bot.run(TOKEN)

