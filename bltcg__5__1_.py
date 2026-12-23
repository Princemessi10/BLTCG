import discord
from discord import app_commands
from PIL import Image, ImageDraw, ImageFont
import io
from discord.ext import commands
import random
import json
import os
import uuid

# Supabase PostgreSQL storage is enabled when DATABASE_URL is set in Railway.
import supabase_storage as _dbstore
if _dbstore.ENABLED:
    _dbstore.init_schema()
    print("[storage] Supabase PostgreSQL storage enabled")
else:
    print("[storage] DATABASE_URL not set; using local JSON/SQLite storage")

# ── Bot Setup ──────────────────────────────────────────────────────────────────
from typing import Union
MemberOrUser = Union[discord.Member, discord.User]  # works in servers AND DMs / non-members
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)
tree = bot.tree

# ── Guild ID for INSTANT slash command sync ────────────────────────────────────
# ── Load config ───────────────────────────────────────────────────────────────
try:
    from config import START_IMAGE
except ImportError:
    START_IMAGE = ""
from config import (
    GUILD_ID, OWNER_IDS, BOT_TOKEN,
    DATA_FILE, CODES_FILE, CUSTOM_CARDS_FILE,
    COIN, DAILY_COINS, WIN_REWARD, STARTING_COINS,
    PULL_COST, PULL_LIMIT, PULL_RESET,
    OVR_VALUES, TRADE_TAX_PCT,
    PULL_ODDS, MONTHLY_ODDS,
    WEEKLY_BONUS_COINS, MONTHLY_BONUS_COINS,
    WEEKLY_RESET, MONTHLY_RESET,
    OVR_PER_LEVEL,
    PACK_CARDS, PACKS,
    FORMATIONS, STAR_MAP,
    PLAYSTYLES, STYLE_GROUPS, POSITION_GROUP,
)
# Keep secrets in Railway Variables rather than committing them to config.py.
BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN") or BOT_TOKEN
try:
    from config import PLAYSTYLE_POWER
except ImportError:
    PLAYSTYLE_POWER = 2.0
# Owner admin tools (/additem /addcoins /inventory ...) — see the ADMIN section in config.py
try:
    from config import ADMIN_LOG_CHANNEL_ID
except ImportError:
    ADMIN_LOG_CHANNEL_ID = 0
try:
    from config import ADMIN_MAX_COINS, ADMIN_MAX_ITEMS, ADMIN_MAX_CARDS
except ImportError:
    ADMIN_MAX_COINS, ADMIN_MAX_ITEMS, ADMIN_MAX_CARDS = 1_000_000_000, 1_000, 100
MY_GUILD = discord.Object(id=GUILD_ID)

# ── OVR-based card value (replaces the old rarity system) ──────────────────────
OVR_MIN, OVR_MAX = 65, 99

def ovr_base_value(ovr) -> int:
    """Fixed base value of any OVR (table in config.py). Below 65 counts as 65, above 99 as 99."""
    try:
        o = int(ovr)
    except (TypeError, ValueError):
        o = OVR_MIN
    return OVR_VALUES[max(OVR_MIN, min(OVR_MAX, o))]

def card_value(card: dict) -> int:
    return ovr_base_value(card.get("ovr", OVR_MIN))

# ── 5v5 teams ──────────────────────────────────────────────────────────────────
TEAM_SIZE = 5
DEFAULT_FORMATION = "Neutral 2"
# Old (6-player) formation names -> closest new 5v5 formation (used to upgrade saved teams)
LEGACY_FORMATIONS = {
    "Balanced 222": "Neutral 2",   "Offense 123A": "Offensive 1", "Offense 132A": "Offensive 3",
    "Defense 321D": "Defensive 3", "Ultra Attack": "Offensive 5", "Midfield Control": "Defensive 2",
    "Playmaker 211A": "Offensive 1",
}

def _atomic_dump(path, obj):
    """Write JSON safely: temp file then replace, so a crash/Ctrl+C can't leave a half-written file."""
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh, indent=2)
        fh.flush(); os.fsync(fh.fileno())
    os.replace(tmp, path)

# ── Player Data ────────────────────────────────────────────────────────────────
def load_data() -> dict:
    if _dbstore.ENABLED:
        return _dbstore.get_json("player_data", {})
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r") as f:
            return json.load(f)
    return {}

def save_data(data: dict):
    if _dbstore.ENABLED:
        _dbstore.set_json("player_data", data)
    else:
        _atomic_dump(DATA_FILE, data)

def get_player(uid: str) -> dict:
    data = load_data()
    if uid not in data:
        data[uid] = {
            "coins": STARTING_COINS, "cards": [], "teams": {},
            "wins": 0, "losses": 0, "draws": 0,
            "goals_scored": 0, "goals_conceded": 0,
            "last_daily": 0, "last_daily_card": 0,
            "last_weekly": 0, "last_monthly": 0,
            "pull_count": 0, "last_pull_reset": 0,
            "arena_rp": ARENA_START_ELO, "arena_wins": 0, "arena_losses": 0, "arena_draws": 0,
            "frames": [], "novice_packs": 5,
        }
        save_data(data)
    return data[uid]

# ── Card copy serials (BLT-001, BLT-002, ...) ──────────────────────────────────
# Every physical copy of a card gets its own unique serial. p["cards"] stays the list of
# card IDs the rest of the bot uses; p["copies"] = {"BLT-014": card_id} is kept in step
# with it automatically (new copies are minted, removed copies are dropped).
COPY_PREFIX = "BLT"
_COUNTER_FILE = os.path.join(os.path.dirname(DATA_FILE), "copy_counter.json")

def _fmt_serial(n: int) -> str:
    return str(int(n))                        # Collection ID: a plain number

def _serial_num(sid) -> int:
    try:
        return int(str(sid).rsplit("-", 1)[-1])      # works for "53" and old "BLT-053"
    except Exception:
        return 0

def _next_serials(n: int) -> list:
    """Reserve n new global serial numbers (never reused, unique across all players)."""
    cur = 0
    if _dbstore.ENABLED:
        try:
            cur = int(_dbstore.get_json("copy_counter", {"last": 0}).get("last", 0))
        except Exception:
            pass
    else:
        try:
            with open(_COUNTER_FILE) as fh:
                cur = int(json.load(fh).get("last", 0))
        except Exception:
            pass
    try:                                   # never fall behind a serial that already exists
        for pl in load_data().values():
            if isinstance(pl, dict):
                for sid in (pl.get("copies") or {}):
                    cur = max(cur, _serial_num(sid))
    except Exception:
        pass
    if _dbstore.ENABLED:
        return _dbstore.reserve_serials(n, floor=cur)
    _atomic_dump(_COUNTER_FILE, {"last": cur + n})
    return list(range(cur + 1, cur + n + 1))

def _sync_copies(p: dict) -> bool:
    """Make p["copies"] match p["cards"]. Returns True if anything changed."""
    from collections import Counter
    need   = Counter(p.get("cards", []))
    copies = p.setdefault("copies", {})
    migrated = False
    if any(not str(k).isdigit() for k in copies):     # old "BLT-053" keys become plain collection IDs
        for k in list(copies):
            nk = _fmt_serial(_serial_num(k))
            if nk != k:
                copies[nk] = copies.pop(k)
        cl0 = p.get("copy_levels")
        if isinstance(cl0, dict):
            for k in list(cl0):
                nk = _fmt_serial(_serial_num(k))
                if nk != k:
                    cl0[nk] = cl0.pop(k)
        migrated = True
    by_card = {}
    for sid, cid in copies.items():
        by_card.setdefault(cid, []).append(sid)
    changed = migrated
    for cid, sids in list(by_card.items()):          # drop copies that are gone (newest first)
        sids.sort(key=lambda s: (-get_copy_level(p, s), _serial_num(s)))   # keep best-star copies
        keep = need.get(cid, 0)
        for sid in sids[keep:]:
            del copies[sid]
            changed = True
        by_card[cid] = sids[:keep]
    missing = sum(max(0, n - len(by_card.get(cid, []))) for cid, n in need.items())
    if missing:                                      # mint serials for copies that have none yet
        nums = iter(_next_serials(missing))
        for cid, n in need.items():
            for _ in range(n - len(by_card.get(cid, []))):
                copies[_fmt_serial(next(nums))] = cid
        changed = True
    # one-time upgrade: old per-card stars -> the best (oldest) copy of that card keeps them
    old_lv = p.get("card_levels")
    if isinstance(old_lv, dict) and old_lv:
        cl = p.setdefault("copy_levels", {})
        for cid_s, lv in old_lv.items():
            sids = sorted((sid for sid, c in copies.items() if str(c) == str(cid_s)), key=_serial_num)
            if sids and lv > 1:
                cl[sids[0]] = lv
        p["card_levels"] = {}
        changed = True
    cl = p.get("copy_levels")
    if isinstance(cl, dict):                          # forget levels of copies that no longer exist
        for sid in [k for k in cl if k not in copies]:
            del cl[sid]
            changed = True
    return changed

def _resolve_copy(p: dict, ref):
    """'53' -> your copy with Collection ID 53 (old 'BLT-053' also works); a number you don't own as a
    collection ID is treated as a Catalog (card) ID -> your newest copy of it. Returns (serial, card_id) or None."""
    import re as _rx
    ref = str(ref).strip().upper().lstrip("#")
    copies = p.get("copies", {})
    m = _rx.fullmatch(rf"{COPY_PREFIX}-?0*(\d+)", ref)
    if m:
        sid = _fmt_serial(int(m.group(1)))
        cid = copies.get(sid)
        return (sid, cid) if cid in CARDS else None
    if ref.isdigit():
        sid = _fmt_serial(int(ref))
        if copies.get(sid) in CARDS:                  # a Collection ID you own
            return sid, copies[sid]
        cid = int(ref)
        mine = sorted((sid for sid, c in copies.items() if c == cid), key=_serial_num)
        return (mine[-1], cid) if mine and cid in CARDS else None
    return None

def get_player_copies(uid: str):
    """(player, [(serial, card_id), ...]) with serials guaranteed to exist and be saved."""
    p = get_player(uid)
    if _sync_copies(p):
        save_player(uid, p)
    return p, sorted(p["copies"].items(), key=lambda kv: _serial_num(kv[0]))

def save_player(uid: str, player: dict):
    _sync_copies(player)
    data = load_data()
    data[uid] = player
    save_data(data)

# ── Codes Data ─────────────────────────────────────────────────────────────────
def load_codes() -> dict:
    if _dbstore.ENABLED:
        return _dbstore.get_json("redeem_codes", {})
    if os.path.exists(CODES_FILE):
        with open(CODES_FILE, "r") as f:
            return json.load(f)
    return {}

def save_codes(codes: dict):
    if _dbstore.ENABLED:
        _dbstore.set_json("redeem_codes", codes)
    else:
        _atomic_dump(CODES_FILE, codes)

# ── Custom / Edited Cards (persisted overrides on top of CARDS_RAW) ────────────
def load_custom_cards() -> dict:
    if _dbstore.ENABLED:
        raw = _dbstore.get_json("custom_cards", {})
        return {int(k): v for k, v in raw.items()}
    if os.path.exists(CUSTOM_CARDS_FILE):
        try:
            with open(CUSTOM_CARDS_FILE, "r") as f:
                raw = json.load(f)
        except json.JSONDecodeError as e:
            import shutil, time as _t
            bak = f"{CUSTOM_CARDS_FILE}.broken-{int(_t.time())}"
            shutil.copy(CUSTOM_CARDS_FILE, bak)
            print(f"⚠️ {CUSTOM_CARDS_FILE} is corrupted ({e}). Saved a copy as {bak}; starting without custom cards.")
            return {}
        return {int(k): v for k, v in raw.items()}
    return {}

def save_custom_cards(custom: dict):
    payload = {str(k): v for k, v in custom.items()}
    if _dbstore.ENABLED:
        _dbstore.set_json("custom_cards", payload)
    else:
        _atomic_dump(CUSTOM_CARDS_FILE, payload)

def persist_card(cid: int, card: dict):
    """Save a single card's current full definition as a permanent override."""
    custom = load_custom_cards()
    custom[cid] = card
    save_custom_cards(custom)

def persist_card_removal(cid: int):
    """Permanently mark a card as removed (saved as null so hardcoded cards stay deleted too)."""
    custom = load_custom_cards()
    custom[cid] = None
    save_custom_cards(custom)

# ── Card Database ──────────────────────────────────────────────────────────────
# Stats: PAC=Pace, SHO=Shooting, PAS=Passing, DRI=Dribbling, DEF=Defense, PHY=Physical
# OVR = average of all 6 stats (auto-calculated)
def set_card_image(embed, card):
    """Attaches the card image to a Discord embed if a URL is set."""
    url = card.get("image", "")
    if url and url.startswith("http"):
        embed.set_image(url=url)
    return embed

def has_card_image(card) -> bool:
    """Whether a card has a usable image URL set."""
    url = card.get("image", "")
    return bool(url and url.startswith("http"))

# ── Generated card art (used when a card has no image URL) ─────────────────────
_ART_CACHE = {}

def _card_font(size: int):
    for path in ("DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                 "/system/fonts/Roboto-Bold.ttf", "/system/fonts/Roboto-Regular.ttf",
                 "/system/fonts/DroidSans-Bold.ttf", "arialbd.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size)
    except TypeError:
        return ImageFont.load_default()

def render_card_art(card: dict) -> bytes:
    """PNG of a FUT-style card (OVR, position, name, 6 stats) for cards without an image URL."""
    key = (card.get("name"), card.get("ovr"), card.get("position"),
           tuple(card.get(k) for k in ("pac", "sho", "pas", "dri", "def", "phy")))
    if key in _ART_CACHE:
        return _ART_CACHE[key]
    ovr = int(card.get("ovr", 0) or 0)
    if   ovr >= 85: base, dark, light = (232, 196, 92), (95, 70, 12), (247, 224, 150)
    elif ovr >= 75: base, dark, light = (214, 178, 84), (90, 66, 14), (236, 208, 128)
    elif ovr >= 65: base, dark, light = (196, 200, 208), (60, 64, 74), (226, 229, 235)
    else:           base, dark, light = (176, 120, 74), (70, 42, 20), (206, 160, 118)
    W, H = 360, 500
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    from PIL import ImageChops
    d.rounded_rectangle((8, 8, W - 9, H - 9), radius=44, fill=base + (255,))
    stripes = Image.new("RGBA", (W, H), (0, 0, 0, 0))             # soft diagonal stripes, clipped to the card
    sd = ImageDraw.Draw(stripes)
    for x in range(-H, W, 80):
        sd.polygon([(x, H), (x + 26, H), (x + 26 + H, 0), (x + H, 0)], fill=light + (70,))
    mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mask).rounded_rectangle((8, 8, W - 9, H - 9), radius=44, fill=255)
    stripes.putalpha(ImageChops.multiply(stripes.getchannel("A"), mask))
    img = Image.alpha_composite(img, stripes)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((8, 8, W - 9, H - 9), radius=44, outline=dark + (255,), width=4)
    sil = tuple(int(b * 0.8 + k * 0.2) for b, k in zip(base, dark)) + (255,)
    d.ellipse((180, 66, 280, 166), fill=sil)                     # head
    d.ellipse((120, 156, 320, 350), fill=sil)                    # shoulders
    d.text((34, 36), str(ovr), font=_card_font(84), fill=dark + (255,))
    d.text((38, 128), str(card.get("position", "")), font=_card_font(30), fill=dark + (255,))
    name, size = str(card.get("name", "")), 40
    f = _card_font(size)
    while d.textlength(name, font=f) > W - 50 and size > 16:
        size -= 2
        f = _card_font(size)
    d.text(((W - d.textlength(name, font=f)) / 2, 372), name, font=f, fill=dark + (255,))
    d.line((50, 424, W - 50, 424), fill=dark + (160,), width=2)
    stats = [("PAC", "pac"), ("SHO", "sho"), ("PAS", "pas"), ("DRI", "dri"), ("DEF", "def"), ("PHY", "phy")]
    col = (W - 56) / 6
    for i, (lab, k) in enumerate(stats):
        cx = 28 + col * i + col / 2
        fl, fv = _card_font(17), _card_font(30)
        d.text((cx - d.textlength(lab, font=fl) / 2, 434), lab, font=fl, fill=dark + (255,))
        v = str(card.get(k, ""))
        d.text((cx - d.textlength(v, font=fv) / 2, 456), v, font=fv, fill=dark + (255,))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    _ART_CACHE[key] = buf.getvalue()
    return _ART_CACHE[key]

def card_art(card: dict, cid: int):
    """-> (media_url, discord.File or None). Real image URL when set, otherwise generated art."""
    if has_card_image(card):
        return card["image"], None
    fn = f"card_{cid}.png"
    try:
        return f"attachment://{fn}", discord.File(io.BytesIO(render_card_art(card)), filename=fn)
    except Exception:
        return None, None

# ── Design System ──────────────────────────────────────────────────────────────
# Consistent colors per context
C_GOLD    = 0xFFD700   # gold
C_PURPLE  = 0xA855F7   # purple
C_RED     = 0xFF4757   # danger
C_GRAY    = 0x747D8C   # neutral
C_BLUE    = 0x3B82F6   # info / teams
C_GREEN   = 0x00D2A0   # success / win
C_ORANGE  = 0xFF8C00   # economy / coins
C_DARK    = 0x0F0F23   # dark bg embeds

# Every embed gets the blue side stripe, whatever colour the call site asks for
_OrigEmbed = discord.Embed
class _BlueEmbed(_OrigEmbed):
    def to_dict(self):
        d = super().to_dict()
        d["color"] = C_BLUE
        return d
discord.Embed = _BlueEmbed

CARDS_EMOJI = "<:Cards:1572907446547120158>"   # replaces 🃏 everywhere

DIV   = "══════════════════════════"
DIV_S = "──────────────────────────"
DIV_D = "▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰"

def stat_bar(val, max_val=99, length=8):
    """Returns a colour-coded visual bar for a stat."""
    filled = round((val / max_val) * length)
    if val >= 85:   bar_char = "▰"   # elite — green range
    elif val >= 70: bar_char = "▰"   # good
    else:           bar_char = "▰"   # low
    return bar_char * filled + "▱" * (length - filled)

def stat_emoji(val: int) -> str:
    """Arrow indicator for a stat value."""
    if val >= 90: return "🔥"
    if val >= 80: return "⚡"
    if val >= 65: return "✅"
    return "🔸"

def _card_stats_text(card):
    """Stat bars, or '' for cards without stats (new cards only have name/ovr/position/image)."""
    keys = (("pac","PAC"),("sho","SHO"),("pas","PAS"),("dri","DRI"),("def","DEF"),("phy","PHY"))
    if not all(card.get(k) for k, _ in keys):
        return ""
    return "\n".join(f"`{l}` **{card[k]:02}**  {stat_bar(card[k])}" for k, l in keys)

def card_embed(card, cid=None, title_prefix="", color=None):
    """Build a premium styled card embed (stars / stats / ability are optional)."""
    col    = color or C_BLUE
    stars  = STAR_MAP.get(card.get("stars")) if card.get("stars") else None

    desc = (
        (f"{stars}  ·  " if stars else "") + f"`{pos_label(card)}` Position\n"
        f"`OVR {card['ovr']}`  ·  Value {COIN} **{card_value(card):,}**\n"
    )
    embed = discord.Embed(
        title=f"{title_prefix}{card['name']}",
        description=desc,
        color=col
    )
    set_card_image(embed, card)

    _keys = (("pac", "PAC"), ("sho", "SHO"), ("pas", "PAS"), ("dri", "DRI"), ("def", "DEF"), ("phy", "PHY"))
    if all(card.get(k) for k, _ in _keys):
        stats = "\n".join(
            f"{stat_emoji(card[k])} `{lbl}`  **{card[k]:02}**  {stat_bar(card[k])}" for k, lbl in _keys)
        embed.add_field(name=f"📊  Overall Rating  ·  **{card['ovr']}** OVR", value=stats, inline=False)
    ab = (card.get("ability") or "").strip()
    if ab and ab.lower() != "none":
        embed.add_field(name="⚡  Special Ability", value=f"*〝 {ab} 〞*", inline=False)

    footer = f"Card #{cid}  ·  Blue Lock TCG" if cid else "Blue Lock TCG"
    embed.set_footer(text=footer)
    return embed

# ── HOW TO ADD IMAGES ─────────────────────────────────────────────────────────
# For each card, paste the image URL in the "image" field below.
# Example: "image": "https://i.imgur.com/yourimage.png"
# Leave as "" to show no image for that card.
# ──────────────────────────────────────────────────────────────────────────────

CARDS_RAW = {
    1:  {"name":"Isagi Yoichi",     "position":"ST",  "stars":5,"ability":"Weapon: SHO +30% when losing",
         "pac":95,"sho":99,"pas":88,"dri":92,"def":45,"phy":82,
         "image":"",
         "ovr":83},   # ← paste Isagi image URL here

    2:  {"name":"Rin Itoshi",       "position":"RM",  "stars":5,"ability":"Perfect Playmaker: All stats +10%",
         "pac":93,"sho":97,"pas":92,"dri":95,"def":50,"phy":88,
         "image":"",
         "ovr":85},   # ← paste Rin Itoshi image URL here

    3:  {"name":"Itoshi Sae",       "position":"RM",  "stars":5,"ability":"World-class Vision: PAS +25%",
         "pac":90,"sho":91,"pas":99,"dri":94,"def":55,"phy":80,
         "image":"",
         "ovr":84},   # ← paste Itoshi Sae image URL here

    9:  {"name":"Lavinho",          "position":"RW",  "stars":5,"ability":"Samba Dribble: DRI ignores 15% DEF",
         "pac":97,"sho":92,"pas":85,"dri":99,"def":40,"phy":78,
         "image":"",
         "ovr":81},   # ← paste Lavinho image URL here

    10: {"name":"Julian Loki",      "position":"LW",  "stars":4,"ability":"Phantom Goal: 10% instant goal chance",
         "pac":94,"sho":93,"pas":88,"dri":91,"def":42,"phy":85,
         "image":"",
         "ovr":82},   # ← paste Julian Loki image URL here

    12: {"name":"Noel Noa",         "position":"ST",  "stars":5,"ability":"Kaiser: Cannot be dodged",
         "pac":88,"sho":99,"pas":80,"dri":87,"def":60,"phy":96,
         "image":"",
         "ovr":85},   # ← paste Noel Noa image URL here

    4:  {"name":"Bachira Meguru",   "position":"LM",  "stars":3,"ability":"Monster: 20% dodge chance",
         "pac":89,"sho":82,"pas":80,"dri":95,"def":38,"phy":72,
         "image":"",
         "ovr":76},   # ← paste Bachira image URL here

    5:  {"name":"Nagi Seishiro",    "position":"LW",  "stars":3,"ability":"Genius Touch: First shot always crits",
         "pac":80,"sho":88,"pas":85,"dri":96,"def":35,"phy":70,
         "image":"",
         "ovr":75},   # ← paste Nagi image URL here

    6:  {"name":"Chigiri Hyoma",    "position":"RW",  "stars":3,"ability":"Lightning Speed: Always attacks first",
         "pac":99,"sho":82,"pas":75,"dri":88,"def":40,"phy":76,
         "image":"",
         "ovr":76},   # ← paste Chigiri image URL here

    7:  {"name":"Kunigami Rensuke", "position":"CB",  "stars":5,"ability":"Cannon Shot: SHO +25 on turn 1",
         "pac":75,"sho":88,"pas":65,"dri":70,"def":85,"phy":95,
         "image":"",
         "ovr":79},   # ← paste Kunigami image URL here

    8:  {"name":"Ego Jinpachi",     "position":"LM",  "stars":3,"ability":"Blue Lock Tactics: Team OVR +15%",
         "pac":72,"sho":78,"pas":88,"dri":80,"def":70,"phy":75,
         "image":"",
         "ovr":77},   # ← paste Ego image URL here

    11: {"name":"Adam Blake",       "position":"ST",  "stars":4,"ability":"Predator: SHO +20% vs high OVR",
         "pac":90,"sho":99,"pas":87,"dri":81,"def":62,"phy":91,
         "image":"",
         "ovr":85},   # ← paste Adam Blake image URL here

    13: {"name":"Raichi Jingo",     "position":"CB",  "stars":3,"ability":"Berserker: PHY +10 each turn",
         "pac":65,"sho":72,"pas":58,"dri":60,"def":82,"phy":88,
         "image":"",
         "ovr":70},   # ← paste Raichi image URL here

    14: {"name":"Sendou Ness",      "position":"ST",  "stars":3,"ability":"Headband Striker: 15% crit chance",
         "pac":74,"sho":78,"pas":65,"dri":72,"def":45,"phy":80,
         "image":"",
         "ovr":69},   # ← paste Sendou image URL here

    15: {"name":"Blue Lock Trainee","position":"ST",  "stars":1,"ability":"None",
         "pac":52,"sho":50,"pas":48,"dri":50,"def":30,"phy":55,
         "image":"",
         "ovr":47},   # ← paste image URL here

    16: {"name":"BL Rookie CB",     "position":"CB",  "stars":1,"ability":"None",
         "pac":40,"sho":38,"pas":42,"dri":40,"def":58,"phy":60,
         "image":"",
         "ovr":46},   # ← paste image URL here

    17: {"name":"BL Rookie LM",     "position":"LM",  "stars":1,"ability":"None",
         "pac":50,"sho":45,"pas":48,"dri":50,"def":32,"phy":48,
         "image":"",
         "ovr":45},   # ← paste image URL here

    18: {"name":"BL Rookie RM",     "position":"RM",  "stars":1,"ability":"None",
         "pac":50,"sho":45,"pas":48,"dri":50,"def":32,"phy":48,
         "image":"",
         "ovr":45},   # ← paste image URL here

    19: {"name":"BL Rookie LW",     "position":"LW",  "stars":1,"ability":"None",
         "pac":52,"sho":44,"pas":46,"dri":52,"def":30,"phy":46,
         "image":"",
         "ovr":45},   # ← paste image URL here

    20: {"name":"BL Rookie RW",     "position":"RW",  "stars":1,"ability":"None",
         "pac":52,"sho":44,"pas":46,"dri":52,"def":30,"phy":46,
         "image":"",
         "ovr":45},   # ← paste image URL here
}

# CARDS is used directly — OVR is set manually per card
# Old saved cards (custom_cards.json) may still carry a "rarity" key — it is simply ignored/removed.
for _c in CARDS_RAW.values():
    if isinstance(_c, dict):
        _c.pop("rarity", None)
CARDS = CARDS_RAW

# Apply any permanently-saved /createcard or /editcard changes on top of the
# hardcoded card list, so they survive bot restarts.
for _cid, _card in load_custom_cards().items():
    if _card is None:
        CARDS_RAW.pop(_cid, None)      # removed with /removecard
    else:
        CARDS_RAW[_cid] = _card

# FORMATIONS, PACKS, STAR_MAP etc. all imported from config.py

MAX_STARS = 5   # a card can be ranked up to 5 stars (stored internally as level 1..6)

def dupes_needed(level: int) -> int:
    return 1        # every star-up costs exactly one duplicate

def get_card_level(p: dict, cid: int) -> int:
    """Star level of a card ID = level of your BEST copy of it (teams use your best copy)."""
    best, found = 1, False
    for sid, c in (p.get("copies") or {}).items():
        if c == cid:
            found = True
            best = max(best, get_copy_level(p, sid))
    if not found:                                   # legacy fallback (before copies were synced)
        best = p.get("card_levels", {}).get(str(cid), 1)
    return min(best, MAX_STARS + 1)

def get_copy_level(p: dict, sid: str) -> int:
    """Level of ONE physical copy (stars are stored per serial, so new copies start at 0 stars)."""
    return min((p.get("copy_levels") or {}).get(sid, 1), MAX_STARS + 1)

def get_copy_ovr(p: dict, sid: str, cid: int) -> int:
    return CARDS[cid]["ovr"] + (get_copy_level(p, sid) - 1) * OVR_PER_LEVEL

def card_stars(p: dict, cid: int) -> int:
    return get_card_level(p, cid) - 1

STARDUST_STAR = "<:StarDust_Star:1572895776986636298>"   # custom emoji replacing the filled ★

def star_bar(stars: int) -> str:
    stars = max(0, min(MAX_STARS, stars))
    return STARDUST_STAR * stars + "☆" * (MAX_STARS - stars)

def get_card_ovr(p: dict, cid: int) -> int:
    base  = CARDS[cid]["ovr"]
    level = get_card_level(p, cid)
    return base + (level - 1) * OVR_PER_LEVEL

# ── Positions: a card can have several; playing a slot it fits gives +6 OVR, otherwise -9 ──
POS_FIT_BONUS   = 6
POS_FIT_PENALTY = 9
VALID_POSITIONS = ("ST", "LW", "RW", "CAM", "CM", "LM", "RM", "LB", "RB", "CB")

def card_positions(card: dict) -> list:
    """Every position a card can play; the main one (card['position']) always comes first."""
    main = card.get("position")
    out = [main] if main else []
    for x in (card.get("positions") or []):
        if x and x not in out:
            out.append(x)
    return out

def pos_label(card: dict) -> str:
    """'ST' or 'ST/LW' for display."""
    return "/".join(card_positions(card))

def parse_positions(text: str, main: str = None):
    """'lw, rw' -> (['ST','LW','RW'], None); returns (None, bad_token) on an unknown position."""
    import re as _rx
    out = [main] if main else []
    for tok in _rx.split(r"[,/\s]+", (text or "").upper()):
        if not tok:
            continue
        if tok not in VALID_POSITIONS:
            return None, tok
        if tok not in out:
            out.append(tok)
    return out, None

def slot_fit(cid: int, slot_key: str) -> int:
    """+6 if the card can play this slot's position, -9 if not."""
    return POS_FIT_BONUS if slot_key.rstrip("0123456789") in card_positions(CARDS[cid]) else -POS_FIT_PENALTY

def slot_card_ovr(p, cid: int, slot_key: str) -> int:
    """The card's OVR when playing this slot (level boost + position fit)."""
    base = get_card_ovr(p, cid) if p else CARDS[cid]["ovr"]
    return base + slot_fit(cid, slot_key)

# Match commentary lines
# ══════════════════════════════════════════════════════════════════════════════
# ARENA RANK SYSTEM
# ══════════════════════════════════════════════════════════════════════════════

# Ranks in ascending order. Each has: name, emoji, min ELO to enter, coin reward per win
ARENA_RANKS = [
    {"name": "Bronze",   "emoji": "<:bronze:1475768047967932562>", "min_rp": 0,    "coin_win": 100},
    {"name": "Silver",   "emoji": "<:silver:1475767999171657799>", "min_rp": 300,  "coin_win": 175},
    {"name": "Gold",     "emoji": "<:gold:1475768130352578583>",   "min_rp": 600,  "coin_win": 250},
    {"name": "Platinum", "emoji": "<:platnium:1475768409143771221>", "min_rp": 900, "coin_win": 350},
    {"name": "Supreme",  "emoji": "<:supreme:1475768447165267978>", "min_rp": 1200, "coin_win": 500},
    {"name": "Egoist",   "emoji": "<:top250:1475768493487161358>", "min_rp": 1500, "coin_win": 750},
]
ARENA_START_ELO = 100     # every new player starts here
ARENA_ELO_K     = 32      # max ELO swing per match (higher = faster movement)
# ELO can't go below 0 (Bronze floor)
ARENA_FLOOR = 0

# Season end rewards by rank (coins awarded when owner runs /seasonend)
SEASON_REWARDS = {
    "Bronze":   {"coins": 15_000, "frame": None},
    "Silver":   {"coins": 20_000, "frame": None},
    "Gold":     {"coins": 30_000, "frame": None},
    "Platinum": {"coins": 40_000, "frame": None},
    "Supreme":  {"coins": 50_000, "frame": "🖼️ Supreme Icon Frame"},
    "Egoist":   {"coins": 50_000, "frame": "🖼️ Egoist Icon Frame"},
}

def get_rank_info(rp: int) -> dict:
    """Return the rank dict the player is currently in based on ELO."""
    tier = ARENA_RANKS[0]
    for r in ARENA_RANKS:
        if rp >= r["min_rp"]:
            tier = r
    return tier

def get_next_rank(rp: int) -> dict | None:
    """Return the next rank above current, or None if already Egoist."""
    current = get_rank_info(rp)
    idx = ARENA_RANKS.index(current)
    return ARENA_RANKS[idx + 1] if idx + 1 < len(ARENA_RANKS) else None

def elo_change(h_elo: int, a_elo: int, h_score: float) -> tuple:
    """Standard ELO. h_score: 1 = home win, 0.5 = draw, 0 = home loss.
    Returns (home_delta, away_delta) as ints. The winner always gets at least +1."""
    exp_h = 1 / (1 + 10 ** ((a_elo - h_elo) / 400))
    d_h = round(ARENA_ELO_K * (h_score - exp_h))
    d_a = round(ARENA_ELO_K * ((1 - h_score) - (1 - exp_h)))
    if h_score == 1:   d_h = max(1, d_h)
    elif h_score == 0: d_a = max(1, d_a)
    return d_h, d_a

def elo_delta(player_elo: int, opp_elo: int, score: float) -> int:
    """ELO change for ONE player. Expected = 1/(1+10^((opp-player)/400)); change = K*(score-expected).
    score: win 1, draw 0.5, loss 0. A win is always worth at least +1."""
    exp = 1 / (1 + 10 ** ((opp_elo - player_elo) / 400))
    d = round(ARENA_ELO_K * (score - exp))
    return max(1, d) if score == 1 else d

def rp_bar(rp: int) -> str:
    """Visual ELO progress bar toward next rank."""
    current = get_rank_info(rp)
    nxt     = get_next_rank(rp)
    if not nxt:
        return "▰▰▰▰▰▰▰▰▰▰  **MAX RANK**"
    seg_rp  = nxt["min_rp"] - current["min_rp"]
    prog    = rp - current["min_rp"]
    filled  = min(10, int((prog / seg_rp) * 10))
    bar     = "▰" * filled + "▱" * (10 - filled)
    pct     = min(100, int((prog / seg_rp) * 100))
    return f"{bar}  **{pct}%**  ({prog}/{seg_rp} ELO)"

# ── Match Commentary ──────────────────────────────────────────────────────────
COMMENTARY = {
    # Commentary is deliberately written in the energetic, action-by-action style
    # used by the arena match examples.
    "goal": [
        "{scorer} unleashes a shot! BOOM! **GOAL!!!**",
        "{scorer} Shoots!!! AND IT WENT TO THE BACK OF THE NET!!!",
        "{scorer} winds up and strikes! AND IT'S A **GOAL!!!**",
        "{scorer} sees the opening and FIRES! **GOAL!!!** Pure ego!",
        "No hesitation from {scorer} — AND IT'S IN!!!",
        "{scorer} finds the tiniest gap… WHAT A FINISH! **GOAL!!!**",
    ],
    "save": [
        "{scorer} unleashes a shot! Denied! {defender} stands tall!",
        "{scorer} Shoots!!! {defender} BLOCKED IT!!!",
        "{scorer} winds up and strikes! {defender} shuts down the shot!",
        "{scorer} fires! {defender} gets in the way — NOT TODAY!",
    ],
    "loose": [
        "{scorer} unleashes a shot! {defender} gets a touch on it! The ball spills loose… {mid} reacts the fastest — they take it!",
        "{scorer} Shoots!!! The keeper parries it away! A scramble begins… {mid} claims the rebound!",
        "{scorer} fires! The shot is blocked into the air! An aerial duel is incoming… {mid} gets there first!",
    ],
    "miss": [
        "{scorer} unleashes a shot! WIDE!",
        "{scorer} Shoots!!! Off target — so close!",
        "{scorer} goes for glory… but sends it over the bar!",
        "{scorer} lines it up and fires — just past the post!",
    ],
    "chance": [
        "{scorer} threads a dangerous ball through… but {defender} reads it and cuts it out!",
        "{scorer} breaks into space! {defender} gets across and blocks the attempt!",
        "{scorer} takes aim! {defender} gets a crucial deflection!",
        "{scorer} finds room for the shot — {defender} gets a foot in!",
    ],
    "defense": [
        "{defender} wins the duel with pure ego and clears the danger!",
        "{defender} yoinks the ball from {scorer} like a cartoon thief.",
        "{scorer} tries to break through, but {defender} tackles them immediately!",
        "{defender} reads the pass perfectly — interception!",
        "{defender} refuses to lose the duel and wins possession!",
        "{defender} steps in at exactly the right moment — ball recovered!",
    ],
    "pressure": [
        "{team} are pressing high — forcing a mistake in midfield!",
        "{team} win the ball back instantly — relentless pressure!",
        "{team} are on the front foot, pushing forward again!",
        "The midfield battle is heating up — neither side gives an inch!",
    ],
    "foul": [
        "A foul on {scorer}! Free kick awarded.",
        "Late challenge! The referee awards a free kick to {team}.",
    ],
}


# Build-up beats that lead into a chance (presentation only — they never change the score or the odds).
# {a} = player on the ball · {b} = who receives it · {opp} = the defender he beat. Second item: who ends up with the ball.
BUILDUP = {
    "dribble": [
        ("{a} Dribbles...", "a"),
        ("{a} drives forward with the ball glued to their boots...", "a"),
        ("{a} glides past the first challenge...", "a"),
        ("{a} takes on {opp} — and wins!", "a"),
        ("{a} cuts inside and leaves {opp} chasing!", "a"),
    ],
    "pass": [
        ("The lane is clear! {a} threads an effortless ball to the free {b}!", "b"),
        ("Nobody challenges {a}, and {b} is screaming for it — simple pass delivered!", "b"),
        ("{a} beats their marker and slides an easy pass to {b}!", "b"),
        ("{a} spots the run and slips a perfect ball into {b}'s path!", "b"),
        ("A clever pass from {a} finds {b} in space!", "b"),
        ("{a} launches a long pass toward {b}!", "b"),
    ],
    "duel": [
        ("{a} wins the duel with pure ego and launches the ball to {b}!", "b"),
        ("{a} yoinks the ball from {opp} like a cartoon thief.", "a"),
        ("{a} muscles past {opp} and keeps the attack alive!", "a"),
        ("{a} refuses to lose the battle and pokes the ball toward {b}!", "b"),
    ],
}


# ── Playstyle commentary ──────────────────────────────────────────────────────
# Used when the player involved has that playstyle (about 65% of the time).
# kinds: goal / miss / chance (creator) / defense (defender); add "_late" for minute 75+.
# {scorer} = the player named in the line, {defender} = the defender.
PS_COMMENTARY = {
    # ── Forwards ──
    "Poacher": {
        "goal": ["**GOAL!** {scorer} pounces on the loose ball — a pure poacher's finish!",
                 "**GOAL!** Right place, right time again! {scorer} gobbles up the rebound!"],
        "miss": ["{scorer} lurks in the box, but the poacher's chance goes begging — wide!"]},
    "Target Man": {
        "goal": ["**GOAL!** {scorer} muscles the defender off the ball and powers it home!",
                 "**GOAL!** Strength wins out! {scorer} holds the ball up, turns and finishes!"],
        "miss": ["{scorer} wins the physical battle, but the finish is off target!"]},
    "Locked Attack": {
        "goal": ["**GOAL!** {scorer} wins it back and finishes in one move — relentless!"],
        "miss": ["{scorer} hunts down the ball and shoots — straight at the keeper!"]},
    "Complete Forward": {
        "goal": ["**GOAL!** The complete forward! {scorer} holds it up, makes the run and finishes!"],
        "miss": ["{scorer} does everything right except the finish — wide!"]},
    "Clutch Finisher": {
        "goal": ["**GOAL!** {scorer} steps up and delivers — cool as you like!"],
        "goal_late": ["**GOAL!** Clutch! {scorer} delivers late in the game — ice in the veins!",
                      "**GOAL!** The big moment, the big finish! {scorer} was born for this!"],
        "miss_late": ["{scorer} has the chance to be the hero but fires it wide!"]},
    "Shadow Striker": {
        "goal": ["**GOAL!** Out of nowhere! {scorer} appears from the shadows and buries it!",
                 "**GOAL!** The second ball falls to {scorer} — and he does not miss!"],
        "miss": ["{scorer} lurks on the edge of the box, but the shot is blocked away!"]},
    "Workhorse": {
        "goal": ["**GOAL!** {scorer} has worked all game for this — tireless effort rewarded!"],
        "chance": ["{scorer} drops deep, wins it and feeds the midfield — the team ticks!"]},
    # ── Wingers ──
    "Speedster": {
        "goal": ["**GOAL!** Pace! {scorer} leaves the defense for dead and slots it home!"],
        "miss": ["{scorer} burns past everyone, but the finish lets him down!"],
        "chance": ["{scorer} is off like a rocket — the defense cannot keep up!"]},
    "Inverted Winger": {
        "goal": ["**GOAL!** {scorer} cuts in on his strong foot and bends it into the far corner!"],
        "miss": ["{scorer} cuts inside and curls it just wide!"],
        "chance": ["{scorer} drifts inside looking for the shot — blocked!"]},
    "Traditional Winger": {
        "goal": ["**GOAL!** Byline, cross, finish! Classic wing play and {scorer} is there to score!"],
        "chance": ["{scorer} hugs the touchline and whips in a cross — dangerous!"]},
    "Dribbling Maestro": {
        "goal": ["**GOAL!** {scorer} dances past two defenders and finishes — pure artistry!"],
        "miss": ["{scorer} dribbles past everyone but runs out of room — shot blocked!"],
        "chance": ["{scorer} skips past his marker with a stepover — the crowd rises!"]},
    "Off-the-ball Runner": {
        "goal": ["**GOAL!** {scorer} makes the run nobody tracks and is there to finish!"],
        "miss_late": ["{scorer} is running on empty — the shot is weak and easily saved."],
        "chance": ["{scorer} makes a clever run in behind — the ball just evades him!"]},
    "Explosive Passes": {
        "chance": ["{scorer} threads an explosive pass through the lines — chance created!"]},
    "Wide Target Man": {
        "goal": ["**GOAL!** {scorer} outmuscles his man on the flank and drives it home!"],
        "chance": ["{scorer} wins the aerial duel on the wing and lays it off!"]},
    # ── Midfielders ──
    "Playmaker": {
        "goal": ["**GOAL!** The playmaker gets on the scoresheet! {scorer} arrives late and finishes!"],
        "chance": ["{scorer} pulls the strings in midfield — a defense-splitting pass!"]},
    "Box to Box": {
        "goal": ["**GOAL!** {scorer} covers the whole pitch and ends up in the box to finish!"],
        "chance": ["{scorer} drives forward from deep, box to box — dangerous!"],
        "defense": ["{defender} tracks back, wins the ball and starts the counter!"]},
    "Anchor": {
        "defense": ["{defender} sits deep and snuffs out the danger — the anchor holds firm!"]},
    "Aggressive Game": {
        "goal": ["**GOAL!** Attack, attack, attack! {scorer} finishes off the aggressive move!"],
        "miss": ["{scorer} goes for glory but sends it wide — too eager!"],
        "chance": ["{scorer} goes all-in on the attack — shot blocked!"]},
    "LongShot Specialist": {
        "goal": ["**GOAL!** Screamer! {scorer} unleashes a rocket from distance!"],
        "miss": ["{scorer} tries his luck from 30 yards — flies over the bar!"],
        "chance": ["{scorer} lets fly from distance — the keeper does well to tip it away!"]},
    "Tempo Controller": {
        "goal": ["**GOAL!** Calm and composed, {scorer} picks his spot and finishes!"],
        "chance": ["{scorer} slows the game down, picks his moment and plays the killer ball!"]},
    "Lifted Pass": {
        "goal": ["**GOAL!** {scorer} gets on the end of a lofted ball and finishes!"],
        "chance": ["{scorer} floats a lifted ball into the box — chaos in the area!"]},
    # ── Fullbacks ──
    "Overlapping Threat": {
        "chance": ["{scorer} overlaps down the flank and delivers a dangerous ball!"],
        "defense": ["{defender} recovers well after bombing forward and makes the tackle!"]},
    "Defensive Minded": {
        "defense": ["{defender} stays disciplined and shuts the door!"]},
    "Crossing Machine": {
        "chance": ["{scorer} whips in a perfect cross — it just evades everyone!"]},
    "Dynamic Runner": {
        "chance": ["{scorer} powers up the wing — relentless running!"],
        "defense": ["{defender} sprints back to win the ball — an engine on the flank!"]},
    "Tactical Pressing": {
        "defense": ["{defender} presses perfectly and wins the ball high up the pitch!"]},
    "Counter Attack": {
        "chance": ["{scorer} releases a long ball on the counter — danger!"],
        "defense": ["{defender} wins it and launches the counter in one move!"]},
    "Sprint Merchant": {
        "chance": ["{scorer} is a blur down the flank — no one can keep up!"],
        "defense": ["{defender} outpaces the attacker and wins it cleanly!"],
        "defense_late": ["{defender} is tiring now — barely gets back in time!"]},
    # ── Centre-backs ──
    "Sweeper": {
        "defense": ["{defender} sweeps up behind the defense — danger cleared!"]},
    "Brick Wall": {
        "defense": ["{defender} is a brick wall — nothing gets through!"]},
    "Ball-Playing": {
        "chance": ["{scorer} plays a pinpoint ball out of defense — the attack is on!"],
        "defense": ["{defender} steps out, wins it and calmly plays out from the back!"]},
    "No-Nonsense": {
        "defense": ["{defender} wants no part of this — hoofs it clear, no nonsense!"]},
    "Last Man Standing": {
        "defense": ["{defender} is the last man — and he stops the attack dead!"],
        "defense_late": ["{defender} throws himself at it in the closing minutes — heroic defending!"]},
    "Aerial Dominator": {
        "defense": ["{defender} towers above everyone and heads it clear!"]},
    "Enforcer": {
        "defense": ["{defender} goes in hard — clean, but the crowd winces!"]},
}

def _ps_line(card, kind: str, minute: int, **fmt):
    """A playstyle-flavoured commentary line for this player, or None (then the normal line is used)."""
    d = PS_COMMENTARY.get((card or {}).get("_ps") or "", {})
    pool = (d.get(kind + "_late") if minute > 75 else None) or d.get(kind)
    if pool and random.random() < 0.65:
        return random.choice(pool).format(**fmt)
    return None

# ─── Playstyles inside the match sim ──────────────────────────────────────────
_STAT_KEYS = ("shoot", "pass", "drib", "counter", "second")
_ATT_POS, _DEF_POS, _MID_POS = ("ST", "LW", "RW"), ("CB", "LB", "RB"), ("CM", "CAM", "LM", "RM")

def _styles_for(pos: str) -> list:
    """Playstyles a card can pick, decided by its position (LM/RM can use winger AND full-back styles)."""
    out = list(STYLE_GROUPS.get(POSITION_GROUP.get(pos), []))
    if pos in ("LM", "RM"):
        out += [x for x in STYLE_GROUPS.get("FB", []) if x not in out]
    return out

def _valid_style(pos: str, name) -> bool:
    return bool(name) and name in PLAYSTYLES and name in _styles_for(pos)

def _style_mods(card: dict, st: dict) -> dict:
    """Stat modifiers of one card right now (base style + time/score specials + teammates' effects)."""
    m = dict.fromkeys(_STAT_KEYS, 0.0)
    if "_home" not in card:
        return m
    home, minute = card["_home"], st["minute"]
    ps = card.get("_ps")
    if ps:
        d = PLAYSTYLES[ps]
        for k, v in d.get("mods", {}).items():
            m[k] += v
        sp, lead = d.get("special"), st["lead"][home]
        if sp == "clutch":
            m["shoot"] += .30 if minute > 75 else (-.08 if minute < 30 else 0)
        elif sp == "shadow":
            m["shoot"] += .40 if st["sb_ready"][home] else -.10
        elif sp == "speedster":
            diff = st["n_att"][home] - st["n_def"][not home]
            if diff > 0:   m["shoot"] += .30; m["drib"] += .15
            elif diff == 0: m["shoot"] -= .08
            else:          m["shoot"] -= .25
        elif sp == "runner" and minute > 75:
            m["second"] -= d.get("mods", {}).get("second", 0)
            for k in ("shoot", "pass", "drib", "counter"):
                m[k] -= .08
        elif sp == "tempo":
            if lead > 0:   m["counter"] += .15; m["shoot"] -= .10
            elif lead < 0: m["shoot"] += .15;   m["counter"] -= .12
        elif sp == "sprint":
            if minute <= 45: m["drib"] += .30; m["counter"] += .20
            else:
                for k in _STAT_KEYS:
                    m[k] -= .12
    pos = card.get("position")
    for mate in st["roster"][home]:
        mp = mate.get("_ps")
        if not mp or mate is card:
            continue
        sp2 = PLAYSTYLES[mp].get("special")
        if sp2 == "workhorse" and pos in _MID_POS:
            m["pass"] += .06; m["second"] += .04
        elif sp2 == "sweeper" and pos in _DEF_POS:
            m["counter"] += .08
    return {k: v * PLAYSTYLE_POWER for k, v in m.items()}

def _ps_event_boost(sc: dict, mid: dict, cnt: dict):
    """Goal-chance bonus from per-chance specials. Returns (boost, is_corner)."""
    boost, corner = 0.0, False
    for c, role in ((sc, "sc"), (mid, "mid")):
        ps = c.get("_ps")
        if not ps or "_cid" not in c:
            continue
        sp, key = PLAYSTYLES[ps].get("special"), (c["_home"], c["_cid"])
        if sp == "trad_winger":
            cnt[key] = cnt.get(key, 0) + 1
            if cnt[key] % 2 == 0: boost += .20
        elif sp == "playmaker" and role == "mid":
            cnt[key] = cnt.get(key, 0) + 1
            if cnt[key] % 3 == 0: boost += .25
        elif sp == "explosive" and role == "mid":
            boost += .12
        elif sp == "maestro" and random.random() < .30:
            boost += .25
        elif sp == "lifted" and role == "mid" and random.random() < .20:
            boost += .12; corner = True
    return boost * PLAYSTYLE_POWER, corner

# ─── Arena coaching ───────────────────────────────────────────────────────────
# Coaching gives SMALL buffs only. Points per category (max 20) -> bonus rating (per-point values
# below) -> tiny fraction via COACH_SCALE, capped per category and in total so it can never
# outweigh card stats / OVR. Each category only touches its own action (no double-counting).
COACH_CATS = ("drib", "counter", "pass", "shoot", "second")
COACH_LABEL = {"drib": "Dribbles", "counter": "Counter", "pass": "Passes", "shoot": "Shoot", "second": "2nd Ball"}
COACH_MAX_POINTS = 20
COACH_PER_POINT = {"drib": 3.0, "counter": 1.75, "pass": 4.0, "shoot": 4.0, "second": 3.0}
COACH_SCALE = .001            # bonus rating -> multiplier fraction (Passes 3/20 = +12 -> +1.2%)
COACH_CAT_CAP = .06           # max fraction any one category can give
COACH_TOTAL_CAP = .08         # open-play goal chance is never moved more than +/-8% by coaching+formation
COACH_START_SLOTS, COACH_MAX_SLOTS, COACH_MAX_LEVEL = 1, 4, 50
# Coin cost to upgrade FROM level n to n+1 (index n-1). Lv25-Lv50 are 100,000 each.
COACH_COSTS = [8000, 9000, 10000, 11000, 12000, 13500, 15000, 17500, 20000, 22500, 25000, 27500,
               30000, 33500, 37000, 42000, 48000, 54000, 60000, 66000, 72000, 78000, 84000, 90000] + [100000] * 26

def coach_upgrade_cost(level: int):
    """Coins to go from `level` to the next, or None at max level."""
    level = int(level)
    return None if level >= COACH_MAX_LEVEL else COACH_COSTS[max(1, level) - 1]

def coach_upgrade(p: dict, amount="1"):
    """Upgrade `amount` levels ("all" = as many as you can afford). Returns (ok, message)."""
    c = p.setdefault("coaching", coach_default())
    amount = str(amount).strip().lower()
    want = 10**6 if amount == "all" else (int(amount) if amount.isdigit() else 0)
    if want < 1:
        return False, "Enter a positive number or `all`."
    if coach_upgrade_cost(c.get("level", 1)) is None:
        return False, "Coaching is already at max level."
    done = spent = 0
    while done < want:
        cost = coach_upgrade_cost(c.get("level", 1))
        if cost is None or int(p.get("coins", 0)) < cost:
            break
        p["coins"] = int(p.get("coins", 0)) - cost
        c["level"] = int(c.get("level", 1)) + 1
        done += 1; spent += cost
    if not done:
        need = coach_upgrade_cost(c.get("level", 1))
        return False, f"You need **{need:,}** coins to upgrade (you have {int(p.get('coins', 0)):,})."
    note = "" if done == want or amount == "all" else f" (could only afford {done} of {want})"
    return True, f"Coaching is now Level **{c['level']}/{COACH_MAX_LEVEL}** (+{done} level{'s' if done > 1 else ''}, -{spent:,} coins){note}. +{done} coaching point{'s' if done > 1 else ''}."

# Formation matchup (rock-paper-scissors, small): attacker's formation vs defender's formation.
FORMATION_EDGE = .03
_FORM_BEATS = {"Offensive": "Neutral", "Neutral": "Defensive", "Defensive": "Offensive"}

def _form_kind(name: str) -> str:
    return str(name or DEFAULT_FORMATION).split()[0]

def formation_edge(att_form: str, def_form: str) -> float:
    """+FORMATION_EDGE if the attacker's formation counters the defender's, -FORMATION_EDGE if countered."""
    a, d = _form_kind(att_form), _form_kind(def_form)
    if _FORM_BEATS.get(a) == d:
        return FORMATION_EDGE
    if _FORM_BEATS.get(d) == a:
        return -FORMATION_EDGE
    return 0.0

def coach_default() -> dict:
    return {"level": 1, "slots": COACH_START_SLOTS, "active": "1",
            "presets": {"1": dict.fromkeys(COACH_CATS, 0)}, "assign": {}}

def coach_points_cap(level: int) -> int:
    return max(0, int(level))            # 1 coaching point per level

def coach_spent(preset: dict) -> int:
    return sum(int(preset.get(k, 0)) for k in COACH_CATS)

def coach_allocate(p: dict, cat: str, pts: int, preset_id: str = None):
    """Add (or, if negative, remove) points in one category of a preset. Returns (ok, message)."""
    if cat not in COACH_CATS:
        return False, "Unknown category."
    c = p.setdefault("coaching", coach_default())
    pid = str(preset_id or c.get("active", "1"))
    if pid not in c["presets"]:
        return False, "That preset slot isn't unlocked."
    pre = c["presets"][pid]
    new = int(pre.get(cat, 0)) + int(pts)
    if new < 0 or new > COACH_MAX_POINTS:
        return False, f"{COACH_LABEL[cat]} must stay between 0 and {COACH_MAX_POINTS}."
    if coach_spent(pre) + int(pts) > coach_points_cap(c.get("level", 1)):
        return False, "Not enough coaching points for your level."
    pre[cat] = new
    return True, f"{COACH_LABEL[cat]}: {new}/{COACH_MAX_POINTS} (+{new * COACH_PER_POINT[cat]:g})"

def coach_unlock_slot(p: dict):
    c = p.setdefault("coaching", coach_default())
    if int(c.get("slots", 1)) >= COACH_MAX_SLOTS:
        return False, "All preset slots are unlocked."
    c["slots"] = int(c.get("slots", 1)) + 1
    c["presets"][str(c["slots"])] = dict.fromkeys(COACH_CATS, 0)
    return True, f"Preset slot {c['slots']}/{COACH_MAX_SLOTS} unlocked."

def coach_mods(player: dict, team: dict = None) -> dict:
    """Small capped multiplier fractions per category for this player's preset (team assignment, else active)."""
    out = dict.fromkeys(COACH_CATS, 0.0)
    c = (player or {}).get("coaching")
    if not c:
        return out
    pid = (c.get("assign") or {}).get((team or {}).get("name")) or c.get("active", "1")
    pre = (c.get("presets") or {}).get(str(pid)) or {}
    for k in COACH_CATS:
        pts = max(0, min(COACH_MAX_POINTS, int(pre.get(k, 0) or 0)))
        out[k] = min(COACH_CAT_CAP, pts * COACH_PER_POINT[k] * COACH_SCALE)
    return out

def arena_match_probabilities(home_ovr: int, away_ovr: int, tactical_modifier: float = 0.0) -> dict:
    """Balanced OVR model. Returns the home/away/draw probabilities and effective OVR gap."""
    base_gap = float(home_ovr) - float(away_ovr)
    tactical_modifier = max(-8.0, min(8.0, float(tactical_modifier)))
    effective_gap = base_gap + tactical_modifier
    decisive_home = 1.0 / (1.0 + __import__("math").exp(-max(-100.0, min(100.0, effective_gap / 35.0))))
    draw = max(0.10, 0.25 - 0.0025 * abs(effective_gap))
    home = (1.0 - draw) * decisive_home
    away = (1.0 - draw) * (1.0 - decisive_home)
    # Normalize away tiny floating-point drift so the three outcomes total exactly 1.
    total = home + away + draw
    return {
        "base_gap": base_gap, "tactical_modifier": tactical_modifier,
        "effective_gap": effective_gap, "home_win": home / total,
        "away_win": away / total, "draw": draw / total,
    }


def arena_tactical_modifier(home_team: dict, away_team: dict, hp: dict = None, ap: dict = None) -> float:
    """Small team-level tactical adjustment; positional OVR fit is already in team_total_ovr."""
    edge = 0.0
    h_name = home_team.get("formation", DEFAULT_FORMATION)
    a_name = away_team.get("formation", DEFAULT_FORMATION)
    edge += 1.5 * (formation_edge(h_name, a_name) / FORMATION_EDGE if FORMATION_EDGE else 0.0)

    def positions(team):
        out = []
        for slot, cid in (team.get("slots") or {}).items():
            if cid in CARDS:
                out.append(slot.rstrip("0123456789"))
        return out

    hp_pos, ap_pos = positions(home_team), positions(away_team)
    h_wide = sum(pos in ("LW", "RW") for pos in hp_pos)
    a_wide = sum(pos in ("LW", "RW") for pos in ap_pos)
    h_fullbacks = sum(pos in ("LB", "RB") for pos in hp_pos)
    a_fullbacks = sum(pos in ("LB", "RB") for pos in ap_pos)
    # Wingers are less effective when the opponent fields natural fullback coverage.
    edge += max(-2.0, min(2.0, 0.65 * ((h_wide * a_fullbacks) - (a_wide * h_fullbacks))))

    def style_score(team, player):
        styles = (player or {}).get("playstyles") or {}
        chosen = [styles.get(str(cid)) for cid in (team.get("slots") or {}).values() if cid]
        # Counter Attack and Tempo Controller provide a small situational tactical edge;
        # no direct card stat/playstyle bonus is added here, avoiding double counting.
        return 0.35 * chosen.count("Counter Attack") + 0.20 * chosen.count("Tempo Controller")
    edge += max(-1.0, min(1.0, style_score(home_team, hp) - style_score(away_team, ap)))

    hc, ac = coach_mods(hp, home_team), coach_mods(ap, away_team)
    def coaching_score(mods):
        return (mods.get("shoot", 0) + mods.get("pass", 0) + mods.get("drib", 0)
                - 0.65 * mods.get("counter", 0) + 0.25 * mods.get("second", 0))
    edge += max(-2.0, min(2.0, 12.0 * (coaching_score(hc) - coaching_score(ac))))
    return max(-8.0, min(8.0, edge))


def simulate_match(home_team: dict, away_team: dict, home_name: str, away_name: str, hp: dict = None, ap: dict = None, a_ovr_override: int = None):
    """Simulate a 90-minute 5v5 match using balanced OVR, tactical strength and the existing event engine."""
    h_ovr = team_total_ovr(home_team, hp)
    a_ovr = team_total_ovr(away_team, ap) if a_ovr_override is None else a_ovr_override
    h_form = FORMATIONS.get(home_team.get("formation", DEFAULT_FORMATION), FORMATIONS[DEFAULT_FORMATION])
    a_form = FORMATIONS.get(away_team.get("formation", DEFAULT_FORMATION), FORMATIONS[DEFAULT_FORMATION])

    def roster(team, player, home):
        styles = (player or {}).get("playstyles") or {}
        out = []
        for slot, cid in (team.get("slots") or {}).items():
            if cid and cid in CARDS:
                c = dict(CARDS[cid])
                slot_pos = slot.rstrip("0123456789")
                if slot_pos in card_positions(c):
                    c["position"] = slot_pos
                c.update(
                    _cid=cid, _home=home,
                    _ps=styles.get(str(cid)) if _valid_style(c["position"], styles.get(str(cid))) else None,
                    _st={"sht": 0, "gl": 0, "pas": 0, "stl": 0, "blk": 0, "int": 0, "sb": 0},
                )
                out.append(c)
        return out

    h_r, a_r = roster(home_team, hp, True), roster(away_team, ap, False)
    # Keep the simulator safe even if an old/unfinished team has empty slots.
    for rows, team_name, home in ((h_r, home_name, True), (a_r, away_name, False)):
        if not rows:
            rows.append({
                "name": team_name, "position": "ST", "positions": ["ST"],
                "pac": 70, "sho": 70, "pas": 70, "dri": 70, "def": 70, "phy": 70,
                "ovr": 70, "_cid": None, "_home": home, "_ps": None,
                "_st": {"sht": 0, "gl": 0, "pas": 0, "stl": 0, "blk": 0, "int": 0, "sb": 0},
            })
    def pool(rows, positions):
        return [c for c in rows if c.get("position") in positions]

    h_att, a_att = pool(h_r, _ATT_POS) or h_r, pool(a_r, _ATT_POS) or a_r
    h_def_p, a_def_p = pool(h_r, _DEF_POS) or h_r, pool(a_r, _DEF_POS) or a_r
    h_mid, a_mid = pool(h_r, _MID_POS) or h_r, pool(a_r, _MID_POS) or a_r

    def pn(card):
        return card.get("name", "Unknown") if isinstance(card, dict) else str(card)

    def stat(card, key, default=70):
        # Individual card stats (SHO/DRI/PAS/DEF/PHY/PAC) are intentionally ignored: every card
        # counts as a neutral 80, the pivot value the formulas below are centred on. Match
        # strength therefore comes only from OVR, formation, playstyles and coaching.
        return 80.0

    def weighted_pick(rows, key, secondary=None):
        rows = list(rows)
        if not rows:
            return None
        weights = []
        for c in rows:
            w = 0.25 + stat(c, key) / 100.0
            if secondary:
                w += 0.35 * stat(c, secondary) / 100.0
            weights.append(w)
        return random.choices(rows, weights=weights, k=1)[0]

    def avg(rows, fn, default=75.0):
        return sum(fn(c) for c in rows) / len(rows) if rows else default

    # Individual card stats now influence team strength, not just the summed OVR.
    h_attack_stats = avg(h_r, lambda c: .40 * stat(c, "sho") + .25 * stat(c, "dri") + .20 * stat(c, "pas") + .15 * stat(c, "pac"))
    a_attack_stats = avg(a_r, lambda c: .40 * stat(c, "sho") + .25 * stat(c, "dri") + .20 * stat(c, "pas") + .15 * stat(c, "pac"))
    h_def_stats = avg(h_r, lambda c: .55 * stat(c, "def") + .25 * stat(c, "phy") + .20 * stat(c, "pac"))
    a_def_stats = avg(a_r, lambda c: .55 * stat(c, "def") + .25 * stat(c, "phy") + .20 * stat(c, "pac"))

    h_co, a_co = coach_mods(hp, home_team), coach_mods(ap, away_team)
    h_fe = formation_edge(home_team.get("formation", DEFAULT_FORMATION), away_team.get("formation", DEFAULT_FORMATION))
    a_fe = -h_fe

    # Convert the same logistic OVR model used by /arena-test into a restrained
    # attack/possession multiplier. Tactical OVR modifiers are capped at +/-8.
    tactical_edge = arena_tactical_modifier(home_team, away_team, hp, ap)
    match_odds = arena_match_probabilities(h_ovr, a_ovr, tactical_edge)
    effective_gap = match_odds["effective_gap"]
    strength_ratio = __import__("math").exp(max(-80.0, min(80.0, effective_gap)) / 140.0)
    h_ovr_power = max(0.78, min(1.28, strength_ratio ** 0.5))
    a_ovr_power = max(0.78, min(1.28, (1.0 / strength_ratio) ** 0.5))
    h_atk = max(1.0, h_ovr * h_ovr_power * h_form["atk_bonus"] * (.50 + h_attack_stats / 100.0))
    a_atk = max(1.0, a_ovr * a_ovr_power * a_form["atk_bonus"] * (.50 + a_attack_stats / 100.0))
    h_def = max(1.0, h_ovr * h_ovr_power * h_form["def_bonus"] * (.50 + h_def_stats / 100.0))
    a_def = max(1.0, a_ovr * a_ovr_power * a_form["def_bonus"] * (.50 + a_def_stats / 100.0))

    def lineup(team, player):
        out = []
        for slot, cid in (team.get("slots") or {}).items():
            if cid and cid in CARDS:
                out.append((CARDS[cid]["name"], CARDS[cid]["position"], slot_card_ovr(player, cid, slot)))
        return out

    h_goals, a_goals, events = [], [], []
    h_assists, a_assists, ball = {}, {}, {}

    def emit(minute, line, goal, is_home):
        """Record commentary together with the exact possession state at this event."""
        events.append((minute, line, goal, is_home, ball.get(minute)))
    corners, fkicks, fouls = {True: 0, False: 0}, {True: 0, False: 0}, 0
    mins_used = set()
    st = {
        "minute": 1,
        "lead": {True: 0, False: 0},
        "sb_ready": {True: False, False: False},
        "n_att": {True: len(h_att), False: len(a_att)},
        "n_def": {True: len(h_def_p), False: len(a_def_p)},
        "roster": {True: h_r, False: a_r},
    }
    style_counts = {}

    def bump(card, key):
        if isinstance(card, dict) and card.get("_st") is not None:
            card["_st"][key] += 1

    def rand_min(half):
        lo, hi = (1, 45) if half == 1 else (46, 90)
        available = [m for m in range(lo, hi + 1) if m not in mins_used]
        if not available:
            return random.randint(lo, hi)
        minute = random.choice(available)
        mins_used.add(minute)
        return minute

    def build_up(minute, prev_m, is_home, attacking, shooter, creator, defender):
        """Write connected, presentation-only passes/dribbles before the already-resolved chance."""
        free = [m for m in range(max(prev_m + 1, minute - 8), minute) if m not in mins_used]
        if not free:
            return
        # Most attacks get a short two-beat sequence; some stay quick with one beat.
        count = 2 if len(free) >= 2 and random.random() < 0.68 else 1
        chosen_minutes = sorted(random.sample(free, min(count, len(free))))
        first = weighted_pick(attacking, "dri", "pac") or creator or shooter
        receiver = creator if creator is not shooter else shooter
        if first is receiver:
            first = next((c for c in attacking if c is not shooter and c is not receiver), shooter)

        for idx, m in enumerate(chosen_minutes):
            final_beat = idx == len(chosen_minutes) - 1
            if final_beat:
                a, b = receiver, shooter
                if a is b:
                    line = f"{pn(first)} carries into space and slips the ball into {pn(shooter)}'s path!"
                else:
                    line = random.choice([
                        f"{pn(a)} spots {pn(b)}'s run and threads a pass through the defensive line!",
                        f"A sharp one-two! {pn(a)} releases {pn(b)} into the attacking space!",
                        f"{pn(a)} looks up and slides a perfectly weighted pass to {pn(b)}!",
                    ])
                ball[m] = (is_home, shooter)
            else:
                line = random.choice([
                    f"{pn(first)} wins the ball and drives forward, drawing {pn(defender)} out!",
                    f"{pn(first)} takes on {pn(defender)} and squeezes past the challenge!",
                    f"{pn(first)} carries through midfield as the defence retreats!",
                ])
                ball[m] = (is_home, receiver if receiver is not shooter else first)
            mins_used.add(m)
            emit(m, line, False, is_home)

    def add_goal(is_home, minute, scorer, assister=None):
        scorer_name = pn(scorer)
        bump(scorer, "sht")
        bump(scorer, "gl")
        (h_goals if is_home else a_goals).append((minute, scorer_name))
        if assister and assister is not scorer:
            (h_assists if is_home else a_assists)[minute] = pn(assister)
            bump(assister, "pas")
        other_mid = a_mid if is_home else h_mid
        restart = weighted_pick(other_mid, "pas")
        if restart:
            ball[minute] = (not is_home, restart)

    def second_ball_won(is_home, creator, defender):
        """Open-play second-ball duel: PHY decides, coaching 2nd Ball nudges it for the attacking side."""
        co_a, co_d = (h_co, a_co) if is_home else (a_co, h_co)
        edge = co_a["second"] - co_d["second"]
        return random.random() < max(.25, min(.75, .50 + (stat(creator, "phy") - stat(defender, "phy")) / 250.0 + edge))

    def resolve_corner(minute, is_home, attacking, defending, taker, target, marker, team_name):
        """Resolve a corner with connected commentary; match probabilities remain unchanged."""
        corners[is_home] += 1
        co_a, co_d = (h_co, a_co) if is_home else (a_co, h_co)

        # These are presentation-only beats. They describe the already-selected corner taker,
        # target and marker; they do not alter possession, stats, score or probabilities.
        ball[minute] = (is_home, taker)
        emit(minute, f"Corner awarded! The defence has put it behind!", False, is_home)
        if taker.get("_ps") == "Crossing Machine":
            emit(minute, f"{pn(taker)} steps up — the Crossing Machine is ready to deliver!", False, is_home)
            emit(minute, f"{pn(taker)} whips a dangerous ball into the box! {pn(target)} attacks it!", False, is_home)
        else:
            emit(minute, f"{pn(taker)} places the ball and looks up at the penalty area...", False, is_home)
            emit(minute, f"{pn(taker)} swings it in! {pn(target)} moves to meet the delivery!", False, is_home)

        roll = random.random()
        aerial = (.50 * stat(target, "phy") + .30 * stat(target, "sho") + .20 * stat(target, "pac"))
        marking = (.60 * stat(marker, "def") + .40 * stat(marker, "phy"))
        corner_goal_p = max(.045, min(.17, .105 + (aerial - marking) / 500.0 + (stat(taker, "pas") - 75) / 900.0))
        # Coaching Passes improves the delivery; defending Counter helps the marking (each used once here).
        corner_goal_p = max(.045, min(.17, corner_goal_p * (1 + co_a["pass"]) * max(.92, 1 - co_d["counter"])))

        def corner_second_ball(minute, is_home, target, marker):
            # Only fires when the attacking side out-coaches the defence at 2nd Ball, so matches
            # with no coaching are unchanged. Small chance to recycle the corner for a follow-up shot.
            d = co_a["second"] - co_d["second"]
            if d > 0 and random.random() < min(.20, d * 3):
                bump(target, "sb")
                ball[minute] = (is_home, target)
                emit(minute, f"The clearance drops loose — {pn(target)} reacts first and wins the second ball!", False, is_home)
                if random.random() < .10:
                    add_goal(is_home, minute, target)
                    ball[minute] = (is_home, target)
                    emit(minute, f"{pn(target)} fires from the scramble — IT'S IN!!!", True, is_home)

        if roll < corner_goal_p:
            ball[minute] = (is_home, target)
            emit(minute, f"{pn(target)} rises above the marker and connects perfectly...", False, is_home)
            add_goal(is_home, minute, target, taker)
            ball[minute] = (is_home, target)
            emit(minute, f"⚽ GOAL!!! {pn(target)} powers the header into the net! {pn(taker)} gets the assist!", True, is_home)
        elif roll < corner_goal_p + .34:
            bump(marker, "blk")
            ball[minute] = (not is_home, marker)
            emit(minute, f"{pn(target)} rises for the header — but {pn(marker)} gets there first and clears it!", False, is_home)
            corner_second_ball(minute, is_home, target, marker)
        elif roll < corner_goal_p + .62:
            bump(target, "sht")
            ball[minute] = (not is_home, marker)
            emit(minute, f"{pn(target)} gets a powerful header away — {pn(marker)} gets in the way!", False, is_home)
            corner_second_ball(minute, is_home, target, marker)
        else:
            bump(marker, "int")
            ball[minute] = (not is_home, marker)
            emit(minute, f"{pn(taker)}'s delivery is read perfectly! {pn(marker)} intercepts it!", False, is_home)

    for half in (1, 2):
        prev_m = 0 if half == 1 else 45
        # 20–24 main attacking sequences; with build-up beats this creates a lively feed
        # similar in density to the user's 1'–90' example.
        attack_minutes = sorted(rand_min(half) for _ in range(random.randint(10, 12)))
        for minute in attack_minutes:
            st["minute"] = minute
            st["lead"] = {True: len(h_goals) - len(a_goals), False: len(a_goals) - len(h_goals)}
            h_mods = [_style_mods(c, st) for c in h_r]
            a_mods = [_style_mods(c, st) for c in a_r]
            h_second = min(1.25, max(.75, 1 + .35 * sum(x["second"] for x in h_mods)))
            a_second = min(1.25, max(.75, 1 + .35 * sum(x["second"] for x in a_mods)))
            is_home = random.random() < (h_atk * h_second) / max(1.0, h_atk * h_second + a_atk * a_second)
            if is_home:
                attacking, attack_pool, defend_pool = h_r, h_att, a_def_p
                midfield_pool, defending_mods = h_mid, a_mods
                attack_power, defend_power = h_atk, a_def
                team_name = home_name
            else:
                attacking, attack_pool, defend_pool = a_r, a_att, h_def_p
                midfield_pool, defending_mods = a_mid, h_mods
                attack_power, defend_power = a_atk, h_def
                team_name = away_name

            shooter_pool = attack_pool or attacking
            shooter = weighted_pick(shooter_pool, "sho", "dri") or random.choice(shooter_pool)
            creators = [c for c in (midfield_pool or attacking) if c is not shooter]
            creator = weighted_pick(creators, "pas", "dri") if creators else shooter
            defender = weighted_pick(defend_pool or (a_r if is_home else h_r), "def", "phy")
            if defender is None:
                defender = shooter

            # OVR + formation decide the matchup; individual SHO/PAS/DRI/DEF/PHY
            # adjust the actual duel and finishing chance.
            base_goal_p = .28 * (attack_power / max(1.0, attack_power + defend_power)) * 2.0
            shooter_mod = 1.0 + (stat(shooter, "sho") - 80) / 240.0
            creator_mod = 1.0 + (stat(creator, "pas") - 80) / 500.0
            dribble_mod = 1.0 + (stat(shooter, "dri") - 80) / 600.0
            defender_mod = 1.0 - (stat(defender, "def") - 80) / 650.0
            f_shooter = _style_mods(shooter, st)
            f_creator = _style_mods(creator, st)
            f_defender = _style_mods(defender, st)
            style_factor = (1 + f_shooter["shoot"]) * (1 + .45 * f_creator["pass"]) * (1 + .25 * f_shooter["drib"])
            style_factor *= max(.78, 1 - .35 * f_defender["counter"])
            # Coaching + formation matchup: one small multiplier, each category used once, capped overall.
            co_a, co_d = (h_co, a_co) if is_home else (a_co, h_co)
            fe = h_fe if is_home else a_fe
            coach_factor = (1 + co_a["shoot"]) * (1 + .6 * co_a["pass"]) * (1 + .5 * co_a["drib"])
            coach_factor *= max(.92, 1 - co_d["counter"]) * (1 + fe)
            coach_factor = max(1 - COACH_TOTAL_CAP, min(1 + COACH_TOTAL_CAP, coach_factor))
            goal_p = max(.15, min(.39, base_goal_p * shooter_mod * creator_mod * dribble_mod * defender_mod * style_factor * coach_factor))

            build_up(minute, prev_m, is_home, attacking, shooter, creator, defender)
            prev_m = minute
            ball[minute] = (is_home, shooter)
            st["sb_ready"] = {True: False, False: False}
            sn, dn, mn = pn(shooter), pn(defender), pn(creator)
            emit(minute, f"{sn} takes a touch at the edge of the danger area — {dn} closes in!", False, is_home)

            # The rest of the outcomes share the probability left after the shot's goal chance.
            remaining = 1.0 - goal_p
            p_save = remaining * .26
            p_miss = remaining * .20
            p_block = remaining * .22
            p_defend = remaining * .18
            # final remaining 14% is pressure / loose possession
            roll = random.random()
            edge = goal_p

            if roll < edge:
                line = _ps_line(shooter, "goal", minute, scorer=sn) or random.choice(COMMENTARY["goal"]).format(scorer=sn, defender=dn, mid=mn)
                add_goal(is_home, minute, shooter, creator if creator is not shooter and random.random() < .78 else None)
                ball[minute] = (is_home, shooter)
                emit(minute, line, True, is_home)
            elif roll < edge + p_save:
                bump(shooter, "sht")
                # A saved shot can produce a contested aerial/second ball.
                if random.random() < .38:
                    attacker_wins = second_ball_won(is_home, creator, defender)
                    if attacker_wins:
                        bump(creator, "sb")
                        line = random.choice(COMMENTARY["loose"]).format(scorer=sn, defender=dn, mid=mn)
                        ball[minute] = (is_home, creator)
                    else:
                        bump(defender, "sb")
                        line = f"{sn} Shoots!!! {dn} gets a touch! An aerial duel is incoming… {dn} reacts the fastest — they take it!"
                        ball[minute] = (not is_home, defender)
                else:
                    line = random.choice(COMMENTARY["save"]).format(scorer=sn, defender=dn, mid=mn)
                    ball[minute] = (not is_home, defender)
                emit(minute, line, False, is_home)
            elif roll < edge + p_save + p_miss:
                bump(shooter, "sht")
                line = _ps_line(shooter, "miss", minute, scorer=sn) or random.choice(COMMENTARY["miss"]).format(scorer=sn, defender=dn, mid=mn)
                emit(minute, line, False, is_home)
                ball[minute] = (not is_home, defender)
            elif roll < edge + p_save + p_miss + p_block:
                bump(shooter, "sht")
                bump(defender, "blk")
                if random.random() < .36:
                    emit(minute, f"{sn} Shoots!!! Deflected out by {dn}! Goes out for a corner!", False, is_home)
                    taker = weighted_pick(midfield_pool or attacking, "pas", "pac") or creator
                    target = weighted_pick(attack_pool, "phy", "sho") or shooter
                    marker = weighted_pick(defend_pool, "def", "phy") or defender
                    resolve_corner(minute, is_home, attacking, defend_pool, taker, target, marker, team_name)
                else:
                    emit(minute, f"{sn} unleashes a shot! {dn} BLOCKED IT!!! The ball flies up high into the air…", False, is_home)
                    attacker_wins = second_ball_won(is_home, creator, defender)
                    winner = creator if attacker_wins else defender
                    ball[minute] = (is_home if attacker_wins else not is_home, winner)
                    emit(minute, f"An aerial duel is incoming! {pn(winner)} reacts the fastest — they take it!", False, is_home if attacker_wins else not is_home)
            elif roll < edge + p_save + p_miss + p_block + p_defend:
                bump(defender, random.choice(("int", "stl")))
                bump(defender, "sb")
                line = random.choice(COMMENTARY["defense"]).format(defender=dn, scorer=sn, mid=mn)
                emit(minute, line, False, not is_home)
                ball[minute] = (not is_home, defender)
            else:
                if random.random() < .22:
                    fouls += 1
                    fkicks[is_home] += 1
                    line = random.choice(COMMENTARY["foul"]).format(scorer=sn, team=team_name)
                else:
                    line = random.choice(COMMENTARY["pressure"]).format(team=team_name)
                emit(minute, line, False, is_home)
                ball[minute] = (is_home, creator)

    events.sort(key=lambda item: item[0])
    return {
        "h_goals": h_goals, "a_goals": a_goals,
        "h_score": len(h_goals), "a_score": len(a_goals),
        "events": events,
        "h_total_ovr": h_ovr, "a_total_ovr": a_ovr,
        "tactical_modifier": tactical_edge, "effective_ovr_gap": effective_gap,
        "h_win_probability": match_odds["home_win"],
        "a_win_probability": match_odds["away_win"], "draw_probability": match_odds["draw"],
        "h_form": home_team.get("formation", DEFAULT_FORMATION),
        "a_form": away_team.get("formation", DEFAULT_FORMATION),
        "h_cards": [CARDS[c] for c in home_team.get("slots", {}).values() if c and c in CARDS],
        "a_cards": [CARDS[c] for c in away_team.get("slots", {}).values() if c and c in CARDS],
        "h_assists": h_assists, "a_assists": a_assists, "ball": ball,
        "h_name": home_name, "a_name": away_name,
        "h_lineup": lineup(home_team, hp), "a_lineup": lineup(away_team, ap),
        "h_stats": [(c["position"], c["name"], dict(c["_st"])) for c in h_r],
        "a_stats": [(c["position"], c["name"], dict(c["_st"])) for c in a_r],
        "corners": corners, "fkicks": fkicks, "fouls": fouls,
        "added": min(5, fouls),
    }

# ─── Team OVR helper ──────────────────────────────────────────────────────────
def team_total_ovr(team: dict, p: dict = None) -> int:
    """Sum of every lineup card's OVR: level boosts (when the player is given) and +6 / -9 for playing
    a slot that does / doesn't match one of the card's positions."""
    total = 0
    for key, cid in (team.get("slots") or {}).items():
        if cid and cid in CARDS:
            total += slot_card_ovr(p, cid, key)
    return total

# ─── Arena scoreboard image ───────────────────────────────────────────────────
import base64 as _b64
import glob as _glob

_ARENA_BG_B64 = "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"

_FONT_CACHE = {}
def _arena_font(size: int, bold: bool = True):
    """Finds a usable TrueType font (drop an 'arena_font.ttf' next to the bot to force one)."""
    key = (size, bold)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    here = os.path.dirname(os.path.abspath(__file__))
    paths = [os.path.join(here, "arena_font.ttf")]
    if bold:
        paths += ["/system/fonts/Roboto-Bold.ttf", "/system/fonts/GoogleSans-Bold.ttf",
                  "/system/fonts/NotoSans-Bold.ttf", "/system/fonts/DroidSans-Bold.ttf",
                  "/system/fonts/SamsungOne-700.ttf",
                  "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                  "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"]
        paths += sorted(_glob.glob("/system/fonts/*Bold*.ttf"))
    paths += ["/system/fonts/Roboto-Regular.ttf", "/system/fonts/GoogleSans-Regular.ttf",
              "/system/fonts/NotoSans-Regular.ttf", "/system/fonts/DroidSans.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
              "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"]
    font = None
    for pth in paths:
        if os.path.exists(pth):
            try:
                font = ImageFont.truetype(pth, size)
                break
            except Exception:
                continue
    if font is None:
        try:
            font = ImageFont.load_default(size)
        except TypeError:
            font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font

def _fit_font(draw, text: str, size: int, max_w: int, bold: bool = True):
    """Shrinks the font until the text fits max_w, then truncates with an ellipsis if needed."""
    while size > 9:
        f = _arena_font(size, bold)
        if draw.textlength(text, font=f) <= max_w:
            return f, text
        size -= 1
    f = _arena_font(size, bold)
    while len(text) > 1 and draw.textlength(text + "…", font=f) > max_w:
        text = text[:-1]
    return f, text + "…"

def _draw_ball(draw, cx: float, cy: float, r: float):
    """Tiny football icon (white ball, dark centre patch)."""
    import math
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(245, 247, 255), outline=(20, 28, 50))
    pr = r * 0.48
    pts = [(cx + pr * math.cos(math.radians(-90 + 72 * i)),
            cy + pr * math.sin(math.radians(-90 + 72 * i))) for i in range(5)]
    draw.polygon(pts, fill=(25, 30, 48))
    for p_ in pts:
        ex = cx + (p_[0] - cx) * 1.85
        ey = cy + (p_[1] - cy) * 1.85
        draw.line((p_[0], p_[1], ex, ey), fill=(25, 30, 48), width=1)

def generate_arena_scoreboard(h_team: str, h_tag: str, h_score: int, h_scorers: list,
                              a_team: str, a_tag: str, a_score: int, a_scorers: list) -> bytes:
    """Draws the match banner: team names + #tags, big score, winner line and scorers."""
    img  = Image.open(io.BytesIO(_b64.b64decode(_ARENA_BG_B64))).convert("RGB")
    W, H = img.size                      # 1200 x 400
    draw = ImageDraw.Draw(img)
    S    = W / 600.0                     # layout was designed on a 600x200 canvas

    WHITE, GREY, SOFT = (255, 255, 255), (150, 163, 190), (226, 232, 246)
    LEFT_EDGE, RIGHT_EDGE = 200 * S, 388 * S
    COL_W = 178 * S

    def text_at(x, y, text, font, fill, align="left", bold_px=0, valign="top"):
        w = draw.textlength(text, font=font)
        x0 = x - w if align == "right" else (x - w / 2 if align == "center" else x)
        try:
            top, bottom = font.getbbox(text)[1], font.getbbox(text)[3]
        except Exception:
            top, bottom = 0, 0
        y0 = (y - bottom) if valign == "bottom" else (y - top)
        draw.text((x0, y0), text, font=font, fill=fill,
                  stroke_width=bold_px, stroke_fill=fill)
        return w

    # ── Team names + tags ──
    for team, tag, edge, align in ((h_team, h_tag, LEFT_EDGE, "right"), (a_team, a_tag, RIGHT_EDGE, "left")):
        f, t = _fit_font(draw, team, int(30 * S), int(COL_W))
        text_at(edge, 80 * S, t, f, WHITE, align, valign="bottom")
        f2, t2 = _fit_font(draw, f"#{tag}", int(13 * S), int(COL_W), bold=False)
        text_at(edge, 86 * S, t2, f2, GREY, align)

    # ── Score + winner line ──
    cx = W / 2
    f_score = _arena_font(int(46 * S))
    text_at(cx, 44 * S, f"{h_score} - {a_score}", f_score, WHITE, "center")
    if h_score > a_score:
        verdict = f"{h_team} Wins!"
    elif a_score > h_score:
        verdict = f"{a_team} Wins!"
    else:
        verdict = "Draw!"
    f_v, verdict = _fit_font(draw, verdict, int(17 * S), int(170 * S), bold=False)
    text_at(cx, 100 * S, verdict, f_v, SOFT, "center")

    # ── Scorers ──
    def scorer_lines(names):
        counts = {}
        for n in names:
            counts[n] = counts.get(n, 0) + 1
        return list(counts.items())

    f_sc = _arena_font(int(14 * S), bold=False)
    ball_r = 5.8 * S
    for names, edge, align in ((h_scorers, LEFT_EDGE, "right"), (a_scorers, RIGHT_EDGE, "left")):
        rows = scorer_lines(names)
        extra = 0
        if len(rows) > 4:
            extra, rows = len(rows) - 3, rows[:3]
        y = 112 * S
        step = 21 * S
        for name, n in rows:
            label = f"{name} +{n}"
            while draw.textlength(label, font=f_sc) > COL_W - 2 * ball_r - 6 and len(name) > 3:
                name = name[:-2]
                label = f"{name}\u2026 +{n}"
            w = draw.textlength(label, font=f_sc)
            total_w = w + 5 * S + 2 * ball_r
            x0 = edge - total_w if align == "right" else edge
            text_at(x0, y, label, f_sc, SOFT, "left", bold_px=0)
            try:
                cap = f_sc.getbbox("H")
                mid = y + (cap[3] - cap[1]) / 2
            except Exception:
                mid = y + 6 * S
            _draw_ball(draw, x0 + w + 5 * S + ball_r, mid, ball_r)
            y += step
        if extra:
            text_at(edge, y, f"+{extra} more", f_sc, GREY, align)

    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()

# ─── Profile card image (/profile) ────────────────────────────────────────────
_PROFILE_BG_B64 = "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAYEBQYFBAYGBQYHBwYIChAKCgkJChQODwwQFxQYGBcUFhYaHSUfGhsjHBYWICwgIyYnKSopGR8tMC0oMCUoKSj/2wBDAQcHBwoIChMKChMoGhYaKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCj/wAARCAFoBLADASIAAhEBAxEB/8QAGwABAQEBAQEBAQAAAAAAAAAAAQACAwQFBgf/xAA7EAACAQMDAwIFAwIEBQUBAQAAARECITEDQVESYXEEgRMiMpGhBbHBQtEGI/DxFDNSYuEkNENyghUW/8QAGQEBAQEBAQEAAAAAAAAAAAAAAAECBAMF/8QAHREBAQEBAAIDAQAAAAAAAAAAAAERAgMSBCExIv/aAAwDAQACEQMRAD8A/jTjkm4w/c06ZmVYyqbn2nEUnuborlz+TClq2DaUXa9ywdFqOMM312WLHJUvdO9hS+a7utzSOlNUpTk66er0tTfscHCSl54Ff6Zofb9B+qV+nrUuz2Z9X/8A0FPRVNKco/IquM3cmlWkndex53xc9Xaj63rv1XV9RU7wtlJ4aNSKu55nXOWVFTmVg9JJzMiP3X6F6qnV0ITive+x9O7TUqMX/qP596L1tfp65Ticn3/T/r9PT/mymtjh8vx7bsenPfq/QOqmimYVLx4PyX+JfW9TelS0km5g36/9ddUrShJpo/Oeq1XW6qq6pbNeHw+v3Trr2eXVqV3dHnrcux1qdjhXDse1pGG7Qkc390abyYd8nlVZc3Zh7yavkxtYyob8mZ+4z3Mz+5BdWTL8FNwc8hU3yGSf3LIFi4oMZFZIrapw0dqbKYOVC2N61XRp5u7AefUqddTf2MjH2DLsQTwZGoHcgG7Ei3ckRU0REk3ZZCjzk0qZUuyOlFCV25YatrTkDkWBhSbopm7wQZoolS/sdNsCyzkAHNkRYYEFUQ3sPm4MDksN7s01dUryxau3hIFaltkFE1JcGXeX7Gl8tD5Zlq6p2RQ6Tyjqjlpv5mdc4IKL2uO5LZEUfRtCwSW+BasnAd1sZE4jBTcsRKkXe6AzhtspnGS3gkUUKYHcLJ9xiH+SAfLKhTFiialydcWpzuUSlWWd2UqlRTdvLB1K6TMz9wLJIlfexY2AostiLZb8FjwBOm6yOGF9skm/sA22FKaiklko0mkqnHYxZZNP6VxIROwRexpO8A5tApOCiWL5JR/5K5RfACl2sU7LJNqCWLrwVFN0hyym2ySKmWARg1u/2BufbcVEFCnZM56+itRKHFadmbUy7mt+AjwQ04qUVKzJ5Unr9RpPUoTptXTjueRXXEZXBRKDGo9josN7HHO5UMYeBSdXZDTT13eP3OkkEoShF9y9ib4v2AqF86pp3we2jSpoab+Zniqm1SysHu9PWtXTlOHhlG72KFDU+xOO6Q5ptLXAE+XgccxJX42JZiSoZuUWnLKLWK09+QFKInIx1OJsCUv2OPqdZUfLQ5re/AD6jW6Pkofzbvg8lVShpKO5j38vktoKHCTmRS6rJYFU2v8A7mk+ntBUSSocu4P5n1P7A5bTb+XbuDu7lGk07ttdh6qYVjD/AAxA0qv+25qmpRdHPcfP4COnQmm5L5qbz1GIexqippqb8lHSmCrwCalOmIKuZS4AKeUVKbYKW4psdEklH5KjSUJRaOQ1KpcbMnh9jGWmUaWHeUP8IoUQCxkqNLaLN7mlMYRj8m6VM7MqNK23sLfCBLuKzCKOmnazOlKi6+xzX1WZtLixqI1OUjdOJdoycqP6o2OlK+ZNs1EdaFLmPEnXTxdRHc5Uz1Zilm6anPaZNSs16tOpuLRH7Hu0a6aby5mx8+mHnyd1ahdDse/NYr9R+k/rWpRXp6eo5oV32SPq+q/xDRUl8NLpyux+N9JVC1NTfCZuur5qne3cl8XNu4j3+r9VXranXqTMHCmb3qbycOp/TduJs8mlVbpodvOT1mRHRVSnSnDe6OdFcy8cbmqLyqpmDm6XS2qXZMto2626lF5xwFdTTSvy0ENJJpzEGtKm8N43gI/E1KPsZjzJ2rU5v4MdM5sfOx2qilw1EHfS021/BaOk20fpv0f9L+JQtTUp6puk90Y77nEJNfBXpNSu6pqsZq9NVTmlryfvKfSLoqVkk7KC9R6LS1dNKulNxnB4z5E1r1r+eOl01Vb9mSpaps8H2P1T0X/C6jdL+TNkfO6XslydXNlmx5uHTDnczES5seunRqrUK9tjpV6HVWnPTVEbC9SK+f0tL5vYJ6Uk8HevTatUjlVS527FQKptXx+xpakSZqTScszDvHuSqa9RHGuuXsarh03UPg5VwpM0jFTnscardzrVjg5VYh4POtRipyc32wafYzViWYqsVOEZxnBqp2/uZbuZVh5Mvk27qxh5ixAWBmp+5nbgKmBPBRexFW63NpYDKnc3QgNUq9pOWtV1VvhWR11Kuihw7ux51gUDwyWCeyLCMgW4N2kX7A7hRsQ4PV6f0lWouqr5V33IrzU0up8Lk70acWpTZ7qNDToSt1PubUJWtTwkTR4qdCtpyuldzyVOamz6XrqlT6dxmqyPmeAOnp9F62qqU4WW+EfSp9No08vyzPpdL4VCT+uq7OjzKxwAPT06qXT0pJ2Pm1Uumpp7OD6izg8Hq6I1m1ipSBxLCEs5AO5OHNh8bEBlqVBmqHUlsjZh2qT2yAv6l92YbnzUUtrvUNKmrsgKiFU0dJOdD+ds6LYBFT1K8Au32FXfeQPpbgP7ksmQPi/kqnssC3/uVStdoDH8j4J4SJFFOJsxntYKd1I9twOmmkkmr1PBmppfLS01uyepODHMAKyTzZFZi1xsQVp4J5t9geRXbJRIpK0E8uwFhcivfyG1oFW8AS8CnDYbYsapU1pFFXlJ5Rm0XN1Oa6jLc/3AmxvPJeCThlDF5wU7YLGC7qzCJWFtwERkbt2wUSutxmHAN90SvjgIZSjYWopz9gtvcVESUMJJKS2SsShgodUwAp7fucPVabj4tOV9S/k7tvdWZpL/AKvcI+dW/wDLbW5nTpdWcI16jT6Nd0UuzulwaSilJYRQ8FdWIsgUg7rLKYHLmLhBClf3NaVb0tXq/pdqoC3+xpJRsUe9XUq6Le8RJ5vSaipb0q8O9LPV/Vt5AU5vNyW6sFhX43KhTht/yWak1xkmk3C3OGv6pac00fNW7TwBv1Or8Kn5X87wfPiW+q7ZummrVcqe9TOlKpotR81S/qePYo5JVW2NpKLiruW23vIVOaklco04a6jHV1e2Bqpdk/wdGlpq16gjlzOSiyg1TS6nOxp0p7lGJvc0odjMQ8yGHm4HX4aalVGKqXTJ0022pybmVf7MDht/c0yqp6X2YZVpKjdPypOnbYle83CmppcnSlWT3CJLpWJNLF84C6mLgnazKqrtCzNyhJZBw22HCRUapcK3EDjgzK2cexpJXERpd7mlEN7sxfdW5OlN6IWZNQWVCxi+5LaCTtdSapVyo6045JVS4lz+xTFMLLJSv9ZNDdCSsbw+mnBiiZT97mqXdx9kixHWmyezOlGZtYw0nE2ZtJ8Ql2NxiuyTbvMHalf5a5WDlp0t5bhHs0KOrVU4pue/EYr00U/5NNL4up3CqWlDhREHr0dCrVjpocvc6V/p2tQpdLcqD0tiPn0Jzum1B2opvLV3sdKaYa+Irpzbk9XpdD4+olETsh+faMem9NXrNdHVbsdtT9O1dNqtUPpyvJ+s/TfQUaFCTUOI7eD16uho2VSqcP6kcvXypLizjqzX4H4VWnRdty58GtDRbrdKUUu7eT9V+p/plHw38NK95S/B8L0Ok/8AilQ5UODo48k7mxn8/X8zqqtgdPCX3OU/NnwdKHeGzhjsfY/SND4nqKbSpufuNKjoooUePJ+Q/wAOVJ+qh1JWsz9hpupXcWxOTh+R19vXiFSq8uZexmuXXENtOEzVqpzHLYupxelR/VVByvZ8n9b0HX6R1WcbKJR+c9N6SrW1lTTTacH639Tp/wDTNNfKs3PF+j+mppXxGt8xg+h4u/Xx65Op/WPV6H9O0tFJ00/NB7Fo0P5XRKeZUG3UqE1MXlvPg05upSk4+vL1a9p45j8/+s/pWm1VqadMNXhbn5XW03TXe1z+j6imjpc3s2fiv1LRVHq66YebWO343k9pleXc9a+WtOYtPB1/4LUdLfQ7H6T9F/SaaktXWpbR9yjQ09J009Hy3m3ua7885uJJb+P5vq+nqocVK55dSipNyj+j/qf6ZpepprdNMOLOLH4b9R9N8DVqoxBrjud/h+PlVKG4j7nGrPY9NcRJ56+ZJ1Go4v7mW7ZN12cnNy3MnnVZacS3JjwbqdzDWLmRmZ7BFxm5nfyRRncngmtzLYVPyStgvIrsRSlKOlKwCRuurpobWcAcdWrqrjZWMe5EQG5PNyvmS/kgMEW9zv6bQ+NXf6Fl/wABXT0fp+qNTUXy7Lk+g3a25lQrJRFgw9zKpwxpW+/ADNm3YD5/6hX16ypvFKH0Gj1VvUqXy048nnrqepqtpXqZ9XSop09KmhbL8gPLm/JJpZHHAKJvYgqby2cPXUzpqrdM7rGzCtKrTqpe6gD5l1xJOCcp3KfuUMXBlkHvkAa+xnUvBvJjU/pjkAm7fFkTtT0pXZUq6XuxX1N8AVCjUZtXZz071ydPIDuKvUvIIafqVyD6XIJzCYu6wUYsQT7uwT9kT2L2sBldycYH8kobSbSnADjknaOTtFFDXU7s5akdTax2KMeFuau+Cx4BWRA2jsTnPBIm8KShcNl+WSje/YncCwr4JW7kpveS/AClbsW/9idsslzYBwoTNaSTr4MbtmqHDb4RQTdtopuC/wBQTCGYe3gaXMA52GbKZKFPLwSzcLzDHCAlPlDt3LZFMWe9yipUzDGlO4Uu2Sav/IQxmxO2F5JLdOSvLWdwFx/JY7sW22CcW/Yo1Ti6GmP7GbuL+xriNuSo8PSvUesrluFx2Ov/AAb/AKdWF3Rj09Hw/WVUu76ZPYp9uWB5X6bVwq6fdEvT6u7o+56rvMMnZXeAjyvQ1U7peZL4OrxbyezCUOFgKn3jsB5Fo6r/AKfyXwdT/oZ7LrPOwy0VHiejqtfS00e3Sqbop6lFcEnuTjpbqaAUocpvyVTpppbraSRxq119OiviV9sIqPS1atXV6iqf+1bFHGvW1Narp0k1Tu0bp9PRpUdeu/FJ1r1KNH5KFL4W3k8tTdb6q6up/sBvU1KtRJdKpoX9KCUswZmfpuKplqfsiiU1Yt3OlFKo88nSjSqqd10o66lNGnoVOlXiJZYjhpfM6q2nCRlLrqdT9z36Xp6avTUqpvOx59XSelarD3RpHDwoF5t7nOp/PvcqPrV+xFa1Fgz9zpqR0x3MPIGtG1LSOiuuxr02i9TRqrTiqbSZhpxUoq7hFUuqnJwXdnf7nFw2+BBbKTrS4zk5I60zChwVGllLkzW5tsLcKW7mbty8lE8ilLtkzTYe/Yo0r72NJS9jKlXsavMoIoTUs2sqMGVbOGNKif8AUGojbTauzWms8maplduDT+VwnD5NQKczJtRNttzKxa6NU3YR0olLnY1TS27qxmlQoxJrTqV+TUR0VLmb9ux207XeZycaplS9zvRsk9jcZr0aMuE7J5nc+3+jeierWl8s1bdj4/pqHVUqVdPvsftP8N0Uqt1pYUI999ebXnX2/Reip0aKVCmYbg9FXpaK3UlpYpseiiUqOmyi0/klU6qqqulvqU2Pm3ydW69pxMfmP1r9LqodVemvf/wc/wBA0Z9Qo/sfptfToq9PVKp4b3Z8j9M0lp+r1EqZUyoOvjy3rivHrn1uPuaST0qk/mxaIJ3pTctz9OJOmgoofS1e+TlqS31K7w/HY4b9108/UdNTp+HCpf8Aba5+e1tKnQ9e6qWlLw9z9C6qlpw3EW+/8H53/EFTo1U6WurF3MnT8a23HP5vrK/iqqtPY66VSiGjy9S8nWiv3sZ5rqfov0PVpp9VRMXP22jqJx1O5/NPTa/w6k5c/sfrv0j9XpqpVOpX01qyk5/PxevuNc9Y/Q11RHXjsXzKlvqXKnc4Ua+nU1Uqk6v35PL6v9R0tGmqvUdNTTtSjknj6tx6XyTHn/WfVqhdF7nr/R6+r0lFXVY/Ket9W/Ueo6pUKyR9/wDw/wCp6tGmn5Zp/Y7u/H6+Jzy/1r7l7u023M5qbVUubxhsepXsn55KpSojufOrriqmZ3jxHc/N+r9P8f8AU0ldThn6KvUpooqdVVPVFnB8L0evTrfqcuHTMXOz48slrn8l2vvaNK06EkoaaSg1Ukq5cNPPYtNpy1ZYUMK6Kej5qXu1G5y93a9uJkNbTVSmOfHB+S/xXoUqtalMX4P1tVKSUJQkj8z/AIqrjRppd4mJPf41/p5+V+L1k6c3PLWo2uerWdkeTUav3O3piONd5VjLi7Zqpp33OdV24PGtsvky82GozsZGe4MX7g3f+SDN5LcicbEUG6VczfG5tYCulKtY5atXVVCdlY3W3RRO7wcUhReTelp1alfTTtljo6L1G4+lZZ7HGjoV9Nkl92RXzXZsoLbuW/cgqKXXqU00qW7H1tKinS01RT9+5w9Do9FHxKvqqx2R6buZXuZqxKVSnkLtobZCypn3AonHv3Ofqauj01bnaEdMu55f1KqNGlYlgcfQ0TqOuJVP7n0PY4eioVPp6XvVc725AlwFWP5FWmTKjPIDE3JW2yGGklY1fcD5/qaenWqSw7nNnq9dTPRWsYPLEuQIu/JFhMgvJz1LKl9zfsY1L00ruBJxS3uxqUU0085BqaklsKvU3xYozSv81+Dp/Jzp/wCa+Dp9gFX/AIKmzWMkuw05T7kH0nEr8EltILOSm6upIJ28jN7fkOblOP4AKomxjV01q0xMPKZuok7FBRTVNPXUmqbJGnDdQKWuwuyuwMvPgVEFdqGKlvNuCAtPMisk1DzsM4AHLxkdrgne2Bz28FFM9iz5K8vuTvtcCUxcd8GW7qxp7YkAwsG/6KvsZaSXIq1NtyiCf7ljEjgCS3JXiQURYVACmoUknO5Kd/YuGio1P3JOHiwZ3K8bALvbYLJWJN3tYUl7FQpWurEnaClzKFoCw5yOb2Dq3Yw9yiURO5pTlmYmcQLwBnop+I9T+p28G8tg8XuNK7oqKlTu0y9oKUlGCywHsMQtpBZYdUYfYI1f27krK4XdhSiZULBRnUeonGlSnO7dkcvgOtp61bqf/SrI9Cu5VmcdbXoptPU1sgjtSlpUfLFNJw1PUtytOy/6v7HCqrU16lCbXCwdKfTVVR8RpLgo49V4pu3k1Tp1VtOL9j10+n06XydaYpwoQHDT0HK6mkuEd6aKaXZDnwX9VkwNJM5ep/5O2UdU4nYx6i+jVfBqAo161X0p24D1PqKq6VQ0o5OGk05e41qfKNI5PI6d6peCSbxg0lFu4BW5i9jDd7cC5mYLSp+Jqpcu5B9L0tHRo0JxdT7h6nT66Oun6qc9zopbs7RBpXUbRuUfPpnKOE5g6t9OnU9zkptgiJO/9jpRdQYpXKhG8KFaSom1ObIZB8fsBQ2i+B4c+wLPkabJvcoZ2Vnk1dbWM0pKJngem7jARpKXiUbU2gxTJultWiDURpKJFNO7zsZtO64ZtPvgoaXN8Gk4x7md+xq1oz+xUbpTd0zpT8z4gxTHCVjVEN4wag6S+pJ85O9DVnF08nmpbbd1B30s0qnexvms19P9Po6U9SPFz9p/hdquiqYvE3PxmnVUkqaXZWP0H+HfVrT9R0ursj36m8WR5dP2tC6ale85T3Fp9bmIaKiumpZxDjuN1LofU04aPk2ZXTzdirhU1QrcJ7n5yv1Xw/1Gmqq9o4P0tWnXp6LqdPRKu4hQfkPXUPV9VVFaUfnwdnxed3XP5fuv1elWq6VUp6Wpnc66ql6dD+Ztptv+GfF/SPV0Loo1ql8js09z6Gl+o6T/AFGvSn5NNXueXfh6nX03z5MmV7NXVVFUw3VUoiT8n+taj1fUulJ9NO59T136r6frdOn0up4a5Pg+o9R11t0ym/75On4/jvH3Xn1/d1/H04OlFf2OKk0niWccrterSrsrno0tZ03nB4FU8SbVcOf3NTpMfYo9bXSoVTuc6vU1ajfU3B85akKznyaWpdX7mpYzj3LU3R7/ANN9a/Ta9NaupxJ8NV8nWmuGka9pZlTH9G9F+oaHqKJVSTmOD01+roo06+qumleco/nGl6qul/K2oOlXrdSr6q2+Lnhfj826s66kx+h/WP1Oip9GjjmTw/pnqvg+ppcuGz41WtLvB0o1YqUNo6OeZOfWMV/SvT1pqZtlvudJhqW+l4ln5X9D/V6KKVRrVRGGz7//APR0HRKrplI+f5PDZXvx5MmV6K66U8u9847n4v8AxNrp61Wmn9J9P9V/WUqH8Np1O3UfkPVa7rmqptz3PbweP1+6x117PHrO1jzajsddWpRM4PPVVKse3VWM1Pg51Nmq3a8HNvlnjWg2o7bGXcXcynODIp4MtxVsLyZm1iEW9iWWRLMBSkbStYwsWGtwo5Cit9T7LBvR0XXDq+n9y0tN1NOrGy5PUrKXEIg2+ijTbfy00nj13Xq0fFdtOYXc7UUv1VcuVpU47m/1Ff5FCSUdWPYmq8COnpdH4urf6abs5L/wfU0NL4Wklu7vySkdHyoCS3yG7IqV8hLb8DMedwV8RADHLueH9R+fU0qU7we52UfseTWpn1+iniJsB6lSumlL+lChchVMxb7AETBKErDVM9gaXutwLeSw4Usqbp78FLnsyDHqaevRqXF7Hz07H1LPKyfMqXTU1wwCCxuRFFg41OXJ1d07djFSXypKwArUt8m6VFMe5mq9SSGtxT5ICi+o2bamDFP1tYsbVmA7+BVql5CbisryB9LDB5ZP/TKVyiCTtNie7/goRJwAVWUziwQjTmOwO0gKcUpA4lDcNtwJ2hblHcnMoplAS9x2UBF2XvDAX3JPyV8J3L7sonLiDWwYwKxKwAKYGEnIK/cbqQKPBuqEklsZV61O41P5m43KBgsFPMQKbnsBNw0Pky7xn2ECUwNogNnyOyVpKjTW5Y38hOyLOVYIViGXdbF+24TfJRrK4K0wlcM5yLcWjO4FtsW0zYpW0dxphgWFfJpbcBzf8FKtCKHCypKzzYIWVY1Mu1wgiKrrIzLhAo89hXcBaTLDSJzmPBU3m1+5ULaT4UZOT9RTiil6j7Kx1cdMwSjCULsUeZ0a+r/zH8Onik66fp6KL9MvudJv+xd9gNUtrEJZwXE4BPwKzLv55CNZe0oIW9/BPbuKlOOeSgxZM0ohfyFk1LLeyYEtnuOop061vATGTaf2KPn6NWx2m6g4V0ujUqXDsdFWqqYbRqI1KCtpU3eewOq5ittuWwgZ6/Q6cUvUe9kefQ0vjakYpX1M+lKppSWEFKSnZ+5qWk28cmcOTOtqLT0anWrsI+dqOUlzLZjd7gsyaxjBYFJK7aUbDOW7tht/cXmwRLtJItoLtBRrHIxw7mc72NLvL5ZQpDNoky7ZNLgIaYVXk3PidjOI2bsaxS5uzURqlpWk1EVX4yCUKY8nf0el8fWSxTTdyUZ1dJ6fQ6rda6kF5tEfuez9TT6tOZsmjxq/JRtNZRpXqn28GEk1GYNqF5ZUbpamNz1elUOYiLI8eKtr3SPbpfIqKZtujfP6zXv0tFt01VNTnwfS9NQ9OpV9V8/Kjy01QqbLCsdaNROpylH7M9+esYs1+2/SP1PR+FStdJON0faXrvTqiqqaaZ2Z/Nl6mtKl01WT2ONX6hqOpqmttPZM8+vBz1dWW8/j9x+s/rVDoqo06m68OHZH56vUdWnMSux8Gr1VbUtzvZHuo1erRpzDR6cycTIn69y1XVDlq+ODx+i9RVXqeq1nUvdnLV11Ro11JpNUtyef0Ca9A4hVVPqiSzpLHan1Lr9Qm3HlYPRXq9Oqofy723Pj6OpV8ZLbuj29Tpd2+bjroj+ZraZNKqfJzTnyXsj5Wu53VV7iqnJxVVx6rPdF1Md053NKrjY86q5sa6ogupjv1Pk114nB51Uul2sKqbUSWVMep6iyKre37nl6sj19zXsY9K1FnbuPW5lHmVd7F1/cvsmPdRrumIy9zsvVVRao+Y6+406jlj2THr1dfqzJ59XVbcHF1N3cGKqpXcnsshrqmnY5VOUTqtyzD2uYtagb+5lteCebGW7WMVpSgn2KZDNmrEQTLByXZImu1yKPJrwUShSl9wpVrlpU9dbqashdLcUznLO+mkoSUJANKU3CH6ip0UuKF9T/AICpuqpaWn9Ty/8ApR66NNaen00q37ktWGmKKFTQoSskef16n0rfFSO7w+EY9TT1em1KY2kwrxeio69XqatTc97mIdzj6Knp9NTb6rnaOboWiWL/AIJuFf7ir4gn/AGfeCps7STxcqb5yAu3Y5dP/rKZ2o/k6RD5BJdfV/U1AGqruE0E7hPzRl7Cv3Alm2A7tq5KZtZcE3xngCm6vA8zgIhpDxCAd5iGfP8AUdL1q2odz39TumeDXp6depJWd5IOeEXsRZANzFb+ak299zGo2umYKCm9bZp3rjgNNfLMlS/lb3dyCV9Srwa2MabfU2zoUGyNqLeTKyaWVJB9G9uC/CFhiYRBJ54JO2/knj2LbuBZTMi/pkEuxQw+0EypJqc4AMrEoVwFkmmKbyQP97ECLOMIolcfBL2xkdwKyLDymCxECllAXLZd2ST3ZfsBvSV24xcPqm0dzSTpobV1uFaiilFGZhOUpKzzYlM9ibvADu0ivFo7Btiw73AeEP7mbeBjL3KiUzeSmH2FYvcL7AKbnAzE8MItDGl3sVFzY1Li4Rn7iqnHkAhNTMSTfzWvJUqbsqYiUpAXjjk0t/tkLEnF5KLsUOXCgv6tiTvsELtV/YknwSmdvECrMoLe5q3lB0yKbaaQRX3ZQlZYKLDK9wKPmuV07kreRiMblA8q6hDdu3AZfc2t8YCJqZX7GnNKe1TUDSocwm9ir+am7vNijDtFzUqEGUSlPbi4EruVg1NtpMvfkVxvwBxqopq9Xp9ammtdLh7nPW9PVpVO3VTydfV0t6Mqzp+ZGvSeq+Kvh6v17Pk1EeNNYWTrpen1NRrq+Wnue5pK8KfBdTnnsUVFNOlalRSPyxK/BjUr1FU6aNJt7tuEHw9aueutUrigDrVVTSm9RpI+f6nV+LqSvoVkj06npdJ2rbX/AHNnhrp6dR0pppPKAFc1SpcfsLpSpSV3ybpXTS+XuVGamosw/Ypm32JKapbwEO9xT9vITfsNk+xQq2RmGlyZjE82NLlL7lDS4WIRpK2RpTdlLZ66fSOjTr1fUrppSlUvNT2Kjx5ahydH9ODN074NfSiwKnZ5wfa9Jpf8PoNVJdbvUfP/AE/T66/iVfTRjyfVpqd5a/cqPL+pz/w+nVCtUfO6kt8H1PXJv0tb3nqaPlpdSmqLFGplTC7QbpcrEs5pyaVURLyVHf09HxNaMxdnt6KnVLVlh7HL9KVLq1XUk8JSfRp6aernhI1Klapa6aZ2Q0119fyz0uZexz65biYW7B1tvaXwrmvZHd6tKULbc8SrT1HVLc7s7xGnLs8WPB1PrcWeGanTNj01akNSd6PVxRaernseFV9X0rf2HqhxOS6PR6z1Tr9P02Sq4M/GrdNNNNTVKUJHnrb6qaaoSbNOpqrb2GmO2nU/i05TTk9yrVVSScrM7ny9FTXTVDUvLdj2KuWodp9mS0kfzxNKwrKk5pqO4zY+a7HSRmTCeyKSjom1M3RTY5pwKqGjoncaHMmFVwU2sVHR1e8kqrRBz6oGZyXTHSVGbgnFzm3/ALk3sNMdaaoTKquTlNsXJO40xvqlXCbQjn1OeyBtk0xpv7mKvySeyB5IpbhGZ+xMy+2SIScY9yStY0lbsRWUsGmjST3NJObpAc+k2qeDNWrSrJN90ddPpqw/FwoVI6lTpimiXqPCCvU6PlpvqPCPR6bRemuut9WpVnsS1cPp9J6NDTh1u9TOjd74ZVQ53YTaYuYU4luLDCafdGWlmbknCSQHPSpq0/T0Kp/SrodPUWrpKtKE9jl6vUdGk6V9T/A+jUemoe0Aeja5ngJt3GZW6AnKCbXyyyrtkpSuBRym0SvbCGbXBuEuCCw0iurbEs+B5gAw734KbbSCwmyTsAuW2U2kltwDd3bIDbnB4/Xwq9KrbB7ITynJ4/XtVUpLKuBwJ8An+Rf5KJHPVj5V3OhiqmWuxAV2ULwVf0xyWdTwGa97AaVqma3MUv56jX7FCmNOVHJnewr6uLkH1KvyWHyFXLH8MgKn8ygHd+BeEsg74AsrsF7dhT2BOQF/kmKl5CuZhYAG0Sc8A8juyjdPSqL3nBlZlRBrUVqV2kzTMgM2fJZfILK4RpRAEsElKuDSTJ3jYDS4eSs3dYBDQvmsBuzUU7hXUqk3wWmuqp6j+lWQVRdoolFmTdrAsJMlm9gFXgliWChyMxYCTuLUYBJx3FuxUUclTZuS2/cX2kB35De1iTf9xV3nBUKaxuLUpxBmJlvySVnLhbAWE03MGk/sFmkG3mwGrb3NO5lJOwuzSKhXcsfTFgtccf7AST6k2Vmrv2DZ8j5VwHziCpSTnDCdvwMyioZh5hlOcEkvLGZqAOIkbLARssjur5AbpQ7imk7ymCzfIVJOlplRa/xWl8J00xlsdNVqn/OrVT8GaaOnFTa4ZvbuBpO2zTJNO10E8FOUslG6bZB/VwgbjOBSt4Ac22i585rorqo3Tsz35W9jz+spSqWovDKO/pNf4tLorcait5PQs2eN8Hyol9VLirk9fp/UqpdOu1RWlMvFRUeqmX9SUHLV1/hUtL6nt/c8+p6rUqnoSpTPP1VZiX5A6albfzVttsxTTu4KmmapqcxsP1VQsIo1Tdzuyrss3ZpRByqfVU6tmVFgVaqwS2aVu7KiSNLkEjVOcewDSrXOuho161UUK03eyO3pvSVVw9VRTxuz6NCVCVNCilYSKjHp/T06NLqUVVLdnm/UtV1ai0020rvyevU1FpaL1H5PkdTrqdby7lB3OtNFWrXTp0XqqOe539NVVpzXS/mdl4Kj6lNFOjQtNOKUr33NLUppampdWx81111/U8lKspfkuD6Gtq0V0dLblpo+VO0Js9NLi62OFdtSpbtyUSd7bbE4mXjJmE85GmdrrAR9L9IqtqJQlVGT2q1VS/Y8P6Yp+NMqIweyImXLyp3RYBppx9mmEzmHuZ67R9xdKiW31FTG210NtyfP6vm3bzJ63W020mlweGZrfZ44LKY79UWnNjoqKm00tuLHmcwntk+hpNfDpjEWRbUxxWjVVqQrRc6VaM6bdVSS7bmuqN8rbgy31adaTa7E1ccNFta1Kbnfse1OHHuvB8/Rc61MqGuGe3NVnctqR/PJsM2MCnJ891tzbFinEBKsHVsEbkpzyZdVti8gamy/YdzHgpf/AJKOklMHNFNwOjbflBd+xiXyhm7yXRqbtlMSzM4BsmjbdvBnlMM3KRoQCfcVYC3uSTJK63NpADTj+TdNMqWKp7FVWqbUqaiKm6aFNXtByqqqrzangHLcu4TFgCUhopdVcUKW+Aa+U9/oOj4MrLcMlqn03p6dL5qr17vg7N93CJPfLBu5hVCfkL7k2rxgJtcCTnyGrX8Kht+yNN2bcJI+dq6r1NR8LAGNWany6mfTVPRp00rZRB4vT6br1qav6abntb2wBJqUKj+Ss8EvcgKVdt+yJpyOGE+Sgt0/3GO89gm+VAuxAJ7wDu08LgY5Jr2KDe0I0laLeAVmkyqw7kGXTlmoWxbWHK4AlOdj59SXzU3lNn0PNjw61vU6idupSBw0/pNRCKlRKKyyUTMuINM51ttpAVNqW93caPlX5YO9ST2KqYVO7AKHNVVjdwpUOpGiAXIrko4kXbwB9S7DdXsLwjMtEBDuM9gyXiAL2M3WcGphYsEAK4exNK0jF3Bl4uwKRV4i5PhPBKZXIDqP5sXCHnA1/wDMqBNTF5KGblFy5SG83SIJubgrtk7YuW7KF5nYaGlM2ewW7nH1aqemnSnZ7AdlVFNGnVHVOOxqptN2OHptKqinrrT6qsTwdttygduWzSMtRlksWAUol7jDewbwMgRbQyVlmGSzYBV4keI9iWOQVmVFNnythST3gpvzI/YAus3QxdQlYkkMwnkqBXm0NDN4CnPcewD9xWAV9yji/cqHYHwPkYum3gAumxUeA3lKxpq4Fxgk22ibnBK2CoVixJRH7F+OxTO1wKbwk/sKW+I3K02zwSiViAJQp5/YZSjcFbJZuih3FRNyWOwPOchGnCx9ibeYJXU/6ZW3KBXsxaae4qHM4JxNsgNLilpZMtKvTdLVnkcruKvuEfPpmmqql7M21NKlSjr6nSbjUSurNcnKlyaisuh0/RL5QKiqqJUeDonLZLm6KgpoVMzyapSplCsilwrcgY1KrJcmUrZL6qrmlkqLFnklENmqaaq6kqKZfCPR/wAL8Onq1ar/APSv5KONFLqxPng9npKKKdSmYq7nLa0dI0VdLRWX08rI0p53OenqU1wqWpi6aya1dVaND1HFlEPcDx/qGpLp0k24yeS2P5Kqp1Op1XdTlsVMrpUvYoaaequMLOTs3xCjY76fpV009T8tmdTQVCfQ234LqOLbxKT2N0KVfM3MuitUptGtFdTSmGUddN3hxJz9TS6aqXH1I9tGnRxcz+o0R6WltfTVtmCj57va9xplJSGcR5KlxZog9/6dTq1VV9FXTTbqaOmvVXRqw6nbE7h+lrpo1Kuq6ag5+qr+JrzsixHsVUUUp/VyZpqqcu3TJdc0UqNsGZTvSuzGjbXUnMYg8dOnVLaURbyeqlKUrTuEXlF0cadKpw3g9lCSpUWtc5SnHORVbpp+ZpL8jR0dT6VKSe0hVV/l1tppnHU1qVVdqIvBz1fU0VaUbsQZ0XGqrnvblKZpf8Hy6K1TVaHC3OlXqa2lDNVI/FMsb3NOwQfPdSyslZA4Ioe3JcQDd1BBGhl+xhMZ9gNJkmYtFkPgDTf+5S3kzugfcDaKQkE5A1dIlL8mbs0la4DTZQaSwFKUZN0q9kBKJyaUQ3VZchW6aFLzwca63qP5rLZIK3XqOpRTjnkwlaEXYJl2CmbQDd7lOQcgTwd/QanRqVUN2qx5POu5S001lEo+vhpBDeLhp1fE06aluii7W5hUn2Le2OC3vsZ1q1pabf8AU8SB5/W6qX+Wv/0eX/5FxBNy3OclDdVMK4Hv9KunRTpWXJ13lh09FCpjCKYswFxeIF/T3MqcMsO11uAqZmIW5LPYsu0oJiZ+4Da73BFgpsoIKHM7knGYQXd3hmrtXuBOItHsF/YnTmCAU/ewPvAWu+GMKdpAd/B83Wrb9U3VaH0x2Pp74Z8/19MavVyp+wGLbg2hd153B4sUWLnKrNzo/sctSYQGqN2FMutvZWKptJR4L6aXyQap+uo1JhSzTyA04km5JcE/AH0qPm06HyhbxwY9O50KPEG03tggHFoJW/8AAvNlgHbCAk/ySUYYJ3TyPf8AAFnFheAXuTbh8gZmYUX/AGNaX1LyZWF0nTTtS6ijLu3F7yVozcFMsVcgU+JY3yGEO6AsOxO8A9oH75KJOFeTdNTSTZiZQuyS7QAt7vcy+xJXLlsopmxpGY+zJTf8AO38DEK7gKvH3FXygLGBp2nck+2A7AajMBbexK+CvOLclQrJYiQcO/2JYt7gaTktlCsCVoeWSSiCoo7mni4Uy3IpWuBLkZWGnIJwvLNKW4/BRPMEsylYrbZKFhTyEL3t+QmYfPJZ5LKZRqYVvsXMhv4LKsEapcWyVmu2Q/BqlqI5A5/H05vWvZF8XTh/OjxNJVNcM5V0OlzSyj6f/Eac/U/sbproq+mpM+RTW19VzrQ5+kD6lSeAv2g8el6iqlJO67npo1aK4vD4CN3ulsN9rjTPGCh25KJuHMMYSlg3KgeP5Ani8dhThLjky/yVMtQ2Bql3tjueX1NFVFbqVPyPMbHqjfC4Maup8NNLLwWDytpUyjUW7BZ+5TaMmkKve8FW0qcjSsTJKn4mqqUn0rJRnToqqimlN+D16Xo3erUcLhbnT0qSqdKUHob6WruFyEa00tJRTQkvycvVStNNrJ1vKt5OHq3NCsoKjzdUqzsLdO6MUuHkaZSbVyo76Wc4M+s16tR06bvTTnyPV0afU/Ecs8sub77lEms7o93oNOF8Wv8A/M/ueb0mi9auXainJ9NpdKSxFoIrSq6p6o8sxW1a/uZbi1ShLO5KvqtuEw+oaejdudrHl9LUviqHMnbWvpVJNq9zz6D/AM1bSzUH1aX8qa6ZXI1p6uhVS79SwcepJ5VsG6NSjqcuy7gfKWMw5uaqTfs8jr9K1dSIamZMp4gqPRoVRRXTeJTFtKrj+TlpOKqlDN11RENlg9r1dNUU3SZyq9Rppp9UznszxOW9zDaedwPa/V0pykZfrK8UyeRxeSqrcKFEgd/jV2TqafYHXVU3Lbuck5doljMMI3N/myGauGZ6pWQUxaYLo23CiSssGZThqBV6pXuNH52E70w0ZdMOzOKbp+htHWjWhP4ilco4XUHTBmL3O0U1XpaaMuic5COb74CDo0oKAMQ2F0dYuoQRcDHsB0dPYnTClIGOdy/g3FiahAZeFyC8Gkm9rG4AzEM1SjSpuhbVCTqdwGinkzXqxK01L5OdVdVfangzskUPm7Btuom+zDDAanwUwDDINJQG4/cgBXcmEger0Gr01vSqw70nseXB8lt0tNP5qbpn09HVWtpU1qz3jYzWo2leXg+f6nV+JqN3inCPV6vU6aeim7qz4PA/qafBBN2twdNFTr6XDak5JY+x7PR0RTVVF8ID1VLMlmxboFlkAkjRlZJ2xLA1urXBJ7sp+5TOwAnvgauMTgItEC/9ICbgndJr3LLV8EBWbLhLHJYYzyAJcqJJQvItA5QGubXPmalb1qKFVeqmU2fSlx3PnatPw/U104TugMaf0LtYXJmhxVUvc1HAA8mKvqpNvsYcKqmbADU1JcXKrKUwVKvJU3bbQCm+tqLGkuQoVr7lp1TKqzsBpb8FEjuUAe70j/yFPLOm2Ty+l1el/Das8Puet7AZi8ckrTYuOSvLkgFfOxbvgkS9wFYJvZZZJbl3UgZ6cHWpJUKleWjh6nV+DpzCdTcJM7/NVSnUrpXKMcJYJZdrheOBjeSBp/BYBXqjcedwCOYYzbOxexZZQx9uRtM7sMZJObAXMZHcMDN7YArw5JLtYk5xBLZlDeO+yC8YJ4HPPkApwV0/I3d9icxmwE/BTiwzCwDasVCr4KmFDWSSkrrDYRq2YhlNnZEru+IKnFsFF5tApt23C8yrrJJW9gFGvt5CLl9ii9rCrWDtkbZCLeEK8wE/NgUr3mAJPOSm95kkr2eXgnd/KyoaW52aFXxYyuP2Q35A8nqKenVf/dc5PB6fWU/JS8xY8sPEFGa6ZvuYU0u52Jw1f8lGqXKmRkxRT0YwzTCOtGrVQ8z2Z6dLWpqhVNpniUwapfYD6LU7WDhRk8mnXVRh24PRRr0u1Sh8gdE8X8ldyvsPVT0/VT9zz63qVRK04qq52QHTV1lpU3h1PCR5VU66nVU5qZzSddXXW22za7Ghpzt7mjO0rc1Sr39yoqrU2R6NPTelpzHzVXZnQ0/ja9NK+lXZ7PVKlUpqU53KlcfSP/Mf8HprrlW+x5PSuK299kdqm218sbsUadUubwWpQq6VSzn1SsxfA/EW7TAadChbo3RRTEdO5zp1KEruQ1fUqjSqVL+Z2RUcPW6iqr6aPpp/LONM1ONzMt23Z3p+VRl7gez0lXw6OlRHc6ampTN2o5R811tf1Aqm7t3KPfXr6cNuW5wYfqkvpX3PE6kncup7RAHor13UunncxRU05Tj3OXX2sKvMYKjs63mXHk3p13bvY4JxEo2qrfL5KOmrLipbZDMcND1TTDk53xGCjto1RU1E2Gpy0ubwc6H8yteNzTz/AN3I1Gar7hsnKXsP9StEGKpbc4A08/gkoiHgE3HcJT2YGodm2xtdvMgu7gy2k1AGpvbEmqrbNGW7SyVXVOShoqtO+Bpe28mHhWvwaTWMAfmNgkJ5FVS+TidLS7OGap1XT9S6kYTu5wXEXA7LWof/AFL2L4tDcKfsck14KewMdHq09yetT/0s5tk32A29VRalgtW6VSaXKMShUYA7tWTTlB0HGit6dXy3p3R6qIrp6lfyBimnEGuhXc25M161Gni9X4PO66tRvqfsEddTWi2n92c+XU5YK1kXcDSYTJmb+RAp7luGSAth8EQE3BbWLfJTwFXklbuV/wDcla7AvJ09NrfA1Lz0Vbdzk7+CqSaIrrVU6qnU8tmGv8xTwVFTqUPKKpXpMip2k+lo09OjTbufOV3FKPpbQ9gF+/GAS/A7A1Dm8gUQnkJ8yabsGbuxBQksipl7h0zFzWJ5AzKU3F/nkE/lJ3iHIDCeSWe0Ff7BkBw/YNrE2t0P+oAnYnbyTSVgWcgK4m54v1C2rp1bxB7VdXPF69p1dOGlIHBfUjW5zqwnGDpjsAM5am0XZ0qMV/0xyBP5afYH9CpRVS60tskr1N8BWqn8sLOCrUU2yizWs2Kq7VM92EaofUuHuOXBh/K1UonEG6ak7oBalcHs9NrfFXTU4rpyue55PIfMqlXp2rWAPpPexkNDUWrpqpZVmuGaaAmv9cE+xd52B5WO5AqIlsG+MCD/ABAHP1Oj8XTUWrV0Ol8T4a+LVL44OizsTx3AFgkSzcuOANJWtsIUu90SYE4yIZ7eQWYKHtnuSyWdhatbIErONywoKm+/uURllFv3HDiLhgVzIEV2gxnBSBpOFixOFAJXkt+2wGkpVmE2uSc2/JRgqJ43Xc0oWbeTMS+wu+AGU5hlfeLgv9IcwUKLbNwnLU+GKdp9giV5vk2oMfg0u+QFTcE4bgr+OxRhwVGnVa2f2DzkovO5O6uAu14nsSUeeCx9KUknKclCnNvzyQOFhjttLCM6tPVo1SrnhWMn0VG+PwfP1KemuqmIhlBe0jsDzwxylaAIU72CBiCjSsyVjKtduCVaW4HRS+BTsc/iK8UsPmqTmyCNVtKORopcp1R4KmhLN33Nb3KNKBjdGRpbm0MoUrIcS9ysH1Vqnd7lR6/RujT0nVU4rqcx2H1Pqaa104vMnGqpJQlGyOVbtsVGqdV0y1HUwq166rSc27chKysAbdVUWbNKW8yjkmdKJtLXsB1Vm5sjlU5qnIV1Opqle50pSpUq7KKlQr5Kp2zHgzUwm4C6uOQdX3B4ySZRTl4GXbjJlPHBIDTcpjTVEKxnZ7Cr2gI6Uyp6ndG6XbjY5zCv+BT2eCo7JuVDKuZ6ttzNL9zd2kqscQUFLiqmcHVtQ1GfwcJimIhnWrCi7LBi7xdMy8KZZpuHKsYbnuBp7XB4Vwf5J47cEC8y3jg1MW/Bzs3/AKuLUXcQVG3uCxG/BlOYz7FZrcDUNuRcwpyZu1E/gbtwij8yo2KYwEpArpnC6mrZ3HqSMxBIBmUSAk7WAimLsgkDcytmM2x9jFLNFC6rBS6r9MpPIb3GflvgiKFFyp+pmesk5qA6bhkJIqIZMtzsO4EW/YlggIpIlbYKvLuO5luci8AV9yxsU7Etwq2Kdggm+GQDbpfUvc3V81LaMp2ui03FXS8Eo7+lp6tamcTJ9C/V2PF6RRr5ske2Y3sQT8g1bwLcvITaVYgU4sFMTfbASOXwBp9/uD8hlF9wF7XLFkC7ZQ87AFt8vcYsDiXYqbu4C9lcdoeQnn2By6eQHs/uTa2HCuYhKAN4UHh9d/zaW5uj2r8ni/ULVUvNkB5kuqlo1TelMF9TQ0pJe4C7HOvFL7m6jnq4SAF/UzVKhXcbhValUmqtlyA0fKpfkzRLmq1+Rr+nuxb6ae6APqr7IJdNXUscF9NNvqZNXppnAHVVJqUNOTgqumpxjc6qqVaANKqrTrVem77rk9unWtSlVLHB4dx066tKvqpxuuQPoNE5jngKKlqUKqlyjTxClEGVA7JXZK65gr5kCWFwM2lmG5f7GrvgAb3QzbgHmCXC+4Glm7CV/BLMFjFgFZ3gsVJRCKbjVvbG5QYndEuwLGG1wOygBoxe3sSVn3F5a27BlwA73KNpCfYu6yULhknsW38BDuArwuWUcliZkZ5AMzwKsr3JZl2JxaJkqHG+S3LZMqZ3m4DlSp8sVVzf2Mty9/cVhXgqFZc2aGVhMElPzZGfsBJyr/cZt/5JKMTC7lldihjBO2SxlAghlPMl2VydiTsuQKW5ahMYhSkk2S7Fd73KKUnfArKuZxTytx8fcI0rQoPL6yn56aluj1PmTn6mnq0Z3V4A8S7I0le+wIGm20rLcoutcN+C+aqIsNK6Vwa6uM7FRhaam7qZropTxMCpngZQEl2XsPSsZe4Z5FYj9gNPMZKPuC5FNfcosQ2xm+ZlArOyFXadijScU39zWgulupu7djFa6opWXk6uEklKgqCtnKpy+Bqq8wc5u73KhcNAnEwTf+4LhAdKWt8jVU3anPgxEs3Q0lw9wGhdKuNVUGeqdwko022g6rJyCeJiCbVoAm5WbDdGU22hwwJNN39hXILv5sTiIQQvF8CnGIuY8mrZKNpyKMK39jdPOANLL8nROIuc6XedxTUyVGtSmWolwNLmm0zv2JO3kqbVtbNSULe5ncpt3CrNgJvdQTx/qwNcMk5cQpIFy6uw2fnuZy4CYblStkUaw1aPcqXDxdhU58lntAGk4s9xUsxbyamaZj2Kj8vKnkU5fYwK7HC6nRYIJvgv3KG5i+Rngl3Ap4JOZBqH5DcDU35NJyjCexU2YHRHN1XibGqnZnMlGpGh/MYQ7gdU92XYEXkqFfyLwZnYryAkr7hPYv2KY0HuGSU+xFL7Ili4QVnkBvPYtyAC8jHIWIBRBnJPIHr9A5qrdWyg9ffc+Vp1vTrVa90fToqVdCqpcpmaNNvgovFim8KyCXtkine4vbgy8tOP7jdhE3ZwKxIWnHkUFW7lllYK+8dg7dgh4HNlgzCy5G/sFWHjBNKWA29gJKMkvBYLLAmpdnc8X6gr+x7oUyr3PF+oU3SkI8yzK3Q05aKlWXJdwpb92cq/6eDpuc9TYI0r6j4Vhpu258GV8tHdm4Sp8BWXevshfzVpWtcqFC4bJwk2EGa52RLepk7UqMsq3dKAB2o7saW6c4BfNX2RfVbZZCui2NLk5U1dNXS3bY6LARvTrelV1UqU8rk91FS1EqqXKZ881paj0qm1LpeUB70r9idlsVNSroVVLlPANEF/T3JQRYtkCcclG2xeLEmtgKb7mlfGQTzYvIDh2Fu0vc53Zu0XKBRvApwypRbgSKcRA4V9y6UUTs0MfYIlYGOQK6kHH2FPaH5KMsCypyV3BeCWQLN0NlH5C47FFtmwqzvkzvk0EUy3bBLO4LLRpWcS4AV4FKE/3AomHxsVCkpsNonvYMqf2LN4hlQrJVSP9LBZAVfIunqgzcVN+wFhvdfsUWs7jhA4SiLlDZKZnwPPCBefsO10+6CHztYa4aaaUQZVmnsti1nGlqVJYQHgTvyM2M3+4lFnP2HZh4KLwUMeTXDgE9hWEEW9hU9gUwzWQDOUaWe5l2+wqfJRpP2KpxTn3BBVNVSoWWUdNJTNTy7Iaqr5KElGxzdTZpA3xYxvKVxbgy2QO2RWxkVbAGlbItQ52MvHBW8FQyM9jKedhSkBpvcm5VjMuyTuKmM4AU95JsLvJf6wUOLpinf8A1wXjYI1lYBfYiYVpeLmk+fsYdkoGl2uVG1N9jSssHN1W3NJ2UOUB0VUXwNTUrfuYV1L3JWWSo6N3peAuZn2knKSl5yBVNb2JO+YTCppxMwTvjIFPzR3gfIP89ib4kCnmLmk5xfuZ2TsSbm4CrWFOLGd8+wyyj8wK5MinDOJ0te5e4Nk7gMWLJIJv2AWrWM0s1NzMxVYgSw04LcijVX0nMZ+WJ3CQEjPcdiDqrobmNOr5fBr2sUJBKkvJRLgQpsVpuA7YKSskZngDQyjEigFuE3uEkDAZlzBXgmU8gSJvklgoII7+j1vh6nRU/kq/c4SFSsQfXdk4KYPN6PX610VP51h8np/cgszBLFycbj2CpOHKY9zNpNWb7gTZR/sV72JTvgINmLm0olLnck22BOZ8i7QDhl3AVmGCtclJfZgM8Hj9Z9cf9p68o8fqv8AmvmArz0fSpHwCQruAMxqLB0cTcxq/SgizX2Q1uYpW40KEZXzVVO9rAbXYbNKQwxQGG/8zwZblurg6R8rWTk04VP3A0rU98lTMX3yFV6khrfywssKElXLdjWnXswxTBl3hBHcaVm5zpqvFWdmbwBvS1Hou16HlHupqWpQqk00z56ZrSrelVNMul5p/kD27krFS1XSqk5T3KCCwVl3ZNOZKGwHcl3yFpFJcgVVv2KlOpOQ7saXw4SA6YpOawrrsbcdD7IFExBQtLAJk7phluwGpfFivMGcOG8jOclDP3DsKtcrTkCfYsdiV/uStKkCc+xJ27/uUzhjdNXuVA2nmJFu95jsUptljNwGeHIphe0D73KjnV6nToqhtupWwVHqdN4cPujooqXzJPY46npaar0fK/wEdVr6cL5u5PW04iZ9j51dNWnV01ppmkrK5o19D49G8/Yvj6anP2PH6fTq1nUqakmtjq/Sau1dIxNd/wDidOb9Rf8AEUcM8lelrUKaqZXYzTWt20+4V76damtwn0vubTc2seBs66WvVRCd6eAPVTExA3+4aVVGom6XL3QqYuENKWUc/VNrQa5eDolMKZOPrH8tCeZkDyKXKyLzYZgy98lDxCFOe5LHBXwVDZZJOwPu5Hb+AJW29xUtZKUUrLAYGYwjPUk1NzSyyhmF4N6VNnW2upnNfPX07K7Z0qa2lLg1EFTlr9jnN83FvdHObw99wKZzcN/4JuCsQUtd+WM/czt+wrCkBTs5F8sGouWUUPm4yC7FbGxUU2wKglzMFuAqzyWfYNlkduQNecBLUhK5sU+4Gtm7EBRco1eOS6nELcIv+wp8gJqnF8GJhGptJUbTbJy0kG9ibvkDWX3RXd8hS3mck+bgMOJbBPz4RNzS3tsCsmmwHfNiflP2Cb2dhVnaCim3YqZ324LObEns7AO2Ss8fcFhyM4WwR+YKnIbFucTpbYeSmdgxcDW5GZKQNbFXdSCySYAnY0sGVmBW4GWTJ5ICJFllsA0uKjqcX+DomrTcQaZlXFsEUOQ55H/Vi8ATDwOQXkCwxDcQHwBFAEiIsgRJkTAinYQfkATdNSad0z6ejqrW001Z7rg+aa0dR6Wp1LDs0Zo+mr2lC/eApaqpVVLszX7kVLEN3H6VDd2FmVpyAxYfNkzPIr7gTnwKzckoBy74ZRq1ndhCbTJXpU3HHsBQk9rY7GWrmKNXq1tSjDpj7HTLQFEWnB4vVv8Azm+yPd3cHg9R/wC4qxhAceCJ55JfYBcSc9b6V5NvczqfQBVVRT5GhQklcxlpcI6rAFsivI+C/cCROmULzi5PARxpu3USvU2hrXSvlBRSgpzV4CnLbMzbubXy0hF9T7I1Q79LyZptTPuFClS5lgdtxn3ZiivqtubW4GtLUem5V6XlHtpqVVKqpcpngzBrS1KtKpxel5QHujuLlrJmiqmulVU3Wxp+5BlTvsN2FO4x8ruBUqW5Uko6k25LBlK4HSZqdLwyoV7xKBKaqTdKmupcIowsWaHddwxAqm0NgC33NJwrB/BWaAXLeCtsgbtuTUoov4F57hS+m6KNwGZ3+xbE1dlVslsUSeRwl/JPCJrEhDfe5Lu2SebWJKLp/cBWYZpOPGDM5zPAq/jYqDV06dSnpqXhnmo0qdKqNZN0PFS/k9azef7kkmoaUPYsqCj02j1U10dUq9mdt1iWeXor0anVoOad6Nj0aWtTqyl8tayjSNzczraGnqL5qb8rKNVOKW6rU7s8tfqa/wD44Xd3Y0cdb02po3T6qDl1p2wzrXq11NdbnwZqVLmSKaXGHdcHaj1H/Wpjc8cuh5k65Sf7hHv066dSYbcZOHqXNaXCMrWdNHRQkuXuzkp3YE5SDIvmSZQq4ElYs+xQ/kkvIrsErywjV5SLiYJc7lFmrsCqXY1U+lJK7eAm0vY1pJx8RxL+lFg3RStOjPzZfkxU5nkqqnFzm3LsVBKizgy24vsNT4M5QC2E+CdxziyQB9sjVlSwmNrirAapJzHYyPUAzHdCwypj/wAArvuUaVlJfclve5LjcC3/AAMgP7FQ+GSzlEslbIDtm44j8mR7FC7L/Vipx2BzIywHIpwlGApw2SxwBtNr32JYMxbJreAiys2NS1ZmZin+xdSKFttJFsrmepIVVDIF5ixKXO4dS2sEw3j2KN1LpV8hTLkzS4tJpZtgB27wKcqbszLi2BTlSUfmCSuRI4nQXIOdxYAQ+wCBC5gEIGXsaWWFX0zMksADdweSqyWQGQZIgI3Q8owSswO2wIuLlsUQ+4TC7lICAhuBbobGdxkBJsJLcCm4+4EAghAgUQexTkB3yDJkB6PR6/w6uip/I/we59j47ue/0ev109Go/nWHySj1JuxRedypVxIqvOB5iDMprfuKspA1OZZOqYhZCVHcpxwA4s7IqmqaW3hXCq+xx9ZUlpqhb/sUefTrj1arn6rM91pwfLqcVKpbH003Uk7Q7gbR8/1Ln1NfhHvm37HzvU1J+qrjKsBglkBzkBwjGr9GTUTDM6n0MCoUI2FL+VJcDsAh9mxmQlYAczJMPsIRM5PNsLJ1eDNnS0Fc0pc7C71JbLIU4c7GqceQKvKXItwrZCm7b9iV6p4CHpSp4aubor6rPJir5n0+7DUwuQOu2BVtjnRXOcm8S5AdPUq0q26b0vKPfo1rUpmlzSz5/g1p11aNfVQpW65A9y7W7spy3Yzp6lGpQqqL/wAGvsQNKs+A9jSiJq2CZXG4C3DTVzqv+Y+6OEwpZ2pfzJ9iwYebF33B4ae5e1wFXK3sCaT7jyBTKFSkEFn+5Qpxt7k7XLGBnEvABw1knbn2JOZj7E7hCkr2LaAuxV4WxQwymzDeHgvOQFTHc0nCxCRlYvsaV07lQ+PIU8xHcZUS3dIvyAqzeIMaulTqQ0+mpYqRtb4fgeIwVHm1qtalRqTVQsNHLqpV20e+nMPJ4ddL4taa3ZRzeo39CtyCoqeXBpNJW+wz7AZVKy7mrYJ5syxMAN1gm4DcVZZkorvsPOwJvgZ+wRNlN7fkBW07lCnDuGWnknsNOXgIU48sdpDcodVXSs7lGqafiO7+Wk3qNxmQT6aYTsYqc5ZROqcmG5xsDdgqqIJt8g3eeSzJTOQNZ3Cdw/IpzmyKhm6wUXnYynC5FdkBLPAqZvCBq+RdlCgBTtGRdjK2TNVOALCndE7ruHfEDNyjTsvclZQzPuM/YqGbdimQGXC5AcC2+xnbKGAF+Sd4J5mU2Sx7gP7knEXwZb4KYyB0VSwSrvixjO4Zhbl0b6pCcBhku4C7l5BPcNpCFuNxWDLd/GwrM7gM2ciqjGbzccAadTZdT3MSthVmUfnhQEcboJAQDsX4IEAoi8gAy0FMjlArMCcyGRq2ACECASYCgNU3RrJzpcNHVAEXLDuLMu4CmKAgHYty2IAyI7WACIvJMCJFsUARFYvAEKyCEAqQJulqqlw1c1Zq5gD6mhrLW008VLKOp8nR1Ho6iqV+VyfWoqpr01UnbKMqpxGBVsGbWaNJ3Ak3L5FLlgokt8+QNZZ8/Wr69RvZWR7Net0aPmyPB3AqqZTR7PRVdehSnE02PIuT1+j0+mmqpP6soDvnKufP9UkvVVRmEfR7o+f6xR6p/wD1RRyGWBSwJvuFX0Ow5M1fSwCj6Vc2sdzGn9JtppAPiBsCiSnIQq0yXFyYICcksE5ZbAcql87XI1WGu1Sq9gV677AL+WgaVFIKXX2RVO8ICoup3Yr5qp2RVOFgaflpAGk3CtuaoqlxVZhQoU8mYdbbQHVK0juc6Kps3DN9gGmqrTfVR7rk9ujqLVoTpflcHhXbI0Oqirros91yB77pvBL6f5M6WqtWmac7rg6OX2IBza51oURHBzdzem4SKM3l+QxGYQ1ZcclLh4gAcTD3HEcBeeSnlIBh2wMW7Fm7L+SgV3nwLnEkrx+S/wBeAJOV+xQ8MmmsX8jE9t2UEYGOQ72uKiX/AKkIldmnhfYzG7LsAx9zVKVjNtlBpZ7lQ1d0mCSV4YuKVLCjUpqc01J+GBpbKPcU7XyDmf7Ele7A1fg8XqP+dXN7ntVrI8Wv/wA6txuVHJmkHkm+xVMEuLgn2+5pBE3JR7IFtItXAnOCknuKKgT5wOXAMXMlF5HEeSSShFMKylvARTDim9TOqSophXnL5M6dPSpf1PIVVfYoqmY2vAN9tjLfkBbu0DZdwAvGByHkk+AJ9hUTcPBbJgaaGW0ZyhxO5URJbxBTLLbgC/0zW0ZMxeRVohAKsRKyHCKLzkYW3uCWRa4QE25HBbFs+SosIVO6sW19wAnbAeC3KQLEDvcHYnbJBpNFgy9pG67lDNt5JTuF2xuwapuTdyJcFRIrNF2KHZEVWi2SxOCCAEE4uOGUXKj8/wCSwBHG6CyBCUREi5ASBZKcgXvYnyRZpYFVsElM0+ACnwQCBIvYigC2Ruhyu5gsMDs3wG4J/YZuENuwECwA54G+xlEBqeQIgEv6QbEAQyRQBFtsQSAqxbgW7AZ7BUk1O5E8ACPR6TX+HWqan8j/AAzzFMu+CD7PvkU4seP0WunGlXlYfPY9bm5FauWXwW+waj6NN1WxbyB5PVV9epE2psctlcsZ3JlEqkz3ekqnS8M+crV+Ue/0n/KfkDvtP5Pn+qt6px/0rJ7d+x4vV29S12QHK47FsWAKrIVWpYvIPDAzovJ0bOWisnQB7NEFtheGBLsUwBWngBTl7qCkvYvAGa18vcynFHk3L3uc6V80PYDSsipltvkqsRyT+Wl7BF9VXZC71Kn7hTZXKlRLe4Gq5sllilFlgzTeavsbxfYDnWpqt5NUVt2YKy6nlmXTCkDs9pFXZy067pVP3OoEqnRV10We/c9vptWnWpu4qWUeKbkm6a+qhw1+QPouG7mqHbxscdHUWrS4+pZR1o+V+QNVtNzFjLvhG3D8GOWrgDmIizFJRDRf0vgogB5uFt2Xs0Pkok0rLJXid0XtYdwJy2tuSWUT9iwkAYuN/YHl8jnvsyimLJFntJK++C7b7hDh4gV+4Wb3waVkio07zS8Ox850x8rWGfQmy/Y8vqaY1pte8Ac6XVTampr3H4urtqPwzLfIeSjb19fatP2DqqqnqfzbhN4JOWBPwLl2WAdm3YrykUK8WFP/AGC7xccMIo3kVmbBvJTKCFsp3sUxkNihF7wwSxJSlkoW4jnZHSil0zU71PPYzQo+arIVP7BC3fYy3L8A3EQzLcX3AnJboJCZbyUMpOCTukCncsPuAzPkpUZQT+CAf2GWnAeAsBpOdh7BcsuxQvuLmDL5L+ncBlppPBqdwpUruLxKCLCnkk7SCu2LygFW8iZWGOxYFuLhNiwgKNSwnsTVi8kEsj/Abk8APN1co7l53EqDGBJJcktyCT5FOdjN/AvKKmKdti/YneOwwAeC8C1aSxa4Vdg/Iwx2YB/qS8wX3uV8MqPzxJg/wKwcboTECwBdxXcJ2JAO5YLwX7gRIthKM4qA1UjJFJAQCReSKJRuUERBqmxpZsc/BtOVJQuw7GV+RkImUlMW3JfgBgngLF3YDJAWwDAyC/BWIHIPuV5sLKL9y37gkUwAhA8hsBncvIZEgZhpqzV0fT9Jr/GovCrWT5ZvSrq066a6fsKPrp3uef1mo21QsK7OtOpS9L4i+nJ46m6qm3vcis7solEmpKYfcozU5plbXPpelUenp4dz5v8AU1tk9noNTq03p1O9GPBB6o5Pneqb/wCLrjZI+hMvsfP9Q/8A1WolwBz3EFi5O7AuSeCuU2KMaKOmGc9NZe0nW8bAA3M9xiQF/knjuFnnYXi4BtdspUWLbBAPBh/X5FO4aimmd0AK9fgn81UbIVamZKm1MvcIqr1KkquOSptd7jSplgaWOwNS+lY3JuF3L6abfUwH6quyDUzC3NJKmm+EFN5e7A5xDaN6dcOGVaUqMmaqekDqh/dnOmuFDudJlSAqZVVLipYZ7dHVWooaipZR4rwKlNNOGsMD6bSa7GWozgz6bWWpSk4VSyuTo1GP9wMwl2QN3cQLaxJOyArbTINcC7XYNSyhWLksqMhOLmk7eQGOcg7RwMtoswAXxYl4JR4Ju/PkqKHkld7llsnbGwGm3LJOfJlLDNUvkBTuef1X9LWYPSmpmDzerSdVKWyKjhtkcAsFbYoXf9yJF4yBcsudy3uLz3CJ2ZIr+ZFOeShhmcId5RWe8oBWCSyK7A20uXsVE3Ed9jdNHS06/qf4Cih0J1VfV+w1vl3KgqdnwZbwFTfsZbAt3IZkqpVwT7gOEE2CVfcUUS3yTbi5eCnkKDW0B4sSdgjWSgFYvFgNRwNzP7jh/gCfE/cngnmLDsBKPBMvCKSoUknOSTvsCmbMXm8AM5gbgowKc7AWQYt/uHJRW3FltZAA52KIBdsmpKiFbmcF3ARa7A+1xcwA58gu4x7hlgW+xq0dzKXIoqIlmGSRRYKfAbYFYLIRXuGMCvIROQPzsle8ERxugoN4GyDcBReSyiASAQIQABfBk0DQUEisViCIS2KIpIAEkwIDpsRik3EARSSKNyodwKCYFcX3JRJPAFecjhmfA7gakAFQBX2Iv2JZAngiaROykDG5eQFIgcsVG4FnIHTS1atOaZ+V7HRu8PyjzmlXCSe24V1bsqlsVSmmac5RReNmFMxG6AK6vlpqXuehr4FehrU/TUoqPPH1U83R6/TdOt6N6VWzj+wHrlKOTweqpa9U3H1KUen0lTq0umr66H0uTh6x/wDqEsRSQccMt7EQFJLAb3IC07KryauZ081RyaeCicgsFBPJBYHKcha47FFMFsUcFsBFtDLsQHN3Sp4NVXqVK9yq+Vy8MqbJ1PcCqu+k1hGaVF3ka3aFuBK9U7Iabt1PGxlqypWTbfSgiq+Z9O247hSop7sq3ZU7sCV652WCfzVdOyyP002GlRT3A5NQNFXSx+urlIy1dxhAd1dSrlvY401Ok60tVKxRpNpyrNbns0PUKr5dS1XPJ4rbi7qAPpOm98Mnb+k83ptfFGq7bM9aQGbxgzzya3Bq7AnjmS2/YuSv7AKNK5lfg1TgA3sDyLUNoEUW+XbJJ/kcWCIfD3CLuatnuFMQSxYDfvHc8OpV11N7bHo9VqdGjFLlvB5VhFE8iGCKiHcgWAL9sjZZJk/wArwSgJvZGrNcFRK0F/Up2KJJturppyBNxalTVwdKKeianevfsVNKoWfm5Mur5rmkTqmUZqqyDaugAGwmGDvgJCLsQ+QtAC2ocCr2DFixAVX3FqMBfBeSh3H+DK9hedwif5FAOIARwzMCn+AJwKJvkleeAG8A7IfcHzBQrNhbh2C82FqQivP4NZXYx5Yq87ALSWdwVidkWXdlENrfuS7lT2KhJtk2WwAKRTOcErAagLeSZZQQruU2AWwJC8Fm72LwUKdrsNiXcYwwAVbOCa7jtcoI4HyV/YY4uB+ZEi2OJ0pxJFkvcIuRX4DgoCki7CmERAIEuxPBFwBkkTySIpAiAiLBAJMkQEapcoyHco6FLZWaDuVEKCbjkKhkN2RA7WLwFxCLyMBwWChUIkvJTwQF2lhW7CYrckETArgMlsA5AQhD2KfYDdD+WN1g23DVSw7HHHk60umuhoAqTVTPd6bSdMaify1U3R4ZmiWrqx7PQ6iq03Q80/sFeqEs5PF6v/3L/wDqj2TeJk8frP8A3P8A+SDmjLeRlwwfkCvuSX2BvgVcCoUOpLk3lWM0fXUaeGAQvYnnsWxSBSA7E3YosMowG4ruBexYKCgCqU0zvkz9X8m3iTFHy1NMBeCpx1PGwVS2ltuOWqVhZCHTX9T3LNV1ZWKpuyVp4GlQrAPcqZc1c4M1PqfT9xbhJLfBRL5nOyGtyoi7FR0wFMOpsAaVNMLIpdNMbss1TshV7/YDDoaXYym1g6twmc4ad7AdqKlUoNb3R5phydaa5zkDonJ30Nfp+Wtvp2fB55aID6dmrXXYy1yzyaGs9OzvTxweylqpKqlzwBYKZwVy82AUNNqmZW83Qr/wgFqXJTfJOyXJRe8yEEtvuTwvyMzSHcoUpQ5eJBN3sZ1a+iiVnYDzeoq69VpYpsjmsg3/AK5FWfYoVgnmSlZ3LYqKLYYgve5LyA+BmwIsu4FMs0kp3MtXFS7U554Kicurppu93wdaUtOm3u+QhUKF7szU48FQttuTnKvuTe72MzbJUM3wjNV33Ju/kzVHUQOXDJf7FMAAkty5J2KFhH3Kdh7sKvBRfHsSGwF2gleQ2iRWIKiyOPAZdh7ZAvwO2Lhti5bygFQ6rijKhNzk2AP8E8YLLHPsUV1YQTcS0O8gSuOzQSsoXLulLCJxePsZi8jffJIoti9/YVIBD7EoUxJLuSyUxMYtclZlvYgS/JTkF4KNEtw3HiAhkOILcY8gxGk/YlgCi/cboIFY8lF+4rHfBZ4wS2Jo/PQuwdKnMGsl3OR0ObT8g090df2LyFc+COkJ5SLpU2kg5kjfR3DofYIEWwul7oIYUPBMhsAMEIRAoi2IiCIiYEUgKAiIUBJmjI0vYQIoBRRFgiKIpKS3IFeCLYmETJbEWxRGGbf0mCC2JESuAksEgQCXsRAN5FNppoyu4gdF9b4qR6vRafzdctNLpdMHhVmfZo+ml2coKohrJ4vV39Qv/qe5ZV0zwer/APc//kgxtYC2J+bAA09wx4L/AFIDT9dXg0+TFP1M1tAFI4wEIbAQuwW7jNuSjIkUgUllSTakkAmNRQ5W5vYGppaAzT8tM7s1SulGKU6nfCN1XSpXuBU/NePAt9KbZR+AXzVTsghpUKXl3ZUqZqdpwVV2kvc1goKptTuyb6VYzTL+aB3njAFGKV7msPYEn7hVKvFwL6n2VyrbxyappimHncFepvCWAOdyYu7bQZA6UVxk6NcHnN01teAjrsddLVq038t08o5JqLMZ5Cvo0VqtTTHjguTwadToqmnY9ujqLUX/AHboDcWUFPI1WVsbmY/3A2nKsrhHLKFF5Jr8FFEJ5C9rGnjMBFpCFLg8vq65qVHGT1KylvB89vqqqfLKB2HfBSFOW2BrFgf2LgvwVDh3KVwCwPhYAQjgVM+CSdThPyyipXU+mme74OiSoTS/JWopinJlsrKbcmaqgbgy3kCbnITyDZfsBTwX7htYdoAO24gLAmsCC/BblQouSmB7hQrF3IuwChwzKyMXuA4gt72Bu+BRUIpy2CGe4F35JXB8oYsA8QOJsDgVgov2JPsGxWSAae5pWUcGfO47hDP+mUhZCngocSSheSHjgCSzgGieFNizAEputhUwyy7jjbAQZsS/Aq5K+xQLsOwtQUcgAqzsahO4JLIErqLljLNKMuCassAG9mMe7G0JBD8QBClLlO5Z4QtbBMfne5exEcroW5XIgJCRARLa9yIBjuSREUMLdA6VwREF00vYzXQumVNiIDmEXIiYqaKGREE1YiIIiIgFAyIDdLkiIsU+AIih2LciIiQ4IgLbgZIijFeDJEQXklciAUREAopkiAv2JPgiAdj2eh17/Crf/wBX/BEB7lM4hHh9Zf1Vv+lERIrkDIgIsoiAl9SNwvciKJrgvuRERPCuREFSX2DciKElbBEA2JZIgMpxW5w7jSpmp7kQRV7JZJtUqCIBpUKXl3Kq/wAvOSIBqq6VbJmhTfZYIijRK76ttiIBq4pCqyVK3IgKuElSlcxDnpIgDsPuRBDS4wdaa+qCIo1MGk4cpwyIivTR6myVdMvlG6dbTe8eSII6LUpaSVSt3NWbd/eSIosPNwbSzUl5ZEBx19el0OlOanujyoiKLMoeSIJUW1rkRRDtBEEN3VFNnyb+lRBEaiMt/cwyIIyzMkQVXYSRAP8ABEQFctyIBX4LyRBFkt8kRQluRBULbkiCJL7D+5EUU8IURAUqcXF2VrkQF+4t7ERRIVciAsvY0+V+SIqJLOwYtuRANh5ZEBDxJEEWwuMyRAXZIVZYIgL2/JbWIihm424giAt5j2NYREBKd2ScpkQArJyaeVyRAf/Z"
_COIN_CACHE = {"bytes": None, "fail_until": 0.0}

async def _get_coin_icon():
    """The bot's coin image as PNG bytes, or None. Order: 'coin.png' next to the bot, then the custom
    emoji set as COIN in config.py (<:name:id>) downloaded from Discord's CDN. Cached after first success."""
    import re as _rx, time as _t
    if _COIN_CACHE["bytes"]:
        return _COIN_CACHE["bytes"]
    if _t.time() < _COIN_CACHE["fail_until"]:
        return None
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        with open(os.path.join(here, "coin.png"), "rb") as fh:
            _COIN_CACHE["bytes"] = fh.read()
            return _COIN_CACHE["bytes"]
    except OSError:
        pass
    m = _rx.search(r"<a?:\w+:(\d+)>", str(COIN))
    if m:
        try:
            import aiohttp
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as sess:
                async with sess.get(f"https://cdn.discordapp.com/emojis/{m.group(1)}.png?size=128") as r:
                    if r.status == 200:
                        _COIN_CACHE["bytes"] = await r.read()
                        return _COIN_CACHE["bytes"]
        except Exception as e:
            print(f"[profile] couldn't download the coin emoji: {type(e).__name__}: {e}")
    _COIN_CACHE["fail_until"] = _t.time() + 600          # don't retry for 10 minutes
    return None

def generate_profile_card(name: str, rank_name: str, coins: int, cur: int, need: int,
                          avatar_bytes: bytes = None, bar_label: str = "ELO", coin_bytes: bytes = None) -> bytes:
    """Compact dark profile card: name, rank, coins + coin stack, progress bar, avatar on the right."""
    S, W, H = 3, 400, 120
    gold = (255, 204, 0)
    # background: vertical gradient clipped to a rounded rectangle
    try:                                                          # Blue Lock stadium artwork
        bg = Image.open(io.BytesIO(_b64.b64decode(_PROFILE_BG_B64))).convert("RGB").resize((W * S, H * S), Image.LANCZOS)
        bg = Image.blend(bg, Image.new("RGB", bg.size, (8, 12, 24)), 0.28)   # slight darkening so text stays readable
    except Exception:                                             # fallback: plain gradient
        bg = Image.new("RGB", (W * S, H * S))
        bd = ImageDraw.Draw(bg)
        for y in range(H * S):
            t = y / (H * S - 1)
            bd.line((0, y, W * S, y), fill=(int(46 - 20 * t), int(54 - 22 * t), int(70 - 26 * t)))
    mask = Image.new("L", (W * S, H * S), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, W * S - 1, H * S - 1), radius=16 * S, fill=255)
    img = Image.new("RGBA", (W * S, H * S), (0, 0, 0, 0))
    img.paste(bg, (0, 0), mask)
    d = ImageDraw.Draw(img)

    ax, ay, asz = 328, 24, 62                                    # avatar box (1x units)
    f_name, name = _fit_font(d, str(name), 17 * S, (ax - 24 - 12) * S)
    d.text((24 * S, 36 * S), name, font=f_name, fill=(255, 255, 255), anchor="ls")

    f_rank = _arena_font(16 * S)
    rank_txt = f"Rank: {rank_name}"
    d.text((24 * S, 62 * S), rank_txt, font=f_rank, fill=gold, anchor="ls")
    rank_w = d.textlength(rank_txt, font=f_rank) / S

    f_coin = _arena_font(17 * S)
    cx = max(160, int(24 + rank_w + 22))
    d.text((cx * S, 62 * S), str(int(coins)), font=f_coin, fill=(235, 238, 245), anchor="ls")
    tx = cx + d.textlength(str(int(coins)), font=f_coin) / S + 8
    coin_img = None
    if coin_bytes:                                               # the bot's own coin image
        try:
            coin_img = Image.open(io.BytesIO(coin_bytes)).convert("RGBA")
            ch = 24 * S
            coin_img = coin_img.resize((max(1, round(coin_img.width * ch / coin_img.height)), ch), Image.LANCZOS)
            img.alpha_composite(coin_img, (int(tx * S), int(55 * S - ch / 2)))
        except Exception:
            coin_img = None
    if coin_img is None:                                         # fallback: drawn coin stack
        for i in range(3):
            ccy = (57 - 4 * i) * S
            box = (int(tx * S), int(ccy - 6 * S), int((tx + 26) * S), int(ccy + 6 * S))
            d.ellipse(box, fill=(238, 176, 16), outline=(140, 92, 0), width=S)
            d.ellipse((box[0] + 4 * S, box[1] + 3 * S, box[2] - 4 * S, box[3] - 3 * S), outline=(255, 226, 120), width=S)

    need = max(1, int(need))
    f_xp = _arena_font(12 * S, bold=False)
    d.text((24 * S, 88 * S), f"{bar_label}: {int(cur)} / {need}", font=f_xp, fill=(205, 210, 222), anchor="ls")

    bx0, bx1, by0, by1 = 24, 376, 94, 104                         # progress bar
    d.rounded_rectangle((bx0 * S, by0 * S, bx1 * S, by1 * S), radius=5 * S, fill=(62, 68, 84))
    frac = max(0.0, min(1.0, cur / need))
    if frac > 0:
        fx1 = bx0 + max(10, (bx1 - bx0) * frac)
        d.rounded_rectangle((bx0 * S, by0 * S, int(fx1 * S), by1 * S), radius=5 * S, fill=gold)

    av = None                                                     # avatar (rounded square)
    if avatar_bytes:
        try:
            av = Image.open(io.BytesIO(avatar_bytes)).convert("RGBA")
            m = min(av.size)
            av = av.crop(((av.width - m) // 2, (av.height - m) // 2,
                          (av.width + m) // 2, (av.height + m) // 2)).resize((asz * S, asz * S), Image.LANCZOS)
        except Exception:
            av = None
    if av is None:
        av = Image.new("RGBA", (asz * S, asz * S), (70, 78, 98, 255))
        ImageDraw.Draw(av).text((asz * S // 2, asz * S // 2), (str(name)[:1] or "?").upper(),
                                font=_arena_font(30 * S), fill=(230, 233, 240), anchor="mm")
    am = Image.new("L", (asz * S, asz * S), 0)
    ImageDraw.Draw(am).rounded_rectangle((0, 0, asz * S - 1, asz * S - 1), radius=9 * S, fill=255)
    img.paste(av, (ax * S, ay * S), am)

    out = io.BytesIO()
    img.resize((W * 2, H * 2), Image.LANCZOS).save(out, format="PNG")
    return out.getvalue()

# ─── Live arena feed ──────────────────────────────────────────────────────────
_ARENA_BUSY: set = set()
ARENA_DURATION = 180     # seconds the live match takes (~4.5s per beat, like the reference). Lower = faster
ARENA_TICKS    = 12      # message updates (every ARENA_DURATION/ARENA_TICKS s)

ARENA_SCOREBOARD_IMAGE = False   # set True to also attach the old scoreboard picture

def _goal_fields(result, upto=90, final=False):
    """Goal log: '43' ⚽ Scorer' with the assist in italics underneath, HT / FT markers."""
    rows = sorted([(m, True, n) for m, n in result["h_goals"] if m <= upto] +
                  [(m, False, n) for m, n in result["a_goals"] if m <= upto])
    out = []
    def add(rs):
        for m, is_h, n in rs:
            ast = (result["h_assists"] if is_h else result["a_assists"]).get(m)
            out.append(f"**{_min_label(m)}** ⚽ **{n}**" + ("" if is_h else " (Away)"))
            if ast:
                out.append(f"*{ast}*")
    add([r for r in rows if r[0] <= 45])
    if upto >= 45 or final:
        out.append("─────────── HT ───────────")
    add([r for r in rows if r[0] > 45])
    if final:
        out.append("─────────── FT ───────────")
    return "\n".join(out)[:1024] if rows or upto >= 45 or final else None

def _match_embed(result, h_team, a_team, h_name, a_name, h_mention, a_mention,
                 h_rank, a_rank, minute, line, hs, as_, ball=None, color=C_BLUE, final=False):
    """Live match card: score title, away name, minute + commentary, ball holder (card thumbnail),
    Home line-up, goal log, Away line-up."""
    desc = f"**{a_name}**\n\n**{_min_label(minute)}** {line}"
    if ball:
        side, card = ball
        nm  = card.get("name", "?") if isinstance(card, dict) else str(card)
        pos = card.get("position", "") if isinstance(card, dict) else ""
        desc += f"\n\n**Ball with:** [{'Home' if side else 'Away'}] {nm}" + (f" ({pos})" if pos else "")
    e = discord.Embed(title=f"{h_rank} {h_name} {hs}-{as_} {a_rank}".strip(),
                      description=desc, color=C_BLUE)   # always blue side bar
    if ball and isinstance(ball[1], dict):
        try:
            if has_card_image(ball[1]):
                e.set_thumbnail(url=ball[1]["image"])
        except Exception:
            pass
    def team_block(mention, form, lineup, total):
        return f"Manager: {mention}\nFormation: {form}\n**Total OVR:** `{total}`"[:1024]
    e.add_field(name="Home Team", inline=False,
                value=team_block(h_mention, result["h_form"], result["h_lineup"], result["h_total_ovr"]))
    gf = _goal_fields(result, upto=minute, final=final)
    if gf:
        e.add_field(name="\u200b", value=gf, inline=False)
    e.add_field(name="Away Team", inline=False,
                value=team_block(a_mention, result["a_form"], result["a_lineup"], result["a_total_ovr"]))
    return e

def _goal_min(m: int) -> str:
    return f"'90+{m - 90}" if m > 90 else f"'{m}"

def _arena_match_embed(result, h_user, a_user, h_mention, a_mention, h_rank, a_rank,
                       minute, line, hs, as_, ball=None, label="Ranked Arena", ball_label="Ball with"):
    """Arena live card with an explicit possession label for goals and match breaks."""
    sep = "-" * 34
    desc = f"**Score:** {hs} - {as_}\n\n**{_min_label(minute)}** {line}"
    if ball_label in ("Half-time", "Match Finished"):
        desc += f"\n\n**Status:** {ball_label}"
    elif ball:
        side, card = ball
        nm  = card.get("name", "?") if isinstance(card, dict) else str(card)
        pos = card.get("position", "") if isinstance(card, dict) else ""
        desc += f"\n\n**{ball_label}:** [{'Home' if side else 'Away'}] {nm}" + (f" ({pos})" if pos else "")

    def side_block(label, mention, rank, form, total, goals):
        return (f"{label}\nManager: {mention} {rank}\n"
                f"Formation: {form}\nTotal OVR: {total}\nGoals ⚽ {goals}\n")

    rows = sorted([(m, "Home", n) for m, n in result["h_goals"] if m <= minute] +
                  [(m, "Away", n) for m, n in result["a_goals"] if m <= minute], key=lambda r: r[0])
    def half(lo, hi):
        return "\n".join(f"[{sd}] ⚽ {n} {_goal_min(m)}" for m, sd, n in rows if lo <= m <= hi) or "No goals"

    goals_txt = f"First Half Goals:\n{half(0, 45)}"
    if minute > 45:
        goals_txt += f"\n--------Half Time------------\nSecond Half Goals:\n{half(46, 200)}"
    desc += (f"\n\n{side_block('Home Team', h_mention, h_rank, result['h_form'], result['h_total_ovr'], hs)}{sep}\n"
             f"{side_block('Away Team', a_mention, a_rank, result['a_form'], result['a_total_ovr'], as_)}{sep}\n"
             f"{goals_txt}")
    e = discord.Embed(title=f"{label} ⚽ {h_user} - ⚽ {a_user}", description=desc[:4096], color=C_BLUE)
    if ball and isinstance(ball[1], dict):
        try:
            if has_card_image(ball[1]):
                e.set_thumbnail(url=ball[1]["image"])
        except Exception:
            pass
    return e

def _min_label(m: int) -> str:
    return f"90+{m - 90}'" if m > 90 else f"{m}'"

def _match_stats_embed(result) -> discord.Embed:
    """Clean post-match report: team comparison plus only the top three performers."""
    e = discord.Embed(
        title="📊 MATCH STATISTICS",
        description="**TEAM COMPARISON**",
        color=C_BLUE,
    )

    h_rows = result.get("h_stats", [])
    a_rows = result.get("a_stats", [])
    stat_labels = (("sht", "Shots"), ("pas", "Passes"), ("stl", "Steals"),
                   ("blk", "Blocks"), ("int", "Interceptions"), ("sb", "2nd balls"))

    def total(rows, key):
        return sum(int(stats.get(key, 0) or 0) for _, _, stats in rows)

    # Compact side-by-side comparison. Goals are taken from the actual goal log.
    h_goals = len(result.get("h_goals", []))
    a_goals = len(result.get("a_goals", []))
    comparison = [f"{'Statistic':<16} {'HOME':>5}  {'AWAY':>5}", "`-------------------------------`"]
    comparison.append(f"{'Goals':<16} {h_goals:>5}  {a_goals:>5}")
    for key, label in stat_labels:
        comparison.append(f"{label:<16} {total(h_rows, key):>5}  {total(a_rows, key):>5}")
    e.add_field(name="Team Performance", value="```text\n" + "\n".join(comparison) + "\n```", inline=False)

    # Rank all players using match contributions; display only the best three.
    # Goals and defensive actions carry more weight than routine passes/shots.
    performers = []
    goal_counts = {}
    for side, goals in (("HOME", result.get("h_goals", [])), ("AWAY", result.get("a_goals", []))):
        for _, name in goals:
            goal_counts[(side, name)] = goal_counts.get((side, name), 0) + 1

    for side, rows in (("HOME", h_rows), ("AWAY", a_rows)):
        for pos, name, stats in rows:
            gl = goal_counts.get((side, name), int(stats.get("gl", 0) or 0))
            sht = int(stats.get("sht", 0) or 0)
            pas = int(stats.get("pas", 0) or 0)
            stl = int(stats.get("stl", 0) or 0)
            blk = int(stats.get("blk", 0) or 0)
            interceptions = int(stats.get("int", 0) or 0)
            second = int(stats.get("sb", 0) or 0)
            score = gl * 6 + stl * 2 + blk * 2 + interceptions * 2 + second + sht * 0.5 + pas * 0.15
            performers.append((score, side, pos, name, gl, sht, pas, stl, blk, interceptions, second))

    performers.sort(key=lambda item: (item[0], item[4], item[5], item[3]), reverse=True)
    top = performers[:3]
    if top:
        lines = []
        medals = ("🥇", "🥈", "🥉")
        for i, (_, side, pos, name, gl, sht, pas, stl, blk, interceptions, second) in enumerate(top):
            lines.append(
                f"{medals[i]} **{name}** · {pos} · {side}\n"
                f"⚽ {gl} goals  |  🎯 {sht} shots  |  ↗ {pas} passes\n"
                f"🛡 {stl} steals  |  {blk} blocks  |  {interceptions} INT  |  {second} 2nd balls"
            )
        e.add_field(name="⭐ Top Performers", value="\n".join(lines)[:1024], inline=False)
    else:
        e.add_field(name="⭐ Top Performers", value="No player statistics available.", inline=False)

    corners = result.get("corners", {True: 0, False: 0})
    fkicks = result.get("fkicks", {True: 0, False: 0})
    e.add_field(
        name="Set Pieces",
        value=(f"**Corners**  ·  Home `{corners.get(True, 0)}`  |  Away `{corners.get(False, 0)}`\n"
               f"**Free kicks**  ·  Home `{fkicks.get(True, 0)}`  |  Away `{fkicks.get(False, 0)}`"),
        inline=False,
    )
    e.set_footer(text="Top 3 players ranked by overall match contributions")
    return e

class MatchStatsView(discord.ui.View):
    """'View Match Stats' button under the final result — shows the stats privately."""
    def __init__(self, result):
        super().__init__(timeout=1800)
        self.result = result

    @discord.ui.button(label="View Match Stats", style=discord.ButtonStyle.primary)
    async def stats_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(embed=_match_stats_embed(self.result), ephemeral=True)
async def _arena_live(interaction, result, h_team, a_team, h_name, a_name,
                      h_mention="", a_mention="", h_rank="", a_rank="", arena_layout=False, label="Ranked Arena"):
    """Live feed on a fixed schedule: minutes 0–90 are played in ARENA_DURATION seconds (first update
    after ~3s). Fouls / yellow cards add stoppage time, which plays out after the 90."""
    import asyncio, random, time
    f      = ARENA_DURATION / 120
    added  = result.get("added", 0)
    first  = sorted((e for e in result["events"] if e[0] <= 45), key=lambda e: e[0])
    second = sorted((e for e in result["events"] if e[0] > 45),  key=lambda e: e[0])

    sched = [(0.0, 0, f"**{h_team}** vs **{a_team}** — the stadium is rocking! **KICK OFF!**", False, None, None)]
    def spread(evs, t0, t1):
        n = len(evs)
        for i, event in enumerate(evs):
            m, line, goal, ish, event_ball = event
            sched.append((t0 + (t1 - t0) * (i / max(1, n - 1)), m, line, goal, ish, event_ball))
    spread(first, 3 * f, 56 * f)
    sched.append((60 * f, 45, random.choice([
        "**HALF TIME!** The players head down the tunnel — the managers have plenty to say.",
        "**HALF TIME!** A breathless first half comes to an end."]), False, None, None))
    spread(second, 63 * f, 114 * f)
    if added:
        sched.append((117 * f, 90, f"**Added time:** {added} minute{'s' if added != 1 else ''} will be played.", False, None, None))
    sched.append((ARENA_DURATION + added * (ARENA_DURATION / 90), 90 + added,
                  "**FULL TIME!** The referee ends the match!", False, None, None))
    sched.sort(key=lambda x: x[0])

    def render(minute, line, h, a, ball, ball_label="Ball with"):
        if arena_layout:
            return _arena_match_embed(result, h_name, a_name, h_mention, a_mention, h_rank, a_rank,
                                      minute, line, h, a, ball, label, ball_label)
        return _match_embed(result, h_team, a_team, h_name, a_name, h_mention, a_mention,
                            h_rank, a_rank, minute, line, h, a, ball, color=0xFF4757)

    msg = await interaction.followup.send(embed=render(0, sched[0][2], 0, 0, None))
    start, hs, as_, cur_ball = time.monotonic(), 0, 0, None
    for t, minute, line, goal, is_home, event_ball in sched[1:]:
        await asyncio.sleep(max(0, start + t - time.monotonic()))
        ball_label = "Ball with"
        if "HALF TIME" in line:
            ball_label = "Half-time"
        elif "FULL TIME" in line:
            ball_label = "Match Finished"
        elif "Added time" not in line and event_ball is not None:
            cur_ball = event_ball
        if goal:
            hs += bool(is_home); as_ += (not is_home)
            if event_ball is not None:
                cur_ball = event_ball
        try:
            await msg.edit(embed=render(minute, line, hs, as_, cur_ball, ball_label))
        except Exception:
            pass
    return msg

# ─── /friendly  (was /arena @user) — unranked match against a chosen player ─────────────────
@tree.command(name="friendly", description="Challenge a player to a friendly match (no ELO, coins or record changes)")
@app_commands.describe(
    opponent  = "Player to challenge",
    your_team = "Your team name (default: My Team)"
)
async def slash_friendly(interaction: discord.Interaction, opponent: MemberOrUser, your_team: str = ""):
    if opponent == interaction.user:
        await interaction.response.send_message("❌ You can't challenge yourself!", ephemeral=True)
        return
    if opponent.bot:
        await interaction.response.send_message("❌ Can't challenge a bot!", ephemeral=True)
        return

    await interaction.response.defer()          # answer Discord straight away (the setup below can take a moment)

    h_uid = str(interaction.user.id)
    a_uid = str(opponent.id)
    hp    = get_player(h_uid)
    ap    = get_player(a_uid)

    # Ensure arena_rp field exists
    if "arena_rp"     not in hp: hp["arena_rp"] = ARENA_START_ELO
    if "arena_rp"     not in ap: ap["arena_rp"] = ARENA_START_ELO
    if "arena_wins"   not in hp: hp["arena_wins"] = 0
    if "arena_wins"   not in ap: ap["arena_wins"] = 0
    if "arena_losses" not in hp: hp["arena_losses"] = 0
    if "arena_losses" not in ap: ap["arena_losses"] = 0
    if "arena_draws"  not in hp: hp["arena_draws"] = 0
    if "arena_draws"  not in ap: ap["arena_draws"] = 0

    if not hp["teams"]:
        await interaction.followup.send("❌ You have no teams! Use `/autoteam` or `/createteam` first.", ephemeral=True)
        return
    for _pl in (hp, ap):                       # repair old teams so slots match their formation
        for _t in _pl["teams"].values():
            _t["slots"] = _fix_team(_t)
    def _best(pl):
        return max(pl["teams"], key=lambda n: team_total_ovr(pl["teams"][n], pl))
    def _arena_pick(pl):                       # saved /arenateam choice, else the strongest team
        t = pl.get("arena_team")
        return t if t in pl["teams"] else _best(pl)
    if not your_team:
        your_team = _arena_pick(hp)
    if your_team not in hp["teams"]:
        await interaction.followup.send(f"❌ Team `{your_team}` not found! Use `/teams` to check.", ephemeral=True)
        return
    if not ap["teams"]:
        await interaction.followup.send(f"❌ **{opponent.display_name}** has no teams yet!", ephemeral=True)
        return

    away_team_name = _arena_pick(ap)
    home_team = hp["teams"][your_team]
    away_team = ap["teams"][away_team_name]

    result  = simulate_match(home_team, away_team, interaction.user.display_name, opponent.display_name, hp=hp, ap=ap)

    # ── Live match feed (~2 min) ──
    if h_uid in _ARENA_BUSY or a_uid in _ARENA_BUSY:
        await interaction.followup.send("⏳ One of you is already in a match — wait for it to finish!")
        return
    _ARENA_BUSY.update({h_uid, a_uid})
    live_msg = None
    try:
        live_msg = await _arena_live(interaction, result, interaction.user.name, opponent.name,
                          interaction.user.name, opponent.name,
                          interaction.user.mention, opponent.mention,
                          get_rank_info(hp["arena_rp"])["emoji"], get_rank_info(ap["arena_rp"])["emoji"],
                          arena_layout=True, label="Friendly Match")
    except Exception as e:
        print(f"[arena] live feed failed: {type(e).__name__}: {e}")
    finally:
        _ARENA_BUSY.discard(h_uid); _ARENA_BUSY.discard(a_uid)
    try:
        hp = get_player(h_uid); ap = get_player(a_uid)   # reload fresh after the wait
        for _p in (hp, ap):
            for _k in ("arena_rp", "arena_wins", "arena_losses", "arena_draws", "wins", "losses", "draws",
                       "goals_scored", "goals_conceded", "win_streak", "best_streak", "coins"):
                _p.setdefault(_k, 0)
        h_score = result["h_score"]
        a_score = result["a_score"]

        # ── Rank info before match ──
        h_rank_before = get_rank_info(hp["arena_rp"])
        a_rank_before = get_rank_info(ap["arena_rp"])

        # ── Friendly match: nothing ranked changes (no ELO, coins, arena/overall record or streaks) ──
        h_rp_delta = a_rp_delta = coin_delta = 0
        if h_score > a_score:
            winner = interaction.user
            winner_tag = f"🏆 **{interaction.user.display_name}** wins!"
            color = 0x2ecc71
        elif a_score > h_score:
            winner = opponent
            winner_tag = f"🏆 **{opponent.display_name}** wins!"
            color = 0x2ecc71
        else:
            winner = None
            winner_tag = "🤝 Draw!"
            color = 0xf1c40f

        h_rank_after = h_rank_before                     # unchanged — friendlies never move ELO
        a_rank_after = a_rank_before
        h_rank_msg = ""

        h_rank_after = get_rank_info(hp["arena_rp"])
        a_rank_after = get_rank_info(ap["arena_rp"])

        # ── Result: same single message as /arena (banner on top, result card, stats button) ──
        h = dict(name=interaction.user.display_name, user=interaction.user.name, mention=interaction.user.mention,
                 team=your_team, emoji=h_rank_after["emoji"], tag=interaction.user.name,
                 formation=result.get("h_form"), ovr=result.get("h_total_ovr"))
        a = dict(name=opponent.display_name, user=opponent.name, mention=opponent.mention,
                 team=away_team_name, emoji=a_rank_after["emoji"], tag=opponent.name,
                 formation=result.get("a_form"), ovr=result.get("a_total_ovr"))
        main_embed = _gl_result_embed(result, h, a, h_score, a_score, "", "Friendly Match  ·  No ELO or coins",
                                      label="Friendly Match")
        png = _gl_banner_png(result, h, a, h_score, a_score) if ARENA_SCOREBOARD_IMAGE else None
        if live_msg is not None:
            try: await live_msg.delete()
            except Exception: pass
        if png:
            await interaction.followup.send(embed=main_embed, view=MatchStatsView(result),
                                            file=discord.File(io.BytesIO(png), filename="arena.png"))
        else:
            await interaction.followup.send(embed=main_embed, view=MatchStatsView(result))
    except Exception as e:
        import traceback; traceback.print_exc()
        try:
            await interaction.followup.send(
                f"⚠️ The match ended but the result couldn't be saved/posted: `{type(e).__name__}: {e}`")
        except Exception:
            pass

# ══════════════════════════════════════════════════════════════════════════════
# ARENA (ranked)  —  /arena : database-based opponents (no live matchmaking)
#   • You face the SAVED Arena team of another registered player — they never need to be online.
#   • 3 opponents near your ELO (±100, widening as needed) are offered; Refresh shows new ones.
#   • The match runs on the existing 5v5 engine with the opponent's saved formation, cards,
#     playstyles and coaching. Only the challenger's ELO / record changes.
#   • Each match is written to arena.db (SQLite) under a unique match id, so a reward can never
#     be paid twice.
#   • Queued / playing players sit in _ARENA_BUSY, so /friendly and the ranked Arena can't overlap.
# ══════════════════════════════════════════════════════════════════════════════
import asyncio as _aio
import traceback as _tb



_GL_STAT_KEYS = ("arena_rp", "arena_wins", "arena_losses", "arena_draws", "wins", "losses", "draws",
                 "goals_scored", "goals_conceded", "win_streak", "best_streak", "coins")

def _gl_prepare(uid: str, wanted: str = "", strict: bool = True):
    """Fresh player + validated Arena team -> (player, team_name, team, error_text)."""
    p = get_player(uid)
    for k in _GL_STAT_KEYS:
        p.setdefault(k, ARENA_START_ELO if k == "arena_rp" else 0)
    if not p.get("teams"):
        return None, "", None, "❌ You have no teams! Use `/autoteam` or `/createteam` first."
    for t in p["teams"].values():
        t["slots"] = _fix_team(t)
    name = wanted
    if name and name not in p["teams"]:
        if strict:
            return None, "", None, f"❌ Team `{name}` not found! Use `/teams` to check."
        name = ""
    if not name:
        t = p.get("arena_team")
        name = t if t in p["teams"] else max(p["teams"], key=lambda n: team_total_ovr(p["teams"][n], p))
    team = p["teams"][name]
    if not any((team.get("slots") or {}).values()):
        return None, "", None, f"❌ Your team **{name}** has no players — fill it with `/autoteam` or `/setslot`."
    return p, name, team, None

async def _gl_safe_edit(msg, **kw):
    if msg is None:
        return
    try:
        await msg.edit(**kw)
    except Exception:
        pass

# ── Sending one live feed to one or two channels ─────────────────────────────
def _gl_chan_id(i):
    return getattr(i, "channel_id", None) or getattr(getattr(i, "channel", None), "id", None)

class _FeedMsg:
    def __init__(self, msgs): self.msgs = msgs
    async def edit(self, **kw):
        res = await _aio.gather(*[m.edit(**kw) for m in self.msgs], return_exceptions=True)
        if all(isinstance(r, BaseException) for r in res):
            raise res[0]
    async def delete(self):
        await _aio.gather(*[m.delete() for m in self.msgs], return_exceptions=True)

class _FeedFollowup:
    def __init__(self, targets): self._t = targets
    async def send(self, *a, view_factory=None, file_factory=None, **kw):
        async def one(t):
            k = dict(kw)
            if view_factory:
                k["view"] = view_factory()
            if file_factory:
                k["file"] = file_factory()          # a fresh File per channel (a File can only be sent once)
            return await t.followup.send(*a, **k)
        res = await _aio.gather(*[one(t) for t in self._t], return_exceptions=True)
        msgs = [r for r in res if not isinstance(r, BaseException)]
        if not msgs:
            raise res[0]
        return _FeedMsg(msgs)

class _FeedInteraction:
    """Looks like an Interaction to _arena_live, but posts to every player's channel (deduped)."""
    def __init__(self, *interactions):
        seen, targets = set(), []
        for i in interactions:
            cid = _gl_chan_id(i)
            if cid is not None:
                if cid in seen:
                    continue
                seen.add(cid)
            targets.append(i)
        self.followup = _FeedFollowup(targets)

# ── Result helpers ───────────────────────────────────────────────────────────
def _gl_motm(result, hs, as_):
    if hs > as_:   goals, cards = result["h_goals"], result["h_cards"]
    elif as_ > hs: goals, cards = result["a_goals"], result["a_cards"]
    else:          goals, cards = result["h_goals"] + result["a_goals"], result["h_cards"] + result["a_cards"]
    allc = result["h_cards"] + result["a_cards"]
    find = lambda n: next((c for c in allc if c.get("name") == n), None)
    if goals:
        tally = {}
        for _, n in goals:
            tally[n] = tally.get(n, 0) + 1
        best = max(tally, key=lambda n: (tally[n], (find(n) or {}).get("ovr", 0)))
        return best, (find(best) or {})
    if cards:
        c = max(cards, key=lambda c: c.get("ovr", 0))
        return c["name"], c
    return None, None

def _gl_rank_note(before, after) -> str:
    if after["name"] == before["name"]:
        return ""
    if ARENA_RANKS.index(after) > ARENA_RANKS.index(before):
        return f"\n🎉 **RANK UP!** {before['emoji']} {before['name']} → {after['emoji']} {after['name']}!"
    return f"\n📉 **RANK DOWN** {before['emoji']} → {after['emoji']} {after['name']}"

def _gl_result_embed(result, h, a, hs, as_, ranked_value, footer, label="Ranked Arena"):
    """Final Ranked Arena card (banner is posted above it). h / a = dict(name, mention, team, emoji,
    formation, ovr, [ai])."""
    winner = h if hs > as_ else a if as_ > hs else None
    sep = "-" * 34

    def side(label, t, goals):
        return (f"{label}\nManager: {t['mention']} {t['emoji']}\n"
                f"Formation: {t.get('formation') or '?'}\nTotal OVR: {t.get('ovr', '?')}\n"
                f"Goals ⚽ {goals}\n")

    rows = sorted([(m, "Home", n) for m, n in result["h_goals"]] +
                  [(m, "Away", n) for m, n in result["a_goals"]], key=lambda r: r[0])
    def half(lo, hi):
        return "\n".join(f"[{sd}] ⚽ {n} {_goal_min(m)}" for m, sd, n in rows if lo <= m <= hi) or "No goals"

    desc = (f"**Final Score:** {hs} - {as_}\n"
            f"**Status:** 🏁 Match Finished\n\n"
            f"{side('Home Team', h, hs)}{sep}\n"
            f"{side('Away Team', a, as_)}{sep}\n"
            f"First Half Goals:\n{half(0, 45)}\n"
            f"--------Half Time------------\n"
            f"Second Half Goals:\n{half(46, 200)}\n\n"
            f"🏆 **Game Ended** 🏆\n"
            f"*Total Score: {hs}-{as_}*\n"
            + (f"{winner['mention']}'s Team wins!" if winner else "It's a draw!"))
    motm, mc = _gl_motm(result, hs, as_)
    if motm:
        mc = mc or {}
        desc += f"\n\n**Man of the Match**: {motm} (Type: {mc.get('position', '?')}, Rank: {mc.get('ovr', '?')})"

    ai = h.get("ai") or a.get("ai")
    e = discord.Embed(title=f"{'Arena vs AI' if ai else label} ⚽ {h.get('user') or h['team']} - ⚽ {a.get('user') or a['team']}",
                      description=desc[:4096], color=0x2ecc71 if winner else 0xf1c40f)
    if motm and mc and has_card_image(mc):
        e.set_image(url=mc["image"])
    e.set_footer(text=footer)
    return e

def _gl_banner_png(result, h, a, hs, as_):
    """The scoreboard banner (team, #tag, big score, scorers). None if it can't be drawn."""
    try:
        return generate_arena_scoreboard(
            h["team"], h.get("tag", ""), hs, [n for _, n in result["h_goals"]],
            a["team"], a.get("tag", ""), as_, [n for _, n in result["a_goals"]])
    except Exception as ex:
        print(f"[globalarena] scoreboard image failed: {type(ex).__name__}: {ex}")
        return None

async def _gl_post_result(live, feed, embed, result, png=None):
    """Replace the live feed with ONE message: banner image on top, result card below (MOTM card at its bottom), stats button."""
    if live is not None:
        try:
            await live.delete()
        except Exception:
            pass
    if png:
        try:
            await feed.followup.send(embed=embed, view_factory=lambda: MatchStatsView(result),
                                     file_factory=lambda: discord.File(io.BytesIO(png), filename="arena.png"))
            return
        except Exception as ex:
            print(f"[globalarena] combined post failed: {type(ex).__name__}: {ex}")
    await feed.followup.send(embed=embed, view_factory=lambda: MatchStatsView(result))

# ── Queue UI ─────────────────────────────────────────────────────────────────
# ── PvP match ────────────────────────────────────────────────────────────────
# ── AI match ─────────────────────────────────────────────────────────────────
# ─── /arena (ranked queue; was /globalarena) ─────────────────────────────────────────────────────────────
# ── Database-based opponents ─────────────────────────────────────────────────
import sqlite3 as _sql
import bisect as _bisect
import time as _tm
from contextlib import closing as _closing
from collections import deque as _deque

ARENA_DB_FILE        = os.path.join(os.path.dirname(os.path.abspath(DATA_FILE)), "arena.db")
ARENA_CHOICES        = 3      # opponents offered at once
ARENA_BASE_RANGE     = 100    # first search window: your ELO ±100
ARENA_RANGE_STEP     = 100    # window grows by this much until enough opponents are found
ARENA_POOL_TTL       = 45     # seconds the sorted opponent list is reused (one data-file read per refresh)
ARENA_RECENT_FOUGHT  = 5      # opponents from your last N matches are skipped
ARENA_SEEN_MEMORY    = 12     # opponents shown to you recently are skipped on refresh
ARENA_REFRESH_GAP    = 2.0    # seconds between refreshes

def _arena_db():
    return _sql.connect(ARENA_DB_FILE, timeout=10)

def _arena_db_init():
    if _dbstore.ENABLED:
        _dbstore.init_schema()
        return
    with _closing(_arena_db()) as con, con:
        con.execute("""CREATE TABLE IF NOT EXISTS arena_matches(
            match_id TEXT PRIMARY KEY, ts INTEGER NOT NULL,
            challenger TEXT NOT NULL, opponent TEXT NOT NULL,
            challenger_team TEXT, opponent_team TEXT,
            challenger_elo INTEGER, opponent_elo INTEGER,
            score_c INTEGER, score_o INTEGER, result TEXT,
            elo_change INTEGER, elo_after INTEGER, coins INTEGER,
            opponent_snapshot TEXT)""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_arena_challenger ON arena_matches(challenger, ts DESC)")

try:
    _arena_db_init()
except Exception as _e:
    print(f"[arena] could not prepare {ARENA_DB_FILE}: {type(_e).__name__}: {_e}")

def _arena_record(row: dict) -> bool:
    """Write the match to history. False = this match id was already recorded (duplicate -> no rewards)."""
    cols = ("match_id", "ts", "challenger", "opponent", "challenger_team", "opponent_team", "challenger_elo",
            "opponent_elo", "score_c", "score_o", "result", "elo_change", "elo_after", "coins", "opponent_snapshot")
    try:
        if _dbstore.ENABLED:
            return _dbstore.arena_insert(row)
        with _closing(_arena_db()) as con, con:
            con.execute(f"INSERT INTO arena_matches({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                        [row[c] for c in cols])
        return True
    except _sql.IntegrityError:
        return False

def _arena_unrecord(match_id: str):
    try:
        if _dbstore.ENABLED:
            _dbstore.arena_delete(match_id)
            return
        with _closing(_arena_db()) as con, con:
            con.execute("DELETE FROM arena_matches WHERE match_id=?", (match_id,))
    except Exception as ex:
        print(f"[arena] could not roll back match {match_id}: {type(ex).__name__}: {ex}")

def _arena_recent_opponents(uid: str) -> set:
    try:
        if _dbstore.ENABLED:
            return _dbstore.arena_recent(uid, ARENA_RECENT_FOUGHT)
        with _closing(_arena_db()) as con:
            cur = con.execute("SELECT opponent FROM arena_matches WHERE challenger=? ORDER BY ts DESC LIMIT ?",
                              (uid, ARENA_RECENT_FOUGHT))
            return {r[0] for r in cur.fetchall()}
    except Exception:
        return set()

def _arena_team_of(p: dict):
    """(team_name, team) of a player's saved Arena team if it has a full 5-card lineup, else None."""
    teams = p.get("teams")
    if not isinstance(teams, dict) or not teams:
        return None
    name = p.get("arena_team")
    if name not in teams:
        try:
            name = max(teams, key=lambda n: team_total_ovr(teams[n], p) if isinstance(teams[n], dict) else -1)
        except Exception:
            return None
    team = teams[name]
    if not isinstance(team, dict):
        return None
    team["slots"] = _fix_team(team, p)            # in-memory only; nothing is saved here
    if sum(1 for c in team["slots"].values() if c in CARDS) < TEAM_SIZE:
        return None
    return name, team

_ARENA_POOL = {"t": 0.0, "rows": [], "elos": []}   # rows sorted by ELO: (elo, uid, team_name, ovr, formation)

def _arena_pool(force: bool = False) -> dict:
    """Every eligible saved team, sorted by ELO. Rebuilt at most every ARENA_POOL_TTL seconds, so a
    search is one bisect over a list instead of a scan of the whole player file."""
    if not force and _tm.time() - _ARENA_POOL["t"] < ARENA_POOL_TTL:
        return _ARENA_POOL
    rows = []
    for uid, p in load_data().items():
        if not isinstance(p, dict) or _is_banned(uid):
            continue
        t = _arena_team_of(p)
        if t:
            rows.append((int(p.get("arena_rp", ARENA_START_ELO)), str(uid), t[0],
                         team_total_ovr(t[1], p), t[1].get("formation", DEFAULT_FORMATION)))
    rows.sort()
    _ARENA_POOL.update(t=_tm.time(), rows=rows, elos=[r[0] for r in rows])
    return _ARENA_POOL

def _arena_pick(uid: str, elo: int, exclude: set, n: int = ARENA_CHOICES) -> list:
    """n opponents near `elo`: ±100 first, widening by 100 until there are enough. Closer teams are
    favoured but the pick is randomised so refreshes differ. Never returns `uid` itself."""
    pool = _arena_pool()
    rows, elos = pool["rows"], pool["elos"]
    chosen = []

    def search(skip: set):
        r = ARENA_BASE_RANGE
        while True:
            lo, hi = _bisect.bisect_left(elos, elo - r), _bisect.bisect_right(elos, elo + r)
            idx = range(lo, hi)
            if len(idx) > 80:
                idx = random.sample(idx, 80)
            cand = [rows[i] for i in idx if rows[i][1] != uid and rows[i][1] not in skip]
            if len(cand) >= n - len(chosen) or (lo == 0 and hi == len(rows)):
                return cand
            r += ARENA_RANGE_STEP

    for skip in (set(exclude), set()):               # 2nd pass only if everyone was recently seen
        if len(chosen) >= n:
            break
        taken = {c["uid"] for c in chosen}
        cand = sorted(search(skip | taken), key=lambda x: abs(x[0] - elo) + random.uniform(0, 40))
        for e, ouid, tname, ovr, form in cand:
            if len(chosen) >= n:
                break
            if ouid not in taken:
                chosen.append(dict(uid=ouid, elo=e, team=tname, ovr=ovr, formation=form))
    return chosen

_ARENA_SEEN: dict = {}     # uid -> deque of opponents recently shown (memory only)

def _arena_remember(uid: str, opps: list):
    dq = _ARENA_SEEN.setdefault(uid, _deque(maxlen=ARENA_SEEN_MEMORY))
    dq.extend(o["uid"] for o in opps)

def _arena_exclusions(uid: str) -> set:
    return set(_ARENA_SEEN.get(uid, ())) | _arena_recent_opponents(uid)

async def _arena_who(uid: str):
    """(display name, tag, mention) of a player — works for people the bot has never seen online."""
    try:
        u = bot.get_user(int(uid)) or await bot.fetch_user(int(uid))
        return u.display_name, u.name, f"<@{uid}>"
    except Exception:
        return f"Player {str(uid)[-4:]}", "unknown", f"<@{uid}>"

def _arena_snapshot(team: dict, op: dict) -> str:
    """What the opponent actually fielded (for the match history)."""
    try:
        return json.dumps({"formation": team.get("formation"), "slots": team.get("slots"),
                           "coaching": (op.get("coaching") or {}).get("active"),
                           "playstyles": op.get("playstyles") or {}}, default=str)[:4000]
    except Exception:
        return "{}"

async def _arena_run_match(interaction, uid, wanted, match_id, cand, who):
    """Simulate vs the opponent's LATEST saved team, update only the challenger, store the history row."""
    feed = _FeedInteraction(interaction)
    ouid = cand["uid"]
    oname, otag, omention = who
    _ARENA_BUSY.add(uid)
    try:
        p, tname, team, err = _gl_prepare(uid, wanted, strict=False)
        if err:
            await feed.followup.send(content=err)
            return
        op = load_data().get(ouid)                       # fresh read — never creates a record
        ot = _arena_team_of(op) if isinstance(op, dict) and not _is_banned(ouid) else None
        if not ot:
            await feed.followup.send(content=f"⚠️ **{oname}** no longer has a valid Arena team. Use `/arena` for new opponents.")
            return
        otname, oteam = ot
        user = interaction.user
        result = simulate_match(team, oteam, user.display_name, oname, hp=p, ap=op)

        live = None
        try:
            live = await _arena_live(feed, result, user.name, otag, user.name, otag,
                                     user.mention, omention,
                                     get_rank_info(p["arena_rp"])["emoji"],
                                     get_rank_info(op.get("arena_rp", ARENA_START_ELO))["emoji"],
                                     arena_layout=True)
        except Exception as e:
            print(f"[arena] live feed failed: {type(e).__name__}: {e}")

        # reload fresh, apply, save (no awaits in between)
        hp = get_player(uid)
        for k in _GL_STAT_KEYS:
            hp.setdefault(k, ARENA_START_ELO if k == "arena_rp" else 0)
        opp_now = load_data().get(ouid)
        opp_elo = int(opp_now.get("arena_rp", ARENA_START_ELO)) if isinstance(opp_now, dict) else cand["elo"]
        hs, as_ = result["h_score"], result["a_score"]
        before = hp["arena_rp"]
        rb = get_rank_info(before)
        score = 1 if hs > as_ else 0 if hs < as_ else 0.5
        after = max(0, before + elo_delta(before, opp_elo, score))
        change = after - before
        coins = rb["coin_win"] if score == 1 else 0

        claimed = _arena_record(dict(
            match_id=match_id, ts=int(_tm.time()), challenger=uid, opponent=ouid,
            challenger_team=tname, opponent_team=otname, challenger_elo=before, opponent_elo=opp_elo,
            score_c=hs, score_o=as_, result="win" if score == 1 else "loss" if score == 0 else "draw",
            elo_change=change, elo_after=after, coins=coins, opponent_snapshot=_arena_snapshot(oteam, op)))
        if not claimed:
            await feed.followup.send(content="⚠️ This match was already counted — no rewards were paid twice.")
            return
        try:
            if score == 1:
                hp["coins"] += coins
                hp["arena_wins"] += 1; hp["wins"] += 1
                hp["win_streak"] += 1; hp["best_streak"] = max(hp["best_streak"], hp["win_streak"])
            elif score == 0:
                hp["arena_losses"] += 1; hp["losses"] += 1; hp["win_streak"] = 0
            else:
                hp["arena_draws"] += 1; hp["draws"] += 1
            hp["arena_rp"] = after
            hp["arena_peak"] = max(int(hp.get("arena_peak", before)), after)
            hp["goals_scored"] += hs; hp["goals_conceded"] += as_
            save_player(uid, hp)
        except Exception:
            _arena_unrecord(match_id)
            raise
        ra = get_rank_info(after)

        sg = lambda d: f"{'+' if d >= 0 else ''}{d} ELO"
        ranked = (f"**{user.name}**: {ra['name']} · {after} ELO ({sg(change)}){_gl_rank_note(rb, ra)}\n"
                  f"Highest ELO: `{hp['arena_peak']}`  ·  *{otag}'s ELO is unaffected.*")
        h = dict(name=user.display_name, user=user.name, mention=user.mention, team=tname, emoji=ra["emoji"], tag=user.name,
                 formation=team.get("formation", DEFAULT_FORMATION), ovr=team_total_ovr(team, hp))
        a = dict(name=oname, user=otag, mention=omention, team=otname, emoji=get_rank_info(opp_elo)["emoji"], tag=otag,
                 formation=oteam.get("formation", DEFAULT_FORMATION), ovr=team_total_ovr(oteam, op))
        footer = "Arena  ·  " + (f"+{coins} coins for the win" if coins else "No coins — " + ("Draw" if score == .5 else "Loss"))
        emb = _gl_result_embed(result, h, a, hs, as_, ranked, footer)
        await _gl_post_result(live, feed, emb, result, _gl_banner_png(result, h, a, hs, as_))
    except Exception as e:
        _tb.print_exc()
        try:
            await feed.followup.send(content=f"⚠️ The Arena match couldn't be completed: `{type(e).__name__}: {e}`")
        except Exception:
            pass
    finally:
        _ARENA_BUSY.discard(uid)

@tree.command(name="arena", description="Ranked Arena — the bot auto-matches you with a saved team near your ELO")
@app_commands.describe(your_team="Your team name (default: your Arena team)")
async def slash_globalarena(interaction: discord.Interaction, your_team: str = ""):
    await interaction.response.defer()
    uid = str(interaction.user.id)
    if uid in _ARENA_BUSY:
        await interaction.followup.send("⏳ You're already in a match — wait for it to finish!", ephemeral=True)
        return
    p, tname, team, err = _gl_prepare(uid, your_team)
    if err:
        await interaction.followup.send(err, ephemeral=True)
        return
    team["slots"] = _fix_team(team, p)
    if sum(1 for c in team["slots"].values() if c in CARDS) < TEAM_SIZE:
        await interaction.followup.send(f"❌ **{tname}** needs a full lineup of {TEAM_SIZE} cards for the Arena — "
                                        f"fill it with `/autoteam` or `/setslot`.", ephemeral=True)
        return
    try:
        opps = _arena_pick(uid, p["arena_rp"], _arena_exclusions(uid), n=1)
    except Exception as e:
        _tb.print_exc()
        await interaction.followup.send(f"⚠️ Couldn't look up opponents: `{type(e).__name__}: {e}`")
        return
    if not opps:
        await interaction.followup.send(embed=discord.Embed(
            title="🏟️ No opponents yet",
            description=("No other player has a full Arena team saved yet. As soon as someone builds one "
                         "(`/autoteam`), they'll show up here — they don't need to be online."),
            color=C_GRAY))
        return
    _arena_remember(uid, opps)
    opp = opps[0]
    who = await _arena_who(opp["uid"])
    await _arena_run_match(interaction, uid, tname, uuid.uuid4().hex, opp, who)

# ─── /coaching ────────────────────────────────────────────────────────────────
coaching_group = app_commands.Group(name="coaching", description="Arena coaching: small stat buffs for your team")

def _coaching_embed(p: dict) -> discord.Embed:
    c = p.setdefault("coaching", coach_default())
    pid = str(c.get("active", "1")); pre = c["presets"].get(pid, {})
    lvl = int(c.get("level", 1))
    emb = discord.Embed(title="🧠 Coaching", color=0x3498DB,
                        description=f"Level **{lvl}/{COACH_MAX_LEVEL}** · Preset slots **{c.get('slots', 1)}/{COACH_MAX_SLOTS}** · "
                                    f"Points **{coach_spent(pre)}/{coach_points_cap(lvl)}** · Active preset **{pid}**")
    for k in COACH_CATS:
        pts = int(pre.get(k, 0))
        emb.add_field(name=COACH_LABEL[k], value=f"{pts}/{COACH_MAX_POINTS} → **+{pts * COACH_PER_POINT[k]:g}**", inline=True)
    nxt = coach_upgrade_cost(lvl)
    emb.add_field(name="Next upgrade", value=("Max level" if nxt is None else f"{nxt:,} coins · `/coaching upgrade`"), inline=False)
    emb.set_footer(text="Coaching gives small buffs only; card stats and OVR always matter most.")
    return emb

@coaching_group.command(name="view", description="View your coaching setup")
async def coaching_view(interaction: discord.Interaction):
    p = get_player(str(interaction.user.id))
    await interaction.response.send_message(embed=_coaching_embed(p), ephemeral=True)

@coaching_group.command(name="allocate", description="Add or remove points in a coaching category")
@app_commands.choices(category=[app_commands.Choice(name=COACH_LABEL[k], value=k) for k in COACH_CATS])
async def coaching_allocate(interaction: discord.Interaction, category: app_commands.Choice[str], points: int):
    uid = str(interaction.user.id); p = get_player(uid)
    ok, msg = coach_allocate(p, category.value, points)
    if ok:
        save_player(uid, p)
    await interaction.response.send_message(("✅ " if ok else "❌ ") + msg, ephemeral=True)

@coaching_group.command(name="unlock-slot", description="Unlock another coaching preset slot")
async def coaching_unlock(interaction: discord.Interaction):
    uid = str(interaction.user.id); p = get_player(uid)
    ok, msg = coach_unlock_slot(p)
    if ok:
        save_player(uid, p)
    await interaction.response.send_message(("✅ " if ok else "❌ ") + msg, ephemeral=True)

@coaching_group.command(name="upgrade", description="Spend coins to raise your coaching level (+1 point per level)")
@app_commands.describe(amount="How many levels, or 'all' to upgrade as far as you can afford (default 1)")
async def coaching_upgrade_cmd(interaction: discord.Interaction, amount: str = "1"):
    uid = str(interaction.user.id); p = get_player(uid)
    ok, msg = coach_upgrade(p, amount)
    if ok:
        save_player(uid, p)
    await interaction.response.send_message(("✅ " if ok else "❌ ") + msg, ephemeral=True)

tree.add_command(coaching_group)

# ─── /seasonrewards ──────────────────────────────────────────────────────────
@tree.command(name="seasonrewards", description="View the Arena Season end rewards for each rank")
async def slash_seasonrewards(interaction: discord.Interaction):
    rank_lines = []
    for rank in ARENA_RANKS:
        name      = rank["name"]
        reward    = SEASON_REWARDS.get(name, {})
        coins     = reward.get("coins", 0)
        frame     = reward.get("frame")
        frame_str = f"\n  ┗ {frame}" if frame else ""
        rank_lines.append(f"{rank['emoji']} **{name}**  —  **{coins:,}** {COIN}{frame_str}")

    embed = discord.Embed(
        title="🏆  Season Rewards",
        description=(
            f"*Rewards are distributed to **all players** at the end of each season.*\n"
            f"*Your rank at season end determines your prize.*\n"
            ""
        ),
        color=0x7B2FBE
    )
    embed.add_field(name="Rank Rewards", value="\n".join(rank_lines), inline=False)
    embed.add_field(
        name="📌 Notes",
        value=(
            "• Season end is announced by the server owner\n"
            "• After rewards, all ELO resets to 100\n"
            "• Supreme & Egoist receive an exclusive **Icon Frame** badge\n"
            "• Frames are shown in your `/stats`"
        ),
        inline=False
    )
    embed.set_footer(text="Blue Lock TCG  ·  Climb the ranks before the season ends!")
    await interaction.response.send_message(embed=embed)
# ─── /seasonend  (OWNER ONLY) ─────────────────────────────────────────────────
@tree.command(name="seasonend", description="[OWNER] End the current season — distribute rewards and reset all ELO")
async def slash_seasonend(interaction: discord.Interaction):
    if interaction.user.id not in OWNER_IDS:
        await interaction.response.send_message("❌ Owner only command!", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=False)

    data = load_data()
    if not data:
        await interaction.followup.send("❌ No player data found.", ephemeral=True)
        return

    tally  = {r["name"]: [] for r in ARENA_RANKS}
    frames = []

    for uid, p in data.items():
        rp     = p.get("arena_rp", ARENA_START_ELO)
        rank   = get_rank_info(rp)
        reward = SEASON_REWARDS.get(rank["name"], {"coins": 0, "frame": None})

        p["coins"] = p.get("coins", 0) + reward["coins"]

        if reward["frame"]:
            if "frames" not in p:
                p["frames"] = []
            if reward["frame"] not in p["frames"]:
                p["frames"].append(reward["frame"])
            frames.append((uid, rp, rank["name"], reward["frame"]))

        tally[rank["name"]].append(uid)
        p["arena_rp"]     = ARENA_START_ELO
        p["arena_wins"]   = 0
        p["arena_losses"] = 0
        p["arena_draws"]  = 0

    save_data(data)

    embed = discord.Embed(
        title="🏆  Season Over — Rewards Sent!",
        description=(
            f"*The season has ended. All players have received their rewards.*\n"
            f"*Arena ELO has been reset. The climb starts again!*\n"
            ""
        ),
        color=0xFFD700
    )

    for rank in ARENA_RANKS:
        name      = rank["name"]
        players   = tally[name]
        reward    = SEASON_REWARDS.get(name, {})
        coins     = reward.get("coins", 0)
        frame     = reward.get("frame", "")
        frame_str = f"  +  {frame}" if frame else ""
        embed.add_field(
            name=f"{rank['emoji']} {name}  ({len(players)} players)",
            value=f"**{coins:,}** {COIN} each{frame_str}",
            inline=True
        )

    if frames:
        frame_lines = "\n".join(f"<@{uid}> ({rname}) — {fr}" for uid, rp, rname, fr in frames[:10])
        embed.add_field(name="🖼️ Frame Recipients", value=frame_lines[:1020], inline=False)

    embed.set_footer(text=f"Season ended by {interaction.user.display_name}  ·  Blue Lock TCG")
    await interaction.followup.send(embed=embed)
# ─── /stats ───────────────────────────────────────────────────────────────────
def _manager_stats_embed(target, data: dict) -> "discord.Embed":
    """The /stats manager-profile embed (also used by the profile card's Stats button)."""
    uid = str(target.id)
    p = data[uid]

    rp    = p.get("arena_rp", ARENA_START_ELO)
    rank  = get_rank_info(rp)
    nxt   = get_next_rank(rp)
    wins, losses, draws = p.get("wins", 0), p.get("losses", 0), p.get("draws", 0)
    total = wins + losses + draws
    rate  = round(wins / total * 100, 1) if total else 0.0

    # leaderboard position by ELO (ties broken by arena wins)
    def _rk(pp): return (pp.get("arena_rp", ARENA_START_ELO), pp.get("arena_wins", 0))
    if total:
        pos = 1 + sum(1 for u, pp in data.items() if u != uid and isinstance(pp, dict) and _rk(pp) > _rk(p))
        ranking = f"#{pos}"
    else:
        ranking = "Unranked"

    cards  = [c for c in p.get("cards", []) if c in CARDS]
    best   = max((c for c in set(cards) if has_card_image(CARDS[c])),
                 key=lambda c: get_card_ovr(p, c), default=None)
    pts_line = f"`{rp}` pts" + (f"  ·  next: {nxt['emoji']} **{nxt['name']}** at `{nxt['min_rp']}`" if nxt else "  ·  **MAX RANK**")

    embed = discord.Embed(
        title=f"👤 {target.display_name}'s Profile",
        description=(f"{rank['emoji']} **{rank['name']}**  ·  `{rp}` ELO\n"
                     f"🏆 Ranking: **{ranking}**"),
        color=C_BLUE)
    embed.set_thumbnail(url=target.display_avatar.url)

    embed.add_field(name=f"{COIN} Coins", value=f"{p.get('coins', 0):,}", inline=False)
    embed.add_field(name=f"{CARDS_EMOJI} Cards Owned",
                    value=f"{len(cards)}  ·  {len(set(cards))} unique", inline=False)

    if p.get("frames"):
        embed.add_field(name="Season Frames", value="  ".join(p["frames"]), inline=False)
    if best is not None:
        _bsid = next((sid for sid, cid in p.get("copies", {}).items() if cid == best), None)
        embed.add_field(name="🌟 Showcased Card",
                        value=(f"{CARDS[best]['name']} - "
                               f"{get_card_ovr(p, best)} OVR ({CARDS[best]['position']})"
                               + (f" ID: `{_bsid}`" if _bsid else "")), inline=False)
        embed.set_image(url=CARDS[best]["image"])
    embed.set_footer(text="Blue Lock TCG  ·  /seasonrewards for season prizes")
    return embed

@tree.command(name="stats", description="View a manager profile")
@app_commands.describe(member="Player to view (leave blank for yourself)")
async def slash_stats(interaction: discord.Interaction, member: MemberOrUser = None):
    target = member or interaction.user
    uid    = str(target.id)
    data   = load_data()
    if uid not in data:
        await interaction.response.send_message(
            "❌ That player hasn't started yet." if member else "Use `/start` first!", ephemeral=True)
        return
    await interaction.response.send_message(embed=_manager_stats_embed(target, data))

@tree.command(name="profile", description="View a profile card (rank, coins, progress)")
@app_commands.describe(member="Player to view (leave blank for yourself)")
async def slash_profile(interaction: discord.Interaction, member: MemberOrUser = None):
    target = member or interaction.user
    uid    = str(target.id)
    data   = load_data()
    if uid not in data:
        await interaction.response.send_message(
            "❌ That player hasn't started yet." if member else "Use `/start` first!", ephemeral=True)
        return
    await interaction.response.defer()
    p    = data[uid]
    rp   = int(p.get("arena_rp", ARENA_START_ELO))
    rank = get_rank_info(rp)
    nxt  = get_next_rank(rp)
    cur, need = ((rp - rank["min_rp"], nxt["min_rp"] - rank["min_rp"]) if nxt else (1, 1))   # full bar at max rank
    try:
        avatar = await target.display_avatar.replace(size=256, format="png").read()
    except Exception:
        avatar = None
    import asyncio
    coin_icon = await _get_coin_icon()
    png = await asyncio.to_thread(generate_profile_card, target.name, rank["name"],
                                  int(p.get("coins", 0)), cur, need, avatar, "ELO", coin_icon)
    await interaction.followup.send(file=discord.File(io.BytesIO(png), filename="profile.png"))

# ─── /cardinfo ────────────────────────────────────────────────────────────────
def _card_value(ovr: int, stars: int = 0) -> int:
    """Card value from its OVR (table in config.py), +10% per star (display only)."""
    return round(ovr_base_value(ovr) * (1 + 0.10 * stars))

@tree.command(name="show", description="Show one of your cards (by Collection ID)")
@app_commands.describe(card_id="Collection ID of your card (see /collection)")
async def slash_show(interaction: discord.Interaction, card_id: str):
    uid = str(interaction.user.id)
    if uid not in load_data():
        await interaction.response.send_message("Use `/start` first!", ephemeral=True)
        return
    p, _ = get_player_copies(uid)
    hit = _resolve_copy(p, card_id)
    if not hit:
        await interaction.response.send_message(f"❌ You don't own a card with ID `{card_id}`. Check `/collection`.", ephemeral=True)
        return
    sid, cid = hit
    card  = CARDS[cid]
    stars = get_copy_level(p, sid) - 1
    ovr   = get_copy_ovr(p, sid, cid)
    value = _card_value(ovr, stars)
    glyph = "✦" * stars + "✧" * (MAX_STARS - stars)
    embed = discord.Embed(
        title=card["name"],
        description=(f"`Card Value:` {COIN} `{value}`\n"
                     f"Min: `{round(value * 0.936)}`\n"
                     f"Max: `{round(value * 1.064)}`\n"
                     f"{glyph}\n"
                     f"`OVR: {ovr}`"),
        color=C_BLUE)
    set_card_image(embed, card)
    embed.set_footer(text=f"Collection ID: {sid} | Catalog ID: {cid}")
    await interaction.response.send_message(embed=embed)

@tree.command(name="cardinfo", description="View details of any card by ID")
@app_commands.describe(card_id="Card ID (from /collection)")
async def slash_cardinfo(interaction: discord.Interaction, card_id: int):
    if card_id not in CARDS:
        await interaction.response.send_message(f"❌ Card ID `{card_id}` not found.", ephemeral=True)
        return
    c = CARDS[card_id]
    embed = card_embed(c, cid=card_id)
    if not has_card_image(c):
        embed.add_field(name="🖼️ Image", value="*No image has been set for this card yet.*", inline=False)
    await interaction.response.send_message(embed=embed)


# ─── /start ───────────────────────────────────────────────────────────────
# ── Official Server / Invite Bot link buttons ──────────────────────────────────
SERVER_INVITE_URL = "https://discord.gg/p84BGbXpXD"
BOT_INVITE_URL    = "https://discord.com/oauth2/authorize?client_id=1284595137053458452&permissions=2147796992&integration_type=0&scope=bot"

def add_link_buttons(view: discord.ui.View, row: int = None) -> discord.ui.View:
    """Add the 'Official Server' and 'Invite Bot' link buttons to any view."""
    view.add_item(discord.ui.Button(label="Official Server", emoji="💬",
                                    style=discord.ButtonStyle.link, url=SERVER_INVITE_URL, row=row))
    view.add_item(discord.ui.Button(label="Invite Bot", emoji="🤖",
                                    style=discord.ButtonStyle.link, url=BOT_INVITE_URL, row=row))
    return view

def link_view() -> discord.ui.View:
    return add_link_buttons(discord.ui.View(timeout=None))

@tree.command(name="start", description="Create your Blue Lock TCG profile")
async def slash_start(interaction: discord.Interaction):
    uid = str(interaction.user.id)
    data = load_data()
    if uid in data:
        embed = discord.Embed(title="⚽ Welcome Back!",
                              description="You already have a Blue Lock TCG profile.\n\nUse `/help` to view all commands.",
                              color=C_BLUE)
        embed.add_field(name="💰 Coins", value=f"**{data[uid]['coins']:,}** {COIN}", inline=True)
        embed.add_field(name=f"{CARDS_EMOJI} Cards", value=f"**{len(data[uid]['cards'])}**", inline=True)
        if START_IMAGE.startswith("http"):
            embed.set_image(url=START_IMAGE)
        await interaction.response.send_message(embed=embed, view=link_view(), ephemeral=True)
        return
    player={
        "coins": STARTING_COINS,"cards":[],"teams":{},
        "wins":0,"losses":0,"draws":0,
        "goals_scored":0,"goals_conceded":0,
        "last_daily":0,"last_daily_card":0,
        "last_weekly":0,"last_monthly":0,
        "pull_count":0,"last_pull_reset":0,
        "arena_rp":ARENA_START_ELO,"arena_wins":0,"arena_losses":0,"arena_draws":0,
        "frames":[],"card_levels":{},"novice_packs":5
    }
    data[uid]=player
    save_data(data)
    embed=discord.Embed(title="⚽ Welcome to Blue Lock TCG!",
                        description=(
                            f"**{interaction.user.display_name}**, your journey begins now!\n\n"
                            "Your goal is to assemble an unbeatable squad using characters inspired by "
                            "*Blue Lock*. While we strive to remain true to their unique traits and "
                            "abilities, we'll also make necessary adjustments to ensure a balanced and "
                            "competitive experience for everyone.\n\n"
                            "Get ready to engage in exciting matches, enhance your players, and showcase "
                            "your strategic skills! Let's see if you have what it takes to rise to the top!\n\n"
                            "We have granted you 5 **Novice Packs** to start your journey. Open them with "
                            "`/packs` and start building your team!\n\n"
                            "Happy building, and may your team be victorious! ⚽🏆"
                        ),
                        color=C_GREEN)
    embed.add_field(name="🎁 Starter Rewards",
                    value=f"**{STARTING_COINS:,}** {COIN}\n🎁 **5 Novice Packs**\n🥉 Bronze Arena Rank",
                    inline=False)
    embed.add_field(name="🚀 Next Steps",
                    value="`/packs`\n`/daily`\n`/claimdaily`\n`/help`",
                    inline=False)
    embed.add_field(
        name="⚠️ Note",
        value=(
            "This bot includes the ability to create custom cards for patrons, but to prevent confusion "
            "we turn off the ability to get custom cards for new users. If you are interested in seeing "
            "custom cards that may not be related to *Blue Lock* in your collection, ask a server admin."
        ),
        inline=False
    )
    if START_IMAGE.startswith("http"):
        embed.set_image(url=START_IMAGE)
    await interaction.response.send_message(embed=embed, view=link_view())


# ─── /help ────────────────────────────────────────────────────────────────────
_HELP_LINE = "─" * 30

def _help_pages() -> list:
    """Clean paged help. Every page is (title, [(section, [(command, what it does), ...]), ...])."""
    pages = [
        ("Getting Started", [
            ("First Steps", [
                ("/start",       f"Create your manager profile ({STARTING_COINS:,} coins)"),
                ("/daily",       "Claim free coins every 24 hours"),
                ("/claimdaily",  "Claim a free card every day"),
                ("/autoteam",    "Build your strongest team"),
                ("/arena",       "Play a ranked match"),
            ]),
        ], "### Key Terms\n"
           "**Coins** Currency for packs and the market\n"
           "**OVR** A card's overall rating\n"
           "**ELO** Your Arena rating, everyone starts at 100\n"
           "**Season** Ranks reset each season with rewards"),
        ("Card Commands", [
            ("Cards", [
                ("/collection",  "View a player's collection"),
                ("/show",        "Show one of your cards"),
                ("/cardinfo",    "View any card's details"),
                ("/catalog",     "Browse every card and its value"),
                ("/rankup",      "Star up a card with a duplicate"),
                ("/cardrank",    "Check a card's star level"),
                ("/multi-sell",  "Sell cards between two OVRs"),
            ]),
        ], ""),
        ("Team Commands", [
            ("Team Core", [
                ("/autoteam",    "Build your strongest team"),
                ("/teams",       "View your team on a pitch"),
                ("/teamview",    "Show a team as a list"),
                ("/createteam",  "Create a new team"),
                ("/deleteteam",  "Delete a team"),
                ("/renameteam",  "Rename your Arena team"),
            ]),
            ("Team Setup", [
                ("/setslot",     "Put a card in a slot (1 to 5)"),
                ("/teamadd",     "Add a card to a named slot"),
                ("/teamremove",  "Remove a card from a slot"),
                ("/formation",   "Change your formation"),
                ("/playstyle",   "Give a player a playstyle"),
                ("/teamstyle",   "See what each playstyle gives"),
                ("/arenateam",   "Choose your Arena team"),
            ]),
        ], ""),
        ("Arena Commands", [
            ("Arena", [
                ("/arena",         "Ranked match near your ELO"),
                ("/friendly",      "Friendly match, no ELO or coins"),
                ("/penalty",       "Penalty Rush shootout"),
                ("/penaltyboard",  "Penalty Rush leaderboard"),
                ("/arenaprofile",  "View an Arena rank and record"),
                ("/stats",         "View a manager profile"),
                ("/profile",       "View a profile card"),
                ("/leaderboard",   "Top players"),
                ("/seasonrewards", "Season end prizes"),
            ]),
            ("Free Rewards", [
                ("/cooldowns",   "Check all your cooldowns"),
                ("/claim",       "Claim a free card every hour"),
                ("/daily",       "Claim free coins every 24 hours"),
                ("/claimdaily",  "Claim a free card every day"),
                ("/claimweekly", "Claim a high OVR card every week"),
                ("/slots",       "Spin for coins, a card, or nothing"),
                ("/vote",        "Vote for the bot and get coins"),
                ("/redeem",      "Redeem a code"),
            ]),
        ], ""),
        ("Economy Commands", [
            ("Market", [
                ("/market",      "Browse the player market"),
                ("/list",        "List a card for sale"),
                ("/marketbuy",   "Buy a listed card"),
                ("/delist",      "Take your listing back"),
                ("/mylistings",  "Your active listings"),
            ]),
            ("Packs", [
                ("/packs",       "Open your packs"),
                ("/buypack",     "Buy card packs"),
                ("/packinfo",    "See pack odds"),
            ]),
            ("Trading", [
                ("/balance",     "Check your coins"),
                ("/trade",       "Send a trade offer"),
                ("/mytrades",    "View incoming offers"),
            ]),
        ], ""),
    ]
    out = []
    for i, (title, sections, note) in enumerate(pages, 1):
        parts = []
        for sec, cmds in sections:
            parts.append(f"### {sec}\n" + "\n".join(f"`{c}` {d}" for c, d in cmds))
        if note:
            parts.append(note)
        e = discord.Embed(title=title, description="\n\n".join(parts), color=C_BLUE)
        e.set_footer(text=f"Blue Lock TCG  ·  Page {i}/{len(pages)}")
        out.append(e)
    return out

class HelpView(discord.ui.View):
    def __init__(self, user_id: int, page: int = 0):
        super().__init__(timeout=180)
        self.user_id = user_id
        self.page    = page
        self.pages   = _help_pages()
        self.prev_b  = discord.ui.Button(label="◀ Prev", style=discord.ButtonStyle.secondary)
        self.next_b  = discord.ui.Button(label="Next ▶", style=discord.ButtonStyle.primary)
        self.prev_b.callback = self._prev
        self.next_b.callback = self._next
        self.add_item(self.prev_b)
        self.add_item(self.next_b)
        add_link_buttons(self, row=1)
        self._sync()

    def _sync(self):
        self.prev_b.disabled = self.page <= 0
        self.next_b.disabled = self.page >= len(self.pages) - 1

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Run `/help` yourself to flip pages.", ephemeral=True)
            return False
        return True

    async def _go(self, interaction: discord.Interaction, delta: int):
        self.page = max(0, min(len(self.pages) - 1, self.page + delta))
        self._sync()
        await interaction.response.edit_message(embed=self.pages[self.page], view=self)

    async def _prev(self, interaction: discord.Interaction):
        await self._go(interaction, -1)

    async def _next(self, interaction: discord.Interaction):
        await self._go(interaction, +1)

@tree.command(name="help", description="How to play and every Blue Lock Bot command")
async def slash_help(interaction: discord.Interaction):
    view = HelpView(interaction.user.id)
    try:
        await interaction.response.send_message(embed=view.pages[0], view=view, ephemeral=True)
    except Exception:
        await interaction.response.send_message(embed=view.pages[0], ephemeral=True)

# ══════════════════════════════════════════════════════════════════════════════
# COIN ECONOMY COMMANDS
# ══════════════════════════════════════════════════════════════════════════════

# ─── /balance ─────────────────────────────────────────────────────────────────
@tree.command(name="balance", description="Check your coin balance")
@app_commands.describe(member="Player to check (leave blank for yourself)")
async def slash_balance(interaction: discord.Interaction, member: MemberOrUser = None):
    target = member or interaction.user
    p = get_player(str(target.id))
    rank = get_rank_info(p.get("arena_rp", ARENA_START_ELO))
    embed = discord.Embed(title=f"{target.display_name}'s Balance", color=C_BLUE)
    embed.set_thumbnail(url=target.display_avatar.url)
    embed.add_field(name="Money", value=f"{COIN} `{p['coins']:,}`", inline=False)
    embed.add_field(name="ELO", value=f"{rank['emoji']} `{p.get('arena_rp', 0):,}`", inline=False)
    await interaction.response.send_message(embed=embed)

# ─── /daily ───────────────────────────────────────────────────────────────────
@tree.command(name="daily", description=f"Claim your daily {DAILY_COINS} coins (every 24 hours)")
async def slash_daily(interaction: discord.Interaction):
    import time
    uid = str(interaction.user.id)
    p = get_player(uid)

    now = time.time()
    last = p.get("last_daily", 0)
    diff = now - last
    cooldown = 86400  # 24 hours in seconds

    if diff < cooldown:
        remaining = cooldown - diff
        hours = int(remaining // 3600)
        mins  = int((remaining % 3600) // 60)
        embed_cd = discord.Embed(
            title="⏰  Daily Already Claimed",
            description=f"*Rest up, Striker. Your next reward is almost ready.*",
            color=C_ORANGE
        )
        embed_cd.add_field(name="🕐  Time Remaining", value=f"**{hours}h {mins}m**", inline=False)
        embed_cd.set_footer(text="Blue Lock TCG  ·  Come back soon!")
        await interaction.response.send_message(embed=embed_cd, ephemeral=True)
        return

    p["coins"] = p.get("coins", 0) + DAILY_COINS
    p["last_daily"] = now
    save_player(uid, p)

    embed = discord.Embed(
        title="🎁  Daily Reward Claimed!",
        description=(
            f"*Your hard work pays off, Striker.*\n"
            ""
        ),
        color=C_ORANGE
    )
    embed.add_field(name=f"{COIN}  Coins Received",  value=f"```+{DAILY_COINS:,}```",     inline=True)
    embed.add_field(name="💰  New Balance",      value=f"```{p['coins']:,}```",        inline=True)
    embed.add_field(
        name="⏰  Next Reward",
        value="Available in **24 hours**",
        inline=False
    )
    embed.set_footer(text="Blue Lock TCG  ·  Stay hungry, keep climbing! ⚽")
    await interaction.response.send_message(embed=embed)

# ─── /shop ────────────────────────────────────────────────────────────────────
# ══════════════════════════════════════════════════════════════════════════════
# MARKET SYSTEM
# ══════════════════════════════════════════════════════════════════════════════
# Rules:
#   • Fixed prices per OVR — set in config.py (OVR_VALUES)
#   • Max MARKET_MAX active listings per player
#   • Listings never expire — stay up until bought or delisted
#   • No listing fee
#   • Stored in market_listings.json

MARKET_FILE = "market_listings.json"
MARKET_MAX  = 5    # max active listings per player at once

def load_market() -> dict:
    if os.path.exists(MARKET_FILE):
        with open(MARKET_FILE, "r") as f:
            return json.load(f)
    return {}

def save_market(m: dict):
    _atomic_dump(MARKET_FILE, m)

def market_price(card: dict) -> int:
    """Fixed price decided by the card's OVR — from config OVR_VALUES."""
    return card_value(card)

# ─── /market ──────────────────────────────────────────────────────────────────
@tree.command(name="market", description="Browse all cards listed for sale on the player market")
@app_commands.describe(
    min_ovr = "Only show cards with at least this OVR (leave blank for all)",
    sort_by = "Sort order"
)
@app_commands.choices(
    sort_by=[
        app_commands.Choice(name="OVR: High → Low",   value="ovr_desc"),
        app_commands.Choice(name="Price: Low → High",  value="price_asc"),
        app_commands.Choice(name="Price: High → Low",  value="price_desc"),
        app_commands.Choice(name="Newest first",        value="newest"),
    ]
)
async def slash_market(interaction: discord.Interaction, min_ovr: int = 0, sort_by: str = "ovr_desc"):
    market   = load_market()
    listings = list(market.values())

    if min_ovr:
        listings = [l for l in listings if CARDS.get(l["card_id"], {}).get("ovr", 0) >= min_ovr]

    if sort_by == "price_asc":   listings.sort(key=lambda l: l["price"])
    elif sort_by == "price_desc": listings.sort(key=lambda l: -l["price"])
    elif sort_by == "newest":     listings.sort(key=lambda l: -l["listed_at"])
    else:                         listings.sort(key=lambda l: -CARDS.get(l["card_id"], {}).get("ovr", 0))

    uid = str(interaction.user.id)

    embed = discord.Embed(
        title="🏪  Player Market",
        description=(
            f"*Trade cards with other players at fixed OVR prices.*\n"
            f"**{len(listings)}** listing(s) active" +
            (f"  ·  Min OVR: `{min_ovr}`" if min_ovr else "") + "\n"
            f"` /marketbuy <id> `  to buy  ·  ` /list <card_id> `  to sell"
        ),
        color=C_ORANGE
    )

    if not listings:
        embed.add_field(
            name="📭 No listings yet",
            value="Use `/list <card_id>` to put a card up for sale at its fixed OVR price!",
            inline=False
        )
    else:
        lines = []
        for l in listings[:24]:
            c     = CARDS.get(l["card_id"], {})
            yours = " *(yours)*" if l["seller_id"] == uid else ""
            lines.append(
                f"`#{l['listing_id']}` **{c.get('name','?')}** `{c.get('position','?')}` OVR **{c.get('ovr',0)}** — **{l['price']:,}{COIN}**{yours}\n"
                f"  ┗ Seller: **{l['seller_name']}**"
            )
        chunks, cur = [], ""
        for line in lines:
            if len(cur) + len(line) + 1 > 950:
                chunks.append(cur.rstrip("\n"))
                cur = ""
            cur += line + "\n"
        if cur: chunks.append(cur.rstrip("\n"))
        for i, chunk in enumerate(chunks):
            embed.add_field(name="Listings" + (" (cont.)" if i else ""), value=chunk, inline=False)

    embed.set_footer(text=f"Fixed OVR prices  ·  Max {MARKET_MAX} listings per player  ·  Use /mylistings to manage yours")
    await interaction.response.send_message(embed=embed)

# ─── /list ────────────────────────────────────────────────────────────────────
@tree.command(name="list", description="Put one of your cards on the market at its fixed OVR price")
@app_commands.describe(card_id="Card ID to sell (from /collection)")
async def slash_list(interaction: discord.Interaction, card_id: int):
    uid = str(interaction.user.id)
    p   = get_player(uid)

    if card_id not in p["cards"]:
        await interaction.response.send_message(f"❌ You don't own card ID `{card_id}`!", ephemeral=True)
        return
    if card_id not in CARDS:
        await interaction.response.send_message(f"❌ Card `{card_id}` doesn't exist!", ephemeral=True)
        return

    market      = load_market()
    my_listings = [l for l in market.values() if l["seller_id"] == uid]

    if len(my_listings) >= MARKET_MAX:
        await interaction.response.send_message(
            f"❌ You already have **{MARKET_MAX}** active listings — your maximum!\n"
            f"Use `/delist <listing_id>` to remove one first.",
            ephemeral=True
        )
        return

    already = [l for l in market.values() if l["seller_id"] == uid and l["card_id"] == card_id]
    if already:
        await interaction.response.send_message(f"❌ Card `{card_id}` is already listed!", ephemeral=True)
        return

    card  = CARDS[card_id]
    price = market_price(card)

    import time as t
    listing_id = f"{uid[:4]}{card_id}{int(t.time()) % 100000}"
    now        = t.time()

    market[listing_id] = {
        "listing_id":  listing_id,
        "seller_id":   uid,
        "seller_name": interaction.user.display_name,
        "card_id":     card_id,
        "price":       price,
        "listed_at":   now,
    }

    # Hold card in escrow
    p["cards"].remove(card_id)
    save_player(uid, p)
    save_market(market)

    slots_left  = MARKET_MAX - len(my_listings) - 1

    embed = discord.Embed(
        title="📋  Card Listed!",
        description=(
            f"***{card['name']}** is now on the market.*\n"
            ""
        ),
        color=C_GREEN
    )
    set_card_image(embed, card)
    embed.add_field(name="💰 Fixed Price",    value=f"**{price:,}{COIN}**",     inline=True)
    embed.add_field(name="🔖 Listing ID",     value=f"`{listing_id}`",           inline=True)
    embed.add_field(name="📋 Slots Remaining",value=f"**{slots_left}/{MARKET_MAX}**", inline=True)
    embed.add_field(name="💪 OVR",            value=f"**{card['ovr']}**",       inline=True)
    embed.set_footer(text="Card held in escrow · Use /delist to cancel and get it back")
    await interaction.response.send_message(embed=embed)

# ─── /marketbuy ───────────────────────────────────────────────────────────────
@tree.command(name="marketbuy", description="Buy a card from the player market")
@app_commands.describe(listing_id="Listing ID from /market")
async def slash_marketbuy(interaction: discord.Interaction, listing_id: str):
    uid    = str(interaction.user.id)
    p      = get_player(uid)
    market = load_market()

    if listing_id not in market:
        await interaction.response.send_message("❌ Listing not found — it may have been delisted!", ephemeral=True)
        return

    listing = market[listing_id]

    if listing["seller_id"] == uid:
        await interaction.response.send_message("❌ You can't buy your own listing!", ephemeral=True)
        return

    card_id = listing["card_id"]
    price   = listing["price"]

    if card_id not in CARDS:
        await interaction.response.send_message("❌ This card no longer exists in the game!", ephemeral=True)
        return

    if p["coins"] < price:
        await interaction.response.send_message(
            f"❌ Not enough coins! This card costs **{price:,}{COIN}** but you only have **{p['coins']:,}{COIN}**.",
            ephemeral=True
        )
        return

    # Complete purchase — full price goes to seller, no fee
    p["coins"] -= price
    p["cards"].append(card_id)
    save_player(uid, p)

    s_uid = listing["seller_id"]
    sp    = get_player(s_uid)
    sp["coins"] = sp.get("coins", 0) + price
    save_player(s_uid, sp)

    del market[listing_id]
    save_market(market)

    card = CARDS[card_id]
    icon = ""

    embed = discord.Embed(
        title="✅  Purchase Complete!",
        description=(
            f"*{icon} **{card['name']}** is now yours, Striker!*\n"
            ""
        ),
        color=C_GREEN
    )
    set_card_image(embed, card)
    embed.add_field(name="💸 You Paid",      value=f"**{price:,}{COIN}**",       inline=True)
    embed.add_field(name="💰 Your Balance",  value=f"**{p['coins']:,}{COIN}**", inline=True)
    embed.add_field(name="💪 Card OVR",      value=f"**{card['ovr']}**",         inline=True)
    embed.set_footer(text="Card added to your collection · Use /collection to view it")

    # DM the seller
    try:
        seller_user = await interaction.client.fetch_user(int(s_uid))
        dm = discord.Embed(
            title="💰  YOUR CARD SOLD!",
            description=(
                f"{icon} **{card['name']}** was bought by **{interaction.user.display_name}**!\n"
                f"**+{price:,}{COIN}** added to your balance."
            ),
            color=C_GREEN
        )
        await seller_user.send(embed=dm)
    except Exception:
        pass

    await interaction.response.send_message(embed=embed)

# ─── /delist ──────────────────────────────────────────────────────────────────
@tree.command(name="delist", description="Remove your listing from the market and get your card back")
@app_commands.describe(listing_id="Listing ID to cancel (from /mylistings)")
async def slash_delist(interaction: discord.Interaction, listing_id: str):
    uid    = str(interaction.user.id)
    market = load_market()

    if listing_id not in market:
        await interaction.response.send_message("❌ Listing not found!", ephemeral=True)
        return

    listing = market[listing_id]
    if listing["seller_id"] != uid:
        await interaction.response.send_message("❌ That's not your listing!", ephemeral=True)
        return

    card_id = listing["card_id"]
    del market[listing_id]
    save_market(market)

    p = get_player(uid)
    p["cards"].append(card_id)
    save_player(uid, p)

    card = CARDS.get(card_id, {})
    icon = ""
    embed = discord.Embed(
        title="↩️  Listing Cancelled",
        description=f"{icon} **{card.get('name', f'Card {card_id}')}** returned to your collection.",
        color=C_ORANGE
    )
    embed.add_field(name="🔖 Listing ID",  value=f"`{listing_id}`",    inline=True)
    embed.add_field(name="💰 Was Priced",  value=f"{listing['price']:,}{COIN}", inline=True)
    embed.set_footer(text="Use /list again to re-list it anytime")
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ─── /mylistings ──────────────────────────────────────────────────────────────
@tree.command(name="mylistings", description="View and manage your active market listings")
async def slash_mylistings(interaction: discord.Interaction):
    uid    = str(interaction.user.id)
    market = load_market()
    mine   = [l for l in market.values() if l["seller_id"] == uid]

    embed = discord.Embed(
        title="📋  MY MARKET LISTINGS",
        description=(
            f"**{len(mine)}/{MARKET_MAX}** listing slots used\n"
            f"Use `/delist <listing_id>` to cancel a listing"
        ),
        color=C_BLUE
    )

    if not mine:
        price_lines = "\n".join(
            f"**OVR {o}** → `{ovr_base_value(o):,}` {COIN}" for o in (65, 75, 85, 90, 95, 99)
        )
        embed.add_field(
            name="📭  No Active Listings",
            value=(
                f"*You haven't listed any cards yet.*\n"
                f"Use ` /list <card_id> ` to sell a card.\n\n"
                f"**Fixed Prices:**\n{price_lines}"
            ),
            inline=False
        )
    else:
        for l in mine:
            c    = CARDS.get(l["card_id"], {})
            embed.add_field(
                name=f"{c.get('name','?')}" ,
                value=(
                    f"`{c.get('position','?')}` OVR **{c.get('ovr',0)}** · **{l['price']:,}{COIN}**\n"
                    f"ID: `{l['listing_id']}` · `/delist {l['listing_id']}` to cancel"
                ),
                inline=False
            )

    embed.set_footer(text=f"Max {MARKET_MAX} listings · Listings stay active until bought or delisted")
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ══════════════════════════════════════════════════════════════════════════════
# TRADE SYSTEM  —  confirmation flow with 5-min expiry
# ══════════════════════════════════════════════════════════════════════════════

import asyncio
import time as _time

# Active trade sessions: offer_id -> {offer data + expiry timestamp + message}
_TRADE_SESSIONS: dict = {}
TRADE_EXPIRY = 300  # 5 minutes in seconds

def _trade_confirmation_embed(sender_name, receiver_mention, give_card, give_cid, want_card, want_cid, tax, offer_id, expires_at,
                              give_sid="", want_sid=""):
    """Build the Trade Confirmation embed matching the screenshot style."""
    import time as t
    secs_left = max(0, int(expires_at - t.time()))
    mins = secs_left // 60
    secs = secs_left % 60

    give_tag = f"`{give_sid}` · ID {give_cid}" if give_sid else f"ID {give_cid}"
    want_tag = f"`{want_sid}` · ID {want_cid}" if want_sid else f"ID {want_cid}"
    embed = discord.Embed(
        title="Trade Confirmation",
        description=(
            f"**@{sender_name}** offers **{give_card['name']}** ({give_tag})\n"
            f"For **@{receiver_mention}**'s **{want_card['name']}** ({want_tag})\n"
            f"Trade Balance: **@{sender_name}** will pay **{tax:,}{COIN}** tax\n"
            ""
        ),
        color=C_BLUE
    )

    # Show the card giving image as main image
    give_url = give_card.get("image", "")
    want_url = want_card.get("image", "")
    if give_url and give_url.startswith("http"):
        embed.set_image(url=give_url)
    if want_url and want_url.startswith("http"):
        embed.set_thumbnail(url=want_url)

    embed.set_footer(text=f"⏰ Expires in {mins}m {secs:02}s  ·  ✅ to accept  ·  ❌ to cancel")
    return embed

# ─── Trade swap animation (GIF) ───────────────────────────────────────────────
def _trade_bg(W, H):
    """Dark stadium backdrop with floodlights, drawn once per GIF."""
    from PIL import ImageFilter
    bg = Image.new("RGBA", (W, H))
    d = ImageDraw.Draw(bg)
    for y in range(H):
        t = y / (H - 1)
        d.line((0, y, W, y), fill=(int(8 + 14 * t), int(14 + 26 * t), int(34 + 52 * t), 255))
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    g = ImageDraw.Draw(glow)
    for cx in (W * 0.12, W * 0.88):                  # two floodlight banks, 3x3 lamps
        for r in range(3):
            for c in range(3):
                x, y = cx + (c - 1) * 22, H * 0.28 + r * 20
                g.ellipse((x - 8, y - 8, x + 8, y + 8), fill=(190, 215, 255, 235))
    halo = glow.filter(ImageFilter.GaussianBlur(9))
    bg.alpha_composite(halo)
    bg.alpha_composite(glow)
    vig = Image.new("L", (W, H), 0)
    ImageDraw.Draw(vig).ellipse((-W * 0.25, -H * 0.3, W * 1.25, H * 1.3), fill=255)
    vig = vig.filter(ImageFilter.GaussianBlur(60))
    dark = Image.new("RGBA", (W, H), (0, 0, 0, 120))
    dark.putalpha(Image.eval(vig, lambda v: 120 - int(v * 120 / 255)))
    bg.alpha_composite(dark)
    return bg

def _trade_sprite(card, art, w, h):
    """One card as a rounded sprite. Uses the card art; falls back to a text card."""
    r = max(8, w // 11)
    body = Image.new("RGBA", (w, h), (22, 26, 40, 255))
    if art is not None:
        body = _cover(art, w, h).convert("RGBA")
    else:
        d = ImageDraw.Draw(body)
        nf, nm = _fit_font(d, card["name"], max(14, w // 9), w - 16)
        d.text((w / 2, h * 0.45), nm, font=nf, fill=(255, 255, 255), anchor="mm")
        d.text((w / 2, h * 0.58), f"OVR {card['ovr']}  ·  {card['position']}",
               font=_arena_font(max(12, w // 12), bold=False), fill=(200, 208, 228), anchor="mm")
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius=r, fill=255)
    sp = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sp.paste(body, (0, 0), mask)
    ImageDraw.Draw(sp).rounded_rectangle((0, 0, w - 1, h - 1), radius=r, outline=(255, 255, 255, 150), width=2)
    return sp

def _render_trade_gif(left_name, right_name, a_card, a_art, b_card, b_art) -> bytes:
    """Left player's card (a) and right player's card (b) swap places under their names."""
    import math, unicodedata as _ud
    from PIL import ImageFilter
    W, H = 560, 380
    cw, ch = 150, 214
    xl, xr, cy, amp = W * 0.27, W * 0.73, H * 0.585, 34
    bg = _trade_bg(W, H)
    d = ImageDraw.Draw(bg)
    for name, cx in ((left_name, xl), (right_name, xr)):
        txt = "#" + _ud.normalize("NFKC", name)
        f, t = _fit_font(d, txt, 25, 250)
        d.text((cx, 40), t, font=f, fill=(255, 255, 255), anchor="mm")
    spa, spb = _trade_sprite(a_card, a_art, cw, ch), _trade_sprite(b_card, b_art, cw, ch)
    shadow = Image.new("RGBA", (cw + 40, ch + 40), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle((20, 26, cw + 20, ch + 26), radius=16, fill=(0, 0, 0, 130))
    shadow = shadow.filter(ImageFilter.GaussianBlur(9))

    def put(frame, sp, cx, cy, sc):
        w2, h2 = int(cw * sc), int(ch * sc)
        sh = shadow.resize((int(shadow.width * sc), int(shadow.height * sc)), Image.BILINEAR)
        frame.alpha_composite(sh, (int(cx - sh.width / 2), int(cy - sh.height / 2)))
        s2 = sp.resize((w2, h2), Image.LANCZOS)
        frame.alpha_composite(s2, (int(cx - w2 / 2), int(cy - h2 / 2)))

    steps = 22
    frames, durs = [], []
    for i in range(steps + 1):
        t = i / steps
        e = t * t * (3 - 2 * t)
        k = math.sin(math.pi * e)
        fr = bg.copy()
        put(fr, spb, xr + (xl - xr) * e, cy + amp * k, 1 - 0.10 * k)   # right card slides under
        put(fr, spa, xl + (xr - xl) * e, cy - amp * k, 1 + 0.10 * k)   # left card arcs over the top
        frames.append(fr.convert("RGB"))
        durs.append(700 if i == 0 else (4000 if i == steps else 45))
    # one shared palette keeps the gradient background from flickering between frames
    sample = Image.new("RGB", (W, H * 3))
    for j, idx in enumerate((0, steps // 2, steps)):
        sample.paste(frames[idx], (0, H * j))
    pal = sample.quantize(colors=200, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    qf = [f.quantize(palette=pal, dither=Image.Dither.NONE) for f in frames]
    out = io.BytesIO()
    qf[0].save(out, format="GIF", save_all=True, append_images=qf[1:], duration=durs, loop=0, disposal=1)
    return out.getvalue()

async def _trade_gif_file(left_name, left_cid, right_name, right_cid):
    """discord.File with the swap animation, or None if anything goes wrong."""
    import asyncio
    try:
        a, b = CARDS[left_cid], CARDS[right_cid]
        art_a, art_b = await asyncio.gather(_fetch_image(a.get("image", "")), _fetch_image(b.get("image", "")))
        loop = asyncio.get_running_loop()
        gif = await loop.run_in_executor(None, _render_trade_gif, left_name, right_name, a, art_a, b, art_b)
        return discord.File(io.BytesIO(gif), filename="trade.gif")
    except Exception as e:
        print(f"[trade] gif failed: {type(e).__name__}: {e}")
        return None

# ── ✅ Accept button on trade offers ───────────────────────────────────────────
class TradeOfferView(discord.ui.View):
    """✅ Accept = only the offered player.  ❌ Cancel = the sender or the offered player."""
    def __init__(self, sender_id: int, receiver_id: int, offer_id: str):
        super().__init__(timeout=TRADE_EXPIRY)
        self.sender_id, self.receiver_id, self.offer_id = sender_id, receiver_id, offer_id
        acc = discord.ui.Button(label="Accept", emoji="✅", style=discord.ButtonStyle.success)
        can = discord.ui.Button(label="Cancel", emoji="❌", style=discord.ButtonStyle.danger)
        acc.callback, can.callback = self._accept, self._cancel
        self.add_item(acc); self.add_item(can)

    async def _accept(self, interaction: discord.Interaction):
        if interaction.user.id != self.receiver_id:
            await interaction.response.send_message("❌ Only the player being offered this trade can accept it.", ephemeral=True)
            return
        await _do_accept_trade(interaction, self.offer_id)
        self.stop()
        try:
            await interaction.message.edit(view=None)          # the offer is used up either way
        except Exception:
            pass

    async def _cancel(self, interaction: discord.Interaction):
        if interaction.user.id not in (self.sender_id, self.receiver_id):
            await interaction.response.send_message("❌ This trade isn't yours.", ephemeral=True)
            return
        r_uid    = str(self.receiver_id)
        receiver = get_player(r_uid)
        offers   = receiver.get("trade_offers", {})
        self.stop()
        if self.offer_id not in offers:                        # already accepted / expired
            await interaction.response.send_message("This trade is no longer active.", ephemeral=True)
            try:
                await interaction.message.edit(view=None)
            except Exception:
                pass
            return
        del offers[self.offer_id]
        save_player(r_uid, receiver)
        embed = discord.Embed(title="🗑️  TRADE CANCELLED",
                              description=f"**{interaction.user.display_name}** cancelled this trade.",
                              color=C_RED)
        await interaction.response.edit_message(content=None, embed=embed, view=None, attachments=[])

# ── Card pickers for /trade:  "Name · #CollectionID · OVR" from each player's own collection ──
def _collection_choices(uid: str, current: str):
    if uid not in load_data():
        return []
    p, _ = get_player_copies(uid)
    cur, rows = (current or "").lower().strip().lstrip("#"), []
    for sid, cid in (p.get("copies") or {}).items():
        c = CARDS.get(cid)
        if not c:
            continue
        ovr   = get_copy_ovr(p, sid, cid)
        label = f"{c['name']} · #{sid} · OVR {ovr}"
        if cur and cur not in label.lower():
            continue
        rows.append((-ovr, _serial_num(sid), label, sid))
    rows.sort()
    return [app_commands.Choice(name=label[:100], value=str(sid)) for _, _, label, sid in rows[:25]]

async def _trade_your_card_autocomplete(interaction: discord.Interaction, current: str):
    return _collection_choices(str(interaction.user.id), current)

async def _trade_their_card_autocomplete(interaction: discord.Interaction, current: str):
    opp = getattr(interaction.namespace, "opponent", None)      # pick the player first
    oid = getattr(opp, "id", None)
    return _collection_choices(str(oid), current) if oid else []

# ─── /trade ───────────────────────────────────────────────────────────────────
@tree.command(name="trade", description="Send a trade offer — expires in 5 minutes")
@app_commands.describe(
    opponent="Player to trade with",
    your_card="Your card to offer — pick from your collection",
    their_card="Their card you want — pick the player first, then choose from their collection"
)
async def slash_trade(interaction: discord.Interaction, opponent: MemberOrUser, your_card: str, their_card: str):
    if opponent == interaction.user:
        await interaction.response.send_message("❌ Can't trade with yourself!", ephemeral=True)
        return
    if opponent.bot:
        await interaction.response.send_message("❌ Can't trade with a bot!", ephemeral=True)
        return

    s_uid = str(interaction.user.id)
    r_uid = str(opponent.id)
    sender,   _ = get_player_copies(s_uid)
    receiver, _ = get_player_copies(r_uid)

    mine  = _resolve_copy(sender,   your_card)
    theirs = _resolve_copy(receiver, their_card)
    if not mine:
        await interaction.response.send_message(f"❌ You don't own `{your_card}`! Check `/collection` for your Collection IDs.", ephemeral=True)
        return
    if not theirs:
        await interaction.response.send_message(f"❌ {opponent.display_name} doesn't own `{their_card}`!", ephemeral=True)
        return
    your_sid,  your_card_id  = mine
    their_sid, their_card_id = theirs

    give_card = CARDS[your_card_id]
    want_card = CARDS[their_card_id]
    tax = int(card_value(give_card) * TRADE_TAX_PCT)

    if sender["coins"] < tax:
        await interaction.response.send_message(
            f"❌ Need **{tax}{COIN}** for the trade tax but you only have **{sender['coins']}{COIN}**!",
            ephemeral=True
        )
        return

    offer_id   = str(uuid.uuid4())[:8].upper()
    expires_at = _time.time() + TRADE_EXPIRY

    # Store offer in receiver's data
    offer = {
        "from_uid":   s_uid,
        "from_name":  interaction.user.display_name,
        "your_card":  your_card_id,
        "their_card": their_card_id,
        "your_serial":  your_sid,
        "their_serial": their_sid,
        "tax":        tax,
        "offer_id":   offer_id,
        "expires_at": expires_at,
    }
    if "trade_offers" not in receiver:
        receiver["trade_offers"] = {}
    receiver["trade_offers"][offer_id] = offer
    save_player(r_uid, receiver)

    embed = _trade_confirmation_embed(
        interaction.user.display_name,
        opponent.display_name,
        give_card, your_card_id,
        want_card, their_card_id,
        tax, offer_id, expires_at,
        your_sid, their_sid
    )

    await interaction.response.defer()
    gif = await _trade_gif_file(interaction.user.display_name, your_card_id,
                                opponent.display_name, their_card_id)
    kw = {}
    if gif is not None:
        embed.set_image(url="attachment://trade.gif")
        embed.set_thumbnail(url=None)
        kw["file"] = gif
    offer_msg = await interaction.followup.send(
        content=f"{opponent.mention} — you have a trade offer! Press ✅ below to accept.",
        embed=embed, view=TradeOfferView(interaction.user.id, opponent.id, offer_id), wait=True, **kw
    )

    # Auto-expire after 5 minutes
    await asyncio.sleep(TRADE_EXPIRY)
    try:
        await offer_msg.edit(view=None)                     # remove the ✅ button
    except Exception:
        pass

    # Check if offer still exists (wasn't accepted/cancelled)
    fresh_receiver = get_player(r_uid)
    if offer_id in fresh_receiver.get("trade_offers", {}):
        del fresh_receiver["trade_offers"][offer_id]
        save_player(r_uid, fresh_receiver)

        expired_embed = discord.Embed(
            title="Session Expired ⌛",
            description=(
                f"This trade session has expired.\n"
                f"Please run the command again to continue.\n\n"
                f"**Expired due to inactivity.**"
            ),
            color=C_RED
        )
        expired_embed.set_footer(text=f"Trade ID: {offer_id}  ·  Blue Lock Card Game")
        try:
            await interaction.followup.send(embed=expired_embed)
        except Exception:
            pass

slash_trade.autocomplete("your_card")(_trade_your_card_autocomplete)
slash_trade.autocomplete("their_card")(_trade_their_card_autocomplete)

# ─── /mytrades ────────────────────────────────────────────────────────────────
@tree.command(name="mytrades", description="View your incoming trade offers")
async def slash_mytrades(interaction: discord.Interaction):
    uid = str(interaction.user.id)
    p   = get_player(uid)

    # Purge expired offers first
    now    = _time.time()
    offers = p.get("trade_offers", {})
    active = {oid: o for oid, o in offers.items() if now < o.get("expires_at", now + 1)}
    if len(active) != len(offers):
        p["trade_offers"] = active
        save_player(uid, p)
        offers = active

    if not offers:
        await interaction.response.send_message("📭 No active trade offers.", ephemeral=True)
        return

    embed = discord.Embed(
        title="📬  Incoming Trade Offers",
        description=f"{len(offers)} active offer(s)",
        color=C_BLUE
    )
    for oid, offer in offers.items():
        gc = CARDS.get(offer["your_card"],  {})
        wc = CARDS.get(offer["their_card"], {})
        secs_left = max(0, int(offer.get("expires_at", now) - now))
        mins = secs_left // 60
        secs = secs_left % 60
        embed.add_field(
            name=f"🔖 `{oid}` from **{offer['from_name']}**",
            value=(
                f"They give: {('`' + offer['your_serial'] + '` ') if offer.get('your_serial') else ''}**{gc.get('name','?')}** OVR {gc.get('ovr','?')}\n"
                f"You give:  {('`' + offer['their_serial'] + '` ') if offer.get('their_serial') else ''}**{wc.get('name','?')}** OVR {wc.get('ovr','?')}\n"
                f"Tax: **{offer['tax']}{COIN}** on them  ·  ⏰ {mins}m {secs:02}s left\n"
                f"Press ✅ Accept on the offer message"
            ),
            inline=False
        )
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ─── Accept logic (used by the ✅ button) ─────────────────────────────────────
async def _do_accept_trade(interaction: discord.Interaction, offer_id: str):
    """Runs when the offered player presses ✅ Accept."""
    offer_id  = offer_id.upper().strip()
    r_uid     = str(interaction.user.id)
    receiver  = get_player(r_uid)
    offers    = receiver.get("trade_offers", {})

    if offer_id not in offers:
        await interaction.response.send_message(f"❌ Trade `{offer_id}` not found!", ephemeral=True)
        return

    offer = offers[offer_id]

    # Check expiry
    if _time.time() > offer.get("expires_at", 0):
        del receiver["trade_offers"][offer_id]
        save_player(r_uid, receiver)
        expired_embed = discord.Embed(
            title="Session Expired ⌛",
            description="This session has expired. Please run the command again to continue.\n\n**Expired due to inactivity.**",
            color=C_RED
        )
        await interaction.response.send_message(embed=expired_embed)
        return

    s_uid    = offer["from_uid"]
    sender   = get_player(s_uid)
    give_cid = offer["your_card"]
    want_cid = offer["their_card"]
    tax      = offer["tax"]
    give_sid = offer.get("your_serial")
    want_sid = offer.get("their_serial")
    _sync_copies(sender); _sync_copies(receiver)
    if give_sid and sender["copies"].get(give_sid) != give_cid:
        del receiver["trade_offers"][offer_id]
        save_player(r_uid, receiver)
        await interaction.response.send_message(f"❌ The sender no longer owns `{give_sid}`. Trade cancelled.", ephemeral=True)
        return
    if want_sid and receiver["copies"].get(want_sid) != want_cid:
        del receiver["trade_offers"][offer_id]
        save_player(r_uid, receiver)
        await interaction.response.send_message(f"❌ You no longer own `{want_sid}`. Trade cancelled.", ephemeral=True)
        return

    # Validate ownership
    if give_cid not in sender["cards"]:
        del receiver["trade_offers"][offer_id]
        save_player(r_uid, receiver)
        await interaction.response.send_message("❌ The sender no longer owns that card. Trade cancelled.", ephemeral=True)
        return
    if want_cid not in receiver["cards"]:
        del receiver["trade_offers"][offer_id]
        save_player(r_uid, receiver)
        await interaction.response.send_message("❌ You no longer own that card. Trade cancelled.", ephemeral=True)
        return
    if sender["coins"] < tax:
        del receiver["trade_offers"][offer_id]
        save_player(r_uid, receiver)
        await interaction.response.send_message(f"❌ Sender can't afford the {tax}{COIN} tax. Trade cancelled.", ephemeral=True)
        return

    await interaction.response.defer()

    # Execute trade
    sender["cards"].remove(give_cid)
    sender["cards"].append(want_cid)
    sender["coins"] -= tax

    receiver["cards"].remove(want_cid)
    receiver["cards"].append(give_cid)
    del receiver["trade_offers"][offer_id]
    if give_sid and want_sid:                      # the exact copies (and their serials) change hands
        sender["copies"].pop(give_sid, None);   receiver["copies"][give_sid] = give_cid
        receiver["copies"].pop(want_sid, None); sender["copies"][want_sid]   = want_cid
        _lg = (sender.get("copy_levels") or {}).pop(give_sid, None)
        _lw = (receiver.get("copy_levels") or {}).pop(want_sid, None)
        if _lg: receiver.setdefault("copy_levels", {})[give_sid] = _lg
        if _lw: sender.setdefault("copy_levels", {})[want_sid] = _lw

    save_player(s_uid, sender)
    save_player(r_uid, receiver)

    gc = CARDS[give_cid]
    wc = CARDS[want_cid]

    embed = discord.Embed(
        title="✅  TRADE COMPLETE",
        description=f"Trade `{offer_id}` executed successfully!",
        color=C_GREEN
    )
    gc_url = gc.get("image", "")
    wc_url = wc.get("image", "")
    if gc_url and gc_url.startswith("http"):
        embed.set_image(url=gc_url)
    if wc_url and wc_url.startswith("http"):
        embed.set_thumbnail(url=wc_url)

    embed.add_field(
        name=f"📦 {offer['from_name']} received",
        value=f"{('`' + want_sid + '` ') if want_sid else ''}**{wc['name']}**  `{wc['position']}`  OVR **{wc['ovr']}**",
        inline=True
    )
    embed.add_field(
        name=f"📦 {interaction.user.display_name} received",
        value=f"{('`' + give_sid + '` ') if give_sid else ''}**{gc['name']}**  `{gc['position']}`  OVR **{gc['ovr']}**",
        inline=True
    )
    embed.add_field(name="🏦 Tax Paid", value=f"**{tax:,}{COIN}** by {offer['from_name']}", inline=False)
    embed.set_footer(text="Blue Lock Card Game  ·  Trade complete!")
    gif = await _trade_gif_file(offer["from_name"], give_cid, interaction.user.display_name, want_cid)
    kw = {}
    if gif is not None:
        embed.set_image(url="attachment://trade.gif")
        embed.set_thumbnail(url=None)
        kw["file"] = gif
    await interaction.followup.send(
        content=f"<@{s_uid}> — your trade was accepted!",
        embed=embed, **kw
    )

# ══════════════════════════════════════════════════════════════════════════════
# REDEEM CODE SYSTEM
# ══════════════════════════════════════════════════════════════════════════════

def _parse_duration(text: str):
    """'30m' / '2h' / '1d' (or plain minutes like '45') -> seconds, or None if invalid."""
    import re
    m = re.fullmatch(r"\s*(\d+)\s*([mhd]?)\s*", (text or "").lower())
    if not m:
        return None
    n, unit = int(m.group(1)), (m.group(2) or "m")
    return n * {"m": 60, "h": 3600, "d": 86400}[unit]

# ─── /createcode (Owner only) ─────────────────────────────────────────────────
@tree.command(name="createcode", description="[Owner only] Create a redeem code every player can use once")
@app_commands.describe(
    code="The code word (e.g. BLUELOCK2024)",
    coins="Coins to give (0 for none)",
    pack="Pack to give: novice, expert, legend (blank = none)",
    duration="Optional time limit, e.g. 30m, 2h, 1d (leave blank for no expiry)",
)
async def slash_createcode(
    interaction: discord.Interaction,
    code: str,
    coins: int = 0,
    pack: str = "",
    duration: str = "",
):
    if interaction.user.id not in OWNER_IDS:
        await interaction.response.send_message("❌ Only the bot owner can create codes!", ephemeral=True)
        return

    # Validate at least one reward
    pack = pack.lower().strip()
    if coins <= 0 and pack == "":
        await interaction.response.send_message(
            "❌ A code needs at least one reward — set coins > 0 and/or a pack (novice … egoist).",
            ephemeral=True
        )
        return

    if pack and pack not in PACKS:
        await interaction.response.send_message(
            "❌ Invalid pack `" + pack + "`. Choose from: " + ", ".join(f"`{k}`" for k in PACKS) + ".",
            ephemeral=True
        )
        return

    import time as _time
    expires_at = None
    if duration.strip():
        secs = _parse_duration(duration)
        if not secs:
            await interaction.response.send_message(
                "❌ Invalid duration. Use e.g. `30m`, `2h` or `1d` (or leave it blank for no expiry).",
                ephemeral=True)
            return
        expires_at = int(_time.time()) + secs

    code = code.upper().strip()
    codes = load_codes()

    if code in codes:
        await interaction.response.send_message(
            f"❌ Code `{code}` already exists! Delete it first with `/deletecode`.", ephemeral=True
        )
        return

    codes[code] = {
        "coins":      max(0, coins),
        "pack":       pack,          # "" means no pack reward
        "used":       False,
        "used_by":    [],            # list of user ids who already redeemed it
        "global":     True,          # every player can redeem it once
        "expires_at": expires_at,    # unix time, None = never expires
        "created_by": str(interaction.user.id),
    }
    save_codes(codes)

    # Build reward summary
    rewards = []
    if coins > 0:  rewards.append(f"**{coins:,}{COIN}**")
    if pack:       rewards.append(f"**{PACKS[pack]['emoji']} {PACKS[pack]['name']}**")
    reward_str = "  +  ".join(rewards)

    embed = discord.Embed(
        title="✅  CODE CREATED",
        description="",
        color=C_GREEN
    )
    embed.add_field(name="🔑 Code",     value=f"`{code}`",    inline=True)
    embed.add_field(name="🎁 Reward",   value=reward_str,     inline=True)
    embed.add_field(name="🔁 Uses",     value="Once per player", inline=True)
    embed.add_field(name="⏳ Expires",  value=(f"<t:{expires_at}:R>" if expires_at else "Never"), inline=True)
    embed.set_footer(text="Share this with your players!")
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ─── /deletecode (Owner only) ─────────────────────────────────────────────────
@tree.command(name="deletecode", description="[Owner only] Delete an existing redeem code")
@app_commands.describe(code="The code to delete")
async def slash_deletecode(interaction: discord.Interaction, code: str):
    if interaction.user.id not in OWNER_IDS:
        await interaction.response.send_message("❌ Only the bot owner can delete codes!", ephemeral=True)
        return

    code = code.upper().strip()
    codes = load_codes()

    if code not in codes:
        await interaction.response.send_message(f"❌ Code `{code}` doesn't exist!", ephemeral=True)
        return

    del codes[code]
    save_codes(codes)
    await interaction.response.send_message(f"🗑️ Code `{code}` deleted.", ephemeral=True)

# ─── /listcodes (Owner only) ──────────────────────────────────────────────────
@tree.command(name="listcodes", description="[Owner only] View all redeem codes")
async def slash_listcodes(interaction: discord.Interaction):
    if interaction.user.id not in OWNER_IDS:
        await interaction.response.send_message("❌ Only the bot owner can view codes!", ephemeral=True)
        return

    codes = load_codes()

    if not codes:
        await interaction.response.send_message("📭 No active codes.", ephemeral=True)
        return

    embed = discord.Embed(
        title="🔑  ALL REDEEM CODES",
        description=f"{len(codes)} code(s) total",
        color=C_GOLD
    )
    for code, data in codes.items():
        if data.get("global"):
            import time as _time
            n = len(data.get("used_by") or [])
            status = f"🌍 Redeemed by **{n}** player{'s' if n != 1 else ''}"
            exp = data.get("expires_at")
            if exp:
                status += f"\n⌛ Expired" if exp <= _time.time() else f"\n⏳ Expires <t:{exp}:R>"
        else:
            status = f"✅ Used by <@{data['used_by']}>" if data["used"] else "🟢 Available"
        rewards = []
        if data.get("coins", 0) > 0:
            rewards.append(f"{data['coins']:,}{COIN}")
        if data.get("pack"):
            pk = PACKS.get(data["pack"], {})
            rewards.append(f"{pk.get('emoji','🎴')} {pk.get('name', data['pack'])}")
        reward_str = "  +  ".join(rewards) if rewards else "None"
        embed.add_field(
            name=f"`{code}`",
            value=f"🎁 {reward_str}\n{status}",
            inline=False
        )
    embed.set_footer(text="Use /deletecode to remove a code")
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ─── /redeem (Players) ────────────────────────────────────────────────────────
@tree.command(name="redeem", description="Redeem a code for coins and/or a free pack")
@app_commands.describe(code="The redeem code to use")
async def slash_redeem(interaction: discord.Interaction, code: str):
    uid = str(interaction.user.id)

    if uid not in load_data():
        await interaction.response.send_message("Use `/start` first!", ephemeral=True)
        return

    p   = get_player(uid)

    code  = code.upper().strip()
    codes = load_codes()

    if code not in codes:
        await interaction.response.send_message(
            f"❌ Code `{code}` is invalid or doesn't exist!", ephemeral=True
        )
        return

    entry = codes[code]
    import time as _time
    if entry.get("expires_at") and entry["expires_at"] <= _time.time():
        await interaction.response.send_message(
            f"⌛ Code `{code}` has expired!", ephemeral=True)
        return
    if entry.get("global"):
        if uid in (entry.get("used_by") or []):
            await interaction.response.send_message(
                f"❌ You've already redeemed `{code}`!", ephemeral=True
            )
            return
    elif entry["used"]:          # old single-use codes
        await interaction.response.send_message(
            f"❌ Code `{code}` has already been redeemed!", ephemeral=True
        )
        return

    # ── Collect rewards ──────────────────────────────────────────────────────
    coin_reward = codes[code].get("coins", 0)
    pack_key    = codes[code].get("pack", "")
    pack_key    = {"elite": "expert", "legendary": "legend", "event": "legend"}.get(pack_key, pack_key)
    pack_key    = REMOVED_PACK_MAP.get(pack_key, pack_key)   # old saved codes
    pack_pulled = []

    # Record the redemption first
    if entry.get("global"):
        entry["used_by"] = (entry.get("used_by") or []) + [uid]
    else:
        entry["used"]    = True
        entry["used_by"] = uid
    save_codes(codes)

    # Apply coin reward
    if coin_reward > 0:
        p["coins"] = p.get("coins", 0) + coin_reward

    # Apply pack reward — open the pack silently and add cards
    if pack_key and pack_key in PACKS:
        pack_pulled = open_pack(pack_key)
        p["cards"].extend(pack_pulled)

    save_player(uid, p)

    # ── Build embed ───────────────────────────────────────────────────────────
    pack_data = PACKS.get(pack_key, {}) if pack_key else {}

    embed = discord.Embed(
        title="🎉 Code Redeemed Successfully!",
        description="You have successfully redeemed the code!",
        color=C_GREEN,
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="🔑 Code", value=f"`{code}`", inline=False)

    rewards = []
    if coin_reward > 0:
        rewards.append(f"{COIN} **{coin_reward:,}** Coins")
    if pack_pulled:
        rewards.append(f"{pack_data.get('emoji', '🎴')} **1** {pack_data.get('name', 'Pack')}")
        pack_pulled.sort(key=lambda cid: -CARDS[cid]["ovr"])
        for cid in pack_pulled:
            c = CARDS[cid]
            rewards.append(f"{CARDS_EMOJI} {c['name']} - {c['ovr']} OVR ({c['position']})")
    embed.add_field(name="🎁 Rewards Received", value="\n".join(rewards)[:1024] or "—", inline=False)

    balance = [f"{COIN} Coins: **{p['coins']:,}**"]
    embed.add_field(name="📊 Your Current Balance", value="\n".join(balance), inline=False)

    if pack_pulled:
        best_url = next((CARDS[cid].get("image", "") for cid in pack_pulled if CARDS[cid].get("image", "")), "")
        if best_url:
            embed.set_image(url=best_url)

    embed.set_footer(text="Use /collection to see your cards")
    await interaction.response.send_message(embed=embed)

# ══════════════════════════════════════════════════════════════════════════════
# CARD REWARD SYSTEM  —  daily / weekly
# ══════════════════════════════════════════════════════════════════════════════

# Freebie drop odds by OVR range (percent). Each table adds up to 100.
FREEBIE_ODDS = {
    "claim":  [((60, 65), 7.79), ((66, 70), 25.0), ((71, 75), 30.0), ((76, 80), 25.0), ((81, 84), 10.0),
               ((85, 88), 1.60), ((89, 92), 0.50), ((93, 97), 0.10), ((98, 99), 0.01)],
    "daily":  [((71, 75), 19.0), ((76, 80), 35.0), ((81, 84), 30.0), ((85, 88), 10.0), ((89, 92), 5.0),
               ((93, 97), 0.95), ((98, 99), 0.05)],
    "weekly": [((85, 88), 45.0), ((89, 92), 45.0), ((93, 97), 9.5), ((98, 99), 0.5)],
}

def pull_card_by_ovr(kind: str) -> int:
    """Freebie drop (claim / daily / weekly) from FREEBIE_ODDS."""
    return _pull_from_tiers(FREEBIE_ODDS[kind])

def _pull_from_tiers(tiers: list) -> int:
    """Roll an OVR range from [((lo, hi), percent), ...], then a random card in it.
    If no card exists in that range, the card closest to the range is used."""
    (lo, hi) = random.choices([t[0] for t in tiers], weights=[t[1] for t in tiers], k=1)[0]
    pool = [cid for cid, c in CARDS.items() if lo <= c["ovr"] <= hi]
    if not pool:
        def dist(cid):
            o = CARDS[cid]["ovr"]
            return 0 if lo <= o <= hi else min(abs(o - lo), abs(o - hi))
        best = min(dist(cid) for cid in CARDS)
        pool = [cid for cid in CARDS if dist(cid) == best]
    return random.choice(pool)

def _freebie_period(kind: str, now: float):
    """(start, end) of the current fixed reset window, in UTC: daily = midnight, weekly = Monday 00:00."""
    import datetime
    d    = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    day0 = d.replace(hour=0, minute=0, second=0, microsecond=0)
    if kind == "weekly":
        day0 -= datetime.timedelta(days=d.weekday())
    start = day0.timestamp()
    return start, start + (604800 if kind == "weekly" else 86400)

def claim_card_embed(card, cid, title, coins_bonus=0, player_coins=0):
    """Shared styled embed for all card reward claims."""
    embed = card_embed(card, cid=cid, title_prefix=f"{title} — ")
    if coins_bonus:
        embed.add_field(
            name=f"{COIN} Bonus Coins",
            value=f"**+{coins_bonus:,}{COIN}**  ·  Balance: **{player_coins:,}{COIN}**",
            inline=False
        )
    return embed

# ── "New Player Recruited" claim card (used by /claim /claimdaily /claimweekly) ──
def _newest_copy_sid(p: dict, cid: int):
    """Serial of the copy you just received (new serials are always the highest)."""
    mine = [sid for sid, c in (p.get("copies") or {}).items() if c == cid]
    return max(mine, key=_serial_num) if mine else None

class ClaimCardView(discord.ui.LayoutView):
    """Components-V2 reward card: header, quick-sell/buy values, card art, Sell + Promote buttons."""
    def __init__(self, user, cid: int, sid, kind: str, footer: str = "",
                 bonus_coins: int = 0, balance: int = 0):
        super().__init__(timeout=300)
        self.user, self.cid, self.sid = user, cid, sid
        self.kind, self.footer = kind, footer
        self.bonus_coins, self.balance = bonus_coins, balance
        card = CARDS[cid]
        self.value = card_value(card)
        self.quick = int(market_price(card) * MULTISELL_RATE)
        self.state = None          # None | "sold" | "promoted" | "expired"
        self.note  = ""
        self.message = None
        self._build()

    def _build(self):
        self.clear_items()
        card = CARDS[self.cid]
        kids = [
            discord.ui.TextDisplay(
                f"## 🎊 New Player Recruited!\n"
                f"{self.user.mention} claimed their **{self.kind}** and secured a new reinforcement!"),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                f"### {card['name']} (OVR {card['ovr']})\n"
                f"> Quick sell: {COIN} **{self.quick:,}**\n"
                f"> Buy value: {COIN} **{self.value:,}**"),
        ]
        if self.bonus_coins:
            kids.append(discord.ui.TextDisplay(
                f"{COIN} Bonus coins: **+{self.bonus_coins:,}**  ·  Balance: **{self.balance:,}**"))
        art_url, _ = card_art(card, self.cid)
        if art_url:
            try:
                gallery = discord.ui.MediaGallery()
                gallery.add_item(media=art_url)
                kids.append(gallery)
            except Exception:
                pass

        if self.state == "sold":
            kids.append(discord.ui.TextDisplay(self.note))
        elif self.state == "promoted":
            kids.append(discord.ui.TextDisplay(self.note))
        else:
            kids.append(discord.ui.TextDisplay(
                "Promote this card to your collection, or sell it for coins. See options below."))
            if self.state is None:
                b_sell = discord.ui.Button(label=f"Sell ({self.quick:,})", emoji=COIN,
                                           style=discord.ButtonStyle.danger)
                b_prom = discord.ui.Button(label="Promote", emoji="⏫",
                                           style=discord.ButtonStyle.secondary)
                b_sell.callback = self._sell
                b_prom.callback = self._promote
                kids.append(discord.ui.ActionRow(b_sell, b_prom))
        if self.footer:
            kids.append(discord.ui.TextDisplay(f"-# {self.footer}"))
        self.add_item(discord.ui.Container(*kids, accent_colour=C_GREEN))

    def files(self):
        _, f = card_art(CARDS[self.cid], self.cid)
        return [f] if f else []

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            await interaction.response.send_message("❌ This isn't your reward.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.state is not None or self.message is None:
            return
        self.state = "expired"
        self._build()
        try:
            await self.message.edit(view=self)
        except Exception:
            pass

    async def _sell(self, interaction: discord.Interaction):
        uid = str(interaction.user.id)
        p, _ = get_player_copies(uid)                      # fresh state, no awaits until saved
        sid = self.sid
        if self.state or sid is None or (p.get("copies") or {}).get(sid) != self.cid:
            await interaction.response.send_message("❌ You no longer own this copy.", ephemeral=True)
            return
        if sid in _team_best_copies(p):
            await interaction.response.send_message(
                "❌ This copy is in one of your teams — remove it from the team first.", ephemeral=True)
            return
        if get_copy_level(p, sid) > 1:
            await interaction.response.send_message("❌ This copy has stars — it can't be quick-sold.", ephemeral=True)
            return
        p["copies"].pop(sid, None)
        (p.get("copy_levels") or {}).pop(sid, None)
        if self.cid in p["cards"]:
            p["cards"].remove(self.cid)
        p["coins"] = p.get("coins", 0) + self.quick
        save_player(uid, p)
        self.state = "sold"
        self.note = f"💸 Sold for {COIN} **{self.quick:,}**  ·  New balance: {COIN} **{p['coins']:,}**"
        self.stop()
        self._build()
        await interaction.response.edit_message(view=self)

    async def _promote(self, interaction: discord.Interaction):
        uid = str(interaction.user.id)
        p, _ = get_player_copies(uid)                      # fresh state, no awaits until saved
        card = CARDS[self.cid]
        if self.state:
            await interaction.response.send_message("❌ Already used.", ephemeral=True)
            return
        if self.sid is None or (p.get("copies") or {}).get(self.sid) != self.cid:
            await interaction.response.send_message("❌ This copy is no longer available.", ephemeral=True)
            return
        # The copy is already saved in your inventory (so nothing is lost if the bot restarts);
        # Promote simply confirms it as part of your collection and closes the choice.
        self.state = "promoted"
        self.note = f"✅ **{card['name']}** was promoted to your collection. (Collection ID `{self.sid}`)"
        self.stop()
        self._build()
        await interaction.response.edit_message(view=self)

async def send_claim_card(interaction, view: "ClaimCardView"):
    """Send the claim card for both slash commands and `b ...` prefix commands."""
    no_ping = discord.AllowedMentions.none()
    sent = await interaction.response.send_message(view=view, files=view.files(), allowed_mentions=no_ping)
    if hasattr(interaction, "original_response"):         # real slash command
        view.message = await interaction.original_response()
    else:                                                  # prefix command returns the reply Message
        view.message = sent

# ─── /claim (every hour) ──────────────────────────────────────────────────────
@tree.command(name="claim", description="Claim a free card every hour")
async def slash_claim(interaction: discord.Interaction):
    import time
    uid = str(interaction.user.id)
    if uid not in load_data():
        await interaction.response.send_message("Use `/start` first!", ephemeral=True)
        return
    p   = get_player(uid)
    now = time.time()
    last, cooldown = p.get("last_claim", 0), 3600
    if now - last < cooldown:
        remaining = cooldown - (now - last)
        await interaction.response.send_message(
            f"⏰ **Claim not ready!** Come back in **{int(remaining // 60)}m {int(remaining % 60)}s**.",
            ephemeral=True)
        return
    cid  = pull_card_by_ovr("claim")
    card = CARDS[cid]
    p["cards"].append(cid)
    p["last_claim"] = now
    save_player(uid, p)
    view = ClaimCardView(interaction.user, cid, _newest_copy_sid(p, cid), "hourly claim",
                         footer=f"Card ID: {cid}  ·  Claim again in 1 hour  ·  Blue Lock TCG")
    await send_claim_card(interaction, view)

# ─── /claimdaily ───────────────────────────────────────────────────────────────
@tree.command(name="claimdaily", description="Claim a free card every day")
async def slash_dailycard(interaction: discord.Interaction):
    import time
    uid = str(interaction.user.id)

    if uid not in load_data():
        await interaction.response.send_message("Use `/start` first!", ephemeral=True)
        return

    p   = get_player(uid)

    now = time.time()
    start, end = _freebie_period("daily", now)     # resets at 00:00 UTC for everyone

    if p.get("last_dailycard", 0) >= start:
        remaining = end - now
        h, m = int(remaining // 3600), int((remaining % 3600) // 60)
        await interaction.response.send_message(
            f"⏰ **Daily card already claimed!** Come back in **{h}h {m}m**.",
            ephemeral=True
        )
        return

    cid  = pull_card_by_ovr("daily")
    card = CARDS[cid]
    p["cards"].append(cid)
    p["last_dailycard"] = now
    save_player(uid, p)

    view = ClaimCardView(interaction.user, cid, _newest_copy_sid(p, cid), "daily card",
                         footer=f"Card ID: {cid}  ·  Resets daily at 00:00 UTC  ·  Blue Lock TCG")
    await send_claim_card(interaction, view)

# ─── /claimweekly ─────────────────────────────────────────────────────────────
@tree.command(name="claimweekly", description="Claim a free high-OVR card every week")
async def slash_weeklyclaim(interaction: discord.Interaction):
    import time
    uid = str(interaction.user.id)

    if uid not in load_data():
        await interaction.response.send_message("Use `/start` first!", ephemeral=True)
        return

    p   = get_player(uid)

    now = time.time()
    start, end = _freebie_period("weekly", now)    # resets Monday 00:00 UTC for everyone

    if p.get("last_weekly", 0) >= start:
        remaining = end - now
        days = int(remaining // 86400)
        h    = int((remaining % 86400) // 3600)
        m    = int((remaining % 3600) // 60)
        await interaction.response.send_message(
            f"⏰ **Weekly reward already claimed!** Come back in **{days}d {h}h {m}m**.",
            ephemeral=True
        )
        return

    # Weekly gives SR+ guaranteed + 300 bonus coins
    BONUS_COINS = 300
    cid  = pull_card_by_ovr("weekly")
    card = CARDS[cid]
    p["cards"].append(cid)
    p["coins"]       = p.get("coins", 0) + BONUS_COINS
    p["last_weekly"] = now
    save_player(uid, p)

    view = ClaimCardView(interaction.user, cid, _newest_copy_sid(p, cid), "weekly reward",
                         footer=f"Card ID: {cid}  ·  Resets every Monday 00:00 UTC  ·  Blue Lock TCG",
                         bonus_coins=BONUS_COINS, balance=p["coins"])
    await send_claim_card(interaction, view)

# ══════════════════════════════════════════════════════════════════════════════
# CARD LEVEL SYSTEM
# ══════════════════════════════════════════════════════════════════════════════

# ─── /rankup  (Card Upgrade embed + green "Upgrade Card" button) ──────────────
UPGRADE_COLOR = 0x5865F2          # blurple side bar, like the screenshot

def _upgrade_stars(n: int) -> str:
    """Plain star icons only (no empty stars). 0 stars shows nothing."""
    return "⭐" * max(0, n)

def _upgrade_embed(card, shown_id, old_stars, new_stars, footer=None):
    embed = discord.Embed(
        title="Card Upgrade",
        description=f"{_upgrade_stars(old_stars)} → {_upgrade_stars(new_stars)}\n"
                    f"**{card['name']}** (ID: {shown_id})",
        color=UPGRADE_COLOR)
    set_card_image(embed, card)
    if footer:
        embed.set_footer(text=footer)
    return embed

def _apply_rankup(p, card_id, gain):
    """Sacrifice `gain` duplicates and add `gain` stars. Returns (old_stars, new_stars)."""
    _sync_copies(p)
    copies = p["copies"]
    mine = sorted((sid for sid, c in copies.items() if c == card_id),
                  key=lambda s: (-get_copy_level(p, s), _serial_num(s)))
    target = mine[0]                                   # your highest-star copy gets the new stars
    old_stars = get_copy_level(p, target) - 1
    # sacrifice the weakest duplicates first (lowest stars, newest first)
    sac = sorted(mine[1:], key=lambda s: (get_copy_level(p, s), -_serial_num(s)))[:gain]
    for sid in sac:
        copies.pop(sid, None)
        (p.get("copy_levels") or {}).pop(sid, None)
        p["cards"].remove(card_id)
    new_stars = old_stars + len(sac)
    p.setdefault("copy_levels", {})[target] = new_stars + 1    # level = stars + 1
    return old_stars, new_stars

class UpgradeCardView(discord.ui.View):
    """Green 🔼 Upgrade Card button: spends 1 duplicate and adds 1 star each press."""
    def __init__(self, user_id: int, card_id: int, shown_id: int):
        super().__init__(timeout=180)
        self.user_id, self.card_id, self.shown_id = user_id, card_id, shown_id
        btn = discord.ui.Button(label="Upgrade Card", emoji="🔼", style=discord.ButtonStyle.success)
        btn.callback = self._upgrade
        self.add_item(btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your card upgrade.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True

    async def _upgrade(self, interaction: discord.Interaction):
        uid  = str(interaction.user.id)
        p    = get_player(uid)
        card = CARDS[self.card_id]
        stars = card_stars(p, self.card_id)
        owned = p["cards"].count(self.card_id)
        if stars >= MAX_STARS:
            await interaction.response.edit_message(view=None)
            return
        if owned < 2:
            await interaction.response.send_message(
                f"❌ You need **1 duplicate** of **{card['name']}** to upgrade it.", ephemeral=True)
            return
        old_stars, new_stars = _apply_rankup(p, self.card_id, 1)
        save_player(uid, p)
        spare = p["cards"].count(self.card_id) - 1
        more  = new_stars < MAX_STARS and spare >= 1
        footer = "✅ Upgraded!" + ("" if new_stars < MAX_STARS else "  ·  MAX RANK")
        embed = _upgrade_embed(card, self.shown_id, old_stars, new_stars, footer)
        await interaction.response.edit_message(embed=embed, view=self if more else None)

@tree.command(name="rankup", description="Upgrade a card one star by sacrificing 1 duplicate (max 5 stars)")
@app_commands.describe(card_id="Collection ID of the card to upgrade (from /collection) — or its catalog ID")
async def slash_rankup(interaction: discord.Interaction, card_id: int):
    uid = str(interaction.user.id)
    p, _ = get_player_copies(uid)
    shown_id = card_id                              # show the ID the player typed
    _hit = _resolve_copy(p, str(card_id))          # /collection shows Collection IDs, not catalog IDs
    if _hit:
        card_id = _hit[1]

    if card_id not in CARDS:
        await interaction.response.send_message(f"❌ Card ID `{card_id}` doesn't exist!", ephemeral=True)
        return

    card  = CARDS[card_id]
    owned = p["cards"].count(card_id)
    if owned == 0:
        await interaction.response.send_message(f"❌ You don't own card ID `{card_id}`!", ephemeral=True)
        return

    stars = card_stars(p, card_id)
    if stars >= MAX_STARS:
        await interaction.response.send_message(
            f"⛔ **{card['name']}** is already at max rank {star_bar(MAX_STARS)}!", ephemeral=True)
        return
    if owned < 2:
        await interaction.response.send_message(
            f"❌ You need **1 duplicate** of **{card['name']}** to upgrade it "
            f"({star_bar(stars)} → {star_bar(stars + 1)}). You only own **1** copy.", ephemeral=True)
        return

    # Preview: current stars → next star, green button confirms the upgrade
    embed = _upgrade_embed(card, shown_id, stars, stars + 1)
    await interaction.response.send_message(embed=embed, view=UpgradeCardView(interaction.user.id, card_id, shown_id))

# ─── /cardrank ────────────────────────────────────────────────────────────────
@tree.command(name="cardrank", description="Check the star rank and boosted OVR of one of your cards")
@app_commands.describe(card_id="Collection ID of the card to inspect (from /collection) — or its catalog ID")
async def slash_cardrank(interaction: discord.Interaction, card_id: int):
    uid = str(interaction.user.id)
    p, _ = get_player_copies(uid)
    _hit = _resolve_copy(p, str(card_id))
    if _hit:
        card_id = _hit[1]

    if card_id not in CARDS:
        await interaction.response.send_message(f"❌ Card ID `{card_id}` doesn't exist!", ephemeral=True)
        return
    if card_id not in p["cards"]:
        await interaction.response.send_message(f"❌ You don't own card ID `{card_id}`!", ephemeral=True)
        return

    card        = CARDS[card_id]
    stars_now   = card_stars(p, card_id)
    boosted_ovr = get_card_ovr(p, card_id)
    owned       = p["cards"].count(card_id)

    embed = discord.Embed(
        title=f"📊  {card['name'].upper()} — CARD INFO",
        description=(f"{STAR_MAP[card['stars']]}  ·  " if card.get("stars") else "") + f"Value {COIN} **{card_value(card):,}**",
        color=C_BLUE)
    set_card_image(embed, card)
    embed.add_field(name="Star Rank", value=f"{star_bar(stars_now)}  **{stars_now}/{MAX_STARS}**", inline=False)
    embed.add_field(name="Base OVR",    value=f"**{card['ovr']}**", inline=True)
    embed.add_field(name="Boosted OVR", value=f"**{boosted_ovr}**  *(+{boosted_ovr - card['ovr']})*", inline=True)
    embed.add_field(name="Copies Owned", value=f"**{owned}**", inline=True)

    stats = _card_stats_text(card)
    if stats:
        embed.add_field(name="📊 Stats", value=stats, inline=False)

    if stars_now < MAX_STARS:
        can = "✅ Ready!" if owned >= 2 else "❌ Need 1 duplicate"
        embed.add_field(name=f"Next Rank ({stars_now}★ → {stars_now + 1}★)",
                        value=f"Costs **1** duplicate  ·  {can}", inline=False)
    else:
        embed.add_field(name="🏅 MAX RANK", value="This card is fully ranked up!", inline=False)

    if (card.get("ability") or "").strip() and card["ability"].strip().lower() != "none":
        embed.add_field(name="⚡ Ability", value=f"*{card['ability']}*", inline=False)
    embed.set_footer(text=f"Card ID: {card_id}  ·  Use /rankup to star up!")
    await interaction.response.send_message(embed=embed)

# ══════════════════════════════════════════════════════════════════════════════
# PACK SYSTEM
# ══════════════════════════════════════════════════════════════════════════════

# ── Buyable packs (shown in /buypack): name + emoji overrides, same odds/prices as before ──
_PACK_EMOJI = {"novice": "<:041:1475767766954020977>", "advance": "<:040:1475767711710580909>",
               "expert": "<:038:1475767633973608519>", "master": "<:042:1475767807299027046>",
               "legend": "<:039:1475767676201865379>"}
_PACK_NAME  = {"novice": "Beginner Pack", "advance": "Advanced Pack", "expert": "Expert Pack",
               "master": "Master Pack", "legend": "Legend Pack"}
BUY_PACK_KEYS = ["novice", "expert", "legend"]      # the only packs in the game
for _k in BUY_PACK_KEYS:
    PACKS[_k]["emoji"] = _PACK_EMOJI[_k]
    PACKS[_k]["name"]  = _PACK_NAME[_k]
    PACKS[_k]["cards"] = 1          # one card per pack

# Legend Pack odds (OVR range, percent) — adds up to 100
PACKS["legend"]["odds"] = [((85, 88), 60.0), ((89, 92), 30.0), ((93, 97), 8.0), ((98, 99), 2.0)]

# Removed packs: delete them, and fold any that players/codes still hold into the nearest kept pack
REMOVED_PACK_MAP = {"intermediate": "novice", "advance": "expert", "master": "legend", "egoist": "legend"}
for _k in [k for k in PACKS if k not in BUY_PACK_KEYS]:
    del PACKS[_k]

def _migrate_removed_packs(p: dict) -> None:
    inv = p.get("pack_inv") or {}
    for old, new in REMOVED_PACK_MAP.items():
        n = int(inv.pop(old, 0) or 0)
        if n > 0:
            inv[new] = inv.get(new, 0) + n

def open_pack(pack_key: str) -> list:
    """Pull PACK_CARDS cards, each rolled from the pack's OVR-range odds. Returns card IDs."""
    pack = PACKS[pack_key]
    pulled = [_pull_from_tiers(pack["odds"]) for _ in range(pack.get("cards", PACK_CARDS))]
    random.shuffle(pulled)
    return pulled

def _pack_odds_lines(pack: dict) -> str:
    return "\n".join(f"OVR {lo}–{hi}  ·  {pct:g}%" for (lo, hi), pct in pack["odds"])

def pack_result_embed(pack_key: str, pulled: list, player: discord.Member, coins_left: int) -> discord.Embed:
    """Build the full pack opening embed showing all 10 cards."""
    pack  = PACKS[pack_key]
    cards = [CARDS[cid] for cid in pulled]

    # Summary: best pull + total value
    best  = max(cards, key=lambda c: c["ovr"])
    total = sum(card_value(c) for c in cards)
    summary = f"Best pull: **{best['name']}** `OVR {best['ovr']}`  ·  Total value {COIN} **{total:,}**"

    embed = discord.Embed(
        title=f"{pack['emoji']}  {pack['name'].upper()} — OPENED!",
        description=f"{player.mention} opened a **{pack['name']}**!\n{summary}",
        color=pack["color"]
    )

    # Show the highest-OVR card's image
    best_cid = None
    for cid in sorted(pulled, key=lambda c: -CARDS[c]["ovr"]):
        if CARDS[cid].get("image", ""):
            best_cid = cid
            break
    if best_cid:
        embed.set_image(url=CARDS[best_cid]["image"])

    # List all 10 cards split into two columns of 5
    col1, col2 = [], []
    for i, (cid, card) in enumerate(zip(pulled, cards)):
        line = f"{CARDS_EMOJI} **{card['name']}** `OVR {card['ovr']}`"
        if i < 5:
            col1.append(line)
        else:
            col2.append(line)

    embed.add_field(name="Cards  (1–5)", value="\n".join(col1), inline=True)
    embed.add_field(name="Cards  (6–10)", value="\n".join(col2), inline=True)
    embed.add_field(name="\u200b", value="\u200b", inline=True)
    embed.add_field(
        name="💰 Balance After",
        value=f"**{coins_left:,}{COIN}**",
        inline=True
    )
    embed.add_field(
        name="⭐ Best Pull",
        value=(lambda b: f"**{b['name']}** — OVR **{b['ovr']}**")(max(cards, key=lambda c: c["ovr"])) if cards else "None",
        inline=True
    )
    embed.set_footer(text=f"10 cards added to your collection  ·  Blue Lock Card Game")
    return embed

# ─── /packs ───────────────────────────────────────────────────────────────────
@tree.command(name="packinfo", description="Browse the packs and their odds")
async def slash_packinfo(interaction: discord.Interaction):
    uid = str(interaction.user.id)
    p   = get_player(uid)

    embed = discord.Embed(
        title="🎴  Card Packs",
        description=f"*Each pack contains **1 card**. Odds are by OVR range.*\nBalance: **{p['coins']:,}** {COIN}",
        color=C_BLUE
    )
    for key in BUY_PACK_KEYS:
        pack = PACKS[key]
        free = p.get("novice_packs", 0) if key == "novice" else 0
        if free > 0:
            price_label, ok = f"**{free}** free", "✅"
        else:
            price_label, ok = f"**{pack['price']:,}**{COIN}", ("✅" if p["coins"] >= pack["price"] else "❌")
        embed.add_field(
            name=f"{pack['emoji']} {pack['name']}  —  {price_label}  {ok}",
            value=f"{_pack_odds_lines(pack)}",
            inline=False
        )
    embed.set_footer(text="Use /buypack to buy packs!")
    await interaction.response.send_message(embed=embed)


# ─── Pack preview (Legend pack) ───────────────────────────────────────────────
def pack_preview_embed(pack_key: str, p: dict) -> discord.Embed:
    pack = PACKS[pack_key]
    embed = discord.Embed(title=f"{pack['emoji']} {pack['name']}", color=pack.get("color", C_GOLD))
    embed.add_field(
        name="Pack Contents",
        value=f"{CARDS_EMOJI} `{pack['cards']}` cards per pack",
        inline=False)
    embed.add_field(name="Odds",     value=_pack_odds_lines(pack), inline=False)
    embed.add_field(name="Price",    value=f"{COIN} `{pack['price']:,}`", inline=False)
    embed.add_field(name="You have", value=f"{COIN} `{p['coins']:,}`", inline=False)
    if str(pack.get("thumbnail", "")).startswith("http"):
        embed.set_thumbnail(url=pack["thumbnail"])
    if str(pack.get("image", "")).startswith("http"):
        embed.set_image(url=pack["image"])
    return embed

class PackPreviewView(discord.ui.View):
    def __init__(self, owner_id: int, pack_key: str):
        super().__init__(timeout=60)
        self.owner_id = owner_id
        self.pack_key = pack_key
        self.message = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("❌ This isn't your pack menu!", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(view=None)
            except Exception:
                pass

    @discord.ui.button(label="Open Pack", style=discord.ButtonStyle.primary)
    async def open_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = str(interaction.user.id)
        p = get_player(uid)
        pack_data = PACKS[self.pack_key]
        price = pack_data["price"]
        if p["coins"] < price:
            await interaction.response.send_message(
                f"❌ Need **{price:,}{COIN}** for the **{pack_data['name']}** but you only have "
                f"**{p['coins']:,}{COIN}**!\nYou need **{price - p['coins']:,}{COIN}** more.",
                ephemeral=True)
            return
        await interaction.response.defer()
        pulled = open_pack(self.pack_key)
        p["coins"] -= price
        p["cards"].extend(pulled)
        save_player(uid, p)
        pulled.sort(key=lambda cid: -CARDS[cid]["ovr"])
        embed = pack_result_embed(self.pack_key, pulled, interaction.user, p["coins"])
        self.stop()
        await interaction.edit_original_response(embed=embed, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Pack opening cancelled.", embed=None, view=None)

# ─── /packs  (Open Your Packs: dropdown of the packs you own) ────────────────
def _pack_counts(p: dict) -> dict:
    """{pack key: how many you own}. Free starter packs count as Beginner packs."""
    _migrate_removed_packs(p)
    inv = p.get("pack_inv") or {}
    out = {k: int(inv.get(k, 0)) for k in BUY_PACK_KEYS}
    out["novice"] += int(p.get("novice_packs", 0))
    return {k: n for k, n in out.items() if n > 0}

def _take_pack(p: dict, key: str) -> bool:
    _migrate_removed_packs(p)
    inv = p.setdefault("pack_inv", {})
    if inv.get(key, 0) > 0:
        inv[key] -= 1
        if inv[key] <= 0:
            del inv[key]
        return True
    if key == "novice" and p.get("novice_packs", 0) > 0:
        p["novice_packs"] -= 1
        return True
    return False

def _open_menu_embed(user, p: dict) -> discord.Embed:
    counts = _pack_counts(p)
    e = discord.Embed(title="Open Your Packs", color=0x9B59B6, timestamp=discord.utils.utcnow())
    if counts:
        e.description = "Select a pack from the dropdown below to open a pack"
        e.add_field(name="Your Available Packs",
                    value="\n".join(f"{PACKS[k]['emoji']} **{PACKS[k]['name']}** x{n}" for k, n in counts.items()),
                    inline=False)
        e.set_footer(text="Once opened, a pack claim will be consumed.")
    else:
        e.description = "You have no packs to open. Buy some with `/buypack`!"
    return _buy_author(e, user)

def pack_opened_embed(pack_key: str, pulled: list, user) -> discord.Embed:
    """'Pack Opened!' card: the pulled card's image, plus a Pack ID."""
    pack = PACKS[pack_key]
    cards = [CARDS[c] for c in pulled]
    e = discord.Embed(title="Pack Opened!",
                      description=f"You opened {pack['emoji']} **{pack['name']}** and received {len(cards)} card(s).",
                      color=0x2ECC71)
    img = next((c["image"] for c in cards if has_card_image(c)), None)
    if img:
        e.set_image(url=img)
    else:
        e.description += "\n\n" + "\n".join(f"{CARDS_EMOJI} **{c['name']}** `OVR {c['ovr']}`" for c in cards)
    e.set_footer(text=f"Pack ID: {uuid.uuid4()}")
    return _buy_author(e, user)

def _open_pack_for(user, key: str):
    """Use up one `key` pack and open it -> (embed, packs of that kind left) or None if you have none."""
    uid = str(user.id)
    p = get_player(uid)
    if not _take_pack(p, key):
        return None
    pulled = open_pack(key)
    p["cards"].extend(pulled)
    save_player(uid, p)
    return pack_opened_embed(key, pulled, user), _pack_counts(p).get(key, 0), p

class _OpenAgainView(discord.ui.View):
    def __init__(self, owner_id: int, key: str, left: int):
        super().__init__(timeout=180)
        self.owner_id, self.key = owner_id, key
        btn = discord.ui.Button(label=f"Open Again ({left} left)", style=discord.ButtonStyle.primary,
                                emoji=discord.PartialEmoji.from_str(PACKS[key]["emoji"]))
        btn.callback = self._again
        self.add_item(btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("❌ This isn't your pack!", ephemeral=True)
            return False
        return True

    async def _again(self, interaction: discord.Interaction):
        res = _open_pack_for(interaction.user, self.key)
        if res is None:
            await interaction.response.edit_message(view=None)
            await interaction.followup.send("📭 You don't have any more of that pack.", ephemeral=True)
            return
        emb, left, _p = res
        await interaction.response.edit_message(embed=emb, view=_OpenAgainView(self.owner_id, self.key, left) if left else None)

class _OpenPackSelect(discord.ui.Select):
    def __init__(self, counts: dict):
        super().__init__(placeholder="Select a pack to open", min_values=1, max_values=1, options=[
            discord.SelectOption(label=f"{PACKS[k]['name']} x{n}", value=k,
                                 emoji=discord.PartialEmoji.from_str(PACKS[k]["emoji"]))
            for k, n in counts.items()])

    async def callback(self, interaction: discord.Interaction):
        key = self.values[0]
        res = _open_pack_for(interaction.user, key)
        if res is None:
            await interaction.response.send_message("❌ You don't have that pack anymore.", ephemeral=True)
            return
        emb, left, p = res
        counts = _pack_counts(p)
        await interaction.response.edit_message(embed=_open_menu_embed(interaction.user, p),
                                                view=_OpenPackView(interaction.user.id, counts) if counts else None)
        await interaction.followup.send(embed=emb, view=_OpenAgainView(interaction.user.id, key, left) if left else discord.utils.MISSING)

class _OpenPackView(discord.ui.View):
    def __init__(self, owner_id: int, counts: dict):
        super().__init__(timeout=180)
        self.owner_id = owner_id
        self.add_item(_OpenPackSelect(counts))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("❌ This isn't your pack menu!", ephemeral=True)
            return False
        return True

@tree.command(name="packs", description="Open the packs you own")
async def slash_packs(interaction: discord.Interaction):
    uid = str(interaction.user.id)
    if uid not in load_data():
        await interaction.response.send_message("Use `/start` first!", ephemeral=True)
        return
    p = get_player(uid)
    counts = _pack_counts(p)
    if not counts:
        await interaction.response.send_message(
            "📭 You don't own any packs. Buy some with `/buypack`!", ephemeral=True)
        return
    await interaction.response.send_message(embed=_open_menu_embed(interaction.user, p),
                                            view=_OpenPackView(interaction.user.id, counts))

# ─── /buypack  (dropdown → quantity form → purchase) ─────────────────────────
MAX_PACKS_PER_BUY = 10          # one result embed per pack, Discord allows 10 embeds per message

def _buy_author(embed: discord.Embed, user) -> discord.Embed:
    try:
        embed.set_author(name=user.name, icon_url=user.display_avatar.url)
    except Exception:
        embed.set_author(name=user.name)
    return embed

def _buy_menu_embed(user, p: dict) -> discord.Embed:
    lines = []
    for k in BUY_PACK_KEYS:
        pk = PACKS[k]
        lines.append(f"{pk['emoji']} **{pk['name']}** - Price: {pk['price']:,} {COIN}")
    e = discord.Embed(title="Buy a Pack",
                      description="Select a pack from the dropdown below to purchase. Then, specify the quantity.",
                      color=C_BLUE, timestamp=discord.utils.utcnow())
    e.add_field(name="Available Packs", value="\n".join(lines), inline=False)
    e.set_footer(text="Make sure you have enough coins for your purchase!")
    return _buy_author(e, user)

async def _buy_packs(interaction, user, pack_key: str, qty: int, ephemeral: bool):
    """Buy `qty` packs into the player's pack inventory (opened later with /packs). Must already be deferred."""
    uid = str(user.id)
    p = get_player(uid)
    pack = PACKS[pack_key]
    cost = qty * pack["price"]
    if p["coins"] < cost:
        await interaction.followup.send(
            f"❌ You need **{cost:,}{COIN}** for **{qty} x {pack['name']}** but you only have **{p['coins']:,}{COIN}**.\n"
            f"You need **{cost - p['coins']:,}{COIN}** more.", ephemeral=True)
        return
    p["coins"] -= cost
    inv = p.setdefault("pack_inv", {})
    inv[pack_key] = inv.get(pack_key, 0) + qty
    save_player(uid, p)

    e = discord.Embed(title="Pack Purchase Successful!",
                      description=f"You purchased **{qty} x** {pack['emoji']} **{pack['name']}** pack(s) for a total of {cost:,} {COIN}.",
                      color=0xF1C40F, timestamp=discord.utils.utcnow())
    e.add_field(name="Total Cost", value=f"{cost:,} coins", inline=False)
    e.add_field(name="Your Packs", value=f"{pack['emoji']} **{pack['name']}** x{inv[pack_key]}", inline=False)
    e.set_footer(text="Good luck collecting your cards! Open them with /packs")
    await interaction.followup.send(embed=_buy_author(e, user), ephemeral=ephemeral)

class _BuyQtyModal(discord.ui.Modal, title="Enter Pack Quantity"):
    quantity = discord.ui.TextInput(label="Quantity", placeholder="Enter how many packs you want to buy",
                                    required=True, max_length=3)

    def __init__(self, pack_key: str):
        super().__init__()
        self.pack_key = pack_key

    async def on_submit(self, interaction: discord.Interaction):
        raw = str(self.quantity.value).strip()
        if not raw.isdigit() or not (1 <= int(raw) <= MAX_PACKS_PER_BUY):
            await interaction.response.send_message(
                f"❌ Enter a whole number from 1 to {MAX_PACKS_PER_BUY}.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await _buy_packs(interaction, interaction.user, self.pack_key, int(raw), True)

class _BuyPackSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(placeholder="Choose a pack to buy", min_values=1, max_values=1, options=[
            discord.SelectOption(label=PACKS[k]["name"], value=k, description=f"{PACKS[k]['price']:,} coins",
                                 emoji=discord.PartialEmoji.from_str(PACKS[k]["emoji"]))
            for k in BUY_PACK_KEYS])

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(_BuyQtyModal(self.values[0]))

class _BuyPackView(discord.ui.View):
    def __init__(self, owner_id: int):
        super().__init__(timeout=180)
        self.owner_id = owner_id
        self.add_item(_BuyPackSelect())

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("❌ This isn't your pack menu!", ephemeral=True)
            return False
        return True

@tree.command(name="buypack", description="Buy card packs")
@app_commands.describe(pack="Skip the menu: pack to buy", quantity="Skip the menu: how many (1-10)")
@app_commands.choices(pack=[app_commands.Choice(name=f"{PACKS[k]['name']}  ({PACKS[k]['price']:,} coins)", value=k)
                            for k in BUY_PACK_KEYS])
async def slash_buypack(interaction: discord.Interaction, pack: str = "", quantity: int = 1):
    uid = str(interaction.user.id)
    if uid not in load_data():
        await interaction.response.send_message("Use `/start` first!", ephemeral=True)
        return
    real = hasattr(interaction, "original_response")       # real slash command (the `b buypack` prefix shim is not)
    pack = (pack or "").lower().strip()
    if not pack:                                            # the menu
        await interaction.response.send_message(embed=_buy_menu_embed(interaction.user, get_player(uid)),
                                                view=_BuyPackView(interaction.user.id), ephemeral=True)
        return
    if pack not in BUY_PACK_KEYS:
        await interaction.response.send_message(
            "❌ Invalid pack! Choose: " + ", ".join(f"`{k}`" for k in BUY_PACK_KEYS), ephemeral=True)
        return
    if not (1 <= quantity <= MAX_PACKS_PER_BUY):
        await interaction.response.send_message(f"❌ Quantity must be 1 to {MAX_PACKS_PER_BUY}.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=real)
    await _buy_packs(interaction, interaction.user, pack, quantity, real)

# ══════════════════════════════════════════════════════════════════════════════
# OWNER CARD EDITOR  —  /editcard
# ══════════════════════════════════════════════════════════════════════════════

@tree.command(name="editcard", description="[Owner only] Edit a card's image, OVR or stats")
@app_commands.describe(
    card_id  = "Card ID to edit",
    image    = "New image URL (leave blank to keep current)",
    ovr      = "New OVR value (leave blank to keep current)",
    pac      = "New PAC stat (leave blank to keep)",
    sho      = "New SHO stat (leave blank to keep)",
    pas      = "New PAS stat (leave blank to keep)",
    dri      = "New DRI stat (leave blank to keep)",
    defense  = "New DEF stat (leave blank to keep)",
    phy      = "New PHY stat (leave blank to keep)",
    positions = "All positions it can play, main first, e.g. ST,LW (replaces the old ones)",
)
async def slash_editcard(
    interaction: discord.Interaction,
    card_id : int,
    image   : str = "",
    ovr     : int = -1,
    pac     : int = -1,
    sho     : int = -1,
    pas     : int = -1,
    dri     : int = -1,
    defense : int = -1,
    phy     : int = -1,
    positions: str = "",
):
    if interaction.user.id not in OWNER_IDS:
        await interaction.response.send_message("❌ Only the bot owner can use this!", ephemeral=True)
        return

    if card_id not in CARDS:
        await interaction.response.send_message(f"❌ Card ID `{card_id}` doesn't exist!", ephemeral=True)
        return

    card = CARDS[card_id]
    changes = []

    # Apply each change if provided
    if image.strip():
        if not image.startswith("http"):
            await interaction.response.send_message("❌ Image must be a valid URL starting with `http`!", ephemeral=True)
            return
        old_img = card.get("image", "")
        card["image"] = image.strip()
        changes.append(f"🖼️ Image updated")

    if ovr != -1:
        if not OVR_MIN <= ovr <= OVR_MAX:
            await interaction.response.send_message(f"❌ OVR must be between {OVR_MIN} and {OVR_MAX}!", ephemeral=True)
            return
        card["ovr"] = ovr
        changes.append(f"💪 OVR → **{ovr}**")

    if positions.strip():
        plist, bad = parse_positions(positions)
        if not plist:
            await interaction.response.send_message(
                f"❌ `{bad or positions}` isn't valid. Use: {', '.join(VALID_POSITIONS)}", ephemeral=True)
            return
        card["position"] = plist[0]
        if len(plist) > 1:
            card["positions"] = plist
        else:
            card.pop("positions", None)
        changes.append(f"📍 Positions → **{'/'.join(plist)}** (main: {plist[0]})")

    stat_map = {"pac": pac, "sho": sho, "pas": pas, "dri": dri, "def": defense, "phy": phy}
    stat_labels = {"pac": "PAC", "sho": "SHO", "pas": "PAS", "dri": "DRI", "def": "DEF", "phy": "PHY"}
    for key, val in stat_map.items():
        if val != -1:
            if not 1 <= val <= 99:
                await interaction.response.send_message(f"❌ {key.upper()} must be between 1 and 99!", ephemeral=True)
                return
            card[key] = val
            changes.append(f"📊 {stat_labels[key]} → **{val}**")

    if not changes:
        await interaction.response.send_message("⚠️ No changes made — provide at least one value to update.", ephemeral=True)
        return

    # Save back to CARDS (in-memory update)
    CARDS[card_id] = card

    # Persist to disk so it survives bot restarts
    persist_card(card_id, card)

    # Build confirmation embed
    stars = STAR_MAP.get(card.get("stars")) if card.get("stars") else None
    embed = discord.Embed(
        title=f"✅  CARD UPDATED — {card['name'].upper()}",
        description=(f"{stars}  ·  " if stars else "") + f"Value {COIN} **{card_value(card):,}**",
        color=C_BLUE
    )
    set_card_image(embed, card)

    embed.add_field(
        name="📝 Changes Applied",
        value="\n".join(changes),
        inline=False
    )

    # Show current full stats after update
    stats = _card_stats_text(card)
    if stats:
        embed.add_field(name=f"📊 Current Stats  ·  OVR **{card['ovr']}**", value=stats, inline=False)
    embed.set_footer(text=f"Card ID: {card_id}  ·  Saved permanently ✅")
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ─── /renamecard (Owner only) ─────────────────────────────────────────────────
@tree.command(name="renamecard", description="[Owner only] Change a card's name")
@app_commands.describe(
    card_id="ID of the card to rename",
    new_name="New name for the card (1–100 characters)",
)
async def slash_renamecard(interaction: discord.Interaction, card_id: int, new_name: str):
    if interaction.user.id not in OWNER_IDS:
        await interaction.response.send_message("❌ Only the bot owner can use this!", ephemeral=True)
        return

    if card_id not in CARDS:
        await interaction.response.send_message(f"❌ Card ID `{card_id}` doesn't exist!", ephemeral=True)
        return

    clean_name = new_name.strip()
    if not clean_name:
        await interaction.response.send_message("❌ Card name cannot be empty.", ephemeral=True)
        return
    if len(clean_name) > 100:
        await interaction.response.send_message("❌ Card name must be 100 characters or fewer.", ephemeral=True)
        return

    card = dict(CARDS[card_id])
    old_name = card.get("name", "Unknown")
    if old_name == clean_name:
        await interaction.response.send_message("⚠️ That card already has this name.", ephemeral=True)
        return

    card["name"] = clean_name
    CARDS[card_id] = card
    CARDS_RAW[card_id] = card
    persist_card(card_id, card)

    embed = discord.Embed(
        title="✅ CARD RENAMED",
        description=f"**{old_name}** → **{clean_name}**",
        color=C_GREEN,
    )
    embed.set_footer(text=f"Card ID: {card_id} · Saved permanently")
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ─── /catalog  (b catalog) ────────────────────────────────────────────────────
# Browsable list of every card, highest OVR first, with Filter / Sort buttons.
# Uses Components V2 (needs discord.py 2.6+) so each card gets its own thumbnail.
_CAT_PER_PAGE = 5
_CAT_SORTS = {
    "ovr_desc": ("Highest OVR", lambda x: (-x[1]["ovr"], x[0])),
    "ovr_asc":  ("Lowest OVR",  lambda x: (x[1]["ovr"], x[0])),
    "name":     ("Name (A-Z)",  lambda x: (x[1]["name"].lower(), x[0])),
    "id":       ("Card ID",     lambda x: x[0]),
}
# filter label -> (min OVR, max OVR)
_CAT_FILTERS = {
    "All": (0, 999), "95-99": (95, 99), "90-94": (90, 94), "85-89": (85, 89), "80-84": (80, 84),
    "75-79": (75, 79), "65-74": (65, 74), "Below 65": (0, 64),
}

class CatalogView(discord.ui.LayoutView):
    def __init__(self, user_id: int):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.ovr_f   = "All"
        self.sort    = "ovr_desc"
        self.page    = 0
        self.mode    = None            # None | "filter" | "sort"  (which picker is open)
        self.message = None
        self._build()

    def _cards(self):
        lo, hi = _CAT_FILTERS[self.ovr_f]
        items = [(cid, c) for cid, c in CARDS.items() if lo <= c.get("ovr", 0) <= hi]
        items.sort(key=_CAT_SORTS[self.sort][1])
        return items

    def _build(self):
        self.clear_items()
        self._art = []
        items = self._cards()
        pages = max(1, -(-len(items) // _CAT_PER_PAGE))
        self.page = max(0, min(self.page, pages - 1))
        chunk = items[self.page * _CAT_PER_PAGE:(self.page + 1) * _CAT_PER_PAGE]

        head = discord.ui.TextDisplay(
            "## 🃏  Card Catalog\n"
            "Browse every card and its values.\n"
            "Use `b cardinfo <id>` to open a card.")
        try:
            av = bot.user.display_avatar.url
            top = discord.ui.Section(head, accessory=discord.ui.Thumbnail(av))
        except Exception:
            top = head

        b_filter = discord.ui.Button(label="Filter", emoji="🔍", style=discord.ButtonStyle.secondary)
        b_sort   = discord.ui.Button(label="Sort",   emoji="🔢", style=discord.ButtonStyle.secondary)
        b_filter.callback = self._toggle("filter")
        b_sort.callback   = self._toggle("sort")

        kids = [top, discord.ui.Separator(), discord.ui.ActionRow(b_filter, b_sort)]

        if self.mode == "filter":
            sel = discord.ui.Select(placeholder="Filter by OVR", options=[
                discord.SelectOption(label=("All cards" if r == "All" else f"OVR {r}"), value=r,
                                     default=(r == self.ovr_f)) for r in _CAT_FILTERS])
            sel.callback = self._pick("ovr_f", sel)
            kids.append(discord.ui.ActionRow(sel))
        elif self.mode == "sort":
            sel = discord.ui.Select(placeholder="Sort by", options=[
                discord.SelectOption(label=v[0], value=k, default=(k == self.sort))
                for k, v in _CAT_SORTS.items()])
            sel.callback = self._pick("sort", sel)
            kids.append(discord.ui.ActionRow(sel))

        shown = "All" if self.ovr_f == "All" else f"OVR {self.ovr_f}"
        kids.append(discord.ui.TextDisplay(
            f"Filter: **{shown}** • Sort: **{_CAT_SORTS[self.sort][0]}** • {len(items)} cards"))
        kids.append(discord.ui.Separator())

        if not chunk:
            kids.append(discord.ui.TextDisplay("*No cards match this filter.*"))
        for n, (cid, c) in enumerate(chunk, start=self.page * _CAT_PER_PAGE + 1):
            txt = discord.ui.TextDisplay(
                f"### {n}. {c['name']}\n"
                f"`{pos_label(c)}` • `OVR {c['ovr']}` • `ID:{cid}`\n"
                f"Value: {COIN} **{card_value(c):,}** • Quick sell: {COIN} **{int(card_value(c) * MULTISELL_RATE):,}**")
            art_url, art_file = card_art(c, cid)
            if art_file is not None:
                self._art.append(art_file)
            if art_url:
                kids.append(discord.ui.Section(txt, accessory=discord.ui.Thumbnail(art_url)))
            else:
                kids.append(txt)

        prev = discord.ui.Button(emoji="◀️", style=discord.ButtonStyle.primary, disabled=self.page <= 0)
        lbl  = discord.ui.Button(label=f"{self.page + 1}/{pages}", style=discord.ButtonStyle.secondary, disabled=True)
        nxt  = discord.ui.Button(emoji="▶️", style=discord.ButtonStyle.primary, disabled=self.page >= pages - 1)
        prev.callback = self._turn(-1)
        nxt.callback  = self._turn(+1)
        kids.append(discord.ui.Separator())
        kids.append(discord.ui.ActionRow(prev, lbl, nxt))

        self.add_item(discord.ui.Container(*kids, accent_colour=C_BLUE))

    def files(self):
        """Generated art for this page's cards that have no image URL."""
        return list(self._art)

    # ── callbacks ──
    def _toggle(self, mode):
        async def cb(i: discord.Interaction):
            self.mode = None if self.mode == mode else mode
            self._build()
            await i.response.edit_message(view=self, attachments=self.files())
        return cb

    def _pick(self, attr, sel):
        async def cb(i: discord.Interaction):
            setattr(self, attr, sel.values[0])
            self.page, self.mode = 0, None
            self._build()
            await i.response.edit_message(view=self, attachments=self.files())
        return cb

    def _turn(self, d):
        async def cb(i: discord.Interaction):
            self.page += d
            self._build()
            await i.response.edit_message(view=self, attachments=self.files())
        return cb

    async def interaction_check(self, i: discord.Interaction) -> bool:
        if i.user.id != self.user_id:
            await i.response.send_message("❌ This isn't your catalog — run `b catalog` yourself.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        for child in self.walk_children():
            if hasattr(child, "disabled"):
                child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass

@tree.command(name="catalog", description="Browse every card and its values (highest OVR first)")
@app_commands.describe(card="Card name — opens that card directly")
async def slash_catalog(interaction: discord.Interaction, card: str = ""):
    q = card.strip().lower()
    if q:
        hits = [(cid, c) for cid, c in CARDS.items() if q in c["name"].lower()]
        if not hits:
            await interaction.response.send_message(f"❌ No card matching `{card}`.", ephemeral=True)
            return
        hits.sort(key=lambda x: (x[1]["name"].lower() != q, -x[1]["ovr"]))
        cid, c = hits[0]
        emb = card_embed(c, cid=cid)
        await interaction.response.send_message(embed=emb)
        return
    view = CatalogView(interaction.user.id)
    sent = await interaction.response.send_message(view=view, files=view.files())
    if isinstance(sent, discord.Message):              # "b catalog" (prefix) returns the message
        view.message = sent
    elif hasattr(interaction, "original_response"):    # real slash command
        try:
            view.message = await interaction.original_response()
        except Exception:
            pass

# ══════════════════════════════════════════════════════════════════════════════
# ARENA LEADERBOARD
# ══════════════════════════════════════════════════════════════════════════════

_LB_NAME_CACHE: dict = {}

async def _lb_username(interaction, uid: str) -> str:
    """Discord username (e.g. kayden.ig); cached, falls back to fetching the user."""
    if uid in _LB_NAME_CACHE:
        return _LB_NAME_CACHE[uid]
    u = interaction.client.get_user(int(uid))
    if u is None:
        try:
            u = await asyncio.wait_for(interaction.client.fetch_user(int(uid)), timeout=2.5)
        except Exception:
            return f"Player {uid[-4:]}"
    _LB_NAME_CACHE[uid] = u.name
    return u.name

LB_CATS = {
    # key: (label, emoji, description, title)
    "rank":         ("Rank",        "🏅", "Arena rank (ELO)",        "Rank Leaderboard"),
    "coins":        ("Currency",    "🪙", "Coins ranking",          "Currency Leaderboard"),
    "power":        ("Total OVR",   "💪", "Strongest team OVR",     "Total OVR Leaderboard"),
    "wins":         ("Wins",        "🏆", "Most arena wins",        "Wins Leaderboard"),
    "goals_scored": ("Goals",       "⚽", "Goals scored",           "Goals Leaderboard"),
    "winrate":      ("Win Rate",    "📈", "Win rate (min 5 games)", "Win Rate Leaderboard"),
    "cards":        ("Cards",       CARDS_EMOJI, "Collection size",        "Cards Leaderboard"),
}

def _lb_entries(data: dict) -> list:
    out = []
    for uid, p in data.items():
        wins, losses, draws = p.get("wins", 0), p.get("losses", 0), p.get("draws", 0)
        played = wins + losses + draws
        out.append({
            "uid": uid, "wins": wins, "losses": losses, "draws": draws, "played": played,
            "winrate": round(wins / played * 100) if played >= 5 else 0,
            "goals_scored": p.get("goals_scored", 0),
            "coins": p.get("coins", 0),
            "cards": len(p.get("cards", [])),
            "rp": p.get("arena_rp", ARENA_START_ELO),
            "power": max([team_total_ovr(t, p) for t in (p.get("teams") or {}).values()
                          if isinstance(t, dict)] or [0]),
        })
    return out

_LB_SORT = {
    "rank":         lambda e: (-e["rp"], -e["wins"]),
    "coins":        lambda e: (-e["coins"], -e["wins"]),
    "power":        lambda e: (-e["power"], -e["wins"]),
    "wins":         lambda e: (-e["wins"], -e["goals_scored"]),
    "goals_scored": lambda e: (-e["goals_scored"], -e["wins"]),
    "winrate":      lambda e: (-e["winrate"], -e["wins"]),
    "cards":        lambda e: (-e["cards"], -e["wins"]),
}

def _lb_stat(cat: str, e: dict) -> str:
    if cat == "rank":
        r = get_rank_info(e["rp"]); return f"{r['name']} · {e['rp']} ELO"
    if cat == "coins":        return f"{e['coins']:,} {COIN}"
    if cat == "power":        return f"{e['power']} OVR"
    if cat == "wins":         return f"{e['wins']}W · {e['losses']}L · {e['draws']}D"
    if cat == "goals_scored": return f"{e['goals_scored']} goals"
    if cat == "winrate":      return f"{e['winrate']}% · {e['played']} played"
    return f"{e['cards']} cards"

async def _lb_embed(interaction, cat: str) -> discord.Embed:
    label, emoji, _d, title = LB_CATS[cat]
    entries = _lb_entries(load_data())
    entries.sort(key=_LB_SORT[cat])
    medals = ["🥇", "🥈", "🥉"]
    rows = []
    top = entries[:10]
    names = await asyncio.gather(*(_lb_username(interaction, e["uid"]) for e in top))
    for i, (e, name) in enumerate(zip(top, names)):
        head = medals[i] if i < 3 else f"**#{i+1}**"
        rows.append(f"{head} | **{name}**\n{_lb_stat(cat, e)}")
    me = str(interaction.user.id)
    pos = next((i + 1 for i, e in enumerate(entries) if e["uid"] == me), None)
    embed = discord.Embed(
        title=f"{emoji} {title}",
        description="\n".join(rows) or "*No players yet*",
        color=C_BLUE)
    embed.set_footer(text=(f"Your rank: #{pos}  ·  " if pos else "") + "Pick a category below  ·  Blue Lock TCG")
    return embed

class LeaderboardView(discord.ui.View):
    def __init__(self, interaction, cat: str):
        super().__init__(timeout=120)
        self.owner_id = interaction.user.id
        self.ref = interaction
        sel = discord.ui.Select(
            placeholder="📊 Select leaderboard...",
            options=[discord.SelectOption(label=v[0], value=k, description=v[2], emoji=v[1],
                                          default=(k == cat)) for k, v in LB_CATS.items()])
        sel.callback = self._pick
        self.add_item(sel)
        self.sel = sel

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Run `/leaderboard` yourself to browse.", ephemeral=True)
            return False
        return True

    async def _pick(self, interaction: discord.Interaction):
        cat = self.sel.values[0]
        for o in self.sel.options:
            o.default = (o.value == cat)
        # Ack within 3s FIRST (building the embed can be slow), then edit the message.
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException):
            return
        try:
            embed = await _lb_embed(interaction, cat)
            await interaction.edit_original_response(embed=embed, view=self)
        except (discord.NotFound, discord.HTTPException):
            pass

@tree.command(name="leaderboard", description="View the Blue Lock Arena leaderboards")
@app_commands.describe(category="What to rank by (default: rank)")
@app_commands.choices(category=[app_commands.Choice(name=f"{'🃏' if v[1] == CARDS_EMOJI else v[1]} {v[0]}", value=k) for k, v in LB_CATS.items()])
async def slash_leaderboard(interaction: discord.Interaction, category: str = "rank"):
    await interaction.response.defer()
    if category == "richest":
        category = "coins"
    if category not in LB_CATS:
        category = "rank"
    if not load_data():
        await interaction.followup.send("📭 No players registered yet!")
        return
    embed = await _lb_embed(interaction, category)
    view  = LeaderboardView(interaction, category)
    try:
        await interaction.followup.send(embed=embed, view=view)
    except Exception:
        await interaction.followup.send(embed=embed)

# ─── /autoteam ───────────────────────────────────────────────────────────────
@tree.command(name="autoteam", description="Auto-build the strongest possible 5-player team from your cards")
@app_commands.describe(
    team_name="Name for your team (only used the first time; default: your name)",
    formation="Formation to use (default: the formation your team already has)"
)
@app_commands.choices(formation=[app_commands.Choice(name=k, value=k) for k in FORMATIONS])
async def slash_autoteam(
    interaction: discord.Interaction,
    team_name: str = "",
    formation: str = ""
):
    await interaction.response.defer()
    uid = str(interaction.user.id)
    p   = get_player(uid)
    if not p["cards"]:
        await interaction.followup.send(
            "❌ You don't have any cards yet! Use `/claimdaily` or `/packs` to get some first.", ephemeral=True)
        return
    # One team is enough: rebuild the existing (strongest) team in place, or create one named after you.
    if p["teams"]:
        team_name = max(p["teams"], key=lambda n: team_total_ovr(p["teams"][n], p))
    else:
        team_name = (team_name or interaction.user.display_name).strip()[:32] or interaction.user.display_name
    old = p["teams"].get(team_name) or {}
    if not formation or formation not in FORMATIONS:
        _old_form = old.get("formation")
        formation = _old_form if _old_form in FORMATIONS else LEGACY_FORMATIONS.get(_old_form, DEFAULT_FORMATION)
    keys = _slot_keys(FORMATIONS[formation]["positions"])
    p["teams"][team_name] = {
        "formation": formation,
        "slots":     _autofill_slots(p, keys),
        "team_id":   old.get("team_id") or str(uuid.uuid4()),
    }
    save_player(uid, p)
    await _send_team_view(interaction, p, team_name, "🤖 Auto-built from your best cards.")

# ─── /createcard (Owner only) ────────────────────────────────────────────────
@tree.command(name="createcard", description="[Owner only] Add a brand new card to the game")
@app_commands.describe(
    name      = "Player name",
    ovr       = "Overall rating (65-99) — decides the card's value and pull odds",
    position  = "Main position",
    image     = "Card image URL (optional)",
    extra_positions = "More positions it can play, e.g. LW,RW (optional)",
)
@app_commands.choices(
    position=[
        app_commands.Choice(name="ST — Striker",         value="ST"),
        app_commands.Choice(name="CB — Centre Back",     value="CB"),
        app_commands.Choice(name="CM — Centre Mid",      value="CM"),
        app_commands.Choice(name="CAM — Attacking Mid",  value="CAM"),
        app_commands.Choice(name="LM — Left Mid",        value="LM"),
        app_commands.Choice(name="RM — Right Mid",       value="RM"),
        app_commands.Choice(name="LW — Left Wing",       value="LW"),
        app_commands.Choice(name="RW — Right Wing",      value="RW"),
        app_commands.Choice(name="LB — Left Back",       value="LB"),
        app_commands.Choice(name="RB — Right Back",      value="RB"),
    ],
)
async def slash_createcard(
    interaction: discord.Interaction,
    name    : str,
    ovr     : int,
    position: str,
    image   : str = "",
    extra_positions: str = "",
):
    if interaction.user.id not in OWNER_IDS:
        await interaction.response.send_message("❌ Only the bot owner can create cards!", ephemeral=True)
        return
    positions, bad = parse_positions(extra_positions, position)
    if positions is None:
        await interaction.response.send_message(
            f"❌ `{bad}` isn't a position. Use: {', '.join(VALID_POSITIONS)}", ephemeral=True)
        return
    if not OVR_MIN <= ovr <= OVR_MAX:
        await interaction.response.send_message(f"❌ OVR must be between {OVR_MIN} and {OVR_MAX}!", ephemeral=True)
        return
    if image and not image.startswith("http"):
        await interaction.response.send_message("❌ Image must be a valid URL starting with `http`!", ephemeral=True)
        return

    # Generate next available card ID
    new_id = max(CARDS.keys()) + 1

    # Build card entry
    new_card = {
        "name":     name.strip(),
        "position": position,
        "image":    image.strip(),
        "ovr":      ovr,
    }
    if len(positions) > 1:
        new_card["positions"] = positions          # position stays the main one

    # Add to live CARDS dict (takes effect immediately)
    CARDS[new_id] = new_card
    CARDS_RAW[new_id] = new_card

    # Persist to disk so it survives bot restarts
    persist_card(new_id, new_card)

    # Build preview embed
    embed = card_embed(new_card, cid=new_id, title_prefix="✨  NEW CARD — ")
    embed.set_footer(text=f"Card ID: {new_id}  ·  Saved permanently ✅")
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ── On Ready — sync slash commands to guild ────────────────────────────────────
@bot.event
async def on_ready():
    try:
        await _start_vote_webhook()
    except Exception as e:
        print(f"[topgg] webhook failed to start: {type(e).__name__}: {e}")
    try:
        _migrate_all_teams()
    except Exception as e:
        print(f"[migrate] team upgrade failed: {type(e).__name__}: {e}")
    try:
        # Hide owner/admin slash commands from ordinary members in Discord's command picker.
        # The existing OWNER_IDS checks remain the actual authorization layer.
        _owner_command_names = {
            "seasonend", "createcode", "deletecode", "listcodes", "editcard", "renamecard", "createcard",
            "removecard", "wipeteams", "ban", "unban", "banlist",
            "additem", "removeitem", "addcard", "removeusercard",
            "addcoins", "removecoins", "setcoins", "inventory", "clearinventory", "arena-test",
        }
        for _cmd_name in _owner_command_names:
            _cmd = tree.get_command(_cmd_name)
            if _cmd is not None:
                _cmd.default_permissions = discord.Permissions(administrator=True)
    except Exception as e:
        print(f"[commands] owner visibility setup failed: {type(e).__name__}: {e}")
    try:
        # Sync as GLOBAL commands so they also work in the bot's DMs, and wipe the old
        # guild-only copies so every command doesn't show up twice in the server.
        tree.clear_commands(guild=MY_GUILD)
        try:
            await tree.sync(guild=MY_GUILD)
        except discord.Forbidden:
            # Bot isn't in GUILD_ID (or lacks the applications.commands scope there). Not fatal:
            # the global sync below still works everywhere the bot is installed.
            print(f"⚠️ Couldn't clean old guild commands in GUILD_ID {GUILD_ID} (bot not in that server?) — continuing with global sync")
        synced = await tree.sync()
        print(f"✅ Logged in as {bot.user}  ·  {len(synced)} commands synced globally (servers + DMs)")
    except Exception as e:
        print(f"❌ Sync failed: {e}")

# ─── /removecard (Owner only) ─────────────────────────────────────────────────
@tree.command(name="removecard", description="[Owner] Remove a card from the database — leave card_id empty to list them")
@app_commands.describe(
    card_id = "ID of the card to remove (leave empty to list every card, highest OVR first)",
    confirm = "Set True to actually delete. Without it you only get a preview."
)
async def slash_removecard(interaction: discord.Interaction, card_id: int = 0, confirm: bool = False):
    if interaction.user.id not in OWNER_IDS:
        await interaction.response.send_message("❌ Owner only!", ephemeral=True)
        return

    # ── No card chosen: list every card so the owner can pick ──
    if card_id == 0:
        pool = sorted(CARDS.items(), key=lambda x: (-x[1]["ovr"], x[0]))
        lines = [f"`{cid:>3}`  **{c['name']}**  ·  {c['position']}  ·  OVR {c['ovr']}" for cid, c in pool]
        text, shown = "", 0
        for ln in lines:
            if len(text) + len(ln) + 1 > 3800:
                break
            text += ln + "\n"
            shown += 1
        if shown < len(lines):
            text += f"*…and {len(lines) - shown} more*"
        embed = discord.Embed(title=f"🗑️  ALL CARDS  ({len(pool)})", description=text or "No cards.", color=C_BLUE)
        embed.set_footer(text="Remove one:  /removecard card_id:<id>")
        await interaction.response.send_message(embed=embed, ephemeral=True)
        return

    # ── Validate the chosen card ──
    if card_id not in CARDS:
        await interaction.response.send_message(f"❌ Card ID `{card_id}` doesn't exist!", ephemeral=True)
        return
    card = CARDS[card_id]
    if len(CARDS) <= 1:
        await interaction.response.send_message(
            f"❌ **{card['name']}** is the last card — removing it would break pulls and packs.\n"
            f"Create another card first with `/createcard`.", ephemeral=True)
        return
    # ── Work out the impact ──
    data   = load_data()
    market = load_market()
    owners = copies = in_teams = offers = 0
    for p in data.values():
        n = sum(1 for x in p.get("cards", []) if x == card_id)
        if n:
            owners += 1
            copies += n
        for t in (p.get("teams") or {}).values():
            if isinstance(t, dict) and card_id in (t.get("slots") or {}).values():
                in_teams += 1
        offers += sum(1 for o in (p.get("trade_offers") or {}).values()
                      if o.get("your_card") == card_id or o.get("their_card") == card_id)
    listings = [lid for lid, l in market.items() if l.get("card_id") == card_id]

    impact = (
        f"👥 Players owning it: **{owners}**  ({copies} copies)\n"
        f"🏟️ Teams using it: **{in_teams}**\n"
        f"🛒 Market listings: **{len(listings)}**\n"
        f"🔄 Trade offers: **{offers}**"
    )

    if not confirm:
        embed = discord.Embed(
            title=f"⚠️  Remove {card['name']}?",
            description=f"ID `{card_id}`  ·  OVR {card['ovr']}\n\n"
                        f"This will delete it from the database and from every player.\n\n{impact}",
            color=C_RED
        )
        set_card_image(embed, card)
        embed.set_footer(text=f"To confirm:  /removecard card_id:{card_id} confirm:True")
        await interaction.response.send_message(embed=embed, ephemeral=True)
        return

    # ── Delete everywhere ──
    for p in data.values():
        if "cards" in p:
            p["cards"] = [x for x in p["cards"] if x != card_id]
        for t in (p.get("teams") or {}).values():
            if isinstance(t, dict) and isinstance(t.get("slots"), dict):
                t["slots"] = {k: v for k, v in t["slots"].items() if v != card_id}
        if isinstance(p.get("card_levels"), dict):
            p["card_levels"].pop(str(card_id), None)
        if isinstance(p.get("trade_offers"), dict):
            p["trade_offers"] = {oid: o for oid, o in p["trade_offers"].items()
                                 if o.get("your_card") != card_id and o.get("their_card") != card_id}
    save_data(data)

    for lid in listings:
        market.pop(lid, None)
    save_market(market)

    CARDS.pop(card_id, None)
    CARDS_RAW.pop(card_id, None)
    persist_card_removal(card_id)

    embed = discord.Embed(
        title=f"🗑️  Card Removed — {card['name']}",
        description=f"ID `{card_id}` has been permanently deleted.\n\n"
                    f"**Cleaned up:**\n{impact}",
        color=C_GREEN
    )
    embed.set_footer(text="Saved permanently ✅")
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ══════════════════════════════════════════════════════════════════════════════
# CARDS / PULL / TEAMS
# ══════════════════════════════════════════════════════════════════════════════
def _chunk_fields(embed, name, lines, limit=1000):
    cur, first = "", True
    for ln in lines:
        if len(cur) + len(ln) + 1 > limit:
            embed.add_field(name=name if first else name + " (cont.)", value=cur, inline=False)
            cur, first = "", False
        cur += ln + "\n"
    if cur:
        embed.add_field(name=name if first else name + " (cont.)", value=cur, inline=False)

# ─── /collection (replaces /inventory) ────────────────────────────────────────
_COLLECTION_PER_PAGE = 10

def _collection_pages(p, target) -> list:
    """Collection pages: one numbered row per physical copy, highest OVR first.
    Row:  N - Name • POS • RANK ovr • ID sid ⭐⭐  (T)      (T = copy your teams use)"""
    rows = [(sid, cid) for sid, cid in p.get("copies", {}).items() if cid in CARDS]
    rows.sort(key=lambda r: (-get_copy_ovr(p, r[0], r[1]), _serial_num(r[0])))   # high OVR -> low OVR (ties: lowest ID)
    total = len(rows)
    title = f"{target.display_name}'s Collection"
    if not rows:
        return [discord.Embed(title=title, description="*No cards yet*", color=C_BLUE)]
    # (T): teams play your best copy of a card (highest stars, then lowest ID) -> mark that copy
    in_team = set()
    for t in (p.get("teams") or {}).values():
        if isinstance(t, dict):
            in_team.update(c for c in (t.get("slots") or {}).values() if c)
    team_copy = {}
    for sid, cid in rows:
        if cid in in_team:
            cur = team_copy.get(cid)
            if cur is None or get_copy_level(p, sid) > get_copy_level(p, cur):
                team_copy[cid] = sid
    team_sids = set(team_copy.values())
    n_pages = (total + _COLLECTION_PER_PAGE - 1) // _COLLECTION_PER_PAGE
    pages = []
    for start in range(0, total, _COLLECTION_PER_PAGE):
        lines = []
        for n, (sid, cid) in enumerate(rows[start:start + _COLLECTION_PER_PAGE], start + 1):
            c     = CARDS[cid]
            stars = get_copy_level(p, sid) - 1
            line  = (f"`{n}` - **{c['name']}** • `{pos_label(c)}` • `RANK {get_copy_ovr(p, sid, cid)}` • `ID {sid}`"
                     + (" " + "⭐" * stars if stars > 0 else "")
                     + (" **(T)**" if sid in team_sids else ""))
            lines.append(line)
        e = discord.Embed(title=title, description="\n".join(lines), color=C_BLUE)
        e.set_footer(text=f"Page {len(pages) + 1} of {n_pages}")
        pages.append(e)
    return pages

class CollectionView(discord.ui.View):
    def __init__(self, user_id: int, pages: list):
        super().__init__(timeout=180)
        self.user_id, self.pages, self.page = user_id, pages, 0
        self.prev_b = discord.ui.Button(emoji="⏪", style=discord.ButtonStyle.primary)
        self.next_b = discord.ui.Button(emoji="⏩", style=discord.ButtonStyle.primary)
        self.prev_b.callback = self._prev
        self.next_b.callback = self._next
        self.add_item(self.prev_b); self.add_item(self.next_b)
        self._sync()

    def _sync(self):
        self.prev_b.disabled = self.page <= 0
        self.next_b.disabled = self.page >= len(self.pages) - 1

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Run `/collection` yourself to flip pages.", ephemeral=True)
            return False
        return True

    async def _show(self, interaction: discord.Interaction, page: int):
        self.page = max(0, min(len(self.pages) - 1, page))
        self._sync()
        await interaction.response.edit_message(embed=self.pages[self.page], view=self)

    async def _prev(self, interaction): await self._show(interaction, self.page - 1)
    async def _next(self, interaction): await self._show(interaction, self.page + 1)

@tree.command(name="collection", description="View a player's card collection")
@app_commands.describe(member="Player to view (leave blank for yourself)")
async def slash_collection(interaction: discord.Interaction, member: MemberOrUser = None):
    target = member or interaction.user
    p = load_data().get(str(target.id))
    if not isinstance(p, dict):
        await interaction.response.send_message(
            "❌ That player hasn't started yet." if member else "Use `/start` first!", ephemeral=True)
        return
    if _sync_copies(p):
        save_player(str(target.id), p)
    pages = _collection_pages(p, target)
    if len(pages) == 1:
        await interaction.response.send_message(embed=pages[0])
        return
    view = CollectionView(interaction.user.id, pages)
    try:
        await interaction.response.send_message(embed=pages[0], view=view)
    except Exception:
        await interaction.response.send_message(embed=pages[0])

# ─── team helpers (5v5) ───────────────────────────────────────────────────────
def _slot_keys(positions):
    """['CB','CB','CM'] -> ['CB','CB1','CM']  (same key scheme the bot always used)."""
    keys = []
    for i, pos in enumerate(positions):
        keys.append(pos if pos not in keys else f"{pos}{i}")
    return keys

def _reseat(old_slots: dict, keys: list, ovr_of) -> dict:
    """Seat cards from old_slots into new slot keys: same slot keeps its card, then best
    position match, then the strongest card left over. Extra cards are simply left out."""
    old = {k: c for k, c in (old_slots or {}).items() if c and c in CARDS}
    pool = list(old.values())                       # keeps duplicates (several copies)
    slots = {k: None for k in keys}
    for k in keys:                                   # 1) unchanged slot keeps its card
        if old.get(k) in pool:
            slots[k] = old[k]; pool.remove(old[k])
    for k in keys:                                   # 2) same position, strongest first
        if slots[k] is None:
            m = [c for c in pool if _slot_pos(k) in card_positions(CARDS[c])]
            if m:
                c = max(m, key=ovr_of); slots[k] = c; pool.remove(c)
    for k in keys:                                   # 3) anyone left
        if slots[k] is None and pool:
            c = max(pool, key=ovr_of); slots[k] = c; pool.remove(c)
    return slots

def _dedupe_slots(slots: dict) -> dict:
    """A card can only be used once per team: later slots holding an already-used card are emptied."""
    seen, out = set(), {}
    for k, c in slots.items():
        if c and c in seen:
            out[k] = None
        else:
            out[k] = c
            if c:
                seen.add(c)
    return out

def _fix_team(team: dict, p: dict = None):
    """Make a team's slots match its formation (upgrades old 6-player teams to 5v5)."""
    name = team.get("formation")
    if name not in FORMATIONS:
        name = LEGACY_FORMATIONS.get(name, DEFAULT_FORMATION)
        team["formation"] = name
    keys = _slot_keys(FORMATIONS[name]["positions"])
    olds = team.get("slots") or {}
    if list(olds) == keys:
        return _dedupe_slots(olds)
    ovr_of = (lambda c: get_card_ovr(p, c)) if p else (lambda c: CARDS[c]["ovr"])
    return _dedupe_slots(_reseat(olds, keys, ovr_of))

def _autofill_slots(p: dict, keys: list) -> dict:
    """Best lineup from the player's cards (one copy of each card): exact position first, then anyone."""
    from collections import Counter
    unique = [c for c in Counter(p.get("cards", [])) if c in CARDS]
    ovr = lambda c: get_card_ovr(p, c)
    slots, used = {k: None for k in keys}, set()
    for k in keys:                                   # pass 1: exact position
        c = [cid for cid in unique if cid not in used and _slot_pos(k) in card_positions(CARDS[cid])]
        if c:
            slots[k] = max(c, key=ovr); used.add(slots[k])
    for k in keys:                                   # pass 2: any remaining card
        if slots[k] is None:
            c = [cid for cid in unique if cid not in used]
            if c:
                slots[k] = max(c, key=ovr); used.add(slots[k])
    return slots

def _migrate_all_teams():
    """One-time upgrade of every saved team to 5v5 + the new formation names (backs up first)."""
    import shutil, time
    data = load_data()
    changed = 0
    for pl in data.values():
        if not isinstance(pl, dict):
            continue
        for t in (pl.get("teams") or {}).values():
            if not isinstance(t, dict):
                continue
            before_form, before_slots = t.get("formation"), dict(t.get("slots") or {})
            new_slots = _fix_team(t, pl)
            if t.get("formation") != before_form or new_slots != before_slots:
                t["slots"] = new_slots
                changed += 1
    if changed:
        try:
            shutil.copyfile(DATA_FILE, f"{DATA_FILE}.bak-{int(time.time())}")
        except Exception as e:
            print(f"[migrate] backup failed ({type(e).__name__}) — upgrade skipped")
            return
        save_data(data)
        print(f"✅ Upgraded {changed} team(s) to 5v5")

def _slot_pos(key: str) -> str:
    return key.rstrip("0123456789")

def _team_lines(team, p):
    out = []
    for key, cid in team.get("slots", {}).items():
        if cid and cid in CARDS:
            c = CARDS[cid]
            fit = slot_fit(cid, key)
            out.append(f"`{key}` **{c['name']}** OVR **{slot_card_ovr(p, cid, key)}** `{fit:+d}`")
        else:
            out.append(f"⚠️ `{key}` *empty*")
    return out


# ─── Team pitch view (image) ──────────────────────────────────────────────────
import hashlib as _hashlib

_HERE = os.path.dirname(os.path.abspath(__file__))
_IMG_CACHE_DIR = os.path.join(_HERE, "img_cache")
try:
    from config import PITCH_IMAGE
except ImportError:
    PITCH_IMAGE = ""
try:
    from config import NEON_PITCH          # True = blue neon pitch (default) · False = use pitch.jpg / PITCH_IMAGE
except ImportError:
    NEON_PITCH = True

async def _refresh_discord_url(url: str):
    """Get a fresh signed link for an expired cdn.discordapp.com attachment URL (uses the bot token)."""
    if "discordapp.com/attachments/" not in url and "discordapp.net/attachments/" not in url:
        return None
    try:
        from discord.http import Route
        res = await bot.http.request(Route("POST", "/attachments/refresh-urls"),
                                     json={"attachment_urls": [url]})
        items = (res or {}).get("refreshed_urls") or []
        return items[0].get("refreshed") if items else None
    except Exception as e:
        print(f"[teamview] url refresh failed: {type(e).__name__}: {e}")
        return None

async def _fetch_image(url: str):
    """Download an image once and cache it on disk (keyed by the URL without its
    expiring ?ex=...&hm=... part), so Discord links that expire keep working."""
    if not url or not url.startswith("http"):
        return None
    key  = _hashlib.sha1(url.split("?")[0].encode()).hexdigest()
    path = os.path.join(_IMG_CACHE_DIR, key + ".img")
    try:
        if os.path.exists(path):
            return Image.open(path).convert("RGBA")
    except Exception:
        pass
    try:
        import aiohttp

        async def _download(u):
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as sess:
                async with sess.get(u) as r:
                    return await r.read() if r.status == 200 else None

        data = await _download(url)
        if data is None:
            # Expired Discord attachment link: ask Discord for a fresh signed link and retry
            fresh = await _refresh_discord_url(url)
            if fresh:
                data = await _download(fresh)
        if data is None:
            return None
        im = Image.open(io.BytesIO(data)); im.load()
        os.makedirs(_IMG_CACHE_DIR, exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return im.convert("RGBA")
    except Exception as e:
        print(f"[teamview] image fetch failed: {type(e).__name__}")
        return None

# Built-in team field (blue/red stadium pitch with white lines). Used unless pitch.jpg / PITCH_IMAGE override it.
_PITCH_B64 = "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U3dpdGNoIjp0cnVlLCJrZXlfdHJhbnNmb3JtX3ZpZXdwb3J0X3dpZHRoIjoxMDgwLCJydWxlQW5nbGVTd2l0Y2giOnRydWUsImtleV90cmFuc2Zvcm1fZGlzcGxheV9ib3VuZHMiOlswLjAsMC4wLDE5MzIuMCwxOTMyLjBdLCJob3Jpem9udGFsVGlsdCI6MCwiYXV0b1RpbHRTd2l0Y2giOmZhbHNlLCJ2ZXJ0aWNhbFRpbHQiOjAsInJhdGlvIjowLjAsImtleV90cmFuc2Zvcm1fdmlld3BvcnRfaGVpZ2h0IjoyNDAwLCJrZXlfdHJhbnNmb3JtX2NsaXBfcmVjdCI6WzExMy45OTk5NywzOTguNjIzNTcsOTY2LjAsMTExNi4zNzYyXSwiZ2xvYmFsX2tleV9jYWNoZV9rZXl3b3JkIjoiVHJhbnNmb3JtRWZmZWN0XzE3OTY4MjAwODUxOTMiLCJnbG9iYWxfa2V5X2V4ZWN1dGVfY29tbWFuZCI6ImNtZF90cmFuc2Zvcm1fZHJhdyIsInJvdGF0ZU9yaWVudGF0aW9uIjo5MCwiaXNIb3Jpem9udGFsTWlycm9yIjpmYWxzZSwicm90YXRlQW5nbGUiOjAuMCwia2V5X3RyYW5zZm9ybV9tYXRyaXgiOlsxLjg0MTg3NTNFLTcsMS40MDQ1NzMyLDAuMCwwLjAsLTEuNDA0NTU5NiwxLjg0MTg1NzVFLTcsMC4wLDAuMCwwLjAsMC4wLDEuNDA0NTc2OSwwLjAsMjc2MC43NTk4LC02MzMuMzU0MSwwLjAsMS4wLDAuMCwwLjAsMC4wLDAuMCwwLjAsMC4wLDAuMCwwLjAsMC4wLDAuMCwwLjAsMC4wLDAuMCwwLjAsMC4wLDAuMF0sInJvdGF0ZV9heGlzIjpbMC4wLDEuMCwwLjAsMS4wXX0sInZlcnNpb24iOjAuMn1dAHsib3JpZ2luYWxGaWxlU3ViUGF0aCI6Ii9lZGl0L3BhcmFtZXRyaWMvZmlsZXMvb3JpZ2luXzE3OTY4MjAwNjQ3NDIuanBlZyIsImNvbnRlbnRFZGl0RmlsZVN1YlBhdGgiOiIvZWRpdC9wYXJhbWV0cmljL2ZpbGVzL2NvbnRlbnRfZWRpdF8xNzk2ODIwMDg5MjI4LmpwZyIsImhhc0NvbnRlbnRFZGl0IjpmYWxzZX0AmpmZPwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABPUFBPIEYyNyA1RwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAW3sibGVuZ3RoIjoxMDM1LCJuYW1lIjoiZWRpdC5wcm9qZWN0LmNvbmZpZyIsIm9mZnNldCI6MTI5NSwidmVyc2lvbiI6MX0seyJsZW5ndGgiOjE3OSwibmFtZSI6ImVkaXQucHJvamVjdC5lbnRpdHkiLCJvZmZzZXQiOjI2MCwidmVyc2lvbiI6MX0seyJsZW5ndGgiOjEsIm5hbWUiOiJpbWFnZS5xdWFsaXR5LmVuaGFuY2VkIiwib2Zmc2V0IjoxLCJ2ZXJzaW9uIjoxfSx7Imxlbmd0aCI6MSwibmFtZSI6InByaXZhdGUuZW1wdHlzcGFjZSIsIm9mZnNldCI6MTI5NiwidmVyc2lvbiI6MX0seyJsZW5ndGgiOjgwLCJuYW1lIjoid2F0ZXJtYXJrLmRldmljZSIsIm9mZnNldCI6ODEsInZlcnNpb24iOjF9XQB3dG1rXQEAAA=="

async def _load_pitch_bg():
    """pitch.jpg next to the bot wins; else PITCH_IMAGE url from config; else the built-in field."""
    local = os.path.join(_HERE, "pitch.jpg")
    try:
        if os.path.exists(local):
            return Image.open(local).convert("RGB")
    except Exception:
        pass
    if PITCH_IMAGE:
        im = await _fetch_image(PITCH_IMAGE)
        if im:
            return im.convert("RGB")
    try:
        return Image.open(io.BytesIO(_b64.b64decode(_PITCH_B64))).convert("RGB")
    except Exception:
        return None

_PV_ROW  = {"ST": 0, "LW": 0, "RW": 0, "CAM": 1, "CM": 2, "LM": 2, "RM": 2, "CB": 3, "LB": 3, "RB": 3}
_PV_LEFT, _PV_RIGHT = {"LW", "LM", "LB"}, {"RW", "RM", "RB"}

def _pitch_layout(slot_keys):
    """slot key -> (x 0..1, row index). Rows run attack (top) to defence (bottom)."""
    rows = {}
    for k in slot_keys:
        rows.setdefault(_PV_ROW.get(_slot_pos(k), 2), []).append(k)
    out = {}
    for ri, r in enumerate(sorted(rows)):
        keys  = rows[r]
        left  = [k for k in keys if _slot_pos(k) in _PV_LEFT]
        right = [k for k in keys if _slot_pos(k) in _PV_RIGHT]
        mid   = [k for k in keys if k not in left and k not in right]
        for i, k in enumerate(left):
            out[k] = (0.15 + 0.17 * i, ri)
        for i, k in enumerate(right):
            out[k] = (0.85 - 0.17 * i, ri)
        n = len(mid)
        if n == 2:
            step = 0.34 if r == 0 else 0.56     # attack pair close together, mid/def pairs wide
        else:
            step = 0.24 if n <= 3 else 0.20
        for i, k in enumerate(mid):
            out[k] = (0.5 + (i - (n - 1) / 2) * step, ri)
    return out

def _cover(im, w, h):
    """Resize + centre-crop an image to exactly w x h."""
    sc = max(w / im.width, h / im.height)
    im = im.resize((max(1, round(im.width * sc)), max(1, round(im.height * sc))), Image.LANCZOS)
    x, y = (im.width - w) // 2, (im.height - h) // 2
    return im.crop((x, y, x + w, y + h))

def _drawable(font, s: str, fallback: str = "Player") -> str:
    """Drop characters the font can't draw (they'd show as empty boxes)."""
    try:
        nd = font.getmask("\uffff")
        nd_key = (nd.size, bytes(nd))
        keep = []
        for ch in s:
            if ch.isspace():
                keep.append(ch); continue
            m = font.getmask(ch)
            if m.getbbox() and (m.size, bytes(m)) != nd_key:
                keep.append(ch)
        s = "".join(keep)
    except Exception:
        pass
    s = " ".join(s.split())
    return s or fallback

def _neon_pitch(W, H):
    """Blue neon stadium pitch (design space 1000 x 740, scaled to W x H)."""
    from PIL import ImageFilter
    import random as _rnd
    img = Image.new("RGBA", (W, H), (3, 8, 28, 255))
    d = ImageDraw.Draw(img)
    for y in range(H):                                     # navy at the top -> bright blue floor
        k = (y / H) ** 1.6
        d.line([(0, y), (W, y)], fill=(int(4 + 8 * k), int(12 + 50 * k), int(42 + 170 * k), 255))
    sx, sy = W / 1000, H / 740
    P = lambda *pts: [(x * sx, y * sy) for x, y in pts]
    col, w = (205, 225, 255, 255), max(3, int(4 * sx))
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    g = ImageDraw.Draw(glow)
    g.line(P((123, 103), (864, 103)), fill=col, width=w)                 # far box
    g.line(P((123, 103), (0, 259)), fill=col, width=w)
    g.line(P((864, 103), (1000, 259)), fill=col, width=w)
    g.rectangle([420 * sx, 62 * sy, 580 * sx, 96 * sy], outline=col, width=w)   # goal area
    g.arc([380 * sx, 70 * sy, 620 * sx, 135 * sy], 0, 180, fill=col, width=w)
    g.line(P((0, 270), (1000, 270)), fill=col, width=w)                  # halfway line
    g.ellipse([352 * sx, 232 * sy, 648 * sx, 312 * sy], outline=col, width=w)   # centre circle
    g.line(P((75, 506), (925, 506)), fill=col, width=w)                  # near box
    g.line(P((75, 506), (0, 664)), fill=col, width=w)
    g.line(P((925, 506), (1000, 664)), fill=col, width=w)
    g.arc([300 * sx, 440 * sy, 700 * sx, 545 * sy], 180, 360, fill=col, width=w)
    g.line(P((300, 623), (700, 623)), fill=col, width=w)
    g.line(P((0, 722), (1000, 722)), fill=col, width=w)
    img = Image.alpha_composite(img, glow.filter(ImageFilter.GaussianBlur(7 * sx)))
    img = Image.alpha_composite(img, glow)
    r = _rnd.Random(7)
    lights = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ld = ImageDraw.Draw(lights)
    for _ in range(300):                                   # crowd / stadium lights along the top
        x, y, rad = r.uniform(0, W), r.uniform(4, 120) * sy, r.uniform(1.2, 3.6) * sx
        ld.ellipse((x - rad, y - rad, x + rad, y + rad), fill=(110, 165, 255, r.randint(80, 230)))
    return Image.alpha_composite(img, lights.filter(ImageFilter.GaussianBlur(1.1)))

def _draw_pv_card(canvas, cx, pill_y, cw, ch, slot_pos, card, card_img):
    """Full card art with a position pill underneath (green outline = natural, orange = out of position)."""
    from PIL import ImageFilter
    ph = max(28, int(ch * 0.145))
    top = int(pill_y - ph / 2 - ch + ph * 0.28)
    x0 = int(cx - cw / 2)
    if card is None:
        ImageDraw.Draw(canvas).rounded_rectangle((x0, top, x0 + cw, top + ch), radius=cw // 12,
                                                 outline=(90, 110, 160, 170), width=3)
    else:
        art = card_img
        if art is None:
            try:
                art = Image.open(io.BytesIO(render_card_art(card))).convert("RGBA")
            except Exception:
                art = None
        if art is not None:
            sc = min(cw / art.width, ch / art.height)
            aw, ah = max(1, round(art.width * sc)), max(1, round(art.height * sc))
            art = art.resize((aw, ah), Image.LANCZOS)
            ax, ay = int(cx - aw / 2), top + (ch - ah)
            sh = Image.new("RGBA", art.size, (0, 0, 0, 0))
            sh.putalpha(art.getchannel("A").point(lambda a: int(a * .6)))
            canvas.alpha_composite(sh.filter(ImageFilter.GaussianBlur(8)), (ax + 3, ay + 7))
            canvas.alpha_composite(art, (ax, ay))
    d = ImageDraw.Draw(canvas)
    off = card is not None and slot_pos not in card_positions(card)
    f = _arena_font(max(14, int(ph * 0.58)))
    pw = int(d.textlength(slot_pos, font=f)) + int(ph * 1.25)
    box = (cx - pw / 2, pill_y - ph / 2, cx + pw / 2, pill_y + ph / 2)
    if off:
        d.rounded_rectangle(box, radius=ph // 2, fill=(214, 138, 28, 245))
    else:
        d.rounded_rectangle(box, radius=ph // 2, fill=(30, 34, 52, 240), outline=(74, 214, 120, 255), width=2)
    d.text((cx, pill_y), slot_pos, font=f, fill=(255, 255, 255), anchor="mm")

def _render_team_png(team, title, subtitle, ovr_of, card_imgs, pitch_bg, avatar=None, total=None) -> bytes:
    """Pitch picture only (name / formation / OVR live in the message text above it)."""
    W, H = 1000, 740
    if pitch_bg is None:
        canvas = _neon_pitch(W, H)
    else:
        pb = pitch_bg.convert("RGBA")
        if abs((pb.width / pb.height) / (W / H) - 1) < 0.25:      # close to the pitch ratio: stretch so no field lines get cropped
            canvas = pb.resize((W, H), Image.LANCZOS)
        else:
            canvas = _cover(pb, W, H)
    slots = team.get("slots", {})
    layout = _pitch_layout(list(slots))
    n_rows = (max(r for _, r in layout.values()) + 1) if layout else 1
    ys = {1: [0.62], 2: [0.36, 0.92], 3: [0.32, 0.66, 0.94]}.get(
        n_rows, [0.32 + (0.94 - 0.32) * i / max(1, n_rows - 1) for i in range(n_rows)])
    ch = 228
    cw = int(ch * 0.755)
    xs = {k: W / 2 + (x - 0.5) * W for k, (x, _) in layout.items()}
    for k1, (_, r1) in layout.items():                     # neighbouring rows overlapping -> shrink cards
        for k2, (_, r2) in layout.items():
            if r2 == r1 + 1 and abs(xs[k1] - xs[k2]) < cw:
                gap = (ys[r2] - ys[r1]) * H - int(ch * 0.145) - 6
                ch = int(min(ch, gap))
                cw = int(ch * 0.755)
    for key, (x, ri) in layout.items():
        cid = slots.get(key)
        card = CARDS.get(cid) if cid else None
        _draw_pv_card(canvas, xs[key], ys[ri] * H, cw, ch, _slot_pos(key), card, card_imgs.get(cid))
    out = io.BytesIO()
    canvas.convert("RGB").save(out, "PNG")
    return out.getvalue()

async def render_team_image(team: dict, title: str, subtitle: str, ovr_of, avatar_url: str = "", total=None) -> bytes:
    """Pitch picture of a team: cards on the neon field, name + total OVR + formation on top."""
    import asyncio
    slots = team.get("slots", {})
    cids = [c for c in dict.fromkeys(slots.values()) if c and c in CARDS]
    imgs = await asyncio.gather(*[_fetch_image(CARDS[c].get("image", "")) for c in cids])
    card_imgs = {c: im for c, im in zip(cids, imgs) if im is not None}
    bg = await _load_pitch_bg()          # built-in field by default (neon pitch is only the fallback)
    avatar = await _fetch_image(avatar_url) if avatar_url else None
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _render_team_png, team, title, subtitle, ovr_of, card_imgs, bg, avatar, total)

async def generate_pitch_image(team, team_name, formation, levels) -> bytes:
    """Used by /autoteam. levels = {str(card_id): level}."""
    def ovr_of(cid):
        return CARDS[cid]["ovr"] + (min(levels.get(str(cid), 1), MAX_STARS + 1) - 1) * OVR_PER_LEVEL
    return await render_team_image(team, team_name, formation, ovr_of)

# ─── Team view: pitch + formation menu + auto-fill ───────────────────────────
async def _team_view_data(p: dict, team_name: str, user_name: str, note: str = "", avatar_url: str = ""):
    """-> (text parts dict, discord.File | None) for the team view."""
    t = p["teams"][team_name]
    t["slots"] = _fix_team(t, p)
    form_name = t.get("formation", DEFAULT_FORMATION)
    f = FORMATIONS[form_name]
    total = team_total_ovr(t, p)
    filled = sum(1 for c in t["slots"].values() if c)
    head = (f"## 👥  {team_name}\n"
            f"**Formation:** {form_name}  ·  `{', '.join(f['positions'])}`\n"
            f"⚔️ Attack ×{f['atk_bonus']:.2f}  │  🛡️ Defense ×{f['def_bonus']:.2f}  │  💪 OVR **{total}**")
    if note:
        head = f"{note}\n" + head
    styles = "\n".join(f"🎭 **{CARDS[c]['name']}** — {_card_style(p, c)}" for c in t["slots"].values()
                       if c in CARDS and _card_style(p, c))
    foot = "🟢 Green border = Natural position  │  🟠 Orange = Out of position\n-# /setslot <slot 1-5> <collection id> to swap"
    if filled < len(t["slots"]):
        foot = f"⚠️ {len(t['slots']) - filled} empty slot(s) — use **Auto-Fill Team** or `/setslot`.\n" + foot
    file = None
    try:
        png = await render_team_image(t, team_name, form_name, lambda cid: get_card_ovr(p, cid), avatar_url, total)
        file = discord.File(io.BytesIO(png), filename="team.png")
    except Exception as e:
        print(f"[teams] pitch image failed: {type(e).__name__}: {e}")
        styles = (styles + "\n\n" if styles else "") + "\n".join(_team_lines(t, p))
    return {"head": head, "styles": styles, "foot": foot, "form": form_name}, file

class TeamView(discord.ui.LayoutView):
    """Components-V2 team screen: details, neon pitch picture, Auto-Fill / Playstyles buttons, formation menu."""
    def __init__(self, user_id: int, team_name: str, user_name: str, formation: str, avatar_url: str = ""):
        super().__init__(timeout=300)
        self.user_id, self.team_name, self.user_name = user_id, team_name, user_name
        self.avatar_url = avatar_url
        self.message = None
        self.data, self.has_img = None, False

    def build(self, data: dict, has_img: bool):
        self.data, self.has_img = data, has_img
        self.clear_items()
        kids = [discord.ui.TextDisplay(data["head"]), discord.ui.Separator()]
        if data["styles"]:
            kids += [discord.ui.TextDisplay(data["styles"])]
        if has_img:
            gallery = discord.ui.MediaGallery()
            gallery.add_item(media="attachment://team.png")
            kids.append(gallery)
        kids.append(discord.ui.TextDisplay(data["foot"]))
        self.add_item(discord.ui.Container(*kids, accent_colour=C_BLUE))

        b_fill = discord.ui.Button(label="Auto-Fill Team", emoji="🔄", style=discord.ButtonStyle.success)
        b_ps = discord.ui.Button(label="Playstyles", emoji="▶️", style=discord.ButtonStyle.primary)
        b_fill.callback, b_ps.callback = self._autofill, self._playstyles
        self.add_item(discord.ui.ActionRow(b_fill, b_ps))
        self.select = discord.ui.Select(
            placeholder=f"Formation: {data['form']}", min_values=1, max_values=1,
            options=[discord.SelectOption(label=k, description=", ".join(v["positions"]), default=(k == data["form"]))
                     for k, v in FORMATIONS.items()])
        self.select.callback = self._on_formation
        self.add_item(discord.ui.ActionRow(self.select))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your team — run `/teams` to open yours.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        try:
            for item in self.walk_children():
                if hasattr(item, "disabled"):
                    item.disabled = True
            if self.message:
                await self.message.edit(view=self)
        except Exception:
            pass

    async def _redraw(self, interaction: discord.Interaction, p: dict, note: str = ""):
        data, file = await _team_view_data(p, self.team_name, self.user_name, note, self.avatar_url)
        self.build(data, file is not None)
        await interaction.edit_original_response(view=self, attachments=[file] if file else [])

    def _load(self):
        p = get_player(str(self.user_id))
        return p, (p.get("teams") or {}).get(self.team_name)

    async def _autofill(self, interaction: discord.Interaction):
        await interaction.response.defer()
        p, t = self._load()
        if not t:
            await interaction.followup.send("❌ That team no longer exists. Run `/teams` again.", ephemeral=True)
            return
        t["slots"] = _autofill_slots(p, list(_fix_team(t, p)))
        save_player(str(self.user_id), p)
        await self._redraw(interaction, p, "🤖 Auto-filled with your best cards.")

    async def _playstyles(self, interaction: discord.Interaction):
        p, t = self._load()
        embed, view = _playstyle_open(self.user_id, p, self.team_name)
        if view is None:
            await interaction.response.send_message(embed, ephemeral=True)
            return
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    async def _on_formation(self, interaction: discord.Interaction):
        await interaction.response.defer()
        p, t = self._load()
        if not t:
            await interaction.followup.send("❌ That team no longer exists. Run `/teams` again.", ephemeral=True)
            return
        new_form = self.select.values[0]
        t["slots"] = _fix_team(t, p)
        if t.get("formation") != new_form:
            _remap_team_formation(t, p, new_form)
            save_player(str(self.user_id), p)
        await self._redraw(interaction, p)

async def _send_team_view(interaction, p: dict, team_name: str, note: str = ""):
    """Send the team screen as a follow-up (works for slash and `b` prefix commands)."""
    t = p["teams"][team_name]
    t["slots"] = _fix_team(t, p)
    _av = interaction.user.display_avatar.replace(format="png", size=128).url
    view = TeamView(interaction.user.id, team_name, interaction.user.display_name, t["formation"], _av)
    data, file = await _team_view_data(p, team_name, interaction.user.display_name, note, _av)
    view.build(data, file is not None)
    kw = {"view": view}
    if file:
        kw["file"] = file
    view.message = await interaction.followup.send(**kw)

# ─── Playstyle screen (/playstyle) ────────────────────────────────────────────
_STAT_LABEL = (("second", "Second Ball"), ("pass", "Pass"), ("counter", "Counter"),
               ("shoot", "Shooting"), ("drib", "Dribbling"))

def _arrow(v: float) -> str:
    return "⬆️" if v >= .15 else "↗️" if v >= .05 else "⬇️" if v <= -.15 else "↘️" if v <= -.05 else ""

def _card_style(p: dict, cid: int):
    ps = (p.get("playstyles") or {}).get(str(cid))
    return ps if _valid_style(CARDS[cid]["position"], ps) else None

def _playstyle_embed(p: dict, cid: int) -> "discord.Embed":
    c, cur = CARDS[cid], _card_style(p, cid)
    if cur:
        d = PLAYSTYLES[cur]
        lines = ["✅ **Playstyle set**", f"## {cur}", d["desc"], ""]
        lines += [f"{lab} {_arrow(d['mods'][k])}" for k, lab in _STAT_LABEL if _arrow(d["mods"].get(k, 0))]
        if d.get("note"):
            lines += ["", d["note"]]
    else:
        lines = ["⚪ **No playstyle set**", "## None", "No specific Playstyle. Balanced all around"]
    emb = discord.Embed(title=f"Playstyle for {c['name']}", description="\n".join(lines), color=C_BLUE)
    if str(c.get("image") or "").startswith("http"):
        emb.set_thumbnail(url=c["image"])
    emb.set_footer(text=f"{c['position']} · Playstyles change match results only — never OVR")
    return emb

class PlaystyleView(discord.ui.View):
    def __init__(self, user_id: int, team_name: str, cid: int, p: dict):
        super().__init__(timeout=300)
        self.user_id, self.team_name, self.cid = user_id, team_name, cid
        self._build(p)

    def _team_cids(self, p: dict) -> list:
        out = []
        for cid in ((p.get("teams") or {}).get(self.team_name) or {}).get("slots", {}).values():
            if cid in CARDS and cid not in out:
                out.append(cid)
        return out

    def _build(self, p: dict):
        self.clear_items()
        c, cur = CARDS[self.cid], _card_style(p, self.cid)
        opts = [discord.SelectOption(label="None", value="None", default=cur is None,
                                     description="No specific Playstyle. Balanced all around")]
        for n in _styles_for(c["position"]):
            opts.append(discord.SelectOption(label=n, value=n, default=(n == cur),
                                             description=PLAYSTYLES[n]["desc"][:100]))
        self.style_sel = discord.ui.Select(placeholder="Select Playstyle", options=opts, row=0)
        self.style_sel.callback = self._on_style
        popts = [discord.SelectOption(label=CARDS[x]["name"][:100], value=str(x), default=(x == self.cid),
                                      description=f"{CARDS[x]['position']} · {_card_style(p, x) or 'None'}")
                 for x in self._team_cids(p)]
        self.player_sel = discord.ui.Select(placeholder="Change Player", options=popts, row=1)
        self.player_sel.callback = self._on_player
        self.add_item(self.style_sel); self.add_item(self.player_sel)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your team — run `/playstyle` to open yours.", ephemeral=True)
            return False
        return True

    async def _on_style(self, interaction: discord.Interaction):
        uid = str(self.user_id); p = get_player(uid)
        val = self.style_sel.values[0]
        if self.cid not in p["cards"]:
            await interaction.response.send_message("❌ You no longer own that card.", ephemeral=True); return
        ps = p.setdefault("playstyles", {})
        if val == "None":
            ps.pop(str(self.cid), None)
        elif _valid_style(CARDS[self.cid]["position"], val):
            ps[str(self.cid)] = val
        save_player(uid, p)
        self._build(p)
        await interaction.response.edit_message(embed=_playstyle_embed(p, self.cid), view=self)

    async def _on_player(self, interaction: discord.Interaction):
        p = get_player(str(self.user_id))
        self.cid = int(self.player_sel.values[0])
        self._build(p)
        await interaction.response.edit_message(embed=_playstyle_embed(p, self.cid), view=self)

def _playstyle_open(user_id: int, p: dict, team_name: str = "", card_id: int = 0):
    """(embed, view) for the playstyle screen, or (error text, None)."""
    if not p.get("teams"):
        return "📭 You don't have a team yet. Use `/autoteam` first.", None
    team_name = team_name if team_name in p["teams"] else max(p["teams"], key=lambda n: team_total_ovr(p["teams"][n], p))
    t = p["teams"][team_name]; t["slots"] = _fix_team(t, p)
    cids = [c for c in t["slots"].values() if c in CARDS]
    if not cids:
        return "📭 Your team is empty — use **Auto-Fill Team** first.", None
    cid = card_id if card_id in cids else cids[0]
    return _playstyle_embed(p, cid), PlaystyleView(user_id, team_name, cid, p)

# ─── Playstyle FAQ (b teamstyle faq) ──────────────────────────────────────────
import re as _re
_FAQ_GROUPS = (("FW", "Forwards", "ST"), ("WG", "Wingers", "LW / RW / LM / RM"), ("MF", "Midfielders", "CM / CAM"),
               ("FB", "Full-backs", "LB / RB / LM / RM"), ("CB", "Centre-backs", "CB"))
_FAQ_ABBR = (("shoot", "Shooting"), ("pass", "Pass"), ("drib", "Dribbling"), ("counter", "Counter"), ("second", "Second Ball"))

def _faq_signed(v: float) -> str:
    return f"{v * 100 * PLAYSTYLE_POWER:+.0f}%".replace("-", "−")

def _faq_note(note: str) -> str:
    """Scale +/-N% strengths in a note by PLAYSTYLE_POWER (plain 'N% of the time' odds stay as they are)."""
    out = _re.sub(r"([+-])(\d+)%", lambda m: f"{m.group(1)}{int(m.group(2)) * PLAYSTYLE_POWER:g}%", note) if note else ""
    return _re.sub(r"-(?=\d)", "−", out)

def _faq_embed(page: int) -> "discord.Embed":
    if page == 0:
        emb = discord.Embed(title="🎭 Playstyles — How they work", color=C_BLUE, description=(
            "Every player can have **one playstyle**. The list you can pick from depends on his **position**.\n\n"
            "• They change **match results only** — never OVR.\n"
            f"• Strength right now: **×{PLAYSTYLE_POWER:g}** (the numbers in this guide already include it).\n"
            "• Set one with `b playstyle` or the **Playstyles** button on `b teams`.\n\n"
            "**What the stats mean**\n"
            "**Shooting** — his chance to score when he shoots\n"
            "**Pass** — how good the chances he creates are\n"
            "**Dribbling** — beating defenders (his shots and the chances he sets up)\n"
            "**Counter** — lowers the other team's goal chance; part of it counts for the whole team\n"
            "**Second Ball** — who ends up with the ball\n\n"
            "Use the menu below to see every playstyle's numbers."))
        return emb
    key, label, pos = _FAQ_GROUPS[page - 1]
    lines = []
    for n in STYLE_GROUPS[key]:
        d = PLAYSTYLES[n]
        stats = " · ".join(f"{lab} {_faq_signed(d['mods'][k])}" for k, lab in _FAQ_ABBR if d["mods"].get(k))
        lines.append(f"**{n}**" + (f" — {stats}" if stats else ""))
        if d.get("note"):
            lines.append(f"*{_faq_note(d['note'])}*")
    return discord.Embed(title=f"🎭 {label} ({pos})", description="\n".join(lines), color=C_BLUE)

class FaqView(discord.ui.View):
    def __init__(self, page: int = 0):
        super().__init__(timeout=600)
        opts = [discord.SelectOption(label="How playstyles work", value="0", default=(page == 0))]
        opts += [discord.SelectOption(label=f"{lab} ({pos})", value=str(i + 1), default=(page == i + 1))
                 for i, (_, lab, pos) in enumerate(_FAQ_GROUPS)]
        sel = discord.ui.Select(placeholder="Pick a position group", options=opts)
        sel.callback = self._on_pick
        self.sel = sel
        self.add_item(sel)

    async def _on_pick(self, interaction: discord.Interaction):
        page = int(self.sel.values[0])
        await interaction.response.edit_message(embed=_faq_embed(page), view=FaqView(page))

# ─── /playstyle  &  /teamstyle  (same screen; add "faq" for the guide) ────────
async def _playstyle_entry(interaction: discord.Interaction, option: str):
    option = (option or "").strip().lower()
    if option in ("faq", "help", "info", "guide", "stats"):
        await interaction.response.defer()
        await interaction.followup.send(embed=_faq_embed(0), view=FaqView(0))
        return
    uid = str(interaction.user.id)
    if uid not in load_data():
        await interaction.response.send_message("Use `/start` first!", ephemeral=True)
        return
    p = get_player(uid)
    embed, view = _playstyle_open(interaction.user.id, p, card_id=int(option) if option.isdigit() else 0)
    if view is None:
        await interaction.response.send_message(embed, ephemeral=True)
        return
    await interaction.response.defer()
    await interaction.followup.send(embed=embed, view=view)

@tree.command(name="playstyle", description="Give a player on your team a playstyle (type 'faq' for the guide)")
@app_commands.describe(option="Card ID of a player on your team, or 'faq' for what each playstyle gives")
async def slash_playstyle(interaction: discord.Interaction, option: str = ""):
    await _playstyle_entry(interaction, option)

@tree.command(name="teamstyle", description="Team playstyles — type 'faq' to see what each one gives")
@app_commands.describe(option="Card ID of a player on your team, or 'faq' for what each playstyle gives")
async def slash_teamstyle(interaction: discord.Interaction, option: str = ""):
    await _playstyle_entry(interaction, option)

# ─── /teams ───────────────────────────────────────────────────────────────────
@tree.command(name="teams", description="View your team on a pitch — change formation & auto-fill")
@app_commands.describe(team_name="Team to view (default: your strongest team)")
async def slash_teams(interaction: discord.Interaction, team_name: str = ""):
    uid = str(interaction.user.id)
    if uid not in load_data():
        await interaction.response.send_message("Use `/start` first!", ephemeral=True)
        return
    p = get_player(uid)
    if not p["teams"]:
        await interaction.response.send_message(
            "📭 No team yet. Use `/autoteam` to build one from your best cards.", ephemeral=True)
        return
    names = list(p["teams"])
    if team_name:
        q = team_name.strip().lower()
        chosen = next((n for n in names if n.lower() == q), None) or \
                 next((n for n in names if n.lower().startswith(q)), None)
        if not chosen:
            await interaction.response.send_message(
                f"❌ Team `{team_name}` not found. Your teams: {', '.join(f'`{n}`' for n in names)}",
                ephemeral=True)
            return
    else:
        chosen = max(names, key=lambda n: team_total_ovr(p["teams"][n], p))
    await interaction.response.defer()
    await _send_team_view(interaction, p, chosen)

@slash_teams.autocomplete("team_name")
async def _teams_autocomplete(interaction: discord.Interaction, current: str):
    data = load_data()
    teams = (data.get(str(interaction.user.id)) or {}).get("teams", {})
    cur = current.lower()
    return [app_commands.Choice(name=n[:100], value=n[:100]) for n in teams if cur in n.lower()][:25]

# ─── /teamview — classic text list of a team ─────────────────────────────────
def _team_slot_sids(p: dict, team: dict) -> dict:
    """{slot key: Collection ID} of the copy each slot plays (best stars, then lowest ID; a card used in
    two slots gets two different copies)."""
    used, out = set(), {}
    for key, cid in (team.get("slots") or {}).items():
        if not cid:
            continue
        mine = [sid for sid, c in (p.get("copies") or {}).items() if c == cid and sid not in used]
        if mine:
            sid = max(mine, key=lambda x: (get_copy_level(p, x), -_serial_num(x)))
            used.add(sid); out[key] = sid
    return out

@tree.command(name="teamview", description="Show a team as a list: formation, positions, slots, card IDs and Team ID")
@app_commands.describe(team_name="Team to show (default: your strongest team)")
async def slash_teamview(interaction: discord.Interaction, team_name: str = ""):
    uid = str(interaction.user.id)
    if uid not in load_data():
        await interaction.response.send_message("Use `/start` first!", ephemeral=True); return
    p = get_player(uid)
    if not p["teams"]:
        await interaction.response.send_message("📭 No team yet. Use `/autoteam` to build one.", ephemeral=True); return
    names = list(p["teams"])
    if team_name:
        q = team_name.strip().lower()
        chosen = next((n for n in names if n.lower() == q), None) or next((n for n in names if n.lower().startswith(q)), None)
        if not chosen:
            await interaction.response.send_message(
                f"❌ Team `{team_name}` not found. Your teams: {', '.join(f'`{n}`' for n in names)}", ephemeral=True); return
    else:
        chosen = max(names, key=lambda n: team_total_ovr(p["teams"][n], p))
    t = p["teams"][chosen]
    t["slots"] = _fix_team(t, p)
    form = t.get("formation", DEFAULT_FORMATION)
    lines = [f"**Team:** `{chosen}`", "",
             f"**Team Formation:** `{form}`",
             f"**Team Positions:** `{' • '.join(FORMATIONS[form]['positions'])}`", "",
             "**Cards in this team:**"]
    sids = _team_slot_sids(p, t)
    for i, (key, cid) in enumerate(t["slots"].items(), 1):
        pos = key.rstrip("0123456789")
        if cid and cid in CARDS:
            c = CARDS[cid]
            lines.append(f"**SLOT {i} AS** `{pos}` • `{c['name']}` • `{' | '.join(card_positions(c))}` • "
                         f"`RANK {slot_card_ovr(p, cid, key)}` • `ID {sids.get(key, '?')}`"
                         + (f" {star_bar(st)}" if (st := (get_copy_level(p, sids[key]) - 1 if key in sids else 0)) > 0 else ""))
        else:
            lines.append(f"**SLOT {i} AS** `{pos}` • *empty*")
    lines += ["", f"**Team ID:** {t.get('team_id', '—')}"]
    await interaction.response.send_message(embed=discord.Embed(description="\n".join(lines)[:4000], color=C_BLUE))

@slash_teamview.autocomplete("team_name")
async def _teamview_autocomplete(interaction: discord.Interaction, current: str):
    teams = (load_data().get(str(interaction.user.id)) or {}).get("teams", {})
    return [app_commands.Choice(name=n[:100], value=n[:100]) for n in teams if current.lower() in n.lower()][:25]

# ─── /arenateam ───────────────────────────────────────────────────────────────
# ─── /arenaprofile ────────────────────────────────────────────────────────────
# ─── /botstats ────────────────────────────────────────────────────────────────
import platform as _platform
import sys as _sys
_BOT_STARTED = _tm.time()

def _mem_info():
    """(process RSS MB, system used GB, system total GB, system %) — psutil if installed, else /proc."""
    try:
        import psutil
        vm = psutil.virtual_memory()
        return (psutil.Process().memory_info().rss / 1048576, vm.used / 2**30, vm.total / 2**30, vm.percent)
    except Exception:
        pass
    try:
        rss = int([l for l in open("/proc/self/status") if l.startswith("VmRSS")][0].split()[1]) / 1024
        mi = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo")}
        total = mi["MemTotal"] / 1048576
        used = (mi["MemTotal"] - mi.get("MemAvailable", mi["MemFree"])) / 1048576
        return rss, used, total, used / total * 100
    except Exception:
        return None

def _fmt_uptime(sec: float) -> str:
    sec = int(sec)
    d, r = divmod(sec, 86400); h, r = divmod(r, 3600); m, s = divmod(r, 60)
    return f"{d}d {h}h {m}m {s}s"

def _stat_block(rows) -> str:
    return "```\n" + "\n".join(f"{k:<12}{v}" for k, v in rows) + "\n```"

# ─── Top.gg voting: /vote + automatic coin reward via webhook ─────────────────
VOTE_REWARD   = 3000                       # coins per vote
VOTE_COOLDOWN = 12 * 3600                  # top.gg lets you vote every 12 hours
TOPGG_AUTH    = os.getenv("TOPGG_WEBHOOK_AUTH", "")          # the "Authorization" you set on top.gg
TOPGG_PORT    = int(os.getenv("TOPGG_WEBHOOK_PORT", "5000"))  # port the bot listens on
TOPGG_PATH    = os.getenv("TOPGG_WEBHOOK_PATH", "/topgg")     # URL path top.gg posts to
TOPGG_BOT_ID  = os.getenv("TOPGG_BOT_ID", "")                 # defaults to the bot's own ID
_vote_server_started = False

def _vote_url() -> str:
    return f"https://top.gg/bot/{TOPGG_BOT_ID or (bot.user.id if bot.user else '')}/vote"

async def _give_vote_reward(user_id: str) -> bool:
    data = load_data()
    if not isinstance(data.get(user_id), dict):
        return False                                  # hasn't used /start yet
    p = get_player(user_id)
    p["coins"] += VOTE_REWARD
    p["last_vote"] = int(_tm.time())
    p["votes"] = p.get("votes", 0) + 1
    save_player(user_id, p)
    try:
        u = bot.get_user(int(user_id)) or await bot.fetch_user(int(user_id))
        e = discord.Embed(title="Thanks for voting!",
                          description=f"You received **{VOTE_REWARD:,}** {COIN} for your vote on top.gg.\n"
                                      f"You can vote again <t:{int(_tm.time()) + VOTE_COOLDOWN}:R>.",
                          color=0x2ECC71)
        await u.send(embed=e)
    except Exception:
        pass                                          # DMs closed: the coins are still delivered
    return True

async def _topgg_webhook(request):
    from aiohttp import web
    if not TOPGG_AUTH or request.headers.get("Authorization", "") != TOPGG_AUTH:
        return web.Response(status=401, text="unauthorized")
    try:
        body = await request.json()
    except Exception:
        return web.Response(status=400, text="bad request")
    uid = str(body.get("user", ""))
    if body.get("type") == "test":
        print(f"[topgg] test webhook received for {uid}")
        return web.Response(status=200, text="ok")
    if uid.isdigit():
        ok = await _give_vote_reward(uid)
        print(f"[topgg] vote from {uid}: " + ("rewarded" if ok else "not registered (no /start)"))
    return web.Response(status=200, text="ok")

async def _start_vote_webhook():
    global _vote_server_started
    if _vote_server_started or not TOPGG_AUTH:
        if not TOPGG_AUTH:
            print("[topgg] TOPGG_WEBHOOK_AUTH not set — vote rewards are disabled")
        return
    from aiohttp import web
    app = web.Application()
    app.router.add_post(TOPGG_PATH, _topgg_webhook)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", TOPGG_PORT).start()
    _vote_server_started = True
    print(f"[topgg] vote webhook listening on :{TOPGG_PORT}{TOPGG_PATH}")

@tree.command(name="vote", description=f"Vote for the bot on top.gg and get {VOTE_REWARD:,} coins")
async def slash_vote(interaction: discord.Interaction):
    name = bot.user.name if bot.user else "the bot"
    e = discord.Embed(title=f"Vote for {name}!", description=f"Support {name} by voting on top.gg!",
                      color=0xED4245, timestamp=discord.utils.utcnow())
    e.add_field(name="\u200b",
                value=f"🎁 **Reward: {VOTE_REWARD:,} {COIN} per vote**\n⏰ **You can vote every 12 hours**\n\n"
                      f"👉 [**Click here to vote!**]({_vote_url()})", inline=False)
    last = (load_data().get(str(interaction.user.id)) or {}).get("last_vote", 0) if isinstance(load_data().get(str(interaction.user.id)), dict) else 0
    if last and _tm.time() < last + VOTE_COOLDOWN:
        e.add_field(name="\u200b", value=f"You can vote again <t:{int(last + VOTE_COOLDOWN)}:R>.", inline=False)
    e.set_footer(text="Coins are delivered automatically after voting!")
    try:
        e.set_thumbnail(url=bot.user.display_avatar.url)
    except Exception:
        pass
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Vote on top.gg", style=discord.ButtonStyle.link, url=_vote_url()))
    await interaction.response.send_message(embed=e, view=view)

@tree.command(name="botstats", description="Live bot health, load and game stats")
async def slash_botstats(interaction: discord.Interaction):
    await interaction.response.defer()
    ready = bot.is_ready()
    lat = bot.latency
    ping = f"{lat * 1000:.0f}ms" if lat == lat else "N/A"
    mem = _mem_info()
    try:
        load = f"{os.getloadavg()[0]:.2f} avg"
    except Exception:
        load = "N/A"
    system = [("Platform", f"{_platform.system().lower()} ({_platform.machine()})"),
              ("Runtime", f"Python {_platform.python_version()}"),
              ("discord.py", discord.__version__),
              ("PID", str(os.getpid()))]
    if mem:
        system += [("Memory", f"{mem[0]:.0f} MB RSS"), ("System RAM", f"{mem[1]:.1f} / {mem[2]:.1f} GB ({mem[3]:.0f}%)")]
    system.append(("CPU load", load))
    network = [("Status", "OPERATIONAL" if ready and (lat != lat or lat < 0.5) else "DEGRADED"),
               ("Gateway", "READY" if ready else "CONNECTING"),
               ("Ping", ping),
               ("Uptime", _fmt_uptime(_tm.time() - _BOT_STARTED))]
    guilds = bot.guilds
    cache = [("Servers", f"{len(guilds):,}"),
             ("Users", f"{len(bot.users):,}"),
             ("Members", f"{sum(g.member_count or 0 for g in guilds):,}"),
             ("Channels", f"{sum(len(g.channels) for g in guilds):,}"),
             ("Roles", f"{sum(len(g.roles) for g in guilds):,}")]
    data = load_data()
    game = [("Players", f"{sum(1 for v in data.values() if isinstance(v, dict)):,}"),
            ("Cards", f"{len(CARDS):,}"),
            ("Commands", f"{len(tree.get_commands()):,}")]
    try:
        with open(__file__, encoding="utf-8") as f:
            game.append(("Code lines", f"{sum(1 for _ in f):,}"))
    except Exception:
        pass
    e = discord.Embed(title="🤖 Bot Statistics", description="Live health, load and game stats", color=C_BLUE,
                      timestamp=discord.utils.utcnow())
    e.add_field(name="⚙️ System", value=_stat_block(system), inline=False)
    e.add_field(name="🌐 Network & Runtime", value=_stat_block(network), inline=False)
    e.add_field(name="🗄️ Cache", value=_stat_block(cache), inline=False)
    e.add_field(name="🎮 Game", value=_stat_block(game), inline=False)
    try:
        e.set_thumbnail(url=bot.user.display_avatar.url)
    except Exception:
        pass
    await interaction.followup.send(embed=e)

@tree.command(name="arenaprofile", description="View your Arena profile (rank, ELO, record) — or another player's")
@app_commands.describe(user="Player to look up (default: you)")
async def slash_arenaprofile(interaction: discord.Interaction, user: MemberOrUser = None):
    user = user or interaction.user
    uid  = str(user.id)
    data = load_data()
    p    = data.get(uid)
    if not isinstance(p, dict):
        await interaction.response.send_message(f"❌ **{user.name}** hasn't started yet.", ephemeral=True)
        return
    elo = int(p.get("arena_rp", ARENA_START_ELO))
    w, d, l = int(p.get("arena_wins", 0)), int(p.get("arena_draws", 0)), int(p.get("arena_losses", 0))
    n    = w + d + l
    rank = get_rank_info(elo)
    wr   = round(w / n * 100) if n else 0
    if n:                                           # position among everyone who has played Arena
        pos = 1 + sum(1 for ouid, o in data.items()
                      if isinstance(o, dict) and ouid != uid and not _is_banned(ouid)
                      and (int(o.get("arena_wins", 0)) + int(o.get("arena_draws", 0)) + int(o.get("arena_losses", 0))) > 0
                      and int(o.get("arena_rp", ARENA_START_ELO)) > elo)
        pos_txt = f"#{pos}"
    else:
        pos_txt = "--"
    e = discord.Embed(title=f"{rank['emoji']} Arena Profile - @{user.name}",
                      description="Your competitive performance in the Arena" if user == interaction.user
                                  else f"{user.name}'s competitive performance in the Arena",
                      color=0x2563eb)
    e.add_field(name=f"{rank['emoji']} {rank['name'].upper()}",
                value=(f"**{elo} ELO** • {pos_txt}\n"
                       f"{n} matches • {w}W  {d}D  {l}L\n"
                       f"{wr}% win rate\n"
                       f"Highest ELO: {max(int(p.get('arena_peak', elo)), elo)}"),
                inline=False)
    try:
        e.set_thumbnail(url=user.display_avatar.url)
    except Exception:
        pass
    await interaction.response.send_message(embed=e)

@tree.command(name="arenateam", description="Choose which team you use in Arena (leave blank to see it)")
@app_commands.describe(team_name="Team to use in Arena, or 'auto' to always use your strongest")
async def slash_arenateam(interaction: discord.Interaction, team_name: str = ""):
    uid = str(interaction.user.id)
    if uid not in load_data():
        await interaction.response.send_message("Use `/start` first!", ephemeral=True)
        return
    p = get_player(uid)
    if not p["teams"]:
        await interaction.response.send_message(
            "📭 No teams yet. Use `/autoteam` or `/createteam <name>`.", ephemeral=True)
        return
    names = list(p["teams"])

    def _line(n):
        t = p["teams"][n]
        t["slots"] = _fix_team(t)
        filled = sum(1 for c in t["slots"].values() if c)
        return f"**{n}** · {t.get('formation', '?')} · OVR **{team_total_ovr(t, p)}** · {filled}/{len(t['slots'])} filled"

    saved = p.get("arena_team")
    if not team_name:
        if saved in p["teams"]:
            cur = f"🏟️ Your Arena team: {_line(saved)}"
        else:
            best = max(names, key=lambda n: team_total_ovr(p["teams"][n], p))
            cur = f"🏟️ Arena team: **auto** (strongest) → {_line(best)}"
        await interaction.response.send_message(
            cur + "\nChange it with `/arenateam <team name>` · `/arenateam auto` to go back to automatic.",
            ephemeral=True)
        return

    q = team_name.strip().lower()
    if q == "auto":
        p.pop("arena_team", None)
        save_player(uid, p)
        await interaction.response.send_message("✅ Arena team set to **auto** — your strongest team is used.")
        return
    chosen = next((n for n in names if n.lower() == q), None) or \
             next((n for n in names if n.lower().startswith(q)), None)
    if not chosen:
        await interaction.response.send_message(
            f"❌ Team `{team_name}` not found. Your teams: {', '.join(f'`{n}`' for n in names)}",
            ephemeral=True)
        return
    p["arena_team"] = chosen
    save_player(uid, p)
    warn = ""
    t = p["teams"][chosen]
    if any(not c for c in _fix_team(t).values()):
        warn = "\n⚠️ This team has empty slots — fill them with `/setslot` for a stronger lineup."
    await interaction.response.send_message(f"✅ Arena team set!\n🏟️ {_line(chosen)}{warn}")

@slash_arenateam.autocomplete("team_name")
async def _arenateam_autocomplete(interaction: discord.Interaction, current: str):
    teams = (load_data().get(str(interaction.user.id)) or {}).get("teams", {})
    cur = current.lower()
    opts = ["auto"] + list(teams)
    return [app_commands.Choice(name=n[:100], value=n[:100]) for n in opts if cur in n.lower()][:25]

# ─── /renameteam ──────────────────────────────────────────────────────────────
@tree.command(name="renameteam", description="Change the name of your Arena team")
@app_commands.describe(new_name="New team name (max 32 characters)")
async def slash_renameteam(interaction: discord.Interaction, new_name: str):
    uid = str(interaction.user.id)
    if uid not in load_data():
        await interaction.response.send_message("Use `/start` first!", ephemeral=True)
        return
    p = get_player(uid)
    if not p["teams"]:
        await interaction.response.send_message(
            "📭 No teams yet. Use `/autoteam` or `/createteam <name>` first.", ephemeral=True)
        return
    new_name = " ".join(new_name.split())[:32]
    if not new_name:
        await interaction.response.send_message("❌ Give your team a name.", ephemeral=True)
        return
    if new_name.lower() == "auto":
        await interaction.response.send_message("❌ `auto` is reserved for `/arenateam` — pick another name.", ephemeral=True)
        return

    # the team that fights in Arena: your saved choice, else the strongest
    old = p.get("arena_team")
    if old not in p["teams"]:
        old = max(p["teams"], key=lambda n: team_total_ovr(p["teams"][n], p))
    if new_name == old:
        await interaction.response.send_message(f"ℹ️ Your team is already called **{old}**.", ephemeral=True)
        return
    if any(n.lower() == new_name.lower() for n in p["teams"] if n != old):
        await interaction.response.send_message(f"❌ You already have a team called **{new_name}**.", ephemeral=True)
        return

    # rename in place (keeps the team's position in the dict)
    p["teams"] = {(new_name if n == old else n): t for n, t in p["teams"].items()}
    if p.get("arena_team") == old:
        p["arena_team"] = new_name
    save_player(uid, p)
    await interaction.response.send_message(f"✅ Team renamed: **{old}** → **{new_name}**")

# ─── /formation ───────────────────────────────────────────────────────────────
def _remap_team_formation(team: dict, p: dict, new_form: str):
    """Switch a team to a new formation and re-seat its cards: same slot keeps its
    card, then best position match, then the strongest card left over."""
    keys = _slot_keys(FORMATIONS[new_form]["positions"])
    team["slots"] = _reseat(team.get("slots"), keys, lambda c: get_card_ovr(p, c))
    team["formation"] = new_form

@tree.command(name="formation", description="Change the formation of your strongest team")
@app_commands.describe(formation="New formation")
@app_commands.choices(formation=[app_commands.Choice(name=k, value=k) for k in FORMATIONS])
async def slash_formation(interaction: discord.Interaction, formation: str):
    uid = str(interaction.user.id)
    if uid not in load_data():
        await interaction.response.send_message("Use `/start` first!", ephemeral=True)
        return
    p = get_player(uid)
    if not p["teams"]:
        await interaction.response.send_message(
            "📭 No teams yet. Use `/autoteam` or `/createteam <name>`.", ephemeral=True)
        return
    if formation not in FORMATIONS:
        for k in FORMATIONS:
            if k.lower() == formation.lower() or k.lower().startswith(formation.lower()):
                formation = k
                break
        else:
            await interaction.response.send_message(
                f"❌ Unknown formation. Options: {', '.join(f'`{k}`' for k in FORMATIONS)}", ephemeral=True)
            return
    for _t in p["teams"].values():
        _t["slots"] = _fix_team(_t)
    name = max(p["teams"], key=lambda n: team_total_ovr(p["teams"][n], p))
    t = p["teams"][name]
    before = t.get("formation", DEFAULT_FORMATION)
    if before == formation:
        await interaction.response.send_message(
            f"ℹ️ **{name}** (your strongest team) already uses `{formation}`.", ephemeral=True)
        return
    await interaction.response.defer()
    _remap_team_formation(t, p, formation)
    save_player(uid, p)

    f = FORMATIONS[formation]
    msg = (f"✅ **{name}** (your strongest team): `{before}` → `{formation}`\n"
           f"⚔️ Attack ×{f['atk_bonus']:.2f}  ·  🛡️ Defense ×{f['def_bonus']:.2f}  ·  OVR **{team_total_ovr(t, p)}**")
    try:
        png = await render_team_image(t, interaction.user.display_name, f"{formation}",
                                      lambda cid: get_card_ovr(p, cid),
                                      interaction.user.display_avatar.replace(format="png", size=128).url,
                                      team_total_ovr(t, p))
        embed = discord.Embed(description=msg, color=C_BLUE)
        embed.set_image(url="attachment://team.png")
        await interaction.followup.send(embed=embed, file=discord.File(io.BytesIO(png), filename="team.png"))
    except Exception as e:
        print(f"[formation] pitch image failed: {type(e).__name__}: {e}")
        await interaction.followup.send(msg)

# ─── /createteam ──────────────────────────────────────────────────────────────
@tree.command(name="createteam", description="Create your team (one team per player)")
@app_commands.describe(team_name="Team name", formation="Formation (default Neutral 2)")
@app_commands.choices(formation=[app_commands.Choice(name=k, value=k) for k in FORMATIONS])
async def slash_createteam(interaction: discord.Interaction, team_name: str, formation: str = DEFAULT_FORMATION):
    uid = str(interaction.user.id)
    if uid not in load_data():
        await interaction.response.send_message("Use `/start` first!", ephemeral=True)
        return
    p = get_player(uid)
    if p["teams"]:
        have = next(iter(p["teams"]))
        await interaction.response.send_message(
            f"❌ You already have a team (**{have}**) — one team is enough.\n"
            f"Edit it with `/setslot`, change its formation with `/formation`, or rebuild it with `/autoteam`.",
            ephemeral=True)
        return
    if formation not in FORMATIONS:
        await interaction.response.send_message("❌ Unknown formation.", ephemeral=True)
        return
    t = {"formation": formation, "slots": {}, "team_id": str(uuid.uuid4())}
    t["slots"] = _fix_team(t)
    p["teams"][team_name] = t
    save_player(uid, p)
    await interaction.response.send_message(
        f"✅ Team **{team_name}** (`{formation}`) created. Fill it with `/setslot` or use `/autoteam`.")

# ─── /setslot ─────────────────────────────────────────────────────────────────
@tree.command(name="setslot", description="Put a card from your collection into a team slot (1-5)")
@app_commands.describe(slot="Slot number (1-5), as shown in /teamview", card_id="Collection ID of the card (0 to clear)",
                       team_name="Only needed if you have more than one team")
async def slash_setslot(interaction: discord.Interaction, slot: app_commands.Range[int, 1, 5], card_id: int, team_name: str = ""):
    uid = str(interaction.user.id)
    p = get_player(uid)
    if not p["teams"]:
        await interaction.response.send_message(
            "📭 You don't have a team yet. Use `/autoteam` or `/createteam <name>`.", ephemeral=True)
        return
    if not team_name:          # one team is enough: default to your (strongest) team
        team_name = max(p["teams"], key=lambda n: team_total_ovr(p["teams"][n], p))
    t = p["teams"].get(team_name)
    if not t:
        await interaction.response.send_message(f"❌ Team `{team_name}` not found. See `/teams`.", ephemeral=True)
        return
    t["slots"] = _fix_team(t)
    keys = list(t["slots"])
    if slot > len(keys):
        await interaction.response.send_message(f"❌ This team only has slots 1-{len(keys)}.", ephemeral=True)
        return
    key = keys[slot - 1]
    if card_id == 0:
        t["slots"][key] = None
    else:
        sid = _fmt_serial(card_id)
        cid = (p.get("copies") or {}).get(sid)            # Collection ID only (not the catalog ID)
        if cid not in CARDS:
            await interaction.response.send_message(
                f"❌ You don't have a card with Collection ID `{card_id}`. Check `/collection`.", ephemeral=True)
            return
        # a card can only be used once per team (even if you own several copies of it)
        if any(t["slots"].get(k) == cid for k in keys if k != key):
            await interaction.response.send_message(
                f"❌ **{CARDS[cid]['name']}** is already in another slot of this team — a card can only be used once.",
                ephemeral=True)
            return
        t["slots"][key] = cid
    save_player(uid, p)
    c = CARDS.get(t["slots"][key]) if t["slots"][key] else None
    await interaction.response.send_message(
        f"✅ Slot **{slot}** (`{key.rstrip('0123456789')}`) " + (f"→ **{c['name']}**" if c else "cleared") +
        f". **{team_name}** OVR: **{team_total_ovr(t, p)}**")

# ─── /deleteteam ──────────────────────────────────────────────────────────────
@tree.command(name="deleteteam", description="Delete one of your teams")
@app_commands.describe(team_name="Team name")
async def slash_deleteteam(interaction: discord.Interaction, team_name: str):
    uid = str(interaction.user.id)
    p = get_player(uid)
    if team_name not in p["teams"]:
        await interaction.response.send_message(f"❌ Team `{team_name}` not found.", ephemeral=True)
        return
    del p["teams"][team_name]
    save_player(uid, p)
    await interaction.response.send_message(f"🗑️ Team **{team_name}** deleted.", ephemeral=True)


# ─── /wipeteams  (OWNER ONLY) ────────────────────────────────────────────────
@tree.command(name="wipeteams", description="[OWNER] Delete the teams of ALL players")
@app_commands.describe(confirm="Set True to really delete every player's team data")
async def slash_wipeteams(interaction: discord.Interaction, confirm: bool = False):
    if interaction.user.id not in OWNER_IDS:
        await interaction.response.send_message("❌ Owner only command!", ephemeral=True)
        return
    if not confirm:
        await interaction.response.send_message(
            "⚠️ This deletes **every player's team** (cards stay safe). "
            "Run `/wipeteams confirm:True` to go ahead.", ephemeral=True)
        return
    data = load_data()
    if not data:
        await interaction.response.send_message("❌ No player data found.", ephemeral=True)
        return
    import shutil, time
    backup = f"{DATA_FILE}.bak-{int(time.time())}"
    try:
        shutil.copyfile(DATA_FILE, backup)
    except Exception as e:
        await interaction.response.send_message(f"❌ Couldn't make a backup ({type(e).__name__}) — nothing was deleted.", ephemeral=True)
        return
    players = teams = 0
    for pl in data.values():
        if not isinstance(pl, dict):
            continue
        n = len(pl.get("teams") or {})
        if n or pl.get("arena_team"):
            players += 1
        teams += n
        pl["teams"] = {}
        pl.pop("arena_team", None)
    save_data(data)
    await interaction.response.send_message(
        f"🗑️ Deleted **{teams}** team(s) from **{players}** player(s). Cards, coins and ranks are untouched.\n"
        f"Backup saved as `{os.path.basename(backup)}`. Players rebuild with `/autoteam`.")

# ══════════════════════════════════════════════════════════════════════════════
# SLOT MACHINE  —  /slots  (prefix: b slots · b spin)
# One free spin every SLOT_COOLDOWN seconds.  Wins pay coins or a card; bad luck pays nothing.
# Tune the odds / payouts here.  Coin payouts scale with DAILY_COINS from config.py.
# ══════════════════════════════════════════════════════════════════════════════
SLOT_COOLDOWN = 6 * 3600                      # seconds between spins
SLOT_SYMBOLS  = ["⚽", "🥅", "👟", "🧤", "🏆", "🃏", "💰", "7️⃣"]

# (outcome, chance %)  — adds up to 100
SLOT_OUTCOMES = [
    ("nothing", 55.0),   # three different symbols
    ("small",   20.0),   # a pair      -> a few coins
    ("medium",  10.0),   # ⚽⚽⚽       -> decent coins
    ("big",      4.0),   # 💰💰💰     -> big coins
    ("card",    10.0),   # 🃏🃏🃏     -> a card
    ("jackpot",  1.0),   # 7️⃣7️⃣7️⃣   -> a high-OVR card
]
# Coin payouts as a fraction (min, max) of DAILY_COINS
SLOT_COIN_RANGE = {"small": (0.10, 0.25), "medium": (0.50, 1.00), "big": (2.00, 3.00)}
# Card OVR tables (percent, each adds up to 100)
SLOT_CARD_ODDS    = [((65, 75), 50.0), ((76, 80), 30.0), ((81, 84), 15.0), ((85, 88), 5.0)]
SLOT_JACKPOT_ODDS = [((85, 88), 50.0), ((89, 92), 35.0), ((93, 97), 14.0), ((98, 99), 1.0)]

def _slot_roll():
    """-> (outcome, [sym, sym, sym]) — the reels always match the outcome."""
    outcome = random.choices([o for o, _ in SLOT_OUTCOMES], weights=[w for _, w in SLOT_OUTCOMES], k=1)[0]
    if outcome == "nothing":
        reels = random.sample(SLOT_SYMBOLS, 3)                      # three different symbols
    elif outcome == "small":
        a, b = random.sample(SLOT_SYMBOLS, 2)                       # a pair + one odd symbol
        reels = [a, a, b]
        random.shuffle(reels)
    else:
        sym = {"medium": "⚽", "big": "💰", "card": "🃏", "jackpot": "7️⃣"}[outcome]
        reels = [sym, sym, sym]
    return outcome, reels

@tree.command(name="slots", description="Spin the slot machine — win coins, a card, or nothing if you're unlucky")
async def slash_slots(interaction: discord.Interaction):
    import time
    uid = str(interaction.user.id)
    if uid not in load_data():
        await interaction.response.send_message("Use `/start` first!", ephemeral=True)
        return
    p   = get_player(uid)
    now = time.time()
    last = p.get("last_slots", 0)
    if now - last < SLOT_COOLDOWN:
        ts = int(last + SLOT_COOLDOWN)
        await interaction.response.send_message(f"🎰 The slot machine is cooling down — spin again <t:{ts}:R>.", ephemeral=True)
        return

    outcome, reels = _slot_roll()
    reel_line = "  ┃  ".join(reels)
    p["last_slots"] = now
    next_ts = int(now + SLOT_COOLDOWN)

    # ── Card win / jackpot ────────────────────────────────────────────────────
    if outcome in ("card", "jackpot"):
        cid = _pull_from_tiers(SLOT_JACKPOT_ODDS if outcome == "jackpot" else SLOT_CARD_ODDS)
        p["cards"].append(cid)
        save_player(uid, p)
        label = "JACKPOT!" if outcome == "jackpot" else "Card win!"
        view = ClaimCardView(interaction.user, cid, _newest_copy_sid(p, cid), "slot machine win",
                             footer=f"🎰 {reel_line}  ·  {label}  ·  Spin again in {SLOT_COOLDOWN // 3600}h  ·  Blue Lock TCG")
        await send_claim_card(interaction, view)
        return

    # ── Coins / nothing ───────────────────────────────────────────────────────
    if outcome == "nothing":
        save_player(uid, p)
        embed = discord.Embed(title="🎰 Slot Machine", color=0x1E3A8A,
                              description=f"## ┃  {reel_line}  ┃\n**No luck this time.** Nothing won.")
        embed.add_field(name="Next spin", value=f"<t:{next_ts}:R>", inline=False)
    else:
        lo, hi = SLOT_COIN_RANGE[outcome]
        prize = max(1, int(DAILY_COINS * random.uniform(lo, hi)))
        p["coins"] = p.get("coins", 0) + prize
        save_player(uid, p)
        title = {"small": "Small win!", "medium": "Nice win!", "big": "Big win!"}[outcome]
        embed = discord.Embed(title="🎰 Slot Machine", color=0x1E3A8A,
                              description=f"## ┃  {reel_line}  ┃\n**{title}**")
        embed.add_field(name=f"{COIN} Won", value=f"```+{prize:,}```", inline=True)
        embed.add_field(name="💰 Balance", value=f"```{p['coins']:,}```", inline=True)
        embed.add_field(name="Next spin", value=f"<t:{next_ts}:R>", inline=False)
    embed.set_footer(text="Blue Lock TCG  ·  Feeling lucky?")
    await interaction.response.send_message(embed=embed)

# ─── /cooldowns  (prefix: b cd) ──────────────────────────────────────────────
def _fmt_clock(seconds: float) -> str:
    """19:20:56  or  2 days, 17:30:59"""
    seconds = max(0, int(seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, sec = divmod(rem, 60)
    clock = f"{h:02}:{m:02}:{sec:02}"
    if d:
        return f"{d} day{'s' if d != 1 else ''}, {clock}"
    return clock

@tree.command(name="cooldowns", description="Check your hourly / daily / weekly claim cooldowns")
async def slash_cooldowns(interaction: discord.Interaction):
    import time, datetime
    uid = str(interaction.user.id)
    if uid not in load_data():
        await interaction.response.send_message("Use `/start` first!", ephemeral=True)
        return
    p   = get_player(uid)
    now = time.time()

    d_start, d_end = _freebie_period("daily", now)
    w_start, w_end = _freebie_period("weekly", now)
    # (icon, label, seconds left)  — claim is hourly, daily/weekly reset at a fixed UTC time
    rows = [
        ("⏱️", "Hourly",     3600 - (now - p.get("last_claim", 0))),
        ("📆", "Daily",       86400 - (now - p.get("last_daily", 0))),
        ("🎴", "Claim Daily",  (d_end - now) if p.get("last_dailycard", 0) >= d_start else 0),
        ("🗓️", "Claim Weekly",  (w_end - now) if p.get("last_weekly", 0) >= w_start else 0),
        ("🎰", "Slots",        SLOT_COOLDOWN - (now - p.get("last_slots", 0))),
    ]

    # Vertical layout: one block per cooldown — name, status badge, then when it is available.
    # <t:...> timestamps render in each player's own timezone.
    embed = discord.Embed(
        title=f"COOLDOWNS — {interaction.user.display_name}",
        color=0x1E3A8A,   # dark blue
    )
    for icon, label, left in rows:
        if left <= 0:
            value = "🟢 **Ready**\nAvailable now"
        else:
            ts = int(now + left)
            value = f"🟠 **On Cooldown**\nAvailable <t:{ts}:R>"
        embed.add_field(name=f"{icon} {label}", value=value + "\n\u200b", inline=False)
    await interaction.response.send_message(embed=embed)

# ─── /multi-sell ──────────────────────────────────────────────────────────────
# Sell every copy whose OVR is inside [min_rank, max_rank] straight to the bot.
# Paid at MULTISELL_RATE x the card's OVR value (OVR_VALUES) so selling can never
# out-earn pulling.  Never sells: the copy your teams play (T) or any copy with stars.
MULTISELL_RATE = 0.5

def _team_best_copies(p: dict) -> set:
    """Serials of the copies your teams actually play (best copy of each card used in a team)."""
    used = set()
    for t in (p.get("teams") or {}).values():
        if isinstance(t, dict):
            used.update(c for c in (t.get("slots") or {}).values() if c)
    best = {}
    for sid, cid in (p.get("copies") or {}).items():
        if cid in used:
            cur = best.get(cid)
            if cur is None or get_copy_level(p, sid) > get_copy_level(p, cur):
                best[cid] = sid
    return set(best.values())

def _ms_candidates(p: dict, lo: int, hi: int):
    """-> (sellable [(sid, cid, price)], skipped_in_team, skipped_starred)."""
    keep = _team_best_copies(p)
    sell, in_team, starred = [], 0, 0
    for sid, cid in (p.get("copies") or {}).items():
        if cid not in CARDS or not (lo <= get_copy_ovr(p, sid, cid) <= hi):
            continue
        if sid in keep:
            in_team += 1
        elif get_copy_level(p, sid) > 1:
            starred += 1
        else:
            sell.append((sid, cid, int(market_price(CARDS[cid]) * MULTISELL_RATE)))
    sell.sort(key=lambda r: _serial_num(r[0]))
    return sell, in_team, starred

def _session_expired_embed():
    e = discord.Embed(title="Session Expired ⌛",
                      description="This session has expired. Please run the command again to continue.",
                      color=C_GRAY)
    e.set_footer(text="Expired due to inactivity.")
    return e

class MultiSellView(discord.ui.View):
    def __init__(self, user_id: int, lo: int, hi: int, sids: list):
        super().__init__(timeout=60)
        self.user_id, self.lo, self.hi, self.sids = user_id, lo, hi, set(sids)
        self.message = None
        self.done = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your sale.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.done or self.message is None:
            return
        try:
            await self.message.edit(embed=_session_expired_embed(), view=None)
        except Exception:
            pass

    @discord.ui.button(label="Confirm sale", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = str(interaction.user.id)
        p, _ = get_player_copies(uid)                       # fresh state; no awaits until saved
        sell, _, _ = _ms_candidates(p, self.lo, self.hi)
        if {s for s, _, _ in sell} != self.sids:
            self.done = True; self.stop()
            await interaction.response.edit_message(
                embed=discord.Embed(title="Collection changed",
                                    description="Your cards changed since the preview. Run the command again.",
                                    color=C_RED), view=None)
            return
        total = 0
        for sid, cid, price in sell:
            p["copies"].pop(sid, None)
            (p.get("copy_levels") or {}).pop(sid, None)
            if cid in p["cards"]:
                p["cards"].remove(cid)
            total += price
        p["coins"] = p.get("coins", 0) + total
        save_player(uid, p)
        self.done = True; self.stop()
        e = discord.Embed(title="Cards sold",
                          description=f"Sold **{len(sell)}** cards (rank {self.lo}-{self.hi}) for {COIN} **{total:,}**.\n"
                                      f"New balance: {COIN} `{p['coins']:,}`",
                          color=C_GREEN)
        await interaction.response.edit_message(embed=e, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.done = True; self.stop()
        await interaction.response.edit_message(
            embed=discord.Embed(title="Sale cancelled", description="No cards were sold.", color=C_GRAY), view=None)

@tree.command(name="multi-sell", description="Sell all your cards between two ranks (OVR) to the bot")
@app_commands.describe(min_rank="Lowest card rank (OVR) to sell", max_rank="Highest card rank (OVR) to sell")
async def slash_multisell(interaction: discord.Interaction, min_rank: int, max_rank: int):
    uid = str(interaction.user.id)
    if uid not in load_data():
        await interaction.response.send_message("Use `/start` first!", ephemeral=True)
        return
    if min_rank > max_rank:
        await interaction.response.send_message("❌ `min_rank` can't be higher than `max_rank`.", ephemeral=True)
        return
    p, _ = get_player_copies(uid)
    sell, in_team, starred = _ms_candidates(p, min_rank, max_rank)
    if not sell:
        extra = ""
        if in_team or starred:
            extra = f"\nSkipped: **{in_team}** in your teams, **{starred}** with stars."
        await interaction.response.send_message(f"No sellable cards between rank **{min_rank}** and **{max_rank}**.{extra}", ephemeral=True)
        return
    by_o = {}
    for _, cid, price in sell:
        o = CARDS[cid]["ovr"]
        n, tot = by_o.get(o, (0, 0))
        by_o[o] = (n + 1, tot + price)
    lines = [f"**{n}** × OVR {o} — {COIN} `{t:,}`" for o, (n, t) in sorted(by_o.items(), reverse=True)[:25]]
    total = sum(pr for _, _, pr in sell)
    e = discord.Embed(title="Multi-sell",
                      description=f"Cards ranked **{min_rank}-{max_rank}**\n\n" + "\n".join(lines) +
                                  f"\n\n**{len(sell)}** cards for {COIN} **{total:,}**",
                      color=C_ORANGE)
    notes = [f"Paid at {int(MULTISELL_RATE * 100)}% of market price."]
    if in_team or starred:
        notes.append(f"Skipped {in_team} in teams and {starred} with stars.")
    e.set_footer(text=" ".join(notes) + " Confirm within 60s.")
    view = MultiSellView(interaction.user.id, min_rank, max_rank, [s for s, _, _ in sell])
    await interaction.response.send_message(embed=e, view=view)
    try:
        view.message = await interaction.original_response()
    except Exception:
        pass

# ─── /teamadd · /teamremove ───────────────────────────────────────────────────
def _team_pick(p: dict, team_name: str):
    if not p.get("teams"):
        return None, "", "📭 You don't have a team yet. Use `/autoteam` or `/createteam <name>`."
    if not team_name:
        team_name = max(p["teams"], key=lambda n: team_total_ovr(p["teams"][n], p))
    t = p["teams"].get(team_name)
    if not t:
        return None, "", f"❌ Team `{team_name}` not found. See `/teams`."
    t["slots"] = _fix_team(t)
    return t, team_name, None

def _team_slot_embed(text: str, team_name: str, t: dict, p: dict, card: dict):
    e = discord.Embed(title=f"Team: {team_name}", description=text, color=C_BLUE)
    if card and has_card_image(card):
        e.set_thumbnail(url=card["image"])
    e.set_footer(text=f"Team OVR: {team_total_ovr(t, p)}")
    return e

@tree.command(name="teamadd", description="Add a card to a team slot")
@app_commands.describe(slot="Slot, e.g. ST, CB, CB2", card_id="Card ID", team_name="Only needed if you have more than one team")
async def slash_teamadd(interaction: discord.Interaction, slot: str, card_id: int, team_name: str = ""):
    uid = str(interaction.user.id)
    p, _ = get_player_copies(uid)
    t, team_name, err = _team_pick(p, team_name)
    if err:
        await interaction.response.send_message(err, ephemeral=True); return
    hit = _resolve_copy(p, str(card_id))                 # Collection ID or catalog ID
    if hit:
        card_id = hit[1]
    if card_id not in CARDS or card_id not in p["cards"]:
        await interaction.response.send_message(f"❌ You don't own card `{card_id}`.", ephemeral=True); return
    slot = slot.upper()
    if slot not in t["slots"]:
        matches = [k for k in t["slots"] if _slot_pos(k) == slot]
        if not matches:
            await interaction.response.send_message(f"❌ Slots: {', '.join(f'`{k}`' for k in t['slots'])}", ephemeral=True); return
        slot = next((k for k in matches if not t["slots"][k]), matches[0])
    used = sum(1 for k, v in t["slots"].items() if v == card_id and k != slot)
    if used >= p["cards"].count(card_id):
        await interaction.response.send_message("❌ You've no spare copy of that card for this team.", ephemeral=True); return
    t["slots"][slot] = card_id
    save_player(uid, p)
    card = CARDS[card_id]
    num = list(t["slots"]).index(slot) + 1
    e = _team_slot_embed(f"✅ Added Card `{card['name']}` to `{team_name}` in slot `{num}` as `{_slot_pos(slot)}`.",
                         team_name, t, p, card)
    await interaction.response.send_message(embed=e)

@tree.command(name="teamremove", description="Remove a card from a team slot")
@app_commands.describe(slot="Slot, e.g. ST, CB, CB2", team_name="Only needed if you have more than one team")
async def slash_teamremove(interaction: discord.Interaction, slot: str, team_name: str = ""):
    uid = str(interaction.user.id)
    p, _ = get_player_copies(uid)
    t, team_name, err = _team_pick(p, team_name)
    if err:
        await interaction.response.send_message(err, ephemeral=True); return
    slot = slot.upper()
    if slot not in t["slots"]:
        matches = [k for k in t["slots"] if _slot_pos(k) == slot]
        if not matches:
            await interaction.response.send_message(f"❌ Slots: {', '.join(f'`{k}`' for k in t['slots'])}", ephemeral=True); return
        slot = next((k for k in matches if t["slots"][k]), matches[0])
    cid = t["slots"].get(slot)
    if not cid or cid not in CARDS:
        await interaction.response.send_message(f"❌ Slot `{slot}` is already empty.", ephemeral=True); return
    t["slots"][slot] = None
    save_player(uid, p)
    card = CARDS[cid]
    num = list(t["slots"]).index(slot) + 1
    e = _team_slot_embed(f"✅ Removed Card `{card['name']}` from `{team_name}` from slot `{num}`.",
                         team_name, t, p, card)
    await interaction.response.send_message(embed=e)

# ─── /ban · /unban · /banlist  (OWNER ONLY) ──────────────────────────────────
# Banned players can't use any slash or "b ..." command.  Stored in banned_users.json
# (separate from player data, so it survives wipes and works for players with no save yet).
BANS_FILE = "banned_users.json"

def _load_bans() -> dict:
    if _dbstore.ENABLED:
        return _dbstore.get_json("banned_users", {})
    try:
        with open(BANS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}

_BANS: dict = _load_bans()          # str(user_id) -> {"reason", "by", "at"}

def _is_banned(user_id) -> bool:
    return str(user_id) in _BANS and user_id not in OWNER_IDS

def _ban_text(user_id) -> str:
    b = _BANS.get(str(user_id), {})
    reason = b.get("reason") or "No reason given"
    return f"🚫 You are banned from Blue Lock TCG.\n**Reason:** {reason}"

async def _ban_gate(interaction: discord.Interaction) -> bool:
    """Runs before every slash command."""
    if not _is_banned(interaction.user.id):
        return True
    try:
        await interaction.response.send_message(_ban_text(interaction.user.id), ephemeral=True)
    except Exception:
        pass
    return False

tree.interaction_check = _ban_gate

@tree.error
async def _tree_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        return                                  # banned users were already told by _ban_gate
    import traceback
    traceback.print_exception(type(error), error, error.__traceback__)

@tree.command(name="ban", description="[OWNER] Ban a player from using the bot")
@app_commands.describe(user="Player to ban", reason="Why (shown to the player)")
async def slash_ban(interaction: discord.Interaction, user: discord.User, reason: str = ""):
    if interaction.user.id not in OWNER_IDS:
        await interaction.response.send_message("❌ Owner only command!", ephemeral=True)
        return
    if user.id in OWNER_IDS or user.bot:
        await interaction.response.send_message("❌ You can't ban an owner or a bot.", ephemeral=True)
        return
    if str(user.id) in _BANS:
        await interaction.response.send_message(f"⚠️ **{user}** is already banned.", ephemeral=True)
        return
    import time as _t
    _BANS[str(user.id)] = {"reason": reason.strip(), "by": interaction.user.id, "at": int(_t.time())}
    if _dbstore.ENABLED:
        _dbstore.set_json("banned_users", _BANS)
    else:
        _atomic_dump(BANS_FILE, _BANS)
    e = discord.Embed(title="🔨 Player banned", color=C_RED,
                      description=f"{user.mention} (`{user.id}`) can no longer use the bot.")
    e.add_field(name="Reason", value=reason.strip() or "No reason given", inline=False)
    await interaction.response.send_message(embed=e)

@tree.command(name="unban", description="[OWNER] Let a banned player use the bot again")
@app_commands.describe(user="Player to unban")
async def slash_unban(interaction: discord.Interaction, user: discord.User):
    if interaction.user.id not in OWNER_IDS:
        await interaction.response.send_message("❌ Owner only command!", ephemeral=True)
        return
    if _BANS.pop(str(user.id), None) is None:
        await interaction.response.send_message(f"⚠️ **{user}** isn't banned.", ephemeral=True)
        return
    if _dbstore.ENABLED:
        _dbstore.set_json("banned_users", _BANS)
    else:
        _atomic_dump(BANS_FILE, _BANS)
    await interaction.response.send_message(embed=discord.Embed(
        title="✅ Player unbanned", color=C_GREEN,
        description=f"{user.mention} (`{user.id}`) can use the bot again."))

@tree.command(name="banlist", description="[OWNER] Show all banned players")
async def slash_banlist(interaction: discord.Interaction):
    if interaction.user.id not in OWNER_IDS:
        await interaction.response.send_message("❌ Owner only command!", ephemeral=True)
        return
    if not _BANS:
        await interaction.response.send_message("No one is banned.", ephemeral=True)
        return
    lines = [f"<@{uid}> (`{uid}`) — {b.get('reason') or 'No reason given'}" for uid, b in list(_BANS.items())[:40]]
    e = discord.Embed(title=f"🔨 Banned players ({len(_BANS)})", description="\n".join(lines), color=C_RED)
    await interaction.response.send_message(embed=e, ephemeral=True)

# ── Owner-only Arena balance tester ──────────────────────────────────────────
@tree.command(name="arena-test", description="[ADMIN] Monte Carlo test of Arena win/draw probabilities")
@app_commands.describe(
    stronger_ovr="Higher team total OVR",
    weaker_ovr="Lower team total OVR",
    tactical_modifier="Optional tactical edge for the stronger team (-8 to +8)",
)
async def slash_arena_test(
    interaction: discord.Interaction,
    stronger_ovr: app_commands.Range[int, 1, 2000],
    weaker_ovr: app_commands.Range[int, 1, 2000],
    tactical_modifier: app_commands.Range[float, -8.0, 8.0] = 0.0,
):
    if interaction.user.id not in OWNER_IDS:
        await interaction.response.send_message("❌ Owner-only command.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)

    if stronger_ovr < weaker_ovr:
        stronger_ovr, weaker_ovr = weaker_ovr, stronger_ovr
        tactical_modifier = -tactical_modifier

    odds = arena_match_probabilities(stronger_ovr, weaker_ovr, tactical_modifier)
    simulations = 10_000
    wins_stronger = wins_weaker = draws = 0
    for _ in range(simulations):
        roll = random.random()
        if roll < odds["home_win"]:
            wins_stronger += 1
        elif roll < odds["home_win"] + odds["away_win"]:
            wins_weaker += 1
        else:
            draws += 1

    pct = lambda n: 100.0 * n / simulations
    embed = discord.Embed(
        title="⚖️ Arena Balance Test",
        description=(f"**Stronger Team OVR:** `{stronger_ovr}`\n"
                     f"**Weaker Team OVR:** `{weaker_ovr}`\n"
                     f"**Base OVR Difference:** `{stronger_ovr - weaker_ovr:+}`\n"
                     f"**Tactical Modifier:** `{tactical_modifier:+.2f}`\n"
                     f"**Effective OVR Difference:** `{odds['effective_gap']:+.2f}`\n\n"
                     f"**Expected Probabilities**\n"
                     f"🟩 Stronger team: **{odds['home_win'] * 100:.2f}%**\n"
                     f"🟥 Weaker team: **{odds['away_win'] * 100:.2f}%**\n"
                     f"⚖️ Draw: **{odds['draw'] * 100:.2f}%**\n\n"
                     f"**10,000 Monte Carlo Simulations**\n"
                     f"🟩 Stronger wins: **{wins_stronger:,}** ({pct(wins_stronger):.2f}%)\n"
                     f"🟥 Weaker wins: **{wins_weaker:,}** ({pct(wins_weaker):.2f}%)\n"
                     f"⚖️ Draws: **{draws:,}** ({pct(draws):.2f}%)"),
        color=C_BLUE,
    )
    embed.set_footer(text="Admin test · Probability model validation · No player data or ELO changed")
    await interaction.followup.send(embed=embed, ephemeral=True)


# ══════════════════════════════════════════════════════════════════════════════
# OWNER-ONLY ADMIN MANAGEMENT
#   /additem · /removeitem · /addcard · /removeusercard · /addcoins · /removecoins
#   /setcoins · /inventory · /clearinventory
#
# Everything here edits the EXISTING player save (player_data.json) through load_data /
# get_player_copies / save_player, so it uses the same economy and collection as the rest of
# the bot:   coins -> p["coins"]      cards -> p["cards"] (+ copies / copy_levels serials)
#            items -> p["novice_packs"] (stackable) and p["frames"] (unique season frames)
# Only OWNER_IDS can run these. They are slash-only, every result is ephemeral, and every
# change is posted to ADMIN_LOG_CHANNEL_ID (config.py).
# NOTE: /removecard already exists (it deletes a card from the whole game), so the
#       "take a card from one player" command is called /removeusercard.
# ══════════════════════════════════════════════════════════════════════════════
ADMIN_SLASH_ONLY = {
    "additem", "removeitem", "addcard", "removeusercard", "addcoins", "removecoins",
    "setcoins", "inventory", "clearinventory",
}

async def _admin_begin(interaction: discord.Interaction, user):
    """Owner check -> defer (ephemeral) -> validate + load the target's profile.
    Returns (uid, player) or None when it already answered with an error."""
    if interaction.user.id not in OWNER_IDS:
        await interaction.response.send_message("❌ Owner only command!", ephemeral=True)
        return None
    await interaction.response.defer(ephemeral=True)
    if user.bot:
        await interaction.followup.send("❌ Bots don't have player profiles.", ephemeral=True)
        return None
    uid = str(user.id)
    if uid not in load_data():
        await interaction.followup.send(
            f"❌ **{user.display_name}** has no profile yet — they need to run `/start` first.", ephemeral=True)
        return None
    p, _ = get_player_copies(uid)
    return uid, p

async def _admin_log(interaction: discord.Interaction, action: str, target, lines: list) -> bool:
    """Post a transaction log to ADMIN_LOG_CHANNEL_ID. Returns True if it was posted."""
    if not ADMIN_LOG_CHANNEL_ID:
        return False
    try:
        ch = bot.get_channel(ADMIN_LOG_CHANNEL_ID) or await bot.fetch_channel(ADMIN_LOG_CHANNEL_ID)
        e = discord.Embed(title=f"🛠️ Admin · {action}", description="\n".join(lines)[:4000],
                          color=C_ORANGE, timestamp=discord.utils.utcnow())
        e.add_field(name="Admin",  value=f"{interaction.user.mention} (`{interaction.user.id}`)", inline=True)
        e.add_field(name="Player", value=f"{target.mention} (`{target.id}`)", inline=True)
        await ch.send(embed=e, allowed_mentions=discord.AllowedMentions.none())
        return True
    except Exception as ex:
        print(f"[admin-log] couldn't post to channel {ADMIN_LOG_CHANNEL_ID}: {type(ex).__name__}: {ex}")
        return False

def _admin_result_embed(title: str, target, lines: list, logged: bool, color=C_GREEN):
    e = discord.Embed(title=title, description=f"**Player:** {target.mention}\n" + "\n".join(lines), color=color)
    e.set_footer(text="📝 Logged to the admin log channel" if logged else
                 "⚠️ Not logged — set ADMIN_LOG_CHANNEL_ID in config.py (and let the bot post there)")
    return e

async def _admin_done(interaction: discord.Interaction, title: str, action: str, target, lines: list):
    logged = await _admin_log(interaction, action, target, lines)
    await interaction.followup.send(embed=_admin_result_embed(title, target, lines, logged), ephemeral=True)

# ── Lookups ───────────────────────────────────────────────────────────────────
def _admin_resolve_card(text: str):
    """'12' / '#12' / 'Isagi' -> (card_id, None) or (None, error message)."""
    t = (text or "").strip().lstrip("#")
    if t.isdigit():
        cid = int(t)
        return (cid, None) if cid in CARDS else (None, f"❌ Card ID `{cid}` doesn't exist.")
    low = t.lower()
    exact = [cid for cid, c in CARDS.items() if c["name"].lower() == low]
    if len(exact) == 1:
        return exact[0], None
    part = [cid for cid, c in CARDS.items() if low and low in c["name"].lower()]
    if len(part) == 1:
        return part[0], None
    if not part:
        return None, f"❌ No card matches `{text}`."
    names = ", ".join(f"{CARDS[c]['name']} (#{c})" for c in part[:8])
    return None, f"❌ `{text}` matches several cards: {names}. Pick one from the list."

def _admin_card_label(cid: int) -> str:
    c = CARDS[cid]
    return f"**{c['name']}** (#{cid} · OVR {c['ovr']})"

def _admin_item_catalog() -> dict:
    """Items that really exist in this bot: Free Novice Packs (stackable) and Season Frames (unique)."""
    cat = {"novice_pack": {"label": f"{PACKS['novice']['emoji']} Free Novice Pack", "kind": "counter", "field": "novice_packs"}}
    for r in SEASON_REWARDS.values():
        f = r.get("frame")
        if f:
            cat[f] = {"label": f, "kind": "unique", "field": "frames"}
    return cat

def _admin_resolve_item(text: str):
    cat = _admin_item_catalog()
    t = (text or "").strip()
    if t in cat:
        return t, cat[t], None
    low = t.lower()
    hits = [k for k, v in cat.items() if low and (low in v["label"].lower() or low in k.lower())]
    if len(hits) == 1:
        return hits[0], cat[hits[0]], None
    listing = ", ".join(v["label"] for v in cat.values())
    return None, None, f"❌ Unknown item `{text}`. Available items: {listing}"

def _admin_item_count(p: dict, key: str, info: dict) -> int:
    if info["kind"] == "counter":
        try:
            return max(0, int(p.get(info["field"], 0) or 0))
        except (TypeError, ValueError):
            return 0
    return 1 if key in (p.get("frames") or []) else 0

def _admin_coins(p: dict) -> int:
    try:
        return int(p.get("coins", 0) or 0)
    except (TypeError, ValueError):
        return 0

def _admin_clean_teams(p: dict) -> int:
    """Empty any team slot whose card the player no longer owns. Returns how many slots were emptied."""
    owned, n = set(p.get("cards") or []), 0
    for t in (p.get("teams") or {}).values():
        if isinstance(t, dict) and isinstance(t.get("slots"), dict):
            for k, v in list(t["slots"].items()):
                if v and v not in owned:
                    t["slots"][k] = None
                    n += 1
    return n

def _admin_take_copies(p: dict, cid: int, n: int) -> list:
    """Remove n copies of a card (weakest / newest first, same order /rankup sacrifices).
    Returns the removed [(serial, stars)]."""
    _sync_copies(p)
    mine = sorted((sid for sid, c in p["copies"].items() if c == cid),
                  key=lambda s: (get_copy_level(p, s), -_serial_num(s)))
    taken = []
    for sid in mine[:n]:
        taken.append((sid, get_copy_level(p, sid) - 1))
        p["copies"].pop(sid, None)
        (p.get("copy_levels") or {}).pop(sid, None)
        p["cards"].remove(cid)
    return taken

# ── Autocomplete (owners only) ────────────────────────────────────────────────
async def _admin_card_autocomplete(interaction: discord.Interaction, current: str):
    if interaction.user.id not in OWNER_IDS:
        return []
    cur, out = (current or "").lower().strip(), []
    for cid, c in sorted(CARDS.items(), key=lambda kv: (-kv[1]["ovr"], kv[0])):
        label = f"{c['name']} · #{cid} · OVR {c['ovr']}"
        if cur and cur not in label.lower():
            continue
        out.append(app_commands.Choice(name=label[:100], value=str(cid)))
        if len(out) >= 25:
            break
    return out

async def _admin_item_autocomplete(interaction: discord.Interaction, current: str):
    if interaction.user.id not in OWNER_IDS:
        return []
    cur = (current or "").lower().strip()
    return [app_commands.Choice(name=v["label"][:100], value=k[:100])
            for k, v in _admin_item_catalog().items() if not cur or cur in v["label"].lower()][:25]

# ─── /additem ─────────────────────────────────────────────────────────────────
@tree.command(name="additem", description="[Owner] Give a player an item (Free Novice Pack / Season Frame)")
@app_commands.describe(user="Player to give the item to", item="Item to give", amount="How many (frames are unique: 1)")
async def slash_additem(interaction: discord.Interaction, user: discord.User, item: str,
                        amount: app_commands.Range[int, 1, ADMIN_MAX_ITEMS]):
    begin = await _admin_begin(interaction, user)
    if not begin:
        return
    uid, p = begin
    key, info, err = _admin_resolve_item(item)
    if err:
        await interaction.followup.send(err, ephemeral=True); return
    before = _admin_item_count(p, key, info)
    if info["kind"] == "unique":
        if amount != 1:
            await interaction.followup.send(f"❌ {info['label']} is a unique item — the amount must be `1`.", ephemeral=True); return
        if before:
            await interaction.followup.send(f"❌ **{user.display_name}** already owns {info['label']}.", ephemeral=True); return
        p.setdefault("frames", []).append(key)
    else:
        p[info["field"]] = before + amount
    save_player(uid, p)
    await _admin_done(interaction, "✅ Item Added", "additem", user,
                      [f"{info['label']} × **{amount:,}**", f"Owned: `{before:,}` → `{_admin_item_count(p, key, info):,}`"])

# ─── /removeitem ──────────────────────────────────────────────────────────────
@tree.command(name="removeitem", description="[Owner] Take an item from a player")
@app_commands.describe(user="Player to take the item from", item="Item to remove", amount="How many (frames are unique: 1)")
async def slash_removeitem(interaction: discord.Interaction, user: discord.User, item: str,
                           amount: app_commands.Range[int, 1, ADMIN_MAX_ITEMS]):
    begin = await _admin_begin(interaction, user)
    if not begin:
        return
    uid, p = begin
    key, info, err = _admin_resolve_item(item)
    if err:
        await interaction.followup.send(err, ephemeral=True); return
    before = _admin_item_count(p, key, info)
    if before <= 0:
        await interaction.followup.send(f"❌ **{user.display_name}** doesn't own {info['label']}.", ephemeral=True); return
    if info["kind"] == "unique":
        if amount != 1:
            await interaction.followup.send(f"❌ {info['label']} is a unique item — the amount must be `1`.", ephemeral=True); return
        p["frames"] = [f for f in p["frames"] if f != key]
    else:
        if amount > before:
            await interaction.followup.send(
                f"❌ **{user.display_name}** only has **{before:,}** × {info['label']} — can't remove {amount:,}.", ephemeral=True); return
        p[info["field"]] = before - amount
    save_player(uid, p)
    await _admin_done(interaction, "🗑️ Item Removed", "removeitem", user,
                      [f"{info['label']} × **{amount:,}**", f"Owned: `{before:,}` → `{_admin_item_count(p, key, info):,}`"])

# ─── /addcard ─────────────────────────────────────────────────────────────────
@tree.command(name="addcard", description="[Owner] Give a player a card (a brand-new copy with its own Collection ID)")
@app_commands.describe(user="Player to give the card to", card="Card name or ID", amount="Copies to give (default 1)")
async def slash_addcard(interaction: discord.Interaction, user: discord.User, card: str,
                        amount: app_commands.Range[int, 1, ADMIN_MAX_CARDS] = 1):
    begin = await _admin_begin(interaction, user)
    if not begin:
        return
    uid, p = begin
    cid, err = _admin_resolve_card(card)
    if err:
        await interaction.followup.send(err, ephemeral=True); return
    before = p["cards"].count(cid)
    old_sids = set(p.get("copies", {}))
    p["cards"].extend([cid] * amount)
    _sync_copies(p)                                   # mint the new Collection IDs now so we can report them
    new_sids = sorted(set(p["copies"]) - old_sids, key=_serial_num)
    save_player(uid, p)
    ids = ", ".join(f"`{s}`" for s in new_sids[:15]) + (" …" if len(new_sids) > 15 else "")
    await _admin_done(interaction, "✅ Card Added", "addcard", user,
                      [f"{_admin_card_label(cid)} × **{amount:,}**", f"Copies owned: `{before}` → `{before + amount}`",
                       f"New Collection ID(s): {ids}"])

# ─── /removeusercard ──────────────────────────────────────────────────────────
@tree.command(name="removeusercard", description="[Owner] Take a card from a player's collection (weakest copy first)")
@app_commands.describe(user="Player to take the card from", card="Card name or ID", amount="Copies to remove (default 1)")
async def slash_removeusercard(interaction: discord.Interaction, user: discord.User, card: str,
                               amount: app_commands.Range[int, 1, ADMIN_MAX_CARDS] = 1):
    begin = await _admin_begin(interaction, user)
    if not begin:
        return
    uid, p = begin
    cid, err = _admin_resolve_card(card)
    if err:
        await interaction.followup.send(err, ephemeral=True); return
    owned = p["cards"].count(cid)
    if owned == 0:
        await interaction.followup.send(f"❌ **{user.display_name}** doesn't own {_admin_card_label(cid)}.", ephemeral=True); return
    if amount > owned:
        await interaction.followup.send(
            f"❌ **{user.display_name}** only owns **{owned}** × {_admin_card_label(cid)} — can't remove {amount}.", ephemeral=True); return
    taken = _admin_take_copies(p, cid, amount)
    emptied = _admin_clean_teams(p) if p["cards"].count(cid) == 0 else 0
    save_player(uid, p)
    ids = ", ".join(f"`{s}`" + (f" {st}⭐" if st else "") for s, st in taken[:15]) + (" …" if len(taken) > 15 else "")
    lines = [f"{_admin_card_label(cid)} × **{amount}**", f"Copies owned: `{owned}` → `{owned - amount}`", f"Removed Collection ID(s): {ids}"]
    if emptied:
        lines.append(f"Emptied **{emptied}** team slot(s) that used it.")
    await _admin_done(interaction, "🗑️ Card Removed", "removeusercard", user, lines)

# ─── /addcoins · /removecoins · /setcoins ─────────────────────────────────────
@tree.command(name="addcoins", description="[Owner] Add coins to a player's balance")
@app_commands.describe(user="Player to pay", amount="Coins to add")
async def slash_addcoins(interaction: discord.Interaction, user: discord.User,
                         amount: app_commands.Range[int, 1, ADMIN_MAX_COINS]):
    begin = await _admin_begin(interaction, user)
    if not begin:
        return
    uid, p = begin
    before = _admin_coins(p)
    after = before + amount
    if after > ADMIN_MAX_COINS:
        await interaction.followup.send(
            f"❌ That would put **{user.display_name}** over the {COIN} {ADMIN_MAX_COINS:,} balance limit "
            f"(balance: {before:,}).", ephemeral=True); return
    p["coins"] = after
    save_player(uid, p)
    await _admin_done(interaction, "✅ Coins Added", "addcoins", user,
                      [f"Added {COIN} **{amount:,}**", f"Balance: {COIN} `{before:,}` → `{after:,}`"])

@tree.command(name="removecoins", description="[Owner] Remove coins from a player's balance (never below 0)")
@app_commands.describe(user="Player to take coins from", amount="Coins to remove")
async def slash_removecoins(interaction: discord.Interaction, user: discord.User,
                            amount: app_commands.Range[int, 1, ADMIN_MAX_COINS]):
    begin = await _admin_begin(interaction, user)
    if not begin:
        return
    uid, p = begin
    before = _admin_coins(p)
    if amount > before:
        await interaction.followup.send(
            f"❌ **{user.display_name}** only has {COIN} **{before:,}** — can't remove {amount:,} "
            f"(use `/setcoins` to set an exact balance).", ephemeral=True); return
    p["coins"] = before - amount
    save_player(uid, p)
    await _admin_done(interaction, "🗑️ Coins Removed", "removecoins", user,
                      [f"Removed {COIN} **{amount:,}**", f"Balance: {COIN} `{before:,}` → `{before - amount:,}`"])

@tree.command(name="setcoins", description="[Owner] Set a player's coin balance to an exact amount")
@app_commands.describe(user="Player to change", amount="New balance (0 or more)")
async def slash_setcoins(interaction: discord.Interaction, user: discord.User,
                         amount: app_commands.Range[int, 0, ADMIN_MAX_COINS]):
    begin = await _admin_begin(interaction, user)
    if not begin:
        return
    uid, p = begin
    before = _admin_coins(p)
    p["coins"] = amount
    save_player(uid, p)
    await _admin_done(interaction, "✏️ Coins Set", "setcoins", user,
                      [f"Balance: {COIN} `{before:,}` → `{amount:,}`"])

# ─── /inventory ───────────────────────────────────────────────────────────────
def _admin_inventory_embed(user, p: dict):
    rows = [(sid, cid) for sid, cid in (p.get("copies") or {}).items() if cid in CARDS]
    rows.sort(key=lambda r: (-get_copy_ovr(p, r[0], r[1]), _serial_num(r[0])))
    uniq = len({cid for _, cid in rows})
    packs = _admin_item_count(p, "novice_pack", _admin_item_catalog()["novice_pack"])
    frames = p.get("frames") or []
    listed = [l for l in load_market().values() if str(l.get("seller_id")) == str(user.id)]
    e = discord.Embed(title=f"📦 Inventory — {user.display_name}", color=C_BLUE)
    e.description = (
        f"{COIN} **Coins:** `{_admin_coins(p):,}`\n"
        f"{PACKS['novice']['emoji']} **Free Novice Packs:** `{packs:,}`\n"
        f"🖼️ **Frames:** {', '.join(frames) if frames else '`none`'}\n"
        f"{CARDS_EMOJI} **Cards:** `{len(rows)}` copies · `{uniq}` unique\n"
        f"🛒 **On the market (escrow):** `{len(listed)}`"
    )
    lines = []
    for sid, cid in rows[:30]:
        c, st = CARDS[cid], get_copy_level(p, sid) - 1
        lines.append(f"`ID {sid}` **{c['name']}** · `{pos_label(c)}` · OVR {get_copy_ovr(p, sid, cid)}" + (f" · {st}⭐" if st else ""))
    if len(rows) > 30:
        lines.append(f"*…and {len(rows) - 30} more*")
    if lines:
        _chunk_fields(e, "Cards (highest OVR first)", lines)
    e.set_footer(text=f"User ID {user.id}")
    return e

@tree.command(name="inventory", description="[Owner] View a player's coins, items and cards")
@app_commands.describe(user="Player to inspect")
async def slash_inventory(interaction: discord.Interaction, user: discord.User):
    begin = await _admin_begin(interaction, user)
    if not begin:
        return
    uid, p = begin
    await interaction.followup.send(embed=_admin_inventory_embed(user, p), ephemeral=True)

# ─── /clearinventory (with confirmation) ──────────────────────────────────────
def _admin_inv_snapshot(p: dict) -> tuple:
    cat = _admin_item_catalog()
    return (len(p.get("cards") or []), _admin_item_count(p, "novice_pack", cat["novice_pack"]), len(p.get("frames") or []))

def _admin_wipe_inventory(p: dict) -> int:
    """Remove every card, Free Novice Pack and frame (coins are NOT touched). Returns emptied team slots."""
    p["cards"] = []
    p["copies"] = {}
    p["copy_levels"] = {}
    p["card_levels"] = {}
    p["novice_packs"] = 0
    p["frames"] = []
    return _admin_clean_teams(p)

class _AdminClearView(discord.ui.View):
    def __init__(self, origin: discord.Interaction, user, snapshot: tuple):
        super().__init__(timeout=60)
        self.origin, self.user, self.snapshot = origin, user, snapshot
        self.done = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.origin.user.id or interaction.user.id not in OWNER_IDS:
            await interaction.response.send_message("❌ Owner only command!", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.done:
            return
        try:
            await self.origin.edit_original_response(embed=_session_expired_embed(), view=None)
        except Exception:
            pass

    @discord.ui.button(label="Confirm clear", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        uid = str(self.user.id)
        if uid not in load_data():
            self.done = True; self.stop()
            await interaction.edit_original_response(embed=discord.Embed(title="Player not found", color=C_RED), view=None)
            return
        p, _ = get_player_copies(uid)                      # fresh state; no awaits until saved
        if _admin_inv_snapshot(p) != self.snapshot:
            self.done = True; self.stop()
            await interaction.edit_original_response(
                embed=discord.Embed(title="Inventory changed", color=C_RED,
                                    description="Their inventory changed since the preview. Run `/clearinventory` again."),
                view=None)
            return
        cards, packs, frames = self.snapshot
        emptied = _admin_wipe_inventory(p)
        save_player(uid, p)
        self.done = True; self.stop()
        lines = [f"Cleared **{cards}** card(s), **{packs:,}** Free Novice Pack(s), **{frames}** frame(s).",
                 f"Coins untouched: {COIN} `{_admin_coins(p):,}`"]
        if emptied:
            lines.append(f"Emptied **{emptied}** team slot(s).")
        logged = await _admin_log(self.origin, "clearinventory", self.user, lines)
        await interaction.edit_original_response(
            embed=_admin_result_embed("🧹 Inventory Cleared", self.user, lines, logged), view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.done = True; self.stop()
        await interaction.response.edit_message(
            embed=discord.Embed(title="Cancelled", description="Nothing was cleared.", color=C_GRAY), view=None)

@tree.command(name="clearinventory", description="[Owner] Wipe a player's cards, items and frames (asks for confirmation)")
@app_commands.describe(user="Player whose inventory will be cleared")
async def slash_clearinventory(interaction: discord.Interaction, user: discord.User):
    begin = await _admin_begin(interaction, user)
    if not begin:
        return
    uid, p = begin
    snap = _admin_inv_snapshot(p)
    if not any(snap):
        await interaction.followup.send(f"ℹ️ **{user.display_name}** has nothing to clear (no cards, packs or frames).", ephemeral=True)
        return
    listed = sum(1 for l in load_market().values() if str(l.get("seller_id")) == uid)
    e = discord.Embed(
        title="⚠️ Clear inventory?",
        description=(f"This will permanently remove from **{user.display_name}** (`{user.id}`):\n"
                     f"• **{snap[0]}** card(s) (and their team slots)\n"
                     f"• **{snap[1]:,}** Free Novice Pack(s)\n"
                     f"• **{snap[2]}** frame(s)\n\n"
                     f"Coins are **not** touched ({COIN} `{_admin_coins(p):,}`)."
                     + (f"\n{listed} market listing(s) are not touched." if listed else "")),
        color=C_RED)
    e.set_footer(text="Confirm within 60 seconds · this cannot be undone")
    await interaction.followup.send(embed=e, view=_AdminClearView(interaction, user, snap), ephemeral=True)

slash_additem.autocomplete("item")(_admin_item_autocomplete)
slash_removeitem.autocomplete("item")(_admin_item_autocomplete)
slash_addcard.autocomplete("card")(_admin_card_autocomplete)
slash_removeusercard.autocomplete("card")(_admin_card_autocomplete)


# ══════════════════════════════════════════════════════════════════════════════
# PREFIX COMMANDS  —  "b <command> [args]"   (e.g.  b cd · b d · b dc)
# Reuses the exact same handlers as the slash commands via a small adapter.
# ══════════════════════════════════════════════════════════════════════════════
import re as _re
import inspect as _inspect
import traceback as _traceback

PREFIX_RE = _re.compile(r"^\s*b\s+(\S+)(?:\s+(.*))?$", _re.IGNORECASE | _re.DOTALL)

# alias -> real command name.  Every real command name also works by itself.
PREFIX_ALIASES = {
    "cd": "cooldowns", "cooldown": "cooldowns", "cds": "cooldowns",
    "slot": "slots", "spin": "slots", "sm": "slots",
    "d": "daily",
    "dc": "claimdaily", "hourly": "claim", "wc": "claimweekly",
    "w": "claimweekly", "weekly": "claimweekly",
    "bal": "balance", "wallet": "balance", "coins": "balance", "money": "balance",
    "ci": "cardinfo", "card": "cardinfo", "info": "cardinfo",
    "cardlist": "catalog", "cat": "catalog", "catalogo": "catalog",
    "lb": "leaderboard", "top": "leaderboard",
    "h": "help", "commands": "help",
    "pack": "packs",
    "bp": "buypack", "open": "packs", "openpack": "packs", "packinfo": "packinfo",
    "mk": "market", "shop": "market",
    "sell": "list",
    "mb": "marketbuy", "buy": "marketbuy",
    "unlist": "delist",
    "ml": "mylistings", "listings": "mylistings",
    "tr": "trade",
    "mt": "mytrades", "trades": "mytrades",
    "rd": "redeem", "code": "redeem",
    "lu": "rankup", "upgrade": "rankup", "levelup": "rankup", "ru": "rankup", "star": "rankup",
    "cl": "cardrank", "lvl": "cardrank", "cardlevel": "cardrank",
    "at": "autoteam", "auto": "autoteam",
    "rt": "renameteam", "teamname": "renameteam", "rteam": "renameteam",
    "battle": "friendly", "fight": "friendly", "fr": "friendly", "friend": "friendly",
    "ms": "multi-sell", "multisell": "multi-sell", "ta": "teamadd", "trm": "teamremove",
    "ga": "arena", "global": "arena", "globalarena": "arena",
    "sr": "seasonrewards", "season": "seasonrewards",
    "rc": "removecard", "delcard": "removecard",
    "ps": "playstyle", "style": "playstyle", "styles": "playstyle", "playstyles": "playstyle",
    "t": "teams", "inv": "collection", "bag": "collection", "inventory": "collection", "col": "collection", "ctm": "createteam", "ss": "setslot", "dt": "deleteteam",
}
_LOWERCASE_PARAMS = {"pack", "sort_by", "category", "position"}

class _PrefixResponse:
    def __init__(self, msg):
        self._msg  = msg
        self._done = False
    def is_done(self):
        return self._done
    async def defer(self, **kwargs):
        self._done = True
    async def send_message(self, content=None, **kwargs):
        self._done = True
        return await _prefix_send(self._msg, content, **kwargs)

class _PrefixFollowup:
    def __init__(self, msg):
        self._msg = msg
    async def send(self, content=None, **kwargs):
        return await _prefix_send(self._msg, content, **kwargs)

async def _prefix_send(msg, content=None, **kwargs):
    # "ephemeral" doesn't exist for normal messages — just send it normally
    allowed = {k: v for k, v in kwargs.items()
               if k in ("embed", "embeds", "file", "files", "allowed_mentions", "view") and v is not None}
    try:
        return await msg.reply(content, mention_author=False, **allowed)
    except discord.HTTPException:
        return await msg.channel.send(content, **allowed)

class _PrefixInteraction:
    """Minimal stand-in for discord.Interaction so slash handlers run on plain messages."""
    def __init__(self, msg):
        self.message  = msg
        self.user     = msg.author
        self.guild    = msg.guild
        self.channel  = msg.channel
        self.client   = bot
        self.response = _PrefixResponse(msg)
        self.followup = _PrefixFollowup(msg)

async def _prefix_resolve_member(msg, token):
    guild = msg.guild or bot.get_guild(GUILD_ID)      # in DMs, look people up in the main server
    m = _re.fullmatch(r"<@!?(\d+)>|(\d{15,25})", token)
    if m:
        uid = int(m.group(1) or m.group(2))
        member = guild.get_member(uid) if guild else None
        if member is None and guild:
            try:
                member = await guild.fetch_member(uid)
            except discord.HTTPException:
                member = None
        if member is None:
            try:
                member = await bot.fetch_user(uid)
            except discord.HTTPException:
                member = None
        return member
    name = token.lstrip("@").lower()
    for mem in (guild.members if guild else []):
        if name in (mem.name.lower(), mem.display_name.lower()):
            return mem
    return None

def _prefix_usage(cmd_name, params):
    parts = []
    for p in params:
        parts.append(f"[{p.name}]" if p.default is not _inspect.Parameter.empty else f"<{p.name}>")
    return f"Usage: `b {cmd_name} {' '.join(parts)}`".strip()

async def _run_prefix_command(message, cmd_word, arg_text):
    name = PREFIX_ALIASES.get(cmd_word, cmd_word)
    cmd  = tree.get_command(name)
    if cmd is None:
        return   # not a command — stay silent so normal chat starting with "b" isn't spammed
    if name in ADMIN_SLASH_ONLY:      # owner admin tools: slash only, so results stay ephemeral
        if message.author.id in OWNER_IDS:
            await _prefix_send(message, "🔒 Admin commands only work as slash commands (their results are private).")
        return
    if _is_banned(message.author.id):
        await _prefix_send(message, _ban_text(message.author.id))
        return

    callback = cmd.callback
    params   = list(_inspect.signature(callback).parameters.values())[1:]   # skip `interaction`

    tokens = [a or b for a, b in _re.findall(r'"([^"]*)"|(\S+)', arg_text or "")]

    # key=value tokens (e.g.  image=https://...  ovr=95)
    named, positional = {}, []
    param_names = {p.name for p in params}
    for tok in tokens:
        if "=" in tok:
            k, v = tok.split("=", 1)
            if k.lower() in param_names:
                named[k.lower()] = v
                continue
        positional.append(tok)

    kwargs = {}
    pos = list(positional)
    for i, p in enumerate(params):
        ann = p.annotation
        ann_name = getattr(ann, "__name__", str(ann))
        is_last = (i == len(params) - 1)

        if p.name in named:
            raw = named[p.name]
        elif pos:
            raw = pos.pop(0)
            # last text parameter swallows the rest (e.g. a team name with spaces)
            if is_last and ann_name in ("str", "<class 'str'>") and pos:
                raw = " ".join([raw] + pos)
                pos = []
        else:
            if p.default is _inspect.Parameter.empty:
                await _prefix_send(message, _prefix_usage(name, params))
                return
            continue

        try:
            if ann is int or ann_name == "int":
                _m = _re.fullmatch(r"(?i)BLT-?0*(\d+)", raw)
                if _m:                                   # BLT-053 -> the card ID of that copy
                    _sid = _fmt_serial(int(_m.group(1)))
                    _cid = next((pl["copies"][_sid] for pl in load_data().values()
                                 if isinstance(pl, dict) and _sid in (pl.get("copies") or {})), None)
                    if _cid is None:
                        await _prefix_send(message, f"❌ No card with serial `{_sid}`.")
                        return
                    kwargs[p.name] = _cid
                else:
                    kwargs[p.name] = int(raw)
            elif ann is bool or ann_name == "bool":
                kwargs[p.name] = raw.lower() in ("true", "yes", "y", "1", "on")
            elif ann_name in ("Member", "User") or ann == MemberOrUser:
                member = await _prefix_resolve_member(message, raw)
                if member is None:
                    await _prefix_send(message, f"❌ Couldn't find a member matching `{raw}`. Mention them, e.g. `b {name} @user`.")
                    return
                kwargs[p.name] = member
            else:
                val = raw.lower() if p.name in _LOWERCASE_PARAMS else raw
                if p.name == "formation":
                    for key in FORMATIONS:
                        if key.lower() == raw.lower() or key.lower().startswith(raw.lower()):
                            val = key
                            break
                kwargs[p.name] = val
        except ValueError:
            await _prefix_send(message, f"❌ `{p.name}` must be a number, got `{raw}`.\n{_prefix_usage(name, params)}")
            return

    try:
        await callback(_PrefixInteraction(message), **kwargs)
    except Exception as e:
        _traceback.print_exc()
        await _prefix_send(message, f"❌ Something went wrong running `b {name}`: `{type(e).__name__}`")

# ── Quiet "!something" noise: the bot has no "!" commands, so unknown ones are ignored ──
@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    import traceback
    traceback.print_exception(type(error), error, error.__traceback__)

# ── On Message — "b <cmd>" prefix commands + ping triggers help ────────────────
@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    # Prefix commands:  b cd · b d · b dc · b cardinfo 21 ...
    if message.guild is None or message.guild.id == GUILD_ID:     # DMs + the main server
        m = PREFIX_RE.match(message.content or "")
        if m:
            cmd_word, arg_text = (m.group(1) or "help").lower(), m.group(2)
            if cmd_word == "claim" and (arg_text or "").strip().lower() in ("daily", "weekly"):
                cmd_word, arg_text = "claim" + arg_text.strip().lower(), None      # b claim daily -> /claimdaily
            await _run_prefix_command(message, cmd_word, arg_text)
            return

    # Replying to one of the bot's messages auto-pings it — don't treat that as a help request
    if bot.user in message.mentions and message.reference is None:
        view = HelpView(message.author.id)
        await message.reply(embed=view.pages[0], view=view, mention_author=False)
    await bot.process_commands(message)
# ── Run ────────────────────────────────────────────────────────────────────────
# ── Penalty Rush (/penalty, /penaltyboard) ───────────────────────────────────
import penalty_rush
penalty_rush.setup(globals())

if __name__ == "__main__":
    if BOT_TOKEN == "PASTE_YOUR_BOT_TOKEN_HERE":
        print("❌ Open config.py and paste your bot token into BOT_TOKEN!")
    elif GUILD_ID == 123456789012345678:
        print("❌ Open config.py and paste your server ID into GUILD_ID!")
    elif all(uid in [111111111111111111, 222222222222222222] for uid in OWNER_IDS):
        print("❌ Open config.py and paste your Discord user IDs into OWNER_IDS!")
    else:
        bot.run(BOT_TOKEN)
