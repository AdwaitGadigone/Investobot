import discord
from discord import app_commands
from discord.ext import commands

from config import LIGHT_COOLDOWN_SECONDS
from services import db

MIN_USERS = 5


class CommunityInsights(commands.Cog):
    # Cross-server aggregate stats, only shown when at least MIN_USERS distinct people contribute to a number, so no one person's holdings/watchlist are ever identifiable.

    insights_group = app_commands.Group(name="insights", description="Aggregate stats across everyone using the bot")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @insights_group.command(name="holdings", description="Most-held tickers across everyone using the bot")
    @app_commands.checks.cooldown(1, LIGHT_COOLDOWN_SECONDS)
    async def holdings(self, interaction: discord.Interaction):
        await interaction.response.defer()
        rows = await db.most_held_tickers(min_holders=MIN_USERS)
        if not rows:
            await interaction.followup.send("Not enough shared holdings yet to show this without risking anyone's privacy.")
            return

        lines = [f"**{r['ticker']}** — held by {r['holders']} people" for r in rows]
        embed = discord.Embed(title="📊 Most Held Tickers", description="\n".join(lines), color=discord.Color.blurple())
        embed.set_footer(text=f"Only tickers held by {MIN_USERS}+ people are shown")
        await interaction.followup.send(embed=embed)

    @insights_group.command(name="watched", description="Most-watched tickers across everyone using the bot")
    @app_commands.checks.cooldown(1, LIGHT_COOLDOWN_SECONDS)
    async def watched(self, interaction: discord.Interaction):
        await interaction.response.defer()
        rows = await db.most_watched_tickers(min_watchers=MIN_USERS)
        if not rows:
            await interaction.followup.send("Not enough shared watchlists yet to show this without risking anyone's privacy.")
            return

        lines = [f"**{r['ticker']}** — watched by {r['watchers']} people" for r in rows]
        embed = discord.Embed(title="👀 Most Watched Tickers", description="\n".join(lines), color=discord.Color.blurple())
        embed.set_footer(text=f"Only tickers watched by {MIN_USERS}+ people are shown")
        await interaction.followup.send(embed=embed)

    @insights_group.command(name="breakdown", description="What everyone's money is in, by asset type")
    @app_commands.checks.cooldown(1, LIGHT_COOLDOWN_SECONDS)
    async def breakdown(self, interaction: discord.Interaction):
        await interaction.response.defer()
        rows = await db.holdings_by_asset_type(min_holders=MIN_USERS)
        if not rows:
            await interaction.followup.send("Not enough shared portfolio data yet to show this without risking anyone's privacy.")
            return

        total = sum(r["total_value"] for r in rows)
        lines = []
        for r in rows:
            pct = (r["total_value"] / total * 100) if total else 0
            lines.append(f"**{r['asset_type']}**: {pct:.1f}% ({r['holders']} people)")
        embed = discord.Embed(title="🧮 Holdings by Asset Type", description="\n".join(lines), color=discord.Color.blurple())
        embed.set_footer(text=f"Only asset types held by {MIN_USERS}+ people are shown, in USD")
        await interaction.followup.send(embed=embed)

    @insights_group.command(name="price", description="Moving average, daily return, and 30-day volatility for a ticker")
    @app_commands.checks.cooldown(1, LIGHT_COOLDOWN_SECONDS)
    @app_commands.describe(ticker="Stock ticker symbol, e.g. AAPL")
    async def price(self, interaction: discord.Interaction, ticker: str):
        await interaction.response.defer()
        ticker = ticker.upper().strip()

        rows = await db.price_stats(ticker)
        if not rows:
            await interaction.followup.send(f"No price history collected for `{ticker}` yet, check back tomorrow.")
            return

        latest = rows[-1]
        embed = discord.Embed(title=f"📈 {ticker} Price Stats", color=discord.Color.blurple())
        embed.add_field(name="Close", value=f"${latest['close']:.2f}", inline=True)
        if latest["ma20"] is not None:
            embed.add_field(name="20-day MA", value=f"${latest['ma20']:.2f}", inline=True)
        if latest["vol30"] is not None:
            embed.add_field(name="30-day Volatility", value=f"{latest['vol30'] * 100:.2f}%", inline=True)
        embed.set_footer(text=f"As of {latest['date']}, based on daily closes collected by the bot")
        await interaction.followup.send(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(CommunityInsights(bot))
