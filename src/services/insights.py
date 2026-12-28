import asyncio
import logging
from datetime import datetime, timezone

import pandas as pd
import yfinance as yf

from services import db, fx, market_data

log = logging.getLogger("investo.insights")


def _fetch_history_sync(ticker: str, period: str) -> list[dict]:
    t = yf.Ticker(ticker)
    hist = t.history(period=period, interval="1d")
    if hist.empty:
        return []
    currency = getattr(t.fast_info, "currency", None) or "USD"
    # get_quote() already paid for this ticker's t.info call at some point for most tickers worth
    # backfilling, a second one here just to classify stock/ETF/crypto would be pure waste.
    quote_type = market_data.get_cached_quote_type(ticker)
    if quote_type is None:
        try:
            quote_type = t.info.get("quoteType")
        except Exception:
            # Not fatal, asset-type classification just falls back to the ticker-shape rules without it.
            pass
    return [
        {
            "ticker": ticker,
            "date": idx.date(),
            "close": float(row["Close"]),
            "volume": int(row["Volume"]) if pd.notna(row["Volume"]) else None,
            "currency": currency,
            "quote_type": quote_type,
        }
        for idx, row in hist.iterrows()
    ]


async def _collect_for_tickers(tickers: list[str], period: str) -> None:
    results = await asyncio.gather(
        *(asyncio.to_thread(_fetch_history_sync, t, period) for t in tickers), return_exceptions=True
    )

    rows = []
    currencies_seen = set()
    for ticker, result in zip(tickers, results):
        if isinstance(result, Exception):
            log.warning("daily_prices collection failed for %s: %s", ticker, result)
            continue
        for day in result:
            rows.append((
                day["ticker"], day["date"], day["close"], day["volume"], day["currency"], day["quote_type"],
            ))
            currencies_seen.add(day["currency"])

    if rows:
        await db.upsert_daily_prices(rows)

    today = datetime.now(timezone.utc).date()
    for currency in currencies_seen:
        if currency == "USD":
            rate = 1.0
        else:
            rate = await fx.get_fx_rate(currency, "USD")
        if rate is not None:
            await db.upsert_fx_rate(today, currency, rate)

    log.info("daily_prices collection: %d tickers, %d rows written", len(tickers), len(rows))


async def backfill_one_year() -> None:
    # One-off, run manually, not from the scheduler: fetching a full year for every tracked ticker at
    # once is exactly the kind of burst Yahoo rate-limits, the daily job below only ever asks for "today."
    tickers = await db.get_price_tracked_universe()
    await _collect_for_tickers(tickers, period="1y")


async def collect_today() -> None:
    # Called once a day by the scheduler. "5d" not "1d": a Monday run after a long weekend still needs
    # Friday's close to be in Yahoo's window, the upsert in db.upsert_daily_prices makes re-sending
    # days that are already stored harmless.
    tickers = await db.get_price_tracked_universe()
    await _collect_for_tickers(tickers, period="5d")
