import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands
from discord.http import Route

from config import DEV_GUILD_ID, DISCORD_TOKEN, WEBSITE_URL
from services import log_buffer
from services.db import init_db, sync_bot_guilds

# Sets up basic console logging so we can see what the bot is doing while it runs.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("investo")
# Keeps the last 200 warnings/errors in memory so the owner-only !errors command can show them
# without needing the host's own console, same root logger every cog already logs through.
log_buffer.install()

# Every cog (feature file) the bot loads on startup, add new ones here as the bot grows.
INITIAL_EXTENSIONS = (
    "cogs.stocks",
    "cogs.movers",
    "cogs.watchlist",
    "cogs.analyst",
    "cogs.news",
    "cogs.alerts",
    "cogs.scheduler",
    "cogs.notify",
    "cogs.digest",
    "cogs.server_digest",
    "cogs.portfolio",
    "cogs.help",
    "cogs.chat",
    "cogs.owner",
    "cogs.guild_sync",
    "cogs.feedback",
    "cogs.status",
    "cogs.welcome",
    "cogs.insights",
    "cogs.compare",
    "cogs.currency",
    "cogs.community_insights",
)


class InvestoBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        # Needed so cogs/chat.py can read message text on @ mentions, a privileged intent that also has to be enabled in the Developer Portal or login fails.
        intents.message_content = True
        # Shows up under the bot's name in every server's member list, points people at the site.
        activity = discord.Activity(type=discord.ActivityType.watching, name=WEBSITE_URL.removeprefix("https://"))
        super().__init__(command_prefix="!", intents=intents, activity=activity)
        # A cooldown trip or any other unhandled error would otherwise look like a dead, unresponsive interaction.
        self.tree.on_error = self._on_app_command_error

    async def setup_hook(self):
        # setup_hook runs once automatically, right after login but before the bot starts handling events.
        await init_db()
        await self._update_about_me()

        for ext in INITIAL_EXTENSIONS:
            await self.load_extension(ext)
            log.info("Loaded extension %s", ext)

        # Global sync is what actually registers every slash command in every server the bot is in,
        # not just one. This used to be skipped entirely whenever DEV_GUILD_ID was set, meaning
        # commands never synced anywhere except that one server, real-world proof: a bot list reviewer
        # testing from a fresh server found no working commands at all, not even /help.
        synced = await self.tree.sync()
        log.info("Synced %d global commands (may take up to an hour to propagate to every server)", len(synced))

        if DEV_GUILD_ID:
            # This bot only ever runs as one live deployment, there's no separate local instance that
            # would benefit from an instant per-guild copy on top of the global sync above, and having
            # one showed every command twice in this one server, once from each registration. Clearing
            # any leftover guild-specific commands here undoes that, safe to leave in permanently,
            # it's a no-op once there's nothing left to clear.
            guild = discord.Object(id=int(DEV_GUILD_ID))
            self.tree.clear_commands(guild=guild)
            await self.tree.sync(guild=guild)

    async def _update_about_me(self):
        # Discord.py has no wrapper for this, PATCH applications/@me is a raw call so the "About Me" also plugs the site.
        description = f"Track stocks, crypto, and more. Same watchlists, portfolio, and alerts on the web at {WEBSITE_URL}"
        try:
            await self.http.request(Route("PATCH", "/applications/@me"), json={"description": description})
        except discord.HTTPException:
            log.warning("Could not update application description")

    async def _on_app_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        if isinstance(error, app_commands.CommandOnCooldown):
            message = f"Slow down, you can use this again in {error.retry_after:.1f}s."
        else:
            log.exception("Unhandled app command error", exc_info=error)
            message = "Something went wrong running that, try again in a bit."

        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            log.warning("Could not send error message for interaction %s", interaction.id)

    async def on_ready(self):
        # Fires once the bot has fully connected to Discord's servers.
        log.info("Logged in as %s (id: %s)", self.user, self.user.id)

        # self.guilds isn't reliably populated yet in setup_hook, on_ready is the first point it's guaranteed complete.
        guilds = [(g.id, g.name, g.icon.key if g.icon else None) for g in self.guilds]
        await sync_bot_guilds(guilds)
        log.info("Synced %d guilds to bot_guilds", len(guilds))


async def main():
    bot = InvestoBot()
    async with bot:
        await bot.start(DISCORD_TOKEN)


if __name__ == "__main__":
    import time
    # Python 3.11+ converts an unhandled CancelledError inside asyncio.run() into a KeyboardInterrupt,
    # so a transient network hiccup that drops the WebSocket can kill the process instead of reconnecting.
    # This loop catches that and any other unexpected top-level crash and restarts after a short delay.
    while True:
        try:
            asyncio.run(main())
        except KeyboardInterrupt:
            log.info("Received KeyboardInterrupt, shutting down")
            break
        except Exception as e:
            log.error("Unexpected top-level crash: %s, restarting in 15s", e)
            time.sleep(15)
