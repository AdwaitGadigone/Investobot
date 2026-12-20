import io
import logging
import time

import discord
from discord.ext import commands

from config import OWNER_DISCORD_IDS
from services import log_buffer, market_data

log = logging.getLogger("investo.owner")

try:
    import resource
except ImportError:
    # Windows has no resource module, only ever hit here in local dev, the host itself is Linux.
    resource = None

_start_time = time.monotonic()


class Owner(commands.Cog):
    # Plain prefix command, not app_commands, so this never registers with Discord and never appears in the / panel.

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.command(name="tell", hidden=True)
    async def tell(self, ctx: commands.Context, user_id: int, *, message: str):
        if ctx.author.id not in OWNER_DISCORD_IDS:
            # No reply at all, a wrong-user attempt shouldn't confirm this command even exists.
            return

        if ctx.guild is not None:
            try:
                # Only works in a server, a bot can't delete someone else's message inside a DM.
                await ctx.message.delete()
            except discord.HTTPException:
                pass

        try:
            user = await self.bot.fetch_user(user_id)
            await user.send(message)
            await ctx.author.send(f"Sent to **{user}** ({user_id}).")
        except discord.HTTPException:
            log.warning("Owner !tell failed to DM user %s", user_id)
            await ctx.author.send(f"Couldn't DM user `{user_id}`, they may have DMs closed or the ID is wrong.")

    @commands.command(name="delmsg", hidden=True)
    async def delmsg(self, ctx: commands.Context, message_id: int, channel_id: int = None):
        if ctx.author.id not in OWNER_DISCORD_IDS:
            return

        # Defaults to wherever the command was run, e.g. the same DM the message you're pointing at is sitting in.
        channel = ctx.channel
        if channel_id is not None:
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(channel_id)
                except discord.HTTPException:
                    await ctx.author.send(f"Couldn't find a channel with ID `{channel_id}`.")
                    return

        try:
            target = await channel.fetch_message(message_id)
        except discord.HTTPException:
            await ctx.author.send(f"Couldn't find message `{message_id}` in that channel.")
            return

        if target.author.id != self.bot.user.id:
            # A blanket delete-any-message tool would be a real moderation footgun, this only ever touches its own.
            await ctx.author.send("That message wasn't sent by me, won't delete it.")
            return

        try:
            await target.delete()
            await ctx.author.send(f"Deleted message `{message_id}`.")
        except discord.HTTPException:
            await ctx.author.send(f"Couldn't delete message `{message_id}`, might already be gone.")

        if ctx.guild is not None:
            try:
                await ctx.message.delete()
            except discord.HTTPException:
                pass

    @commands.command(name="stats", hidden=True)
    async def stats(self, ctx: commands.Context):
        if ctx.author.id not in OWNER_DISCORD_IDS:
            return

        guilds = self.bot.guilds
        member_total = sum(g.member_count or 0 for g in guilds)
        uptime = int(time.monotonic() - _start_time)
        hours, remainder = divmod(uptime, 3600)
        minutes, seconds = divmod(remainder, 60)

        # ru_maxrss is KB on Linux (where this actually runs) but bytes on macOS, only matters for local dev.
        if resource is not None:
            rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            mem_str = f"{rss_kb / 1024:.1f} MB"
        else:
            mem_str = "unknown (not on Linux)"

        sizes = market_data.cache_sizes()
        cache_str = ", ".join(f"{name}={count}" for name, count in sizes.items())

        embed = discord.Embed(title="Investo stats", color=discord.Color.blurple())
        embed.add_field(name="Servers", value=str(len(guilds)), inline=True)
        embed.add_field(name="Members reached", value=f"{member_total:,}", inline=True)
        embed.add_field(name="Gateway latency", value=f"{self.bot.latency * 1000:.0f} ms", inline=True)
        embed.add_field(name="Uptime", value=f"{hours}h {minutes}m {seconds}s", inline=True)
        embed.add_field(name="Peak memory", value=mem_str, inline=True)
        embed.add_field(name="In-memory caches", value=cache_str or "none", inline=False)
        await ctx.send(embed=embed)

    @commands.command(name="guilds", hidden=True)
    async def guilds_cmd(self, ctx: commands.Context):
        if ctx.author.id not in OWNER_DISCORD_IDS:
            return

        lines = [
            f"{g.name} (`{g.id}`) - {g.member_count or 0} members"
            for g in sorted(self.bot.guilds, key=lambda g: g.member_count or 0, reverse=True)
        ]
        # Discord's 2000 char message cap, chunk instead of silently truncating the list.
        chunk = ""
        for line in lines:
            if len(chunk) + len(line) + 1 > 1900:
                await ctx.send(f"```\n{chunk}\n```")
                chunk = ""
            chunk += line + "\n"
        if chunk:
            await ctx.send(f"```\n{chunk}\n```")

    @commands.command(name="errors", hidden=True)
    async def errors(self, ctx: commands.Context, count: int = 20):
        if ctx.author.id not in OWNER_DISCORD_IDS:
            return

        recent = log_buffer.get_recent(min(count, 200))
        if not recent:
            await ctx.send("No warnings or errors logged since the last restart.")
            return

        text = "\n".join(recent)
        if len(text) <= 1900:
            await ctx.send(f"```\n{text}\n```")
        else:
            # Too long for one message, a file keeps it readable instead of chunking a wall of log lines.
            buf = io.BytesIO(text.encode())
            await ctx.send(file=discord.File(buf, filename="recent_errors.txt"))

    @commands.command(name="reload", hidden=True)
    async def reload_cog(self, ctx: commands.Context, extension: str):
        if ctx.author.id not in OWNER_DISCORD_IDS:
            return

        name = extension if extension.startswith("cogs.") else f"cogs.{extension}"
        try:
            await self.bot.reload_extension(name)
            await ctx.send(f"Reloaded `{name}`.")
        except commands.ExtensionError as e:
            await ctx.send(f"Couldn't reload `{name}`: {e}")

    @commands.command(name="synccmds", hidden=True)
    async def sync_cmds(self, ctx: commands.Context):
        if ctx.author.id not in OWNER_DISCORD_IDS:
            return

        synced = await self.bot.tree.sync()
        await ctx.send(f"Synced {len(synced)} global slash commands.")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # Relays any DM from someone who isn't an owner straight to every owner, so a !tell reply is actually seen.
        if message.author.bot or message.guild is not None or message.author.id in OWNER_DISCORD_IDS:
            return

        text = message.content or "*(no text)*"
        if message.attachments:
            text += "\n" + "\n".join(a.url for a in message.attachments)

        for owner_id in OWNER_DISCORD_IDS:
            try:
                owner = await self.bot.fetch_user(owner_id)
                await owner.send(f"📩 **{message.author}** (`{message.author.id}`) DMed:\n{text}")
            except discord.HTTPException:
                log.warning("Could not relay DM from %s to owner %s", message.author.id, owner_id)


async def setup(bot: commands.Bot):
    await bot.add_cog(Owner(bot))
