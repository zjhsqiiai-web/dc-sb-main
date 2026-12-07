import asyncio
import gc
import os
import random
import re
import time
import aiohttp
import discord
from discord.ext import commands, tasks
from aiohttp import web

try:
    import uvloop
    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
except ImportError:
    pass

# --- ONLY 2 ENV VARIABLES NEEDED ---
RAW_TOKENS = os.getenv("DISCORD_TOKENS", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
PORT = int(os.getenv("PORT", 8080))

# Shared HTTP session across all tokens (minimal RAM + reused TLS sockets)
http_session: aiohttp.ClientSession | None = None

RAGEBAIT_SYSTEM = (
    "You are a real teenager on Discord casually ragebaiting someone in chat. "
    "Rules: 1) Always lowercase. 2) Super short (4 to 14 words max). 3) Sound 100% human, "
    "dismissive, and mildly annoying (natural slang like bro, nah, fr, airball, cope, lil bro). "
    "4) NEVER use quotes, hashtags, or formal grammar. 5) Never use slurs, threats, or self-harm."
)

MEDIA_SAFETY_PROMPT = (
    "You are a strict Discord account safety scanner. Does this image/video frame contain "
    "explicit nudity/NSFW, extreme gore, self-harm, hate symbols, or illegal content that "
    "could get a Discord account banned? Reply with ONLY one word: SAFE or UNSAFE."
)


# --- GROQ HELPERS (TEXT + ZERO-BANDWIDTH VISION) ---
async def groq_text(system: str, user: str, max_tokens: int = 50, temp: float = 0.9) -> str | None:
    if not GROQ_API_KEY or not http_session:
        return None
    payload = {
        "model": "llama-3.1-8b-instant",
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "max_tokens": max_tokens,
        "temperature": temp,
    }
    try:
        async with http_session.post(
            "https://api.groq.com/openai/v1/chat/completions",
            json=payload,
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                return data["choices"][0]["message"]["content"].strip()
    except Exception:
        return None
    return None


async def is_media_unsafe(image_url: str) -> bool:
    """Scans image or MP4 preview frame via URL directly (0 bytes downloaded by Render)."""
    if not GROQ_API_KEY or not http_session:
        return False
    payload = {
        "model": "qwen/qwen3.8-27b",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": MEDIA_SAFETY_PROMPT},
                    {"type": "image_url", "image_url": {"url": image_url}},
                ],
            }
        ],
        "max_tokens": 5,
        "temperature": 0.0,
    }
    try:
        async with http_session.post(
            "https://api.groq.com/openai/v1/chat/completions",
            json=payload,
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            timeout=aiohttp.ClientTimeout(total=12),
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                verdict = data["choices"][0]["message"]["content"].strip().upper()
                return "UNSAFE" in verdict
    except Exception:
        return False
    return False


def get_scan_url(att: discord.Attachment) -> str | None:
    """Returns a direct image URL or a lightweight Discord proxy frame for MP4/video."""
    ctype = (att.content_type or "").lower()
    fname = att.filename.lower()
    if ctype.startswith("image/") or fname.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
        return att.proxy_url or att.url
    if ctype.startswith("video/") or fname.endswith((".mp4", ".mov", ".webm")):
        base = att.proxy_url or att.url
        sep = "&" if "?" in base else "?"
        return f"{base}{sep}format=jpeg&width=512"
    return None


# --- MULTI-TOKEN DELUXE CLIENT ---
class DeluxeBot(commands.Bot):
    def __init__(self):
        super().__init__(
            command_prefix="^",
            self_bot=True,
            chunk_guilds_at_startup=False,  # Cuts ~80% of Gateway traffic
            max_messages=40,                # Prevents RAM growth across multiple tokens
        )
        self.active_slides: dict[int, set[int]] = {}         # {channel_id: {user_ids}}
        self.active_reacts: dict[int, dict[int, str]] = {}   # {channel_id: {user_id: emoji}}
        self.reply_cooldowns: dict[tuple[int, int], float] = {}
        self.vc_target: tuple[int | None, int] | None = None  # (guild_id, channel_id)
        self.mediascan_on: bool = True
        self._register_commands()

    async def confirm_and_vanish(self, msg: discord.Message, text: str, delay: float = 2.0):
        try:
            await msg.edit(content=f"-# ↪ Forwarded\n> {text}")
            await asyncio.sleep(delay)
            await msg.delete()
        except discord.HTTPException:
            pass

    async def join_vc_raw(self, guild_id: int | None, channel_id: int | None):
        """Raw Gateway Opcode 4: 24/7 VC presence with 0 UDP bandwidth and 0 PyNaCl RAM."""
        if self.ws:
            await self.ws.voice_state(guild_id, channel_id, self_mute=True, self_deaf=True)

    async def on_ready(self):
        await self.change_presence(status=discord.Status.online)
        if self.vc_target:
            await self.join_vc_raw(*self.vc_target)
        if not self.keep_online_loop.is_running():
            self.keep_online_loop.start()
        print(f"[+] 24/7 Online: {self.user} ({self.user.id})")

    async def on_resumed(self):
        if self.vc_target:
            await self.join_vc_raw(*self.vc_target)

    async def on_voice_state_update(self, member, before, after):
        """Auto-rejoins locked VC if disconnected or moved."""
        if not self.vc_target or member.id != self.user.id:
            return
        guild_id, target_ch_id = self.vc_target
        if after.channel is None or after.channel.id != target_ch_id:
            await asyncio.sleep(2.5)
            if self.vc_target == (guild_id, target_ch_id):
                await self.join_vc_raw(guild_id, target_ch_id)

    @tasks.loop(minutes=20)
    async def keep_online_loop(self):
        if self.is_ready():
            await self.change_presence(status=discord.Status.online)
        now = time.time()
        for k in [k for k, ts in self.reply_cooldowns.items() if now - ts > 120]:
            self.reply_cooldowns.pop(k, None)

    async def on_message(self, message: discord.Message):
        # 1. Your own messages: run commands OR scan uploaded images/MP4s
        if message.author.id == self.user.id:
            if message.content.startswith("^"):
                await self.process_commands(message)
                return

            if self.mediascan_on and message.attachments:
                for att in message.attachments:
                    scan_url = get_scan_url(att)
                    if scan_url and await is_media_unsafe(scan_url):
                        saved_text = message.content
                        ref = message.reference
                        try:
                            await message.delete()
                            if saved_text:
                                await message.channel.send(saved_text, reference=ref)
                        except discord.HTTPException:
                            pass
                        return
            return

        # 2. ^autoreact check
        react_map = self.active_reacts.get(message.channel.id)
        if react_map and message.author.id in react_map:
            try:
                await asyncio.sleep(random.uniform(0.4, 1.0))
                await message.add_reaction(react_map[message.author.id])
            except discord.HTTPException:
                pass

        # 3. ^aislide check
        targets = self.active_slides.get(message.channel.id)
        if targets and message.author.id in targets:
            key = (message.channel.id, message.author.id)
            now = time.time()
            if now - self.reply_cooldowns.get(key, 0) < 5.0:
                return
            self.reply_cooldowns[key] = now

            content = message.content.strip() or "[sent media]"
            await asyncio.sleep(random.uniform(0.8, 1.9))
            async with message.channel.typing():
                reply = await groq_text(RAGEBAIT_SYSTEM, f"Their message: {content}", 45, 0.95)
                if not reply:
                    reply = random.choice(["bro really hit send on that", "airball ngl", "who asked 💀"])
                await asyncio.sleep(min(4.0, max(1.5, len(reply) * random.uniform(0.045, 0.07))))

            try:
                await message.reply(reply, mention_author=False)
            except discord.HTTPException:
                pass

    def _register_commands(self):
        @self.command()
        async def vc(ctx, raw_channel: str):
            """^vc <channel_id or #channel> — joins VC 24/7 until ^unvc"""
            digits = re.sub(r"\D", "", raw_channel)
            if not digits:
                return await self.confirm_and_vanish(ctx.message, "**ERROR** • pass a valid VC ID")

            ch_id = int(digits)
            ch = self.get_channel(ch_id)
            if ch is None:
                try:
                    ch = await self.fetch_channel(ch_id)
                except discord.HTTPException:
                    return await self.confirm_and_vanish(ctx.message, "**ERROR** • VC not found")

            guild_id = ch.guild.id if hasattr(ch, "guild") and ch.guild else None
            self.vc_target = (guild_id, ch_id)
            await self.join_vc_raw(guild_id, ch_id)
            await self.confirm_and_vanish(ctx.message, f"**VC LOCKED** • connected to `{ch_id}` 24/7")

        @self.command()
        async def unvc(ctx):
            """^unvc — disconnects from locked VC"""
            if not self.vc_target:
                return await self.confirm_and_vanish(ctx.message, "**VC** • not in a locked VC")
            guild_id, _ = self.vc_target
            self.vc_target = None
            await self.join_vc_raw(guild_id, None)
            await self.confirm_and_vanish(ctx.message, "**UNVC** • disconnected cleanly")

        @self.command()
        async def autoreact(ctx, *args):
            """^autoreact <emoji> @u1 @u2 | ^autoreact off"""
            if args and args[0].lower() in ("off", "stop", "clear"):
                self.active_reacts.pop(ctx.channel.id, None)
                return await self.confirm_and_vanish(ctx.message, "**AUTOREACT** • cleared")

            if not args or not ctx.message.mentions:
                return await self.confirm_and_vanish(ctx.message, "**USAGE** • `^autoreact 💀 @user1 @user2`")

            emoji = args[0]
            react_map = self.active_reacts.setdefault(ctx.channel.id, {})
            for u in ctx.message.mentions:
                if u.id != self.user.id:
                    react_map[u.id] = emoji

            await self.confirm_and_vanish(
                ctx.message, f"**AUTOREACT** • `{emoji}` locked on {len(ctx.message.mentions)} user(s)"
            )

        @self.command()
        async def aislide(ctx, *args):
            """^aislide @u1 @u2... | ^aislide off"""
            if args and args[0].lower() in ("off", "stop", "clear"):
                self.active_slides.pop(ctx.channel.id, None)
                return await self.confirm_and_vanish(ctx.message, "**UNSLIDED** • target lock cleared")

            targets = {u.id for u in ctx.message.mentions if u.id != self.user.id}
            if not targets:
                return await self.confirm_and_vanish(ctx.message, "**ERROR** • mention at least one `@user`")

            existing = self.active_slides.setdefault(ctx.channel.id, set())
            existing.update(targets)
            names = ", ".join(u.display_name for u in ctx.message.mentions if u.id != self.user.id)
            await self.confirm_and_vanish(ctx.message, f"**SLIDED** • `{names}` ({len(existing)} active)")

        @self.command()
        async def mediascan(ctx, mode: str = "on"):
            """^mediascan on/off — toggles automatic image/MP4 safety sanitizer"""
            self.mediascan_on = mode.lower() in ("on", "true", "1")
            state = "ON" if self.mediascan_on else "OFF"
            await self.confirm_and_vanish(ctx.message, f"**MEDIASCAN** • `{state}`")

        @self.command()
        async def purge(ctx, amount: int = 10):
            """^purge <amount> — cleans your last messages in Servers, DMs & GCs"""
            amount = max(1, min(amount, 200))
            await ctx.message.delete()
            deleted = 0
            async for msg in ctx.channel.history(limit=None):
                if deleted >= amount:
                    break
                if msg.author.id == self.user.id:
                    try:
                        await msg.delete()
                        deleted += 1
                        await asyncio.sleep(random.uniform(0.65, 1.05))
                    except discord.HTTPException:
                        await asyncio.sleep(2.5)

        @self.command()
        async def safereply(ctx, *, text: str):
            """^safereply <text> — rewrites risky text into a ToS-safe version"""
            safe = await groq_text(
                "Rewrite any Discord ToS-violating text into a safe version keeping the intent. "
                "If already safe, reply ONLY: SAFE.",
                text, 120, 0.2
            )
            await ctx.message.edit(content=text if (not safe or safe == "SAFE") else safe)

        @self.command()
        async def rgb(ctx, *, text: str):
            """^rgb <text> — rate-limit-safe ANSI color cycle"""
            for code in ("31", "33", "32", "36", "34", "35"):
                await ctx.message.edit(content=f"```ansi\n\u001b[1;{code}m{text}\u001b[0m\n```")
                await asyncio.sleep(1.3)

        @self.command()
        async def menu(ctx):
            """^menu — shows all commands and vanishes"""
            text = (
                "**DELUXE (`^`)**\n"
                "> `^vc <id>` / `^unvc` — 24/7 zero-bandwidth VC lock\n"
                "> `^aislide @u1 @u2` / `off` — human ragebait lock\n"
                "> `^autoreact <emoji> @u1` / `off` — auto emoji react\n"
                "> `^mediascan on/off` — auto image & MP4 ToS sanitizer\n"
                "> `^purge <num>` — clean self msgs (Server/DM/GC)\n"
                "> `^safereply <text>` — ToS-safe rewrite\n"
                "> `^rgb <text>` — ANSI rainbow cycle"
            )
            await self.confirm_and_vanish(ctx.message, text, delay=8.0)


# --- RENDER KEEP-ALIVE + GLOBAL GC ---
async def health_check(_):
    return web.Response(text="OK")

async def global_gc_loop():
    while True:
        await asyncio.sleep(1200)
        gc.collect()

async def run_bot(token: str):
    bot = DeluxeBot()
    try:
        await bot.start(token)
    except Exception as e:
        print(f"[!] Token failed: {e}")

async def main():
    global http_session
    http_session = aiohttp.ClientSession()

    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()

    tokens = [t.strip() for t in RAW_TOKENS.split(",") if t.strip()]
    if not tokens:
        raise RuntimeError("Set DISCORD_TOKENS in Render Environment Variables!")

    asyncio.create_task(global_gc_loop())
    await asyncio.gather(*(run_bot(t) for t in tokens))

if __name__ == "__main__":
    asyncio.run(main())
