# ══════════════════════════════════════════════════════════════════════════════
#  BLUE LOCK BOT — CONFIG FILE
#  Edit everything here. No need to touch the main bot file.
# ══════════════════════════════════════════════════════════════════════════════

import os

# Loads variables from a local .env file if python-dotenv is installed (pip install python-dotenv).
# On a host (Railway, Heroku, a VPS...) just set BOT_TOKEN as an environment variable instead.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


# ── Bot IDs ────────────────────────────────────────────────────────────────────
# How to get Guild ID:  Discord → Enable Developer Mode → Right-click server → Copy Server ID
# How to get Owner ID: Discord → Enable Developer Mode → Right-click your name → Copy User ID
GUILD_ID  = 1365682171175637072   # ← YOUR SERVER ID
OWNER_IDS = [
   1309423153835151435,   # ← Owner 1 Discord User ID
    1111148491411038268,   # ← Owner 2 Discord User ID
]

# ── Bot Token ──────────────────────────────────────────────────────────────────
# Get this from https://discord.com/developers/applications → Your Bot → Token
BOT_TOKEN = os.getenv("BOT_TOKEN")   # set in your .env file or host environment, NEVER paste it here
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is not set. Add it to your .env file or environment variables.")
# ── Data Files ─────────────────────────────────────────────────────────────────
# On Railway, mount a Volume at /data and set DATA_DIR=/data as a variable so saves survive redeploys.
# Locally (no DATA_DIR set) files are saved next to the bot like before.
DATA_DIR = os.getenv("DATA_DIR", ".")
os.makedirs(DATA_DIR, exist_ok=True)

DATA_FILE  = os.path.join(DATA_DIR, "player_data.json")    # where player data is saved
CODES_FILE = os.path.join(DATA_DIR, "redeem_codes.json")   # where redeem codes are saved
CUSTOM_CARDS_FILE = os.path.join(DATA_DIR, "custom_cards.json")   # where /createcard and /editcard changes are saved

# ══════════════════════════════════════════════════════════════════════════════
#  OWNER ADMIN TOOLS  (/additem /removeitem /addcard /removeusercard /addcoins
#                      /removecoins /setcoins /inventory /clearinventory)
# ══════════════════════════════════════════════════════════════════════════════
# Only the user IDs listed in OWNER_IDS (above) can use these. Results are private (ephemeral).
# Channel that receives a log of every admin change. How to get it:
#   Discord → Enable Developer Mode → Right-click the channel → Copy Channel ID
# Leave 0 to turn channel logging off. The bot needs View Channel + Send Messages + Embed Links there.
ADMIN_LOG_CHANNEL_ID = 1576145040697204746      # ← YOUR ADMIN LOG CHANNEL ID

ADMIN_MAX_COINS = 1_000_000_000   # largest single coin amount AND largest balance the admin tools will allow
ADMIN_MAX_ITEMS = 1_000           # most items per /additem or /removeitem
ADMIN_MAX_CARDS = 100             # most card copies per /addcard or /removeusercard

# ══════════════════════════════════════════════════════════════════════════════
#  ECONOMY
# ══════════════════════════════════════════════════════════════════════════════

# Image shown at the bottom of the /start (b start) message. Paste a direct image
# link (ends in .png/.jpg/.gif, or a Discord attachment link). Leave "" for no image.
START_IMAGE   = "https://cdn.discordapp.com/attachments/1474430732326928496/1572188483672477746/973ada20ab5cafbac9c3c635146f0ae4.jpg?ex=6afd7620&is=6afc24a0&hm=ebe67c2e2c2aa40cd557d87247f17d9c1f9d6d8b6358643047852b9155bac984&"

# Coin emoji. To use a custom Discord emoji, paste its full code here, e.g.
#   COIN = "<:bl_coin:123456789012345678>"        (animated: "<a:bl_coin:123456789012345678>")
# Get the code by typing \:youremoji: in Discord and sending it. The emoji must be
# from a server the bot is also in.
COIN          = "<:emoji_29:1573281949391519886>"

DAILY_COINS   = 500      # coins from /daily
WIN_REWARD    = 150      # coins earned for winning a duel
STARTING_COINS = 1000   # coins given on /start

# Pull settings
PULL_COST     = 300      # coins per /pull
PULL_LIMIT    = 3        # max pulls per 24 hours
PULL_RESET    = 86400    # pull cooldown in seconds (86400 = 24h)

# ── Card value by OVR (65-99) ─────────────────────────────────────────────────
# Every card is worth a fixed base value decided ONLY by its OVR (65 = 300 ... 99 = 60,000).
# Used for the player market price, trade tax, multi-sell and the catalog.
# Cards rated below 65 are valued like a 65; above 99 like a 99.
# NOTE: edit any number here to change the economy — nothing else needs touching.
OVR_VALUES = {
    65: 300, 66: 350, 67: 410, 68: 480, 69: 560,
    70: 650, 71: 760, 72: 890, 73: 1_050, 74: 1_200,
    75: 1_450, 76: 1_650, 77: 1_950, 78: 2_250, 79: 2_650,
    80: 3_100, 81: 3_650, 82: 4_250, 83: 4_950, 84: 5_800,
    85: 6_750, 86: 7_900, 87: 9_250, 88: 11_000, 89: 12_500,
    90: 15_000, 91: 17_000, 92: 20_000, 93: 23_500, 94: 27_500,
    95: 32_000, 96: 37_500, 97: 44_000, 98: 51_500, 99: 60_000,
}

# Trade tax — fraction of sell price paid by sender on accept
TRADE_TAX_PCT = 0.10    # 0.10 = 10%

# ══════════════════════════════════════════════════════════════════════════════
#  PULL ODDS
# ══════════════════════════════════════════════════════════════════════════════
# Each list is [((min_ovr, max_ovr), percent), ...]. Percents are relative weights.
# The bot rolls an OVR range first, then a random card inside it (nearest card if the range is empty).
# Daily / weekly / hourly drops live in FREEBIE_ODDS inside bltcg.py.

PULL_ODDS = [((1, 70), 37.0), ((71, 78), 40.0), ((79, 84), 20.0), ((85, 99), 3.0)]    # /pull

MONTHLY_ODDS = [((1, 70), 5.0), ((71, 78), 20.0), ((79, 84), 50.0), ((85, 99), 25.0)]  # /monthlyclaim

# Weekly and monthly bonus coins
WEEKLY_BONUS_COINS  = 300
MONTHLY_BONUS_COINS = 1000

# Cooldowns in seconds
WEEKLY_RESET  = 604800    # 7 days
MONTHLY_RESET = 2592000   # 30 days

# ══════════════════════════════════════════════════════════════════════════════
#  CARD LEVEL SYSTEM
# ══════════════════════════════════════════════════════════════════════════════

# Star rank-up: a card starts at 0 stars and can reach 5 stars (stored as level 1..6).

OVR_PER_LEVEL = 1    # OVR boost per star (+1 OVR per star)

# ══════════════════════════════════════════════════════════════════════════════
#  PACK SYSTEM
# ══════════════════════════════════════════════════════════════════════════════

PACK_CARDS = 10   # cards per pack opening

# "odds" = list of ((min_ovr, max_ovr), percent). Each pack's odds add up to 100.
# If you have no card inside a range, the closest-OVR card is given instead.
LEGEND_BANNER = "https://cdn.discordapp.com/attachments/1505043308110549024/1572994303024955462/IMG_20261119_204731.jpg?ex=6b010d5a&is=6affbbda&hm=64092aad7e69b45f06d4419e84e739a0f95d38efd71e91d45304c32648ab364e&"

PACKS = {
    "novice": {
        "name": "Novice Pack", "emoji": "🎁", "price": 100, "cards": PACK_CARDS, "color": 0x2ECC71,
        "description": "Your starting pack. Starter packs are free; extra ones cost coins.",
        "odds": [((60, 65), 30.0), ((66, 70), 35.0), ((71, 75), 30.0), ((76, 80), 3.9), ((81, 84), 1.0), ((85, 88), 0.1)],
    },
    "intermediate": {
        "name": "Intermediate Pack", "emoji": "📦", "price": 350, "cards": PACK_CARDS, "color": 0x3498DB,
        "description": "A solid step up from the Novice Pack.",
        "odds": [((66, 70), 20.0), ((71, 75), 38.0), ((76, 80), 37.0), ((81, 84), 3.9), ((85, 88), 1.0), ((89, 92), 0.1)],
    },
    "advance": {
        "name": "Advance Pack", "emoji": "💠", "price": 900, "cards": PACK_CARDS, "color": 0x9B59B6,
        "description": "Strong mid-tier players, with a small chance at a star.",
        "odds": [((71, 75), 25.0), ((76, 80), 38.0), ((81, 84), 32.0), ((85, 88), 3.9), ((89, 92), 1.0), ((93, 97), 0.1)],
    },
    "expert": {
        "name": "Expert Pack", "emoji": "🔷", "price": 2700, "cards": PACK_CARDS, "color": 0xE67E22,
        "description": "Mostly 81+ players with real shots at the top tier.",
        "odds": [((76, 80), 15.0), ((81, 84), 35.0), ((85, 88), 43.0), ((89, 92), 6.0), ((93, 97), 0.9), ((98, 99), 0.1)],
    },
    "master": {
        "name": "Master Pack", "emoji": "🏅", "price": 6500, "cards": PACK_CARDS, "color": 0xE74C3C,
        "description": "Elite-level pulls, mostly 85+.",
        "odds": [((81, 84), 15.0), ((85, 88), 35.0), ((89, 92), 43.0), ((93, 97), 6.0), ((98, 99), 1.0)],
    },
    "legend": {
        "name": "Legend Pack", "emoji": "👑", "price": 15500, "cards": PACK_CARDS, "color": 0xF4C542,
        "description": "Every card is 89+. Your best shot at legendary strikers.",
        "odds": [((89, 92), 64.0), ((93, 97), 29.0), ((98, 99), 7.0)],
        "image":     LEGEND_BANNER,   # big banner shown under the pack preview
        "thumbnail": "https://cdn.discordapp.com/emojis/1572524193868816525.png?size=128",   # logo (top-right)
    },
    "egoist": {
        "name": "Egoist Pack", "emoji": "🔥", "price": 30000, "cards": PACK_CARDS, "color": 0xC0392B,
        "description": "The ultimate pack — 93+ cards are a coin flip.",
        "odds": [((89, 92), 30.0), ((93, 97), 35.0), ((98, 99), 35.0)],
    },
}

# ══════════════════════════════════════════════════════════════════════════════
#  FORMATIONS  (5v5 — every team has exactly 5 players)
# ══════════════════════════════════════════════════════════════════════════════
# atk_bonus / def_bonus affect duel simulation scoring probabilities

FORMATIONS = {
    # ── Neutral (balanced) ──
    "Neutral 1": {"positions": ["CB", "LM", "CM", "RM", "ST"], "atk_bonus": 1.00, "def_bonus": 1.00},
    "Neutral 2": {"positions": ["CB", "CB", "CM", "ST", "ST"], "atk_bonus": 1.00, "def_bonus": 1.00},
    "Neutral 3": {"positions": ["CB", "CB", "CM", "LW", "RW"], "atk_bonus": 1.00, "def_bonus": 1.00},
    "Neutral 4": {"positions": ["LB", "RB", "CM", "LW", "RW"], "atk_bonus": 1.00, "def_bonus": 1.00},
    "Neutral 5": {"positions": ["LB", "RB", "CM", "ST", "ST"], "atk_bonus": 1.00, "def_bonus": 1.00},
    # ── Defensive ──
    "Defensive 1": {"positions": ["LB", "CB", "RB", "CM", "ST"], "atk_bonus": 0.90, "def_bonus": 1.15},
    "Defensive 2": {"positions": ["CB", "CB", "CM", "CM", "ST"], "atk_bonus": 0.90, "def_bonus": 1.15},
    "Defensive 3": {"positions": ["CB", "CB", "LM", "RM", "ST"], "atk_bonus": 0.90, "def_bonus": 1.15},
    "Defensive 4": {"positions": ["LB", "RB", "CM", "CM", "ST"], "atk_bonus": 0.90, "def_bonus": 1.15},
    "Defensive 5": {"positions": ["LB", "RB", "LM", "RM", "ST"], "atk_bonus": 0.90, "def_bonus": 1.15},
    # ── Offensive ──
    "Offensive 1": {"positions": ["CB", "CM", "LW", "ST", "RW"], "atk_bonus": 1.15, "def_bonus": 0.90},
    "Offensive 2": {"positions": ["CB", "CM", "CM", "ST", "ST"], "atk_bonus": 1.15, "def_bonus": 0.90},
    "Offensive 3": {"positions": ["CB", "CM", "CM", "LW", "RW"], "atk_bonus": 1.15, "def_bonus": 0.90},
    "Offensive 4": {"positions": ["CB", "LM", "RM", "LW", "RW"], "atk_bonus": 1.15, "def_bonus": 0.90},
    "Offensive 5": {"positions": ["CB", "LM", "RM", "ST", "ST"], "atk_bonus": 1.15, "def_bonus": 0.90},
}

# ════════════════════════════════════════════════════════
#  PLAYSTYLES  (set with /playstyle · they only change /arena matches, never OVR)
# ════════════════════════════════════════════════════════
# mods = stat changes:  +0.10 stronger · +0.20 really strong · -0.10 weaker · -0.20 terrible
#   shoot = finishing   pass = chance creation   drib = dribbling
#   counter = stopping attacks   second = winning second balls (possession)
# special = extra behaviour coded in the match sim (see _style_mods / _ps_event_boost in bltcg.py)
# note    = the line shown on the playstyle screen explaining that special
# How strong playstyles are in /arena matches: 1.0 = original, 2.0 = double, 0 = off
PLAYSTYLE_POWER = 2.0

PLAYSTYLES = {
    # ── Forwards (ST) ──
    "Poacher":          {"desc": "Powerful Shooter, Harder to win second balls", "mods": {"shoot": .20, "second": -.10}},
    "Target Man":       {"desc": "Super Strong Physically, Win more second balls, but is less accurate", "mods": {"second": .18, "shoot": -.06}},
    "Locked Attack":    {"desc": "Focused on winning the ball back and shooting, Harder to win second balls", "mods": {"shoot": .08, "counter": .12, "second": -.10}},
    "Complete Forward": {"desc": "Strong on everything offensive related (Shooting, Second Balls), but terrible at defense", "mods": {"shoot": .15, "second": .12, "counter": -.30}},
    "Clutch Finisher":  {"desc": "Gets a sudden boost near the end of the game, slightly weaker during the start of the game", "mods": {}, "special": "clutch",
                         "note": "Shooting +30% after minute 75, -8% before minute 30"},
    "Shadow Striker":   {"desc": "Insane shooting power after a second ball, Weaker shooting power normally", "mods": {}, "special": "shadow",
                         "note": "Shooting +40% on second-ball chances, -10% otherwise"},
    "Workhorse":        {"desc": "Boosts the team's midfielders and is good at second balls, weaker finishing power", "mods": {"second": .12, "shoot": -.12}, "special": "workhorse",
                         "note": "Teammate midfielders get +6% passing and +4% second balls"},
    # ── Wingers (LW / RW / LM / RM) ──
    "Speedster":        {"desc": "Really strong when attackers outnumber defenders, weaker when level, much weaker if outnumbered", "mods": {}, "special": "speedster",
                         "note": "Attackers > defenders: shooting +30%, dribbling +15%. Level: -8%. Outnumbered: -25%"},
    "Inverted Winger":  {"desc": "Good Shooting Power, weaker passes", "mods": {"shoot": .12, "pass": -.10}},
    "Traditional Winger": {"desc": "Strong passes, every 2nd pass boosts the next shot, weaker shooting", "mods": {"pass": .15, "shoot": -.10}, "special": "trad_winger",
                         "note": "Every 2nd chance he is involved in gets +20% goal chance"},
    "Dribbling Maestro": {"desc": "Has a chance to dribble past a defender for a better shot, Terrible passes and weaker shooting", "mods": {"pass": -.25, "shoot": -.08}, "special": "maestro",
                         "note": "30% of chances: dribbles past a defender, shooting +25%"},
    "Off-the-ball Runner": {"desc": "REALLY good at winning second balls, gets tired near the end of the game", "mods": {"second": .25}, "special": "runner",
                         "note": "After minute 75 loses the second-ball bonus and drops -8% everywhere"},
    "Explosive Passes": {"desc": "Increases chance of goal after a pass, weaker at winning second balls", "mods": {"pass": .20, "second": -.10}, "special": "explosive",
                         "note": "Chances he creates get +12% goal chance"},
    "Wide Target Man":  {"desc": "Strong Second Ball and Passes, weaker Finishing Power", "mods": {"second": .15, "pass": .12, "shoot": -.12}},
    # ── Midfielders (CM / CAM) ──
    "Playmaker":        {"desc": "Every 3rd pass makes a pass that boosts shooting power, also has better passing and weaker dribbling", "mods": {"pass": .12, "drib": -.10}, "special": "playmaker",
                         "note": "Every 3rd chance he creates gets +25% goal chance"},
    "Box to Box":       {"desc": "Great at Dribbling and Second Balls, weaker passes", "mods": {"drib": .15, "second": .15, "pass": -.10}},
    "Anchor":           {"desc": "Great at Defense (Counter & Second balls), Weaker at Offense (Shooting & Dribbling)", "mods": {"counter": .18, "second": .12, "shoot": -.12, "drib": -.10}},
    "Aggressive Game":  {"desc": "Great at Offense (Shooting & Dribbling), Weaker at Defense (Counter & Second balls)", "mods": {"shoot": .15, "drib": .15, "counter": -.12, "second": -.12}},
    "LongShot Specialist": {"desc": "High Ego with stronger shooting and better dribbling, Will pass less, weaker counter", "mods": {"shoot": .18, "drib": .10, "pass": -.12, "counter": -.12}},
    "Tempo Controller": {"desc": "If winning has better defense and weaker offense, If losing has better offense but weaker defense", "mods": {}, "special": "tempo",
                         "note": "Winning: counter +15%, shooting -10%. Losing: shooting +15%, counter -12%"},
    "Lifted Pass":      {"desc": "Makes tricky passes that can easily cause corners, good at second balls, much weaker passes", "mods": {"second": .10, "pass": -.20}, "special": "lifted",
                         "note": "20% of chances he creates become a corner (+12% goal chance)"},
    # ── Fullbacks (LB / RB) ──
    "Overlapping Threat": {"desc": "Stronger at dribbling, passes and winning second balls, weaker counter", "mods": {"drib": .12, "pass": .10, "second": .10, "counter": -.12}},
    "Defensive Minded": {"desc": "Stronger Counter, Terrible at passes", "mods": {"counter": .15, "pass": -.20}},
    "Crossing Machine": {"desc": "Stronger Passes (Both normal and long), Weaker at winning second balls", "mods": {"pass": .18, "second": -.10}},
    "Dynamic Runner":   {"desc": "Stronger with second balls and counter, terrible at passes", "mods": {"second": .15, "counter": .12, "pass": -.20}},
    "Tactical Pressing": {"desc": "Increased Second Ball and Counter Stats, Slightly weaker passes and shooting", "mods": {"second": .12, "counter": .12, "pass": -.06, "shoot": -.06}},
    "Counter Attack":   {"desc": "Strong at counter and long passes, Weaker at winning Second balls", "mods": {"counter": .15, "pass": .08, "second": -.10}},
    "Sprint Merchant":  {"desc": "Wins every dribble duel and stronger counter in first half, weaker in everything at second half", "mods": {}, "special": "sprint",
                         "note": "First half: dribbling +30%, counter +20%. Second half: -12% on everything"},
    # ── Centre-backs (CB) ──
    "Sweeper":          {"desc": "Enhances the whole defense (+Counter to every other DF), Cannot make a long pass", "mods": {"pass": -.10}, "special": "sweeper",
                         "note": "Every other defender gets +8% counter"},
    "Brick Wall":       {"desc": "Better at Defense, Weaker Passes", "mods": {"counter": .15, "pass": -.12}},
    "Ball-Playing":     {"desc": "Good Passes and holds the ball under pressure, Weaker at Second Balls", "mods": {"pass": .15, "second": -.10}},
    "No-Nonsense":      {"desc": "Good at winning second balls and long passes, weaker passes", "mods": {"second": .15, "pass": -.10}},
    "Last Man Standing": {"desc": "Super Strong Counter, weak at passes and second balls", "mods": {"counter": .25, "pass": -.15, "second": -.12}},
    "Aerial Dominator": {"desc": "Really Strong at second balls, weaker counters", "mods": {"second": .22, "pass": .05, "counter": -.08}},
    "Enforcer":         {"desc": "Good at everything, but has a high risk in giving the opponent a free kick", "mods": {"shoot": .06, "pass": .06, "drib": .06, "counter": .06, "second": .06}, "special": "enforcer",
                         "note": "15% of the time he stops a chance he fouls instead — the free kick scores 25% of the time"},
}

# Which playstyles each position can pick (the menu you see in /playstyle)
STYLE_GROUPS = {
    "FW": ["Poacher", "Target Man", "Locked Attack", "Complete Forward", "Clutch Finisher", "Shadow Striker", "Workhorse"],
    "WG": ["Speedster", "Inverted Winger", "Traditional Winger", "Dribbling Maestro", "Off-the-ball Runner", "Explosive Passes", "Wide Target Man"],
    "MF": ["Playmaker", "Box to Box", "Anchor", "Aggressive Game", "LongShot Specialist", "Tempo Controller", "Lifted Pass"],
    "FB": ["Overlapping Threat", "Defensive Minded", "Crossing Machine", "Dynamic Runner", "Tactical Pressing", "Counter Attack", "Sprint Merchant"],
    "CB": ["Sweeper", "Brick Wall", "Ball-Playing", "No-Nonsense", "Last Man Standing", "Aerial Dominator", "Enforcer"],
}
POSITION_GROUP = {"ST": "FW", "LW": "WG", "RW": "WG", "LM": "WG", "RM": "WG",
                  "CM": "MF", "CAM": "MF", "LB": "FB", "RB": "FB", "CB": "CB"}

# ══════════════════════════════════════════════════════════════════════════════
#  DISPLAY
# ══════════════════════════════════════════════════════════════════════════════

STAR_MAP = {
    1: "⭐",
    2: "⭐⭐",
    3: "⭐⭐⭐",
    4: "⭐⭐⭐⭐",
    5: "⭐⭐⭐⭐⭐",
}

# Field image for the /teams pitch view (a local pitch.jpg next to the bot is used first)
PITCH_IMAGE = "https://cdn.discordapp.com/attachments/1505043308110549024/1572446852379443281/IMG_20261118_083210.jpg?ex=6afe66c0&is=6afd1540&hm=905f2ba301f6a8d6d4dc25834aac783c9014b2dbddb8b5323322a5b7a21e71a3&"
