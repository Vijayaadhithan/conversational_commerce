"""Feedback, pagination and price negotiation within the current shopping task."""

from decimal import Decimal

import pytest
from support.commerce import change
from support.storefront import SectionSearch, scoped_turn

from app.commerce import handle_turn
from app.commerce_intent import direct_plan
from app.commerce_models import IntentPlan, ShoppingState, ShoppingTask
from app.commerce_storefront import handle_storefront_turn


def test_result_criticism_is_not_saved_as_a_positive_need_or_repeated():
    search = SectionSearch()
    state, previous = scoped_turn(
        ShoppingState(storefront_id="clothing"),
        "jacket under $60",
        search,
        intent="search",
        recommendation_requested=True,
    )
    state, result = scoped_turn(
        state,
        "these look too formal",
        search,
        changes=[change("need", "too formal", "too formal")],
        recommendation_requested=True,
        interpretation={"query": "casual jacket", "evidence": "too formal"},
    )
    assert state.active().need == ""
    assert state.active().feedback[-1].sentiment == "dislike"
    assert not {r["product_id"] for r in previous["products"]} & {
        r["product_id"] for r in result["products"]
    }
    assert search.calls[-1].query == "casual jacket"
    assert search.calls[-1].filters.max_price == Decimal("59.99")
    assert "left out the options you rejected" in result["reply"]


@pytest.mark.parametrize(
    "message", ["not too formal", "are these too formal?", "too formal but I like the second"]
)
def test_reaction_recovery_does_not_guess_questions_or_mixed_sentiment(message):
    from app.commerce_feedback import recover_reaction

    state = ShoppingState(tasks=[ShoppingTask(id=1, shown=[{"title": "Jacket"}])], active_task_id=1)
    intent = IntentPlan(intent="refine", evidence=message)
    recover_reaction(state, intent, message)
    assert intent.feedback is None


def test_feedback_examples_survive_pagination_but_stay_scoped_to_the_task():
    import json

    from app.commerce_prompts import planner_context

    search = SectionSearch()
    state, previous = scoped_turn(
        ShoppingState(storefront_id="clothing"),
        "jacket",
        search,
        intent="search",
        recommendation_requested=True,
    )
    liked = previous["products"][0]
    state, _ = scoped_turn(
        state,
        "I like the first",
        search,
        intent="feedback",
        feedback="like",
        recommendation_requested=False,
    )
    state, _ = scoped_turn(state, "more", search, intent="more", recommendation_requested=True)
    assert liked["product_id"] not in {row["product_id"] for row in state.active().shown}
    context = json.loads(planner_context(state, "more like the one I liked"))
    assert context["tasks"][0]["feedback_examples"][0]["title"] == liked["title"]
    state.tasks.append(ShoppingTask(id=2, query="shirt"))
    state.active_task_id = 2
    context = json.loads(planner_context(state, "more"))
    assert all("feedback_examples" not in task for task in context["tasks"])


@pytest.mark.parametrize("reaction", ["meh", "too flashy", "not my vibe", "wrong direction"])
def test_bare_rejection_applies_to_the_latest_selection_without_another_question(reaction):
    search = SectionSearch()
    state, previous = scoped_turn(
        ShoppingState(storefront_id="clothing"),
        "jacket",
        search,
        intent="search",
        recommendation_requested=True,
    )
    ids = {row["product_id"] for row in previous["products"]}
    state, result = scoped_turn(
        state,
        reaction,
        search,
        intent="feedback",
        feedback="dislike",
        recommendation_requested=False,
    )
    assert result["action"] == "recommend" and result["products"]
    assert not ids & {row["product_id"] for row in result["products"]}
    assert set(state.active().feedback[-1].product_ids) == ids


def test_explicit_goal_in_a_section_overcomes_an_optional_subtype_question():
    search = SectionSearch("beauty", "hair_care", "Frizz hair care")
    message = "need something for frizzy hair"
    state, result = scoped_turn(
        ShoppingState(storefront_id="beauty"),
        message,
        search,
        intent="clarify",
        recommendation_requested=False,
        changes=[change("need", "frizzy hair", "frizzy hair")],
    )
    assert result["action"] == "recommend" and result["products"]
    assert state.active().query == "beauty and personal care"
    assert search.calls[0].filters.family is None


def test_same_vibe_but_cheaper_can_refine_the_whole_selection():
    search = SectionSearch()
    state, _ = scoped_turn(
        ShoppingState(storefront_id="clothing"),
        "jacket",
        search,
        intent="search",
        recommendation_requested=True,
    )
    _, result = scoped_turn(
        state,
        "same vibe but cheaper",
        search,
        intent="similar",
        cheaper_than_reference=True,
        recommendation_requested=True,
    )
    assert result["action"] == "recommend"
    assert search.calls[-1].filters.max_price == Decimal("29.98")
    assert search.calls[-1].product_goal == "jacket"


@pytest.mark.parametrize(
    "message",
    ["Can you show me a cheaper one?", "Is there a lower-priced option?"],
)
def test_cheaper_followup_uses_the_displayed_price_and_shopping_brief(message):
    search = SectionSearch()
    state, _ = scoped_turn(
        ShoppingState(storefront_id="clothing"),
        "jacket for work under $60",
        search,
        intent="search",
        recommendation_requested=True,
        changes=[change("query", "jacket", "jacket"), change("need", "for work", "for work")],
    )
    intent = direct_plan(message)
    assert intent.intent == "cheaper"
    state, result = handle_storefront_turn(
        state.model_dump(mode="json"), intent, message, search.search, handle_turn
    )
    assert result["action"] == "recommend"
    assert search.calls[-1].filters.max_price == Decimal("29.98")
    assert state.active().need == "for work"


def test_next_page_keeps_the_semantic_goal_after_first_scoped_search():
    search = SectionSearch()
    state, first = scoped_turn(
        ShoppingState(storefront_id="clothing"),
        "comfy jacket",
        search,
        intent="search",
        recommendation_requested=True,
        changes=[change("query", "jacket", "jacket"), change("need", "comfy", "comfy")],
        interpretation={"query": "comfortable everyday jacket", "evidence": "comfy"},
    )
    state, result = scoped_turn(state, "more", search, intent="more", recommendation_requested=True)
    assert result["products"] and search.calls[-1].query == "comfortable everyday jacket"
    assert set(search.calls[-1].filters.exclude_product_ids) == {
        product["product_id"] for product in first["products"]
    }


def test_negative_ranking_terms_persist_on_more_and_explicit_positive_need_overrides_them():
    from app.commerce_browsing import retrieval_avoid_terms

    search = SectionSearch()
    state, _ = scoped_turn(
        ShoppingState(storefront_id="clothing"),
        "jacket",
        search,
        intent="search",
        recommendation_requested=True,
    )
    state, _ = scoped_turn(
        state,
        "too formal",
        search,
        intent="refine",
        recommendation_requested=True,
        interpretation={
            "query": "casual jacket",
            "evidence": "too formal",
            "avoid_terms": ["formal", "dressy"],
        },
    )
    assert search.calls[-1].avoid_terms == ["formal", "dressy"]
    state, _ = scoped_turn(state, "more", search, intent="more", recommendation_requested=True)
    assert search.calls[-1].avoid_terms == ["formal", "dressy"]
    state.active().need = "formal"
    assert "formal" not in retrieval_avoid_terms(state.active())
    state.active().need = "less formal"
    assert "formal" in retrieval_avoid_terms(state.active())
    assert all(not call.filters.attributes for call in search.calls)


def test_vague_refinement_is_acknowledged_without_inventing_an_ingredient_filter():
    from app.commerce_replies import recommendation_reply

    task = ShoppingTask(id=1, query="moisturizer", need="dry skin; gentler")
    rows = [
        {
            "title": "Face cream",
            "price": {"amount": "10"},
            "concern_evidence": [
                {"concern": "gentler", "status": "needs_clarification", "support": "unknown"}
            ],
        }
    ]
    before = task.model_dump()
    reply = recommendation_reply(
        task,
        rows,
        IntentPlan(
            intent="refine",
            evidence="something gentler",
            changes=[change("need", "gentler", "gentler")],
        ),
        cards_in_ui=True,
    )
    assert "I've included ‘gentler’" in reply
    assert "ingredient or property to avoid" in reply
    assert "partial matches" in reply and "fragrance-free" not in reply
    assert task.model_dump() == before
