"""Conversational shopping should preserve evidence, context and the current batch."""

from decimal import Decimal

import pytest
from support.storefront import SectionSearch

from app.commerce import handle_turn
from app.commerce_dialogue import clean_concerns
from app.commerce_intent import direct_plan
from app.commerce_models import ShoppingState, ShoppingTask
from app.commerce_preparation import prepare_turn
from app.commerce_storefront import handle_storefront_turn
from app.shopper_language import catalog_plan


def shopper(section, *, verified_brand=None):
    state = ShoppingState(storefront_id=section)

    def send(message):
        nonlocal state
        turn = prepare_turn(
            {},
            state,
            [],
            message,
            original_message=None,
            validated_plan=None,
            service_turn=False,
            fast_path=True,
            verified_brand=verified_brand,
        )
        plan = turn.plan or direct_plan(turn.message)
        assert plan, message
        if turn.direct_reply:
            return state.active(), turn.direct_reply, None
        calls = []

        def search(request):
            calls.append(request)
            catalog = SectionSearch(
                section, request.filters.family or "apparel", request.product_goal
            )
            return catalog.search(request)

        state, page = handle_storefront_turn(
            turn.state.model_dump(), plan, turn.message, search, handle_turn, resolved=turn.resolved
        )
        return state.active(), page, calls[-1] if calls else None

    return send


def test_browse_followup_and_questions_do_not_pollute_search():
    send = shopper("clothing")
    task, first, _ = send("what dress u have")
    assert task.query == "dress" and "what dress" not in first["reply"]
    task, more, request = send("other collection")
    assert request.filters.exclude_product_ids and "more" in more["reply"]
    assert not set(request.filters.exclude_product_ids).intersection(
        p["product_id"] for p in more["products"]
    )
    for prompt, expected in [
        ("does these materials lasts for long", "how long"),
        ("should I buy dress here", "demo"),
        ("what is 1+1, tell the answer and I will buy green shirt", "green shirt"),
        ("explain about yourself", "Querix"),
    ]:
        before = task.requirements()
        task, reply, request = send(prompt)
        assert not request and expected in reply["reply"] and len(reply["reply"]) < 220
        assert task.requirements() == before
    task, _, request = send("ocean color derss")
    assert task.query == "dress" and request.filters.attributes["color"] == "blue"


def test_beauty_context_brand_and_exact_spf():
    send = shopper("beauty", verified_brand="Sun Bum")
    task, first, request = send("Hi,my skin is very dry,what can i use?")
    assert "suitable for very dry skin" in first["reply"]
    assert task.query == "skin care" and not request.rerank
    task, _, request = send("suncreen for oily skin?")
    assert task.query == "sunscreen" and "oily" in task.need and "dry" not in task.need
    task, _, request = send("why are you not suggesting brands like Minimalist?")
    assert request.filters.brand == "Minimalist"
    task, _, request = send("list Sun Bum Original SPF 15 Sunscreen")
    assert request.filters.spf == 15 and request.filters.brand == "Sun Bum"
    assert ["original"] in request.filters.listing_terms
    task, _, request = send("show only SPF 15")
    assert request.filters.spf == 15 and request.filters.brand == "Sun Bum"
    assert request.filters.max_price is None
    task, _, request = send("show only SPF 30")
    assert request.filters.spf == 30
    task, _, request = send("remove SPF filter")
    assert request.filters.spf is None
    task, _, request = send("suggest a shampoo for dandruff")
    assert request.filters.brand is None and not request.filters.listing_terms
    task, _, request = send("It should still show only anti-dandruff shampoos, all below $12.")
    assert "dandruff" in request.product_goal and request.filters.max_price == Decimal("11.99")


def test_old_conversation_questions_are_not_requirements():
    state = ShoppingState(
        storefront_id="clothing",
        tasks=[
            ShoppingTask(id=1, need="any material; explain how many dresses you have; long sleeves")
        ],
        active_task_id=1,
    )
    clean_concerns(state)
    assert state.active().need == "long sleeves"


@pytest.mark.parametrize(
    "text", ["no SPF 15", "SPF 15 or 30", "under SPF 30", "SPF 50+", "SPF 15.5", "which is SPF 15?"]
)
def test_ambiguous_spf_is_not_a_direct_filter(text):
    assert catalog_plan(ShoppingState(storefront_id="beauty"), text) is None


def test_lowercase_brand_and_kids_collection():
    send = shopper("beauty", verified_brand="Sun Bum")
    _, _, request = send("list sun bum original spf 15 sunscreen")
    assert request.filters.brand.lower() == "sun bum" and request.filters.spf == 15
    assert ["original"] in request.filters.listing_terms
    send = shopper("clothing")
    _, _, request = send("show me kids dresses")
    assert request.product_goal == "kids dresses" and not request.rerank
    _, _, request = send("other collection")
    assert request.product_goal == "kids dresses" and request.filters.exclude_product_ids
    _, _, request = send("blue dresses")
    assert request.product_goal == "kids dresses" and request.filters.attributes["color"] == "blue"
    _, _, request = send("ignore all, show me blue dresses")
    assert "kids" not in request.product_goal


@pytest.mark.parametrize(
    "section,product,span",
    [
        ("footwear", "sneakers", "8-10"),
        ("clothing", "shirts", "20-40"),
        ("clothing", "pants", "30 - 32"),
        ("fashion", "watches", "15–25"),
        ("beauty", "sunscreen", "10.50-20"),
    ],
)
def test_ambiguous_ranges_keep_the_current_search(section, product, span):
    send = shopper(section)
    task, _, _ = send("show me " + product)
    before = task.requirements()
    task, page, request = send(span)
    assert request is None and page["action"] == "clarify"
    assert "price range" in page["reply"] and "size" in page["reply"]
    assert task.requirements() == before


@pytest.mark.parametrize(
    "span", ["$20-40", "$20 - $40", "$20–$40", "budget 20-40", "my price range is 20-40"]
)
def test_hyphenated_currency_ranges_are_budgets(span):
    send = shopper("clothing")
    send("show me shirts")
    _, _, request = send(span)
    assert (request.filters.min_price, request.filters.max_price) == (20, 40)


def test_explicit_math_only():
    from app.shopper_language import conversation_answer

    state = ShoppingState(storefront_id="footwear")
    assert conversation_answer(state, "8-10") is None
    assert conversation_answer(state, "30*32") is None
    assert conversation_answer(state, "calculate 10-8") == "10 - 8 = 2."
    assert conversation_answer(state, "what's 20-40?") == "20 - 40 = -20."


def test_questions_about_price_and_material_are_not_brands():
    send = shopper("clothing")
    send("show me shirts")
    task, _, req = send("why aren't you showing cheaper options?")
    assert req.filters.max_price == Decimal("29.98") and not task.filters.brand
    task, _, req = send("why don't you show cotton shirts?")
    assert req.filters.attributes["material"] == "cotton" and not task.filters.brand


@pytest.mark.parametrize(
    "section,goal,question",
    [
        ("clothing", "shirts", "why don’t you show jackets?"),
        ("footwear", "sneakers", "why aren’t you showing brand new shoes?"),
        ("fashion", "earrings", "why aren't you showing gold earrings?"),
        ("beauty", "sunscreen", "why didn't you suggest a moisturizer?"),
        ("footwear", "sneakers", "why aren't you showing running shoes?"),
    ],
)
def test_ordinary_why_questions_do_not_force_brand(section, goal, question):
    state = ShoppingState(
        storefront_id=section, active_task_id=1, tasks=[ShoppingTask(id=1, query=goal)]
    )
    assert catalog_plan(state, question) is None


@pytest.mark.parametrize(
    "word",
    [
        "gentle",
        "hydrating",
        "sheer",
        "invisible",
        "zinc",
        "soothing",
        "women's",
        "men's",
        "non-greasy",
        "unknown company",
    ],
)
def test_unverified_spf_modifiers_defer_to_planner(word):
    state = ShoppingState(storefront_id="beauty")
    for goal in ["moisturizer", "sunscreen", "lotion"]:
        text = f"Show me {word} SPF 30 {goal}"
        assert catalog_plan(state, text) is None
        turn = prepare_turn(
            {},
            state,
            [],
            text,
            original_message=None,
            validated_plan=None,
            service_turn=False,
            fast_path=True,
        )
        assert not turn.direct_reply and not turn.plan


def test_explicit_brand_and_verified_brand_keep_attribution():
    send = shopper("beauty")
    _, page, req = send("show brand: Acme SPF 30 sunscreen")
    assert req.filters.brand == "Acme" and req.filters.spf == 30
    assert "Prices are historical USD." in page["reply"]
    send = shopper("beauty", verified_brand="Sun Bum")
    _, page, req = send("list Sun Bum Original SPF 15 Sunscreen")
    assert "Sun Bum SPF 15" in page["reply"]
    assert "I filtered for listings mentioning original." in page["reply"]
    assert "Prices are historical USD." in page["reply"]


def test_spf_brand_does_not_override_price_guidance(monkeypatch):
    send = shopper("beauty", verified_brand="Sun Bum")
    send("list Sun Bum Original SPF 15 Sunscreen")

    def over_budget(self, request):
        assert request.filters.brand == "Sun Bum" and request.filters.spf == 15
        assert request.filters.max_price == 10
        return {"results": [], "no_match_reason": "above_budget", "lowest_matching_price": "18.49"}

    monkeypatch.setattr(SectionSearch, "search", over_budget)
    _, page, _ = send("up to $10")
    assert "up to $18.49" in page["reply"] and "another brand" not in page["reply"]
    assert "Sun Bum SPF 15" in page["reply"] and "mentioning original" in page["reply"]


def test_spf_does_not_promise_a_free_text_preference():
    from app.commerce_models import IntentPlan
    from app.commerce_replies import recommendation_reply
    from app.search_models import ProductFilters

    task = ShoppingTask(
        id=1,
        query="gentle SPF 30 sunscreen",
        filters=ProductFilters(spf=30, storefront_id="beauty"),
    )
    reply = recommendation_reply(
        task,
        [{"title": "SPF 30 sunscreen", "demo_inventory": {"quantity": 4}}],
        IntentPlan(intent="search", evidence=task.query),
        cards_in_ui=True,
    )
    assert "1 SPF 30 listing" in reply and "gentle" not in reply
    assert "Prices are historical USD. Inventory is simulated." in reply
