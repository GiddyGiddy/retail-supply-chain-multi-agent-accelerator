"""Date-ordered netting shared by the delay impact check and the transfer advice."""

from collections.abc import Callable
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


def allocate(
    on_hand: Decimal, supply: list[tuple[date, Decimal]], demand: list[Demand], rank: Callable[[Demand], int],
) -> list[tuple[Decimal, date | None]]:
    """Serve demand in rank then due-date order: (units not met on time, date fully met) per line.

    Each line takes the latest stock that still arrives in time, which leaves earlier stock for
    earlier orders, so the total met on time is as high as in plain due-date order.
    """
    lots = [[date.min, max(on_hand, ZERO)], *([day, quantity] for day, quantity in sorted(supply))]
    order = sorted(range(len(demand)), key=lambda i: (rank(demand[i]), demand[i]))
    need = [line.quantity for line in demand]
    covered: list[date | None] = [line.due for line in demand]
    for index in order:
        for lot in reversed([lot for lot in lots if lot[0] <= demand[index].due]):
            taken = min(need[index], lot[1])
            lot[1] -= taken
            need[index] -= taken
    short = list(need)
    for index in order:
        for lot in lots:
            taken = min(need[index], lot[1])
            if taken:
                lot[1] -= taken
                need[index] -= taken
                covered[index] = max(lot[0], demand[index].due)
        if need[index]:
            covered[index] = None
    return list(zip(short, covered))


def shortfalls(on_hand: Decimal, supply: list[tuple[date, Decimal]], demand: list[Demand]) -> list[Decimal]:
    """Unmet quantity of each demand line on its due date; demand must be in due-date order."""
    used, short = ZERO, []
    for line in demand:
        used += line.quantity
        available = on_hand + sum((qty for day, qty in supply if day <= line.due), ZERO)
        short.append(min(line.quantity, max(ZERO, used - available)))
    return short
