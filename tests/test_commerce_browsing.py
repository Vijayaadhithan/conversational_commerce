"""Shopping continuations, semantic retrieval and recovery across all four sections."""

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from support.catalog import product
from support.commerce import change, commerce, harness, plan
from support.storefront import SectionSearch, scoped_turn

from app.commerce import handle_turn
from app.commerce_intent import direct_plan
from app.commerce_models import IntentPlan, ShoppingState, ShoppingTask
from app.commerce_storefront import handle_storefront_turn
from app.listing_explanations import footwear_weather_evidence
from app.search_models import ProductFilters


def test_snow_shopping_keeps_the_use_case_and_recovers_result_criticism(tmp_path):
    first = "i need shoes that is for cold climates and can withstnad snow"
    criticism = "so in the latest result many are not related to snow boots isnt and you hav eincluded socks ?"
    _, app, calls = harness(
        tmp_path,
        {
            first: plan(
                "search",
                first,
                change("query", "shoes", "shoes"),
                change("need", first, first),
                scope="shopping",
                recommendation_requested=True,
                interpretation={"query": "cold weather snow shoes", "evidence": first},
            ),
        },
    )

    class SnowSearch:
        def __init__(self):
            self.calls = []

        def search(self, request):
            self.calls.append(request)
            row = product("B000000001", "35")
            row["title"] = "Warm fur-lined snow boots"
            row["category"] = {"family": "footwear", "domain": "fashion"}
            row["footwear_weather"] = footwear_weather_evidence(row)
            return {"results": [row], "filters_applied": request.filters.model_dump(mode="json")}

    with TestClient(app) as client:
        app.state.product_search = search = SnowSearch()
        cid = client.post(
            "/conversations", json={"mode": "commerce", "storefront_id": "footwear"}
        ).json()["id"]
        initial = commerce(client, cid, first)
        refined = commerce(client, cid, "for men")
        corrected = commerce(client, cid, criticism)

    assert len(calls) == 1
    assert len(search.calls) == 3
    assert {request.query for request in search.calls} == {"cold weather snow shoes"}
    assert {request.product_goal for request in search.calls} == {"shoes for snow"}
    assert search.calls[0].filters.attributes == {}
    assert all(request.filters.attributes == {"department": "mens"} for request in search.calls[1:])
    assert initial["products"] == refined["products"] == corrected["products"]
    assert "For adult men, I found" in refined["reply"]
    assert "Its listing also mentions warmth" in refined["reply"]
    assert "What shoe size" in refined["reply"]
    assert corrected["reply"].startswith("I checked the snow footwear again.")
    assert corrected["preferences"]["tasks"][0]["need"] == first
    assert not corrected.get("validation_recovered")


def test_reported_jacket_chat_searches_after_each_preference_and_recovers_rejection(tmp_path):
    first, typo, correction, rejection = (
        "A jacket under $60",
        "need something comgy",
        "comfy and soft",
        "the list you showed are not comfy and soft jackets",
    )
    _, app, _ = harness(
        tmp_path,
        {
            first: plan(
                "search", first, change("query", "jacket", "jacket"), recommendation_requested=True
            ),
            typo: plan(
                "refine",
                typo,
                change("need", "comgy", "comgy"),
                recommendation_requested=False,
                interpretation={"query": "jacket comfortable", "evidence": "comgy"},
            ),
            correction: plan(
                "refine",
                correction,
                change("need", correction, correction),
                recommendation_requested=False,
                interpretation={"query": "jacket comfortable soft", "evidence": correction},
            ),
            rejection: plan(
                "feedback",
                rejection,
                feedback="dislike",
                recommendation_requested=False,
                interpretation={"query": "jacket soft comfortable fleece", "evidence": rejection},
            ),
        },
    )
    with TestClient(app) as client:
        app.state.product_search = search = SectionSearch()
        cid = client.post(
            "/conversations", json={"mode": "commerce", "storefront_id": "clothing"}
        ).json()["id"]
        for message in (first, "adult men", typo, correction):
            value = commerce(client, cid, message)
            assert value["action"] == "recommend" and value["products"]
            assert not value.get("validation_recovered")
        task = value["preferences"]["tasks"][0]
        assert task["need"] == correction
        assert task["sources"]["resolved_concerns"]["items"][0]["value"] == "comgy"
        before = {row["product_id"] for row in value["products"]}
        value = commerce(client, cid, rejection)
        assert value["action"] == "recommend" and value["products"]
        assert not before & {row["product_id"] for row in value["products"]}
        assert len(value["preferences"]["tasks"]) == 1
        assert all(r.filters.max_price == Decimal("59.99") for r in search.calls)
        assert all(r.filters.attributes == {"department": "mens"} for r in search.calls[1:])
        assert value["preferences"]["tasks"][0]["need"] == correction
        assert value["timings"]["search_calls"] >= 1


@pytest.mark.parametrize(
    "section,family,goal,meaning",
    [
        ("clothing", "apparel", "something comfy for office", "comfortable casual office clothing"),
        ("beauty", "skin_care", "help me find something for my dry skin", "skin care dry skin"),
        (
            "footwear",
            "footwear",
            "something for walking all day",
            "walking footwear cushioning comfort",
        ),
        (
            "fashion",
            "bags",
            "something understated for a wedding",
            "understated wedding accessories",
        ),
    ],
)
def test_goal_only_browsing_uses_the_section_without_inventing_a_subtype(
    section, family, goal, meaning
):
    search = SectionSearch(section, family)
    state, result = scoped_turn(
        ShoppingState(storefront_id=section),
        goal,
        search,
        intent="search",
        recommendation_requested=True,
        changes=[change("need", goal, goal)],
        interpretation={"query": meaning, "evidence": goal},
    )
    assert result["action"] == "recommend" and result["products"]
    assert search.calls[0].query == meaning
    assert search.calls[0].filters.storefront_id == section
    assert search.calls[0].filters.attributes == {}
    assert state.active().sources["query"]["specific_product_type_selected"] is False
    assert (
        state.active().sources["retrieval_interpretation"]["source"]
        == "semantic_retrieval_hypothesis"
    )


@pytest.mark.parametrize(
    "section,family,goal,preference,meaning",
    [
        ("clothing", "apparel", "jacket", "less formal", "casual jacket"),
        ("beauty", "hair_care", "shampoo", "gentler", "gentle shampoo"),
        ("footwear", "footwear", "shoes", "more comfy", "comfortable shoes"),
        ("fashion", "bags", "handbag", "understated", "minimalist handbag"),
    ],
)
def test_casual_preference_during_browsing_refreshes_all_categories(
    section, family, goal, preference, meaning
):
    search = SectionSearch(section, family)
    state, _ = scoped_turn(
        ShoppingState(storefront_id=section),
        goal,
        search,
        intent="search",
        recommendation_requested=True,
        changes=[change("query", goal, goal)],
    )
    before = len(search.calls)
    state, result = scoped_turn(
        state,
        preference,
        search,
        changes=[change("need", preference, preference)],
        recommendation_requested=False,
        interpretation={"query": meaning, "evidence": preference},
    )
    assert result["action"] == "recommend" and len(search.calls) > before
    assert state.active().need == preference
    assert search.calls[before].query == meaning
    assert search.calls[before].filters.attributes == {}


def test_pause_and_inspection_never_trigger_recommendations():
    search = SectionSearch()
    state, _ = scoped_turn(
        ShoppingState(storefront_id="clothing"),
        "jacket",
        search,
        intent="search",
        recommendation_requested=True,
    )
    before = len(search.calls)
    state, result = scoped_turn(
        state,
        "soft, don't show products yet",
        search,
        changes=[change("need", "soft", "soft")],
        recommendation_requested=True,
    )
    assert result["action"] == "clarify" and len(search.calls) == before
    state, result = scoped_turn(
        state,
        "what material is the first?",
        search,
        intent="answer",
        recommendation_requested=False,
    )
    assert result["action"] == "answer" and len(search.calls) == before


def test_semantic_interpretation_cannot_revive_removed_preferences_or_change_filters():
    search = SectionSearch()
    state = ShoppingState(
        storefront_id="clothing",
        active_task_id=1,
        tasks=[
            ShoppingTask(
                id=1,
                query="jacket",
                filters=ProductFilters(domain="fashion", family="apparel", max_price="40"),
            )
        ],
    )
    state, _ = scoped_turn(
        state,
        "soft",
        search,
        changes=[change("need", "soft", "soft")],
        recommendation_requested=True,
        interpretation={"query": "soft fleece jacket", "evidence": "soft"},
    )
    state, _ = scoped_turn(
        state,
        "remove the soft concern",
        search,
        changes=[change("need", None, "remove the soft concern")],
        recommendation_requested=True,
    )
    assert search.calls[-1].query == "jacket" and state.active().need == ""
    assert all(call.filters.max_price == 40 for call in search.calls)
    assert all(call.filters.attributes == {} for call in search.calls)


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
