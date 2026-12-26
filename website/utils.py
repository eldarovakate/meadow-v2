import re

_MONTHS_GENITIVE_RU = [
    'января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
    'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря',
]


# Order.total and OrderItem.unit_price are PositiveIntegerFields in whole rubles.
MAX_RUBLES = 2_147_483_647
_RUBLES = re.compile(
    r"(?P<amount>[0-9]{1,10}|[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3}){1,3})"
    r"(?:[.,]00)?\s*(?:₽|руб\.?|р\.?)?", re.IGNORECASE,
)


def parse_price_to_int(price):
    """Only unambiguous whole rubles. Never turn 4 800,00 into 480 000."""
    match = _RUBLES.fullmatch(str(price).strip())
    if not match:
        return None
    amount = int("".join(match["amount"].split()))
    return amount if 0 < amount <= MAX_RUBLES else None


def format_date_ru(d):
    """'1 октября 2026 года' — Django's |date:"E" filter gives nominative month names, wrong for this phrasing."""
    return f"{d.day} {_MONTHS_GENITIVE_RU[d.month - 1]} {d.year} года"


def format_date_ru_short(d):
    """'1 октября' — day + month only, for compact headline use (no year/'года')."""
    return f"{d.day} {_MONTHS_GENITIVE_RU[d.month - 1]}"
