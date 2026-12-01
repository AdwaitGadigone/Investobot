import asyncio

import discord
from discord import app_commands
from discord.ext import commands

from config import HEAVY_COOLDOWN_SECONDS
from services import charts, currency, db, fx, market_data
from services.ticker_search import ticker_autocomplete


def _fmt_num(n: float | None) -> str:
    # Turns something like 4897205003506 into 4.90B instead of a wall of digits.
    if n is None:
        return "N/A"
    if abs(n) >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if abs(n) >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if abs(n) >= 1_000:
        return f"{n / 1_000:.2f}K"
    return f"{n:,.0f}"


def _range_bar(current: float, low: float | None, high: float | None, cur: str, width: int = 14) -> str:
    # Shows where the price sits in the 52wk range, e.g. $150.00 [████████░░░░] $210.00
    if low is None or high is None or high <= low:
        return "N/A"

    pct = max(0.0, min(1.0, (current - low) / (high - low)))
    filled = round(pct * width)
    bar = "█" * filled + "░" * (width - filled)
    return f"{currency.fmt_native(low, cur)}  {bar}  {currency.fmt_native(high, cur)}"


def _change_line(quote: dict, is_up: bool) -> str:
    # Plain code block, not ```ansi, Discord's ansi color codes only render on desktop/web, every other
    # client (mobile, some embeds previews, alternate clients) shows the raw escape codes as garbled
    # text instead of gracefully falling back to plain color-less monospace.
    arrow = "▲" if is_up else "▼"
    colored = f"{arrow} {quote['change']:+.2f} ({quote['change_pct']:+.2f}%)"
    prev_close = currency.fmt_native(quote["prev_close"], quote.get("currency"))
    return f"```\n{colored} today, prev close {prev_close}\n```"


def build_quote_embed(quote: dict) -> discord.Embed:
    # Also reused by cogs/scheduler.py, so the automatic alerts look the same as /stock.
    is_up = quote["change"] >= 0
    color = discord.Color.green() if is_up else discord.Color.red()
    cur = quote.get("currency")

    embed = discord.Embed(
        title=f"{quote['name']} ({quote['ticker']})",
        description=f"### {currency.fmt_native(quote['price'], cur)}\n{_change_line(quote, is_up)}",
        color=color,
    )

    embed.add_field(
        name="Day Range",
        value=f"{currency.fmt_native(quote['day_low'], cur)} - {currency.fmt_native(quote['day_high'], cur)}"
        if quote["day_low"] and quote["day_high"]
        else "N/A",
        inline=True,
    )
    embed.add_field(name="Volume", value=_fmt_num(quote["volume"]), inline=True)
    cap = quote["market_cap"]
    cap_value = f"{_fmt_num(cap)} {cur}" if cap and cur and cur != "USD" else f"${_fmt_num(cap)}"
    embed.add_field(name="Market Cap", value=cap_value, inline=True)

    embed.add_field(
        name="52-Week Range",
        value=_range_bar(quote["price"], quote["year_low"], quote["year_high"], cur),
        inline=False,
    )

    embed.set_footer(text=_source_footer(quote))
    return embed


async def _add_converted_field(embed: discord.Embed, quote: dict, guild_id: int, user_id: int) -> None:
    # The opt-in /currency set feature, a no-op field for the ~99.9% of people who never touch that setting.
    cur = quote.get("currency") or "USD"
    pref = await db.get_currency_pref(guild_id, user_id)
    if not pref or pref == cur:
        return

    rate = await fx.get_fx_rate(cur, pref)
    if rate is None:
        return

    embed.add_field(name=f"Converted ({pref})", value=currency.fmt_native(quote["price"] * rate, pref), inline=True)


def _source_footer(quote: dict) -> str:
    # Finnhub's free tier only covers US-listed stocks, CDRs/crypto/international tickers stay on Yahoo's delayed feed.
    if quote.get("price_source") == "finnhub":
        return "Data: real-time price via Finnhub, Yahoo Finance"
    return "Data: Yahoo Finance (delayed)"


async def _build_stock_response(
    ticker: str, range_key: str, guild_id: int = None, user_id: int = None
) -> tuple[discord.Embed, discord.File]:
    # Shared by the initial /stock reply and the range dropdown below, so both build an identical embed and chart.
    range_opts = charts.RANGE_OPTIONS[range_key]

    quote, history, trends, target = await asyncio.gather(
        market_data.get_quote(ticker),
        market_data.get_price_history(ticker, range_opts["period"], range_opts["interval"]),
        market_data.get_recommendation_trends(ticker),
        market_data.get_price_target(ticker),
    )

    embed = build_quote_embed(quote)

    consensus = market_data.summarize_recommendation(trends)
    if consensus:
        emoji, label = consensus
        mean = target.get("targetMean") if target else None
        if not mean:
            # Alpha Vantage backup since Finnhub's target needs a paid plan.
            mean = await market_data.get_price_target_average(ticker)

        target_line = ""
        if mean:
            upside = (mean - quote["price"]) / quote["price"] * 100
            direction = "upside" if upside >= 0 else "downside"
            target_price = currency.fmt_native(mean, quote.get("currency"))
            target_line = f"\nTarget **{target_price}** ({upside:+.1f}% {direction})"

        embed.add_field(
            name="Analyst Consensus",
            value=f"{emoji} **{label}**{target_line}\n*use /rating for the full breakdown*",
            inline=False,
        )

    if guild_id is not None and user_id is not None:
        await _add_converted_field(embed, quote, guild_id, user_id)

    chart_buf = await asyncio.to_thread(charts.build_price_chart, ticker, history, range_key)
    chart_file = discord.File(chart_buf, filename="chart.png")
    embed.set_image(url="attachment://chart.png")

    return embed, chart_file


class RangeSelect(discord.ui.Select):
    # Lets someone flip the chart's timeframe after the fact instead of retyping /stock with a different range.

    def __init__(self, ticker: str, current_range: str):
        self.ticker = ticker
        options = [
            discord.SelectOption(label=opts["label"], value=key, default=(key == current_range))
            for key, opts in charts.RANGE_OPTIONS.items()
        ]
        super().__init__(placeholder="Change the chart range...", options=options)

    async def callback(self, interaction: discord.Interaction):
        range_key = self.values[0]

        # Marks the newly picked option as the one shown as selected next time the dropdown opens.
        for option in self.options:
            option.default = option.value == range_key

        # Refetching and rebuilding the chart takes a couple seconds, defer avoids a failed interaction.
        await interaction.response.defer()

        try:
            embed, chart_file = await _build_stock_response(
                self.ticker, range_key, interaction.guild_id, interaction.user.id
            )
        except (market_data.TickerNotFoundError, market_data.MarketDataTimeoutError):
            return

        await interaction.edit_original_response(embed=embed, attachments=[chart_file], view=self.view)


class StockView(discord.ui.View):
    def __init__(self, ticker: str, current_range: str):
        super().__init__(timeout=600)
        self.message: discord.Message | None = None
        self.add_item(RangeSelect(ticker, current_range))

    async def on_timeout(self):
        # After 10 minutes of no one touching it, disable the dropdown so it doesn't sit there uselessly.
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class Stocks(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="stock", description="Get a full quote, chart, and analyst take for a ticker")
    @app_commands.checks.cooldown(1, HEAVY_COOLDOWN_SECONDS)
    @app_commands.describe(
        ticker="Stock ticker symbol, e.g. AAPL",
        range="How far back the chart should go (defaults to 1 month)",
    )
    @app_commands.choices(
        range=[
            app_commands.Choice(name=opts["label"], value=key)
            for key, opts in charts.RANGE_OPTIONS.items()
        ]
    )
    @app_commands.autocomplete(ticker=ticker_autocomplete)
    async def stock(
        self,
        interaction: discord.Interaction,
        ticker: str,
        range: app_commands.Choice[str] = None,
    ):
        # Fetching everything takes longer than Discord's 3-second reply window, this buys more time.
        await interaction.response.defer()

        ticker = ticker.upper().strip()
        range_key = range.value if range else "1mo"

        try:
            embed, chart_file = await _build_stock_response(ticker, range_key, interaction.guild_id, interaction.user.id)
        except market_data.TickerNotFoundError:
            await interaction.followup.send(
                f"Couldn't find a ticker called `{ticker}`. Double-check the symbol."
            )
            return
        except market_data.MarketDataTimeoutError:
            await interaction.followup.send("Yahoo Finance is being slow right now, try again in a bit.")
            return

        view = StockView(ticker, range_key)
        await interaction.followup.send(embed=embed, file=chart_file, view=view)
        view.message = await interaction.original_response()


async def setup(bot: commands.Bot):
    await bot.add_cog(Stocks(bot))
