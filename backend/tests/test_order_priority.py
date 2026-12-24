import json
from datetime import date
from decimal import Decimal

import test_exception_strategy as strategy_tests
from agents.demand_inventory import order_priority as priority_agent
from src.orchestrator.exception_strategy import analyze_queued
from src.netting import Demand, allocate
from test_delay_impact import _bc, _day, _prepare, _sale, _track

api = strategy_tests.api
strategy = strategy_tests.strategy


def test_protected_lines_are_served_first_without_increasing_the_total_shortage():
    supply = [(date(2026, 1, 10), Decimal(10))]
    demand = [Demand(date(2026, 1, 1), "A", 1, Decimal(10)), Demand(date(2026, 1, 2), "B", 1, Decimal(10))]

    by_due_date = allocate(Decimal(10), supply, demand, lambda line: 1)
    b_first = allocate(Decimal(10), supply, demand, lambda line: 0 if line.order_number == "B" else 1)

    assert [short for short, _ in by_due_date] == [Decimal(0), Decimal(10)]
    assert b_first == [(Decimal(10), date(2026, 1, 10)), (Decimal(0), date(2026, 1, 2))]
    # A later protected order takes the later receipt, leaving today's stock to the earlier one.
    later = [demand[0], Demand(date(2026, 1, 11), "B", 1, Decimal(10))]
    result = allocate(Decimal(10), supply, later, lambda line: 0 if line.order_number == "B" else 1)
    assert [short for short, _ in result] == [Decimal(0), Decimal(0)]


def test_a_delay_backorders_the_order_that_can_wait_instead_of_the_latest_due(api, monkeypatch):
    monkeypatch.setenv("ORDER_PRIORITY_ENABLED", "true")
    asked = []

    def rank(facts):
        asked.append(facts)
        return {"SO-KEY": ("protect", "Product launch."), "SO-INT": ("can_wait", "Internal stock transfer.")}

    monkeypatch.setattr("src.demand_inventory.order_priority.rank_orders", rank)
    sales = [_sale("SO-INT", "SKU-4401", 200, 11), _sale("SO-KEY", "SKU-4401", 100, 12)]
    client, sessions = _prepare(api, _bc(sales))
    _track(sessions, ocean=20)
    assert client.get("/api/delay-impacts").status_code == 200

    assert analyze_queued(sessions) == 1
    [case] = client.get("/api/exceptions").json()

    options = {option["key"]: option for option in case["options"]}
    # By due date SO-KEY would wait; the same 100 units now wait on SO-INT.
    assert options["B"]["actions"] == [
        f"Tell sales: SO-INT line 10000: 100 PCS ships about 12 day(s) late (due {_day(11)}, covered {_day(23)})."
    ]
    assert case["facts"]["position"]["units_short"] == "100"
    assert [(row["order_number"], row["priority"]) for row in case["facts"]["order_priority"]] == [
        ("SO-INT", "can_wait"), ("SO-KEY", "protect"),
    ]
    assert [order["order_number"] for order in asked[0]["orders"]] == ["SO-INT", "SO-KEY"]

    decided = client.post(f"/api/exceptions/{case['id']}/decision", json={"option": "B", "version": case["version"]})

    assert decided.status_code == 200, decided.text
    assert len(asked) == 1


def test_only_known_orders_and_priorities_are_accepted_from_the_model(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(priority_agent, "complete", lambda *_: json.dumps({"orders": [
        {"order_number": "SO-1", "priority": "ship_it_free"},
        {"order_number": "SO-9", "priority": "protect"},
        {"order_number": "SO-2", "priority": "protect", "reason": "Priority 1."},
    ]}))

    answers = priority_agent.rank_orders({"orders": [{"order_number": "SO-1"}, {"order_number": "SO-2"}]})

    assert answers == {"SO-2": ("protect", "Priority 1.")}
