from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

import test_replenishment as replenishment_tests
from agents.orchestrator.question import Risk, RiskAnswer, Understood
from src.models import Approval, ExternalContextReport
from src.orchestrator.questions import _stated
from test_allocation_validation import _store_snapshot
from test_replenishment import _bc, _item, _sale

api = replenishment_tests.api
planning = replenishment_tests.planning


@pytest.fixture
def model(api, planning, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    planning(_item("SKU-1", safety_stock=0, vendors=[
        {"vendor_id": "10000", "unit_cost": 2.0, "lead_time_days": 5},
        {"vendor_id": "20000", "unit_cost": 3.0, "lead_time_days": 14},
    ]))
    _store_snapshot(api[1], _bc(stock="10", sales=[_sale(quantity=30, due=3)]))
    asked = {}

    def configure(understood, answer=None):
        monkeypatch.setattr("src.orchestrator.questions.understand", lambda *args: understood)

        def assess(question, facts):
            asked["facts"] = {fact["id"]: fact["text"] for fact in facts}
            return answer

        monkeypatch.setattr("src.orchestrator.questions.assess", assess)
        return asked

    return configure


def _ask(client, question="What are the risks in ordering SKU-1 from vendor-10000?"):
    response = client.post("/api/agents/questions", json={"question": question})
    assert response.status_code == 200, response.text
    return response.json()


def test_risks_rest_on_facts_and_wording_with_other_numbers_is_dropped(api, model):
    client, sessions = api
    with sessions() as db:
        db.add(ExternalContextReport(
            id="r1", source="Vendor mail", observed_at=datetime.now(timezone.utc),
            expires_at=datetime.now(timezone.utc) + timedelta(days=30), approved_by="planner",
            result={"summary": "s", "vendor_numbers": ["10000"], "candidates": [
                {"fact": "f", "evidence_quote": "The plant closes for maintenance."},
            ]},
        ))
        db.commit()
    # The numbers settle what is asked, so the model is not needed to find the item and vendor.
    asked = model(
        None,
        RiskAnswer(summary="Vendor 10000 is late for the open orders.", risks=[
            Risk(level="medium", title="Plant closure", detail="The plant closes.", evidence=["report:r1", "made-up"]),
            Risk(level="high", title="Too late", detail="It costs 999 more.", evidence=["outlook:SKU-1"]),
            Risk(level="high", title="Strike", detail="A strike is coming.", evidence=["made-up"]),
        ]),
    )

    answer = _ask(client)

    assert answer["status"] == "answered" and answer["message"] == "Vendor 10000 is late for the open orders."
    assert [(risk["title"], risk["detail"], risk["sources"]) for risk in answer["risks"]] == [
        ("Too late", "", ["outlook:SKU-1"]), ("Plant closure", "The plant closes.", ["report:r1"]),
    ]
    facts = asked["facts"]
    assert "2 days after stock is used up" in facts["timing:SKU-1:10000:0"]
    assert "timing:SKU-1:20000:1" not in facts  # only the vendor asked about
    assert "The plant closes for maintenance." in facts["report:r1"]
    assert "Weather" in answer["not_checked"][0]
    with sessions() as db:
        assert db.scalars(select(Approval)).all() == []


@pytest.mark.parametrize("question, found", [
    ("Risks of ordering sku-1?", ("SKU-1", None)),
    ("Which items are risky to buy from vendor-10000?", (None, "10000")),
    ("Risks of the blue chair from vendor 10000?", None),
    ("Risks of SKU-1 from Fabrikam?", None),
    ("Risks of Item-4 from vendor 10000?", None),
    ("Compare SKU-1 and SKU-2", None),
])
def test_the_model_finds_the_item_and_vendor_only_when_numbers_do_not_settle_it(question, found):
    stated = _stated(question, ["SKU-1", "SKU-2"], ["10000", "20000"])

    assert (stated and (stated.item_number, stated.vendor_number)) == found


def test_an_item_that_is_not_known_is_asked_about_instead_of_guessed(api, model):
    asked = model(Understood(topic="supply_risk", item_text="Item-4", item_number="Item-4", vendor_number="10000"))

    answer = _ask(api[0], "What are the risks in ordering Item-4 from vendor-10000?")

    assert answer["status"] == "clarify" and "Item-4" in answer["message"] and "SKU-1" in answer["message"]
    assert asked == {}
