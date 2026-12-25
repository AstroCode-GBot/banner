import asyncio
import glob
import io
import json
import os
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from PIL import Image, ImageDraw, ImageFilter, ImageFont

try:
    from fontTools.ttLib import TTFont
except Exception:
    TTFont = None

# ================= ADJUSTMENT SETTINGS =================
TARGET_WIDTH = 2048
TARGET_HEIGHT = 512
AVATAR_SIZE = 512
BANNER_WIDTH = TARGET_WIDTH - AVATAR_SIZE  # 1536

INFO_API_URL = "https://auraffxserverinfocheckerapi.onrender.com/api/player?uid="
AVATAR_BASE_URL = "https://cdn.jsdelivr.net/gh/I-SHOW-AKIRU200/AKIRU-ICONS@main/ICONS"
FALLBACK_AVATAR_BASE_URL = "https://iconapi.wasmer.app"
BANNER_BASE_URL = "https://kdhdsdf.vercel.app/banner"

FONT_FILE = "arial_unicode_bold.otf"
FONT_CHEROKEE = "NotoSansCherokee.ttf"

FONT_CANDIDATES = [
    "arial_unicode_bold.otf",
    "NotoSansCherokee.ttf",
    "NotoSansSymbols2-Regular.ttf",
    "NotoSansMath-Regular.ttf",
    "DejaVuSans.ttf",
    "NotoSansBengali-Regular.ttf",
    "seguisym.ttf",
    "seguiemj.ttf",
]

FF_GLYPH_MAP = {
    "\u3164": " ",
    "\u200b": "",
    "\ufeff": "",
    "\u2500": "-",
    "\u23e4": "/",
    "\u035f": "_",
    "\u1abf": "",
    "\u1adf": "",
    "\uf8ff": "",
}

SYSTEM_FONT_DIRS = [
    os.path.dirname(__file__),
    os.path.join(os.path.dirname(__file__), "fonts"),
    "/usr/share/fonts",
    "/usr/local/share/fonts",
    r"C:\Windows\Fonts",
]

# ================= Lifespan =================
@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await client.aclose()
    process_pool.shutdown()

app = FastAPI(lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

client = httpx.AsyncClient(
    headers={
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
    },
    timeout=20.0,
    follow_redirects=True,
)

process_pool = ThreadPoolExecutor(max_workers=4)
_FONT_CACHE = {}
_CMAP_CACHE = {}

def discover_ttf_fonts() -> list:
    found = []
    for base in SYSTEM_FONT_DIRS:
        if not base or not os.path.isdir(base):
            continue
        for ext in ("*.ttf", "*.otf"):
            found.extend(glob.glob(os.path.join(base, "**", ext), recursive=True))
    seen = set()
    uniq = []
    for p in found:
        rp = os.path.abspath(p)
        if rp not in seen:
            seen.add(rp)
            uniq.append(rp)
    return uniq

_DISCOVERED_FONTS = discover_ttf_fonts()

def _resolve_font_path(font_file: str):
    for base in SYSTEM_FONT_DIRS[:2]:
        p = os.path.join(base, font_file)
        if os.path.exists(p):
            return p
    target = font_file.lower()
    for p in _DISCOVERED_FONTS:
        if os.path.basename(p).lower() == target:
            return p
    return _DISCOVERED_FONTS[0] if _DISCOVERED_FONTS else None

def get_font(size: int, font_file: str = FONT_FILE):
    key = (font_file, size)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    path = _resolve_font_path(font_file)
    if path:
        try:
            font = ImageFont.truetype(path, size=size)
            _FONT_CACHE[key] = font
            return font
        except Exception as e:
            print(f"[FONT ERROR] {path}: {e}")
    for p in _DISCOVERED_FONTS:
        try:
            font = ImageFont.truetype(p, size=size)
            _FONT_CACHE[key] = font
            return font
        except Exception:
            continue
    font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font

def get_font_cmap(font_file: str):
    if font_file in _CMAP_CACHE:
        return _CMAP_CACHE[font_file]
    path = _resolve_font_path(font_file)
    if not path or TTFont is None:
        _CMAP_CACHE[font_file] = None
        return None
    try:
        tt = TTFont(path, fontNumber=0, lazy=True)
        cmap = tt.getBestCmap() or {}
        codepoints = set(cmap.keys())
        tt.close()
        _CMAP_CACHE[font_file] = codepoints
        return codepoints
    except Exception:
        _CMAP_CACHE[font_file] = None
        return None

def font_has_glyph(font, font_file: str, ch: str) -> bool:
    cp = ord(ch)
    cmap = get_font_cmap(font_file)
    if cmap is not None:
        return cp in cmap
    if not hasattr(font, "getmask"):
        return True
    try:
        mask = font.getmask(ch, mode="L")
        if mask.size == (0, 0):
            return False
        bbox = font.getbbox(ch)
        return bool(bbox and (bbox[2] - bbox[0]) > 0 and (bbox[3] - bbox[1]) > 0)
    except Exception:
        return False

def normalize_ff_text(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    for k, v in FF_GLYPH_MAP.items():
        text = text.replace(k, v)
    out = []
    for ch in text:
        if unicodedata.category(ch).startswith("L"):
            compat = unicodedata.normalize("NFKC", ch)
            out.append(compat if compat else ch)
        else:
            out.append(ch)
    return "".join(out)

def pick_font_for_char(ch: str, size: int, preferred_fonts: list):
    if unicodedata.category(ch).startswith("M"):
        return get_font(size, preferred_fonts[0])
    for fname in preferred_fonts:
        f = get_font(size, fname)
        if font_has_glyph(f, fname, ch):
            return f
    return get_font(size, preferred_fonts[-1])

def draw_text_fallback(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    size: int,
    stroke: int,
    preferred_fonts: list,
):
    text = normalize_ff_text(text)

    clusters = []
    for ch in text:
        if unicodedata.category(ch).startswith("M") and clusters:
            clusters[-1] += ch
        else:
            clusters.append(ch)

    cx = float(x)
    for cluster in clusters:
        base = cluster[0]
        if base.isspace():
            cx += size * 0.35
            continue
        font = pick_font_for_char(base, size, preferred_fonts)
        try:
            draw.text(
                (cx, y),
                cluster,
                font=font,
                fill="white",
                stroke_width=stroke,
                stroke_fill="black",
            )
            adv = font.getlength(cluster) if hasattr(font, "getlength") else (size * 0.6)
            cx += max(float(adv), 12.0)
        except Exception:
            fallback_font = get_font(size, "DejaVuSans.ttf")
            draw.text((cx, y), base, font=fallback_font, fill="white")
            cx += size * 0.5

def _clean_str(val):
    if val is None:
        return None
    s = str(val).strip()
    if s in ("", "0", "None", "null", "NULL"):
        return None
    return s

def extract_player_fields(data: dict) -> dict:
    player = data.get("player") if isinstance(data.get("player"), dict) else {}
    equipment = data.get("equipment") if isinstance(data.get("equipment"), dict) else {}
    guild = data.get("guild") if isinstance(data.get("guild"), dict) else {}
    raw_obj = player.get("raw") if isinstance(player.get("raw"), dict) else {}

    raw_data = {}
    raw_data_str = raw_obj.get("raw_data") or data.get("raw_data")
    if isinstance(raw_data_str, str) and raw_data_str.strip():
        try:
            parsed = json.loads(raw_data_str)
            if isinstance(parsed, dict):
                raw_data = parsed
        except Exception:
            raw_data = {}

    acc_info = raw_data.get("AccountInfo") if isinstance(raw_data.get("AccountInfo"), dict) else {}
    eq_info = raw_data.get("EquippedItemsInfo") if isinstance(raw_data.get("EquippedItemsInfo"), dict) else {}
    guild_info = raw_data.get("GuildInfo") if isinstance(raw_data.get("GuildInfo"), dict) else {}

    avatar_id = (
        _clean_str(data.get("equipped_avatar_id"))
        or _clean_str(eq_info.get("EquippedAvatarId"))
        or _clean_str(equipment.get("avatar_id"))
        or _clean_str(data.get("avatar_id"))
        or _clean_str(player.get("avatar_id"))
    )

    banner_id = (
        _clean_str(data.get("equipped_banner_id"))
        or _clean_str(eq_info.get("EquippedBannerId"))
        or _clean_str(equipment.get("banner_id"))
        or _clean_str(data.get("banner_id"))
        or _clean_str(player.get("banner_id"))
    )

    account_name = (
        _clean_str(data.get("name"))
        or _clean_str(player.get("name"))
        or _clean_str(acc_info.get("AccountName"))
        or "Unknown"
    )

    account_level = (
        _clean_str(data.get("level"))
        or _clean_str(player.get("level"))
        or _clean_str(acc_info.get("AccountLevel"))
        or "0"
    )

    guild_name = (
        _clean_str(guild_info.get("GuildName"))
        or _clean_str(data.get("guild_name"))
        or _clean_str(guild.get("name"))
        or ""
    )

    return {
        "avatar_id": avatar_id,
        "banner_id": banner_id,
        "AccountName": account_name,
        "AccountLevel": account_level,
        "GuildName": guild_name,
    }

async def fetch_image_bytes(item_id):
    clean_id = _clean_str(item_id)
    if not clean_id:
        return None

    urls = [
        f"{AVATAR_BASE_URL}/{clean_id}.png",
        f"{FALLBACK_AVATAR_BASE_URL}/{clean_id}",
    ]
    for url in urls:
        try:
            resp = await client.get(url)
            content_type = resp.headers.get("content-type", "").lower()
            if resp.status_code == 200 and resp.content and content_type.startswith("image/"):
                return resp.content
        except Exception as e:
            print(f"DEBUG: Error fetching avatar from {url}: {e}")
    return None

async def fetch_banner_bytes(banner_id):
    default_path = os.path.join(os.path.dirname(__file__), "default.png")
    clean_id = _clean_str(banner_id)
    if clean_id:
        url = f"{BANNER_BASE_URL}/{clean_id}.png"
        try:
            resp = await client.get(url)
            content_type = resp.headers.get("content-type", "").lower()
            if resp.status_code == 200 and resp.content and content_type.startswith("image/"):
                return resp.content
        except Exception as e:
            print(f"DEBUG: Error fetching banner {clean_id}: {e}")

    if os.path.exists(default_path):
        with open(default_path, "rb") as f:
            return f.read()
    return None

def bytes_to_image(img_bytes, default_w=512, default_h=512, color=(0, 0, 0, 0)):
    if img_bytes:
        try:
            return Image.open(io.BytesIO(img_bytes)).convert("RGBA")
        except Exception:
            pass
    return Image.new("RGBA", (default_w, default_h), color)

# ================= IMAGE PROCESS =================
def process_banner_image(data, avatar_bytes, banner_bytes):
    avatar_raw = bytes_to_image(avatar_bytes, AVATAR_SIZE, AVATAR_SIZE)
    banner_raw = bytes_to_image(banner_bytes, BANNER_WIDTH, TARGET_HEIGHT, color=(30, 30, 30, 255))

    level = str(data.get("AccountLevel", "0"))
    name = str(data.get("AccountName", "Unknown"))
    guild = str(data.get("GuildName", ""))

    # 1. Avatar: Crop to visible and Zoom
    bbox = avatar_raw.getbbox()
    if bbox:
        avatar_raw = avatar_raw.crop(bbox)

    orig_av_w, orig_av_h = avatar_raw.size
    scale_av = max(AVATAR_SIZE / orig_av_w, AVATAR_SIZE / orig_av_h)
    new_av_size = (int(orig_av_w * scale_av), int(orig_av_h * scale_av))
    avatar_resized = avatar_raw.resize(new_av_size, Image.LANCZOS)

    left_av = (avatar_resized.width - AVATAR_SIZE) // 2
    top_av = (avatar_resized.height - AVATAR_SIZE) // 2
    avatar_final = avatar_resized.crop((left_av, top_av, left_av + AVATAR_SIZE, top_av + AVATAR_SIZE))

    # 2. Banner: Aspect Fill 1536x512
    b_w, b_h = banner_raw.size
    scale_b = max(BANNER_WIDTH / b_w, TARGET_HEIGHT / b_h)
    new_b_size = (int(b_w * scale_b), int(b_h * scale_b))
    banner_resized = banner_raw.resize(new_b_size, Image.LANCZOS)

    left_b = (banner_resized.width - BANNER_WIDTH) // 2
    top_b = (banner_resized.height - TARGET_HEIGHT) // 2
    banner_final = banner_resized.crop((left_b, top_b, left_b + BANNER_WIDTH, top_b + TARGET_HEIGHT))

    # 3. Canvas Composition
    combined = Image.new("RGBA", (TARGET_WIDTH, TARGET_HEIGHT), (20, 20, 20, 255))
    combined.paste(banner_final, (AVATAR_SIZE, 0))
    combined.paste(avatar_final, (0, 0), avatar_final)

    draw = ImageDraw.Draw(combined)

    preferred_large = [FONT_FILE, FONT_CHEROKEE] + [
        f for f in FONT_CANDIDATES if f not in (FONT_FILE, FONT_CHEROKEE)
    ]
    text_margin = 80
    draw_text_fallback(draw, AVATAR_SIZE + text_margin, 50, name, 140, 6, preferred_large)
    if guild:
        draw_text_fallback(draw, AVATAR_SIZE + text_margin, 260, guild, 100, 5, preferred_large)

    # 4. Level Section: Aesthetic Transparent Blur (single clean draw)
    font_level = get_font(115, FONT_FILE)
    lvl_text = f"Lvl. {level}"
    bbox_lvl = draw.textbbox((0, 0), lvl_text, font=font_level)
    lw, lh = bbox_lvl[2] - bbox_lvl[0], bbox_lvl[3] - bbox_lvl[1]

    box_w = lw + 80
    box_h = lh + 50
    rect_x1 = TARGET_WIDTH - box_w
    rect_y1 = TARGET_HEIGHT - box_h
    rect_x2 = TARGET_WIDTH
    rect_y2 = TARGET_HEIGHT

    blur_region = combined.crop((rect_x1, rect_y1, rect_x2, rect_y2))
    blur_region = blur_region.filter(ImageFilter.GaussianBlur(radius=35))
    combined.paste(blur_region, (rect_x1, rect_y1))

    tx = rect_x1 + (box_w - lw) // 2
    ty = rect_y1 + (box_h - lh) // 2 - 15

    draw.text(
        (tx, ty),
        lvl_text,
        font=font_level,
        fill="white",
        stroke_width=3,
        stroke_fill="black",
    )

    img_io = io.BytesIO()
    combined.save(img_io, "PNG")
    img_io.seek(0)
    return img_io

@app.get("/astro")
async def get_banner(uid: str):
    if not uid or not uid.strip().isdigit():
        raise HTTPException(status_code=400, detail="Valid numeric UID required")
    clean_uid = uid.strip()

    try:
        resp = await client.get(f"{INFO_API_URL}{clean_uid}")
        if resp.status_code != 200:
            raise HTTPException(status_code=502, detail="Player Info API is down")
        data = resp.json()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching data: {str(e)}")

    if not isinstance(data, dict) or not (data.get("name") or data.get("player") or data.get("all_fields")):
        raise HTTPException(status_code=404, detail="Player data not found in API response")

    fields = extract_player_fields(data)
    avatar, banner = await asyncio.gather(
        fetch_image_bytes(fields["avatar_id"]),
        fetch_banner_bytes(fields["banner_id"]),
    )

    loop = asyncio.get_running_loop()
    img_io = await loop.run_in_executor(process_pool, process_banner_image, fields, avatar, banner)
    return Response(
        content=img_io.getvalue(),
        media_type="image/png",
        headers={"Cache-Control": "no-store, must-revalidate"},
    )

if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 5000))
    uvicorn.run(app, host="0.0.0.0", port=port)
