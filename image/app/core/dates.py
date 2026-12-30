"""Date helpers shared by modules whose entries span a range of days."""


def in_year(entry: dict, year: int) -> bool:
    """Whether the entry's start–end range touches the year.

    Filtering by start date alone dropped a vacation from 28 December to
    8 January out of the January calendar and out of the new year's account.
    An entry without a readable start date stays visible instead of vanishing;
    without a readable end date it counts as a single day.
    """
    try:
        start = int(entry.get("start_date", "")[:4])
    except (ValueError, TypeError):
        return True
    try:
        end = int(entry.get("end_date", "")[:4])
    except (ValueError, TypeError):
        end = start
    return start <= year <= max(start, end)
