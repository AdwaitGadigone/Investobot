import asyncio
import logging
from datetime import datetime, timezone

import discord
from discord.ext import commands, tasks

from config import (
    BIG_MOVE_THRESHOLD_PCT,
    BREAKING_MOVE_THRESHOLD_PCT,
    BREAKING_WATCH_TICKERS,
    CHECK_INTERVAL_MINUTES,
    DAILY_PRICES_TIME_UTC,
    DIGEST_TIME_UTC,
)
from cogs.alerts import _set_alert
from cogs.portfolio import _buy_position, _cover_position, _pl_dollar, _sell_position, _short_position
from cogs.stocks import build_quote_embed
from services import currency, db, fx, insights, market_data

log = logging.getLogger("investo.scheduler")


# CDR tickers (WDC.TO, TSLA.TO, XEQT.TO...) run 2-4 chars longer than a plain US ticker, a fixed <6
# padding looked fine until one of those showed up and threw off every column after it for the rest
# of the list, this cap is generous enough for the longest realistic symbol without wasting space
# on every line just because one CDR happened to be in the list.
_MAX_TICKER_WIDTH = 10


def _ticker_width(tickers) -> int:
    # Computed per-list instead of a single global constant, so a watchlist of only short tickers still
    # aligns tight, this is what actually guarantees every column lines up regardless of what's in it.
    return min(max((len(t) for t in tickers), default=6), _MAX_TICKER_WIDTH)


def _dollar_str(amount: float) -> str:
    # "+$1,234.56" / "-$1,234.56", used anywhere a raw dollar change or P/L amount is shown, not just a
    # plain price, the sign belongs before the $ to read naturally instead of "$+1,234.56".
    return f"{'+' if amount >= 0 else '-'}${abs(amount):,.2f}"


def _digest_widths(quotes, ticker_width: int) -> tuple[int, int, int, int]:
    # Every numeric column sized to the actual numbers in THIS list, not a fixed guess, a watchlist of
    # small, cheap movers doesn't need room reserved for a four-figure price swing that never shows up
    # in it, that reserved space was just dead whitespace stretching the line out, fine on a wide desktop
    # window but genuinely ugly (and sometimes forces horizontal scrolling) on a narrow phone screen.
    # Measures the WHOLE formatted string ("$289.52" or "135.50 CAD"), not just the digits, a table
    # mixing USD and non-USD rows needs the real rendered length to size this column correctly.
    price_width = max((len(currency.fmt_native(q["price"], q.get("currency"))) for q in quotes), default=6)
    pct_width = max((len(f"{q['change_pct']:+.2f}%") for q in quotes), default=6)
    dollar_width = max((len(_dollar_str(q["change"])) for q in quotes), default=6)
    return ticker_width, price_width, pct_width, dollar_width


def _digest_line(quote: dict, widths: tuple[int, int, int, int]) -> str:
    # Plain line, not ANSI-colored: ```ansi code blocks only render color on desktop/web Discord, every
    # other client shows the raw escape codes as broken, misaligned text instead of falling back cleanly.
    # One line per ticker in the digest DM, today's move shown as both percent and a real dollar amount.
    ticker_width, price_width, pct_width, dollar_width = widths
    is_up = quote["change_pct"] >= 0
    # Plain ASCII, not the ▲/▼ triangle glyphs, those aren't part of every font's actual monospace
    # character set and can render at a slightly different width than a real character on some
    # platforms, throwing every column after it out of line for that one row.
    arrow = "^" if is_up else "v"
    price_str = currency.fmt_native_padded(quote["price"], quote.get("currency"), price_width)
    pct_str = f"{quote['change_pct']:+.2f}%"
    return (
        f"{quote['ticker']:<{ticker_width}} {price_str}  "
        f"{arrow}{pct_str:>{pct_width}}  {_dollar_str(quote['change']):>{dollar_width}}"
    )


def _portfolio_row(p: dict, quote: dict) -> dict:
    # Precomputes every displayed value once, shared by the width pass below and the line-building pass,
    # so the two can never disagree on what a position's numbers actually are.
    price = quote["price"]
    direction = p["direction"]
    value = p["shares"] * price
    cost = p["shares"] * p["cost_basis"]
    # _pl_dollar (imported from cogs.portfolio) is the one place this math lives, a short profits when
    # price falls below what it was shorted at, the opposite of a long, every caller routes through it
    # instead of recomputing the sign flip its own way.
    pl_dollar = _pl_dollar(direction, p["shares"], p["cost_basis"], price)
    pl_pct = (pl_dollar / cost * 100) if cost else 0.0
    # A trailing " S" tag, not a symbol, same reasoning as the ^/v swap elsewhere in this file, a real
    # character can't drift out of alignment on a client whose ansi code block isn't perfectly monospace.
    display_ticker = f"{p['ticker']} S" if direction == "short" else p["ticker"]
    return {
        "ticker": display_ticker,
        "is_short": direction == "short",
        "currency": quote.get("currency") or "USD",
        "value": value,
        # Full formatted string ("$1,234.56" or "1,234.56 CAD"), same reasoning as price_width above,
        # this is what actually gets measured for the column width, not the bare number.
        "value_str": currency.fmt_native(value, quote.get("currency") or "USD"),
        "today_pct": quote["change_pct"],
        "today_str": f"{quote['change_pct']:+.2f}%",
        "pl_pct": pl_pct,
        "pl_pct_str": f"{pl_pct:+.2f}%",
        "pl_dollar_str": _dollar_str(pl_dollar),
    }


def _portfolio_digest_widths(rows: list[dict], ticker_width: int) -> tuple[int, int, int, int, int]:
    # Same reasoning as _digest_widths above, sized to this specific portfolio's actual numbers.
    value_width = max((len(r["value_str"]) for r in rows), default=6)
    pct_width = max((len(r["today_str"]) for r in rows), default=6)
    pl_pct_width = max((len(r["pl_pct_str"]) for r in rows), default=6)
    pl_dollar_width = max((len(r["pl_dollar_str"]) for r in rows), default=6)
    return ticker_width, value_width, pct_width, pl_pct_width, pl_dollar_width


def _portfolio_digest_line(row: dict, widths: tuple[int, int, int, int, int]) -> str:
    # Value, today's move, and all-time P/L (as both percent and a real dollar amount) on one line,
    # plain text, same reasoning as the watchlist line above (no ANSI color).
    ticker_width, value_width, pct_width, pl_pct_width, pl_dollar_width = widths
    # Same plain-ASCII swap as the watchlist line above, the triangle glyphs risk a per-platform width
    # inconsistency in Discord's code block that a real character never has.
    today_arrow = "^" if row["today_pct"] >= 0 else "v"
    pl_arrow = "^" if row["pl_pct"] >= 0 else "v"
    value_str = currency.fmt_native_padded(row["value"], row["currency"], value_width)
    return (
        f"{row['ticker']:<{ticker_width}} {value_str}  "
        f"{today_arrow}{row['today_str']:>{pct_width}}  {pl_arrow}{row['pl_pct_str']:>{pl_pct_width}}  "
        f"{row['pl_dollar_str']:>{pl_dollar_width}}"
    )


def _build_code_block(lines: list[str], prefix: str = "", limit: int = 4096) -> str:
    # Plain code block, not ```ansi: ANSI color codes only render on desktop/web Discord, every other
    # client shows the raw escape codes as broken, misaligned text instead of falling back cleanly.
    # Embed descriptions cap at 4096 chars, 4x an embed field's 1024, comfortably fitting even a large
    # watchlist or portfolio (rarely more than 100 lines of about 40 characters each) without ever
    # needing a second "(cont.)" section. Still has a last-resort truncation for a genuinely enormous
    # list, budgeted correctly against the real limit on every shrink, not appended after already being
    # at it, the exact off-by-limit mistake made (and caught) once already earlier in this same file.
    if not lines:
        return "```\n" + prefix + "\n```"

    shown = list(lines)
    hidden = 0
    while True:
        body = "```\n" + prefix + "\n".join(shown) + "\n```"
        note = f"\n*+{hidden} more, see the full list on the website.*" if hidden else ""
        if len(body + note) <= limit or not shown:
            return body + note
        shown = shown[:-1]
        hidden += 1


def _portfolio_digest_summary(total_value: float, total_today: float, total_pl: float, total_cost: float) -> str:
    # Sits above the per-position lines, same shape as the "Total value / Today / All-time" cards on the website.
    # Plain text, not ANSI-colored, same reasoning as the rest of this file.
    today_base = total_value - total_today
    today_pct = (total_today / today_base * 100) if today_base else 0.0
    pl_pct = (total_pl / total_cost * 100) if total_cost else 0.0
    # Labels padded to a common width and every percent at the same 2-decimal precision as the per-position
    # rows below, "All-time" used to round to 1 decimal while "Today" used 2, an inconsistency worth fixing
    # alongside the rest of this formatting pass, not just the numbers everyone actually complained about.
    return (
        f"{'Total':<9}${total_value:,.2f}\n"
        f"{'Today':<9}{total_today:+,.2f} ({today_pct:+.2f}%)\n"
        f"{'All-time':<9}{total_pl:+,.2f} ({pl_pct:+.2f}%)"
    )


async def _build_digest_embed(
    guild_id: int, user_id: int, content: str, quote_cache: dict[str, dict] | None = None
) -> tuple[list[discord.Embed], bool]:
    # Shared by the daily auto-send and the dropdown's live edit, so both always render identically.
    # Returns a list of embeds (a message can hold up to 10) instead of one embed with fields, so
    # watchlist and portfolio each get the full 4096-character description budget instead of splitting
    # a 1024-character field into a "(cont.)" second one for anything longer than about 16 lines.
    if quote_cache is None:
        quote_cache = {}

    async def ensure_quotes(tickers: list[str]) -> None:
        missing = [t for t in tickers if t not in quote_cache]
        if not missing:
            return
        fetched = await asyncio.gather(*(market_data.get_quote(t) for t in missing), return_exceptions=True)
        for ticker, result in zip(missing, fetched):
            if isinstance(result, Exception):
                log.exception("Failed to fetch quote for digest ticker %s", ticker, exc_info=result)
            else:
                quote_cache[ticker] = result

    header = discord.Embed(title="🌤️ Your Morning Digest", color=discord.Color.blurple())
    embeds = [header]
    has_content = False

    if content in ("watchlist", "both"):
        tickers = await db.get_watchlist(guild_id, user_id)
        if tickers:
            await ensure_quotes(tickers)
            priced_tickers = [t for t in tickers if t in quote_cache]
            # Biggest gainer first, biggest loser last, so the movers that actually matter aren't buried
            # alphabetically, plain ticker order told you nothing useful at a glance.
            priced_tickers.sort(key=lambda t: quote_cache[t]["change_pct"], reverse=True)
            if priced_tickers:
                has_content = True
                quotes = [quote_cache[t] for t in priced_tickers]
                widths = _digest_widths(quotes, _ticker_width(priced_tickers))
                lines = [_digest_line(q, widths) for q in quotes]
                embeds.append(
                    discord.Embed(
                        title="👀 Watchlist", description=_build_code_block(lines), color=discord.Color.blurple()
                    )
                )

    if content in ("portfolio", "both"):
        positions = await db.get_portfolio(guild_id, user_id)
        if positions:
            await ensure_quotes([p["ticker"] for p in positions])
            priced = [p for p in positions if p["ticker"] in quote_cache]
            # Sorted by P/L, not today's move, a portfolio's headline number is how the position has
            # actually done since you bought it, not its blip today, that's what watchlist is for.
            def _pl_pct(p):
                cost_basis = p["cost_basis"]
                if not cost_basis:
                    return 0.0
                return _pl_dollar(p["direction"], p["shares"], cost_basis, quote_cache[p["ticker"]]["price"]) / (
                    p["shares"] * cost_basis
                ) * 100

            priced.sort(key=_pl_pct, reverse=True)
            if priced:
                has_content = True
                # Positions can be in different listing currencies (a Paris-listed EUR stock next to a
                # US one), everything gets normalized to USD before adding to one portfolio-wide total.
                total_value = total_cost = total_today = total_pl = 0.0
                for p in priced:
                    quote = quote_cache[p["ticker"]]
                    cur = quote.get("currency") or "USD"
                    rate = 1.0 if cur == "USD" else (await fx.get_fx_rate(cur, "USD") or 1.0)
                    total_value += p["shares"] * quote["price"] * rate
                    total_cost += p["shares"] * p["cost_basis"] * rate
                    # A short loses money when the price goes up, the opposite of a long, so today's
                    # dollar move has to flip sign for a short position too, not just the all-time P/L.
                    total_today += p["shares"] * quote["change"] * rate * (1 if p["direction"] == "long" else -1)
                    total_pl += _pl_dollar(p["direction"], p["shares"], p["cost_basis"], quote["price"]) * rate
                summary = _portfolio_digest_summary(total_value, total_today, total_pl, total_cost)
                rows = [_portfolio_row(p, quote_cache[p["ticker"]]) for p in priced]
                # Width computed from the already-tagged display strings (a short's " S" suffix included),
                # not the raw ticker, or a short position's column would come out one character too narrow.
                ticker_width, value_width, pct_width, pl_pct_width, pl_dollar_width = _portfolio_digest_widths(
                    rows, _ticker_width(r["ticker"] for r in rows)
                )
                widths = (ticker_width, value_width, pct_width, pl_pct_width, pl_dollar_width)
                lines = [_portfolio_digest_line(r, widths) for r in rows]
                # Each row dropped its "today"/"P/L" text labels to stay short (a long ANSI line drifts
                # further out of alignment on Discord clients that don't render the code block perfectly
                # monospace), this one-time header is what still tells the columns apart. Padding matches
                # the same dynamic widths the rows themselves use, not a fixed guess.
                col_header = (
                    " " * (ticker_width + value_width + 4)
                    + f"{'today':>{1 + pct_width}}  {'p/l %':>{1 + pl_pct_width}}  {'p/l $':>{pl_dollar_width}}\n"
                )
                # The caption sits outside the code block, markdown italics don't render inside one, and
                # keeping "today" vs "p/l" compact in the header alone wasn't spelling out that p/l is
                # the position's entire return since you bought it, not anything to do with today.
                caption = "*today = today's move · p/l = your total return since you bought*"
                if any(r["is_short"] for r in rows):
                    caption += " · *(S) = short position, inverted: it profits when the price drops*"
                description = caption + "\n" + _build_code_block(lines, prefix=summary + "\n" + col_header)
                embeds.append(discord.Embed(title="💼 Portfolio", description=description, color=discord.Color.blurple()))

    if not has_content:
        header.description = "Nothing to show yet. Add tickers with `/watchlist` or holdings with `/portfolio`."

    embeds[-1].set_footer(text="Switch what this shows with the dropdown below, or turn it off with /digest")
    return embeds, has_content


class DigestContentSelect(discord.ui.Select):
    def __init__(self, guild_id: int, user_id: int, current: str):
        options = [
            discord.SelectOption(label="Watchlist", value="watchlist", emoji="👀", default=current == "watchlist"),
            discord.SelectOption(label="Portfolio", value="portfolio", emoji="💼", default=current == "portfolio"),
            discord.SelectOption(label="Both", value="both", emoji="🌤️", default=current == "both"),
        ]
        super().__init__(placeholder="Change what this shows...", options=options, min_values=1, max_values=1)
        self.guild_id = guild_id
        self.user_id = user_id

    async def callback(self, interaction: discord.Interaction):
        content = self.values[0]
        # Refetching quotes takes longer than Discord's 3-second interaction window, defer avoids
        # "the application didn't respond in time" instead of failing the interaction outright.
        await interaction.response.defer()
        # Persisted, so tomorrow's auto-send opens on whatever the user last picked here too.
        await db.set_digest_content(self.guild_id, self.user_id, content)
        embeds, _ = await _build_digest_embed(self.guild_id, self.user_id, content)
        try:
            await interaction.edit_original_response(embeds=embeds, view=DigestView(self.guild_id, self.user_id, content))
        except discord.HTTPException:
            # _build_code_block above should already prevent this, but a stuck "thinking..." with zero
            # feedback is worse than an honest error, this is a safety net not the primary fix.
            log.exception("Failed to edit digest message for user %s", self.user_id)
            await interaction.followup.send("Couldn't update the digest, try `/digest` again in a bit.", ephemeral=True)


class QuickBuyModal(discord.ui.Modal, title="Log a buy"):
    # One of the digest's quick-action buttons, lets you log a trade without leaving the DM to find /portfolio buy.
    ticker: discord.ui.TextInput = discord.ui.TextInput(label="Ticker", placeholder="AAPL", max_length=10)
    shares: discord.ui.TextInput = discord.ui.TextInput(label="Shares", placeholder="10")
    price: discord.ui.TextInput = discord.ui.TextInput(
        label="Price per share (blank = today's price)", required=False, placeholder="Leave blank to use the current price"
    )

    def __init__(self, guild_id: int, user_id: int):
        super().__init__()
        self.guild_id = guild_id
        self.user_id = user_id

    async def on_submit(self, interaction: discord.Interaction):
        try:
            shares_val = float(self.shares.value)
        except ValueError:
            await interaction.response.send_message("Shares needs to be a number.", ephemeral=True)
            return

        price_val = None
        if self.price.value.strip():
            try:
                price_val = float(self.price.value)
            except ValueError:
                await interaction.response.send_message("Price needs to be a number, or leave it blank.", ephemeral=True)
                return

        await interaction.response.defer(ephemeral=True)
        _, message = await _buy_position(self.guild_id, self.user_id, self.ticker.value, shares_val, price_val)
        await interaction.followup.send(message, ephemeral=True)


class QuickSellModal(discord.ui.Modal, title="Log a sell"):
    ticker: discord.ui.TextInput = discord.ui.TextInput(label="Ticker", placeholder="AAPL", max_length=10)
    shares: discord.ui.TextInput = discord.ui.TextInput(label="Shares", placeholder="10")

    def __init__(self, guild_id: int, user_id: int):
        super().__init__()
        self.guild_id = guild_id
        self.user_id = user_id

    async def on_submit(self, interaction: discord.Interaction):
        try:
            shares_val = float(self.shares.value)
        except ValueError:
            await interaction.response.send_message("Shares needs to be a number.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        _, message = await _sell_position(self.guild_id, self.user_id, self.ticker.value, shares_val)
        await interaction.followup.send(message, ephemeral=True)


class QuickAlertModal(discord.ui.Modal, title="Set a price alert"):
    ticker: discord.ui.TextInput = discord.ui.TextInput(label="Ticker", placeholder="AAPL", max_length=10)
    # A plain text field, not a dropdown, modals only support text inputs, so "above"/"below" gets validated by hand.
    direction: discord.ui.TextInput = discord.ui.TextInput(label="Above or below", placeholder="above / below", max_length=5)
    price: discord.ui.TextInput = discord.ui.TextInput(label="Target price", placeholder="150")

    def __init__(self, guild_id: int, user_id: int):
        super().__init__()
        self.guild_id = guild_id
        self.user_id = user_id

    async def on_submit(self, interaction: discord.Interaction):
        direction_val = self.direction.value.strip().lower()
        if direction_val not in ("above", "below"):
            await interaction.response.send_message('Direction needs to be "above" or "below".', ephemeral=True)
            return
        try:
            price_val = float(self.price.value)
        except ValueError:
            await interaction.response.send_message("Price needs to be a number.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        _, message = await _set_alert(self.guild_id, self.user_id, self.ticker.value, direction_val, price_val)
        await interaction.followup.send(message, ephemeral=True)


class QuickShortModal(discord.ui.Modal, title="Open a short"):
    ticker: discord.ui.TextInput = discord.ui.TextInput(label="Ticker", placeholder="AAPL", max_length=10)
    shares: discord.ui.TextInput = discord.ui.TextInput(label="Shares", placeholder="10")
    price: discord.ui.TextInput = discord.ui.TextInput(
        label="Price shorted at (blank = today's price)", required=False, placeholder="Leave blank to use the current price"
    )

    def __init__(self, guild_id: int, user_id: int):
        super().__init__()
        self.guild_id = guild_id
        self.user_id = user_id

    async def on_submit(self, interaction: discord.Interaction):
        try:
            shares_val = float(self.shares.value)
        except ValueError:
            await interaction.response.send_message("Shares needs to be a number.", ephemeral=True)
            return

        price_val = None
        if self.price.value.strip():
            try:
                price_val = float(self.price.value)
            except ValueError:
                await interaction.response.send_message("Price needs to be a number, or leave it blank.", ephemeral=True)
                return

        await interaction.response.defer(ephemeral=True)
        _, message = await _short_position(self.guild_id, self.user_id, self.ticker.value, shares_val, price_val)
        await interaction.followup.send(message, ephemeral=True)


class QuickCoverModal(discord.ui.Modal, title="Cover a short"):
    ticker: discord.ui.TextInput = discord.ui.TextInput(label="Ticker", placeholder="AAPL", max_length=10)
    shares: discord.ui.TextInput = discord.ui.TextInput(label="Shares", placeholder="10")

    def __init__(self, guild_id: int, user_id: int):
        super().__init__()
        self.guild_id = guild_id
        self.user_id = user_id

    async def on_submit(self, interaction: discord.Interaction):
        try:
            shares_val = float(self.shares.value)
        except ValueError:
            await interaction.response.send_message("Shares needs to be a number.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        _, message = await _cover_position(self.guild_id, self.user_id, self.ticker.value, shares_val)
        await interaction.followup.send(message, ephemeral=True)


class DigestView(discord.ui.View):
    # A simple 24h-timeout view, not a persistent one, so it won't survive a redeploy but needs no startup wiring.
    def __init__(self, guild_id: int, user_id: int, content: str):
        super().__init__(timeout=86400)
        self.guild_id = guild_id
        self.user_id = user_id
        self.add_item(DigestContentSelect(guild_id, user_id, content))

    # DMs are always 1:1 with the person it was sent to, no extra "is this your button" check needed here
    # the way a view posted in a shared server channel would need.
    @discord.ui.button(label="Buy", emoji="💰", style=discord.ButtonStyle.success, row=1)
    async def buy_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(QuickBuyModal(self.guild_id, self.user_id))

    @discord.ui.button(label="Sell", emoji="📉", style=discord.ButtonStyle.danger, row=1)
    async def sell_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(QuickSellModal(self.guild_id, self.user_id))

    @discord.ui.button(label="Alert", emoji="🔔", style=discord.ButtonStyle.secondary, row=1)
    async def alert_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(QuickAlertModal(self.guild_id, self.user_id))

    @discord.ui.button(label="Short", emoji="📛", style=discord.ButtonStyle.danger, row=2)
    async def short_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(QuickShortModal(self.guild_id, self.user_id))

    @discord.ui.button(label="Cover", emoji="🛡️", style=discord.ButtonStyle.success, row=2)
    async def cover_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(QuickCoverModal(self.guild_id, self.user_id))


# Labels double as the dropdown order on the posted server digest, day first since that's the default.
SERVER_DIGEST_PERIOD_LABELS = {
    "day": "Today",
    "week": "Past week",
    "month": "Past month",
    "three_month": "Past 3 months",
    "year": "Past year",
}


async def _server_digest_rows(tickers: list[str], period: str) -> list[dict]:
    # Every ticker fetched concurrently instead of one at a time, a 10-ticker list was taking 10x as long
    # as a single fetch and regularly blowing past Discord's interaction deadline.
    quotes = await asyncio.gather(*(market_data.get_quote(t) for t in tickers), return_exceptions=True)

    rows = []
    day_tickers = []
    for ticker, quote in zip(tickers, quotes):
        if isinstance(quote, Exception):
            log.exception("Failed to fetch quote for server digest ticker %s", ticker, exc_info=quote)
            continue
        if period == "day":
            rows.append(
                {"ticker": ticker, "price": quote["price"], "change_pct": quote["change_pct"], "change": quote["change"]}
            )
        else:
            day_tickers.append((ticker, quote))

    if day_tickers:
        changes = await asyncio.gather(
            *(market_data.get_period_change(t, period) for t, _ in day_tickers), return_exceptions=True
        )
        for (ticker, quote), change in zip(day_tickers, changes):
            if isinstance(change, Exception) or not change:
                continue
            rows.append(
                {"ticker": ticker, "price": quote["price"], "change_pct": change["pct"], "change": change["amount"]}
            )

    return rows


async def _build_server_digest_embed(
    tickers: list[str], period: str, include_movers: bool, big_movers: list[dict]
) -> list[discord.Embed]:
    # A list of embeds instead of one embed with fields, same reasoning as the personal digest above,
    # the Tracked list gets the full 4096-character description budget instead of splitting into a
    # "(cont.)" field past about 16 lines.
    label = SERVER_DIGEST_PERIOD_LABELS.get(period, "Today")
    header = discord.Embed(title=f"📊 Server Digest: {label}", color=discord.Color.blurple())
    embeds = [header]

    if tickers:
        rows = await _server_digest_rows(tickers, period)
        if rows:
            # Same as the personal digest's watchlist: biggest mover first, not whatever order /track
            # added them in, this list was never actually sorted despite looking like it should be.
            rows.sort(key=lambda r: r["change_pct"], reverse=True)
            widths = _digest_widths(rows, _ticker_width(r["ticker"] for r in rows))
            lines = [_digest_line(r, widths) for r in rows]
            embeds.append(
                discord.Embed(title="📋 Tracked", description=_build_code_block(lines), color=discord.Color.blurple())
            )
        else:
            header.description = "No data available for the tracked list right now."
    else:
        header.description = "Nobody's tracking any tickers yet, add some with `/track`."

    if include_movers:
        # Filtered per-server so a ticker already shown in the tracked list above isn't repeated here too.
        tracked_set = set(tickers)
        notable = sorted(
            (m for m in big_movers if m["ticker"] not in tracked_set),
            key=lambda m: abs(m["change_pct"]),
            reverse=True,
        )[:8]
        if notable:
            widths = _digest_widths(notable, _ticker_width(m["ticker"] for m in notable))
            embeds[-1].add_field(
                name="🔥 Notable movers",
                value="```\n" + "\n".join(_digest_line(m, widths) for m in notable) + "\n```",
                inline=False,
            )

    embeds[-1].set_footer(text="Switch the time window below, admins can reconfigure with /serverdigest")
    return embeds


class ServerDigestPeriodSelect(discord.ui.Select):
    def __init__(self, tickers: list[str], period: str, include_movers: bool, big_movers: list[dict]):
        options = [
            discord.SelectOption(label=label, value=key, default=key == period)
            for key, label in SERVER_DIGEST_PERIOD_LABELS.items()
        ]
        super().__init__(placeholder="Change the time window...", options=options, min_values=1, max_values=1)
        self.tickers = tickers
        self.include_movers = include_movers
        self.big_movers = big_movers

    async def callback(self, interaction: discord.Interaction):
        # Refetching a whole tracked list takes longer than Discord's 3-second interaction window, defer
        # avoids "the application didn't respond in time" instead of failing the interaction outright.
        await interaction.response.defer()
        # Deliberately not saved anywhere, this only changes how THIS posted message looks, not tomorrow's default.
        period = self.values[0]
        embeds = await _build_server_digest_embed(self.tickers, period, self.include_movers, self.big_movers)
        view = ServerDigestView(self.tickers, period, self.include_movers, self.big_movers)
        try:
            await interaction.edit_original_response(embeds=embeds, view=view)
        except discord.HTTPException:
            log.exception("Failed to edit server digest message for guild %s", interaction.guild_id)
            await interaction.followup.send("Couldn't update the digest, try `/serverdigest` again in a bit.", ephemeral=True)


class ServerDigestView(discord.ui.View):
    def __init__(self, tickers: list[str], period: str, include_movers: bool, big_movers: list[dict]):
        super().__init__(timeout=86400)
        self.add_item(ServerDigestPeriodSelect(tickers, period, include_movers, big_movers))


class Scheduler(commands.Cog):
    # The background loop, every CHECK_INTERVAL_MINUTES it checks tracked tickers for big price moves and personal price alerts.

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # Starts every loop as soon as this cog is loaded, defined below with @tasks.loop decorators.
        self.check_loop.start()
        self.digest_loop.start()
        self.heartbeat_loop.start()
        self.daily_prices_loop.start()

    def cog_unload(self):
        # Stops every loop cleanly so a hot-reload during development doesn't leave duplicates running.
        self.check_loop.cancel()
        self.digest_loop.cancel()
        self.heartbeat_loop.cancel()
        self.daily_prices_loop.cancel()

    # tasks.loop turns this into a function that automatically repeats itself every CHECK_INTERVAL_MINUTES.
    @tasks.loop(minutes=CHECK_INTERVAL_MINUTES)
    async def check_loop(self):
        await self._run_safely(self._check_movers)
        await self._run_safely(self._check_breaking_moves)
        await self._run_safely(self._check_alerts)

    async def _run_safely(self, job):
        # An uncaught error stops a tasks.loop for good until the bot restarts, so log it and let the next run try again.
        try:
            await job()
        except Exception:
            log.exception("Scheduled job %s failed", job.__name__)

    # before_loop runs once before the very first iteration of the loop above.
    @check_loop.before_loop
    async def before_check_loop(self):
        # Waiting here stops the loop from firing before the bot has even finished logging in.
        await self.bot.wait_until_ready()

    # A time= loop fires once a day at that exact clock time instead of repeating on an interval.
    @tasks.loop(time=DIGEST_TIME_UTC)
    async def digest_loop(self):
        await self._run_safely(self._send_digests)
        await self._run_safely(self._send_server_digests)

    @digest_loop.before_loop
    async def before_digest_loop(self):
        await self.bot.wait_until_ready()

    # Short interval on purpose, this is what the website's status page uses to tell if the bot is actually alive.
    @tasks.loop(minutes=2)
    async def heartbeat_loop(self):
        await self._run_safely(db.update_heartbeat)

    @heartbeat_loop.before_loop
    async def before_heartbeat_loop(self):
        await self.bot.wait_until_ready()

    # One row per tracked ticker per day, this is the only thing in the whole bot that keeps price
    # history over time, everything else only ever looks at "right now."
    @tasks.loop(time=DAILY_PRICES_TIME_UTC)
    async def daily_prices_loop(self):
        await self._run_safely(insights.collect_today)

    @daily_prices_loop.before_loop
    async def before_daily_prices_loop(self):
        await self.bot.wait_until_ready()

    async def _resolve_channel(self, channel_id: int, guild_id: int | None = None):
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                # get_channel only checks the bot's local cache, fetch_channel asks Discord directly.
                channel = await self.bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden):
                # Permanent: the channel's gone or the bot's been kicked/denied access, neither heals itself,
                # so forget it instead of re-fetching (and re-logging the same warning) every loop forever.
                if guild_id is not None:
                    await db.clear_updates_channel_id(guild_id)
                log.warning("Updates channel %s is gone, cleared it for guild %s", channel_id, guild_id)
                return None
            except discord.HTTPException:
                # Likely transient (rate limit, Discord-side 5xx), worth retrying next loop, so the setting stays.
                log.warning("Could not resolve updates channel %s, will retry", channel_id)
                return None

        return channel

    async def _check_movers(self):
        # Only price moves here, not individual news articles, a heavily-covered ticker can have 50+ headlines a day.
        # Every guild has its own alert channel (set via /notify), a role from guild B can never ping in guild A's channel.
        channel_ids = await db.get_all_updates_channel_ids()
        if not channel_ids:
            return

        # Fetches every tracked ticker across every server in one go, grouped by server.
        tracked_by_guild = await db.all_tracked_by_guild()
        # Same one-query-for-everyone treatment, used to be a separate get_last_alert_date query per
        # (guild, ticker) pair every single loop, that's every tracked ticker on every server, every
        # CHECK_INTERVAL_MINUTES, for a single column already sitting right there in the tracked table.
        alert_dates_by_guild = await db.all_last_alert_dates_by_guild()
        today = datetime.now(timezone.utc).date().isoformat()
        # Shared across every guild in this pass, so a ticker tracked by 3 servers is fetched once, not 3 times.
        quote_cache: dict[str, dict] = {}

        for guild_id, tickers in tracked_by_guild.items():
            channel_id = channel_ids.get(guild_id)
            if channel_id is None:
                # Nobody in this server has run /notify yet, so there's nowhere to post its alerts.
                continue
            channel = await self._resolve_channel(channel_id, guild_id)
            if channel is None:
                continue

            role_id = await db.get_alerts_role_id(guild_id)
            ping = f"<@&{role_id}>" if role_id else None

            for ticker in tickers:
                if ticker not in quote_cache:
                    try:
                        quote_cache[ticker] = await market_data.get_quote(ticker)
                    except market_data.TickerNotFoundError:
                        continue
                    except Exception:
                        # One bad ticker shouldn't stop the rest of the list from being checked.
                        log.exception("Failed to fetch quote for %s", ticker)
                        continue

                quote = quote_cache[ticker]
                last_alert = alert_dates_by_guild.get(guild_id, {}).get(ticker)
                if abs(quote["change_pct"]) >= BIG_MOVE_THRESHOLD_PCT and last_alert != today:
                    embed = build_quote_embed(quote)
                    embed.title = f"📈 Big move: {embed.title}" if quote["change"] >= 0 else f"📉 Big move: {embed.title}"
                    try:
                        await channel.send(content=ping, embed=embed)
                    except discord.HTTPException:
                        # Usually a missing permission, the rest of this server's tickers would fail the same way.
                        log.warning("Could not post alerts to channel %s", channel_id)
                        break
                    await db.set_last_alert_date(guild_id, ticker, today)

    async def _check_breaking_moves(self):
        # Catches a genuinely wild move on a well-known stock even if nobody bothered to /track it, for every guild.
        channel_ids = await db.get_all_updates_channel_ids()
        if not channel_ids:
            return

        tracked_by_guild = await db.all_tracked_by_guild()
        today = datetime.now(timezone.utc).date().isoformat()

        quote_cache: dict[str, dict] = {}
        for ticker in BREAKING_WATCH_TICKERS:
            try:
                if ticker not in quote_cache:
                    quote_cache[ticker] = await market_data.get_quote(ticker)
            except Exception:
                log.exception("Failed to fetch quote for breaking-move check on %s", ticker)
                continue

            quote = quote_cache[ticker]
            if abs(quote["change_pct"]) < BREAKING_MOVE_THRESHOLD_PCT:
                continue

            last_alert = await db.get_breaking_alert_date(ticker)
            if last_alert == today:
                continue

            embed = build_quote_embed(quote)
            direction = "📈" if quote["change"] >= 0 else "📉"
            embed.title = f"{direction} Breaking move: {embed.title}"
            # Appends to the source footer build_quote_embed already set, instead of overwriting it with stale text.
            embed.set_footer(text=f"{embed.footer.text} • not on anyone's tracked list, just a huge move")

            for guild_id, channel_id in channel_ids.items():
                # Already covered by _check_movers for this specific guild at a lower threshold, skip to avoid a double alert.
                if ticker in tracked_by_guild.get(guild_id, []):
                    continue
                channel = await self._resolve_channel(channel_id, guild_id)
                if channel is not None:
                    try:
                        await channel.send(embed=embed)
                    except discord.HTTPException:
                        log.warning("Could not post breaking move to channel %s", channel_id)

            await db.set_breaking_alert_date(ticker, today)

    async def _check_alerts(self):
        alerts = await db.get_active_alerts()

        # If 3 people set an alert on the same ticker, this means 1 price fetch this loop, not 3.
        quote_cache: dict[str, dict] = {}

        for alert_id, guild_id, user_id, ticker, direction, target_price in alerts:
            if ticker not in quote_cache:
                try:
                    quote_cache[ticker] = await market_data.get_quote(ticker)
                except Exception:
                    log.exception("Failed to fetch quote for alert ticker %s", ticker)
                    continue

            price = quote_cache[ticker]["price"]
            triggered = (direction == "above" and price >= target_price) or (
                direction == "below" and price <= target_price
            )
            if not triggered:
                continue

            await db.deactivate_alert(alert_id)
            try:
                user = await self.bot.fetch_user(user_id)
                cur = quote_cache[ticker].get("currency")
                await user.send(
                    f"🔔 **{ticker}** just hit **{currency.fmt_native(price, cur)}**. Your alert for "
                    f"{direction} {currency.fmt_native(target_price, cur)} has triggered."
                )
            except discord.HTTPException:
                # Probably means the user has server-member DMs turned off, nothing we can do about that.
                log.warning("Could not DM user %s for alert #%s", user_id, alert_id)

    async def _send_digests(self):
        subscribers = await db.all_digest_optins()
        # Shared across every subscriber, so a ticker on both a watchlist and a portfolio fetches once, not twice.
        quote_cache: dict[str, dict] = {}

        for guild_id, user_id, content in subscribers:
            embeds, has_content = await _build_digest_embed(guild_id, user_id, content, quote_cache)
            if not has_content:
                # Nothing to summarize, skip the DM entirely instead of sending an empty one.
                continue

            try:
                user = await self.bot.fetch_user(user_id)
                await user.send(embeds=embeds, view=DigestView(guild_id, user_id, content))
            except discord.HTTPException:
                log.warning("Could not DM digest to user %s", user_id)

    async def _get_notable_movers(self) -> list[dict]:
        # Fetched once per digest run and shared across every server, instead of once per server.
        quotes = await asyncio.gather(
            *(market_data.get_quote(t) for t in BREAKING_WATCH_TICKERS), return_exceptions=True
        )
        return [q for q in quotes if not isinstance(q, Exception) and abs(q["change_pct"]) >= BREAKING_MOVE_THRESHOLD_PCT]

    async def _send_server_digests(self):
        configs = await db.all_server_digests()
        if not configs:
            return

        big_movers = await self._get_notable_movers()

        for cfg in configs:
            channel = self.bot.get_channel(cfg["channel_id"])
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(cfg["channel_id"])
                except (discord.NotFound, discord.Forbidden):
                    # Permanent, same reasoning as _resolve_channel: this only runs once a day, but left
                    # alone it would've retried and logged the same warning every day forever.
                    await db.disable_server_digest(cfg["guild_id"])
                    log.warning(
                        "Server digest channel %s is gone, disabled digest for guild %s",
                        cfg["channel_id"], cfg["guild_id"],
                    )
                    continue
                except discord.HTTPException:
                    log.warning("Could not resolve server digest channel %s for guild %s, will retry", cfg["channel_id"], cfg["guild_id"])
                    continue

            tickers = await db.get_tracked(cfg["guild_id"])
            embeds = await _build_server_digest_embed(tickers, cfg["period"], cfg["include_movers"], big_movers)
            view = ServerDigestView(tickers, cfg["period"], cfg["include_movers"], big_movers)
            try:
                await channel.send(embeds=embeds, view=view)
            except discord.HTTPException:
                log.warning("Could not post server digest to channel %s", cfg["channel_id"])


async def setup(bot: commands.Bot):
    await bot.add_cog(Scheduler(bot))
