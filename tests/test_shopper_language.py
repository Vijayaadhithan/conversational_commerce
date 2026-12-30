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


def test_color_and_material_refinements_strip_stale_query_modifiers():
    from app.search_goals import product_goal_sql

    send = shopper("clothing")
    send("show me blue shirts")
    task, _, req = send("red")
    assert task.query == "shirts" and req.filters.attributes["color"] == "red"
    assert not any("blue" in val for val in product_goal_sql(req.product_goal)[1])

    send = shopper("clothing")
    send("show me blue shirts")
    task, _, req = send("any color is fine")
    assert task.query == "shirts" and "color" not in req.filters.attributes
    assert not any("blue" in val for val in product_goal_sql(req.product_goal)[1])

    send = shopper("clothing")
    send("show me blue shirts")
    task, _, req = send("only blue or white")
    assert task.query == "shirts" and req.filters.attributes["color"] == "blue or white"
    assert not any("blue" in val for val in product_goal_sql(req.product_goal)[1])

    send = shopper("clothing")
    send("show me cotton shirts")
    task, _, req = send("linen")
    assert task.query == "shirts" and req.filters.attributes["material"] == "linen"
    assert not any("cotton" in val for val in product_goal_sql(req.product_goal)[1])


@pytest.mark.parametrize(
    "message",
    [
        "don't show me black shirts",
        "do not show polyester shirts",
        "stop showing dresses",
        "don't recommend floral ones",
        "don't suggest expensive products",
        "no more products with stripes",
        "I don't want shirts with pictures on them",
        "no graphic pictures please, just plain tees",
        "does the real shirt not match the photo?",
        "move on from shirts, I need jeans",
        "forget about that search, I need a dress",
        "drop that topic and give me jackets",
        "why are you showing men's shirts, I want women's",
    ],
)
def test_exclusions_and_new_requests_are_not_hijacked_by_dialogue(message):
    from app.commerce_dialogue import classify

    state = ShoppingState(
        storefront_id="clothing",
        active_task_id=1,
        displayed_task_ids=[1],
        tasks=[ShoppingTask(id=1, query="shirts")],
    )
    assert classify(state, message) is None


@pytest.mark.parametrize(
    "message,expected",
    [
        ("stop showing me products", "pause"),
        ("no more suggestions", "pause"),
        ("don't show me anything right now", "pause"),
        ("there are no photos showing", "photo_problem"),
        ("let's change the subject", "leave_topic"),
    ],
)
def test_genuine_dialogue_acts_still_classify(message, expected):
    from app.commerce_dialogue import classify

    assert classify(ShoppingState(storefront_id="clothing"), message) == expected


@pytest.mark.parametrize(
    "message,department",
    [
        ("men s blue shirts", "mens"),
        ("women s black dresses", "womens"),
        ("girl s red tops", "girls"),
        ("i m looking for blue shirts", None),
    ],
)
def test_missing_apostrophes_do_not_add_bare_letter_sizes(message, department):
    send = shopper("clothing")
    _, _, req = send(message)
    assert "size" not in req.filters.attributes
    assert req.filters.attributes.get("department") == department


def test_store_help_does_not_hijack_searches_or_option_inspection():
    from app.commerce_store_help import store_question

    for non_policy in [
        "can you show me blue shirts in stock?",
        "please show me cotton shirts in stock",
        "could you find running shoes in stock under $50?",
        "are there any black dresses in stock?",
        "can I check out option 2?",
        "let me check out the second one",
        "show me dresses with free shipping",
        "can I see shirts with free delivery?",
        "do you have shampoos with money back guarantee?",
        "will you show me jackets that arrive by Friday?",
    ]:
        assert not store_question(non_policy), non_policy

    assert "orders" in store_question("show me my orders for shirts")
    assert "shipping" in store_question("show me the delivery time for shirts")
    assert "returns" in store_question("show me the return process for shoes")
    assert "orders" in store_question("how do I check out?")
    assert "orders" in store_question("can I check out my cart?")
    assert "shipping" in store_question("What are the shipping costs for shoes?")
    assert "returns" in store_question("What is your return policy for shirts?")
    assert set(store_question("Is option 2 in stock and can I return it?")) == {
        "returns",
        "demo_stock",
    }


def test_bare_numeric_edit_does_not_assume_max_price():
    for msg in ["make it 50", "change it to 10", "set it to 30", "make it 0", "set budget to 0"]:
        assert direct_plan(msg) is None
    for msg, expected in [
        ("make it $50", "50"),
        ("change it to 40 dollars", "40"),
        ("set budget to 30", "30"),
    ]:
        plan = direct_plan(msg)
        assert plan and plan.changes[0].field == "max_price" and plan.changes[0].value == expected


def test_budget_overrides_zero_negation_and_above():
    from app.commerce_text import budget_overrides

    assert budget_overrides("under $0") == {}
    assert budget_overrides("below $0.00") == {}
    assert budget_overrides("not under $20") == {}
    assert budget_overrides("not over $20") == {}
    assert budget_overrides("above $20") == {"min_price": "20.01"}
    assert budget_overrides("under $0.01") == {"max_price": "0.00"}

    send = shopper("clothing")
    send("show me shirts")
    _, page, req = send("under $0")
    assert req is None and page["action"] == "clarify"
    assert "positive price limit" in page["reply"]


@pytest.mark.parametrize(
    "message",
    [
        "I don't care if it's fragrance-free, show me moisturizers",
        "Doesn't have to be fragrance-free, show me moisturizers",
        "Fragrance-free or scented is fine, show me moisturizers",
        "Doesn't matter if it is fragrance free",
        "No need for fragrance-free anymore",
    ],
)
def test_permissive_fragrance_wording_does_not_force_fragrance_free(message):
    from app.commerce_filter_edits import _apply_literal_filters
    from app.commerce_models import IntentPlan
    from app.search_models import ProductFilters

    task = ShoppingTask(
        id=1,
        query="moisturizer",
        filters=ProductFilters(storefront_id="beauty", domain="beauty", family="skin_care"),
    )
    fields = task.filters.model_dump()
    _apply_literal_filters(
        task,
        fields,
        IntentPlan(intent="search", evidence=message, recommendation_requested=True),
        message,
        "beauty",
    )
    assert "fragrance_free" not in fields["attributes"]


def test_footwear_size_allows_unrelated_numeric_range_and_rejects_ambiguous_sizes():
    from app.commerce_errors import PreferenceConflict
    from app.commerce_filter_edits import _apply_literal_filters
    from app.commerce_models import IntentPlan
    from app.search_models import ProductFilters

    def apply(message):
        task = ShoppingTask(
            id=1,
            query="sneakers",
            filters=ProductFilters(storefront_id="footwear", domain="fashion", family="footwear"),
        )
        fields = task.filters.model_dump()
        _apply_literal_filters(
            task,
            fields,
            IntentPlan(intent="search", evidence=message, recommendation_requested=True),
            message,
            "footwear",
        )
        return fields["attributes"].get("size")

    assert apply("Show me US 10 sneakers, 40-60") == "US 10"
    assert apply("Show me US 10 sneakers $40-$60") == "US 10"
    assert apply("Show me US 10 shoes with 4-5 stars") == "US 10"
    for ambiguous in [
        "Show me US 10 or 11 sneakers",
        "Show me US 10-11 sneakers",
        "Show me US 10/11 sneakers",
        "10 or 11 US",
        "10-11 US",
    ]:
        with pytest.raises(PreferenceConflict):
            apply(ambiguous)


def test_recall_search_reports_all_active_filters():
    from app.commerce_followups import recall_search
    from app.search_models import ProductFilters

    beauty = ShoppingState(
        storefront_id="beauty",
        active_task_id=1,
        displayed_task_ids=[1],
        tasks=[
            ShoppingTask(
                id=1,
                query="sunscreen",
                filters=ProductFilters(
                    storefront_id="beauty",
                    family="skin_care",
                    spf=30,
                    min_rating=Decimal("4"),
                    min_rating_count=100,
                    demo_in_stock=True,
                ),
            )
        ],
    )
    reply = recall_search(beauty, "what are my filters?")["reply"]
    for part in ("SPF 30", "at least 4 stars", "at least 100 ratings", "in demo stock"):
        assert part in reply

    clothing = ShoppingState(
        storefront_id="clothing",
        active_task_id=1,
        displayed_task_ids=[1],
        tasks=[
            ShoppingTask(
                id=1,
                query="clothing",
                filters=ProductFilters(
                    storefront_id="clothing",
                    family="apparel",
                    audience="baby",
                    designs_any=["floral"],
                    exclude_types=["dresses"],
                    demo_in_stock=True,
                ),
            )
        ],
    )
    reply = recall_search(clothing, "what did I ask for?")["reply"]
    for part in ("for baby", "with floral designs", "excluding dresses", "in demo stock"):
        assert part in reply


def test_body_weight_message_respects_explicit_size_in_same_turn():
    send = shopper("clothing")
    _, page, req = send("I'm 80 kg, show me XL shirts")
    assert page["action"] == "recommend" and req.filters.attributes["size"] == "XL"
    send = shopper("clothing")
    _, page, req = send("I'm 80 kg, show me shirts")
    assert page["action"] == "clarify" and req is None


def test_office_non_shirt_sql_does_not_require_shirt_wording():
    from app.search_goals import product_goal_sql

    _, pants_vals = product_goal_sql("pants for office wear")
    assert any("slacks" in val and "trousers" in val for val in pants_vals)
    assert not any("dress shirts?" in val and "work blouses?" in val for val in pants_vals)
    _, shirt_vals = product_goal_sql("office shirts")
    assert any("dress shirts?" in val for val in shirt_vals)


@pytest.mark.parametrize(
    "garment", ["slacks", "chinos", "suits", "dress", "blazers", "skirts", "pants"]
)
def test_named_office_garment_is_preserved(garment):
    from app.commerce_literal_search import office_clothing_plan

    msg = f"show me {garment} for office wear"
    plan = office_clothing_plan(ShoppingState(storefront_id="clothing"), msg)
    assert next(c.value for c in plan.changes if c.field == "query") == garment
    _, _, query = shopper("clothing")(msg)
    assert query.product_goal == f"{garment} for office wear"
