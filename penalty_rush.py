"""Penalty Rush: 1v1 penalty shootout for the Blue Lock TCG bot.

Loaded from the main bot file with  penalty_rush.setup(globals()).
Adds /penalty and /penaltyboard (prefix: b pk, b pklb).
"""
import asyncio
import random
import time

import discord
from discord import app_commands

# ── Tuning ───────────────────────────────────────────────────────────────────
KICKS = 5                  # kicks each before sudden death
TURN_SECONDS = 45          # after this the kick is taken automatically
CHALLENGE_SECONDS = 60
DAILY_REWARDED = 10        # matches per day (UTC) that pay coins and leaderboard points
# (coins multiplier of WIN_REWARD, leaderboard points)
REWARDS = {("pvp", True): (1.0, 3), ("pvp", False): (0.2, 0),
           ("bot", True): (0.5, 1), ("bot", False): (0.0, 0)}

DIRS = ("L", "C", "R")
DIR_NAME = {"L": "Left", "C": "Centre", "R": "Right"}

# miss = chance to miss the frame · save = multiplier on the keeper's save chance
SHOTS = {
    "normal":      {"weight": 40, "label": "Normal",      "emoji": "⚽", "miss": .04, "save": 1.00, "stats": ("sho",)},
    "curve":       {"weight": 15, "label": "Curve",       "emoji": "🌀", "miss": .08, "save": .72,  "stats": ("sho", "pas")},
    "power":       {"weight": 15, "label": "Power",       "emoji": "💥", "miss": .11, "save": .58,  "stats": ("sho", "phy")},
    "chip":        {"weight": 15, "label": "Chip",        "emoji": "🪶", "miss": .07, "save": 1.00, "stats": ("sho", "dri")},
    "knuckleball": {"weight": 15, "label": "Knuckleball", "emoji": "👻", "miss": .12, "save": .72,  "stats": ("sho", "dri")},
}

# The same AI keeper faces both shooters, so neither side gets an easier goal.
# reflex/reach decide saves · read = how often it studies the shooter's habits
KEEPERS = (
    {"name": "Gagamaru Gin",    "reflex": 90, "reach": 86, "read": .25},
    {"name": "Blue Lock Man",   "reflex": 84, "reach": 84, "read": .50},
    {"name": "Iron Wall Drone", "reflex": 78, "reach": 94, "read": .35},
)

LINES = {
    "goal": [
        "**{s}** DEVOURS the net! That's the ego of a striker! 🔥",
        "Ice in the veins! **{s}** buries it and {k} is left staring!",
        "**{s}** saw the goal before the run-up even started. GOAL! 👁️",
        "FLOW STATE! **{s}** doesn't just score, they make a statement!",
    ],
    "curve": ["The ball bends like it has a mind of its own! **{s}** paints the corner! 🌀"],
    "power": ["KABOOM! **{s}** nearly tears the net off its hooks! 💥"],
    "chip": ["The AUDACITY! **{s}** floats it over a helpless {k}! 🪶"],
    "knuckleball": ["No spin! It wobbles, it dips, {k} has NO idea! **{s}** scores! 👻"],
    "saved": [
        "DENIED! {k} read **{s}** like an open book! 🧤",
        "{k} devours the shot! **{s}**'s ego just cracked!",
        "WHAT A SAVE! {k} flies across and says NOT TODAY!",
    ],
    "miss": [
        "Off the frame! **{s}** wanted perfection and got nothing! 😱",
        "Skied it! The pressure swallowed **{s}** whole!",
    ],
    "phantom": ["PHANTOM GOAL! Nobody even saw **{s}** strike it! 👻⚡"],
}


# ── Pure game logic (no Discord) ─────────────────────────────────────────────
def ability_key(card: dict) -> str:
    return (card.get("ability") or "").split(":")[0].strip()


class Side:
    def __init__(self, uid, name, lineup, is_bot=False):
        self.uid, self.name, self.is_bot = uid, name, is_bot
        self.lineup = lineup             # [(card, star bonus)] in kicking order
        self.marks = []                  # True = goal
        self.history = []                # directions taken

    # the team member who takes the next kick (the order repeats in sudden death)
    @property
    def card(self):
        return self.lineup[len(self.marks) % len(self.lineup)][0]

    @property
    def bonus(self):
        return self.lineup[len(self.marks) % len(self.lineup)][1]

    @property
    def ability(self):
        return ability_key(self.card)

    @property
    def goals(self):
        return sum(self.marks)

    @property
    def ovr(self):
        return self.card.get("ovr", 65) + self.bonus

    def stat(self, key):
        return self.card.get(key, self.card.get("ovr", 65)) + self.bonus


def keeper_predict(keeper, shooter, rng=random) -> str:
    """The keeper commits BEFORE the shot is chosen; it only knows past kicks."""
    weights = {"L": .37, "C": .26, "R": .37}
    read = keeper["read"]
    if shooter.ability == "World-class Vision":
        read = 0
    if shooter.history and rng.random() < read:
        weights = {d: .15 + shooter.history.count(d) / len(shooter.history) for d in DIRS}
    return rng.choices(DIRS, weights=[weights[d] for d in DIRS])[0]


def roll_shot(rng=random) -> str:
    return rng.choices(list(SHOTS), weights=[v["weight"] for v in SHOTS.values()])[0]


def resolve_kick(shooter, rival, keeper, dive, direction, shot, rng=random):
    """-> (outcome, dive, note). outcome is 'goal', 'saved', 'miss' or 'phantom'."""
    spec, ab, first = SHOTS[shot], shooter.ability, len(shooter.marks) < len(shooter.lineup)
    power = sum(shooter.stat(s) for s in spec["stats"]) / len(spec["stats"])
    miss, save_mult, note = spec["miss"], spec["save"], ""

    if ab == "Weapon" and shooter.goals < rival.goals:
        power, note = power + 15, "⚡ Weapon awakens: trailing fuels the shot!"
    elif ab == "Perfect Playmaker":
        power += 6
    elif ab == "Blue Lock Tactics":
        power += 5
    elif ab == "Predator" and rival.ovr > shooter.ovr:
        power, note = power + 12, "⚡ Predator locks on to stronger prey!"
    elif ab == "Cannon Shot" and first:
        power, note = power + 25, "⚡ Cannon Shot on the opening kick!"
    elif ab == "Berserker":
        power += 4 * len(shooter.marks)
    elif ab == "Samba Dribble" and shot in ("chip", "knuckleball"):
        save_mult, note = save_mult * .75, "⚡ Samba Dribble sells the fake!"
    elif ab == "Genius Touch" and first:
        save_mult, note = save_mult * .5, "⚡ Genius Touch: an impossible first kick!"
    elif ab == "Headband Striker" and rng.random() < .15:
        save_mult, note = save_mult * .3, "⚡ Critical strike!"
    elif ab == "Kaiser":
        miss = 0
    elif ab == "Monster" and dive == direction and rng.random() < .20:
        dive = rng.choice([d for d in DIRS if d != direction])
        note = "⚡ The Monster feints and sends the keeper the wrong way!"

    shooter.history.append(direction)

    if ab == "Phantom Goal" and rng.random() < .10:
        outcome = "phantom"
    elif rng.random() < miss:
        outcome = "miss"
    else:
        gk = (keeper["reflex"] + keeper["reach"]) / 2
        if shot == "chip":
            # a chip is easy for a keeper who stands still and deadly against a dive
            chance = .80 if dive == "C" else (.25 if dive == direction else 0)
            chance *= save_mult
        elif dive == direction:
            base = gk
            if shot == "knuckleball":
                base -= 8
            chance = max(.15, min(.90, .65 + (base - power) / 150)) * save_mult
        else:
            chance = 0
        outcome = "saved" if rng.random() < chance else "goal"

    shooter.marks.append(outcome in ("goal", "phantom"))
    return outcome, dive, note


def winner_of(a, b):
    """The winning Side once the shootout is decided, otherwise None."""
    ta, tb = len(a.marks), len(b.marks)
    if ta <= KICKS and tb <= KICKS:
        if a.goals > b.goals + (KICKS - tb):
            return a
        if b.goals > a.goals + (KICKS - ta):
            return b
    if ta == tb and ta >= KICKS and a.goals != b.goals:
        return a if a.goals > b.goals else b
    return None


def commentary(outcome, shot, name, keeper, rng=random):
    key = shot if outcome == "goal" and shot in LINES and rng.random() < .7 else outcome
    return rng.choice(LINES[key]).format(s=name, k=keeper["name"])


# ── Discord layer ────────────────────────────────────────────────────────────
def setup(g: dict):
    """g = the main bot module's globals()."""
    tree, CARDS = g["tree"], g["CARDS"]
    busy = set()

    def board(a, b, keeper, text, turn=None, final=False):
        def row(s):
            marks = "".join("🟢" if m else "🔴" for m in s.marks)
            marks += "⚪" * max(0, KICKS - len(s.marks))
            arrow = "▶ " if s is turn else ""
            return f"{arrow}**{s.name}** · next: {s.card['name']}\n{marks}  **{s.goals}**"
        sudden = max(len(a.marks), len(b.marks)) >= KICKS and len(a.marks) + len(b.marks) >= 2 * KICKS
        title = "🏆 FULL TIME" if final else ("☠️ SUDDEN DEATH" if sudden else "⚽ PENALTY RUSH")
        e = discord.Embed(title=title, description=f"{row(a)}\n\n{row(b)}\n\n{text}",
                          color=g["C_GOLD"] if final else g["C_BLUE"])
        e.set_footer(text=f"Keeper: {keeper['name']} (AI)  ·  Shot type is random")
        return e

    class ShotView(discord.ui.View):
        def __init__(self, side):
            super().__init__(timeout=None)          # the match loop handles timing
            self.side = side
            self.result = asyncio.get_running_loop().create_future()
            for d, emoji in zip(DIRS, ("⬅️", "⬆️", "➡️")):
                btn = discord.ui.Button(label=DIR_NAME[d], emoji=emoji, row=0,
                                        style=discord.ButtonStyle.primary)
                btn.callback = self._shoot(d)
                self.add_item(btn)

        async def interaction_check(self, i):
            if str(i.user.id) != self.side.uid:
                await i.response.send_message("It's not your kick!", ephemeral=True)
                return False
            return True

        def _shoot(self, d):
            async def cb(i):
                await i.response.defer()
                if not self.result.done():
                    self.result.set_result(d)
            return cb

    class ChallengeView(discord.ui.View):
        def __init__(self, challenger_id, opponent_id):
            super().__init__(timeout=None)
            self.challenger_id, self.opponent_id = challenger_id, opponent_id
            self.result = asyncio.get_running_loop().create_future()

        async def interaction_check(self, i):
            if i.user.id not in (self.challenger_id, self.opponent_id):
                await i.response.send_message("This challenge isn't for you.", ephemeral=True)
                return False
            return True

        async def _answer(self, i, ok):
            await i.response.defer()
            if not self.result.done():
                self.result.set_result(ok)

        @discord.ui.button(label="Accept", style=discord.ButtonStyle.success)
        async def accept(self, i, _):
            if i.user.id != self.opponent_id:
                return await i.response.send_message("Only the challenged player can accept.", ephemeral=True)
            await self._answer(i, True)

        @discord.ui.button(label="Decline / Cancel", style=discord.ButtonStyle.danger)
        async def decline(self, i, _):
            await self._answer(i, False)

    async def edit(msg, **kw):
        try:
            await msg.edit(**kw)
        except discord.HTTPException as ex:
            print(f"[penalty] edit failed: {ex}")

    def make_side(user, wanted=""):
        """-> (Side, error). Uses the named team, else the player's Arena team."""
        uid = str(user.id)
        if uid not in g["load_data"]():
            return None, f"❌ **{user.display_name}** needs to `/start` first."
        p, _, team, err = g["_gl_prepare"](uid, wanted)
        if err:
            return None, f"**{user.display_name}**: {err}"
        cids = [c for c in team["slots"].values() if c in CARDS]
        if len(cids) < KICKS:
            return None, f"❌ **{user.display_name}** needs a full team of {KICKS}. Use `/autoteam`."
        lineup = [(CARDS[c], g["get_card_ovr"](p, c) - CARDS[c]["ovr"]) for c in cids]
        return Side(uid, user.display_name, lineup), None

    def award(side, rival, won, mode):
        """Save stats and pay out. No awaits between load and save."""
        p = g["get_player"](side.uid)
        st = p.setdefault("penalty", {})
        for k in ("wins", "losses", "goals", "kicks", "points", "streak", "best", "rewarded"):
            st.setdefault(k, 0)
        today = time.strftime("%Y-%m-%d", time.gmtime())
        if st.get("day") != today:
            st["day"], st["rewarded"] = today, 0
        st["wins" if won else "losses"] += 1
        st["goals"] += side.goals
        st["kicks"] += len(side.marks)
        st["streak"] = st["streak"] + 1 if won else 0
        st["best"] = max(st["best"], st["streak"])
        mult, points = REWARDS[(mode, won)]
        coins = int(g["WIN_REWARD"] * mult)
        if st["rewarded"] >= DAILY_REWARDED:
            coins = points = 0
        else:
            st["rewarded"] += 1
        p["coins"] = p.get("coins", 0) + coins
        st["points"] += points
        g["save_player"](side.uid, p)
        return f"**{side.name}**: +{coins:,} {g['COIN']} · +{points} pts"

    async def play(msg, a, b, mode):
        keeper = random.choice(KEEPERS)
        order = [a, b]
        random.shuffle(order)
        order.sort(key=lambda s: s.ability != "Lightning Speed")   # stable: speedsters go first
        text = f"**{keeper['name']}** steps onto the line. **{order[0].name}** shoots first!"
        turn = 0
        while True:
            shooter = order[turn % 2]
            rival = b if shooter is a else a
            dive = keeper_predict(keeper, shooter)     # locked in before the shooter picks
            if shooter.is_bot:
                await edit(msg, embed=board(a, b, keeper, f"{text}\n\n*{shooter.name} is lining up...*",
                                            shooter), view=None)
                await asyncio.sleep(2.5)
                direction = random.choice(DIRS)
            else:
                view = ShotView(shooter)
                prompt = f"{text}\n\n<@{shooter.uid}>, pick a direction ({TURN_SECONDS}s)."
                await edit(msg, embed=board(a, b, keeper, prompt, shooter), view=view)
                try:
                    direction = await asyncio.wait_for(view.result, TURN_SECONDS)
                except asyncio.TimeoutError:
                    direction = random.choice(DIRS)
                view.stop()

            shot = roll_shot()
            await edit(msg, embed=board(a, b, keeper, f"**{shooter.card['name']}** runs up... "
                                        f"{SHOTS[shot]['emoji']}", shooter), view=None)
            await asyncio.sleep(1.5)
            striker = shooter.card["name"]     # read before the kick advances the order
            outcome, dive, note = resolve_kick(shooter, rival, keeper, dive, direction, shot)
            text = (f"{SHOTS[shot]['emoji']} {SHOTS[shot]['label']} to the **{DIR_NAME[direction]}** · "
                    f"Keeper went **{DIR_NAME[dive]}**\n{commentary(outcome, shot, striker, keeper)}")
            if note:
                text += f"\n{note}"
            turn += 1
            won = winner_of(a, b)
            if won:
                lost = b if won is a else a
                pay = [award(s, lost if s is won else won, s is won, mode)
                       for s in (won, lost) if not s.is_bot]
                text += f"\n\n👑 **{won.name} WINS {won.goals}-{lost.goals}!**\n" + "\n".join(pay)
                await edit(msg, embed=board(a, b, keeper, text, final=True), view=None)
                return
            await edit(msg, embed=board(a, b, keeper, text), view=None)
            await asyncio.sleep(3)

    @tree.command(name="penalty", description="Penalty Rush: best-of-5 shootout against a player or the AI")
    @app_commands.describe(opponent="Player to challenge (blank = play the AI)",
                           team_name="Your team (blank = your Arena team)")
    async def slash_penalty(interaction: discord.Interaction, opponent: g["MemberOrUser"] = None,
                            team_name: str = ""):
        await interaction.response.defer()
        user = interaction.user
        if opponent is not None and opponent.id == g["bot"].user.id:
            opponent = None
        if opponent is not None and (opponent.id == user.id or opponent.bot or g["_is_banned"](opponent.id)):
            return await interaction.followup.send("❌ You can't challenge that player.", ephemeral=True)
        ids = {str(user.id)} | ({str(opponent.id)} if opponent else set())
        if ids & busy:
            return await interaction.followup.send("⏳ A player is already in a shootout.", ephemeral=True)
        a, err = make_side(user, team_name)
        b = None
        if not err and opponent:
            b, err = make_side(opponent)
        if err:
            return await interaction.followup.send(err, ephemeral=True)

        busy.update(ids)
        try:
            msg = await interaction.followup.send("⚽ **PENALTY RUSH**", wait=True)
            try:    # a channel message stays editable after the 15-minute interaction window
                msg = await interaction.channel.fetch_message(msg.id)
            except (discord.HTTPException, AttributeError):
                pass
            if opponent:
                view = ChallengeView(user.id, opponent.id)
                await edit(msg, content=f"{opponent.mention}, **{user.display_name}** challenges you to "
                                        f"Penalty Rush and brings their team!", view=view)
                try:
                    ok = await asyncio.wait_for(view.result, CHALLENGE_SECONDS)
                except asyncio.TimeoutError:
                    ok = False
                view.stop()
                if not ok:
                    return await edit(msg, content="Challenge cancelled.", view=None)
                await edit(msg, content=None, view=None)
                await play(msg, a, b, "pvp")
            else:
                # AI team: cards close to the player's average OVR
                avg = sum(c["ovr"] + bn for c, bn in a.lineup) / len(a.lineup)
                pool = sorted(CARDS.values(), key=lambda c: abs(c.get("ovr", 65) - avg))[:KICKS * 2]
                picks = random.sample(pool, KICKS)
                b = Side("bot", "Blue Lock AI", [(c, 0) for c in picks], is_bot=True)
                await play(msg, a, b, "bot")
        finally:
            busy.difference_update(ids)

    @slash_penalty.autocomplete("team_name")
    async def _team_ac(interaction: discord.Interaction, current: str):
        return await g["_teams_autocomplete"](interaction, current)

    @tree.command(name="penaltyboard", description="Penalty Rush leaderboard")
    async def slash_penaltyboard(interaction: discord.Interaction):
        await interaction.response.defer()
        rows = [(uid, p["penalty"]) for uid, p in g["load_data"]().items() if p.get("penalty")]
        rows.sort(key=lambda r: (-r[1]["points"], -r[1]["wins"], r[1]["losses"]))
        top = rows[:10]
        names = await asyncio.gather(*(g["_lb_username"](interaction, uid) for uid, _ in top))
        lines = []
        for i, ((_, s), name) in enumerate(zip(top, names)):
            head = ("🥇", "🥈", "🥉")[i] if i < 3 else f"**#{i + 1}**"
            rate = round(100 * s["goals"] / s["kicks"]) if s["kicks"] else 0
            lines.append(f"{head} | **{name}**\n{s['points']} pts · {s['wins']}W {s['losses']}L · "
                         f"{rate}% scored · best streak {s['best']}")
        me = str(interaction.user.id)
        pos = next((i + 1 for i, r in enumerate(rows) if r[0] == me), None)
        e = discord.Embed(title="🥅 Penalty Rush Leaderboard",
                          description="\n".join(lines) or "*No shootouts played yet*", color=g["C_BLUE"])
        if pos:
            e.set_footer(text=f"Your rank: #{pos}")
        await interaction.followup.send(embed=e)

    g["PREFIX_ALIASES"].update({"pk": "penalty", "pen": "penalty", "pklb": "penaltyboard"})
