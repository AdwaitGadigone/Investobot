import logging
from collections import deque

# Bounded so this can never itself become the memory leak it exists to help diagnose.
_MAX_ENTRIES = 200
_entries: deque[str] = deque(maxlen=_MAX_ENTRIES)


class RecentErrorsHandler(logging.Handler):
    # Lets !errors show what actually went wrong without needing shell access to the host's own console.
    def emit(self, record: logging.LogRecord) -> None:
        _entries.append(self.format(record))


def install() -> None:
    handler = RecentErrorsHandler(level=logging.WARNING)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(handler)


def get_recent(count: int = 20) -> list[str]:
    return list(_entries)[-count:]
