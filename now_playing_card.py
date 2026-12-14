import asyncio
import colorsys
import hashlib
import io
import math
import os
from collections import OrderedDict
from typing import Optional

import aiohttp
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

BANNER_W = 900
BANNER_H = 300
DEFAULT_ACCENT = (124, 58, 237)  # #7c3aed
MAX_CACHE_ENTRIES = 15

_PNG_CACHE: OrderedDict[str, bytes] = OrderedDict()
_COVER_CACHE: OrderedDict[str, bytes] = OrderedDict()

_BOLD_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
)

_REG_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
)


def _load_font(candidates: tuple[str, ...], size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _sample_accent(cover: Optional[Image.Image]) -> tuple[int, int, int]:
    if cover is None:
        return DEFAULT_ACCENT
    try:
        small = cover.convert("RGB").resize((24, 24), Image.Resampling.BILINEAR)
        best_score = -1.0
        best_rgb = DEFAULT_ACCENT
        for r, g, b in small.getdata():
            h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
            if v < 0.22 or v > 0.96 or s < 0.18:
                continue
            score = s * (1.0 - abs(v - 0.65))
            if score > best_score:
                best_score = score
                best_rgb = (r, g, b)
        # Boost slightly so dark/muted covers still cast an atmospheric Heatwave glow
        h, s, v = colorsys.rgb_to_hsv(best_rgb[0] / 255.0, best_rgb[1] / 255.0, best_rgb[2] / 255.0)
        s = max(s, 0.55)
        v = max(v, 0.68)
        rr, gg, bb = colorsys.hsv_to_rgb(h, s, min(0.95, v))
        return (int(rr * 255), int(gg * 255), int(bb * 255))
    except Exception:
        return DEFAULT_ACCENT


def _shift_hue(rgb: tuple[int, int, int], shift: float) -> tuple[int, int, int]:
    h, s, v = colorsys.rgb_to_hsv(rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0)
    rr, gg, bb = colorsys.hsv_to_rgb((h + shift) % 1.0, min(1.0, s * 0.9), min(0.92, max(0.55, v)))
    return (int(rr * 255), int(gg * 255), int(bb * 255))


def _truncate(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_w: int) -> str:
    clean = " ".join(text.split())
    if not clean:
        return ""
    if draw.textlength(clean, font=font) <= max_w:
        return clean
    lo, hi = 0, len(clean)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if draw.textlength(clean[:mid].rstrip() + "…", font=font) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return clean[:lo].rstrip() + "…"


def _rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    # Supersample mask 2x for crisp anti-aliased rounded corners
    w, h = size
    mask = Image.new("L", (w * 2, h * 2), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle((0, 0, w * 2 - 1, h * 2 - 1), radius=radius * 2, fill=255)
    return mask.resize(size, Image.Resampling.LANCZOS)


def _format_fx_label(fx_mode: str) -> str:
    clean = (fx_mode or "off").strip().lower()
    mapping = {
        "off": "Clean",
        "none": "Clean",
        "clear": "Clean",
        "slowed": "Slowed",
        "nightcore": "Nightcore",
        "bass": "Bass Boost",
        "bass boost": "Bass Boost",
        "8d": "8D Audio",
        "8d audio": "8D Audio",
        "vaporwave": "Vaporwave",
        "karaoke": "Karaoke",
    }
    return mapping.get(clean, clean.title())


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font: ImageFont.ImageFont,
    fill: tuple[int, int, int, int],
    border: tuple[int, int, int, int],
    text_color: tuple[int, int, int, int],
    pad_x: int = 12,
    height: int = 28,
) -> int:
    tw = int(math.ceil(draw.textlength(text, font=font)))
    w = tw + pad_x * 2
    draw.rounded_rectangle((x, y, x + w, y + height), radius=height // 2, fill=fill, outline=border, width=1)
    bbox = draw.textbbox((0, 0), text, font=font)
    th = bbox[3] - bbox[1]
    ty = y + (height - th) // 2 - bbox[1]
    draw.text((x + pad_x, ty), text, font=font, fill=text_color)
    return x + w + 8


def _render_sync(
    *,
    title: str,
    artist: str,
    duration: str,
    cover_bytes: Optional[bytes],
    requester: str,
    fx_mode: str,
    is_paused: bool,
    is_radio: bool,
    is_247: bool,
    queue_count: int,
) -> bytes:
    cover_img: Optional[Image.Image] = None
    if cover_bytes:
        try:
            cover_img = Image.open(io.BytesIO(cover_bytes)).convert("RGBA")
        except Exception:
            cover_img = None

    accent = _sample_accent(cover_img)
    accent_alt = _shift_hue(accent, 0.11)
    accent_cool = _shift_hue(accent, -0.14)

    # 1. Deep obsidian backdrop + smooth concentric radial Heatwave ripples
    canvas = Image.new("RGBA", (BANNER_W, BANNER_H), (11, 12, 18, 255))
    glow_layer = Image.new("RGBA", (BANNER_W, BANNER_H), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow_layer)

    ripples = [
        ((155, 150), 340, (*accent, 52)),
        ((155, 150), 235, (*accent_alt, 64)),
        ((740, 260), 290, (*accent_cool, 42)),
        ((520, 40), 230, (*accent, 34)),
    ]
    for (cx, cy), r, col in ripples:
        gdraw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=col)

    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(72))
    canvas = Image.alpha_composite(canvas, glow_layer)

    # Subtle concentric Heatwave ripple rings
    ring_layer = Image.new("RGBA", (BANNER_W, BANNER_H), (0, 0, 0, 0))
    rdraw = ImageDraw.Draw(ring_layer)
    for idx, radius in enumerate((165, 225, 295, 375, 465)):
        alpha = max(10, 34 - idx * 5)
        col = accent if idx % 2 == 0 else accent_alt
        rdraw.ellipse((150 - radius, 150 - radius, 150 + radius, 150 + radius), outline=(*col, alpha), width=2)
    ring_layer = ring_layer.filter(ImageFilter.GaussianBlur(1.5))
    canvas = Image.alpha_composite(canvas, ring_layer)

    # 2. Frosted glass inner card: rgba(15, 16, 24, 0.74), 1px solid rgba(255,255,255,0.14), radius=22
    card_rect = (18, 18, BANNER_W - 18, BANNER_H - 18)
    card_layer = Image.new("RGBA", (BANNER_W, BANNER_H), (0, 0, 0, 0))
    cdraw = ImageDraw.Draw(card_layer)
    cdraw.rounded_rectangle(
        card_rect,
        radius=22,
        fill=(15, 16, 24, 189),
        outline=(255, 255, 255, 36),
        width=1,
    )
    canvas = Image.alpha_composite(canvas, card_layer)

    # 3. Left: 216x216 rounded album cover with soft ambient glow behind it
    art_x, art_y, art_size = 42, 42, 216
    art_glow = Image.new("RGBA", (BANNER_W, BANNER_H), (0, 0, 0, 0))
    adraw = ImageDraw.Draw(art_glow)
    adraw.rounded_rectangle(
        (art_x - 8, art_y - 8, art_x + art_size + 8, art_y + art_size + 8),
        radius=24,
        fill=(*accent, 118),
    )
    art_glow = art_glow.filter(ImageFilter.GaussianBlur(26))
    canvas = Image.alpha_composite(canvas, art_glow)

    if cover_img is not None:
        fitted = ImageOps.fit(cover_img, (art_size, art_size), method=Image.Resampling.LANCZOS)
    else:
        fitted = Image.new("RGBA", (art_size, art_size), (22, 24, 36, 255))
        pdraw = ImageDraw.Draw(fitted)
        for r in (82, 56, 28):
            pdraw.ellipse((108 - r, 108 - r, 108 + r, 108 + r), outline=(*accent, 150), width=3)
        pdraw.ellipse((98, 98, 118, 118), fill=(*accent, 230))

    art_mask = _rounded_mask((art_size, art_size), 18)
    canvas.paste(fitted, (art_x, art_y), art_mask)

    rim = Image.new("RGBA", (BANNER_W, BANNER_H), (0, 0, 0, 0))
    rim_draw = ImageDraw.Draw(rim)
    rim_draw.rounded_rectangle(
        (art_x, art_y, art_x + art_size, art_y + art_size),
        radius=18,
        outline=(255, 255, 255, 46),
        width=1,
    )
    canvas = Image.alpha_composite(canvas, rim)

    # 4. Right content column
    content_x = 286
    content_right = BANNER_W - 44
    content_w = content_right - content_x

    overlay = Image.new("RGBA", (BANNER_W, BANNER_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    font_eye = _load_font(_BOLD_FONT_CANDIDATES, 12)
    font_title = _load_font(_BOLD_FONT_CANDIDATES, 31)
    font_artist = _load_font(_REG_FONT_CANDIDATES, 19)
    font_mono = _load_font(_BOLD_FONT_CANDIDATES, 13)
    font_pill = _load_font(_BOLD_FONT_CANDIDATES, 12)

    # Status eyebrow + queue counter
    state_dot_color = (251, 191, 36, 255) if is_paused else (74, 222, 128, 255)
    state_label = "PAUSED" if is_paused else "NOW PLAYING"
    draw.ellipse((content_x, 49, content_x + 8, 57), fill=state_dot_color)
    draw.text((content_x + 15, 45), state_label, font=font_eye, fill=(228, 228, 238, 215))

    if queue_count > 0:
        q_txt = f"{queue_count} IN QUEUE"
        qw = draw.textlength(q_txt, font=font_eye)
        draw.text((content_right - qw, 45), q_txt, font=font_eye, fill=(161, 161, 178, 190))

    # Track Title + Artist
    title_str = _truncate(draw, title or "Unknown Track", font_title, content_w)
    artist_str = _truncate(draw, artist or "Unknown Artist", font_artist, content_w)
    draw.text((content_x, 70), title_str, font=font_title, fill=(250, 250, 255, 255))
    draw.text((content_x, 112), artist_str, font=font_artist, fill=(184, 188, 206, 230))

    # Decorative static audio waveform + progress accent bar + duration
    dur_label = (duration or "LIVE").upper()
    dur_w = int(math.ceil(draw.textlength(dur_label, font=font_mono)))
    wave_area_w = content_w - dur_w - 18
    wave_y = 176
    bar_count = 36
    seed_bytes = hashlib.sha256(f"{title}-{artist}".encode("utf-8", "ignore")).digest()
    step_w = max(8, wave_area_w // bar_count)
    active_bars = int(bar_count * (0.42 if is_paused else 0.58))

    for i in range(bar_count):
        bx = content_x + i * step_w
        if bx + 4 > content_x + wave_area_w:
            break
        raw_byte = seed_bytes[i % len(seed_bytes)]
        env = 0.45 + 0.55 * math.sin((i / max(1, bar_count - 1)) * math.pi)
        bh = int((6 + (raw_byte % 19)) * env)
        half = max(3, bh // 2)
        if i <= active_bars:
            t = i / max(1, active_bars)
            col = (
                int(accent[0] * (1 - t) + accent_alt[0] * t),
                int(accent[1] * (1 - t) + accent_alt[1] * t),
                int(accent[2] * (1 - t) + accent_alt[2] * t),
                235,
            )
        else:
            col = (255, 255, 255, 42)
        draw.rounded_rectangle((bx, wave_y - half, bx + 4, wave_y + half), radius=2, fill=col)

    # Thin progress accent track beneath waveform
    bar_y = 200
    draw.rounded_rectangle((content_x, bar_y, content_x + wave_area_w, bar_y + 4), radius=2, fill=(255, 255, 255, 34))
    prog_w = int(wave_area_w * (0.42 if is_paused else 0.58))
    draw.rounded_rectangle((content_x, bar_y, content_x + prog_w, bar_y + 4), radius=2, fill=(*accent, 240))
    draw.text((content_right - dur_w, 174), dur_label, font=font_mono, fill=(232, 232, 244, 225))

    # 5. Sleek Glass Status Pills: Requester, FX Mode, Radio, 24/7
    px = content_x
    py = 224
    req_clean = _truncate(draw, f"req by {(requester or 'komi').lower()}", font_pill, 210)
    px = _draw_pill(
        draw,
        px,
        py,
        req_clean,
        font_pill,
        fill=(255, 255, 255, 18),
        border=(255, 255, 255, 38),
        text_color=(230, 230, 242, 230),
    )

    fx_label = _format_fx_label(fx_mode)
    fx_active = fx_label != "Clean"
    px = _draw_pill(
        draw,
        px,
        py,
        f"FX: {fx_label}",
        font_pill,
        fill=(*accent, 68) if fx_active else (255, 255, 255, 16),
        border=(*accent, 160) if fx_active else (255, 255, 255, 36),
        text_color=(250, 245, 255, 250) if fx_active else (196, 198, 214, 215),
    )

    if is_radio and px + 88 < content_right:
        px = _draw_pill(
            draw,
            px,
            py,
            "Radio",
            font_pill,
            fill=(16, 185, 129, 46),
            border=(110, 231, 183, 120),
            text_color=(209, 250, 229, 245),
        )

    if is_247 and px + 68 < content_right:
        px = _draw_pill(
            draw,
            px,
            py,
            "24/7",
            font_pill,
            fill=(*accent_cool, 52),
            border=(*accent_cool, 130),
            text_color=(232, 240, 255, 245),
        )

    canvas = Image.alpha_composite(canvas, overlay)

    out = io.BytesIO()
    canvas.convert("RGB").save(out, format="PNG", optimize=True)
    return out.getvalue()


async def render_now_playing_banner(
    session: Optional[aiohttp.ClientSession],
    *,
    title: str,
    artist: str,
    duration: str,
    thumbnail_url: Optional[str],
    requester: str,
    fx_mode: str,
    is_paused: bool,
    is_radio: bool,
    is_247: bool,
    queue_count: int = 0,
) -> bytes:
    cache_key = f"{title}-{artist}-{fx_mode}-{is_paused}-{is_radio}-{is_247}"
    cached = _PNG_CACHE.get(cache_key)
    if cached is not None:
        _PNG_CACHE.move_to_end(cache_key)
        return cached

    cover_bytes: Optional[bytes] = None
    if thumbnail_url and thumbnail_url.startswith(("http://", "https://")):
        cached_cov = _COVER_CACHE.get(thumbnail_url)
        if cached_cov is not None:
            _COVER_CACHE.move_to_end(thumbnail_url)
            cover_bytes = cached_cov
        elif session is not None:
            try:
                async with session.get(
                    thumbnail_url,
                    timeout=aiohttp.ClientTimeout(total=4),
                ) as resp:
                    if resp.status == 200:
                        cover_bytes = await resp.read()
                        _COVER_CACHE[thumbnail_url] = cover_bytes
                        _COVER_CACHE.move_to_end(thumbnail_url)
                        while len(_COVER_CACHE) > MAX_CACHE_ENTRIES:
                            _COVER_CACHE.popitem(last=False)
            except Exception:
                cover_bytes = None

    png_bytes = await asyncio.to_thread(
        _render_sync,
        title=title,
        artist=artist,
        duration=duration,
        cover_bytes=cover_bytes,
        requester=requester,
        fx_mode=fx_mode,
        is_paused=is_paused,
        is_radio=is_radio,
        is_247=is_247,
        queue_count=queue_count,
    )

    _PNG_CACHE[cache_key] = png_bytes
    _PNG_CACHE.move_to_end(cache_key)
    while len(_PNG_CACHE) > MAX_CACHE_ENTRIES:
        _PNG_CACHE.popitem(last=False)

    return png_bytes
