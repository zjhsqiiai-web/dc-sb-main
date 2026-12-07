import asyncio
import gc
import os
import random
import time
import aiohttp
import discord
from discord.ext import commands, tasks
from aiohttp import web

# --- CONFIG (Set these in Render Environment Variables) ---
TOKEN = os.getenv("DISCORD_TOKEN", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
PORT = int(os.getenv("PORT", 8080))
DEFAULT_STATUS = os.getenv("CUSTOM_STATUS", "dnd • busy")

bot = commands.Bot(
    command_prefix="^",
    self_bot=True,
    chunk_guilds_at_startup=False,  # Crucial: saves ~80% of Gateway bandwidth on Render
    max_messages=100                # Keeps RAM flat during 24/7 uptime
)

# Shared HTTP session (reuses TLS connections to save bandwidth & latency)
http_session: aiohttp.ClientSession | None = None

# Active ^aislide targets per channel: {channel_id: set(user_ids)}
active_slides: dict[int, set[int]] = {}
# Anti-spam cooldown so if a target sends 5 messages fast, you only reply once
reply_cooldowns: dict[tuple[int, int], float] = {}


# --- 1. RENDER KEEP-ALIVE + 24/7 AUTO-CLEANER ---
async def health_check(request):
    return web.Response(text="Deluxe Engine: ONLINE (DND)")

async def start_webserver():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

@tasks.loop(minutes=30)
async def auto_cleaner():
    """Keeps RAM, cooldown caches, and temp files clean forever."""
    now = time.time()
    stale = [k for k, ts in reply_cooldowns.items() if now - ts > 120]
    for k in stale:
        reply_cooldowns.pop(k, None)

    if os.path.isdir("temp_media"):
        for f in os.listdir("temp_media"):
            path = os.path.join("temp_media", f)
            if os.path.isfile(path) and (now - os.path.getmtime(path)) > 1800:
                try:
                    os.remove(path)
                except OSError:
                    pass
    gc.collect()

@tasks.loop(minutes=25)
async def keep_dnd_locked():
    """Periodically enforces DND presence in case Discord resets idle status."""
    if bot.is_ready():
        await bot.change_presence(
            status=discord.Status.dnd,
            activity=discord.CustomActivity(name=DEFAULT_STATUS)
        )

@bot.event
async def on_ready():
    global http_session
    if http_session is None or http_session.closed:
        http_session = aiohttp.ClientSession()

    await bot.change_presence(
        status=discord.Status.dnd,
        activity=discord.CustomActivity(name=DEFAULT_STATUS)
    )
    if not auto_cleaner.is_running():
        auto_cleaner.start()
    if not keep_dnd_locked.is_running():
        keep_dnd_locked.start()
    print(f"[+] Deluxe Online (DND) as {bot.user}")


# --- 2. GROQ HUMAN RAGEBAIT & SAFETY ENGINE ---
async def call_groq(system_prompt: str, user_prompt: str, max_tokens: int = 60, temp: float = 0.9) -> str | None:
    if not GROQ_API_KEY or http_session is None:
        return None
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"}
    payload = {
        "model": "llama-3.1-8b-instant",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt}
        ],
        "max_tokens": max_tokens,
        "temperature": temp
    }
    try:
        async with http_session.post(url, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status == 200:
                data = await resp.json()
                return data["choices"][0]["message"]["content"].strip()
    except Exception:
        return None
    return None

RAGEBAIT_SYSTEM = (
    "You are a real teenager on Discord casually ragebaiting someone in chat. "
    "Rules: 1) Always lowercase. 2) Super short (4 to 14 words max). 3) Sound 100% human, "
    "dismissive, and mildly annoying (use natural internet slang like bro, nah, fr, airball, "
    "cope, lil bro, crying rn, who asked). 4) NEVER use quotation marks, hashtags, or formal grammar. "
    "5) Never use slurs, threats, or self-harm so the account stays safe."
)


# --- 3. ^aislide (UNLIMITED TARGETS + FORWARDED-STYLE CONFIRM + AUTO-DELETE) ---
@bot.command()
async def aislide(ctx, *args):
    """
    ^aislide @user1 @user2 ... (unlimited targets)
    ^aislide off               (stops in current channel/GC)
    """
    if args and args[0].lower() in ("off", "stop", "clear"):
        active_slides.pop(ctx.channel.id, None)
        await ctx.message.edit(content="-# ↪ Forwarded\n> **UNSLIDED** • target lock cleared")
        await asyncio.sleep(2.0)
        await ctx.message.delete()
        return

    targets = {u.id for u in ctx.message.mentions if u.id != bot.user.id}
    if not targets:
        await ctx.message.edit(content="-# ↪ Forwarded\n> **ERROR** • mention at least one `@user`")
        await asyncio.sleep(2.0)
        await ctx.message.delete()
        return

    # Merge with existing targets in this channel so you can keep adding people
    existing = active_slides.setdefault(ctx.channel.id, set())
    existing.update(targets)

    names = ", ".join(u.display_name for u in ctx.message.mentions if u.id != bot.user.id)
    confirm_msg = f"-# ↪ Forwarded\n> **SLIDED** • locked on `{names}` ({len(existing)} active)"
    await ctx.message.edit(content=confirm_msg)
    await asyncio.sleep(2.2)
    await ctx.message.delete()


@bot.event
async def on_message(message):
    # Handle your own commands
    if message.author.id == bot.user.id:
        await bot.process_commands(message)
        return

    # Check ^aislide target lock
    targets = active_slides.get(message.channel.id)
    if not targets or message.author.id not in targets:
        return

    # Ignore empty messages (e.g., pure stickers/embeds with no text)
    content = message.content.strip() or "[sent an attachment/meme]"

    # 5-second per-user cooldown so rapid spam doesn't trigger multiple replies
    key = (message.channel.id, message.author.id)
    now = time.time()
    if now - reply_cooldowns.get(key, 0) < 5.0:
        return
    reply_cooldowns[key] = now

    # Small natural reaction delay before typing starts (0.8s - 2.0s)
    await asyncio.sleep(random.uniform(0.8, 2.0))

    async with message.channel.typing():
        reply = await call_groq(
            RAGEBAIT_SYSTEM,
            f"Their message: {content}",
            max_tokens=45,
            temp=0.95
        )
        if not reply:
            reply = random.choice(["bro really typed that out and hit send", "airball ngl", "who let bro speak 💀"])

        # Realistic typing duration scaled to reply length
        typing_time = min(4.2, max(1.6, len(reply) * random.uniform(0.045, 0.07)))
        await asyncio.sleep(typing_time)

    try:
        await message.reply(reply, mention_author=False)
    except discord.HTTPException:
        pass


# --- 4. ^purge <amount> (SERVERS, DMS & GROUP CHATS) ---
@bot.command()
async def purge(ctx, amount: int = 10):
    """Deletes your last <amount> messages cleanly in any channel, DM, or GC."""
    amount = max(1, min(amount, 200))  # Cap at 200 per run for account safety
    await ctx.message.delete()

    deleted = 0
    async for msg in ctx.channel.history(limit=None):
        if deleted >= amount:
            break
        if msg.author.id == bot.user.id:
            try:
                await msg.delete()
                deleted += 1
                # Human-safe jitter delay prevents 429 rate-limit flags
                await asyncio.sleep(random.uniform(0.65, 1.05))
            except discord.HTTPException:
                await asyncio.sleep(2.5)


# --- 5. DELUXE UTILITIES (^rgb, ^safereply, ^dnd, ^menu) ---
@bot.command()
async def rgb(ctx, *, text: str):
    """Cycles ANSI colors across your text safely."""
    for code in ("31", "33", "32", "36", "34", "35"):
        await ctx.message.edit(content=f"```ansi\n\u001b[1;{code}m{text}\u001b[0m\n```")
        await asyncio.sleep(1.3)

@bot.command()
async def safereply(ctx, *, text: str):
    """Rewrites risky text into a Discord ToS-safe version before leaving it up."""
    safe = await call_groq(
        "Rewrite any Discord ToS-violating message into a safe, calm version with the same intent. "
        "If already safe, reply ONLY with: SAFE.",
        text,
        max_tokens=120,
        temp=0.2
    )
    await ctx.message.edit(content=text if (not safe or safe == "SAFE") else safe)

@bot.command()
async def dnd(ctx, *, status_text: str):
    """Live-updates your 24/7 DND custom status."""
    global DEFAULT_STATUS
    DEFAULT_STATUS = status_text
    await bot.change_presence(
        status=discord.Status.dnd,
        activity=discord.CustomActivity(name=DEFAULT_STATUS)
    )
    await ctx.message.edit(content=f"-# ↪ Forwarded\n> **DND UPDATED** • `{status_text}`")
    await asyncio.sleep(2.0)
    await ctx.message.delete()

@bot.command()
async def menu(ctx):
    """Shows all deluxe commands and auto-deletes after 8 seconds."""
    text = (
        "-# ↪ Forwarded\n"
        "> **DELUXE COMMANDS (`^`)**\n"
        "> `^aislide @u1 @u2` — lock human ragebait on unlimited users\n"
        "> `^aislide off` — stop target lock in this chat\n"
        "> `^purge <num>` — clean your last `<num>` msgs (Server/DM/GC)\n"
        "> `^rgb <text>` — ANSI rainbow cycle\n"
        "> `^safereply <text>` — ToS-safe auto-rewrite\n"
        "> `^dnd <status>` — update 24/7 DND status"
    )
    await ctx.message.edit(content=text)
    await asyncio.sleep(8.0)
    await ctx.message.delete()


async def main():
    await start_webserver()
    await bot.start(TOKEN)

if __name__ == "__main__":
    asyncio.run(main())
