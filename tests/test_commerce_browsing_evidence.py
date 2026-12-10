"""Retrieval recovery and readable, listing-backed recommendations."""

import asyncio
from copy import deepcopy

import pytest
from support.catalog import listing
from support.commerce import APPROVED, change, fake_chat, sentence
from support.storefront import SectionSearch, scoped_turn

from app.commerce_answer import natural_answer
from app.commerce_models import IntentPlan, ShoppingState, ShoppingTask
from app.commerce_performance import response_route
from app.commerce_replies import explain_products
from app.commerce_retrieval import search_with_recovery
from app.listing_explanations import concern_evidence, footwear_weather_evidence
from app.listing_quality import listing_quality, prioritize_listing_evidence
from app.search_models import ProductFilters, ProductSearchRequest


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Warm fleece-lined snow boots", {"snow": True, "warmth": True}),
        ("Waterproof boots for light snow", {"snow": True, "warmth": False}),
        ("Insulated boots. Not for snow.", {"snow": False, "warmth": True}),
        ("For snow. Not suitable for snow.", {"snow": False, "warmth": False}),
        ("Snow White Fashion Shoes", {"snow": False, "warmth": False}),
    ],
)
def test_snow_footwear_requires_affirmative_listing_evidence(title, expected):
    assert footwear_weather_evidence({"title": title}) == expected


def test_recovery_is_bounded_and_preserves_all_constraints_and_exclusions():
    calls = []
    request = ProductSearchRequest(
        query="comfortable fleece jacket",
        product_goal="jacket",
        concerns=["soft"],
        filters=ProductFilters(
            storefront_id="clothing",
            max_price="40",
            brand="Acme",
            exclude_product_ids=["amazon:B000000001"],
            attributes={"department": "mens"},
        ),
    )

    def search(req):
        calls.append(req.model_copy(deep=True))
        return {"results": [] if len(calls) == 1 else [{"product_id": "amazon:B000000002"}]}

    result = search_with_recovery(search, request, "jacket soft")
    assert len(calls) == 2 and calls[0].filters == calls[1].filters == request.filters
    assert calls[0].product_goal == calls[1].product_goal == "jacket"
    assert result["retrieval_recovery"]["selected_attempt"] == 2
    assert result["retrieval_recovery"]["constraints_relaxed"] is False


def test_compound_preferences_require_both_and_show_real_listing_excerpts():
    full = listing("Comfortable fit.", "Soft fabric.")
    partial = listing("Comfortable fit.")
    negative = listing("Comfortable fit.", "Not soft fabric.")
    assert concern_evidence(full, ["comfy and soft"])[0]["support"] == "positive"
    assert concern_evidence(partial, ["comfy and soft"])[0]["support"] == "weak"
    assert concern_evidence(negative, ["comfy and soft"])[0]["support"] == "mixed"
    task = ShoppingTask(id=1, query="jacket", need="comfy and soft")
    row = explain_products([full], task)[0]
    assert "Comfortable fit." in row["why_recommended"][-1]


def test_compound_goal_without_and_requires_evidence_for_occasion_and_comfort():
    full = listing("Comfortable fit for office workwear.")
    partial = listing("Comfortable lounge clothing.")
    concern = "Help me find something comfy for office"
    assert concern_evidence(full, [concern])[0]["support"] == "positive"
    evidence = concern_evidence(partial, [concern])[0]
    assert evidence["support"] == "weak"
    assert {item["concern"]: item["support"] for item in evidence["components"]} == {
        "comfy": "positive",
        "office": "unknown",
    }


def test_unrequested_costumes_rank_below_everyday_jackets():
    request = ProductSearchRequest(query="soft jacket", product_goal="jacket", concerns=["soft"])
    rows = []
    for title in ("Soft medieval steampunk jacket costume", "Soft everyday jacket"):
        row = listing("Soft fabric.")
        row["title"], row["ranking"] = title, {}
        row["listing_quality"] = listing_quality(
            row, request, concern_evidence(row, request.concerns)
        )
        rows.append(row)
    result = prioritize_listing_evidence({"method": "test", "results": rows}, request)
    assert result["results"][0]["title"] == "Soft everyday jacket"
    request.product_goal = "medieval costume jacket"
    assert not listing_quality(rows[0], request, [])["cautions"]


def test_storefront_goal_gets_a_reviewed_explanation_without_changing_products():
    search = SectionSearch()
    state, value = scoped_turn(
        ShoppingState(storefront_id="clothing"),
        "comfy jacket",
        search,
        intent="search",
        recommendation_requested=True,
        changes=[change("query", "jacket", "jacket"), change("need", "comfy", "comfy")],
        interpretation={"query": "comfortable jacket", "evidence": "comfy"},
    )
    value["intent"] = {"interpretation": {"query": "comfortable jacket"}}
    value["preferences"] = {"storefront_id": "clothing"}
    chat, _ = fake_chat(
        [sentence("Option 1 mentions comfort in its listing.", "p1"), APPROVED],
        commerce_natural=True,
    )
    assert response_route(chat.settings, "comfy jacket", value)["mode"] == "reviewed"
    assert response_route(chat.settings, "explain why these fit", value)["mode"] == "reviewed"
    products = deepcopy(value["products"])
    asyncio.run(natural_answer(chat, state, "comfy jacket", value))
    assert value["answer_generation"]["status"] == "generated"
    assert value["products"] == products and value["reply"].startswith("Option 1 mentions comfort")
    assert "historical USD" in value["reply"]


def test_partial_match_notice_survives_one_confirmed_and_one_unknown_preference():
    from app.commerce_replies import recommendation_reply

    task = ShoppingTask(id=1, query="jacket", need="soft; breathable")
    products = [
        {
            "title": "Soft jacket",
            "price": {"amount": "20"},
            "concern_evidence": [
                {"concern": "soft", "support": "positive", "status": "listing_mention"},
                {"concern": "breathable", "support": "unknown", "status": "not_stated"},
            ],
        }
    ]
    result = recommendation_reply(
        task, products, IntentPlan(intent="refine", evidence="breathable")
    )
    assert "partial matches" in result


def test_budget_correction_is_described_as_current_budget_with_readable_recipient():
    from app.commerce_replies import recommendation_reply

    task = ShoppingTask(
        id=1,
        query="jacket",
        filters=ProductFilters(max_price="19.99", attributes={"department": "mens"}),
    )
    row = {
        "title": "Jacket",
        "price": {"amount": "18.99"},
        "why_recommended": ["Its listed historical price is within your $19.99 maximum."],
    }
    result = recommendation_reply(
        task, [row], IntentPlan(intent="refine", evidence="under $20 instead")
    )
    assert result.count("19.99") == 1
    assert "Budget: up to $19.99" in result and "For adult men" in result
    assert "Kept" not in result and "mens" not in result


def test_fallback_explains_a_listing_without_dropping_negation_or_inventing_evidence():
    from app.commerce_replies import recommendation_highlight

    rows = [
        {
            "display_position": 2,
            "concern_evidence": [
                {
                    "support": "positive",
                    "evidence": [{"support": "positive", "text": "Soft fabric, not waterproof."}],
                }
            ],
        }
    ]
    assert (
        recommendation_highlight(rows) == "Option 2's listing says: “Soft fabric, not waterproof.”"
    )
    rows[0]["listing_quality"] = {"cautions": [{"code": "conflicting_material"}]}
    assert recommendation_highlight(rows) == ""
    rows[0].pop("listing_quality")
    rows[0]["concern_evidence"][0]["support"] = "mixed"
    assert recommendation_highlight(rows) == ""
    rows[0]["concern_evidence"][0]["support"] = "positive"
    rows[0]["concern_evidence"][0]["evidence"][0]["text"] = (
        "Soft " * 100 + "not suitable for office."
    )
    assert recommendation_highlight(rows) == ""
