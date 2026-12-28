import asyncio
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from services import db

OUT_PATH = Path(__file__).resolve().parent / "daily_prices_export.csv"
COLUMNS = ["ticker", "date", "close", "volume", "currency", "quote_type", "ma20", "daily_return", "vol30"]


async def main():
    await db.init_db()
    rows = await db.daily_prices_with_stats()
    await db._pool.close()

    with open(OUT_PATH, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    print(f"wrote {len(rows)} rows to {OUT_PATH}")


asyncio.run(main())
