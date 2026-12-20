import discord
from discord import app_commands
from discord.ext import commands

from config import LIGHT_COOLDOWN_SECONDS, WEBSITE_URL

# Each entry becomes one embed field, grouped by feature instead of one field per command, so the whole list fits in a single embed.
SECTIONS = [
    (
        "📊 Quotes & Charts",
        "`/stock <ticker> [range]` - price, day/52wk range, volume, market cap, a price+volume "
        "chart, and the analyst consensus, all in one embed. `range` picks the chart window: "
        "1 Day, 1 Week, 1 Month (default), 3 Months, 6 Months, Year to Date, 1 Year, or 5 Years.\n"
        "`/compare <ticker1> <ticker2>` - price, market cap, and analyst consensus for two tickers side by side.\n"
        "Don't know the exact ticker? Start typing a company or asset name in any ticker field, like "
        "`stock` or `alert set`, and pick from the live suggestions instead of guessing.",
    ),
    (
        "📈 Market Movers",
        "`/movers` - today's (or this week's/month's/3 months'/year's/5 years', pick from the "
        "dropdown) top gainers, top losers, and most active stocks, filtered to real, well-known "
        "companies. Toggle between the three with the buttons underneath, same data as the "
        "website's Market Movers panel.\n"
        "`/fgi` - the crypto market's Fear & Greed Index right now.",
    ),
    (
        "⭐ Analyst Ratings & Sentiment",
        "`/rating <ticker>` - the full buy/hold/sell breakdown from Wall Street analysts, the "
        "average price target, and an AI-written take explaining why the rating looks the way it "
        "does. This is Investo's replacement for TipRanks.\n"
        "`/sentiment <ticker>` - an AI read on current news sentiment, bullish, bearish, or mixed, "
        "grounded in real recent headlines, not a free-floating score.\n"
        "`/company_overview <ticker>` - business description, sector, industry, and valuation "
        "metrics like P/E, P/B, dividend yield, and beta.",
    ),
    (
        "📰 News",
        "`/news <ticker>` - the 5 most recent headlines for a ticker, each with a link to read more.",
    ),
    (
        "👀 Your Watchlist (private, just for you)",
        "`/watchlist add <tickers>` - add one or more tickers to your own list, separate multiple "
        "with commas or spaces, e.g. `AAPL, MSFT, NVDA`\n"
        "`/watchlist remove <ticker>` - take one off\n"
        "`/watchlist list` - show what's on it",
    ),
    (
        "🌐 Server Tracked List (shared by everyone)",
        "`/track add <tickers>` - add one or more tickers to the server-wide list, separate multiple "
        "with commas or spaces, this is what the automatic updates below actually scan\n"
        "`/track remove <ticker>` - stop tracking a ticker\n"
        "`/track list` - show what the server is tracking",
    ),
    (
        "💼 Your Portfolio (shares you actually own)",
        "`/portfolio buy <ticker> <shares> [price]` - log a buy, blends into your average cost "
        "if you already hold some, leave price blank to use today's live price\n"
        "`/portfolio sell <ticker> <shares>` - log a sell, reduces or closes the position\n"
        "`/portfolio short <ticker> <shares> [price]` - open or add to a short position, leave "
        "price blank to use today's live price. You can't be long and short the same ticker at once\n"
        "`/portfolio cover <ticker> <shares>` - buy back shares to reduce or close a short\n"
        "`/portfolio edit <ticker> [shares] [avg_cost]` - correct a position's numbers directly, no blending\n"
        "`/portfolio remove <ticker>` - fully clear a position\n"
        "`/portfolio capital <amount>` - set how much you've put in in total, shown as its own return "
        "next to your P/L, not derived from any trade\n"
        "`/portfolio view` - see every holding with live profit/loss, plus your totals. Short "
        "positions are tagged (S) and their profit/loss is flipped, since they gain when the price drops\n"
        "`/portfolio chart [range]` - an approximate chart of your total portfolio value over time",
    ),
    (
        "🔔 Alerts & Notifications",
        "`/alert set <ticker> <above/below> <price>` - get DM'd the moment a ticker crosses that price\n"
        "`/alert list` - show your alerts and their ID numbers\n"
        "`/alert remove <alert_id>` - cancel one\n"
        "`/notify` - toggle the Stock Alerts role, anyone with it gets pinged on the automatic updates below\n"
        "`/digest` - toggle a daily DM summarizing your watchlist, sent every morning\n"
        "`/digest_now` - send that DM right now instead of waiting for the morning schedule\n"
        "Slash commands don't work in my DMs, so if you're already in one, just send the word `digest` "
        "instead and I'll send the same thing. The digest also has Buy, Sell, Short, Cover, and Alert "
        "buttons right on it, for logging a trade or setting an alert without leaving the DM.",
    ),
    (
        "🔁 Automatic Updates",
        "Every 15 minutes, Investo checks the server's tracked list for big price moves (5% or more "
        "since yesterday's close) and posts them to whichever channel `/notify` was first run in. It also "
        "watches a fixed list of well-known, popular tickers for genuinely wild moves (15% or "
        "more), even if nobody's tracking them, so something like a mega-cap suddenly spiking "
        "still gets caught. Use `/news` any time to check headlines yourself.",
    ),
    (
        "🤖 Ask Me Anything",
        "@ mention the bot with a question about a stock, investing in general, or a follow-up to "
        "something it already said (reply to its message to keep the thread going), and it'll answer "
        "using an AI that pulls in live prices for any ticker you mention.",
    ),
    (
        "💱 Currency (niche setting)",
        "Prices show in each ticker's real native currency by default (a Paris-listed stock shows EUR, "
        "not a mislabeled $). If you want everything also converted into one currency of your own:\n"
        "`/currency set <code>` - show prices converted into this currency too, e.g. `EUR`, `GBP`, `JPY`\n"
        "`/currency off` - stop converting, back to native currency only\n"
        "`/currency show` - check what you've got set",
    ),
    (
        "💬 Feedback & Status",
        "`/feedback <message> [category]` - send a bug report, suggestion, or general feedback "
        "straight to the bot owner.\n"
        "`/status` - checks Discord latency, the database, Yahoo Finance, and today's Gemini usage, "
        "shows what's actually responding right now.",
    ),
]


def _build_help_embed() -> discord.Embed:
    # One embed, one field per section, this is the entire /help output, no extra clicking needed.
    embed = discord.Embed(
        title="📈 Investo",
        description=f"Everything the bot can do, all in one place. Same data on the web: {WEBSITE_URL}",
        color=discord.Color.blurple(),
    )

    for name, value in SECTIONS:
        embed.add_field(name=name, value=value, inline=False)

    embed.set_footer(text="Data from Yahoo Finance, Finnhub, Alpha Vantage, and Google Gemini")
    return embed


class Help(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="help", description="Shows everything Investo can do")
    @app_commands.checks.cooldown(1, LIGHT_COOLDOWN_SECONDS)
    async def help(self, interaction: discord.Interaction):
        await interaction.response.send_message(embed=_build_help_embed())


async def setup(bot: commands.Bot):
    await bot.add_cog(Help(bot))
