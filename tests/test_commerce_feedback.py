"""Stateful product reactions, reference resolution and combined follow-ups."""

import asyncio
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import State
from test_commerce import Search, commerce, harness, new, plan

from app.chat_service import ChatService
from app.commerce import handle_turn
from app.commerce_errors import IntentError
from app.commerce_feedback import rejected_ids
from app.commerce_models import IntentPlan, ShoppingState, ShoppingTask
from app.commerce_replies import single_product_evaluation
from app.config import Settings
from app.main import create_app
from app.search_models import ProductFilters


def seeded():
    search = Search()
    state, _ = handle_turn(
        {}, IntentPlan(intent="search", evidence="moisturizer"), "moisturizer", search.search
    )
    return state, search


def turn(state, search, message, intent, **kwargs):
    return handle_turn(
        state.model_dump(),
        IntentPlan(intent=intent, evidence=message, **kwargs),
        message,
        search.search,
    )


def test_answer_uses_inspected_reference_without_search_or_new_preferences():
    state, search = seeded()
    state, _ = turn(state, search, "details about the second", "details")
    filters = state.active().filters.model_dump()
    state, result = turn(
        state, search, "Does it help with dry skin?", "answer", recommendation_requested=False
    )
    assert result["action"] == "answer" and result["products"][0]["display_position"] == 2
    assert len(search.calls) == 1 and state.active().need == ""
    assert state.active().filters.model_dump() == filters


JACKET_TITLE = (
    "Keevoom Men's Waterproof Ski Jacket Winter Warm Snow Coat Windproof Mountain Raincoat "
    "Snowboarding Hooded Jackets for Mens"
)


@pytest.mark.parametrize(
    "message",
    [
        "how it is better  (referring to amazon:B000000001 in task 1)",
        f"About {JACKET_TITLE}: how it is better",
        f"How is {JACKET_TITLE.replace(chr(39), '’')} better?",
    ],
)
def test_comparative_question_about_one_displayed_product_uses_its_listing(message):
    state, search = seeded()
    task = state.active()
    task.shown[0]["title"] = JACKET_TITLE
    task.shown[0]["why_recommended"] = ["The listing explicitly states waterproof construction."]
    task.filters.max_price = Decimal("50")
    previous_filters = task.filters.model_dump()
    # Recognize the question without a planning model, while supporting a saved
    # compare proposal from the older routing path.
    proposal, usage = asyncio.run(ChatService(State(), Settings()).shopping_plan(state, message))
    assert proposal.intent == "answer" and usage == {}
    for intent in (proposal.intent, "compare"):
        updated, result = turn(state, search, message, intent)
        assert result["action"] == "answer"
        assert [row["product_id"] for row in result["products"]] == ["amazon:B000000001"]
        assert "waterproof construction" in result["reply"]
        assert "depends on what matters" in result["reply"]
        assert updated.active().focused_product_ids == ["amazon:B000000001"]
        assert updated.active().filters.model_dump() == previous_filters
    assert len(search.calls) == 1


def test_exact_title_can_reopen_an_earlier_batch_from_another_task():
    state, search = seeded()
    saved = state.active().shown[0]
    saved["title"] = JACKET_TITLE
    task = state.active()
    task.recently_shown = [task.shown.pop(0)]
    other = state.add_task()
    other.query = "winter clothes"
    state.active_task_id = other.id
    state.displayed_task_ids = [other.id, task.id]
    state, result = turn(state, search, f"About {JACKET_TITLE}: how is it better?", "answer")
    assert result["action"] == "answer"
    assert state.active_task_id == task.id
    assert [row["product_id"] for row in result["products"]] == [saved["product_id"]]
    assert result["snapshot_changed"] is True
    assert len(search.calls) == 1


@pytest.mark.parametrize("title", [JACKET_TITLE, "An unfamiliar mountain jacket"])
def test_ambiguous_and_unknown_titles_do_not_fall_back_to_other_products(title):
    state, search = seeded()
    state.active().shown[0]["title"] = JACKET_TITLE
    state.active().shown[1]["title"] = JACKET_TITLE
    _, result = turn(state, search, f"About {title}: how is it better?", "answer")
    assert result["action"] == "clarify" and not result["products"]
    assert len(search.calls) == 1


def test_explicit_comparison_of_two_options_still_compares_both():
    state, search = seeded()
    _, result = turn(state, search, "Compare option 1 and option 2", "compare")
    assert result["action"] == "compare" and len(result["products"]) == 2


def test_product_evaluation_fallback_quotes_a_complete_feature_over_the_title():
    state, _ = seeded()
    row = state.active().shown[0]
    row["title"] = JACKET_TITLE
    row["concern_evidence"] = [
        {
            "concern": "winter",
            "support": "positive",
            "status": "explicit",
            "evidence": [
                {"field": "/title", "support": "positive", "text": JACKET_TITLE},
                {
                    "field": "/features/5",
                    "support": "positive",
                    "text": "and seal in warmth. Outer shell fabric is described as warm and breathable. The stitching",
                },
            ],
        }
    ]
    reply = single_product_evaluation(row).split("\n\n")[0]
    assert "Outer shell fabric is described as warm and breathable." in reply
    assert "and seal in warmth" not in reply and JACKET_TITLE not in reply


@pytest.mark.parametrize("scent", ["Unscented", "Lavender and bergamot"])
def test_fragrance_question_does_not_infer_ingredients_from_scent(scent):
    state, search = seeded()
    state.active().shown[0]["attributes"]["scent"] = {"value": scent, "field": "/details/Scent"}
    state.active().shown[0]["attributes"].pop("fragrance_free", None)
    _, result = turn(
        state, search, "does the first contain fragrance?", "answer", recommendation_requested=False
    )
    assert result["answer_source"] == "explicit_fragrance_metadata"
    assert scent in result["reply"] and "does not confirm" in result["reply"]
    assert len(search.calls) == 1
    from types import SimpleNamespace

    from app.commerce_performance import response_route

    assert (
        response_route(
            SimpleNamespace(commerce_natural=True, commerce_fast_path=True),
            "does the first contain fragrance?",
            result,
        )["mode"]
        == "fast"
    )


def test_fragrance_question_uses_explicit_metadata_and_leaves_broad_questions_to_review():
    from app.commerce_replies import fragrance_reply

    state, _ = seeded()
    row = state.active().shown[0]
    row["attributes"]["fragrance_free"] = {"value": True, "field": "/features/0"}
    assert "explicitly labels it fragrance-free" in fragrance_reply([row], "is it fragrance-free?")
    assert fragrance_reply([row], "does it contain fragrance or alcohol?") is None
    assert fragrance_reply([row], "what is fragrance?") is None


@pytest.mark.parametrize(
    "message", ["Why that one?", "Details about option 99", "Tell me about the sixth"]
)
def test_ambiguous_or_invalid_reference_never_uses_model_positions(message):
    state, search = seeded()
    state, result = turn(state, search, message, "answer", positions=[1])
    assert result["action"] == "clarify" and not result["products"] and len(search.calls) == 1


def test_similar_but_cheaper_uses_one_inspected_price_and_preserves_filters():
    state, search = seeded()
    state.active().filters.max_price = Decimal("20")
    state, _ = turn(state, search, "details about the third", "details")
    reference = state.active().shown[2]
    state, result = turn(
        state, search, "same style but cheaper", "similar", cheaper_than_reference=True
    )
    request = search.calls[-1]
    assert request.query == reference["title"]
    assert request.filters.max_price == Decimal(reference["price"]["amount"]) - Decimal("0.01")
    assert reference["product_id"] in request.filters.exclude_product_ids
    assert result["products"] and state.active().focused_positions == []
    assert "style" not in request.filters.attributes  # similarity is not a new mandatory claim


def test_more_after_similarity_keeps_the_reference_style_and_discards_it_after_refinement():
    state, search = seeded()
    original = state.active().shown[0]["title"]
    state, _ = turn(state, search, "show me options like the first", "similar")
    # Lightweight search adapters can omit the query echo; production includes it.
    state.active().last_search["query"] = original
    state, _ = turn(state, search, "more options", "more")
    assert search.calls[-1].query == original
    assert state.active().last_search.get("similarity_reference")
    state.active().need = "dry skin"
    state, _ = turn(state, search, "more options", "more")
    assert search.calls[-1].query != original


def test_named_similarity_searches_immediately_and_omits_the_reference_on_each_page(tmp_path):
    title = (
        "Cetaphil Moisturizing Cream for Very Dry/Sensitive Skin, "
        "Fragrance Free, 16 Ounce, Pack of 6"
    )
    message = f"Find products similar to {title}"

    class NamedReferenceSearch(Search):
        def search(self, request):
            assert request.filters.attributes == {"fragrance_free": True}
            result = super().search(
                request.model_copy(
                    update={"filters": request.filters.model_copy(update={"attributes": {}})}
                )
            )
            for row in result["results"]:
                row["attributes"]["fragrance_free"] = {"value": True, "field": "/title"}
            result["results"][0]["title"] = title
            return result

    _, app, planner_calls = harness(tmp_path, {})
    search = NamedReferenceSearch()
    with TestClient(app) as client:
        app.state.product_search = search
        response = client.post(
            "/conversations", json={"mode": "commerce", "storefront_id": "beauty"}
        )
        assert response.status_code == 201
        session = response.json()["id"]
        first = commerce(client, session, message)
        next_page = commerce(client, session, "more options")

    assert not planner_calls
    assert search.calls[0].filters.family == "skin_care"
    assert search.calls[0].filters.brand is None
    assert search.calls[0].query == search.calls[1].query
    for result, expected in ((first, 19), (next_page, 10)):
        assert result["action"] == "recommend"
        assert f"similar to {title}" in result["reply"]
        assert len(result["products"]) == expected
        assert all(row["title"] != title for row in result["products"])
    assert {row["product_id"] for row in first["products"]}.isdisjoint(
        row["product_id"] for row in next_page["products"]
    )


def test_single_digit_budget_is_not_a_product_reference():
    state, search = seeded()
    state, _ = turn(state, search, "details about the second", "details")
    reference = state.active().shown[1]
    _, _ = turn(state, search, "same style under $5", "similar")
    assert search.calls[-1].query == reference["title"]


@pytest.mark.parametrize(
    "reaction", ["I don't like these; too floral", "I do not like these; too floral"]
)
def test_rejection_is_literal_and_task_scoped_then_excluded_from_future_search(reaction):
    state, search = seeded()
    state.tasks.append(ShoppingTask(id=2, query="shampoo", filters=ProductFilters(max_price="30")))
    original_ids = [row["product_id"] for row in state.active().shown]
    state, result = turn(state, search, reaction, "feedback", feedback="dislike")
    assert result["action"] == "recommend" and len(search.calls) == 2
    assert rejected_ids(state.active()) == original_ids
    assert state.active().feedback[-1].evidence == reaction
    assert state.tasks[1].feedback == [] and state.active().filters.attributes == {}
    state, result = turn(state, search, "show options", "search")
    assert set(original_ids) <= set(search.calls[-1].filters.exclude_product_ids)
    assert not set(original_ids) & {row["product_id"] for row in result["products"]}
    assert state.tasks[1].filters.max_price == Decimal("30")


def test_explicit_like_can_reverse_a_rejection_without_losing_its_history():
    state, search = seeded()
    state, _ = turn(
        state, search, "I dislike the first; don't search yet", "feedback", feedback="dislike"
    )
    state, _ = turn(state, search, "Actually I like the first", "feedback", feedback="like")
    assert len(state.active().feedback) == 2 and rejected_ids(state.active()) == []


@pytest.mark.parametrize(
    "message,sentiment",
    [
        ("I like the first", "dislike"),
        ("I dislike the first but like the second", "dislike"),
        ("I don't dislike the first", "dislike"),
        ("The first is not too floral", "dislike"),
    ],
)
def test_invalid_or_mixed_feedback_never_changes_saved_state(message, sentiment):
    state, search = seeded()
    before = state.model_dump()
    with pytest.raises(IntentError):
        turn(state, search, message, "feedback", feedback=sentiment)
    assert state.model_dump() == before and len(search.calls) == 1


def test_feedback_and_focus_survive_restart_and_reset_clears_them(tmp_path):
    first, reaction = "moisturizer", "I dislike the second"
    config, app, _ = harness(
        tmp_path,
        {first: plan("search", first), reaction: plan("feedback", reaction, feedback="dislike")},
    )
    with TestClient(app) as client:
        app.state.product_search = Search()
        cid = new(client)
        commerce(client, cid, first)
        commerce(client, cid, reaction)
    with TestClient(create_app(config)) as client:
        task = client.get(f"/conversations/{cid}/preferences").json()["preferences"]["tasks"][0]
        assert task["focused_positions"] == [] and task["feedback"][0]["evidence"] == reaction
        assert commerce(client, cid, "Start over")["preferences"]["tasks"] == []


def test_legacy_state_still_loads_without_new_memory_fields():
    task = ShoppingState.model_validate(
        {"tasks": [{"id": 1, "query": "shampoo"}], "active_task_id": 1}
    ).active()
    assert task.feedback == [] and task.focused_positions == []


def test_reason_followup_belongs_to_the_prior_rejected_group():
    state, search = seeded()
    state, _ = turn(
        state, search, "I dislike these; don't search yet", "feedback", feedback="dislike"
    )
    ids = state.active().feedback[-1].product_ids
    state, _ = turn(state, search, "too floral", "feedback", feedback="dislike")
    assert state.active().feedback[-1].evidence == "too floral"
    assert state.active().feedback[-1].product_ids == ids
    assert state.active().filters.attributes == {} and len(search.calls) == 2


def test_product_question_never_creates_tasks_or_searches():
    state, search = seeded()
    state, _ = turn(
        state, search, "What is the difference between shampoo and conditioner?", "answer"
    )
    assert len(state.tasks) == 1 and len(search.calls) == 1


def test_shared_reaction_with_multiple_requests_clarifies_without_partial_tasks():
    state, search = seeded()
    message = "I dislike these; shampoo under $15 and moisturizer under $20"
    updated, result = turn(state, search, message, "refine", feedback="dislike")
    assert result["action"] == "clarify" and updated.pending_kind == "task_selection"
    assert len(updated.tasks) == 1 and updated.active().feedback == [] and len(search.calls) == 1


def test_reaction_is_not_transferred_into_a_new_task():
    state, search = seeded()
    updated, result = turn(
        state, search, "I dislike these; now shampoo", "new_task", feedback="dislike"
    )
    assert result["action"] == "clarify" and updated.pending_kind == "task_selection"
    assert len(updated.tasks) == 1 and updated.active().feedback == [] and len(search.calls) == 1


@pytest.mark.parametrize(
    "wording",
    ["same vibe but cheaper", "the same look, less expensive", "same style cheaper please"],
)
def test_same_style_cheaper_uses_batch_or_focused_price_without_model_guessing(wording):
    from app.commerce_intent import direct_plan

    state, search = seeded()
    filters = state.active().filters.model_dump()
    price = min(Decimal(row["price"]["amount"]) for row in state.active().shown)
    proposal = direct_plan(wording)
    assert proposal.intent == "similar" and proposal.cheaper_than_reference
    state, result = handle_turn(state.model_dump(), proposal, wording, search.search)
    assert len(search.calls) == 2
    assert search.calls[-1].filters.max_price == price - Decimal("0.01")
    assert state.active().filters.attributes == filters["attributes"]
    state, search = seeded()
    state, _ = turn(state, search, "details about the third", "details")
    price = Decimal(state.active().shown[2]["price"]["amount"])
    _, result = handle_turn(state.model_dump(), direct_plan(wording), wording, search.search)
    assert len(search.calls) == 2 and search.calls[-1].filters.max_price == price - Decimal("0.01")
