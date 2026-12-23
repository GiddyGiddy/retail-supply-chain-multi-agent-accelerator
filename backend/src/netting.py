"""Date-ordered netting shared by the delay impact check and the transfer advice."""

from datetime import date
from decimal import Decimal
from typing import NamedTuple

ZERO = Decimal(0)


class Demand(NamedTuple):
    due: date
    order_number: str
    line_no: int
    quantity: Decimal


def dated(value: date | None) -> date | None:
    # Business Central sends 0001-01-01 for a blank date.
    return None if value is None or value.year == 1 else value


def shortfalls(on_hand: Decimal, supply: list[tuple[date, Decimal]], demand: list[Demand]) -> list[Decimal]:
    """Unmet quantity of each demand line on its due date; demand must be in due-date order."""
    used, short = ZERO, []
    for line in demand:
        used += line.quantity
        available = on_hand + sum((qty for day, qty in supply if day <= line.due), ZERO)
        short.append(min(line.quantity, max(ZERO, used - available)))
    return short
