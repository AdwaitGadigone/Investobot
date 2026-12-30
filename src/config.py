import os
from datetime import time, timezone
from pathlib import Path

from dotenv import load_dotenv

# ROOT_DIR is one level up from src/, so paths work no matter where the script is run from.
ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")

# Syncs slash commands to just this one server instantly, instead of waiting up to an hour for a global sync.
DEV_GUILD_ID = os.getenv("DEV_GUILD_ID") or None

FINNHUB_API_KEY = os.getenv("FINNHUB_API_KEY")
ALPHA_VANTAGE_API_KEY = os.getenv("ALPHA_VANTAGE_API_KEY") or None
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or None

# Supabase's Postgres connection string (transaction pooler URI), the bot's storage since the old local SQLite file got wiped on every bot-hosting.net redeploy.
DATABASE_URL = os.getenv("DATABASE_URL")

# Shown in the bot's Discord presence and used anywhere else the bot points people to the site.
WEBSITE_URL = "https://tradeinvesto.xyz"

# Gates cogs/owner.py's hidden !tell command. ADD ANYONES ID HERE TO ENABLE THEM!!!!!!!!!
OWNER_DISCORD_IDS = {
    534762779626700831,
    429115029250375680,  # Hasauce's ID
    525117024972570644,
}

# How often, in minutes, the scheduler checks tracked tickers, news, and price alerts.
CHECK_INTERVAL_MINUTES = 15

# A stock has to move at least this percent since yesterday's close to count as a "big move".
BIG_MOVE_THRESHOLD_PCT = 5.0

# Higher than BIG_MOVE_THRESHOLD_PCT since this scans well-known tickers nobody has to track, so it should only fire on genuinely wild, newsworthy days.
BREAKING_MOVE_THRESHOLD_PCT = 15.0

# Deliberately not every ticker on the market, that would be slow and trip API rate limits, just names people would recognize if they spiked or crashed.
BREAKING_WATCH_TICKERS = [
    # "Magnificent 7" plus other mega-cap tech
    "AAPL", "MSFT", "GOOGL", "AMZN", "META", "NVDA", "TSLA", "NFLX", "AMD", "INTC",
    "ADBE", "CRM", "ORCL", "IBM", "CSCO", "QCOM", "AVGO", "PYPL", "UBER", "SHOP",
    # Popular retail/consumer names
    "DIS", "NKE", "SBUX", "MCD", "WMT", "KO", "PEP", "COST",
    # Names that are frequently in the news or popular with retail traders
    "GME", "AMC", "PLTR", "COIN", "SOFI", "RIVN", "LCID", "SNAP",
    # Finance and other large caps
    "JPM", "GS", "V", "MA", "BRK-B", "XOM", "CVX", "PFE", "JNJ", "UNH",
    # Other large, widely known names
    "BABA", "TSM", "SONY", "T", "VZ", "BA",
]

# 8:30 AM Eastern, written as a fixed UTC time since Discord's scheduler doesn't know about DST, so this drifts an hour for a few weeks twice a year, fine for a morning summary.
DIGEST_TIME_UTC = time(hour=12, minute=30, tzinfo=timezone.utc)

# An hour after the digest, so the two daily jobs never compete for the same burst of Yahoo requests.
DAILY_PRICES_TIME_UTC = time(hour=13, minute=30, tzinfo=timezone.utc)

# Gemini's free tier has no billing requirement at all, which is what /rating's AI take runs on.
# Pinned to a specific version instead of a "latest" alias: the alias silently moved to gemini-3.7-flash
# once already (5 RPM / 20 RPD free tier, much tighter than the old limits) and caused live 429s.
# gemini-3.8-flash only gets 20 free requests a day, shared with the website, so the fallback below matters.
# Re-verify limits at aistudio.google.com/rate-limit, and bump the version number if Google deprecates this one.
ANALYST_TAKE_MODEL = "gemini-3.8-flash"

# Same model, kept as its own setting in case chat and /rating ever need different tuning.
CHAT_MODEL = "gemini-3.8-flash"

# Steps in when the main model is out of free requests or overloaded. It has its own separate quota.
GEMINI_FALLBACK_MODEL = "gemini-3.5-flash-lite"

# Shared cap across every Gemini call (chat + analyst take + sentiment), kept under the free tier so
# nothing ever bills. Verify gemini-3.8-flash free tier limits at aistudio.google.com/rate-limit if
# 429s appear, and adjust these accordingly.
GEMINI_RPM_LIMIT = 10
GEMINI_RPD_LIMIT = 100

# Per-user slash command cooldowns, seconds between uses of the same command. Light is for simple DB reads/writes.
LIGHT_COOLDOWN_SECONDS = 3

# Heavy is for commands hitting external APIs (Yahoo Finance, Finnhub, Alpha Vantage), those have their own strict limits.
HEAVY_COOLDOWN_SECONDS = 6

# Fail loudly right away instead of a confusing crash later when the bot tries to log in.
if not DISCORD_TOKEN:
    raise RuntimeError("DISCORD_TOKEN is not set. Copy .env.example to .env and fill it in.")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is not set. Copy .env.example to .env and fill it in.")
