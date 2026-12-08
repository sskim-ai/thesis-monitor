"""Point-in-time availability shared by both official DART EPS methods."""
from datetime import date, datetime
from zoneinfo import ZoneInfo


def _available(row, cutoff):
    """A day-only Korean filing is usable on that day only with an actual prior capture."""
    cutoff = str(cutoff)
    day = row.get('publication_date')
    if not day:
        return False
    try:
        limit = datetime.fromisoformat(cutoff)
        as_of = limit.astimezone(ZoneInfo('Asia/Seoul')).date() if limit.tzinfo else limit.date()
        filed = date.fromisoformat(day)
        if filed != as_of:
            return filed < as_of
        captured = datetime.fromisoformat(row.get('retrieved_at') or '')
        return (limit.tzinfo is not None and captured.tzinfo is not None and captured <= limit
                and captured.astimezone(ZoneInfo('Asia/Seoul')).date() == filed)
    except (TypeError, ValueError):
        return False
