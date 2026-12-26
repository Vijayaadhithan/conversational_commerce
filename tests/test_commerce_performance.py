"""Fast routing preserves validated results, while timing measures only current work."""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from support.commerce import Search, frames, harness, new, plan, seeded

from app.chat_service import ChatService
from app.commerce_literal_search import literal_search_plan
from app.commerce_models import ShoppingState
from app.commerce_performance import StageTimer, accumulate_search_stages, response_route


def test_stage_timer_accumulates_failed_and_retried_work():
    clock = iter([0, 1, 3, 4, 7])
    timer = StageTimer(clock=lambda: next(clock))
    with pytest.raises(ValueError), timer.measure("intent_seconds"):
        raise ValueError("invalid proposal")
    with timer.measure("intent_seconds"):
        pass
    assert timer.snapshot() == {"intent_seconds": 5}


@pytest.mark.parametrize(
    "message,action,fast",
    [
        ("hello", "smalltalk", True),
        ("Compare the first two", "compare", True),
        ("details about the second", "details", True),
        ("Make it $10", "recommend", True),
        ("More options", "recommend", True),
        ("Why is the second better for me?", "answer", False),
        ("Make it $10 and explain the tradeoffs", "recommend", False),
        ("moisturizer for sensitive skin", "recommend", False),
    ],
)
def test_only_complete_deterministic_commands_take_fast_path(message, action, fast):
    settings = SimpleNamespace(commerce_natural=True, commerce_fast_path=True)
    value = {"action": action}
    assert (response_route(settings, message, value)["mode"] == "fast") is fast
    settings.commerce_fast_path = False
    assert response_route(settings, message, value)["mode"] == "reviewed"
    settings.commerce_natural = False
    assert response_route(settings, message, value)["mode"] == "legacy"


def test_search_stage_aggregation_is_bounded_and_rejects_non_finite_values():
    total = {}
    accumulate_search_stages(
        total, {"timings": {"embedding_seconds": 2, "arbitrary": 100, "total_seconds": 4}}
    )
    accumulate_search_stages(
        total,
        {
            "timings": {
                "embedding_seconds": 3,
                "branches_seconds": float("nan"),
                "hydration_seconds": -1,
            }
        },
    )
    assert total == {"embedding_seconds": 5}


@pytest.mark.parametrize("action", ["recommend", "multi", "clarify"])
def test_validated_results_and_required_questions_do_not_need_a_rewrite(action):
    settings = SimpleNamespace(commerce_natural=True, commerce_fast_path=True)
    value = {"action": action, "reply": "Validated backend reply"}
    assert response_route(settings, "moisturizer for dry skin", value)["mode"] == "fast"
    if action != "clarify":
        assert response_route(settings, "Explain the tradeoffs", value)["mode"] == "reviewed"
    for field in ("validation_recovered", "policy_redirect"):
        assert response_route(settings, "moisturizer", {**value, field: True})["mode"] == "reviewed"


def test_reported_multi_request_skips_models_preserves_filters_and_replays(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMERCE_NATURAL_REPLIES", "1")
    message = "Shampoo under $15 and moisturizer under $25"
    _, app, calls = harness(tmp_path, {})
    with TestClient(app) as client:
        app.state.product_search = search = Search()
        cid = new(client)
        headers = {"Accept": "text/event-stream", "Idempotency-Key": "multi-budget-fast"}
        url = f"/conversations/{cid}/messages"
        events = frames(client.post(url, json={"message": message}, headers=headers).text)
        assert events[-1][0] == "done", events
        response = events[-1][1]
        result = response["commerce"]
        assert result["action"] == "multi" and len(result["groups"]) == 2
        assert [str(request.filters.max_price) for request in search.calls] == ["14.99", "24.99"]
        assert result["response_route"] == {"mode": "fast", "reason": "validated_product_results"}
        assert result["answer_generation"]["status"] == "skipped" and not calls
        assert "generation_seconds" not in result["timings"]["stages_seconds"]
        replay = frames(client.post(url, json={"message": message}, headers=headers).text)
        assert replay[-1][1] == response and len(search.calls) == 2


def test_free_form_recommendation_only_uses_the_intent_model(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMERCE_NATURAL_REPLIES", "1")
    message = "I would like a moisturizer for dry skin"
    _, app, calls = harness(
        tmp_path, {message: plan("search", message, recommendation_requested=True)}
    )
    with TestClient(app) as client:
        app.state.product_search = Search()
        cid = new(client)
        response = client.post(f"/conversations/{cid}/messages", json={"message": message})
        assert response.status_code == 200, response.text
        value = response.json()["commerce"]
        assert value["action"] == "recommend" and value["answer_generation"]["status"] == "skipped"
        assert len(calls) == 1


def test_fast_details_skip_inference_and_do_not_count_old_search_timings(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMERCE_NATURAL_REPLIES", "1")
    _, app, calls = harness(tmp_path, {})
    state, _ = seeded()
    state.active().last_search["timings"] = {"embedding_seconds": 99}
    with TestClient(app) as client:
        cid = new(client)
        app.state.store.commit_commerce_turn(
            cid, "moisturizer", state, {"reply": "Saved options"}, 0
        )
        url = f"/conversations/{cid}/messages"
        headers = {"Idempotency-Key": "fast-details", "Accept": "text/event-stream"}
        events = frames(
            client.post(url, json={"message": "details about the second"}, headers=headers).text
        )
        assert events[-1][0] == "done", events
        result = events[-1][1]
        value = result["commerce"]
        assert value["response_route"]["mode"] == "fast" and calls == []
        assert value["products"][0]["display_position"] == 2
        assert value["search"]["timings"]["embedding_seconds"] == 99
        assert value["timings"]["search_calls"] == 0
        assert value["timings"]["search_stages_seconds"] == {}
        assert "generation_seconds" not in value["timings"]["stages_seconds"]
        assert "commit_seconds" not in value["timings"]["stages_seconds"]
        assert (
            value["timings"]["before_commit_seconds"] >= value["timings"]["products_ready_seconds"]
        )
        assert "".join(data["text"] for name, data in events if name == "delta") == result["reply"]
        replay = client.post(url, json={"message": "details about the second"}, headers=headers)
        assert frames(replay.text)[-1][1] == result
        assert client.get(url).json()["messages"][-1]["commerce"] == value
        assert app.state.metrics.counts["turn_route_fast_total"] == 1


def test_fast_budget_refinement_still_searches_with_exact_saved_constraints(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMERCE_NATURAL_REPLIES", "1")
    _, app, calls = harness(tmp_path, {})
    state, _ = seeded()
    state.active().filters.brand = "Acme"

    class TimedSearch(Search):
        def search(self, request):
            result = super().search(request)
            result["timings"] = {"embedding_seconds": 0.01, "reranking_seconds": 0.02}
            return result

    with TestClient(app) as client:
        app.state.product_search = search = TimedSearch()
        cid = new(client)
        app.state.store.commit_commerce_turn(
            cid, "moisturizer", state, {"reply": "Saved options"}, 0
        )
        response = client.post(f"/conversations/{cid}/messages", json={"message": "Make it $10"})
        assert response.status_code == 200, response.text
        value = response.json()["commerce"]
        assert value["response_route"]["mode"] == "fast" and calls == []
        assert search.calls[-1].filters.max_price == 10 and search.calls[-1].filters.brand == "Acme"
        assert value["timings"]["search_calls"] == 1
        assert value["timings"]["search_stages_seconds"]["reranking_seconds"] == 0.02


def test_budget_shortcut_requires_one_named_task_and_a_complete_price_request():
    from app.commerce_intent import budget_refinement_plan
    from app.commerce_models import ShoppingState, ShoppingTask

    state = ShoppingState()
    assert budget_refinement_plan(state, "Under $30 instead") is None

    state.tasks = [ShoppingTask(id=1, query="shirt")]
    state.active_task_id = 1
    assert budget_refinement_plan(state, "Under $30 instead").intent == "refine"
    for message in ("Under $30 and cotton", "Same shoes, under $50", "Not under $30", "Under $30?"):
        assert budget_refinement_plan(state, message) is None
    state.tasks.append(ShoppingTask(id=2, query="shampoo"))
    assert budget_refinement_plan(state, "Under $30 instead") is None


def test_polite_care_request_preserves_concern_and_ceiling_without_planner(tmp_path):
    _, app, calls = harness(tmp_path, {})
    with TestClient(app) as client:
        app.state.product_search = search = Search()
        session = client.post(
            "/conversations", json={"mode": "commerce", "storefront_id": "beauty"}
        ).json()["id"]
        response = client.post(
            f"/conversations/{session}/messages",
            json={"message": "Could you find a shampoo for frizzy hair under $25?"},
        )
        assert response.status_code == 200
        assert response.json()["commerce"]["action"] == "recommend"
        assert str(search.calls[0].filters.max_price) == "24.99"
        assert "frizzy hair" in search.calls[0].concerns
        assert not calls
    state = ShoppingState(storefront_id="beauty")
    assert literal_search_plan(state, "Could you find a moisturizer for dry skin under $18?")
    for text in (
        "find a shampoo for dry hair without fragrance",
        "find shampoo for oily skin",
        "find conditioner for dry hair and a shirt",
    ):
        assert literal_search_plan(state, text) is None


def test_literal_catalog_search_preserves_requested_count_and_price(tmp_path):
    _, app, calls = harness(tmp_path, {})
    with TestClient(app) as client:
        app.state.product_search = search = Search()
        created = client.post(
            "/conversations", json={"mode": "commerce", "storefront_id": "beauty"}
        )
        assert created.status_code == 201, created.text
        session = created.json()["id"]
        response = client.post(
            f"/conversations/{session}/messages",
            json={"message": "Show me 12 moisturizers under $30"},
        )
        assert response.status_code == 200, response.text
        assert len(response.json()["commerce"]["products"]) == 12
        assert str(search.calls[0].filters.max_price) == "29.99"
        assert not calls


@pytest.mark.parametrize(
    "message",
    [
        "Show me jackets under $50 except leather",
        "Show me jackets under £50",
        "Show me running jackets",
        "Show me black jackets in red",
        "Show me jackets for walking in the rain",
        "Show me jackets and explain the fit",
    ],
)
def test_literal_catalog_search_leaves_unhandled_requirements_to_the_planner(message):
    assert literal_search_plan(ShoppingState(storefront_id="clothing"), message) is None


def test_intent_budget_preserves_saved_search_and_skips_generation(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMERCE_PLANNER_BUDGET_SECONDS", "0.04")
    monkeypatch.setenv("COMMERCE_NATURAL_REPLIES", "1")
    entered = []

    async def slow_planner(*args, **kwargs):
        entered.append("planner")
        await asyncio.sleep(30)

    monkeypatch.setattr(ChatService, "shopping_plan", slow_planner)
    _, app, calls = harness(tmp_path, {})
    saved, _ = seeded()
    with TestClient(app) as client:
        cid = new(client)
        app.state.store.commit_commerce_turn(
            cid, "moisturizer", saved, {"reply": "Saved options"}, 0
        )
        url = f"/conversations/{cid}/messages"
        headers = {"Idempotency-Key": "deadline-test", "Accept": "text/event-stream"}
        response = client.post(url, json={"message": "Can it be a better fit?"}, headers=headers)
        assert response.status_code == 200
        result = frames(response.text)[-1][1]["commerce"]
        assert result["planner_outcome"] == "deadline"
        assert "trouble processing" in result["reply"]
        assert "send it again" in result["reply"]
        assert "What would you like" not in result["reply"]
        assert result["answer_generation"] == {"status": "skipped", "reason": "deadline"}
        assert result["preferences"]["tasks"][0]["query"] == saved.active().query
        assert (
            result["preferences"]["tasks"][0]["filters"]["max_price"]
            == (saved.active().filters.model_dump(mode="json")["max_price"])
        )
        assert entered == ["planner"] and not calls


def test_question_about_displayed_options_uses_existing_batch(tmp_path):
    _, app, calls = harness(tmp_path, {})
    state, _ = seeded()
    state.storefront_id = "beauty"
    with TestClient(app) as client:
        created = client.post(
            "/conversations", json={"mode": "commerce", "storefront_id": "beauty"}
        )
        cid = created.json()["id"]
        app.state.store.commit_commerce_turn(
            cid, "moisturizer", state, {"reply": "Saved options"}, 0
        )
        result = client.post(
            f"/conversations/{cid}/messages",
            json={"message": "I have dry skin. Which of these looks best for daily use?"},
        )
        assert result.status_code == 200, result.text
        commerce = result.json()["commerce"]
        assert commerce["action"] == "answer"
        assert commerce["timings"]["search_calls"] == 0
        assert commerce["products"] and not calls


def test_contextual_recommendations_are_reviewed_but_budget_commands_stay_fast():
    settings = SimpleNamespace(
        commerce_natural=True, commerce_fast_path=True, commerce_listing_highlights=False
    )
    value = {
        "action": "recommend",
        "reply": "Validated options",
        "products": [{"product_id": "one"}],
        "preferences": {"storefront_id": "clothing"},
        "intent": {"intent": "refine", "interpretation": {"query": "soft office clothing"}},
    }
    assert response_route(settings, "something softer instead", value) == {
        "mode": "reviewed",
        "reason": "contextual_recommendation",
    }
    settings.commerce_listing_highlights = True
    assert response_route(settings, "something softer instead", value)["mode"] == "highlight"
    assert response_route(settings, "Which one would you pick?", value)["mode"] == "reviewed"
    assert response_route(settings, "Compare these for comfort", value)["mode"] == "reviewed"
    assert (
        response_route(settings, "something softer instead", {**value, "snapshot_changed": True})[
            "mode"
        ]
        == "reviewed"
    )
    budget = {**value, "intent": {"changes": [{"field": "max_price", "value": "19.99"}]}}
    assert response_route(settings, "under $20 instead", budget)["mode"] == "fast"
    assert response_route(settings, "more options", value)["mode"] == "fast"
    assert (
        response_route(settings, "something softer instead", {**value, "products": []})["mode"]
        == "fast"
    )


def test_separately_stated_budgets_stay_with_each_product():
    from app.commerce_literal_search import separate_budget_plan
    from app.commerce_requests import multi_requests
    from app.commerce_text import budget_overrides

    state = ShoppingState(storefront_id="fashion")
    message = "Find a necklace under $50 and a crossbody bag under $75"
    plan = separate_budget_plan(state, message)
    assert plan is not None and not plan.changes
    scopes = multi_requests(plan, message)
    assert [budget_overrides(scope.evidence)["max_price"] for scope in scopes] == ["49.99", "74.99"]
    assert [scope.changes[0].value for scope in scopes] == ["necklace", "crossbody bag"]
    assert separate_budget_plan(state, "Find a necklace and a bag under $100 total") is None
    assert separate_budget_plan(state, "Find a necklace under $50 and a shirt under $75") is None
