import pytest
from sqlalchemy import select

import src.orchestrator.decision_cards as cards_module
import test_replenishment as replenishment_tests
from agents.demand_inventory import stockout_brief as brief_agent
from src.models import DecisionCard
from test_allocation_validation import _store_snapshot
from test_decision_cards import _cards, _short_snapshot
from test_delay_impact import _day, _prepare, _track
from test_replenishment import _approvals, _bc, _evaluate

api = replenishment_tests.api
planning = replenishment_tests.planning


@pytest.fixture(autouse=True)
def briefs(monkeypatch):
    monkeypatch.setenv("STOCKOUT_BRIEF_ENABLED", "true")
    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)


@pytest.mark.parametrize("text", [
    "Short 100 units from {first}.",  # its own figure
    "Short {short} from {unknown}.",
    "Stock runs out soon.",  # leaves out a required fact
    "Short {short} {{broken} {first}.",
])
def test_a_draft_that_states_its_own_facts_is_refused(text):
    assert not brief_agent.usable(text, ["short", "first"], ["short", "first"])


def test_a_proposal_explains_itself_with_calculated_figures_only(api, planning, monkeypatch):
    client, sessions = api
    drafts = ["Demand outruns stock: {order_quantity} {unit} of {item} are needed."]
    monkeypatch.setattr("src.demand_inventory.stockout_brief.write", lambda facts, template, required: drafts[0])
    _store_snapshot(sessions, _bc(stock="10"))

    _evaluate(client)

    [approval] = _approvals(sessions)
    assert approval.payload["brief"] == {
        "text": "Demand outruns stock: 40 PCS of SKU-1 are needed.", "source": "llm",
    }


def test_without_a_model_the_fixed_wording_states_the_figures(api, planning):
    client, sessions = api
    _store_snapshot(sessions, _bc(stock="10"))

    _evaluate(client)

    brief = _approvals(sessions)[0].payload["brief"]
    assert brief["source"] == "rules"
    assert brief["text"].startswith("SKU-1 has 10 PCS on hand and 0 due within 14 days, below its reorder point of 50")


def test_a_delay_card_brief_is_written_in_the_background_and_follows_to_the_proposal(api, monkeypatch):
    client, sessions = _prepare(api, _short_snapshot())
    _track(sessions, ocean=20)
    [card] = _cards(client)
    assert card["content"]["brief"]["source"] == "rules"
    assert "moved 13 day(s)" in card["content"]["brief"]["text"]

    monkeypatch.setattr(
        "src.demand_inventory.stockout_brief.write",
        lambda *_: "{item} runs {short} short from {first_short_date} because {po_number} slipped to {revised}.",
    )
    cards_module.write_briefs(sessions)
    [explained] = _cards(client)

    assert explained["version"] == card["version"]
    assert explained["content"]["brief"] == {
        "text": f"SKU-4401 runs 100 short from {_day(12)} because PO-2026-1042 slipped to {_day(23)}.",
        "source": "llm",
    }
    decided = client.post(
        f"/api/decision-cards/{card['id']}/decision", json={"choice": "buy", "version": card["version"]},
    )
    assert decided.status_code == 200, decided.text
    assert _approvals(sessions)[0].payload["brief"] == explained["content"]["brief"]
    with sessions() as db:
        assert db.scalars(select(DecisionCard)).one().status == "decided"
