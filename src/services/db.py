import asyncpg

from config import DATABASE_URL

# One shared pool for the whole bot, Supabase's free tier caps how many connections can be open at once.
_pool: asyncpg.Pool | None = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS watchlist (
    guild_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    ticker TEXT NOT NULL,
    added_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (guild_id, user_id, ticker)
);

CREATE TABLE IF NOT EXISTS tracked (
    guild_id BIGINT NOT NULL,
    ticker TEXT NOT NULL,
    added_by BIGINT NOT NULL,
    added_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_alert_date TEXT,
    PRIMARY KEY (guild_id, ticker)
);

CREATE TABLE IF NOT EXISTS alerts (
    id SERIAL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    ticker TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('above', 'below')),
    target_price REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS price_target_cache (
    ticker TEXT PRIMARY KEY,
    target_price REAL NOT NULL,
    fetched_date TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id BIGINT PRIMARY KEY,
    alerts_role_id BIGINT,
    updates_channel_id BIGINT
);

CREATE TABLE IF NOT EXISTS digest_optin (
    guild_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    content TEXT NOT NULL DEFAULT 'watchlist',
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS portfolio (
    guild_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    ticker TEXT NOT NULL,
    -- One position per ticker, long or short, not both at once, keeps every command and P/L calculation
    -- from needing to ask "which one do you mean" and matches how almost everyone actually trades.
    direction TEXT NOT NULL DEFAULT 'long',
    shares DOUBLE PRECISION NOT NULL,
    cost_basis DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (guild_id, user_id, ticker)
);

CREATE TABLE IF NOT EXISTS breaking_move_alerts (
    ticker TEXT PRIMARY KEY,
    last_alert_date TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS server_digest (
    guild_id BIGINT PRIMARY KEY,
    channel_id BIGINT NOT NULL,
    period TEXT NOT NULL DEFAULT 'day',
    include_movers BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS bot_guilds (
    guild_id BIGINT PRIMARY KEY,
    name TEXT NOT NULL,
    icon_hash TEXT
);

CREATE TABLE IF NOT EXISTS feedback (
    id SERIAL PRIMARY KEY,
    guild_id BIGINT,
    user_id BIGINT NOT NULL,
    category TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS bot_status (
    singleton_id INTEGER PRIMARY KEY DEFAULT 1 CHECK (singleton_id = 1),
    last_heartbeat TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS currency_pref (
    guild_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    currency TEXT NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);

-- Global per-user like portfolio itself, a user's starting capital isn't tied to one server.
CREATE TABLE IF NOT EXISTS portfolio_capital (
    user_id BIGINT PRIMARY KEY,
    initial_amount DOUBLE PRECISION NOT NULL
);

-- One row per ticker per trading day, filled once a day by the scheduler, this is the actual history
-- the SQL analytics (moving averages, volatility, most-held) run against, nothing else in this schema
-- keeps price history over time.
CREATE TABLE IF NOT EXISTS daily_prices (
    ticker TEXT NOT NULL,
    date DATE NOT NULL,
    close DOUBLE PRECISION NOT NULL,
    volume BIGINT,
    currency TEXT NOT NULL DEFAULT 'USD',
    PRIMARY KEY (ticker, date)
);

-- One USD conversion rate per currency per day, same day daily_prices is filled, this is what lets
-- "total holdings in one currency" be a real SQL SUM instead of a currency mismatch.
CREATE TABLE IF NOT EXISTS fx_rate_daily (
    date DATE NOT NULL,
    currency TEXT NOT NULL,
    rate_to_usd DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (date, currency)
);
"""

# Mirrors Investo-web's src/lib/market/cdrs.js CDRS list (tickers only, kept in sync by hand), this is
# how a plain TSX stock (e.g. SHOP.TO) gets told apart from a CDR for the asset-type breakdown, suffix
# alone can't do it, both now list on the same exchange.
CDR_TICKERS = frozenset({
    "AAPL.TO", "ABBV.TO", "AMD.TO", "AMZN.TO", "AVGO.TO", "BOFA.TO", "BRK.TO", "COLA.TO", "COST.TO", "CRM.TO",
    "CSCO.TO", "CVS.TO", "DIS.TO", "GOOG.TO", "GS.TO", "HD.TO", "HON.TO", "IBM.TO", "JPM.TO", "MA.TO",
    "MCD.TO", "META.TO", "MSFT.TO", "MU.TO", "NFLX.TO", "NKE.TO", "NVDA.TO", "PFE.TO", "PG.TO", "PYPL.TO",
    "SBUX.TO", "TSLA.TO", "UNH.TO", "UPS.TO", "VISA.TO", "VZ.TO", "WDC.TO", "WMT.TO",
})


async def init_db() -> None:
    global _pool
    # statement_cache_size=0 is required for Supabase's pooler, its transaction mode can't support prepared statements.
    _pool = await asyncpg.create_pool(dsn=DATABASE_URL, min_size=1, max_size=5, statement_cache_size=0)
    async with _pool.acquire() as conn:
        # "IF NOT EXISTS" makes this safe to run on every startup, not just the first one.
        await conn.execute(_SCHEMA)
        # Every table here is meant to be reachable ONLY through this bot's own connection (which owns
        # the tables and bypasses RLS) or the website's service-role key (same bypass), never through
        # Supabase's public anon/authenticated API keys, those are exposed client-side by design and get
        # full CRUD grants on every public table automatically, RLS with zero policies is what actually
        # blocks them. Enabling it here on every boot means a newly added table can never slip through
        # unprotected the way currency_pref did, silently, until Supabase's own scanner caught it.
        await conn.execute("""
            DO $$
            DECLARE
                t text;
            BEGIN
                FOR t IN
                    SELECT c.relname FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relkind = 'r' AND NOT c.relrowsecurity
                LOOP
                    EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t);
                END LOOP;
            END$$
        """)
        # CREATE TABLE IF NOT EXISTS above only helps fresh databases, existing ones need this to pick up new columns.
        await conn.execute("ALTER TABLE digest_optin ADD COLUMN IF NOT EXISTS content TEXT NOT NULL DEFAULT 'watchlist'")
        await conn.execute("ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS updates_channel_id BIGINT")
        await conn.execute("ALTER TABLE portfolio ADD COLUMN IF NOT EXISTS direction TEXT NOT NULL DEFAULT 'long'")
        # Migrate portfolio to be global per-user instead of per-guild. Keep the highest-shares row when
        # the same (user_id, ticker) exists in multiple guilds, then change the primary key so the table
        # enforces one position per user per ticker regardless of server. guild_id column stays but is
        # set to 0 on new inserts and ignored on reads.
        await conn.execute("""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.table_constraints
                    WHERE table_name = 'portfolio' AND constraint_name = 'portfolio_pkey'
                    AND constraint_type = 'PRIMARY KEY'
                ) AND EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'portfolio' AND column_name = 'guild_id'
                    AND (SELECT string_agg(column_name, ',') FROM information_schema.key_column_usage
                         WHERE constraint_name = 'portfolio_pkey' AND table_name = 'portfolio') LIKE '%guild_id%'
                ) THEN
                    DELETE FROM portfolio p1
                    USING portfolio p2
                    WHERE p1.user_id = p2.user_id AND p1.ticker = p2.ticker
                      AND (p1.shares < p2.shares OR (p1.shares = p2.shares AND p1.guild_id > p2.guild_id));
                    ALTER TABLE portfolio DROP CONSTRAINT portfolio_pkey;
                    ALTER TABLE portfolio ADD PRIMARY KEY (user_id, ticker);
                END IF;
            END$$
        """)
        # Ran once directly and verified (6 real portfolio rows moved, zero collisions), left in
        # permanently like the migrations above it, a no-op on every future boot once the old
        # tickers are gone.
        await _migrate_cdr_tickers(conn)
        # Tells a crypto position apart from a stock for the asset-type breakdown, CREATE TABLE above
        # only covers a fresh database, existing ones need this to pick up the new column.
        await conn.execute("ALTER TABLE daily_prices ADD COLUMN IF NOT EXISTS quote_type TEXT")
        # portfolio/watchlist/tracked's primary keys all lead with guild_id or (guild_id, user_id), none
        # of them support an efficient "GROUP BY ticker" on their own, these are what the most-held/
        # most-watched queries below actually use.
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_portfolio_ticker ON portfolio (ticker)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_watchlist_ticker ON watchlist (ticker)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_tracked_ticker ON tracked (ticker)")
        # date isn't the leftmost column of the (ticker, date) primary key, so "every ticker's price
        # on day X" couldn't use that index, confirmed via EXPLAIN ANALYZE: ~45ms full index scan vs
        # ~0.8ms with this one, and the gap only grows as daily_prices keeps accumulating rows.
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_daily_prices_date ON daily_prices (date)")


# Mirrors Investo-web's src/lib/market/cdrs.js RETIRED_NE_TO_TO exactly (kept in sync by hand, the two
# repos don't share code). CIBC's CDRs were voluntarily delisted from Cboe Canada (.NE) and relisted on
# the TSX (.TO), completed December 23 2025; McDonald's CDR root also renamed MCDS -> MCD, August 2026.
# Anyone who saved one of these tickers before today has it stuck on a symbol that no longer resolves.
_RETIRED_CDR_TICKERS = {
    "AAPL.NE": "AAPL.TO", "ABBV.NE": "ABBV.TO", "AMD.NE": "AMD.TO", "AMZN.NE": "AMZN.TO",
    "AVGO.NE": "AVGO.TO", "BOFA.NE": "BOFA.TO", "BRK.NE": "BRK.TO", "COLA.NE": "COLA.TO", "COST.NE": "COST.TO",
    "CRM.NE": "CRM.TO", "CSCO.NE": "CSCO.TO", "CVS.NE": "CVS.TO", "DIS.NE": "DIS.TO",
    "GOOG.NE": "GOOG.TO", "GS.NE": "GS.TO", "HD.NE": "HD.TO", "HON.NE": "HON.TO",
    "IBM.NE": "IBM.TO", "JPM.NE": "JPM.TO", "MA.NE": "MA.TO", "MCDS.NE": "MCD.TO",
    "META.NE": "META.TO", "MSFT.NE": "MSFT.TO", "MU.NE": "MU.TO", "NFLX.NE": "NFLX.TO", "NKE.NE": "NKE.TO",
    "NVDA.NE": "NVDA.TO", "PFE.NE": "PFE.TO", "PG.NE": "PG.TO", "PYPL.NE": "PYPL.TO",
    "SBUX.NE": "SBUX.TO", "TSLA.NE": "TSLA.TO", "UNH.NE": "UNH.TO", "UPS.NE": "UPS.TO",
    "VISA.NE": "VISA.TO", "VZ.NE": "VZ.TO", "WDC.NE": "WDC.TO", "WMT.NE": "WMT.TO",
}


async def _migrate_cdr_tickers(conn: asyncpg.Connection) -> None:
    old_tickers = list(_RETIRED_CDR_TICKERS.keys())
    new_tickers = list(_RETIRED_CDR_TICKERS.values())
    mapping = "(SELECT * FROM unnest($1::text[], $2::text[]) AS m(old_ticker, new_ticker)) m"

    # alerts has no uniqueness on ticker at all, a plain rename can never collide with another row.
    await conn.execute(
        f"UPDATE alerts a SET ticker = m.new_ticker FROM {mapping} WHERE a.ticker = m.old_ticker",
        old_tickers, new_tickers,
    )

    # Global caches, PK is ticker alone: drop the stale row if the new ticker's already cached fresh,
    # otherwise just rename it, no user data lives in either of these two.
    for table in ("price_target_cache", "breaking_move_alerts"):
        await conn.execute(
            f"DELETE FROM {table} t USING {mapping} "
            f"WHERE t.ticker = m.old_ticker AND EXISTS (SELECT 1 FROM {table} t2 WHERE t2.ticker = m.new_ticker)",
            old_tickers, new_tickers,
        )
        await conn.execute(
            f"UPDATE {table} t SET ticker = m.new_ticker FROM {mapping} WHERE t.ticker = m.old_ticker",
            old_tickers, new_tickers,
        )

    # tracked (guild_id, ticker) and watchlist (guild_id, user_id, ticker): delete the old row first if
    # that same scope already has the new ticker saved too (the rename would otherwise violate the
    # primary key), then rename everything that's left.
    await conn.execute(
        f"DELETE FROM tracked t USING {mapping} WHERE t.ticker = m.old_ticker "
        "AND EXISTS (SELECT 1 FROM tracked t2 WHERE t2.guild_id = t.guild_id AND t2.ticker = m.new_ticker)",
        old_tickers, new_tickers,
    )
    await conn.execute(
        f"UPDATE tracked t SET ticker = m.new_ticker FROM {mapping} WHERE t.ticker = m.old_ticker",
        old_tickers, new_tickers,
    )
    await conn.execute(
        f"DELETE FROM watchlist w USING {mapping} WHERE w.ticker = m.old_ticker "
        "AND EXISTS (SELECT 1 FROM watchlist w2 WHERE w2.guild_id = w.guild_id AND w2.user_id = w.user_id AND w2.ticker = m.new_ticker)",
        old_tickers, new_tickers,
    )
    await conn.execute(
        f"UPDATE watchlist w SET ticker = m.new_ticker FROM {mapping} WHERE w.ticker = m.old_ticker",
        old_tickers, new_tickers,
    )

    # portfolio's live PK is (user_id, ticker) (see the migration above), not (guild_id, user_id, ticker).
    # Nobody could have held a real position in e.g. "AAPL.TO" before today, that symbol only resolves
    # to anything as of this migration, so the delete branch here is believed unreachable in practice,
    # kept anyway since a silently-dropped position would be real money, not just a duplicated bookmark.
    await conn.execute(
        f"DELETE FROM portfolio p USING {mapping} WHERE p.ticker = m.old_ticker "
        "AND EXISTS (SELECT 1 FROM portfolio p2 WHERE p2.user_id = p.user_id AND p2.ticker = m.new_ticker)",
        old_tickers, new_tickers,
    )
    await conn.execute(
        f"UPDATE portfolio p SET ticker = m.new_ticker FROM {mapping} WHERE p.ticker = m.old_ticker",
        old_tickers, new_tickers,
    )


def _affected(status: str) -> int:
    # asyncpg returns results as a status string like "DELETE 1", the row count is always the last piece of it.
    return int(status.split()[-1])


# Personal watchlists, scoped per user per server so friends can track different tickers.
async def add_to_watchlist(guild_id: int, user_id: int, ticker: str) -> bool:
    async with _pool.acquire() as conn:
        try:
            await conn.execute(
                "INSERT INTO watchlist (guild_id, user_id, ticker) VALUES ($1, $2, $3)",
                guild_id, user_id, ticker,
            )
            return True
        except asyncpg.UniqueViolationError:
            # The table's PRIMARY KEY caught this, meaning the ticker is already on their watchlist.
            return False


async def remove_from_watchlist(guild_id: int, user_id: int, ticker: str) -> bool:
    async with _pool.acquire() as conn:
        status = await conn.execute(
            "DELETE FROM watchlist WHERE guild_id = $1 AND user_id = $2 AND ticker = $3",
            guild_id, user_id, ticker,
        )
        return _affected(status) > 0


async def get_watchlist(guild_id: int, user_id: int) -> list[str]:
    async with _pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT ticker FROM watchlist WHERE guild_id = $1 AND user_id = $2 ORDER BY ticker",
            guild_id, user_id,
        )
        return [r["ticker"] for r in rows]


# The server-wide tracked list, this is exactly what cogs/scheduler.py scans for moves.
async def add_tracked(guild_id: int, ticker: str, added_by: int) -> bool:
    async with _pool.acquire() as conn:
        try:
            await conn.execute(
                "INSERT INTO tracked (guild_id, ticker, added_by) VALUES ($1, $2, $3)",
                guild_id, ticker, added_by,
            )
            return True
        except asyncpg.UniqueViolationError:
            return False


async def remove_tracked(guild_id: int, ticker: str) -> bool:
    async with _pool.acquire() as conn:
        status = await conn.execute(
            "DELETE FROM tracked WHERE guild_id = $1 AND ticker = $2",
            guild_id, ticker,
        )
        return _affected(status) > 0


async def get_tracked(guild_id: int) -> list[str]:
    async with _pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT ticker FROM tracked WHERE guild_id = $1 ORDER BY ticker", guild_id
        )
        return [r["ticker"] for r in rows]


async def all_tracked_by_guild() -> dict[int, list[str]]:
    # One query for every server's tickers, instead of a separate query per server.
    async with _pool.acquire() as conn:
        rows = await conn.fetch("SELECT guild_id, ticker FROM tracked")

    result: dict[int, list[str]] = {}
    for row in rows:
        result.setdefault(row["guild_id"], []).append(row["ticker"])
    return result


async def all_last_alert_dates_by_guild() -> dict[int, dict[str, str | None]]:
    # One query for every server's last-alert dates, instead of a separate query per (guild, ticker) pair,
    # _check_movers used to do exactly that every CHECK_INTERVAL_MINUTES, this is that same table already
    # queried by all_tracked_by_guild above, just carrying the extra column along instead of a second round trip.
    async with _pool.acquire() as conn:
        rows = await conn.fetch("SELECT guild_id, ticker, last_alert_date FROM tracked")

    result: dict[int, dict[str, str | None]] = {}
    for row in rows:
        result.setdefault(row["guild_id"], {})[row["ticker"]] = row["last_alert_date"]
    return result


async def set_last_alert_date(guild_id: int, ticker: str, date_str: str) -> None:
    async with _pool.acquire() as conn:
        await conn.execute(
            "UPDATE tracked SET last_alert_date = $1 WHERE guild_id = $2 AND ticker = $3",
            date_str, guild_id, ticker,
        )


# Price alerts, each belongs to one user and gets deactivated rather than deleted once it triggers.
async def add_alert(guild_id: int, user_id: int, ticker: str, direction: str, target_price: float) -> int:
    async with _pool.acquire() as conn:
        # RETURNING id hands back the auto-generated ID as a short number the user can reference later.
        return await conn.fetchval(
            "INSERT INTO alerts (guild_id, user_id, ticker, direction, target_price) "
            "VALUES ($1, $2, $3, $4, $5) RETURNING id",
            guild_id, user_id, ticker, direction, target_price,
        )


async def remove_alert(alert_id: int, user_id: int) -> bool:
    async with _pool.acquire() as conn:
        # Checking user_id too stops someone cancelling another person's alert.
        status = await conn.execute(
            "DELETE FROM alerts WHERE id = $1 AND user_id = $2", alert_id, user_id
        )
        return _affected(status) > 0


async def get_user_alerts(guild_id: int, user_id: int) -> list[tuple]:
    # Ordered so the display numbering in cogs/alerts.py is stable, alerts.id is a global sequence, not per-user.
    async with _pool.acquire() as conn:
        return await conn.fetch(
            "SELECT id, ticker, direction, target_price FROM alerts "
            "WHERE guild_id = $1 AND user_id = $2 AND active = 1 ORDER BY id ASC",
            guild_id, user_id,
        )


async def get_active_alerts() -> list[tuple]:
    # The scheduler grabs every active alert from every user in every server in one query.
    async with _pool.acquire() as conn:
        return await conn.fetch(
            "SELECT id, guild_id, user_id, ticker, direction, target_price "
            "FROM alerts WHERE active = 1"
        )


async def deactivate_alert(alert_id: int) -> None:
    async with _pool.acquire() as conn:
        await conn.execute("UPDATE alerts SET active = 0 WHERE id = $1", alert_id)


# Alpha Vantage price target cache, their free tier caps out at 25 requests/day total.
async def get_cached_price_target(ticker: str) -> tuple[float, str] | None:
    async with _pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT target_price, fetched_date FROM price_target_cache WHERE ticker = $1",
            ticker,
        )
        return (row["target_price"], row["fetched_date"]) if row else None


async def set_cached_price_target(ticker: str, target_price: float, date_str: str) -> None:
    async with _pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO price_target_cache (ticker, target_price, fetched_date) VALUES ($1, $2, $3) "
            "ON CONFLICT (ticker) DO UPDATE SET target_price = excluded.target_price, "
            "fetched_date = excluded.fetched_date",
            ticker, target_price, date_str,
        )


# Per-server settings, just the Stock Alerts role for now, set up through /notify.
async def get_alerts_role_id(guild_id: int) -> int | None:
    async with _pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT alerts_role_id FROM guild_settings WHERE guild_id = $1", guild_id
        )


async def set_alerts_role_id(guild_id: int, role_id: int) -> None:
    async with _pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO guild_settings (guild_id, alerts_role_id) VALUES ($1, $2) "
            "ON CONFLICT (guild_id) DO UPDATE SET alerts_role_id = excluded.alerts_role_id",
            guild_id, role_id,
        )


async def get_updates_channel_id(guild_id: int) -> int | None:
    async with _pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT updates_channel_id FROM guild_settings WHERE guild_id = $1", guild_id
        )


async def set_updates_channel_id(guild_id: int, channel_id: int) -> None:
    async with _pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO guild_settings (guild_id, updates_channel_id) VALUES ($1, $2) "
            "ON CONFLICT (guild_id) DO UPDATE SET updates_channel_id = excluded.updates_channel_id",
            guild_id, channel_id,
        )


# Every guild that has an updates channel configured, fetched once per scheduler pass instead of once per guild.
async def get_all_updates_channel_ids() -> dict[int, int]:
    async with _pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT guild_id, updates_channel_id FROM guild_settings WHERE updates_channel_id IS NOT NULL"
        )
    return {r["guild_id"]: r["updates_channel_id"] for r in rows}


# A deleted channel or a server the bot got kicked from otherwise retries and logs a warning forever,
# every CHECK_INTERVAL_MINUTES, with no way to ever stop, this is how the scheduler forgets it.
async def clear_updates_channel_id(guild_id: int) -> None:
    async with _pool.acquire() as conn:
        await conn.execute(
            "UPDATE guild_settings SET updates_channel_id = NULL WHERE guild_id = $1", guild_id
        )


# Daily digest opt-in, one row per person per server, checked every morning by the scheduler.
async def enable_digest(guild_id: int, user_id: int, content: str = "watchlist") -> bool:
    async with _pool.acquire() as conn:
        try:
            await conn.execute(
                "INSERT INTO digest_optin (guild_id, user_id, content) VALUES ($1, $2, $3)",
                guild_id, user_id, content,
            )
            return True
        except asyncpg.UniqueViolationError:
            return False


async def disable_digest(guild_id: int, user_id: int) -> bool:
    async with _pool.acquire() as conn:
        status = await conn.execute(
            "DELETE FROM digest_optin WHERE guild_id = $1 AND user_id = $2",
            guild_id, user_id,
        )
        return _affected(status) > 0


async def get_digest_content(guild_id: int, user_id: int) -> str | None:
    # None means never opted in, distinct from a real saved preference, /digest_now falls back to "both" for that case.
    async with _pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT content FROM digest_optin WHERE guild_id = $1 AND user_id = $2",
            guild_id, user_id,
        )


async def set_digest_content(guild_id: int, user_id: int, content: str) -> None:
    async with _pool.acquire() as conn:
        await conn.execute(
            "UPDATE digest_optin SET content = $1 WHERE guild_id = $2 AND user_id = $3",
            content, guild_id, user_id,
        )


async def is_digest_enabled(guild_id: int, user_id: int) -> bool:
    async with _pool.acquire() as conn:
        row = await conn.fetchval(
            "SELECT 1 FROM digest_optin WHERE guild_id = $1 AND user_id = $2",
            guild_id, user_id,
        )
        return row is not None


async def get_digest_optins_for_user(user_id: int) -> list[tuple[int, str]]:
    # A DM has no guild context, unlike a slash command run inside a server, this is how the DM-triggered
    # digest figures out which server(s) this specific person's opt-in(s) actually live in.
    async with _pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT guild_id, content FROM digest_optin WHERE user_id = $1", user_id
        )
        return [(r["guild_id"], r["content"]) for r in rows]


async def all_digest_optins() -> list[tuple[int, int, str]]:
    # Same one-query-for-everyone pattern as all_tracked_by_guild above.
    async with _pool.acquire() as conn:
        rows = await conn.fetch("SELECT guild_id, user_id, content FROM digest_optin")
        return [(r["guild_id"], r["user_id"], r["content"]) for r in rows]


# Personal portfolio, separate from /watchlist which has no position attached, cost_basis is a weighted average.
async def get_portfolio(guild_id: int, user_id: int) -> list[tuple]:
    # guild_id kept in signature for backward compat but portfolios are now global per-user.
    async with _pool.acquire() as conn:
        return await conn.fetch(
            "SELECT ticker, direction, shares, cost_basis FROM portfolio "
            "WHERE user_id = $1 ORDER BY ticker",
            user_id,
        )


async def _get_position(conn, guild_id: int, user_id: int, ticker: str):
    return await conn.fetchrow(
        "SELECT direction, shares, cost_basis FROM portfolio WHERE user_id = $1 AND ticker = $2",
        user_id, ticker,
    )


async def _open_position(
    guild_id: int, user_id: int, ticker: str, direction: str, shares: float, price: float
) -> str:
    # Shared by buy_position (direction="long") and short_position (direction="short"). One position per
    # ticker, so opening a long while a short is open on the same ticker (or vice versa) is rejected
    # instead of silently blending two opposite bets together, returns "ok", or the direction already held.
    async with _pool.acquire() as conn:
        existing = await _get_position(conn, guild_id, user_id, ticker)
        if existing and existing["direction"] != direction:
            return existing["direction"]

        if existing:
            # Blends into one weighted average cost instead of tracking each purchase as its own lot.
            total_shares = existing["shares"] + shares
            total_cost = existing["shares"] * existing["cost_basis"] + shares * price
            new_cost_basis = total_cost / total_shares
            await conn.execute(
                "UPDATE portfolio SET shares = $1, cost_basis = $2 WHERE user_id = $3 AND ticker = $4",
                total_shares, new_cost_basis, user_id, ticker,
            )
        else:
            # guild_id stored as 0; portfolios are now global per-user, the column is kept for schema compat.
            await conn.execute(
                "INSERT INTO portfolio (guild_id, user_id, ticker, direction, shares, cost_basis) "
                "VALUES ($1, $2, $3, $4, $5, $6)",
                0, user_id, ticker, direction, shares, price,
            )
        return "ok"


async def buy_position(guild_id: int, user_id: int, ticker: str, shares: float, price: float) -> str:
    return await _open_position(guild_id, user_id, ticker, "long", shares, price)


async def short_position(guild_id: int, user_id: int, ticker: str, shares: float, price: float) -> str:
    return await _open_position(guild_id, user_id, ticker, "short", shares, price)


async def _close_position(guild_id: int, user_id: int, ticker: str, direction: str, shares: float) -> str:
    # Shared by sell_position (direction="long") and cover_position (direction="short"). Returns "ok",
    # "not_found", "too_many", or the position's actual direction if it doesn't match what was asked for,
    # so /portfolio sell on a short position says to use /portfolio cover instead of just failing quietly.
    async with _pool.acquire() as conn:
        existing = await _get_position(conn, guild_id, user_id, ticker)
        if not existing:
            return "not_found"
        if existing["direction"] != direction:
            return existing["direction"]
        if shares > existing["shares"]:
            return "too_many"

        remaining = existing["shares"] - shares
        # Epsilon guards against float dust, e.g. 10.0 - 10.0 landing on 0.0000000001 instead of exactly 0.
        if remaining <= 1e-9:
            await conn.execute(
                "DELETE FROM portfolio WHERE user_id = $1 AND ticker = $2",
                user_id, ticker,
            )
        else:
            await conn.execute(
                "UPDATE portfolio SET shares = $1 WHERE user_id = $2 AND ticker = $3",
                remaining, user_id, ticker,
            )
        return "ok"


async def sell_position(guild_id: int, user_id: int, ticker: str, shares: float) -> str:
    return await _close_position(guild_id, user_id, ticker, "long", shares)


async def cover_position(guild_id: int, user_id: int, ticker: str, shares: float) -> str:
    return await _close_position(guild_id, user_id, ticker, "short", shares)


async def remove_position(guild_id: int, user_id: int, ticker: str) -> bool:
    async with _pool.acquire() as conn:
        status = await conn.execute(
            "DELETE FROM portfolio WHERE user_id = $1 AND ticker = $2",
            user_id, ticker,
        )
        return _affected(status) > 0


async def edit_position(
    guild_id: int, user_id: int, ticker: str, shares: float | None, cost_basis: float | None
) -> bool:
    # Overwrites directly instead of blending like buy_position/short_position, this is for fixing a
    # typo'd entry, direction stays whatever it already was, editing never flips long into short.
    async with _pool.acquire() as conn:
        existing = await _get_position(conn, guild_id, user_id, ticker)
        if not existing:
            return False

        new_shares = shares if shares is not None else existing["shares"]
        new_cost_basis = cost_basis if cost_basis is not None else existing["cost_basis"]
        await conn.execute(
            "UPDATE portfolio SET shares = $1, cost_basis = $2 WHERE user_id = $3 AND ticker = $4",
            new_shares, new_cost_basis, user_id, ticker,
        )
        return True


# Dedup for the breaking-move scan, one row per ticker (not per server), since it checks a fixed global list.
async def get_breaking_alert_date(ticker: str) -> str | None:
    async with _pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT last_alert_date FROM breaking_move_alerts WHERE ticker = $1", ticker
        )


async def set_breaking_alert_date(ticker: str, date_str: str) -> None:
    async with _pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO breaking_move_alerts (ticker, last_alert_date) VALUES ($1, $2) "
            "ON CONFLICT (ticker) DO UPDATE SET last_alert_date = excluded.last_alert_date",
            ticker, date_str,
        )


# One row per server, /serverdigest posts a daily tracked-list summary to whatever channel this points at.
async def set_server_digest(guild_id: int, channel_id: int, period: str, include_movers: bool) -> None:
    async with _pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO server_digest (guild_id, channel_id, period, include_movers) VALUES ($1, $2, $3, $4) "
            "ON CONFLICT (guild_id) DO UPDATE SET "
            "channel_id = excluded.channel_id, period = excluded.period, include_movers = excluded.include_movers",
            guild_id, channel_id, period, include_movers,
        )


async def disable_server_digest(guild_id: int) -> bool:
    async with _pool.acquire() as conn:
        status = await conn.execute("DELETE FROM server_digest WHERE guild_id = $1", guild_id)
        return _affected(status) > 0


async def all_server_digests() -> list[dict]:
    async with _pool.acquire() as conn:
        rows = await conn.fetch("SELECT guild_id, channel_id, period, include_movers FROM server_digest")
        return [dict(r) for r in rows]


# Lets the website figure out which of a user's own Discord servers actually have the bot installed.
async def upsert_bot_guild(guild_id: int, name: str, icon_hash: str | None) -> None:
    async with _pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO bot_guilds (guild_id, name, icon_hash) VALUES ($1, $2, $3) "
            "ON CONFLICT (guild_id) DO UPDATE SET name = excluded.name, icon_hash = excluded.icon_hash",
            guild_id, name, icon_hash,
        )


async def remove_bot_guild(guild_id: int) -> None:
    async with _pool.acquire() as conn:
        await conn.execute("DELETE FROM bot_guilds WHERE guild_id = $1", guild_id)


async def sync_bot_guilds(guilds: list[tuple[int, str, str | None]]) -> None:
    # Reconciles the full table against bot.guilds on startup, Discord doesn't replay join/leave events missed offline.
    async with _pool.acquire() as conn:
        async with conn.transaction():
            for guild_id, name, icon_hash in guilds:
                await conn.execute(
                    "INSERT INTO bot_guilds (guild_id, name, icon_hash) VALUES ($1, $2, $3) "
                    "ON CONFLICT (guild_id) DO UPDATE SET name = excluded.name, icon_hash = excluded.icon_hash",
                    guild_id, name, icon_hash,
                )
            current_ids = [g[0] for g in guilds]
            await conn.execute("DELETE FROM bot_guilds WHERE guild_id <> ALL($1::bigint[])", current_ids)


# Kept durably, not just DMed to owners, so nothing gets lost if nobody's watching DMs when it comes in.
async def add_feedback(guild_id: int | None, user_id: int, category: str, message: str) -> None:
    async with _pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO feedback (guild_id, user_id, category, message) VALUES ($1, $2, $3, $4)",
            guild_id, user_id, category, message,
        )


async def ping() -> None:
    # Just proves the pool can actually round-trip a query, for /status and the website's status page.
    async with _pool.acquire() as conn:
        await conn.fetchval("SELECT 1")


async def update_heartbeat() -> None:
    async with _pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO bot_status (singleton_id, last_heartbeat) VALUES (1, now()) "
            "ON CONFLICT (singleton_id) DO UPDATE SET last_heartbeat = excluded.last_heartbeat"
        )


# Opt-in display currency, almost nobody sets this, prices just show in their native currency when it's unset.
async def set_currency_pref(guild_id: int, user_id: int, currency: str) -> None:
    async with _pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO currency_pref (guild_id, user_id, currency) VALUES ($1, $2, $3) "
            "ON CONFLICT (guild_id, user_id) DO UPDATE SET currency = excluded.currency",
            guild_id, user_id, currency,
        )


async def get_currency_pref(guild_id: int, user_id: int) -> str | None:
    async with _pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT currency FROM currency_pref WHERE guild_id = $1 AND user_id = $2",
            guild_id, user_id,
        )


async def clear_currency_pref(guild_id: int, user_id: int) -> bool:
    async with _pool.acquire() as conn:
        status = await conn.execute(
            "DELETE FROM currency_pref WHERE guild_id = $1 AND user_id = $2",
            guild_id, user_id,
        )
        return _affected(status) > 0


# What someone says they've put in total, shown next to their live P/L, not derived from any trade,
# so it's as correct for someone who never logs every real-world deposit/withdrawal as for one who does.
async def set_initial_capital(user_id: int, amount: float) -> None:
    async with _pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO portfolio_capital (user_id, initial_amount) VALUES ($1, $2) "
            "ON CONFLICT (user_id) DO UPDATE SET initial_amount = excluded.initial_amount",
            user_id, amount,
        )


async def get_initial_capital(user_id: int) -> float | None:
    async with _pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT initial_amount FROM portfolio_capital WHERE user_id = $1", user_id
        )


# Everything below is the SQL analytics layer: daily_prices is the only table here with real history,
# everything else only ever stores "right now."


async def get_price_tracked_universe() -> list[str]:
    # Every ticker worth keeping daily history for: anyone's open position, watchlist entry, or a
    # server's tracked list. UNION is a plain deduplicating merge of three separate SELECTs.
    async with _pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT ticker FROM portfolio UNION SELECT ticker FROM watchlist UNION SELECT ticker FROM tracked"
        )
    return [r["ticker"] for r in rows]


async def upsert_daily_prices(rows: list[tuple]) -> None:
    # ON CONFLICT means re-running the backfill, or a late/retried daily collection, overwrites that
    # day's numbers instead of erroring or duplicating a (ticker, date) that's already there.
    async with _pool.acquire() as conn:
        await conn.executemany(
            "INSERT INTO daily_prices (ticker, date, close, volume, currency, quote_type) "
            "VALUES ($1, $2, $3, $4, $5, $6) "
            "ON CONFLICT (ticker, date) DO UPDATE SET close = excluded.close, volume = excluded.volume, "
            "currency = excluded.currency, quote_type = excluded.quote_type",
            rows,
        )


async def upsert_fx_rate(rate_date, currency: str, rate_to_usd: float) -> None:
    async with _pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO fx_rate_daily (date, currency, rate_to_usd) VALUES ($1, $2, $3) "
            "ON CONFLICT (date, currency) DO UPDATE SET rate_to_usd = excluded.rate_to_usd",
            rate_date, currency, rate_to_usd,
        )


# GROUP BY collapses every portfolio row down to one per ticker, HAVING filters those GROUPS (not rows)
# to a minimum holder count, the 5-user floor is the privacy rule: no one person's single position is
# ever identifiable from an aggregate.
async def most_held_tickers(min_holders: int = 5, limit: int = 20) -> list[dict]:
    async with _pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT ticker, COUNT(DISTINCT user_id) AS holders, SUM(shares) AS total_shares FROM portfolio "
            "GROUP BY ticker HAVING COUNT(DISTINCT user_id) >= $1 ORDER BY holders DESC LIMIT $2",
            min_holders, limit,
        )
    return [dict(r) for r in rows]


async def most_watched_tickers(min_watchers: int = 5, limit: int = 20) -> list[dict]:
    async with _pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT ticker, COUNT(DISTINCT user_id) AS watchers FROM watchlist "
            "GROUP BY ticker HAVING COUNT(DISTINCT user_id) >= $1 ORDER BY watchers DESC LIMIT $2",
            min_watchers, limit,
        )
    return [dict(r) for r in rows]


async def holdings_by_asset_type(min_holders: int = 5) -> list[dict]:
    async with _pool.acquire() as conn:
        rows = await conn.fetch(
            """
            WITH latest_price AS (
                -- DISTINCT ON keeps one row per ticker, the first in date-descending order, Postgres'
                -- own shortcut for "the latest row per group" without a window function.
                SELECT DISTINCT ON (ticker) ticker, close, currency, quote_type
                FROM daily_prices ORDER BY ticker, date DESC
            ),
            latest_fx AS (
                SELECT DISTINCT ON (currency) currency, rate_to_usd
                FROM fx_rate_daily ORDER BY currency, date DESC
            )
            SELECT
                CASE
                    WHEN lp.quote_type = 'CRYPTOCURRENCY' THEN 'Crypto'
                    WHEN p.ticker = ANY($1::text[]) THEN 'CDR'
                    WHEN p.ticker LIKE '%.TO' THEN 'TSX stock'
                    ELSE 'US stock'
                END AS asset_type,
                SUM(p.shares * lp.close * COALESCE(fx.rate_to_usd, 1)) AS total_value_usd,
                COUNT(DISTINCT p.user_id) AS holders
            FROM portfolio p
            JOIN latest_price lp ON lp.ticker = p.ticker
            LEFT JOIN latest_fx fx ON fx.currency = lp.currency
            GROUP BY asset_type
            HAVING COUNT(DISTINCT p.user_id) >= $2
            ORDER BY total_value_usd DESC
            """,
            list(CDR_TICKERS), min_holders,
        )
    return [dict(r) for r in rows]


async def price_stats(ticker: str, days: int = 60) -> list[dict]:
    async with _pool.acquire() as conn:
        rows = await conn.fetch(
            """
            WITH p AS (
                SELECT date, close,
                    -- A 20-row sliding window ending at the current row, computed for every row at
                    -- once, not a loop recalculating it 365 times.
                    AVG(close) OVER (ORDER BY date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS ma20,
                    -- LAG reaches back to the previous row (yesterday's close) without a self-join.
                    close / NULLIF(LAG(close) OVER (ORDER BY date), 0) - 1 AS daily_return
                FROM daily_prices WHERE ticker = $1
            )
            -- A window function can't nest directly inside another, daily_return has to exist as its
            -- own column first (the CTE above) before STDDEV can window over it here.
            SELECT date, close, ma20, daily_return,
                STDDEV(daily_return) OVER (ORDER BY date ROWS BETWEEN 29 PRECEDING AND CURRENT ROW) AS vol30
            FROM p ORDER BY date DESC LIMIT $2
            """,
            ticker, days,
        )
    return [dict(r) for r in rows]


async def daily_prices_with_stats() -> list[dict]:
    # Same ma20/daily_return/vol30 logic as price_stats, but PARTITION BY ticker runs it once across
    # every ticker instead of looping price_stats() 180 times, one Tableau-ready export.
    async with _pool.acquire() as conn:
        rows = await conn.fetch(
            """
            WITH p AS (
                SELECT ticker, date, close, volume, currency, quote_type,
                    AVG(close) OVER (
                        PARTITION BY ticker ORDER BY date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW
                    ) AS ma20,
                    close / NULLIF(LAG(close) OVER (PARTITION BY ticker ORDER BY date), 0) - 1 AS daily_return
                FROM daily_prices
            )
            SELECT ticker, date, close, volume, currency, quote_type, ma20, daily_return,
                STDDEV(daily_return) OVER (
                    PARTITION BY ticker ORDER BY date ROWS BETWEEN 29 PRECEDING AND CURRENT ROW
                ) AS vol30
            FROM p ORDER BY ticker, date
            """
        )
    return [dict(r) for r in rows]
