"""Regressions from multi-turn storefront shopping reviews."""

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from test_commerce import Search, change, commerce, harness, new, plan

from app.commerce_flow import handle_turn
from app.commerce_intent import direct_plan
from app.commerce_models import IntentPlan, ShoppingState, ShoppingTask
from app.commerce_storefront import handle_storefront_turn
from app.main import create_app
from app.product_search import bundle_evidence
from app.search_models import ProductSearchRequest


def run(state, message, search, proposal=None):
    proposal = proposal or direct_plan(message)
    return handle_storefront_turn(state.model_dump(), proposal, message, search, handle_turn)


@pytest.mark.parametrize(
    "section,message,goal,budget",
    [
        ("clothing", "Are maternity clothing products available?", "maternity clothing", None),
        ("clothing", "Linen shorts under $25.", "Linen shorts", Decimal("24.99")),
        ("beauty", "Charcoal face mask under $20.", "Charcoal face mask", Decimal("19.99")),
        ("beauty", "FACE SCRUBER", "FACE SCRUBER", None),
        ("footwear", "Running shoes under $80.", "Running shoes", Decimal("79.99")),
        ("fashion", "Silver necklace under $35.", "Silver necklace", Decimal("34.99")),
    ],
)
def test_catalog_request_recovers_named_goal_from_incomplete_plan(section, message, goal, budget):
    search = Search()
    search.empty = True
    state, result = run(
        ShoppingState(storefront_id=section),
        message,
        search.search,
        direct_plan(message)
        or IntentPlan(
            intent="new_task", scope="shopping", evidence=message, recommendation_requested=False
        ),
    )
    assert result["action"] == "recommend"
    assert state.active().query == goal
    assert search.calls[-1].filters.max_price == budget
    assert search.calls[-1].filters.storefront_id == section


def test_per_item_scopes_price_and_ingredient_rules_without_crossing_products():
    message = "Show me a paraben-free shampoo and a sulfate-free conditioner under $20 each."
    proposal = IntentPlan.model_validate(
        plan(
            "search",
            message,
            requests=[
                {"evidence": "Show me a paraben-free shampoo under $20 each.", "changes": []},
                {
                    "evidence": "a sulfate-free conditioner under $20 each.",
                    "changes": [change("max_price", "20", "$20")],
                },
            ],
        )
    )
    search = Search()
    search.empty = True
    state, result = run(ShoppingState(storefront_id="beauty"), message, search.search, proposal)
    assert result["action"] == "multi"
    assert direct_plan(message).intent == "search"
    assert all(task.sources["max_price"]["evidence"] == "under $20 each." for task in state.tasks)
    assert [(call.product_goal, call.filters.max_price) for call in search.calls] == [
        ("paraben-free shampoo", Decimal("19.99")),
        ("sulfate-free conditioner", Decimal("19.99")),
    ]
    assert [call.filters.attributes for call in search.calls] == [
        {"material_type_free": "paraben-free"},
        {"material_type_free": "sulfate-free"},
    ]


def test_compound_requests_keep_literal_details_that_repeat_the_category_word():
    message = (
        "Find a makeup primer for oily skin and a setting spray that keeps makeup fresh all day."
    )
    search = Search()
    search.empty = True
    state, result = run(
        ShoppingState(storefront_id="beauty"),
        message,
        search.search,
        IntentPlan(
            intent="search", scope="shopping", evidence=message, recommendation_requested=True
        ),
    )
    assert result["action"] == "multi"
    assert [task.query for task in state.tasks] == ["makeup primer", "setting spray"]
    assert "keeps makeup fresh all day" in state.tasks[1].need
    assert "oily skin" in state.tasks[0].need and "oily skin" not in state.tasks[1].need


def test_named_set_keeps_one_budget_and_its_required_contents_on_refinement():
    message = "I want a complete travel-size skincare set with cleanser, moisturizer and sunscreen under $35."
    search = Search()
    search.empty = True
    state, result = run(ShoppingState(storefront_id="beauty"), message, search.search)
    assert result["action"] == "recommend"
    assert len(state.tasks) == 1
    assert "cleanser, moisturizer and sunscreen" in result["reply"]
    assert search.calls[-1].filters.max_price == Decimal("34.99")
    goal = "complete travel-size skincare set with cleanser, moisturizer and sunscreen"
    assert search.calls[-1].product_goal == goal
    cheaper = "Make it $25"
    state, _ = run(state, cheaper, search.search)
    assert search.calls[-1].product_goal == goal
    assert state.active().filters.max_price == Decimal("25")


def test_empty_refinement_respects_same_size_in_the_next_question():
    search = Search()
    search.empty = True
    task = ShoppingTask(id=1, query="running shoes")
    task.filters.attributes["size"] = "US 9"
    state = ShoppingState(tasks=[task], active_task_id=1)
    message = "Under $50 instead, same size"
    _, result = run(
        state,
        message,
        search.search,
        IntentPlan(intent="refine", evidence=message, recommendation_requested=True),
    )
    assert result["reply"].endswith("Would you like to try a higher budget and keep size US 9?")


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Includes cleanser, moisturizer and sunscreen.", True),
        ("Works well with cleanser, moisturizer and sunscreen.", False),
        ("Includes cleanser and moisturizer. Sunscreen is sold separately.", False),
        ("Does not include cleanser, moisturizer or sunscreen.", False),
        ("May include cleanser, moisturizer and sunscreen.", False),
    ],
)
def test_set_listing_requires_explicit_component_evidence(text, expected):
    record = {
        "title": "Travel-size skincare kit",
        "content_source_fields": {"features": ["/feature/0"], "description": []},
        "content": {"features": [text], "description": []},
    }
    assert bool(bundle_evidence(record, ["cleanser", "moisturizer", "sunscreen"])) == expected


def test_archive_continues_pending_search_and_restores_saved_snapshot_after_restart(tmp_path):
    message = "New lipstick under $30"
    config, app, _ = harness(
        tmp_path,
        {
            message: plan("new_task", message, change("query", "lipstick", "lipstick")),
        },
    )
    with TestClient(app) as client:
        search = app.state.product_search = Search()
        conversation = new(client)
        saved = ShoppingState(
            active_task_id=1,
            tasks=[
                ShoppingTask(id=i, query=goal)
                for i, goal in enumerate(
                    ["sunscreen", "moisturizer", "cleanser", "shampoo", "serum"], 1
                )
            ],
        )
        task = saved.active()
        task.filters.max_price = Decimal("18")
        task.shown = search.search(ProductSearchRequest(query=task.query, filters=task.filters))[
            "results"
        ]
        original_ids = [row["product_id"] for row in task.shown]
        app.state.store.commit_commerce_turn(conversation, "first", saved, {"reply": "saved"}, 0)
        blocked = commerce(client, conversation, message)
        assert blocked["action"] == "clarify" and "archive task 1" in blocked["reply"]
        continued = commerce(client, conversation, "Archive task 1")
        assert continued["preferences"]["active_task_id"] == 6
        assert continued["preferences"]["archived_tasks"] == [{"id": 1, "query": "sunscreen"}]
        assert search.calls[-1].filters.max_price == Decimal("29.99")
    with TestClient(create_app(config)) as restarted:
        reopened = commerce(restarted, conversation, "Back to sunscreen")
        assert reopened["action"] == "clarify" and "archive task" in reopened["reply"]
        resumed = commerce(restarted, conversation, "Archive task 6")
        assert resumed["preferences"]["active_task_id"] == 1
        assert resumed["timings"]["search_calls"] == 0
        assert [row["product_id"] for row in resumed["products"]] == original_ids
        assert resumed["preferences"]["tasks"][-1]["filters"]["max_price"] == "18"
