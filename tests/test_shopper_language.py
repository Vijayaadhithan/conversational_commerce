"""Conversational shopping should preserve evidence, context and the current batch."""

from decimal import Decimal

import pytest
from support.storefront import SectionSearch

from app.commerce import handle_turn
from app.commerce_dialogue import clean_concerns
from app.commerce_followups import accepted_consult
from app.commerce_intent import direct_plan
from app.commerce_models import ShoppingState, ShoppingTask
from app.commerce_preparation import prepare_turn
from app.commerce_storefront import handle_storefront_turn
from app.shopper_language import catalog_plan


def shopper(section, *, verified_brand=None, dialogue=None):
    state = ShoppingState(storefront_id=section)

    def send(message):
        nonlocal state
        turn = prepare_turn(
            {},
            state,
            dialogue or [],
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


def test_top_rated_star_badge_and_pending_followups_avoid_dead_ends():
    from app.commerce_flow import handle_turn
    from app.commerce_models import Change, Concern, IntentPlan
    from app.commerce_preparation import prepare_turn
    from app.commerce_ratings import rating_requirements
    from app.commerce_storefront import handle_storefront_turn
    from app.search_models import ProductFilters

    def row(pid, title, rating, count, family="skin_care", domain="beauty"):
        return {
            "product_id": pid,
            "title": title,
            "price": {"amount": "24.00", "currency": "USD", "status": "historical"},
            "rating": {"average": rating, "count": count},
            "category": {"domain": domain, "family": family},
            "attributes": {},
            "demo_inventory": {"status": "in_stock", "quantity": 4, "variants": []},
            "concern_evidence": [],
            "listing_evidence": [],
            "listing_quality": {"cautions": []},
            "why_recommended": [],
        }

    # 4-star badge parses as min_rating without false-matching ranges or upper bounds.
    assert rating_requirements("show me 4-star sunscreen")[0] == {"min_rating": Decimal("4")}
    assert rating_requirements("show me 4.5+ stars moisturizer")[0] == {
        "min_rating": Decimal("4.5")
    }
    assert rating_requirements("between 4 and 5 stars")[0] == {}
    assert rating_requirements("under 4 stars")[0] == {}
    for phrase in ("3 to 4-star", "3 - 4-star", "3–4-star", "9.5-star", "up to 4-star"):
        assert rating_requirements(phrase)[0] == {}

    # Top-rated / best-rated storefront requests rank by rating instead of blocking as unsupported.
    rows = [
        row("amazon:B000000001", "Low Cream", 3.9, 50),
        row("amazon:B000000002", "Best Cream", 4.8, 300),
    ]
    state = ShoppingState(storefront_id="beauty")
    plan = IntentPlan(
        intent="search",
        scope="shopping",
        evidence="show me top rated moisturizers",
        recommendation_requested=True,
        changes=[Change(field="query", value="moisturizers", evidence="moisturizers")],
    )
    ranked, res = handle_storefront_turn(
        state.model_dump(mode="json"),
        plan,
        "show me top rated moisturizers",
        lambda r: {"results": rows, "filters_applied": r.filters.model_dump(mode="json")},
        handle_turn,
    )
    assert res["action"] == "recommend"
    assert res["products"][0]["product_id"] == "amazon:B000000002"
    assert "historical customer ratings" in res["reply"]
    refinement = IntentPlan(
        intent="refine", scope="shopping", evidence="under $25", recommendation_requested=True
    )
    _, refined = handle_storefront_turn(
        ranked.model_dump(mode="json"),
        refinement,
        "under $25",
        lambda r: {"results": rows, "filters_applied": r.filters.model_dump(mode="json")},
        handle_turn,
    )
    assert [p["rating"]["average"] for p in refined["products"]] == [4.8, 3.9]
    assert "historical customer ratings" in refined["reply"]

    # unsupported follow-ups accept "sure"/"go ahead" and exit cleanly on "no"/"never mind".
    blocked = ShoppingState(
        storefront_id="beauty",
        active_task_id=1,
        displayed_task_ids=[1],
        pending_kind="unsupported",
        tasks=[
            ShoppingTask(
                id=1,
                query="moisturizer",
                unsupported=["deliver by friday"],
                filters=ProductFilters(storefront_id="beauty", domain="beauty", family="skin_care"),
            )
        ],
    )
    turn_yes = prepare_turn(
        {"id": "c1", "defaults": {}},
        blocked.model_copy(deep=True),
        [],
        "sure",
        original_message=None,
        validated_plan=None,
        service_turn=False,
        fast_path=True,
    )
    assert turn_yes.plan is not None
    ns_yes, res_yes = handle_storefront_turn(
        turn_yes.state.model_dump(mode="json"),
        turn_yes.plan,
        turn_yes.message,
        lambda r: {"results": rows, "filters_applied": r.filters.model_dump(mode="json")},
        handle_turn,
    )
    assert res_yes["action"] == "recommend" and ns_yes.active().unsupported == []

    turn_no = prepare_turn(
        {"id": "c1", "defaults": {}},
        blocked.model_copy(deep=True),
        [],
        "no thanks",
        original_message=None,
        validated_plan=None,
        service_turn=False,
        fast_path=True,
    )
    ns_no, res_no = handle_storefront_turn(
        turn_no.state.model_dump(mode="json"),
        turn_no.plan,
        turn_no.message,
        lambda r: {"results": rows, "filters_applied": r.filters.model_dump(mode="json")},
        handle_turn,
    )
    assert res_no["action"] == "clarify" and ns_no.pending_kind == "general"
    assert ns_no.active().unsupported == []

    # review_count accepts "yes"/"sure" to apply min_rating_count.
    rev_state = ShoppingState(
        storefront_id="beauty",
        active_task_id=1,
        displayed_task_ids=[1],
        pending_kind="review_count",
        tasks=[
            ShoppingTask(
                id=1,
                query="moisturizer",
                unsupported=["at least 100 reviews"],
                filters=ProductFilters(storefront_id="beauty", domain="beauty", family="skin_care"),
            )
        ],
    )
    turn_rev = prepare_turn(
        {"id": "c1", "defaults": {}},
        rev_state,
        [],
        "yes",
        original_message=None,
        validated_plan=None,
        service_turn=False,
        fast_path=True,
    )
    ns_rev, res_rev = handle_storefront_turn(
        turn_rev.state.model_dump(mode="json"),
        turn_rev.plan,
        turn_rev.message,
        lambda r: {"results": rows, "filters_applied": r.filters.model_dump(mode="json")},
        handle_turn,
    )
    assert res_rev["action"] == "recommend" and ns_rev.active().filters.min_rating_count == 100

    # preference_detail resolves vague need on direct "added fragrance" or "fragrance-free".
    pref_state = ShoppingState(
        storefront_id="beauty",
        active_task_id=1,
        displayed_task_ids=[1],
        pending_kind="preference_detail",
        tasks=[
            ShoppingTask(
                id=1,
                query="cleanser",
                need="gentler",
                needs=[Concern(value="gentler", evidence="gentler")],
                filters=ProductFilters(storefront_id="beauty", domain="beauty", family="skin_care"),
            )
        ],
    )
    turn_pref = prepare_turn(
        {"id": "c1", "defaults": {}},
        pref_state,
        [],
        "added fragrance",
        original_message=None,
        validated_plan=None,
        service_turn=False,
        fast_path=True,
    )
    ns_pref, res_pref = handle_storefront_turn(
        turn_pref.state.model_dump(mode="json"),
        turn_pref.plan,
        turn_pref.message,
        lambda r: {"results": rows, "filters_applied": r.filters.model_dump(mode="json")},
        handle_turn,
    )
    assert res_pref["action"] == "recommend"
    assert ns_pref.active().filters.attributes["fragrance_free"] is True
    assert ns_pref.active().need == ""


def test_natural_guards_advice_pairings_spellings_and_zero_outfit_budget():
    from app.commerce_dialogue import prepare_dialogue
    from app.commerce_flow import handle_turn
    from app.commerce_models import IntentPlan
    from app.commerce_preparation import prepare_turn
    from app.commerce_storefront import handle_storefront_turn
    from app.outfit_selection import parse_combination
    from app.sales_advice import ADVICE
    from app.search_models import ProductFilters

    # Curly apostrophes and natural phrasing match ADVICE.
    for prompt in [
        "What’s your pick?",
        "What’s your recommendation?",
        "Which one is the best?",
        "Which one is better?",
        "Help me decide",
        "Can you pick one for me?",
    ]:
        assert ADVICE.fullmatch(prompt.lower().replace("’", "'").strip(" .?!"))

    # Natural cheaper / different_brand / reset phrases pass evidence guards.
    shown = [
        {
            "product_id": "amazon:B000000001",
            "title": "Blue Shirt",
            "price": {"amount": "40.00", "currency": "USD", "status": "historical"},
            "brand": {"value": "Acme", "field": "/brand"},
            "category": {"domain": "fashion", "family": "apparel"},
            "attributes": {},
            "demo_inventory": {"status": "in_stock", "quantity": 4, "variants": []},
            "concern_evidence": [],
            "listing_evidence": [],
            "listing_quality": {"cautions": []},
            "why_recommended": [],
        }
    ]
    base = ShoppingState(
        storefront_id="clothing",
        active_task_id=1,
        displayed_task_ids=[1],
        tasks=[
            ShoppingTask(
                id=1,
                query="shirts",
                shown=shown,
                filters=ProductFilters(
                    storefront_id="clothing", domain="fashion", family="apparel"
                ),
            )
        ],
    )
    for intent, msg in [
        ("cheaper", "something more affordable"),
        ("cheaper", "costs less"),
        ("different_brand", "switch brands"),
        ("different_brand", "not this brand"),
        ("reset", "start fresh"),
        ("reset", "clear all filters"),
    ]:
        p = IntentPlan(intent=intent, scope="shopping", evidence=msg, recommendation_requested=True)
        _, res = handle_storefront_turn(
            base.model_dump(mode="json"),
            p,
            msg,
            lambda r: {"results": [], "filters_applied": r.filters.model_dump(mode="json")},
            handle_turn,
        )
        assert res["action"] in {"recommend", "reset"}

    # Footwear sneaker reaction does not offer cross-storefront socks; dress pairing strips article.
    fw = ShoppingState(
        storefront_id="footwear",
        active_task_id=1,
        displayed_task_ids=[1],
        tasks=[
            ShoppingTask(
                id=1,
                query="sneakers",
                shown=[
                    {
                        **shown[0],
                        "title": "Runner",
                        "category": {"domain": "fashion", "family": "footwear"},
                    }
                ],
                filters=ProductFilters(
                    storefront_id="footwear", domain="fashion", family="footwear"
                ),
            )
        ],
    )
    _, fw_react, _ = prepare_dialogue(fw, "I like option 1", {"id": "c1", "defaults": {}})
    assert "socks" not in fw_react["reply"] and "pairing_offer" not in fw.active().sources

    dress = ShoppingState(
        storefront_id="clothing",
        active_task_id=1,
        displayed_task_ids=[1],
        tasks=[
            ShoppingTask(
                id=1,
                query="dress",
                shown=[{**shown[0], "title": "Summer Dress"}],
                filters=ProductFilters(
                    storefront_id="clothing", domain="fashion", family="apparel"
                ),
            )
        ],
    )
    _, dress_react, _ = prepare_dialogue(dress, "I like option 1", {"id": "c2", "defaults": {}})
    assert "a jacket" in dress_react["reply"]
    accept = prepare_turn(
        {"id": "c2", "defaults": {}},
        dress,
        [
            {"role": "user", "content": "I like option 1"},
            {"role": "assistant", "content": dress_react["reply"]},
        ],
        "yes",
        original_message=None,
        validated_plan=None,
        service_turn=False,
        fast_path=True,
    )
    assert accept.plan.changes[0].value == "jacket"

    # Typo fixes survive into literal_brief and planner messages.
    fw_typo = prepare_turn(
        {"id": "c3", "defaults": {}},
        ShoppingState(storefront_id="footwear"),
        [],
        "men's sneekers in US 10",
        original_message=None,
        validated_plan=None,
        service_turn=False,
        fast_path=True,
    )
    assert fw_typo.message == "men's sneakers in US 10" and fw_typo.plan is not None
    beauty_typo = prepare_turn(
        {"id": "c4", "defaults": {}},
        ShoppingState(storefront_id="beauty"),
        [],
        "suncreen for oily skin under $25",
        original_message=None,
        validated_plan=None,
        service_turn=False,
        fast_path=True,
    )
    assert beauty_typo.message == "sunscreen for oily skin under $25"

    # Zero-dollar outfit budgets are rejected.
    assert parse_combination("shirt and trousers under $0 total") is None
    assert parse_combination("shirt and trousers up to $0 total") is None
    assert parse_combination("shirt and trousers under $150 total") is not None


@pytest.mark.parametrize(
    "query", ["4-star sunscreen", "4.5+ stars sunscreen", "sunscreen with at least 4 stars"]
)
def test_remove_rating_also_cleans_planner_query(query):
    from app.search_models import ProductFilters

    state = ShoppingState(
        storefront_id="beauty",
        active_task_id=1,
        displayed_task_ids=[1],
        tasks=[
            ShoppingTask(
                id=1,
                query=query,
                filters=ProductFilters(
                    storefront_id="beauty",
                    domain="beauty",
                    family="skin_care",
                    min_rating=Decimal("4.5" if "4.5" in query else "4"),
                    max_price=Decimal("24.99"),
                ),
            )
        ],
    )
    turn = prepare_turn(
        {},
        state,
        [],
        "remove rating",
        original_message=None,
        validated_plan=None,
        service_turn=False,
        fast_path=True,
    )
    searches = []

    def search(request):
        searches.append(request)
        return {"results": [], "filters_applied": request.filters.model_dump(mode="json")}

    updated, _ = handle_storefront_turn(
        turn.state.model_dump(mode="json"), turn.plan, turn.message, search, handle_turn
    )
    assert updated.active().query == "sunscreen"
    assert searches[-1].filters.min_rating is None
    assert searches[-1].filters.max_price == Decimal("24.99")


@pytest.mark.parametrize("lead", ["Okay, show me", "I like the linen idea. Show me"])
def test_soft_intro_and_named_color_removal_keep_material_and_budget(lead):
    send = shopper("clothing")
    task, _, request = send(f"{lead} a few blue linen shirts under $45.")
    assert request.filters.attributes == {"color": "blue", "material": "linen"}
    assert request.filters.max_price == Decimal("44.99")
    task, _, request = send("Actually, skip the blue. Keep the budget though.")
    assert request.filters.attributes == {"material": "linen"}
    assert "blue" not in task.query.lower()
    assert request.filters.max_price == Decimal("44.99")


def test_strong_scent_dislike_then_explicit_fragrance_filter():
    send = shopper(
        "beauty",
        dialogue=[
            {
                "action": "consult",
                "content": "Want me to look for lightweight moisturizers?",
                "suggested_search": "lightweight moisturizers",
            }
        ],
    )
    send("Okay, show me a few under $25.")
    task, reply, request = send("I'd rather it didn't feel sticky, and I hate strong smells.")
    assert reply["action"] == "consult" and request is None
    assert "fragrance_free" not in task.filters.attributes
    task, _, request = send("Anything without added fragrance?")
    assert request.filters.attributes["fragrance_free"] is True
    assert request.filters.max_price == Decimal("24.99")

    _, answer, request = send("What have I asked for so far?")
    assert not request and not answer["products"] and "fragrance-free" in answer["reply"]


def test_accept_visible_pair_of_garments_preserves_each_color():
    advice = {
        "action": "consult",
        "content": "Try a navy blazer with black trousers.",
        "suggested_search": "navy blazer black trousers",
    }
    _, page, _ = shopper("clothing", dialogue=[advice])("sure, show me those")
    assert page["action"] == "multi"
    assert [
        (g["query"], g["search"]["filters_applied"]["attributes"]["color"]) for g in page["groups"]
    ] == [("blazer", "navy"), ("trousers", "black")]


def test_only_accept_an_immediate_visible_catalog_offer():
    state = ShoppingState(storefront_id="clothing")
    advice = {
        "action": "consult",
        "content": "Want me to look for linen shirts?",
        "suggested_search": "linen shirts",
    }
    message, plan = accepted_consult(state, [advice], "Sure, show me those under $45")
    assert message == "Show me linen shirts under $45" and plan.intent == "search"
    assert accepted_consult(state, [advice], "No thanks") is None
    assert accepted_consult(state, [advice, {"action": "smalltalk"}], "yes") is None
    assert (
        accepted_consult(state, [dict(advice, content="Do you like warm colors?")], "yes") is None
    )
    for unsafe in [
        "add shirts to cart",
        "checkout",
        "moisturizers",
        "shoes",
        "delete shirts",
        "pants",
    ]:
        assert (
            accepted_consult(state, [dict(advice, suggested_search=unsafe)], "sure, show me those")
            is None
        )


def test_product_form_comparison_and_texture_followup_do_not_require_a_search():
    state = ShoppingState(storefront_id="beauty")
    message = "What’s the difference between a gel moisturizer and a cream?"
    options = dict(original_message=None, validated_plan=None, service_turn=False, fast_path=False)
    turn = prepare_turn({}, state, [], message, **options)
    assert turn.plan.intent == "consult"
    dialogue = [
        {"role": "user", "content": message},
        {"role": "assistant", "action": "consult", "content": "Gels tend to feel lighter."},
    ]
    turn = prepare_turn(
        {},
        state,
        dialogue,
        "I’d rather it didn't feel sticky, and I hate strong smells.",
        **options,
    )
    assert turn.direct_reply["suggested_search"] == "lightweight moisturizers"
    assert not state.active()
