"""State transitions, evidence boundaries, replay, and failure atomicity without model weights."""

import json
import sqlite3
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from support.commerce import Search, change, commerce, harness, new, plan, send

from app.commerce import handle_turn
from app.commerce_models import IntentPlan, ShoppingState, ShoppingTask
from app.main import Store, create_app
from app.product_search import ProductFilters


@pytest.mark.parametrize("more_message", ["More options", "Any more choices?"])
def test_clarify_then_recommend_refine_compare_more_and_restart(tmp_path, more_message):
    plans = {
        "I have dry skin": plan(
            "clarify", "I have dry skin", change("need", "dry skin", "dry skin")
        ),
        "A moisturizer under $30": plan(
            "search",
            "A moisturizer under $30",
            change("query", "moisturizer", "moisturizer"),
            change("max_price", "30", "under $30"),
        ),
        "Under $20 instead": plan(
            "refine", "Under $20 instead", change("max_price", "20", "Under $20")
        ),
        "Use Acme": plan("refine", "Use Acme", change("brand", "Acme", "Acme")),
        "Any brand is fine": plan(
            "refine", "Any brand is fine", change("brand", None, "Any brand is fine")
        ),
    }
    config, app, calls = harness(tmp_path, plans)
    search = Search()
    with TestClient(app) as client:
        app.state.product_search = search
        session, other = new(client), new(client)
        assert commerce(client, session, "I have dry skin")["action"] == "clarify"
        assert not search.calls
        result = commerce(client, session, "A moisturizer under $30")
        assert result["products"] and result["products"][0]["why_recommended"]
        assert search.calls[-1].query == "moisturizer dry skin"
        assert search.calls[-1].filters.max_price == Decimal("29.99")
        result = commerce(client, session, "Under $20 instead")
        assert search.calls[-1].query == "moisturizer dry skin"
        assert search.calls[-1].filters.max_price == Decimal("19.99")
        assert (
            result["preferences"]["tasks"][0]["sources"]["max_price"]["source"]
            == "user_numeric_comparator"
        )
        before = len(calls), len(search.calls)
        compared = commerce(client, session, "Compare the first two")
        assert compared["action"] == "compare" and "$1.00 USD" in compared["reply"]
        details = commerce(client, session, "Details about the second")
        assert details["products"][0]["product_id"] == result["products"][1]["product_id"]
        assert details["reply"].startswith("2.")
        assert before == (len(calls), len(search.calls))
        seen = {row["product_id"] for row in result["products"]}
        more = commerce(client, session, more_message)
        assert seen.isdisjoint(row["product_id"] for row in more["products"])
        assert set(search.calls[-1].filters.exclude_product_ids) == seen
        assert search.calls[-1].filters.max_price == Decimal("19.99")
        commerce(client, session, "Use Acme")
        assert search.calls[-1].filters.brand == "Acme"
        commerce(client, session, "Any brand is fine")
        assert search.calls[-1].filters.brand is None
        assert (
            client.get(f"/conversations/{other}/preferences").json()["preferences"]["tasks"] == []
        )
        assert len(client.get(f"/conversations/{session}/messages").json()["messages"]) == 16
    with TestClient(create_app(config)) as client:
        state = client.get(f"/conversations/{session}/preferences").json()
        assert state["preferences"]["tasks"][0]["need"] == "dry skin"
        assert state["preferences"]["tasks"][0]["filters"]["max_price"] == "19.99"
        assert state["state_version"] == 8
        replay = client.get(f"/conversations/{session}/messages").json()["messages"]
        assert replay[3]["commerce"]["products"][0]["product_id"] == "amazon:B000000001"
        assert client.delete(f"/conversations/{session}").status_code == 204
        with app.state.store.connect() as db:
            assert db.execute("SELECT count(*) FROM commerce_turns").fetchone()[0] == 0


def test_empty_results_keep_filters_and_previous_reference_snapshot(tmp_path):
    message = "moisturizer"
    stricter = "Make it fragrance-free"
    plans = {
        message: plan("search", message, change("query", message, message)),
        stricter: plan(
            "refine", stricter, change("attribute.fragrance_free", True, "fragrance-free")
        ),
    }
    _, app, _ = harness(tmp_path, plans)
    with TestClient(app) as client:
        search = app.state.product_search = Search()
        session = new(client)
        original = commerce(client, session, message)
        empty = commerce(client, session, stricter)
        assert empty["products"] == [] and "unchanged" in empty["reply"]
        assert search.calls[-1].filters.attributes["fragrance_free"] is True
        details = commerce(client, session, "Details about the first")
        assert details["products"][0] == original["products"][0]
        assert details["preferences"]["tasks"][0]["filters"]["attributes"]["fragrance_free"] is True


def test_failed_search_rolls_back_state_and_messages(tmp_path):
    message = "moisturizer under $20"
    _, app, _ = harness(
        tmp_path, {message: plan("search", message, change("query", "moisturizer", "moisturizer"))}
    )
    with TestClient(app) as client:
        search = app.state.product_search = Search()
        search.fail = True
        session = new(client)
        assert send(client, session, message).status_code == 503
        assert (
            client.get(f"/conversations/{session}/preferences").json()["preferences"]["tasks"] == []
        )
        assert client.get(f"/conversations/{session}/messages").json()["messages"] == []
        search.fail = False
        assert commerce(client, session, message)["products"]


def test_separate_tasks_restore_requirements_and_allow_optional_recipient(tmp_path):
    plans = {
        "moisturizer under $20": plan(
            "search", "moisturizer under $20", change("query", "moisturizer", "moisturizer")
        ),
        "Now a shirt": plan("new_task", "Now a shirt", change("query", "shirt", "shirt")),
        "For men": plan(
            "refine",
            "For men",
            change("recipient", "men", "men"),
            change("attribute.department", "mens", "men"),
        ),
        "Back to moisturizer": plan("switch_task", "Back to moisturizer", task_id=1),
    }
    _, app, _ = harness(tmp_path, plans)
    with TestClient(app) as client:
        search = app.state.product_search = Search()
        session = new(client)
        commerce(client, session, "moisturizer under $20")
        response = commerce(client, session, "Now a shirt")
        assert response["action"] == "recommend" and "Who are these for" not in response["reply"]
        assert response["preferences"]["tasks"][1]["filters"]["max_price"] is None
        commerce(client, session, "For men")
        assert search.calls[-1].filters.attributes == {"department": "mens"}
        assert search.calls[-1].filters.domain == "fashion"
        restored = commerce(client, session, "Back to moisturizer")
        assert restored["preferences"]["active_task_id"] == 1
        assert search.calls[-1].filters.attributes == {}
        assert search.calls[-1].filters.max_price == Decimal("19.99")


def test_cheaper_other_brand_reset_and_budget_conflict(tmp_path):
    message = "moisturizer between $5 and $20"
    _, app, _ = harness(
        tmp_path,
        {
            message: plan("search", message, change("query", "moisturizer", "moisturizer")),
            "Under $3 instead": plan(
                "refine", "Under $3 instead", change("max_price", "3", "Under $3")
            ),
        },
    )
    with TestClient(app) as client:
        search = app.state.product_search = Search()
        session = new(client)
        commerce(client, session, message)
        cheaper = commerce(client, session, "Cheaper")
        assert cheaper["action"] == "clarify" and "conflict" in cheaper["reply"]
        conflict = commerce(client, session, "Under $3 instead")
        assert conflict["action"] == "clarify"
        assert conflict["preferences"]["tasks"][0]["filters"]["max_price"] == "20"
        commerce(client, session, "Another brand")
        assert set(search.calls[-1].filters.exclude_brands) == {"Acme", "Other"}
        assert commerce(client, session, "Start over")["preferences"]["tasks"] == []
        assert len(client.get(f"/conversations/{session}/messages").json()["messages"]) == 10


def test_migration_stale_write_and_long_term_state(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE conversations(id TEXT PRIMARY KEY,title TEXT NOT NULL,created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,summary TEXT NOT NULL DEFAULT '',summarized_through INTEGER NOT NULL DEFAULT 0)""")
    store = Store(path)
    session = store.create("Existing", "commerce")["id"]
    task = ShoppingTask(
        id=1, query="moisturizer", need="dry skin", filters=ProductFilters(max_price="20")
    )
    state = ShoppingState(tasks=[task], active_task_id=1)
    metadata = {"reply": "saved", "products": []}
    for version in range(30):
        store.commit_commerce_turn(session, "hello", state, metadata, version)
    assert store.get(session)["shopping_state"]["tasks"][0]["need"] == "dry skin"
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        store.commit_commerce_turn(session, "stale", state, metadata, 29)
    assert error.value.status_code == 409
    assert len(store.messages(session)) == 60
    assert Store(path).get(session)["state_version"] == 30


def test_full_history_does_not_drop_exclusion_ids():
    task = ShoppingTask(
        id=1, query="moisturizer", seen_ids=[f"amazon:B{i:09d}" for i in range(100)]
    )
    state = ShoppingState(tasks=[task], active_task_id=1)
    search = Search()
    state, response = handle_turn(
        state.model_dump(), IntentPlan(intent="more", evidence="more"), "more", search.search
    )
    assert response["action"] == "clarify" and not search.calls
    assert len(state.active().seen_ids) == 100


def test_initial_unknown_goal_does_not_erase_a_stated_concern():
    message = "I have dry skin"
    proposal = IntentPlan.model_validate(
        plan(
            "new_task",
            message,
            change("need", "dry skin", "dry skin"),
            change("query", None, message),
        )
    )
    search = Search()
    state, result = handle_turn({}, proposal, message, search.search)
    assert result["action"] == "clarify" and state.active().need == "dry skin"
    assert not state.active().query and not search.calls


def test_explicit_goal_completes_pending_task_despite_wrong_action_label():
    state = ShoppingState(tasks=[ShoppingTask(id=1, need="dry skin")], active_task_id=1)
    message = "Show me a moisturizer under $30"
    proposal = IntentPlan.model_validate(
        plan("switch_task", message, change("query", "moisturizer", "moisturizer"))
    )
    search = Search()
    state, result = handle_turn(state.model_dump(), proposal, message, search.search)
    assert result["action"] == "recommend" and state.active().need == "dry skin"
    assert len(state.tasks) == 1 and search.calls[-1].filters.max_price == Decimal("29.99")


def test_explicit_new_family_starts_fresh_even_if_model_labels_it_refinement():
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
    message = "Now a shirt"
    proposal = IntentPlan.model_validate(plan("refine", message, change("query", "shirt", "shirt")))
    search = Search()
    state, result = handle_turn(state.model_dump(), proposal, message, search.search)
    assert result["action"] == "recommend" and len(search.calls) == 1
    assert state.active().filters.family == "apparel" and state.active().filters.max_price is None
    assert state.tasks[0].filters.max_price == Decimal("20")


def test_reported_multi_concern_followup_accumulates_and_replays(tmp_path):
    first = "i need a prduct that lightens my face"
    second = "that lighten my face, reduce pimble, and so on"
    plans = {
        first: plan("clarify", first, change("need", "lightens my face", "lightens my face")),
        second: plan(
            "clarify",
            second,
            change("need", "lighten my face", "lighten my face"),
            change("need", "reduce pimble", "reduce pimble"),
            question_kind="multiple",
        ),
    }
    config, app, _ = harness(tmp_path, plans)
    with TestClient(app) as client:
        search = app.state.product_search = Search()
        session = new(client)
        first_result = commerce(client, session, first)
        assert first_result["preferences"]["pending_kind"] == "skin_profile"
        result = commerce(client, session, second)
        assert result["action"] == "clarify" and "skin type" in result["reply"]
        assert "Which product" not in result["reply"]
        assert result["preferences"]["tasks"][0]["query"] == ""
        needs = result["preferences"]["tasks"][0]["needs"]
        assert [item["value"] for item in needs] == [
            "lightens my face",
            "lighten my face",
            "reduce pimble",
        ]
        assert needs[-1]["evidence"] == "reduce pimble"
        repeated = commerce(client, session, second)
        assert repeated["preferences"]["tasks"][0]["needs"] == needs
        assert not search.calls
    with TestClient(create_app(config)) as restarted:
        saved = restarted.get(f"/conversations/{session}/preferences").json()
        assert saved["preferences"]["tasks"][0]["needs"] == needs
        assert len(restarted.get(f"/conversations/{session}/messages").json()["messages"]) == 6


@pytest.mark.parametrize(
    "answer", ["oily skin under $20", "show options", "not sure, suggest something"]
)
def test_skin_concern_discovery_does_not_require_named_product_type(tmp_path, answer):
    first = "lighten my face and reduce pimble"
    plans = {
        first: plan(
            "clarify",
            first,
            change("need", "lighten my face", "lighten my face"),
            change("need", "reduce pimble", "reduce pimble"),
        ),
        answer: plan("refine", answer, recommendation_requested=True),
    }
    _, app, _ = harness(tmp_path, plans)
    with TestClient(app) as client:
        search = app.state.product_search = Search()
        session = new(client)
        commerce(client, session, first)
        result = commerce(client, session, answer)
        assert result["action"] == "recommend" and result["products"]
        request = search.calls[-1]
        assert request.filters.family == "skin_care" and request.filters.domain == "beauty"
        assert "reduce pimble" in request.query and "lighten my face" in request.query
        assert request.filters.attributes == {}
        task = result["preferences"]["tasks"][0]
        assert task["query"] == "skin care"
        assert task["sources"]["query"]["specific_product_type_selected"] is False
        if "20" in answer:
            assert request.filters.max_price == Decimal("19.99")
            assert any(item["value"] == "oily skin" for item in task["needs"])


def test_multiple_different_products_create_separate_groups():
    message = "I need shampoo and a moisturizer"
    proposal = IntentPlan.model_validate(plan("clarify", message, question_kind="multiple"))
    state, result = handle_turn({}, proposal, message, Search().search)
    assert result["action"] == "multi" and state.pending_kind == "task_selection"
    assert [task.query for task in state.tasks] == ["shampoo", "moisturizer"]
    assert [group["task_id"] for group in result["groups"]] == [1, 2]


def test_generic_corrected_product_word_does_not_become_a_concrete_goal():
    message = "i need a prduct that lightens my face"
    proposal = IntentPlan.model_validate(
        plan(
            "clarify",
            message,
            change("query", "product", "prduct"),
            change("need", "lightens my face", "lightens my face"),
        )
    )
    search = Search()
    state, result = handle_turn({}, proposal, message, search.search)
    assert result["action"] == "clarify" and state.pending_kind == "skin_profile"
    assert (
        not state.active().query and state.active().need == "lightens my face" and not search.calls
    )


def test_concern_mislabelled_as_query_is_saved_as_a_concern():
    message = "that lighten my face, reduce pimble, and so on"
    proposal = IntentPlan.model_validate(
        plan(
            "refine",
            message,
            change("need", "reduce pimble", "reduce pimble"),
            change("query", "lighten my face", "that lighten my face"),
        )
    )
    search = Search()
    state, result = handle_turn({}, proposal, message, search.search)
    assert result["action"] == "clarify" and state.pending_kind == "skin_profile"
    assert {item.value for item in state.active().needs} == {"lighten my face", "reduce pimble"}
    assert not state.active().query and not search.calls


@pytest.mark.parametrize("inferred", ["skin care", "serum", "face cream"])
def test_inferred_product_type_is_not_invented_from_a_literal_skin_concern(inferred):
    message = "lighten my face"
    proposal = IntentPlan.model_validate(
        plan("search", message, change("query", inferred, message))
    )
    search = Search()
    state, result = handle_turn({}, proposal, message, search.search)
    assert state.active().need == message and state.active().query == ""
    assert result["action"] == "clarify" and not search.calls


def test_focused_planner_uses_storefront_examples_then_full_repair(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMERCE_FOCUSED_PLANNER_EXAMPLES", "1")
    message = "How do I decide what suits me?"
    _, app, calls = harness(
        tmp_path,
        {message: ["malformed", plan("clarify", message, recommendation_requested=False)]},
    )
    with TestClient(app) as client:
        app.state.product_search = Search()
        created = client.post(
            "/conversations", json={"mode": "commerce", "storefront_id": "beauty"}
        )
        result = commerce(client, created.json()["id"], message)
    assert result["action"] == "clarify"
    assert result["intent_attempts"] == 2
    assert calls[0]["messages"][0] == calls[1]["messages"][0]
    focused = [
        json.loads(item["content"]) for item in calls[0]["messages"] if item["role"] == "user"
    ]
    repair = [
        json.loads(item["content"]) for item in calls[1]["messages"] if item["role"] == "user"
    ]
    assert focused[-1]["latest_message"] == message and focused[-1]["families"]
    assert any(item["storefront_id"] == "beauty" for item in focused[:-1])
    assert not any(item["storefront_id"] == "footwear" for item in focused)
    assert any(item["storefront_id"] == "footwear" for item in repair)
    assert all("families" not in item for item in focused[:-1])


def test_legacy_generic_question_does_not_lose_a_new_issue_when_model_omits_changes():
    state = ShoppingState(
        tasks=[ShoppingTask(id=1, need="lightens my face")],
        active_task_id=1,
        pending_kind="product_type",
        pending_question="What type of product are you looking for?",
    )
    message = "that lighten my face, reduce pimble, and so on"
    proposal = IntentPlan(intent="clarify", evidence=message, question_kind="multiple")
    state, result = handle_turn(state.model_dump(), proposal, message, Search().search)
    assert result["action"] == "clarify" and state.pending_kind == "skin_profile"
    assert "lightens my face" in state.active().need and "reduce pimble" in state.active().need
    assert (
        state.active().needs[-1].value == message and state.active().needs[-1].evidence == message
    )
