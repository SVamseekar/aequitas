"""Fixed holiday inputs for the independent SQL reference-date selector."""

from datetime import date, timedelta

from dateutil.easter import easter


def _monday(day: date, *, previous: bool = False) -> date:
    return day + timedelta(days=-day.weekday() if previous else (-day.weekday()) % 7)


def holidays(country: str, year: int) -> set[date]:
    """Return the national holiday exclusions used for reference dates."""
    sunday = easter(year)
    christmas = date(year, 12, 25)
    dates = {date(year, 1, 1), christmas, christmas + timedelta(days=1), sunday + timedelta(days=1)}
    if country == "england":
        dates.add(sunday - timedelta(days=2))
        for day in sorted(dates):
            if day.weekday() >= 5:
                dates.remove(day)
                substitute = _monday(day)
                while substitute in dates:
                    substitute += timedelta(days=1)
                dates.add(substitute)
        dates.add(_monday(date(year, 8, 31), previous=True))
        dates.add(date(year, 5, 8) if year in {1995, 2020} else _monday(date(year, 5, 1)))
        jubilees = {2002: (3, 4), 2012: (4, 5), 2022: (2, 3)}
        if year in jubilees:
            dates.update(date(year, 6, day) for day in jubilees[year])
        else:
            dates.add(_monday(date(year, 5, 31), previous=True))
        exceptional = {1999: (12, 31), 2011: (4, 29), 2022: (9, 19), 2023: (5, 8)}
        if year in exceptional:
            dates.add(date(year, *exceptional[year]))
    elif country == "ireland":
        dates.update(_monday(date(year, month, 1)) for month in (5, 6, 8))
        dates.update({date(year, 3, 17), _monday(date(year, 10, 31), previous=True)})
        if year >= 2023:
            february = date(year, 2, 1)
            dates.add(february if february.weekday() == 4 else _monday(february))
        if year == 2022:
            dates.add(date(year, 3, 18))
    elif country == "netherlands":
        monarch = date(year, 4, 27 if year >= 2014 else 30)
        dates.add(monarch - timedelta(days=int(monarch.weekday() == 6)))
        if year % 5 == 0:
            dates.add(date(year, 5, 5))
        dates.update(sunday + timedelta(days=d) for d in (-2, 0, 39, 49, 50))
    elif country == "france":
        dates.remove(christmas + timedelta(days=1))
        dates.update(
            date(year, m, d) for m, d in ((5, 1), (5, 8), (7, 14), (8, 15), (11, 1), (11, 11))
        )
        dates.update(sunday + timedelta(days=d) for d in (39, 50))
    return dates
