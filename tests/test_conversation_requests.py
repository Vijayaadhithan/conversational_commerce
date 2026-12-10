"""Regression conversations: literal preferences, product scope, replay, and recovery."""

import json
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from support.commerce import Search, change, commerce, harness, new, plan

from app.commerce import handle_turn, matching_families
from app.commerce_models import IntentPlan, ShoppingState, ShoppingTask
from app.main import create_app
from app.product_search import ProductFilters


@pytest.mark.parametrize("first,second", [("shampoo", "moisturizer"), ("cleanser", "moisturizer")])
def test_product_requests_keep_budgets_and_references_separate(tmp_path, first, second):
    message = f"{first} under $15 and {second} under $25"
    followup = f"{first} under $10 instead"
    plans = {
        message: plan(
            "search",
            message,
            requests=[
                {"evidence": f"{first} under $15", "changes": [change("query", first, first)]},
                {"evidence": f"{second} under $25", "changes": [change("query", second, second)]},
            ],
        ),
        followup: plan("refine", followup, change("max_price", "10", "$10")),
        "details about the first in task 2": plan("details", "details about the first in task 2"),
    }
    config, app, _ = harness(tmp_path, plans)
    with TestClient(app) as client:
        search = app.state.product_search = Search()
        session = new(client)
        result = commerce(client, session, message)
        assert result["action"] == "multi" and len(result["groups"]) == 2
        assert [call.filters.max_price for call in search.calls] == [
            Decimal("14.99"),
            Decimal("24.99"),
        ]
        assert first not in search.calls[1].query and second not in search.calls[0].query
        tasks = result["preferences"]["tasks"]
        assert [task["query"] for task in tasks] == [first, second]
        assert all(
            row["task_id"] == group["task_id"]
            for group in result["groups"]
            for row in group["products"]
        )
        assert result["preferences"]["turns"] == 1
        ambiguous = commerce(client, session, "Compare the first two")
        assert ambiguous["action"] == "clarify" and len(search.calls) == 2
        assert ambiguous["preferences"]["tasks"] == tasks
        result = commerce(client, session, "details about the first in task 2")
        assert result["action"] == "details" and len(result["products"]) == 1
        result = commerce(client, session, followup)
        assert result["preferences"]["active_task_id"] == 1
        assert result["preferences"]["tasks"][1]["filters"]["max_price"] == "24.99"
        assert search.calls[-1].filters.max_price == Decimal("9.99")
        assert search.calls[-1].query.startswith(first)
        expected = client.get(f"/conversations/{session}/preferences").json()
    with TestClient(create_app(config)) as restarted:
        assert restarted.get(f"/conversations/{session}/preferences").json() == expected
        history = restarted.get(f"/conversations/{session}/messages").json()["messages"]
        assert len(history[1]["commerce"]["groups"]) == 2


def test_multi_followup_updates_named_tasks_without_creating_duplicates():
    search = Search()
    message = "shampoo under $15 and moisturizer under $25"
    state, _ = handle_turn(
        {}, IntentPlan(intent="search", evidence=message), message, search.search
    )
    message = "shampoo under $10 and moisturizer under $20"
    state, _ = handle_turn(
        state.model_dump(), IntentPlan(intent="refine", evidence=message), message, search.search
    )
    assert len(state.tasks) == 2
    assert [task.filters.max_price for task in state.tasks] == [Decimal("9.99"), Decimal("19.99")]
    assert all(not task.need for task in state.tasks)


def test_multiple_products_browse_without_optional_recipient():
    message = "a shirt and shampoo under $15"
    state, result = handle_turn(
        {}, IntentPlan(intent="search", evidence=message), message, Search().search
    )
    assert [group["action"] for group in result["groups"]] == ["recommend", "recommend"]
    assert state.tasks[0].pending_kind == ""
    message = "the shirt is for men"
    state, result = handle_turn(
        state.model_dump(),
        IntentPlan.model_validate(
            plan("refine", message, change("attribute.department", "mens", "men"))
        ),
        message,
        Search().search,
    )
    assert state.active_task_id == 1 and state.active().filters.attributes == {"department": "mens"}
    assert state.tasks[1].filters.max_price == Decimal("14.99")


def test_new_product_same_family_starts_with_fresh_constraints():
    state = ShoppingState(
        tasks=[
            ShoppingTask(
                id=1,
                query="moisturizer",
                filters=ProductFilters(domain="beauty", family="skin_care", max_price="20"),
            )
        ],
        active_task_id=1,
    )
    message = "Now I need a cleanser"
    state, _ = handle_turn(
        state.model_dump(),
        IntentPlan.model_validate(plan("refine", message, change("query", "cleanser", "cleanser"))),
        message,
        Search().search,
    )
    assert len(state.tasks) == 2 and state.active().query == "cleanser"
    assert state.active().filters.max_price is None


def test_limit_is_atomic_and_does_not_silently_drop_a_product():
    state = ShoppingState(
        tasks=[ShoppingTask(id=i, query="lipstick") for i in range(1, 5)], active_task_id=4
    )
    message = "shampoo and moisturizer"
    search = Search()
    updated, result = handle_turn(
        state.model_dump(), IntentPlan(intent="search", evidence=message), message, search.search
    )
    assert result["action"] == "clarify" and len(updated.tasks) == 4 and not search.calls


def test_longest_product_name_wins_and_substrings_do_not_match():
    assert matching_families("makeup brush") == ["beauty_tools"]
    assert matching_families("shirt for spring") == ["apparel"]
    assert matching_families("watching my budget") == []


@pytest.mark.parametrize(
    "message",
    [
        "shampoo, conditioner, and moisturizer",
        "shampoo. Also moisturizer",
        "shampoo as well as moisturizer",
    ],
)
def test_common_list_and_sentence_forms_preserve_all_products(message):
    state, result = handle_turn(
        {}, IntentPlan(intent="search", evidence=message), message, Search().search
    )
    assert result["action"] == "multi"
    assert len(state.tasks) == (3 if "conditioner" in message else 2)


def test_optional_examples_make_room_for_saved_tasks_and_repair_feedback(tmp_path):
    from app.main import byte_size

    message = "shampoo under $10 instead"
    answers = [
        plan("refine", message, change("brand", "Invented", "shampoo")),
        plan("refine", message, change("max_price", "10", "$10")),
    ]
    config, app, calls = harness(tmp_path, {message: answers})
    with TestClient(app) as client:
        app.state.product_search = Search()
        session = new(client)
        tasks = [
            ShoppingTask(id=i, query=query, need="a preference " * 15)
            for i, query in enumerate(["shampoo", "moisturizer", "cleanser", "bag", "lipstick"], 1)
        ]
        state = ShoppingState(tasks=tasks, active_task_id=1)
        state.active().shown = [{"title": "Example listing " * 12, "brand": None} for _ in range(5)]
        app.state.store.commit_commerce_turn(session, "initial", state, {"reply": "saved"}, 0)
        result = commerce(client, session, message)
        assert result["intent_attempts"] == 2 and len(result["preferences"]["tasks"]) == 5
        for call in calls:
            assert byte_size(call["messages"]) + byte_size(call["format"]) <= config.prompt_budget
            assert json.loads(call["messages"][-1]["content"])["tasks"][-1]["id"] == 5


def test_each_product_enforces_its_own_attributes():
    message = "fragrance-free shampoo under $15 and Acme moisturizer under $25"
    proposal = IntentPlan.model_validate(
        plan(
            "search",
            message,
            requests=[
                {
                    "evidence": "fragrance-free shampoo under $15",
                    "changes": [change("attribute.fragrance_free", True, "fragrance-free")],
                },
                {
                    "evidence": "Acme moisturizer under $25",
                    "changes": [change("brand", "Acme", "Acme")],
                },
            ],
        )
    )
    search = Search()
    state, result = handle_turn({}, proposal, message, search.search)
    assert result["action"] == "multi"
    assert search.calls[0].filters.attributes == {"fragrance_free": True}
    assert search.calls[0].filters.brand is None
    assert search.calls[1].filters.brand == "Acme" and search.calls[1].filters.attributes == {}


def test_failed_second_search_does_not_commit_first_product(tmp_path):
    from support.commerce import send

    from app.catalog import CatalogError

    message = "shampoo and moisturizer"
    _, app, _ = harness(tmp_path, {message: plan("search", message)})
    with TestClient(app) as client:
        search = Search()
        original = search.search

        def fail_second(request):
            if search.calls:
                raise CatalogError("Injected second search failure")
            return original(request)

        search.search = fail_second
        app.state.product_search = search
        session = new(client)
        assert send(client, session, message).status_code == 503
        assert (
            client.get(f"/conversations/{session}/preferences").json()["preferences"]["tasks"] == []
        )
        assert client.get(f"/conversations/{session}/messages").json()["messages"] == []


@pytest.mark.parametrize(
    "message,expected_tasks",
    [("Now I also need a shirt", 2), ("I do not need a shirt", 1)],
)
def test_new_task_goal_recovery_is_separate_from_recommendation_intent(message, expected_tasks):
    state = ShoppingState(
        tasks=[
            ShoppingTask(
                id=1,
                query="moisturizer",
                need="I have dry skin",
                filters=ProductFilters(domain="beauty", family="skin_care", max_price="19.99"),
            )
        ],
        active_task_id=1,
    )
    search = Search()
    proposal = IntentPlan(intent="new_task", evidence=message, recommendation_requested=False)
    updated, result = handle_turn(state.model_dump(), proposal, message, search.search)
    assert result["action"] == "clarify" and not search.calls
    assert len(updated.tasks) == expected_tasks
    pending = {"pending_question", "pending_kind"}
    assert updated.tasks[0].model_dump(exclude=pending) == state.tasks[0].model_dump(
        exclude=pending
    )
    if expected_tasks == 2:
        assert updated.active().query == "shirt"
        assert updated.active().filters.family == "apparel"
        assert updated.active().filters.max_price is None
        assert updated.active().need == ""


def test_multi_clauses_accept_omitted_request_verb_but_keep_complete_requirements():
    message = "Recommend shampoo under $15 and moisturizer under $25"
    proposal = IntentPlan.model_validate(
        plan(
            "search",
            message,
            recommendation_requested=True,
            requests=[
                {"evidence": "shampoo under $15", "changes": []},
                {"evidence": "moisturizer under $25", "changes": []},
            ],
        )
    )
    state, result = handle_turn({}, proposal, message, Search().search)
    assert result["action"] == "multi" and not any(t.need for t in state.tasks)
    assert [t.filters.max_price for t in state.tasks] == [Decimal("14.99"), Decimal("24.99")]
    message = "Back to shampoo"
    state, _ = handle_turn(
        state.model_dump(),
        IntentPlan(intent="switch_task", evidence=message, task_id=1),
        message,
        Search().search,
    )
    message = "Under $10 instead"
    state, _ = handle_turn(
        state.model_dump(), IntentPlan(intent="refine", evidence=message), message, Search().search
    )
    assert state.active_task_id == 1
    assert [t.filters.max_price for t in state.tasks] == [Decimal("9.99"), Decimal("24.99")]


def test_return_to_short_product_name_preserves_specific_goal_and_budget():
    saved = ShoppingState(
        tasks=[
            ShoppingTask(id=1, query="red lipstick", filters=ProductFilters(max_price="18")),
            ShoppingTask(id=2, query="shampoo", filters=ProductFilters(max_price="10")),
        ],
        active_task_id=2,
    )
    message = "Back to lipstick"
    proposal = IntentPlan.model_validate(
        plan("switch_task", message, change("query", "lipstick", "lipstick"), task_id=1)
    )
    state, result = handle_turn(saved.model_dump(), proposal, message, Search().search)
    assert state.active_task_id == 1 and len(state.tasks) == 2
    assert state.active().query == "red lipstick" and state.active().filters.max_price == Decimal(
        "18"
    )


def test_compound_bag_name_does_not_hide_a_second_product_clause():
    message = "crossbody handbag under $30 and shampoo under $12"
    state, result = handle_turn(
        {}, IntentPlan(intent="search", evidence=message), message, Search().search
    )
    assert len(state.tasks) == 2 and result["action"] == "multi"
    assert [t.filters.max_price for t in state.tasks] == [Decimal("29.99"), Decimal("11.99")]
