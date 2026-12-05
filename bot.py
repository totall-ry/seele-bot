import asyncio
import io
import json
import logging
import os
import random
import re
import time
from collections import OrderedDict, deque
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from dotenv import load_dotenv
from google import genai
from google.genai import types
from openai import AsyncOpenAI

import media
import persona

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("seele")

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
KEYS = [k.strip() for k in os.getenv("GEMINI_API_KEYS", "").split(",") if k.strip()]
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
MAX_HISTORY = int(os.getenv("MAX_HISTORY", "60"))
MAX_LEARNED = int(os.getenv("MAX_LEARNED_NOTES", "40"))
DEFAULT_CHIME = float(os.getenv("DEFAULT_CHIME_PERCENT", "6")) / 100
DEFAULT_MEDIA_CHIME = float(os.getenv("DEFAULT_MEDIA_CHIME_PERCENT", "30")) / 100
DEFAULT_NAME = float(os.getenv("DEFAULT_NAME_PERCENT", "50")) / 100
DEFAULT_TZ = os.getenv("TIMEZONE", "UTC")
COOLDOWN = int(os.getenv("CHATTER_COOLDOWN_SECONDS", "25"))
DEBOUNCE = float(os.getenv("DEBOUNCE_SECONDS", "2.5"))
READ_MIN = float(os.getenv("READ_DELAY_MIN", "0.6"))
READ_MAX = float(os.getenv("READ_DELAY_MAX", "1.8"))
TYPING_WPM = float(os.getenv("TYPING_WPM", "60"))
RATE_LIMIT = int(os.getenv("RATE_LIMIT_PER_MIN", "10"))
DATA_FILE = "data.json"

# OpenRouter config (free fallback - Gemini, GPT-4o, Claude, Llama Vision)
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "google/gemini-1.5-flash")
OPENROUTER_FALLBACK_MODELS = [
    "google/gemini-1.5-flash",
    "openai/gpt-4o-mini",
    "anthropic/claude-3.5-sonnet",
    "meta-llama/llama-3.2-11b-vision-instruct",
    "qwen/qwen-2-vl-72b-instruct",
]
openrouter_client = None
if OPENROUTER_API_KEY:
    openrouter_client = AsyncOpenAI(
        api_key=OPENROUTER_API_KEY,
        base_url="https://openrouter.ai/api/v1",
    )

# OOC (out of character) detection
OOC_RE = re.compile(r"^\(\(.*\)\)$", re.DOTALL)

if not TOKEN or not KEYS:
    raise SystemExit("Missing DISCORD_TOKEN or GEMINI_API_KEYS in your .env file.")

clients = [genai.Client(api_key=k) for k in KEYS]
key_index = 0
use_thinking_config = os.getenv("THINKING_BUDGET", "0").lower() != "off"

# Gemini's adjustable safety filters. "off" = BLOCK_NONE on the four adjustable categories.
SAFETY_OFF = os.getenv("GEMINI_SAFETY", "off").lower() != "default"
SAFETY_SETTINGS = [
    types.SafetySetting(category=c, threshold="BLOCK_NONE")
    for c in (
        "HARM_CATEGORY_HARASSMENT",
        "HARM_CATEGORY_HATE_SPEECH",
        "HARM_CATEGORY_SEXUALLY_EXPLICIT",
        "HARM_CATEGORY_DANGEROUS_CONTENT",
    )
]

NAME_RE = re.compile(r"\b(seele|vollerei)\b", re.I)
REACT_RE = re.compile(r"\[REACT:\s*([^\]]+?)\s*\]", re.I)
REMEMBER_RE = re.compile(r"\[REMEMBER:\s*([^\]]+?)\s*\]", re.I)
EMOJI_TAG_RE = re.compile(r"<a?:(\w+):\d+>")
EMOJI_NAME_RE = re.compile(r":(\w{2,32}):")
NO_MENTIONS = discord.AllowedMentions.none()
START_TIME = time.time()

# ---------------------------------------------------------------- storage
state: dict = {}
meta = {"dirty": False}
locks: dict = {}
latest: dict = {}
recent_replies: dict = {}
last_media: "OrderedDict[str, list]" = OrderedDict()


def new_cs(enabled: bool = True) -> dict:
    return {
        "enabled": enabled,
        "mood": "default",
        "custom_mood": "",
        "auto_mood": False,
        "seed": str(random.randint(1000, 9999)),
        "scene": "",
        "history": [],
        "notes": [],       # permanent notes you add
        "learned": [],     # facts Seele picked up herself
        "users": {},       # uid -> {"name", "n", "t"} for the bond system
        "chime": DEFAULT_CHIME,
        "media_chime": DEFAULT_MEDIA_CHIME,
        "name_chance": DEFAULT_NAME,
        "idle": False,
        "idle_minutes": 120,
        "tz": DEFAULT_TZ,
        "sleep_start": 1,
        "sleep_end": 8,
        "last_activity": time.time(),
        "last_bot": 0.0,
        "last_bot_ids": [],
    }


def touch():
    meta["dirty"] = True


def load_state():
    global state
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
            log.info("Loaded state for %d channels", len(state))
        except Exception as e:
            log.error("Failed to load state: %s", e)
            state = {}
    for cs in state.values():
        for k, v in new_cs().items():
            cs.setdefault(k, v)


def save_state():
    tmp = DATA_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, DATA_FILE)
        meta["dirty"] = False
    except Exception as e:
        log.error("Failed to save state: %s", e)


def get_cs(channel_id: int, create: bool = False) -> Optional[dict]:
    cs = state.get(str(channel_id))
    if cs is None and create:
        cs = new_cs()
        state[str(channel_id)] = cs
        touch()
    return cs


def trim_history(cs: dict):
    h = cs["history"][-MAX_HISTORY:]
    while h and h[0]["role"] != "user":
        h.pop(0)
    cs["history"] = h


def all_notes(cs: dict) -> list:
    return cs["notes"] + cs["learned"]


def add_learned(cs: dict, fact: str):
    fact = fact.strip()[:200]
    if not fact or fact.lower() in (n.lower() for n in all_notes(cs)):
        return
    cs["learned"].append(fact)
    cs["learned"] = cs["learned"][-MAX_LEARNED:]
    touch()


def remember_media(cid: str, parts: list):
    if parts:
        last_media[cid] = parts
        last_media.move_to_end(cid)
        while len(last_media) > 3:
            last_media.popitem(last=False)


def rate_ok(cid: str) -> bool:
    dq = recent_replies.setdefault(cid, deque())
    now = time.time()
    while dq and now - dq[0] > 60:
        dq.popleft()
    if len(dq) >= RATE_LIMIT:
        return False
    dq.append(now)
    return True


def get_bond_tier(cs: dict, user_id: str) -> str:
    """Get bond tier for a specific user."""
    u = cs["users"].get(user_id)
    if not u:
        return "stranger"
    return persona.bond_tier(u["n"])


# ---------------------------------------------------------------- time / context
def tz_of(cs: dict):
    try:
        return ZoneInfo(cs.get("tz") or DEFAULT_TZ)
    except Exception:
        return timezone.utc


def local_now(cs: dict) -> datetime:
    return datetime.now(tz_of(cs))


def is_sleeping(cs: dict) -> bool:
    s, e, h = cs["sleep_start"], cs["sleep_end"], local_now(cs).hour
    if s == e:
        return False
    return s <= h < e if s < e else (h >= s or h < e)


def guild_emoji_map(guild) -> dict:
    if guild is None:
        return {}
    return {e.name.lower(): e for e in guild.emojis if e.available}


def render_emojis(text: str, guild) -> str:
    emap = guild_emoji_map(guild)
    if not emap:
        return text
    return EMOJI_NAME_RE.sub(lambda m: str(emap[m.group(1).lower()]) if m.group(1).lower() in emap else m.group(0), text)


def make_ctx(cs: dict, channel) -> dict:
    now = local_now(cs)
    guild = getattr(channel, "guild", None)
    recent = sorted(cs["users"].items(), key=lambda kv: kv[1].get("t", 0), reverse=True)[:8]
    lover = next((u["name"] for uid, u in cs["users"].items() if persona.is_lover(uid)), None)
    return {
        "lover": lover,
        "mood_desc": persona.mood_text(cs, now),
        "time_line": persona.time_line(now, is_sleeping(cs)),
        "emojis": list(guild_emoji_map(guild).keys())[:40],
        "bonds": ", ".join(
            f"{u['name']} ({'the person you are deeply in love with' if persona.is_lover(uid) else persona.bond_tier(u['n'])})"
            for uid, u in recent
        ),
    }


def mood_label(cs: dict) -> str:
    if cs["mood"] == "custom":
        return f"custom ({cs['custom_mood']})"
    eff = persona.effective_mood(cs, local_now(cs))
    return f"{eff} (auto)" if cs["auto_mood"] and cs["mood"] == "default" else cs["mood"]


def is_ooc(text: str) -> bool:
    """Check if message is out-of-character ((...))."""
    return bool(OOC_RE.match(text.strip()))


def build_line(message: discord.Message) -> str:
    """Turn a Discord message into the text line stored in her memory."""
    text = EMOJI_TAG_RE.sub(r":\1:", message.clean_content.strip())
    prefix = ""
    ref = message.reference
    if ref and isinstance(ref.resolved, discord.Message) and ref.resolved.author.id != bot.user.id:
        r = ref.resolved
        snippet = EMOJI_TAG_RE.sub(r":\1:", r.clean_content or media.summarize(r))[:120]
        prefix = f'(replying to {r.author.display_name}: "{snippet}") '
    for snap in getattr(message, "message_snapshots", None) or []:
        text += f' (forwarded: "{(getattr(snap, "content", "") or "")[:200]}")'
    shared = media.summarize(message)
    return f"{message.author.display_name}: {prefix}{text} {shared}".strip()


# ---------------------------------------------------------------- gemini
def build_contents(history: list, extra: Optional[str], media_parts: list):
    items = list(history)
    if extra:
        items.append({"role": "user", "text": extra})
    merged = []
    for m in items:
        if merged and merged[-1]["role"] == m["role"]:
            merged[-1]["text"] += "\n" + m["text"]
        else:
            merged.append({"role": m["role"], "text": m["text"]})
    while merged and merged[0]["role"] != "user":
        merged.pop(0)
    if not merged:
        merged = [{"role": "user", "text": "(The chat is empty.)"}]
    contents = [types.Content(role=m["role"], parts=[types.Part(text=m["text"])]) for m in merged]
    if media_parts:
        if contents[-1].role == "user":
            contents[-1].parts = list(contents[-1].parts) + list(media_parts)
        else:
            contents.append(types.Content(role="user", parts=list(media_parts)))
    return contents


async def generate(cs: dict, is_dm: bool, extra: Optional[str], media_parts: list, ctx: dict) -> str:
    global key_index, use_thinking_config
    system = persona.build_system_prompt(cs, is_dm, ctx)
    last_error = None
    dropped = False
    consecutive_503 = 0
    
    # Build messages for OpenAI-compatible API (OpenRouter)
    def build_openrouter_messages(history: list, extra: Optional[str], media_parts: list):
        messages = [{"role": "system", "content": system}]
        for m in history:
            messages.append({"role": m["role"], "content": m["text"]})
        if extra:
            messages.append({"role": "user", "content": extra})
        # Note: media_parts handling for OpenRouter would need conversion
        # For now, we skip media on OpenRouter fallback
        return messages
    
    # Try Gemini first
    for attempt in range(len(clients) + 5):
        mp = [] if dropped else media_parts
        ex = extra
        if dropped and media_parts:
            ex = (extra + "\n" if extra else "") + persona.NOTE_MEDIA_FAIL
        contents = build_contents(cs["history"], ex, mp)
        kwargs = dict(system_instruction=system, temperature=1.0, max_output_tokens=700)
        if SAFETY_OFF:
            kwargs["safety_settings"] = SAFETY_SETTINGS
        if use_thinking_config:
            kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
        try:
            resp = await clients[key_index].aio.models.generate_content(
                model=MODEL, contents=contents, config=types.GenerateContentConfig(**kwargs)
            )
            if not resp.text:
                log.warning("Empty Gemini reply (possibly blocked): %s", getattr(resp, "prompt_feedback", None))
            consecutive_503 = 0
            return (resp.text or "").strip()
        except Exception as e:
            s = str(e)
            if use_thinking_config and "thinking" in s.lower():
                log.info("Disabling thinking config due to error: %s", s[:100])
                use_thinking_config = False
                continue
            
            is_503 = "503" in s or "UNAVAILABLE" in s.upper() or "high demand" in s.lower()
            quota = "429" in s or "RESOURCE_EXHAUSTED" in s or "quota" in s.lower()
            
            if media_parts and not dropped and not quota and not is_503:
                log.warning("Gemini rejected media, retrying without: %s", s[:200])
                dropped = True
                continue
            
            last_error = e
            log.error("[gemini key #%d] %s", key_index + 1, s[:300])
            
            if is_503:
                consecutive_503 += 1
                wait_time = min(2 ** consecutive_503, 30)
                log.warning("Gemini 503 (high demand), waiting %.1fs before retry (attempt %d)", wait_time, consecutive_503)
                await asyncio.sleep(wait_time)
            else:
                consecutive_503 = 0
                await asyncio.sleep(1.0)
            
            key_index = (key_index + 1) % len(clients)
    
    # Gemini exhausted - try OpenRouter fallback
    if openrouter_client:
        log.info("Gemini exhausted, trying OpenRouter fallback...")
        for model in OPENROUTER_FALLBACK_MODELS:
            try:
                messages = build_openrouter_messages(cs["history"], extra, [])
                resp = await openrouter_client.chat.completions.create(
                    model=model,
                    messages=messages,
                    temperature=1.0,
                    max_tokens=700,
                    extra_headers={
                        "HTTP-Referer": "https://github.com/totall-ry/seele-bot",
                        "X-Title": "Seele Discord Bot",
                    }
                )
                text = resp.choices[0].message.content
                if text:
                    log.info("OpenRouter fallback succeeded with %s", model)
                    return text.strip()
            except Exception as e:
                log.warning("OpenRouter %s failed: %s", model, str(e)[:200])
                continue
    
    log.error("All providers (Gemini + OpenRouter) exhausted")
    return "[SKIP]"


def split_message(text: str, limit: int = 1900):
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        yield text[:cut]
        text = text[cut:].lstrip()
    if text:
        yield text


def extract_tags(raw: str):
    reactions = REACT_RE.findall(raw)
    remembers = REMEMBER_RE.findall(raw)
    raw = REMEMBER_RE.sub("", REACT_RE.sub("", raw)).strip()
    return raw, reactions[:2], remembers[:1]


def parse_bubbles(raw: str) -> list:
    if not raw or "[SKIP]" in raw.upper():
        return []
    out = []
    for part in raw.split("|||"):
        part = re.sub(r"^\s*seele( vollerei)?\s*:\s*", "", part.strip(), flags=re.I)
        if part:
            out.extend(split_message(part))
    return out[:5]


def typing_delay(text: str) -> float:
    """Calculate natural typing delay based on text length and complexity."""
    words = max(1, len(text.split()))
    # Base delay from WPM, with variance
    base = words / (TYPING_WPM / 60)
    # Add small delay for punctuation complexity
    punct = text.count("...") * 0.3 + text.count("?") * 0.2 + text.count("!") * 0.2
    delay = base + punct
    # Human variance
    delay *= random.uniform(0.85, 1.25)
    # Clamp to reasonable bounds
    return max(0.6, min(8.0, delay))


async def send_bubbles(channel, bubbles: list, reply_to: Optional[discord.Message] = None) -> list:
    guild = getattr(channel, "guild", None)
    ids = []
    for i, text in enumerate(bubbles):
        text = render_emojis(text, guild)
        async with channel.typing():
            await asyncio.sleep(typing_delay(text))
        msg = None
        if i == 0 and reply_to is not None:
            try:
                msg = await reply_to.reply(text, mention_author=False, allowed_mentions=NO_MENTIONS)
            except discord.HTTPException:
                msg = None
        if msg is None:
            msg = await channel.send(text, allowed_mentions=NO_MENTIONS)
        ids.append(msg.id)
        # Small pause between bubbles (like sending multiple texts)
        if i < len(bubbles) - 1:
            await asyncio.sleep(random.uniform(0.3, 0.8))
    return ids


async def do_reactions(target: discord.Message, tokens: list):
    emap = guild_emoji_map(target.guild)
    for tok in tokens:
        tok = tok.strip()
        m = re.fullmatch(r":(\w+):", tok)
        emoji = emap.get(m.group(1).lower()) if m else tok
        if not emoji:
            continue
        try:
            await target.add_reaction(emoji)
        except Exception:
            pass


async def respond(channel, cs: dict, is_dm: bool, extra: Optional[str] = None,
                  trigger: Optional[discord.Message] = None, reply: bool = False,
                  loud: bool = False, media_parts: Optional[list] = None) -> bool:
    if extra is None and cs["history"] and cs["history"][-1]["role"] == "model":
        extra = persona.NOTE_CONTINUE
    ctx = make_ctx(cs, channel)
    try:
        async with channel.typing():
            raw = await generate(cs, is_dm, extra, media_parts or [], ctx)
    except Exception as e:
        log.error("Gemini failed: %s", e)
        if loud:
            await channel.send(persona.ERROR_TEXT)
        return False

    raw, reactions, remembers = extract_tags(raw)
    for fact in remembers:
        add_learned(cs, fact)
    bubbles = parse_bubbles(raw)
    if reactions and trigger is not None:
        await do_reactions(trigger, reactions)
    if not bubbles:
        if loud and not reactions:
            bubbles = [persona.EMPTY_TEXT]
        else:  # she chose to stay quiet (or only reacted)
            cs["last_bot"] = time.time()
            touch()
            return bool(reactions)

    cs["last_bot"] = time.time()
    cs["history"].append({"role": "model", "text": " ||| ".join(bubbles)})
    trim_history(cs)
    touch()
    cs["last_bot_ids"] = await send_bubbles(channel, bubbles, trigger if reply else None)
    touch()
    return True


# ---------------------------------------------------------------- discord client
intents = discord.Intents.default()
intents.message_content = True  # must ALSO be enabled in the Developer Portal


class SeeleBot(discord.Client):
    def __init__(self):
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        load_state()
        for g in (seele_group, memory_group, mood_group, scene_group):
            self.tree.add_command(g)
        await self.tree.sync()
        asyncio.create_task(save_loop())
        asyncio.create_task(idle_loop())

    async def close(self):
        if meta["dirty"]:
            save_state()
        await super().close()


bot = SeeleBot()


async def save_loop():
    while True:
        await asyncio.sleep(15)
        if meta["dirty"]:
            try:
                save_state()
            except Exception as e:
                print("save failed:", e)


async def idle_loop():
    await bot.wait_until_ready()
    while True:
        await asyncio.sleep(60)
        now = time.time()
        for cid, cs in list(state.items()):
            if not cs.get("enabled") or not cs.get("idle") or is_sleeping(cs):
                continue
            if now - max(cs["last_activity"], cs["last_bot"]) < cs["idle_minutes"] * 60:
                continue
            if random.random() > 0.15:  # so it never fires at an exact minute
                continue
            try:
                channel = bot.get_channel(int(cid)) or await bot.fetch_channel(int(cid))
            except Exception:
                continue
            lock = locks.setdefault(cid, asyncio.Lock())
            if lock.locked() or not rate_ok(cid):
                continue
            async with lock:
                await respond(channel, cs, isinstance(channel, discord.DMChannel), extra=persona.NOTE_IDLE)


@bot.event
async def on_ready():
    await bot.change_presence(activity=discord.CustomActivity(name="📱 texting..."))
    print(f"Logged in as {bot.user} | model: {MODEL} | keys: {len(clients)}")


async def is_reply_to_bot(message: discord.Message) -> bool:
    ref = message.reference
    if not ref or not ref.message_id:
        return False
    if isinstance(ref.resolved, discord.Message):
        return ref.resolved.author.id == bot.user.id
    try:
        m = await message.channel.fetch_message(ref.message_id)
        return m.author.id == bot.user.id
    except Exception:
        return False


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return
    is_dm = message.guild is None
    cs = get_cs(message.channel.id, create=is_dm)
    mentioned = bot.user in message.mentions

    if cs is None or not cs["enabled"]:
        if mentioned and not is_dm:
            await message.reply(
                "U-um... someone with Manage Messages needs to use `/seele enable` in this channel first...",
                mention_author=False, allowed_mentions=NO_MENTIONS,
            )
        return

    raw_text = message.clean_content.strip()
    has_media = media.has_media(message)
    
    # "//" = side chat she ignores completely
    if raw_text.startswith("//"):
        return
    
    # Handle OOC messages ((...))
    if is_ooc(raw_text):
        # Store in history but don't trigger a response
        cid = str(message.channel.id)
        now = time.time()
        cs["history"].append({"role": "user", "text": build_line(message)})
        trim_history(cs)
        cs["last_activity"] = now
        u = cs["users"].setdefault(str(message.author.id), {"name": message.author.display_name, "n": 0, "t": now})
        u["name"], u["n"], u["t"] = message.author.display_name, u["n"] + 1, now
        touch()
        # Seele responds OOC briefly
        ooc_reply = "(( Oh, okay... ))"
        await message.reply(ooc_reply, mention_author=False, allowed_mentions=NO_MENTIONS)
        return
    
    if not (raw_text or has_media or getattr(message, "message_snapshots", None)):
        return

    cid = str(message.channel.id)
    now = time.time()
    latest[(cid, message.author.id)] = message.id
    cs["history"].append({"role": "user", "text": build_line(message)})
    trim_history(cs)
    cs["last_activity"] = now
    u = cs["users"].setdefault(str(message.author.id), {"name": message.author.display_name, "n": 0, "t": now})
    u["name"], u["n"], u["t"] = message.author.display_name, u["n"] + 1, now
    if len(cs["users"]) > 100:
        for k in sorted(cs["users"], key=lambda k: cs["users"][k]["n"])[:10]:
            cs["users"].pop(k)
    touch()

    mode, extra = None, None
    if is_dm or mentioned or await is_reply_to_bot(message):
        mode = "direct"
    elif now - cs["last_bot"] > COOLDOWN:
        if NAME_RE.search(raw_text) and random.random() < cs["name_chance"]:
            mode, extra = "name", persona.NOTE_NAME
        elif not is_sleeping(cs) and random.random() < (cs["media_chime"] if has_media else cs["chime"]):
            mode, extra = "chime", persona.NOTE_CHIME
    if mode is None:
        return

    # wait so rapid-fire messages become ONE reply, then "read" the message
    await asyncio.sleep(DEBOUNCE)
    if latest.get((cid, message.author.id)) != message.id:
        return
    # Reading delay varies by message length and mood
    read_min = READ_MIN
    read_max = READ_MAX
    if cs.get("mood") == "tired" or persona.effective_mood(cs, local_now(cs)) == "tired":
        read_min *= 1.5
        read_max *= 1.5
    await asyncio.sleep(random.uniform(read_min, read_max))

    if not rate_ok(cid):
        if mode == "direct":
            try:
                await message.add_reaction("⏳")
            except Exception:
                pass
        return

    lock = locks.setdefault(cid, asyncio.Lock())
    if mode != "direct" and lock.locked():
        return
    async with lock:
        parts = await media.collect(message)
        remember_media(cid, parts)
        reply = mode == "name" or (mode == "direct" and not is_dm)
        await respond(message.channel, cs, is_dm, extra=extra, trigger=message, reply=reply,
                      loud=(mode == "direct"), media_parts=parts)


# ---------------------------------------------------------------- command helpers
async def need_manage(interaction: discord.Interaction) -> bool:
    if interaction.guild is None:
        return True
    perms = interaction.channel.permissions_for(interaction.user)
    if perms.manage_messages or perms.manage_channels or perms.administrator:
        return True
    await interaction.response.send_message(
        "You need the **Manage Messages** permission in this channel for that.", ephemeral=True
    )
    return False


async def need_cs(interaction: discord.Interaction) -> Optional[dict]:
    cs = get_cs(interaction.channel_id, create=interaction.guild is None)
    if cs is None:
        await interaction.response.send_message(
            "Seele isn't set up in this channel yet. Use `/seele enable` first.", ephemeral=True
        )
    return cs


class Confirm(discord.ui.View):
    def __init__(self, user_id: int):
        super().__init__(timeout=30)
        self.user_id = user_id
        self.value = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    @discord.ui.button(label="Yes, do it", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.value = True
        await interaction.response.defer()
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        self.stop()


async def confirm(interaction: discord.Interaction, prompt: str) -> bool:
    view = Confirm(interaction.user.id)
    await interaction.response.send_message(prompt, view=view, ephemeral=True)
    await view.wait()
    if not view.value:
        await interaction.edit_original_response(content="Cancelled.", view=None)
    return view.value


# ---------------------------------------------------------------- /seele
seele_group = app_commands.Group(name="seele", description="Control Seele's phone")
memory_group = app_commands.Group(name="memory", description="Seele's memory")
mood_group = app_commands.Group(name="mood", description="Seele's mood")
scene_group = app_commands.Group(name="scene", description="Set the scene she's in")


@seele_group.command(name="help", description="Show everything Seele's bot can do")
async def seele_help(interaction: discord.Interaction):
    await interaction.response.send_message(
        "**How she works**\n"
        "• DMs: she always replies. Servers: only in channels where `/seele enable` was used.\n"
        "• She replies when you @ her or reply to her, sometimes when her name is said, and sometimes chimes in or reacts on her own.\n"
        "• She can see images, GIFs, stickers, custom emojis, videos, voice messages, PDFs and text files.\n"
        "• She learns facts about people by herself, and gets more comfortable with people she talks to a lot.\n"
        "• `//` at the start = she ignores it. `((like this))` = out-of-character.\n\n"
        "**/seele** `enable` `disable` `status` `chatter` `schedule` `bond` `say` `nudge` `retry` `ping` `help`\n"
        "**/mood** `set` `reset` `auto`\n"
        "**/scene** `set` `clear`\n"
        "**/memory** `view` `erase` `trim` `notes` `remember` `forget_note` `export` `wipe`\n\n"
        "In servers, anything that changes settings or memory needs Manage Messages (mood, bond and ping are open to everyone).",
        ephemeral=True,
    )


@seele_group.command(name="enable", description="Let Seele text in this channel (or unmute her in a DM)")
async def seele_enable(interaction: discord.Interaction):
    if not await need_manage(interaction):
        return
    cs = get_cs(interaction.channel_id, create=True)
    cs["enabled"] = True
    cs["last_activity"] = time.time()
    touch()
    await interaction.response.send_message("📱 Seele is online in this chat. Be gentle with her~")


@seele_group.command(name="disable", description="Mute Seele here (memory is kept)")
async def seele_disable(interaction: discord.Interaction):
    if not await need_manage(interaction):
        return
    cs = await need_cs(interaction)
    if cs is None:
        return
    cs["enabled"] = False
    touch()
    await interaction.response.send_message("📴 Seele's phone is on silent here. `/seele enable` to bring her back.")


@seele_group.command(name="status", description="Show Seele's settings in this chat")
async def seele_status(interaction: discord.Interaction):
    cs = await need_cs(interaction)
    if cs is None:
        return
    idle = f"on (after ~{cs['idle_minutes']} min of quiet)" if cs["idle"] else "off"
    now = local_now(cs)
    await interaction.response.send_message(
        f"**Active:** {'yes' if cs['enabled'] else 'muted'}\n"
        f"**Mood:** {mood_label(cs)}\n"
        f"**Scene:** {cs['scene'] or 'none'}\n"
        f"**Chime-in chance:** {round(cs['chime'] * 100)}% (media: {round(cs['media_chime'] * 100)}%)\n"
        f"**Name-reply chance:** {round(cs['name_chance'] * 100)}%\n"
        f"**Idle texting:** {idle}\n"
        f"**Local time / sleep:** {now.strftime('%H:%M')} {cs['tz']}, asleep {cs['sleep_start']:02d}:00-{cs['sleep_end']:02d}:00"
        f"{' (asleep now)' if is_sleeping(cs) else ''}\n"
        f"**Memory:** {len(cs['history'])}/{MAX_HISTORY} lines, {len(cs['notes'])} notes, {len(cs['learned'])} learned\n"
        f"**Model:** {MODEL}",
        ephemeral=True,
    )


@seele_group.command(name="chatter", description="Tune how often she texts on her own (no options = show current)")
@app_commands.describe(
    chime_percent="Chance she randomly chimes in on a normal message (0-100)",
    media_percent="Chance she chimes in on images/GIFs/stickers (0-100)",
    name_percent="Chance she replies when someone says her name (0-100)",
    idle="Let her text first after a quiet stretch",
    idle_minutes="How quiet it must be before idle texting (10-1440)",
)
async def seele_chatter(
    interaction: discord.Interaction,
    chime_percent: Optional[app_commands.Range[int, 0, 100]] = None,
    media_percent: Optional[app_commands.Range[int, 0, 100]] = None,
    name_percent: Optional[app_commands.Range[int, 0, 100]] = None,
    idle: Optional[bool] = None,
    idle_minutes: Optional[app_commands.Range[int, 10, 1440]] = None,
):
    cs = await need_cs(interaction)
    if cs is None:
        return
    if all(v is None for v in (chime_percent, media_percent, name_percent, idle, idle_minutes)):
        return await seele_status.callback(interaction)
    if not await need_manage(interaction):
        return
    if chime_percent is not None:
        cs["chime"] = chime_percent / 100
    if media_percent is not None:
        cs["media_chime"] = media_percent / 100
    if name_percent is not None:
        cs["name_chance"] = name_percent / 100
    if idle is not None:
        cs["idle"] = idle
    if idle_minutes is not None:
        cs["idle_minutes"] = idle_minutes
    touch()
    await interaction.response.send_message(
        f"Updated. Chime-in {round(cs['chime'] * 100)}% (media {round(cs['media_chime'] * 100)}%), "
        f"name reply {round(cs['name_chance'] * 100)}%, idle texting {'on' if cs['idle'] else 'off'} ({cs['idle_minutes']} min).",
        ephemeral=True,
    )


@seele_group.command(name="schedule", description="Set her timezone and sleeping hours (no options = show)")
@app_commands.describe(
    tz="Timezone name like Asia/Manila, America/New_York, Europe/London",
    sleep_start="Hour (0-23) she goes to sleep",
    sleep_end="Hour (0-23) she wakes up",
)
async def seele_schedule(
    interaction: discord.Interaction,
    tz: Optional[str] = None,
    sleep_start: Optional[app_commands.Range[int, 0, 23]] = None,
    sleep_end: Optional[app_commands.Range[int, 0, 23]] = None,
):
    cs = await need_cs(interaction)
    if cs is None:
        return
    if tz is None and sleep_start is None and sleep_end is None:
        return await interaction.response.send_message(
            f"Timezone **{cs['tz']}**, local time {local_now(cs).strftime('%H:%M')}. "
            f"Asleep {cs['sleep_start']:02d}:00-{cs['sleep_end']:02d}:00 (no spontaneous texts then).",
            ephemeral=True,
        )
    if not await need_manage(interaction):
        return
    if tz is not None:
        try:
            ZoneInfo(tz)
        except Exception:
            return await interaction.response.send_message(
                "I don't know that timezone. Use names like `Asia/Manila`, `America/New_York` or `Europe/London`.",
                ephemeral=True,
            )
        cs["tz"] = tz
    if sleep_start is not None:
        cs["sleep_start"] = sleep_start
    if sleep_end is not None:
        cs["sleep_end"] = sleep_end
    touch()
    await interaction.response.send_message(
        f"Saved. Timezone **{cs['tz']}** (it's {local_now(cs).strftime('%H:%M')} for her), "
        f"asleep {cs['sleep_start']:02d}:00-{cs['sleep_end']:02d}:00.",
        ephemeral=True,
    )


@seele_group.command(name="bond", description="See how comfortable Seele is with you")
async def seele_bond(interaction: discord.Interaction):
    cs = await need_cs(interaction)
    if cs is None:
        return
    u = cs["users"].get(str(interaction.user.id))
    if not u:
        return await interaction.response.send_message("She doesn't know you yet... talk to her first~", ephemeral=True)
    if persona.is_lover(interaction.user.id):
        return await interaction.response.send_message(
            f"💖 Seele is **deeply in love** with you... ({u['n']} messages together)\n"
            "*She gets flustered whenever your name pops up on her phone.*",
            ephemeral=True,
        )
    await interaction.response.send_message(
        f"💞 Seele feels **{persona.bond_tier(u['n'])}** around you ({u['n']} messages together).", ephemeral=True
    )


@seele_group.command(name="say", description="Make Seele send an exact message (she'll remember saying it)")
@app_commands.describe(text="What she says. Use ||| to split into separate bubbles.")
async def seele_say(interaction: discord.Interaction, text: str):
    if not await need_manage(interaction):
        return
    cs = await need_cs(interaction)
    if cs is None:
        return
    await interaction.response.defer(ephemeral=True)
    bubbles = parse_bubbles(text)
    if not bubbles:
        return await interaction.followup.send("Nothing to send.", ephemeral=True)
    cs["history"].append({"role": "model", "text": " ||| ".join(bubbles)})
    trim_history(cs)
    cs["last_bot"] = time.time()
    cs["last_bot_ids"] = await send_bubbles(interaction.channel, bubbles)
    touch()
    await interaction.followup.send("Sent.", ephemeral=True)


@seele_group.command(name="nudge", description="Make Seele text something spontaneous")
@app_commands.describe(topic="Optional topic idea for her to bring up")
async def seele_nudge(interaction: discord.Interaction, topic: str = ""):
    if not await need_manage(interaction):
        return
    cs = await need_cs(interaction)
    if cs is None:
        return
    await interaction.response.defer(ephemeral=True)
    is_dm = interaction.guild is None
    lock = locks.setdefault(str(interaction.channel_id), asyncio.Lock())
    async with lock:
        ok = await respond(interaction.channel, cs, is_dm, extra=persona.nudge_note(topic[:200]), loud=True)
    await interaction.followup.send("Done." if ok else "She stayed quiet or something failed.", ephemeral=True)


@seele_group.command(name="retry", description="Delete Seele's last reply and have her answer again")
async def seele_retry(interaction: discord.Interaction):
    if not await need_manage(interaction):
        return
    cs = await need_cs(interaction)
    if cs is None:
        return
    if not cs["history"] or cs["history"][-1]["role"] != "model":
        return await interaction.response.send_message("There's no reply to redo.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    # Pop the last model response
    cs["history"].pop()
    # Also pop the user message that triggered it if it's the last one
    if cs["history"] and cs["history"][-1]["role"] == "user":
        # Keep the user message for context, but remove any NOTE_CONTINUE that might have been added
        pass
    for mid in cs["last_bot_ids"]:
        try:
            await interaction.channel.get_partial_message(mid).delete()
        except Exception:
            pass
    cs["last_bot_ids"] = []
    is_dm = interaction.guild is None
    cid = str(interaction.channel_id)
    lock = locks.setdefault(cid, asyncio.Lock())
    async with lock:
        # Retry with the last media if available
        await respond(interaction.channel, cs, is_dm, loud=True, media_parts=last_media.get(cid))
    await interaction.followup.send("Redone.", ephemeral=True)


@seele_group.command(name="ping", description="Bot health: latency, uptime, memory use")
async def seele_ping(interaction: discord.Interaction):
    up = int(time.time() - START_TIME)
    mem = ""
    try:
        import resource
        mem = f"\nPeak RAM: {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024:.0f} MB"
    except Exception:
        pass
    await interaction.response.send_message(
        f"🏓 {bot.latency * 1000:.0f} ms | up {up // 3600}h {(up % 3600) // 60}m | {len(clients)} Gemini key(s) | "
        f"{len(state)} chats{mem}",
        ephemeral=True,
    )


# ---------------------------------------------------------------- /mood
MOOD_CHOICES = [app_commands.Choice(name=k.capitalize(), value=k) for k in persona.MOODS]


@mood_group.command(name="set", description="Change Seele's mood")
@app_commands.describe(preset="Pick a preset mood", custom="Or describe your own (overrides the preset)")
@app_commands.choices(preset=MOOD_CHOICES)
async def mood_set(
    interaction: discord.Interaction,
    preset: Optional[app_commands.Choice[str]] = None,
    custom: Optional[str] = None,
):
    cs = await need_cs(interaction)
    if cs is None:
        return
    if custom:
        cs["mood"], cs["custom_mood"] = "custom", custom[:300]
    elif preset:
        cs["mood"], cs["custom_mood"] = preset.value, ""
    else:
        return await interaction.response.send_message(
            f"Current mood: **{mood_label(cs)}**. Pick a preset or write a custom one.", ephemeral=True
        )
    touch()
    await interaction.response.send_message(f"💭 Seele's mood is now **{mood_label(cs)}**.")


@mood_group.command(name="reset", description="Put Seele back to her normal self")
async def mood_reset(interaction: discord.Interaction):
    cs = await need_cs(interaction)
    if cs is None:
        return
    cs["mood"], cs["custom_mood"] = "default", ""
    touch()
    await interaction.response.send_message("💭 Seele's mood is back to normal.")


@mood_group.command(name="auto", description="Let her mood drift naturally with the time of day")
async def mood_auto(interaction: discord.Interaction, enabled: bool):
    cs = await need_cs(interaction)
    if cs is None:
        return
    cs["auto_mood"] = enabled
    touch()
    await interaction.response.send_message(
        f"💭 Auto mood is **{'on' if enabled else 'off'}**. "
        + ("(It only applies while her mood is 'default'.)" if enabled else "")
    )


# ---------------------------------------------------------------- /scene
@scene_group.command(name="set", description="Describe where/when the roleplay is happening")
@app_commands.describe(description="e.g. 'Late night on the Hyperion, the two of you are alone in the lounge.'")
async def scene_set(interaction: discord.Interaction, description: app_commands.Range[str, 1, 500]):
    if not await need_manage(interaction):
        return
    cs = await need_cs(interaction)
    if cs is None:
        return
    cs["scene"] = description
    touch()
    await interaction.response.send_message(f"🎬 Scene set: *{description}*")


@scene_group.command(name="clear", description="Remove the current scene")
async def scene_clear(interaction: discord.Interaction):
    if not await need_manage(interaction):
        return
    cs = await need_cs(interaction)
    if cs is None:
        return
    cs["scene"] = ""
    touch()
    await interaction.response.send_message("🎬 Scene cleared.")


# ---------------------------------------------------------------- /memory
@memory_group.command(name="view", description="See what Seele remembers from this chat")
@app_commands.describe(count="How many recent lines to show (1-50)")
async def memory_view(interaction: discord.Interaction, count: app_commands.Range[int, 1, 50] = 10):
    cs = await need_cs(interaction)
    if cs is None:
        return
    lines = []
    for m in cs["history"][-count:]:
        body = m["text"].replace(" ||| ", " | ")[:220]
        lines.append(("📱 Seele: " if m["role"] == "model" else "💬 ") + body)
    text = "\n".join(lines) or "*(nothing yet)*"
    header = f"**Memory:** {len(cs['history'])}/{MAX_HISTORY} lines, {len(all_notes(cs))} notes\n\n"
    if len(header + text) > 1900:
        text = "…" + text[-(1900 - len(header)):]
    await interaction.response.send_message(header + text, ephemeral=True)


@memory_group.command(name="erase", description="Erase the chat history (keeps notes and settings)")
async def memory_erase(interaction: discord.Interaction):
    if not await need_manage(interaction):
        return
    cs = await need_cs(interaction)
    if cs is None:
        return
    if await confirm(interaction, "Erase Seele's chat memory for this channel? Notes and settings stay."):
        cs["history"], cs["last_bot_ids"] = [], []
        touch()
        await interaction.edit_original_response(content="🧹 Chat memory erased.", view=None)


@memory_group.command(name="trim", description="Forget only the last N lines (undo a bad moment)")
async def memory_trim(interaction: discord.Interaction, count: app_commands.Range[int, 1, 50]):
    if not await need_manage(interaction):
        return
    cs = await need_cs(interaction)
    if cs is None:
        return
    removed = min(count, len(cs["history"]))
    if removed:
        cs["history"] = cs["history"][:-removed]
        touch()
    await interaction.response.send_message(f"Forgot the last {removed} line(s).", ephemeral=True)


@memory_group.command(name="notes", description="List facts Seele always remembers (yours + ones she learned)")
async def memory_notes(interaction: discord.Interaction):
    cs = await need_cs(interaction)
    if cs is None:
        return
    lines = []
    for i, n in enumerate(all_notes(cs), 1):
        lines.append(f"{i}. {n}" + ("" if i <= len(cs["notes"]) else " *(learned)*"))
    await interaction.response.send_message(
        ("**Notes**\n" + "\n".join(lines) if lines else "*(no notes yet)*")[:1900], ephemeral=True
    )


@memory_group.command(name="remember", description="Add a permanent fact (e.g. your name, preferences)")
@app_commands.describe(note="e.g. 'The Captain's name is Alex and they like tea.'")
async def memory_remember(interaction: discord.Interaction, note: app_commands.Range[str, 1, 300]):
    if not await need_manage(interaction):
        return
    cs = await need_cs(interaction)
    if cs is None:
        return
    if len(cs["notes"]) >= 30:
        return await interaction.response.send_message("Note limit reached (30). Remove one first.", ephemeral=True)
    cs["notes"].append(note)
    touch()
    await interaction.response.send_message(f"📝 Saved note #{len(cs['notes'])}.", ephemeral=True)


@memory_group.command(name="forget_note", description="Delete a note by its number (see /memory notes)")
async def memory_forget_note(interaction: discord.Interaction, number: int):
    if not await need_manage(interaction):
        return
    cs = await need_cs(interaction)
    if cs is None:
        return
    if not 1 <= number <= len(all_notes(cs)):
        return await interaction.response.send_message("No note with that number.", ephemeral=True)
    gone = cs["notes"].pop(number - 1) if number <= len(cs["notes"]) else cs["learned"].pop(number - 1 - len(cs["notes"]))
    touch()
    await interaction.response.send_message(f"Removed: {gone}", ephemeral=True)


@memory_group.command(name="export", description="Download the memory as a text file")
async def memory_export(interaction: discord.Interaction):
    cs = await need_cs(interaction)
    if cs is None:
        return
    out = ["# Notes"] + [f"- {n}" for n in all_notes(cs)] + ["", "# Chat history"]
    out += [("Seele: " if m["role"] == "model" else "") + m["text"].replace(" ||| ", "\n        ") for m in cs["history"]]
    file = discord.File(io.BytesIO("\n".join(out).encode("utf-8")), filename="seele_memory.txt")
    await interaction.response.send_message(file=file, ephemeral=True)


@memory_group.command(name="wipe", description="Erase EVERYTHING: history, notes, bonds, mood and scene")
async def memory_wipe(interaction: discord.Interaction):
    if not await need_manage(interaction):
        return
    cs = await need_cs(interaction)
    if cs is None:
        return
    if await confirm(interaction, "⚠️ Wipe history, notes, bonds, mood and scene for this channel?"):
        cs["history"], cs["notes"], cs["learned"], cs["users"], cs["last_bot_ids"] = [], [], [], {}, []
        cs["mood"], cs["custom_mood"], cs["scene"] = "default", "", ""
        touch()
        await interaction.edit_original_response(content="🗑️ Everything wiped. Seele is a blank slate.", view=None)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error):
    print("command error:", error)
    msg = "S-sorry, something went wrong with that command."
    if interaction.response.is_done():
        await interaction.followup.send(msg, ephemeral=True)
    else:
        await interaction.response.send_message(msg, ephemeral=True)


if __name__ == "__main__":
    bot.run(TOKEN)
