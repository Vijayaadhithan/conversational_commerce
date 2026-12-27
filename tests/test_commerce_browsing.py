"""Shopping continuations, semantic retrieval and recovery across all four sections."""

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from support.catalog import product
from support.commerce import change, commerce, harness, plan
from support.storefront import SectionSearch, scoped_turn

from app.commerce_models import ShoppingState, ShoppingTask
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
